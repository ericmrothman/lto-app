#!/usr/bin/env python3
"""LTO tape catalog: fast LTFS index ingest into SQLite + trigram search.

Read-only toward tapes: every drive command goes through bin/lto_read (one SCSI operation per
process), which can send only read commands. "Write" below means writing to the catalog.
Commands: scan, watch, deepscan, restore, search, tapes, show, remove, backfill.
Python 3.9 compatible (macOS /usr/bin/python3).

The library lives in lto/; this file is the CLI and re-exports every lto name, so
`import lto_catalog as cat` keeps working. Assigning a path here (cat.DB_PATH = ...)
repoints the whole package, which is how tests aim it at a scratch catalog.

Which catalog: --db, then $LTO_CATALOG_DB, then the app's current catalog (settings.json),
then catalog.db beside this file. Commands that write print "Catalog: <path>" first.
"""
import os
import argparse
import datetime as dt
import sys
import time
import types
from pathlib import Path

from lto import alerts, bru, bruhdr, common, db, drive, ltfs, queries
from lto import restore as _restore_mod
from lto import scan as _scan_mod
from lto.alerts import alert_names, gib, health_str, human
from lto.bru import deepscan
from lto.common import ScanError
from lto.db import (CatalogError, backfill_bru, conn_readonly, delete_tape, find_tape, open_db, search_files,
                    tape_mirrors)
from lto.drive import DriveBusy, DriveError, drive_lock, lto, sense_str
from lto.restore import norm_tape_path, restore
from lto.scan import scan, wait_for_removal

# Full re-export (private helpers included) so code and tests written against the old single file still work.
for _m in (common, alerts, bruhdr, drive, db, queries, ltfs, bru, _restore_mod, _scan_mod):
    globals().update({k: v for k, v in vars(_m).items()
                      if not k.startswith("__") and not isinstance(v, types.ModuleType)})
del _m

_PATHS = ("HERE", "LTO_READ", "DB_PATH", "INDEX_DIR", "DRIVE_LOCK_PATH")


class _CatalogModule(types.ModuleType):
    """cat.DB_PATH = x moves the index folder with it (common.set_catalog); the other paths pass through."""
    def __setattr__(self, name, value):
        if name == "DB_PATH":
            common.set_catalog(value)
            super().__setattr__("INDEX_DIR", common.INDEX_DIR)
        elif name in _PATHS:
            setattr(common, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _CatalogModule


# --------------------------------------------------------------------------- #
# Presentation
# --------------------------------------------------------------------------- #
def print_table(rows, headers):
    widths = [max(len(str(h)), *(len(str(r[i])) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    print("  ".join(str(h).ljust(w) for h, w in zip(headers, widths)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print("  ".join(str(c).ljust(w) for c, w in zip(r, widths)))


TOP_SQL = """
SELECT CASE WHEN instr(substr(path, 2), '/') > 0
            THEN substr(path, 2, instr(substr(path, 2), '/') - 1)
            ELSE '(files at root)' END AS top,
       COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS bytes
FROM files WHERE tape_serial = ? AND is_dir = 0
GROUP BY top ORDER BY bytes DESC
"""


def tape_name(row, serial=None):
    return (row and (row["barcode"] or row["label"])) or serial or (row and row["tape_serial"])


def mirror_info(conn, serial):
    """(primary serial, primary name) if this tape is a mirror, else (None, None)."""
    r = conn.execute("SELECT p.tape_serial, p.barcode, p.label FROM tapes t JOIN tapes_v p "
                     "ON p.tape_serial = t.mirror_of WHERE t.tape_serial = ?", (serial,)).fetchone()
    return (r["tape_serial"], tape_name(r)) if r else (None, None)


def print_scan_summary(conn, s):
    print(f"\n  Label:    {s.get('label') or '-'}")
    print(f"  Barcode:  {s.get('barcode') or '-'}    Serial: {s['serial']}    Format: {s['format']}")
    print(f"  Health:   {health_str(s)}")
    primary, pname = mirror_info(conn, s["serial"])
    if primary:
        print(f"  Mirror:   of {pname} — files not duplicated")
    if s["format"] == "ltfs":
        src = primary or s["serial"]
        n = conn.execute("SELECT COUNT(*) FROM files WHERE tape_serial = ? AND is_dir = 0", (src,)).fetchone()[0]
        print(f"  Files:    {n:,}  (index generation {s.get('index_generation')}"
              f"{', unchanged — skipped' if s.get('skipped') else ''})")
        tops = conn.execute(TOP_SQL, (src,)).fetchall()
        if tops:
            print("  Top-level folders:")
            for t in tops[:15]:
                print(f"    {human(t['bytes']):>10}  {t['n']:>8,} files  {t['top']}")
            if len(tops) > 15:
                print(f"    ... {len(tops) - 15} more")
    if s.get("warnings"):
        print(f"  Warnings: {len(s['warnings'])} (see {Path(s['meta_path']).name})")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
WRITES = {"scan", "watch", "deepscan", "restore", "remove", "backfill"}


class ReadOnlyCatalog(Exception):
    pass


def open_for_write(**kw):
    """The catalog for a command that writes to it: refuses a catalog opened read-only."""
    conn = open_db(**kw)
    if conn_readonly(conn):
        raise ReadOnlyCatalog(f"{common.DB_PATH} is read-only (locked file, or read-only folder or volume)")
    return conn


def cmd_scan(args):
    conn = open_for_write()
    print("Scanning tape in drive...")
    try:
        with drive_lock():
            s = scan(conn, box=args.box, notes=args.notes, eject=args.eject, force=args.force)
    except (ScanError, DriveError, DriveBusy) as e:
        print(f"SCAN FAILED: {e}", file=sys.stderr)
        return 1
    print_scan_summary(conn, s)
    return 0


def cmd_watch(args):
    conn = open_for_write()
    try:
        with drive_lock():
            return _watch(conn, args)
    except DriveBusy as e:
        print(f"WATCH FAILED: {e}", file=sys.stderr)
        return 1


def _watch(conn, args):
    print("Watch mode: insert a tape. Ctrl-C to stop.")
    try:
        while True:
            announced = False
            while True:
                w = lto("wait-ready", "--timeout", 60)
                s = w.get("state")
                if s == "ready":
                    break
                if s in ("cleaning_cartridge", "incompatible_medium"):
                    print(f"Drive reports {s} ({sense_str((w.get('tur') or {}).get('last'))}). Remove it.")
                    wait_for_removal()
                    continue
                if w.get("_rc") == 3 or s in ("error", None):
                    print(f"Drive error: {sense_str(w)}; retrying in 10s")
                    time.sleep(10)
                    continue
                if not announced:
                    print("Waiting for tape...")
                    announced = True
            print(f"\n=== Tape loaded ({dt.datetime.now():%H:%M:%S}) ===")
            ejected = False
            try:
                s = scan(conn, box=args.box, eject=args.eject)
                print_scan_summary(conn, s)
                ejected = args.eject
            except (ScanError, DriveError) as e:
                print(f"SCAN FAILED: {e}")
                ejected = args.eject     # scan() unloads in its finally block when --eject
            if ejected:
                print("Tape ejected. Remove it from the drive.")
            else:
                print("Done. Press the drive's eject button and remove the tape.")
            wait_for_removal()
            print("Tape removed. Ready for the next tape.")
    except KeyboardInterrupt:
        print("\nWatch stopped.")
        return 0


def cmd_search(args):
    conn = open_db()
    rows, _ = search_files(conn, args.query, tape=args.tape, limit=args.limit)
    if not rows:
        print("No matches.")
        return 1
    groups = {}
    for r in rows:
        groups.setdefault(r["tape_serial"], []).append(r)
    for serial, rs in groups.items():
        r0 = rs[0]
        print(f"\n== {r0['barcode'] or serial}  {r0['label'] or ''}  [box {r0['box'] or '-'}]  ({len(rs)} matches)")
        for r in rs:
            size = "<dir>" if r["is_dir"] else human(r["size_bytes"])
            print(f"   {size:>10}  {r['path']}")
    if len(rows) >= args.limit:
        print(f"\n(limit {args.limit} reached; use --limit to see more)")
    return 0


def cmd_tapes(args):
    conn = open_db()
    rows = conn.execute("""
        SELECT t.*, COALESCE(d.file_count, 0) AS nfiles, COALESCE(p.barcode, p.label, p.tape_serial) AS primary_name
        FROM tapes_v t
        LEFT JOIN dir_stats d ON d.tape_serial = COALESCE(t.mirror_of, t.tape_serial) AND d.path = '/'
        LEFT JOIN tapes_v p ON p.tape_serial = t.mirror_of
        ORDER BY t.sort_order, t.barcode, t.tape_serial""").fetchall()
    if not rows:
        print("No tapes cataloged yet.")
        return 0
    out = [(r["barcode"] or "-", (r["label"] or "-")[:40], r["format"] or "-",
            f"{gib(r['used_bytes'])}/{gib(r['total_bytes'])}", f"{r['nfiles']:,}",
            alert_names(r["tape_alert"]), r["box"] or "-",
            f"mirror of {r['primary_name']}" if r["mirror_of"] else
            "deep-scan" if r["needs_deep_scan"] else "") for r in rows]
    print_table(out, ["BARCODE", "LABEL", "FORMAT", "USED/TOTAL GiB", "FILES", "TAPEALERT", "BOX", ""])
    return 0


def cmd_show(args):
    conn = open_db()
    key = args.tape
    rows = find_tape(conn, key)
    if not rows:
        print(f"No tape matching {key!r}.")
        return 1
    if len(rows) > 1:
        print(f"{len(rows)} tapes match {key!r}; use the serial:")
        for r in rows:
            print(f"  {r['tape_serial']}  {r['barcode']}  {r['label']}")
        return 1
    t = rows[0]
    primary, pname = mirror_info(conn, t["tape_serial"])
    s = primary or t["tape_serial"]          # a mirror's files are its primary's
    n_files, n_dirs, total = conn.execute(
        "SELECT SUM(is_dir = 0), SUM(is_dir = 1), COALESCE(SUM(size_bytes), 0) FROM files WHERE tape_serial = ?",
        (s,)).fetchone()
    print(f"Barcode:      {t['barcode'] or '-'}")
    print(f"Label:        {t['label'] or '-'}")
    print(f"Serial:       {t['tape_serial']}")
    if primary:
        print(f"Mirror of:    {pname} ({primary}) — same files, not duplicated in the catalog")
    mirrors = tape_mirrors(conn, t["tape_serial"])
    if mirrors:
        names = [tape_name(conn.execute("SELECT barcode, label FROM tapes_v WHERE tape_serial = ?", (m,)).fetchone(), m)
                 for m in mirrors]
        print(f"Mirrors:      {', '.join(names)}")
    print(f"Format:       {t['format']}{'  (needs deep scan)' if t['needs_deep_scan'] else ''}")
    print(f"Volume UUID:  {t['volume_uuid'] or '-'}")
    print(f"VOL1 serial:  {t['vol1_serial'] or '-'}")
    print(f"Creator:      {t['creator'] or '-'}")
    print(f"Formatted:    {t['format_time'] or '-'}")
    print(f"Index gen:    {t['index_generation'] if t['index_generation'] is not None else '-'}")
    print(f"Health:       {health_str(dict(t))}")
    print(f"Box:          {t['box'] or '-'}")
    if t["notes"]:
        print(f"Notes:        {t['notes']}")
    print(f"Contents:     {n_files or 0:,} files, {n_dirs or 0:,} folders, {human(total)}")
    print(f"Raw index:    {t['raw_xml_path'] or '-'}")
    print(f"Raw metadata: {t['raw_meta_path'] or '-'}")
    print(f"Scanned:      {t['scanned_at']}")
    tops = conn.execute(TOP_SQL, (s,)).fetchall()
    if tops:
        print("\nTop-level folders:")
        print_table([(human(r["bytes"]), f"{r['n']:,}", r["top"]) for r in tops], ["SIZE", "FILES", "FOLDER"])
    keys = conn.execute("""SELECT x.key, COUNT(*) AS n FROM file_xattrs x JOIN files f ON f.id = x.file_id
                           WHERE f.tape_serial = ? GROUP BY x.key ORDER BY n DESC LIMIT 10""", (s,)).fetchall()
    if keys:
        print("\nExtended attribute keys (sample):")
        for k in keys:
            print(f"  {k['n']:>8,}  {k['key']}")
    return 0


def cmd_deepscan(args):
    conn = open_for_write()
    print("Deep scan: reading the whole BRU tape in the drive (about 1-3 hours; keep the Mac awake).")
    try:
        s = deepscan(conn, eject=args.eject)
    except (ScanError, DriveError, DriveBusy) as e:
        print(f"DEEP SCAN FAILED: {e}", file=sys.stderr)
        return 1
    if s.get("stopped"):
        return 130
    print(f"\n  {s['name']}: {s['files']:,} files, {s['dirs']:,} folders, {human(s['file_bytes'])}"
          f"{'  (spanned onto another tape)' if s.get('spanned') else ''}")
    mo = s.get("mirror_of")
    if mo:
        print(f"  Mirror of {mo['barcode'] or mo['label'] or mo['serial']} — files not duplicated")
    return 0


def cmd_restore(args):
    conn = open_for_write()
    rows = find_tape(conn, args.tape)
    if len(rows) != 1:
        print(f"No tape matching {args.tape!r}." if not rows else f"{len(rows)} tapes match {args.tape!r}; use the serial.",
              file=sys.stderr)
        return 1
    serial = rows[0]["tape_serial"]
    src = rows[0]["mirror_of"] or serial       # a mirror's files are its primary's; either cartridge restores
    items = [{"type": "tape"}] if args.all else []
    for p in args.path or []:
        p = norm_tape_path(p)
        is_file = conn.execute("SELECT 1 FROM files WHERE tape_serial = ? AND path = ? AND is_dir = 0",
                               (src, p)).fetchone()
        items.append({"type": "file" if is_file else "dir", "path": p})

    def cli_progress(d):
        if d.get("phase") not in ("restoring", "seeking"):
            return
        eta = f", ~{d['eta_s'] // 60}m left" if d.get("eta_s") is not None else ""
        print(f"\r  {d['files_done']:,}/{d['total_files']:,} files · {(d['bytes_done'] or 0) / 1e9:,.2f} of "
              f"{(d['total_bytes'] or 0) / 1e9:,.2f} GB · {d.get('mb_per_sec') or 0:.0f} MB/s · "
              f"{d['md5_verified']:,} MD5 verified{eta}   ", end="", file=sys.stderr, flush=True)

    try:
        s = restore(conn, serial, items, args.dest, eject=args.eject, on_progress=cli_progress)
    except (ScanError, DriveError, DriveBusy, OSError) as e:
        print(f"RESTORE FAILED: {e}", file=sys.stderr)
        return 1
    print(file=sys.stderr)
    print(f"  {s['files_restored']:,} file(s), {human(s['bytes_restored'])} -> {s['dest_folder']}")
    print(f"  MD5: {s['md5_verified']:,} verified, {s['md5_mismatches']:,} mismatched, {s['md5_missing']:,} without a hash")
    if s["files_failed"]:
        print(f"  {s['files_failed']:,} file(s) failed; see restore-report.txt")
    if s["stopped"]:
        return 130
    return 0 if s["ok"] else 1


def cmd_remove(args):
    conn = open_for_write()
    rows = find_tape(conn, args.tape)
    if len(rows) != 1:
        print(f"No tape matching {args.tape!r}." if not rows else f"{len(rows)} tapes match {args.tape!r}; use the serial:",
              file=sys.stderr)
        for r in rows:
            print(f"  {r['tape_serial']}  {r['barcode'] or '-'}  {r['label'] or ''}", file=sys.stderr)
        return 1
    t = rows[0]
    serial, name = t["tape_serial"], tape_name(t)
    primary, pname = mirror_info(conn, serial)
    mirrors = tape_mirrors(conn, serial)
    m1 = None
    if primary:
        what = f"It is a mirror of {pname}; the catalog's files stay with {pname}."
    elif mirrors:
        m1 = tape_name(conn.execute("SELECT barcode, label FROM tapes_v WHERE tape_serial = ?", (mirrors[0],)).fetchone(),
                       mirrors[0])
        what = f"Its mirror {m1} takes over the file list."
    else:
        n = (conn.execute("SELECT file_count FROM dir_stats WHERE tape_serial = ? AND path = '/'", (serial,)).fetchone()
             or [0])[0]
        what = f"{n:,} files leave the catalog."
    print(f"Remove {name} ({serial}) from the catalog? {what} Saved index is kept; the tape itself is untouched.")
    if not args.yes:
        if not sys.stdin.isatty():
            print("Not removed: confirm with --yes.", file=sys.stderr)
            return 1
        if input("Type yes to remove: ").strip().lower() != "yes":
            print("Not removed.")
            return 1
    try:
        with drive_lock(grace_s=2.0):        # not while a scan or restore is writing the catalog
            res = delete_tape(conn, serial)
    except (ScanError, DriveBusy) as e:
        print(f"REMOVE FAILED: {e}", file=sys.stderr)
        return 1
    print(f"Removed {name}." + (f" {m1} is now the main copy." if res["promoted"] else ""))
    if res["archived"]:
        print(f"Saved index files moved to {Path(res['archived'][0]).parent}/")
    return 0


def cmd_backfill(args):
    conn = open_for_write(backfill=False)  # run it here, with output, instead of silently in open_db
    n = backfill_bru(conn, log=print)
    print(f"Backfilled {n} BRU tape(s).")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="lto_catalog", description="LTO tape catalog (LTFS fast index)")
    p.add_argument("--db", metavar="PATH", help="the catalog file (default: the catalog open in LTO App)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("scan", help="catalog the tape currently in the drive")
    sp.add_argument("--box")
    sp.add_argument("--notes")
    sp.add_argument("--eject", action="store_true", help="unload when done (default: rewind)")
    sp.add_argument("--force", action="store_true", help="re-ingest even if this index generation is cataloged")
    sp.set_defaults(func=cmd_scan)
    sp = sub.add_parser("watch", help="conveyor-belt loop: wait, scan, (eject), wait for removal")
    sp.add_argument("--box")
    sp.add_argument("--eject", action="store_true")
    sp.set_defaults(func=cmd_watch)
    sp = sub.add_parser("search", help="trigram substring search over paths")
    sp.add_argument("query")
    sp.add_argument("--limit", type=int, default=100)
    sp.add_argument("--tape", help="restrict to a barcode, label or serial")
    sp.set_defaults(func=cmd_search)
    sp = sub.add_parser("tapes", help="list cataloged tapes")
    sp.set_defaults(func=cmd_tapes)
    sp = sub.add_parser("show", help="tape summary and folder breakdown")
    sp.add_argument("tape", metavar="barcode_or_label_or_serial")
    sp.set_defaults(func=cmd_show)
    sp = sub.add_parser("deepscan", help="read a whole BRU tape end to end and catalog every file")
    sp.add_argument("--eject", action="store_true", help="unload when done (default: rewind)")
    sp.set_defaults(func=cmd_deepscan)
    sp = sub.add_parser("restore", help="restore files from the tape in the drive into a new folder")
    sp.add_argument("tape", metavar="barcode_or_label_or_serial")
    sp.add_argument("--dest", required=True, help="folder to restore into (a dated subfolder is created)")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--path", action="append", help="file or folder path on the tape (repeatable)")
    g.add_argument("--all", action="store_true", help="every file on the tape")
    sp.add_argument("--eject", action="store_true", help="unload when done and OK (default: rewind)")
    sp.set_defaults(func=cmd_restore)
    sp = sub.add_parser("remove", help="remove a tape from the catalog (saved index files are kept)")
    sp.add_argument("tape", metavar="barcode_or_label_or_serial")
    sp.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    sp.set_defaults(func=cmd_remove)
    sp = sub.add_parser("backfill", help="re-parse saved BRU headers for tapes missing a label")
    sp.set_defaults(func=cmd_backfill)
    args = p.parse_args(argv)
    db = common.resolve_default_db(args.db)
    if db is None:
        print("No catalog. Pass --db <path to catalog.db>, or create or open a catalog in LTO App.",
              file=sys.stderr)
        return 2
    common.set_catalog(db)
    if args.cmd in WRITES:
        print(f"Catalog: {db}", file=sys.stderr)
    explicit = bool(args.db or os.environ.get("LTO_CATALOG_DB"))
    try:
        if not db.exists():
            if not (explicit and args.cmd in WRITES):
                print(f"No catalog at {db}.", file=sys.stderr)
                return 2
            open_db(create=True, backfill=False).close()     # asked for by name: start a new catalog there
            print(f"Created a new catalog: {db}", file=sys.stderr)
        return args.func(args)
    except (CatalogError, ReadOnlyCatalog) as e:
        print(f"Cannot use the catalog: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
