#!/usr/bin/env python3
"""Drive the web UI in headless WebKit (Playwright) against an isolated server and a simulated tape.
Never touches the real drive, catalog, settings or drive lock: the server runs with LTO_SIM_TAPE,
LTO_CATALOG_SETTINGS, LTO_CATALOG_LOCK and --db under /tmp/lto_ui, on its own port.

    <python with playwright> tests/ui_webkit.py      (screenshots land in /tmp/lto_ui/shots)
"""
import hashlib
import json
import os
import random
import shutil
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parent.parent
ROOT = Path("/tmp/lto_ui")
PORT = 18799
URL = f"http://127.0.0.1:{PORT}"
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + str(detail)) if detail and not cond else ''}", flush=True)


def status():
    with urllib.request.urlopen(URL + "/api/status", timeout=5) as r:
        return json.load(r)


def wait_for(fn, timeout=60, step=0.1):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


def insert(tape, loading=0):
    drive = ROOT / "drive"
    drive.mkdir(parents=True, exist_ok=True)
    cur = drive / "current"
    if cur.is_symlink() or cur.exists():
        cur.unlink()
    cur.symlink_to(tape)
    if loading:
        (drive / "becoming_ready").write_text(f"{loading}\n")


LTFS_BLOCK = 524288
UUID = "5e1f0c2a-7b3d-4e8f-9a61-0c2d4e6f8a10"
T0 = "2026-01-02T03:04:05.000000000Z"


def ltfs_tape(tape, src, barcode, label, serial):
    """A closed two-partition LTFS sim tape holding every file under src (no writer involved): VOL1, label and
    index on partition 0; VOL1, label, file data and the same index on partition 1; MAM barcode and both VCIs."""
    def vol1():
        v = bytearray(b" " * 80)
        v[0:4], v[4:10], v[10:11], v[24:28], v[79:80] = b"VOL1", barcode.encode(), b"L", b"LTFS", b"4"
        return bytes(v)

    def lbl(part):
        return (f'<?xml version="1.0" encoding="UTF-8"?>\n<ltfslabel version="2.4.0">\n<creator>ui_webkit fixture</creator>\n'
                f"<formattime>{T0}</formattime>\n<volumeuuid>{UUID}</volumeuuid>\n<location>\n<partition>{part}</partition>\n"
                f"</location>\n<partitions>\n<index>a</index>\n<data>b</data>\n</partitions>\n<blocksize>{LTFS_BLOCK}"
                f"</blocksize>\n<compression>true</compression>\n</ltfslabel>\n").encode()

    p1 = [vol1(), None, lbl("b"), None]
    uid = [1]

    def node(path):
        uid[0] += 1
        name = path.name.replace("&", "&amp;").replace("<", "&lt;")
        head = f"<name>{name}</name>\n<modifytime>{T0}</modifytime>\n<fileuid>{uid[0]}</fileuid>\n"
        if path.is_dir():
            kids = "".join(node(k) for k in sorted(path.iterdir()))
            return f"<directory>\n{head}<contents>\n{kids}</contents>\n</directory>\n"
        data = path.read_bytes()
        ext = ""
        if data:
            ext = (f"<extentinfo>\n<extent>\n<fileoffset>0</fileoffset>\n<partition>b</partition>\n<startblock>{len(p1)}"
                   f"</startblock>\n<byteoffset>0</byteoffset>\n<bytecount>{len(data)}</bytecount>\n</extent>\n</extentinfo>\n")
            p1.extend(data[i:i + LTFS_BLOCK] for i in range(0, len(data), LTFS_BLOCK))
        md5 = hashlib.md5(data).hexdigest().upper()
        return (f"<file>\n{head}<length>{len(data)}</length>\n<extendedattributes>\n<xattr>\n<key>com.yoyotta.ch.md5</key>\n"
                f"<value>{md5}</value>\n</xattr>\n</extendedattributes>\n{ext}</file>\n")

    body = node(src)
    p1.append(None)
    x = len(p1)

    def index(part, blk):
        return (f'<?xml version="1.0" encoding="UTF-8"?>\n<ltfsindex version="2.4.0">\n<creator>ui_webkit fixture</creator>\n'
                f"<volumeuuid>{UUID}</volumeuuid>\n<generationnumber>2</generationnumber>\n<updatetime>{T0}</updatetime>\n"
                f"<location>\n<partition>{part}</partition>\n<startblock>{blk}</startblock>\n</location>\n"
                f"<highestfileuid>{uid[0] + 1}</highestfileuid>\n<directory>\n<name>{label}</name>\n<modifytime>{T0}</modifytime>\n"
                f"<fileuid>1</fileuid>\n<contents>\n{body}</contents>\n</directory>\n</ltfsindex>\n").encode()

    p1 += [index("b", x), None]
    p0 = [vol1(), None, lbl("a"), None, None, index("a", 5), None]
    tape.mkdir(parents=True, exist_ok=True)
    for n, recs in ((0, p0), (1, p1)):
        dat, idx = bytearray(), bytearray()
        for r in recs:
            idx += struct.pack("<QII", len(dat), len(r or b""), 1 if r is None else 0)
            dat += r or b""
        (tape / f"p{n}.dat").write_bytes(bytes(dat))
        (tape / f"p{n}.idx").write_bytes(bytes(idx))
    vcr = 7

    def vci(blk):
        return (bytes([8]) + vcr.to_bytes(8, "big") + (2).to_bytes(8, "big") + blk.to_bytes(8, "big") + (43).to_bytes(2, "big")
                + b"LTFS\0" + UUID.encode() + b"\0\x01").hex()
    (tape / "state").write_text(
        f"nparts 2\npart 0\nblk 0\nbuffered 1\nblocklen 0\ndce 1\nvcr {vcr}\nwritten_life 0\nloads 1\nserial {serial}\n"
        f"cap0 {2 << 30}\ncap1 {60 << 30}\n"
        f"attr -1 0806 1 {barcode.encode().ljust(32).hex()}\nattr 0 080c 0 {vci(5)}\nattr 1 080c 0 {vci(x)}\n")


def main():
    if ROOT.exists():
        shutil.rmtree(ROOT)
    (ROOT / "shots").mkdir(parents=True)
    (ROOT / "cat").mkdir()
    rnd = random.Random(5)
    src = ROOT / "src" / "UI Project"
    for rel, size in [("clips/a.mov", 20 << 20), ("clips/b.mov", 12 << 20), ("notes.txt", 3000), ("empty.txt", 0)]:
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(rnd.randbytes(size))
    tape_a, tape_b = ROOT / "tapes" / "A", ROOT / "tapes" / "B"
    ltfs_tape(tape_a, src, "UI001A", "UI Test 01 A", "SIMUI0001")
    tape_b.mkdir(parents=True)
    rec = rnd.randbytes(4096)
    (tape_b / "p0.dat").write_bytes(rec)
    (tape_b / "p0.idx").write_bytes(struct.pack("<QII", 0, len(rec), 0))
    insert(tape_a, loading=2)

    env = dict(os.environ, LTO_SIM_TAPE=str(ROOT / "drive"), LTO_CATALOG_SETTINGS=str(ROOT / "settings.json"),
               LTO_CATALOG_LOCK=str(ROOT / "drive.lock"))
    log = open(ROOT / "server.log", "w")
    server = subprocess.Popen(["/usr/bin/python3", "-B", str(REPO / "lto_web.py"), "--port", str(PORT),
                               "--db", str(ROOT / "cat" / "catalog.db"), "--no-startup-check"], env=env, stdout=log, stderr=subprocess.STDOUT,
                              cwd=str(REPO))
    try:
        if not wait_for(lambda: _ping(), 20):
            raise SystemExit("server did not start; see /tmp/lto_ui/server.log")
        run_ui(tape_a, tape_b, src)
    finally:
        server.terminate()
        server.wait(timeout=30)
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    sys.exit(1 if failed else 0)


def _ping():
    try:
        with urllib.request.urlopen(URL + "/api/ping", timeout=1) as r:
            return json.load(r).get("app") == "lto-catalog"
    except OSError:
        return False


def run_ui(tape_a, tape_b, src):
    shots = ROOT / "shots"
    with sync_playwright() as pw:
        browser = pw.webkit.launch()
        page = browser.new_page(viewport={"width": 1180, "height": 1300})
        page.add_init_script("""
            if (!sessionStorage.getItem('seeded')) {
              sessionStorage.setItem('seeded', '1');
              localStorage.setItem('lto.drive-tab', 'write');      // a tab an older build saved: falls back to Scan
              localStorage.setItem('lto.chime', '0');
            }
        """)
        page.goto(URL)
        page.wait_for_selector("#workspace:not([hidden])")
        print("drive tabs: Scan and Restore only")
        loading_seen = wait_for(lambda: "loading" in (page.text_content("#drive-text") or "").lower(), 8)
        check("the strip showed 'Tape is loading' while the cartridge loaded", loading_seen)
        page.screenshot(path=str(shots / "01_loading.png"))
        check("no Write tab or pane in the DOM", page.query_selector("#tab-write") is None and page.query_selector("#pane-write") is None
              and page.query_selector("#last-write") is None)
        tabs = page.eval_on_selector_all(".tabs[aria-label='Drive'] [role=tab]", "els => els.map(e => e.id)")
        check("exactly two drive tabs: Scan, Restore", tabs == ["tab-scan", "tab-restore"], tabs)
        views = page.eval_on_selector_all("#tab-shelf, #tab-files", "els => els.map(e => e.textContent)")
        check("below: Tape shelf and All files", views == ["Tape shelf", "All files"], views)
        check("a saved 'write' tab falls back to Scan", page.get_attribute("#tab-scan", "aria-selected") == "true"
              and page.is_visible("#pane-scan") and page.eval_on_selector("#scanner", "e => e.dataset.tab") == "scan")
        bg = page.eval_on_selector("#scanner", "e => getComputedStyle(e).backgroundColor")
        check("Scan tab: mint card", bg == "rgb(158, 230, 196)", bg)
        sel = lambda: page.eval_on_selector_all(".tabs[aria-label='Drive'] [role=tab]",
                                                "els => els.filter(e => e.getAttribute('aria-selected') === 'true').map(e => e.id)")
        page.focus("#tab-scan")
        seq = []
        for key in ("ArrowRight", "ArrowRight", "ArrowLeft", "ArrowLeft", "End", "Home"):
            page.keyboard.press(key)
            seq.append(sel()[0].replace("tab-", "") if len(sel()) == 1 else sel())
        check("arrow keys wrap between the two tabs; End -> Restore, Home -> Scan",
              seq == ["restore", "scan", "restore", "scan", "restore", "scan"], seq)
        check("keyboard focus follows the selected tab", page.evaluate("() => document.activeElement.id") == "tab-scan")
        print("scan")
        wait_for(lambda: page.is_enabled("#btn-scan") and "UI001A" in (page.text_content("#drive-text") or ""), 30)
        page.click("#btn-scan")
        done = wait_for(lambda: "Last scan at" in (page.text_content("#last-scan") or ""), 60)
        ls = page.text_content("#last-scan") or ""
        check("scan finished: UI001A, 4 files", done and "UI001A" in ls and "4 files" in ls, ls)
        st = status()
        check("server: drive 'ready' with the cataloged tape after the scan", st["drive"]["state"] == "ready"
              and (st["drive"].get("tape") or {}).get("barcode") == "UI001A" and st["activity"] == "idle", st["drive"])
        check("strip notes the tape is in the catalog", "in catalog" in (page.text_content("#drive-note") or ""),
              page.text_content("#drive-note"))
        page.screenshot(path=str(shots / "02_scanned.png"))
        print("in flight: the monitor replaces the strip")
        r = page.evaluate("""() => {
            const base = JSON.parse(JSON.stringify(snap));
            renderScanner(Object.assign({}, base, { activity: 'restoring', job: { eject: false, chime: true },
              restore: { phase: 'restoring', name: 'UI001A', serial: 'SIMUI0001', total_files: 4, files_done: 1,
                         total_bytes: 100, bytes_done: 40, md5_verified: 1, stopping: false } }));
            const f = getComputedStyle($('flight'));
            const out = { flight: !$('flight').hidden, strip: $('drive-strip').hidden, title: $('flight-title').textContent,
                          stats: $('flight-stats').textContent, panes: ['pane-scan', 'pane-restore'].map((id) => $(id).hidden),
                          box: [f.borderTopWidth, f.marginTop, f.paddingTop].join(' ') };
            renderScanner(base);
            out.back = $('flight').hidden && !$('drive-strip').hidden;
            return out;
        }""")
        check("in-flight monitor shows the restore; strip and panes hidden", r["flight"] and r["strip"]
              and r["title"].startswith("Restoring UI001A") and "1 of 4 files" in r["stats"] and r["panes"] == [True, True], r)
        check("#flight sits at the top of the card: no border, margin or padding above it", r["box"] == "0px 0px 0px", r)
        check("strip back when idle", r["back"], r)
        print("unknown tape")
        insert(tape_b)
        seen = wait_for(lambda: "new tape" in (page.text_content("#drive-note") or ""), 40)
        check("an uncataloged tape shows as a new tape", seen, page.text_content("#drive-note"))
        page.screenshot(path=str(shots / "08_unknown.png"))
        print("restore")
        page.click("#tab-restore")
        bg = page.eval_on_selector("#scanner", "e => getComputedStyle(e).backgroundColor")
        check("Restore tab: sky card", bg == "rgb(152, 204, 238)", bg)
        page.screenshot(path=str(shots / "10_restore.png"))
        insert(tape_a)
        wait_for(lambda: "UI001A" in (page.text_content("#drive-text") or ""), 30)
        page.click("#tab-restore")
        page.wait_for_timeout(300)
        page.click("text=UI001A")       # open it on the shelf
        page.wait_for_timeout(500)
        btns = page.query_selector_all(".shelf-rows .qbtn")
        if btns:
            btns[0].click()
        restorable = wait_for(lambda: page.is_enabled("#btn-restore"), 15)
        check("Restore: queue the tape and start", restorable, page.text_content("#btn-restore"))
        page.fill("#restore-dest", str(ROOT / "restored"))
        page.dispatch_event("#restore-dest", "change")
        page.click("#btn-restore")
        rd = wait_for(lambda: "Last restore at" in (page.text_content("#last-restore") or ""), 120)
        check("restore finished with every MD5 verified", rd and "4 MD5 verified" in page.text_content("#last-restore"),
              page.text_content("#last-restore"))
        page.screenshot(path=str(shots / "11_restored.png"), full_page=True)
        check("after the restore: its tape left the queue", page.text_content("#tab-restore") == "Restore"
              and "Nothing queued" in page.text_content("#restore-need"), page.text_content("#tab-restore"))
        print("in flight: hidden panes are not rebuilt, but a finished restore still trims the queue")
        page.wait_for_timeout(1500)
        # One synchronous evaluate, so no live SSE event can land in between. The server publishes
        # last_restore while activity is still 'restoring' (restore=None, then last_restore, then idle).
        r = page.evaluate("""() => {
            const base = JSON.parse(JSON.stringify(snap));
            const t = { serial: 'SIMX', barcode: 'XX001A', type: 'tape', size_bytes: 10, file_count: 1 };
            const o = { serial: 'SIMY', barcode: 'YY001A', type: 'tape', size_bytes: 10, file_count: 1 };
            addToQueue([t, o]);
            const out = { before: $('tab-restore').textContent };
            const fly = (extra) => renderScanner(Object.assign({}, base, { activity: 'restoring' }, extra));
            fly({ restore: { phase: 'seeking', serial: 'SIMX', name: 'XX001A', stopping: false } });
            const mark = document.createElement('i');
            mark.id = 'flight-sentinel';
            $('restore-need').append(mark);
            for (let i = 0; i < 5; i++) fly({ restore: { phase: 'restoring', serial: 'SIMX', files_done: i, stopping: false } });
            out.notRebuilt = !!document.getElementById('flight-sentinel');
            fly({ restore: null });
            fly({ restore: null, last_restore: { ok: true, serial: 'SIMX', finished_at: 'synthetic-1', files_restored: 1 } });
            out.midFlightQueue = queue.map((q) => q.serial);
            out.midFlightTab = $('tab-restore').textContent;
            renderScanner(Object.assign({}, base, { activity: 'idle', restore: null,
                last_restore: { ok: true, serial: 'SIMX', finished_at: 'synthetic-1', files_restored: 1 } }));
            out.idleQueue = queue.map((q) => q.serial);
            out.rebuiltWhenIdle = !document.getElementById('flight-sentinel');
            removeFromQueue(() => true);
            renderScanner(base);
            return out;
        }""")
        check("Restore (2) counted before the synthetic restore", r["before"] == "Restore (2)", r)
        check("mid-flight snapshots do not rebuild the hidden Restore pane", r["notRebuilt"], r)
        check("a restore that finishes while still in flight trims its tape from the queue",
              r["midFlightQueue"] == ["SIMY"] and r["midFlightTab"] == "Restore (1)", r)
        check("the idle snapshot rebuilds the pane; nothing trimmed twice", r["rebuiltWhenIdle"] and r["idleQueue"] == ["SIMY"], r)
        run_reforge_checks(browser, page)
        browser.close()


# Captures the page's EventSource so a test can deliver synthetic events through the real listeners.
CAPTURE_ES = """
(() => {
  const Real = window.EventSource;
  window.__es = [];
  window.EventSource = class extends Real { constructor(...a) { super(...a); window.__es.push(this); } };
})();
"""

# Stands in for LTO App.app's window.webkit.messageHandlers.lto, recording what the page sends.
FAKE_BRIDGE = """
(() => {
  window.__msgs = [];
  const lto = { postMessage: (m) => { window.__msgs.push(JSON.parse(JSON.stringify(m)));
                                      return m.cmd === 'recent' ? Promise.resolve({ ok: true }) : Promise.reject(new Error('no')); } };
  const wk = { messageHandlers: { lto } };
  try { Object.defineProperty(window, 'webkit', { value: wk, configurable: true }); } catch (e) { window.webkit = wk; }
})();
"""


def run_reforge_checks(browser, page):
    print("reforge: cache headers, snapshot revisions, out-of-order SSE, queue index, recent bridge")
    def head(path):
        with urllib.request.urlopen(URL + path, timeout=5) as r:
            return r.headers.get("Cache-Control")
    check("font: Cache-Control immutable", head("/fonts/hanken-grotesk.woff2") == "public, max-age=31536000, immutable",
          head("/fonts/hanken-grotesk.woff2"))
    check("HTML, CSS and JS stay no-store", all(head(p) == "no-store" for p in ("/", "/app.js", "/style.css")))
    r1, r2 = status()["revision"], status()["revision"]
    check("server snapshots carry an increasing revision", isinstance(r1, int) and r2 > r1, (r1, r2))
    files = json.load(urllib.request.urlopen(URL + "/api/files?sort=size_asc&limit=5"))
    check("All files through the reader pool: totals and rows", files["ok"] and files["total_count"] >= 4
          and [f["size_bytes"] for f in files["files"]] == sorted(f["size_bytes"] for f in files["files"]), files)

    css = page.evaluate("""() => {
        const us = (sel) => { const e = document.querySelector(sel); return e ? getComputedStyle(e).webkitUserSelect : 'missing'; };
        return { html: getComputedStyle(document.documentElement).overscrollBehaviorY,
                 body: getComputedStyle(document.body).overscrollBehaviorY,
                 tab: us('.divider-tab'), button: us('.button'), summary: us('summary'),
                 log: us('#log-lines'), path: us('#menu-path'), input: us('#restore-dest'), main: us('#workspace') };
    }""")
    check("no rubber-band overscroll on the window", css["html"] == "none" and css["body"] == "none", css)
    check("tabs, buttons and summaries are not text-selectable", css["tab"] == css["button"] == css["summary"] == "none", css)
    check("log, paths, inputs and content stay selectable", all(css[k] not in ("none", "missing") for k in ("log", "path", "input", "main")), css)
    print("out-of-order snapshots are dropped at the listener")
    p2 = browser.new_page(viewport={"width": 1180, "height": 900})
    p2.add_init_script(CAPTURE_ES)
    p2.goto(URL)
    p2.wait_for_selector("#workspace:not([hidden])")
    wait_for(lambda: p2.evaluate("() => !!snap && window.__es.length > 0 && appliedRev > 0"), 15)
    r = p2.evaluate("""() => {
        const es = window.__es[window.__es.length - 1];
        const base = JSON.parse(JSON.stringify(snap));
        const R = appliedRev;
        const send = (type, d) => es.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(d) }));
        const out = { R };
        send('state', Object.assign({}, base, { revision: R + 10, job: { mark: 'newer' } }));
        out.newer = snap.job.mark;
        send('state', Object.assign({}, base, { revision: R + 5, job: { mark: 'older' } }));
        out.afterOlder = snap.job.mark;
        out.appliedAfterOlder = appliedRev;
        send('state', Object.assign({}, base, { revision: R + 10, job: { mark: 'same' } }));
        out.sameRevision = snap.job.mark;
        const unnumbered = Object.assign({}, base, { job: { mark: 'unnumbered' } });
        delete unnumbered.revision;
        send('state', unnumbered);
        out.unnumbered = snap.job.mark;
        const hello = Object.assign({}, base, { revision: 3, log: [], job: { mark: 'hello' } });
        delete hello.catalog;
        send('hello', hello);
        out.helloReset = appliedRev;
        send('state', Object.assign({}, base, { revision: 4, job: { mark: 'after-restart' } }));
        out.afterRestart = snap.job.mark;
        renderScanner(Object.assign({}, base, { revision: R + 2, job: { mark: 'direct' } }));
        out.directCall = snap.job.mark;
        appliedRev = 0;
        renderScanner(base);
        return out;
    }""")
    check("a newer snapshot applies", r["newer"] == "newer", r)
    check("an older snapshot arriving later is dropped", r["afterOlder"] == "newer" and r["appliedAfterOlder"] == r["R"] + 10, r)
    check("the same revision again applies (idempotent)", r["sameRevision"] == "same", r)
    check("a snapshot without a revision (older server) applies", r["unnumbered"] == "unnumbered", r)
    check("hello resets the count (a restarted server starts over)", r["helloReset"] == 3 and r["afterRestart"] == "after-restart", r)
    check("renderScanner itself is not gated (direct calls still render)", r["directCall"] == "direct", r)
    p2.close()

    print("restore queue index: exact and fast with 5000 items")
    r = page.evaluate("""() => {
        const saved = queue;
        const refHas = (item) => queue.some((q) => itemKey(q) === itemKey(item));
        const refCover = (item) => item.type === 'tape' ? null : queue.find((q) => q.serial === item.serial &&
            (q.type === 'tape' || (q.type === 'dir' && isUnder(item.path, q.path)))) || null;
        const items = [];
        let seed = 7;
        const rnd = (n) => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed % n; };
        const shot = () => `/Proj${rnd(20)}/Shot${rnd(30)}/Take${rnd(10)}`;
        for (let t = 0; t < 40; t++) {
          const serial = 'S' + t;
          if (t === 5 || t === 18) { items.push({ serial, barcode: 'B' + t, type: 'tape' }); continue; }
          for (let i = 0; i < 135; i++) {
            items.push(i % 20 === 0 ? { serial, type: 'dir', path: shot() }
              : { serial, type: 'file', path: `${shot()}/f${i}.mov`, file_id: t * 100000 + i });
          }
        }
        queue = mergeItems([], items);
        const n = queue.length;
        const probes = [];
        for (let i = 0; i < 20000; i++) {
          const t = rnd(42), serial = 'S' + t, kind = rnd(5), p = shot();
          probes.push(kind === 0 ? { serial, type: 'tape' }
            : kind === 1 ? { serial, type: 'dir', path: p.split('/').slice(0, 2 + rnd(3)).join('/') || '/' }
            : { serial, type: 'file', path: `${p}/f${rnd(135)}.mov`, file_id: t * 100000 + rnd(135) });
        }
        probes.push(...queue.slice(0, 500));
        let wrongHas = 0, wrongCover = 0, queued = 0, covered = 0;
        for (const p of probes) {
          const h = queueHas(p), rh = refHas(p), c = coveringItem(p), rc = refCover(p);
          if (h !== rh) wrongHas++;
          if (c !== rc) wrongCover++;
          queued += h; covered += !!c;
        }
        const time = (fn) => { const s = performance.now(); for (let k = 0; k < 5; k++) for (const p of probes) fn(p); return (performance.now() - s) / 5; };
        const fast = time((p) => (queueHas(p) ? 'queued' : coveringItem(p) ? 'covered' : 'none'));
        const slow = time((p) => (refHas(p) ? 'queued' : refCover(p) ? 'covered' : 'none'));
        queue = queue.filter((q, i) => i % 2 === 0);
        let wrongAfter = 0;
        for (const p of probes) if (queueHas(p) !== refHas(p) || coveringItem(p) !== refCover(p)) wrongAfter++;
        queue = saved;
        return { n, probes: probes.length, wrongHas, wrongCover, wrongAfter, queued, covered, fast, slow };
    }""")
    check("a 5000-item queue was built", r["n"] >= 4000, r)
    check("queueHas and coveringItem match the linear scans exactly", r["wrongHas"] == 0 and r["wrongCover"] == 0
          and r["queued"] > 400 and r["covered"] > 500, r)
    check("a reassigned queue rebuilds the index (no stale answers)", r["wrongAfter"] == 0, r)
    per100 = r["fast"] / r["probes"] * 100
    check(f"itemState for 100 rows: {per100:.3f} ms indexed vs {r['slow'] / r['probes'] * 100:.2f} ms linear",
          per100 < 1.0 and r["fast"] * 5 < r["slow"], r)

    print("File > Open Recent: the page pushes catalog.recent through the app bridge")
    p3 = browser.new_page(viewport={"width": 1180, "height": 900})
    p3.add_init_script(FAKE_BRIDGE)
    p3.goto(URL)
    p3.wait_for_selector("#workspace:not([hidden])")
    msgs = wait_for(lambda: [m for m in p3.evaluate("() => window.__msgs") if m.get("cmd") == "recent"], 10)
    info = json.load(urllib.request.urlopen(URL + "/api/catalog"))
    check("a {cmd: 'recent'} message carries the same list as /api/catalog", bool(msgs) and msgs[-1]["items"] == info["recent"]
          and any(it.get("current") for it in msgs[-1]["items"]), (msgs, info["recent"]))
    p3.close()
    p4 = browser.new_page(viewport={"width": 1180, "height": 900})
    p4.add_init_script(FAKE_BRIDGE.replace("Promise.resolve({ ok: true })", "(() => { throw new Error('old app'); })()"))
    p4.goto(URL)
    ok = wait_for(lambda: p4.is_visible("#workspace") and "Catalog:" in (p4.text_content("#catalog-button") or ""), 10)
    check("an app that rejects 'recent' never breaks the page", ok, p4.text_content("#catalog-button"))
    p4.close()


if __name__ == "__main__":
    main()
