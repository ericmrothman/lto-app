"""Read-side catalog queries for the web app: tape rows, folder browsing, search, the All-files list
and its CSV export. Pure SQLite reads; no drive access and no writes."""
import collections
import csv
import io
import re

from .alerts import alert_str, health_str, tape_health
from .db import search_files


def tape_json(r):
    d = dict(r)
    ta = d.get("tape_alert")
    d["tape_alert_hex"] = None if ta is None else alert_str(ta)
    d["health"] = health_str(d)
    d["tape_alert_flags"], d["tape_alert_impact"], d["health_ok"] = tape_health(ta, d.get("coherent"))
    d["needs_deep_scan"] = bool(d.get("needs_deep_scan"))
    return d


# A mirror shows its primary's counts (it has no files rows of its own). Flat list: every cartridge,
# mirrors included, so the client can look any of them up by serial.
TAPES_SQL = """
SELECT t.*, d.file_count, d.dir_count, d.total_bytes AS file_bytes,
       COALESCE(p.barcode, p.label, p.tape_serial) AS mirror_of_name
FROM tapes_v t
LEFT JOIN dir_stats d ON d.tape_serial = COALESCE(t.mirror_of, t.tape_serial) AND d.path = '/'
LEFT JOIN tapes_v p ON p.tape_serial = t.mirror_of
"""
MIRRORS_SQL = "SELECT tape_serial, mirror_of FROM tapes WHERE mirror_of IS NOT NULL ORDER BY sort_order, tape_serial"


def get_tapes(conn):
    mirrors = {}
    for m, p in conn.execute(MIRRORS_SQL):
        mirrors.setdefault(p, []).append(m)
    return [dict(tape_json(r), mirrors=mirrors.get(r["tape_serial"], []))
            for r in conn.execute(TAPES_SQL + " ORDER BY t.sort_order, t.barcode, t.tape_serial")]


def get_tape(conn, serial):
    r = conn.execute(TAPES_SQL + " WHERE t.tape_serial = ?", (serial,)).fetchone()
    if not r:
        return None
    return dict(tape_json(r), mirrors=[m for m, p in conn.execute(MIRRORS_SQL) if p == serial])


def norm_dir(d):
    d = "/" + (d or "").strip("/")
    return d


def browse(conn, serial, d, limit, offset):
    d = norm_dir(d)
    here = conn.execute("SELECT total_bytes, file_count, dir_count FROM dir_stats WHERE tape_serial = ? AND path = ?",
                        (serial, d)).fetchone()
    if here is None and d != "/":
        return None
    n, n_dirs = conn.execute("SELECT COUNT(*), COALESCE(SUM(is_dir), 0) FROM files "
                             "WHERE tape_serial = ? AND parent_dir = ?", (serial, d)).fetchone()
    rows = conn.execute("""
        SELECT f.id, f.name, f.path, f.is_dir, f.mtime,
               CASE WHEN f.is_dir THEN d.total_bytes ELSE f.size_bytes END AS size_bytes,
               d.file_count, d.dir_count,
               EXISTS (SELECT 1 FROM file_xattrs x WHERE x.file_id = f.id) AS has_xattrs
        FROM files f
        LEFT JOIN dir_stats d ON f.is_dir = 1 AND d.tape_serial = f.tape_serial AND d.path = f.path
        WHERE f.tape_serial = ? AND f.parent_dir = ?
        ORDER BY f.is_dir DESC, f.name COLLATE NOCASE, f.id
        LIMIT ? OFFSET ?""", (serial, d, limit, offset)).fetchall()
    return {"dir": d, "total_bytes": here["total_bytes"] if here else 0,
            "file_count": here["file_count"] if here else 0, "dir_count": here["dir_count"] if here else 0,
            "children": n, "child_dirs": n_dirs, "child_files": n - n_dirs,
            "limit": limit, "offset": offset, "entries": [dict(r) for r in rows]}


def file_xattrs(conn, fid):
    f = conn.execute("SELECT f.id, f.tape_serial, f.path, f.name, f.is_dir, f.size_bytes, f.mtime, f.start_block, "
                     "t.barcode, t.label FROM files f JOIN tapes_v t ON t.tape_serial = f.tape_serial "
                     "WHERE f.id = ?", (fid,)).fetchone()
    if not f:
        return None
    xs = conn.execute("SELECT key, value FROM file_xattrs WHERE file_id = ? ORDER BY rowid", (fid,)).fetchall()
    return {"file": dict(f), "xattrs": [{"key": k, "value": v} for k, v in xs]}


def search(conn, q, tape, fmt, limit):
    q = (q or "").strip()
    if len(q) < 3:
        return {"q": q, "too_short": True, "total": 0, "groups": []}
    rows, counts = search_files(conn, q, tape=tape, fmt=fmt, limit=limit)
    tapes = {r["tape_serial"]: r for r in conn.execute("SELECT tape_serial, barcode, label, box, format FROM tapes_v")}
    groups = collections.OrderedDict()
    for serial in sorted(counts, key=lambda s: ((tapes[s]["barcode"] or "") if s in tapes else "", s)):
        t = tapes.get(serial)
        groups[serial] = {"tape_serial": serial, "barcode": t["barcode"] if t else None,
                          "label": t["label"] if t else None, "box": t["box"] if t else None,
                          "format": t["format"] if t else None, "match_count": counts[serial], "files": []}
    for r in rows:
        groups[r["tape_serial"]]["files"].append(
            {"id": r["id"], "path": r["path"], "size_bytes": r["size_bytes"], "is_dir": r["is_dir"]})
    return {"q": q, "too_short": False, "total": sum(counts.values()), "shown": len(rows),
            "limit": limit, "groups": list(groups.values())}


# ---- All files: one filter/sort definition shared by the JSON list and the CSV export ---- #
# The size sorts are exact mirror images, so one files_size(size_bytes) index (rowid = id implied)
# serves both, forwards and backwards, with no temp B-tree.
FILE_SORTS = {
    "size_desc": "f.size_bytes DESC, f.id DESC",
    "size_asc": "f.size_bytes ASC, f.id ASC",
    "mtime_desc": "f.mtime DESC, f.id",
    "name_asc": "f.name COLLATE NOCASE, f.id",
    "tape_asc": "t.barcode, t.tape_serial, f.path, f.id",
}
EXT_RE = re.compile(r"[a-z0-9]{1,10}")
FILE_COLS = ("id", "tape_serial", "barcode", "label", "box", "path", "name", "size_bytes", "mtime", "start_block")
FILES_FROM = "FROM files f JOIN tapes_v t ON t.tape_serial = f.tape_serial"
# Below this many matching files, walking files_size in order (a random row lookup per index entry, most
# of them rejected by the filter) loses to scanning the filtered rows and sorting them; see sized_order.
INDEX_ORDER_MIN = 50_000


class FileFilter(tuple):
    """(where_sql, params, order_sql): unpacks exactly as before. Also keeps the tape and box predicates
    apart from the f.* ones, so list_files can total a folder from dir_stats instead of scanning files."""
    def __new__(cls, where, params, order, d, sort, ext, tape_where, tape_params):
        self = super().__new__(cls, (where, params, order))
        self.d, self.sort, self.ext = d, sort, ext
        self.tape_where, self.tape_params = tape_where, tape_params
        return self


def file_filter(tape=None, box=None, ext=None, sort=None, d=None):
    """Validate All-files parameters; returns a FileFilter, which unpacks as (where_sql, params, order_sql).
    Raises ValueError. d scopes to everything under one folder (recursively); '/' means the whole catalog."""
    where, params = ["f.is_dir = 0"], []
    tw, tp = [], []                   # tape and box predicates: on t (tapes_v) only
    d = norm_dir(d)
    if d != "/":
        where.append("f.path >= ? AND f.path < ?")     # '0' sorts right after '/'
        params += [d + "/", d + "0"]
    if tape:    # a mirror's serial or barcode means its primary, which holds the files
        tw.append("t.tape_serial IN (SELECT COALESCE(m.mirror_of, m.tape_serial) FROM tapes_v m "
                  "WHERE m.tape_serial = ? OR m.barcode = ? OR m.raw_barcode = ?)")
        tp += [tape, tape, tape]
    if box == "-":
        tw.append("(t.box IS NULL OR t.box = '')")
    elif box:
        tw.append("t.box = ?")
        tp.append(box)
    where += tw
    params += tp
    if ext:
        ext = ext.lower().lstrip(".")
        if not EXT_RE.fullmatch(ext):
            raise ValueError("ext must be 1-10 letters or digits, like mov")
        where.append("f.name LIKE ?")     # ext is [a-z0-9] only, so no LIKE escaping needed
        params.append("%." + ext)
    sort = sort or "size_desc"
    order = FILE_SORTS.get(sort)
    if order is None:
        raise ValueError("sort must be one of " + ", ".join(FILE_SORTS))
    return FileFilter(" WHERE " + " AND ".join(where), params, order, d, sort, ext,
                      " AND ".join(tw), tp)


def file_totals(conn, flt):
    """(file count, bytes) of everything the filter matches. Without an ext filter this is a sum over
    dir_stats rows (recursive folder totals, one per tape holding the folder), which equals a scan of
    files exactly: the f.path range of a folder is precisely the files that have it as an ancestor."""
    where, params, _ = flt
    if isinstance(flt, FileFilter) and not flt.ext:
        tw = " AND " + flt.tape_where if flt.tape_where else ""
        return conn.execute("SELECT COALESCE(SUM(ds.file_count), 0), COALESCE(SUM(ds.total_bytes), 0) "
                            "FROM dir_stats ds JOIN tapes_v t ON t.tape_serial = ds.tape_serial "
                            f"WHERE ds.path = ?{tw}", [flt.d] + flt.tape_params).fetchone()
    where, _ = rows_sql(flt, None)           # a plain scan: never a walk of the partial files_size index
    return conn.execute(f"SELECT COUNT(*), COALESCE(SUM(f.size_bytes), 0) {FILES_FROM}{where}", params).fetchone()


def rows_sql(flt, total):
    """(where_sql, order_sql) for the rows query. Walk files_size in order only for a size sort over a
    large set: the first rows come straight off the index. Anything else (a narrow folder, one small tape,
    a rare extension, or another sort) scans the filtered rows and sorts them: '+' keeps SQLite from
    ordering by files_size, and '+f.is_dir' from using the partial index as a filter, since a walk of it
    costs a random row lookup per entry. SQLite has no statistics here to make that call itself."""
    where, _, order = flt
    if order.startswith("f.size_bytes ") and total is not None and total >= INDEX_ORDER_MIN:
        return where, order
    assert where.startswith(" WHERE f.is_dir = 0")        # file_filter always puts it first
    where = " WHERE +f.is_dir = 0" + where[len(" WHERE f.is_dir = 0"):]
    return where, ("+" + order if order.startswith("f.size_bytes ") else order)


def list_files(conn, flt, limit, offset):
    params = flt[1]
    total, size = file_totals(conn, flt)
    where, order = rows_sql(flt, total)
    cols = ", ".join(("t." if c in ("barcode", "label", "box") else "f.") + c for c in FILE_COLS)
    rows = conn.execute(f"SELECT {cols} {FILES_FROM}{where} ORDER BY {order} LIMIT ? OFFSET ?",
                        params + [limit, offset]).fetchall()
    return {"files": [dict(r) for r in rows], "total_count": total, "total_bytes": size,
            "limit": limit, "offset": offset}


# ---- All files, Folders mode: one folder merged across every matching tape ---- #
BROWSE_SORTS = {
    "name_asc": "name COLLATE NOCASE, path",
    "size_desc": "size_bytes DESC, name COLLATE NOCASE, path",
    "size_asc": "size_bytes ASC, name COLLATE NOCASE, path",
    "mtime_desc": "mtime DESC, name COLLATE NOCASE, path",
}
SEP = "\x1f"     # group_concat separator that cannot appear in a tape serial


def tape_scope(conn, tape=None, box=None):
    """Tapes matching the All-files Tape and Box filters, in shelf order: {serial: row}."""
    out = collections.OrderedDict()
    rows = conn.execute("SELECT tape_serial, barcode, raw_barcode, label, box, mirror_of FROM tapes_v "
                        "ORDER BY sort_order, barcode, tape_serial").fetchall()
    wanted = {r["mirror_of"] or r["tape_serial"] for r in rows
              if tape in (r["tape_serial"], r["barcode"], r["raw_barcode"])} if tape else None
    for r in rows:
        if wanted is not None and r["tape_serial"] not in wanted:
            continue
        if (box == "-" and r["box"]) or (box and box != "-" and r["box"] != box):
            continue
        out[r["tape_serial"]] = {k: r[k] for k in ("tape_serial", "barcode", "raw_barcode", "label", "box")}
    return out


def tapes_label(barcodes):
    """'LTO01A', 'LTO01A, LTO01B', or 'N tapes'."""
    return ", ".join(barcodes) if len(barcodes) <= 2 else f"{len(barcodes)} tapes"


def merged_browse(conn, d, tape, box, sort, limit, offset):
    d = norm_dir(d)
    order = BROWSE_SORTS[sort]
    scope = tape_scope(conn, tape, box)
    serials = list(scope) if (tape or box) else []
    in_sql = f" AND tape_serial IN ({','.join('?' * len(serials))})" if serials else ""
    res = {"dir": d, "total_bytes": 0, "file_count": 0, "dir_count": 0, "tape_count": 0,
           "children": 0, "child_dirs": 0, "child_files": 0, "limit": limit, "offset": offset, "entries": []}
    if (tape or box) and not serials:
        return res
    tb, fc, dc, tc = conn.execute(
        "SELECT COALESCE(SUM(total_bytes), 0), COALESCE(SUM(file_count), 0), COALESCE(SUM(dir_count), 0), COUNT(*) "
        "FROM dir_stats WHERE path = ?" + in_sql, [d] + serials).fetchone()
    counts = dict(conn.execute("SELECT is_dir, COUNT(DISTINCT path) FROM files WHERE parent_dir = ?" + in_sql +
                               " GROUP BY is_dir", [d] + serials).fetchall())
    n_dirs, n_files = counts.get(1, 0), counts.get(0, 0)
    res.update(total_bytes=tb, file_count=fc, dir_count=dc, tape_count=tc,
               children=n_dirs + n_files, child_dirs=n_dirs, child_files=n_files)
    rows = conn.execute(f"""
        SELECT * FROM (
            SELECT f.is_dir, f.path, MIN(f.name) AS name, MAX(f.mtime) AS mtime,
                   CASE WHEN f.is_dir THEN SUM(s.total_bytes) ELSE MAX(f.size_bytes) END AS size_bytes,
                   SUM(s.file_count) AS file_count, SUM(s.dir_count) AS dir_count,
                   group_concat(f.id) AS ids, group_concat(f.tape_serial, char(31)) AS serials,
                   group_concat(f.tape_serial || char(30) || COALESCE(s.file_count, 0) || char(30) ||
                                COALESCE(s.total_bytes, 0), char(31)) AS tape_stats
            FROM files f
            LEFT JOIN dir_stats s ON f.is_dir = 1 AND s.tape_serial = f.tape_serial AND s.path = f.path
            WHERE f.parent_dir = ?{in_sql.replace('tape_serial', 'f.tape_serial')}
            GROUP BY f.is_dir, f.path)
        ORDER BY is_dir DESC, {order}
        LIMIT ? OFFSET ?""", [d] + serials + [limit, offset]).fetchall()

    def tape_list(serial_list, stats=None):
        """Tapes holding a path, in shelf order. Folders carry each tape's own file count and bytes,
        so the UI can tell true mirrors (same content) from unrelated folders that share a path."""
        ordered = [s for s in scope if s in serial_list] + sorted(s for s in serial_list if s not in scope)
        out = []
        for s in ordered:
            t = {"tape_serial": s, "barcode": (scope.get(s) or {}).get("barcode") or s}
            if stats and s in stats:
                t["file_count"], t["total_bytes"] = stats[s]
            out.append(t)
        return out

    file_ids = [int(i) for r in rows if not r["is_dir"] for i in r["ids"].split(",")]
    copies = {}
    for i in range(0, len(file_ids), 500):
        chunk = file_ids[i:i + 500]
        for c in conn.execute(
                "SELECT f.id AS file_id, f.path, f.tape_serial, t.barcode, t.label, t.box, f.size_bytes, "
                f"f.start_block, f.mtime FROM files f JOIN tapes_v t ON t.tape_serial = f.tape_serial "
                f"WHERE f.id IN ({','.join('?' * len(chunk))}) ORDER BY t.barcode, t.tape_serial, f.id", chunk):
            c = dict(c)
            copies.setdefault(c.pop("path"), []).append(c)
    for r in rows:
        e = {"name": r["name"], "path": r["path"], "is_dir": r["is_dir"], "mtime": r["mtime"],
             "size_bytes": r["size_bytes"]}
        if r["is_dir"]:
            stats = {}
            for part in (r["tape_stats"] or "").split(SEP):
                bits = part.split("\x1e")
                if len(bits) == 3:
                    stats[bits[0]] = (int(bits[1]), int(bits[2]))
            tl = tape_list(set(r["serials"].split(SEP)), stats)
            e.update(file_count=r["file_count"] or 0, dir_count=r["dir_count"] or 0, tapes=tl,
                     tape_count=len(tl), tape_label=tapes_label([t["barcode"] for t in tl]))
        else:
            cs = copies.get(r["path"], [])
            e.update(id=cs[0]["file_id"] if cs else int(r["ids"].split(",")[0]), copies=cs, tape_count=len(cs),
                     tape_label=tapes_label([c["barcode"] or c["tape_serial"] for c in cs]))
        res["entries"].append(e)
    return res


CSV_COLS = ("barcode","tape_serial", "label", "box", "path", "name", "size_bytes", "mtime", "start_block")
CSV_GUARDED = {"barcode", "label", "box", "name"}


def csv_safe(v):
    """Stop spreadsheets from evaluating catalog text as a formula."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def iter_files_csv(conn, flt, batch=1000):
    """Yield the export as UTF-8 byte chunks: BOM + header, then one chunk per cursor batch.
    Same plan choice as list_files: streaming all 1.8M rows of a size sort is faster walking files_size
    (1.2 s on the 1.89M-row catalog) than scanning and sorting (1.9 s); small sets scan and sort."""
    params = flt[1]
    where, order = rows_sql(flt, file_totals(conn, flt)[0])
    cols = ", ".join(("t." if c in ("barcode", "label", "box") else "f.") + c for c in CSV_COLS)
    cur = conn.execute(f"SELECT {cols} {FILES_FROM}{where} ORDER BY {order}", params)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")     # RFC 4180: CRLF, minimal quoting, "" escapes
    w.writerow(CSV_COLS)
    yield b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")
    while True:
        rows = cur.fetchmany(batch)
        if not rows:
            return
        buf.seek(0)
        buf.truncate()
        for r in rows:
            w.writerow([csv_safe(r[c]) if c in CSV_GUARDED else r[c] for c in CSV_COLS])
        yield buf.getvalue().encode("utf-8")
