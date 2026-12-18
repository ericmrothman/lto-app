"""catalog.db: schema and migrations, tape rows, file ingest, folder totals, mirrors, search."""
import collections
import contextlib
import datetime as dt
import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
import unicodedata
import urllib.parse
import uuid
from pathlib import Path

from . import common
from .bruhdr import bru_tape_fields, is_bru_placeholder_label, parse_bru_any
from .common import ScanError, clean_text, iso_epoch, safe_name

SCHEMA_VERSION = 7


SCHEMA = """
CREATE TABLE IF NOT EXISTS tapes (
    tape_serial      TEXT PRIMARY KEY,
    barcode          TEXT,
    vol1_serial      TEXT,
    label            TEXT,
    volume_uuid      TEXT,
    format           TEXT CHECK (format IN ('ltfs','tar','bru','encrypted','blank','unknown')),
    needs_deep_scan  INTEGER DEFAULT 0,
    creator          TEXT,
    format_time      TEXT,
    index_generation INTEGER,
    coherent         INTEGER,
    used_bytes       INTEGER,
    total_bytes      INTEGER,
    tape_alert       INTEGER,
    load_count       INTEGER,
    box              TEXT,
    notes            TEXT,
    raw_xml_path     TEXT,
    raw_meta_path    TEXT,
    scanned_at       TEXT
);
CREATE TABLE IF NOT EXISTS files (
    id          INTEGER PRIMARY KEY,
    tape_serial TEXT REFERENCES tapes(tape_serial) ON DELETE CASCADE,
    fileuid     TEXT,
    path        TEXT NOT NULL,
    name        TEXT NOT NULL,
    parent_dir  TEXT NOT NULL,
    size_bytes  INTEGER,
    mtime       TEXT,
    is_dir      INTEGER NOT NULL,
    start_block INTEGER,
    UNIQUE (tape_serial, fileuid)
);
CREATE INDEX IF NOT EXISTS files_dir ON files(parent_dir, tape_serial);
CREATE TABLE IF NOT EXISTS file_xattrs (
    file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
    key     TEXT NOT NULL,
    value   TEXT
);
CREATE INDEX IF NOT EXISTS file_xattrs_file ON file_xattrs(file_id);
CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(path, content='files', content_rowid='id',
                                                      tokenize='trigram', columnsize=0);
CREATE INDEX IF NOT EXISTS files_size ON files(size_bytes) WHERE is_dir = 0;
"""

# v2: recursive folder totals, so browsing never has to sum a subtree at read time.
# path is the folder's own path ('/' is the tape root); counts are recursive.
SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS dir_stats (
    tape_serial TEXT NOT NULL REFERENCES tapes(tape_serial) ON DELETE CASCADE,
    path        TEXT NOT NULL,
    total_bytes INTEGER NOT NULL,
    file_count  INTEGER NOT NULL,
    dir_count   INTEGER NOT NULL,
    PRIMARY KEY (tape_serial, path)
) WITHOUT ROWID;
"""

# v3: folder lookups lead with parent_dir so one folder can be merged across every tape.
# (tape_serial-only lookups are still covered by the UNIQUE (tape_serial, fileuid) index.)
SCHEMA_V3 = """
DROP INDEX IF EXISTS files_parent;
CREATE INDEX IF NOT EXISTS files_dir ON files(parent_dir, tape_serial);
CREATE INDEX IF NOT EXISTS dir_stats_path ON dir_stats(path);
"""

# v4: the user's own name for a tape, kept apart from what the tape says, plus a manual shelf order.
# Scans write tapes.barcode / tapes.label; only the UI writes user_barcode / user_label / sort_order.
# Every read goes through tapes_v, where barcode and label are the effective (user-or-tape) values.
SCHEMA_V4_COLS = (("user_barcode", "TEXT"), ("user_label", "TEXT"), ("sort_order", "INTEGER"))
TAPES_VIEW = """
DROP VIEW IF EXISTS tapes_v;
CREATE VIEW tapes_v AS SELECT
    tape_serial,
    COALESCE(user_barcode, barcode) AS barcode,
    COALESCE(user_label, label) AS label,
    barcode AS raw_barcode,
    label AS raw_label,
    user_barcode, user_label, sort_order,
    vol1_serial, volume_uuid, format, needs_deep_scan, creator, format_time, index_generation,
    coherent, used_bytes, total_bytes, tape_alert, load_count, box, notes, raw_xml_path,
    raw_meta_path, scanned_at, content_hash, mirror_of
FROM tapes;
"""

# v5: mirror tapes. A tape whose files are identical to another tape's (an A/B copy) keeps its own
# tape row (MAM, health, saved index) but no files rows: mirror_of names the primary that holds them.
# No ON DELETE action: the foreign key refuses to delete a primary that still has mirrors
# (delete_tape promotes one first).
SCHEMA_V5_COLS = (("content_hash", "TEXT"), ("mirror_of", "TEXT REFERENCES tapes(tape_serial)"))

# v7: purely physical. files_fts indexes path only (every name is the tail of its path) and reads it
# from files (external content), instead of keeping its own copy of every path and name; columnsize=0
# drops the per-row size table nothing uses (no bm25). detail=full stays: a term of 4+ characters is a
# phrase of trigrams. files_size serves the size sorts. Queries are unchanged, so a v6 catalog with
# files_fts(path, name) still answers every one of them (read-only exports open as they are).
# files_fts must be kept in step by hand: ingest_rows and delete_tape remove a tape's rows from it
# (the 'delete' command, while the files rows still hold the indexed text) before deleting from files.
SCHEMA_V7 = """
DROP TABLE IF EXISTS files_fts;
CREATE VIRTUAL TABLE files_fts USING fts5(path, content='files', content_rowid='id',
                                          tokenize='trigram', columnsize=0);
INSERT INTO files_fts(files_fts) VALUES('rebuild');
CREATE INDEX IF NOT EXISTS files_size ON files(size_bytes) WHERE is_dir = 0;
"""
FTS_DELETE_TAPE = ("INSERT INTO files_fts(files_fts, rowid, path) SELECT 'delete', id, path FROM files "
                   "WHERE tape_serial = ?")
FTS_INSERT_TAPE = "INSERT INTO files_fts (rowid, path) SELECT id, path FROM files WHERE tape_serial = ?"

# --------------------------------------------------------------------------- #
# Content hash: what makes two tapes mirrors
# --------------------------------------------------------------------------- #
# v1 left out .DS_Store and three root folders; v2 leaves out everything common.is_ignored_junk names, at
# any depth (the same rule restore uses to skip litter a mirror lacks), so a tape holding ._* or Icon\r files still
# matches a copy without them. Schema 6 rehashed every tape to v2.
HASH_VERSION = "v2"


def hash_tuple(path, size, mtime):
    """(path, size, whole seconds of mtime) - whole seconds so LTFS (ns) and BRU (s) compare."""
    ep = iso_epoch(mtime)
    return (path, size or 0, int(math.floor(ep)) if ep is not None else "")


def _sort_key(t):
    return (t[0], t[1], t[2] == "", t[2] if t[2] != "" else 0)    # never compares int with ''


def hash_of_tuples(tuples):
    """'v2:<sha256>' over the sorted tuples, or None when there are no files (empty tapes never match)."""
    if not tuples:
        return None
    h = hashlib.sha256()
    for t in sorted(tuples, key=_sort_key):
        h.update((json.dumps(t, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8", "surrogatepass"))
    return f"{HASH_VERSION}:{h.hexdigest()}"


def content_hash(rows):
    """Content hash of a tape's files. rows: mappings with path, name, is_dir, size_bytes, mtime."""
    return hash_of_tuples([hash_tuple(r["path"], r["size_bytes"], r["mtime"]) for r in rows
                           if not r["is_dir"] and not common.is_ignored_junk(r["path"])])


def tape_content_hash(conn, serial):
    return content_hash(conn.execute("SELECT path, name, is_dir, size_bytes, mtime FROM files "
                                     "WHERE tape_serial = ? AND is_dir = 0", (serial,)))


def _run_script(conn, sql):
    for stmt in sql.split(";"):
        if stmt.strip():
            conn.execute(stmt)


_BRU_BACKFILLED = False      # the silent BRU backfill runs once per process

APPLICATION_ID = 0x4C544F43  # 'LTOC' in the SQLite header: this file is an LTO catalog
META_SCHEMA = "CREATE TABLE IF NOT EXISTS catalog_meta (key TEXT PRIMARY KEY, value TEXT)"


class CatalogError(ValueError):
    """The file cannot be opened as a catalog: missing, not a catalog, or from a newer version."""


class CatalogConnection(sqlite3.Connection):
    readonly = False


def conn_readonly(conn):
    return getattr(conn, "readonly", False)


def _connect(target, uri=False):
    conn = sqlite3.connect(target, uri=uri, isolation_level=None,   # explicit BEGIN/COMMIT
                           timeout=30.0, check_same_thread=False, factory=CatalogConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _ro_uri(path, immutable=False):
    return "file:" + urllib.parse.quote(str(path)) + ("?immutable=1" if immutable else "?mode=ro")


def _inspect(path):
    """Look at an existing file read-only, without writing a byte: (application_id, user_version, has tapes).
    Raises CatalogError if it is not an SQLite database."""
    last = None
    for immutable in (False, True):      # immutable: a WAL file on a read-only volume with no -shm beside it
        try:
            c = sqlite3.connect(_ro_uri(path, immutable), uri=True, timeout=30.0)
        except sqlite3.Error as e:
            last = e
            continue
        try:
            app_id = c.execute("PRAGMA application_id").fetchone()[0]
            ver = c.execute("PRAGMA user_version").fetchone()[0]
            tapes = c.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tapes'").fetchone()
            return app_id, ver, bool(tapes)
        except sqlite3.DatabaseError as e:
            last = e
        finally:
            c.close()
    raise CatalogError(f"{Path(path).name} is not an LTO catalog database ({last})")


def _writable(path):
    """A WAL catalog needs to write the file and create -wal / -shm beside it."""
    return os.access(path, os.W_OK) and os.access(Path(path).parent, os.W_OK)


def open_db(path=None, backfill=True, create=False):
    """Open (and migrate) a catalog. Raises CatalogError instead of exiting, so a server thread survives.
    An existing file is checked before anything is written: it must carry our application_id or have
    a tapes table. A file this process cannot write opens read-only (conn_readonly(conn) is True).
    create=True makes a new, empty catalog when the file does not exist yet.
    backfill=False skips the silent once-per-process BRU backfill, for callers that run backfill_bru
    themselves (the `backfill` command, with output)."""
    path = Path(path or common.DB_PATH or "")
    if not str(path) or str(path) == ".":
        raise CatalogError("No catalog is open")
    if path.is_dir():
        raise CatalogError(f"{path} is a folder, not a catalog file")
    exists = path.exists() and path.stat().st_size > 0
    if not path.exists() and not create:
        raise CatalogError(f"No catalog at {path}")
    if exists:
        app_id, ver, has_tapes = _inspect(path)
        if app_id != APPLICATION_ID and not has_tapes:
            raise CatalogError("This file is not an LTO catalog database")
        if ver > SCHEMA_VERSION:
            raise CatalogError(f"{path.name} was made by a newer version of LTO App "
                               f"(schema {ver}; this one reads up to {SCHEMA_VERSION})")
        if not _writable(path):
            return _open_readonly(path, ver)
    try:
        conn = _connect(str(path))
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        _migrate(conn)
        _ensure_meta(conn)
    except sqlite3.OperationalError as e:
        if not exists:
            raise CatalogError(f"Cannot create a catalog at {path}: {e}")
        return _open_readonly(path, ver)
    global _BRU_BACKFILLED
    if backfill and not _BRU_BACKFILLED:
        _BRU_BACKFILLED = True
        try:
            backfill_bru(conn)
        except sqlite3.Error as e:
            print(f"BRU backfill skipped: {e}", file=sys.stderr)
    return conn


def open_reader(path):
    """A read-only connection for the server's reader pool: never writes, never migrates. Falls back to
    immutable exactly as _open_readonly does (a WAL catalog on a read-only volume with no -shm)."""
    last = None
    for immutable in (False, True):
        try:
            conn = _connect(_ro_uri(path, immutable), uri=True)
            conn.execute("PRAGMA query_only = 1")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA cache_size = -65536")          # 64 MiB of page cache per connection
            conn.execute("PRAGMA mmap_size = 1073741824")
            conn.execute("SELECT 1 FROM tapes LIMIT 1")
            conn.readonly = True
            return conn
        except sqlite3.Error as e:
            last = e
    raise CatalogError(f"Cannot open {Path(path).name} read-only: {last}")


def _open_readonly(path, ver):
    last = None
    if ver < 6:            # v7 changed storage only: a v6 copy on read-only media answers every query
        raise CatalogError(f"{path.name} is read-only and was made by an older version; "
                           f"copy it to a folder you can write to and open the copy")
    for immutable in (False, True):
        try:
            conn = _connect(_ro_uri(path, immutable), uri=True)
            conn.execute("SELECT 1 FROM tapes LIMIT 1")
            conn.readonly = True
            return conn
        except sqlite3.Error as e:
            last = e
    raise CatalogError(f"Cannot open {path.name} read-only: {last}")


def _migrate(conn):
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    if ver >= SCHEMA_VERSION:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        ver = start_ver = conn.execute("PRAGMA user_version").fetchone()[0]   # another process may have migrated
        if ver >= SCHEMA_VERSION:
            conn.execute("COMMIT")
            return
        if 1 <= ver < 7 and conn.execute("SELECT 1 FROM files LIMIT 1").fetchone():
            print(f"Upgrading catalog to schema {SCHEMA_VERSION}…", file=sys.stderr, flush=True)
        if ver < 1:
            conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            _run_script(conn, SCHEMA)
        if ver < 2:
            _run_script(conn, SCHEMA_V2)
            for (serial,) in conn.execute("SELECT tape_serial FROM tapes").fetchall():
                rebuild_dir_stats(conn, serial)
        if ver < 3:
            _run_script(conn, SCHEMA_V3)
        have = {r[1] for r in conn.execute("PRAGMA table_info(tapes)")}
        if ver < 4:
            for col, typ in SCHEMA_V4_COLS:
                if col not in have:
                    conn.execute(f"ALTER TABLE tapes ADD COLUMN {col} {typ}")
            order = conn.execute("SELECT tape_serial FROM tapes ORDER BY barcode, tape_serial").fetchall()
            conn.executemany("UPDATE tapes SET sort_order = ? WHERE tape_serial = ?",
                             [(i, r[0]) for i, r in enumerate(order, 1)])
        if ver < 5:
            for col, typ in SCHEMA_V5_COLS:
                if col not in have:
                    conn.execute(f"ALTER TABLE tapes ADD COLUMN {col} {typ}")
            # Backfill every tape's hash; link nothing (existing tapes stay as they are).
            for (serial,) in conn.execute("SELECT tape_serial FROM tapes").fetchall():
                conn.execute("UPDATE tapes SET content_hash = ? WHERE tape_serial = ?",
                             (tape_content_hash(conn, serial), serial))
        if 5 <= ver < 6:
            # v1 -> v2 hashes. Primaries from their files; a mirror has no files rows and was v1-equal to its
            # primary, so it is v2-equal too: it takes the primary's new hash. Links stay exactly as they
            # are: tapes that only now hash alike are linked by their next scan, never here.
            for (serial,) in conn.execute("SELECT tape_serial FROM tapes WHERE mirror_of IS NULL").fetchall():
                conn.execute("UPDATE tapes SET content_hash = ? WHERE tape_serial = ?",
                             (tape_content_hash(conn, serial), serial))
            conn.execute("UPDATE tapes SET content_hash = (SELECT p.content_hash FROM tapes p "
                         "WHERE p.tape_serial = tapes.mirror_of) WHERE mirror_of IS NOT NULL")
        if 1 <= ver < 7:        # a fresh catalog (ver 0) already got the v7 tables from SCHEMA
            _run_script(conn, SCHEMA_V7)
        _run_script(conn, TAPES_VIEW)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if 1 <= start_ver < 7:
        # The FTS rebuild wrote hundreds of MB to the -wal, and a WAL file never shrinks on its own.
        with contextlib.suppress(sqlite3.Error):
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _ensure_meta(conn):
    """Stamp the application_id and give the catalog its own id, once. The id scopes things the UI keeps
    per catalog (the restore queue holds file ids, which mean different files in another catalog)."""
    if catalog_uuid(conn) and conn.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        conn.execute(META_SCHEMA)
        conn.execute("INSERT OR IGNORE INTO catalog_meta (key, value) VALUES ('catalog_uuid', ?)", (uuid.uuid4().hex,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def catalog_uuid(conn):
    try:
        r = conn.execute("SELECT value FROM catalog_meta WHERE key = 'catalog_uuid'").fetchone()
    except sqlite3.OperationalError:          # no catalog_meta yet (an older catalog opened read-only)
        return None
    return r[0] if r else None


# --------------------------------------------------------------------------- #
# Export: a consistent single-file copy (optionally with the tape indexes) for someone else
# --------------------------------------------------------------------------- #
def tape_index_files(conn):
    """Catalog-relative paths of every index file the tapes rows need to browse and restore:
    saved index (LTFS XML / BRU NDJSON), scan metadata, and the block 0 the metadata points at."""
    out = set()
    for xml_rel, meta_rel in conn.execute("SELECT raw_xml_path, raw_meta_path FROM tapes"):
        for rel in (xml_rel, meta_rel):
            if rel and _inside_catalog(rel):
                out.add(rel)
        if meta_rel and _inside_catalog(meta_rel):
            b0 = _block0_file(common.resolve_in_catalog(meta_rel))
            if b0 is not None and common.catalog_root() in b0.parents:
                out.add(common.rel_to_catalog(b0))
    return sorted(out)


def _inside_catalog(rel):
    p = Path(rel)
    return not p.is_absolute() and ".." not in p.parts


def export_catalog(conn, dest_path, include_indexes=False, on_progress=None):
    """Write a copy of the open catalog for someone else, with its own catalog id.
    include_indexes=False: dest_path is one .db file (browse and search only).
    include_indexes=True: dest_path is a new folder holding catalog.db and indexes/ (browse, search, restore).
    The copy is built beside its destination as *.partial and renamed into place at the end.
    Returns {"dest", "size_bytes", "catalog_id", "index_files"}."""
    dest = Path(dest_path).expanduser().absolute()
    live = common.DB_PATH.resolve()
    progress = on_progress or (lambda d: None)
    if include_indexes:
        if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
            raise CatalogError(f"{dest.name} already exists; choose a new folder name")
        work = dest.with_name(dest.name + ".partial")
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True)
        db_file = work / "catalog.db"
    else:
        if dest.suffix.lower() != ".db":
            dest = dest.with_name(dest.name + ".db")
        if dest.resolve() == live:
            raise CatalogError("That is the open catalog itself; choose another name")
        if dest.is_dir():
            raise CatalogError(f"{dest.name} is a folder; choose a file name")
        for side in ("-wal", "-shm"):
            if Path(str(dest) + side).exists():
                raise CatalogError(f"{dest.name} looks open in another app; choose another name")
        work = dest.with_name(dest.name + ".partial")
        if work.exists():
            work.unlink()
        db_file = work
    try:
        progress({"phase": "database"})
        conn.execute("VACUUM INTO ?", (str(db_file),))
        new_id = uuid.uuid4().hex
        c = sqlite3.connect(str(db_file), isolation_level=None)
        try:
            c.execute("PRAGMA journal_mode = DELETE")     # one plain file, fine on read-only media
            c.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            c.execute(META_SCHEMA)
            c.execute("INSERT OR REPLACE INTO catalog_meta (key, value) VALUES ('catalog_uuid', ?)", (new_id,))
        finally:
            c.close()
        copied = 0
        if include_indexes:
            rels = [r for r in tape_index_files(conn) if common.resolve_in_catalog(r).is_file()]
            total = sum(common.resolve_in_catalog(r).stat().st_size for r in rels)
            done = 0
            for rel in rels:
                src, out = common.resolve_in_catalog(rel), work / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, out)
                done += src.stat().st_size
                copied += 1
                progress({"phase": "indexes", "files_done": copied, "files": len(rels),
                          "bytes_done": done, "bytes": total})
            if dest.exists():
                dest.rmdir()                               # the empty folder a save panel may have made
        os.replace(work, dest)
    except BaseException:
        if work.is_dir():
            shutil.rmtree(work, ignore_errors=True)
        elif work.exists():
            work.unlink()
        raise
    size = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file()) if dest.is_dir() else dest.stat().st_size
    return {"dest": str(dest), "size_bytes": size, "catalog_id": new_id, "index_files": copied}


def rebuild_dir_stats(conn, serial):
    """Recompute recursive folder totals for one tape from its files rows.
    Caller owns the transaction. Never touches files.size_bytes."""
    stats = {"/": [0, 0, 0]}      # path -> [total_bytes, file_count, dir_count]
    rows = conn.execute("SELECT path, parent_dir, is_dir, size_bytes FROM files WHERE tape_serial = ?", (serial,))
    for path, parent, is_dir, size in rows:
        if is_dir:
            stats.setdefault(path, [0, 0, 0])
        # walk parent_dir and all its ancestors up to '/'
        d = parent or "/"
        while True:
            st = stats.setdefault(d, [0, 0, 0])
            if is_dir:
                st[2] += 1
            else:
                st[0] += size or 0
                st[1] += 1
            if d == "/":
                break
            d = d.rsplit("/", 1)[0] or "/"
    conn.execute("DELETE FROM dir_stats WHERE tape_serial = ?", (serial,))
    conn.executemany("INSERT INTO dir_stats (tape_serial, path, total_bytes, file_count, dir_count) "
                     "VALUES (?, ?, ?, ?, ?)", [(serial, p, b, f, n) for p, (b, f, n) in stats.items()])
    return stats["/"]


class TapeConflict(ValueError):
    """A rename would give two tapes the same barcode."""


def update_tape_meta(conn, serial, **fields):
    """Explicit edit of box/notes/barcode/label. An empty value means 'clear it' (-> NULL).
    barcode/label set the user's name; empty, or equal to what the tape says, resets to the tape's own."""
    cols = [c for c in ("box", "notes", "barcode", "label") if c in fields]
    if not cols:
        return False
    conn.execute("BEGIN IMMEDIATE")
    try:
        raw = conn.execute("SELECT barcode, label FROM tapes WHERE tape_serial = ?", (serial,)).fetchone()
        if raw is None:
            conn.execute("ROLLBACK")
            return False
        sets = {c: clean_text(fields[c]) for c in ("box", "notes") if c in fields}
        for c in ("barcode", "label"):
            if c not in fields:
                continue
            v = clean_text(fields[c])
            if v == raw[c]:
                v = None
            if c == "barcode" and v is not None:
                other = conn.execute("SELECT tape_serial FROM tapes_v WHERE barcode = ? COLLATE NOCASE "
                                     "AND tape_serial != ? LIMIT 1", (v, serial)).fetchone()
                if other:
                    raise TapeConflict(f"barcode {v} is already used by tape {other[0]}")
            sets["user_" + c] = v
        conn.execute(f"UPDATE tapes SET {', '.join(c + ' = ?' for c in sets)} WHERE tape_serial = ?",
                     list(sets.values()) + [serial])
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return True


def set_tape_order(conn, order):
    """Manual shelf order. `order` lists serials first-to-last; tapes it leaves out keep their
    relative order after the listed ones. Raises ValueError on unknown or repeated serials."""
    if not isinstance(order, list) or not order or not all(isinstance(s, str) for s in order):
        raise ValueError("order must be a non-empty list of tape serials")
    if len(set(order)) != len(order):
        raise ValueError("order lists a tape more than once")
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = [r[0] for r in conn.execute("SELECT tape_serial FROM tapes ORDER BY sort_order, barcode, tape_serial")]
        known = set(current)
        unknown = [s for s in order if s not in known]
        if unknown:
            raise ValueError(f"unknown tape serial {unknown[0]}")
        listed = set(order)
        full = order + [s for s in current if s not in listed]
        conn.executemany("UPDATE tapes SET sort_order = ? WHERE tape_serial = ?",
                         [(i, s) for i, s in enumerate(full, 1)])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return full


TAPE_COLS = ["barcode", "vol1_serial", "label", "volume_uuid", "format", "needs_deep_scan",
             "creator", "format_time", "index_generation", "coherent", "used_bytes",
             "total_bytes", "tape_alert", "load_count", "box", "notes", "raw_xml_path",
             "raw_meta_path", "scanned_at"]
KEEP_IF_NULL = {"box", "notes", "raw_xml_path", "label", "volume_uuid", "creator",
                "format_time", "index_generation", "vol1_serial"}


def upsert_tape(conn, serial, fields):
    """INSERT .. ON CONFLICT DO UPDATE (never INSERT OR REPLACE: that would cascade-delete files)."""
    fields = dict(fields)
    for c in ("box", "notes"):
        if c in fields:
            fields[c] = clean_text(fields[c])
    cols = [c for c in TAPE_COLS if c in fields]
    if not cols:        # nothing to write: just make sure the row exists
        conn.execute("INSERT INTO tapes (tape_serial, sort_order) VALUES "
                     "(?, (SELECT COALESCE(MAX(sort_order), 0) + 1 FROM tapes)) "
                     "ON CONFLICT(tape_serial) DO NOTHING", (serial,))
        return
    sets = ", ".join(
        f"{c} = COALESCE(excluded.{c}, tapes.{c})" if c in KEEP_IF_NULL else f"{c} = excluded.{c}"
        for c in cols)
    # sort_order is set on INSERT only; the UPDATE branch (a re-scan) never names sort_order,
    # user_barcode or user_label, so the user's names and shelf position survive every scan.
    conn.execute(
        f"INSERT INTO tapes (tape_serial, {', '.join(cols)}, sort_order) VALUES (?{', ?' * len(cols)}, "
        f"(SELECT COALESCE(MAX(sort_order), 0) + 1 FROM tapes)) "
        f"ON CONFLICT(tape_serial) DO UPDATE SET {sets}",
        [serial] + [fields[c] for c in cols])


class _Tx:
    """BEGIN IMMEDIATE at top level, a SAVEPOINT when the caller already holds a transaction,
    so ingest_rows can run on its own or nested inside delete_tape / another ingest."""
    _n = 0

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.top = not self.conn.in_transaction
        _Tx._n += 1
        self.name = f"tx{_Tx._n}"
        self.conn.execute("BEGIN IMMEDIATE" if self.top else f"SAVEPOINT {self.name}")
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.execute("COMMIT" if self.top else f"RELEASE {self.name}")
        elif self.top:
            self.conn.execute("ROLLBACK")
        else:
            self.conn.execute(f"ROLLBACK TO {self.name}")
            self.conn.execute(f"RELEASE {self.name}")
        return False


def ingest_rows(conn, serial, tape_fields, rows, before_commit=None):
    """Shared core for every index source (LTFS XML, BRU deep scan).
    Replaces all files for this tape from an iterable of row dicts (path, name, parent_dir,
    size_bytes, mtime, fileuid, is_dir, start_block, xattrs) and rebuilds files_fts and
    dir_stats, all inside one transaction (nested as a savepoint if one is open).
    before_commit(conn) runs last, inside it.

    Mirrors: if the files hash the same as another primary tape P, the new rows are rolled back
    and this tape is linked to P (mirror_of = P) instead, so no file is stored twice. The returned
    counts then describe P's files and carry mirror_of = {serial, barcode, label}."""
    with _Tx(conn):
        upsert_tape(conn, serial, tape_fields)
        my_mirrors = conn.execute("SELECT tape_serial, content_hash FROM tapes WHERE mirror_of = ? "
                                  "ORDER BY sort_order, tape_serial", (serial,)).fetchall()
        conn.execute(FTS_DELETE_TAPE, (serial,))            # while files still holds the indexed paths
        conn.execute("DELETE FROM files WHERE tape_serial = ?", (serial,))   # cascades to file_xattrs
        conn.execute("DELETE FROM dir_stats WHERE tape_serial = ?", (serial,))
        conn.execute("SAVEPOINT ingest_files")
        seen = set()
        tuples = []
        counts = {"files": 0, "dirs": 0, "bytes": 0, "xattrs": 0, "mirror_of": None}
        ins = ("INSERT INTO files (tape_serial, fileuid, path, name, parent_dir, size_bytes, mtime, is_dir, start_block) "
               "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)")
        cur = conn.cursor()
        try:
            for r in rows:
                uid = r["fileuid"]
                if uid is not None and uid in seen:
                    uid = None      # malformed index: keep the row, drop the duplicate uid
                elif uid is not None:
                    seen.add(uid)
                cur.execute(ins, (serial, uid, r["path"], r["name"], r["parent_dir"], r["size_bytes"],
                                  r["mtime"], r["is_dir"], r["start_block"]))
                if r["xattrs"]:
                    fid = cur.lastrowid
                    cur.executemany("INSERT INTO file_xattrs (file_id, key, value) VALUES (?, ?, ?)",
                                    [(fid, k, v) for k, v in r["xattrs"]])
                    counts["xattrs"] += len(r["xattrs"])
                if r["is_dir"]:
                    counts["dirs"] += 1
                else:
                    counts["files"] += 1
                    counts["bytes"] += r["size_bytes"] or 0
                    if not common.is_ignored_junk(r["path"]):
                        tuples.append(hash_tuple(r["path"], r["size_bytes"], r["mtime"]))
        except BaseException:
            conn.execute("ROLLBACK TO ingest_files")
            conn.execute("RELEASE ingest_files")
            raise
        h = hash_of_tuples(tuples)
        p = h and conn.execute("SELECT tape_serial, barcode, label FROM tapes_v WHERE tape_serial != ? AND "
                               "mirror_of IS NULL AND content_hash = ? ORDER BY sort_order, tape_serial LIMIT 1",
                               (serial, h)).fetchone()
        if p:
            conn.execute("ROLLBACK TO ingest_files")      # undo this tape's rows: P already holds them
            conn.execute("RELEASE ingest_files")
            conn.execute("UPDATE tapes SET mirror_of = ?, content_hash = ?, needs_deep_scan = 0 WHERE tape_serial = ?",
                         (p["tape_serial"], h, serial))
            st = conn.execute("SELECT total_bytes, file_count, dir_count FROM dir_stats "
                              "WHERE tape_serial = ? AND path = '/'", (p["tape_serial"],)).fetchone()
            counts.update(files=st["file_count"] if st else 0, dirs=st["dir_count"] if st else 0,
                          bytes=st["total_bytes"] if st else 0, xattrs=0,
                          mirror_of={"serial": p["tape_serial"], "barcode": p["barcode"], "label": p["label"]})
            target = p["tape_serial"]
        else:
            conn.execute("RELEASE ingest_files")
            conn.execute(FTS_INSERT_TAPE, (serial,))
            rebuild_dir_stats(conn, serial)
            conn.execute("UPDATE tapes SET mirror_of = NULL, content_hash = ? WHERE tape_serial = ?", (h, serial))
            target = serial
        # This tape's own mirrors: still identical -> follow it (no chains); changed -> back to their own index.
        for m in my_mirrors:
            if m["content_hash"] == h and h is not None:
                conn.execute("UPDATE tapes SET mirror_of = ? WHERE tape_serial = ?", (target, m["tape_serial"]))
            else:
                reingest_saved(conn, m["tape_serial"])
        if before_commit:
            before_commit(conn)
    return counts


def reingest_saved(conn, serial):
    """Re-ingest a tape from its saved index (LTFS XML or BRU NDJSON), as a primary unless it matches
    another tape. Used when a mirror's primary changes or is removed. Without a saved index the tape
    is unlinked and flagged for a fresh scan. Returns ingest counts, or None if it had no index."""
    from .bru import ingest_bru            # late: ltfs and bru import this module
    from .ltfs import ingest_index
    t = conn.execute("SELECT format, raw_xml_path FROM tapes WHERE tape_serial = ?", (serial,)).fetchone()
    path = saved_index(t)
    if path is None:
        with _Tx(conn):
            conn.execute("UPDATE tapes SET mirror_of = NULL, content_hash = NULL, index_generation = NULL, "
                         "needs_deep_scan = CASE WHEN format = 'bru' THEN 1 ELSE needs_deep_scan END "
                         "WHERE tape_serial = ?", (serial,))
        return None
    if t["format"] == "bru":
        return ingest_bru(conn, serial, path, {})
    return ingest_index(conn, serial, path, {})


def saved_index(t):
    """Absolute path of a tape row's saved index (LTFS XML / BRU NDJSON) if it exists, else None."""
    if not t or t["format"] not in ("ltfs", "bru") or not t["raw_xml_path"]:
        return None
    p = common.resolve_in_catalog(t["raw_xml_path"])
    return p if p.exists() else None


def tape_mirrors(conn, serial):
    """Serials of the mirrors of a primary, oldest first."""
    return [r[0] for r in conn.execute("SELECT tape_serial FROM tapes WHERE mirror_of = ? "
                                       "ORDER BY sort_order, scanned_at, tape_serial", (serial,))]


def delete_tape(conn, serial, archive_indexes=True):
    """Remove a tape from the catalog. The tape's saved index files move to indexes/.removed/<stamp>/
    (never deleted). A primary with mirrors first hands its files to its oldest mirror, re-ingested
    from that mirror's own saved index; the other mirrors follow it. Returns {"removed", "promoted",
    "archived"}, or None if there is no such tape. Raises ScanError if the mirror's index is missing."""
    t = conn.execute("SELECT tape_serial FROM tapes WHERE tape_serial = ?", (serial,)).fetchone()
    if not t:
        return None
    mirrors = tape_mirrors(conn, serial)
    promoted = None
    if mirrors:
        promoted = mirrors[0]
        m1 = conn.execute("SELECT barcode, label, format, raw_xml_path FROM tapes_v WHERE tape_serial = ?",
                          (promoted,)).fetchone()
        if saved_index(m1) is None:
            raise ScanError(f"cannot remove {serial}: its mirror {m1['barcode'] or promoted} has no saved index "
                            f"to take over the file list; scan that tape first")
    with _Tx(conn):
        if promoted:
            # Hide this tape from the match so the mirror becomes a primary in its own right.
            conn.execute("UPDATE tapes SET content_hash = NULL WHERE tape_serial = ?", (serial,))
            conn.execute("UPDATE tapes SET mirror_of = NULL WHERE tape_serial = ?", (promoted,))
            reingest_saved(conn, promoted)
            new_primary = conn.execute("SELECT COALESCE(mirror_of, tape_serial) FROM tapes WHERE tape_serial = ?",
                                       (promoted,)).fetchone()[0]
            conn.execute("UPDATE tapes SET mirror_of = ? WHERE mirror_of = ?", (new_primary, serial))
        conn.execute(FTS_DELETE_TAPE, (serial,))            # before the cascade empties files
        conn.execute("DELETE FROM tapes WHERE tape_serial = ?", (serial,))   # files, xattrs, dir_stats cascade
    archived = archive_tape_files(conn, serial) if archive_indexes else []
    return {"removed": serial, "promoted": promoted, "archived": archived}


def archive_tape_files(conn, serial):
    """Move indexes/<serial>_* (saved index, metadata, block 0) to indexes/.removed/<stamp>/,
    leaving any file another tape row still points at."""
    keep = set()
    for a, b in conn.execute("SELECT raw_xml_path, raw_meta_path FROM tapes"):
        keep.update(str(common.resolve_in_catalog(x)) for x in (a, b) if x)
    if not common.INDEX_DIR.is_dir():
        return []
    files = [p for p in common.INDEX_DIR.glob(f"{safe_name(serial)}_*") if p.is_file() and str(p) not in keep]
    if not files:
        return []
    dest = common.INDEX_DIR / ".removed" / f"{dt.datetime.now():%Y-%m-%d_%H%M%S}_{safe_name(serial)}"
    dest.mkdir(parents=True, exist_ok=True)
    out = []
    for p in files:
        p.rename(dest / p.name)
        out.append(common.rel_to_catalog(dest / p.name))
    return out


def bru_continuation_fields(conn, h, serial):
    """Label/creator for a continuation volume, borrowed from the first tape of the same archive
    (same BRU write time) when it is in the catalog."""
    vol = h.get("volume") or 2
    for label, creator in conn.execute(
            "SELECT label, creator FROM tapes WHERE format = 'bru' AND format_time = ? AND tape_serial != ? "
            "ORDER BY tape_serial", (h["format_time"], serial)):
        if not is_bru_placeholder_label(label):
            return {"label": f"{label} (vol {vol})", "format_time": h["format_time"],
                    "creator": creator or h["creator"]}
    return {"label": f"BRU continuation (vol {vol})", "format_time": h["format_time"], "creator": h["creator"]}


def _block0_file(meta_file):
    """The saved block 0 a scan's metadata points at. It is saved beside the metadata, so look there
    first: older scans stored an absolute path into the code folder, which a moved or copied catalog
    must not follow."""
    try:
        b0 = json.loads(Path(meta_file).read_text()).get("block0_path")
    except (OSError, ValueError):
        return None
    if not b0:
        return None
    for p in (Path(meta_file).parent / Path(b0).name, common.resolve_in_catalog(b0)):
        if p.is_file():
            return p
    return None


def _read_meta_block0(meta_rel):
    meta_file = common.resolve_in_catalog(meta_rel)
    meta = json.loads(meta_file.read_text())
    b0 = _block0_file(meta_file)
    if b0 is not None:
        return b0.read_bytes()
    return bytes.fromhex(meta.get("block0_hex") or "")


def backfill_bru(conn, log=None):
    """Re-parse saved block 0s: fill label/format_time/creator for BRU tapes scanned before the header
    parser existed, recognize continuation volumes once filed as 'unknown', and re-resolve continuation
    tapes still carrying a placeholder label (their first tape may have been cataloged since)."""
    rows = conn.execute("SELECT tape_serial, format, label, raw_meta_path FROM tapes "
                        "WHERE format IN ('bru', 'unknown') AND raw_meta_path IS NOT NULL").fetchall()
    found = []
    for serial, fmt, label, meta_rel in rows:
        if fmt == "bru" and not is_bru_placeholder_label(label):
            continue
        try:
            data = _read_meta_block0(meta_rel)
        except (OSError, ValueError) as e:
            if log:
                log(f"  {serial}: cannot read {meta_rel}: {e}")
            continue
        h = parse_bru_any(data)
        if h:
            found.append((serial, fmt, label, h))
    # First tapes before continuations, so a continuation can borrow a label filled in this same run.
    found.sort(key=lambda r: bool(r[3].get("continuation")))
    done = 0
    for serial, fmt, label, h in found:
        cont = bool(h.get("continuation"))
        f = bru_continuation_fields(conn, h, serial) if cont else bru_tape_fields(h)
        new_label = f["label"] if is_bru_placeholder_label(label) else None
        conn.execute("BEGIN IMMEDIATE")
        if cont:
            conn.execute("UPDATE tapes SET format = 'bru', label = COALESCE(?, label), format_time = ?, "
                         "creator = ? WHERE tape_serial = ?", (new_label, f["format_time"], f["creator"], serial))
        else:
            conn.execute("UPDATE tapes SET format = 'bru', label = COALESCE(?, label), "
                         "format_time = COALESCE(?, format_time), creator = COALESCE(?, creator) "
                         "WHERE tape_serial = ?", (new_label, f["format_time"], f["creator"], serial))
        if fmt != "bru":            # its files were never listed: a deep scan is still due
            conn.execute("UPDATE tapes SET needs_deep_scan = 1 WHERE tape_serial = ?", (serial,))
        conn.execute("COMMIT")
        done += 1
        if log:
            log(f"  {serial}: {'continuation volume ' + str(h['volume']) + ', ' if cont else ''}"
                f"label={new_label or label!r} written={f['format_time']} creator={f['creator']!r}")
    return done


def fts_query(q):
    """Every term, as a quoted phrase, in the path column only. A v6 index also has a name column;
    the column filter keeps it out of the search (each name is already the tail of its path)."""
    terms = q.split()
    return "path : (" + " AND ".join('"' + t.replace('"', '""') + '"' for t in terms) + ")"


def tape_filter_sql(tape):
    """Restrict to one tape by barcode, label or serial. Naming a mirror means its primary,
    which holds the files."""
    if not tape:
        return "", []
    return (" AND t.tape_serial IN (SELECT COALESCE(m.mirror_of, m.tape_serial) FROM tapes_v m WHERE "
            "m.barcode = ? COLLATE NOCASE OR m.raw_barcode = ? COLLATE NOCASE OR m.label = ? COLLATE NOCASE "
            "OR m.raw_label = ? COLLATE NOCASE OR m.tape_serial = ?)", [tape] * 5)


def search_files(conn, q, tape=None, fmt=None, limit=100):
    """Substring search over paths. Returns (rows, {tape_serial: total_matches}).
    Trigram FTS when every term has >= 3 chars, else a LIKE scan."""
    q = unicodedata.normalize("NFC", q or "").strip()
    if not q:
        return [], {}
    tsql, tparams = tape_filter_sql(tape)
    if fmt:
        tsql += " AND t.format = ?"
        tparams = tparams + [fmt]
    cols = "f.id, t.tape_serial, t.barcode, t.label, t.box, t.format, f.path, f.size_bytes, f.is_dir"
    if all(len(t) >= 3 for t in q.split()):
        src = "files_fts JOIN files f ON f.id = files_fts.rowid JOIN tapes_v t ON t.tape_serial = f.tape_serial"
        where, wparams = "files_fts MATCH ?", [fts_query(q)]
    else:   # trigram needs >= 3 chars per term; fall back to LIKE
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        src = "files f JOIN tapes_v t ON t.tape_serial = f.tape_serial"
        where, wparams = "f.path LIKE ? ESCAPE '\\'", [like]
    rows = conn.execute(f"SELECT {cols} FROM {src} WHERE {where}{tsql} ORDER BY t.barcode, f.path LIMIT ?",
                        wparams + tparams + [limit]).fetchall()
    if len(rows) < limit:              # every match is in rows: count them here, no second pass
        return rows, dict(collections.Counter(r["tape_serial"] for r in rows))
    if not tsql:                       # no tape or format filter: tapes_v adds nothing to a count
        src = src.replace(" JOIN tapes_v t ON t.tape_serial = f.tape_serial", "")
        counts = dict(conn.execute(f"SELECT f.tape_serial, COUNT(*) FROM {src} WHERE {where} "
                                   f"GROUP BY f.tape_serial", wparams).fetchall())
    else:
        counts = dict(conn.execute(f"SELECT t.tape_serial, COUNT(*) FROM {src} WHERE {where}{tsql} "
                                   f"GROUP BY t.tape_serial", wparams + tparams).fetchall())
    return rows, counts


def find_tape(conn, key):
    rows = conn.execute("SELECT * FROM tapes_v WHERE barcode = ? COLLATE NOCASE OR raw_barcode = ? COLLATE NOCASE "
                        "OR label = ? COLLATE NOCASE OR raw_label = ? COLLATE NOCASE OR tape_serial = ?",
                        (key,) * 5).fetchall()
    return rows
