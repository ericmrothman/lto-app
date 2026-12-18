"""BRU deep scan: read a whole BRU tape with `lto_read bru-scan` and ingest its NDJSON file list."""
import contextlib
import datetime as dt
import json
import os
import sys
import time
import unicodedata

from . import common
from .bruhdr import bru_tape_fields, parse_bru_any
from .common import DEFAULT_BUF, MIB, ScanError, now_iso, safe_name
from .db import bru_continuation_fields, ingest_rows
from .drive import SIGINT_MSG, attr_val, drive_lock, finish_tape, lto, mam_attrs, run_stream, sense_str, was_stopped


# --------------------------------------------------------------------------- #
# BRU deep scan NDJSON (written by `lto_read bru-scan`)
# --------------------------------------------------------------------------- #
def _epoch_iso(t):
    if not t or not 0 < t < 4102444800:
        return None
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def bru_entry_path(p):
    """BRU stores absolute paths ('/Volumes/x'); normalize to the catalog's '/a/b' form. '' = tape root."""
    p = unicodedata.normalize("NFC", p or "").strip()
    while p.startswith("./"):
        p = p[2:]
    p = "/" + p.strip("/")
    return "" if p == "/" else p


def iter_bru_ndjson(ndjson_path, stats):
    """Yield catalog rows from a bru-scan NDJSON file. Fills stats: archives, size mismatches, long paths.
    size_bytes is the measured payload (sum of data_len over the file's blocks); a file cut off by the
    end of the tape (truncated) keeps the header size instead, since its data continues elsewhere.
    A file continued from the previous tape (continued) has no header here: size_bytes is the bytes here."""
    stats.update({"archives": [], "mismatches": [], "mismatch_count": 0, "long_paths": 0, "truncated": 0,
                  "continued": 0})
    dirs, parents = set(), set()
    with open(ndjson_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            e = json.loads(line)
            if e.get("type") == "archive":
                stats["archives"].append(e)
                continue
            if e.get("type") != "entry":
                continue
            path = bru_entry_path(e.get("path"))
            if not path:
                continue                 # the archive's own root
            parent_dir, name = path.rsplit("/", 1)
            parent_dir = parent_dir or "/"
            is_dir = 1 if e.get("is_dir") else 0
            xattrs = []
            size = None
            if not is_dir:
                hsize, msize = e.get("header_size"), e.get("measured_bytes")
                if e.get("continued"):
                    size = msize
                    stats["continued"] += 1
                    xattrs.append(("bru.continued", f"starts on another tape (same archive); {msize} bytes here, "
                                                    f"from file block {e.get('file_blk')}"))
                    if e.get("truncated"):
                        stats["truncated"] += 1
                        xattrs.append(("bru.truncated", "continues on another tape"))
                elif e.get("truncated") and not (hsize and msize == hsize):
                    size = hsize
                    stats["truncated"] += 1
                    xattrs.append(("bru.truncated", f"continues on another tape; {msize} of {hsize} bytes here"))
                else:
                    size = msize
                    if hsize != msize:
                        stats["mismatch_count"] += 1
                        if len(stats["mismatches"]) < 20:
                            stats["mismatches"].append({"path": path, "header_size": hsize, "measured_bytes": msize})
            if e.get("long_path"):
                stats["long_paths"] += 1
                xattrs.append(("bru.long_path", "path cut at 128 bytes in the BRU header"))
            if is_dir:
                dirs.add(path)
            parents.add(parent_dir)
            yield {"path": path, "name": name, "parent_dir": parent_dir, "size_bytes": size,
                   "mtime": _epoch_iso(e.get("mtime")), "fileuid": f"{e.get('archive_idx', 0)}:{e.get('start_block')}",
                   "is_dir": is_dir, "start_block": e.get("start_block"), "xattrs": xattrs}
    # Folders whose own header is not on this tape (a continuation volume): add them so browsing works.
    missing = set()
    for p in parents:
        while p != "/" and p not in dirs and p not in missing:
            missing.add(p)
            p = p.rsplit("/", 1)[0] or "/"
    for p in sorted(missing):
        parent_dir, name = p.rsplit("/", 1)
        yield {"path": p, "name": name, "parent_dir": parent_dir or "/", "size_bytes": None, "mtime": None,
               "fileuid": None, "is_dir": 1, "start_block": None, "xattrs": []}


SPANNED_NOTE = "Deep scan: the last BRU archive runs past the end of this tape (spanned)."


def ingest_bru(conn, serial, ndjson_path, tape_fields, spanned=False):
    """Replace this tape's files from a bru-scan NDJSON file and mark it deep-scanned."""
    stats = {}
    fields = dict(tape_fields, format="bru", needs_deep_scan=0)
    row = conn.execute("SELECT label, notes FROM tapes WHERE tape_serial = ?", (serial,)).fetchone()

    def finish(c):
        label = next((a["label"] for a in stats["archives"] if a.get("label")), None)
        if label and not (row and row["label"]):
            c.execute("UPDATE tapes SET label = ? WHERE tape_serial = ?", (label, serial))
        if spanned:
            notes = (row["notes"] if row else None) or ""
            if SPANNED_NOTE not in notes:
                c.execute("UPDATE tapes SET notes = ? WHERE tape_serial = ?",
                          ((notes + "\n" if notes else "") + SPANNED_NOTE, serial))

    counts = ingest_rows(conn, serial, fields, iter_bru_ndjson(ndjson_path, stats), before_commit=finish)
    stats.update(counts)
    return stats


def bru_entries(ndjson_path, wanted):
    """(archive_idx, start_block) -> NDJSON entry for the wanted files (raw tape path and spanning flags)."""
    out = {}
    with open(ndjson_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"entry"' not in line:
                continue
            e = json.loads(line)
            k = (e.get("archive_idx", 0), e.get("start_block"))
            if k in wanted and not e.get("is_dir"):
                out[k] = e
    return out


def bru_entries_by_path(ndjson_path, wanted_paths, norm=lambda p: p):
    """norm(catalog path) -> [NDJSON file entries in tape order] for the wanted paths. For restoring
    from a mirror: a BRU tape can hold one path several times, so the k-th copy on the primary
    pairs with the k-th entry here."""
    out = {}
    with open(ndjson_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"entry"' not in line:
                continue
            e = json.loads(line)
            if e.get("type") != "entry" or e.get("is_dir"):
                continue
            p = bru_entry_path(e.get("path"))
            if not p:
                continue
            k = norm(p)
            if k in wanted_paths:
                out.setdefault(k, []).append(e)
    return out


# --------------------------------------------------------------------------- #
# Deep scan (BRU): read the whole tape with `lto_read bru-scan`
# --------------------------------------------------------------------------- #
def deep_progress(p, used_bytes):
    """bru-scan progress line -> UI/CLI dict with an approximate ETA. used_bytes comes from MAM and
    counts what is physically on tape (after drive compression), so percent and ETA are estimates."""
    done = p.get("bytes_read") or 0
    rate = (p.get("avg_mb_per_sec") or 0) * 1e6
    pct = eta = None
    if used_bytes and done < used_bytes:
        pct = min(99.0, 100.0 * done / used_bytes)
        eta = int((used_bytes - done) / rate) if rate > 0 else None
    return {"bytes_read": done, "used_bytes": used_bytes, "pct": pct, "mb_per_sec": p.get("mb_per_sec"),
            "files_found": p.get("files_found"), "dirs_found": p.get("dirs_found"), "archives": p.get("archives"),
            "gaps": p.get("gaps"), "elapsed_s": p.get("elapsed_s"), "eta_s": eta, "eta_approx": True,
            "last_path": p.get("last_path"), "archive_label": p.get("label") or None}


def _cli_progress(d):
    pct = f" (~{d['pct']:.0f}%)" if d.get("pct") is not None else ""
    eta = f", ~{d['eta_s'] // 3600}h {d['eta_s'] % 3600 // 60:02d}m left (approx)" if d.get("eta_s") is not None else ""
    print(f"\r  {(d['bytes_read'] or 0) / 1e9:,.1f} GB read{pct} · {d.get('mb_per_sec') or 0:.0f} MB/s · "
          f"{d.get('files_found') or 0:,} files{eta}   ", end="", file=sys.stderr, flush=True)


def deepscan(conn, eject=False, log=print, on_progress=None, on_start=None):
    """Catalog every file on the BRU tape in the drive by reading it end to end.
    on_start(proc)/on_start(None) brackets the bru-scan child so a caller can stop it (SIGTERM).
    Takes the drive lock (re-entrant, so callers already holding it are fine)."""
    with drive_lock():
        return _deepscan(conn, eject, log, on_progress, on_start)


def _deepscan(conn, eject, log, on_progress, on_start):
    tmpdir = common.ensure_index_dir() / ".tmp"
    tmpdir.mkdir(exist_ok=True)

    st = lto("status")
    if not st.get("ok") and st.get("_rc") == 3:
        raise ScanError(f"cannot open drive: {sense_str(st)}")
    state = (st.get("tur") or {}).get("state")
    if state != "ready":
        raise ScanError(f"drive not ready: {state} ({sense_str((st.get('tur') or {}).get('last'))})")

    a0 = mam_attrs(lto("mam", "--partition", 0))
    serial = attr_val(a0, 0x0401)
    if not serial:
        raise ScanError("no MAM medium serial (0x0401); scan the tape first")
    used = total = None
    if attr_val(a0, 0x0001) is not None and attr_val(a0, 0x0000) is not None:
        total = attr_val(a0, 0x0001) * MIB
        used = (attr_val(a0, 0x0001) - attr_val(a0, 0x0000)) * MIB

    lto("rewind", check=True)
    b0_path = tmpdir / "deepscan_block0.bin"
    b0 = lto("read-block", "--out", b0_path, "--bufsize", DEFAULT_BUF)
    data = b0_path.read_bytes() if b0_path.exists() else b""
    h = parse_bru_any(data) if b0.get("result") == "data" else None
    lto("rewind", check=True)
    if not h:
        raise ScanError(f"not a BRU tape (block 0: {b0.get('result')}); deep scan only reads BRU tapes")
    row = conn.execute("SELECT barcode, label FROM tapes_v WHERE tape_serial = ?", (serial,)).fetchone()
    name = (row and (row["barcode"] or row["label"])) or h["label"] or serial
    log(f"Deep scan started: {name}. Reading the whole tape; this takes a while.")

    base = safe_name(serial)
    partial = common.INDEX_DIR / f"{base}_bru.ndjson.partial"
    final = common.INDEX_DIR / f"{base}_bru.ndjson"
    longpaths = common.INDEX_DIR / f"{base}_longpaths.bin"
    success = False

    def on_event(msg):
        if msg.get("type") == "progress":
            d = deep_progress(msg, used)
            d.update(serial=serial, name=name)
            (on_progress or _cli_progress)(d)
    try:
        # Ctrl-C: the child got the same SIGINT; it finishes the in-flight READ and reports stopped.
        done = run_stream(common.LTO_READ, "bru-scan", "--out", partial, "--long-path-dump", longpaths,
                          on_event=on_event, on_start=on_start, sigint_msg=SIGINT_MSG)
        if on_progress is None:
            print(file=sys.stderr)
        stopped = was_stopped(done)
        summary = {"serial": serial, "name": name, "ok": False, "stopped": stopped, "scan": done,
                   "used_bytes": used, "total_bytes": total}
        if stopped:
            log("Deep scan stopped. Nothing was saved; the tape still needs a deep scan.")
            return summary
        if not done.get("ok"):
            err = done.get("error") or done.get("read_error") or sense_str(done.get("last")) or done.get("stop_reason")
            raise ScanError(f"deep scan failed after {(done.get('bytes_read') or 0) / 1e9:,.1f} GB: {err}")

        os.replace(partial, final)
        tf = bru_continuation_fields(conn, h, serial) if h.get("continuation") else bru_tape_fields(h)
        fields = {k: v for k, v in tf.items() if v and k != "label"}
        fields.update({"used_bytes": used, "total_bytes": total, "raw_xml_path": common.rel_to_catalog(final),
                       "scanned_at": now_iso()})
        if not row:
            fields["label"] = tf["label"] or None
        t0 = time.monotonic()
        stats = ingest_bru(conn, serial, final, fields, spanned=bool(done.get("spanned")))
        success = True
        mo = stats.get("mirror_of")
        if mo:
            log(f"Mirror of {mo['barcode'] or mo['label'] or mo['serial']}: same {stats['files']:,} files; "
                f"files not duplicated.")
        log(f"Deep scan read {(done.get('bytes_read') or 0) / 1e9:,.1f} GB in {(done.get('elapsed_s') or 0) / 60:.0f} min "
            f"({done.get('mb_per_sec') or 0:.0f} MB/s): {stats['files']:,} files, {stats['dirs']:,} folders, "
            f"{len(stats['archives'])} archive(s); ingested in {time.monotonic() - t0:.1f}s.")
        if done.get("gaps"):
            log(f"WARNING: {done['gaps']} gap(s) in the BRU block numbering; some files may be missing.")
        if stats["long_paths"]:
            log(f"WARNING: {stats['long_paths']} path(s) longer than 128 bytes were cut short "
                f"(raw headers saved to {base}_longpaths.bin).")
        if stats["mismatch_count"]:
            ex = stats["mismatches"][0]
            log(f"Size check: {stats['mismatch_count']} file(s) where the header size (0x1B8 + 0x278<<32) "
                f"differs from the measured bytes; catalog uses measured. First: {ex['path']} "
                f"header={ex['header_size']} measured={ex['measured_bytes']}")
        else:
            log("Size check: header size (0x1B8 + 0x278<<32) matched the measured bytes for every complete file.")
        if done.get("spanned"):
            log("This tape's last archive continues on another tape (spanned); noted on the tape.")
        summary.update(ok=True, files=stats["files"], dirs=stats["dirs"], file_bytes=stats["bytes"],
                       spanned=bool(done.get("spanned")), mismatches=stats["mismatch_count"],
                       label=next((a["label"] for a in stats["archives"] if a.get("label")), None),
                       ndjson=str(final), mirror_of=mo)
        (common.INDEX_DIR / f"{base}_bru_scan.json").write_text(json.dumps(
            {"finished_at": now_iso(), "scan": done, "archives": stats["archives"],
             "size_mismatches": stats["mismatches"], "mismatch_count": stats["mismatch_count"]}, indent=1))
        return summary
    finally:
        with contextlib.suppress(OSError):
            partial.unlink()
        with contextlib.suppress(OSError):
            if longpaths.stat().st_size == 0:
                longpaths.unlink()
        finish_tape(success and eject, log)
