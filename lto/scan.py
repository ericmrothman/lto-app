"""Scan: identify the tape in the drive (MAM, block 0), catalog it, and the removal poll used by watch."""
import datetime as dt
import json
import time
import uuid
from pathlib import Path

from . import common
from .bruhdr import bru_tape_fields, is_bru_placeholder_label, parse_bru_any
from .common import DEFAULT_BUF, MIB, ScanError, clean_text, now_iso, safe_name
from .db import bru_continuation_fields, upsert_tape
from .drive import attr_val, drive_lock, finish_tape, lto, mam_attrs, sense_str, to_sqlite_int
from .ltfs import scan_ltfs


def scan(conn, box=None, notes=None, eject=False, force=False, log=print):
    with drive_lock():
        return _scan(conn, box, notes, eject, force, log)


def _scan(conn, box, notes, eject, force, log):
    box, notes = clean_text(box), clean_text(notes)
    tmpdir = common.ensure_index_dir() / ".tmp"
    tmpdir.mkdir(exist_ok=True)
    meta = {"started_at": now_iso(), "lto_read": {}, "warnings": [], "decisions": {}}

    def warn(m):
        meta["warnings"].append(m)
        log(f"  WARNING: {m}")

    st = lto("status")
    meta["lto_read"]["status"] = st
    if not st.get("ok") and st.get("_rc") == 3:
        raise ScanError(f"cannot open drive: {sense_str(st)}")
    state = (st.get("tur") or {}).get("state")
    if state != "ready":
        if state in ("no_medium", "cleaning_cartridge", "incompatible_medium"):
            raise ScanError(f"drive not ready: {state} ({sense_str((st.get('tur') or {}).get('last'))})")
        w = lto("wait-ready", "--timeout", 180)
        meta["lto_read"]["wait_ready"] = w
        if w.get("state") != "ready":
            raise ScanError(f"drive not ready: {w.get('state')}")

    summary = None
    try:
        summary = _scan_loaded(conn, meta, warn, log, box, notes, force, tmpdir)
        return summary
    finally:
        finish_tape(eject, lambda m: log("  " + m), record=meta["lto_read"], ensure_p0=True)
        meta["finished_at"] = now_iso()
        meta["outcome"] = "ok" if summary else "failed"
        out = Path(meta.get("meta_path") or (tmpdir / "last_failed_scan.json"))
        out.write_text(json.dumps(meta, indent=1, ensure_ascii=False))


def _scan_loaded(conn, meta, warn, log, box, notes, force, tmpdir):
    # 1. MAM, both partitions
    mam0 = lto("mam", "--partition", 0)
    mam1 = lto("mam", "--partition", 1)
    meta["lto_read"]["mam_p0"], meta["lto_read"]["mam_p1"] = mam0, mam1
    if not mam0.get("ok"):
        warn(f"MAM partition 0 unreadable: {sense_str(mam0)}")
    single_partition = False
    if not mam1.get("ok"):
        if mam1.get("sense") == "5/24/00":
            single_partition = True
            log("  partition 1: not present (5/24/00) — single-partition tape")
        else:
            warn(f"MAM partition 1 unreadable: {sense_str(mam1)}")
    a0, a1 = mam_attrs(mam0), mam_attrs(mam1)

    serial = attr_val(a0, 0x0401) or attr_val(a1, 0x0401)
    barcode = attr_val(a0, 0x0806) or None
    total = used = None
    caps = [(attr_val(a, 0x0001), attr_val(a, 0x0000)) for a in (a0, a1) if a]
    if caps and all(m is not None and r is not None for m, r in caps):
        total = sum(m for m, _ in caps) * MIB
        used = sum(m - r for m, r in caps) * MIB
    tape_alert = to_sqlite_int(attr_val(a0, 0x0002))
    load_count = attr_val(a0, 0x0003)
    enc_pos = attr_val(a0, 0x0224)
    mam_label = attr_val(a0, 0x0803)

    # 2. Rewind, ensure partition 0, read block 0
    rw = lto("rewind", check=True)
    meta["lto_read"]["rewind"] = rw
    if (rw.get("position") or {}).get("partition", 0) != 0:
        meta["lto_read"]["locate_p0"] = lto("locate", "--partition", 0, "--block", 0, check=True)
    b0_path = tmpdir / "block0.bin"
    b0 = lto("read-block", "--out", b0_path, "--bufsize", DEFAULT_BUF)
    meta["lto_read"]["block0"] = b0
    data = b0_path.read_bytes() if b0_path.exists() else b""
    meta["block0_hex"] = data[:1024].hex()

    fmt, vol1_serial, deep = "unknown", None, 1
    if b0.get("result") == "eod" or b0.get("sense") == "8/00/05":
        fmt, deep = "blank", 0
    elif b0.get("asc") == 0x74 or (enc_pos is not None and enc_pos != 0xFFFFFFFFFFFFFFFF and enc_pos == 0):
        fmt, deep = "encrypted", 0
    elif b0.get("result") == "data" and data[:4] == b"VOL1":
        vol1_serial = data[4:10].decode("ascii", "replace").strip() or None
        if data[24:28] == b"LTFS":
            fmt, deep = "ltfs", 0
    elif b0.get("result") == "data" and data[257:262] == b"ustar":
        fmt = "tar"
    elif b0.get("result") == "data" and parse_bru_any(data):
        fmt = "bru"     # header parsed below; file list still needs a deep scan
    elif not b0.get("ok"):
        warn(f"block 0 read failed: {sense_str(b0)}")
    if fmt != "ltfs" and enc_pos is not None and enc_pos != 0xFFFFFFFFFFFFFFFF:
        warn(f"MAM 0x0224 reports encrypted data starting at block {enc_pos}")
    meta["decisions"]["format"] = fmt
    log(f"  block 0: {b0.get('result')} {b0.get('bytes')} bytes -> format={fmt}")

    if not serial:
        serial = f"NOSERIAL-{dt.datetime.now().strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
        warn(f"no MAM medium serial (0x0401); using fallback id {serial}")
    base = f"{safe_name(serial)}_{safe_name(barcode or 'NOBARCODE')}"
    meta_path = common.INDEX_DIR / f"{base}.json"
    meta["meta_path"] = str(meta_path)
    fields = {"barcode": barcode, "vol1_serial": vol1_serial, "format": fmt, "needs_deep_scan": deep,
              "used_bytes": used, "total_bytes": total, "tape_alert": tape_alert, "load_count": load_count,
              "box": box, "notes": notes, "raw_meta_path": common.rel_to_catalog(meta_path),
              "scanned_at": now_iso(), "label": mam_label}
    summary = {"serial": serial, "barcode": barcode, "format": fmt, "meta_path": str(meta_path),
               "tape_alert": tape_alert, "load_count": load_count, "used_bytes": used,
               "total_bytes": total, "warnings": meta["warnings"], "skipped": False}

    if fmt != "ltfs":
        if data:
            b0_keep = common.INDEX_DIR / f"{base}_block0.bin"
            b0_keep.write_bytes(data)
            meta["block0_path"], meta["block0_bytes"] = common.rel_to_catalog(b0_keep), len(data)
        if fmt == "bru":
            h = parse_bru_any(data)
            meta["bru_header"] = h
            if h:
                if h.get("continuation"):
                    bf = bru_continuation_fields(conn, h, serial)
                    old = conn.execute("SELECT label FROM tapes WHERE tape_serial = ?", (serial,)).fetchone()
                    if mam_label or (old and not is_bru_placeholder_label(old["label"])):
                        bf["label"] = None          # keep a real label; only placeholders get replaced
                    log(f"  BRU continuation tape: volume {h['volume']} of the archive written {h['format_time']}")
                else:
                    bf = bru_tape_fields(h)
                fields.update({k: v for k, v in bf.items() if v})
                mam_label = bf["label"] or mam_label
                log(f"  BRU header: label={bf['label']!r} written={bf['format_time']} creator={bf['creator']!r}")
                # Same BRU tape already deep scanned (header written at the same time): keep its file list.
                row = conn.execute("SELECT format, needs_deep_scan, format_time FROM tapes WHERE tape_serial = ?",
                                   (serial,)).fetchone()
                if (not force and row and row["format"] == "bru" and not row["needs_deep_scan"]
                        and bf["format_time"] and row["format_time"] == bf["format_time"]):
                    log("  already deep scanned and unchanged since; keeping its file list (use --force to re-read)")
                    fields["needs_deep_scan"] = 0
                    summary["skipped"] = True
        conn.execute("BEGIN IMMEDIATE")
        upsert_tape(conn, serial, fields)
        conn.execute("COMMIT")
        summary["label"] = mam_label
        return summary
    return scan_ltfs(conn, meta=meta, warn=warn, log=log, force=force, tmpdir=tmpdir, serial=serial, base=base,
                     fields=fields, summary=summary, a0=a0, a1=a1, single_partition=single_partition,
                     mam_label=mam_label)


def wait_for_removal():
    while True:
        st = lto("status", "--timeout", 2)
        if (st.get("tur") or {}).get("state") == "no_medium":
            return
        time.sleep(3)
