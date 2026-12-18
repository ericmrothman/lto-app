'use strict';
/* LTO App UI. Every piece of catalog data goes into the DOM via textContent. */

const $ = (id) => document.getElementById(id);

function el(tag, props, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') n.className = v;
    else if (k === 'text') n.textContent = v;
    else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat()) {
    if (c == null || c === false) continue;
    n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return n;
}

/* ---------- api ---------- */
async function apiGet(path, signal) {
  const r = await fetch(path, { signal, cache: 'no-store' });
  const j = await r.json().catch(() => ({ ok: false, error: `HTTP ${r.status}` }));
  if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
  return j;
}
async function apiSend(method, path, body, signal) {
  const r = await fetch(path, {
    method,
    signal,
    headers: { 'Content-Type': 'application/json', 'X-LTO-UI': '1' },
    body: JSON.stringify(body || {}),
  });
  const j = await r.json().catch(() => ({ ok: false, error: `HTTP ${r.status}` }));
  if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
  return j;
}
const enc = encodeURIComponent;

/* ---------- formatting ---------- */
function bytes(n) {
  if (n == null) return '';
  if (n < 1000) return `${n} bytes`;
  const units = ['KB', 'MB', 'GB', 'TB', 'PB'];
  let v = n, i = -1;
  do { v /= 1000; i++; } while (v >= 1000 && i < units.length - 1);
  return `${v < 100 ? v.toFixed(1) : Math.round(v)} ${units[i]}`;
}
const num = (n) => (n == null ? '' : Number(n).toLocaleString('en-US'));
const plural = (n, one, many) => `${num(n)} ${n === 1 ? one : (many || one + 's')}`;
function date(s, withTime) {
  if (!s) return '';
  const d = new Date(String(s).replace(/(\.\d{3})\d+/, '$1'));
  if (isNaN(d)) return String(s);
  const opts = { day: 'numeric', month: 'short', year: 'numeric' };
  if (withTime) Object.assign(opts, { hour: '2-digit', minute: '2-digit' });
  return d.toLocaleString('en-GB', opts);
}
const FORMAT_NAME = { ltfs: 'LTFS', tar: 'tar', bru: 'BRU', encrypted: 'Encrypted', blank: 'Blank', unknown: 'Unknown format' };
const HASH_KEY = /\.(md5|sha1|sha256|sha512|xxhash(64|128)?|crc32|checksum)$/i;

/* ---------- drive card: strip, in-flight monitor, Scan pane, footer ---------- */
let snap = null;

const DOT = {
  ready: 'good', no_medium: '', unknown: '',
  becoming_ready: 'busy', busy: 'busy',
  not_ready: 'warn', unit_attention: 'warn', in_use: 'warn', cleaning_cartridge: 'warn', incompatible_medium: 'warn',
  error: 'bad', unavailable: 'bad', check_condition: 'bad',
};
const CHECKABLE = new Set(['unavailable', 'error', 'check_condition', 'unit_attention', 'not_ready', 'in_use', 'unknown']);
const IN_FLIGHT = new Set(['scanning', 'deepscanning', 'conveyor', 'restoring']);
const onOff = (v) => (v ? 'on' : 'off');

/* "2h 40m" / "35m" */
function duration(s) {
  const mins = Math.max(1, Math.round(s / 60));
  const h = Math.floor(mins / 60), m = mins % 60;
  return h ? `${h}h ${String(m).padStart(2, '0')}m` : `${m}m`;
}

/* The loaded cartridge as the catalog knows it. */
function loadedNote(t) {
  if (!t.cataloged) return 'new tape';
  if (t.needs_deep_scan) return 'needs deep scan';
  if (t.mirror_of) return `mirror of ${t.mirror_of_name || t.mirror_of}`;
  return `in catalog · ${plural(t.file_count || 0, 'file')}`;
}

function renderStrip(s) {
  const busy = s.activity !== 'idle';
  const t = s.drive.state === 'ready' ? s.drive.tape : null;
  $('drive-dot').className = 'dot ' + (busy ? 'busy' : (DOT[s.drive.state] || ''));
  $('drive-text').textContent = t ? (t.barcode || t.label || t.tape_serial) : s.drive.text;
  $('drive-text').title = t ? `Serial ${t.tape_serial}${s.drive.detail ? ` · ${s.drive.detail}` : ''}` : '';
  $('drive-note').textContent = s.activity === 'checking' ? 'checking' : s.activity === 'ejecting' ? 'ejecting'
    : t ? loadedNote(t) : (s.drive.detail || '');
  $('btn-check').hidden = !CHECKABLE.has(s.drive.state);
  $('btn-check').disabled = busy;
  $('btn-eject').hidden = s.drive.state !== 'ready';
  $('btn-eject').disabled = busy;
}

/* One drive-wide monitor while a job runs, the same on every tab. */
function flightView(s) {
  const conv = s.conveyor || {}, d = s.deep, r = s.restore, job = s.job || {};
  const v = { title: '', stop: true, stopping: false, pct: null, approx: false, stats: [], settings: '' };
  const after = (o) => `Auto-eject ${onOff(o.eject)} · Chime ${onOff(o.chime)}`;
  if (s.activity === 'restoring') {
    const name = r ? `${r.name}${r.source_name ? ` from ${r.source_name}` : ''}` : '';
    v.stopping = !!(r && r.stopping);
    v.title = v.stopping ? 'Stopping after the current read; restored files are kept' : `Restoring ${name}`;
    if (r && r.total_files != null && r.phase !== 'preparing') {
      v.pct = r.total_bytes ? Math.min(100, (100 * (r.bytes_done || 0)) / r.total_bytes) : null;
      v.stats = [`${num(Math.min(r.files_done, r.total_files))} of ${plural(r.total_files, 'file')}`,
        `${bytes(r.bytes_done || 0)} of ${bytes(r.total_bytes || 0)}`];
      if (r.mb_per_sec) v.stats.push(`${Math.round(r.mb_per_sec)} MB/s`);
      v.stats.push(`${num(r.md5_verified || 0)} MD5 verified`);
      if (r.md5_mismatches) v.stats.push(`${num(r.md5_mismatches)} MD5 mismatch${r.md5_mismatches === 1 ? '' : 'es'}`);
      if (r.eta_s != null && r.bytes_done) v.stats.push(`~${duration(r.eta_s)} left`);
    } else v.stats = ['Finding where each file sits on the tape'];
    v.settings = after(job);
    return v;
  }
  const pre = conv.running ? 'Conveyor · ' : '';
  if (d) {
    v.stopping = !!d.stopping;
    v.title = v.stopping ? `${pre}Stopping the deep scan after the current read; nothing is saved`
      : `${pre}Deep scanning ${d.name || 'the tape'}`;
    if (d.bytes_read != null) {
      v.pct = d.pct; v.approx = true;
      v.stats = [`${bytes(d.bytes_read)} read${d.pct != null ? ` (~${Math.round(d.pct)}%, approximate)` : ''}`];
      if (d.mb_per_sec != null) v.stats.push(`${Math.round(d.mb_per_sec)} MB/s`);
      v.stats.push(plural(d.files_found || 0, 'file'));
      if (d.eta_s != null) v.stats.push(`~${duration(d.eta_s)} left`);
    }
    v.settings = after(conv.running ? conv : job);
    return v;
  }
  if (conv.running) {
    v.stopping = conv.phase === 'stopping';
    v.title = `Conveyor · ${(conv.phase_text || 'running').toLowerCase()}`;
    v.stats = [`${plural(conv.tapes_done || 0, 'tape')} scanned`];
    v.settings = `${after(conv)} · Deep scan BRU ${onOff(conv.deep_scan)}`;
    return v;
  }
  const t = s.drive.tape;
  v.title = `Scanning ${t ? (t.barcode || t.label || t.tape_serial) : 'the tape'}`;
  v.stop = false;                          // a quick index scan cannot be stopped
  v.stats = ['Reading the index from the drive'];
  v.settings = `${after(job)}${job.deep_scan ? ' · Deep scan BRU on' : ''}`;
  return v;
}

function renderPanes() {
  const fly = !!snap && IN_FLIGHT.has(snap.activity);
  $('flight').hidden = !fly;
  $('drive-strip').hidden = fly;         /* the monitor heads the card; a stale strip ('Tape is loading') never sits above it */
  $('pane-scan').hidden = fly || driveTab !== 'scan';
  $('pane-restore').hidden = fly || driveTab !== 'restore';
}

function renderFlight(s) {
  if (!IN_FLIGHT.has(s.activity)) return;
  const v = flightView(s);
  $('flight-title').textContent = v.title;
  $('btn-stop').hidden = !v.stop;
  $('btn-stop').disabled = v.stopping;
  $('btn-stop').textContent = v.stopping ? 'Stopping' : 'Stop';
  $('flight-bar').hidden = v.pct == null;
  if (v.pct != null) {
    $('flight-fill').style.width = `${v.pct.toFixed(1)}%`;
    $('flight-bar').setAttribute('aria-valuenow', Math.round(v.pct));
    $('flight-bar').title = v.approx ? 'Approximate: the drive counts compressed bytes' : '';
  }
  $('flight-stats').textContent = v.stats.join(' · ');
  $('flight-stats').title = (s.restore && s.restore.current_file) || (s.deep && s.deep.last_path) || '';
  $('flight-settings').textContent = v.settings;
}

function renderScanPane(s) {
  const busy = s.activity !== 'idle';
  const state = s.drive.state;
  const t = state === 'ready' ? s.drive.tape : null;
  const empty = state === 'no_medium';
  const known = !!(t && t.cataloged && !t.needs_deep_scan);
  const b = $('btn-scan');
  b.textContent = empty ? 'Insert a tape to scan' : known ? 'Scan again' : 'Scan tape';
  b.classList.toggle('primary', !known);
  b.title = known ? 'Refreshes health and picks up a newer LTFS index; an unchanged index is skipped.' : '';
  b.disabled = busy || empty || state === 'unavailable' || state === 'in_use' || readOnly();
  $('btn-conveyor').disabled = busy || readOnly();
  if (readOnly()) b.title = $('btn-conveyor').title = READ_ONLY;
  else $('btn-conveyor').title = '';
  $('deep-note').hidden = !$('deep-scan').checked || !!(t && t.format && t.format !== 'bru');
}

/* Every snapshot. While a job is in flight the panes are hidden behind the monitor, so their DOM is not
   rebuilt on each progress tick; the next idle snapshot or a tab switch renders them in full. What a finished
   job means for the restore queue and the tab count is noted on every snapshot regardless, so nothing is
   missed in between. */
function renderScanner(s) {
  snap = s;
  $('scanner').classList.remove('is-offline');
  renderStrip(s);
  renderPanes();
  renderFlight(s);
  noteJobOutcome(s);
  if (IN_FLIGHT.has(s.activity)) return;
  renderScanPane(s);
  renderLastScan(s.last_scan);
  renderRestore();
}

/* A restore that finished since the last snapshot: trim the restore queue (a restore this page watched,
   that succeeded). The first snapshot only records what has already finished, so a reload never acts on an
   old summary. */
function noteJobOutcome(s) {
  const lr = s.last_restore;
  if (lastRestoreSeen === undefined) lastRestoreSeen = lr ? lr.finished_at : null;
  if (lr && lr.finished_at !== lastRestoreSeen) {
    lastRestoreSeen = lr.finished_at;
    const done = restoreWatched && lr.ok;
    restoreWatched = false;
    if (done) removeFromQueue((q) => q.serial === lr.serial);
  }
  if (s.activity === 'restoring' || s.restore) restoreWatched = true;

  renderTabCounts();
}

/* Restore (N): items in the restore queue. */
function renderTabCounts() {
  const n = queue.length;
  $('tab-restore').textContent = n ? `Restore (${num(n)})` : 'Restore';
}

function renderLastScan(ls) {
  const p = $('last-scan');
  p.replaceChildren();
  if (!ls) return;
  if (!ls.ok) {
    p.append(el('span', { class: 'dot bad' }), ' ',
      el('span', { text: `Last scan failed at ${ls.finished_at}: ${ls.error}` }));
    return;
  }
  const what = ls.mirror_of ? `mirror of ${ls.mirror_of.name} — files not duplicated`
    : ls.skipped ? 'unchanged since its last scan'
      : ls.files != null ? `${ls.deep ? 'deep scan, ' : ''}${plural(ls.files, 'file')}, ${bytes(ls.file_bytes)}` +
        `${ls.spanned ? ', continues on another tape' : ''}` : (FORMAT_NAME[ls.format] || ls.format);
  const warn = ls.warnings && ls.warnings.length ? `, ${plural(ls.warnings.length, 'warning')} (see the log)` : '';
  const impact = ls.tape_alert_impact;
  const alerts = (impact === 'warn' || impact === 'bad') ? ` · TapeAlert: ${ls.tape_alert_flags.map((f) => f.name).join(', ')}` : '';
  p.append(el('span', { class: 'dot ' + (impact === 'bad' ? 'bad' : (warn || alerts || ls.coherent === 0) ? 'warn' : 'good') }), ' ',
    el('span', { text: `Last scan at ${ls.finished_at}: ` }),
    el('span', { class: 'strong', text: ls.barcode || ls.serial }),
    el('span', { class: 'secondary', text: ` ${ls.label || ''} · ${what}${alerts}${warn}` }));
}

/* ---------- log ---------- */
function addLog(entry) {
  const list = $('log-lines');
  const atBottom = list.scrollTop + list.clientHeight >= list.scrollHeight - 4;
  list.append(el('li', {}, el('time', { text: entry.t }), el('span', { text: entry.msg })));
  while (list.children.length > 300) list.firstChild.remove();
  $('log-count').textContent = `(${list.children.length})`;
  if (atBottom) list.scrollTop = list.scrollHeight;
}

/* ---------- live events ---------- */
/* Snapshots are numbered by the server as they are taken (DriveWorker.snapshot), but they are published
   from several threads, so a lower-numbered one can arrive after a higher one: drop it. Equal numbers are the
   same snapshot, so re-applying one is harmless. A restart resets the count, and hello resets it here. */
let appliedRev = 0;
function connect() {
  const es = new EventSource('/api/events');
  es.addEventListener('hello', (e) => {
    const d = JSON.parse(e.data);
    appliedRev = d.revision || 0;
    /* After a switch the server comes back on another catalog: start this page over. */
    if (d.catalog && catalog && d.catalog.catalog_id !== catalog.catalog_id) { location.reload(); return; }
    if (d.catalog && catalog && d.catalog.open !== catalog.open) { location.reload(); return; }
    if (d.catalog) setCatalog(d.catalog);           // fresh recents and warnings after a reconnect
    $('log-lines').replaceChildren();
    (d.log || []).forEach(addLog);
    renderScanner(d);
  });
  es.addEventListener('state', (e) => {
    const d = JSON.parse(e.data);
    if (d.revision != null && d.revision < appliedRev) return;
    if (d.revision != null) appliedRev = d.revision;
    renderScanner(d);
  });
  es.addEventListener('log', (e) => addLog(JSON.parse(e.data)));
  es.addEventListener('export', (e) => exportProgress(JSON.parse(e.data)));
  es.addEventListener('tapes_changed', (e) => {
    const d = JSON.parse(e.data || '{}');
    if (d.removed) tapeRemoved(d.serial, d.promoted);
    loadShelf(); refreshFiles();
  });
  es.onerror = () => {
    if (restarting) return;                  // the server is reopening on another catalog
    $('drive-dot').className = 'dot bad';
    $('drive-text').textContent = 'Lost the connection to the catalog server. Retrying.';
    $('drive-note').textContent = '';
    $('scanner').classList.add('is-offline');
    for (const id of ['btn-scan', 'btn-check', 'btn-eject', 'btn-conveyor', 'btn-restore', 'btn-stop']) $(id).disabled = true;
  };
}

async function command(path, body) {
  try {
    await apiSend('POST', path, body);
    return true;
  } catch (err) {
    addLog({ t: new Date().toLocaleTimeString('en-GB'), msg: err.message });
    $('log').open = true;
    return false;
  }
}

/* The toggles remember their last setting. Auto-eject and Chime appear on both tabs and stay in step. */
const TWIN = { 'auto-eject': ['r-auto-eject'], chime: ['r-chime'] };
for (const id of ['auto-eject', 'chime', 'deep-scan']) {
  const boxes = [$(id), ...(TWIN[id] || []).map($)].filter(Boolean);
  const key = id;
  const saved = localStorage.getItem(`lto.${key}`);
  for (const box of boxes) {
    if (saved !== null) box.checked = saved === '1';
    else box.checked = boxes[0].checked;
    box.addEventListener('change', () => {
      for (const other of boxes) other.checked = box.checked;
      localStorage.setItem(`lto.${key}`, box.checked ? '1' : '0');
      if (snap) renderScanner(snap);
    });
  }
}

$('btn-scan').addEventListener('click', () => command('/api/drive/scan', {
  eject: $('auto-eject').checked, force: false, deep_scan: $('deep-scan').checked, chime: $('chime').checked,
}));
$('btn-conveyor').addEventListener('click', () => command('/api/drive/conveyor/start', {
  eject: $('auto-eject').checked, chime: $('chime').checked, deep_scan: $('deep-scan').checked,
}));
$('btn-stop').addEventListener('click', () => command('/api/drive/stop'));
$('btn-check').addEventListener('click', () => command('/api/drive/check'));
$('btn-eject').addEventListener('click', () => command('/api/drive/eject'));

/* ---------- search ---------- */
let searchTimer = null, searchCtl = null;

function scheduleSearch() {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(runSearch, 200);
}

async function runSearch() {
  const q = $('q').value.trim();
  if (searchCtl) searchCtl.abort();
  const results = $('results');
  if (q.length < 3) {
    results.replaceChildren();
    $('search-hint').textContent = q ? 'Keep typing: at least 3 characters.' : 'Type at least 3 characters.';
    return;
  }
  searchCtl = new AbortController();
  const fmt = $('format').value;
  let d;
  try {
    d = await apiGet(`/api/search?q=${enc(q)}&limit=100${fmt ? `&format=${enc(fmt)}` : ''}`, searchCtl.signal);
  } catch (err) {
    if (err.name === 'AbortError') return;
    $('search-hint').textContent = `Search failed: ${err.message}`;
    return;
  }
  if (!d.groups.length) {
    $('search-hint').textContent = `Nothing on any tape matches “${q}”.`;
    results.replaceChildren();
    return;
  }
  $('search-hint').textContent =
    `${plural(d.total, 'match', 'matches')} on ${plural(d.groups.length, 'tape')}.`;
  results.replaceChildren(...d.groups.map(renderGroup));
}

function renderGroup(g) {
  const gt = tapes.find((t) => t.tape_serial === g.tape_serial) || g;    // the shelf knows needs_deep_scan
  const head = el('div', { class: 'group-head' },
    el('button', { class: 'link quiet subhead', type: 'button', text: g.barcode || g.tape_serial,
      onclick: () => openTape(g.tape_serial, '/') }),
    el('span', { class: 'secondary', text: g.label || '' }),
    el('span', { class: 'small secondary', text: plural(g.match_count, 'match', 'matches') }),
    restorable(gt) && g.files.length ? queueLink({
      label: g.files.length < g.match_count ? `Add ${plural(g.files.length, 'shown match', 'shown matches')} to restore queue`
        : 'Add matches to restore queue',
      isQueued: () => g.files.every((f) => itemState(matchItem(g, f)) !== 'none'),
      add: () => addToQueue(g.files.map((f) => matchItem(g, f))),
      remove: () => removeFromQueue((q) => g.files.some((f) => itemKey(q) === itemKey(matchItem(g, f)))),
    }) : null);
  const rows = el('ul', { class: 'rows' }, g.files.map((f) => {
    const cut = f.path.lastIndexOf('/');
    const dir = f.path.slice(0, cut + 1), name = f.path.slice(cut + 1);
    return el('li', { class: 'match-row' }, el('button', {
      class: 'row-main match', type: 'button', title: 'Show in folder',
      onclick: () => openTape(g.tape_serial, dir || '/'),
    },
    el('span', { class: 'match-path' }, el('span', { class: 'secondary', text: dir }),
      el('span', { class: 'row-title', text: name })),
    el('span', { class: 'match-size small secondary', text: f.is_dir ? 'folder' : bytes(f.size_bytes) })),
    queueButton(restorable(gt) ? singleQueue(matchItem(g, f)) : null, name));
  }));
  const more = g.files.length < g.match_count
    ? el('p', { class: 'small secondary group-more',
      text: g.files.length
        ? `Showing ${num(g.files.length)} of ${num(g.match_count)}. Add more words to narrow it down.`
        : `${plural(g.match_count, 'match', 'matches')} on this tape. Add more words to list them.` })
    : null;
  return el('section', { class: 'group' }, head, rows, more);
}

$('q').addEventListener('input', scheduleSearch);
$('format').addEventListener('change', runSearch);

/* ---------- tape shelf ---------- */
let tapes = [];             // server (manual) order; the All files tape menu uses it too
let openSerial = null;
let panel = null;           // the open tape panel element, reused across shelf redraws
let shelfPending = false;   // a catalog change arrived mid-drag; reload after the drop

async function loadShelf() {
  if (drag) { shelfPending = true; return; }
  let d;
  try { d = await apiGet('/api/tapes'); } catch (err) {
    if (drag) { shelfPending = true; return; }
    $('shelf').replaceChildren(el('li', { class: 'empty secondary', text: `Could not load tapes: ${err.message}` }));
    return;
  }
  if (drag) { shelfPending = true; return; }     // a drag began while we were fetching
  tapes = d.tapes;
  reconcileQueue();
  const prim = tapes.filter((t) => !t.mirror_of);
  const mirrors = tapes.length - prim.length;
  const files = prim.reduce((a, t) => a + (t.file_count || 0), 0);
  const size = prim.reduce((a, t) => a + (t.file_bytes || 0), 0);
  $('shelf-summary').textContent = tapes.length       // physical cartridges; files counted once
    ? `${plural(tapes.length, 'tape')}${mirrors ? `, ${plural(mirrors, 'mirror')}` : ''} · ` +
      `${plural(files, 'file')} · ${bytes(size)}` : '';
  if (openSerial && !tapes.some((t) => t.tape_serial === openSerial && !t.mirror_of)) closeTape();
  renderShelf();
  renderFileMenus();
  renderRestore();
  if (openSerial && panel) {
    const t = tapes.find((x) => x.tape_serial === openSerial);
    if (t) updatePanelHead(t);
  }
}

/* Shelf sorts. Manual is the saved order and the only one that can be rearranged,
   so sorting A–Z never touches it. */
const SHELF_SORTS = ['manual', 'az', 'za', 'written', 'scanned'];
let shelfSort = SHELF_SORTS.includes(localStorage.getItem('lto.shelf-sort')) ? localStorage.getItem('lto.shelf-sort') : 'manual';
const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
const tapeName = (t) => t.barcode || t.label || t.tape_serial;
const stamp = (s) => {
  const v = s ? Date.parse(String(s).replace(/(\.\d{3})\d+/, '$1')) : NaN;
  return isNaN(v) ? null : v;
};
const newestFirst = (key) => (a, b) => {
  const x = stamp(a[key]), y = stamp(b[key]);
  if (x === y) return collator.compare(tapeName(a), tapeName(b));
  if (x === null) return 1;                  // undated tapes last
  if (y === null) return -1;
  return y - x;
};
const SHELF_ORDER = {
  manual: (a, b) => (a.sort_order ?? Infinity) - (b.sort_order ?? Infinity) || collator.compare(tapeName(a), tapeName(b)),
  az: (a, b) => collator.compare(tapeName(a), tapeName(b)),
  za: (a, b) => collator.compare(tapeName(b), tapeName(a)),
  written: newestFirst('format_time'),
  scanned: newestFirst('scanned_at'),
};
/* The shelf lists primaries; each mirror cartridge sits inside its primary's row. */
const shelfTapes = () => tapes.filter((t) => !t.mirror_of).sort(SHELF_ORDER[shelfSort]);
const mirrorsOf = (t) => (t.mirrors || []).map((s) => tapes.find((x) => x.tape_serial === s)).filter(Boolean);

$('shelf-sort').value = shelfSort;
$('shelf-sort').addEventListener('change', () => {
  shelfSort = $('shelf-sort').value;
  localStorage.setItem('lto.shelf-sort', shelfSort);
  renderShelf();
});

/* TapeAlert flags arrive decoded from the server (lto_catalog.TAPE_ALERT_FLAGS); no table here. */
const SEVERITY = { critical: 'Critical', warning: 'Warning', informational: 'Informational', unknown: 'Unknown' };
function health(t) {
  const flags = t.tape_alert_flags || [];
  const impact = t.tape_alert_impact || 'none';
  const names = flags.map((f) => f.name).join(', ');
  const title = flags.length ? ['TapeAlert flags left by the drive on this tape\'s previous load:',
    ...flags.map((f) => `Flag ${f.flag} ${f.name} (T10 severity: ${SEVERITY[f.spec_severity] || f.spec_severity}). ${f.summary}`),
  ].join('\n') : null;
  let dot = 'good', text = 'Healthy';
  if (impact === 'bad' || impact === 'warn') {
    dot = impact; text = names;
  } else if (t.coherent === 0) {
    dot = 'warn'; text = 'Index not coherent';
  } else if (impact === 'info') {
    text = `Healthy · ${names}`;
  }
  return el('span', title ? { title } : {}, el('span', { class: 'dot ' + dot }), text);
}

function tapeMeta(t) {
  return [
    el('span', { text: FORMAT_NAME[t.format] || t.format || 'Unknown format' }),
    t.file_count != null ? el('span', { text: `${plural(t.file_count, 'file')}, ${bytes(t.file_bytes)}` }) : null,
    health(t),
    t.format === 'bru' && t.format_time ? el('span', { text: `Written ${date(t.format_time)}` }) : null,
    t.needs_deep_scan ? el('span', { text: 'Needs a deep scan' }) : null,
    el('span', { class: 'secondary', text: `Scanned ${date(t.scanned_at)}` }),
  ];
}

function renderShelf() {
  const ul = $('shelf');
  if (!tapes.length) {
    ul.replaceChildren(el('li', { class: 'empty secondary', text: 'No tapes yet. Insert a tape and press Scan tape.' }));
    return;
  }
  const manual = shelfSort === 'manual' && !readOnly();
  const list = shelfTapes();
  const focused = ul.contains(document.activeElement) ? document.activeElement : null;
  const focusRole = focused && ['grip', 'row-main', 'qbtn'].map((c) => `.${c}`).find((c) => focused.matches(c));
  const focusSerial = focused && focused.closest('li[data-serial]') && focused.closest('li[data-serial]').dataset.serial;
  ul.replaceChildren(...list.map((t, i) => {
    const li = el('li', { 'data-serial': t.tape_serial },
      manual ? el('button', { class: 'grip', type: 'button', 'data-serial': t.tape_serial,
        title: 'Drag to reorder, or use the arrow keys',
        'aria-label': `Move ${tapeName(t)}, position ${i + 1} of ${list.length}. Arrow up or down to move.`,
        text: '⋮⋮' }) : null,
      el('button', { class: 'row-main', type: 'button', 'aria-expanded': String(t.tape_serial === openSerial),
        onclick: () => (openSerial === t.tape_serial ? closeTape() : openTape(t.tape_serial, '/')) },
      el('span', { class: 'row-line' },
        el('span', { class: 'row-title' }, el('span', { class: 'chev', 'aria-hidden': 'true',
          text: t.tape_serial === openSerial ? '▾' : '▸' }), t.barcode || t.tape_serial),
        el('span', { class: 'secondary', text: t.label || '' })),
      el('span', { class: 'row-meta small' }, tapeMeta(t))),
      queueButton(restorable(t) ? singleQueue(tapeItem(t)) : null, `whole tape ${tapeName(t)}`),
      mirrorsOf(t).length ? el('p', { class: 'row-mirrors row-meta small' }, mirrorsOf(t).map((m) =>
        el('span', {}, el('span', { class: 'secondary', text: 'Mirror ' }), `${tapeName(m)} · `, health(m)))) : null);
    if (t.tape_serial === openSerial && panel) li.append(panel);
    return li;
  }));
  if (focused && focused.isConnected) focused.focus({ preventScroll: true });     // inside the panel
  else if (focusRole && focusSerial) {
    const again = ul.querySelector(`li[data-serial="${CSS.escape(focusSerial)}"] > ${focusRole}`);
    if (again) again.focus({ preventScroll: true });
  }
}

/* ---------- manual reorder: drag the grip, or arrow keys on it ---------- */
let drag = null;   // { serial, li, pointerId, startY, y, active, from, to, rule, raf, panelWasOpen }

function shelfError(msg) {
  $('shelf-error').textContent = msg || '';
  $('shelf-error').hidden = !msg;
}

/* Keep one shelf row fixed on screen while the layout around it changes. */
function holdRow(serial, change) {
  const row = () => $('shelf').querySelector(`li[data-serial="${CSS.escape(serial)}"]`);
  const before = row() ? row().getBoundingClientRect().top : null;
  change();
  const r = row();
  if (before !== null && r) window.scrollBy(0, r.getBoundingClientRect().top - before);
}

/* The caller has already applied `order` locally (optimistic); this persists it. */
async function saveOrder(order) {
  try {
    await apiSend('POST', '/api/tapes/order', { order });
    shelfError('');
  } catch (err) {
    shelfError(`Could not save the new order: ${err.message}. Showing the saved order.`);
    loadShelf();
  }
}

function manualOrder() { return shelfTapes().map((t) => t.tape_serial); }

function shelfRows() { return [...$('shelf').children].filter((li) => li.dataset.serial); }

/* Slot under the pointer: 0..n, the number of rows whose midpoint is above it. */
function slotAt(y) {
  let slot = 0;
  for (const li of shelfRows()) {
    const r = li.getBoundingClientRect();
    if (y > r.top + r.height / 2) slot++;
  }
  return slot;
}

function placeRule() {
  const rows = shelfRows();
  drag.to = slotAt(drag.y);
  const noop = drag.to === drag.from || drag.to === drag.from + 1;
  drag.rule.hidden = noop;
  if (noop) return;
  const top = drag.to < rows.length ? rows[drag.to].offsetTop : rows[rows.length - 1].offsetTop + rows[rows.length - 1].offsetHeight;
  drag.rule.style.top = `${top - 1}px`;
}

function autoScroll() {
  if (!drag || !drag.active) return;
  const edge = 56, y = drag.y, h = window.innerHeight;
  const dy = y < edge ? -Math.ceil((edge - y) / 3) : y > h - edge ? Math.ceil((y - (h - edge)) / 3) : 0;
  if (dy) { window.scrollBy(0, dy); placeRule(); }
  drag.raf = requestAnimationFrame(autoScroll);
}

function startDrag() {
  drag.active = true;
  drag.from = shelfRows().indexOf(drag.li);
  drag.panelWasOpen = !!(panel && !panel.hidden && panel.isConnected);
  if (drag.panelWasOpen) holdRow(drag.serial, () => { panel.hidden = true; });
  drag.li.classList.add('is-dragging');
  document.body.classList.add('is-reordering');
  drag.rule = el('div', { class: 'drop-rule', 'aria-hidden': 'true' });
  $('shelf').append(drag.rule);
  placeRule();
  drag.raf = requestAnimationFrame(autoScroll);
}

/* End a drag: drop (commit) or cancel. Restores the panel under its own tape. */
function endDrag(commit) {
  const d = drag;
  drag = null;
  document.removeEventListener('keydown', onDragKey, true);
  if (!d) return;
  if (d.li.hasPointerCapture && d.li.hasPointerCapture(d.pointerId)) d.li.releasePointerCapture(d.pointerId);
  if (!d.active) { if (shelfPending) { shelfPending = false; loadShelf(); } return; }
  cancelAnimationFrame(d.raf);
  d.rule.remove();
  d.li.classList.remove('is-dragging');
  document.body.classList.remove('is-reordering');
  let order = null;
  if (commit && d.to !== d.from && d.to !== d.from + 1) {
    order = manualOrder();
    const [moved] = order.splice(d.from, 1);
    order.splice(d.to > d.from ? d.to - 1 : d.to, 0, moved);
    tapes.forEach((t) => { t.sort_order = order.indexOf(t.tape_serial) + 1; });
    holdRow(d.serial, renderShelf);
  }
  if (d.panelWasOpen && panel) holdRow(d.serial, () => { panel.hidden = false; });
  if (order) saveOrder(order);
  if (shelfPending) { shelfPending = false; loadShelf(); }
}

function onDragKey(e) {
  if (e.key === 'Escape' && drag) { e.preventDefault(); e.stopPropagation(); endDrag(false); }
}

$('shelf').addEventListener('pointerdown', (e) => {
  const grip = e.target.closest('.grip');
  if (!grip || e.button !== 0 || drag || shelfSort !== 'manual' || readOnly()) return;
  e.preventDefault();                       // no text selection, no native drag
  const li = grip.closest('li');
  drag = { serial: grip.dataset.serial, li, pointerId: e.pointerId, startY: e.clientY, y: e.clientY, active: false };
  li.setPointerCapture(e.pointerId);
  document.addEventListener('keydown', onDragKey, true);
  grip.focus({ preventScroll: true });
});
$('shelf').addEventListener('pointermove', (e) => {
  if (!drag || e.pointerId !== drag.pointerId) return;
  drag.y = e.clientY;
  if (!drag.active && Math.abs(e.clientY - drag.startY) >= 5) startDrag();
  else if (drag.active) placeRule();
});
$('shelf').addEventListener('pointerup', (e) => { if (drag && e.pointerId === drag.pointerId) endDrag(true); });
$('shelf').addEventListener('pointercancel', (e) => { if (drag && e.pointerId === drag.pointerId) endDrag(false); });
$('shelf').addEventListener('lostpointercapture', (e) => { if (drag && e.pointerId === drag.pointerId) endDrag(false); });

$('shelf').addEventListener('keydown', (e) => {
  const grip = e.target.closest('.grip');
  if (!grip || drag || readOnly() || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown')) return;
  e.preventDefault();
  const order = manualOrder();
  const from = order.indexOf(grip.dataset.serial);
  const to = from + (e.key === 'ArrowUp' ? -1 : 1);
  if (from < 0 || to < 0 || to >= order.length) return;
  order.splice(to, 0, order.splice(from, 1)[0]);
  tapes.forEach((t) => { t.sort_order = order.indexOf(t.tape_serial) + 1; });
  holdRow(grip.dataset.serial, renderShelf);      // renderShelf keeps the grip focused
  saveOrder(order);
});

/* ---------- tape panel: Finder-style browser ---------- */
const PAGE = 200;
let view = null;       // { serial, dir, offset }
let browseCtl = null;

function closeTape() {
  openSerial = null; panel = null; view = null;
  renderShelf();
}

async function openTape(serial, dir) {
  let t = tapes.find((x) => x.tape_serial === serial);
  if (t && t.mirror_of) t = tapes.find((x) => x.tape_serial === t.mirror_of);    // a mirror opens its primary
  if (!t) return;
  serial = t.tape_serial;
  if (currentView !== 'shelf') showView('shelf');
  if (openSerial !== serial || !panel) {
    openSerial = serial;
    panel = buildPanel(t);
    renderShelf();
  }
  await browseTo(dir, 0);
  panel.scrollIntoView({ block: 'nearest' });
}

function buildPanel(t) {
  const field = (key, label, wide, placeholder) => {
    const input = el('input', { type: 'text', placeholder, spellcheck: 'false', readonly: readOnly() });
    const hint = el('span', { class: 'small secondary field-hint' });
    if (key === 'notes') input.addEventListener('input', () => { input.title = input.value; });
    const node = el('label', { class: key === 'notes' ? 'field field-notes' : wide ? 'field field-wide' : 'field' },
      el('span', { class: 'small secondary', text: label }), input, hint);
    return { key, input, hint, node };
  };
  const fields = [
    field('barcode', 'Barcode', false, ''),
    field('label', 'Label', true, ''),
    field('notes', 'Notes', true, 'Anything worth remembering'),
  ];
  const status = el('span', { class: 'small secondary', role: 'status' });
  const save = async () => {
    const body = {};
    for (const f of fields) body[f.key] = f.input.value;
    status.className = 'small secondary';
    status.textContent = 'Saving';
    try {
      const d = await apiSend('PATCH', `/api/tapes/${enc(t.tape_serial)}`, body);
      p._synced = null;                   // take every value from the server, edited or not
      updatePanelHead(d.tape, p);
      status.textContent = 'Saved';
    } catch (err) {
      status.className = 'small error-text';
      status.textContent = `Not saved: ${err.message}`;
    }
  };
  for (const f of fields) f.input.addEventListener('keydown', (e) => { if (e.key === 'Enter') save(); });

  const p = el('div', { class: 'panel' },
    el('div', { class: 'panel-head' },
      el('p', { class: 'subhead', 'data-role': 'title' }),
      el('span', { class: 'panel-actions' },
        restorable(t) ? queueLink({
          label: 'Add tape to restore queue',
          isQueued: () => queue.some((q) => q.type === 'tape' && q.serial === t.tape_serial),
          add: () => addToQueue([tapeItem(t)]),
          remove: () => removeFromQueue((q) => q.type === 'tape' && q.serial === t.tape_serial),
        }) : null,
        el('button', { class: 'button button-sm', type: 'button', text: 'Close', onclick: closeTape }))),
    el('p', { class: 'small secondary panel-meta', 'data-role': 'meta' }),
    el('div', { class: 'panel-edit' }, fields.map((f) => f.node)),
    el('div', { class: 'panel-bar' },
      el('p', {}, el('button', { class: 'button button-sm', type: 'button', text: 'Save', onclick: save,
        disabled: readOnly(), title: readOnly() ? READ_ONLY : null }), status),
      el('p', { 'data-role': 'remove' }, readOnly() ? el('span', { class: 'small secondary', text: READ_ONLY })
        : removeControl(t.tape_serial, 'Remove from catalog…'))),
    el('div', { class: 'mirrors small', 'data-role': 'mirrors' }),
    el('nav', { class: 'crumbs small', 'aria-label': 'Folder path', 'data-role': 'crumbs' }),
    el('p', { class: 'small secondary dir-stats', 'data-role': 'stats' }),
    el('div', { class: 'listing', 'data-role': 'listing' }),
    el('div', { class: 'pager small', 'data-role': 'pager' }));
  p._fields = fields;
  p._synced = null;
  updatePanelHead(t, p);
  return p;
}

const part = (p, role) => p.querySelector(`[data-role="${role}"]`);

function updatePanelHead(t, p = panel) {
  part(p, 'title').textContent = `${t.barcode || t.tape_serial}${t.label ? '  ' : ''}`;
  if (t.label) part(p, 'title').append(el('span', { class: 'secondary', text: t.label }));
  const bits = [
    `Serial ${t.tape_serial}`,
    FORMAT_NAME[t.format] || t.format,
    t.index_generation != null ? `index generation ${t.index_generation}` : null,
    t.creator || null,
    t.format_time ? `${t.format === 'ltfs' ? 'formatted' : 'written'} ${date(t.format_time, true)}` : null,
    t.health,
    t.scanned_at ? `scanned ${date(t.scanned_at, true)}` : null,
  ].filter(Boolean);
  part(p, 'meta').textContent = bits.join(' · ');
  renderPanelMirrors(t, p);

  /* Editor: refresh a field only if the user has not typed in it since the last sync.
     A custom barcode or label shows what the tape itself says; clearing the field restores it. */
  const now = { barcode: t.barcode || '', label: t.label || '', notes: t.notes || '' };
  const raw = { barcode: t.raw_barcode, label: t.raw_label };
  for (const f of p._fields) {
    if (!p._synced || f.input.value === p._synced[f.key]) f.input.value = now[f.key];
    if (f.key === 'notes') { f.input.title = f.input.value; continue; }
    const custom = t[`user_${f.key}`] != null;
    f.hint.textContent = custom ? `On tape: ${raw[f.key] || `no ${f.key}`}` : '';
    f.input.placeholder = raw[f.key] ? '' : `None on the tape`;
    f.input.title = custom ? `Clear to use what the tape says (${raw[f.key] || `no ${f.key}`})` : '';
  }
  p._synced = now;
}

async function browseTo(dir, offset) {
  if (!panel) return;
  view = { serial: openSerial, dir, offset };
  if (browseCtl) browseCtl.abort();
  browseCtl = new AbortController();
  let d;
  try {
    d = await apiGet(`/api/tapes/${enc(view.serial)}/browse?dir=${enc(dir)}&limit=${PAGE}&offset=${offset}`,
      browseCtl.signal);
  } catch (err) {
    if (err.name === 'AbortError') return;
    part(panel, 'listing').replaceChildren(el('p', { class: 'empty error-text small', text: err.message }));
    return;
  }
  renderCrumbs(d);
  part(panel, 'stats').textContent = d.file_count || d.dir_count
    ? `${bytes(d.total_bytes)} in ${plural(d.file_count, 'file')} and ${plural(d.dir_count, 'folder')}`
    : 'This folder is empty.';
  renderListing(d);
  renderPager(d);
}

/* Breadcrumbs for a folder path: root label, then one link per folder; the last is plain text. */
function crumbNodes(rootLabel, dir, go) {
  const parts = dir === '/' ? [] : dir.slice(1).split('/');
  const crumb = (label, path, here) => here
    ? el('span', { class: 'here', text: label })
    : el('button', { class: 'link', type: 'button', text: label, onclick: () => go(path) });
  const nodes = [crumb(rootLabel, '/', parts.length === 0)];
  parts.forEach((name, i) => {
    nodes.push(el('span', { class: 'sep', text: '/' }));
    nodes.push(crumb(name, '/' + parts.slice(0, i + 1).join('/'), i === parts.length - 1));
  });
  return nodes;
}

const parentOf = (path) => path.slice(0, path.lastIndexOf('/')) || '/';

function renderCrumbs(d) {
  const t = d.tape;
  part(panel, 'crumbs').replaceChildren(...crumbNodes(t.barcode || t.tape_serial, d.dir, (p) => browseTo(p, 0)));
}

/* One list primitive for folder listings and All files: name, size, a third column, modified,
   then the Queue button (queue(e) -> { state, add, remove } or null).
   Folders open with onDir; files toggle the attributes drawer. */
function entryList(entries, { third, thirdHead, onDir, sub, queue: rowQueue }) {
  const head = el('div', { class: 'entry entry-head small secondary' },
    el('span', { text: 'Name' }), el('span', { class: 'num', text: 'Size' }),
    el('span', { class: 'num col-count', text: thirdHead }), el('span', { class: 'num col-date', text: 'Modified' }),
    el('span', { 'aria-hidden': 'true' }));
  const ul = el('ul', { class: 'rows' }, entries.map((e) => {
    const li = el('li');
    const name = el('span', { class: 'entry-name' + (e.is_dir ? ' is-dir' : ''), role: 'button', tabindex: '0' },
      e.is_dir ? el('span', { class: 'square', 'aria-hidden': 'true' }) : null, e.name);
    const act = () => (e.is_dir ? onDir(e) : toggleDrawer(li, e));
    name.addEventListener('click', act);
    name.addEventListener('keydown', (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); act(); } });
    li.append(el('div', { class: 'entry' },
      el('div', { class: 'entry-main' }, name, sub ? el('span', { class: 'entry-sub small secondary', text: sub(e) }) : null),
      el('span', { class: 'num small', text: bytes(e.size_bytes) }),
      el('span', { class: 'num small secondary col-count' }, third(e)),
      el('span', { class: 'num small secondary col-date', text: date(e.mtime) }),
      queueButton(rowQueue ? rowQueue(e) : null, e.name)));
    return li;
  }));
  return [head, ul];
}

/* Shared pager: nothing when everything fits on one page. */
function pagerNodes(total, offset, limit, go) {
  if (total <= limit) return [];
  const from = offset + 1, to = Math.min(offset + limit, total);
  return [
    el('span', { class: 'secondary', text: `Showing ${num(from)}–${num(to)} of ${num(total)}` }),
    el('button', { class: 'button button-sm', type: 'button', text: 'Previous', disabled: offset === 0,
      onclick: () => go(Math.max(0, offset - limit)) }),
    el('button', { class: 'button button-sm', type: 'button', text: 'Next', disabled: to >= total,
      onclick: () => go(offset + limit) }),
  ];
}

function renderListing(d) {
  const t = d.tape;
  part(panel, 'listing').replaceChildren(...(d.entries.length
    ? entryList(d.entries, { thirdHead: 'Contents', onDir: (e) => browseTo(e.path, 0),
      third: (e) => (e.is_dir ? plural(e.file_count || 0, 'file') : ''),
      queue: (e) => (restorable(t) ? singleQueue(entryItem(t, e)) : null) })
    : [el('p', { class: 'empty secondary', text: 'Nothing in this folder.' })]));
}

function renderPager(d) {
  part(panel, 'pager').replaceChildren(...pagerNodes(d.children, d.offset, d.limit, (o) => browseTo(d.dir, o)));
}

/* File drawer: the copies of this file (when the row is merged across tapes), then the
   extended attributes of one copy. With several copies, any copy's attributes can be shown. */
function toggleDrawer(li, e) {
  const open = li.querySelector('.drawer');
  if (open) { open.remove(); return; }
  const copies = e.copies || [];
  const drawer = el('div', { class: 'drawer' });
  const attrs = el('div');
  li.append(drawer);
  const show = async (fid) => {
    drawer._fid = fid;
    drawer.replaceChildren(...(copies.length ? [copiesNode(e.path, copies, fid, show)] : []), attrs);
    attrs.replaceChildren(el('p', { class: 'small secondary', text: 'Loading attributes' }));
    let d;
    try { d = await apiGet(`/api/files/${fid}/xattrs`); } catch (err) {
      if (drawer._fid === fid) attrs.replaceChildren(el('p', { class: 'small error-text', text: err.message }));
      return;
    }
    if (drawer._fid === fid) attrs.replaceChildren(...attributeNodes(d, copies.length > 0, copies.length > 1));
  };
  show(e.id);
}

function copiesNode(path, copies, current, show) {
  return el('div', { class: 'copies small' },
    el('p', { class: 'secondary', text: plural(copies.length, 'copy', 'copies') }),
    el('ul', {}, copies.map((c) => el('li', { class: 'copy' },
      el('span', {}, el('button', { class: 'link quiet strong', type: 'button', text: c.barcode || c.tape_serial,
        title: c.label || null, onclick: () => openTape(c.tape_serial, parentOf(path)) })),
      el('span', { class: 'num secondary col-block', text: c.start_block != null ? `Block ${num(c.start_block)}` : '' }),
      el('span', { class: 'num', text: bytes(c.size_bytes) }),
      copies.length < 2 ? el('span') : c.file_id === current
        ? el('span', { class: 'secondary', text: 'Attributes below' })
        : el('span', {}, el('button', { class: 'link quiet', type: 'button', text: 'Show attributes',
          onclick: () => show(c.file_id) })),
      (() => {
        const t = tapes.find((x) => x.tape_serial === c.tape_serial);
        return t && restorable(t) ? fileQueueLink(c.file_id, t, path, c.size_bytes) : el('span');
      })()))));
}

function attributeNodes(d, hasCopies, which) {
  const f = d.file;
  const rows = [['Path', f.path], ['Modified', date(f.mtime, true)]];
  if (!hasCopies) {
    rows.splice(1, 0, ['Size', `${bytes(f.size_bytes)} (${num(f.size_bytes)} bytes)`]);
    rows.push(['Start block', f.start_block != null ? num(f.start_block) : '']);
  }
  const dl = el('dl', {});
  for (const [k, v] of rows) if (v) dl.append(el('dt', { text: k }), el('dd', { text: v }));
  let shown = 0;
  for (const x of d.xattrs) {
    let value = x.value ?? '';
    if (x.key === 'com.apple.FinderInfo') {
      value = finderInfo(value);
      if (value === null) continue;           // all zeros: says nothing
    }
    shown++;
    dl.append(el('dt', { text: x.key }), el('dd', { class: HASH_KEY.test(x.key) ? 'hash' : null, text: value }));
  }
  const on = which ? ` on ${f.barcode || f.tape_serial}` : '';
  return [el('p', { class: 'small secondary',
    text: shown ? `${plural(shown, 'extended attribute')}${on}` : `No extended attributes${on}.` }), dl];
}

/* com.apple.FinderInfo arrives as "base64:...". All zeros -> null (drop it);
   otherwise the classic 4-char type and creator codes. */
function finderInfo(v) {
  if (!v.startsWith('base64:')) return v;
  let b;
  try { b = Uint8Array.from(atob(v.slice(7)), (c) => c.charCodeAt(0)); } catch (err) { return v; }
  if (b.every((x) => x === 0)) return null;
  const code = (i) => {
    const s = b.slice(i, i + 4);
    if (s.length < 4 || s.every((x) => x === 0) || !s.every((x) => x >= 32 && x < 127)) return '';
    return String.fromCharCode(...s).trim();
  };
  const type = code(0), creator = code(4);
  const bits = [type ? `Finder type ${type}` : null, creator ? `creator ${creator}` : null].filter(Boolean);
  return bits.length ? bits.join(', ') : 'Finder flags only, no type or creator';
}

/* Each mirror cartridge: its health and its own Remove. */
function renderPanelMirrors(t, p) {
  const ms = mirrorsOf(t);
  const box = part(p, 'mirrors');
  box.hidden = !ms.length;
  box.replaceChildren(...(ms.length ? [
    el('p', { class: 'secondary', text: `${ms.length === 1 ? 'Mirror' : 'Mirrors'}: same files on another cartridge` }),
    ...ms.map((m) => el('div', { class: 'mirror' },
      el('span', { class: 'strong', text: tapeName(m) }),
      m.label && m.label !== tapeName(m) ? el('span', { class: 'secondary', text: m.label }) : null,
      el('span', { class: 'secondary', text: `Serial ${m.tape_serial}` }),
      health(m),
      m.scanned_at ? el('span', { class: 'secondary', text: `scanned ${date(m.scanned_at)}` }) : null,
      readOnly() ? null : el('span', { class: 'mirror-remove' }, removeControl(m.tape_serial, 'Remove')))),
  ] : []));
}

/* What removing a tape does, in one line. */
function removeConsequence(serial) {
  const t = tapes.find((x) => x.tape_serial === serial);
  if (!t) return '';
  const name = tapeName(t);
  const ms = mirrorsOf(t);
  const what = t.mirror_of ? ''
    : ms.length ? ` ${tapeName(ms[0])} becomes the main copy.`
      : t.file_count ? ` ${plural(t.file_count, 'file')} leave the catalog.` : '';
  return `Remove ${name} from the catalog?${what} Saved index is kept; the tape itself is untouched.`;
}

/* "Remove…" that expands in place into a two-step confirm. */
function removeControl(serial, label) {
  const box = el('span', { class: 'confirm' });
  const idle = () => box.replaceChildren(el('button', { class: 'button button-sm danger', type: 'button', text: label,
    onclick: ask }));
  const ask = () => {
    const status = el('span', { class: 'small error-text', role: 'status' });
    const yes = el('button', { class: 'button button-sm danger armed', type: 'button', text: 'Remove', onclick: async () => {
      yes.disabled = true;
      status.textContent = '';
      try {
        const d = await apiSend('DELETE', `/api/tapes/${enc(serial)}`);
        tapeRemoved(serial, d.promoted);
        loadShelf(); refreshFiles();
      } catch (err) {
        yes.disabled = false;
        status.textContent = `Not removed: ${err.message}`;
      }
    } });
    box.replaceChildren(el('span', { class: 'small', text: removeConsequence(serial) }), ' ', yes, ' ',
      el('button', { class: 'button button-sm', type: 'button', text: 'Cancel', onclick: idle }), ' ', status);
    yes.focus();
  };
  idle();
  return box;
}

/* A tape left the catalog (this tab or another): its queued items move to the promoted mirror,
   by path (file ids differ between cartridges); the panel closes. */
function tapeRemoved(serial, promoted) {
  if (openSerial === serial) closeTape();
  if (!promoted || !queue.some((q) => q.serial === serial)) return;
  queue = mergeItems([], queue.map((q) => (q.serial !== serial ? q
    : Object.assign({}, q, { serial: promoted, barcode: nameOf(promoted), file_id: undefined }))));
  queueChanged();
}

/* ---------- views: Tape shelf · All files ---------- */
let currentView = 'shelf';

function showView(name) {
  currentView = name;
  localStorage.setItem('lto.view', name);
  $('view-shelf').hidden = name !== 'shelf';      // hidden, not destroyed: an open tape panel survives
  $('view-files').hidden = name !== 'files';
  $('catalog').dataset.view = name;
  for (const v of ['shelf', 'files']) {
    $(`tab-${v}`).setAttribute('aria-selected', String(name === v));
    $(`tab-${v}`).tabIndex = name === v ? 0 : -1;
  }
  if (name === 'files' && files.stale) loadFiles(files.offset);
}

$('tab-shelf').addEventListener('click', () => showView('shelf'));
$('tab-files').addEventListener('click', () => showView('files'));
$('tab-shelf').parentElement.addEventListener('keydown', (e) => {
  const keys = { ArrowLeft: 'shelf', ArrowRight: 'files', Home: 'shelf', End: 'files' };
  if (!keys[e.key]) return;
  e.preventDefault();
  showView(keys[e.key]);
  $(`tab-${keys[e.key]}`).focus();
});

/* ---------- all files: Folders (merged across tapes) · List ---------- */
const FILES_PAGE = 100;
const SORTS = {
  folders: [['name_asc', 'Name A–Z'], ['size_desc', 'Largest first'], ['size_asc', 'Smallest first'],
    ['mtime_desc', 'Newest first']],
  list: [['size_desc', 'Largest first'], ['size_asc', 'Smallest first'], ['mtime_desc', 'Newest first'],
    ['name_asc', 'Name A–Z'], ['tape_asc', 'Tape']],
};
const files = { mode: 'folders', dir: '/', offset: 0, stale: true, ctl: null,
  sort: { folders: 'name_asc', list: 'size_desc' } };
let extTimer = null;

function cleanExt() {
  return $('f-ext').value.trim().toLowerCase().replace(/^\.+/, '');
}

/* Tape, extension, sort and folder: the same scope for the listing and the CSV export. */
function filesParams() {
  const p = new URLSearchParams();
  if ($('f-tape').value) p.set('tape', $('f-tape').value);
  const ext = cleanExt();
  if (ext) p.set('ext', ext);
  p.set('sort', $('f-sort').value);
  if (files.dir !== '/') p.set('dir', files.dir);
  return p;
}

function updateExportLink() {
  $('export-csv').href = `/api/files.csv?${filesParams()}`;
}

/* Folders browses one folder at a time; List shows every file under the current folder.
   An extension only makes sense as a list, so Folders clears it. */
function setMode(mode) {
  files.mode = mode;
  $('mode-folders').setAttribute('aria-pressed', String(mode === 'folders'));
  $('mode-list').setAttribute('aria-pressed', String(mode === 'list'));
  if (mode === 'folders') $('f-ext').value = '';
  $('f-sort').replaceChildren(...SORTS[mode].map(([v, label]) => el('option', { value: v, text: label })));
  $('f-sort').value = files.sort[mode];
}

function filtersChanged() {
  updateExportLink();
  loadFiles(0);
}

function openFolder(dir) {
  files.dir = dir;
  filtersChanged();
}

function renderFilesCrumbs() {
  const t = tapes.find((x) => x.tape_serial === $('f-tape').value);
  $('files-crumbs').replaceChildren(...crumbNodes(t ? (t.barcode || t.tape_serial) : 'All tapes', files.dir, openFolder));
}

function clearFiles(message) {
  $('files-summary').textContent = message;
  $('files-listing').replaceChildren();
  $('files-pager').replaceChildren();
}

async function loadFiles(offset) {
  if (files.ctl) files.ctl.abort();
  renderFilesCrumbs();
  const ext = cleanExt();
  if (ext && !/^[a-z0-9]{1,10}$/.test(ext)) {
    clearFiles('An extension is up to 10 letters or digits, like mov or r3d.');
    return;
  }
  const ctl = files.ctl = new AbortController();
  files.offset = offset;
  files.stale = false;
  const folders = files.mode === 'folders';
  const p = filesParams();
  if (folders) p.set('dir', files.dir);
  p.set('limit', folders ? PAGE : FILES_PAGE);
  p.set('offset', offset);
  let d;
  try { d = await apiGet(`${folders ? '/api/browse' : '/api/files'}?${p}`, ctl.signal); } catch (err) {
    if (err.name === 'AbortError') return;
    clearFiles(`Could not load ${folders ? 'this folder' : 'files'}: ${err.message}`);
    return;
  }
  if (ctl !== files.ctl) return;
  const total = folders ? d.children : d.total_count;
  if (d.offset > 0 && d.offset >= total) {      // the list shrank under us: step back
    loadFiles(Math.max(0, Math.ceil(total / d.limit) - 1) * d.limit);
    return;
  }
  if (folders) renderFolder(d); else renderFileList(d);
  $('files-pager').replaceChildren(...pagerNodes(total, d.offset, d.limit, (o) => {
    loadFiles(o);
    $('view-files').scrollIntoView({ block: 'start' });
  }));
}

/* Tape column for merged rows: one or two barcodes as links to that tape, else 'N tapes'. */
function tapeCell(e) {
  const ts = e.tapes || e.copies.map((c) => ({ tape_serial: c.tape_serial, barcode: c.barcode || c.tape_serial }));
  if (ts.length > 2) return el('span', { text: e.tape_label, title: ts.map((t) => t.barcode).join(', ') });
  const at = e.is_dir ? e.path : parentOf(e.path);
  return el('span', {}, ts.flatMap((t, i) => [i ? ', ' : null,
    el('button', { class: 'link quiet', type: 'button', text: t.barcode, onclick: () => openTape(t.tape_serial, at) })]));
}

function renderFolder(d) {
  $('files-summary').textContent = !d.tape_count
    ? (d.dir === '/' ? 'No tapes match these filters.' : 'This folder is not on any tape that matches these filters.')
    : d.file_count || d.dir_count
      ? `${bytes(d.total_bytes)} in ${plural(d.file_count, 'file')} and ${plural(d.dir_count, 'folder')}` +
        ` on ${plural(d.tape_count, 'tape')}`
      : 'This folder is empty.';
  $('files-listing').replaceChildren(...(d.entries.length
    ? entryList(d.entries, { thirdHead: 'Tape', onDir: (e) => openFolder(e.path), third: tapeCell,
      queue: (e) => (e.is_dir ? mergedDirQueue(e) : mergedFileQueue(e)) })
    : []));
}

function renderFileList(d) {
  const where = files.dir === '/' ? '' : ` in ${files.dir.slice(files.dir.lastIndexOf('/') + 1)}`;
  $('files-summary').textContent = d.total_count
    ? `${plural(d.total_count, 'file')}, ${bytes(d.total_bytes)}${where}` : `No files match${where}.`;
  $('files-listing').replaceChildren(...(d.files.length ? entryList(d.files, {
    thirdHead: 'Tape',
    sub: (f) => f.path,
    third: (f) => el('button', { class: 'link quiet', type: 'button', text: f.barcode || f.tape_serial,
      title: f.label || null, onclick: () => openTape(f.tape_serial, parentOf(f.path)) }),
    queue: (f) => {
      const t = tapes.find((x) => x.tape_serial === f.tape_serial);
      return restorable(t) ? singleQueue(fileItem(t, f.id, f.path, f.size_bytes)) : null;
    },
  }) : []));
}

/* Catalog changed: refresh now if visible, otherwise on the next visit. */
function refreshFiles() {
  if (currentView === 'files') loadFiles(files.offset);
  else files.stale = true;
}

function renderFileMenus() {
  const fill = (sel, first, opts) => {
    const keep = sel.value;
    sel.replaceChildren(...first, ...opts.map(([v, label]) => el('option', { value: v, text: label })));
    sel.value = [...sel.options].some((o) => o.value === keep) ? keep : '';
  };
  fill($('f-tape'), [el('option', { value: '', text: 'All tapes' })],
    tapes.filter((t) => !t.mirror_of)      // a mirror's files are listed under its primary
      .map((t) => [t.tape_serial, [t.barcode || t.tape_serial, t.label].filter(Boolean).join('  ')]));
  updateExportLink();
}

$('f-tape').addEventListener('change', filtersChanged);
$('f-sort').addEventListener('change', () => { files.sort[files.mode] = $('f-sort').value; filtersChanged(); });
$('f-ext').addEventListener('input', () => {
  if (cleanExt() && files.mode === 'folders') setMode('list');     // visible: the switch moves to List now
  clearTimeout(extTimer);
  extTimer = setTimeout(filtersChanged, 250);
});
$('files-filters').addEventListener('submit', (e) => { e.preventDefault(); clearTimeout(extTimer); filtersChanged(); });
for (const mode of ['folders', 'list']) {
  $(`mode-${mode}`).addEventListener('click', () => {
    if (files.mode === mode) return;
    clearTimeout(extTimer);
    setMode(mode);
    filtersChanged();
  });
}
setMode('folders');

/* ---------- restore queue ---------- */
/* Items: { serial, barcode, type: 'tape'|'dir'|'file', path, file_id, size_bytes, file_count }.
   Kept in localStorage so a reload, or a tape swap that takes a while, never loses the queue. */
/* One queue per catalog (QUEUE_KEY_PREFIX.<catalog id>): items carry file ids, and the same id is a different
   file in another catalog. A queue saved under the bare prefix moves, once, to the first catalog that opens. */
const QUEUE_KEY_PREFIX = 'lto.restore-queue';
const DEST_KEY = 'lto.restore-dest';
const DEFAULT_DEST = '~/Desktop/LTO Restores';
let queueKey = null;        // null while no catalog is open: nothing is saved
let queue = [];

function loadQueue(catalogId) {
  queueKey = catalogId ? `${QUEUE_KEY_PREFIX}.${catalogId}` : QUEUE_KEY_PREFIX;
  const unscoped = localStorage.getItem(QUEUE_KEY_PREFIX);
  if (catalogId && unscoped && unscoped !== '[]' && localStorage.getItem(queueKey) === null) {
    localStorage.setItem(queueKey, unscoped);
    localStorage.removeItem(QUEUE_KEY_PREFIX);
  }
  try { const q = JSON.parse(localStorage.getItem(queueKey) || '[]'); queue = Array.isArray(q) ? q : []; }
  catch (err) { queue = []; }
  queue = mergeItems([], queue);      // drop saved items a queued folder or tape already covers
}
const itemKey = (q) => `${q.serial}|${q.type}|${q.type === 'file' ? (q.file_id != null ? q.file_id : `p:${q.path}`)
  : (q.type === 'tape' ? '' : q.path)}`;
/* An index over the queue, rebuilt whenever `queue` is a different array. Every change reassigns
   `queue` (mergeItems and filter return new arrays; nothing mutates it in place), so array identity
   is the whole invalidation rule. keys: every itemKey; tapes: serial -> queued whole tape;
   dirs: serial -> (path -> queued folder). */
let qIdxFor = null, qIdx = null;
function qIndex() {
  if (queue !== qIdxFor) {
    const keys = new Set(), tapes = new Map(), dirs = new Map();
    for (const q of queue) {
      keys.add(itemKey(q));
      if (q.type === 'tape') { if (!tapes.has(q.serial)) tapes.set(q.serial, q); }
      else if (q.type === 'dir') {
        if (!dirs.has(q.serial)) dirs.set(q.serial, new Map());
        if (!dirs.get(q.serial).has(q.path)) dirs.get(q.serial).set(q.path, q);
      }
    }
    qIdx = { keys, tapes, dirs };
    qIdxFor = queue;
  }
  return qIdx;
}
const queueHas = (item) => qIndex().keys.has(itemKey(item));
const restorable = (t) => !!t && (t.format === 'ltfs' || (t.format === 'bru' && !t.needs_deep_scan));
const tapeItem = (t) => ({ serial: t.tape_serial, barcode: tapeName(t), type: 'tape', size_bytes: t.file_bytes, file_count: t.file_count });

/* Containment. A queued whole tape, or a queued folder, already includes everything under it
   on that tape. coveringItem: the queued item that includes this one (never the item itself). */
const isUnder = (path, dir) => path !== dir && (dir === '/' || path.startsWith(dir + '/'));
function coveringItem(item, list = queue) {
  if (item.type === 'tape') return null;
  if (list === queue) {                 // O(depth): the tape, then each ancestor folder, by lookup
    const { tapes, dirs } = qIndex();
    const tape = tapes.get(item.serial);
    if (tape) return tape;
    const byPath = dirs.get(item.serial);
    if (!byPath || typeof item.path !== 'string') return null;
    for (let p = item.path; ;) {
      const cut = p.lastIndexOf('/');
      p = cut <= 0 ? '/' : p.slice(0, cut);
      if (p !== item.path && byPath.has(p)) return byPath.get(p);
      if (p === '/') return null;
    }
  }
  return list.find((q) => q.serial === item.serial &&
    (q.type === 'tape' || (q.type === 'dir' && isUnder(item.path, q.path)))) || null;
}
/* q is narrower than item: on the same tape and inside it. */
const within = (q, item) => q.serial === item.serial && itemKey(q) !== itemKey(item) &&
  (item.type === 'tape' ? true : item.type === 'dir' && q.type !== 'tape' && isUnder(q.path, item.path));

/* Add items, skipping any already included; a tape or folder replaces the narrower items it
   includes, so the queue (and the Restore (N) count) never holds anything twice. */
function mergeItems(list, items) {
  for (const it of items) {
    if (!it || list.some((q) => itemKey(q) === itemKey(it)) || coveringItem(it, list)) continue;
    list = list.filter((q) => !within(q, it));
    list.push(it);
  }
  return list;
}
function queueChanged() {
  if (queueKey) localStorage.setItem(queueKey, JSON.stringify(queue));
  refreshQueueLinks();
  renderRestore();
}

function addToQueue(items) {
  queue = mergeItems(queue, items);
  queueChanged();
  fillFolderSizes();
}

function removeFromQueue(pred) {
  queue = queue.filter((q) => !pred(q));
  queueChanged();
}

/* 'queued' (in the queue itself), 'covered' (inside a queued folder or tape) or 'none'. */
const itemState = (item) => (queueHas(item) ? 'queued' : coveringItem(item) ? 'covered' : 'none');

/* A search match as a queue item. Folders get their size filled in afterwards. */
function matchItem(g, f) {
  return f.is_dir
    ? { serial: g.tape_serial, barcode: g.barcode || g.tape_serial, type: 'dir', path: f.path, size_bytes: null, file_count: null }
    : { serial: g.tape_serial, barcode: g.barcode || g.tape_serial, type: 'file', path: f.path, file_id: f.id, size_bytes: f.size_bytes };
}
const fileItem = (t, fid, path, size) => ({ serial: t.tape_serial, barcode: tapeName(t), type: 'file', path, file_id: fid, size_bytes: size });
const dirItem = (t, path, size, count) => ({ serial: t.tape_serial, barcode: tapeName(t), type: 'dir', path, size_bytes: size, file_count: count });
/* The row's own item: a file or folder on one tape. */
const entryItem = (t, e) => (e.is_dir ? dirItem(t, e.path, e.size_bytes, e.file_count) : fileItem(t, e.id, e.path, e.size_bytes));

function fileQueueLink(fid, t, path, size) {
  const item = fileItem(t, fid, path, size);
  return queueLink({
    label: 'Add to restore queue',
    isQueued: () => queueHas(item),
    isCovered: () => !!coveringItem(item),
    add: () => addToQueue([item]),
    remove: () => removeFromQueue((q) => itemKey(q) === itemKey(item)),
  });
}

/* One path merged across tapes (All files, Folders): restore one copy per distinct content.
   cands: [{ item, content }] in shelf order; equal `content` means the tapes hold the same thing
   (an A/B mirror), so one copy is enough. Unrelated folders that only share a path (/Volumes on
   different tapes) differ in content and each gets queued. Within a group the copy already in
   the queue wins, then the tape in the drive, then shelf order. */
function contentGroups(cands) {
  const groups = new Map();
  for (const c of cands) {
    if (!groups.has(c.content)) groups.set(c.content, []);
    groups.get(c.content).push(c.item);
  }
  return [...groups.values()];
}
function mergedQueue(cands) {
  const groups = contentGroups(cands);
  const all = cands.map((c) => c.item);
  return {
    state() {
      let exact = false;
      for (const g of groups) {
        if (g.some(queueHas)) exact = true;
        else if (!g.some((i) => coveringItem(i))) return 'none';
      }
      return exact ? 'queued' : 'covered';
    },
    add() {
      const loaded = loadedPrimary();
      addToQueue(groups.filter((g) => !g.some((i) => queueHas(i) || coveringItem(i)))
        .map((g) => g.find((i) => i.serial === loaded) || g[0]));
    },
    remove: () => removeFromQueue((q) => all.some((i) => itemKey(i) === itemKey(q))),
  };
}
const shelfIndex = (serial) => { const i = tapes.findIndex((t) => t.tape_serial === serial); return i < 0 ? Infinity : i; };

/* Merged folder: each tape's own file count and bytes say whether two tapes hold the same folder. */
function mergedDirQueue(e) {
  return mergedQueue((e.tapes || [])
    .map((x) => ({ x, t: tapes.find((t) => t.tape_serial === x.tape_serial) }))
    .filter(({ t }) => restorable(t))
    .map(({ x, t }) => ({ item: dirItem(t, e.path, x.total_bytes ?? null, x.file_count ?? null),
      // no per-tape stats: treat each tape as distinct rather than risk skipping one
      content: x.file_count == null ? `tape:${x.tape_serial}` : `${x.file_count}|${x.total_bytes}` })));
}
/* Merged file: copies with the same size and modification time are the same file. */
function mergedFileQueue(e) {
  return mergedQueue((e.copies || []).slice().sort((a, b) => shelfIndex(a.tape_serial) - shelfIndex(b.tape_serial))
    .map((c) => ({ c, t: tapes.find((t) => t.tape_serial === c.tape_serial) }))
    .filter(({ t }) => restorable(t))
    .map(({ c, t }) => ({ item: fileItem(t, c.file_id, e.path, c.size_bytes), content: `${c.size_bytes}|${c.mtime}` })));
}
const singleQueue = (item) => ({
  state: () => itemState(item),
  add: () => addToQueue([item]),
  remove: () => removeFromQueue((q) => itemKey(q) === itemKey(item)),
});

/* The rightmost Queue / Queued button on a list row. q: { state(), add(), remove() } or null
   (nothing restorable here: an empty cell keeps the column). Redrawn in place on every queue change. */
function queueButton(q, name) {
  if (!q) return el('span', { class: 'qcell', 'aria-hidden': 'true' });
  const b = el('button', { class: 'qbtn', type: 'button' });
  b._q = q; b._name = name; b._born = Date.now();
  b.addEventListener('click', (ev) => {
    ev.stopPropagation();
    const st = q.state();
    if (st === 'queued') q.remove();
    else if (st === 'none') q.add();
  });
  queueLinks.add(b);
  drawQueueButton(b);
  return b;
}

function drawQueueButton(b) {
  const st = b._q.state();
  b.textContent = st === 'none' ? '+ Queue' : 'Queued';
  b.setAttribute('aria-pressed', String(st === 'queued'));
  if (st === 'covered') b.setAttribute('aria-disabled', 'true'); else b.removeAttribute('aria-disabled');
  b.title = st === 'queued' ? 'Click to remove' : st === 'covered' ? 'Included in queued folder/tape' : 'Add to the restore queue';
  b.setAttribute('aria-label', st === 'queued' ? `Remove ${b._name} from the restore queue`
    : st === 'covered' ? `${b._name} is included in a queued folder or tape` : `Queue ${b._name} for restore`);
}

async function fillFolderSizes() {
  for (const q of queue.filter((x) => x.type === 'dir' && x.size_bytes == null && !x._filling)) {
    q._filling = true;
    try {
      const d = await apiGet(`/api/tapes/${enc(q.serial)}/browse?dir=${enc(q.path)}&limit=1`);
      q.size_bytes = d.total_bytes; q.file_count = d.file_count;
    } catch (err) { /* stays unknown */ }
    delete q._filling;
  }
  queueChanged();
}

/* "Add to restore queue" ⇄ "In queue · Remove from queue", updated in place wherever it appears.
   The row buttons share the registry; drawn nodes that left the page are dropped. */
const queueLinks = new Set();
function queueLink(opts) {
  const node = el('span', { class: 'queue-link small' });
  node._opts = opts;
  node._born = Date.now();
  queueLinks.add(node);
  drawQueueLink(node);
  return node;
}

function drawQueueLink(node) {
  const o = node._opts;
  if (o.isQueued()) {
    node.replaceChildren(el('span', { class: 'secondary', text: 'In queue' }), ' · ',
      el('button', { class: 'link quiet', type: 'button', text: 'Remove from queue', onclick: o.remove }));
  } else if (o.isCovered && o.isCovered()) {
    node.replaceChildren(el('span', { class: 'faint', text: 'Included in queued folder/tape' }));
  } else {
    node.replaceChildren(el('button', { class: 'link quiet', type: 'button', text: o.label,
      onclick: async (ev) => { ev.currentTarget.disabled = true; await o.add(); drawQueueLink(node); } }));
  }
}

function refreshQueueLinks() {
  for (const node of queueLinks) {
    if (!node.isConnected && Date.now() - node._born > 5000) { queueLinks.delete(node); continue; }
    if (node._q) drawQueueButton(node); else drawQueueLink(node);
  }
}

/* ---------- drive box tabs: Scan · Restore ---------- */
const DRIVE_TABS = ['scan', 'restore'];
let driveTab = DRIVE_TABS.includes(localStorage.getItem('lto.drive-tab')) ? localStorage.getItem('lto.drive-tab') : 'scan';

function showDriveTab(name) {
  driveTab = name;
  localStorage.setItem('lto.drive-tab', name);
  $('scanner').dataset.tab = name;
  renderPanes();
  for (const t of DRIVE_TABS) {
    $(`tab-${t}`).setAttribute('aria-selected', String(name === t));
    $(`tab-${t}`).tabIndex = name === t ? 0 : -1;
  }
  if (snap) renderScanner(snap);
}
for (const t of DRIVE_TABS) $(`tab-${t}`).addEventListener('click', () => showDriveTab(t));
$('tab-scan').parentElement.addEventListener('keydown', (e) => {
  const i = DRIVE_TABS.indexOf(driveTab);
  const n = DRIVE_TABS.length;
  const to = { ArrowLeft: DRIVE_TABS[(i + n - 1) % n], ArrowRight: DRIVE_TABS[(i + 1) % n], Home: 'scan', End: 'restore' }[e.key];
  if (!to) return;
  e.preventDefault();
  showDriveTab(to);
  $(`tab-${to}`).focus();
});

/* ---------- restore tab ---------- */
let lastRestoreSeen;        // finished_at of the last restore summary we have acted on
let restoreWatched = false; // this page saw a restore running (or started one): act on its summary

const nameOf = (serial) => {
  const t = tapes.find((x) => x.tape_serial === serial);
  const q = queue.find((x) => x.serial === serial);
  return t ? tapeName(t) : (q && q.barcode) || serial;
};
const loadedSerial = () => (snap && snap.drive.state === 'ready' && snap.drive.tape ? snap.drive.tape.tape_serial : null);
/* The primary whose files the loaded cartridge holds: itself, or the tape it mirrors. */
function loadedPrimary() {
  const s = loadedSerial();
  const t = s && tapes.find((x) => x.tape_serial === s);
  return t && t.mirror_of ? t.mirror_of : s;
}
const mirrorNames = (serial) => {
  const t = tapes.find((x) => x.tape_serial === serial);
  return t ? mirrorsOf(t).map(tapeName) : [];
};

/* After every successful shelf load: items queued under a tape that is now a mirror move to its
   primary (by path), and items for tapes no longer in the catalog are dropped. */
function reconcileQueue() {
  const known = new Map(tapes.map((t) => [t.tape_serial, t]));
  let changed = false;
  const next = [];
  for (const q of queue) {
    const t = known.get(q.serial);
    if (!t) { changed = true; continue; }
    if (t.mirror_of && known.has(t.mirror_of)) {
      changed = true;
      next.push(Object.assign({}, q, { serial: t.mirror_of, barcode: tapeName(known.get(t.mirror_of)), file_id: undefined }));
    } else next.push(q);
  }
  if (changed) { queue = mergeItems([], next); queueChanged(); }
}

/* Tapes in queue order, the one in the drive (or the tape it mirrors) first. */
function neededTapes() {
  const order = [...new Set(queue.map((q) => q.serial))];
  const loaded = loadedPrimary();
  return order.includes(loaded) ? [loaded, ...order.filter((s) => s !== loaded)] : order;
}

function queueBytes(serial) {
  const qs = queue.filter((q) => q.serial === serial);
  return { bytes: qs.reduce((a, q) => a + (q.size_bytes || 0), 0), known: qs.every((q) => q.size_bytes != null) };
}

function queueGroup(serial, i, loaded) {
  const ms = mirrorNames(serial);
  const here = loaded === serial;
  const items = queue.filter((q) => q.serial === serial);
  return el('section', { class: 'qgroup' },
    el('p', { class: 'qgroup-head small' },
      el('span', { class: 'strong', text: `${i + 1}. ${nameOf(serial)}` }),
      ms.length ? el('span', { class: 'secondary', text: `or mirror ${ms.join(' or ')}` }) : null,
      here ? el('span', {}, el('span', { class: 'dot good' }), ' in drive')
        : i === 0 || (i === 1 && neededTapes()[0] === loaded) ? el('span', { class: 'secondary', text: 'insert next' }) : null),
    el('ul', {}, items.map((q) => el('li', { class: 'queue-item small' },
      el('span', { class: 'path', text: q.type === 'tape' ? 'Whole tape' : q.path }),
      el('span', { class: 'secondary col-size', text: [q.size_bytes != null ? bytes(q.size_bytes) : (q.type === 'dir' ? 'Folder' : ''),
        q.type !== 'file' && q.file_count != null ? plural(q.file_count, 'file') : null].filter(Boolean).join(', ') }),
      el('button', { class: 'button button-sm', type: 'button', text: 'Remove',
        'aria-label': `Remove ${q.type === 'tape' ? 'whole tape ' + nameOf(q.serial) : q.path} from the restore queue`,
        onclick: () => removeFromQueue((x) => itemKey(x) === itemKey(q)) })))));
}

function renderRestore() {
  const n = queue.length;
  renderTabCounts();
  const loaded = loadedPrimary();
  const need = neededTapes();

  $('restore-need').replaceChildren(n
    ? el('span', {}, el('span', { class: 'strong', text: plural(n, 'item') }), ` from ${plural(need.length, 'tape')}`)
    : el('span', { class: 'secondary', text: 'Nothing queued. Queue a tape, folder or file from the shelf, All files or search.' }));
  $('restore-clear').hidden = !n;
  $('restore-list').replaceChildren(...need.map((s, i) => queueGroup(s, i, loaded)));

  if (!snap) return;
  const restoring = snap.activity === 'restoring' || !!snap.restore;
  const busy = snap.activity !== 'idle';
  const btn = $('btn-restore');
  const first = need[0];
  if (!n) {
    btn.textContent = 'Start restore';
    btn.disabled = true;
  } else if (loaded && first === loaded) {
    const { bytes: b, known } = queueBytes(loaded);
    const src = loadedSerial() !== loaded ? ` from ${nameOf(loadedSerial())}` : '';
    btn.textContent = `Start restore · ${nameOf(loaded)}${src}${b || known ? ` (${bytes(b)})` : ''}`;
    btn.disabled = busy;
  } else {
    const ms = mirrorNames(first);
    btn.textContent = `Insert ${nameOf(first)}${ms.length ? ` (or ${ms.join(' or ')})` : ''} to restore`;
    btn.disabled = true;
  }
  $('restore-choose').disabled = restoring;
  renderLastRestore(snap.last_restore);
}

function renderLastRestore(lr) {
  const p = $('last-restore');
  p.replaceChildren();
  if (!lr) return;
  const name = (lr.barcode || lr.label || lr.serial) + (lr.source_serial && lr.source_serial !== lr.serial ? ` from ${lr.source_name}` : '');
  if (lr.error && !lr.files_restored) {
    p.append(el('span', { class: 'dot bad' }), ' ',
      el('span', { text: `Last restore failed at ${lr.finished_at}: ${lr.error}` }));
    return;
  }
  const bits = [plural(lr.files_restored || 0, 'file'), bytes(lr.bytes_restored || 0), `${num(lr.md5_verified || 0)} MD5 verified`];
  if (lr.md5_mismatches) bits.push(`${num(lr.md5_mismatches)} MD5 mismatch${lr.md5_mismatches === 1 ? '' : 'es'}`);
  if (lr.files_failed) bits.push(`${num(lr.files_failed)} failed (see restore-report.txt)`);
  if (lr.spanned_parts) bits.push(`${plural(lr.spanned_parts, 'split file')} (see JOIN.txt)`);
  if (lr.stopped) bits.push('stopped');
  if (lr.error) bits.push(lr.error);
  const dot = lr.md5_mismatches || (lr.error && !lr.stopped) ? 'bad' : lr.ok ? 'good' : 'warn';
  const next = lr.ok && queue.length ? neededTapes().find((s) => s !== loadedPrimary()) || neededTapes()[0] : null;
  p.append(el('span', { class: 'dot ' + dot }), ' ',
    el('span', { text: `Last restore at ${lr.finished_at}: ` }),
    el('span', { class: 'strong', text: name }),
    el('span', { class: 'secondary', text: ` · ${bits.join(', ')} · ${lr.dest_folder || ''}` }),
    ...(next ? [el('span', { text: ` Next: insert ${nameOf(next)}.` })] : []));
}

$('restore-dest').value = localStorage.getItem(DEST_KEY) || DEFAULT_DEST;
$('restore-dest').addEventListener('change', () => {
  const v = $('restore-dest').value.trim();
  if (v) localStorage.setItem(DEST_KEY, v); else { localStorage.removeItem(DEST_KEY); $('restore-dest').value = DEFAULT_DEST; }
});
$('restore-form').addEventListener('submit', (e) => e.preventDefault());
$('restore-choose').addEventListener('click', async () => {
  const b = $('restore-choose');
  b.disabled = true; b.textContent = 'Choosing…';
  try {
    const d = await pick('chooseFolder');
    if (d.ok && d.path) {
      $('restore-dest').value = d.path;
      localStorage.setItem(DEST_KEY, d.path);
    }
  } catch (err) {
    addLog({ t: new Date().toLocaleTimeString('en-GB'), msg: `Folder picker: ${err.message}` });
  } finally {
    b.disabled = false; b.textContent = 'Choose…';
  }
});
$('restore-clear').addEventListener('click', () => removeFromQueue(() => true));
/* Items are queued under the primary; the server accepts the primary or any of its mirrors in the drive. */
$('btn-restore').addEventListener('click', async () => {
  if (!snap) return;
  const serial = loadedPrimary();
  const items = queue.filter((q) => q.serial === serial)
    .map((q) => ({ type: q.type, path: q.path, file_id: q.file_id }));
  if (!items.length) return;
  restoreWatched = await command('/api/drive/restore', {
    serial, items, dest: $('restore-dest').value.trim() || DEFAULT_DEST,
    eject: $('r-auto-eject').checked, chime: $('r-chime').checked,
  });
});

/* ---------- file pickers: native panels inside LTO App.app, AppleScript through the server in a browser ---------- */
const bridge = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.lto;
let bridgeSeq = 0;
const SERVER_PICKERS = {
  chooseFolder: () => apiSend('POST', '/api/choose-folder'),
  chooseOpenDb: () => apiSend('POST', '/api/choose-file'),
  chooseNewCatalog: (o) => apiSend('POST', '/api/choose-save', { purpose: 'new', default_name: o.defaultName }),
  chooseExportDest: (o) => apiSend('POST', '/api/choose-save',
    { purpose: o.folder ? 'export-folder' : 'export-db', default_name: o.defaultName }),
};
async function pick(cmd, opts = {}) {
  if (bridge) return (await bridge.postMessage(Object.assign({ id: ++bridgeSeq, cmd }, opts))) || { ok: false };
  return SERVER_PICKERS[cmd](opts);
}

/* ---------- catalog: which one is open, the masthead menu, welcome, export ---------- */
const READ_ONLY = 'This catalog is read-only';
let catalog = null;          // /api/catalog; { open: true, fixed: true } from a server without it (one fixed catalog)
let restarting = false;      // a switch is under way: the server is about to come back on another catalog
const readOnly = () => !!(catalog && catalog.readonly);

function setCatalog(c) {
  catalog = c;
  const open = !!c.open;
  document.title = open && c.name ? `LTO App — ${c.name}` : 'LTO App';
  $('workspace').hidden = !open;
  $('welcome').hidden = open;
  $('catalog-menu').hidden = !!c.fixed || !open;
  $('sync-warning').hidden = !c.sync_warning;
  $('sync-warning').textContent = c.sync_warning || '';
  if (c.fixed) return;
  /* The app's File > Open Recent reads this cached list, so opening that menu does no I/O. Fire and
     forget: an app without the 'recent' command answers "unknown command", which must never stop the page. */
  if (bridge) {
    try { Promise.resolve(bridge.postMessage({ cmd: 'recent', items: c.recent || [] })).catch(() => {}); }
    catch (err) { /* nothing to do: the menu just stays as it was */ }
  }
  $('catalog-button').textContent = `Catalog: ${c.name || ''}${c.readonly ? ' (read-only)' : ''} ▾`;
  $('catalog-button').title = c.db_path || '';
  $('menu-name').textContent = c.name || '';
  $('menu-path').textContent = (c.db_path || '') + (c.readonly ? ' (read-only)' : '');
  const others = (c.recent || []).filter((r) => !r.current);
  $('menu-recent-label').hidden = !others.length;
  $('menu-recent').replaceChildren(...others.map(recentItem));
  $('welcome-recent-box').hidden = open || !others.length;
  $('welcome-recent').replaceChildren(...(open ? [] : others.map(recentItem)));
  $('welcome-problem').hidden = !c.problem;
  $('welcome-problem').textContent = c.problem || '';
}

function recentItem(r) {
  const where = r.path.replace(/\/[^/]*$/, '');
  return el('li', {}, el('button', {
    class: 'menu-item', type: 'button', role: 'menuitem', disabled: !r.exists,
    title: r.exists ? `Open ${r.path}` : `Not found: ${r.path}`, onclick: () => switchTo(r.path, r.name),
  }, r.name, el('span', { class: 'small secondary', text: r.exists ? where : `${where} (not found)` })));
}

async function loadCatalog() {
  try { return await apiGet('/api/catalog'); }
  catch (err) { return { open: true, fixed: true, catalog_id: null }; }    // no /api/catalog: one fixed catalog
}

/* Every catalog change restarts the server on the new file; the SSE hello then reloads this page. */
function catalogStatus(msg, isError) {
  for (const id of ['menu-status', 'welcome-status']) {
    $(id).textContent = msg || '';
    $(id).hidden = !msg;
    $(id).className = `small ${isError ? 'error-text' : 'secondary'} ${id}`;
  }
}

async function catalogRequest(path, body, doing) {
  catalogStatus(doing);
  try {
    const d = await apiSend('POST', path, body);
    if (d.restarting) {
      restarting = true;
      $('catalog-button').textContent = doing;
      /* No reload timer: opening (or upgrading) a big catalog can take longer than any fixed wait, and a
         reload into a server that isn't listening yet lands on a blank page. EventSource keeps retrying;
         the new server's hello reloads this page. */
    } else catalogStatus('');
  } catch (err) {
    catalogStatus(err.message, true);
  }
}

const switchTo = (path, name) => catalogRequest('/api/catalog/switch', { path }, `Opening ${name || 'catalog'}…`);

async function newCatalog() {
  closeMenu();
  const d = await pick('chooseNewCatalog', { defaultName: 'LTO Catalog' });
  if (d.ok && d.path) await catalogRequest('/api/catalog/new', { path: d.path }, 'Creating the catalog…');
}

async function openCatalog() {
  closeMenu();
  const d = await pick('chooseOpenDb');
  if (d.ok && d.path) await switchTo(d.path, d.path.replace(/^.*\//, ''));
}

function revealCatalog(path) {
  closeMenu();
  apiSend('POST', '/api/catalog/reveal', path ? { path } : {}).catch((err) => catalogStatus(err.message, true));
}

/* The masthead menu: Escape or a click elsewhere closes it; arrow keys move between items. */
const menuItems = () => [...$('catalog-popover').querySelectorAll('[role="menuitem"]:not(:disabled)')];
function openMenu() {
  $('catalog-popover').hidden = false;
  $('catalog-button').setAttribute('aria-expanded', 'true');
  const first = menuItems()[0];
  if (first) first.focus();
}
function closeMenu(refocus) {
  if ($('catalog-popover').hidden) return;
  $('catalog-popover').hidden = true;
  $('catalog-button').setAttribute('aria-expanded', 'false');
  if (!restarting) catalogStatus('');
  if (refocus) $('catalog-button').focus();
}
$('catalog-button').addEventListener('click', () => ($('catalog-popover').hidden ? openMenu() : closeMenu()));
$('catalog-popover').addEventListener('keydown', (e) => {
  if (e.key === 'Escape') { e.preventDefault(); closeMenu(true); return; }
  if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
  e.preventDefault();
  const items = menuItems();
  const i = items.indexOf(document.activeElement);
  items[(i + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length].focus();
});
document.addEventListener('pointerdown', (e) => { if (!$('catalog-menu').contains(e.target)) closeMenu(); });
$('menu-reveal').addEventListener('click', () => revealCatalog());
$('menu-new').addEventListener('click', newCatalog);
$('menu-open').addEventListener('click', openCatalog);
$('menu-export').addEventListener('click', () => { closeMenu(); showExport(); });
$('welcome-new').addEventListener('click', newCatalog);
$('welcome-open').addEventListener('click', openCatalog);

/* Export copy: a browse-only .db, or a folder with the tape indexes so the copy can restore too. */
let exportedPath = null;
const exportKind = () => document.querySelector('input[name="export-kind"]:checked').value;

async function showExport() {
  $('export-sheet').hidden = false;
  $('export-go').focus();
  try {
    const c = await apiGet('/api/catalog?sizes=1');
    $('export-db-note').textContent = `One file${c.db_bytes ? `, about ${bytes(c.db_bytes)}` : ''}. ` +
      'Search and browse every tape; restoring needs the tape indexes.';
    $('export-folder-note').textContent = `The database and its tape indexes${c.db_bytes != null ? `, about ${
      bytes(c.db_bytes + (c.index_bytes || 0))}` : ''}. Needed to restore.`;
  } catch (err) { /* the notes keep their general wording */ }
}
$('export-close').addEventListener('click', () => { $('export-sheet').hidden = true; });
$('export-sheet').addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !$('export-go').disabled) $('export-sheet').hidden = true;
});
$('export-reveal').addEventListener('click', () => revealCatalog(exportedPath));

function exportProgress(d) {
  if ($('export-sheet').hidden || !$('export-go').disabled) return;
  if (d.phase === 'database') $('export-status').textContent = 'Exporting the database…';
  if (d.phase === 'indexes') $('export-status').textContent =
    `Copying tape indexes: ${num(d.files_done)} of ${plural(d.files, 'file')}, ${bytes(d.bytes_done)} of ${bytes(d.bytes)}`;
}

$('export-go').addEventListener('click', async () => {
  const folder = exportKind() === 'folder';
  const d = await pick('chooseExportDest', { folder, defaultName: `${catalog.name || 'Catalog'} copy${folder ? '' : '.db'}` });
  if (!d.ok || !d.path) return;
  const go = $('export-go'), status = $('export-status');
  go.disabled = true;
  $('export-reveal').hidden = true;
  status.className = 'small';
  status.textContent = 'Exporting…';
  try {
    const r = await apiSend('POST', '/api/catalog/export', { path: d.path, include_indexes: folder });
    exportedPath = r.dest;
    status.textContent = `Exported ${r.dest.replace(/^.*\//, '')} (${bytes(r.size_bytes)}).`;
    $('export-reveal').hidden = false;
  } catch (err) {
    status.className = 'small error-text';
    status.textContent = err.message;
  } finally {
    go.disabled = false;
  }
});

/* LTO App.app's menu bar calls this (File and Edit menus). */
window.ltoMenu = (action, arg) => {
  const open = catalog && catalog.open;
  if (action === 'new') newCatalog();
  else if (action === 'open') openCatalog();
  else if (action === 'switch' && arg) switchTo(arg);
  else if (action === 'export' && open && !catalog.fixed) showExport();
  else if (action === 'reveal' && open) revealCatalog();
  else if (action === 'find' && open) { $('q').focus(); $('q').select(); }
};

/* ---------- start ---------- */
(async () => {
  setCatalog(await loadCatalog());
  showView(localStorage.getItem('lto.view') === 'files' ? 'files' : 'shelf');
  showDriveTab(driveTab);
  if (catalog.open) loadQueue(catalog.catalog_id);
  renderRestore();
  connect();
  if (!catalog.open) return;
  loadShelf();
  fillFolderSizes();
})();
