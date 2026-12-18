"""Restore: copy files off the tape in the drive with `lto_read extract`, verify MD5s, never overwrite."""
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import time
import unicodedata

from . import common
from .alerts import human
from .bru import bru_entries, bru_entries_by_path
from .common import ScanError, iso_epoch, now_iso
from .drive import SIGINT_MSG, attr_val, drive_lock, finish_tape, lto, mam_attrs, run_stream, sense_str, was_stopped
from .ltfs import ltfs_extents, ltfs_extents_by_path


# --------------------------------------------------------------------------- #
# Restore: copy files off the tape in the drive with `lto_read extract`
# --------------------------------------------------------------------------- #
MD5_KEY = "com.yoyotta.ch.md5"
XXH_KEY = "ltfs.hash.xxhash64sum"       # XXH64, seed 0, 16 lowercase hex: checked when a file has no MD5
EMPTY_MD5 = "d41d8cd98f00b204e9800998ecf8427e"
EMPTY_XXH = "ef46db3751d8e999"
STAGE_NAME = ".lto_stage"
JUNK_NOT_ON_MIRROR = "Finder litter, not on the mirror"   # a skip reason that is not a failure (see _restore)


def norm_tape_path(p):
    p = "/" + unicodedata.normalize("NFC", str(p or "")).strip().strip("/")
    return p


def resolve_restore(conn, serial, items):
    """Requested items -> (files, dirs, labels). files: concrete file rows on this tape (deduped, by id);
    dirs: folder rows to recreate (empty ones too). Raises ScanError for an item not on this tape."""
    cols = "id, path, size_bytes, mtime, fileuid, start_block, is_dir"
    files, dirs = {}, {}

    def take(rows):
        for r in rows:
            (dirs if r["is_dir"] else files)[r["id"]] = dict(r)

    for it in items:
        kind = (it or {}).get("type")
        if kind == "tape":
            take(conn.execute(f"SELECT {cols} FROM files WHERE tape_serial = ?", (serial,)))
        elif kind == "dir":
            d = norm_tape_path(it.get("path"))
            if d == "/":
                take(conn.execute(f"SELECT {cols} FROM files WHERE tape_serial = ?", (serial,)))
                continue
            rows = conn.execute(f"SELECT {cols} FROM files WHERE tape_serial = ? AND "
                                f"(path = ? OR (path >= ? AND path < ?))", (serial, d, d + "/", d + "0")).fetchall()
            if not rows:
                raise ScanError(f"folder {d} is not on this tape")
            take(rows)
        elif kind == "file":
            fid = it.get("file_id")
            if fid is not None:
                r = conn.execute(f"SELECT {cols} FROM files WHERE id = ? AND tape_serial = ?", (int(fid), serial)).fetchone()
            else:
                r = conn.execute(f"SELECT {cols} FROM files WHERE tape_serial = ? AND path = ? AND is_dir = 0 "
                                 f"ORDER BY id LIMIT 1", (serial, norm_tape_path(it.get("path")))).fetchone()
            if not r:
                raise ScanError(f"file {it.get('path') or fid} is not on this tape")
            take([r])
        else:
            raise ScanError(f"unknown restore item type {kind!r}")
    return sorted(files.values(), key=lambda r: r["path"]), sorted(dirs.values(), key=lambda r: r["path"])


def _bru_compressed(cmd):
    """Was the BRU archive written with -Z (compression)? Looks at single-dash flag clusters only."""
    toks = (cmd or "").split()
    skip = False
    for t in toks[1:]:
        if skip:
            skip = False
            continue
        if t in ("-L", "-f", "-b", "-I", "-N", "-n", "-s"):     # options whose value is the next word
            skip = True
            continue
        if t.startswith("-") and not t.startswith("--") and not t.startswith("-Q") and "Z" in t[1:]:
            return True
    return False


def _meta(rel):
    try:
        return json.loads(common.resolve_in_catalog(rel).read_text()) if rel else {}
    except (OSError, ValueError):
        return {}


def _path_hex(p):
    """Hex of the first 128 path bytes as stored on tape, or '-' to skip the path check. bru-scan wrote invalid
    UTF-8 bytes as U+0080..U+00FF, which cannot be told apart from real Latin-1 letters: skip those."""
    if any(0x80 <= ord(c) <= 0xFF for c in p):
        return "-"
    try:
        return p.encode("utf-8")[:128].hex() or "-"
    except UnicodeEncodeError:
        return "-"


def safe_rel(path):
    """Catalog path -> safe relative parts: no '', '.', '..', NULs; each name at most 255 bytes."""
    parts = []
    for c in str(path).replace("\0", "").split("/"):
        if c.strip() in ("", ".", ".."):
            continue
        b = c.encode("utf-8", "surrogateescape")
        if len(b) > 255:
            c = b[:255].decode("utf-8", "ignore")
        parts.append(c)
    if parts and parts[0] == STAGE_NAME:
        parts[0] = "_" + STAGE_NAME[1:]
    return parts


def _unique(p):
    """p, or 'name (2).ext' etc. if something already sits there: a restore never overwrites."""
    if not os.path.lexists(p):
        return p
    stem, ext = os.path.splitext(p)
    n = 2
    while os.path.lexists(f"{stem} ({n}){ext}"):
        n += 1
    return f"{stem} ({n}){ext}"


def _inside(folder, target):
    """Does target's parent, symlinks resolved, stay within folder?"""
    root = os.path.realpath(folder)
    parent = os.path.realpath(os.path.dirname(target))
    return parent == root or parent.startswith(root + os.sep)


def _load_expected_hashes(conn, file_ids):
    """The tape index's hashes for these files: ({id: md5}, {id: xxh64}), lowercase, malformed ones dropped."""
    md5s, xxhs = {}, {}
    ids = list(file_ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for fid, key, v in conn.execute(f"SELECT file_id, key, value FROM file_xattrs WHERE key IN (?, ?) COLLATE NOCASE "
                                        f"AND file_id IN ({','.join('?' * len(chunk))})", [MD5_KEY, XXH_KEY] + chunk):
            v = (v or "").strip()
            if key.lower() == MD5_KEY.lower() and re.fullmatch(r"[0-9a-fA-F]{32}", v):
                md5s[fid] = v.lower()
            elif key.lower() == XXH_KEY.lower() and re.fullmatch(r"[0-9a-fA-F]{16}", v):
                xxhs[fid] = v.lower()
    return md5s, xxhs


def restore(conn, serial, items, dest_dir, eject=False, log=print, on_progress=None, on_start=None):
    """Restore files of tape `serial` (which must be in the drive) into a fresh folder under dest_dir.
    items: [{"type": "tape"|"dir"|"file", "path": ..., "file_id": ...}]. on_start(proc)/on_start(None)
    brackets the `lto_read extract` child so a caller can stop it (SIGTERM). Returns a summary dict."""
    with drive_lock():
        return _restore(conn, serial, items, dest_dir, eject, log, on_progress, on_start)


def _tape_name(row, serial):
    return (row and (row["barcode"] or row["label"])) or serial


def check_loaded(conn, serial):
    """The drive must hold tape `serial` or one of its mirrors (a mirror's own serial means its primary).
    Returns (primary row, loaded row). Reads the loaded cartridge's MAM serial; raises ScanError."""
    tape = conn.execute("SELECT * FROM tapes_v WHERE tape_serial = ?", (serial,)).fetchone()
    if not tape:
        raise ScanError(f"tape {serial} is not in the catalog")
    primary = tape
    if tape["mirror_of"]:
        primary = conn.execute("SELECT * FROM tapes_v WHERE tape_serial = ?", (tape["mirror_of"],)).fetchone()
    name = _tape_name(primary, primary["tape_serial"])
    mirrors = conn.execute("SELECT * FROM tapes_v WHERE mirror_of = ? ORDER BY sort_order, tape_serial",
                           (primary["tape_serial"],)).fetchall()
    either = name + "".join(f" or {_tape_name(m, m['tape_serial'])}" for m in mirrors)
    st = lto("status")
    if not st.get("ok") and st.get("_rc") == 3:
        raise ScanError(f"cannot open drive: {sense_str(st)}")
    state = (st.get("tur") or {}).get("state")
    if state == "no_medium":
        raise ScanError(f"insert {either} to restore: the drive is empty")
    if state != "ready":
        w = lto("wait-ready", "--timeout", 120)
        if w.get("state") != "ready":
            raise ScanError(f"drive not ready: {w.get('state') or state}")
    loaded = attr_val(mam_attrs(lto("mam", "--partition", 0)), 0x0401)
    if loaded == primary["tape_serial"]:
        return primary, primary
    for m in mirrors:
        if loaded == m["tape_serial"]:
            return primary, m
    r = loaded and conn.execute("SELECT barcode, label FROM tapes_v WHERE tape_serial = ?", (loaded,)).fetchone()
    have = (r and (r["barcode"] or r["label"])) or (f"an uncataloged tape ({loaded})" if loaded else "an unidentified tape")
    raise ScanError(f"this restore needs {either} (serial {primary['tape_serial']}), but {have} is in the drive")


def _occurrences(conn, serial, files):
    """file id -> k: it is the k-th file (in catalog order) with its path on this tape. BRU tapes can
    hold one path several times; the k-th copy on the primary is the k-th copy on the mirror."""
    paths = sorted({f["path"] for f in files})
    occ, seen = {}, {}
    for i in range(0, len(paths), 500):
        chunk = paths[i:i + 500]
        for fid, path in conn.execute(f"SELECT id, path FROM files WHERE tape_serial = ? AND is_dir = 0 AND "
                                      f"path IN ({','.join('?' * len(chunk))}) ORDER BY id", [serial] + chunk):
            occ[fid] = seen.get(path, 0)
            seen[path] = occ[fid] + 1
    return occ


def plan_ltfs(conn, src, files, by_path, log):
    """LTFS extract plan from the loaded cartridge's saved index. by_path: the files are another tape's
    (a mirror's primary), so look them up by path instead of fileuid. Returns (plan, empty, skipped)."""
    name = _tape_name(src, src["tape_serial"])
    if not src["raw_xml_path"] or not common.resolve_in_catalog(src["raw_xml_path"]).exists():
        raise ScanError(f"the saved LTFS index for {name} is missing; scan the tape again")
    m = re.search(r"<blocksize>\s*(\d+)\s*</blocksize>", _meta(src["raw_meta_path"]).get("ltfslabel_xml") or "")
    blocksize = int(m.group(1)) if m else 524288
    log(f"Reading file locations from the saved LTFS index of {name}.")
    xml = common.resolve_in_catalog(src["raw_xml_path"])
    if by_path:
        found = ltfs_extents_by_path(xml, {norm_tape_path(f["path"]) for f in files}, norm=norm_tape_path)
        loc = lambda f: found.get(norm_tape_path(f["path"]))
        missing = f"not on {name}"
    else:
        found = ltfs_extents(xml, {f["fileuid"] for f in files if f["fileuid"]})
        loc = lambda f: found.get(f["fileuid"]) if f["fileuid"] else None
        missing = "not found in the saved index"
    exts, empty, skipped = [], [], []
    for f in files:
        x = loc(f)
        if x is None:
            skipped.append((f, JUNK_NOT_ON_MIRROR if by_path and common.is_ignored_junk(f["path"]) else missing))
        elif x["symlink"]:
            skipped.append((f, "symbolic link (not restored)"))
        elif not x["length"] or not x["extents"]:
            f["size_bytes"] = x["length"]           # no data on tape: empty, or all zeros (sparse)
            empty.append(f)
        elif any(not isinstance(p, int) or b is None for p, b, *_ in x["extents"]):
            skipped.append((f, "extent with an unknown partition or block"))
        else:
            f["size_bytes"] = x["length"]
            for p, b, bo, bc, fo in x["extents"]:
                exts.append((p, b, f["id"], bo, bc, fo, x["length"]))
    exts.sort()
    plan = [f"LTFS {blocksize}"] + [f"E {fid} {p} {b} {bo} {bc} {fo} {fl}" for p, b, fid, bo, bc, fo, fl in exts]
    return plan, empty, skipped


def plan_bru(conn, src, primary_serial, files, by_path, log):
    """BRU extract plan from the loaded cartridge's header and deep-scan list. by_path: the files are
    another tape's, so pair them by path (k-th copy with k-th copy). Returns (plan, empty, skipped, info)."""
    name = _tape_name(src, src["tape_serial"])
    meta = _meta(src["raw_meta_path"])
    h = meta.get("bru_header") or {}
    cmd = h.get("command") or ""
    if not cmd and h.get("continuation"):          # the command line is only on the set's first tape
        for (rel,) in conn.execute("SELECT raw_meta_path FROM tapes WHERE format = 'bru' AND format_time = ? "
                                   "AND tape_serial != ?", (src["format_time"], src["tape_serial"])):
            cmd = (_meta(rel).get("bru_header") or {}).get("command") or cmd
    if _bru_compressed(cmd):
        raise ScanError(f"{name} was written with BRU compression (-Z); this restore cannot decompress it. "
                        f"Use BRU itself for this tape.")
    if not cmd:
        log("Note: this BRU tape's command line is unknown, so compression cannot be ruled out; "
            "every file is still checked block by block.")
    bufsize = h.get("bufsize") or 131072
    vol_first = h.get("first_block") if h.get("continuation") else 0
    if not src["raw_xml_path"] or not common.resolve_in_catalog(src["raw_xml_path"]).exists():
        raise ScanError(f"the deep-scan file list for {name} is missing; deep scan the tape again")
    ndjson = common.resolve_in_catalog(src["raw_xml_path"])
    empty, skipped, info, pairs = [], [], {}, []      # pairs: (f, entry or None, why)
    if by_path:
        occ = _occurrences(conn, primary_serial, files)
        found = bru_entries_by_path(ndjson, {norm_tape_path(f["path"]) for f in files}, norm=norm_tape_path)
        for f in files:
            es = found.get(norm_tape_path(f["path"])) or []
            k = occ.get(f["id"], 0)
            pairs.append((f, es[k] if k < len(es) else None,
                          JUNK_NOT_ON_MIRROR if common.is_ignored_junk(f["path"]) else f"not on {name}"))
    else:
        keys = {}
        for f in files:
            try:
                a, b = (f["fileuid"] or "").split(":")
                keys[(int(a), int(b))] = f
            except ValueError:
                skipped.append((f, "no tape position in the catalog"))
        found = bru_entries(ndjson, set(keys))
        pairs = [(f, found.get(k), "not found in the deep-scan file list") for k, f in keys.items()]
    rows = []
    for f, e, why in pairs:
        if e is None:
            skipped.append((f, why))
            continue
        info[f["id"]] = e
        if not (e.get("measured_bytes") or 0) and not e.get("continued"):
            empty.append(f)
            continue
        rows.append((e.get("archive_idx", 0), e.get("start_block"), f["id"], 1 if e.get("continued") else 0,
                     _path_hex(e.get("path") or "")))
    rows.sort()
    plan = [f"BRU {bufsize} {vol_first or 0}"] + [f"B {fid} {a} {b} {c} {ph}" for a, b, fid, c, ph in rows]
    return plan, empty, skipped, info


def _restore(conn, serial, items, dest_dir, eject, log, on_progress, on_start):
    t_start = time.monotonic()
    progress = on_progress or (lambda d: None)
    # ---- the right tape, ready: the primary itself or any of its mirrors ---- #
    primary, src = check_loaded(conn, serial)
    serial = primary["tape_serial"]           # whose files (catalog rows, expected MD5s)
    name = _tape_name(primary, serial)
    from_mirror = src["tape_serial"] != serial
    src_name = _tape_name(src, src["tape_serial"])
    if primary["format"] not in ("ltfs", "bru") or (primary["format"] == "bru" and primary["needs_deep_scan"]):
        raise ScanError(f"{name} has no file list to restore from"
                        + (" yet; deep scan it first" if primary["needs_deep_scan"] else ""))
    fmt = src["format"]                       # how the files sit on the cartridge in the drive
    if fmt not in ("ltfs", "bru"):
        raise ScanError(f"{src_name} is a {fmt or 'unknown'} tape; restore reads LTFS and BRU tapes only")
    if fmt == "bru" and src["needs_deep_scan"]:
        raise ScanError(f"{src_name} needs a deep scan before its files can be restored")
    progress({"phase": "preparing", "serial": serial, "name": name,
              "source_name": src_name if from_mirror else None})

    files, dirs = resolve_restore(conn, serial, items)
    if not files and not dirs:
        raise ScanError(f"nothing to restore on {name}")
    log(f"Restore: {name}{f' from its mirror {src_name}' if from_mirror else ''}, {len(files):,} file(s), "
        f"{human(sum(f['size_bytes'] or 0 for f in files))}.")

    # ---- where each file is on the loaded cartridge ---- #
    bru_info = {}
    if fmt == "ltfs":
        plan_lines, empty, skipped = plan_ltfs(conn, src, files, from_mirror, log)
    else:
        plan_lines, empty, skipped, bru_info = plan_bru(conn, src, serial, files, from_mirror, log)
    # The mirror hashed alike without its Finder litter (.DS_Store, ._*, Icon\r: common.is_ignored_junk), so
    # the primary's litter may simply not be on it. Not a failure: leave those files out of this restore.
    litter = {f["id"] for f, why in skipped if why == JUNK_NOT_ON_MIRROR}
    if litter:
        skipped = [(f, why) for f, why in skipped if f["id"] not in litter]
        files = [f for f in files if f["id"] not in litter]
        log(f"Skipping {len(litter):,} Finder file(s) (.DS_Store, ._*, Icon) that {src_name} does not hold.")

    # ---- fresh destination folder ---- #
    base = os.path.abspath(os.path.expanduser(str(dest_dir)))
    os.makedirs(base, exist_ok=True)
    label = f"{name} (from {src_name})" if from_mirror else name
    tname = re.sub(r"[/:\x00]", "-", label).lstrip(".") or "tape"
    folder = _unique(os.path.join(base, f"{tname} · restore {dt.datetime.now():%Y-%m-%d %H-%M-%S}"))
    os.mkdir(folder)
    stage = os.path.join(folder, STAGE_NAME)
    os.mkdir(stage)
    log(f"Restoring into {folder}")

    by_id = {f["id"]: f for f in files}
    expected, expected_xxh = _load_expected_hashes(conn, by_id)

    total_bytes = sum(f["size_bytes"] or 0 for f in files)
    summary = {"ok": False, "stopped": False, "serial": serial, "barcode": primary["barcode"],
               "label": primary["label"], "name": name, "dest_folder": folder, "files_requested": len(files),
               "files_restored": 0, "files_failed": 0, "md5_verified": 0, "md5_mismatches": 0, "md5_missing": 0,
               "bytes_restored": 0, "spanned_parts": 0, "seconds": 0, "error": None,
               "source_serial": src["tape_serial"], "source_name": src_name}
    problems = []           # (path, what) for the report
    joins = []
    created_dirs = set()
    live = {"current": None, "rate": None, "mbps": None, "written": 0}    # from lto_read's progress events

    def place(f, staged, size, md5, suffix="", zero_len=0, xxh=None):
        """Move a staged file (or create an empty one) into place, never overwriting; verify its hash."""
        parts = safe_rel(f["path"])
        if not parts:
            raise OSError("empty path")
        target = os.path.join(folder, *parts) + suffix
        if not _inside(folder, target):
            raise OSError(f"unsafe path {f['path']!r}")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        target = _unique(target)
        if staged is None:
            with open(target, "xb") as zf:
                if zero_len:
                    zf.truncate(zero_len)
        else:
            os.replace(staged, target)
        t = iso_epoch(f["mtime"])
        if t is not None:
            with contextlib.suppress(OSError):
                os.utime(target, (t, t))
        summary["files_restored"] += 1
        summary["bytes_restored"] += size
        if suffix:
            return target, "partial"
        want = expected.get(f["id"])
        if not want and expected_xxh.get(f["id"]) and xxh:
            if xxh.lower() == expected_xxh[f["id"]]:
                summary["md5_verified"] += 1       # counted with the MD5s: one "verified" number for the user
                return target, "verified"
            summary["md5_mismatches"] += 1
            problems.append((f["path"], f"XXH64 mismatch: tape index says {expected_xxh[f['id']]}, restored file is {xxh}"))
            log(f"WARNING: XXH64 mismatch: {f['path']}")
            return target, "mismatch"
        if not want:
            summary["md5_missing"] += 1
            return target, "no_hash"
        if md5 and md5.lower() == want:
            summary["md5_verified"] += 1
            return target, "verified"
        summary["md5_mismatches"] += 1
        problems.append((f["path"], f"MD5 mismatch: tape index says {want}, restored file is {md5}"))
        log(f"WARNING: MD5 mismatch: {f['path']}")
        return target, "mismatch"

    def fail(f, why):
        summary["files_failed"] += 1
        problems.append((f["path"], why))
        log(f"Could not restore {f['path']}: {why}")

    def place_bru(f, msg, staged):
        """Place one BRU file, or its part of a file that spans tapes. False if it failed instead."""
        size = msg.get("bytes_written") or 0
        e = bru_info.get(f["id"]) or {}
        # The catalog's deep scan says whether this file spans tapes; the reader's
        # 'truncated' only says the data stopped at a filemark or end of data.
        cont, trunc = bool(e.get("continued")), bool(e.get("truncated"))
        here = e.get("measured_bytes")
        if msg.get("truncated") and not trunc and here is not None and size < here:
            with contextlib.suppress(OSError):
                os.unlink(staged)
            fail(f, f"the tape ended after {size:,} of {here:,} bytes")
            return False
        if cont or trunc:
            idx, tot = (2 if cont else 1), (3 if cont and trunc else 2)
            target, _ = place(f, staged, size, None, f".part{idx}-of-{tot}")
            summary["spanned_parts"] += 1
            joins.append((target, idx, tot))
            return True
        if f["size_bytes"] is not None and size != f["size_bytes"]:
            log(f"WARNING: {f['path']}: restored {size:,} bytes, catalog says {f['size_bytes']:,}")
            problems.append((f["path"], f"size {size} differs from catalog {f['size_bytes']}"))
        place(f, staged, size, msg.get("md5"))
        return True

    def report(phase):
        done_b = live["written"]
        rate = live["rate"]
        eta = int((total_bytes - done_b) / (rate * 1e6)) if rate and total_bytes > done_b else None
        progress({"phase": phase, "serial": serial, "name": name, "source_name": src_name if from_mirror else None,
                  "bytes_done": done_b, "total_bytes": total_bytes,
                  "files_done": summary["files_restored"] + summary["files_failed"], "total_files": len(files),
                  "mb_per_sec": live["mbps"], "md5_verified": summary["md5_verified"],
                  "md5_mismatches": summary["md5_mismatches"], "current_file": live["current"], "eta_s": eta,
                  "dest_folder": folder})

    try:
        for d in dirs:
            parts = safe_rel(d["path"])
            p = os.path.join(folder, *parts) if parts else folder
            if parts and _inside(folder, p):
                os.makedirs(p, exist_ok=True)
                created_dirs.add((p, d["mtime"]))
        for f, why in skipped:
            fail(f, why)
        for f in empty:
            n = (f["size_bytes"] or 0) if fmt == "ltfs" else 0
            place(f, None, n, EMPTY_MD5 if not n else _zeros_md5(n), zero_len=n,
                  xxh=EMPTY_XXH if not n else None)
        report("seeking")

        if len(plan_lines) > 1:
            plan_path = os.path.join(stage, "plan.txt")
            with open(plan_path, "w") as pf:
                pf.write("\n".join(plan_lines) + "\n")

            def on_event(msg):
                typ = msg.get("type")
                if typ == "progress":
                    live["mbps"] = msg.get("mb_per_sec")
                    live["rate"] = msg.get("avg_mb_per_sec")
                    live["written"] = msg.get("bytes_written") or 0
                    cur = by_id.get(msg.get("current_id"))
                    live["current"] = cur["path"] if cur else None
                    report("restoring" if live["written"] else "seeking")
                    return
                f = by_id.get(msg.get("id")) if typ == "file" else None
                if f is None:
                    return
                if not msg.get("ok"):
                    fail(f, msg.get("error") or "read failed")
                    return
                staged = os.path.join(stage, str(f["id"]))
                if fmt == "ltfs":
                    place(f, staged, f["size_bytes"] or 0, msg.get("md5"), xxh=msg.get("xxh64"))
                elif not place_bru(f, msg, staged):
                    return
                live["current"] = f["path"]
                report("restoring")

            done_msg = run_stream(common.LTO_READ, "extract", "--plan", plan_path, "--stage-dir", stage,
                                  on_event=on_event, on_start=on_start, sigint_msg=SIGINT_MSG)
            summary["stopped"] = was_stopped(done_msg)
            if not summary["stopped"] and done_msg.get("error"):
                summary["error"] = done_msg["error"]
        for p, mtime in sorted(created_dirs, key=lambda x: -x[0].count(os.sep)):    # deepest first
            t = iso_epoch(mtime)
            if t is not None:
                with contextlib.suppress(OSError):
                    os.utime(p, (t, t))
        if joins:
            _write_join(folder, joins, name)
        if problems:
            with open(_unique(os.path.join(folder, "restore-report.txt")), "w", encoding="utf-8") as rf:
                via = f" from its mirror {src_name} (serial {src['tape_serial']})" if from_mirror else ""
                rf.write(f"Restore of {name} (serial {serial}){via}, {now_iso()}\n\n")
                for p, why in problems:
                    rf.write(f"{p}\n    {why}\n")
        unfinished = len(files) - summary["files_restored"] - summary["files_failed"]
        if unfinished and not summary["stopped"] and not summary["error"]:
            summary["error"] = f"{unfinished} file(s) were not reported by lto_read"
        summary["ok"] = (not summary["stopped"] and not summary["error"]
                         and summary["files_failed"] == 0 and summary["md5_mismatches"] == 0)
        summary["seconds"] = round(time.monotonic() - t_start, 1)
        if summary["stopped"]:
            log(f"Restore stopped: {summary['files_restored']:,} of {len(files):,} file(s) restored into {folder}.")
        else:
            log(f"Restore finished: {summary['files_restored']:,} of {len(files):,} file(s), "
                f"{human(summary['bytes_restored'])}, {summary['md5_verified']:,} MD5 verified"
                + (f", {summary['md5_mismatches']:,} MD5 MISMATCH" if summary["md5_mismatches"] else "")
                + (f", {summary['files_failed']:,} failed" if summary["files_failed"] else "")
                + (f" ({summary['error']})" if summary["error"] else "") + ".")
        report("done")
        return summary
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        with contextlib.suppress(OSError):
            os.rmdir(folder)            # only if nothing at all was restored
        finish_tape(summary["ok"] and eject, log)


def _zeros_md5(n):
    h, z = hashlib.md5(), bytes(1 << 20)
    while n > 0:
        h.update(z[:min(n, len(z))])
        n -= len(z)
    return h.hexdigest()


def _write_join(folder, joins, name):
    lines = [f"Some files on {name} are split across tapes of the same BRU set.",
             "Restore the other part from its tape, put the parts side by side, then join them in Terminal:", ""]
    for target, idx, tot in joins:
        rel = os.path.relpath(target, folder)
        whole = re.sub(r"\.part\d+-of-\d+$", "", rel)
        other = "the next tape" if idx == 1 else "the previous tape" if tot == 2 else "the previous and next tapes"
        parts = " ".join(f'"{whole}.part{i}-of-{tot}"' for i in range(1, tot + 1))
        lines += [f"{rel}", f"    part {idx} of {tot} is here; the rest is on {other}.",
                  f"    cat {parts} > \"{whole}\"", ""]
    with open(_unique(os.path.join(folder, "JOIN.txt")), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
