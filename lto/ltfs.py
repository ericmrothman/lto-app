"""LTFS: index XML parsing and ingest, Volume Coherency Information, and the LTFS part of a scan."""
import contextlib
import os
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET

from . import common
from .common import DEFAULT_BUF, ScanError
from .db import ingest_rows, upsert_tape
from .drive import attr_bytes, attr_val, lto, sense_str


def parse_vci(raw):
    """SSC-4 Volume Coherency Information (MAM 0x080C), length-prefixed fields."""
    if not raw or len(raw) < 1:
        return None
    n = raw[0]
    if len(raw) < 1 + n + 8 + 8 + 2:
        return None
    vcr = raw[1:1 + n]
    count = int.from_bytes(raw[1 + n:9 + n], "big")
    set_id = int.from_bytes(raw[9 + n:17 + n], "big")
    alen = int.from_bytes(raw[17 + n:19 + n], "big")
    acsi = raw[19 + n:19 + n + alen]
    out = {"vcr": vcr.hex(), "vcr_int": int.from_bytes(vcr, "big") if vcr else None,
           "count": count, "block": set_id, "acsi_hex": acsi.hex(), "acsi_app": None, "acsi_uuid": None}
    parts = acsi.split(b"\x00")
    if parts and parts[0]:
        out["acsi_app"] = parts[0].decode("ascii", "replace")
        if len(parts) > 1:
            out["acsi_uuid"] = parts[1].decode("ascii", "replace") or None
    return out


# --------------------------------------------------------------------------- #
# LTFS index parsing
# --------------------------------------------------------------------------- #
def decode_text(el):
    if el is None:
        return None
    t = el.text or ""
    if el.get("percentencoded", "").lower() == "true":
        t = urllib.parse.unquote(t, errors="surrogateescape")
        t = t.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return unicodedata.normalize("NFC", t)


def safe_int(s):
    try:
        return int(s.strip()) if s is not None else None
    except ValueError:
        return None


_PART = {"a": 0, "b": 1}


def extent_list(file_el):
    """A <file>'s extents: [(partition, startblock, byteoffset, bytecount, fileoffset)]."""
    out = []
    for x in file_el.iterfind("extentinfo/extent"):
        part = (x.findtext("partition") or "").strip().lower()
        out.append((_PART.get(part, part), safe_int(x.findtext("startblock")),
                    safe_int(x.findtext("byteoffset")) or 0, safe_int(x.findtext("bytecount")) or 0,
                    safe_int(x.findtext("fileoffset")) or 0))
    return out


def iter_index(xml_path, meta, extents=False):
    """Stream-parse an LTFS index, yielding one row per file/dir. Fills meta (root_name, creator, ...).
    extents=True adds each file's full extent list (row["extents"]), for restore."""
    meta.setdefault("root_name", None)
    stack = []        # open elements
    dirs = []         # directory frames: {"name", "fileuid", "mtime", "xattrs"}
    for ev, el in ET.iterparse(str(xml_path), events=("start", "end")):
        tag = el.tag
        if ev == "start":
            if not stack and tag != "ltfsindex":
                raise ValueError(f"not an LTFS index (root <{tag}>)")
            stack.append(el)
            if tag == "directory":
                dirs.append({"name": None, "fileuid": None, "mtime": None, "xattrs": []})
            continue

        stack.pop()
        parent = stack[-1] if stack else None
        ptag = parent.tag if parent is not None else None

        if ptag == "ltfsindex" and tag in ("creator", "volumeuuid", "generationnumber", "updatetime"):
            meta[tag] = (el.text or "").strip()
        elif ptag == "directory" and dirs:
            if tag == "name":
                dirs[-1]["name"] = decode_text(el)
                if len(dirs) == 1:
                    meta["root_name"] = dirs[-1]["name"]
            elif tag == "fileuid":
                dirs[-1]["fileuid"] = (el.text or "").strip() or None
            elif tag == "modifytime":
                dirs[-1]["mtime"] = (el.text or "").strip() or None
            elif tag == "extendedattributes":
                dirs[-1]["xattrs"] = read_xattrs(el)
        elif tag == "file":
            names = [d["name"] or "" for d in dirs[1:]]       # strip root (volume) name
            parent_dir = "/" + "/".join(names)
            name = decode_text(el.find("name")) or ""
            start_block, best_off = None, None
            for ext in el.iterfind("extentinfo/extent"):
                off = safe_int(ext.findtext("fileoffset")) or 0
                if best_off is None or off < best_off:
                    best_off, start_block = off, safe_int(ext.findtext("startblock"))
            xattrs = []
            xa = el.find("extendedattributes")
            if xa is not None:
                xattrs = read_xattrs(xa)
            link = el.find("symlink")
            if link is not None:
                xattrs.append(("ltfs.symlink", decode_text(link)))
            row = {"path": parent_dir.rstrip("/") + "/" + name, "name": name, "parent_dir": parent_dir,
                   "size_bytes": safe_int(el.findtext("length")), "mtime": el.findtext("modifytime"),
                   "fileuid": (el.findtext("fileuid") or "").strip() or None, "is_dir": 0,
                   "start_block": start_block, "xattrs": xattrs}
            if extents:
                row["extents"] = extent_list(el)
                row["symlink"] = link is not None
            yield row
            el.clear()
            if parent is not None:
                parent.remove(el)
        elif tag == "directory":
            d = dirs.pop()
            if dirs:   # skip the root directory itself
                names = [x["name"] or "" for x in dirs[1:]]
                parent_dir = "/" + "/".join(names)
                yield ({"path": parent_dir.rstrip("/") + "/" + (d["name"] or ""), "name": d["name"] or "",
                      "parent_dir": parent_dir, "size_bytes": None, "mtime": d["mtime"],
                      "fileuid": d["fileuid"], "is_dir": 1, "start_block": None, "xattrs": d["xattrs"]})
            el.clear()
            if parent is not None:
                parent.remove(el)


def read_xattrs(xa_el):
    out = []
    for x in xa_el.iterfind("xattr"):
        key = decode_text(x.find("key"))
        vel = x.find("value")
        val = None
        if vel is not None:
            val = decode_text(vel) if vel.get("type", "text") != "base64" else "base64:" + (vel.text or "").strip()
        if key is not None:
            out.append((key, val))
    return out


def ingest_index(conn, serial, xml_path, tape_fields):
    """LTFS: replace all files for this tape from an index XML file."""
    meta = {}

    def set_label(c):
        if meta.get("root_name"):
            c.execute("UPDATE tapes SET label = ? WHERE tape_serial = ?", (meta["root_name"], serial))

    counts = ingest_rows(conn, serial, tape_fields, iter_index(xml_path, meta), before_commit=set_label)
    meta.update(counts)
    return meta


def read_index_file(out_path, bufsize, log, meta, tag):
    r = lto("read-to-fm", "--out", out_path, "--bufsize", bufsize)
    meta["lto_read"][tag] = r
    log(f"  read-to-fm: {r.get('blocks_read')} blocks, {r.get('total_bytes')} bytes, "
        f"stop={r.get('stop_reason')} ({r.get('mib_per_s', 0):.1f} MiB/s)")
    return r


def peek_index_header(path):
    """Cheap validation: root tag + volumeuuid + generationnumber without parsing the whole file."""
    hdr = {}
    try:
        for ev, el in ET.iterparse(str(path), events=("start", "end")):
            if ev == "start":
                if "root" not in hdr:
                    hdr["root"] = el.tag
                    if el.tag != "ltfsindex":
                        return hdr
                elif el.tag == "directory":
                    return hdr
                continue
            if el.tag in ("volumeuuid", "generationnumber"):
                hdr[el.tag] = (el.text or "").strip()
    except ET.ParseError as e:
        hdr["error"] = str(e)
    return hdr


def ltfs_extents(xml_path, wanted_uids):
    """fileuid -> {"length", "extents": [(partition, startblock, byteoffset, bytecount, fileoffset)], "symlink"}
    for the wanted fileuids, read straight from the saved LTFS index."""
    out = {}
    for _ev, el in ET.iterparse(str(xml_path), events=("end",)):
        tag = el.tag
        if tag == "file":
            uid = (el.findtext("fileuid") or "").strip()
            if uid in wanted_uids:
                out[uid] = {"length": safe_int(el.findtext("length")) or 0, "extents": extent_list(el),
                            "symlink": el.find("symlink") is not None}
            el.clear()
        elif tag == "directory":
            el.clear()
    return out


def ltfs_extents_by_path(xml_path, wanted_paths, norm=lambda p: p):
    """norm(path) -> {"length", "extents", "symlink"} for the wanted (normalized) paths. For restoring
    from a mirror: fileuids differ between an A and a B tape, paths do not."""
    out = {}
    for r in iter_index(xml_path, {}, extents=True):
        if r["is_dir"]:
            continue
        k = norm(r["path"])
        if k in wanted_paths and k not in out:
            out[k] = {"length": r["size_bytes"] or 0, "extents": r["extents"], "symlink": r["symlink"]}
    return out


def _well_formed(path):
    """The whole file parses: a torn index (a crash mid-write) has a good header and a cut-off body."""
    try:
        for _ in ET.iterparse(str(path), events=("end",)):
            pass
        return True
    except ET.ParseError:
        return False


def _try_index_at(part, block, path, bufsize, log, meta, tag, vol_uuid):
    """Read the index construct body that starts at (part, block) into path; its header if it is one."""
    loc = lto("locate", "--partition", part, "--block", block)
    meta["lto_read"][f"{tag}_locate"] = loc
    if not loc.get("ok"):
        return None
    peek = path.with_name(path.name + ".peek")
    try:
        b = lto("read-block", "--out", peek, "--bufsize", DEFAULT_BUF)
        head = peek.read_bytes()[:4096] if peek.exists() else b""
    finally:
        with contextlib.suppress(OSError):
            peek.unlink()
    if b.get("result") != "data" or not head.lstrip().startswith(b"<?xml") or b"<ltfsindex" not in head:
        return None
    if not lto("locate", "--partition", part, "--block", block).get("ok"):
        return None
    r = read_index_file(path, bufsize, log, meta, f"{tag}_read")
    h = peek_index_header(path) if r.get("total_bytes") else None
    if h and h.get("root") == "ltfsindex" and (not vol_uuid or h.get("volumeuuid") == vol_uuid) and _well_formed(path):
        return h
    if h and h.get("root") == "ltfsindex":
        log(f"  fallback: partition {part} block {block} holds a torn index; skipping it")
    return None


def _backward_search(part, path, bufsize, log, meta, vol_uuid, max_marks=8):
    """Walk partition `part` back from end of data filemark by filemark, and read the index that follows
    each one. Finds a periodic-sync index even when the last construct before EOD is torn (a crash in
    the middle of an index write) or missing (data after the last sync). Returns (generation, header,
    block) of the newest, or None."""
    eod = lto("locate", "--partition", part, "--block", 0)
    if not eod.get("ok") or not lto("space-eod").get("ok"):
        return None
    marks = []
    for i in range(max_marks):
        r = lto("space-fm", "--count", -1)
        meta["lto_read"][f"backsearch_p{part}_{i}"] = r
        blk = (r.get("position") or {}).get("block")
        if not r.get("ok") or blk is None:
            break
        marks.append(blk)
        if blk <= 5:
            break
    best = None
    for i, fm in enumerate(marks):
        if fm + 1 <= 5:
            break
        cand = path.with_name(f"{path.name}.b{i}")
        h = _try_index_at(part, fm + 1, cand, bufsize, log, meta, f"backsearch_p{part}_{fm + 1}", vol_uuid)
        if h is None:
            with contextlib.suppress(OSError):
                cand.unlink()
            continue
        gen = safe_int(h.get("generationnumber"))
        log(f"  fallback: partition {part} block {fm + 1} holds index generation {gen}")
        if best is None or (gen or -1) > (best[0] or -1):
            if best:
                with contextlib.suppress(OSError):
                    best[3].unlink()
            best = (gen, h, fm + 1, cand)
        else:
            with contextlib.suppress(OSError):
                cand.unlink()
    if best is None:
        return None
    os.replace(best[3], path)
    return best[0], best[1], best[2]


def eod_fallback(partial, parts_to_try, ip, vol_uuid, bufsize, log, warn, meta, base, dp_used=None):
    """No usable VCI: read the last index before EOD on every partition and keep the one with the
    highest generationnumber (ties go to the index partition). An LTFS volume writes a fresh index
    to the data partition on sync, so partition 0 can hold an old (even empty) generation while the
    real one sits on partition 1.

    When the data partition's last index is missing, torn, or only generation 1 although more than
    1 GiB is written there (an interrupted write), walk partition 1 back filemark by filemark
    for a periodic-sync index. The winner is moved to `partial`; returns its header or None."""
    best, tried = None, []
    for part in dict.fromkeys(parts_to_try):
        log(f"  fallback: partition {part}: space-eod -> space-fm -2 -> space-fm +1 -> read-to-fm")
        steps = [("locate", "--partition", part, "--block", 0), ("space-eod",),
                 ("space-fm", "--count", -2), ("space-fm", "--count", 1)]
        okay = True
        for i, st in enumerate(steps):
            r = lto(*st)
            meta["lto_read"][f"fallback_p{part}_{i}_{st[0]}"] = r
            if not r.get("ok"):
                warn(f"fallback step {' '.join(map(str, st))} failed: {sense_str(r)}")
                okay = False
                break
        h = None
        path = common.INDEX_DIR / f"{base}_fallback_p{part}.xml.partial"
        tried.append(path)
        if okay:
            r = read_index_file(path, bufsize, log, meta, f"fallback_p{part}_index_read")
            h = peek_index_header(path) if r.get("total_bytes") else None
            if not (h and h.get("root") == "ltfsindex" and (not vol_uuid or h.get("volumeuuid") == vol_uuid)):
                h = None
        gen = safe_int(h.get("generationnumber")) if h else None
        if h is not None and not _well_formed(path):
            warn(f"the last index on partition {part} is torn (cut off mid-write)")
            h, gen = None, None
        if part != ip and (gen is None or (gen <= 1 and (dp_used or 0) > common.GIB)):
            log(f"  fallback: partition {part} holds {(dp_used or 0) / common.GIB:,.1f} GiB and its last index is "
                f"{'generation 1' if gen else 'missing or torn'}; searching back for a periodic sync")
            deep = common.INDEX_DIR / f"{base}_fallback_p{part}_back.xml.partial"
            tried.append(deep)
            found = _backward_search(part, deep, bufsize, log, meta, vol_uuid)
            if found and (gen is None or (found[0] or -1) > gen):
                gen, h, blk = found
                path = deep
                warn(f"recovered index generation {gen} from a periodic sync at partition {part} block {blk}; "
                     f"files written after that sync are not on this index")
        if h is None:
            continue
        log(f"  fallback: partition {part} holds index generation {gen}")
        key = (gen if gen is not None else -1, 1 if part == ip else 0)
        if best is None or key > best[0]:
            best = (key, part, path, h)
    try:
        if best is None:
            return None
        _, part, path, h = best
        os.replace(path, partial)
        meta["decisions"]["index_location"] = {"method": "fallback-eod", "partition": part,
                                               "generation": safe_int(h.get("generationnumber"))}
        return h
    finally:
        for path in tried:
            with contextlib.suppress(OSError):
                path.unlink()


def scan_ltfs(conn, meta, warn, log, force, tmpdir, serial, base, fields, summary, a0, a1,
              single_partition, mam_label):
    """The LTFS part of a scan, once block 0 says VOL1/LTFS: read the label, find the newest index
    (VCI, else the EOD fallback), save it under indexes/ and ingest it unless already cataloged."""
    # 3. LTFS label: consume the filemark after VOL1, then read <ltfslabel>
    lbl_path = tmpdir / "ltfslabel.xml"
    for attempt in range(2):
        r = lto("read-to-fm", "--out", lbl_path, "--bufsize", DEFAULT_BUF)
        meta["lto_read"][f"label_read_{attempt}"] = r
        if r.get("blocks_read", 0) > 0 or r.get("stop_reason") != "filemark":
            break
    label_xml = lbl_path.read_bytes() if lbl_path.exists() else b""
    meta["ltfslabel_xml"] = label_xml.decode("utf-8", "replace")
    try:
        lroot = ET.fromstring(label_xml)
        if lroot.tag != "ltfslabel":
            raise ValueError(lroot.tag)
    except (ET.ParseError, ValueError) as e:
        raise ScanError(f"VOL1 says LTFS but <ltfslabel> could not be parsed: {e}")
    blocksize = safe_int(lroot.findtext("blocksize")) or 524288
    creator = (lroot.findtext("creator") or "").strip() or None
    formattime = (lroot.findtext("formattime") or "").strip() or None
    vol_uuid = (lroot.findtext("volumeuuid") or "").strip() or None
    letter = lambda s, d: {"a": 0, "b": 1}.get((s or "").strip().lower(), d)
    ip = letter(lroot.findtext("partitions/index"), 0)
    dp = letter(lroot.findtext("partitions/data"), 1)
    bufsize = max(DEFAULT_BUF, blocksize)
    fields.update({"creator": creator, "format_time": formattime, "volume_uuid": vol_uuid})
    log(f"  ltfslabel: uuid={vol_uuid} blocksize={blocksize} creator={creator!r}")
    if serial.startswith("NOSERIAL-") and vol_uuid:
        serial = vol_uuid
        summary["serial"] = serial

    # 4. Volume Coherency Information -> where is the newest index?
    mam_vcr = attr_bytes(a0, 0x0009) or attr_bytes(a1, 0x0009)
    mam_vcr_int = int.from_bytes(mam_vcr, "big") if mam_vcr else None
    cands, vci_info = [], {}
    for part, attrs in ((0, a0), (1, a1)):
        v = parse_vci(attr_bytes(attrs, 0x080C))
        vci_info[part] = v
        if not v:
            continue
        problems = []
        if mam_vcr_int is not None and v["vcr_int"] != mam_vcr_int:
            problems.append(f"VCR mismatch (VCI {v['vcr']} vs MAM 0x0009 {mam_vcr.hex()})")
        if v["acsi_app"] and v["acsi_app"] != "LTFS":
            problems.append(f"ACSI application {v['acsi_app']!r} != 'LTFS'")
        if vol_uuid and v["acsi_uuid"] and v["acsi_uuid"].lower() != vol_uuid.lower():
            problems.append(f"ACSI uuid {v['acsi_uuid']} != label uuid")
        v["problems"] = problems
        if problems:
            warn(f"VCI partition {part} rejected: {'; '.join(problems)}")
        else:
            cands.append((v["count"], 1 if part == ip else 0, part, v["block"]))
    meta["decisions"]["vci"] = vci_info
    coherent = None
    if vci_info.get(ip) and vci_info.get(dp) and not vci_info[ip]["problems"] and not vci_info[dp]["problems"]:
        coherent = 1 if vci_info[ip]["count"] >= vci_info[dp]["count"] else 0
        if not coherent:
            warn(f"data partition index (gen {vci_info[dp]['count']}) is newer than index partition "
                 f"(gen {vci_info[ip]['count']}): volume was not cleanly unmounted")
    elif any(v and v["problems"] for v in vci_info.values()):
        coherent = 0
    fields["coherent"] = coherent

    # The newest generation whose VCR matches MAM 0x0009 wins; a tie goes to the index partition. After a
    # crash between the partition 1 and partition 0 commits (or after a periodic sync), only partition 1's
    # VCI matches and it names the newer generation, so the stale partition 0 copy is never cataloged.
    target = max(cands, key=lambda c: (c[0], c[1])) if cands else None
    expected_gen = target[0] if target else None
    meta["decisions"]["index_location"] = (
        {"method": "vci", "partition": target[2], "block": target[3], "generation": target[0]} if target else
        {"method": "fallback-eod"})

    # 6. Skip if this exact index generation is already cataloged
    if target and not force:
        row = conn.execute("SELECT index_generation FROM tapes WHERE tape_serial = ? AND volume_uuid IS ? "
                           "AND index_generation = ?", (serial, vol_uuid, expected_gen)).fetchone()
        if row:
            log(f"  already cataloged at generation {expected_gen}; skipping index read (use --force to re-ingest)")
            fields["index_generation"] = expected_gen
            conn.execute("BEGIN IMMEDIATE")
            upsert_tape(conn, serial, fields)
            conn.execute("COMMIT")
            summary.update({"skipped": True, "index_generation": expected_gen, "volume_uuid": vol_uuid,
                            "coherent": coherent})
            summary["label"] = conn.execute("SELECT label FROM tapes_v WHERE tape_serial = ?", (serial,)).fetchone()[0]
            return summary

    # 5. Read the index straight into indexes/
    partial = common.INDEX_DIR / f"{base}_gen{expected_gen if expected_gen is not None else 'X'}.xml.partial"
    hdr = None
    if target:
        log(f"  VCI -> partition {target[2]} block {target[3]} (generation {target[0]})")
        loc = lto("locate", "--partition", target[2], "--block", target[3])
        meta["lto_read"]["index_locate"] = loc
        if loc.get("ok"):
            r = read_index_file(partial, bufsize, log, meta, "index_read")
            hdr = peek_index_header(partial) if r.get("total_bytes") else None
            if not hdr or hdr.get("root") != "ltfsindex" or (vol_uuid and hdr.get("volumeuuid") != vol_uuid):
                warn(f"VCI-located data is not a valid index for this volume ({hdr}); falling back")
                hdr = None
        else:
            warn(f"LOCATE to VCI position failed: {sense_str(loc)}; falling back")
    if hdr is None:
        dp_attrs = a1 if dp == 1 else a0
        dp_max, dp_rem = attr_val(dp_attrs, 0x0001), attr_val(dp_attrs, 0x0000)
        dp_used = (dp_max - dp_rem) * common.MIB if dp_max is not None and dp_rem is not None else None
        hdr = eod_fallback(partial, [ip] + ([] if single_partition else [dp]), ip, vol_uuid, bufsize,
                           log, warn, meta, base, dp_used=dp_used)
        if hdr is None:
            raise ScanError("could not locate a valid LTFS index (VCI and EOD fallback both failed)")

    gen = safe_int(hdr.get("generationnumber"))
    if expected_gen is not None and gen != expected_gen:
        warn(f"index generationnumber {gen} != VCI coherency count {expected_gen}")
    final = common.INDEX_DIR / f"{base}_gen{gen}.xml"
    os.replace(partial, final)
    log(f"  index saved: {common.rel_to_catalog(final)} ({final.stat().st_size} bytes)")

    if not force and conn.execute("SELECT 1 FROM tapes WHERE tape_serial = ? AND volume_uuid IS ? AND "
                                  "index_generation = ?", (serial, vol_uuid, gen)).fetchone():
        log(f"  already cataloged at generation {gen}; skipping ingest (use --force)")
        fields.update({"index_generation": gen, "raw_xml_path": common.rel_to_catalog(final)})
        conn.execute("BEGIN IMMEDIATE")
        upsert_tape(conn, serial, fields)
        conn.execute("COMMIT")
        summary.update({"skipped": True, "index_generation": gen, "volume_uuid": vol_uuid, "coherent": coherent})
        return summary

    fields.update({"index_generation": gen, "raw_xml_path": common.rel_to_catalog(final)})
    t0 = time.monotonic()
    im = ingest_index(conn, serial, final, fields)
    if im.get("mirror_of"):
        mo = im["mirror_of"]
        log(f"  Mirror of {mo['barcode'] or mo['label'] or mo['serial']}: same {im['files']:,} files; "
            f"files not duplicated ({time.monotonic() - t0:.1f}s)")
    else:
        log(f"  ingested {im['files']} files, {im['dirs']} dirs, {im['xattrs']} xattrs in {time.monotonic() - t0:.1f}s")
    meta["decisions"]["ingest"] = {k: im.get(k) for k in ("files", "dirs", "bytes", "xattrs", "root_name",
                                                          "generationnumber", "updatetime", "creator")}
    summary.update({"label": im.get("root_name") or mam_label, "volume_uuid": vol_uuid, "index_generation": gen,
                    "coherent": coherent, "files": im["files"], "dirs": im["dirs"], "file_bytes": im["bytes"],
                    "mirror_of": im.get("mirror_of")})
    return summary
