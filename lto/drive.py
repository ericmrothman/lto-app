"""The drive: one bin/lto_read process per SCSI operation, the cross-process drive lock, MAM helpers."""
import contextlib
import fcntl
import json
import os
import subprocess
import sys
import threading
import time

from . import common


# --------------------------------------------------------------------------- #
# Drive lock: one process at a time talks to the drive (CLI scan/watch, web server)
# --------------------------------------------------------------------------- #
class DriveBusy(Exception):
    def __init__(self, msg, local=False):
        super().__init__(msg)
        self.local = local          # held by another thread of this same process


_drive_rlock = threading.RLock()   # serializes threads in this process; the flock serializes processes
_drive_depth = 0                    # nesting depth of the owning thread (guarded by _drive_rlock)
_drive_file = None                  # the one open lock-file fd while depth > 0


def _acquire_flock(fd, blocking, deadline):
    """Exclusive flock on fd. Non-blocking: retry every 50 ms until deadline, then BlockingIOError."""
    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
    while True:
        try:
            fcntl.flock(fd, flags)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _open_drive_lock(blocking, deadline):
    """Open and flock DRIVE_LOCK_PATH, write our PID into it (a hint for people), return the open file."""
    common.DRIVE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    f = open(common.DRIVE_LOCK_PATH, "a+")
    try:
        _acquire_flock(f.fileno(), blocking, deadline)
    except BlockingIOError:
        f.close()
        raise DriveBusy("the drive is in use by another LTO App process (CLI or web app)")
    except BaseException:
        f.close()
        raise
    with contextlib.suppress(OSError):
        f.seek(0)
        f.truncate()
        f.write(f"{os.getpid()}\n")
        f.flush()
    return f


@contextlib.contextmanager
def drive_lock(blocking=False, grace_s=1.5):
    """Advisory flock on DRIVE_LOCK_PATH (one per Mac, not per catalog), re-entrant within a thread.
    Non-blocking callers wait up to grace_s for the thread lock and the flock together, so the web app's
    brief background probe never fails a CLI command, then raise DriveBusy. grace_s=0 gives up at once."""
    global _drive_depth, _drive_file
    deadline = time.monotonic() + (0 if blocking else max(0.0, grace_s))   # one budget for both locks
    if blocking:
        got = _drive_rlock.acquire()
    elif grace_s > 0:
        got = _drive_rlock.acquire(timeout=grace_s)
    else:
        got = _drive_rlock.acquire(blocking=False)
    if not got:
        raise DriveBusy("the drive is in use by another task in this LTO App process", local=True)
    try:
        if _drive_depth == 0:
            _drive_file = _open_drive_lock(blocking, deadline)
        _drive_depth += 1
    except BaseException:
        _drive_rlock.release()      # flock failed: depth untouched
        raise
    try:
        yield
    finally:
        _drive_depth -= 1
        if _drive_depth == 0:
            f, _drive_file = _drive_file, None
            f.close()               # closing releases the flock
        _drive_rlock.release()


# --------------------------------------------------------------------------- #
# Drive access via bin/lto_read
# --------------------------------------------------------------------------- #
class DriveError(Exception):
    pass


def sense_str(d):
    if not d:
        return "?"
    if d.get("sense"):
        desc = d.get("sense_desc")
        return d["sense"] + (f" ({desc})" if desc else "")
    if d.get("error"):
        return d["error"]
    if d.get("scsi_status_name") and d.get("scsi_status_name") != "GOOD":
        return d["scsi_status_name"]
    return f"kr={d.get('kr_hex', '?')}"


def lto(*args, check=False, on_start=None):
    """Run one lto_read operation; return its JSON. Ctrl-C lets the child release the drive.
    on_start(proc) / on_start(None) brackets the child's lifetime so a caller can cancel it."""
    if not common.LTO_READ.exists():
        raise DriveError(f"{common.LTO_READ} not built (run make)")
    cmd = [str(common.LTO_READ)] + [str(a) for a in args]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
    if on_start:
        on_start(proc)
    try:
        out, _ = proc.communicate()
    except KeyboardInterrupt:
        # The child got the same SIGINT: it finishes its in-flight command and
        # releases the drive. A second Ctrl-C forces it to release immediately.
        print("\n[waiting for lto_read to release the drive — Ctrl-C again to force]", file=sys.stderr)
        try:
            proc.wait()
        except KeyboardInterrupt:
            proc.wait()
        raise
    finally:
        if on_start:
            on_start(None)
    lines = [ln for ln in (out or "").splitlines() if ln.strip()]
    try:
        data = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        data = {"ok": False, "error": "unparseable lto_read output", "raw": out}
    data["_rc"] = proc.returncode
    if not data:
        data = {"ok": False, "error": f"no output (rc={proc.returncode})", "_rc": proc.returncode}
    if check and not data.get("ok"):
        raise DriveError(f"{args[0]} failed: {sense_str(data)}")
    return data


SIGINT_MSG = "[stopping: waiting for lto_read to finish its current read — Ctrl-C again to force]"


def _drain(proc):
    """Read the child's stdout to its end, discarding it, so a child with a full pipe can still exit."""
    with contextlib.suppress(OSError, ValueError):
        for _ in proc.stdout:
            pass


def _ndjson_dict(line):
    """One NDJSON line as a dict, or None for anything else (a stray print, a torn line)."""
    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        return None
    return msg if isinstance(msg, dict) else None


def run_stream(exe, *args, on_event=None, on_start=None, sigint_msg=None):
    """Run a streaming tool (lto_read extract / bru-scan), passing each NDJSON object to on_event.
    Returns the summary: the last object typed "done" or untyped (an open or usage error), never a file
    event that happens to carry "ok"; plus "_rc" and "_interrupted". on_start(proc) / on_start(None)
    brackets the child so a caller can signal it.

    Ctrl-C reaches the child too. The 1st press prints sigint_msg and keeps dispatching, so a file the
    reader finishes is still kept; the 2nd stops dispatching and only drains for the summary; the 3rd
    kills the child. If on_event raises, the child is terminated and reaped before the exception
    propagates, so the drive is free by the time the caller's cleanup rewinds it."""
    proc = subprocess.Popen([str(exe)] + [str(a) for a in args], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, text=True, errors="replace")
    if on_start:
        on_start(proc)
    summary, presses = None, 0
    try:
        while True:
            # on_event stays inside this try: a Ctrl-C during it counts as a press, not a failure.
            try:
                line = proc.stdout.readline()
                if not line:
                    break
                msg = _ndjson_dict(line)
                if msg is None:
                    continue
                if msg.get("type") == "done" or "type" not in msg:
                    summary = msg
                if on_event and presses < 2:
                    on_event(msg)
            except KeyboardInterrupt:
                presses += 1
                if presses == 1 and sigint_msg:
                    print("\n" + sigint_msg, file=sys.stderr)
                if presses >= 3:
                    with contextlib.suppress(OSError):
                        proc.kill()
        rc = _reap(proc)
    except BaseException:
        with contextlib.suppress(OSError):
            proc.terminate()
        _drain(proc)
        _reap(proc)
        raise
    finally:
        if on_start:
            on_start(None)
    out = dict(summary) if summary else {"ok": False, "error": f"{exe.name} exited without a summary (rc={rc})"}
    out["_rc"] = rc
    out["_interrupted"] = presses > 0
    return out


def _reap(proc):
    """proc.wait() through any Ctrl-C; the child is killed if Ctrl-C comes while waiting."""
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:
            with contextlib.suppress(OSError):
                proc.kill()


def was_stopped(s):
    """A run_stream summary from lto_read: stopped (SIGTERM or Ctrl-C), forced to release, or killed."""
    rc = s.get("_rc")
    return bool(s.get("stopped") or s.get("_interrupted") or s.get("error") == "interrupted"
                or (rc is not None and rc < 0))


def finish_tape(eject, log=None, record=None, ensure_p0=False):
    """Unload the tape (eject) or rewind it, logging any failure to log. record, if given, keeps the raw
    results (final_unload / final_rewind / final_locate). ensure_p0 also locates to partition 0 when the
    rewind left partition 1 current. Returns the unload or rewind result."""
    say = log or (lambda m: None)
    if eject:
        say("Ejecting the tape.")
        u = lto("unload")
        if record is not None:
            record["final_unload"] = u
        if not u.get("ok"):
            say(f"WARNING: unload failed: {sense_str(u)}")
        return u
    rw = lto("rewind")
    if record is not None:
        record["final_rewind"] = rw
    if not rw.get("ok"):
        say(f"WARNING: rewind failed: {sense_str(rw)}")
    elif ensure_p0 and (rw.get("position") or {}).get("partition", 0) != 0:
        loc = lto("locate", "--partition", 0, "--block", 0)
        if record is not None:
            record["final_locate"] = loc
    return rw


# --------------------------------------------------------------------------- #
# MAM helpers
# --------------------------------------------------------------------------- #
def mam_attrs(mam):
    return {a["id_num"]: a for a in (mam or {}).get("attributes", [])} if mam and mam.get("ok") else {}


def attr_val(attrs, ident):
    a = attrs.get(ident)
    if not a:
        return None
    v = a.get("value")
    return v.strip() if isinstance(v, str) else v


def attr_bytes(attrs, ident):
    a = attrs.get(ident)
    return bytes.fromhex(a["hex"]) if a and a.get("hex") is not None else None


def to_sqlite_int(v):
    if v is None:
        return None
    v = int(v)
    return v - (1 << 64) if v >= (1 << 63) else v
