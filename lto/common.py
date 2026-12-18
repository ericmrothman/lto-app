"""Paths, settings, units and small helpers shared by every lto module.

Code and catalog live apart. HERE is where this code sits (a repo checkout, or
LTO App.app/Contents/Resources/server); the catalog is any catalog.db the user opens.
set_catalog() points the whole package at one catalog: DB_PATH and INDEX_DIR move together.
Paths stored in the database (raw_xml_path, raw_meta_path) are relative to the catalog's
folder, so a catalog folder can be moved, renamed or copied to another Mac and still restore.

Other modules read these names as common.X at call time, so a test (or `cat.DB_PATH = ...`
through lto_catalog) can point the whole package at a scratch catalog and a fake lto_read.
"""
import datetime as dt
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
LTO_READ = HERE / "bin" / "lto_read"
# Never rename: every process (CLI, server, app) must agree on this folder's drive.lock and settings.json.
APP_SUPPORT = Path.home() / "Library" / "Application Support" / "LTO Catalog"
DRIVE_LOCK_PATH = Path(os.environ.get("LTO_CATALOG_LOCK") or (APP_SUPPORT / "drive.lock"))
DB_PATH = None          # the open catalog; set_catalog() sets it with INDEX_DIR
INDEX_DIR = None
MIB = 1024 * 1024
GIB = 1024 ** 3
DEFAULT_BUF = MIB
MAX_RECENT = 10


class ScanError(Exception):
    pass


# --------------------------------------------------------------------------- #
# The open catalog
# --------------------------------------------------------------------------- #
def index_dir_for(db_path):
    """catalog.db keeps its tape indexes in indexes/ beside it; any other name, X.db, in 'X indexes/'."""
    db_path = Path(db_path)
    return db_path.parent / ("indexes" if db_path.name == "catalog.db" else f"{db_path.stem} indexes")


def set_catalog(db_path):
    """Point the package at one catalog. Creates nothing: the index folder appears on the first scan."""
    global DB_PATH, INDEX_DIR
    DB_PATH = Path(db_path).expanduser().absolute() if db_path else None
    INDEX_DIR = index_dir_for(DB_PATH) if DB_PATH else None


def catalog_root():
    """The open catalog's folder: stored index paths are relative to it."""
    return DB_PATH.parent if DB_PATH else None


def rel_to_catalog(path):
    return str(Path(path).relative_to(catalog_root()))


def resolve_in_catalog(rel):
    return catalog_root() / rel


def ensure_index_dir():
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    return INDEX_DIR


def display_name(db_path):
    """What people call a catalog: its folder for .../Name/catalog.db, else the file name without .db."""
    p = Path(db_path)
    return p.parent.name if p.name == "catalog.db" and p.parent.name else p.stem


# --------------------------------------------------------------------------- #
# Settings: which catalog is current, and the recent ones. Python is the only writer.
# --------------------------------------------------------------------------- #
def settings_path():
    return Path(os.environ.get("LTO_CATALOG_SETTINGS") or (APP_SUPPORT / "settings.json"))


def load_settings():
    try:
        s = json.loads(settings_path().read_text())
    except (OSError, ValueError):
        return {"current_db": None, "recent_dbs": []}
    if not isinstance(s, dict):
        s = {}
    recent = [r for r in s.get("recent_dbs") or [] if isinstance(r, str) and r]
    cur = s.get("current_db")
    return {"current_db": cur if isinstance(cur, str) and cur else None, "recent_dbs": recent}


def save_settings(current_db, recent_dbs):
    """Write settings.json atomically: a temp file in the same folder, then rename over the old one."""
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"current_db": str(current_db) if current_db else None,
            "recent_dbs": [str(r) for r in recent_dbs][:MAX_RECENT]}
    fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def remember_catalog(db_path):
    """Make db_path the current catalog and the first recent one. Missing recents are kept:
    an unmounted drive or a renamed folder may come back."""
    db_path = str(Path(db_path).expanduser().absolute())
    recent = [db_path] + [r for r in load_settings()["recent_dbs"] if r != db_path]
    save_settings(db_path, recent)


def resolve_default_db(cli_db=None):
    """Which catalog to open, without writing anything: --db, then $LTO_CATALOG_DB, then
    settings.json's current_db, then catalog.db beside the code (a repo checkout), else None."""
    for v in (cli_db, os.environ.get("LTO_CATALOG_DB"), load_settings()["current_db"]):
        if v:
            return Path(v).expanduser().absolute()
    here_db = HERE / "catalog.db"
    return here_db if here_db.exists() else None


# --------------------------------------------------------------------------- #
# Folders where a live SQLite catalog is at risk
# --------------------------------------------------------------------------- #
SYNC_MARKERS = (("/Library/Mobile Documents/", "iCloud Drive"), ("/Library/CloudStorage/", "a cloud storage folder"),
                ("/Dropbox/", "Dropbox"), ("/OneDrive", "OneDrive"), ("/Google Drive/", "Google Drive"))
NETWORK_FS = {"smbfs", "afpfs", "nfs", "webdav", "cifs", "ftp"}


def _mount_type(path):
    """Filesystem type of the mount holding path ('apfs', 'smbfs', ...), or None."""
    try:
        out = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    best, best_type = "", None
    for line in out.splitlines():
        m = re.match(r".* on (/.*?) \(([^,)]+)", line)
        if m:
            point = m.group(1)
            if (str(path) == point or str(path).startswith(point.rstrip("/") + "/")) and len(point) > len(best):
                best, best_type = point, m.group(2)
    return best_type


def sync_warning(db_path):
    """A one-line warning when a catalog sits where sync or a network can split it from its -wal file."""
    p = str(Path(db_path).resolve()) + "/"
    for marker, where in SYNC_MARKERS:
        if marker in p:
            return (f"This catalog is in {where}. Syncing can corrupt a catalog while it is open; "
                    f"keep it in a folder that is not synced, and share copies with Export copy.")
    if _mount_type(Path(db_path).resolve()) in NETWORK_FS:
        return ("This catalog is on a network volume. A catalog in use there can be corrupted; "
                "keep it on this Mac or an attached drive.")
    return None


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
# Finder and volume litter: left out of the content hash that makes two tapes mirrors, so an A tape that
# carries it and a B copy that does not still match (and restoring A from B skips it, not fails it).
JUNK = frozenset({".DS_Store", ".Spotlight-V100", ".Trashes", ".fseventsd", ".TemporaryItems",
                  ".DocumentRevisions-V100", "Icon\r"})


def is_ignored_junk(path):
    """True if any component of path (a tape path like /a/b/c, or a single name) is litter: a name in JUNK,
    or an AppleDouble '._' file."""
    for part in path.split("/"):
        if part.startswith("._") or part in JUNK:
            return True
    return False


def now_iso():
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def safe_name(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s or "") or "NONE"


def clean_text(v):
    """Form values: '' / whitespace -> None so they never overwrite saved metadata."""
    if v is None:
        return None
    v = str(v).strip()
    return v or None


_ISO_RE = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?")


def iso_epoch(s):
    """'2007-05-07T21:06:14.000000000Z' (UTC, any fraction length) -> float seconds, or None."""
    m = _ISO_RE.match(s or "")
    if not m:
        return None
    y, mo, d, h, mi, se = (int(x) for x in m.groups()[:6])
    try:
        t = dt.datetime(y, mo, d, h, mi, se, tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None
    return t + (int(m.group(7)[:9].ljust(9, "0")) / 1e9 if m.group(7) else 0.0)
