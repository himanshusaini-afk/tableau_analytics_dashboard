/* Tableau Analytics front end.
 *
 * No build step, no framework, no CDN. Heatmaps are a CSS grid of divs and the
 * charts are SVG generated here, which keeps the page working on a machine
 * with no outbound internet access and makes every pixel inspectable.
 *
 * The colour ramps reproduce matplotlib's RdYlGn so the browser output matches
 * the charts the analysis notebooks produce. */
'use strict';

// --------------------------------------------------------------- colourmaps
// ColorBrewer RdYlGn, 11 classes: the anchor points matplotlib interpolates.
const RD_YL_GN = ['#a50026', '#d73027', '#f46d43', '#fdae61', '#fee08b',
                  '#ffffbf', '#d9ef8b', '#a6d96a', '#66bd63', '#1a9850',
                  '#006837'];
const CMAPS = {
  RdYlGn: RD_YL_GN,
  RdYlGn_r: RD_YL_GN.slice().reverse(),
};

function hexToRgb(hex) {
  return [parseInt(hex.slice(1, 3), 16),
          parseInt(hex.slice(3, 5), 16),
          parseInt(hex.slice(5, 7), 16)];
}
const CMAP_RGB = Object.fromEntries(
  Object.entries(CMAPS).map(([k, v]) => [k, v.map(hexToRgb)]));

/** Sample a ramp at t in [0,1], interpolating linearly in sRGB. */
function rampColor(name, t) {
  const stops = CMAP_RGB[name] || CMAP_RGB.RdYlGn_r;
  const clamped = Math.max(0, Math.min(1, t));
  const pos = clamped * (stops.length - 1);
  const i = Math.min(stops.length - 2, Math.floor(pos));
  const f = pos - i;
  const a = stops[i], b = stops[i + 1];
  const mix = a.map((c, k) => Math.round(c + (b[k] - c) * f));
  return `rgb(${mix[0]},${mix[1]},${mix[2]})`;
}

/** Perceived luminance, used to pick readable text over a filled cell. */
function isDark(name, t) {
  const stops = CMAP_RGB[name] || CMAP_RGB.RdYlGn_r;
  const clamped = Math.max(0, Math.min(1, t));
  const pos = clamped * (stops.length - 1);
  const i = Math.min(stops.length - 2, Math.floor(pos));
  const f = pos - i;
  const a = stops[i], b = stops[i + 1];
  const [r, g, bl] = a.map((c, k) => c + (b[k] - c) * f);
  return (0.299 * r + 0.587 * g + 0.114 * bl) < 140;
}

function hexIsDark(hex) {
  const [r, g, b] = hexToRgb(hex);
  return (0.299 * r + 0.587 * g + 0.114 * b) < 150;
}

// -------------------------------------------------------------- formatting
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const num = (v, d = 2) => (v === null || v === undefined || Number.isNaN(v))
  ? '\u2014' : v.toFixed(d);
const pct = (v, d = 2) => (v === null || v === undefined)
  ? '\u2014' : `${v.toFixed(d)}%`;
const signed = (v, d = 2) => (v === null || v === undefined)
  ? '\u2014' : `${v >= 0 ? '+' : ''}${v.toFixed(d)}`;
const money = (v) => (v === null || v === undefined)
  ? '\u2014' : `${v.toFixed(2)}M`;

function fmtMetric(metric, v) {
  if (v === null || v === undefined) return '\u2014';
  switch (metric) {
    case 'ratio': return v.toFixed(3);
    case 'resolved_pct': return `${v.toFixed(1)}%`;
    case 'spread_pp': return `${v.toFixed(2)}pp`;
    default: return `${v.toFixed(2)}%`;
  }
}

function cellText(metric, v) {
  if (v === null || v === undefined) return '';
  switch (metric) {
    case 'ratio': return v.toFixed(2);
    case 'resolved_pct': return v.toFixed(0);
    case 'spread_pp': return v.toFixed(1);
    default: return v.toFixed(1);
  }
}

/** Minimal inline markup: **bold** and `code`, escaped first. */
function inlineFmt(s) {
  return esc(s)
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/`(.+?)`/g, '<code>$1</code>');
}

const el = (id) => document.getElementById(id);

// ------------------------------------------------------------------- motion
// Read live rather than cached: a reader can change the OS setting while the
// page is open, and this page stays open all day.
const REDUCE_MOTION = window.matchMedia('(prefers-reduced-motion: reduce)');
const motionOK = () => !REDUCE_MOTION.matches;

/**
 * Apply a DOM update inside a view transition where one is available.
 *
 * Same-document view transitions are Baseline, but this stays a progressive
 * enhancement: without support, or with reduced motion asked for, the update
 * simply applies in place, which is what the page did before.
 */
function withTransition(update) {
  if (!document.startViewTransition || !motionOK()) return update();
  return document.startViewTransition(update);
}

// ------------------------------------------------------------------- state
const state = {
  data: null,
  overlay: 'resolved_pct',
  sharedScale: true,
  showRings: true,
  showValues: false,
  mob: null,
  measure: null,          // null = whatever the server opens with
  chartLabels: 'gap',     // gap | resolved | both | none
  filters: {},            // field -> value; empty means unrestricted
  filterOptions: null,    // from /api/filters, fetched once
};

// ------------------------------------------------------------------ tooltip
const tooltip = el('tooltip');

function showTooltip(html, ev) {
  tooltip.innerHTML = html;
  tooltip.hidden = false;
  const pad = 14;
  const box = tooltip.getBoundingClientRect();
  let x = ev.clientX + pad;
  let y = ev.clientY + pad;
  if (x + box.width > window.innerWidth - 8) x = ev.clientX - box.width - pad;
  if (y + box.height > window.innerHeight - 8) y = ev.clientY - box.height - pad;
  tooltip.style.left = `${Math.max(8, x)}px`;
  tooltip.style.top = `${Math.max(8, y)}px`;
}
function hideTooltip() { tooltip.hidden = true; }

// --------------------------------------------------------------- data load
/** Measure family and dimension filters, as query parameters. */
function buildQuery() {
  const params = new URLSearchParams();
  if (state.measure) params.set('measure', state.measure);
  for (const [field, value] of Object.entries(state.filters)) {
    if (value) params.set(field, value);
  }
  const q = params.toString();
  return q ? `?${q}` : '';
}

async function load(force) {
  const btn = el('btn-refresh');
  btn.disabled = true;
  btn.textContent = force ? 'Fetching\u2026' : 'Loading\u2026';
  // Only on the very first load. A refresh still has valid numbers on screen.
  if (!state.data) renderSkeleton();
  try {
    const res = await fetch(
      (force ? '/api/refresh' : '/api/dashboard') + buildQuery(),
      { method: force ? 'POST' : 'GET' });
    const body = await res.json();
    if (!res.ok) throw new Error(body.hint ? `${body.error} ${body.hint}`
                                           : body.error || res.statusText);
    state.data = body;
    state.measure = body.meta.measure;
    // Trust the server's echo rather than the local selection: it has dropped
    // anything it would not honour, so the controls show what was applied.
    state.filters = { ...(body.meta.filters || {}) };
    // A different measure family can expose a different set of loan ages, so
    // a remembered MOB may no longer exist.
    if (state.mob === null || !body.mobs.includes(state.mob)) {
      state.mob = body.meta.focus_mob;
    }
    // Cleared before rendering, not after: renderHeader raises the staleness
    // banner when the payload came from cache, and clearing afterwards wiped
    // it every time. The badge said CACHE with nothing explaining why.
    setBanner(null);
    renderAll();
  } catch (e) {
    setBanner(`Could not load data. ${e.message}`, true);
    el('badge-origin').textContent = 'error';
    el('badge-origin').className = 'badge error';
    // A placeholder that keeps sweeping after a failure reads as "still
    // working", so it has to come to rest.
    if (!state.data) {
      el('heatmaps').innerHTML = '<div class="card"><div class="loading">' +
        'No matrix to show. Fix the error above, then press Refresh.' +
        '</div></div>';
      el('charts').innerHTML = '';
      el('explain').innerHTML = '';
    }
  } finally {
    btn.disabled = false;
    btn.textContent = 'Refresh';
  }
}

function setBanner(text, isError) {
  const b = el('banner');
  if (!text) { b.hidden = true; return; }
  b.hidden = false;
  b.textContent = text;
  b.className = isError ? 'banner error' : 'banner';
}

// ------------------------------------------------------------------ render
function renderAll() {
  renderHeader();
  renderControls();
  renderHeatmaps();
  renderTrends();
  renderExplain();
}

function renderHeader() {
  const m = state.data.meta;
  const s = m.scope;
  // The heading is the product name, so the subject of the page has to be
  // stated here or the reader cannot tell what they are looking at.
  el('scope-line').textContent =
    `Cohort bounce, T vs T+1 \u00b7 ${s.partner} \u00b7 ${s.mode} \u00b7 ` +
    `cohorts ${s.cohort_first}\u2013${s.cohort_last} \u00b7 ` +
    `${m.counts.cohorts}\u00d7${m.counts.mobs} matrix \u00b7 ` +
    `rule ${m.rule.version}`;

  const badge = el('badge-origin');
  badge.textContent = m.origin;
  badge.className = `badge ${m.origin === 'live' ? 'live' : 'cache'}`;

  el('badge-asof').textContent = m.origin === 'live'
    ? `source as-of ${m.source_as_of_utc || 'unknown'} UTC`
    : `cached extract written ${m.retrieved_at_utc || '?'}`;

  renderMeasureSelect();
  renderFilterBar();

  if (m.origin === 'cache') {
    setBanner(`Live Tableau fetch unavailable, so these are the numbers from ` +
              `the cached extract ${m.cache_file}. The datasource may have ` +
              `refreshed since. Press Refresh to retry.`);
  }
}

/**
 * Dimension filters, one dropdown per field Tableau will actually honour.
 *
 * Six fields reach this matrix: Zone, Partner, DPD bucket, MOB band, Bureau
 * band and Down payment. Cohort, MOB, Bounce Flag, Select View, NACH Status,
 * State, Region and Lead Source are accepted by the server and then silently
 * dropped, so offering them would be a lie. See bounce/filters.py.
 *
 * Filtering happens on the Tableau server, so each change is a fetch. The
 * previous numbers are cleared rather than left under a new label.
 */
function renderFilterBar() {
  const bar = el('filter-bar');
  const options = state.filterOptions;
  if (!options) { loadFilterOptions(); return; }

  const usable = options.filter((f) => f.values.length);
  if (!usable.length) { bar.innerHTML = ''; return; }
  if (bar.dataset.built === String(usable.length)) {
    for (const spec of usable) {
      const sel = bar.querySelector(`select[data-field="${CSS.escape(spec.id)}"]`);
      if (sel) sel.value = state.filters[spec.id] || '';
    }
    return;
  }

  bar.innerHTML = '';
  bar.dataset.built = String(usable.length);
  for (const spec of usable) {
    const wrap = document.createElement('label');
    wrap.className = 'hm-ctl';
    const caption = document.createElement('span');
    caption.textContent = spec.label;
    const sel = document.createElement('select');
    sel.dataset.field = spec.id;

    const any = document.createElement('option');
    any.value = '';
    any.textContent = 'All';
    sel.append(any);
    // A partial member list has to say so, or the one value we know looks
    // like the whole dimension.
    if (spec.values_complete === false) wrap.classList.add('partial');

    // `entries` carries the probe result per value. Values known to have no
    // cohort history are kept in the list but labelled and disabled, the same
    // way an unpopulated measure family is: hiding them would make the
    // dimension look smaller than it is, and offering them silently means
    // most selections land on "no data".
    const entries = spec.entries
      || spec.values.map((v) => ({ value: v, available: null, rows: null }));
    let withData = 0;
    for (const entry of entries) {
      const opt = document.createElement('option');
      opt.value = entry.value;
      if (entry.available === false) {
        opt.textContent = `${entry.value} (no data)`;
        opt.disabled = true;
      } else {
        opt.textContent = entry.value;
        withData += 1;
      }
      sel.append(opt);
    }
    const partialNote = spec.values_complete === false
      ? ' Known members only: Tableau will not list this dimension over REST, '
        + 'so the list may be incomplete.'
      : '';
    sel.title = (spec.probed
      ? `${spec.help} ${withData} of ${entries.length} have cohort history `
        + `(checked ${(spec.probed_at || '').slice(0, 10)}).`
      : `${spec.help} Not yet checked for which values hold data; run `
        + `"python run.py --probe-filters".`) + partialNote;
    sel.value = state.filters[spec.id] || '';

    sel.addEventListener('change', () => {
      if (sel.value) state.filters[spec.id] = sel.value;
      else delete state.filters[spec.id];
      state.data = null;
      delete el('heatmaps').dataset.painted;
      load(false);
    });
    wrap.append(caption, sel);
    bar.append(wrap);
  }
}

async function loadFilterOptions() {
  if (state.filterOptions) return;
  try {
    const res = await fetch('/api/filters');
    const body = await res.json();
    state.filterOptions = res.ok ? (body.filters || []) : [];
  } catch {
    state.filterOptions = [];
  }
  if (state.data) renderFilterBar();
}

/**
 * Measure family selector, built from what the extract actually contains.
 *
 * The view publishes a worksheet pair per family but only populates some of
 * them. Unpopulated families are listed and disabled rather than hidden, so it
 * is clear they exist and are simply empty, and they light up on their own
 * once Tableau starts filling them.
 */
function renderMeasureSelect() {
  const measures = state.data.meta.measures || [];
  const ctl = el('measure-ctl');
  const sel = el('sel-measure');
  if (measures.length < 2) { ctl.hidden = true; return; }
  ctl.hidden = false;

  sel.innerHTML = '';
  for (const m of measures) {
    const opt = document.createElement('option');
    opt.value = m.id;
    opt.textContent = m.available ? m.label : `${m.label} (no data)`;
    opt.disabled = !m.available;
    sel.append(opt);
  }
  sel.value = state.data.meta.measure;

  const available = measures.filter((m) => m.available).length;
  sel.title = `${available} of ${measures.length} measure families carry `
            + `data in this extract`;

  if (!sel.dataset.wired) {
    sel.dataset.wired = '1';
    sel.addEventListener('change', () => {
      state.measure = sel.value;
      // The numbers on screen belong to the family being left behind, so they
      // are cleared rather than left sitting under a new label. That is a
      // correctness point as much as a visual one.
      state.data = null;
      delete el('heatmaps').dataset.painted;
      load(false);
    });
  }
}

function renderControls() {
  if (!el('matrix-controls').dataset.wired) {
    el('matrix-controls').dataset.wired = '1';
    // The shared scale is the only one of the three that changes what colour a
    // number gets, so it is the only one that rebuilds anything. Wrapped in a
    // view transition, the browser cross-fades the old colours into the new.
    el('chk-shared').addEventListener('change', (e) => {
      state.sharedScale = e.target.checked;
      withTransition(recolourScale);
    });
    // These two change what is drawn over a cell, not the cell's value, and
    // both layers are already in the DOM. A class flip is enough.
    el('chk-rings').addEventListener('change', (e) => {
      state.showRings = e.target.checked; applyGridFlags();
    });
    el('chk-values').addEventListener('change', (e) => {
      state.showValues = e.target.checked; applyGridFlags();
    });
  }
  renderScaleHelp();
  renderMobSelect();
}

/**
 * Loan-age selector, rebuilt on every load.
 *
 * A measure family can expose a different set of loan ages, so the list has to
 * follow the payload. Building it once from whichever family happened to load
 * first leaves a stale list behind after a measure switch.
 */
function renderMobSelect() {
  const sel = el('sel-mob');
  sel.innerHTML = '';
  for (const mob of state.data.mobs) {
    const rows = state.data.series.by_mob[String(mob)] || [];
    const opt = document.createElement('option');
    opt.value = String(mob);
    opt.textContent = `MOB ${mob} \u2014 ${rows.length} paired cohorts`;
    opt.disabled = rows.length < 2;
    sel.append(opt);
  }
  sel.value = String(state.mob);

  if (!sel.dataset.wired) {
    sel.dataset.wired = '1';
    sel.addEventListener('change', () => {
      state.mob = Number(sel.value); renderTrends();
    });
  }
}

// ---------------------------------------------------------------- heatmaps
const OVERLAY_METRICS = ['resolved_pct', 'ratio', 'spread_pp'];

function renderScaleHelp() {
  el('scale-help').textContent = state.sharedScale
    ? 'T and T+1 share one colour domain, so the same colour means the same '
      + 'bounce rate in both panels.'
    : 'T and T+1 are each fitted to their own range, so the same colour means '
      + 'different rates in the two panels. Good for reading one panel\u2019s '
      + 'internal structure, misleading for comparing them.';
}

/**
 * Domain and caption for the T and T+1 panels under the current scale mode.
 *
 * Shared by the full render and by the scale toggle, so the two paths cannot
 * drift into disagreeing about what the colours mean.
 */
function scaledPanels() {
  const d = state.data;
  const shared = d.grids.t.shared_domain;
  return [
    {
      metric: 't',
      domain: state.sharedScale ? shared : d.grids.t.domain,
      note: state.sharedScale
        ? 'Colour domain shared with T+1.'
        : 'Colour domain fitted to T alone, so it is not comparable with T+1.',
    },
    {
      metric: 't_plus',
      domain: state.sharedScale ? shared : d.grids.t_plus.domain,
      note: state.sharedScale
        ? 'Colour domain shared with T.'
        : 'Colour domain fitted to T+1 alone, so it is not comparable with T.',
    },
  ];
}

function renderHeatmaps() {
  const host = el('heatmaps');
  const firstPaint = !host.dataset.painted;
  host.innerHTML = '';
  renderScaleHelp();

  for (const panel of scaledPanels()) host.append(heatmapCard(panel));
  host.append(buildOverlayCard());

  host.dataset.painted = '1';
  if (firstPaint) revealOnce(host);
}

/**
 * Rebuild only the panels a colour-scale change actually affects.
 *
 * The overlay panel is fitted to its own metric and the shared scale does not
 * touch it, so recolouring all three would churn the largest grid on the page
 * to produce no visible change.
 */
function recolourScale() {
  renderScaleHelp();
  for (const panel of scaledPanels()) {
    const old = document.querySelector(`.card[data-metric="${panel.metric}"]`);
    if (old) old.replaceWith(heatmapCard(panel));
  }
}

/** Reflect the view toggles onto one grid, or onto all of them. */
function applyGridFlags(scope) {
  const grids = scope ? [scope]
                      : Array.from(document.querySelectorAll('.hm-grid'));
  for (const g of grids) {
    g.classList.toggle('show-values', state.showValues);
    g.classList.toggle('show-rings', state.showRings);
  }
}

/**
 * Placeholder matrix for the first load.
 *
 * A live Tableau fetch takes seconds and the page used to spend them showing
 * an empty page, so the matrix arrived at an unpredictable size with no warning
 * that anything was coming. Drawn at the shape the payload is expected to have
 * so the real grid lands in roughly the same box; it is a placeholder, so being
 * a cohort out matters far less than the layout holding still.
 *
 * Deliberately not used for Refresh: a refresh returns the same measure, so
 * replacing readable numbers with a placeholder would lose information the
 * reader already has.
 */
function renderSkeleton(cohorts = 19, mobs = 20) {
  const host = el('heatmaps');
  host.innerHTML = '';
  for (let panel = 0; panel < 3; panel += 1) {
    const card = document.createElement('div');
    card.className = panel === 2 ? 'card wide skeleton-card'
                                 : 'card skeleton-card';
    card.innerHTML = '<div class="hm-head"><div>' +
      '<div class="sk-line"></div><div class="sk-line sk-sub"></div>' +
      '</div></div>';

    const grid = document.createElement('div');
    grid.className = 'hm-grid';
    grid.style.setProperty('--cols', String(mobs));
    grid.style.gridTemplateColumns =
      `var(--label-w) repeat(${mobs}, minmax(0, 1fr))`;
    const stride = mobs + 1;
    for (let i = 0; i < (cohorts + 1) * stride; i += 1) {
      const node = document.createElement('div');
      // The label gutter and header row stay empty, so the placeholder reads
      // as a matrix rather than a rectangle of noise.
      node.className = (i < stride || i % stride === 0) ? 'corner'
                                                        : 'cell skeleton';
      grid.append(node);
    }
    card.append(grid);
    host.append(card);
  }
  el('charts').innerHTML = '<div class="loading">building the trend charts…</div>';
  el('explain').innerHTML = '<div class="loading">assembling the analysis…</div>';
}

/**
 * Run the staggered reveal once, on mount.
 *
 * The class sits on the host, not the cells, so a card rebuilt later inherits
 * nothing and appears without replaying the unfurl. It is dropped when the
 * last cell lands so the browser can release the layers it promoted; the
 * timeout is the backstop for when animationend never fires, which is what
 * happens under reduced motion or an empty matrix.
 */
function revealOnce(host) {
  if (!motionOK()) return;
  const cells = host.querySelectorAll('.cell');
  const last = cells[cells.length - 1];
  if (!last) return;
  host.classList.add('reveal');
  const done = () => host.classList.remove('reveal');
  last.addEventListener('animationend', done, { once: true });
  setTimeout(done, 1600);
}

/** The overlay panel, with its own metric selector in the header. */
function buildOverlayCard() {
  const grid = state.data.grids[state.overlay];
  const card = heatmapCard({
    metric: state.overlay,
    domain: grid.domain,
    note: grid.help,
    control: overlaySelect(),
  });
  card.classList.add('wide');
  card.id = 'overlay-card';
  return card;
}

function overlaySelect() {
  const wrap = document.createElement('label');
  wrap.className = 'hm-ctl';
  const caption = document.createElement('span');
  caption.textContent = 'Metric';
  const sel = document.createElement('select');
  for (const key of OVERLAY_METRICS) {
    const opt = document.createElement('option');
    opt.value = key;
    opt.textContent = state.data.grids[key].label;
    sel.append(opt);
  }
  sel.value = state.overlay;
  // Swap only this card. Rebuilding all three would recolour T and T+1 for no
  // reason, and the metric does not affect them.
  sel.addEventListener('change', () => {
    state.overlay = sel.value;
    const fresh = buildOverlayCard();
    el('overlay-card').replaceWith(fresh);
    const next = fresh.querySelector('select');
    if (next) next.focus();
  });
  wrap.append(caption, sel);
  return wrap;
}

function heatmapCard({ metric, domain, note, control = null }) {
  const d = state.data;
  const grid = d.grids[metric];
  const rings = d.rings[metric] || null;
  const findings = (d.findings[metric] || []);
  const above = findings.filter((f) => f.direction === 'above').length;

  const card = document.createElement('div');
  card.className = 'card';
  // Lets a scale change find and replace just this panel.
  card.dataset.metric = metric;

  const head = document.createElement('div');
  head.className = 'hm-head';
  const titles = document.createElement('div');
  titles.innerHTML =
    `<div class="hm-title">${esc(grid.label)}</div>` +
    `<div class="hm-meta">${findings.length} anomal` +
    `${findings.length === 1 ? 'y' : 'ies'} ringed ` +
    `(${above} above, ${findings.length - above} below) \u00b7 ` +
    `${esc(note)}</div>`;
  head.append(titles);
  if (control) head.append(control);
  card.append(head);

  const body = document.createElement('div');
  body.className = 'hm-body';

  const main = document.createElement('div');
  main.className = 'hm-main';
  main.append(buildGrid(metric, grid, rings, domain));
  main.append(colourBar(grid, domain));
  main.append(axisCaption());
  body.append(main);
  card.append(body);
  return card;
}

function axisCaption() {
  const p = document.createElement('div');
  p.className = 'hm-meta';
  p.style.marginTop = '8px';
  p.style.textAlign = 'center';
  p.textContent = 'MOB (months on book) \u2192';
  return p;
}

function buildGrid(metric, grid, rings, domain) {
  const d = state.data;
  const wrap = document.createElement('div');
  wrap.className = 'hm-grid';
  wrap.style.setProperty('--cols', String(d.mobs.length));
  wrap.style.gridTemplateColumns =
    `var(--label-w) repeat(${d.mobs.length}, minmax(0, 1fr))`;

  const corner = document.createElement('div');
  corner.className = 'corner';
  wrap.append(corner);
  for (const mob of d.mobs) {
    const lab = document.createElement('div');
    lab.className = 'xlab';
    lab.textContent = mob;
    wrap.append(lab);
  }

  const [lo, hi] = domain || [0, 1];
  const span = (hi - lo) || 1;

  d.cohorts.forEach((cohort, r) => {
    const ylab = document.createElement('div');
    ylab.className = 'ylab';
    ylab.textContent = cohort;
    wrap.append(ylab);

    d.mobs.forEach((mob, c) => {
      const cell = document.createElement('div');
      cell.className = 'cell';
      cell.dataset.r = r;
      cell.dataset.c = c;
      cell.dataset.metric = metric;
      // Coordinates as custom properties so CSS can stagger the reveal off the
      // top-left diagonal without an animation-delay computed per cell here.
      cell.style.setProperty('--r', String(r));
      cell.style.setProperty('--c', String(c));

      const stateName = d.states[r][c];
      const value = grid.values[r][c];

      if (stateName === 'blank') {
        cell.classList.add('blank');
      } else if (stateName === 'zero') {
        cell.classList.add('zero');
      } else if (value === null || value === undefined) {
        cell.classList.add('nopair');
      } else {
        const t = (value - lo) / span;
        cell.style.background = rampColor(grid.cmap, t);
        // The readable ink for this fill, resolved once here because only this
        // scope knows where the value sits on the ramp. CSS reads it back when
        // the value layer is switched on.
        cell.style.setProperty('--cell-ink',
                               isDark(grid.cmap, t) ? '#fff' : '#20292f');
        const val = document.createElement('span');
        val.className = 'val';
        val.textContent = cellText(metric, value);
        cell.append(val);
      }

      // The ring and its glyph are built whatever the toggles say. That is
      // what turns "Ring anomalies" and "Show values" into class flips on the
      // grid instead of a rebuild of every cell.
      const ring = rings ? rings[r][c] : null;
      if (ring) {
        cell.classList.add(ring.direction === 'above'
          ? 'ring-above' : 'ring-below');
        const g = document.createElement('span');
        g.className = 'glyph';
        g.textContent = ring.direction === 'above' ? '\u25b2' : '\u25bc';
        cell.append(g);
      }

      // Only a flagged cell can be drilled into: attribution compares the cell
      // with its own vintage norm, and an unflagged cell has no deviation to
      // decompose. Made focusable so the evidence is reachable without a
      // mouse, which it previously was not.
      if (ring && value !== null && value !== undefined) {
        cell.classList.add('drillable');
        cell.tabIndex = 0;
        cell.setAttribute('role', 'button');
        cell.setAttribute(
          'aria-label',
          `${cohort} at MOB ${mob}, ${fmtMetric(metric, value)}, flagged ` +
          `${ring.direction} the vintage norm. Open attribution.`);
      }
      wrap.append(cell);
    });
  });

  wrap.addEventListener('mousemove', (ev) => {
    const cell = ev.target.closest('.cell');
    if (!cell) { clearCrosshair(wrap); hideTooltip(); return; }
    setCrosshair(wrap, cell);
    showTooltip(tooltipHtml(Number(cell.dataset.r), Number(cell.dataset.c),
                            cell.dataset.metric), ev);
  });
  wrap.addEventListener('mouseleave', () => {
    clearCrosshair(wrap);
    hideTooltip();
  });

  // Delegated, like the tooltip: one listener per grid rather than one per
  // cell, so a 19x20 matrix stays 380 nodes and no more.
  wrap.addEventListener('click', (ev) => {
    const cell = ev.target.closest('.cell.drillable');
    if (cell) openCell(d.cohorts[Number(cell.dataset.r)],
                       d.mobs[Number(cell.dataset.c)], cell);
  });
  wrap.addEventListener('keydown', (ev) => {
    const cell = ev.target.closest?.('.cell');
    if (!cell) return;
    if ((ev.key === 'Enter' || ev.key === ' ')
        && cell.classList.contains('drillable')) {
      ev.preventDefault();
      openCell(d.cohorts[Number(cell.dataset.r)],
               d.mobs[Number(cell.dataset.c)], cell);
      return;
    }
    // Arrow keys walk the grid, so a keyboard reader can sweep a row or a
    // column the way the crosshair lets a pointer do.
    const step = { ArrowRight: [0, 1], ArrowLeft: [0, -1],
                   ArrowDown: [1, 0], ArrowUp: [-1, 0] }[ev.key];
    if (!step) return;
    ev.preventDefault();
    const next = wrap.querySelector(
      `.cell[data-r="${Number(cell.dataset.r) + step[0]}"]` +
      `[data-c="${Number(cell.dataset.c) + step[1]}"]`);
    if (!next) return;
    if (next.tabIndex !== 0) next.tabIndex = -1;
    next.focus();
    setCrosshair(wrap, next);
    const box = next.getBoundingClientRect();
    showTooltip(tooltipHtml(Number(next.dataset.r), Number(next.dataset.c),
                            next.dataset.metric),
                { clientX: box.right, clientY: box.bottom });
  });

  applyGridFlags(wrap);
  return wrap;
}

/**
 * Light the hovered cell's row and column and dim the rest.
 *
 * Guarded on the coordinates so a pointer crossing one cell does the class
 * work once rather than on every mousemove event. It touches ~38 cells per
 * change, which is why it is worth not doing 60 times a second.
 */
function setCrosshair(grid, cell) {
  const r = cell.dataset.r;
  const c = cell.dataset.c;
  if (grid.dataset.hr === r && grid.dataset.hc === c) return;
  grid.dataset.hr = r;
  grid.dataset.hc = c;

  for (const lit of grid.querySelectorAll('.lit, .hot')) {
    lit.classList.remove('lit', 'hot');
  }
  grid.classList.add('crosshair');
  for (const node of grid.querySelectorAll(
      `.cell[data-r="${r}"], .cell[data-c="${c}"]`)) {
    node.classList.add('lit');
  }
  // The axis labels are the two values the reader is trying to recover, so
  // they light with the row and column.
  const ylab = grid.querySelectorAll('.ylab')[Number(r)];
  const xlab = grid.querySelectorAll('.xlab')[Number(c)];
  if (ylab) ylab.classList.add('lit');
  if (xlab) xlab.classList.add('lit');
  cell.classList.add('hot');
}

function clearCrosshair(grid) {
  if (!grid.classList.contains('crosshair')) return;
  delete grid.dataset.hr;
  delete grid.dataset.hc;
  grid.classList.remove('crosshair');
  for (const lit of grid.querySelectorAll('.lit, .hot')) {
    lit.classList.remove('lit', 'hot');
  }
}

function tooltipHtml(r, c, metric) {
  const d = state.data;
  const cohort = d.cohorts[r];
  const mob = d.mobs[c];
  const info = d.cells[r][c];
  const stateName = d.states[r][c];

  if (stateName === 'blank' || !info) {
    return `<h4>${esc(cohort)} \u00b7 MOB ${mob}</h4>` +
           `<div class="tt-note">Never reported. Blank is not zero: this ` +
           `cell carries no observation at all.</div>`;
  }

  const rows = [
    ['calendar month', esc(info.calendar)],
    ['T', info.t_display ? esc(info.t_display) : pct(info.t)],
    ['T+1', info.t_plus_display ? esc(info.t_plus_display) : pct(info.t_plus)],
    ['resolved', info.resolved_pct === null ? '\u2014'
                 : `${info.resolved_pct.toFixed(1)}%`],
    ['T+1 / T', info.ratio === null ? '\u2014' : info.ratio.toFixed(3)],
    ['spread', info.spread_pp === null ? '\u2014'
               : `${info.spread_pp.toFixed(2)}pp`],
    ['bounced T', money(info.t_bounced_m)],
    ['bounced T+1', money(info.t_plus_bounced_m)],
    ['POS base', money(info.base_m)],
    ['wt avg ROI', num(info.roi, 2)],
    ['wt avg tenor', num(info.tenor, 1)],
  ];
  let html = `<h4>${esc(cohort)} \u00b7 MOB ${mob} \u00b7 ` +
             `${esc(state.data.grids[metric].short)} ` +
             `${fmtMetric(metric, state.data.grids[metric].values[r][c])}</h4>`;
  html += '<dl>' + rows.map(([k, v]) =>
    `<dt>${k}</dt><dd>${v}</dd>`).join('') + '</dl>';

  if (stateName === 'zero') {
    html += `<div class="tt-note">Observed 0.00%: the billing cycle had just ` +
            `opened when the extract ran. Excluded from the statistics ` +
            `because it is not an improvement.</div>`;
  } else if (state.data.grids[metric].values[r][c] === null) {
    html += `<div class="tt-note">No paired T+1 reading, so this metric ` +
            `cannot be computed for this cell.</div>`;
  }

  const ring = (d.rings[metric] || [])[r]?.[c];
  if (ring) {
    html += `<div class="tt-note tt-flag">Flagged ${esc(ring.direction)} ` +
            `norm by ${esc(ring.detector)}</div>` +
            `<dl><dt>vintage median</dt><dd>${num(ring.median)}</dd>` +
            `<dt>deviation</dt><dd>${signed(ring.deviation_pp)}</dd>` +
            `<dt>modified z</dt><dd>${signed(ring.z, 1)}</dd>` +
            `<dt>history</dt><dd>${ring.history_n} cohorts</dd></dl>`;
  }
  return html;
}

function colourBar(grid, domain) {
  const wrap = document.createElement('div');
  wrap.className = 'cbar';
  wrap.style.setProperty('--cols', String(state.data.mobs.length));
  if (!domain) return wrap;

  const [lo, hi] = domain;
  const stops = [];
  for (let i = 0; i <= 10; i += 1) {
    stops.push(`${rampColor(grid.cmap, i / 10)} ${i * 10}%`);
  }
  const strip = document.createElement('div');
  strip.className = 'cbar-strip';
  strip.style.background = `linear-gradient(to right, ${stops.join(', ')})`;

  const ticks = document.createElement('div');
  ticks.className = 'cbar-ticks';
  for (let i = 0; i <= 4; i += 1) {
    const v = lo + (hi - lo) * (i / 4);
    const t = document.createElement('span');
    t.textContent = fmtMetric(grid.metric, v);
    ticks.append(t);
  }

  const label = document.createElement('div');
  label.className = 'cbar-label';
  label.textContent = grid.label;

  wrap.append(strip, ticks, label);
  return wrap;
}

// ------------------------------------------------------------------ charts
const SVG_NS = 'http://www.w3.org/2000/svg';
function svgEl(name, attrs, text) {
  const node = document.createElementNS(SVG_NS, name);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v !== null && v !== undefined) node.setAttribute(k, String(v));
  }
  if (text !== undefined) node.textContent = text;
  return node;
}

/**
 * Length of a polyline in user units.
 *
 * Computed from the coordinates rather than read off the element with
 * getTotalLength(), because the chart is still detached from the document when
 * it is built and a detached SVG geometry query is not reliable. The viewBox is
 * in user units and stroke-dasharray is too, so this is exact.
 */
function polyLength(pts) {
  let total = 0;
  for (let i = 1; i < pts.length; i += 1) {
    total += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]);
  }
  return total;
}

function niceTicks(lo, hi, count) {
  const raw = (hi - lo) / count;
  const mag = Math.pow(10, Math.floor(Math.log10(raw || 1)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag)
    .find((s) => s >= raw) || mag * 10;
  const start = Math.floor(lo / step) * step;
  const out = [];
  for (let v = start; v <= hi + step * 0.001; v += step) {
    if (v >= lo - step * 0.001) out.push(Number(v.toFixed(10)));
  }
  return out;
}

/**
 * Line chart with optional shaded band between two series.
 * series: [{name, color, values:[y|null], dashed, width, markers, labels}]
 * band:   {from: idx, to: idx, color, opacity, name}
 */
function lineChart(opts) {
  const {
    categories, series, band = null, yLabel = '', xLabel = '',
    height = 300, rotateX = true, refLines = [], pairLabels = [],
    yUnit = '', yZero = false, animate = false,
  } = opts;
  const drawOn = animate && motionOK();
  // With many categories every label would collide, so thin them out rather
  // than overlap them.
  const labelStride = categories.length > 24 ? 2 : 1;

  const width = 1000;
  const margin = { top: 14, right: 18, bottom: rotateX ? 62 : 34, left: 54 };
  const plotW = width - margin.left - margin.right;
  const plotH = height - margin.top - margin.bottom;

  const all = series.flatMap((s) => s.values).filter((v) => v !== null
    && v !== undefined && Number.isFinite(v));
  if (!all.length) {
    const holder = document.createElement('div');
    holder.className = 'hm-meta';
    holder.textContent = 'No data to plot for this selection.';
    return holder;
  }
  let lo = Math.min(...all), hi = Math.max(...all);
  if (yZero) lo = Math.min(0, lo);
  const pad = (hi - lo) * 0.12 || Math.abs(hi) * 0.1 || 1;
  lo -= pad; hi += pad;

  const step = plotW / Math.max(1, categories.length);
  const x = (i) => margin.left + step * (i + 0.5);
  const y = (v) => margin.top + plotH - ((v - lo) / (hi - lo)) * plotH;

  const svg = svgEl('svg', {
    class: drawOn ? 'chart animate' : 'chart',
    viewBox: `0 0 ${width} ${height}`,
    preserveAspectRatio: 'xMidYMid meet', role: 'img',
  });

  // grid and y axis
  for (const tick of niceTicks(lo, hi, 5)) {
    svg.append(svgEl('line', {
      class: 'grid-line', x1: margin.left, x2: width - margin.right,
      y1: y(tick), y2: y(tick),
    }));
    svg.append(svgEl('text', {
      x: margin.left - 7, y: y(tick) + 3.5, 'text-anchor': 'end',
    }, `${Number(tick.toFixed(2))}${yUnit}`));
  }
  svg.append(svgEl('line', {
    class: 'ax-line', x1: margin.left, x2: width - margin.right,
    y1: margin.top + plotH, y2: margin.top + plotH,
  }));

  // x labels
  const everyNth = categories.length > 26 ? 2 : 1;
  categories.forEach((cat, i) => {
    if (i % everyNth) return;
    const node = rotateX
      ? svgEl('text', {
          x: 0, y: 0, 'text-anchor': 'end',
          transform: `translate(${x(i)},${margin.top + plotH + 12}) rotate(-55)`,
        }, cat)
      : svgEl('text', {
          x: x(i), y: margin.top + plotH + 14, 'text-anchor': 'middle',
        }, cat);
    svg.append(node);
  });

  // band between two series, drawn per contiguous run where both exist
  if (band) {
    const a = series[band.from].values;
    const b = series[band.to].values;
    let run = [];
    const flush = () => {
      if (run.length > 1) {
        const top = run.map((i) => `${x(i)},${y(a[i])}`);
        const bottom = run.slice().reverse().map((i) => `${x(i)},${y(b[i])}`);
        svg.append(svgEl('polygon', {
          class: 'band',
          points: top.concat(bottom).join(' '),
          fill: band.color, opacity: band.opacity ?? 0.3,
        }));
      }
      run = [];
    };
    for (let i = 0; i < categories.length; i += 1) {
      const ok = Number.isFinite(a[i]) && Number.isFinite(b[i]);
      if (ok) run.push(i); else flush();
    }
    flush();
  }

  for (const ref of refLines) {
    svg.append(svgEl('line', {
      class: 'ref-line', x1: margin.left, x2: width - margin.right,
      y1: y(ref.value), y2: y(ref.value), stroke: ref.color || null,
    }));
    if (ref.label) {
      svg.append(svgEl('text', {
        x: width - margin.right - 3, y: y(ref.value) - 4,
        'text-anchor': 'end',
      }, ref.label));
    }
  }

  // lines
  series.forEach((s, si) => {
    let run = [];
    const flush = () => {
      if (run.length > 1) {
        const pts = run.map((i) => [x(i), y(s.values[i])]);
        const line = svgEl('polyline', {
          points: pts.map(([px, py]) => `${px},${py}`).join(' '),
          fill: 'none', stroke: s.color, 'stroke-width': s.width ?? 2,
          'stroke-linejoin': 'round', 'stroke-linecap': 'round',
          'stroke-dasharray': s.dashed ? '5 4' : null,
          opacity: s.opacity ?? 1,
        });
        // A dashed series already owns stroke-dasharray, so it cannot also use
        // it to mask itself; those lines just fade in with the rest.
        if (drawOn && !s.dashed) {
          line.classList.add('draw');
          line.style.setProperty('--len', polyLength(pts).toFixed(1));
          // Series are drawn in order. On the ageing chart that puts the
          // flagged cohorts last, so they land on top of a settled grey pack,
          // which is the same thing their colour is saying.
          line.style.animationDelay = `${Math.min(si * 55, 420)}ms`;
        }
        svg.append(line);
      } else if (run.length === 1 && s.markers !== false) {
        svg.append(svgEl('circle', {
          cx: x(run[0]), cy: y(s.values[run[0]]), r: 2.6, fill: s.color,
          opacity: s.opacity ?? 1,
        }));
      }
      run = [];
    };
    for (let i = 0; i < categories.length; i += 1) {
      if (Number.isFinite(s.values[i])) run.push(i); else flush();
    }
    flush();

    if (s.markers !== false) {
      categories.forEach((cat, i) => {
        if (!Number.isFinite(s.values[i])) return;
        const dot = svgEl('circle', {
          cx: x(i), cy: y(s.values[i]), r: 2.8, fill: s.color,
          opacity: s.opacity ?? 1,
        });
        dot.append(svgEl('title', {},
          `${s.name} \u00b7 ${cat}: ${s.values[i].toFixed(2)}${yUnit}`));
        svg.append(dot);
      });
    }
    if (s.pointLabels) {
      categories.forEach((cat, i) => {
        if (i % labelStride || !Number.isFinite(s.values[i])) return;
        svg.append(svgEl('text', {
          x: x(i), y: y(s.values[i]) + (s.labelDy ?? -8),
          'text-anchor': 'middle', class: 'pt-value', fill: s.color,
        }, s.values[i].toFixed(1)));
      });
    }
    if (s.endLabel) {
      for (let i = categories.length - 1; i >= 0; i -= 1) {
        if (Number.isFinite(s.values[i])) {
          svg.append(svgEl('text', {
            x: x(i) + 5, y: y(s.values[i]) + 3, fill: s.color,
            'font-size': 9.5,
          }, s.endLabel));
          break;
        }
      }
    }
  });

  // One label per category, centred in the band. Drawn after the lines so the
  // halo sits over them.
  pairLabels.forEach((lab) => {
    if (lab.index % labelStride) return;
    svg.append(svgEl('text', {
      x: x(lab.index), y: y(lab.value) + 3.5, 'text-anchor': 'middle',
      class: lab.strong ? 'pair-value strong' : 'pair-value',
    }, lab.text));
  });

  if (yLabel) {
    svg.append(svgEl('text', {
      class: 'ax-title', transform: `translate(13,${margin.top + plotH / 2}) rotate(-90)`,
      'text-anchor': 'middle',
    }, yLabel));
  }
  if (xLabel) {
    svg.append(svgEl('text', {
      class: 'ax-title', x: margin.left + plotW / 2, y: height - 4,
      'text-anchor': 'middle',
    }, xLabel));
  }

  const holder = document.createElement('div');
  holder.className = 'chart-holder';
  holder.append(svg);
  return holder;
}

function chartCard(title, sub, holder, legend, control = null) {
  const card = document.createElement('div');
  card.className = 'card';
  const head = document.createElement('div');
  head.className = 'hm-head';
  const titles = document.createElement('div');
  titles.innerHTML = `<div class="hm-title">${esc(title)}</div>` +
                     `<div class="hm-meta">${inlineFmt(sub)}</div>`;
  head.append(titles);
  if (control) head.append(control);
  card.append(head);
  card.append(holder);
  if (legend && legend.length) {
    const lg = document.createElement('div');
    lg.className = 'chart-legend';
    lg.innerHTML = legend.map((k) => k.fill
      ? `<span class="key"><span class="fill" style="background:${k.color};` +
        `opacity:${k.opacity ?? 0.3}"></span>${esc(k.name)}</span>`
      : `<span class="key"><span class="line" style="border-top-color:${k.color};` +
        `${k.dashed ? 'border-top-style:dashed;' : ''}"></span>` +
        `${esc(k.name)}</span>`).join('');
    card.append(lg);
  }
  return card;
}

const C_T = '#c0392b';
const C_TP = '#2980b9';
const C_GAP = '#95a5a6';
const C_RES = '#148f77';

const LABEL_MODES = [
  ['gap', 'Gap, T \u2212 T+1 (pp)'],
  ['resolved', 'Resolved (% of T)'],
  ['both', 'Both lines separately'],
  ['none', 'No labels'],
];

function labelCaption() {
  switch (state.chartLabels) {
    case 'gap':
      return 'Each cohort is labelled once, in the band, with the gap in '
           + 'percentage points. Bold means the gap is itself unusual for '
           + 'this loan age.';
    case 'resolved':
      return 'Each cohort is labelled once, in the band, with the share of '
           + 'the T bounce that cleared. Bold means the gap is itself '
           + 'unusual for this loan age.';
    case 'both':
      return 'Both readings are labelled on their own line.';
    default:
      return 'Labels are off; hover a point for its value.';
  }
}

function labelSelect() {
  const wrap = document.createElement('label');
  wrap.className = 'hm-ctl';
  const caption = document.createElement('span');
  caption.textContent = 'Labels';
  const sel = document.createElement('select');
  for (const [value, text] of LABEL_MODES) {
    const opt = document.createElement('option');
    opt.value = value;
    opt.textContent = text;
    sel.append(opt);
  }
  sel.value = state.chartLabels;
  sel.addEventListener('change', () => {
    state.chartLabels = sel.value;
    // Same data, different annotation, so the lines must not redraw.
    renderTrends({ animate: false });
    const next = el('charts').querySelector('.hm-ctl select');
    if (next) next.focus();
  });
  wrap.append(caption, sel);
  return wrap;
}

/**
 * @param {{animate?: boolean}} [opts] Draw the lines on. Suppressed when only
 *   the label mode changed: the chart is the same chart, so redrawing it would
 *   be motion that says nothing happened to the data.
 */
function renderTrends(opts = {}) {
  const animate = opts.animate !== false;
  const d = state.data;
  const host = el('charts');
  host.innerHTML = '';
  const mob = state.mob;
  const rows = d.series.by_mob[String(mob)] || [];
  el('sel-mob').value = String(mob);

  el('mob-note').textContent =
    `MOB ${mob} has ${rows.length} cohorts with a paired T and T+1 reading. ` +
    `The number of cohorts shrinks as loan age grows, so a high loan age ` +
    `describes old vintages only.`;

  if (rows.length < 2) {
    host.append(chartCard(
      `T vs T+1 at MOB ${mob}`,
      'Not enough paired cohorts at this loan age to draw a trend.',
      document.createElement('div'), []));
    el('spread-table').innerHTML = '';
    return;
  }

  // ---- chart 1: T vs T+1 with the gap shaded
  const cats = rows.map((r) => r.cohort);
  const unit = state.data.grids.t.unit;

  // One label per cohort, in the middle of the band. Two points are being
  // compared, so the label is the comparison, not the two readings: a number
  // on each line would double the ink and still leave the reader subtracting.
  const pairLabels = [];
  if (state.chartLabels === 'gap' || state.chartLabels === 'resolved') {
    const useGap = state.chartLabels === 'gap';
    rows.forEach((r, i) => {
      const v = useGap ? r.spread_pp : r.resolved_pct;
      if (v === null || v === undefined) return;
      pairLabels.push({
        index: i,
        value: (r.t + r.t_plus) / 2,
        text: useGap ? v.toFixed(1) : `${v.toFixed(0)}%`,
        strong: r.spread_z !== null && Math.abs(r.spread_z) >= 3,
      });
    });
  }
  const pointLabels = state.chartLabels === 'both';

  host.append(chartCard(
    `T vs T+1 at MOB ${mob}, by origination cohort`,
    'The shaded gap is bounce that cleared by the next presentation. A gap ' +
    'that narrows while T rises means the new bounce is **not** clearing, ' +
    'which points away from a presentation timing effect. ' +
    labelCaption(),
    lineChart({
      categories: cats,
      series: [
        // T is the upper line, so its labels go above; T+1's go below.
        { name: 'T', color: C_T, values: rows.map((r) => r.t),
          pointLabels, labelDy: -9 },
        { name: 'T+1', color: C_TP, values: rows.map((r) => r.t_plus),
          pointLabels, labelDy: 16 },
      ],
      band: { from: 0, to: 1, color: C_GAP, opacity: 0.32 },
      yLabel: `bounce % (${state.data.meta.measure})`,
      xLabel: 'origination cohort',
      yUnit: unit, height: 350, pairLabels, animate,
    }),
    [{ name: 'T (first presentation)', color: C_T },
     { name: 'T+1 (next presentation)', color: C_TP },
     { name: 'resolved by T+1', color: C_GAP, fill: true, opacity: 0.32 }],
    labelSelect()));

  // ---- chart 2: resolution rate
  const resolved = rows.map((r) => r.resolved_pct);
  const finite = resolved.filter((v) => Number.isFinite(v)).sort((a, b) => a - b);
  const median = finite.length
    ? finite[Math.floor(finite.length / 2)] : null;

  host.append(chartCard(
    `Resolution rate at MOB ${mob}`,
    'The share of first-presentation bounce that cleared on re-presentation. ' +
    'A falling line means an increasing proportion of bounce is real rather ' +
    'than a timing artefact.',
    lineChart({
      categories: cats,
      series: [{ name: 'resolved %', color: C_RES, values: resolved,
                 pointLabels: state.chartLabels !== 'none', labelDy: -9 }],
      refLines: median === null ? []
        : [{ value: median, label: `median ${median.toFixed(0)}%` }],
      yLabel: 'resolved (% of T bounce)', xLabel: 'origination cohort',
      yUnit: '%', height: 275, yZero: true, animate,
    }),
    [{ name: 'share of T bounce resolved by T+1', color: C_RES },
     { name: 'median across these cohorts', color: '#8795a1', dashed: true }]));

  // ---- chart 3: ageing curves
  const profiles = d.series.profiles.filter((p) =>
    p.t.some((v) => Number.isFinite(v)));
  const flagged = profiles.filter((p) => p.flagged);
  const palette = ['#c0392b', '#d35400', '#8e44ad', '#16a085', '#2c3e50',
                   '#b7950b'];
  const profileSeries = profiles.map((p) => {
    const isFlagged = p.flagged;
    const idx = flagged.indexOf(p);
    return {
      name: p.cohort, values: p.t,
      color: isFlagged ? palette[idx % palette.length] : '#c3cbd2',
      width: isFlagged ? 2.3 : 1.1,
      opacity: isFlagged ? 1 : 0.85,
      markers: false,
      endLabel: isFlagged ? p.cohort : null,
    };
  }).sort((a, b) => (a.color === '#c3cbd2' ? -1 : 1));

  host.append(chartCard(
    'Ageing curves \u2014 T bounce as each cohort gets older',
    'One line per cohort across loan age. Coloured lines are the cohorts the ' +
    'vertical scan flagged. If those lines sit above the pack at **every** ' +
    'age, the loans were different at origination. If every line bends at the ' +
    'same point, something hit the whole book at once.',
    lineChart({
      categories: d.mobs.map(String),
      series: profileSeries,
      yLabel: 'bounce % T (POS)', xLabel: 'MOB (months on book)',
      yUnit: '%', height: 330, rotateX: false, animate,
    }),
    flagged.map((p, i) => ({ name: p.cohort,
                             color: palette[i % palette.length] }))
      .concat([{ name: 'cohorts not flagged', color: '#c3cbd2' }])));

  // ---- chart 4: the gap across every loan age
  const summary = d.series.mob_summary.filter((s) => s.n_paired > 0);
  host.append(chartCard(
    'The T to T+1 gap across every loan age',
    'Median across cohorts at each loan age. This is the whole-matrix view of ' +
    'the gap, rather than one column of it.',
    lineChart({
      categories: summary.map((s) => String(s.mob)),
      series: [
        { name: 'median T', color: C_T, values: summary.map((s) => s.median_t) },
        { name: 'median T+1', color: C_TP,
          values: summary.map((s) => s.median_t_plus) },
      ],
      band: { from: 0, to: 1, color: C_GAP, opacity: 0.3 },
      yLabel: 'bounce % (POS)', xLabel: 'MOB (months on book)',
      yUnit: '%', height: 270, rotateX: false, animate,
    }),
    [{ name: 'median T', color: C_T }, { name: 'median T+1', color: C_TP },
     { name: 'median resolved', color: C_GAP, fill: true, opacity: 0.3 }]));

  renderSpreadTable(rows);
}

function renderSpreadTable(rows) {
  const head = ['cohort', 'T %', 'T+1 %', 'spread pp', 'resolved %',
                'T+1 / T', 'bounced T', 'bounced T+1', 'POS base',
                'spread z'];
  const body = rows.map((r) => {
    const z = r.spread_z;
    return `<tr><td>${esc(r.cohort)}</td>` +
      `<td>${num(r.t)}</td><td>${num(r.t_plus)}</td>` +
      `<td>${num(r.spread_pp)}</td>` +
      `<td>${r.resolved_pct === null ? '\u2014' : r.resolved_pct.toFixed(1)}</td>` +
      `<td>${r.ratio === null ? '\u2014' : r.ratio.toFixed(3)}</td>` +
      `<td>${money(r.t_bounced_m)}</td><td>${money(r.t_plus_bounced_m)}</td>` +
      `<td>${money(r.base_m)}</td>` +
      `<td class="${z !== null && Math.abs(z) >= 3 ? 'num-neg' : 'muted'}">` +
      `${z === null ? '\u2014' : signed(z, 1)}</td></tr>`;
  }).join('');
  el('spread-table').innerHTML =
    `<table><thead><tr>${head.map((h) => `<th>${esc(h)}</th>`).join('')}` +
    `</tr></thead><tbody>${body}</tbody></table>`;
}

/**
 * A stat tile value. Always real text; the count-up is decoration.
 *
 * This used to animate with a CSS counter driven by an `@property` custom
 * property. That put the number inside the keyframes, and with
 * `animation-fill-mode: both` the `from` state wins whenever the animation is
 * sitting at its start, so any condition that stopped the animation
 * progressing left the tile reading 0 for a figure that was really 209. A
 * throttled background tab, printing, and headless capture all do that.
 *
 * The digits are now DOM text, which is correct before, during and after the
 * animation, and can also be selected and copied -- which matters on a page
 * whose whole purpose is figures people paste into decks.
 */
function statValue(v) {
  const text = String(v);
  const parts = /^(\d+)(\D*)$/.exec(text);
  const animate = Boolean(parts) && motionOK() && Number(parts[1]) > 0;
  return `<div class="v"${animate ? ` data-to="${parts[1]}"` : ''}>`
       + `${esc(text)}</div>`;
}

/** Run the count-up on tiles that asked for it, writing real text. */
function animateStats(host) {
  if (!motionOK()) return;
  for (const node of host.querySelectorAll('.v[data-to]')) {
    const target = Number(node.dataset.to);
    const suffix = node.textContent.slice(String(target).length);
    const started = performance.now();
    const ms = 650;
    const step = (now) => {
      const t = Math.min(1, (now - started) / ms);
      // easeOutCubic, so it decelerates into the real value
      const eased = 1 - Math.pow(1 - t, 3);
      node.textContent = `${Math.round(target * eased)}${suffix}`;
      if (t < 1) requestAnimationFrame(step);
      else node.textContent = `${target}${suffix}`;   // land exactly
    };
    requestAnimationFrame(step);
  }
}

// ------------------------------------------------------------- explanation
function renderExplain() {
  const d = state.data;
  const n = d.narrative;
  const m = d.meta;
  const host = el('explain');
  host.innerHTML = '';

  const lead = document.createElement('div');
  lead.className = 'card';
  lead.innerHTML = `<p class="headline">${inlineFmt(n.headline)}</p>`;
  host.append(lead);

  const strip = document.createElement('div');
  strip.className = 'stat-strip';
  const res = n.resolution;
  const stats = [
    ['cells reported', m.counts.cells_reported,
     `of ${m.counts.cells_total} slots`],
    ['statistically assessed', m.counts.assessed,
     `needs \u2265${m.rule.min_history} earlier cohorts`],
    ['flagged on T', m.counts.findings_t,
     `${n.shape.flagged_above} above, ${n.shape.flagged_below} below`],
    ['flagged on T+1', m.counts.findings_t_plus, 'same rule, T+1 matrix'],
    ['resolution rate', res.late_pct === null ? '\u2014' : `${res.late_pct}%`,
     res.early_pct === null ? 'newest cohorts'
       : `was ${res.early_pct}% in the oldest cohorts`],
    ['pattern', n.shape.verdict, n.shape.owner],
  ];
  strip.innerHTML = stats.map(([k, v, note]) =>
    `<div class="stat"><div class="k">${esc(k)}</div>` +
    statValue(v) + `<div class="n">${esc(note)}</div></div>`
  ).join('');
  host.append(strip);
  animateStats(strip);

  // verdict chips + table
  const vcard = document.createElement('div');
  vcard.className = 'card';
  vcard.innerHTML =
    '<h3>Per-cohort verdict</h3>' +
    '<div class="card-sub">Adapted from the research notebook\u2019s ' +
    'verdict ladder. That version weighed 27 detection methods and their ' +
    'leave-one-out stability; this one weighs the evidence it can recompute ' +
    'on every page load: whether both vertical detectors agree, whether the ' +
    'finding repeats across loan ages, and whether the rate moved on the ' +
    'numerator or the base. Less evidence, so treat ACT as "escalate for ' +
    'review", not "proven".</div>';
  const chips = document.createElement('div');
  chips.className = 'verdict-chips';
  chips.innerHTML = n.verdict_summary.map((v) =>
    `<span class="chip"><span class="dot" style="background:${v.colour}">` +
    `</span><span class="n">${v.n}</span>` +
    `<span>${esc(v.verdict)}</span>` +
    `<span class="who">${esc(v.cohorts.join(', '))}</span></span>`).join('');
  vcard.append(chips);

  const vhead = ['cohort', 'verdict', 'why', 'cells &#9650;', 'loan ages',
                 'both detectors', 'worst dev pp', 'driver', 'T %', 'T+1 %',
                 'resolved %'];
  const vbody = d.verdicts.map((r) => {
    const light = !hexIsDark(r.colour);
    return `<tr><td>${esc(r.cohort)}</td>` +
      `<td><span class="pill${light ? ' light' : ''}" ` +
      `style="background:${r.colour}">${esc(r.verdict)}</span></td>` +
      `<td style="text-align:left;white-space:normal;max-width:34ch">` +
      `${esc(r.reason)}</td>` +
      `<td>${r.cells_flagged_above || '\u2014'}</td>` +
      `<td>${r.mobs_flagged.length ? r.mobs_flagged.join(', ') : '\u2014'}</td>` +
      `<td>${r.both_detectors ? 'yes' : '\u2014'}</td>` +
      `<td>${r.worst_deviation_pp === null ? '\u2014'
            : signed(r.worst_deviation_pp)}</td>` +
      `<td>${r.driver ? esc(r.driver) : '\u2014'}</td>` +
      `<td>${num(r.t)}</td><td>${num(r.t_plus)}</td>` +
      `<td>${r.resolved_pct === null ? '\u2014'
            : r.resolved_pct.toFixed(1)}</td></tr>`;
  }).join('');
  const vwrap = document.createElement('div');
  vwrap.className = 'table-wrap';
  vwrap.innerHTML = `<table><thead><tr>${vhead.map((h) =>
    `<th>${h}</th>`).join('')}</tr></thead><tbody>${vbody}</tbody></table>`;
  vcard.append(vwrap);
  host.append(vcard);

  // narrative sections
  for (const sec of n.sections) {
    const card = document.createElement('div');
    card.className = 'card';
    let html = `<h3>${esc(sec.title)}</h3><div class="prose">`;
    html += sec.paras.map((p) => `<p>${inlineFmt(p)}</p>`).join('');
    if (sec.bullets && sec.bullets.length) {
      html += '<ul>' + sec.bullets.map((b) =>
        `<li>${inlineFmt(b)}</li>`).join('') + '</ul>';
    }
    card.innerHTML = html + '</div>';
    host.append(card);
  }

  host.append(findingsCard());
  host.append(coverageCard());
  host.append(provenanceCard());
}

function findingsCard() {
  const d = state.data;
  const card = document.createElement('div');
  card.className = 'card';
  card.innerHTML = '<h3>Every flagged cell on the T matrix</h3>' +
    '<div class="card-sub">Strongest signal first. LEVEL compares the cell ' +
    'with all earlier cohorts at the same loan age; LOCAL compares it with ' +
    `the trailing ${d.meta.rule.local_window}. Agreement between the two is ` +
    'the useful signal.</div>';
  const head = ['cohort', 'MOB', 'calendar', 'value %', 'detector',
                'vintage median', 'deviation pp', 'modified z', 'local z',
                'history n', 'direction'];
  const body = d.findings.t.map((f) =>
    `<tr><td>${esc(f.cohort)}</td><td>${f.mob}</td>` +
    `<td>${esc(calendarOf(f.cohort, f.mob))}</td>` +
    `<td>${num(f.value)}</td><td>${esc(f.detector)}</td>` +
    `<td>${num(f.median)}</td><td>${signed(f.deviation_pp)}</td>` +
    `<td>${signed(f.z, 2)}</td><td>${signed(f.local_z, 2)}</td>` +
    `<td>${f.history_n}</td><td>${esc(f.direction)}</td></tr>`).join('');
  const wrap = document.createElement('div');
  wrap.className = 'table-wrap';
  wrap.innerHTML = `<table><thead><tr>${head.map((h) =>
    `<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>${body}</tbody></table>`;
  card.append(wrap);
  return card;
}

/** Calendar month a (cohort, MOB) cell was observed in. MOB 1 is month one. */
function calendarOf(cohort, mob) {
  const [mm, yy] = cohort.split('-').map(Number);
  const total = yy * 12 + (mm - 1) + (mob - 1);
  const y = Math.floor(total / 12);
  const m = (total % 12) + 1;
  return `${String(m).padStart(2, '0')}-${y}`;
}

function coverageCard() {
  const d = state.data;
  const card = document.createElement('div');
  card.className = 'card';
  card.innerHTML = '<h3>Coverage by loan age</h3>' +
    '<div class="card-sub">What the rule could and could not judge. ' +
    '"Assessed" is the only portion an all-clear can describe.</div>';
  const head = ['MOB', 'cohorts in scope', 'reported', 'usable series',
                'assessed', 'short history', 'observed 0.00%', 'blank'];
  const body = d.coverage.map((c) =>
    `<tr><td>${c.mob}</td><td>${c.planned}</td><td>${c.present}</td>` +
    `<td>${c.series_n}</td><td>${c.assessed}</td>` +
    `<td>${c.skipped_short_history}</td><td>${c.observed_zeros}</td>` +
    `<td>${c.blanks}</td></tr>`).join('');
  const wrap = document.createElement('div');
  wrap.className = 'table-wrap';
  wrap.innerHTML = `<table><thead><tr>${head.map((h) =>
    `<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>${body}</tbody></table>`;
  card.append(wrap);
  return card;
}

function provenanceCard() {
  const m = state.data.meta;
  const s = m.scope;
  const card = document.createElement('div');
  card.className = 'card';
  const rows = [
    ['server', s.server],
    ['site', s.site],
    ['dashboard view', s.view_id],
    ['worksheets', `${s.sheet_t} / ${s.sheet_t_plus}`],
    ['saved view state', `${s.partner} \u00b7 ${s.mode} \u00b7 all other filters All`],
    ['cohort window', `${s.cohort_first} to ${s.cohort_last}`],
    ['data origin', m.origin + (m.cache_file ? ` (${m.cache_file})` : '')],
    ['source as-of (UTC)', m.source_as_of_utc || 'not available from cache'],
    ['retrieved (UTC)', m.retrieved_at_utc || '\u2014'],
    ['payload generated (UTC)', m.generated_at_utc],
    ['build time', m.build_seconds ? `${m.build_seconds}s` : '\u2014'],
    ['rule', `${m.rule.version} \u00b7 z \u2265 ${m.rule.z_threshold} \u00b7 ` +
             `\u2265 ${m.rule.materiality_pp}pp \u00b7 ` +
             `min history ${m.rule.min_history} \u00b7 ` +
             `local window ${m.rule.local_window}`],
  ];
  card.innerHTML = '<h3>Provenance</h3><div class="table-wrap">' +
    '<table><tbody>' + rows.map(([k, v]) =>
      `<tr><td>${esc(k)}</td><td style="text-align:left">` +
      `<code>${esc(v)}</code></td></tr>`).join('') +
    '</tbody></table></div>';
  return card;
}

// ------------------------------------------------------------ drill-down
/**
 * Per-cell attribution: which slice of the book moved this number.
 *
 * Each slice is a server-side filtered Tableau render of several seconds, so
 * the work runs as a background job and this polls it. Zone is 4 renders, DPD
 * Bucket is 8.
 *
 * The reporting order is deliberate: coverage first, then the verdict, then
 * the numbers. A dimension covering 15% of the base cannot name a cause
 * however large its effects look, and putting the ranking first invites
 * reading it as one.
 */
const cellView = {
  cohort: null,
  mob: null,
  dims: null,          // from /api/attribution/dimensions
  selected: [],        // dimension ids to run
  job: null,
  timer: null,
  result: null,
  error: null,
  swatch: null,        // the clicked cell's colour, for the morph
};

function openCell(cohort, mob, fromEl) {
  if (fromEl) {
    const style = getComputedStyle(fromEl);
    cellView.swatch = {
      background: style.backgroundColor,
      ink: fromEl.style.getPropertyValue('--cell-ink') || '#20292f',
      text: fromEl.querySelector('.val')?.textContent || '',
    };
    // Paired with .cell-chip, so the matrix cell expands into the detail
    // header instead of the page being replaced by an unrelated screen.
    fromEl.style.viewTransitionName = 'zoom-cell';
  }
  const clear = () => { if (fromEl) fromEl.style.viewTransitionName = ''; };
  const go = () => showCell(cohort, mob, true);
  if (!document.startViewTransition || !motionOK()) { go(); clear(); return; }
  // The name must be released once the morph is over: two elements may never
  // hold the same view-transition-name, so a second drill-down would fail.
  document.startViewTransition(go).finished.then(clear, clear);
}

function showCell(cohort, mob, pushHash) {
  // Writing the hash fires hashchange, which routes straight back here, so
  // every open ran twice: two identical dimension lookups, and the second
  // pass wiped the job the first had just started.
  if (cellView.cohort === cohort && cellView.mob === mob
      && document.getElementById('panel-cell').classList.contains('active')) {
    return;
  }
  cellView.cohort = cohort;
  cellView.mob = mob;
  cellView.result = null;
  cellView.error = null;
  cellView.job = null;
  if (cellView.timer) { clearTimeout(cellView.timer); cellView.timer = null; }

  for (const t of document.querySelectorAll('.tab')) {
    t.classList.remove('active');
    t.setAttribute('aria-selected', 'false');
  }
  for (const p of document.querySelectorAll('.tab-panel')) {
    p.classList.toggle('active', p.id === 'panel-cell');
  }
  hideTooltip();
  if (pushHash) {
    const target = `cell/${cohort}/${mob}`;
    if (window.location.hash.slice(1) !== target) window.location.hash = target;
  }
  renderCellView();
  // The .catch matters: without it a throw anywhere in the render path
  // rejected this chain silently, startAttribution never ran, and the panel
  // sat on "resolving the cell" forever with nothing in the console.
  if (!cellView.dims) {
    loadDimensions().then(startAttribution).catch((e) => {
      cellView.error = `Attribution could not start: ${e.message}`;
      renderCellView();
    });
  } else {
    startAttribution();
  }
}

async function loadDimensions() {
  try {
    const res = await fetch('/api/attribution/dimensions' + buildQuery());
    // Static files are read from disk per request but the Python process is
    // not, so a server started before the attribution routes existed serves
    // this page and then 404s its API. Say that, rather than rendering an
    // empty picker and letting the reader wonder what they did wrong.
    if (res.status === 404) {
      throw new Error('this server process has no attribution API. Stop it '
        + 'and run `python run.py` again to load the current bounce/server.py.');
    }
    const body = await res.json();
    if (!res.ok) {
      throw new Error(body.hint ? `${body.error} ${body.hint}`
                                : body.error || res.statusText);
    }
    cellView.dims = body.dimensions || [];
    cellView.live = body.live !== false;
  } catch (e) {
    cellView.dims = [];
    cellView.error = `Could not list the dimensions to split this cell by: `
                   + `${e.message}`;
  }
  // Default to the dimensions that can actually carry a conclusion: a
  // complete member list and not already pinned by the header filter bar.
  if (!cellView.selected.length) {
    cellView.selected = cellView.dims
      .filter((d) => d.members_complete && !d.pinned && d.values.length)
      .map((d) => d.id);
  }
  renderCellView();
}

async function startAttribution() {
  if (!cellView.selected.length) { renderCellView(); return; }
  const params = new URLSearchParams();
  params.set('cohort', cellView.cohort);
  params.set('mob', String(cellView.mob));
  params.set('dims', cellView.selected.join(','));
  if (state.measure) params.set('measure', state.measure);
  for (const [f, v] of Object.entries(state.filters)) if (v) params.set(f, v);
  try {
    const res = await fetch(`/api/attribution?${params}`, { method: 'POST' });
    const body = await res.json();
    if (!res.ok) throw new Error(body.hint ? `${body.error} ${body.hint}`
                                           : body.error);
    cellView.job = body;
    if (body.state === 'done') { cellView.result = body.result; }
    renderCellView();
    if (body.state !== 'done' && body.state !== 'error') pollJob();
  } catch (e) {
    cellView.error = e.message;
    renderCellView();
  }
}

function pollJob() {
  cellView.timer = setTimeout(async () => {
    if (!cellView.job) return;
    try {
      const res = await fetch('/api/attribution?job='
        + encodeURIComponent(cellView.job.job));
      const body = await res.json();
      cellView.job = body;
      if (body.state === 'done') cellView.result = body.result;
      if (body.state === 'error') cellView.error = body.error;
      renderCellView();
      if (body.state !== 'done' && body.state !== 'error') pollJob();
    } catch (e) {
      cellView.error = e.message;
      renderCellView();
    }
  }, 1200);
}

function closeCell() {
  if (cellView.timer) { clearTimeout(cellView.timer); cellView.timer = null; }
  selectTab('matrices', true);
}

function renderCellView() {
  const host = el('cell-view');
  host.innerHTML = '';
  host.append(cellHeader());

  if (cellView.error) {
    const card = document.createElement('div');
    card.className = 'card';
    card.innerHTML = `<div class="banner error" style="border:0;border-radius:6px">`
      + `${esc(cellView.error)}</div>`;
    host.append(card);
    return;
  }
  // Listing the dimensions costs a fetch per dimension that has a sibling
  // view, so on a cold open there is a real wait before the job can even
  // start. Saying so beats an empty panel.
  if (!cellView.dims) {
    host.append(waitCard('Finding the dimensions this cell can be split by',
                         'One lookup per dimension, to list its members.'));
    return;
  }
  // An empty list is not the same as "nothing ticked". Rendering an empty
  // picker plus "nothing selected" tells the reader to pick from a list that
  // has nothing in it.
  if (!cellView.dims.length) {
    host.append(waitCard(
      'No dimensions available',
      'The server returned no dimensions this cell can be split by. If the '
      + 'dashboard was started before the attribution API existed, restart it.'));
    return;
  }
  host.append(dimensionPicker());

  if (!cellView.selected.length) {
    host.append(waitCard('Nothing selected',
                         'Pick at least one dimension above to split this '
                         + 'cell by. Each one costs a render per member.'));
    return;
  }

  const job = cellView.job;
  if (!job && !cellView.result) {
    host.append(waitCard('Queuing the attribution', 'Starting the job.'));
    return;
  }
  if (job && job.state !== 'done' && !cellView.result) {
    host.append(progressCard(job));
    return;
  }
  if (!cellView.result) return;

  for (const dim of cellView.result.dimensions) host.append(dimensionCard(dim));
  host.append(cellFooter(cellView.result));
}

function cellHeader() {
  const head = document.createElement('div');
  head.className = 'cell-head';

  const chip = document.createElement('div');
  chip.className = 'cell-chip';
  if (cellView.swatch) {
    chip.style.background = cellView.swatch.background;
    chip.style.setProperty('--cell-ink', cellView.swatch.ink);
  } else {
    chip.style.background = 'var(--rule-soft)';
  }
  const c = cellView.result?.cell;
  chip.textContent = c ? `${c.rate.toFixed(1)}` : (cellView.swatch?.text || '');

  // Three states, not two: claiming to still be resolving after the attempt
  // has already failed is the version of this that wasted someone's time.
  let sub;
  if (c) {
    sub = `observed in ${esc(c.calendar)} \u00b7 bounce ${c.rate}% against a `
        + `vintage norm of ${c.norm}% \u00b7 <strong>${signed(c.deviation_pp)}pp`
        + `</strong> (modified z ${signed(c.z, 1)}, ${c.history_n} earlier `
        + `cohorts) \u00b7 base ${money(c.base_m)}`;
  } else if (cellView.error) {
    sub = 'could not be resolved \u2014 see below';
  } else {
    sub = 'resolving the cell\u2026';
  }

  const ident = document.createElement('div');
  ident.className = 'cell-ident';
  ident.innerHTML =
    `<h2>Cohort ${esc(cellView.cohort)} at loan age ${cellView.mob}</h2>` +
    `<p class="sub">${sub}</p>`;

  const actions = document.createElement('div');
  actions.className = 'cell-actions';
  const back = document.createElement('button');
  back.type = 'button';
  back.textContent = '\u2190 Back to the matrix';
  back.addEventListener('click', closeCell);
  actions.append(back);

  head.append(chip, ident, actions);
  return head;
}

function dimensionPicker() {
  const card = document.createElement('div');
  card.className = 'controls';
  const note = cellView.live === false
    ? 'Attribution needs a live Tableau connection: each slice is a '
      + 'server-side filtered render and the cache holds only the unfiltered '
      + 'extract.'
    : 'Each dimension costs one Tableau render per member, a few seconds '
      + 'each, so they run in the background.';

  for (const dim of (cellView.dims || [])) {
    const unavailable = !dim.values.length;
    const label = document.createElement('label');
    label.className = 'ctl check';
    if (unavailable || !dim.members_complete) label.classList.add('partial');

    const box = document.createElement('input');
    box.type = 'checkbox';
    box.checked = cellView.selected.includes(dim.id);
    box.disabled = dim.pinned || unavailable || cellView.live === false;
    box.addEventListener('change', () => {
      cellView.selected = box.checked
        ? [...cellView.selected, dim.id]
        : cellView.selected.filter((x) => x !== dim.id);
      cellView.result = null;
      startAttribution();
      renderCellView();
    });

    const text = document.createElement('span');
    // A dimension with no members is disabled either way, so say which kind of
    // nothing it is rather than showing a dead "(0)".
    text.textContent = unavailable
      ? `${dim.label} (unavailable)`
      : `${dim.label} (${dim.renders})`;
    label.title = dim.pinned
      ? `Already pinned in the header filter, so splitting by it would `
        + `compare the slice with itself.`
      : unavailable
        ? `No members could be listed for this dimension, so there is `
          + `nothing to split by. Members come from a sibling Tableau view; `
          + `if the credentials or the connection failed, press Refresh and `
          + `reopen this cell to retry.`
        : (dim.caveat || `${dim.values.length} members, `
           + `${dim.renders} renders.`)
          + (dim.members_complete ? '' : ' Member list is incomplete.');
    label.append(box, text);
    card.append(label);
  }

  const p = document.createElement('p');
  p.className = 'ctl-note';
  p.textContent = note;
  card.append(p);
  return card;
}

/** A resting state with a reason, for the gaps before a job can report. */
function waitCard(title, detail) {
  const card = document.createElement('div');
  card.className = 'card';
  card.innerHTML = `<h3>${esc(title)}</h3>`
    + `<div class="card-sub">${esc(detail)}</div>`;
  return card;
}

function progressCard(job) {
  const card = document.createElement('div');
  card.className = 'card';
  const pct = job.total ? Math.round(job.done / job.total * 100) : 4;
  card.innerHTML =
    `<h3>Running the attribution</h3>` +
    `<div class="card-sub">${job.state === 'queued'
      ? 'Waiting for the running analysis to finish. Only one runs at a time '
        + 'so a shared Tableau instance is not hit twice over.'
      : 'Re-fetching this cell once per slice. Each one is a filtered render '
        + 'on the Tableau server.'}</div>` +
    `<div class="attr-progress">` +
    `<span class="what">${esc(job.label || 'starting')}</span>` +
    `<span class="track"><span class="fill" style="transform:scaleX(${pct / 100})"></span></span>` +
    `<span>${job.done}/${job.total || '?'} \u00b7 ${job.elapsed_seconds}s</span>` +
    `</div>`;
  return card;
}

function dimensionCard(dim) {
  const card = document.createElement('div');
  card.className = 'card';
  const r = dim.reconciliation;
  const dev = r.deviation_pp;

  card.innerHTML = `<h3>Split by ${esc(dim.label.toLowerCase())}</h3>`;

  // Coverage first, deliberately: it bounds what any ranking below can claim.
  const thin = (r.base_coverage_pct ?? 0) < 60;
  const cov = document.createElement('div');
  cov.className = thin ? 'cov thin' : 'cov';
  cov.innerHTML =
    `<span>covers <span class="n">${r.base_coverage_pct ?? '\u2014'}%</span> `
    + `of the ${money(r.whole_base_m)} base</span>`
    + `<span>\u00b7 explains <span class="n">${signed(r.explained_pp)}pp</span> `
    + `of the ${signed(dev)}pp move `
    + `(<span class="n">${r.explained_share_pct ?? '\u2014'}%</span>)</span>`
    + `<span>\u00b7 rate ${signed(r.rate_effect_pp)}pp vs mix `
    + `${signed(r.mix_effect_pp)}pp</span>`
    + (thin ? `<span>\u00b7 <strong>${money(r.residual_base_m)} of the base is `
            + `unattributed, so this cannot name a cause</strong></span>` : '');
  card.append(cov);

  const verdict = document.createElement('p');
  verdict.className = `verdict-line ${dim.verdict.finding}`;
  verdict.innerHTML = inlineFmt(dim.verdict.text);
  card.append(verdict);

  card.append(contributionBars(dim, dev));
  card.append(sliceTable(dim));

  const profiles = sliceProfiles(dim);
  if (profiles) card.append(profiles);

  if (dim.caveat) {
    const cav = document.createElement('p');
    cav.className = 'ctl-note';
    cav.style.marginTop = '12px';
    cav.textContent = dim.caveat;
    card.append(cav);
  }
  return card;
}

/**
 * Signed contribution bars with the lift beside them.
 *
 * The bar is how much the slice moved the cell; the lift is whether that is
 * more than its size explains. Both are needed: the largest slice usually
 * contributes most without being disproportionate, and reading the bar alone
 * names it as a cause.
 */
function contributionBars(dim, deviation) {
  const rows = dim.slices.filter((s) => s.total_effect_pp !== null);
  if (!rows.length) {
    const none = document.createElement('p');
    none.className = 'ctl-note';
    none.textContent = 'No slice had enough of its own vintage history at this '
                     + 'loan age to be compared.';
    return none;
  }
  const span = Math.max(...rows.map((s) => Math.abs(s.total_effect_pp))) || 1;
  const anyNeg = rows.some((s) => s.total_effect_pp < 0);
  const zero = anyNeg ? 50 : 2;

  const wrap = document.createElement('div');
  wrap.className = 'bars';
  rows.forEach((s, i) => {
    const row = document.createElement('div');
    row.className = 'bar-row';
    const frac = Math.abs(s.total_effect_pp) / span;
    const width = frac * (anyNeg ? 48 : 96);
    const pos = s.total_effect_pp >= 0;
    const lift = s.lift;
    const cls = lift === null ? '' : (lift >= 1.5 ? 'over'
                                   : (lift < 0.8 ? 'under' : ''));
    row.innerHTML =
      `<span class="who" title="${esc(s.value)}">${esc(s.value)}</span>` +
      `<span class="bar-track" style="--zero:${zero}%">` +
        `<span class="bar-fill" style="--i:${i};--grow:${pos ? 'left' : 'right'};` +
        `${pos ? 'left' : 'right'}:${pos ? zero : (100 - zero)}%;` +
        `width:${width}%;background:${pos ? '#c0392b' : '#2980b9'}"></span>` +
      `</span>` +
      `<span class="lift ${cls}">${signed(s.total_effect_pp)}pp` +
      `${lift === null ? '' : ` \u00b7 ${lift.toFixed(1)}\u00d7`}</span>`;
    wrap.append(row);
  });

  const key = document.createElement('p');
  key.className = 'ctl-note';
  key.style.marginTop = '10px';
  key.innerHTML = inlineFmt(
    'Bar length is the slice\u2019s contribution in percentage points. The '
    + 'multiplier is its **lift**: contribution share divided by base share. '
    + '1.0\u00d7 means it moved the cell exactly as much as its size implies; '
    + 'above 1.5\u00d7 it is punching above its weight, which is what makes a '
    + 'slice a driver rather than merely the biggest.');
  wrap.append(key);
  return wrap;
}

function sliceTable(dim) {
  const head = ['slice', 'base', 'share now', 'share was', 'rate',
                'its own norm', 'move pp', 'its z', 'rate eff', 'mix eff',
                'contribution'];
  const body = dim.slices.map((s) => {
    const cells = [
      esc(s.value),
      money(s.base_m),
      s.share_now_pct === null ? '\u2014' : `${s.share_now_pct}%`,
      s.share_norm_pct === null ? '\u2014' : `${s.share_norm_pct}%`,
      s.rate === null ? '\u2014' : `${s.rate}%`,
      s.rate_norm === null ? '\u2014' : `${s.rate_norm}%`,
      s.rate_move_pp === null ? '\u2014' : signed(s.rate_move_pp),
      s.z === null ? '\u2014' : signed(s.z, 1),
      s.rate_effect_pp === null ? '\u2014' : signed(s.rate_effect_pp),
      s.mix_effect_pp === null ? '\u2014' : signed(s.mix_effect_pp),
      s.contribution_pct === null ? '\u2014' : `${s.contribution_pct}%`,
    ];
    const tds = cells.map((v, i) => i === 0
      ? `<td>${v}</td>`
      : `<td${i === 6 && s.rate_move_pp < 0 ? ' class="num-neg"' : ''}>${v}</td>`
    ).join('');
    return `<tr>${tds}</tr>` + (s.note
      ? `<tr><td colspan="${head.length}" class="muted" `
        + `style="text-align:left;white-space:normal">${esc(s.note)}</td></tr>`
      : '');
  }).join('');
  const wrap = document.createElement('div');
  wrap.className = 'table-wrap';
  wrap.style.marginTop = '14px';
  wrap.innerHTML = `<table><thead><tr>${head.map((h) =>
    `<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>${body}</tbody></table>`;
  return wrap;
}

/** Each slice's ageing curve against the whole book's, for this cohort. */
function sliceProfiles(dim) {
  const res = cellView.result;
  const drawable = dim.slices.filter((s) =>
    s.profile && s.profile.some((v) => Number.isFinite(v)));
  if (!drawable.length) return null;

  const palette = ['#c0392b', '#2980b9', '#148f77', '#8e44ad', '#b7950b',
                   '#d35400', '#2c3e50', '#7f8c8d'];
  const series = [{
    name: 'whole book', color: '#20292f', values: res.cell.profile,
    width: 2.6, markers: false,
  }].concat(drawable.map((s, i) => ({
    // No end labels: several slices finish at the same loan age with similar
    // rates, and the labels overprint each other into unreadable text. A
    // legend keys them instead.
    name: s.value, color: palette[i % palette.length],
    values: s.profile, width: 1.6, markers: false, dashed: true,
  })));

  const holder = lineChart({
    categories: res.mobs.map(String),
    series,
    yLabel: `bounce % (${esc(res.scope.measure)})`,
    xLabel: 'MOB (months on book)',
    yUnit: '%', height: 300, rotateX: false,
    refLines: [{ value: res.cell.norm, label: `vintage norm ${res.cell.norm}%` }],
    animate: motionOK(),
  });

  const card = document.createElement('div');
  card.style.marginTop = '16px';
  card.innerHTML = `<div class="hm-title" style="font-size:13px">`
    + `How each slice of cohort ${esc(res.cell.cohort)} has aged</div>`
    + `<div class="hm-meta" style="margin-bottom:6px">Solid is the whole book. `
    + `A slice sitting above the book at every loan age was different when it `
    + `was written; one that only separates at this loan age points at `
    + `something that happened in ${esc(res.cell.calendar)}.</div>`;
  card.append(holder);

  const legend = document.createElement('div');
  legend.className = 'chart-legend';
  legend.innerHTML = series.map((s) =>
    `<span class="key"><span class="line" style="border-top-color:${s.color};`
    + `${s.dashed ? 'border-top-style:dashed;' : ''}"></span>`
    + `${esc(s.name)}</span>`).join('');
  card.append(legend);
  return card;
}

function cellFooter(result) {
  const card = document.createElement('div');
  card.className = 'card';
  const ex = result.excluded.map((e) =>
    `<li><code>${esc(e.id)}</code> \u2014 ${esc(e.reason)}</li>`).join('');
  card.innerHTML =
    `<h3>What this attribution can and cannot say</h3>` +
    `<div class="prose">` +
    `<p>Each slice was re-fetched from Tableau as a server-side filtered ` +
    `render and compared with <strong>its own</strong> vintage norm at this ` +
    `loan age, not with the whole book. A slice can therefore bounce worse ` +
    `than the book in level while having deteriorated less than the book did, ` +
    `and that distinction is the point of the exercise.</p>` +
    `<p>${result.renders} renders in ${result.build_seconds}s \u00b7 scope ` +
    `<code>${esc(result.scope.signature)}</code> \u00b7 measure ` +
    `<code>${esc(result.scope.measure)}</code> \u00b7 rule ` +
    `<code>${esc(result.rule.version)}</code>.</p>` +
    `<p>Live filters that cannot split a single cell:</p><ul>${ex}</ul>` +
    `</div>`;
  return card;
}

// -------------------------------------------------------------------- tabs
// The tab lives in the URL hash so a particular view can be linked or
// bookmarked, which is how people share a finding with a colleague.
const TABS = ['matrices', 'trends', 'explain'];

function applyTab(target, pushHash) {
  for (const t of document.querySelectorAll('.tab')) {
    const on = t.dataset.tab === target;
    t.classList.toggle('active', on);
    t.setAttribute('aria-selected', String(on));
  }
  for (const p of document.querySelectorAll('.tab-panel')) {
    p.classList.toggle('active', p.id === `panel-${target}`);
  }
  hideTooltip();
  if (pushHash && window.location.hash.slice(1) !== target) {
    window.location.hash = target;
  }
}

function selectTab(name, pushHash) {
  const target = TABS.includes(name) ? name : TABS[0];
  const current = document.querySelector('.tab.active')?.dataset.tab;
  if (!current || current === target) return applyTab(target, pushHash);
  // Which way the reader moved along the tab strip, so the outgoing and
  // incoming panels travel the same direction the eye did.
  document.documentElement.dataset.nav =
    TABS.indexOf(target) > TABS.indexOf(current) ? 'fwd' : 'back';
  withTransition(() => applyTab(target, pushHash));
}

/**
 * Dispatch a hash to either a tab or a cell drill-down.
 *
 * `#cell/01-2026/4` is a first-class address, so a finding can be pasted into
 * a message and land the reader on the same decomposition rather than on the
 * matrix with instructions to go and find a cell.
 */
function route(hash, pushHash) {
  const parts = (hash || '').split('/');
  if (parts[0] === 'cell' && parts[1] && parts[2] && Number(parts[2])) {
    return showCell(parts[1], Number(parts[2]), pushHash);
  }
  return selectTab(parts[0], pushHash);
}

for (const tab of document.querySelectorAll('.tab')) {
  tab.addEventListener('click', () => selectTab(tab.dataset.tab, true));
}
window.addEventListener('hashchange', () =>
  route(window.location.hash.slice(1), false));

el('btn-refresh').addEventListener('click', () => load(true));
window.addEventListener('scroll', hideTooltip, { passive: true });

route(window.location.hash.slice(1), false);
load(false);
