/* ==========================================================================
 * MyAPI · charts.js
 * Zero-dependency, hand-drawn SVG charts.
 *
 *   import { StackedBarChart, miniBars, PALETTE, OTHER_COLOR, trendHasData,
 *            formatMetricValue, formatMetricAxis } from './charts.js';
 *
 *   const chart = new StackedBarChart(hostElement, { metric: 'spend', compact: false });
 *   chart.setData(trend, { metric: 'spend', animate: true });
 *   chart.highlightSeries('2');   // hover a legend row; null clears
 *   chart.destroy();
 *
 * `trend` is the dashboard trends[dimension] payload (see docs/API_SPEC.md):
 *   { series: [{ key, label, color, is_other, total: { spend, calls, tokens } }],
 *     buckets: [{ date, label, total: { spend, calls, tokens }, values: { [key]: {...} } }] }
 * ========================================================================== */

import {
  escapeHtml,
  formatMoney,
  formatNumber,
  formatCompact,
  formatTokens,
} from './core.js';

// Flat, low-saturation palette for the light theme (DeepSeek blue first; no violet/neon).
export const PALETTE = ['#3964fe', '#6e8bff', '#2f9e9a', '#59b3d9', '#e6a23c', '#e07a5f', '#c97b9a', '#7d8aa3'];
export const OTHER_COLOR = '#c3c9d4';
const METRICS = ['spend', 'calls', 'tokens'];
const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];

/* --------------------------------------------------------------------------
 * Formatting helpers
 * ------------------------------------------------------------------------ */

/** Format a value for tooltip rows / totals: ¥46.92 · 1,234 次 · 12.3M */
export function formatMetricValue(value, metric = 'spend') {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) {
    if (metric === 'spend') return formatMoney(0, 2);
    if (metric === 'calls') return '0 次';
    return '0';
  }
  if (metric === 'spend') return formatMoney(n, n < 0.01 ? 4 : 2);
  if (metric === 'calls') return `${formatNumber(Math.round(n))} 次`;
  return formatTokens(n);
}

/** Compact axis label: ¥60 · 1.2K · 250M */
export function formatMetricAxis(value, metric = 'spend') {
  const n = Number(value) || 0;
  if (metric === 'spend') return n === 0 ? '¥0' : `¥${formatCompact(n, 1)}`;
  if (metric === 'calls') return formatCompact(n, 1);
  return formatCompact(n, 1);
}

function metricUnit(metric) {
  if (metric === 'spend') return '消费';
  if (metric === 'calls') return '调用';
  return 'Tokens';
}

function colorForSeries(series, index) {
  if (!series) return PALETTE[index % PALETTE.length];
  if (series.is_other || series.key === 'other' || Number(series.color) < 0) return OTHER_COLOR;
  const idx = Number.isFinite(Number(series.color)) ? Number(series.color) : index;
  return PALETTE[((idx % PALETTE.length) + PALETTE.length) % PALETTE.length];
}

/** Public color resolver for a trend series (matches the chart palette). */
export function seriesColor(series, index = 0) {
  return colorForSeries(series, index);
}

/** True when the trend has at least one positive value for the metric. */
export function trendHasData(trend, metric = 'spend') {
  if (!trend || !Array.isArray(trend.buckets) || !trend.buckets.length) return false;
  return trend.buckets.some((bucket) => {
    const total = bucket && bucket.total ? Number(bucket.total[metric]) : 0;
    if (total > 0) return true;
    const values = bucket && bucket.values ? bucket.values : {};
    return Object.keys(values).some((key) => Number(values[key] && values[key][metric]) > 0);
  });
}

function niceStep(raw) {
  if (!(raw > 0) || !Number.isFinite(raw)) return 1;
  const exp = Math.floor(Math.log10(raw));
  const fraction = raw / Math.pow(10, exp);
  let nice;
  if (fraction <= 1) nice = 1;
  else if (fraction <= 1.5) nice = 1.5;
  else if (fraction <= 2) nice = 2;
  else if (fraction <= 2.5) nice = 2.5;
  else if (fraction <= 3) nice = 3;
  else if (fraction <= 4) nice = 4;
  else if (fraction <= 5) nice = 5;
  else if (fraction <= 6) nice = 6;
  else if (fraction <= 8) nice = 8;
  else nice = 10;
  return Number((nice * Math.pow(10, exp)).toPrecision(12));
}

function round2(n) { return Math.round(n * 100) / 100; }

function roundedBarPath(x, y, w, h, rTL, rTR, rBR, rBL) {
  if (w <= 0 || h <= 0) return '';
  const tl = Math.max(0, Math.min(rTL || 0, w / 2, h));
  const tr = Math.max(0, Math.min(rTR || 0, w / 2, h));
  const br = Math.max(0, Math.min(rBR || 0, w / 2, h));
  const bl = Math.max(0, Math.min(rBL || 0, w / 2, h));
  const X = round2(x); const Y = round2(y); const W = round2(w); const H = round2(h);
  let d = `M${round2(X + tl)},${Y}`;
  d += ` H${round2(X + W - tr)}`;
  if (tr > 0) d += ` Q${round2(X + W)},${Y} ${round2(X + W)},${round2(Y + tr)}`;
  d += ` V${round2(Y + H - br)}`;
  if (br > 0) d += ` Q${round2(X + W)},${round2(Y + H)} ${round2(X + W - br)},${round2(Y + H)}`;
  d += ` H${round2(X + bl)}`;
  if (bl > 0) d += ` Q${X},${round2(Y + H)} ${X},${round2(Y + H - bl)}`;
  d += ` V${round2(Y + tl)}`;
  if (tl > 0) d += ` Q${X},${Y} ${round2(X + tl)},${Y}`;
  return d + ' Z';
}

function weekdayOf(dateStr) {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(dateStr || ''));
  if (!match) return '';
  const d = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
  if (Number.isNaN(d.getTime())) return '';
  return WEEKDAYS[d.getDay()] || '';
}

/** Single-day trends carry local "YYYY-MM-DD HH:00" buckets; multi-day buckets are plain dates. */
function isHourlyBucket(bucket) {
  return /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}/.test(String((bucket && bucket.date) || ''));
}

/**
 * Pick readable X ticks for the 24 hourly columns. 24 labels never fit on a
 * phone (or even comfortably on a laptop), so thin to ~6-13 ticks depending
 * on the available plot width; the first and last hours are always labelled.
 */
function hourlyTickIndices(n, plotW, compact) {
  if (n <= 1) return n === 1 ? [0] : [];
  if (n <= 8) return Array.from({ length: n }, (_, i) => i);
  let target;
  if (compact) target = plotW >= 520 ? 9 : plotW >= 320 ? 7 : 5;
  else target = plotW >= 1100 ? 13 : plotW >= 680 ? 9 : 7;
  const stepIdx = Math.max(1, Math.ceil(n / Math.min(n, target)));
  const set = [];
  for (let i = 0; i < n; i += stepIdx) set.push(i);
  if (set[set.length - 1] !== n - 1) set.push(n - 1);
  const minGapPx = compact ? 42 : 48;
  const band = plotW / Math.max(1, n);
  while (set.length > 2 && (set[set.length - 1] - set[set.length - 2]) * band < minGapPx) {
    set.splice(set.length - 2, 1);
  }
  return set;
}

function labelForBucket(bucket) {
  if (bucket && bucket.label) return String(bucket.label);
  const date = bucket && bucket.date ? String(bucket.date) : '';
  const m = /^\d{4}-(\d{2})-(\d{2})/.exec(date);
  return m ? `${m[1]}/${m[2]}` : date || '—';
}

function prefersReducedMotion() {
  try { return window.matchMedia('(prefers-reduced-motion: reduce)').matches; } catch { return false; }
}

/* --------------------------------------------------------------------------
 * Shared tooltip (single portal element, position: fixed)
 * ------------------------------------------------------------------------ */
let tooltipEl = null;
let tooltipOwner = null;

function getTooltip() {
  if (tooltipEl && tooltipEl.isConnected) return tooltipEl;
  tooltipEl = document.createElement('div');
  tooltipEl.className = 'chart-tooltip';
  tooltipEl.id = 'chart-tooltip';
  tooltipEl.setAttribute('role', 'tooltip');
  tooltipEl.hidden = true;
  document.body.appendChild(tooltipEl);
  return tooltipEl;
}

function hideTooltip(owner) {
  if (!tooltipEl) return;
  if (owner && tooltipOwner && tooltipOwner !== owner) return;
  tooltipEl.hidden = true;
  tooltipEl.classList.remove('is-visible');
  tooltipOwner = null;
}

/* --------------------------------------------------------------------------
 * StackedBarChart
 * ------------------------------------------------------------------------ */
export class StackedBarChart {
  /**
   * @param {HTMLElement} host  Element whose CSS controls width & height.
   * @param {{metric?: 'spend'|'calls'|'tokens', compact?: boolean, ariaLabel?: string, animate?: boolean, onSelect?: Function}} [options]
   */
  constructor(host, options = {}) {
    if (!host) throw new Error('StackedBarChart: host element is required');
    this.host = host;
    this.options = {
      metric: METRICS.includes(options.metric) ? options.metric : 'spend',
      compact: !!options.compact,
      ariaLabel: options.ariaLabel || '用量趋势堆叠柱状图',
      animate: options.animate !== false,
      onSelect: typeof options.onSelect === 'function' ? options.onSelect : null,
    };
    this._metric = this.options.metric;
    this._trend = null;
    this._highlight = null;
    this._activeIndex = -1;
    this._svg = null;
    this._geom = null;
    this._statusEl = null;
    this._lastW = 0;
    this._lastH = 0;
    this._raf = 0;
    this._touchLock = false;
    this._destroyed = false;
    this._abort = new AbortController();
    this._ro = null;
    this._onResize = this._onResize.bind(this);

    host.classList.add('chart-host');

    if (typeof ResizeObserver !== 'undefined') {
      this._ro = new ResizeObserver(this._onResize);
      this._ro.observe(host);
    } else {
      window.addEventListener('resize', this._onResize, { passive: true, signal: this._abort.signal });
    }

    // Touch / tap-outside dismissal. Registered once, cleaned up in destroy().
    document.addEventListener('pointerdown', (event) => {
      if (!this._touchLock) return;
      if (this._svg && event.target instanceof Node && this._svg.contains(event.target)) return;
      this._touchLock = false;
      this._clearActive();
    }, { signal: this._abort.signal, capture: true });

    window.addEventListener('scroll', () => {
      if (this._activeIndex >= 0) this._clearActive();
    }, { signal: this._abort.signal, capture: true, passive: true });
  }

  get metric() { return this._metric; }

  /**
   * Feed data. Pass animate=true on metric / dimension switches.
   * @param {{series: any[], buckets: any[]}|null} trend
   * @param {{metric?: string, animate?: boolean}} [opts]
   */
  setData(trend, opts = {}) {
    if (this._destroyed) return;
    this._trend = trend && Array.isArray(trend.buckets) && Array.isArray(trend.series) ? trend : null;
    if (opts.metric && METRICS.includes(opts.metric)) this._metric = opts.metric;
    this._highlight = null;
    const animate = opts.animate !== undefined ? !!opts.animate : this.options.animate;
    this._render({ animate: animate && !prefersReducedMotion() });
  }

  /** Change metric without re-supplying data. */
  setMetric(metric, opts = {}) {
    if (!METRICS.includes(metric)) return;
    this._metric = metric;
    const animate = opts.animate !== undefined ? !!opts.animate : true;
    this._highlight = null;
    this._render({ animate: animate && !prefersReducedMotion() });
  }

  /** Dim all series except `key` (legend hover). Pass null / undefined to clear. */
  highlightSeries(key) {
    this._highlight = key === null || key === undefined ? null : String(key);
    this._applyHighlight();
  }

  /** Clear any chart-owned state (used when the surrounding page empties the chart). */
  clear() {
    this._trend = null;
    this._clearActive();
    this._highlight = null;
    this.host.innerHTML = '';
    this._svg = null;
    this._geom = null;
  }

  destroy() {
    if (this._destroyed) return;
    this._destroyed = true;
    this._abort.abort();
    if (this._ro) { this._ro.disconnect(); this._ro = null; }
    if (this._raf) { cancelAnimationFrame(this._raf); this._raf = 0; }
    this._clearActive();
    hideTooltip(this);
    this.host.innerHTML = '';
    this._svg = null;
    this._geom = null;
  }

  /* -------------------------- internal -------------------------- */

  _onResize() {
    if (this._destroyed || this._raf) return;
    this._raf = requestAnimationFrame(() => {
      this._raf = 0;
      if (this._destroyed || !this._trend) return;
      const rect = this.host.getBoundingClientRect();
      const w = Math.round(rect.width);
      const h = Math.round(rect.height);
      if (w < 40 || h < 60) return;
      if (Math.abs(w - this._lastW) < 2 && Math.abs(h - this._lastH) < 2) return;
      this._render({ animate: false });
    });
  }

  _buildLayout(width, height) {
    const compact = this.options.compact;
    const pad = compact
      ? { top: 10, right: 6, bottom: 22, left: 44 }
      : { top: 16, right: 6, bottom: 28, left: 52 };
    const plotW = Math.max(10, width - pad.left - pad.right);
    const plotH = Math.max(10, height - pad.top - pad.bottom);
    const plotBottom = pad.top + plotH;
    const buckets = this._trend.buckets;
    const n = buckets.length;
    const series = this._trend.series;
    const metric = this._metric;
    const valueOf = (bucket, key) => {
      const raw = bucket && bucket.values && bucket.values[key] ? bucket.values[key][metric] : 0;
      const num = Number(raw);
      return Number.isFinite(num) && num > 0 ? num : 0;
    };
    const colTotals = buckets.map((bucket) => series.reduce((sum, s) => sum + valueOf(bucket, s.key), 0));
    const dataMax = Math.max(0, ...colTotals);
    const segments = compact ? 3 : 4;
    const step = niceStep(dataMax > 0 ? dataMax / segments : 1);
    const axisMax = step * segments;
    const band = plotW / Math.max(1, n);
    const density = n <= 7 ? 0.36 : n <= 14 ? 0.48 : 0.62;
    const barW = Math.max(4, Math.min(compact ? 16 : 30, band * density));
    return { compact, pad, plotW, plotH, plotBottom, buckets, n, series, metric, valueOf, colTotals, dataMax, segments, step, axisMax, band, barW, valueOfColor: colorForSeries };
  }

  _render({ animate = false } = {}) {
    if (this._destroyed || !this.host) return;
    const trend = this._trend;
    if (!trend || !trend.buckets.length || !trend.series.length) {
      this.host.innerHTML = '';
      this._svg = null;
      this._geom = null;
      this._activeIndex = -1;
      hideTooltip(this);
      return;
    }
    const rect = this.host.getBoundingClientRect();
    const width = Math.round(rect.width);
    const height = Math.round(rect.height);
    if (width < 40 || height < 60) return; // hidden; ResizeObserver will call again once visible
    this._lastW = width;
    this._lastH = height;

    const L = this._buildLayout(width, height);
    const { compact, pad, plotW, plotH, plotBottom, buckets, n, series, metric, valueOf, segments, step, axisMax, band, barW } = L;
    this._geom = { width, height, pad, plotW, plotH, plotBottom, band, n, buckets, series, metric, valueOf, colorForSeries };

    const yFor = (value) => plotBottom - (value / axisMax) * plotH;
    const svgParts = [];

    // 1) Hover column backgrounds (behind bars)
    for (let i = 0; i < n; i += 1) {
      const bx = pad.left + band * i + (band > 12 ? 1.5 : 0.5);
      const bw = Math.max(1, band - (band > 12 ? 3 : 1));
      svgParts.push(`<rect class="chart-col-bg" data-col="${i}" x="${round2(bx)}" y="${pad.top}" width="${round2(bw)}" height="${round2(plotH)}" rx="${Math.min(8, bw / 2)}" fill="transparent"/>`);
    }

    // 2) Grid + y-axis labels
    for (let i = 0; i <= segments; i += 1) {
      const value = step * i;
      const y = round2(yFor(value));
      if (i === 0) {
        svgParts.push(`<line class="chart-base-line" x1="${pad.left}" x2="${round2(width - pad.right)}" y1="${y}" y2="${y}"/>`);
      } else {
        svgParts.push(`<line class="chart-grid-line" x1="${pad.left}" x2="${round2(width - pad.right)}" y1="${y}" y2="${y}"/>`);
      }
      svgParts.push(`<text class="chart-axis-label chart-y-label" x="${pad.left - (compact ? 9 : 12)}" y="${round2(y + 3.6)}" text-anchor="end">${escapeHtml(formatMetricAxis(value, metric))}</text>`);
    }

    // 3) Bars
    let bars = '';
    const rTopMax = Math.min(compact ? 3 : 4, barW / 2);
    for (let i = 0; i < n; i += 1) {
      const bucket = buckets[i];
      const items = [];
      for (let sIdx = 0; sIdx < series.length; sIdx += 1) {
        const s = series[sIdx];
        const v = valueOf(bucket, s.key);
        if (v > 0) items.push({ key: s.key, value: v, color: colorForSeries(s, sIdx) });
      }
      if (!items.length) continue;
      const x = pad.left + band * i + (band - barW) / 2;
      const gap = items.length > 1 ? (compact ? 1 : 1.5) : 0;
      let cum = 0;
      for (let j = 0; j < items.length; j += 1) {
        const item = items[j];
        const rawH = (item.value / axisMax) * plotH;
        const isBottom = j === 0;
        const isTop = j === items.length - 1;
        const start = cum;
        cum += rawH;
        // Keep the bottom edge anchored; non-top segments leave a thin gap above them.
        let h = isTop ? rawH : Math.max(rawH - gap, Math.min(rawH, 1));
        if (h < 0.8) h = Math.min(rawH, 1);
        const bottomEdge = plotBottom - start;
        const finalY = bottomEdge - h;
        const rTop = isTop ? Math.min(rTopMax, barW / 2, h / 2) : 0;
        const rBottom = isBottom ? Math.min(2, barW / 2, h / 2) : 0;
        const d = roundedBarPath(x, finalY, barW, h, rTop, rTop, rBottom, rBottom);
        if (d) {
          bars += `<path class="chart-seg" data-series-key="${escapeHtml(String(item.key))}" data-col="${i}" d="${d}" fill="${item.color}"/>`;
        }
      }
    }
    const growing = animate && this.options.animate !== false;
    svgParts.push(`<g class="chart-bars${growing ? ' is-growing' : ''}" style="transform-origin:0px ${round2(plotBottom)}px">${bars}</g>`);

    // 4) X labels
    const maxLabels = Math.max(2, Math.floor(plotW / (compact ? 62 : 76)));
    const hourlyMode = buckets.length > 0 && buckets.every((bucket) => isHourlyBucket(bucket));
    let indices;
    if (hourlyMode) {
      indices = hourlyTickIndices(n, plotW, compact);
    } else if (n <= 5 || (n <= 7 && !compact)) {
      indices = Array.from({ length: n }, (_, i) => i);
    } else if (n <= 7) {
      indices = Array.from({ length: n }, (_, i) => i);
    } else {
      const stepIdx = Math.max(1, Math.ceil(n / maxLabels));
      const set = [];
      for (let i = 0; i < n; i += stepIdx) set.push(i);
      if (set[set.length - 1] !== n - 1) set.push(n - 1);
      const minGapPx = compact ? 46 : 58;
      const last = set[set.length - 1];
      for (let k = set.length - 2; k >= 1; k -= 1) {
        if ((last - set[k]) * band < minGapPx) set.splice(k, 1);
        else break;
      }
      indices = set;
    }
    const xLabelY = round2(plotBottom + (compact ? 16 : 22));
    for (const i of indices) {
      const bucket = buckets[i];
      const cx = pad.left + band * (i + 0.5);
      let anchor = 'middle';
      let x = cx;
      if (n > 1 && i === 0) {
        anchor = 'start';
        x = pad.left + (band - barW) / 2;
      } else if (n > 1 && i === n - 1) {
        anchor = 'end';
        x = pad.left + plotW - (band - barW) / 2;
      }
      svgParts.push(`<text class="chart-axis-label chart-x-label" x="${round2(x)}" y="${xLabelY}" text-anchor="${anchor}">${escapeHtml(labelForBucket(bucket))}</text>`);
    }

    const ariaBase = this.options.ariaLabel || `${metricUnit(metric)}趋势堆叠柱状图`;
    const hint = `可使用方向键切换${hourlyMode ? '小时' : '日期'}，Home 与 End 跳至首尾，Esc 关闭提示`;
    const svgHtml = `<svg class="chart-svg" xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img" tabindex="0" aria-label="${escapeHtml(ariaBase + '' + hint)}">${svgParts.join('')}</svg><span class="chart-a11y-status sr-only" role="status" aria-live="polite"></span>`;
    this.host.innerHTML = svgHtml;
    this._svg = this.host.querySelector('svg.chart-svg');
    this._statusEl = this.host.querySelector('.chart-a11y-status');
    this._activeIndex = -1;
    this._bindSvg();
    this._applyHighlight();
  }

  _bindSvg() {
    const svg = this._svg;
    if (!svg) return;
    svg.addEventListener('pointermove', (event) => {
      if (event.pointerType === 'touch') return;
      this._touchLock = false;
      this._handlePointer(event.clientX, event.clientY);
    });
    svg.addEventListener('pointerdown', (event) => {
      if (event.pointerType === 'touch') {
        this._touchLock = true;
        this._handlePointer(event.clientX, event.clientY, true);
      }
    });
    svg.addEventListener('pointerleave', () => {
      if (this._touchLock) return;
      this._clearActive();
    });
    svg.addEventListener('keydown', (event) => {
      if (!this._geom) return;
      const n = this._geom.n;
      let next = null;
      if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = this._activeIndex < 0 ? 0 : (this._activeIndex + 1) % n;
      else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = this._activeIndex < 0 ? n - 1 : (this._activeIndex - 1 + n) % n;
      else if (event.key === 'Home') next = 0;
      else if (event.key === 'End') next = n - 1;
      else if (event.key === 'Escape') {
        event.preventDefault();
        this._clearActive();
        return;
      }
      if (next !== null) {
        event.preventDefault();
        this._showColumn(next, { keyboard: true });
      }
    });
    svg.addEventListener('blur', () => {
      if (this._activeIndex >= 0) this._clearActive();
    });
  }

  _handlePointer(clientX, clientY, force = false) {
    if (!this._svg || !this._geom) return;
    const rect = this._svg.getBoundingClientRect();
    const scaleX = rect.width ? (this._geom.width / rect.width) : 1;
    const x = (clientX - rect.left) * scaleX;
    const plotStart = this._geom.pad.left;
    const plotEnd = plotStart + this._geom.plotW;
    if (x < plotStart - 2 || x > plotEnd + 2) {
      this._clearActive();
      return;
    }
    let col = Math.floor((x - plotStart) / this._geom.band);
    col = Math.max(0, Math.min(this._geom.n - 1, col));
    if (col !== this._activeIndex || force) {
      this._showColumn(col, { clientX, clientY });
    }
  }

  _showColumn(index, { clientX = null, clientY = null, keyboard = false } = {}) {
    if (!this._geom || !this._trend) return;
    const { buckets, series, valueOf, metric } = this._geom;
    const bucket = buckets[index];
    if (!bucket) return;
    this._activeIndex = index;
    if (this._svg) {
      this._svg.querySelectorAll('.chart-col-bg.is-active').forEach((el) => el.classList.remove('is-active'));
      const bg = this._svg.querySelector(`.chart-col-bg[data-col="${index}"]`);
      if (bg) bg.classList.add('is-active');
    }
    const rows = [];
    let total = 0;
    for (let i = 0; i < series.length; i += 1) {
      const s = series[i];
      const v = valueOf(bucket, s.key);
      if (v > 0) {
        total += v;
        rows.push({ key: s.key, label: s.label || s.key, value: v, color: colorForSeries(s, i) });
      }
    }
    rows.sort((a, b) => b.value - a.value);
    const dateText = String(bucket.date || '');
    const hourly = isHourlyBucket(bucket);
    const weekday = hourly ? '' : weekdayOf(dateText);
    // Hourly buckets already name a local wall-clock hour; never append a
    // weekday (a "2026-12-18 10:00" bucket is not a day-level statement).
    const titleText = hourly
      ? (dateText || labelForBucket(bucket))
      : (dateText ? `${dateText}${weekday ? ' · ' + weekday : ''}` : labelForBucket(bucket));
    const emptyText = hourly ? '该小时暂无用量' : '当日暂无用量';
    const tip = getTooltip();
    tooltipOwner = this;
    const rowsHtml = rows.length
      ? rows.map((row) => `<div class="chart-tip-row">
          <span class="chart-tip-dot" style="background:${row.color}"></span>
          <span class="chart-tip-label" title="${escapeHtml(row.label)}">${escapeHtml(row.label)}</span>
          <span class="chart-tip-value">${escapeHtml(formatMetricValue(row.value, metric))}</span>
        </div>`).join('')
      : `<div class="chart-tip-empty">${emptyText}</div>`;
    tip.innerHTML = `
      <div class="chart-tip-head">
        <span class="chart-tip-date">${escapeHtml(titleText)}</span>
        <span class="chart-tip-total">${escapeHtml(formatMetricValue(total, metric))}</span>
      </div>
      <div class="chart-tip-sep"></div>
      <div class="chart-tip-rows">${rowsHtml}</div>`;
    // Keyboard users get the same breakdown through a polite live region.
    if (keyboard && this._statusEl) {
      const parts = rows.slice(0, 5).map((row) => `${row.label} ${formatMetricValue(row.value, metric)}`);
      this._statusEl.textContent = `${titleText}，合计 ${formatMetricValue(total, metric)}${parts.length ? '' + parts.join('，') + (rows.length > 5 ? ` 等 ${rows.length} 项` : '') : '，' + emptyText}`;
    }
    tip.hidden = false;
    tip.classList.remove('is-visible');
    // Force reflow so the entrance animation replays only when the tooltip re-opens.
    void tip.offsetWidth;
    tip.classList.add('is-visible');

    let px = clientX;
    let py = clientY;
    if (keyboard || px === null || py === null) {
      const rect = this._svg.getBoundingClientRect();
      const scale = rect.width ? rect.width / this._geom.width : 1;
      px = rect.left + (this._geom.pad.left + this._geom.band * (index + 0.5)) * scale;
      py = rect.top + (this._geom.pad.top + this._geom.plotH * 0.42) * scale;
    }
    this._positionTooltip(tip, px, py);
  }

  _positionTooltip(tip, clientX, clientY) {
    const w = tip.offsetWidth;
    const h = tip.offsetHeight;
    const vw = window.innerWidth || document.documentElement.clientWidth;
    const vh = window.innerHeight || document.documentElement.clientHeight;
    let x = clientX + 18;
    if (x + w > vw - 10) x = clientX - w - 18;
    if (x < 10) x = 10;
    if (x + w > vw - 10) x = Math.max(10, vw - w - 10);
    let y = clientY - h / 2;
    if (y < 10) y = 10;
    if (y + h > vh - 10) y = Math.max(10, vh - h - 10);
    tip.style.left = `${Math.round(x)}px`;
    tip.style.top = `${Math.round(y)}px`;
  }

  _clearActive() {
    this._activeIndex = -1;
    if (this._svg) {
      this._svg.querySelectorAll('.chart-col-bg.is-active').forEach((el) => el.classList.remove('is-active'));
    }
    hideTooltip(this);
  }

  _applyHighlight() {
    if (!this._svg) return;
    const bars = this._svg.querySelector('.chart-bars');
    if (!bars) return;
    const key = this._highlight;
    bars.classList.toggle('has-highlight', key !== null && key !== undefined);
    bars.querySelectorAll('.chart-seg').forEach((seg) => {
      seg.classList.toggle('is-hot', key !== null && key !== undefined && seg.getAttribute('data-series-key') === String(key));
    });
  }
}

/* --------------------------------------------------------------------------
 * Mini sparkline bars (returns an SVG string; pure, safe for innerHTML)
 * ------------------------------------------------------------------------ */

/**
 * Render a tiny bar sparkline for tables.
 * @param {number[]} values
 * @param {{width?: number, height?: number, color?: string}} [opts]
 * @returns {string} SVG markup
 */
export function miniBars(values, opts = {}) {
  const width = Math.max(24, Number(opts.width) || 64);
  const height = Math.max(12, Number(opts.height) || 24);
  const color = opts.color || '#3964fe';
  const list = (Array.isArray(values) ? values : []).map((v) => {
    const n = Number(v);
    return Number.isFinite(n) && n > 0 ? n : 0;
  });
  if (!list.length) {
    return `<svg class="spark" xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" aria-hidden="true"><rect x="0" y="${height - 2}" width="${width}" height="2" rx="1" fill="rgba(15,17,21,.12)"/></svg>`;
  }
  const n = list.length;
  const max = Math.max(...list);
  if (max <= 0) {
    return `<svg class="spark" xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" aria-hidden="true"><rect x="0" y="${height - 2}" width="${width}" height="2" rx="1" fill="rgba(15,17,21,.1)"/></svg>`;
  }
  const gap = n > 14 ? 1 : 2;
  const barW = Math.max(1.5, (width - gap * (n - 1)) / n);
  const parts = [];
  for (let i = 0; i < n; i += 1) {
    const v = list[i];
    const x = i * (barW + gap);
    if (v <= 0) {
      parts.push(`<rect x="${round2(x)}" y="${height - 2}" width="${round2(barW)}" height="2" rx="1" fill="rgba(15,17,21,.12)"/>`);
      continue;
    }
    const bh = Math.max(2.5, (v / max) * (height - 1));
    const y = height - bh;
    const isLast = i === n - 1;
    const opacity = isLast ? 1 : (0.34 + 0.42 * (i / Math.max(1, n - 1)));
    parts.push(`<rect x="${round2(x)}" y="${round2(y)}" width="${round2(barW)}" height="${round2(bh)}" rx="${round2(Math.min(2, barW / 2))}" fill="${color}" opacity="${opacity.toFixed(2)}"/>`);
  }
  return `<svg class="spark" xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" aria-hidden="true">${parts.join('')}</svg>`;
}
