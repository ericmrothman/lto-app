#!/usr/bin/env python3
"""LTO App local web server on 127.0.0.1:8765. One DriveWorker thread owns every drive operation."""
import argparse
import collections
import contextlib
import datetime as dt
import hashlib
import json
import os
import queue
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import lto_catalog as cat
from lto import common
from lto.queries import (BROWSE_SORTS, browse, file_filter, file_xattrs, get_tape, get_tapes, iter_files_csv,
                         list_files, merged_browse, search)

HOST, DEFAULT_PORT = "127.0.0.1", 8765
MUTATING_HEADER = ("X-LTO-UI", "1")
WEB_DIR = cat.HERE / "web"
IMMUTABLE_STATIC = {"/fonts/hanken-grotesk.woff2"}
STATIC = {  # the only files served from disk
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/fonts/hanken-grotesk.woff2": ("fonts/hanken-grotesk.woff2", "font/woff2"),
}
CSP = ("default-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
CHIME = "/System/Library/Sounds/Glass.aiff"
MAX_BODY = 64 * 1024
MAX_FIELD = {"barcode": 64, "label": 200}

STATE_TEXT = {
    "unknown": "Drive not checked yet",
    "ready": "Tape loaded and ready",
    "no_medium": "No tape in the drive",
    "becoming_ready": "Tape is loading",
    "busy": "Drive is busy",
    "not_ready": "Drive is not ready",
    "unit_attention": "Drive reported a change; check again",
    "cleaning_cartridge": "Cleaning cartridge in the drive",
    "incompatible_medium": "This tape is not compatible with the drive",
    "check_condition": "Drive reported an error",
    "error": "Drive error",
    "unavailable": "Drive not found",
    "in_use": "Drive in use by another catalog process",
}
PHASE_TEXT = {
    "waiting_for_tape": "Waiting for a tape",
    "scanning": "Scanning",
    "deep_scanning": "Deep scanning",
    "waiting_for_removal": "Waiting for the tape to be removed",
    "stopping": "Stopping",
}
JOBS = {"scan", "start_conveyor", "restore"}
MAX_RESTORE_ITEMS = 5000
POLL_S, POLL_BACKOFF_S = 3.5, 15.0
KR_NOT_FOUND, KR_EXCLUSIVE, KR_BUSY = 0xE00002F0, 0xE00002C5, 0xE00002D5  # IOReturn codes

# Stop ladder steps are (signal, seconds to wait for the child to exit).
# bru-scan and extract finish their in-flight READ on the first SIGTERM, hence GRACEFUL's long first wait.
FAST = ((signal.SIGTERM, 3), (signal.SIGTERM, 2), (signal.SIGKILL, 0))
GRACEFUL = ((signal.SIGTERM, 300), (signal.SIGTERM, 10), (signal.SIGKILL, 0))


def now_hms():
    return dt.datetime.now().strftime("%H:%M:%S")


def build_id():
    root = cat.HERE
    files = [root / "lto_web.py", root / "lto_catalog.py", root / "bin" / "lto_read"]
    files += sorted((root / "lto").glob("*.py")) + sorted(f for f in (root / "web").rglob("*")
                                                          if f.is_file() and not f.name.startswith("."))
    h = hashlib.sha256()
    for f in files:
        if f.is_file():
            h.update(str(f.relative_to(root)).encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()[:12]


# One catalog per process. A catalog switch re-executes the process via os.execv (RESTART_ARGV).
class Catalog:
    READERS = 8

    def __init__(self, path=None, problem=None):
        self.path = path
        self.problem = problem
        self.id = None
        self.readonly = False
        self.sync_warning = None
        self._readers = queue.LifoQueue(maxsize=self.READERS)
        self._closed = False

    @contextlib.contextmanager
    def reader(self):
        # LIFO pool. An idle connection holds no WAL snapshot, so it never blocks a checkpoint.
        if not self.open:
            raise ValueError("Open or create a catalog first")
        try:
            conn = self._readers.get_nowait()
        except queue.Empty:
            conn = cat.open_reader(self.path)
        try:
            yield conn
        finally:
            if conn.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()
            if self._closed:
                conn.close()
            else:
                try:
                    self._readers.put_nowait(conn)
                except queue.Full:
                    conn.close()

    def close_readers(self):
        self._closed = True
        while True:
            try:
                self._readers.get_nowait().close()
            except queue.Empty:
                return

    @property
    def open(self):
        return self.path is not None

    @classmethod
    def load(cls, cli_db):
        db = common.resolve_default_db(cli_db)
        if db is None:
            return cls()
        explicit = bool(cli_db or os.environ.get("LTO_CATALOG_DB"))
        if not db.exists() and not explicit:
            return cls(problem=f"The last catalog was not found: {db}")
        common.set_catalog(db)  # before open_db, whose BRU backfill reads index files beside the catalog
        try:
            conn = cat.open_db(db, create=explicit)
        except cat.CatalogError as e:
            common.set_catalog(None)
            return cls(problem=f"{db}: {e}")
        c = cls(db)
        try:
            c.id = cat.catalog_uuid(conn) or "path-" + hashlib.sha1(str(db).encode()).hexdigest()[:16]
            c.readonly = cat.conn_readonly(conn)
        finally:
            conn.close()
        c.sync_warning = common.sync_warning(db)
        return c

    def info(self):
        recent = common.load_settings()["recent_dbs"]
        if self.open and str(self.path) not in recent:
            recent = [str(self.path)] + recent
        return {"open": self.open, "catalog_id": self.id, "db_path": str(self.path) if self.open else None,
                "name": common.display_name(self.path) if self.open else None,
                "index_dir": str(common.INDEX_DIR) if self.open else None,
                "has_indexes": bool(self.open and common.INDEX_DIR.is_dir()),
                "readonly": self.readonly, "sync_warning": self.sync_warning, "problem": self.problem,
                "recent": [{"path": r, "name": common.display_name(r), "exists": Path(r).is_file(),
                            "current": self.open and r == str(self.path)} for r in recent[:common.MAX_RECENT]]}


CATALOG = Catalog()
BUILD_ID = None
RESTART_ARGV = None


class Broker:
    def __init__(self):
        self._lock = threading.Lock()
        self._subs = set()

    def subscribe(self):
        q = queue.Queue(maxsize=1000)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    def count(self):
        with self._lock:
            return len(self._subs)

    def publish(self, event, data):
        msg = f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n".encode()
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:  # drop a stuck client so the worker never blocks
                self.unsubscribe(q)


class Busy(Exception):
    pass


class DriveWorker(threading.Thread):
    def __init__(self, broker):
        super().__init__(name="DriveWorker", daemon=True)
        self.broker = broker
        self.cmds = queue.Queue()
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.drive = {"state": "unknown", "text": STATE_TEXT["unknown"], "detail": None, "checked_at": None}
        self.activity = "idle"
        self.conveyor = {"running": False, "phase": None, "phase_text": None,
                         "eject": False, "chime": True, "deep_scan": False, "tapes_done": 0}
        self.last_scan = None
        self.log_lines = collections.deque(maxlen=300)
        self._child = None
        self.deep = None
        self.restore = None
        self._restore_pub = 0.0
        self.last_restore = None
        self._rev = 0
        self.job = {}
        self.conn = None
        self.exporting = False
        self.closing = False

    def snapshot(self):
        # Published from several threads, so snapshots can arrive out of order. Clients keep the highest revision.
        with self.lock:
            self._rev += 1
            return {"revision": self._rev, "drive": dict(self.drive), "activity": self.activity,
                    "conveyor": dict(self.conveyor), "last_scan": self.last_scan,
                    "deep": dict(self.deep) if self.deep else None,
                    "restore": dict(self.restore) if self.restore else None, "last_restore": self.last_restore,
                    "job": dict(self.job)}

    def _set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                if k == "conveyor":
                    self.conveyor.update(v)
                    ph = self.conveyor.get("phase")
                    self.conveyor["phase_text"] = PHASE_TEXT.get(ph) if ph else None
                else:
                    setattr(self, k, v)
        self.broker.publish("state", self.snapshot())

    def log(self, msg):
        msg = str(msg).strip()
        if not msg:
            return
        msg = re.sub(r"^WARNING:\s*", "Warning: ", msg)
        entry = {"t": now_hms(), "msg": msg}
        with self.lock:
            self.log_lines.append(entry)
        self.broker.publish("log", entry)
        print(f"[{entry['t']}] {msg}", flush=True)

    def recent_log(self, n=100):
        with self.lock:
            return list(self.log_lines)[-n:]

    def _set_drive(self, state, detail=None, tape=None, text=None, manual=True):
        drive = {"state": state, "text": text or STATE_TEXT.get(state, state), "detail": detail,
                 "checked_at": now_hms(), "tape": tape, "manual_check": manual}
        if not manual:
            with self.lock:
                old = self.drive
                if all(old.get(k) == drive[k] for k in ("state", "text", "detail", "tape")):
                    return
        self._set(drive=drive)

    def submit(self, cmd, **kw):
        with self.lock:
            if self.closing:
                raise Busy("The catalog server is restarting; try again in a moment")
            if self.activity != "idle":
                raise Busy("The conveyor is running; stop it first" if self.activity == "conveyor"
                           else "A deep scan is running; stop it first" if self.activity == "deepscanning"
                           else "A restore is running; stop it first" if self.activity == "restoring"
                           else f"The drive is busy ({self.activity})")
            self.job = {k: kw[k] for k in ("eject", "chime", "deep_scan") if k in kw}
            self.activity = {"check_status": "checking", "scan": "scanning", "eject": "ejecting",
                             "start_conveyor": "conveyor", "restore": "restoring"}[cmd]
        self.broker.publish("state", self.snapshot())
        self.cmds.put((cmd, kw))

    def try_close(self):
        with self.lock:
            if self.activity != "idle" or self.exporting or self.closing:
                return False
            self.closing = True
            return True

    def busy_reason(self):
        with self.lock:
            if self.exporting:
                return "An export is running; wait for it to finish"
            if self.activity != "idle":
                return f"A tape job is running ({self.activity}); stop it or wait for it to finish"
            return "The catalog server is restarting"

    def wake(self):
        self.cmds.put((None, None))

    def stop(self):
        with self.lock:
            what = ("restore" if self.restore is not None
                    else "deepscan" if self.deep is not None else "conveyor" if self.conveyor["running"] else None)
            if what is None:
                return None
            already = self.stop_event.is_set()  # a second Stop must not signal the child again
            self.stop_event.set()
            for live in (self.restore, self.deep):
                if live is not None:
                    live["stopping"] = True
            conveyor, phase = self.conveyor["running"], self.conveyor["phase"]
            if not already and conveyor and phase not in ("scanning", "deep_scanning"):
                self.conveyor.update(phase="stopping", phase_text=PHASE_TEXT["stopping"])
            child = self._child
        if already:
            return what
        self.broker.publish("state", self.snapshot())
        if child is not None:
            self._escalate(*child)
        if what == "restore":
            self.log("Stopping the restore after the current read; files already restored are kept.")
        if what == "deepscan":
            self.log("Stopping the deep scan after the current read; the tape will rewind.")
        if conveyor:
            self.log("Stopping the conveyor after this tape finishes scanning." if phase == "scanning"
                     else "Stopping the conveyor.")
        return what

    def _tracker(self, ladder):
        def on_start(proc):
            with self.lock:
                self._child = None if proc is None else (proc, ladder)
                stop_now = proc is not None and self.stop_event.is_set()
            if stop_now:
                self._escalate(proc, ladder)
        return on_start

    @staticmethod
    def _escalate(proc, ladder):
        def run():
            for sig, wait in ladder:
                try:
                    proc.send_signal(sig)
                except (ProcessLookupError, OSError):
                    return
                try:
                    proc.wait(timeout=wait or None)
                    return
                except subprocess.TimeoutExpired:
                    continue
        threading.Thread(target=run, daemon=True).start()

    def _wait_lto(self, *args):
        return cat.lto(*args, on_start=self._tracker(FAST))

    @contextlib.contextmanager
    def _awake(self):
        try:
            proc = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            proc = None
        try:
            yield
        finally:
            if proc:
                proc.terminate()
                proc.wait()

    def run(self):
        self.conn = cat.open_db() if CATALOG.open else None
        while True:
            with self.lock:
                backoff = self.drive.get("state") in ("unavailable", "in_use")
            try:
                cmd, kw = self.cmds.get(timeout=POLL_BACKOFF_S if backoff else POLL_S)
            except queue.Empty:
                cmd, kw = None, None
            if cmd is not None:
                try:
                    with cat.drive_lock(), (self._awake() if cmd in JOBS else contextlib.nullcontext()):
                        getattr(self, "_do_" + cmd)(**kw)
                except cat.DriveBusy as e:
                    self._set_drive("in_use", str(e))
                    self.log(f"Could not use the drive: {e}")
                except Exception as e:
                    self.log(f"Unexpected error during {cmd}: {e!r}")
                finally:
                    self._set(activity="idle")
                continue
            # Auto-poll stays outside the command try/finally so it never resets activity over a queued command.
            try:
                self._poll()
            except Exception as e:
                msg = f"Drive auto-check failed: {e!r}"
                if msg != getattr(self, "_poll_err", None):
                    self._poll_err = msg
                    print(f"[{now_hms()}] {msg}", flush=True)

    def _poll(self):
        if self.broker.count() == 0:
            return
        with self.lock:
            if self.activity != "idle" or self.closing:
                return
        try:
            with cat.drive_lock(blocking=False, grace_s=0):
                p = cat.lto("probe")
        except cat.DriveBusy as e:
            if not e.local:  # local means this server's own tape removal holds the lock
                self._set_drive("in_use", text="Drive in use by another catalog process", manual=False)
            return
        if p.get("_rc") == 3:
            self._set_drive(*self._open_failure(p), manual=False)
            return
        state = p.get("state") or "error"
        detail = self._detail(p, state, p.get("tur"))
        tape = self._tape_row(p["serial"]) if state == "ready" and p.get("serial") else None
        self._set_drive(state, detail, tape, manual=False)

    @staticmethod
    def _open_failure(d):
        kr = (d.get("open_kr", d.get("kr")) or 0) & 0xFFFFFFFF
        if kr in (KR_EXCLUSIVE, KR_BUSY):
            return "in_use", None, None, "Drive in use by another app"
        if kr == KR_NOT_FOUND:
            return "unavailable", None, None, "No LTO drive found"
        return "unavailable", cat.sense_str(d), None, None

    @staticmethod
    def _detail(d, state, tur):
        dev = d.get("device") or {}
        inq = d.get("inquiry") or {}
        product = " ".join(x for x in (dev.get("vendor") or inq.get("vendor"),
                                       dev.get("product") or inq.get("product")) if x) or None
        if state in ("ready", "no_medium"):
            return product
        return ", ".join(x for x in (product, cat.sense_str(tur)) if x)

    def _do_check_status(self):
        self._set(activity="checking")
        st = cat.lto("status", "--timeout", 5)
        tur = st.get("tur") or {}
        state = tur.get("state")
        if st.get("_rc") == 3:
            self._set_drive(*self._open_failure(st))
        elif not state:
            self._set_drive("unavailable", cat.sense_str(st))
        else:
            self._set_drive(state, self._detail(st, state, tur.get("last")),
                            self._loaded_tape() if state == "ready" else None)

    def _loaded_tape(self):
        # MAM attribute 0x0401 is the medium serial number
        return self._tape_row(cat.attr_val(cat.mam_attrs(cat.lto("mam", "--partition", 0)), 0x0401))

    def _tape_row(self, serial):
        if not serial:
            return None
        r = self.conn and self.conn.execute(
            "SELECT t.tape_serial, t.barcode, t.label, t.format, t.needs_deep_scan, t.used_bytes, t.mirror_of, "
            "COALESCE(p.barcode, p.label, p.tape_serial) AS mirror_of_name, d.file_count "
            "FROM tapes_v t LEFT JOIN tapes_v p ON p.tape_serial = t.mirror_of "
            "LEFT JOIN dir_stats d ON d.tape_serial = COALESCE(t.mirror_of, t.tape_serial) AND d.path = '/' "
            "WHERE t.tape_serial = ?", (serial,)).fetchone()
        t = dict(r) if r else {"tape_serial": serial, "barcode": None, "label": None, "format": None,
                               "needs_deep_scan": 0, "used_bytes": None, "mirror_of": None,
                               "mirror_of_name": None, "file_count": None}
        t["cataloged"] = r is not None
        t["needs_deep_scan"] = bool(t["needs_deep_scan"])
        return t

    def _mark_ready(self, serial):
        # No auto-check runs during a job, so a stale "Tape is loading" (2/04/01) would otherwise persist.
        if not serial:
            return
        with self.lock:
            cur = dict(self.drive)
        if cur.get("state") == "ready" and (cur.get("tape") or {}).get("tape_serial") == serial:
            return
        detail = cur.get("detail") or "HP Ultrium"
        if cur.get("state") != "ready":
            detail = detail.split(", ")[0]
        self._set_drive("ready", detail, self._tape_row(serial), manual=False)

    def _do_eject(self):
        self.log("Ejecting the tape.")
        u = cat.lto("unload")
        self.log("Tape ejected." if u.get("ok") else f"Eject failed: {cat.sense_str(u)}")
        self._do_check_status()

    @staticmethod
    def _chime():
        try:
            subprocess.Popen(["afplay", CHIME], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    def _maybe_chime(self, chime, ok, stopped, t0):
        if chime and not stopped and (ok or time.monotonic() - t0 >= 10):
            self._chime()

    def _do_scan(self, notes=None, eject=False, force=False, deep_scan=False, chime=True):
        self.stop_event.clear()
        t0 = time.monotonic()
        out = self._scan_one(notes, eject, force, deep_scan)
        self._maybe_chime(chime, out["ok"], out["stopped"], t0)
        self._do_check_status()

    def _unload(self):
        u = cat.lto("unload")
        if not u.get("ok"):
            self.log(f"Eject failed: {cat.sense_str(u)}")

    def _mirror_name(self, serial):
        r = serial and self.conn.execute(
            "SELECT p.tape_serial, COALESCE(p.barcode, p.label, p.tape_serial) AS name FROM tapes t "
            "JOIN tapes_v p ON p.tape_serial = t.mirror_of WHERE t.tape_serial = ?", (serial,)).fetchone()
        return {"serial": r["tape_serial"], "name": r["name"]} if r else None

    def _scan_one(self, notes, eject, force, deep_scan):
        conveyor = self.conveyor["running"]
        self._set(activity="conveyor" if conveyor else "scanning")
        self.log("Scan started.")
        t0 = time.monotonic()
        try:
            s = cat.scan(self.conn, notes=notes, eject=eject and not deep_scan, force=force, log=self.log)
        except (cat.ScanError, cat.DriveError) as e:
            self.log(f"Scan failed: {e}")
            self._set(last_scan={"ok": False, "error": str(e), "finished_at": now_hms()})
            if eject and deep_scan:
                self._unload()
            return {"ok": False, "stopped": False}
        if not (eject and not deep_scan):
            self._mark_ready(s.get("serial"))
        keys = ("serial", "barcode", "label", "format", "files", "dirs", "file_bytes", "skipped",
                "index_generation", "coherent", "tape_alert", "used_bytes", "total_bytes", "warnings")
        last = dict({k: s.get(k) for k in keys}, ok=True, finished_at=now_hms(),
                    seconds=round(time.monotonic() - t0, 1))
        named = s.get("serial") and self.conn.execute(
            "SELECT barcode, label FROM tapes_v WHERE tape_serial = ?", (s["serial"],)).fetchone()
        if named:
            last.update(barcode=named["barcode"], label=named["label"])
            s = dict(s, barcode=named["barcode"])
        last["tape_alert_flags"], last["tape_alert_impact"], last["health_ok"] = cat.tape_health(
            s.get("tape_alert"), s.get("coherent"))
        last["mirror_of"] = self._mirror_name(s.get("serial"))
        what = "unchanged since the last scan" if s.get("skipped") else f"{s.get('files') or 0:,} files"
        if last["mirror_of"]:
            what = f"mirror of {last['mirror_of']['name']}; files not duplicated"
        self.log(f"Scan finished: {s.get('barcode') or s.get('serial')} ({s.get('format')}), {what}.")
        self._set(last_scan=last)
        self.broker.publish("tapes_changed", {"serial": s.get("serial")})
        done = {"ok": True, "stopped": False}
        if not deep_scan:
            return done

        t = get_tape(self.conn, s["serial"]) or {}
        if s.get("format") != "bru" or not (t.get("needs_deep_scan") or force):
            if eject:
                self._unload()
            return done
        if self.stop_event.is_set():
            self.log("Stopped before the deep scan; the tape still needs one.")
            if eject and conveyor:
                self._unload()
            return {"ok": True, "stopped": True}
        return self._deepscan(eject, conveyor)

    def _deepscan(self, eject, conveyor):
        stage = {"conveyor": {"phase": "deep_scanning"}} if conveyor else {"activity": "deepscanning"}
        self._set(deep={"stopping": False}, **stage)
        s = None
        try:
            s = cat.deepscan(self.conn, eject=eject, log=self.log, on_progress=self._deep_progress,
                             on_start=self._tracker(GRACEFUL))
        except (cat.ScanError, cat.DriveError) as e:
            self.log(f"Deep scan failed: {e}")
            self._set(last_scan={"ok": False, "error": f"Deep scan: {e}", "finished_at": now_hms()})
            if eject and conveyor:
                self._unload()
        finally:
            self._set(deep=None)
        if not s:
            return {"ok": False, "stopped": False}
        if s.get("ok"):
            t = get_tape(self.conn, s["serial"]) or {}
            self._set(last_scan={
                "ok": True, "deep": True, "finished_at": now_hms(), "serial": s["serial"],
                "barcode": t.get("barcode"), "label": t.get("label"), "format": "bru", "files": s["files"],
                "dirs": s["dirs"], "file_bytes": s["file_bytes"], "spanned": s.get("spanned"), "warnings": [],
                "tape_alert_flags": t.get("tape_alert_flags", []), "tape_alert_impact": t.get("tape_alert_impact"),
                "coherent": t.get("coherent"), "seconds": round((s["scan"].get("elapsed_s") or 0), 1),
                "mirror_of": self._mirror_name(s["serial"])})
            self.broker.publish("tapes_changed", {"serial": s["serial"]})
        return {"ok": bool(s.get("ok")), "stopped": bool(s.get("stopped"))}

    def _deep_progress(self, d):
        self._mark_ready(d.get("serial"))
        with self.lock:
            stopping = bool(self.deep and self.deep.get("stopping"))
        self._set(deep=dict(d, stopping=stopping))

    def _do_restore(self, serial, items, dest, eject=False, chime=True):
        self.stop_event.clear()
        t = get_tape(self.conn, serial) or {}
        name = t.get("barcode") or t.get("label") or serial
        self._set(activity="restoring", restore={"phase": "preparing", "serial": serial, "name": name,
                                                 "stopping": False})
        self.log(f"Restore started: {name}.")
        t0 = time.monotonic()
        last = {"ok": False, "serial": serial, "barcode": t.get("barcode"), "label": t.get("label")}
        try:
            s = cat.restore(self.conn, serial, items, dest, eject=eject, log=self.log,
                            on_progress=lambda d: self._throttled_progress("restore", d, d.get("phase") == "seeking"),
                            on_start=self._tracker(GRACEFUL))
            last.update({k: s.get(k) for k in ("ok", "stopped", "dest_folder", "files_requested", "files_restored",
                                               "files_failed", "md5_verified", "md5_mismatches", "md5_missing",
                                               "bytes_restored", "spanned_parts", "seconds", "error",
                                               "source_serial", "source_name")})
        except (cat.ScanError, cat.DriveError, OSError) as e:
            self.log(f"Restore failed: {e}")
            last.update(error=str(e), seconds=round(time.monotonic() - t0, 1))
        finally:
            self._set(restore=None)
        last["finished_at"] = now_hms()
        self._set(last_restore=last)
        self._maybe_chime(chime, last.get("ok"), last.get("stopped"), t0)
        self._do_check_status()

    def _throttled_progress(self, job, d, mark_ready):
        if mark_ready:
            self._mark_ready(d.get("serial"))
        now = time.monotonic()
        pub = f"_{job}_pub"
        with self.lock:
            live = getattr(self, job)
            if live is None:
                return
            phase_changed = d.get("phase") != live.get("phase")
            stopping = live.get("stopping", False)
            live.update(d)
            live["stopping"] = stopping
            due = phase_changed or now - getattr(self, pub) >= 0.5
            if due:
                setattr(self, pub, now)
        if due:
            self.broker.publish("state", self.snapshot())

    def _do_start_conveyor(self, eject=True, chime=True, deep_scan=False):
        self.stop_event.clear()
        self._set(activity="conveyor", conveyor={"running": True, "phase": "waiting_for_tape", "eject": eject,
                                                 "chime": chime, "deep_scan": deep_scan, "tapes_done": 0})
        self.log("Conveyor started. Insert a tape.")
        try:
            while not self.stop_event.is_set():
                self._set(conveyor={"phase": "waiting_for_tape"})
                w = self._wait_lto("wait-ready", "--timeout", 60)
                if self.stop_event.is_set():
                    break
                state = w.get("state")
                if state != "ready":
                    if state in ("cleaning_cartridge", "incompatible_medium"):
                        self._set_drive(state, cat.sense_str((w.get("tur") or {}).get("last")))
                        self.log(f"{STATE_TEXT[state]}. Remove it to continue.")
                        self._wait_removal()
                    elif w.get("_rc") == 3 or state in ("error", None):
                        self._set_drive("unavailable" if w.get("_rc") == 3 else "error", cat.sense_str(w))
                        self.log(f"Drive error: {cat.sense_str(w)}. Retrying in 10 seconds.")
                        self.stop_event.wait(10)
                    continue
                self._set_drive("ready")
                self._set(conveyor={"phase": "scanning"})
                self._scan_one(None, eject, False, deep_scan)
                with self.lock:
                    self.conveyor["tapes_done"] += 1
                if chime:
                    self._chime()
                if self.stop_event.is_set():
                    break
                self._set(conveyor={"phase": "waiting_for_removal"})
                self.log("Tape ejected. Remove it from the drive." if eject
                         else "Press eject on the drive and remove the tape.")
                if self._wait_removal():
                    self._set_drive("no_medium")
                    self.log("Tape removed. Insert the next tape.")
        finally:
            self._set(conveyor={"running": False, "phase": None})
            self.log("Conveyor stopped.")
        self._do_check_status()

    def _wait_removal(self):
        while not self.stop_event.is_set():
            st = self._wait_lto("status", "--timeout", 2)
            if self.stop_event.is_set():
                return False
            if (st.get("tur") or {}).get("state") == "no_medium":
                return True
            if self.stop_event.wait(3):
                return False
        return False


def as_bool(v, default=False):
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def int_param(qs, name, default, lo, hi):
    try:
        v = int(qs.get(name, [default])[0])
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


class Handler(BaseHTTPRequestHandler):
    server_version = "lto-catalog"
    sys_version = ""
    worker = None
    broker = None
    port = DEFAULT_PORT
    allowed_hosts = set()
    allowed_origins = set()

    def log_message(self, fmt, *args):
        pass

    def _headers(self, code, ctype, length=None, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        extra = dict(extra or {})
        self.send_header("Cache-Control", extra.pop("Cache-Control", "no-store"))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()

    def send_json(self, code, obj):
        body = json.dumps(obj, default=str).encode()
        self._headers(code, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def err(self, code, msg):
        self.send_json(code, {"ok": False, "error": msg})

    def _guard(self, mutating):
        if self.headers.get("Host", "") not in self.allowed_hosts:
            self.err(403, "forbidden host")
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.allowed_origins:
            self.err(403, "forbidden origin")
            return False
        if mutating and self.headers.get(MUTATING_HEADER[0]) != MUTATING_HEADER[1]:
            self.err(403, f"missing {MUTATING_HEADER[0]} header")
            return False
        return True

    def body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            raise ValueError("bad body length")
        if n == 0:
            return {}
        data = json.loads(self.rfile.read(n).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("body must be a JSON object")
        return data

    def _route(self, method):
        if not self._guard(method != "GET"):
            return
        u = urllib.parse.urlsplit(self.path)
        path, qs = u.path, urllib.parse.parse_qs(u.query)
        try:
            if method == "GET" and path in STATIC:
                return self.static(path)
            for m, pat, fn in ROUTES:
                if m != method:
                    continue
                mo = pat.fullmatch(path)
                if mo:
                    args = [urllib.parse.unquote(g) for g in mo.groups()]
                    return fn(self, qs, *args)
            self.err(404 if method == "GET" else 405, "not found")
        except Busy as e:
            self.err(409, str(e))
        except (ValueError, json.JSONDecodeError) as e:
            self.err(400, str(e))
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PATCH(self):
        self._route("PATCH")

    def do_DELETE(self):
        self._route("DELETE")

    def do_PUT(self):
        self._route("PUT")

    def static(self, path):
        name, ctype = STATIC[path]
        try:
            data = (WEB_DIR / name).read_bytes()
        except OSError:
            return self.err(404, "not found")
        # Only the font is cacheable because index.html loads /app.js without a version.
        extra = {"Cache-Control": "public, max-age=31536000, immutable"} if path in IMMUTABLE_STATIC else None
        self._headers(200, ctype, len(data), extra=extra)
        self.wfile.write(data)

    def db(self):
        if not CATALOG.open:
            raise ValueError("Open or create a catalog first")
        return cat.open_db()

    @staticmethod
    def need_catalog(write=False):
        if not CATALOG.open:
            raise ValueError("Open or create a catalog first")
        if write and CATALOG.readonly:
            raise Busy("This catalog is read-only")

    def ping(self, qs):
        self.send_json(200, {"ok": True, "app": "lto-catalog", "pid": os.getpid(), "port": self.port,
                             "version": BUILD_ID, "code_root": str(cat.HERE),
                             "db_path": str(CATALOG.path) if CATALOG.open else None,
                             "activity": self.worker.activity})

    def shutdown(self, qs):
        try:
            with cat.drive_lock(blocking=False, grace_s=2.0):
                if not self.worker.try_close():
                    raise Busy(self.worker.busy_reason())
        except cat.DriveBusy:
            raise Busy("The drive is in use; wait for the tape job to finish")
        self.send_json(200, {"ok": True})
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def status(self, qs):
        self.send_json(200, dict(self.worker.snapshot(), ok=True, log=self.worker.recent_log(),
                                 catalog=CATALOG.info()))

    def events(self, qs):
        q = self.broker.subscribe()
        try:
            self._headers(200, "text/event-stream", extra={"Connection": "keep-alive"})
            first = dict(self.worker.snapshot(), log=self.worker.recent_log(), catalog=CATALOG.info())
            self.wfile.write(f"retry: 2000\nevent: hello\ndata: {json.dumps(first, default=str)}\n\n".encode())
            self.wfile.flush()
            self.worker.wake()
            while True:
                try:
                    msg = q.get(timeout=15)
                except queue.Empty:
                    msg = b": keepalive\n\n"
                self.wfile.write(msg)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.broker.unsubscribe(q)
            self.close_connection = True

    def drive_check(self, qs):
        self.worker.submit("check_status")
        self.send_json(202, {"ok": True})

    def drive_scan(self, qs):
        self.need_catalog(write=True)
        b = self.body()
        self.worker.submit("scan", notes=cat.clean_text(b.get("notes")), eject=as_bool(b.get("eject")),
                           force=as_bool(b.get("force")), deep_scan=as_bool(b.get("deep_scan")),
                           chime=as_bool(b.get("chime"), True))
        self.send_json(202, {"ok": True})

    def conveyor_start(self, qs):
        self.need_catalog(write=True)
        b = self.body()
        self.worker.submit("start_conveyor", eject=as_bool(b.get("eject"), True),
                           chime=as_bool(b.get("chime"), True), deep_scan=as_bool(b.get("deep_scan")))
        self.send_json(202, {"ok": True})

    def drive_stop(self, qs):
        self.send_json(200, {"ok": True, "stopped": self.worker.stop()})

    def drive_restore(self, qs):
        self.need_catalog()
        b = self.body()
        serial, items, dest = b.get("serial"), b.get("items"), b.get("dest")
        if not isinstance(serial, str) or not serial.strip():
            raise ValueError("serial is required")
        if not isinstance(items, list) or not items or len(items) > MAX_RESTORE_ITEMS:
            raise ValueError(f"items must be a list of 1..{MAX_RESTORE_ITEMS} restore items")
        clean = []
        for it in items:
            if not isinstance(it, dict) or it.get("type") not in ("tape", "dir", "file"):
                raise ValueError("each item needs type 'tape', 'dir' or 'file'")
            c = {"type": it["type"]}
            if it.get("path") is not None:
                if not isinstance(it["path"], str):
                    raise ValueError("item path must be a string")
                c["path"] = it["path"]
            if it.get("file_id") is not None:
                c["file_id"] = int(it["file_id"])
            if c["type"] == "dir" and "path" not in c:
                raise ValueError("a folder item needs a path")
            if c["type"] == "file" and "path" not in c and "file_id" not in c:
                raise ValueError("a file item needs a file_id or a path")
            clean.append(c)
        if not isinstance(dest, str) or not dest.strip():
            raise ValueError("choose a destination folder")
        dest = os.path.expanduser(dest.strip())
        if not os.path.isabs(dest):
            raise ValueError("the destination must be a full path, like ~/Desktop/LTO Restores")
        with CATALOG.reader() as conn:
            t = get_tape(conn, serial)
        if not t:
            return self.err(404, "no such tape")
        self.worker.submit("restore", serial=serial, items=clean, dest=dest, eject=as_bool(b.get("eject")),
                           chime=as_bool(b.get("chime"), True))
        self.send_json(202, {"ok": True})

    def _pick(self, statement, *argv):
        # User-supplied text goes in argv only and is never interpolated into the script.
        script = ["on run argv", "tell current application to activate", f"return POSIX path of ({statement})",
                  "end run"]
        try:
            p = subprocess.run(["osascript"] + [a for line in script for a in ("-e", line)] + list(argv),
                               capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            return self.send_json(200, {"ok": False, "cancelled": True, "error": "timed out"})
        except OSError as e:
            return self.err(500, f"cannot open the file picker: {e}")
        path = (p.stdout or "").strip()
        if p.returncode != 0 or not path:
            return self.send_json(200, {"ok": False, "cancelled": True})
        if len(path) > 1:
            path = path.rstrip("/")
        self.send_json(200, {"ok": True, "path": path})

    def choose_folder(self, qs):
        self._pick('choose folder with prompt "Choose restore destination"')

    def choose_file(self, qs):
        self._pick('choose file with prompt "Open a catalog (a .db file)"')

    SAVE_PROMPTS = {"new": "Name the new catalog. It is created as a folder holding catalog.db.",
                    "export-db": "Save a browse-only copy of the catalog",
                    "export-folder": "Name the folder for the catalog and its tape indexes"}

    def choose_save(self, qs):
        b = self.body()
        prompt = self.SAVE_PROMPTS.get(b.get("purpose"))
        if prompt is None:
            raise ValueError("purpose must be one of " + ", ".join(self.SAVE_PROMPTS))
        name = b.get("default_name") if isinstance(b.get("default_name"), str) else ""
        self._pick("choose file name with prompt (item 1 of argv) default name (item 2 of argv) "
                   "default location (path to documents folder)", prompt, name.replace("/", "-")[:200])

    def catalog(self, qs):
        info = CATALOG.info()
        if CATALOG.open and as_bool(qs.get("sizes", [None])[0]):
            with CATALOG.reader() as conn:
                files = [common.resolve_in_catalog(r) for r in cat.tape_index_files(conn)]
            info["db_bytes"] = CATALOG.path.stat().st_size
            info["index_bytes"] = sum(f.stat().st_size for f in files if f.is_file())
        self.send_json(200, dict(info, ok=True))

    def _path_arg(self, b):
        v = b.get("path")
        if not isinstance(v, str) or not v.strip():
            raise ValueError("path is required")
        v = Path(os.path.expanduser(v.strip()))
        if not v.is_absolute():
            raise ValueError("the path must be a full path, like ~/Documents/Tapes/catalog.db")
        return v

    def _restart_into(self, db):
        global RESTART_ARGV
        common.remember_catalog(db)
        RESTART_ARGV = restart_argv(db, self.port)
        self.send_json(200, {"ok": True, "restarting": True, "db_path": str(db)})
        self.wfile.flush()
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def catalog_new(self, qs):
        target = self._path_arg(self.body())
        db = target if target.suffix.lower() == ".db" else target / "catalog.db"
        if db.exists():
            raise ValueError(f"There is already a catalog at {db}; use Open catalog")
        if not self.worker.try_close():
            raise Busy(self.worker.busy_reason())
        try:
            db.parent.mkdir(parents=True, exist_ok=True)
            cat.open_db(db, create=True, backfill=False).close()
        except (OSError, cat.CatalogError) as e:
            self.worker.closing = False
            raise ValueError(f"Cannot create a catalog there: {e}")
        self._restart_into(db)

    def catalog_switch(self, qs):
        db = self._path_arg(self.body())
        if db.is_dir() and (db / "catalog.db").is_file():
            db = db / "catalog.db"
        if CATALOG.open and db == CATALOG.path:
            return self.send_json(200, {"ok": True, "restarting": False, "db_path": str(db)})
        if not self.worker.try_close():
            raise Busy(self.worker.busy_reason())
        try:
            cat.open_db(db, backfill=False).close()
        except cat.CatalogError:
            self.worker.closing = False
            raise
        self._restart_into(db)

    def catalog_export(self, qs):
        self.need_catalog()
        b = self.body()
        dest, full = self._path_arg(b), as_bool(b.get("include_indexes"))
        with self.worker.lock:
            if self.worker.activity in ("scanning", "deepscanning", "conveyor"):
                raise Busy("A scan is writing to the catalog; export when it finishes")
            if self.worker.exporting or self.worker.closing:
                raise Busy(self.worker.busy_reason())
            self.worker.exporting = True
        self.broker.publish("export", {"phase": "start"})
        conn = self.db()
        try:
            res = cat.export_catalog(conn, dest, include_indexes=full,
                                     on_progress=lambda d: self.broker.publish("export", d))
        except (cat.CatalogError, OSError, sqlite3.Error) as e:
            self.broker.publish("export", {"phase": "failed"})
            raise ValueError(f"Export failed: {e}")
        finally:
            conn.close()
            with self.worker.lock:
                self.worker.exporting = False
        self.broker.publish("export", {"phase": "done"})
        self.send_json(200, dict(res, ok=True))

    def catalog_reveal(self, qs):
        b = self.body()
        if b.get("path"):
            target = self._path_arg(b)
            if not target.exists():
                return self.err(404, f"{target} no longer exists")
        else:
            self.need_catalog()
            target = CATALOG.path
        subprocess.Popen(["open", "-R", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.send_json(200, {"ok": True})

    def drive_eject(self, qs):
        self.worker.submit("eject")
        self.send_json(202, {"ok": True})

    def tapes(self, qs):
        if not CATALOG.open:
            return self.send_json(200, {"ok": True, "tapes": []})
        with CATALOG.reader() as conn:
            tapes = get_tapes(conn)
        self.send_json(200, {"ok": True, "tapes": tapes})

    def tape_patch(self, qs, serial):
        self.need_catalog(write=True)
        b = self.body()
        fields = {k: b[k] for k in ("barcode", "label", "notes", "box") if k in b}
        if not fields:
            raise ValueError("nothing to update (barcode, label, notes, box)")
        for k, v in fields.items():
            if v is not None and not isinstance(v, str):
                raise ValueError(f"{k} must be a string")
            limit = MAX_FIELD.get(k, 2000)
            if v is not None and len(v.strip()) > limit:
                raise ValueError(f"{k} is longer than {limit} characters")
        conn = self.db()
        try:
            try:
                found = cat.update_tape_meta(conn, serial, **fields)
            except cat.TapeConflict as e:
                return self.err(409, str(e))
            if not found:
                return self.err(404, "no such tape")
            t = get_tape(conn, serial)
        finally:
            conn.close()
        self.broker.publish("tapes_changed", {"serial": serial})
        self.send_json(200, {"ok": True, "tape": t})

    def tape_delete(self, qs, serial):
        self.need_catalog(write=True)
        busy = "The drive is busy; wait or stop it before removing a tape"
        try:
            with cat.drive_lock(blocking=False, grace_s=2.0):
                if self.worker.activity != "idle":
                    raise Busy(busy)
                conn = self.db()
                try:
                    res = cat.delete_tape(conn, serial)
                except cat.ScanError as e:
                    return self.err(409, str(e))
                finally:
                    conn.close()
        except cat.DriveBusy:
            raise Busy(busy)
        if res is None:
            return self.err(404, "no such tape")
        self.broker.publish("tapes_changed", {"serial": serial, "removed": True, "promoted": res["promoted"]})
        self.send_json(200, {"ok": True, "removed": serial, "promoted": res["promoted"]})

    def tape_order(self, qs):
        self.need_catalog(write=True)
        order = self.body().get("order")
        conn = self.db()
        try:
            full = cat.set_tape_order(conn, order)
        finally:
            conn.close()
        self.broker.publish("tapes_changed", {"order": True})
        self.send_json(200, {"ok": True, "order": full})

    def tape_browse(self, qs, serial):
        with CATALOG.reader() as conn:
            t = get_tape(conn, serial)
            if not t:
                return self.err(404, "no such tape")
            res = browse(conn, t["mirror_of"] or serial, qs.get("dir", ["/"])[0], int_param(qs, "limit", 200, 1, 1000),
                         int_param(qs, "offset", 0, 0, 10 ** 9))
        if res is None:
            return self.err(404, "no such folder")
        self.send_json(200, dict(res, ok=True, tape=t))

    def file_xattrs(self, qs, fid):
        with CATALOG.reader() as conn:
            res = file_xattrs(conn, int(fid))
        if res is None:
            return self.err(404, "no such file")
        self.send_json(200, dict(res, ok=True))

    def search(self, qs):
        g = lambda k: (qs.get(k, [""])[0] or "").strip() or None
        with CATALOG.reader() as conn:
            res = search(conn, g("q"), g("tape"), g("format"), int_param(qs, "limit", 100, 1, 1000))
        self.send_json(200, dict(res, ok=True))

    def _file_filter(self, qs):
        g = lambda k: (qs.get(k, [""])[0] or "").strip() or None
        return file_filter(g("tape"), g("box"), g("ext"), g("sort"), g("dir"))

    def browse_all(self, qs):
        g = lambda k: (qs.get(k, [""])[0] or "").strip() or None
        sort = g("sort") or "name_asc"
        if sort not in BROWSE_SORTS:
            raise ValueError("sort must be one of " + ", ".join(BROWSE_SORTS))
        with CATALOG.reader() as conn:
            res = merged_browse(conn, g("dir"), g("tape"), g("box"), sort, int_param(qs, "limit", 200, 1, 1000),
                                int_param(qs, "offset", 0, 0, 10 ** 9))
        self.send_json(200, dict(res, ok=True))

    def files(self, qs):
        flt = self._file_filter(qs)
        with CATALOG.reader() as conn:
            res = list_files(conn, flt, int_param(qs, "limit", 100, 1, 1000), int_param(qs, "offset", 0, 0, 10 ** 9))
        self.send_json(200, dict(res, ok=True))

    def files_csv(self, qs):
        flt = self._file_filter(qs)
        # Closing the generator finalizes its cursor, so the pooled connection returns holding no snapshot.
        with CATALOG.reader() as conn, contextlib.closing(iter_files_csv(conn, flt)) as chunks:
            self.close_connection = True
            self._headers(200, "text/csv; charset=utf-8", extra={
                "Content-Disposition": 'attachment; filename="lto-catalog-all-files.csv"',
                "Connection": "close"})
            for chunk in chunks:
                self.wfile.write(chunk)
            self.wfile.flush()


SERIAL = r"/api/tapes/([^/]+)"
ROUTES = [
    ("GET", re.compile(r"/api/ping"), Handler.ping),
    ("GET", re.compile(r"/api/status"), Handler.status),
    ("GET", re.compile(r"/api/events"), Handler.events),
    ("GET", re.compile(r"/api/tapes"), Handler.tapes),
    ("GET", re.compile(SERIAL + r"/browse"), Handler.tape_browse),
    ("GET", re.compile(r"/api/files/(\d+)/xattrs"), Handler.file_xattrs),
    ("GET", re.compile(r"/api/search"), Handler.search),
    ("GET", re.compile(r"/api/browse"), Handler.browse_all),
    ("GET", re.compile(r"/api/files"), Handler.files),
    ("GET", re.compile(r"/api/files\.csv"), Handler.files_csv),
    ("POST", re.compile(r"/api/drive/check"), Handler.drive_check),
    ("POST", re.compile(r"/api/drive/scan"), Handler.drive_scan),
    ("POST", re.compile(r"/api/drive/conveyor/start"), Handler.conveyor_start),
    ("POST", re.compile(r"/api/drive/eject"), Handler.drive_eject),
    ("POST", re.compile(r"/api/drive/stop"), Handler.drive_stop),
    ("POST", re.compile(r"/api/drive/restore"), Handler.drive_restore),
    ("POST", re.compile(r"/api/choose-folder"), Handler.choose_folder),
    ("POST", re.compile(r"/api/choose-file"), Handler.choose_file),
    ("POST", re.compile(r"/api/choose-save"), Handler.choose_save),
    ("GET", re.compile(r"/api/catalog"), Handler.catalog),
    ("POST", re.compile(r"/api/catalog/new"), Handler.catalog_new),
    ("POST", re.compile(r"/api/catalog/switch"), Handler.catalog_switch),
    ("POST", re.compile(r"/api/catalog/export"), Handler.catalog_export),
    ("POST", re.compile(r"/api/catalog/reveal"), Handler.catalog_reveal),
    ("POST", re.compile(r"/api/shutdown"), Handler.shutdown),
    ("POST", re.compile(r"/api/tapes/order"), Handler.tape_order),
    ("PATCH", re.compile(SERIAL), Handler.tape_patch),
    ("DELETE", re.compile(SERIAL), Handler.tape_delete),
]


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def restart_argv(db, port):
    keep = [f for f in ("--stdin-lifeline", "--no-startup-check") if f in sys.argv[1:]]
    return ([sys.executable] + subprocess._args_from_interpreter_flags() + [os.path.abspath(sys.argv[0])]
            + ["--port", str(port), "--db", str(db)] + keep)


def watch_lifeline(httpd, worker):
    def run():
        try:
            while sys.stdin.buffer.read(1):
                pass
        except (OSError, ValueError):
            pass
        print(f"[{now_hms()}] The app closed; the server stops once the drive is idle.", flush=True)
        while not worker.try_close():
            time.sleep(2)
        httpd.shutdown()
    threading.Thread(target=run, name="lifeline", daemon=True).start()


def main(argv=None):
    global CATALOG, BUILD_ID
    p = argparse.ArgumentParser(description="LTO App web app (http://127.0.0.1:8765)")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help="port on 127.0.0.1 (default 8765)")
    p.add_argument("--db", metavar="PATH", help="the catalog file (default: the current catalog in settings)")
    p.add_argument("--stdin-lifeline", action="store_true",
                   help="stop (once idle) when stdin closes; LTO App.app holds it open")
    p.add_argument("--no-startup-check", action="store_true", help="do not check the drive at startup")
    args = p.parse_args(argv)

    BUILD_ID = build_id()
    CATALOG = Catalog.load(args.db)
    if CATALOG.problem:
        print(f"No catalog open: {CATALOG.problem}", file=sys.stderr, flush=True)
    broker = Broker()
    worker = DriveWorker(broker)
    Handler.worker, Handler.broker = worker, broker
    try:
        httpd = Server((HOST, args.port), Handler)
    except OSError as e:
        print(f"Cannot listen on {HOST}:{args.port}: {e}", file=sys.stderr)
        return 1
    port = httpd.server_address[1]
    Handler.port = port
    Handler.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    Handler.allowed_origins = {f"http://{h}" for h in Handler.allowed_hosts}
    worker.start()

    def stop(signum, frame):
        global RESTART_ARGV
        RESTART_ARGV = None  # a quit during a catalog switch stops instead of restarting
        worker.stop()
        threading.Thread(target=httpd.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if args.stdin_lifeline:
        watch_lifeline(httpd, worker)

    print(f"LTO App: http://{HOST}:{port} · catalog {CATALOG.path or '(none open)'} · build {BUILD_ID}",
          flush=True)
    if not args.no_startup_check:
        worker.submit("check_status")
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        CATALOG.close_readers()
    if RESTART_ARGV:
        print(f"Restarting on {RESTART_ARGV[RESTART_ARGV.index('--db') + 1]}", flush=True)
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(RESTART_ARGV[0], RESTART_ARGV)
    print("LTO App server stopped.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
