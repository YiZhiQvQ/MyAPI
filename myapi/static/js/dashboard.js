/* ==========================================================================
 * MyAPI · dashboard.js — 数据总览（成员用量监控看板）
 *
 *  export async function render(container, ctx)
 *  export function destroy()
 *  export function openEmployeeDrawer(employeeId, opts?)   // also via ctx.openEmployeeUsage / window.MyAPI
 *  export function closeEmployeeDrawer(opts?)
 *
 * Pure ES module. All dynamic text is escaped; events are delegated / addEventListener.
 * ========================================================================== */

import {
  api,
  ApiError,
  icon,
  escapeHtml,
  formatMoney,
  formatNumber,
  formatCompact,
  formatTokens,
  formatPercent,
  formatDateTime,
  formatTime,
  formatClock,
  relativeTime,
  renderAvatar,
  toast,
  openModal,
  buildQuery,
  downloadFile,
  setGlobalLoading,
} from './core.js';

import {
  StackedBarChart,
  miniBars,
  trendHasData,
  formatMetricValue,
  seriesColor,
} from './charts.js';
import { BRAND } from './brand.js';

/* --------------------------------------------------------------------------
 * Constants
 * ------------------------------------------------------------------------ */
const AUTO_REFRESH_MS = 60000;
const AUTO_PREF_KEY = 'myapi.dashboard.autoRefresh';
const QUOTA_TIMEOUT_MS = 8000;

const METRIC_OPTIONS = [
  ['spend', '消费'],
  ['calls', '调用'],
  ['tokens', 'Tokens'],
];
const DIMENSION_OPTIONS = [
  ['employee', '成员'],
  ['channel', '渠道'],
  ['model', '模型'],
];
const METRIC_TITLE = { spend: '消费趋势', calls: '调用趋势', tokens: 'Tokens 趋势' };
const METRIC_LABEL = { spend: '消费', calls: '调用', tokens: 'Tokens' };
const DIM_LABEL = { employee: '成员', channel: '渠道', model: '模型' };
const PRESET_LABELS = { today: '今日', yesterday: '昨日', '7d': '近 7 天', '30d': '近 30 天', month: '本月', last_month: '上月', custom: '自定义' };
const KNOWN_RANGE_PRESETS = ['today', 'yesterday', '7d', '30d', 'month', 'last_month'];
const STATUS_LABELS = { all: '全部', normal: '正常', inactive: '未活跃' };
const FILTER_LABELS = { range: '时间维度', employee: '成员', token: 'API Key', 'export-members': '导出成员用量' };

/* --------------------------------------------------------------------------
 * Module state (dashboard + standalone drawer)
 * ------------------------------------------------------------------------ */
const state = {
  ctx: null,
  root: null,
  els: {},
  destroyed: false,
  initialized: false,

  // filters
  preset: '30d',
  start: null,
  end: null,
  employeeId: null,
  tokenId: null,

  // data
  data: null,
  health: null,
  healthError: false,
  healthLoading: false,
  // channel quota card (loaded independently from /api/admin/channel-quotas)
  quotaStatus: 'idle',
  quotaItems: [],
  quotaUpdatedAt: 0,
  quotaGeneratedAt: 0,
  quotaError: '',
  quotaSeq: 0,
  quotaAbort: null,

  // view state
  metric: 'spend',
  dimension: 'employee',
  search: '',
  statusFilter: 'all',
  showAll: false,
  loading: true,
  refreshing: false,
  viewError: null,
  refreshError: null,
  lastUpdatedAt: 0,
  lastAttemptAt: 0,
  exporting: false,
  exportingMembers: false,
  autoRefresh: true,

  // request handling
  loadSeq: 0,
  loadAbort: null,
  autoTimer: null,
  resizeRaf: 0,
  abort: null,
};

let mainChart = null;
let activePopover = null;

const drawerState = {
  open: false,
  employeeId: null,
  fallback: null,
  data: null,
  loading: false,
  error: null,
  start: null,
  end: null,
  seq: 0,
  abort: null,
  chart: null,
  layer: null,
  panel: null,
  previousFocus: null,
  keyHandler: null,
  routeHandler: null,
  closeTimer: null,
};

/* --------------------------------------------------------------------------
 * Tiny helpers
 * ------------------------------------------------------------------------ */
const pad2 = (n) => String(n).padStart(2, '0');

function parseDateParts(str) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(str || ''));
  if (!m) return null;
  return { y: Number(m[1]), m: Number(m[2]), d: Number(m[3]) };
}
function dateToUtcMs(str) {
  const p = parseDateParts(str);
  if (!p) return null;
  return Date.UTC(p.y, p.m - 1, p.d);
}
function addDaysStr(str, delta) {
  const ms = dateToUtcMs(str);
  if (ms === null) return str;
  const d = new Date(ms + delta * 86400000);
  return `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())}`;
}
function daysInRange(start, end) {
  const a = dateToUtcMs(start);
  const b = dateToUtcMs(end);
  if (a === null || b === null) return null;
  return Math.round((b - a) / 86400000) + 1;
}
function shortDate(str) {
  const p = parseDateParts(str);
  return p ? `${pad2(p.m)}/${pad2(p.d)}` : String(str || '');
}
/** Today in the server's timezone (derived from generated_at + timezone_offset when available). */
function todayStr() {
  const data = state.data;
  // `summary.today` is always the real local today even when the selected range
  // is yesterday (or any other range), so it is the safest anchor for presets.
  const serverToday = data && data.summary && data.summary.today && data.summary.today.date;
  if (typeof serverToday === 'string' && parseDateParts(serverToday)) return serverToday;
  if (data && data.generated_at && Number.isFinite(Number(data.timezone_offset))) {
    const d = new Date((Number(data.generated_at) + Number(data.timezone_offset) * 3600) * 1000);
    return `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())}`;
  }
  const now = new Date();
  return `${now.getFullYear()}-${pad2(now.getMonth() + 1)}-${pad2(now.getDate())}`;
}
function presetDates(preset) {
  const today = todayStr();
  if (preset === 'today') return { start: today, end: today };
  if (preset === 'yesterday') {
    const y = addDaysStr(today, -1);
    return { start: y, end: y };
  }
  if (preset === '7d') return { start: addDaysStr(today, -6), end: today };
  if (preset === 'last_month') {
    const p = parseDateParts(today);
    if (p) {
      // Previous calendar month: 1st through its last day (handles Jan -> Dec of prior year).
      const prevLastMs = Date.UTC(p.y, p.m - 1, 0);
      const d = new Date(prevLastMs);
      const py = d.getUTCFullYear();
      const pm = d.getUTCMonth() + 1;
      return { start: `${py}-${pad2(pm)}-01`, end: `${py}-${pad2(pm)}-${pad2(d.getUTCDate())}` };
    }
  }
  if (preset === 'month') {
    const p = parseDateParts(today);
    return { start: `${p.y}-${pad2(p.m)}-01`, end: today };
  }
  return { start: addDaysStr(today, -29), end: today };
}
/** True when a payload range is a single local day (hourly buckets). */
function rangeIsHourly(range) {
  return !!(range && range.granularity === 'hour');
}
function isHourlyMode() {
  return rangeIsHourly(state.data && state.data.range);
}
/** Number of active buckets: hours for a single day, days otherwise. */
function activeCountOf(obj) {
  if (!obj) return 0;
  const raw = obj.active_buckets != null ? obj.active_buckets : obj.active_days;
  const n = Number(raw);
  return Number.isFinite(n) ? n : 0;
}
/** Caption for "active" counts: hours on a single day, days on multi-day ranges. */
function activeCaption(obj, hourly) {
  const n = activeCountOf(obj);
  if (hourly) return n > 0 ? `活跃 ${formatNumber(n)} 小时` : '暂无活跃时段';
  return n > 0 ? `活跃 ${formatNumber(n)} 天` : '暂无活跃';
}
function validateCustomRange(start, end, today) {
  const s = parseDateParts(start);
  const e = parseDateParts(end);
  if (!start || !end || !s || !e) return '请选择开始日期和结束日期';
  if (start > end) return '开始日期不能晚于结束日期';
  const days = daysInRange(start, end);
  if (days === null || days < 1) return '日期范围无效，请重新选择';
  if (days > 92) return '时间范围最多支持 92 天，请缩短后重试';
  if (today && end > today) return '结束日期不能晚于今天';
  return '';
}
function rangeLabel() {
  if (state.preset === 'custom') {
    if (state.start && state.end) return `${shortDate(state.start)} – ${shortDate(state.end)}`;
    return '自定义';
  }
  return PRESET_LABELS[state.preset] || '近 30 天';
}

// The employee drawer must describe the range of the data it actually loaded.
// `state.preset` is the dashboard filter and survives route changes, so it must
// not be used for the drawer: when the drawer is opened from the Employees page
// (after the dashboard was destroyed) the API uses the drawer's own start/end
// (or its 30-day default). Derive the label from `data.range` returned by the
// usage endpoint so the caption, chart, breakdown and footer always agree.
function drawerRangeLabel(data) {
  const range = (data && data.range) || {};
  if (!range.start || !range.end) return '所选区间';
  const preset = String(range.preset || '');
  if (preset !== 'custom' && PRESET_LABELS[preset]) return PRESET_LABELS[preset];
  if (preset === 'custom') return `${shortDate(range.start)} – ${shortDate(range.end)}`;
  return `${shortDate(range.start)} – ${shortDate(range.end)}`;
}
function isFilterActive() {
  return state.preset !== '30d' || state.employeeId != null || state.tokenId != null;
}
function readAutoPref() {
  try {
    const raw = localStorage.getItem(AUTO_PREF_KEY);
    return raw === null ? true : raw !== '0';
  } catch {
    return true;
  }
}
function formatMs(ms) {
  const n = Number(ms);
  if (!Number.isFinite(n) || n < 0) return '—';
  if (n < 1000) return `${Math.round(n)} ms`;
  return `${(n / 1000).toFixed(n >= 10000 ? 1 : 2)} s`;
}
function formatUptime(seconds) {
  const s = Math.max(0, Number(seconds) || 0);
  if (s < 60) return `${Math.floor(s)} 秒`;
  if (s < 3600) return `${Math.floor(s / 60)} 分钟`;
  if (s < 86400) return `${Math.floor(s / 3600)} 小时 ${Math.floor((s % 3600) / 60)} 分`;
  return `${Math.floor(s / 86400)} 天 ${Math.floor((s % 86400) / 3600)} 小时`;
}
function navigateTo(hash) {
  const target = String(hash || '').startsWith('#') ? String(hash) : `#/${String(hash || '').replace(/^\/+/, '')}`;
  const nav = (state.ctx && typeof state.ctx.navigate === 'function' && state.ctx.navigate) || (window.MyAPI && window.MyAPI.navigate);
  if (typeof nav === 'function') nav(target);
  else window.location.hash = target;
}
function findEmployee(id) {
  const num = Number(id);
  if (!Number.isFinite(num)) return null;
  const fromData = (state.data && Array.isArray(state.data.employees) ? state.data.employees : []).find((e) => Number(e.id) === num);
  if (fromData) return fromData;
  const fromFilters = (state.data && state.data.filters && Array.isArray(state.data.filters.employees) ? state.data.filters.employees : []).find((e) => Number(e.id) === num);
  return fromFilters || null;
}
function employeeName(emp) {
  if (!emp) return '未命名成员';
  return String(emp.display_name || emp.name || emp.username || `成员 #${emp.id}`);
}
function employeeCategory(emp) {
  if (Number(emp.period_calls) > 0 || Number(emp.today_calls) > 0) return 'normal';
  return 'inactive';
}

/* --------------------------------------------------------------------------
 * Layout
 * ------------------------------------------------------------------------ */
function filterPillHTML(kind, label, value) {
  return `<button type="button" class="filter-pill" data-filter="${kind}" aria-haspopup="dialog" aria-expanded="false" title="${escapeHtml(label)}：${escapeHtml(value)}">
    <span class="filter-pill-label">${escapeHtml(label)}</span>
    <span class="filter-pill-divider" aria-hidden="true"></span>
    <span class="filter-pill-value">${escapeHtml(value)}</span>
    ${icon('chevron-down', 14)}
  </button>`;
}

function layoutHTML() {
  return `<div class="dash" id="dash">
    <header class="page-head dash-head">
      <div class="page-head-main">
        <h1 class="page-title">数据总览</h1>
        <p class="page-sub">查看团队 API 用量、费用与渠道运行状态</p>
      </div>
      <div class="head-tools">
        <span class="updated-at" id="updated-at" title="每 60 秒自动刷新；页面隐藏时暂停">加载中…</span>
        <button type="button" class="auto-toggle is-on" id="auto-toggle" data-action="toggle-auto" role="switch" aria-checked="true" aria-label="自动刷新（每 60 秒）" title="每 60 秒自动刷新；页面隐藏时暂停">
          <span class="auto-toggle-label">自动刷新</span>
          <span class="auto-toggle-track" aria-hidden="true"><span class="auto-toggle-thumb"></span></span>
        </button>
        <button type="button" class="icon-btn refresh-btn" id="refresh-btn" data-action="refresh" aria-label="刷新数据" title="刷新数据">${icon('refresh', 17)}</button>
      </div>
    </header>

    <div class="dash-toolbar">
      <div class="filter-bar" id="filter-bar" role="group" aria-label="筛选条件">
        ${filterPillHTML('range', '时间维度', '近 30 天')}
        ${filterPillHTML('employee', '成员', '全部')}
        ${filterPillHTML('token', 'API Key', '全部')}
        <button type="button" class="filter-reset" id="filter-reset" data-action="reset-filters" hidden>${icon('rotate', 13)}<span>重置</span></button>
      </div>
      <div class="toolbar-end">
        <button type="button" class="btn btn-white export-btn" id="export-btn" data-action="export" aria-label="导出当前筛选条件下的用量 CSV">
          <span class="export-icon" aria-hidden="true">${icon('download', 16)}</span>
          <span class="export-label">导出</span>
        </button>
      </div>
    </div>

    <div class="dash-notice" id="dash-notice" role="alert" hidden></div>
    <div class="dash-content" id="dash-content"></div>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Content: KPI cards
 * ------------------------------------------------------------------------ */
function deltaChip(pct, cur, prev) {
  const n = (pct === null || pct === undefined || pct === '') ? NaN : Number(pct);
  if (!Number.isFinite(n)) {
    if ((Number(prev) || 0) === 0 && (Number(cur) || 0) > 0) {
      return `<span class="delta-chip is-up">${icon('trend-up', 13)}<span>新增</span></span>`;
    }
    return `<span class="delta-chip is-flat">${icon('more', 13)}<span>持平</span></span>`;
  }
  if (Math.abs(n) < 0.05) return `<span class="delta-chip is-flat">${icon('more', 13)}<span>持平</span></span>`;
  const up = n > 0;
  const exact = `${up ? '+' : ''}${formatPercent(n, 1)}`;
  // Extreme swings usually mean the previous period had almost no usage; avoid a
  // six-digit percentage overflowing the card. The exact figure stays in the tooltip.
  if (Math.abs(n) >= 1000) {
    return `<span class="delta-chip ${up ? 'is-up' : 'is-down'}" title="较上期 ${escapeHtml(exact)}（上期基数较低）">${icon(up ? 'trend-up' : 'trend-down', 13)}<span>${up ? '>999%' : '<-999%'}</span></span>`;
  }
  return `<span class="delta-chip ${up ? 'is-up' : 'is-down'}" title="较上期 ${up ? '+' : ''}${escapeHtml(formatPercent(n, 1))}">${icon(up ? 'trend-up' : 'trend-down', 13)}<span>${up ? '+' : ''}${escapeHtml(formatPercent(n, 1))}</span></span>`;
}

function kpiValueRow(value, unit, compact = '') {
  const compactAttr = compact ? ` data-compact="${escapeHtml(compact)}"` : '';
  const unitHtml = unit ? `<span class="kpi-unit">${escapeHtml(unit)}</span>` : '';
  return `<div class="kpi-value-row" data-fit-row><span class="kpi-value" data-fit data-full="${escapeHtml(value)}"${compactAttr} title="${escapeHtml(value)}">${escapeHtml(value)}</span>${unitHtml}</div>`;
}

function kpiDeltaRow(pct, cur, prev, prevText) {
  const prevNum = Number(prev) || 0;
  const curNum = Number(cur) || 0;
  if (prevNum === 0) {
    // No usage in the previous period: avoid awkward "+∞ / 上期 ¥0.00" copy.
    return `<div class="kpi-delta-row">${deltaChip(pct, cur, prev)}<span class="kpi-dot" aria-hidden="true">·</span><span class="kpi-prev">${curNum > 0 ? '上期暂无用量' : '暂无环比数据'}</span></div>`;
  }
  return `<div class="kpi-delta-row"><span class="kpi-delta-label">环比</span>${deltaChip(pct, cur, prev)}<span class="kpi-dot" aria-hidden="true">·</span><span class="kpi-prev">上期 ${escapeHtml(prevText)}</span></div>`;
}

/* --------------------------------------------------------------------------
 * Channel quota KPI card — fetched asynchronously so a slow/failed quota probe
 * never blocks the rest of the dashboard.
 * ------------------------------------------------------------------------ */
function quotaHasData(item) {
  return !!item && item.available !== false && !!item.kind && item.kind !== 'none';
}
function quotaHeadline(item) {
  const name = String((item && item.name) || '未知渠道');
  if (!quotaHasData(item)) return `${name} 暂无`;
  const display = String(item.display || '').trim();
  if (!display) return `${name} 暂无`;
  if (item.kind === 'balance') return `${name} 余额 ${display}`;
  if (item.kind === 'weekly_percent') {
    const remaining = Number(item.remaining_percent);
    if (Number.isFinite(remaining)) {
      return `${name} 剩余额度 ${formatNumber(remaining, Number.isInteger(remaining) ? 0 : 1)}%`;
    }
  }
  return `${name} ${display}`;
}
function quotaUpdatedText(ts) {
  if (!ts) return '';
  const text = formatTime(ts);
  return text && text !== '—' ? `更新于 ${text}` : '';
}
function quotaItemTitle(item) {
  if (!item) return '';
  const parts = [quotaHeadline(item)];
  if (item.detail) parts.push(String(item.detail));
  const updated = quotaUpdatedText(item.fetched_at || state.quotaGeneratedAt || state.quotaUpdatedAt);
  if (updated) parts.push(updated);
  return parts.join(' · ');
}
function quotaEnabledItems() {
  const items = Array.isArray(state.quotaItems) ? state.quotaItems : [];
  // The API returns priority DESC; filtering keeps that order.
  return items.filter((it) => it && Number(it.status) === 1);
}

function channelQuotaInnerHTML() {
  const status = state.quotaStatus;
  const loading = status === 'loading' || status === 'idle';
  const failed = status === 'error';
  const items = loading || failed ? [] : quotaEnabledItems();
  const primary = items[0] || null;
  const secondary = items[1] || null;
  let primaryText = '暂无';
  let secondaryText = '暂无其他渠道';
  let footText = '';
  let primaryTitle = '';
  let secondaryTitle = '';
  if (loading) {
    primaryText = '查询中…';
    secondaryText = '正在获取剩余额度';
    footText = '请稍候';
    primaryTitle = '正在查询剩余额度…';
  } else if (failed) {
    primaryText = '暂无';
    secondaryText = '剩余额度查询失败，可刷新重试';
    footText = '剩余额度查询失败';
    primaryTitle = `剩余额度查询失败${state.quotaError ? `：${state.quotaError}` : ''}`;
  } else {
    footText = quotaUpdatedText(state.quotaUpdatedAt) || '剩余额度已更新';
    if (!primary) {
      primaryTitle = '当前没有启用的渠道';
    } else {
      primaryText = quotaHeadline(primary);
      primaryTitle = quotaItemTitle(primary);
      if (secondary) {
        secondaryText = quotaHeadline(secondary);
        secondaryTitle = quotaItemTitle(secondary);
      } else {
        secondaryTitle = '没有其他启用的渠道';
      }
    }
  }
  const muted = loading || failed;
  return `<div class="kpi-top">
      <span class="kpi-label">剩余额度</span>
      <span class="kpi-icon tone-blue" aria-hidden="true">${icon('wallet', 16)}</span>
    </div>
    <div class="kpi-quota-primary${muted ? ' is-muted' : ''}" title="${escapeHtml(primaryTitle)}">${escapeHtml(primaryText)}</div>
    <div class="kpi-quota-secondary${muted || !secondary ? ' is-muted' : ''}" title="${escapeHtml(secondaryTitle)}">${escapeHtml(secondaryText)}</div>
    <div class="kpi-quota-foot">${escapeHtml(footText)}</div>`;
}

function channelQuotaCardHTML() {
  return `<article class="kpi-card kpi-quota" id="kpi-channel-quota" aria-label="剩余额度" title="${escapeHtml(channelQuotaCardTitle())}">${channelQuotaInnerHTML()}</article>`;
}

function channelQuotaCardTitle() {
  const status = state.quotaStatus;
  if (status === 'loading' || status === 'idle') return '正在查询剩余额度…';
  if (status === 'error') return `剩余额度查询失败${state.quotaError ? `：${state.quotaError}` : ''}`;
  const titles = quotaEnabledItems().slice(0, 2).map(quotaItemTitle).filter(Boolean);
  return titles.length ? titles.join(' ｜ ') : '当前没有启用的渠道';
}

function renderChannelQuotaCard() {
  if (!state.root) return;
  const card = state.root.querySelector('#kpi-channel-quota');
  if (!card) return;
  card.setAttribute('title', channelQuotaCardTitle());
  card.innerHTML = channelQuotaInnerHTML();
}

function kpiGridHTML(data) {
  const s = data.summary || {};
  return `<section class="kpi-grid" aria-label="核心指标">
    <article class="kpi-card kpi-spend">
      <div class="kpi-top">
        <span class="kpi-label">消费金额</span>
        <span class="kpi-icon tone-blue" aria-hidden="true">${icon('coins', 16)}</span>
      </div>
      ${kpiValueRow(formatMoney(s.spend, 2), 'CNY')}
      <div class="kpi-foot">
        ${kpiDeltaRow(s.spend_delta_pct, s.spend, s.prev_spend, formatMoney(s.prev_spend, 2))}
      </div>
    </article>
    <article class="kpi-card kpi-calls">
      <div class="kpi-top">
        <span class="kpi-label">调用次数</span>
        <span class="kpi-icon tone-violet" aria-hidden="true">${icon('activity', 16)}</span>
      </div>
      ${kpiValueRow(formatNumber(s.calls), '次')}
      <div class="kpi-foot">
        ${kpiDeltaRow(s.calls_delta_pct, s.calls, s.prev_calls, `${formatNumber(s.prev_calls)} 次`)}
        <div class="kpi-subline"><span class="kpi-sub-dot is-success" aria-hidden="true"></span>成功率 ${escapeHtml(formatPercent(s.success_rate, 2))}<span class="kpi-sep" aria-hidden="true">·</span>失败 ${escapeHtml(formatNumber(s.failed_calls))} 次</div>
      </div>
    </article>
    <article class="kpi-card kpi-tokens">
      <div class="kpi-top">
        <span class="kpi-label">Tokens</span>
        <span class="kpi-icon tone-cyan" aria-hidden="true">${icon('cpu', 16)}</span>
      </div>
      ${kpiValueRow(formatNumber(s.tokens), '', formatCompact(s.tokens, 2))}
      <div class="kpi-foot">
        ${kpiDeltaRow(s.tokens_delta_pct, s.tokens, s.prev_tokens, formatTokens(s.prev_tokens))}
        <div class="kpi-subline kpi-breakdown" title="输入 ${escapeHtml(formatNumber(s.prompt_tokens))} · 输出 ${escapeHtml(formatNumber(s.completion_tokens))} · 缓存读取 ${escapeHtml(formatNumber(s.cache_read_tokens))}">输入 ${escapeHtml(formatTokens(s.prompt_tokens))}<span class="kpi-sep" aria-hidden="true">·</span>输出 ${escapeHtml(formatTokens(s.completion_tokens))}<span class="kpi-sep" aria-hidden="true">·</span>缓存 ${escapeHtml(formatTokens(s.cache_read_tokens))}</div>
      </div>
    </article>
    ${channelQuotaCardHTML()}
  </section>`;
}

/* --------------------------------------------------------------------------
 * Content: attention strip
 * ------------------------------------------------------------------------ */
function isChannelAttention(item) {
  if (!item || !(item.title || item.message)) return false;
  const type = String(item.type || '');
  if (type.startsWith('budget')) return false;
  if (type === 'channel') return true;
  const hasEmployee = item.employee_id !== undefined && item.employee_id !== null;
  return !hasEmployee;
}

function attentionHTML(items) {
  // Budget reminders are owned by the budget management page now; this strip
  // only surfaces channel-related alerts (e.g. an auto-banned channel).
  const list = (Array.isArray(items) ? items : []).filter(isChannelAttention);
  if (!list.length) {
    return `<div class="attention-bar is-clear" role="status">
      <span class="attention-clear-icon" aria-hidden="true">${icon('check-circle', 16)}</span>
      <span class="attention-clear-text">当前范围内暂无渠道预警</span>
      <span class="attention-clear-sub">渠道状态正常</span>
    </div>`;
  }
  const hasDanger = list.some((item) => item.severity === 'danger');
  const tone = hasDanger ? 'danger' : (list.some((item) => item.severity === 'warning') ? 'warning' : 'info');
  const rows = list.map((item) => {
    const severity = ['danger', 'warning', 'info'].includes(item.severity) ? item.severity : 'warning';
    const isChannel = item.channel_id !== undefined && item.channel_id !== null;
    const clickable = isChannel;
    const iconName = isChannel ? 'route' : 'flag';
    const title = String(item.title || '需要关注');
    const message = String(item.message || '');
    const inner = `<span class="attn-icon" aria-hidden="true">${icon(iconName, 15)}</span>
      <span class="attn-text"><span class="attn-title">${escapeHtml(title)}</span>${message ? `<span class="attn-msg" title="${escapeHtml(message)}">${escapeHtml(message)}</span>` : ''}</span>
      ${clickable ? `<span class="attn-arrow" aria-hidden="true">${icon('chevron-right', 14)}</span>` : ''}`;
    if (clickable) {
      return `<button type="button" class="attention-item is-${severity}" data-attn-type="channel" data-channel-id="${escapeHtml(String(item.channel_id))}" title="前往渠道管理">${inner}</button>`;
    }
    return `<div class="attention-item is-${severity}">${inner}</div>`;
  }).join('');
  return `<section class="attention-bar tone-${tone}" aria-label="需要关注 ${list.length} 项">
    <div class="attention-lead">
      <span class="attention-lead-icon" aria-hidden="true">${icon('flag', 15)}</span>
      <span class="attention-lead-text">需要关注</span>
      <span class="attention-count">${list.length}</span>
    </div>
    <div class="attention-list" tabindex="-1">${rows}</div>
  </section>`;
}

/* --------------------------------------------------------------------------
 * Content: chart card shell + chart/legend updates
 * ------------------------------------------------------------------------ */
function segHTML(id, label, items, dataAttr, current) {
  return `<div class="segmented" id="${id}" role="group" aria-label="${escapeHtml(label)}">
    <span class="seg-thumb" aria-hidden="true"></span>
    ${items.map(([value, text]) => `<button type="button" class="seg-btn${value === current ? ' is-active' : ''}" data-${dataAttr}="${value}" aria-pressed="${value === current ? 'true' : 'false'}" tabindex="${value === current ? '0' : '-1'}">${escapeHtml(text)}</button>`).join('')}
  </div>`;
}

function chartCardHTML() {
  return `<section class="card chart-card" aria-labelledby="chart-title">
    <div class="chart-head">
      <div class="chart-head-main">
        <div class="chart-title-row">
          <h2 class="chart-title" id="chart-title">消费趋势</h2>
          <span class="chart-total" title="当前筛选与指标下的合计"><span class="chart-total-label">合计</span><span class="chart-total-value" id="chart-total">—</span></span>
        </div>
        <p class="chart-sub" id="chart-sub">按成员堆叠 · 近 30 天</p>
      </div>
      <div class="chart-controls">
        ${segHTML('metric-seg', '指标', METRIC_OPTIONS, 'metric', state.metric)}
        ${segHTML('dim-seg', '拆分维度', DIMENSION_OPTIONS, 'dimension', state.dimension)}
      </div>
    </div>
    <div class="chart-body">
      <div class="chart-host" id="chart-host"></div>
      <div class="chart-empty" id="chart-empty" hidden></div>
    </div>
    <div class="chart-legend" id="chart-legend" role="list" aria-label="图例"></div>
    <p class="chart-hint" id="chart-hint">${icon('info', 12)}<span>悬停柱体查看每日明细；聚焦图表后可用方向键切换日期</span></p>
  </section>`;
}

function sumTrendTotal(trend, metric) {
  if (!trend) return 0;
  let total = 0;
  let fromSeries = true;
  for (const s of (trend.series || [])) {
    const v = s && s.total ? Number(s.total[metric]) : NaN;
    if (Number.isFinite(v)) total += v;
    else { fromSeries = false; break; }
  }
  if (fromSeries && (trend.series || []).length) return total;
  return (trend.buckets || []).reduce((sum, b) => sum + (Number(b && b.total && b.total[metric]) || 0), 0);
}

function chartEmptyHTML() {
  const hourly = isHourlyMode();
  const active = isFilterActive();
  const desc = hourly
    ? (active
      ? '当前按小时统计；请调整时间范围或成员筛选，或清除当前筛选条件'
      : '所选单日按小时统计，当前筛选下暂无该指标的记录，可刷新数据或切换指标查看')
    : (active
      ? '请调整时间范围或成员筛选，或清除当前筛选条件'
      : '当前时间范围内暂无该指标的记录，可刷新数据或切换指标查看');
  return `<div class="chart-empty-inner">
    <span class="chart-empty-icon" aria-hidden="true">${icon('overview', 22)}</span>
    <div class="chart-empty-title">${hourly ? '所选时段暂无用量' : '所选条件下暂无用量'}</div>
    <p class="chart-empty-desc">${escapeHtml(desc)}</p>
    <div class="chart-empty-actions">
      ${active
        ? `<button type="button" class="btn btn-outline btn-sm" data-action="clear-filters">${icon('rotate', 14)}清除筛选</button>`
        : `<button type="button" class="btn btn-outline btn-sm" data-action="refresh">${icon('refresh', 14)}刷新数据</button>`}
    </div>
  </div>`;
}

function positionSegThumbs() {
  if (!state.root) return;
  state.root.querySelectorAll('.segmented').forEach((seg) => {
    const thumb = seg.querySelector('.seg-thumb');
    const activeBtn = seg.querySelector('.seg-btn.is-active');
    if (!thumb || !activeBtn) return;
    const segRect = seg.getBoundingClientRect();
    const btnRect = activeBtn.getBoundingClientRect();
    if (!segRect.width || !btnRect.width) return;
    const left = btnRect.left - (segRect.left + seg.clientLeft);
    thumb.style.width = `${btnRect.width}px`;
    thumb.style.transform = `translateX(${left}px)`;
    thumb.classList.add('is-ready');
  });
}

/* --------------------------------------------------------------------------
 * "其他" detail (v1.5.1)
 *
 * Top 7 + other is an aggregation, not a truncation error.  The legend shows
 * how many entities are folded in; clicking it (or Enter/Space) opens the
 * per-entity breakdown returned by the backend in series[].children.
 * ------------------------------------------------------------------------ */
function otherCountUnit() {
  if (state.dimension === 'channel') return '个渠道';
  if (state.dimension === 'model') return '个模型';
  return '人';
}

function otherCountLongUnit() {
  if (state.dimension === 'channel') return '个渠道';
  if (state.dimension === 'model') return '个模型';
  return '位成员';
}

function isOtherSeries(s) {
  return !!s && (s.is_other === true || String(s.key) === 'other');
}

function seriesChildren(s) {
  return s && Array.isArray(s.children) ? s.children : [];
}

function displaySeriesLabel(s) {
  const raw = String((s && (s.label || s.key)) || '');
  if (!isOtherSeries(s)) return raw;
  const n = Number(s.count);
  if (!Number.isFinite(n) || n <= 0) return raw || '其他';
  return `${raw || '其他'}（${formatNumber(n)} ${otherCountUnit()}）`;
}

/** Presentation copy of a trend: the chart tooltip/aria also says "其他（19 人）". */
function chartTrendWithLabels(trend) {
  const series = Array.isArray(trend && trend.series) ? trend.series : [];
  return {
    ...(trend || {}),
    series: series.map((s) => (isOtherSeries(s) && seriesChildren(s).length
      ? { ...s, label: displaySeriesLabel(s) }
      : s)),
  };
}

function openOtherDetail(series, trend) {
  if (!series) return;
  const children = seriesChildren(series).slice();
  const metric = state.metric;
  const metricText = METRIC_LABEL[metric] || '消费';
  const dim = state.dimension;
  const dimText = DIM_LABEL[dim] || '成员';
  const unitLong = otherCountLongUnit();
  const count = Number.isFinite(Number(series.count)) ? Number(series.count) : children.length;
  const num = (item, key) => Number(item && item.total && item.total[key]) || 0;
  children.sort((a, b) => (num(b, metric) - num(a, metric)) || (num(b, 'spend') - num(a, 'spend'))
    || String(a.label || '').localeCompare(String(b.label || ''), 'zh-Hans-CN'));
  const otherValue = num(series, metric);
  const allValue = sumTrendTotal(trend, metric);
  const shareAll = allValue > 0 ? (otherValue / allValue) * 100 : 0;
  const rows = children.map((item) => {
    const value = num(item, metric);
    const shareOther = otherValue > 0 ? (value / otherValue) * 100 : 0;
    const cls = (key) => (metric === key ? ' class="is-current"' : '');
    return `<tr>
      <td class="other-col-name"><span class="other-name-wrap"><span class="other-dot" aria-hidden="true"></span><span>${escapeHtml(String(item.label || item.key || '—'))}</span></span></td>
      <td${cls('spend')}>${escapeHtml(formatMetricValue(num(item, 'spend'), 'spend'))}</td>
      <td${cls('calls')}>${escapeHtml(formatMetricValue(num(item, 'calls'), 'calls'))}</td>
      <td${cls('tokens')}>${escapeHtml(formatMetricValue(num(item, 'tokens'), 'tokens'))}</td>
      <td class="other-col-share">${escapeHtml(formatPercent(shareOther, 1))}</td>
    </tr>`;
  }).join('');
  const content = `<div class="other-detail">
    <div class="other-detail-summary">
      <div class="other-detail-stat"><span class="other-detail-label">合并对象</span><b>${escapeHtml(formatNumber(count))} ${escapeHtml(unitLong)}</b></div>
      <div class="other-detail-stat"><span class="other-detail-label">合计${escapeHtml(metricText)}</span><b>${escapeHtml(formatMetricValue(otherValue, metric))}</b></div>
      <div class="other-detail-stat"><span class="other-detail-label">占全部${escapeHtml(metricText)}</span><b>${escapeHtml(formatPercent(shareAll, 1))}</b></div>
    </div>
    <p class="other-detail-note">${icon('info', 14)}<span>图表最多单列前 7 项；其余 ${escapeHtml(formatNumber(count))} ${escapeHtml(unitLong)}合并为「其他」，按下表${escapeHtml(metricText)}从高到低排列，占比为占「其他」合计的比例</span></p>
    ${children.length
      ? `<div class="other-detail-table-wrap"><table class="other-detail-table" aria-label="其他${escapeHtml(dimText)}明细">
          <thead><tr><th scope="col">${escapeHtml(dimText)}</th><th scope="col"${metric === 'spend' ? ' class="is-current"' : ''}>消费</th><th scope="col"${metric === 'calls' ? ' class="is-current"' : ''}>调用</th><th scope="col"${metric === 'tokens' ? ' class="is-current"' : ''}>Tokens</th><th scope="col">占其他</th></tr></thead>
          <tbody>${rows}</tbody>
        </table></div>`
      : '<div class="other-detail-empty">暂无明细数据</div>'}
  </div>`;
  openModal({
    title: `其他${dimText}明细`,
    subtitle: `共 ${formatNumber(count)} ${unitLong} · 按${metricText}排序`,
    size: 'md',
    content,
    footer: '<button type="button" class="btn btn-primary btn-sm" data-modal-close>关闭</button>',
  });
}

function renderLegend(legendEl, trend) {
  if (!legendEl) return;
  const metric = state.metric;
  const series = Array.isArray(trend.series) ? trend.series : [];
  legendEl.innerHTML = series.map((s, idx) => {
    const total = s.total && Number.isFinite(Number(s.total[metric])) ? Number(s.total[metric]) : 0;
    const color = seriesColor(s, idx);
    const other = isOtherSeries(s);
    const children = seriesChildren(s);
    const expandable = other && children.length > 0;
    const shownLabel = displaySeriesLabel(s);
    const count = Number.isFinite(Number(s.count)) ? Number(s.count) : children.length;
    const title = `${shownLabel} · ${formatMetricValue(total, metric)}${expandable ? `；含 ${formatNumber(count)} ${otherCountLongUnit()}，点击查看明细` : ''}`;
    return `<span class="legend-item${expandable ? ' is-other is-expandable' : ''}" role="listitem" data-series-key="${escapeHtml(String(s.key))}" title="${escapeHtml(title)}"${expandable ? ' tabindex="0" aria-haspopup="dialog" aria-label="查看其他明细"' : ''}>
      <span class="legend-dot" style="background:${color}" aria-hidden="true"></span>
      <span class="legend-label">${escapeHtml(shownLabel)}</span>
      <span class="legend-value">${escapeHtml(formatMetricValue(total, metric))}</span>
      ${expandable ? `<span class="legend-open" aria-hidden="true">${icon('chevron-down', 11)}</span>` : ''}
    </span>`;
  }).join('');
  legendEl.classList.remove('has-active');
  legendEl.querySelectorAll('.legend-item').forEach((item) => {
    const key = item.getAttribute('data-series-key');
    item.addEventListener('mouseenter', () => {
      legendEl.classList.add('has-active');
      legendEl.querySelectorAll('.legend-item').forEach((other) => other.classList.toggle('is-active', other === item));
      if (mainChart) mainChart.highlightSeries(key);
    });
    item.addEventListener('mouseleave', () => {
      legendEl.classList.remove('has-active');
      item.classList.remove('is-active');
      if (mainChart) mainChart.highlightSeries(null);
    });
    if (item.classList.contains('is-expandable')) {
      const source = series.find((s) => String(s.key) === key);
      const open = () => {
        legendEl.classList.remove('has-active');
        legendEl.querySelectorAll('.legend-item').forEach((other) => other.classList.remove('is-active'));
        if (mainChart) mainChart.highlightSeries(null);
        openOtherDetail(source, trend);
      };
      item.addEventListener('click', open);
      item.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); open(); }
      });
    }
  });
}

function updateChart({ animate = true } = {}) {
  if (!state.root || !state.data) return;
  const trend = (state.data.trends && state.data.trends[state.dimension]) || { series: [], buckets: [] };
  const hasData = trendHasData(trend, state.metric);
  const titleEl = state.root.querySelector('#chart-title');
  const totalEl = state.root.querySelector('#chart-total');
  const subEl = state.root.querySelector('#chart-sub');
  const host = state.root.querySelector('#chart-host');
  const emptyEl = state.root.querySelector('#chart-empty');
  const legendEl = state.root.querySelector('#chart-legend');
  const hintEl = state.root.querySelector('#chart-hint');
  if (titleEl) titleEl.textContent = METRIC_TITLE[state.metric] || '用量趋势';
  if (totalEl) totalEl.textContent = formatMetricValue(sumTrendTotal(trend, state.metric), state.metric);
  const hourly = isHourlyMode();
  if (subEl) subEl.textContent = `按${DIM_LABEL[state.dimension] || '成员'}堆叠 · ${rangeLabel()}${hourly ? ' · 按小时' : ''}`;
  if (hintEl) {
    hintEl.hidden = !hasData;
    const hintText = hintEl.querySelector('span');
    if (hintText) {
      const otherSeries = (trend.series || []).find((s) => isOtherSeries(s) && seriesChildren(s).length);
      const otherHint = otherSeries ? `；点击「其他」查看${DIM_LABEL[state.dimension] || '成员'}明细` : '';
      hintText.textContent = (hourly
        ? '悬停柱体查看每小时明细；聚焦图表后可用方向键切换小时'
        : '悬停柱体查看每日明细；聚焦图表后可用方向键切换日期') + otherHint;
    }
  }
  // Keep the segmented controls in sync with state on every update path
  // (click, keyboard, filter reload and full content re-render).
  state.root.querySelectorAll('#metric-seg .seg-btn').forEach((btn) => {
    const on = btn.dataset.metric === state.metric;
    btn.classList.toggle('is-active', on);
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    btn.tabIndex = on ? 0 : -1;
  });
  state.root.querySelectorAll('#dim-seg .seg-btn').forEach((btn) => {
    const on = btn.dataset.dimension === state.dimension;
    btn.classList.toggle('is-active', on);
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    btn.tabIndex = on ? 0 : -1;
  });
  if (!host || !legendEl) return;

  if (hasData) {
    host.hidden = false;
    if (emptyEl) emptyEl.hidden = true;
    if (mainChart) mainChart.setData(chartTrendWithLabels(trend), { metric: state.metric, animate });
    legendEl.hidden = false;
    renderLegend(legendEl, trend);
  } else {
    host.hidden = true;
    if (mainChart) mainChart.clear();
    legendEl.hidden = true;
    legendEl.innerHTML = '';
    if (emptyEl) {
      emptyEl.hidden = false;
      emptyEl.innerHTML = chartEmptyHTML();
    }
  }
  positionSegThumbs();
}

function destroyMainChart() {
  if (mainChart) {
    try { mainChart.destroy(); } catch { /* noop */ }
    mainChart = null;
  }
}

function mountMainChart(animateChart) {
  destroyMainChart();
  if (!state.root) return;
  const host = state.root.querySelector('#chart-host');
  if (!host) return;
  mainChart = new StackedBarChart(host, { metric: state.metric, compact: false });
  updateChart({ animate: animateChart !== false });
}

/* --------------------------------------------------------------------------
 * Content: employees table
 * ------------------------------------------------------------------------ */
function employeesCardHTML() {
  return `<section class="card emp-card" aria-labelledby="emp-title">
    <div class="emp-head">
      <div class="emp-head-main">
        <div class="emp-title-row">
          <h2 class="section-title" id="emp-title">成员用量</h2>
          <span class="emp-range-chip">${escapeHtml(rangeLabel())}</span>
        </div>
        <p class="section-sub">按周期消费排序 · 仅统计当前时间范围</p>
      </div>
      <div class="emp-tools">
        <div class="search-field emp-search">
          <label class="sr-only" for="emp-search">搜索成员（姓名、用户名或 API Key）</label>
          ${icon('search', 15)}
          <input type="search" class="input" id="emp-search" placeholder="搜索姓名、用户名或 API Key" autocomplete="off" spellcheck="false" value="${escapeHtml(state.search)}">
          <button type="button" class="search-clear" data-action="clear-search" aria-label="清空搜索" title="清空搜索" ${state.search ? '' : 'hidden'}>${icon('close', 13)}</button>
        </div>
        <button type="button" class="filter-pill filter-pill-sm${state.statusFilter !== 'all' ? ' is-set' : ''}" id="status-pill" data-filter="status" aria-haspopup="dialog" aria-expanded="false" title="按状态筛选成员">
          <span class="filter-pill-label">状态</span>
          <span class="filter-pill-divider" aria-hidden="true"></span>
          <span class="filter-pill-value">${escapeHtml(STATUS_LABELS[state.statusFilter] || '全部')}</span>
          ${icon('chevron-down', 14)}
        </button>
        <button type="button" class="filter-pill filter-pill-sm emp-export-btn" id="emp-export-btn" data-action="export-members" aria-haspopup="dialog" aria-expanded="false" title="导出当前时间范围的成员用量（Excel 或 PNG）">
          <span class="emp-export-ico" aria-hidden="true">${icon('download', 14)}</span>
          <span class="export-label">导出</span>
        </button>
        <a class="btn-link emp-all-link" href="#/employees">查看全部成员 ${icon('arrow-right', 14)}</a>
      </div>
    </div>
    <div class="emp-table-wrap" id="emp-table-wrap"></div>
    <div class="emp-foot" id="emp-foot"></div>
  </section>`;
}

function empBadges(emp) {
  let html = '';
  if (emp.is_admin) html += '<span class="emp-tag is-admin">管理员</span>';
  if (emp.deleted) html += '<span class="emp-tag is-off">已删除</span>';
  else if (Number(emp.status) === 2) html += '<span class="emp-tag is-off">已停用</span>';
  return html;
}

function rateClass(rate) {
  if (rate === null || rate === undefined || rate === '') return 'rate is-muted';
  const n = Number(rate);
  if (!Number.isFinite(n)) return 'rate is-muted';
  if (n < 90) return 'rate is-bad';
  if (n < 97) return 'rate is-warn';
  return 'rate';
}

function shareOf(emp, totalSpend) {
  if (!(totalSpend > 0)) return null;
  return (Number(emp.period_spend) || 0) / totalSpend * 100;
}

function sparkValsOf(emp) {
  if (!Array.isArray(emp.sparkline)) return [];
  const values = emp.sparkline.map((v) => Number(v) || 0);
  // Single-day sparklines carry all 24 hourly points; multi-day cards keep
  // showing the most recent 7 days.
  return isHourlyMode() ? values.slice(-24) : values.slice(-7);
}
function sparkTitleOf(emp) {
  const vals = sparkValsOf(emp);
  if (!vals.length) return '暂无走势数据';
  const max = Math.max(...vals);
  if (isHourlyMode()) return `${rangeLabel()} 24 小时消费走势（按小时） · 最高 ${formatMoney(max, 2)}`;
  return `近 ${vals.length} 日消费走势 · 最高 ${formatMoney(max, 2)}`;
}

function empRowHTML(emp, totalSpend) {
  const name = employeeName(emp);
  const share = shareOf(emp, totalSpend);
  const sparkVals = sparkValsOf(emp);
  const tokensTitle = `${formatNumber(emp.period_tokens)} tokens`;
  const lastTitle = emp.last_active_at ? formatDateTime(emp.last_active_at, { seconds: true }) : '暂无调用记录';
  return `<tr class="emp-row" tabindex="0" data-action="open-employee" data-employee-id="${escapeHtml(String(emp.id))}" aria-label="查看 ${escapeHtml(name)} 的用量详情">
    <td class="col-emp">
      <div class="emp-cell">
        <span class="emp-avatar">${renderAvatar(name, { size: 38 })}</span>
        <span class="emp-info">
          <span class="emp-name-line"><span class="emp-name">${escapeHtml(name)}</span>${empBadges(emp)}</span>
          <span class="emp-user">@${escapeHtml(emp.username || '')}</span>
        </span>
      </div>
    </td>
    <td class="col-spend">
      <div class="spend-cell">
        <span class="cell-strong">${escapeHtml(formatMoney(emp.period_spend, 2))}</span>
        <span class="cell-sub">${share === null ? '—' : `占 ${escapeHtml(formatPercent(share, 1))}`}</span>
      </div>
    </td>
    <td class="col-calls">
      <div class="spend-cell">
        <span class="cell-strong">${escapeHtml(formatNumber(emp.period_calls))}</span>
        <span class="cell-sub">今日 ${escapeHtml(formatNumber(emp.today_calls || 0))} 次</span>
      </div>
    </td>
    <td class="col-tokens"><span class="cell-strong" title="${escapeHtml(tokensTitle)}">${escapeHtml(formatTokens(emp.period_tokens))}</span></td>
    <td class="col-success"><span class="${rateClass(emp.success_rate)}">${escapeHtml(formatPercent(emp.success_rate, 1))}</span></td>
    <td class="col-last"><span class="last-active" title="${escapeHtml(lastTitle)}">${escapeHtml(relativeTime(emp.last_active_at))}</span></td>
    <td class="col-spark"><span class="spark-wrap" title="${escapeHtml(sparkTitleOf(emp))}" aria-hidden="true">${miniBars(sparkVals, { width: 58, height: 24 })}</span></td>
    <td class="col-arrow"><span class="row-arrow" aria-hidden="true">${icon('chevron-right', 16)}</span></td>
  </tr>`;
}

function empTableHTML(rows, totalSpend) {
  return `<div class="emp-table-scroll">
    <table class="emp-table" aria-label="成员用量列表">
      <thead>
        <tr>
          <th class="col-emp" scope="col">成员</th>
          <th class="col-spend" scope="col">周期消费</th>
          <th class="col-calls" scope="col">调用次数</th>
          <th class="col-tokens" scope="col">Tokens</th>
          <th class="col-success" scope="col">成功率</th>
          <th class="col-last" scope="col">最近活跃</th>
          <th class="col-spark" scope="col">${isHourlyMode() ? '按小时' : '近 7 日'}</th>
          <th class="col-arrow" scope="col"><span class="sr-only">查看详情</span></th>
        </tr>
      </thead>
      <tbody>${rows.map((emp) => empRowHTML(emp, totalSpend)).join('')}</tbody>
    </table>
  </div>`;
}

function empCardHTML(emp, totalSpend) {
  const name = employeeName(emp);
  const share = shareOf(emp, totalSpend);
  const sparkVals = sparkValsOf(emp);
  return `<div class="emp-mcard" role="button" tabindex="0" data-action="open-employee" data-employee-id="${escapeHtml(String(emp.id))}" aria-label="查看 ${escapeHtml(name)} 的用量详情">
    <div class="emp-mcard-top">
      ${renderAvatar(name, { size: 42 })}
      <div class="emp-mcard-id">
        <div class="emp-name-line"><span class="emp-name">${escapeHtml(name)}</span>${empBadges(emp)}</div>
        <div class="emp-user">@${escapeHtml(emp.username || '')}</div>
      </div>
      <span class="row-arrow" aria-hidden="true">${icon('chevron-right', 17)}</span>
    </div>
    <div class="emp-mcard-grid">
      <div class="emp-mstat">
        <span class="m-label">周期消费</span>
        <span class="m-value">${escapeHtml(formatMoney(emp.period_spend, 2))}</span>
        <span class="m-sub">${share === null ? '—' : `占 ${escapeHtml(formatPercent(share, 1))}`}</span>
      </div>
      <div class="emp-mstat">
        <span class="m-label">调用次数</span>
        <span class="m-value">${escapeHtml(formatNumber(emp.period_calls))}</span>
        <span class="m-sub">成功率 ${escapeHtml(formatPercent(emp.success_rate, 1))}</span>
      </div>
      <div class="emp-mstat">
        <span class="m-label">Tokens</span>
        <span class="m-value" title="${escapeHtml(formatNumber(emp.period_tokens))} tokens">${escapeHtml(formatTokens(emp.period_tokens))}</span>
        <span class="m-sub">${escapeHtml(activeCaption(emp, isHourlyMode()))}</span>
      </div>
    </div>
    <div class="emp-mcard-foot">
      <span class="m-last">最近活跃 ${escapeHtml(relativeTime(emp.last_active_at))}</span>
      <span class="spark-wrap" title="${escapeHtml(sparkTitleOf(emp))}" aria-hidden="true">${miniBars(sparkVals, { width: 68, height: 24 })}</span>
    </div>
  </div>`;
}

function empCardsHTML(rows, totalSpend) {
  return `<div class="emp-cards">${rows.map((emp) => empCardHTML(emp, totalSpend)).join('')}</div>`;
}

function getFilteredEmployees() {
  const all = state.data && Array.isArray(state.data.employees) ? state.data.employees : [];
  const tokens = (state.data && state.data.filters && Array.isArray(state.data.filters.tokens)) ? state.data.filters.tokens : [];
  const tokensByEmp = new Map();
  for (const tk of tokens) {
    const uid = Number(tk.user_id);
    if (!tokensByEmp.has(uid)) tokensByEmp.set(uid, []);
    tokensByEmp.get(uid).push(`${tk.name || ''} ${tk.masked_key || ''}`);
  }
  const q = state.search.trim().toLowerCase();
  return all.filter((emp) => {
    if (state.statusFilter !== 'all' && employeeCategory(emp) !== state.statusFilter) return false;
    if (!q) return true;
    const hay = [
      emp.display_name || '',
      emp.username || '',
      ...(tokensByEmp.get(Number(emp.id)) || []),
    ].join(' ').toLowerCase();
    return hay.includes(q);
  });
}

function employeesEmptyHTML(allCount, filteredCount) {
  if (!allCount) {
    const active = isFilterActive();
    return `<div class="state is-compact emp-empty">
      <span class="state-icon" aria-hidden="true">${icon('users', 20)}</span>
      <div class="state-title">${active ? '当前筛选条件下没有成员' : '暂无成员数据'}</div>
      <p class="state-desc">${active ? '可调整成员或时间范围后重新查看' : '暂无可展示的成员，或所选时间范围内尚无数据'}</p>
      <div class="state-actions">${active
        ? `<button type="button" class="btn btn-outline btn-sm" data-action="clear-filters">${icon('rotate', 14)}清除筛选</button>`
        : `<button type="button" class="btn btn-outline btn-sm" data-action="refresh">${icon('refresh', 14)}刷新数据</button>`}</div>
    </div>`;
  }
  const q = state.search.trim();
  const desc = q
    ? `未找到与“${escapeHtml(q)}”匹配的成员；请尝试其他姓名、用户名或 API Key`
    : `当前“${escapeHtml(STATUS_LABELS[state.statusFilter] || '')}”状态下没有成员；请切换状态或清除筛选`;
  return `<div class="state is-compact emp-empty">
    <span class="state-icon" aria-hidden="true">${icon('search', 20)}</span>
    <div class="state-title">没有找到匹配的成员</div>
    <p class="state-desc">${desc}</p>
    <div class="state-actions"><button type="button" class="btn btn-outline btn-sm" data-action="clear-table-filters">清除搜索与筛选</button></div>
  </div>`;
}

function renderEmployeesTable() {
  if (!state.root) return;
  updateMemberExportButton();
  const wrap = state.root.querySelector('#emp-table-wrap');
  const foot = state.root.querySelector('#emp-foot');
  if (!wrap || !foot) return;
  const all = state.data && Array.isArray(state.data.employees) ? state.data.employees : [];
  const filtered = getFilteredEmployees();
  const shown = state.showAll ? filtered : filtered.slice(0, 8);
  const totalSpend = Number(state.data && state.data.summary && state.data.summary.spend) || 0;

  const clearBtn = state.root.querySelector('.emp-search .search-clear');
  if (clearBtn) clearBtn.hidden = !state.search;

  const statusPill = state.root.querySelector('#status-pill');
  if (statusPill) {
    const label = statusPill.querySelector('.filter-pill-value');
    if (label) label.textContent = STATUS_LABELS[state.statusFilter] || '全部';
    statusPill.classList.toggle('is-set', state.statusFilter !== 'all');
  }

  if (!shown.length) {
    wrap.innerHTML = employeesEmptyHTML(all.length, filtered.length);
    foot.innerHTML = '';
    return;
  }

  wrap.innerHTML = empTableHTML(shown, totalSpend) + empCardsHTML(shown, totalSpend);

  const tableFilter = !!state.search.trim() || state.statusFilter !== 'all';
  const countText = tableFilter
    ? `显示 <b>${shown.length}</b> / 筛选出 ${filtered.length} 位（共 ${all.length} 位）`
    : `显示 <b>${shown.length}</b> / ${all.length} 位成员`;
  const actions = [];
  if (filtered.length > 8) {
    actions.push(`<button type="button" class="btn-link" data-action="toggle-show-all">${state.showAll ? '收起，仅显示前 8 位' : `查看全部 ${filtered.length} 位成员`} ${icon(state.showAll ? 'chevron-up' : 'arrow-right', 14)}</button>`);
  }
  if (tableFilter) {
    actions.push('<button type="button" class="btn-link is-muted" data-action="clear-table-filters">清除搜索与筛选</button>');
  }
  foot.innerHTML = `<span class="emp-count">${countText}</span><div class="emp-foot-actions">${actions.join('')}</div>`;
}

/* --------------------------------------------------------------------------
 * Content: health bar + footnote + error/skeleton states
 * ------------------------------------------------------------------------ */
function healthHTML() {
  if (state.healthError && !state.health) {
    return `<div class="health-bar is-stale">
      <div class="health-lead tone-warn"><span class="health-dot" aria-hidden="true"></span><span class="health-lead-text">运行状态暂不可用</span></div>
      <span class="health-stale-text">不影响看板数据查看</span>
      <button type="button" class="btn-link health-retry" data-action="reload-health">${icon('refresh', 13)}重新读取</button>
    </div>`;
  }
  const h = state.health;
  if (!h) {
    return `<div class="health-bar is-loading" aria-busy="true">
      <div class="health-lead tone-muted"><span class="health-dot" aria-hidden="true"></span><span class="health-lead-text">正在读取运行状态…</span></div>
      <div class="health-items"><span class="skeleton skeleton-pill" style="width:110px;height:18px"></span><span class="skeleton skeleton-pill" style="width:170px;height:18px"></span><span class="skeleton skeleton-pill" style="width:130px;height:18px"></span></div>
    </div>`;
  }
  const channels = h.channels || {};
  const mods = h.mods || {};
  const sched = h.scheduler || {};
  const db = h.db || {};
  const banned = Number(channels.auto_banned) || 0;
  const enabled = Number(channels.enabled) || 0;
  const total = Number(channels.total) || 0;
  const chTone = banned > 0 ? 'warn' : 'ok';
  const chText = banned > 0 ? `${banned} 条渠道熔断` : (total > 0 ? `${enabled}/${total} 个渠道正常` : '暂无渠道');
  const chTitle = `已启用 ${enabled} / 共 ${total} 个渠道${banned > 0 ? `，${banned} 条自动熔断中` : ''}`;
  const schedTone = (sched.running === false || Number(mods.errors) > 0) ? 'warn' : 'ok';
  const schedParts = [`${Number(mods.enabled) || 0} 条规则启用`];
  schedParts.push(sched.running === false ? '调度已停止' : '调度运行中');
  if (Number(mods.errors) > 0) schedParts.push(`${Number(mods.errors)} 个错误`);
  const schedText = schedParts.join(' · ');
  const schedTitle = `最近调度 ${sched.last_tick_at ? formatDateTime(sched.last_tick_at, { seconds: true }) : '—'} · 累计 ${formatNumber(sched.tick_count || 0)} 次${sched.last_error ? ' · 最近错误：' + sched.last_error : ''}`;
  const rss = Number(h.rss_mb) || 0;
  const usedRaw = Number(h.memory_used_mb);
  const mem = Number.isFinite(usedRaw) && usedRaw > 0 ? usedRaw : rss;
  const privateMetric = String(h.memory_metric || 'rss') === 'private_commit';
  const memLimit = Number(h.memory_budget_mb) || 150;
  const memPct = memLimit > 0 ? Math.min(100, (mem / memLimit) * 100) : 0;
  const memTone = memPct >= 95 ? 'danger' : memPct >= 80 ? 'warn' : 'ok';
  const memTitle = privateMetric
    ? `私有内存 ${mem.toFixed(1)} MB / 内存上限 ${memLimit} MB（进程工作集 RSS ${rss.toFixed(1)} MB，含共享页）`
    : `RSS ${mem.toFixed(1)} MB / 内存上限 ${memLimit} MB`;
  const dbOk = !db || db.ok !== false;
  const conc = h.concurrency && typeof h.concurrency === 'object' ? h.concurrency : null;
  const concActive = Number(conc && conc.in_flight) || 0;
  const concGlobal = Number(conc && conc.global_limit) || 64;
  const concPerToken = Number(conc && conc.per_token_limit) || 24;
  const concWaiting = Number(conc && conc.waiting) || 0;
  const concRejected = Number(conc && conc.rejected) || 0;
  const concTone = concRejected > 0 || concWaiting > 0 ? 'warn' : 'ok';
  const concText = conc ? `在途 ${concActive} / ${concGlobal}` : '指标不可用';
  const concTitle = conc
    ? `并发保护${conc.enabled === false ? '已关闭' : '已启用'}：全局 ${concActive} / ${concGlobal} 路在途；单令牌上限 ${concPerToken} 路；排队等待 ${concWaiting} 个；累计拒绝 ${concRejected} 次`
    : '并发指标不可用';
  const healthy = h.status === 'ok' && dbOk;
  const degraded = healthy && (banned > 0 || sched.running === false || Number(mods.errors) > 0);
  const overallTone = !healthy ? 'danger' : degraded ? 'warn' : 'ok';
  const overallText = !healthy ? '服务需要关注' : degraded ? '服务运行中，存在需关注项' : '服务运行正常';
  const leadTitle = `版本 ${h.version || '—'}${h.uptime_seconds != null ? ` · 已运行 ${formatUptime(h.uptime_seconds)}` : ''}${db && db.size_mb != null ? ` · 数据库 ${db.size_mb} MB` : ''}`;
  return `<section class="health-bar" aria-label="系统运行状态">
    <div class="health-lead tone-${overallTone}" title="${escapeHtml(leadTitle)}">
      <span class="health-dot" aria-hidden="true"></span>
      <span class="health-lead-text">${escapeHtml(overallText)}</span>
      ${h.version ? `<span class="health-version">v${escapeHtml(String(h.version))}</span>` : ''}
    </div>
    <div class="health-items">
      <div class="health-item tone-${chTone}" title="${escapeHtml(chTitle)}">${icon('route', 14)}<span class="health-item-label">渠道</span><span class="health-item-value">${escapeHtml(chText)}</span></div>
      <div class="health-item tone-${schedTone}" title="${escapeHtml(schedTitle)}">${icon('activity', 14)}<span class="health-item-label">规则调度</span><span class="health-item-value">${escapeHtml(schedText)}</span></div>
      <div class="health-item tone-${memTone}" title="${escapeHtml(memTitle)}">
        ${icon('cpu', 14)}<span class="health-item-label">内存</span><span class="health-item-value">${mem.toFixed(1)} / ${memLimit} MB</span>
        <span class="health-meter" aria-hidden="true"><span style="width:${memPct.toFixed(0)}%"></span></span>
      </div>
      ${conc ? `<div class="health-item tone-${concTone}" title="${escapeHtml(concTitle)}">${icon('activity', 14)}<span class="health-item-label">并发</span><span class="health-item-value">${escapeHtml(concText)}</span></div>` : ''}
    </div>
    <a class="health-link" href="#/settings">系统状态 ${icon('chevron-right', 13)}</a>
  </section>`;
}

function footnoteHTML(data) {
  const tz = Number(data.timezone_offset);
  const tzLabel = Number.isFinite(tz) ? `UTC${tz >= 0 ? '+' : ''}${tz}` : '—';
  return `<div class="dash-footnote">
    <span>每 ${AUTO_REFRESH_MS / 1000} 秒自动刷新；页面隐藏时暂停</span>
    <span>统计时区 ${escapeHtml(tzLabel)}；金额单位 CNY（元）</span>
  </div>`;
}

function contentSkeletonHTML() {
  const kpiSk = [0, 1, 2, 3].map(() => `<div class="kpi-card kpi-skeleton" aria-hidden="true">
      <div class="sk-row"><span class="skeleton skeleton-text" style="width:68px"></span><span class="skeleton" style="width:28px;height:28px;border-radius:9px"></span></div>
      <div class="skeleton" style="width:64%;height:38px;margin-top:16px;border-radius:10px"></div>
      <div class="sk-row" style="margin-top:24px"><span class="skeleton skeleton-pill" style="width:64px;height:22px"></span><span class="skeleton skeleton-text" style="width:92px"></span></div>
      <div class="skeleton skeleton-text" style="width:78%;margin-top:12px"></div>
    </div>`).join('');
  const empSk = [0, 1, 2, 3, 4, 5].map(() => `<div class="sk-emp-row" aria-hidden="true">
      <span class="skeleton skeleton-circle" style="width:36px;height:36px"></span>
      <div class="sk-emp-lines"><span class="skeleton skeleton-text" style="width:120px"></span><span class="skeleton skeleton-text" style="width:70px;margin-top:8px"></span></div>
      <span class="skeleton" style="width:112px;height:28px;border-radius:8px"></span>
      <span class="skeleton" style="width:70px;height:14px"></span>
      <span class="skeleton" style="width:58px;height:24px;border-radius:6px"></span>
    </div>`).join('');
  return `<div class="dash-skeleton" role="status" aria-label="正在加载看板数据">
    <div class="kpi-grid kpi-grid-skeleton">${kpiSk}</div>
    <div class="attention-bar attention-skeleton" aria-hidden="true">
      <span class="skeleton skeleton-pill" style="width:98px;height:22px"></span>
      <span class="skeleton skeleton-pill" style="width:230px;height:32px"></span>
      <span class="skeleton skeleton-pill" style="width:190px;height:32px"></span>
    </div>
    <div class="card chart-card chart-skeleton" aria-hidden="true">
      <div class="chart-head">
        <div><div class="skeleton skeleton-text" style="width:112px;height:18px"></div><div class="skeleton skeleton-text" style="width:180px;margin-top:10px"></div></div>
        <div class="sk-row"><span class="skeleton skeleton-pill" style="width:168px;height:36px"></span><span class="skeleton skeleton-pill" style="width:146px;height:36px"></span></div>
      </div>
      <div class="skeleton" style="height:292px;border-radius:14px;margin-top:22px"></div>
      <div class="sk-row" style="margin-top:18px"><span class="skeleton skeleton-pill" style="width:112px;height:22px"></span><span class="skeleton skeleton-pill" style="width:96px;height:22px"></span><span class="skeleton skeleton-pill" style="width:128px;height:22px"></span><span class="skeleton skeleton-pill" style="width:84px;height:22px"></span></div>
    </div>
    <div class="card emp-card emp-skeleton" aria-hidden="true">
      <div class="emp-head">
        <div><div class="skeleton skeleton-text" style="width:92px;height:18px"></div><div class="skeleton skeleton-text" style="width:220px;margin-top:10px"></div></div>
        <div class="sk-row"><span class="skeleton skeleton-pill" style="width:220px;height:36px"></span><span class="skeleton skeleton-pill" style="width:104px;height:36px"></span></div>
      </div>
      <div class="sk-emp-list">${empSk}</div>
    </div>
    <div class="health-bar health-skeleton" aria-hidden="true"><span class="skeleton skeleton-pill" style="width:132px;height:22px"></span><span class="skeleton skeleton-text" style="width:300px"></span></div>
    <span class="sr-only">正在加载用量数据…</span>
  </div>`;
}

function contentErrorHTML(error) {
  const message = error && error.message ? error.message : '加载看板数据时出现异常，请稍后重试';
  return `<div class="card state is-error dash-error" role="alert">
    <span class="state-icon" aria-hidden="true">${icon('alert', 22)}</span>
    <div class="state-title">看板数据加载失败</div>
    <p class="state-desc">${escapeHtml(message)}</p>
    <div class="state-actions">
      <button type="button" class="btn btn-primary btn-sm" data-action="retry-load">${icon('refresh', 15)}重试</button>
      ${isFilterActive() ? `<button type="button" class="btn btn-outline btn-sm" data-action="reset-filters">${icon('rotate', 15)}重置筛选</button>` : ''}
    </div>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Header / notices / content rendering
 * ------------------------------------------------------------------------ */
function renderNotice() {
  if (!state.root) return;
  const notice = state.root.querySelector('#dash-notice');
  if (!notice) return;
  if (!state.refreshError) {
    notice.hidden = true;
    notice.innerHTML = '';
    return;
  }
  notice.hidden = false;
  notice.innerHTML = `${icon('alert-circle', 16)}<span class="dash-notice-text">刷新失败：${escapeHtml(state.refreshError)}</span>
    <button type="button" class="btn-link" data-action="retry-refresh">重试</button>
    <button type="button" class="icon-btn xs bare dash-notice-close" data-action="dismiss-notice" aria-label="关闭提示" title="关闭提示">${icon('close', 14)}</button>`;
}

function updateHeaderUI() {
  if (!state.root) return;
  const updated = state.root.querySelector('#updated-at');
  if (updated) {
    let text = '尚未更新';
    if (state.refreshing && state.data) text = '刷新中…';
    else if (!state.data && state.loading) text = '加载中…';
    else if (state.lastUpdatedAt) text = `更新于 ${formatClock(state.lastUpdatedAt)}`;
    updated.textContent = text;
    updated.title = state.autoRefresh ? '每 60 秒自动刷新；页面隐藏时暂停' : '自动刷新已暂停';
  }
  const auto = state.root.querySelector('#auto-toggle');
  if (auto) {
    auto.classList.toggle('is-on', state.autoRefresh);
    auto.setAttribute('aria-checked', state.autoRefresh ? 'true' : 'false');
    const lab = auto.querySelector('.auto-toggle-label');
    if (lab) lab.textContent = state.autoRefresh ? '自动刷新' : '已暂停';
  }
  const refresh = state.root.querySelector('#refresh-btn');
  if (refresh) {
    refresh.disabled = state.refreshing || state.loading;
    refresh.classList.toggle('is-spinning', state.refreshing);
    refresh.setAttribute('aria-busy', state.refreshing ? 'true' : 'false');
  }
  const exp = state.root.querySelector('#export-btn');
  if (exp) {
    exp.disabled = state.exporting || state.loading || !state.data;
    exp.classList.toggle('is-loading', state.exporting);
    const label = exp.querySelector('.export-label');
    if (label) label.textContent = state.exporting ? '导出中…' : '导出';
    const iconWrap = exp.querySelector('.export-icon');
    if (iconWrap) iconWrap.innerHTML = state.exporting ? '<span class="spinner sm" aria-hidden="true"></span>' : icon('download', 16);
  }
  updateMemberExportButton();
}

function renderContent({ animateChart = true, enter = false } = {}) {
  if (!state.root) return;
  const content = state.root.querySelector('#dash-content');
  if (!content) return;
  const activeEl = document.activeElement;
  const restoreSearch = activeEl && activeEl.id === 'emp-search'
    ? { start: activeEl.selectionStart, end: activeEl.selectionEnd }
    : null;

  destroyMainChart();
  content.classList.toggle('is-entering', !!enter);
  content.setAttribute('aria-busy', state.loading ? 'true' : 'false');

  if (state.loading || (!state.data && !state.viewError)) {
    content.innerHTML = contentSkeletonHTML();
    return;
  }
  if (state.viewError) {
    content.innerHTML = contentErrorHTML(state.viewError);
    return;
  }
  const data = state.data;
  if (!data) {
    content.innerHTML = contentSkeletonHTML();
    return;
  }

  content.innerHTML = [
    kpiGridHTML(data),
    attentionHTML(data.attention),
    chartCardHTML(),
    employeesCardHTML(),
    `<div id="health-mount">${healthHTML()}</div>`,
    footnoteHTML(data),
  ].join('');

  mountMainChart(animateChart);
  renderEmployeesTable();
  fitKpiNumbers();
  positionSegThumbs();

  if (activePopover && activePopover.trigger && !activePopover.trigger.isConnected) closePopover(false);
  if (restoreSearch) {
    const input = content.querySelector('#emp-search');
    if (input) {
      try { input.focus({ preventScroll: true }); } catch { /* noop */ }
      try { input.setSelectionRange(restoreSearch.start, restoreSearch.end); } catch { /* noop */ }
    }
  }
}

function renderAll({ animateChart = true, enter = false } = {}) {
  renderContent({ animateChart, enter });
  updateFilterUI();
  updateHeaderUI();
  renderNotice();
}

function updateHealthUI() {
  if (!state.root) return;
  const mount = state.root.querySelector('#health-mount');
  if (mount) mount.innerHTML = healthHTML();
}

function fitKpiNumbers() {
  if (!state.root) return;
  state.root.querySelectorAll('.kpi-value-row').forEach((row) => {
    const valueEl = row.querySelector('[data-fit]');
    if (!valueEl) return;
    const unit = row.querySelector('.kpi-unit');
    const avail = row.clientWidth - (unit ? unit.offsetWidth + 8 : 0);
    if (avail <= 20) return;
    const full = valueEl.dataset.full || valueEl.textContent || '';
    const compact = valueEl.dataset.compact || '';
    valueEl.textContent = full;
    valueEl.style.fontSize = '30px';
    let width = valueEl.scrollWidth;
    if (width <= avail) return;
    let size = Math.max(18, Math.floor(30 * avail / width));
    // When the full number would have to shrink below a comfortable reading size,
    // switch to the compact form (e.g. 10.71B) instead of rendering tiny digits.
    if (compact && size < 28) {
      valueEl.textContent = compact;
      valueEl.style.fontSize = '30px';
      width = valueEl.scrollWidth;
      if (width > avail) {
        size = Math.max(18, Math.floor(30 * avail / width));
        valueEl.style.fontSize = `${size}px`;
      }
      return;
    }
    valueEl.style.fontSize = `${size}px`;
    width = valueEl.scrollWidth;
    if (width > avail && size > 18) {
      size = Math.max(18, size - 1);
      valueEl.style.fontSize = `${size}px`;
      width = valueEl.scrollWidth;
    }
    if (width > avail && compact) {
      valueEl.textContent = compact;
      valueEl.style.fontSize = '26px';
      width = valueEl.scrollWidth;
      if (width > avail) {
        size = Math.max(16, Math.floor(26 * avail / width));
        valueEl.style.fontSize = `${size}px`;
      }
    }
  });
}

/* --------------------------------------------------------------------------
 * Filters: labels + popovers
 * ------------------------------------------------------------------------ */
function employeeLabel() {
  const filters = (state.data && state.data.filters) || {};
  const hit = (filters.employees || []).find((e) => Number(e.id) === Number(state.employeeId));
  if (hit) return hit.display_name || hit.username || `成员 #${state.employeeId}`;
  const emp = findEmployee(state.employeeId);
  return emp ? employeeName(emp) : `成员 #${state.employeeId}`;
}
function tokenLabel() {
  const tokens = (state.data && state.data.filters && state.data.filters.tokens) || [];
  const hit = tokens.find((t) => Number(t.id) === Number(state.tokenId));
  if (!hit) return state.tokenId != null ? `Key #${state.tokenId}` : '全部';
  return hit.name || hit.masked_key || `Key #${hit.id}`;
}

function updateFilterUI() {
  if (!state.root) return;
  const values = {
    range: rangeLabel(),
    employee: state.employeeId == null ? '全部' : employeeLabel(),
    token: state.tokenId == null ? '全部' : tokenLabel(),
  };
  const set = {
    range: state.preset !== '30d',
    employee: state.employeeId != null,
    token: state.tokenId != null,
  };
  state.root.querySelectorAll('#filter-bar .filter-pill[data-filter]').forEach((btn) => {
    const kind = btn.dataset.filter;
    if (!(kind in values)) return;
    const valEl = btn.querySelector('.filter-pill-value');
    if (valEl) valEl.textContent = values[kind];
    btn.classList.toggle('is-set', !!set[kind]);
    btn.title = `${FILTER_LABELS[kind] || '筛选'}：${values[kind]}`;
  });
  const reset = state.root.querySelector('#filter-reset');
  if (reset) reset.hidden = !(set.range || set.employee || set.token);
  const statusPill = state.root.querySelector('#status-pill');
  if (statusPill) {
    const label = statusPill.querySelector('.filter-pill-value');
    if (label) label.textContent = STATUS_LABELS[state.statusFilter] || '全部';
    statusPill.classList.toggle('is-set', state.statusFilter !== 'all');
  }
}

function positionPopover(pop, trigger) {
  const r = trigger.getBoundingClientRect();
  const vw = window.innerWidth || document.documentElement.clientWidth;
  const vh = window.innerHeight || document.documentElement.clientHeight;
  pop.style.visibility = 'hidden';
  pop.style.left = '0px';
  pop.style.top = '0px';
  const pw = pop.offsetWidth;
  const ph = pop.offsetHeight;
  let left = r.left;
  if (left + pw > vw - 10) left = r.right - pw;
  left = Math.max(10, Math.min(left, Math.max(10, vw - pw - 10)));
  let top = r.bottom + 8;
  if (top + ph > vh - 10) {
    const above = r.top - ph - 8;
    top = above >= 10 ? above : Math.max(10, vh - ph - 10);
  }
  pop.style.left = `${Math.round(left)}px`;
  pop.style.top = `${Math.round(top)}px`;
  pop.style.visibility = '';
}

function closePopover(restoreFocus = false) {
  const entry = activePopover;
  if (!entry) return;
  activePopover = null;
  try { entry.cleanup(); } catch { /* noop */ }
  try { entry.el.remove(); } catch { /* noop */ }
  if (restoreFocus && entry.trigger && entry.trigger.isConnected) {
    try { entry.trigger.focus({ preventScroll: true }); } catch { /* noop */ }
  }
}

function showPopover({ kind, trigger, html, className = '', onMount = null }) {
  closePopover(false);
  const pop = document.createElement('div');
  pop.className = `popover${className ? ' ' + className : ''}`;
  pop.setAttribute('role', 'dialog');
  pop.setAttribute('aria-label', kind === 'date-range' ? '自定义时间范围' : (FILTER_LABELS[kind] || '筛选'));
  pop.innerHTML = html;
  pop.style.visibility = 'hidden';
  document.body.appendChild(pop);

  const entry = { kind, trigger, el: pop };
  activePopover = entry;
  trigger.classList.add('is-open');
  trigger.setAttribute('aria-expanded', 'true');

  const onDocPointer = (event) => {
    const target = event.target;
    if (!(target instanceof Node)) return;
    if (pop.contains(target) || trigger.contains(target)) return;
    closePopover(false);
  };
  const onKey = (event) => {
    if (activePopover !== entry) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closePopover(true);
      return;
    }
    if (event.key === 'Tab') {
      setTimeout(() => {
        if (activePopover === entry && !pop.contains(document.activeElement) && !trigger.contains(document.activeElement)) closePopover(false);
      }, 30);
      return;
    }
    const optionsWrap = pop.querySelector('.pop-options');
    if (!optionsWrap) return;
    const options = Array.from(optionsWrap.querySelectorAll('.pop-option'));
    if (!options.length) return;
    const idx = options.indexOf(document.activeElement);
    let next = null;
    if (event.key === 'ArrowDown') next = idx < 0 ? 0 : (idx + 1) % options.length;
    else if (event.key === 'ArrowUp') next = idx < 0 ? options.length - 1 : (idx - 1 + options.length) % options.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = options.length - 1;
    if (next !== null) {
      event.preventDefault();
      options[next].focus({ preventScroll: false });
      try { options[next].scrollIntoView({ block: 'nearest' }); } catch { /* noop */ }
    }
  };
  const onViewport = () => { if (activePopover === entry) positionPopover(pop, trigger); };
  // Ignore scroll events fired while the browser scrolls the trigger into view
  // as part of the opening interaction (touch inertia / programmatic focus).
  const openedAt = performance.now();
  const onScroll = (event) => {
    if (activePopover !== entry) return;
    if (performance.now() - openedAt < 250) return;
    const t = event.target;
    if (t instanceof Node && pop.contains(t)) return;
    closePopover(false);
  };
  document.addEventListener('pointerdown', onDocPointer, true);
  document.addEventListener('keydown', onKey, true);
  window.addEventListener('resize', onViewport);
  window.addEventListener('scroll', onScroll, true);
  entry.cleanup = () => {
    document.removeEventListener('pointerdown', onDocPointer, true);
    document.removeEventListener('keydown', onKey, true);
    window.removeEventListener('resize', onViewport);
    window.removeEventListener('scroll', onScroll, true);
    trigger.classList.remove('is-open');
    trigger.setAttribute('aria-expanded', 'false');
  };

  positionPopover(pop, trigger);
  if (onMount) onMount(pop, closePopover);

  requestAnimationFrame(() => {
    if (activePopover !== entry) return;
    const target = pop.querySelector('[data-autofocus]')
      || pop.querySelector('.pop-option.is-selected')
      || pop.querySelector('.pop-option')
      || pop.querySelector('button, input');
    if (target) {
      try { target.focus({ preventScroll: true }); } catch { /* noop */ }
    }
  });
  return entry;
}

function popOptionHTML({ value, label, note = '', selected = false, avatar = '', noteMono = false, iconName = '' }) {
  return `<button type="button" class="pop-option${selected ? ' is-selected' : ''}" role="option" aria-selected="${selected ? 'true' : 'false'}" data-value="${escapeHtml(String(value))}">
    ${avatar ? `<span class="pop-option-avatar">${avatar}</span>` : (iconName ? `<span class="pop-option-icon" aria-hidden="true">${icon(iconName, 15)}</span>` : '')}
    <span class="pop-option-main">
      <span class="pop-option-label">${escapeHtml(label)}</span>
      ${note ? `<span class="pop-option-note${noteMono ? ' mono' : ''}">${escapeHtml(note)}</span>` : ''}
    </span>
    <span class="pop-option-check" aria-hidden="true">${icon('check', 15)}</span>
  </button>`;
}

function openRangePopover(trigger) {
  const hint = (p) => {
    const d = presetDates(p);
    if (d.start === d.end) return shortDate(d.start);
    return `${shortDate(d.start)} – ${shortDate(d.end)}`;
  };
  const options = [
    ['today', '今日', hint('today')],
    ['yesterday', '昨日', hint('yesterday')],
    ['7d', '近 7 天', hint('7d')],
    ['30d', '近 30 天', hint('30d')],
    ['month', '本月', hint('month')],
    ['last_month', '上月', hint('last_month')],
  ];
  const optionsHtml = options.map(([value, label, note]) => popOptionHTML({ value, label, note, selected: state.preset === value })).join('')
    + popOptionHTML({ value: '__custom', label: '自定义', note: '选择开始与结束日期', selected: state.preset === 'custom' });
  showPopover({
    kind: 'range',
    trigger,
    html: `<div class="popover-head"><span class="popover-title">时间维度</span><span class="popover-hint">最多 92 天</span></div><div class="pop-options" role="listbox" aria-label="时间维度">${optionsHtml}</div>`,
    onMount(pop, close) {
      pop.querySelectorAll('.pop-option').forEach((btn) => {
        btn.addEventListener('click', () => {
          const value = btn.dataset.value;
          if (value === '__custom') {
            close(false);
            openDatePopover(trigger);
            return;
          }
          const d = presetDates(value);
          state.preset = value;
          state.start = d.start;
          state.end = d.end;
          close(true);
          updateFilterUI();
          closeEmployeeDrawer({ restoreFocus: false });
          load('filter');
        });
      });
    },
  });
}

function openDatePopover(trigger) {
  const today = todayStr();
  const initStart = (state.start && state.start <= today) ? state.start : today;
  const initEnd = (state.end && state.end <= today) ? state.end : today;
  const html = `<div class="popover-head"><span class="popover-title">自定义时间范围</span><span class="popover-hint">最多 92 天</span></div>
    <form class="pop-date-form" novalidate>
      <div class="pop-date-fields">
        <label class="pop-date-field"><span>开始日期</span><input type="date" class="input input-sm" name="start" value="${escapeHtml(initStart)}" max="${escapeHtml(today)}" required data-autofocus></label>
        <span class="pop-date-sep" aria-hidden="true">${icon('arrow-right', 14)}</span>
        <label class="pop-date-field"><span>结束日期</span><input type="date" class="input input-sm" name="end" value="${escapeHtml(initEnd)}" max="${escapeHtml(today)}" required></label>
      </div>
      <p class="pop-error" role="alert" hidden></p>
      <div class="pop-date-actions">
        <button type="button" class="btn btn-ghost btn-sm" data-cancel>取消</button>
        <button type="submit" class="btn btn-primary btn-sm" data-apply>应用筛选</button>
      </div>
    </form>`;
  showPopover({
    kind: 'date-range',
    trigger,
    className: 'popover--date',
    html,
    onMount(pop, close) {
      const form = pop.querySelector('form');
      const errEl = pop.querySelector('.pop-error');
      const startInput = pop.querySelector('[name="start"]');
      const endInput = pop.querySelector('[name="end"]');
      const clearError = () => {
        errEl.hidden = true;
        errEl.textContent = '';
        startInput.classList.remove('is-invalid');
        endInput.classList.remove('is-invalid');
      };
      startInput.addEventListener('input', clearError);
      endInput.addEventListener('input', clearError);
      pop.querySelector('[data-cancel]').addEventListener('click', () => close(true));
      form.addEventListener('submit', (event) => {
        event.preventDefault();
        const errorText = validateCustomRange(startInput.value, endInput.value, todayStr());
        if (errorText) {
          errEl.textContent = errorText;
          errEl.hidden = false;
          const bad = (startInput.value && endInput.value && startInput.value > endInput.value) ? startInput : (!startInput.value ? startInput : endInput);
          bad.classList.add('is-invalid');
          bad.focus();
          return;
        }
        state.preset = 'custom';
        state.start = startInput.value;
        state.end = endInput.value;
        close(true);
        updateFilterUI();
        closeEmployeeDrawer({ restoreFocus: false });
        load('filter');
      });
    },
  });
}

function openEmployeePopover(trigger) {
  if (!state.data) return;
  const filters = state.data.filters || {};
  const emps = filters.employees || [];
  const options = [popOptionHTML({ value: '', label: '全部成员', note: `${emps.length} 位`, selected: state.employeeId == null, iconName: 'users' })];
  emps.forEach((emp) => {
    const name = emp.display_name || emp.username || `成员 #${emp.id}`;
    options.push(popOptionHTML({
      value: String(emp.id),
      label: name,
      note: `@${emp.username || ''}`,
      selected: state.employeeId != null && Number(state.employeeId) === Number(emp.id),
      avatar: renderAvatar(name, { size: 26 }),
    }));
  });
  if (!emps.length) options.push('<div class="pop-empty">暂无成员</div>');
  showPopover({
    kind: 'employee',
    trigger,
    html: `<div class="popover-head"><span class="popover-title">成员</span><span class="popover-hint">${emps.length} 位可选</span></div><div class="pop-options" role="listbox" aria-label="成员">${options.join('')}</div>`,
    onMount(pop, close) {
      pop.querySelectorAll('.pop-option').forEach((btn) => {
        btn.addEventListener('click', () => {
          const value = btn.dataset.value;
          const nextId = value === '' ? null : Number(value);
          state.employeeId = nextId;
          if (nextId === null) {
            state.tokenId = null;
          } else if (state.tokenId != null) {
            const tk = (state.data.filters.tokens || []).find((t) => Number(t.id) === Number(state.tokenId));
            if (!tk || Number(tk.user_id) !== nextId) state.tokenId = null;
          }
          close(true);
          updateFilterUI();
          closeEmployeeDrawer({ restoreFocus: false });
          load('filter');
        });
      });
    },
  });
}

function openTokenPopover(trigger) {
  if (!state.data) return;
  const filters = state.data.filters || {};
  let tokens = filters.tokens || [];
  if (state.employeeId != null) {
    tokens = tokens.filter((t) => Number(t.user_id) === Number(state.employeeId));
  }
  const scopeHint = state.employeeId != null ? '仅显示该成员的 API Key' : `${tokens.length} 个可用`;
  const options = [popOptionHTML({ value: '', label: '全部 API Key', note: scopeHint, selected: state.tokenId == null, iconName: 'key' })];
  tokens.forEach((tk) => {
    const note = `${tk.masked_key || ''}${tk.employee_name ? ' · ' + tk.employee_name : ''}`;
    options.push(popOptionHTML({
      value: String(tk.id),
      label: tk.name || tk.masked_key || `Key #${tk.id}`,
      note,
      noteMono: true,
      selected: state.tokenId != null && Number(state.tokenId) === Number(tk.id),
    }));
  });
  if (!tokens.length) options.push(`<div class="pop-empty">${state.employeeId != null ? '该成员暂无 API Key' : '暂无 API Key'}</div>`);
  showPopover({
    kind: 'token',
    trigger,
    html: `<div class="popover-head"><span class="popover-title">API Key</span><span class="popover-hint">${tokens.length} 个</span></div><div class="pop-options" role="listbox" aria-label="API Key">${options.join('')}</div>`,
    onMount(pop, close) {
      pop.querySelectorAll('.pop-option').forEach((btn) => {
        btn.addEventListener('click', () => {
          const value = btn.dataset.value;
          const nextId = value === '' ? null : Number(value);
          state.tokenId = nextId;
          if (nextId !== null) {
            const tk = (state.data.filters.tokens || []).find((t) => Number(t.id) === nextId);
            if (tk && state.employeeId == null) state.employeeId = Number(tk.user_id);
          }
          close(true);
          updateFilterUI();
          closeEmployeeDrawer({ restoreFocus: false });
          load('filter');
        });
      });
    },
  });
}

function openStatusPopover(trigger) {
  if (!state.data) return;
  const all = Array.isArray(state.data.employees) ? state.data.employees : [];
  const counts = { all: all.length, normal: 0, inactive: 0 };
  for (const emp of all) counts[employeeCategory(emp)] += 1;
  const options = ['all', 'normal', 'inactive'].map((key) => popOptionHTML({
    value: key,
    label: STATUS_LABELS[key],
    note: `${counts[key]} 位成员`,
    selected: state.statusFilter === key,
  })).join('');
  showPopover({
    kind: 'status',
    trigger,
    html: `<div class="popover-head"><span class="popover-title">成员状态</span><span class="popover-hint">${all.length} 位</span></div><div class="pop-options" role="listbox" aria-label="成员状态">${options}</div>`,
    onMount(pop, close) {
      pop.querySelectorAll('.pop-option').forEach((btn) => {
        btn.addEventListener('click', () => {
          state.statusFilter = btn.dataset.value || 'all';
          state.showAll = false;
          close(true);
          renderEmployeesTable();
        });
      });
    },
  });
}

function openFilterPopover(kind, trigger) {
  if (activePopover && activePopover.kind === kind && activePopover.trigger === trigger) {
    closePopover(true);
    return;
  }
  if (kind !== 'range' && !state.data) {
    toast('数据仍在加载，请稍候再试', 'info', { duration: 1800 });
    return;
  }
  if (activePopover) closePopover(false);
  if (kind === 'range') openRangePopover(trigger);
  else if (kind === 'employee') openEmployeePopover(trigger);
  else if (kind === 'token') openTokenPopover(trigger);
  else if (kind === 'status') openStatusPopover(trigger);
}

/* --------------------------------------------------------------------------
 * Data loading
 * ------------------------------------------------------------------------ */
function buildApiQuery() {
  const q = {};
  if (state.start && state.end) {
    q.start = state.start;
    q.end = state.end;
  }
  if (state.employeeId != null) q.employee_id = state.employeeId;
  if (state.tokenId != null) q.token_id = state.tokenId;
  return q;
}

function syncStateFromData(data) {
  const range = data.range || {};
  if (range.start && range.end) {
    state.start = range.start;
    state.end = range.end;
  }
  if (state.preset !== 'custom' && range.preset && KNOWN_RANGE_PRESETS.includes(range.preset)) {
    state.preset = range.preset;
  }
  // Drop selections that vanished from the filter metadata after a refresh.
  const filters = data.filters || {};
  if (state.employeeId != null && Array.isArray(filters.employees) && filters.employees.length
    && !filters.employees.some((e) => Number(e.id) === Number(state.employeeId))) {
    state.employeeId = null;
    state.tokenId = null;
  }
  if (state.tokenId != null && Array.isArray(filters.tokens)
    && !filters.tokens.some((t) => Number(t.id) === Number(state.tokenId))) {
    state.tokenId = null;
  }
}

async function loadHealth() {
  state.healthLoading = true;
  try {
    const health = await api('/api/health', { skipAuthRedirect: true });
    if (!health || typeof health !== 'object') throw new Error('bad health payload');
    state.health = health;
    state.healthError = false;
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    state.healthError = true;
  } finally {
    state.healthLoading = false;
    updateHealthUI();
  }
}

async function loadChannelQuotas({ force = false, showLoading = false } = {}) {
  if (!state.root || state.destroyed) return;
  const seq = ++state.quotaSeq;
  if (state.quotaAbort) { try { state.quotaAbort.abort(); } catch { /* noop */ } }
  const ctrl = new AbortController();
  state.quotaAbort = ctrl;
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    try { ctrl.abort(); } catch { /* noop */ }
  }, QUOTA_TIMEOUT_MS);
  if (showLoading || state.quotaStatus !== 'ready') {
    if (state.quotaStatus !== 'loading') {
      state.quotaStatus = 'loading';
      state.quotaError = '';
      renderChannelQuotaCard();
    }
  }
  try {
    const data = await api('/api/admin/channel-quotas', {
      query: force ? { refresh: 1 } : undefined,
      signal: ctrl.signal,
    });
    if (seq !== state.quotaSeq || state.destroyed) return;
    const items = data && Array.isArray(data.items) ? data.items.filter((it) => it && typeof it === 'object') : [];
    state.quotaItems = items;
    state.quotaStatus = 'ready';
    state.quotaError = '';
    state.quotaUpdatedAt = Date.now();
    const generated = Number(data && data.generated_at);
    state.quotaGeneratedAt = Number.isFinite(generated) && generated > 0
      ? (generated > 1e12 ? generated : generated * 1000)
      : 0;
    renderChannelQuotaCard();
  } catch (error) {
    if (seq !== state.quotaSeq || state.destroyed) return;
    if (error && error.name === 'AbortError' && !timedOut) return;
    state.quotaItems = [];
    state.quotaStatus = 'error';
    state.quotaError = timedOut ? '剩余额度查询超时' : ((error && error.message) || '剩余额度查询失败');
    state.quotaUpdatedAt = 0;
    state.quotaGeneratedAt = 0;
    renderChannelQuotaCard();
  } finally {
    clearTimeout(timer);
    if (seq === state.quotaSeq) state.quotaAbort = null;
  }
}

async function load(mode = 'filter') {
  if (!state.root || state.destroyed) return;
  const isRefresh = mode === 'refresh' || mode === 'auto';
  if (isRefresh && (!state.data || state.loading || state.refreshing)) return;

  const seq = ++state.loadSeq;
  if (state.loadAbort) { try { state.loadAbort.abort(); } catch { /* noop */ } }
  const ctrl = new AbortController();
  state.loadAbort = ctrl;
  state.lastAttemptAt = Date.now();

  if (!isRefresh) {
    state.loading = true;
    state.viewError = null;
    state.refreshError = null;
    renderContent({ animateChart: false, enter: false });
    updateHeaderUI();
    renderNotice();
  } else {
    state.refreshing = true;
    updateHeaderUI();
  }
  setGlobalLoading(true);
  let released = false;
  const releaseProgress = () => {
    if (released) return;
    released = true;
    setGlobalLoading(false);
  };
  loadHealth();
  // Quota data is independent from the dashboard payload: render the rest
  // immediately and let this request settle (or fail) on its own.
  loadChannelQuotas({ force: mode === 'refresh', showLoading: mode === 'refresh' });

  try {
    const data = await api('/api/admin/dashboard', { query: buildApiQuery(), signal: ctrl.signal });
    if (seq !== state.loadSeq || state.destroyed) return;
    if (!data || typeof data !== 'object' || !data.summary || !data.range) {
      throw new ApiError('服务返回了无法识别的数据格式，请稍后重试', 502, 'bad_payload');
    }
    state.data = data;
    syncStateFromData(data);
    state.loading = false;
    state.refreshing = false;
    state.viewError = null;
    state.refreshError = null;
    state.lastUpdatedAt = Date.now();
    state.loadAbort = null;
    renderAll({ animateChart: !isRefresh, enter: !isRefresh });
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    if (seq !== state.loadSeq || state.destroyed) return;
    state.loading = false;
    state.refreshing = false;
    state.loadAbort = null;
    const message = error instanceof ApiError ? error.message : '加载数据时出现异常，请稍后重试';
    if (isRefresh && state.data) {
      state.refreshError = message;
      renderNotice();
      updateHeaderUI();
      if (mode === 'refresh') toast(`刷新失败：${message}`, 'error');
    } else {
      state.viewError = { message };
      state.refreshError = null;
      renderContent({ animateChart: false, enter: false });
      updateHeaderUI();
      renderNotice();
    }
  } finally {
    releaseProgress();
    if (seq === state.loadSeq && !state.destroyed) {
      state.loading = false;
      state.refreshing = false;
      updateHeaderUI();
    }
  }
}

/* --------------------------------------------------------------------------
 * Actions
 * ------------------------------------------------------------------------ */
function manualRefresh() {
  if (state.loading || state.refreshing) return;
  if (!state.data) { load('filter'); return; }
  load('refresh');
}

function toggleAuto() {
  state.autoRefresh = !state.autoRefresh;
  try { localStorage.setItem(AUTO_PREF_KEY, state.autoRefresh ? '1' : '0'); } catch { /* noop */ }
  updateHeaderUI();
  if (state.autoRefresh) {
    toast(`已开启自动刷新 · 每 ${AUTO_REFRESH_MS / 1000} 秒更新`, 'success', { duration: 2400 });
    if (state.data && !state.loading && !state.refreshing && Date.now() - (state.lastUpdatedAt || 0) > 30000) load('auto');
  } else {
    toast('已暂停自动刷新', 'info', { duration: 2200 });
  }
}

function updateMemberExportButton() {
  if (!state.root) return;
  const btn = state.root.querySelector('#emp-export-btn');
  if (!btn) return;
  btn.disabled = !!state.exportingMembers || state.loading || !state.data;
  btn.classList.toggle('is-loading', !!state.exportingMembers);
  btn.setAttribute('aria-busy', state.exportingMembers ? 'true' : 'false');
  const label = btn.querySelector('.export-label');
  if (label) label.textContent = state.exportingMembers ? '导出中…' : '导出';
}

/** Members with calls in the selected range, ordered by spend desc (ties: calls desc, id asc). */
function memberExportDataset() {
  const all = state.data && Array.isArray(state.data.employees) ? state.data.employees : [];
  const rows = all.filter((emp) => Number(emp.period_calls) > 0).map((emp) => Object.assign({}, emp));
  rows.sort((a, b) => {
    const sa = Math.round((Number(a.period_spend) || 0) * 10000);
    const sb = Math.round((Number(b.period_spend) || 0) * 10000);
    if (sa !== sb) return sb - sa;
    const ca = Number(a.period_calls) || 0;
    const cb = Number(b.period_calls) || 0;
    if (ca !== cb) return cb - ca;
    return (Number(a.id) || 0) - (Number(b.id) || 0);
  });
  let totalSpend = 0;
  let totalCalls = 0;
  let totalTokens = 0;
  let weightedSuccess = 0;
  rows.forEach((emp) => {
    const s = Number(emp.period_spend) || 0;
    const c = Number(emp.period_calls) || 0;
    totalSpend += s;
    totalCalls += c;
    totalTokens += Number(emp.period_tokens) || 0;
    if (emp.success_rate !== null && emp.success_rate !== undefined) weightedSuccess += (Number(emp.success_rate) || 0) / 100 * c;
  });
  totalSpend = Math.round(totalSpend * 10000) / 10000;
  const overallRate = totalCalls > 0 ? Math.round((weightedSuccess / totalCalls * 100) * 100) / 100 : null;
  return { rows, count: rows.length, totalSpend, totalCalls, totalTokens, overallRate };
}

function memberExportDateRange() {
  const start = state.start || (state.data && state.data.range && state.data.range.start) || '';
  const end = state.end || (state.data && state.data.range && state.data.range.end) || '';
  return { start, end };
}

function memberExportFilename(ext, rangeOverride = null) {
  const { start, end } = rangeOverride || memberExportDateRange();
  return `成员用量-${start || 'all'}_${end || 'all'}.${ext}`;
}

function openMemberExportPopover(trigger) {
  if (!trigger) return;
  if (!state.data) {
    toast('数据仍在加载，请稍候再试', 'info', { duration: 1800 });
    return;
  }
  if (activePopover && activePopover.kind === 'export-members') {
    closePopover(true);
    return;
  }
  if (state.loading || state.refreshing) {
    toast('数据正在刷新，请稍候再试', 'info', { duration: 1800 });
    return;
  }
  const info = memberExportDataset();
  const { start, end } = memberExportDateRange();
  const days = daysInRange(start, end) || 0;
  const notes = [];
  if (state.employeeId != null || state.tokenId != null) notes.push('跟随顶部成员 / API Key 筛选');
  if (state.search.trim() || state.statusFilter !== 'all') notes.push('不应用表格内的搜索与状态筛选');
  const disabledAttr = info.count === 0 ? ' disabled' : '';
  const html = `<div class="popover-head"><span class="popover-title">导出成员用量</span><span class="popover-hint">${escapeHtml(rangeLabel())}</span></div>
    <div class="emp-export-meta">
      <div class="emp-export-range">${escapeHtml(start)} 至 ${escapeHtml(end)}${days ? `（共 ${days} 天）` : ''}</div>
      <div class="emp-export-desc">仅含有调用记录的成员，按花费金额从高到低排列</div>
      ${notes.length ? `<div class="emp-export-note">${escapeHtml(notes.join('；'))}</div>` : ''}
    </div>
    ${info.count === 0 ? `<div class="emp-export-empty">${icon('info', 15)}<span>所选时间范围内没有成员调用记录，暂无可导出数据</span></div>` : ''}
    <div class="pop-options" role="group" aria-label="导出格式">
      <button type="button" class="pop-option emp-export-opt" data-export-format="xlsx"${disabledAttr}>
        <span class="pop-option-icon" aria-hidden="true">${icon('list', 16)}</span>
        <span class="pop-option-main">
          <span class="pop-option-label">导出 Excel（.xlsx）</span>
          <span class="pop-option-note">含占比与合计，可用 Excel / WPS 打开</span>
        </span>
      </button>
      <button type="button" class="pop-option emp-export-opt" data-export-format="png"${disabledAttr}>
        <span class="pop-option-icon" aria-hidden="true">${icon('overview', 16)}</span>
        <span class="pop-option-main">
          <span class="pop-option-label">导出图片（.png）</span>
          <span class="pop-option-note">按消费排序的表格长图，适合直接转发</span>
        </span>
      </button>
    </div>`;
  showPopover({
    kind: 'export-members',
    trigger,
    className: 'popover--export',
    html,
    onMount(pop, close) {
      pop.querySelectorAll('[data-export-format]').forEach((btn) => {
        btn.addEventListener('click', (event) => {
          event.preventDefault();
          event.stopPropagation();
          if (btn.disabled) return;
          const fmt = btn.getAttribute('data-export-format');
          close(false);
          if (fmt === 'png') exportMembersPNG();
          else exportMembersExcel();
        });
      });
    },
  });
}

async function exportMembersExcel() {
  if (state.exportingMembers) return;
  if (!state.data || state.loading) return;
  const info = memberExportDataset();
  if (!info.count) {
    toast('当前时间范围内没有成员调用记录，暂无可导出数据', 'info');
    return;
  }
  state.exportingMembers = true;
  updateMemberExportButton();
  try {
    const qs = buildQuery(buildApiQuery());
    const filename = await downloadFile(`/api/admin/dashboard/member-usage/export${qs ? '?' + qs : ''}`, memberExportFilename('xlsx'));
    toast(`已开始下载 ${filename}（${info.count} 位成员）`, 'success');
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    toast(`导出失败：${(error && error.message) || '请稍后重试'}`, 'error');
  } finally {
    state.exportingMembers = false;
    updateMemberExportButton();
  }
}

function _canvasRoundRect(ctx, x, y, w, h, r) {
  const radius = Math.max(0, Math.min(r, w / 2, h / 2));
  ctx.beginPath();
  ctx.moveTo(x + radius, y);
  ctx.lineTo(x + w - radius, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + radius);
  ctx.lineTo(x + w, y + h - radius);
  ctx.quadraticCurveTo(x + w, y + h, x + w - radius, y + h);
  ctx.lineTo(x + radius, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - radius);
  ctx.lineTo(x, y + radius);
  ctx.quadraticCurveTo(x, y, x + radius, y);
  ctx.closePath();
}

function _canvasFitText(ctx, text, maxWidth) {
  const s = String(text || '');
  if (ctx.measureText(s).width <= maxWidth) return s;
  // Operate on Unicode code points (never split an emoji surrogate pair) with binary search.
  const chars = Array.from(s);
  let lo = 1;
  let hi = Math.max(1, chars.length - 1);
  while (lo < hi) {
    const mid = Math.ceil((lo + hi) / 2);
    if (ctx.measureText(chars.slice(0, mid).join('') + '…').width <= maxWidth) lo = mid;
    else hi = mid - 1;
  }
  return chars.slice(0, lo).join('') + '…';
}

const EXPORT_AVATAR_PALETTE = [
  ['#EEF2FF', '#4338CA'], ['#ECFEFF', '#0E7490'], ['#ECFDF5', '#047857'],
  ['#FFFBEB', '#B45309'], ['#FFF1F2', '#BE123C'], ['#F5F3FF', '#6D28D9'],
  ['#F0F9FF', '#0369A1'], ['#FEF2F2', '#DC2626'],
];

/** Draw a self-contained high-DPI PNG report of member usage (spend desc, non-zero members only). */
function drawMemberExportCanvas(info, rangeOverride = null) {
  const W = 1200;
  const cardX = 24;
  const cardW = W - cardX * 2;
  const L = 64;
  const R = W - L;
  const rowH = 64;
  const headerTop = 168;
  const headerH = 44;
  const bodyTop = headerTop + headerH;
  const sumH = 56;
  const H = bodyTop + info.count * rowH + sumH + 68;
  // Keep output sharp (2x) for normal tables while staying under browser canvas limits for very large N.
  // Respect both maximum side length and total pixel budget (Safari ~16MP canvas area).
  const scale = Math.max(0.5, Math.min(2, 15000 / Math.max(H, 1), Math.sqrt(14000000 / Math.max(W * H, 1))));

  const canvas = document.createElement('canvas');
  canvas.width = Math.round(W * scale);
  canvas.height = Math.round(H * scale);
  const ctx = canvas.getContext('2d');
  if (!ctx) throw new Error('当前浏览器不支持 Canvas 绘图');
  const fontStack = '"Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", system-ui, -apple-system, "Segoe UI", sans-serif';
  const font = (weight, size) => `${weight} ${size}px ${fontStack}`;

  ctx.scale(scale, scale);
  ctx.fillStyle = '#F4F6FA';
  ctx.fillRect(0, 0, W, H);

  // Card surface
  ctx.save();
  _canvasRoundRect(ctx, cardX, 24, cardW, H - 48, 16);
  ctx.fillStyle = '#FFFFFF';
  ctx.fill();
  ctx.lineWidth = 1;
  ctx.strokeStyle = '#E5E9F2';
  ctx.stroke();
  ctx.restore();

  const { start, end } = rangeOverride || memberExportDateRange();
  const days = daysInRange(start, end) || 0;
  const brandName = (BRAND && BRAND.name) || 'MyAPI';
  const nowText = formatDateTime(Date.now() / 1000);

  // Brand badge + header
  ctx.save();
  _canvasRoundRect(ctx, L, 48, 36, 36, 10);
  ctx.fillStyle = '#2563EB';
  ctx.fill();
  ctx.fillStyle = '#FFFFFF';
  [7, 11, 7].forEach((barW, i) => {
    const bx = L + 7 + i * 9;
    const bh = i === 0 ? 12 : (i === 1 ? 20 : 15);
    _canvasRoundRect(ctx, bx, 48 + (36 - bh) / 2, 5, bh, 2);
    ctx.fill();
  });
  ctx.fillStyle = '#64748B';
  ctx.font = font(600, 14);
  ctx.textAlign = 'left';
  ctx.textBaseline = 'alphabetic';
  ctx.fillText(brandName, L + 46, 72);
  const bw = ctx.measureText(brandName).width;
  ctx.fillStyle = '#94A3B8';
  ctx.font = font(400, 13);
  ctx.fillText('  ·  数据总览', L + 46 + bw, 72);

  ctx.textAlign = 'right';
  ctx.font = font(400, 13);
  ctx.fillStyle = '#94A3B8';
  ctx.fillText(`导出时间：${nowText}`, R, 66);
  ctx.font = font(600, 13);
  ctx.fillStyle = '#2563EB';
  ctx.fillText(`共 ${info.count} 位有记录成员`, R, 94);

  ctx.textAlign = 'left';
  ctx.font = font(700, 28);
  ctx.fillStyle = '#0F172A';
  ctx.fillText('成员用量排行', L, 120);
  ctx.font = font(400, 14);
  ctx.fillStyle = '#64748B';
  ctx.fillText(`时间范围：${start} 至 ${end}${days ? `（共 ${days} 天）` : ''} · 按花费金额从高到低排列`, L, 146);
  ctx.restore();

  // Column header band
  ctx.save();
  ctx.fillStyle = '#F1F5F9';
  _canvasRoundRect(ctx, L - 12, headerTop, (R - L) + 24, headerH, 8);
  ctx.fill();
  ctx.font = font(600, 13);
  ctx.fillStyle = '#475569';
  ctx.textBaseline = 'alphabetic';
  const headY = headerTop + 27;
  const cols = [
    { title: '排名', x: 88, align: 'center' },
    { title: '成员', x: 166, align: 'left' },
    { title: '消费金额', x: 548, align: 'right' },
    { title: '占比', x: 668, align: 'right' },
    { title: '调用次数', x: 808, align: 'right' },
    { title: 'Tokens', x: 968, align: 'right' },
    { title: '成功率', x: 1112, align: 'right' },
  ];
  cols.forEach((c) => {
    ctx.textAlign = c.align;
    ctx.fillText(c.title, c.x, headY);
  });
  ctx.restore();

  // Data rows
  info.rows.forEach((emp, i) => {
    const top = bodyTop + i * rowH;
    const mid = top + rowH / 2;
    ctx.save();
    if (i % 2 === 1) {
      ctx.fillStyle = '#FAFBFD';
      ctx.fillRect(L - 12, top, (R - L) + 24, rowH);
    }
    ctx.strokeStyle = '#EEF2F7';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(L - 12, top + rowH);
    ctx.lineTo(R + 12, top + rowH);
    ctx.stroke();

    // Rank (top 3 badges)
    if (i < 3) {
      const badgeBg = i === 0 ? '#2563EB' : (i === 1 ? '#E0E7FF' : '#FEF3C7');
      const badgeFg = i === 0 ? '#FFFFFF' : (i === 1 ? '#3730A3' : '#92400E');
      ctx.fillStyle = badgeBg;
      _canvasRoundRect(ctx, 88 - 13, mid - 13, 26, 26, 8);
      ctx.fill();
      ctx.fillStyle = badgeFg;
      ctx.font = font(700, 14);
    } else {
      ctx.fillStyle = '#64748B';
      ctx.font = font(500, 14);
    }
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(String(i + 1), 88, mid + 0.5);

    // Avatar + member name / username
    const pal = EXPORT_AVATAR_PALETTE[Math.abs(Number(emp.id) || 0) % EXPORT_AVATAR_PALETTE.length];
    ctx.fillStyle = pal[0];
    ctx.beginPath();
    ctx.arc(132, mid, 17, 0, Math.PI * 2);
    ctx.fill();
    const name = emp.display_name || emp.username || `成员 #${emp.id}`;
    const chars = Array.from(name);
    const initials = chars.length >= 2 ? chars.slice(0, 2).join('') : (chars[0] || '?');
    ctx.fillStyle = pal[1];
    ctx.font = font(600, initials.length > 1 ? 11 : 14);
    ctx.textAlign = 'center';
    ctx.fillText(initials, 132, mid + 0.5);

    ctx.textAlign = 'left';
    ctx.fillStyle = '#0F172A';
    ctx.font = font(600, 15);
    ctx.fillText(_canvasFitText(ctx, name, 232), 162, mid - 8);
    ctx.fillStyle = '#94A3B8';
    ctx.font = font(400, 12);
    ctx.fillText(_canvasFitText(ctx, `@${emp.username || ''}`, 232), 162, mid + 13);

    // Numbers
    ctx.textAlign = 'right';
    ctx.textBaseline = 'alphabetic';
    ctx.fillStyle = '#0F172A';
    ctx.font = font(700, 16);
    ctx.fillText(formatMoney(emp.period_spend, 2), 548, mid + 5);

    const share = emp.export_share_pct != null
      ? Number(emp.export_share_pct)
      : (info.totalSpend > 0 ? (Number(emp.period_spend) || 0) / info.totalSpend * 100 : null);
    ctx.fillStyle = '#475569';
    ctx.font = font(400, 14);
    ctx.fillText(share === null ? '—' : formatPercent(share, 1), 668, mid + 5);

    ctx.fillStyle = '#334155';
    ctx.font = font(400, 14);
    ctx.fillText(formatNumber(emp.period_calls), 808, mid + 5);
    ctx.fillText(formatTokens(emp.period_tokens), 968, mid + 5);

    const rate = emp.success_rate === null || emp.success_rate === undefined ? null : Number(emp.success_rate);
    ctx.fillStyle = rate === null ? '#94A3B8' : (rate < 90 ? '#DC2626' : (rate < 97 ? '#B45309' : '#15803D'));
    ctx.fillText(rate === null ? '—' : formatPercent(rate, 1), 1112, mid + 5);
    ctx.restore();
  });

  // Summary row
  const sumY = bodyTop + info.count * rowH;
  ctx.save();
  ctx.fillStyle = '#F8FAFC';
  ctx.fillRect(L - 12, sumY, (R - L) + 24, sumH);
  ctx.fillStyle = '#CBD5E1';
  ctx.fillRect(L - 12, sumY, (R - L) + 24, 2);
  const sumTextY = sumY + 33;
  ctx.textBaseline = 'alphabetic';
  ctx.textAlign = 'left';
  ctx.fillStyle = '#0F172A';
  ctx.font = font(600, 15);
  ctx.fillText(`合计（${info.count} 人）`, L, sumTextY);
  ctx.textAlign = 'right';
  ctx.font = font(700, 16);
  ctx.fillText(formatMoney(info.totalSpend, 2), 548, sumTextY);
  ctx.font = font(600, 14);
  ctx.fillStyle = '#475569';
  ctx.fillText(formatPercent((info.totalShare != null ? info.totalShare : (info.totalSpend > 0 ? 1 : 0)) * 100, 1), 668, sumTextY);
  ctx.fillStyle = '#0F172A';
  ctx.fillText(formatNumber(info.totalCalls), 808, sumTextY);
  ctx.fillText(formatTokens(info.totalTokens), 968, sumTextY);
  ctx.fillText(info.overallRate === null ? '—' : formatPercent(info.overallRate, 1), 1112, sumTextY);

  // Footer note
  const footY = sumY + sumH + 38;
  ctx.textAlign = 'left';
  ctx.font = font(400, 12.5);
  ctx.fillStyle = '#94A3B8';
  ctx.fillText('仅统计所选时间范围内有调用记录的成员，已排除无调用记录成员', L, footY);
  ctx.textAlign = 'right';
  ctx.fillText(brandName, R, footY);
  ctx.restore();

  return canvas;
}

async function exportMembersPNG() {
  if (state.exportingMembers) return;
  if (!state.data || state.loading) return;
  state.exportingMembers = true;
  updateMemberExportButton();
  try {
    // Fetch from the same server dataset used to build the .xlsx so PNG and Excel
    // always share row order, exact numbers, shares and summary (and reflect the latest logs).
    const qs = buildQuery(Object.assign({}, buildApiQuery(), { format: 'json' }));
    const data = await api(`/api/admin/dashboard/member-usage/export${qs ? '?' + qs : ''}`);
    const rowsIn = data && Array.isArray(data.rows) ? data.rows : [];
    if (!rowsIn.length) {
      toast('当前时间范围内没有成员调用记录，未生成图片', 'info');
      return;
    }
    const s = (data && data.summary) || {};
    const info = {
      rows: rowsIn.map((r) => ({
        id: r.id,
        display_name: r.display_name || r.username || '',
        username: r.username || '',
        period_spend: Number(r.spend) || 0,
        period_calls: Number(r.calls) || 0,
        period_tokens: Number(r.tokens) || 0,
        export_share_pct: (Number(r.share) || 0) * 100,
        success_rate: (r.success_rate === null || r.success_rate === undefined) ? null : Number(r.success_rate) * 100,
      })),
      count: rowsIn.length,
      totalSpend: Number(s.spend) || 0,
      totalCalls: Number(s.calls) || 0,
      totalTokens: Number(s.tokens) || 0,
      overallRate: (s.success_rate === null || s.success_rate === undefined) ? null : Number(s.success_rate) * 100,
      totalShare: Number(s.share) || 0,
    };
    const rangeInfo = (data && data.range && data.range.start && data.range.end)
      ? { start: data.range.start, end: data.range.end }
      : memberExportDateRange();
    const canvas = drawMemberExportCanvas(info, rangeInfo);
    const blob = await new Promise((resolve, reject) => {
      try {
        canvas.toBlob((b) => { if (b) resolve(b); else reject(new Error('图片生成失败')); }, 'image/png');
      } catch (err) {
        reject(err);
      }
    });
    const name = memberExportFilename('png', rangeInfo);
    const objectUrl = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = objectUrl;
    link.download = name;
    link.rel = 'noopener';
    link.style.display = 'none';
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 10000);
    toast(`已开始下载 ${name}（${rowsIn.length} 位成员）`, 'success');
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    toast(`导出图片失败：${(error && error.message) || '请稍后重试'}`, 'error');
  } finally {
    state.exportingMembers = false;
    updateMemberExportButton();
  }
}

async function exportCSV() {
  if (state.exporting || state.loading || !state.data) return;
  state.exporting = true;
  updateHeaderUI();
  try {
    const qs = buildQuery(buildApiQuery());
    const filename = await downloadFile(`/api/admin/dashboard/export${qs ? '?' + qs : ''}`);
    toast(`已开始下载 ${filename}`, 'success');
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    toast(`导出失败：${(error && error.message) || '请稍后重试'}`, 'error');
  } finally {
    state.exporting = false;
    updateHeaderUI();
  }
}

function resetFilters() {
  closePopover(false);
  closeEmployeeDrawer({ restoreFocus: false });
  state.preset = '30d';
  const d = presetDates('30d');
  state.start = d.start;
  state.end = d.end;
  state.employeeId = null;
  state.tokenId = null;
  state.search = '';
  state.statusFilter = 'all';
  state.showAll = false;
  updateFilterUI();
  load('filter');
}

function clearTableFilters(focusSearch = false) {
  state.search = '';
  state.statusFilter = 'all';
  state.showAll = false;
  if (state.root) {
    const input = state.root.querySelector('#emp-search');
    if (input) {
      input.value = '';
      if (focusSearch) { try { input.focus({ preventScroll: true }); } catch { /* noop */ } }
    }
    const clearBtn = state.root.querySelector('.emp-search .search-clear');
    if (clearBtn) clearBtn.hidden = true;
  }
  updateFilterUI();
  renderEmployeesTable();
}

function clearSearch() {
  state.search = '';
  if (state.root) {
    const input = state.root.querySelector('#emp-search');
    if (input) { input.value = ''; try { input.focus({ preventScroll: true }); } catch { /* noop */ } }
    const clearBtn = state.root.querySelector('.emp-search .search-clear');
    if (clearBtn) clearBtn.hidden = true;
  }
  renderEmployeesTable();
}

function setMetric(metric) {
  if (!['spend', 'calls', 'tokens'].includes(metric) || state.metric === metric) return;
  state.metric = metric;
  updateChart({ animate: true });
}

function setDimension(dimension) {
  if (!['employee', 'channel', 'model'].includes(dimension) || state.dimension === dimension) return;
  state.dimension = dimension;
  updateChart({ animate: true });
}

function openEmployeeFromElement(el) {
  const id = Number(el && el.dataset ? el.dataset.employeeId : NaN);
  if (!Number.isFinite(id)) return;
  openEmployeeDrawer(id, { employee: findEmployee(id) });
}

function onRootClick(event) {
  const target = event.target instanceof Element ? event.target : null;
  if (!target || !state.root || !state.root.contains(target)) return;

  const filterBtn = target.closest('[data-filter]');
  if (filterBtn && state.root.contains(filterBtn)) {
    event.preventDefault();
    openFilterPopover(filterBtn.dataset.filter, filterBtn);
    return;
  }

  const attn = target.closest('[data-attn-type]');
  if (attn && state.root.contains(attn)) {
    event.preventDefault();
    if (attn.dataset.attnType === 'employee') {
      const id = Number(attn.dataset.employeeId);
      openEmployeeDrawer(id, { employee: findEmployee(id) });
    } else if (attn.dataset.attnType === 'channel') {
      navigateTo('#/channels');
    }
    return;
  }

  const metricBtn = target.closest('[data-metric]');
  if (metricBtn && state.root.contains(metricBtn)) {
    event.preventDefault();
    setMetric(metricBtn.dataset.metric);
    return;
  }
  const dimBtn = target.closest('[data-dimension]');
  if (dimBtn && state.root.contains(dimBtn)) {
    event.preventDefault();
    setDimension(dimBtn.dataset.dimension);
    return;
  }

  const actionEl = target.closest('[data-action]');
  if (!actionEl || !state.root.contains(actionEl)) return;
  const action = actionEl.dataset.action;
  switch (action) {
    case 'refresh': manualRefresh(); break;
    case 'export': exportCSV(); break;
    case 'export-members': openMemberExportPopover(actionEl); break;
    case 'toggle-auto': toggleAuto(); break;
    case 'reset-filters': resetFilters(); break;
    case 'retry-load': load('filter'); break;
    case 'retry-refresh': load('refresh'); break;
    case 'dismiss-notice': state.refreshError = null; renderNotice(); break;
    case 'clear-search': clearSearch(); break;
    case 'clear-table-filters': clearTableFilters(false); break;
    case 'clear-filters': resetFilters(); break;
    case 'toggle-show-all':
      state.showAll = !state.showAll;
      renderEmployeesTable();
      break;
    case 'reload-health':
      state.healthError = false;
      updateHealthUI();
      loadHealth();
      break;
    case 'open-employee': openEmployeeFromElement(actionEl); break;
    default: break;
  }
}

function onRootInput(event) {
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (target.id === 'emp-search') {
    state.search = target.value || '';
    const clearBtn = state.root && state.root.querySelector('.emp-search .search-clear');
    if (clearBtn) clearBtn.hidden = !state.search;
    renderEmployeesTable();
  }
}

function onRootKeydown(event) {
  const target = event.target instanceof Element ? event.target : null;
  if (!target || !state.root) return;

  const segBtn = target.closest('.seg-btn');
  if (segBtn && ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) {
    const seg = segBtn.closest('.segmented');
    if (!seg) return;
    const btns = Array.from(seg.querySelectorAll('.seg-btn'));
    const idx = btns.indexOf(segBtn);
    if (idx < 0 || btns.length < 2) return;
    let next = idx;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = (idx - 1 + btns.length) % btns.length;
    else if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = (idx + 1) % btns.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = btns.length - 1;
    event.preventDefault();
    btns[next].focus();
    btns[next].click();
    return;
  }

  const row = target.closest('.emp-row, .emp-mcard');
  if (row && (event.key === 'Enter' || event.key === ' ')) {
    if (target === row || !target.closest('button, a, input, select, textarea')) {
      event.preventDefault();
      openEmployeeFromElement(row);
    }
  }
}

/* --------------------------------------------------------------------------
 * Timers / lifecycle
 * ------------------------------------------------------------------------ */
function stopAutoTimer() {
  if (state.autoTimer) { clearInterval(state.autoTimer); state.autoTimer = null; }
}
function startAutoTimer() {
  stopAutoTimer();
  state.autoTimer = setInterval(() => {
    if (document.visibilityState !== 'visible') return;
    if (!state.initialized || !state.autoRefresh || state.loading || state.refreshing || !state.data) return;
    load('auto');
  }, AUTO_REFRESH_MS);
}

function onVisibilityChange() {
  if (document.visibilityState !== 'visible') return;
  if (!state.initialized || !state.autoRefresh || state.loading || state.refreshing || !state.data) return;
  if (Date.now() - (state.lastAttemptAt || 0) > 15000) load('auto');
}

function onWindowResize() {
  if (state.resizeRaf) return;
  state.resizeRaf = requestAnimationFrame(() => {
    state.resizeRaf = 0;
    positionSegThumbs();
    fitKpiNumbers();
    if (activePopover) positionPopover(activePopover.el, activePopover.trigger);
  });
}

/* --------------------------------------------------------------------------
 * Employee usage drawer
 * ------------------------------------------------------------------------ */
function drawerFocusables() {
  if (!drawerState.panel) return [];
  return Array.from(drawerState.panel.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'))
    .filter((el) => {
      if (el.hasAttribute('hidden') || el.getAttribute('aria-hidden') === 'true') return false;
      const style = window.getComputedStyle(el);
      return style.display !== 'none' && style.visibility !== 'hidden';
    });
}

function onDrawerKeydown(event) {
  if (!drawerState.open) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    event.stopPropagation();
    closeEmployeeDrawer();
    return;
  }
  if (event.key === 'Tab') {
    const panel = drawerState.panel;
    if (!panel) return;
    const focusables = drawerFocusables();
    if (!focusables.length) {
      event.preventDefault();
      panel.focus({ preventScroll: true });
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (!panel.contains(active)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus({ preventScroll: true });
    } else if (event.shiftKey && active === first) {
      event.preventDefault();
      last.focus({ preventScroll: true });
    } else if (!event.shiftKey && active === last) {
      event.preventDefault();
      first.focus({ preventScroll: true });
    }
  }
}

function onDrawerRouteChange() {
  if (drawerState.open) closeEmployeeDrawer({ restoreFocus: false });
}

function drawerSkeletonHTML() {
  return `<div class="drawer-skeleton" aria-busy="true" aria-label="正在加载成员用量">
    <div class="skeleton" style="height:150px;border-radius:18px"></div>
    <div class="drawer-sk-metrics">
      <div class="skeleton" style="height:82px;border-radius:16px"></div>
      <div class="skeleton" style="height:82px;border-radius:16px"></div>
      <div class="skeleton" style="height:82px;border-radius:16px"></div>
      <div class="skeleton" style="height:82px;border-radius:16px"></div>
    </div>
    <div class="skeleton" style="height:214px;border-radius:18px"></div>
    <div class="skeleton" style="height:200px;border-radius:18px"></div>
    <div class="skeleton" style="height:226px;border-radius:18px"></div>
    <span class="sr-only">正在加载成员用量…</span>
  </div>`;
}

function drawerHeaderHTML(emp) {
  const name = employeeName(emp);
  const loaded = !!drawerState.data;
  return `<div class="drawer-head-inner">
    <div class="drawer-person">
      ${renderAvatar(name, { size: 46, ring: true })}
      <div class="drawer-person-info">
        <div class="drawer-name-row">
          <h2 class="drawer-name" id="emp-drawer-title">${escapeHtml(name)}</h2>
          ${emp.is_admin ? '<span class="emp-tag is-admin">管理员</span>' : ''}
          ${emp.deleted ? '<span class="emp-tag is-off">已删除</span>' : (Number(emp.status) === 2 ? '<span class="emp-tag is-off">已停用</span>' : '')}
        </div>
        <div class="drawer-sub">
          <span>@${escapeHtml(emp.username || '')}</span>
        </div>
      </div>
    </div>
    <div class="drawer-head-actions">
      ${loaded ? `<button type="button" class="btn btn-outline btn-sm drawer-logs-btn" data-drawer-action="open-logs" aria-label="查看该成员的用量明细" title="查看该成员的用量明细">${icon('list', 15)}<span>查看明细</span></button>` : ''}
      <button type="button" class="icon-btn sm bare drawer-close-btn" data-drawer-close aria-label="关闭成员详情" title="关闭（Esc）">${icon('close', 18)}</button>
    </div>
  </div>`;
}

function drawerMetricsHTML(summary = {}, data = {}) {
  const hourly = rangeIsHourly(data.range);
  const hasActive = summary.active_days != null || summary.active_buckets != null;
  const items = [
    { label: hourly ? '时段消费' : '周期消费', value: formatMoney(summary.spend, 2), sub: hasActive ? activeCaption(summary, hourly) : '—', iconName: 'coins', tone: 'blue' },
    { label: '调用次数', value: formatNumber(summary.calls), sub: Number(summary.failed_calls) > 0 ? `失败 ${formatNumber(summary.failed_calls)} 次` : '全部成功', iconName: 'activity', tone: 'violet' },
    { label: 'Tokens', value: formatTokens(summary.tokens), sub: `输入 ${formatTokens(summary.prompt_tokens)} · 输出 ${formatTokens(summary.completion_tokens)}`, iconName: 'cpu', tone: 'cyan', title: `${formatNumber(summary.tokens)} tokens` },
    { label: '成功率', value: formatPercent(summary.success_rate, 1), sub: summary.avg_latency_ms != null ? `平均耗时 ${formatMs(summary.avg_latency_ms)}` : '暂无耗时数据', iconName: 'check-circle', tone: 'green' },
  ];
  return `<div class="drawer-metrics">${items.map((it) => `<div class="drawer-metric" title="${escapeHtml(`${it.label}：${it.value} · ${it.sub}`)}">
      <div class="drawer-metric-top"><span class="drawer-metric-label">${escapeHtml(it.label)}</span><span class="drawer-metric-icon tone-${it.tone}" aria-hidden="true">${icon(it.iconName, 14)}</span></div>
      <div class="drawer-metric-value">${escapeHtml(it.value)}</div>
      <div class="drawer-metric-sub">${escapeHtml(it.sub)}</div>
    </div>`).join('')}</div>`;
}

function buildDrawerTrend(data) {
  const rawBuckets = (data && data.trend && Array.isArray(data.trend.buckets)) ? data.trend.buckets : [];
  const buckets = rawBuckets.map((b) => {
    const spend = Number(b.spend) || 0;
    return {
      date: b.date || '',
      label: b.label || shortDate(b.date),
      total: { spend },
      values: spend > 0 ? { spend: { spend } } : {},
    };
  });
  const totalSpend = Number(data && data.trend && data.trend.totals && data.trend.totals.spend);
  return {
    series: [{ key: 'spend', label: '消费', color: 0, is_other: false, total: { spend: Number.isFinite(totalSpend) ? totalSpend : 0 } }],
    buckets,
  };
}

function drawerTrendHTML(data) {
  const summary = data.summary || {};
  const totals = (data.trend && data.trend.totals) || {};
  const total = Number.isFinite(Number(totals.spend)) ? Number(totals.spend) : Number(summary.spend) || 0;
  const trend = buildDrawerTrend(data);
  const hasData = trendHasData(trend, 'spend');
  const hourly = rangeIsHourly(data.range) || (data.trend && data.trend.granularity === 'hour');
  const unitText = hourly ? '每小时消费（元）' : '每日消费（元）';
  return `<section class="drawer-section drawer-trend-section" aria-label="消费趋势">
    <div class="drawer-section-head">
      <div>
        <h3 class="drawer-h3">消费趋势</h3>
        <p class="drawer-h-sub">${escapeHtml(drawerRangeLabel(data))} · ${unitText}</p>
      </div>
      <div class="drawer-trend-total"><span>合计</span><b>${escapeHtml(formatMoney(total, 2))}</b></div>
    </div>
    ${hasData
      ? '<div class="chart-host chart-host--drawer" id="drawer-chart-host"></div>'
      : `<div class="drawer-inline-empty">${icon('overview', 18)}<span>${hourly ? '所选时段暂无消费记录' : '所选区间暂无消费记录'}</span></div>`}
  </section>`;
}

function drawerBreakdownBlock(title, iconName, rows, { full = false } = {}) {
  const list = Array.isArray(rows) ? rows : [];
  const shown = list.slice(0, 5);
  const rest = list.slice(5);
  let body = '';
  if (!list.length) {
    body = '<div class="bd-empty">所选区间暂无数据</div>';
  } else {
    body = shown.map((row, idx) => {
      const shareRaw = Number(row.share);
      const share = Number.isFinite(shareRaw) ? Math.max(0, Math.min(100, shareRaw)) : 0;
      const color = PALETTE_FOR_BREAKDOWN[idx % PALETTE_FOR_BREAKDOWN.length];
      return `<div class="bd-row">
        <div class="bd-row-head">
          <span class="bd-label"><span class="bd-dot" style="background:${color}" aria-hidden="true"></span><span class="truncate" title="${escapeHtml(row.label || row.key || '')}">${escapeHtml(row.label || row.key || '未知')}</span></span>
          <span class="bd-val"><span class="bd-amount">${escapeHtml(formatMoney(row.spend, 2))}</span><span class="bd-share">${escapeHtml(formatPercent(shareRaw, 1))}</span></span>
        </div>
        <div class="bd-track" aria-hidden="true"><span class="bd-fill" style="width:${share.toFixed(1)}%;background:${color}"></span></div>
      </div>`;
    }).join('');
    if (rest.length) {
      const restShare = rest.reduce((sum, r) => sum + (Number(r.share) || 0), 0);
      body += `<div class="bd-more">另有 ${rest.length} 项 · 合计占比 ${escapeHtml(formatPercent(restShare, 1))}</div>`;
    }
  }
  return `<div class="bd-block${full ? ' bd-block-full' : ''}">
    <div class="bd-head"><span class="bd-title">${icon(iconName, 14)}${escapeHtml(title)}</span><span class="bd-count">${list.length} 项</span></div>
    ${body}
  </div>`;
}

const PALETTE_FOR_BREAKDOWN = ['#3964fe', '#6e8bff', '#2f9e9a', '#59b3d9', '#e6a23c', '#e07a5f', '#c97b9a'];

function drawerBreakdownsHTML(data = {}) {
  const breakdowns = data.breakdowns || {};
  const rangeText = drawerRangeLabel(data);
  const models = Array.isArray(breakdowns.models) ? breakdowns.models : [];
  const channels = Array.isArray(breakdowns.channels) ? breakdowns.channels : [];
  const tokens = Array.isArray(breakdowns.tokens) ? breakdowns.tokens : [];
  return `<section class="drawer-section" aria-label="消费构成">
    <div class="drawer-section-head">
      <div><h3 class="drawer-h3">消费构成</h3><p class="drawer-h-sub">按消费金额占比 · ${escapeHtml(rangeText)}</p></div>
    </div>
    <div class="breakdown-grid">
      ${drawerBreakdownBlock('按模型', 'cpu', models)}
      ${drawerBreakdownBlock('按渠道', 'route', channels)}
      ${tokens.length ? drawerBreakdownBlock('按 API Key', 'key', tokens, { full: true }) : ''}
    </div>
  </section>`;
}

function drawerLogsHTML(data) {
  const logs = Array.isArray(data.recent_logs) ? data.recent_logs : [];
  const list = logs.slice(0, 8);
  let body = '';
  if (!list.length) {
    body = `<div class="drawer-inline-empty">${icon('list', 18)}<span>所选区间暂无调用记录</span></div>`;
  } else {
    body = `<ul class="recent-log-list">${list.map((log) => {
      const ok = Number(log.status) === 1;
      const spend = Number(log.spend) || 0;
      const tokens = (Number(log.prompt_tokens) || 0) + (Number(log.completion_tokens) || 0) + (Number(log.cache_read_tokens) || 0);
      const model = log.model_name || log.upstream_model || '未知模型';
      const upstream = log.upstream_model && log.upstream_model !== log.model_name ? log.upstream_model : '';
      const errorMsg = log.error_message || log.error_code || '';
      const timeTitle = formatDateTime(log.created_at, { seconds: true });
      return `<li class="recent-log${ok ? '' : ' is-error'}">
        <span class="log-dot" aria-hidden="true"></span>
        <div class="log-main">
          <div class="log-line1">
            <span class="log-model">${escapeHtml(model)}</span>
            ${upstream ? `<span class="log-upstream" title="上游模型">→ ${escapeHtml(upstream)}</span>` : ''}
            ${log.endpoint ? `<span class="log-endpoint" title="接口端点">${escapeHtml(log.endpoint)}</span>` : ''}
            <span class="log-time" title="${escapeHtml(timeTitle)}">${escapeHtml(formatTime(log.created_at))}</span>
          </div>
          <div class="log-line2">
            <span class="log-status ${ok ? 'is-ok' : 'is-bad'}">${ok ? '成功' : '失败'}</span>
            <span class="dot" aria-hidden="true">·</span><span>${escapeHtml(formatTokens(tokens))} tokens</span>
            ${log.channel_name ? `<span class="dot" aria-hidden="true">·</span><span>${escapeHtml(log.channel_name)}</span>` : ''}
            ${!ok && errorMsg ? `<span class="dot" aria-hidden="true">·</span><span class="log-error" title="${escapeHtml(errorMsg)}">${escapeHtml(errorMsg)}</span>` : ''}
          </div>
        </div>
        <span class="log-amount">${escapeHtml(formatMoney(spend, spend > 0 && spend < 0.01 ? 4 : 2))}</span>
      </li>`;
    }).join('')}</ul>`;
  }
  return `<section class="drawer-section" aria-label="最近调用">
    <div class="drawer-section-head">
      <div><h3 class="drawer-h3">最近调用</h3><p class="drawer-h-sub">${list.length ? `所选区间最近 ${list.length} 条记录` : '所选区间调用记录'}</p></div>
      <button type="button" class="btn-link" data-drawer-action="open-logs">查看全部明细 ${icon('arrow-right', 13)}</button>
    </div>
    ${body}
  </section>`;
}

function restoreDrawerFocus(head) {
  if (!drawerState.open || !drawerState.panel) return;
  const active = document.activeElement;
  // Keep focus where it is while it is still inside the panel; only recover when the
  // previously focused node was replaced (e.g. the close button re-rendered on data load).
  if (active && active !== document.body && drawerState.panel.contains(active)) return;
  const target = (head && head.querySelector('.drawer-close-btn')) || drawerState.panel;
  if (target) { try { target.focus({ preventScroll: true }); } catch { /* noop */ } }
}

function renderDrawer() {
  if (!drawerState.layer) return;
  const head = drawerState.layer.querySelector('.drawer-head');
  const body = drawerState.layer.querySelector('.drawer-body');
  if (!head || !body) return;
  if (drawerState.chart) {
    try { drawerState.chart.destroy(); } catch { /* noop */ }
    drawerState.chart = null;
  }
  const data = drawerState.data;
  const emp = (data && data.employee) || drawerState.fallback || { display_name: '成员用量', username: '' };
  head.innerHTML = drawerHeaderHTML(emp);
  if (drawerState.loading || (!data && !drawerState.error)) {
    body.innerHTML = drawerSkeletonHTML();
    restoreDrawerFocus(head);
    return;
  }
  if (drawerState.error) {
    body.innerHTML = `<div class="state is-error drawer-error" role="alert">
      <span class="state-icon" aria-hidden="true">${icon('alert', 22)}</span>
      <div class="state-title">无法加载成员用量</div>
      <p class="state-desc">${escapeHtml(drawerState.error)}</p>
      <div class="state-actions">
        <button type="button" class="btn btn-primary btn-sm" data-drawer-action="retry">${icon('refresh', 15)}重试</button>
        <button type="button" class="btn btn-outline btn-sm" data-drawer-close>关闭</button>
      </div>
    </div>`;
    restoreDrawerFocus(head);
    return;
  }
  const range = data.range || {};
  const hourly = rangeIsHourly(range);
  const rangeText = range.start && range.end
    ? (hourly
      ? `${range.start}${range.start === range.end ? '' : ' 至 ' + range.end}，按小时统计`
      : `${range.start} 至 ${range.end}，共 ${range.days || '—'} 天`)
    : '—';
  body.innerHTML = `<div class="drawer-content">
    ${drawerMetricsHTML(data.summary || {}, data)}
    ${drawerTrendHTML(data)}
    ${drawerBreakdownsHTML(data)}
    ${drawerLogsHTML(data)}
    <div class="drawer-foot-note">统计区间 ${escapeHtml(rangeText)}</div>
  </div>`;

  // Mini spend chart (reuses the main chart component).
  const chartHost = body.querySelector('#drawer-chart-host');
  if (chartHost) {
    const trend = buildDrawerTrend(data);
    if (trendHasData(trend, 'spend')) {
      try {
        drawerState.chart = new StackedBarChart(chartHost, {
          metric: 'spend',
          compact: true,
          ariaLabel: hourly ? '每小时消费趋势' : '每日消费趋势',
        });
        drawerState.chart.setData(trend, { metric: 'spend', animate: true });
      } catch { drawerState.chart = null; }
    }
  }
  restoreDrawerFocus(head);
}

async function loadDrawerData(id) {
  const seq = ++drawerState.seq;
  if (drawerState.abort) { try { drawerState.abort.abort(); } catch { /* noop */ } }
  const ctrl = new AbortController();
  drawerState.abort = ctrl;
  drawerState.loading = true;
  drawerState.error = null;
  if (drawerState.open) renderDrawer();
  try {
    const query = {};
    if (drawerState.start) query.start = drawerState.start;
    if (drawerState.end) query.end = drawerState.end;
    const data = await api(`/api/admin/employees/${encodeURIComponent(id)}/usage`, { query, signal: ctrl.signal });
    if (seq !== drawerState.seq || !drawerState.open) return;
    if (!data || typeof data !== 'object' || !data.employee) {
      throw new ApiError('服务返回了无法识别的成员数据', 502, 'bad_payload');
    }
    drawerState.data = data;
    drawerState.loading = false;
    drawerState.error = null;
    if (data.range && data.range.start && data.range.end) {
      drawerState.start = data.range.start;
      drawerState.end = data.range.end;
    }
    renderDrawer();
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    if (seq !== drawerState.seq || !drawerState.open) return;
    drawerState.loading = false;
    drawerState.data = null;
    drawerState.error = error instanceof ApiError ? error.message : '加载成员用量时出现异常，请稍后重试';
    renderDrawer();
  }
}

function attachDrawerListeners() {
  detachDrawerListeners();
  drawerState.keyHandler = onDrawerKeydown;
  drawerState.routeHandler = onDrawerRouteChange;
  document.addEventListener('keydown', drawerState.keyHandler);
  document.addEventListener('myapi:routechange', drawerState.routeHandler);
}
function detachDrawerListeners() {
  if (drawerState.keyHandler) { document.removeEventListener('keydown', drawerState.keyHandler); drawerState.keyHandler = null; }
  if (drawerState.routeHandler) { document.removeEventListener('myapi:routechange', drawerState.routeHandler); drawerState.routeHandler = null; }
}

/**
 * Open the employee usage drawer. Works from the dashboard or from any admin page
 * (ctx.openEmployeeUsage(id) / window.MyAPI.openEmployeeUsage(id)).
 * @param {number} employeeId
 * @param {{employee?: object, start?: string, end?: string}} [opts]
 */
export function openEmployeeDrawer(employeeId, opts = {}) {
  const id = Number(employeeId);
  if (!Number.isFinite(id) || id <= 0) return;
  const previousFocus = drawerState.open ? drawerState.previousFocus : document.activeElement;
  if (drawerState.open) closeEmployeeDrawer({ restoreFocus: false });
  if (drawerState.closeTimer) { clearTimeout(drawerState.closeTimer); drawerState.closeTimer = null; }
  // Drop any drawer layer still playing its closing transition before opening a new one.
  document.querySelectorAll('.drawer-layer.is-closing').forEach((el) => el.remove());
  closePopover(false);
  detachDrawerListeners();

  const fallback = opts.employee || findEmployee(id) || { id, display_name: `成员 #${id}`, username: '' };
  const root = document.getElementById('drawer-root') || document.body;
  const layer = document.createElement('div');
  layer.className = 'drawer-layer';
  layer.innerHTML = `<div class="drawer-backdrop" data-drawer-close></div>
    <aside class="drawer-panel" role="dialog" aria-modal="true" aria-labelledby="emp-drawer-title" aria-describedby="emp-drawer-desc" tabindex="-1">
      <div class="drawer-head"></div>
      <div class="drawer-body"></div>
      <span id="emp-drawer-desc" class="sr-only">成员用量详情，包含周期指标、消费趋势、构成与最近调用</span>
    </aside>`;
  root.appendChild(layer);

  drawerState.open = true;
  drawerState.employeeId = id;
  drawerState.fallback = fallback;
  drawerState.data = null;
  drawerState.loading = true;
  drawerState.error = null;
  // Reuse the dashboard's last selected range, if any, even after navigating to
  // another admin page. On a fresh page load state.start/end are null and the
  // usage endpoint defaults to 30 days; the drawer label is derived from the
  // actual response range either way.
  drawerState.start = opts.start || state.start || null;
  drawerState.end = opts.end || state.end || null;
  drawerState.layer = layer;
  drawerState.panel = layer.querySelector('.drawer-panel');
  drawerState.previousFocus = previousFocus;
  drawerState.chart = null;

  document.body.classList.add('no-scroll', 'drawer-open');
  attachDrawerListeners();

  layer.addEventListener('click', (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;
    if (target.closest('[data-drawer-close]')) {
      event.preventDefault();
      closeEmployeeDrawer();
      return;
    }
    const actionEl = target.closest('[data-drawer-action]');
    if (!actionEl) return;
    const action = actionEl.dataset.drawerAction;
    if (action === 'retry') {
      loadDrawerData(drawerState.employeeId);
    } else if (action === 'open-logs') {
      const emp = (drawerState.data && drawerState.data.employee) || fallback || {};
      const range = (drawerState.data && drawerState.data.range) || {};
      const payload = { employee_id: id };
      if (range.start) payload.start = range.start;
      if (range.end) payload.end = range.end;
      try { sessionStorage.setItem('myapi.logs.initial', JSON.stringify(payload)); } catch { /* noop */ }
      closeEmployeeDrawer({ restoreFocus: false });
      navigateTo('#/logs');
    }
  });

  renderDrawer();
  loadDrawerData(id);

  requestAnimationFrame(() => {
    if (!drawerState.open || drawerState.layer !== layer) return;
    layer.classList.add('is-visible');
    const closeBtn = layer.querySelector('.drawer-close-btn');
    if (closeBtn) { try { closeBtn.focus({ preventScroll: true }); } catch { /* noop */ } }
    else { try { drawerState.panel.focus({ preventScroll: true }); } catch { /* noop */ } }
  });
}

/** Close the employee drawer (if open). */
export function closeEmployeeDrawer({ restoreFocus = true } = {}) {
  if (!drawerState.open) return;
  const layer = drawerState.layer;
  const previousFocus = drawerState.previousFocus;
  drawerState.open = false;
  drawerState.seq += 1;
  if (drawerState.abort) { try { drawerState.abort.abort(); } catch { /* noop */ } drawerState.abort = null; }
  if (drawerState.chart) { try { drawerState.chart.destroy(); } catch { /* noop */ } drawerState.chart = null; }
  detachDrawerListeners();
  if (layer) {
    layer.classList.remove('is-visible');
    layer.classList.add('is-closing');
    if (drawerState.closeTimer) clearTimeout(drawerState.closeTimer);
    drawerState.closeTimer = setTimeout(() => {
      layer.remove();
      drawerState.closeTimer = null;
    }, 260);
  }
  drawerState.layer = null;
  drawerState.panel = null;
  drawerState.employeeId = null;
  drawerState.data = null;
  drawerState.fallback = null;
  drawerState.error = null;
  drawerState.loading = false;
  drawerState.previousFocus = null;
  if (!document.querySelector('.drawer-layer:not(.is-closing)')) {
    document.body.classList.remove('no-scroll', 'drawer-open');
  }
  if (restoreFocus && previousFocus && previousFocus.isConnected) {
    try { previousFocus.focus({ preventScroll: true }); } catch { /* noop */ }
  }
}

/* --------------------------------------------------------------------------
 * Public lifecycle
 * ------------------------------------------------------------------------ */
export async function render(container, ctx) {
  if (!container) return;
  state.ctx = ctx || null;
  state.root = container;
  state.destroyed = false;
  state.initialized = true;
  state.abort = new AbortController();

  // Reset filters & view state for a fresh visit.
  state.data = null;
  state.health = null;
  state.healthError = false;
  state.healthLoading = false;
  state.quotaStatus = 'idle';
  state.quotaItems = [];
  state.quotaUpdatedAt = 0;
  state.quotaGeneratedAt = 0;
  state.quotaError = '';
  state.quotaSeq = 0;
  if (state.quotaAbort) { try { state.quotaAbort.abort(); } catch { /* noop */ } state.quotaAbort = null; }
  state.preset = '30d';
  state.start = null;
  state.end = null;
  state.employeeId = null;
  state.tokenId = null;
  state.metric = 'spend';
  state.dimension = 'employee';
  state.search = '';
  state.statusFilter = 'all';
  state.showAll = false;
  state.loading = true;
  state.refreshing = false;
  state.viewError = null;
  state.refreshError = null;
  state.lastUpdatedAt = 0;
  state.lastAttemptAt = 0;
  state.exporting = false;
  state.exportingMembers = false;
  state.autoRefresh = readAutoPref();
  state.loadSeq = 0;
  if (state.loadAbort) { try { state.loadAbort.abort(); } catch { /* noop */ } state.loadAbort = null; }
  if (activePopover) closePopover(false);
  destroyMainChart();

  container.innerHTML = layoutHTML();

  const signal = state.abort.signal;
  container.addEventListener('click', onRootClick, { signal });
  container.addEventListener('input', onRootInput, { signal });
  container.addEventListener('keydown', onRootKeydown, { signal });
  window.addEventListener('resize', onWindowResize, { signal });
  document.addEventListener('visibilitychange', onVisibilityChange, { signal });

  updateFilterUI();
  updateHeaderUI();
  renderNotice();
  renderContent({ animateChart: false, enter: false });
  startAutoTimer();
  load('initial');
}

export function destroy() {
  if (state.destroyed) return;
  state.destroyed = true;
  state.initialized = false;
  state.loadSeq += 1;
  state.quotaSeq += 1;
  if (state.loadAbort) { try { state.loadAbort.abort(); } catch { /* noop */ } state.loadAbort = null; }
  if (state.quotaAbort) { try { state.quotaAbort.abort(); } catch { /* noop */ } state.quotaAbort = null; }
  if (state.abort) { try { state.abort.abort(); } catch { /* noop */ } state.abort = null; }
  stopAutoTimer();
  if (state.resizeRaf) { cancelAnimationFrame(state.resizeRaf); state.resizeRaf = 0; }
  closePopover(false);
  closeEmployeeDrawer({ restoreFocus: false });
  destroyMainChart();
  state.root = null;
  state.els = {};
  state.loading = false;
  state.refreshing = false;
  state.viewError = null;
  state.refreshError = null;
  state.search = '';
  state.showAll = false;
  state.ctx = null;
}
