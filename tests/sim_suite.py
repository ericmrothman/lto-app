#!/usr/bin/env python3
"""End-to-end read-path tests against the tape simulator (src/lto_sim.h). Never touches a real drive,
the real catalog, settings or drive lock: every child process gets LTO_SIM_TAPE, LTO_CATALOG_SETTINGS,
LTO_CATALOG_LOCK and --db under one scratch folder (LTO_TEST_ROOT, default /tmp/lto_sim_suite).

Tapes are built in pure Python (TapeImage below) straight into the simulator's on-disk format: LTFS
volumes laid out the way an LTFS writer lays them out, and BRU PE archives in 2 KiB blocks.

    /usr/bin/python3 tests/sim_suite.py [--keep] [test ...]

Tests: ltfs_closed, ltfs_unclosed, ua, mirror_junk, bru, bru_spanned, run_stream, enospc, migrate, v7_fts,
readonly_v6, reader_pool. Needs `make` first (bin/lto_read).
"""
import base64
import hashlib
import json
import os
import random
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ROOT = Path(os.environ.get("LTO_TEST_ROOT", "/tmp/lto_sim_suite"))
PY = "/usr/bin/python3"
RESULTS = []
# Scratch settings and lock for this process too, before anything imports the lto package.
os.environ.update(LTO_CATALOG_SETTINGS=str(ROOT / "settings.json"), LTO_CATALOG_LOCK=str(ROOT / "drive.lock"))
os.environ.pop("LTO_CATALOG_DB", None)
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def env_for(drive, catalog):
    e = dict(os.environ)
    e.update(LTO_SIM_TAPE=str(drive), LTO_CATALOG_SETTINGS=str(ROOT / "settings.json"),
             LTO_CATALOG_LOCK=str(ROOT / "drive.lock"), LTO_CATALOG_DB=str(catalog))
    for k in ("LTO_SIM_UA_AT_OP", "LTO_SIM_EOM_AT_BYTES"):
        e.pop(k, None)
    assert str(e["LTO_SIM_TAPE"]).startswith(str(ROOT)), "refusing: not a scratch simulator"
    return e


def cli(drive, catalog, *args, extra_env=None, check=True):
    e = env_for(drive, catalog)
    e.update(extra_env or {})
    p = subprocess.run([PY, "-B", str(REPO / "lto_catalog.py"), "--db", str(catalog)] + [str(a) for a in args],
                       env=e, capture_output=True, text=True, cwd=str(REPO))
    if check and p.returncode != 0:
        raise AssertionError(f"lto_catalog {' '.join(map(str, args))} -> rc {p.returncode}\n{p.stdout}\n{p.stderr}")
    return p


def tool(drive, catalog, exe, *args, extra_env=None):
    e = env_for(drive, catalog)
    e.update(extra_env or {})
    p = subprocess.run([str(REPO / "bin" / exe)] + [str(a) for a in args], env=e, capture_output=True, text=True)
    return json.loads(p.stdout.strip().splitlines()[-1])


def insert(drive, tape):
    """Put sim tape folder `tape` in sim drive `drive`."""
    drive.mkdir(parents=True, exist_ok=True)
    tape.mkdir(parents=True, exist_ok=True)
    cur = drive / "current"
    if cur.is_symlink() or cur.exists():
        cur.unlink()
    cur.symlink_to(tape)
    with_unloaded = drive / "unloaded"
    if with_unloaded.exists():
        with_unloaded.unlink()


def tape_config(tape, **kv):
    tape.mkdir(parents=True, exist_ok=True)
    (tape / "config").write_text("".join(f"{k}={v}\n" for k, v in kv.items()))


def records(tape, part):
    idx = (tape / f"p{part}.idx").read_bytes()
    dat = (tape / f"p{part}.dat").read_bytes()
    out = []
    for i in range(0, len(idx), 16):
        off, n, typ = struct.unpack("<QII", idx[i:i + 16])
        out.append(("FM", None) if typ == 1 else ("DATA", dat[off:off + n]))
    return out


def md5s(folder):
    """tape-relative NFC path -> md5 for every file under folder."""
    out = {}
    for dirpath, _, files in os.walk(folder):
        for f in files:
            p = os.path.join(dirpath, f)
            rel = unicodedata.normalize("NFC", os.path.relpath(p, folder))
            out[rel] = hashlib.md5(Path(p).read_bytes()).hexdigest()
    return out


def fresh(path):
    path = Path(path)
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path


def check(name, cond, detail=""):
    detail = str(detail)
    RESULTS.append((name, bool(cond), detail))
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + detail) if detail and not cond else ''}", flush=True)
    return cond


def summary_of(p):
    return p.stdout + p.stderr


# --------------------------------------------------------------------------- #
# Simulator tape images: pN.idx (16 bytes per object: offset, length, type 0 data / 1 filemark),
# pN.dat (record bytes back to back) and state (partitions, VCR, serial, MAM host attributes).
# --------------------------------------------------------------------------- #
class TapeImage:
    def __init__(self, folder, nparts, caps_mib=(36476, 1386103)):
        self.folder = fresh(folder)
        self.nparts, self.caps = nparts, caps_mib
        self.dat = [open(self.folder / f"p{p}.dat", "wb") for p in range(nparts)]
        self.idx = [open(self.folder / f"p{p}.idx", "wb") for p in range(nparts)]
        self.off, self.n = [0] * nparts, [0] * nparts
        self.attrs = []

    def rec(self, part, data):
        """Append one record; returns its block number."""
        self.dat[part].write(data)
        self.idx[part].write(struct.pack("<QII", self.off[part], len(data), 0))
        self.off[part] += len(data)
        self.n[part] += 1
        return self.n[part] - 1

    def fm(self, part):
        self.idx[part].write(struct.pack("<QII", self.off[part], 0, 1))
        self.n[part] += 1
        return self.n[part] - 1

    def attr(self, part, ident, fmt, value, width=None, pad=b" "):
        """MAM attribute: part -1 for host attributes, the real partition for 0x080C (VCI)."""
        v = bytes(value)
        if width:
            v = v[:width].ljust(width, pad)
        assert len(v) <= 160
        self.attrs.append(f"attr {part} {ident:04x} {fmt} {v.hex()}")

    def close(self, serial, vcr):
        for f in self.dat + self.idx:
            f.close()
        caps = [c * 1024 * 1024 for c in self.caps] + [0, 0]
        state = [f"nparts {self.nparts}", "part 0", "blk 0", "buffered 1", "blocklen 0", "dce 1", f"vcr {vcr}",
                 "written_life 0", "loads 1", f"serial {serial}", f"cap0 {caps[0]}",
                 f"cap1 {caps[1] if self.nparts > 1 else 0}"] + self.attrs
        (self.folder / "state").write_text("\n".join(state) + "\n")


# --------------------------------------------------------------------------- #
# LTFS fixtures
# --------------------------------------------------------------------------- #
LTFS_BLOCK = 524288
FIX_CREATOR = "sim_suite fixture builder"


def xxh64(data):
    """XXH64, seed 0, as 16 lowercase hex digits (pure Python: test-sized inputs only)."""
    P1, P2, P3, P4, P5 = (11400714785074694791, 14029467366897019727, 1609587929392839161,
                          9650029242287828579, 2870177450012600261)
    M = (1 << 64) - 1
    rotl = lambda x, r: ((x << r) | (x >> (64 - r))) & M
    rnd = lambda acc, v: (rotl((acc + v * P2) & M, 31) * P1) & M
    le = lambda p, k: int.from_bytes(data[p:p + k], "little")
    n, p = len(data), 0
    if n >= 32:
        v = [(P1 + P2) & M, P2, 0, (-P1) & M]
        while p + 32 <= n:
            v = [rnd(v[i], le(p + 8 * i, 8)) for i in range(4)]
            p += 32
        h = (rotl(v[0], 1) + rotl(v[1], 7) + rotl(v[2], 12) + rotl(v[3], 18)) & M
        for x in v:
            h = ((h ^ rnd(0, x)) * P1 + P4) & M
    else:
        h = P5
    h = (h + n) & M
    while p + 8 <= n:
        h = (rotl(h ^ rnd(0, le(p, 8)), 27) * P1 + P4) & M
        p += 8
    if p + 4 <= n:
        h = (rotl(h ^ ((le(p, 4) * P1) & M), 23) * P2 + P3) & M
        p += 4
    while p < n:
        h = (rotl(h ^ ((data[p] * P5) & M), 11) * P1) & M
        p += 1
    h ^= h >> 33
    h = (h * P2) & M
    h ^= h >> 29
    h = (h * P3) & M
    h ^= h >> 32
    return f"{h:016x}"


def ltfs_time(ns):
    s, frac = divmod(int(ns), 10 ** 9)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(s)) + f".{frac:09d}Z"


def _xml_name(tag, s):
    """<name>/<key>: percent-encoded when XML 1.0 cannot carry it (C0 controls, like Icon\\r)."""
    esc = lambda t: t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if not any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        return f"<{tag}>{esc(s)}</{tag}>\n"
    enc = "".join(f"%{ord(c):02X}" if ord(c) < 0x20 or ord(c) == 0x7F or c == "%" else c for c in s)
    return f'<{tag} percentencoded="true">{esc(enc)}</{tag}>\n'


def entry(path, data=None, mtime=None, hashes="both", is_dir=False):
    """One LTFS fixture item. data: bytes, or a callable returning bytes (built when written)."""
    return {"path": path, "data": data, "mtime": mtime or "2026-01-02T03:04:05.000000000Z", "hashes": hashes,
            "is_dir": is_dir}


def gen_entries(spec, seed, hashes="both"):
    """[(path, size)] -> entries with seeded random content (a path ending in '/' is a folder)."""
    rnd = random.Random(seed)
    out = []
    for i, (rel, size) in enumerate(spec):
        mtime = ltfs_time((1767225600 + i * 3601) * 10 ** 9 + i * 1000)
        if rel.endswith("/"):
            out.append(entry("/" + rel.rstrip("/"), mtime=mtime, is_dir=True))
        else:
            s = rnd.randrange(1 << 30)
            out.append(entry("/" + rel, lambda n=size, s=s: random.Random(s).randbytes(n), mtime, hashes))
    return out


def with_parents(entries):
    """Add missing parent folders, then order like an LTFS writer: folder before contents, siblings by name."""
    have = {e["path"] for e in entries}
    out = list(entries)
    for e in entries:
        d = e["path"].rsplit("/", 1)[0]
        while d and d not in have:
            have.add(d)
            out.append(entry(d, mtime="2026-01-01T00:00:00.000000000Z", is_dir=True))
            d = d.rsplit("/", 1)[0]
    return sorted(out, key=lambda e: e["path"].split("/"))


def write_files(img, entries, uid0):
    """Data records for the files on partition 1 (LTFS_BLOCK records, last one short); fills each entry's
    length, extent, hashes and fileuid."""
    for i, e in enumerate(entries):
        e["uid"] = uid0 + i
        if e["is_dir"]:
            continue
        data = e["data"]() if callable(e["data"]) else (e["data"] or b"")
        e["length"], e["start"] = len(data), None
        for off in range(0, len(data), LTFS_BLOCK):
            b = img.rec(1, data[off:off + LTFS_BLOCK])
            e["start"] = b if e["start"] is None else e["start"]
        e["md5"] = hashlib.md5(data).hexdigest() if e["hashes"] in ("both", "md5") else None
        e["xxh"] = xxh64(data) if e["hashes"] in ("both", "xxh") else None


def index_xml(uuid, gen, loc, prev, label, entries, hiuid):
    """An LTFS 2.4 index. loc/prev: (partition letter, block)."""
    t = "2026-12-01T00:00:00.000000000Z"
    times = lambda m: (f"<readonly>false</readonly>\n<creationtime>{m}</creationtime>\n<changetime>{m}</changetime>\n"
                       f"<modifytime>{m}</modifytime>\n<accesstime>{m}</accesstime>\n<backuptime>{t}</backuptime>\n")
    kids = {}
    for e in entries:
        kids.setdefault(e["path"].rsplit("/", 1)[0] or "/", []).append(e)

    def emit(e, out):
        name = e["path"].rsplit("/", 1)[1]
        if e["is_dir"]:
            out.append("<directory>\n" + _xml_name("name", name) + times(e["mtime"]) + f"<fileuid>{e['uid']}</fileuid>\n"
                       "<contents>\n")
            for k in kids.get(e["path"], []):
                emit(k, out)
            out.append("</contents>\n</directory>\n")
            return
        xa = ""
        if e.get("md5") or e.get("xxh"):
            xa = "<extendedattributes>\n"
            if e.get("md5"):
                xa += f"<xattr>\n<key>{MD5_KEY}</key>\n<value>{e['md5'].upper()}</value>\n</xattr>\n"
            if e.get("xxh"):
                xa += f"<xattr>\n<key>{XXH_KEY}</key>\n<value>{e['xxh']}</value>\n</xattr>\n"
            xa += "</extendedattributes>\n"
        ext = ""
        if e["length"]:
            ext = (f"<extentinfo>\n<extent>\n<fileoffset>0</fileoffset>\n<partition>b</partition>\n"
                   f"<startblock>{e['start']}</startblock>\n<byteoffset>0</byteoffset>\n"
                   f"<bytecount>{e['length']}</bytecount>\n</extent>\n</extentinfo>\n")
        out.append("<file>\n" + _xml_name("name", name) + f"<length>{e['length']}</length>\n" + times(e["mtime"])
                   + f"<fileuid>{e['uid']}</fileuid>\n" + xa + ext + "</file>\n")

    out = ['<?xml version="1.0" encoding="UTF-8"?>\n<ltfsindex version="2.4.0">\n',
           f"<creator>{FIX_CREATOR}</creator>\n<volumeuuid>{uuid}</volumeuuid>\n",
           f"<generationnumber>{gen}</generationnumber>\n<updatetime>{t}</updatetime>\n",
           f"<location>\n<partition>{loc[0]}</partition>\n<startblock>{loc[1]}</startblock>\n</location>\n"]
    if prev:
        out.append(f"<previousgenerationlocation>\n<partition>{prev[0]}</partition>\n<startblock>{prev[1]}"
                   "</startblock>\n</previousgenerationlocation>\n")
    out.append("<allowpolicyupdate>true</allowpolicyupdate>\n<volumelockstate>unlocked</volumelockstate>\n"
               f"<highestfileuid>{hiuid}</highestfileuid>\n<directory>\n" + _xml_name("name", label) + times(t) +
               "<fileuid>1</fileuid>\n<contents>\n")
    for e in kids.get("/", []):
        emit(e, out)
    out.append("</contents>\n</directory>\n</ltfsindex>\n")
    return "".join(out).encode("utf-8")


def put_index(img, part, xml):
    """FM, index records, FM at the end of `part`; returns the index's first block."""
    img.fm(part)
    first = None
    for off in range(0, len(xml), LTFS_BLOCK):
        b = img.rec(part, xml[off:off + LTFS_BLOCK])
        first = b if first is None else first
    img.fm(part)
    return first


def vci(vcr, gen, block, uuid):
    """MAM 0x080C, 70 bytes: 08 | VCR (8) | generation (8) | index block (8) | 002B | 'LTFS\\0' uuid '\\0' 01."""
    return (bytes([8]) + vcr.to_bytes(8, "big") + gen.to_bytes(8, "big") + block.to_bytes(8, "big")
            + (43).to_bytes(2, "big") + b"LTFS\0" + uuid.encode() + b"\0\x01")


def build_ltfs(folder, barcode, label, batches, closed=True, tail=None, torn=False, serial=None, uuid=None):
    """An LTFS volume in the simulator's format, laid out like an LTFS writer: both partitions start
    VOL1, FM, label, FM, FM, generation-1 index, FM (index at block 5). Each batch of files goes to
    partition 1 followed by an index construct (FM, index, FM): generation 2, 3, ...

    closed: partition 0's index is rewritten with the last generation and both VCIs point at it.
    Not closed (a writer that died): partition 0 keeps generation 1, the partition 1 VCI names the last
    sync but the MAM VCR moved on, `tail` files sit after the last index, and torn=True ends partition 1
    with half of the next index. Returns (serial, uuid, every entry)."""
    serial = serial or ("SIM" + hashlib.md5(str(folder).encode()).hexdigest()[:7].upper())
    uuid = uuid or str(__import__("uuid").uuid5(__import__("uuid").NAMESPACE_URL, str(folder)))
    img = TapeImage(folder, 2)
    vol1 = (b"VOL1" + barcode.encode()[:6].ljust(6) + b"L").ljust(24) + b"LTFS"
    vol1 = vol1.ljust(79) + b"4"
    for p, letter in ((0, "a"), (1, "b")):
        lab = ('<?xml version="1.0" encoding="UTF-8"?>\n<ltfslabel version="2.4.0">\n'
               f"<creator>{FIX_CREATOR}</creator>\n<formattime>2026-12-01T00:00:00.000000000Z</formattime>\n"
               f"<volumeuuid>{uuid}</volumeuuid>\n<location>\n<partition>{letter}</partition>\n</location>\n"
               "<partitions>\n<index>a</index>\n<data>b</data>\n</partitions>\n"
               f"<blocksize>{LTFS_BLOCK}</blocksize>\n<compression>true</compression>\n</ltfslabel>\n")
        img.rec(p, vol1)
        img.fm(p)
        img.rec(p, lab.encode())
        img.fm(p)
    # partition 0's index construct (blocks 4..6) goes on last: generation 1, or the final one when closed
    assert put_index(img, 1, index_xml(uuid, 1, ("b", 5), None, label, [], 1)) == 5
    done, gen, prev, uid = [], 1, ("b", 5), 2
    for batch in batches:
        batch = with_parents(batch)
        write_files(img, batch, uid)
        uid += len(batch)
        done = with_parents(done + batch)
        gen += 1
        x = img.n[1] + 1
        put_index(img, 1, index_xml(uuid, gen, ("b", x), prev, label, done, uid - 1))
        prev = ("b", x)
    vcr = 1000 + gen
    if closed:
        img.attr(0, 0x080C, 0, vci(vcr, gen, 5, uuid))
        img.attr(1, 0x080C, 0, vci(vcr, gen, prev[1], uuid))
    else:
        img.attr(0, 0x080C, 0, vci(vcr - gen + 1, 1, 5, uuid))
        img.attr(1, 0x080C, 0, vci(vcr, gen, prev[1], uuid))
        vcr += 50                       # data written after the last sync moved the VCR on
        if tail:
            tail = with_parents(tail)
            write_files(img, tail, uid)
        if torn:
            x = img.n[1] + 1
            whole = index_xml(uuid, gen + 1, ("b", x), prev, label, with_parents(done + (tail or [])), uid + 99)
            img.fm(1)
            img.rec(1, whole[:len(whole) // 2])
    if closed:
        assert put_index(img, 0, index_xml(uuid, gen, ("a", 5), prev if gen > 1 else None, label, done,
                                           uid - 1)) == 5
    else:
        assert put_index(img, 0, index_xml(uuid, 1, ("a", 5), None, label, [], 1)) == 5
    img.attr(-1, 0x0800, 1, b"LTOCAT", 8)
    img.attr(-1, 0x0801, 1, b"LTFS", 32)
    img.attr(-1, 0x0802, 1, b"1.0", 8)
    img.attr(-1, 0x0803, 2, label.encode(), 160, b"\0")
    img.attr(-1, 0x0806, 1, barcode.encode(), 32)
    img.attr(-1, 0x080B, 1, b"2.4.0", 16)
    img.close(serial, vcr)
    return serial, uuid, done


def _lto_constants():
    global MD5_KEY, XXH_KEY
    from lto.restore import MD5_KEY, XXH_KEY     # the keys restore checks: never retyped here


def scan_and_restore(drive, tape, catalog_dir, dest, args=("--all",)):
    """A fresh catalog scans the tape and restores it; returns (scan output, {path: md5} restored, nfiles,
    restore output)."""
    db = fresh(catalog_dir) / "catalog.db"
    insert(drive, tape)
    s = cli(drive, db, "scan")
    con = sqlite3.connect(db)
    serial = con.execute("SELECT tape_serial FROM tapes").fetchone()[0]
    nfiles = con.execute("SELECT COUNT(*) FROM files WHERE is_dir = 0").fetchone()[0]
    con.close()
    if dest.exists():
        shutil.rmtree(dest)
    if not nfiles:
        return summary_of(s), {}, 0, ""
    r = cli(drive, db, "restore", serial, *args, "--dest", dest)
    assert "0 mismatched" in r.stdout and " 0 without a hash" in r.stdout, r.stdout + r.stderr
    return summary_of(s), md5s(next(dest.iterdir())), nfiles, summary_of(r)


def want_md5s(entries, prefix=""):
    out = {}
    for e in entries:
        if not e["is_dir"]:
            data = e["data"]() if callable(e["data"]) else (e["data"] or b"")
            out[(prefix + e["path"]).lstrip("/")] = hashlib.md5(data).hexdigest()
    return out


# --------------------------------------------------------------------------- #
# LTFS tests
# --------------------------------------------------------------------------- #
CLOSED_SPEC = [("Show/a.mov", 900000), ("Show/b/c.wav", LTFS_BLOCK * 3), ("Show/b/d.txt", 77),
               ("Show/b/e.bin", LTFS_BLOCK * 2 + 5), ("Show/empty", 0), ("Show/zz/", 0)]


def t_ltfs_closed():
    print("ltfs_closed: a cleanly closed LTFS tape scans coherent and restores with MD5 and XXH64 checks")
    drive = ROOT / "ltfs_drive"
    ents = gen_entries(CLOSED_SPEC, 1)
    ents[1]["hashes"] = "xxh"              # c.wav: only an XXH64 (restore falls back to it)
    ents[2]["hashes"] = "md5"
    serial, uuid, _ = build_ltfs(ROOT / "tapes" / "closed", "LTO01A", "Archive_01", [ents])
    check("pure-Python XXH64 matches the reference vectors (the 32-byte+ path is checked by the restore below)",
          xxh64(b"") == "ef46db3751d8e999" and xxh64(b"a") == "d24ec4f1a98c6e5b", xxh64(b"a"))
    r1 = records(ROOT / "tapes" / "closed", 1)
    check("partition 1 starts VOL1, FM, label, FM, FM, index, FM", [k for k, _ in r1[:7]] ==
          ["DATA", "FM", "DATA", "FM", "FM", "DATA", "FM"] and r1[0][1][:10] == b"VOL1LTO01A" and len(r1[0][1]) == 80
          and b"<ltfslabel" in r1[2][1] and b"<ltfsindex" in r1[5][1])
    digest = lambda: {f.name: hashlib.md5(f.read_bytes()).hexdigest() for f in (ROOT / "tapes" / "closed").glob("p*")}
    before = digest()
    s, got, n, r = scan_and_restore(drive, ROOT / "tapes" / "closed", ROOT / "cat_closed", ROOT / "rest_closed")
    check("the simulator left the tape's records byte-identical (O_RDONLY)", digest() == before and len(before) == 4)
    con = sqlite3.connect(ROOT / "cat_closed" / "catalog.db")
    row = con.execute("SELECT format, barcode, label, index_generation, coherent, volume_uuid, tape_serial "
                      "FROM tapes").fetchone()
    con.close()
    check("scan: LTFS, barcode, label from the root folder, generation 2, coherent",
          row[:5] == ("ltfs", "LTO01A", "Archive_01", 2, 1) and row[5] == uuid and row[6] == serial, row)
    check(f"restore: every file back with matching content ({n} files)", got == want_md5s(ents) and n == 5,
          f"{sorted(got)}")
    check("restore: 5 verified (MD5, or XXH64 where the index has only that)", "5 MD5 verified" in r or
          "MD5: 5 verified" in r, r[-400:])
    # A wrong XXH64 in the index must fail the file, not pass it.
    bad = ROOT / "cat_closed_badxxh"
    if bad.exists():
        shutil.rmtree(bad)
    shutil.copytree(ROOT / "cat_closed", bad)
    con = sqlite3.connect(bad / "catalog.db")
    con.execute("UPDATE file_xattrs SET value = '0000000000000000' WHERE key = ?", (XXH_KEY,))
    con.commit()
    con.close()
    p = cli(drive, bad / "catalog.db", "restore", "LTO01A", "--path", "/Show/b/c.wav", "--dest",
            fresh(ROOT / "rest_badxxh"), check=False)
    check("a wrong XXH64 is reported as a mismatch", p.returncode != 0 and "1 mismatched" in p.stdout, summary_of(p)[-400:])
    # Selective restore: one folder.
    p = cli(drive, ROOT / "cat_closed" / "catalog.db", "restore", "LTO01A", "--path", "/Show/b", "--dest",
            fresh(ROOT / "rest_closed_b"))
    got = md5s(next((ROOT / "rest_closed_b").iterdir()))
    check("restore one folder: exactly its files", got == {k: v for k, v in want_md5s(ents).items()
                                                            if k.startswith("Show/b/")}, sorted(got))


def t_ltfs_unclosed():
    print("ltfs_unclosed: a writer died after a periodic sync and mid-index -> the scan walks partition 1 back")
    drive = ROOT / "ltfs_drive"
    synced = gen_entries([("Proj/a.bin", 700000), ("Proj/sub/b.bin", LTFS_BLOCK + 1), ("Proj/c.txt", 9)], 2)
    later = gen_entries([("Proj/z_after/d.bin", 300000), ("Proj/z_after/e.bin", 5)], 3)
    tape = ROOT / "tapes" / "unclosed"
    build_ltfs(tape, "LTO02A", "Archive_02", [synced], closed=False, tail=later, torn=True)
    kinds = [k for k, _ in records(tape, 1)]
    check("partition 1 ends: sync index, FM, data, FM, torn index (no closing FM)",
          kinds[-1] == "DATA" and kinds[-2] == "FM" and b"<ltfsindex" in records(tape, 1)[-1][1], kinds[-8:])
    s, got, n, _ = scan_and_restore(drive, tape, ROOT / "cat_unclosed", ROOT / "rest_unclosed")
    con = sqlite3.connect(ROOT / "cat_unclosed" / "catalog.db")
    gen, coh = con.execute("SELECT index_generation, coherent FROM tapes").fetchone()
    con.close()
    check("both VCIs rejected (VCR moved on): EOD fallback", "VCI partition" in s and "rejected" in s, s[-1500:])
    check("the torn index is skipped", "torn" in s, s[-1500:])
    check("the periodic sync is recovered: generation 2, not coherent",
          gen == 2 and coh == 0 and "recovered index generation 2" in s, f"{gen} {coh}\n{s[-1500:]}")
    check("exactly the synced files are cataloged and restore with matching MD5s",
          n == 3 and got == want_md5s(synced), f"{n} {sorted(got)}")


def t_ua():
    print("ua: UNIT ATTENTION -> lto_read retries the command once")
    drive = ROOT / "ltfs_drive"
    tape = ROOT / "tapes" / "ua"
    ents = gen_entries([("UA/a.bin", 600000), ("UA/b.bin", 33)], 4)
    build_ltfs(tape, "LTO03A", "Archive_03", [ents])
    insert(drive, tape)
    db = ROOT / "x.db"
    r = tool(drive, db, "lto_read", "rewind", extra_env={"LTO_SIM_UA_AT_OP": "1"})
    check("REWIND met 6/29/00 and was retried: ok", r.get("ok") and '"ua_retried": true' in json.dumps(r)
          and '"ua_sense": "6/29/00"' in json.dumps(r), json.dumps(r)[:600])
    r = tool(drive, db, "lto_read", "rewind")
    check("without UNIT ATTENTION: no retry", r.get("ok") and '"ua_retried": true' not in json.dumps(r))
    ua = {"LTO_SIM_UA_AT_OP": "1"}
    r = tool(drive, db, "lto_read", "status", extra_env=ua)
    check("status: INQUIRY met UNIT ATTENTION, was retried, the drive reports ready",
          r.get("ok") and r["inquiry"].get("ua_retried") and (r.get("tur") or {}).get("state") == "ready", json.dumps(r)[:600])
    r = tool(drive, db, "lto_read", "mam", "--partition", 0, extra_env=ua)
    check("READ ATTRIBUTE retried: the MAM still names the barcode",
          r.get("ok") and any(a.get("id_num") == 0x0806 and a.get("value") == "LTO03A" for a in r.get("attributes", [])),
          json.dumps(r)[:600])
    r = tool(drive, db, "lto_read", "locate", "--partition", 1, "--block", 5, extra_env=ua)
    pos = r.get("position") or {}
    check("LOCATE retried after the reset: lands on partition 1 block 5", r.get("ok") and pos.get("partition") == 1
          and pos.get("block") == 5, json.dumps(r)[:600])
    s, got, n, _ = scan_and_restore(drive, tape, ROOT / "cat_ua", ROOT / "rest_ua")
    check("the same tape scans and restores normally afterwards", n == 2 and got == want_md5s(ents), s[-600:])


JUNK_REAL = [("Show/a.mov", 900000), ("Show/b/c.wav", 524288 * 3), ("Show/b/d.txt", 77)]
JUNK_LITTER = [("Show/._a.mov", 4096), ("Show/Icon\r", 0), ("Show/b/.Spotlight-V100/store.db", 3000)]


def t_mirror_junk():
    print("mirror_junk: A holds ._*, Icon\\r and a nested .Spotlight-V100, B does not -> linked; B restores A")
    drive = ROOT / "jk_drive"
    real = gen_entries(JUNK_REAL, 61)
    junk = gen_entries(JUNK_LITTER, 62)
    for e in real + junk:
        e["mtime"] = "2026-03-04T05:06:07.000000000Z"
    build_ltfs(ROOT / "tapes" / "jkA", "LTO04A", "Junk_A", [real + junk])
    build_ltfs(ROOT / "tapes" / "jkB", "LTO04B", "Junk_B", [real])
    db = fresh(ROOT / "cat_jk") / "catalog.db"
    insert(drive, ROOT / "tapes" / "jkA")
    cli(drive, db, "scan")
    con = sqlite3.connect(db)
    na = con.execute("SELECT COUNT(*) FROM files WHERE is_dir = 0").fetchone()[0]
    names = {r[0] for r in con.execute("SELECT name FROM files")}
    con.close()
    check("A cataloged with its litter (6 files, Icon\\r decoded)", na == 6 and "Icon\r" in names, f"{na} {names}")
    insert(drive, ROOT / "tapes" / "jkB")
    p = cli(drive, db, "scan")
    con = sqlite3.connect(db)
    rows = {r[0]: r[1:] for r in con.execute("SELECT barcode, tape_serial, mirror_of, content_hash FROM tapes")}
    nb = con.execute("SELECT COUNT(*) FROM files WHERE tape_serial = ?", (rows["LTO04B"][0],)).fetchone()[0]
    con.close()
    a, b = rows.get("LTO04A"), rows.get("LTO04B")
    check("B is linked as a mirror of A by its v2 content hash (litter left out), no file rows of its own",
          a and b and b[1] == a[0] and a[2] == b[2] and (a[2] or "").startswith("v2:") and nb == 0,
          f"{rows}\n{summary_of(p)[-600:]}")
    dest = fresh(ROOT / "rest_jk")
    p = cli(drive, db, "restore", "LTO04A", "--all", "--dest", dest, check=False)
    out = summary_of(p)
    got = md5s(next(dest.iterdir())) if any(dest.iterdir()) else {}
    check("restoring A from B succeeds: litter skipped, not failed", p.returncode == 0 and "Skipping 3 Finder file(s)" in out
          and "failed" not in out, out[-800:])
    check("every real file restored with a matching MD5", got == want_md5s(real), f"{sorted(got)}")


def mirror_catalog():
    """cat_mir: MR001A and its identical B copy MR001B, both scanned (B linked by mirror_of)."""
    db = ROOT / "cat_mir" / "catalog.db"
    if db.exists():
        return db
    drive = ROOT / "mir_drive"
    ents = gen_entries([("Show/a.mov", 900000), ("Show/b/c.wav", 524288 * 3), ("Show/b/d.txt", 77), ("Show/empty", 0)], 31)
    build_ltfs(ROOT / "tapes" / "mirA", "MR001A", "Mirror_01_A", [ents])
    build_ltfs(ROOT / "tapes" / "mirB", "MR001B", "Mirror_01_B", [ents])
    fresh(db.parent)
    for t in ("mirA", "mirB"):
        insert(drive, ROOT / "tapes" / t)
        cli(drive, db, "scan")
    return db


# --------------------------------------------------------------------------- #
# BRU PE fixtures: 2048-byte blocks, ASCII-hex header fields (see lto_read.c, bru-scan)
# --------------------------------------------------------------------------- #
BRU_BLK = 2048
BRU_TS = 1700000000                     # 2023-11-14T22:13:20Z
BRU_HOST = ("Darwin", "studio", "22.6.0", "arm64")


def _hexf(b, off, width, v):
    b[off:off + width] = f"{v:x}".rjust(width).encode()


def bru_block(magic, blk, ts, bufsize, path=b"", file_blk=0, seq=0, payload=b"", poff=0x100):
    b = bytearray(BRU_BLK)
    b[0:len(path[:128])] = path[:128]
    for off in range(0x80, 0xB0, 8):
        _hexf(b, off, 8, 0)
    _hexf(b, 0x88, 8, blk)
    _hexf(b, 0x90, 8, file_blk)
    _hexf(b, 0x98, 8, ts)
    _hexf(b, 0xA0, 8, bufsize)
    b[0xB0:0xB4] = magic
    _hexf(b, 0xB4, 4, 0)                 # volume number: set when the block is put on a tape
    _hexf(b, 0xC4, 8, seq)
    _hexf(b, 0xDC, 4, len(payload))
    b[poff:poff + len(payload)] = payload
    return b


def bru_archive(entries, ts, bufsize, label, command):
    """One BRU archive as a list of 2048-byte blocks numbered from 0: a 1234 volume header, then per entry
    a 2345 header (first 1 KiB of data at 0x400), an optional 6789 xattr block, 3456 data blocks (1792 bytes
    each at 0x100), and a 4567 trailer. entries: (kind 'dir'|'file', path, data, mtime, xattr)."""
    h = bru_block(b"1234", 0, ts, bufsize, poff=0x100, payload=b"")
    h[0x100:0x100 + 23] = b"*** BRU BACKUP DATA ***"
    _hexf(h, 0xDC, 4, 0)
    for off, s, n in ((0x1D0, label, 64), (0x210, BRU_HOST[0], 9), (0x219, BRU_HOST[1], 9), (0x222, BRU_HOST[2], 9),
                      (0x234, BRU_HOST[3], 9), (0x2A1, command, 512)):
        h[off:off + len(s[:n - 1])] = s[:n - 1].encode()
    blocks = [h]
    for seq, (kind, path, data, mtime, xattr) in enumerate(entries, 1):
        p = path.encode()
        mode = 0o40755 if kind == "dir" else 0o100644
        data = data or b""
        b = bru_block(b"2345", len(blocks), ts, bufsize, p, 0, seq, data[:0x400], poff=0x400)
        _hexf(b, 0x180, 8, mode)
        _hexf(b, 0x1B8, 8, len(data) & 0xFFFFFFFF)
        _hexf(b, 0x278, 8, len(data) >> 32)
        _hexf(b, 0x1C8, 8, mtime)
        blocks.append(b)
        fb = 1
        if xattr:
            blocks.append(bru_block(b"6789", len(blocks), ts, bufsize, p, fb, seq, b"com.apple.FinderInfo\0" + bytes(60)))
            fb += 1
        for off in range(0x400, len(data), 0x700):
            blocks.append(bru_block(b"3456", len(blocks), ts, bufsize, p, fb, seq, data[off:off + 0x700]))
            fb += 1
    blocks.append(bru_block(b"4567", len(blocks), ts, bufsize))
    return blocks


def bru_records(blocks, bufsize, vol):
    """Blocks -> records of bufsize bytes, the archive's last record short (a padding block if needed)."""
    bpr = bufsize // BRU_BLK
    if len(blocks) % bpr == 0:
        blocks = blocks + [bytearray(BRU_BLK)]
    out = []
    for i in range(0, len(blocks), bpr):
        rec = bytearray()
        for b in blocks[i:i + bpr]:
            if b[0xB0:0xB4] != bytes(4):
                _hexf(b, 0xB4, 4, vol)
            rec += b
        out.append(bytes(rec))
    return out


def build_bru(folder, barcode, archives, serial, vol=0):
    """A single-partition BRU tape: each archive's records, then a filemark. archives: [records]."""
    img = TapeImage(folder, 1, caps_mib=(1430511,))
    for recs in archives:
        for r in recs:
            img.rec(0, r)
        img.fm(0)
    img.attr(-1, 0x0806, 1, barcode.encode(), 32)
    img.close(serial, 7)


def bru_entries(spec, seed, root):
    """[(rel path, size or None for a folder, xattr)] -> archive entries with seeded data."""
    rnd = random.Random(seed)
    out = []
    for i, (rel, size, xa) in enumerate(spec):
        mt = BRU_TS - 86400 + i * 60
        out.append(("dir", f"{root}/{rel}", None, mt, False) if size is None else
                   ("file", f"{root}/{rel}", rnd.randbytes(size), mt, xa))
    return out


def bru_restore(drive, db, tape_id, paths, dest):
    args = ["--all"] if not paths else [x for p in paths for x in ("--path", p)]
    p = cli(drive, db, "restore", tape_id, *args, "--dest", fresh(dest), check=False)
    folder = next(dest.iterdir()) if any(dest.iterdir()) else None
    got = {}
    if folder:
        for dirpath, _, files in os.walk(folder):
            for f in files:
                got[os.path.relpath(os.path.join(dirpath, f), folder)] = Path(dirpath, f).read_bytes()
    return p, got


def t_bru():
    print("bru: scan (header only), deep scan (folder tree), selective and full restore, byte for byte")
    drive = ROOT / "bru_drive"
    root = "/Volumes/Media"
    bufsize = 0x2000                                    # 4 blocks per record
    a1 = bru_entries([("Show", None, False), ("Show/a.mov", 50000, True), ("Show/b", None, False),
                      ("Show/b/c.wav", 9000, False), ("Show/b/d.txt", 300, False), ("Show/b/empty", 0, False),
                      ("Show/e.bin", 0x400 + 0x700 * 3, False)], 71, root)
    a2 = bru_entries([("Later/f.bin", 20000, False), ("Later/g.txt", 12, False)], 72, root)
    cmd = "bru -c -v -b 8k -L Media_Set_01 /Volumes/Media/Show"
    arch1 = bru_records(bru_archive(a1, BRU_TS, bufsize, "Media_Set_01", cmd), bufsize, 0)
    arch2 = bru_records(bru_archive(a2, BRU_TS + 7200, bufsize, "Media_Later", cmd), bufsize, 0)
    build_bru(ROOT / "tapes" / "bru1", "LTO05A", [arch1, arch2], "BRUSIM0001")
    check("fixture: each archive's last record is short", len(arch1[-1]) < bufsize and len(arch2[-1]) < bufsize)
    db = fresh(ROOT / "cat_bru") / "catalog.db"
    insert(drive, ROOT / "tapes" / "bru1")
    s = summary_of(cli(drive, db, "scan"))
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    t = dict(con.execute("SELECT * FROM tapes").fetchone())
    con.close()
    check("scan: format bru, needs a deep scan, barcode from MAM",
          t["format"] == "bru" and t["needs_deep_scan"] == 1 and t["barcode"] == "LTO05A", s[-600:])
    check("scan: header parsed (label, write time, creator)",
          t["label"] == "Media_Set_01" and t["format_time"] == "2023-11-14T22:13:20Z"
          and t["creator"] == "BRU PE (studio, Darwin 22.6.0)", {k: t[k] for k in ("label", "format_time", "creator")})
    p = cli(drive, db, "restore", "LTO05A", "--all", "--dest", fresh(ROOT / "rest_bru_early"), check=False)
    check("restore before the deep scan is refused", p.returncode != 0 and "deep scan" in summary_of(p), summary_of(p)[-300:])
    d = cli(drive, db, "deepscan")
    out = summary_of(d)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    t = dict(con.execute("SELECT * FROM tapes").fetchone())
    files = {r["path"]: dict(r) for r in con.execute("SELECT * FROM files")}
    stats = {r["path"]: (r["total_bytes"], r["file_count"], r["dir_count"])
             for r in con.execute("SELECT * FROM dir_stats")}
    con.close()
    want = {e[1]: e[2] for e in a1 + a2 if e[0] == "file"}
    check("deep scan: 2 archives, every file with its measured size, needs_deep_scan cleared",
          t["needs_deep_scan"] == 0 and all(files.get(p, {}).get("size_bytes") == len(v) for p, v in want.items())
          and "2 archive(s)" in out and "matched the measured bytes" in out, out[-800:])
    check("deep scan: folders without their own header (/Volumes, /Volumes/Media) are added",
          files.get("/Volumes", {}).get("is_dir") == 1 and files.get("/Volumes/Media", {}).get("is_dir") == 1)
    show = sum(len(v) for p, v in want.items() if p.startswith(root + "/Show/"))
    check("dir_stats: recursive totals for the tree", stats.get(root + "/Show") == (show, 5, 1)
          and stats.get(root) == (sum(map(len, want.values())), 7, 3) and stats.get(root + "/Show/b", (0,))[1] == 3,
          {k: v for k, v in stats.items() if k.startswith(root)})
    p, got = bru_restore(drive, db, "LTO05A", [root + "/Show/b", root + "/Later/g.txt"], ROOT / "rest_bru_sel")
    rel = lambda p: p.lstrip("/")
    exp = {rel(p): v for p, v in want.items() if p.startswith(root + "/Show/b/") or p.endswith("g.txt")}
    exp[rel(root + "/Show/b/empty")] = b""
    check("selective restore (a folder and a file from the second archive): byte-exact",
          p.returncode == 0 and got == exp, f"{sorted(got)}\n{summary_of(p)[-500:]}")
    p, got = bru_restore(drive, db, "LTO05A", [], ROOT / "rest_bru_all")
    exp = {rel(p): v for p, v in want.items()}
    exp[rel(root + "/Show/b/empty")] = b""
    check("full restore: every file byte-exact, nothing failed", p.returncode == 0 and got == exp,
          f"{sorted(set(got) ^ set(exp))}\n{summary_of(p)[-500:]}")


def t_bru_spanned():
    print("bru_spanned: one archive across 2 tapes -> volume 2 borrows the label; the split file restores in 2 parts")
    drive = ROOT / "bru_drive"
    root = "/Volumes/Media"
    bufsize = 0x2000
    big = 0x400 + 0x700 * 40                            # 41 blocks: split in the middle
    ents = bru_entries([("Set", None, False), ("Set/a.bin", 7000, False), ("Set/big.mov", big, True),
                        ("Set/z.txt", 999, False), ("Set/zz/y.bin", 4000, False)], 81, root)
    blocks = bru_archive(ents, BRU_TS, bufsize, "Span_Set", "bru -c -b 8k -L Span_Set /Volumes/Media/Set")
    bpr = bufsize // BRU_BLK
    hdr = next(i for i, b in enumerate(blocks) if b[0xB0:0xB4] == b"2345" and b"big.mov" in b[:128])
    cut = (hdr + 20) // bpr * bpr                   # a record boundary inside big.mov's data
    assert blocks[cut][0xB0:0xB4] == b"3456" and b"big.mov" in blocks[cut][:128]
    v1, v2 = blocks[:cut], blocks[cut:]
    recs1 = [bytes(b"".join(_vol(b, 0) for b in v1[i:i + bpr])) for i in range(0, len(v1), bpr)]
    recs2 = bru_records(v2, bufsize, 1)
    build_bru(ROOT / "tapes" / "span1", "LTO06A", [recs1], "BRUSPAN001")
    build_bru(ROOT / "tapes" / "span2", "LTO06B", [recs2], "BRUSPAN002")
    db = fresh(ROOT / "cat_span") / "catalog.db"
    for t in ("span1", "span2"):
        insert(drive, ROOT / "tapes" / t)
        cli(drive, db, "scan")
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    t2 = dict(con.execute("SELECT * FROM tapes WHERE tape_serial = 'BRUSPAN002'").fetchone())
    con.close()
    check("volume 2: recognized as a continuation, label borrowed from volume 1",
          t2["format"] == "bru" and t2["label"] == "Span_Set (vol 2)" and t2["format_time"] == "2023-11-14T22:13:20Z",
          {k: t2[k] for k in ("format", "label", "format_time", "creator")})
    outs = []
    for t in ("span1", "span2"):
        insert(drive, ROOT / "tapes" / t)
        outs.append(summary_of(cli(drive, db, "deepscan")))
    con = sqlite3.connect(db)
    notes = con.execute("SELECT notes FROM tapes WHERE tape_serial = 'BRUSPAN001'").fetchone()[0] or ""
    x = dict(con.execute("SELECT f.tape_serial, x.key FROM file_xattrs x JOIN files f ON f.id = x.file_id "
                         "WHERE f.name = 'big.mov'").fetchall())
    con.close()
    check("deep scans: volume 1 is spanned; big.mov is truncated on 1 and continued on 2",
          "spanned" in outs[0] and "spanned" in notes and x.get("BRUSPAN001") == "bru.truncated"
          and x.get("BRUSPAN002") == "bru.continued", f"{x}\n{outs[0][-400:]}")
    data = {e[1]: e[2] for e in ents if e[0] == "file"}
    insert(drive, ROOT / "tapes" / "span1")
    p1, g1 = bru_restore(drive, db, "LTO06A", [], ROOT / "rest_span1")
    insert(drive, ROOT / "tapes" / "span2")
    p2, g2 = bru_restore(drive, db, "LTO06B", [], ROOT / "rest_span2")
    big_rel = (root + "/Set/big.mov").lstrip("/")
    part1, part2 = g1.get(big_rel + ".part1-of-2"), g2.get(big_rel + ".part2-of-2")
    check("volume 1: whole files byte-exact, big.mov.part1-of-2 and JOIN.txt",
          p1.returncode == 0 and g1.get((root + "/Set/a.bin").lstrip("/")) == data[root + "/Set/a.bin"]
          and part1 and "JOIN.txt" in g1 and b"cat " in g1["JOIN.txt"], f"{sorted(g1)}\n{summary_of(p1)[-500:]}")
    check("volume 2: big.mov.part2-of-2, the files after it byte-exact, and JOIN.txt",
          p2.returncode == 0 and part2 and "JOIN.txt" in g2
          and g2.get((root + "/Set/zz/y.bin").lstrip("/")) == data[root + "/Set/zz/y.bin"]
          and g2.get((root + "/Set/z.txt").lstrip("/")) == data[root + "/Set/z.txt"], f"{sorted(g2)}\n{summary_of(p2)[-500:]}")
    check("part1 + part2 == the original big.mov", (part1 or b"") + (part2 or b"") == data[root + "/Set/big.mov"],
          f"{len(part1 or b'')} + {len(part2 or b'')} vs {big}")


def _vol(b, v):
    _hexf(b, 0xB4, 4, v)
    return b


# --------------------------------------------------------------------------- #
# The stream runner, Ctrl-C and disk-full paths, schema migrations, FTS, read-only copies
# --------------------------------------------------------------------------- #
FAKE_TOOL = r'''import json, os, signal, sys, time
mode, mark = sys.argv[1], sys.argv[2]
def out(o):
    print(json.dumps(o), flush=True)
def note(s):
    with open(mark, "a") as f:
        f.write(s + "\n")
if mode == "reader":                      # lto_read-like: SIGTERM or SIGINT -> finish, report stopped
    stop = []
    signal.signal(signal.SIGTERM, lambda *a: (note("term"), stop.append(1)))
    signal.signal(signal.SIGINT, lambda *a: (note("int"), stop.append(1)))
    for i in range(400):
        if stop:
            out({"type": "file", "id": 9999, "ok": True})     # the read in flight still finishes
            out({"type": "done", "ok": False, "stopped": True})
            sys.exit(0)
        out({"type": "file", "id": i, "ok": True})
        time.sleep(0.02)
    out({"type": "done", "ok": True})
elif mode == "reader2":                   # lto_read-like: the 1st SIGINT finishes the read, the 2nd forces release
    ints = []
    signal.signal(signal.SIGINT, lambda *a: (note("int"), ints.append(1)))
    for i in range(400):
        if len(ints) >= 2:
            out({"type": "file", "id": 9998, "ok": True})
            out({"type": "done", "ok": False, "stopped": True, "forced": True})
            sys.exit(0)
        out({"type": "file", "id": i, "ok": True})
        time.sleep(0.02)
    out({"type": "done", "ok": True})
elif mode == "crash":                     # a file event carries ok, then the tool dies without a summary
    out({"type": "file", "id": 1, "ok": True})
    sys.exit(3)
elif mode == "usage":                     # open failure / usage error: ok but no type
    out({"type": "progress"})
    out({"ok": False, "error": "usage"})
    sys.exit(2)
'''

STREAM_DRIVER = r'''
import errno, json, os, signal, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from lto import drive
fake, root, case = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
py = Path(sys.executable)                 # the fake tool runs as "python3 -I fake_tool MODE MARK"
mark = root / f"mark_{case}"
if mark.exists():
    mark.unlink()
res = {}
procs = []
track = lambda p: procs.append(p) if p is not None else None
if case == "enospc":
    seen = []
    def boom(m):
        seen.append(m)
        if len(seen) == 3:
            res["alive_at_raise"] = procs[0].poll() is None
            raise OSError(errno.ENOSPC, "No space left on device")
    try:
        drive.run_stream(py, "-I", fake, "reader", mark, on_event=boom, on_start=track)
        res["raised"] = False
    except OSError as e:
        res["raised"] = e.errno == errno.ENOSPC
    res["reaped"] = procs[0].returncode is not None
    res["mark"] = mark.read_text().split() if mark.exists() else []
elif case == "sigint":
    got = []
    def on(m):
        got.append(m)
        if len(got) == 3:
            os.killpg(os.getpgrp(), signal.SIGINT)          # Ctrl-C reaches the whole foreground group
    s = drive.run_stream(py, "-I", fake, "reader", mark, on_event=on, sigint_msg="[stopping]")
    res.update(summary=s, after_stop=any(m.get("id") == 9999 for m in got), stopped=drive.was_stopped(s))
elif case == "sigint2":
    got, late, phase = [], [], []
    def on(m):
        if len(phase) == 2:
            late.append(m)                                  # dispatched after the 2nd Ctrl-C: must not happen
        got.append(m)
        if len(got) == 3 or (len(phase) == 1 and len(got) == phase[0] + 3):
            phase.append(len(got))
            os.killpg(os.getpgrp(), signal.SIGINT)
    s = drive.run_stream(py, "-I", fake, "reader2", mark, on_event=on, sigint_msg="[stopping]")
    res.update(summary=s, presses=len(phase), late=len(late), stopped=drive.was_stopped(s),
               forced_seen=any(m.get("id") == 9998 for m in got))
else:
    res["summary"] = drive.run_stream(py, "-I", fake, case, mark)
print(json.dumps(res))
'''


def _stream_case(case):
    fake = ROOT / "fake_tool"
    if not fake.exists():
        fake.write_text(FAKE_TOOL)
    drv = ROOT / "stream_driver.py"
    drv.write_text(STREAM_DRIVER)
    p = subprocess.run([PY, "-B", str(drv), str(REPO), str(fake), str(ROOT), case], capture_output=True, text=True,
                       timeout=60, start_new_session=True, env=env_for(ROOT / "none", ROOT / "x.db"))
    try:
        return json.loads(p.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        raise AssertionError(f"driver {case}: rc {p.returncode}\n{p.stdout}\n{p.stderr}")


def t_run_stream():
    print("run_stream: summary rule, callback exceptions, Ctrl-C drain")
    r = _stream_case("crash")["summary"]
    check("a crash after a file event: no summary, never the file event", r.get("ok") is False and
          (r.get("error") or "").endswith(" exited without a summary (rc=3)") and r.get("_rc") == 3, str(r))
    r = _stream_case("usage")["summary"]
    check("an untyped line (open failure / usage) is the summary", r.get("error") == "usage" and r.get("_rc") == 2, str(r))
    r = _stream_case("enospc")
    check("ENOSPC in on_event: re-raised after SIGTERM, child reaped", r.get("alive_at_raise") and r["raised"]
          and r["reaped"] and "term" in r["mark"], str(r))
    r = _stream_case("sigint")
    s = r["summary"]
    check("first Ctrl-C: keeps dispatching (the file read in flight is kept), summary says stopped",
          r["after_stop"] and r["stopped"] and s.get("_interrupted") and s.get("stopped"), str(r))
    r = _stream_case("sigint2")
    s = r["summary"]
    check("second Ctrl-C: on_event stops at once, the summary is still drained",
          r["presses"] == 2 and r["late"] == 0 and not r["forced_seen"] and s.get("forced")
          and s.get("_interrupted") and r["stopped"], str(r))


ENOSPC_DRIVER = r'''
import errno, json, os, subprocess, sys
sys.path.insert(0, sys.argv[1])
import lto_catalog as cat
from lto import restore as rmod
cat.DB_PATH = sys.argv[2]
dest = sys.argv[3]
conn = cat.open_db()
serial = conn.execute("SELECT tape_serial FROM tapes").fetchone()[0]
res, procs = {}, []
real_replace, real_finish = os.replace, rmod.finish_tape
def replace(a, b, *k, **kw):
    if str(b).startswith(dest) and ".lto_stage" in str(a):
        res["alive_at_raise"] = bool(procs) and procs[-1].poll() is None
        raise OSError(errno.ENOSPC, "No space left on device")
    return real_replace(a, b, *k, **kw)
def finish(*a, **kw):
    res["reader_done_before_finish"] = all(p.poll() is not None for p in procs)
    return real_finish(*a, **kw)
os.replace, rmod.finish_tape = replace, finish
try:
    cat.restore(conn, serial, [{"type": "tape"}], dest, log=lambda m: None,
                on_start=lambda p: procs.append(p) if p is not None else None)
    res["raised"] = False
except OSError as e:
    res["raised"] = e.errno == errno.ENOSPC
res["lock_free"] = True
try:
    with cat.drive_lock(grace_s=0):
        pass
except cat.DriveBusy:
    res["lock_free"] = False
left = subprocess.run(["pgrep", "-f", "lto_read extract --plan " + dest], capture_output=True, text=True).stdout.split()
res["readers_left"] = len(left)
print(json.dumps(res))
'''


def t_enospc():
    print("enospc: a full disk mid-restore stops and reaps lto_read before the rewind and the lock release")
    drive, tape = ROOT / "nos_drive", ROOT / "tapes" / "nos"
    build_ltfs(tape, "LTO07A", "Nospace", [gen_entries([(f"Big/f{i:02d}.bin", 4 << 20) for i in range(60)], 41, "md5")])
    insert(drive, tape)
    db = fresh(ROOT / "cat_nos") / "catalog.db"
    cli(drive, db, "scan")
    dest = fresh(ROOT / "rest_nos")
    drv = ROOT / "enospc_driver.py"
    drv.write_text(ENOSPC_DRIVER)
    p = subprocess.run([PY, "-B", str(drv), str(REPO), str(db), str(dest)], env=env_for(drive, db),
                       capture_output=True, text=True, timeout=120)
    r = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}
    check("the reader was still running when place() hit ENOSPC", r.get("alive_at_raise"), p.stdout + p.stderr[-500:])
    check("ENOSPC re-raised to the caller", r.get("raised"), str(r))
    check("lto_read reaped before finish_tape rewinds", r.get("reader_done_before_finish"), str(r))
    check("drive lock free, no lto_read left running", r.get("lock_free") and r.get("readers_left") == 0, str(r))


def inproc():
    """Import the app in this process, pointed at scratch settings, lock and simulator only."""
    os.environ.update(LTO_CATALOG_SETTINGS=str(ROOT / "settings.json"), LTO_CATALOG_LOCK=str(ROOT / "drive.lock"),
                      LTO_SIM_TAPE=str(ROOT / "inproc_drive"))
    os.environ.pop("LTO_CATALOG_DB", None)
    import lto_web
    from lto import common, db, queries
    assert str(common.DRIVE_LOCK_PATH).startswith(str(ROOT)), "refusing: not the scratch drive lock"
    return lto_web, common, db, queries


def fts_ok(conn):
    """FTS5's own check. rank = 1 matters: on an external-content table the plain form checks only the
    index against itself; with rank = 1 it also compares every indexed row with files."""
    try:
        conn.execute("INSERT INTO files_fts(files_fts) VALUES('integrity-check')")
        conn.execute("INSERT INTO files_fts(files_fts, rank) VALUES('integrity-check', 1)")
        return True
    except sqlite3.DatabaseError:
        return False


def search_matches_like(db, conn, terms):
    """search_files == a LIKE scan for every term (all terms here are >= 3 chars: the FTS path)."""
    for q in terms:
        rows, counts = db.search_files(conn, q, limit=10 ** 6)
        esc = lambda t: "%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        like = {r[0] for r in conn.execute("SELECT id FROM files WHERE " +
                                           " AND ".join(["path LIKE ? ESCAPE '\\'"] * len(q.split())),
                                           [esc(t) for t in q.split()])}
        if {r["id"] for r in rows} != like or sum(counts.values()) != len(like):
            return False
    return True


def synth_rows(prefix, n_dirs=6, per_dir=40, seed=1):
    rnd = random.Random(seed)
    rows = [{"path": f"/{prefix}", "name": prefix, "parent_dir": "/", "size_bytes": 0, "mtime": None, "fileuid": "d0",
             "is_dir": 1, "start_block": None, "xattrs": []}]
    uid = 1
    for d in range(n_dirs):
        dp = f"/{prefix}/Folder {d:02}"
        rows.append({"path": dp, "name": dp.rsplit("/", 1)[1], "parent_dir": f"/{prefix}", "size_bytes": 0, "mtime": None,
                     "fileuid": f"d{d + 1}", "is_dir": 1, "start_block": None, "xattrs": []})
        for i in range(per_dir):
            name = f"clip_{d:02}_{i:03}.{rnd.choice(['mov', 'wav', 'txt'])}"
            uid += 1
            rows.append({"path": f"{dp}/{name}", "name": name, "parent_dir": dp, "size_bytes": rnd.randint(0, 10 ** 9),
                         "mtime": "2026-01-02T03:04:05.000000000Z", "fileuid": f"f{uid}", "is_dir": 0,
                         "start_block": uid * 10, "xattrs": [("k", "v")] if i == 0 else []})
    return rows


def fresh_catalog(name):
    return fresh(ROOT / name) / "catalog.db"


def t_v7_fts():
    print("v7_fts: path-only external-content FTS stays exact through ingest, re-ingest, mirror link, "
          "promote and delete")
    lto_web, common, db, queries = inproc()
    path = fresh_catalog("cat_v7")
    common.set_catalog(path)
    conn = db.open_db(path, create=True, backfill=False)
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'files_fts'").fetchone()[0]
    idx = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'files_size'").fetchone()
    check(f"fresh catalog: user_version {db.SCHEMA_VERSION}, files_fts(path) external content, files_size",
          conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 7 and "content='files'" in sql
          and "columnsize=0" in sql and " name" not in sql and idx is not None, sql)
    terms = ["TAPE_A clip_03", "clip_01", ".mov", "TAPE_B", "clip_02_00", "Folder"]
    r1 = synth_rows("TAPE_A", seed=1)
    db.ingest_rows(conn, "S1", {"format": "ltfs", "barcode": "AA001A"}, r1)
    check("ingest: integrity-check passes, search == LIKE", fts_ok(conn) and search_matches_like(db, conn, terms))
    r1b = [r for r in synth_rows("TAPE_A", seed=2) if "Folder 05" not in r["path"]]      # changed, one folder gone
    db.ingest_rows(conn, "S1", {"format": "ltfs"}, r1b)
    gone = db.search_files(conn, "Folder 05")[0]
    check("re-ingest: integrity-check passes, removed paths gone from search", fts_ok(conn) and not gone
          and search_matches_like(db, conn, terms))
    c = db.ingest_rows(conn, "S2", {"format": "ltfs", "barcode": "AA001B"}, r1b)
    n2 = conn.execute("SELECT COUNT(*) FROM files WHERE tape_serial = 'S2'").fetchone()[0]
    check("mirror link (rows rolled back): integrity-check passes", bool(c["mirror_of"]) and n2 == 0 and fts_ok(conn)
          and search_matches_like(db, conn, terms), c)
    db.ingest_rows(conn, "S3", {"format": "ltfs", "barcode": "BB001A"}, synth_rows("TAPE_B", seed=3))
    check("second primary: integrity-check passes", fts_ok(conn) and len(db.search_files(conn, "TAPE_B", limit=10 ** 6)[0]) > 200)
    db.delete_tape(conn, "S3", archive_indexes=False)
    check("delete_tape: integrity-check passes, its paths gone", fts_ok(conn) and not db.search_files(conn, "TAPE_B")[0]
          and search_matches_like(db, conn, terms))
    rows, counts = db.search_files(conn, "clip_0", limit=10)
    full_rows, full_counts = db.search_files(conn, "clip_0", limit=10 ** 6)
    small_rows, small_counts = db.search_files(conn, "clip_03_01", limit=100)
    check("search counts: limit hit -> grouped count; under the limit -> counted from the rows",
          len(rows) == 10 and counts == full_counts and sum(full_counts.values()) == len(full_rows)
          and small_counts == {"S1": len(small_rows)} and 0 < len(small_rows) < 100, (counts, full_counts, small_counts))
    bad = ROOT / "cat_v7" / "corrupt.db"
    conn.execute("VACUUM INTO ?", (str(bad),))
    conn.close()
    c2 = sqlite3.connect(bad)
    c2.execute("DELETE FROM files WHERE id = (SELECT MAX(id) FROM files)")       # files changed behind FTS's back
    c2.commit()
    check("negative control: integrity-check catches files out of step with files_fts", not fts_ok(c2))
    c2.close()
    # Promote: a primary with a mirror hands its files to the mirror, re-ingested from the mirror's saved index.
    src = mirror_catalog().parent
    dst = ROOT / "cat_v7_promote"
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    common.set_catalog(dst / "catalog.db")
    conn = db.open_db(dst / "catalog.db", backfill=False)
    a = conn.execute("SELECT tape_serial FROM tapes_v WHERE barcode = 'MR001A'").fetchone()[0]
    b = conn.execute("SELECT tape_serial FROM tapes_v WHERE barcode = 'MR001B'").fetchone()[0]
    check("scanned mirror pair: integrity-check passes", fts_ok(conn) and search_matches_like(db, conn, ["Show", "c.wav"]))
    res = db.delete_tape(conn, a, archive_indexes=False)
    nb = conn.execute("SELECT COUNT(*) FROM files WHERE tape_serial = ? AND is_dir = 0", (b,)).fetchone()[0]
    check("delete a primary -> its mirror is promoted; integrity-check passes", res["promoted"] == b and nb == 4
          and fts_ok(conn) and search_matches_like(db, conn, ["Show", "c.wav"]), (res, nb))
    db.reingest_saved(conn, b)
    check("re-ingest the promoted tape from its saved index: integrity-check passes", fts_ok(conn)
          and search_matches_like(db, conn, ["Show", "c.wav"]))
    conn.close()
    common.set_catalog(None)


def t_readonly_v6():
    print("readonly_v6: a v6 browse-only copy on read-only media opens and searches like v7; v5 is refused")
    lto_web, common, db, queries = inproc()
    path = fresh_catalog("cat_ro_src")
    common.set_catalog(path)
    conn = db.open_db(path, create=True, backfill=False)
    db.ingest_rows(conn, "S1", {"format": "ltfs", "barcode": "RO001A"}, synth_rows("TAPE_A", seed=4))
    db.ingest_rows(conn, "S2", {"format": "ltfs", "barcode": "RO002A"}, synth_rows("TAPE_B", seed=5))
    terms = ["Folder 01", "clip_03", ".wav", "TAPE_B clip_00", "Folder"]     # "Folder 01": the LIKE fallback
    want = {q: [(r["id"], r["path"]) for r in db.search_files(conn, q, limit=50)[0]] for q in terms}
    want_counts = {q: db.search_files(conn, q, limit=50)[1] for q in terms}
    want_list = queries.list_files(conn, queries.file_filter(sort="size_asc"), 20, 0)
    made = {}
    for ver in (6, 5):
        folder = ROOT / f"ro_v{ver}"
        if folder.exists():
            os.chmod(folder, 0o755)
            shutil.rmtree(folder)
        folder.mkdir()
        f = folder / "catalog.db"
        conn.execute("VACUUM INTO ?", (str(f),))
        c = sqlite3.connect(f)
        c.executescript("DROP TABLE files_fts; DROP INDEX files_size; "
                        "CREATE VIRTUAL TABLE files_fts USING fts5(path, name, tokenize='trigram'); "
                        "INSERT INTO files_fts (rowid, path, name) SELECT id, path, name FROM files;")
        c.execute(f"PRAGMA user_version = {ver}")
        c.execute("PRAGMA journal_mode = DELETE")
        c.close()
        os.chmod(f, 0o444)
        os.chmod(folder, 0o555)
        made[ver] = f
    conn.close()
    try:
        common.set_catalog(made[6])
        ro = db.open_db(made[6], backfill=False)
        ok_open = db.conn_readonly(ro) and ro.execute("PRAGMA user_version").fetchone()[0] == 6
        got = {q: [(r["id"], r["path"]) for r in db.search_files(ro, q, limit=50)[0]] for q in terms}
        got_counts = {q: db.search_files(ro, q, limit=50)[1] for q in terms}
        got_list = queries.list_files(ro, queries.file_filter(sort="size_asc"), 20, 0)
        check("v6 read-only copy opens read-only, untouched (user_version 6)", ok_open)
        check("v6 files_fts(path, name): search identical to v7 (rows and counts)", got == want and got_counts == want_counts,
              f"{got} {want}")
        check("v6 without files_size: list_files identical", got_list == want_list)
        rd = db.open_reader(made[6])
        check("the reader pool opens a v6 read-only copy too", len(queries.list_files(rd, queries.file_filter(), 5, 0)["files"]) == 5)
        rd.close()
        ro.close()
        common.set_catalog(made[5])
        try:
            db.open_db(made[5], backfill=False)
            refused = False
        except db.CatalogError as e:
            refused = "older version" in str(e)
        check("v5 read-only copy: refused with 'copy it' advice", refused)
    finally:
        common.set_catalog(None)
        for f in made.values():
            os.chmod(f.parent, 0o755)
            os.chmod(f, 0o644)


def t_reader_pool():
    print("reader_pool: Catalog.reader() reuses read-only connections, bounded, and sees new commits")
    lto_web, common, db, queries = inproc()
    import contextlib
    import threading
    path = fresh_catalog("cat_pool")
    common.set_catalog(path)
    conn = db.open_db(path, create=True, backfill=False)
    db.ingest_rows(conn, "S1", {"format": "ltfs", "barcode": "PL001A"}, synth_rows("TAPE_A", seed=6))
    c = lto_web.Catalog.load(str(path))
    with c.reader() as r1:
        first = r1
        ro = db.conn_readonly(r1) and r1.execute("PRAGMA query_only").fetchone()[0] == 1
        try:
            r1.execute("DELETE FROM tapes")
            ro = False
        except sqlite3.Error:
            pass
    with c.reader() as r2:
        again = r2 is first
    check("read-only (query_only) connection, reused on the next request", ro and again)
    with c.reader() as a, c.reader() as b:
        check("two requests at once get two connections", a is not b)
    with contextlib.ExitStack() as st:
        held = [st.enter_context(c.reader()) for _ in range(12)]
    check("the pool keeps at most 8 idle connections", c._readers.qsize() == 8 and len({id(x) for x in held}) == 12,
          c._readers.qsize())
    errors = []

    def work():
        try:
            for _ in range(20):
                with c.reader() as r:
                    queries.list_files(r, queries.file_filter(sort="size_desc"), 50, 0)
                    db.search_files(r, "clip_0")
        except Exception as e:      # noqa: BLE001
            errors.append(repr(e))
    ts = [threading.Thread(target=work) for _ in range(16)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    check("16 threads x 20 requests through the pool: no errors", not errors, errors[:3])
    with c.reader() as r:
        before = r.execute("SELECT COUNT(*) FROM tapes").fetchone()[0]
    db.ingest_rows(conn, "S2", {"format": "ltfs", "barcode": "PL002A"}, synth_rows("TAPE_B", seed=7))
    with c.reader() as r:
        after = r.execute("SELECT COUNT(*) FROM tapes").fetchone()[0]
    check("a pooled connection sees a commit made after it was pooled", (before, after) == (1, 2), (before, after))
    conn.close()
    c.close_readers()
    with c.reader():
        pass
    check("close_readers empties the pool; later connections close on return", c._readers.qsize() == 0)
    w = lto_web.DriveWorker(lto_web.Broker())
    r1, r2 = w.snapshot()["revision"], w.snapshot()["revision"]
    check("snapshot revisions increase", isinstance(r1, int) and r2 == r1 + 1, (r1, r2))
    common.set_catalog(None)


def t_migrate():
    print("migrate: a schema 5 catalog with v1 hashes opens at the current schema with v2 hashes, links unchanged")
    src = mirror_catalog()
    db = fresh(ROOT / "cat_mig") / "catalog.db"
    shutil.copy(src, db)
    con = sqlite3.connect(db)
    before = dict(con.execute("SELECT tape_serial, mirror_of FROM tapes").fetchall())
    con.execute("UPDATE tapes SET content_hash = 'v1:' || substr(content_hash, 4) WHERE content_hash IS NOT NULL")
    con.execute("PRAGMA user_version = 5")
    con.commit()
    con.close()
    cli(ROOT / "mig_drive", db, "tapes")
    con = sqlite3.connect(db)
    ver = con.execute("PRAGMA user_version").fetchone()[0]
    rows = con.execute("SELECT tape_serial, mirror_of, content_hash FROM tapes").fetchall()
    fts = con.execute("SELECT sql FROM sqlite_master WHERE name = 'files_fts'").fetchone()[0]
    ok_fts = fts_ok(con)
    wal = Path(str(db) + "-wal")
    con.close()
    hashes = {s: h for s, _, h in rows}
    _, _, catdb, _ = inproc()
    check(f"user_version {catdb.SCHEMA_VERSION}", ver == catdb.SCHEMA_VERSION == 7, str(ver))
    check("v7: files_fts rebuilt as path-only external content; integrity-check passes",
          "content='files'" in fts and ok_fts, fts)
    check("the migration's WAL was truncated after the commit", not wal.exists() or wal.stat().st_size == 0,
          wal.stat().st_size if wal.exists() else None)
    check("every hash is v2", all((h or "").startswith("v2:") for _, _, h in rows), str(rows))
    check("mirrors carry their primary's new hash; links unchanged", len(before) == 2 and any(before.values())
          and all(hashes[s] == hashes[m] for s, m, _ in rows if m) and dict((s, m) for s, m, _ in rows) == before, str(rows))


TESTS = {"ltfs_closed": t_ltfs_closed, "ltfs_unclosed": t_ltfs_unclosed, "ua": t_ua,
         "mirror_junk": t_mirror_junk, "bru": t_bru, "bru_spanned": t_bru_spanned, "run_stream": t_run_stream,
         "enospc": t_enospc, "migrate": t_migrate, "v7_fts": t_v7_fts, "readonly_v6": t_readonly_v6,
         "reader_pool": t_reader_pool}


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    keep = "--keep" in sys.argv
    if not (REPO / "bin" / "lto_read").exists():
        sys.exit("bin/lto_read missing: run make first")
    if ROOT.exists() and not keep:
        shutil.rmtree(ROOT)
    ROOT.mkdir(parents=True, exist_ok=True)
    _lto_constants()
    for name in args or TESTS:
        try:
            TESTS[name]()
        except Exception as e:           # noqa: BLE001 - report and go on to the next test
            import traceback
            traceback.print_exc()
            check(f"{name}: ran to the end", False, repr(e))
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    for n, _, d in failed:
        print(f"  FAIL {n}: {d[:300]}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
