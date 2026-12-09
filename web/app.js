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
async function load(force) {
  const btn = el('btn-refresh');
  btn.disabled = true;
  btn.textContent = force ? 'Fetching\u2026' : 'Loading\u2026';
  const query = state.measure ? `?measure=${encodeURIComponent(state.measure)}`
                              : '';
  try {
    const res = await fetch(
      (force ? '/api/refresh' : '/api/dashboard') + query,
      { method: force ? 'POST' : 'GET' });
    const body = await res.json();
    if (!res.ok) throw new Error(body.hint ? `${body.error} ${body.hint}`
                                           : body.error || res.statusText);
    state.data = body;
    state.measure = body.meta.measure;
    // A different measure family can expose a different set of loan ages, so
    // a remembered MOB may no longer exist.
    if (state.mob === null || !body.mobs.includes(state.mob)) {
      state.mob = body.meta.focus_mob;
    }
    renderAll();
    setBanner(null);
  } catch (e) {
    setBanner(`Could not load data. ${e.message}`, true);
    el('badge-origin').textContent = 'error';
    el('badge-origin').className = 'badge error';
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

  if (m.origin === 'cache') {
    setBanner(`Live Tableau fetch unavailable, so these are the numbers from ` +
              `the cached extract ${m.cache_file}. The datasource may have ` +
              `refreshed since. Press Refresh to retry.`);
  }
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
      load(false);
    });
  }
}

function renderControls() {
  if (!el('matrix-controls').dataset.wired) {
    el('matrix-controls').dataset.wired = '1';
    el('chk-shared').addEventListener('change', (e) => {
      state.sharedScale = e.target.checked; renderHeatmaps();
    });
    el('chk-rings').addEventListener('change', (e) => {
      state.showRings = e.target.checked; renderHeatmaps();
    });
    el('chk-values').addEventListener('change', (e) => {
      state.showValues = e.target.checked; renderHeatmaps();
    });
  }
  renderScaleHelp();

  const mobSel = el('sel-mob');
  if (!mobSel.options.length) {
    for (const mob of state.data.mobs) {
      const rows = state.data.series.by_mob[String(mob)] || [];
      const opt = document.createElement('option');
      opt.value = String(mob);
      opt.textContent = `MOB ${mob} \u2014 ${rows.length} paired cohorts`;
      opt.disabled = rows.length < 2;
      mobSel.append(opt);
    }
    mobSel.value = String(state.mob);
    mobSel.addEventListener('change', () => {
      state.mob = Number(mobSel.value); renderTrends();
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

function renderHeatmaps() {
  const d = state.data;
  const host = el('heatmaps');
  host.innerHTML = '';
  renderScaleHelp();

  const shared = d.grids.t.shared_domain;
  const tDomain = state.sharedScale ? shared : d.grids.t.domain;
  const tpDomain = state.sharedScale ? shared : d.grids.t_plus.domain;

  host.append(heatmapCard({
    metric: 't', domain: tDomain,
    note: state.sharedScale
      ? 'Colour domain shared with T+1.'
      : 'Colour domain fitted to T alone, so it is not comparable with T+1.',
  }));
  host.append(heatmapCard({
    metric: 't_plus', domain: tpDomain,
    note: state.sharedScale
      ? 'Colour domain shared with T.'
      : 'Colour domain fitted to T+1 alone, so it is not comparable with T.',
  }));
  host.append(buildOverlayCard());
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
        if (state.showValues) {
          cell.textContent = cellText(metric, value);
          cell.style.color = isDark(grid.cmap, t) ? '#fff' : '#20292f';
        }
      }

      const ring = state.showRings && rings ? rings[r][c] : null;
      if (ring) {
        cell.classList.add(ring.direction === 'above'
          ? 'ring-above' : 'ring-below');
        if (!state.showValues) {
          const g = document.createElement('span');
          g.className = 'glyph';
          g.textContent = ring.direction === 'above' ? '\u25b2' : '\u25bc';
          g.style.color = ring.direction === 'above' ? '#111' : '#1f4e79';
          cell.append(g);
        }
      }
      wrap.append(cell);
    });
  });

  wrap.addEventListener('mousemove', (ev) => {
    const cell = ev.target.closest('.cell');
    if (!cell) { hideTooltip(); return; }
    showTooltip(tooltipHtml(Number(cell.dataset.r), Number(cell.dataset.c),
                            cell.dataset.metric), ev);
  });
  wrap.addEventListener('mouseleave', hideTooltip);
  return wrap;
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
    yUnit = '', yZero = false,
  } = opts;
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
    class: 'chart', viewBox: `0 0 ${width} ${height}`,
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
  for (const s of series) {
    let run = [];
    const flush = () => {
      if (run.length > 1) {
        svg.append(svgEl('polyline', {
          points: run.map((i) => `${x(i)},${y(s.values[i])}`).join(' '),
          fill: 'none', stroke: s.color, 'stroke-width': s.width ?? 2,
          'stroke-linejoin': 'round', 'stroke-linecap': 'round',
          'stroke-dasharray': s.dashed ? '5 4' : null,
          opacity: s.opacity ?? 1,
        }));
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
  }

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
    renderTrends();
    const next = el('charts').querySelector('.hm-ctl select');
    if (next) next.focus();
  });
  wrap.append(caption, sel);
  return wrap;
}

function renderTrends() {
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
      yUnit: unit, height: 350, pairLabels,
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
      yUnit: '%', height: 275, yZero: true,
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
      yUnit: '%', height: 330, rotateX: false,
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
      yUnit: '%', height: 270, rotateX: false,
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
    `<div class="v">${esc(v)}</div><div class="n">${esc(note)}</div></div>`
  ).join('');
  host.append(strip);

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

// -------------------------------------------------------------------- tabs
// The tab lives in the URL hash so a particular view can be linked or
// bookmarked, which is how people share a finding with a colleague.
const TABS = ['matrices', 'trends', 'explain'];

function selectTab(name, pushHash) {
  const target = TABS.includes(name) ? name : TABS[0];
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

for (const tab of document.querySelectorAll('.tab')) {
  tab.addEventListener('click', () => selectTab(tab.dataset.tab, true));
}
window.addEventListener('hashchange', () =>
  selectTab(window.location.hash.slice(1), false));

el('btn-refresh').addEventListener('click', () => load(true));
window.addEventListener('scroll', hideTooltip, { passive: true });

selectTab(window.location.hash.slice(1), false);
load(false);
