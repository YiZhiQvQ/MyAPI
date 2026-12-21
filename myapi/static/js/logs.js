/* ==========================================================================
 * MyAPI Admin · logs.js
 * 用量明细：多条件筛选 / 摘要 / 分页表格 / 行详情 / CSV 导出
 * 支持从看板跳转带入 sessionStorage['myapi.logs.initial']（employee_id/start/end）
 * Pure ES module — imports shared runtime helpers from ./core.js.
 * ========================================================================== */

import {
  api,
  toast,
  openModal,
  closeAllModals,
  icon,
  escapeHtml,
  formatMoney,
  formatPercent,
  formatNumber,
  formatTokens,
  formatCompact,
  formatDateTime,
  renderAvatar,
  copyText,
  downloadFile,
  buildQuery,
  debounce,
} from './core.js';

/* --------------------------------------------------------------------------
 * Module state & tiny helpers
 * ------------------------------------------------------------------------ */
let root = null;
let ctxRef = null;
let alive = false;
let loadSeq = 0;
let state = null;
let exportBtnEl = null;

const $ = (sel, el = root) => (el ? el.querySelector(sel) : null);
const esc = (v) => escapeHtml(v === null || v === undefined ? '' : v);
const num = (v, fb = 0) => { const n = Number(v); return Number.isFinite(n) ? n : fb; };
const pad2 = (n) => String(n).padStart(2, '0');

const PAGE_SIZES = [20, 50, 100];

function toDateStr(d) {
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}
function todayStr() { return toDateStr(new Date()); }
function shiftDays(n) { const d = new Date(); d.setDate(d.getDate() + n); return toDateStr(d); }

function defaultFilters() {
  return { start: shiftDays(-6), end: todayStr(), employee_id: '', channel_id: '', model: '', status: 'all', q: '', page: 1, page_size: 20 };
}

function detectPreset(start, end) {
  const today = todayStr();
  if (end !== today) return 'custom';
  if (start === today) return 'today';
  if (start === shiftDays(-6)) return '7d';
  if (start === shiftDays(-29)) return '30d';
  return 'custom';
}

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

/** Read + remove the deep-link payload written by the dashboard ("查看明细"). */
function readInitialFilters() {
  let raw = null;
  try {
    raw = sessionStorage.getItem('myapi.logs.initial');
    if (raw) sessionStorage.removeItem('myapi.logs.initial');
  } catch { return null; }
  if (!raw) return null;
  try {
    const obj = JSON.parse(raw);
    return obj && typeof obj === 'object' && !Array.isArray(obj) ? obj : null;
  } catch { return null; }
}

function freshState() {
  const filters = defaultFilters();
  const init = readInitialFilters();
  if (init) {
    if (DATE_RE.test(String(init.start || ''))) filters.start = String(init.start);
    if (DATE_RE.test(String(init.end || ''))) filters.end = String(init.end);
    if (filters.start > filters.end) { const t = filters.start; filters.start = filters.end; filters.end = t; }
    if (init.employee_id !== undefined && init.employee_id !== null && init.employee_id !== '') filters.employee_id = String(init.employee_id);
    if (init.channel_id !== undefined && init.channel_id !== null && init.channel_id !== '') filters.channel_id = String(init.channel_id);
    if (init.model !== undefined && init.model !== null && init.model !== '') filters.model = String(init.model);
    if (['success', 'error'].includes(String(init.status || ''))) filters.status = String(init.status);
    if (init.q !== undefined && init.q !== null && init.q !== '') filters.q = String(init.q).slice(0, 120);
  }
  return {
    filters,
    preset: detectPreset(filters.start, filters.end),
    data: null,
    meta: null,
    loaded: false,
    loading: true,
    error: '',
    exporting: false,
  };
}

function formatSpend(value) {
  const n = num(value);
  return n > 0 && n < 0.01 ? formatMoney(n, 4) : formatMoney(n, 2);
}

function shortTime(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return '—';
  const d = new Date(n * 1000);
  if (Number.isNaN(d.getTime())) return '—';
  return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

function shortReqId(id) {
  const s = String(id || '');
  if (!s) return '—';
  if (s.length <= 16) return s;
  return `${s.slice(0, 8)}…${s.slice(-4)}`;
}

function truncate(text, max = 24) {
  const s = String(text === null || text === undefined ? '' : text);
  return s.length > max ? `${s.slice(0, max)}…` : s;
}

function latencyText(item) {
  const useTime = num(item.use_time);
  const latency = num(item.latency_ms);
  if (useTime > 0) return `${useTime.toFixed(2)}s`;
  if (latency > 0) return `${(latency / 1000).toFixed(2)}s`;
  return '—';
}

function firstTokenText(item) {
  const ms = item.first_token_ms;
  if (ms === null || ms === undefined || !Number.isFinite(Number(ms)) || Number(ms) <= 0) return '首字 —';
  const n = Number(ms);
  return `首字 ${n >= 1000 ? `${(n / 1000).toFixed(2)}s` : `${Math.round(n)}ms`}`;
}

function totalTokens(item) {
  const direct = Number(item.tokens);
  if (Number.isFinite(direct) && direct > 0) return direct;
  return num(item.prompt_tokens) + num(item.completion_tokens) + num(item.cache_read_tokens);
}

/* --------------------------------------------------------------------------
 * Local render helpers
 * ------------------------------------------------------------------------ */
function statsSkeleton() {
  return Array.from({ length: 4 }, () => `
    <div class="adm-stat adm-stat-sk" aria-hidden="true">
      <span class="skeleton skeleton-text" style="width:38%"></span>
      <span class="skeleton" style="width:54%;height:26px;margin-top:12px;border-radius:8px"></span>
      <span class="skeleton skeleton-text" style="width:66%;margin-top:10px"></span>
    </div>`).join('');
}

function skeletonRows(n = 7) {
  return `<div class="adm-skel" aria-hidden="true">${Array.from({ length: n }, () => `
    <div class="adm-skel-row">
      <span class="skeleton skeleton-circle adm-skel-av"></span>
      <span class="adm-skel-lines"><span class="skeleton skeleton-text" style="width:42%"></span><span class="skeleton skeleton-text" style="width:26%"></span></span>
      <span class="skeleton adm-skel-pill"></span>
      <span class="skeleton adm-skel-pill short"></span>
      <span class="skeleton adm-skel-pill"></span>
    </div>`).join('')}</div>`;
}

function errorStateHtml(message) {
  return `<div class="state is-error adm-empty" role="alert">
    <span class="state-icon">${icon('alert', 22)}</span>
    <div class="state-title">用量明细加载失败</div>
    <p class="state-desc">${esc(message || '请检查网络连接后重试')}</p>
    <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="retry">${icon('refresh', 15)}重新加载</button></div>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Page shell
 * ------------------------------------------------------------------------ */
function shellHtml() {
  return `<div class="adm-page adm-logs">
    <header class="adm-head">
      <div class="adm-head-main">
        <h1 class="adm-title">用量明细</h1>
        <p class="adm-sub">查询调用记录，支持筛选、查看详情与导出</p>
      </div>
      <div class="adm-actions">
        <button type="button" class="icon-btn bare adm-refresh" data-action="refresh" aria-label="刷新用量明细" title="刷新">${icon('refresh', 18)}</button>
        <button type="button" class="btn btn-white" id="adm-log-export" data-action="export">${icon('download', 16)}<span>导出 CSV</span></button>
      </div>
    </header>
    <form class="adm-toolbar adm-log-toolbar" id="adm-log-filter" role="search" aria-label="筛选用量明细" novalidate>
      <div class="adm-presets" role="group" aria-label="快捷日期范围">
        <button type="button" class="adm-preset" data-preset="today" aria-pressed="false">今天</button>
        <button type="button" class="adm-preset" data-preset="7d" aria-pressed="false">近 7 天</button>
        <button type="button" class="adm-preset" data-preset="30d" aria-pressed="false">近 30 天</button>
      </div>
      <div class="adm-date-range">
        <input type="date" id="adm-log-start" class="input" aria-label="开始日期" max="9999-12-31">
        <span class="adm-range-sep" aria-hidden="true">至</span>
        <input type="date" id="adm-log-end" class="input" aria-label="结束日期" max="9999-12-31">
      </div>
      <label class="adm-filter">
        <span class="adm-filter-label">员工</span>
        <select id="adm-log-employee" class="select" aria-label="按员工筛选"><option value="">全部员工</option></select>
      </label>
      <label class="adm-filter">
        <span class="adm-filter-label">渠道</span>
        <select id="adm-log-channel" class="select" aria-label="按渠道筛选"><option value="">全部渠道</option></select>
      </label>
      <label class="adm-filter">
        <span class="adm-filter-label">模型</span>
        <select id="adm-log-model" class="select" aria-label="按模型筛选"><option value="">全部模型</option></select>
      </label>
      <label class="adm-filter">
        <span class="adm-filter-label">状态</span>
        <select id="adm-log-status" class="select" aria-label="按状态筛选">
          <option value="all">全部状态</option>
          <option value="success">成功</option>
          <option value="error">失败</option>
        </select>
      </label>
      <div class="search-field adm-search-grow">
        ${icon('search', 16)}
        <input id="adm-log-q" class="input" type="search" placeholder="搜索员工、请求 ID、模型、渠道或错误…" aria-label="搜索用量明细" autocomplete="off" maxlength="120" spellcheck="false">
        <button type="button" class="search-clear" data-action="clear-q" aria-label="清除搜索" title="清除搜索" hidden>${icon('close', 13)}</button>
      </div>
      <div class="adm-toolbar-btns">
        <button type="submit" class="btn btn-soft btn-sm adm-log-query">${icon('search', 14)}<span>查询</span></button>
        <button type="button" class="btn btn-ghost btn-sm" data-action="reset">${icon('rotate', 14)}<span>重置</span></button>
      </div>
      <span class="adm-toolbar-meta adm-log-count" id="adm-log-count" aria-live="polite"></span>
    </form>
    <section class="adm-stats" id="adm-log-stats" aria-label="筛选结果摘要"></section>
    <section class="adm-card adm-log-card" id="adm-log-card" aria-label="调用记录">
      <div id="adm-log-body"></div>
    </section>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Summary
 * ------------------------------------------------------------------------ */
function renderStats() {
  const box = $('#adm-log-stats');
  if (!box) return;
  if (!state.loaded) {
    if (state.loading) { box.hidden = false; box.innerHTML = statsSkeleton(); }
    else { box.hidden = true; box.innerHTML = ''; }
    return;
  }
  const s = (state.data && state.data.summary) || {};
  box.hidden = false;
  const calls = num(s.calls);
  const failed = s.failed_calls !== undefined && s.failed_calls !== null ? num(s.failed_calls) : null;
  const successRate = s.success_rate;
  const spend = num(s.spend);
  const tokens = num(s.tokens);
  const rateText = successRate === null || successRate === undefined ? '—' : formatPercent(Number(successRate), 2);
  const rateTone = successRate === null || successRate === undefined ? '' : Number(successRate) >= 99 ? ' is-success-text' : Number(successRate) >= 95 ? '' : ' is-warning-text';
  box.innerHTML = `
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">消费合计</span><span class="adm-stat-ico is-blue">${icon('coins', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatSpend(spend))}</div>
      <div class="adm-stat-sub">当前筛选范围内全部调用的消费${failed !== null ? ` · 失败 ${esc(formatNumber(failed))} 次` : ''}</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">调用次数</span><span class="adm-stat-ico is-mint">${icon('activity', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatNumber(calls))}<span class="adm-stat-unit">次</span></div>
      <div class="adm-stat-sub">${failed !== null ? `成功 ${esc(formatNumber(Math.max(0, calls - failed)))} 次 · 失败 ${esc(formatNumber(failed))} 次` : '按当前筛选统计'}</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">成功率</span><span class="adm-stat-ico ${successRate !== null && successRate !== undefined && Number(successRate) >= 99 ? 'is-mint' : 'is-amber'}">${icon('check-circle', 16)}</span></div>
      <div class="adm-stat-val${rateTone}">${esc(rateText)}</div>
      <div class="adm-stat-sub">${calls > 0 ? `基于 ${esc(formatNumber(calls))} 次调用计算` : '所选范围暂无调用'}</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">Tokens 合计</span><span class="adm-stat-ico is-violet">${icon('cpu', 16)}</span></div>
      <div class="adm-stat-val" title="${esc(formatNumber(tokens))} tokens">${esc(formatTokens(tokens, 2))}</div>
      <div class="adm-stat-sub">${esc(formatNumber(tokens))} tokens · 含输入 / 输出 / 缓存</div>
    </div>`;
}

/* --------------------------------------------------------------------------
 * Filter sync & options
 * ------------------------------------------------------------------------ */
function syncFilterInputs() {
  const f = state.filters;
  const start = $('#adm-log-start');
  const end = $('#adm-log-end');
  const q = $('#adm-log-q');
  const status = $('#adm-log-status');
  if (start) start.value = f.start || '';
  if (end) end.value = f.end || '';
  if (q) q.value = f.q || '';
  if (status) status.value = f.status || 'all';
  const clear = root ? root.querySelector('[data-action="clear-q"]') : null;
  if (clear && q) clear.hidden = !q.value;
  const emp = $('#adm-log-employee');
  const ch = $('#adm-log-channel');
  const model = $('#adm-log-model');
  if (emp && Array.from(emp.options).some((o) => o.value === f.employee_id)) emp.value = f.employee_id || '';
  if (ch && Array.from(ch.options).some((o) => o.value === f.channel_id)) ch.value = f.channel_id || '';
  if (model && Array.from(model.options).some((o) => o.value === f.model)) model.value = f.model || '';
  syncPresetButtons();
}

function syncPresetButtons() {
  if (!root) return;
  root.querySelectorAll('[data-preset]').forEach((btn) => {
    const on = btn.dataset.preset === state.preset;
    btn.classList.toggle('is-active', on);
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
}

function syncFilterOptions() {
  const meta = state.meta || {};
  const f = state.filters;
  const empSel = $('#adm-log-employee');
  const chSel = $('#adm-log-channel');
  const modelSel = $('#adm-log-model');
  if (empSel) {
    const list = Array.isArray(meta.employees) ? meta.employees.slice() : [];
    if (f.employee_id && !list.some((e) => String(e.id) === String(f.employee_id))) {
      list.push({ id: f.employee_id, username: `#${f.employee_id}`, display_name: `员工 #${f.employee_id}` });
    }
    empSel.innerHTML = `<option value="">全部员工</option>${list.map((e) => {
      const name = e.display_name || e.username || `员工 #${e.id}`;
      const uname = e.username || '';
      const label = uname && uname !== name ? `${name}（@${uname}）` : name;
      return `<option value="${esc(String(e.id))}">${esc(label)}</option>`;
    }).join('')}`;
    empSel.value = f.employee_id || '';
  }
  if (chSel) {
    const list = Array.isArray(meta.channels) ? meta.channels.slice() : [];
    if (f.channel_id && !list.some((c) => String(c.id) === String(f.channel_id))) {
      list.push({ id: f.channel_id, name: `渠道 #${f.channel_id}` });
    }
    chSel.innerHTML = `<option value="">全部渠道</option>${list.map((c) => `<option value="${esc(String(c.id))}">${esc(c.name || `渠道 #${c.id}`)}</option>`).join('')}`;
    chSel.value = f.channel_id || '';
  }
  if (modelSel) {
    const rawModels = Array.isArray(meta.models) ? meta.models : [];
    const items = [];
    rawModels.forEach((m) => {
      const name = typeof m === 'string' ? m : (m && (m.name || m.label || m.value)) || '';
      const deleted = !!(m && typeof m === 'object' && m.deleted);
      if (name && !items.some((x) => x.name === String(name))) items.push({ name: String(name), deleted });
    });
    if (f.model && !items.some((x) => x.name === f.model)) items.push({ name: String(f.model), deleted: false });
    items.sort((a, b) => a.name.localeCompare(b.name, 'zh-CN'));
    modelSel.innerHTML = `<option value="">全部模型</option>${items.map((m) => `<option value="${esc(m.name)}">${esc(m.name + (m.deleted ? '（已删除）' : ''))}</option>`).join('')}`;
    modelSel.value = f.model || '';
  }
}

/* --------------------------------------------------------------------------
 * Query & loading
 * ------------------------------------------------------------------------ */
function buildLogQuery({ includePaging = true } = {}) {
  const f = state.filters;
  const query = {
    start: f.start,
    end: f.end,
    employee_id: f.employee_id,
    channel_id: f.channel_id,
    model: f.model,
    q: f.q.trim(),
  };
  if (f.status && f.status !== 'all') query.status = f.status;
  if (includePaging) {
    query.page = f.page;
    query.page_size = f.page_size;
  }
  return query;
}

async function load({ silent = false } = {}) {
  if (!alive || !state) return;
  const seq = ++loadSeq;
  state.loading = true;
  state.error = '';
  updateChrome();
  if (!state.loaded) renderList();
  try {
    const data = await api('/api/admin/logs', { query: buildLogQuery({ includePaging: true }) });
    if (!alive || seq !== loadSeq) return;
    state.data = data && typeof data === 'object' ? data : { items: [], total: 0, page: 1, page_size: state.filters.page_size, pages: 0, summary: {}, filters: {} };
    state.meta = data && data.filters ? data.filters : state.meta;
    state.filters.page = Number.isFinite(Number(data && data.page)) ? Math.max(1, Number(data.page)) : 1;
    state.filters.page_size = Number.isFinite(Number(data && data.page_size)) ? Number(data.page_size) : state.filters.page_size;
    state.loaded = true;
    state.loading = false;
    state.error = '';
    syncFilterOptions();
    renderStats();
    renderList();
    updateChrome();
  } catch (err) {
    if (!alive || seq !== loadSeq) return;
    state.loading = false;
    state.error = (err && err.message) || '加载用量明细失败，请稍后重试';
    if (!state.loaded) { renderStats(); renderList(); }
    else if (!silent) toast(state.error, 'error');
    updateChrome();
  }
}

/* --------------------------------------------------------------------------
 * Table & pagination
 * ------------------------------------------------------------------------ */
function buildPages(page, pages) {
  if (pages <= 7) return Array.from({ length: pages }, (_, i) => i + 1);
  const out = [1];
  const start = Math.max(2, page - 1);
  const end = Math.min(pages - 1, page + 1);
  if (page > 4) out.push('…');
  for (let i = start; i <= end; i += 1) out.push(i);
  if (page < pages - 3) out.push('…');
  if (pages > 1) out.push(pages);
  return out;
}

function paginationHtml() {
  const d = state.data;
  if (!d) return '';
  const total = num(d.total);
  const pages = Math.max(0, num(d.pages));
  if (total <= 0 || pages <= 0) return '';
  const page = Math.max(1, num(d.page, 1));
  const ps = Math.max(1, num(d.page_size, 20));
  const from = (page - 1) * ps + 1;
  const to = Math.min(total, page * ps);
  const pagesList = buildPages(page, pages);
  return `<div class="adm-pagination">
    <div class="adm-pagination-info">显示第 <b>${esc(formatNumber(from))}–${esc(formatNumber(to))}</b> 条，共 <b>${esc(formatNumber(total))}</b> 条</div>
    <div class="adm-pagination-right">
      <label class="adm-pagesize">每页
        <select id="adm-log-pagesize" class="select select-sm" aria-label="每页显示条数">${PAGE_SIZES.map((n) => `<option value="${n}"${n === ps ? ' selected' : ''}>${n}</option>`).join('')}</select>
        条
      </label>
      <div class="adm-pager" role="navigation" aria-label="用量明细分页">
        <button type="button" class="page-btn adm-page-arrow" data-page="${page - 1}"${page <= 1 ? ' disabled' : ''} aria-label="上一页" title="上一页">${icon('chevron-left', 14)}</button>
        ${pagesList.map((p) => p === '…'
          ? '<span class="page-ellipsis" aria-hidden="true">…</span>'
          : `<button type="button" class="page-btn${p === page ? ' is-active' : ''}" data-page="${p}"${p === page ? ' aria-current="page"' : ''} aria-label="第 ${p} 页">${p}</button>`).join('')}
        <button type="button" class="page-btn adm-page-arrow" data-page="${page + 1}"${page >= pages ? ' disabled' : ''} aria-label="下一页" title="下一页">${icon('chevron-right', 14)}</button>
      </div>
    </div>
  </div>`;
}

function logRowHtml(item) {
  const id = Number(item.id);
  const ok = Number(item.status) === 1;
  const empName = item.employee_name || item.employee_username || '未知员工';
  const tokens = totalTokens(item);
  const reqId = String(item.request_id || '');
  const errMsg = String(item.error_message || '');
  const modelBase = String(item.model_name || '未知模型');
  const model = item.model_deleted ? `${modelBase}（已删除）` : modelBase;
  const upstream = String(item.upstream_model || '');
  const channel = String(item.channel_name || '');
  const subParts = [];
  if (upstream) subParts.push(`→ ${upstream}`);
  if (channel) subParts.push(channel);
  return `<tr data-log-id="${id}" class="${ok ? '' : 'is-error-row'}">
    <td class="adm-log-time"><span title="${esc(formatDateTime(item.created_at, { seconds: true }))}">${esc(shortTime(item.created_at))}</span></td>
    <td>
      <span class="adm-user adm-user-static">
        ${renderAvatar(empName, { size: 26 })}
        <span class="adm-user-meta">
          <span class="adm-user-name"><span class="adm-name-text">${esc(empName)}</span></span>
          <span class="adm-user-sub">@${esc(item.employee_username || '—')}</span>
        </span>
      </span>
    </td>
    <td>
      <div class="adm-log-model">
        <span class="mono adm-model-name">${esc(model)}</span>
        <span class="adm-log-sub">${esc(subParts.join(' · ') || '—')}</span>
      </div>
    </td>
    <td class="num">
      <span class="adm-two-line" title="输入 ${esc(formatNumber(item.prompt_tokens))} · 输出 ${esc(formatNumber(item.completion_tokens))} · 缓存命中 ${esc(formatNumber(item.cache_read_tokens))}">
        <b>${esc(formatTokens(tokens, 2))}</b>
        <small>入 ${esc(formatCompact(item.prompt_tokens, 1))} · 出 ${esc(formatCompact(item.completion_tokens, 1))} · 缓 ${esc(formatCompact(item.cache_read_tokens, 1))}</small>
      </span>
    </td>
    <td class="num">
      <span class="adm-two-line" title="quota ${esc(formatNumber(item.quota))}">
        <b>${esc(formatSpend(item.spend))}</b>
        <small>${esc(formatNumber(item.quota))} quota</small>
      </span>
    </td>
    <td class="num">
      <span class="adm-two-line">
        <b>${esc(latencyText(item))}</b>
        <small>${esc(firstTokenText(item))}</small>
      </span>
    </td>
    <td>
      ${ok
        ? '<span class="badge badge-success"><span class="dot"></span>成功</span>'
        : `<span class="badge badge-danger"><span class="dot"></span>失败</span>${errMsg ? `<div class="adm-log-error" title="${esc(errMsg)}">${esc(truncate(errMsg, 18))}</div>` : ''}`}
    </td>
    <td class="adm-log-reqid">
      ${reqId
        ? `<button type="button" class="adm-reqid" data-action="copy-reqid" data-reqid="${esc(reqId)}" aria-label="复制请求 ID ${esc(reqId)}" title="点击复制请求 ID：${esc(reqId)}">${icon('copy', 12)}<span class="mono">${esc(shortReqId(reqId))}</span></button>`
        : '<span class="muted-2">—</span>'}
    </td>
    <td class="col-actions">
      <button type="button" class="icon-btn sm bare adm-act" data-action="detail" data-id="${id}" aria-label="查看日志 #${id} 的详情" title="查看详情">${icon('chevron-right', 16)}</button>
    </td>
  </tr>`;
}

function renderList() {
  const box = $('#adm-log-body');
  if (!box) return;
  if (!state.loaded) {
    box.innerHTML = state.loading ? skeletonRows(7) : errorStateHtml(state.error);
    return;
  }
  const strip = state.error
    ? `<div class="adm-inline-error" role="alert">${icon('alert-circle', 15)}<span>刷新失败：${esc(state.error)}</span><button type="button" class="btn-link" data-action="retry">重试</button></div>`
    : '';
  const items = (state.data && Array.isArray(state.data.items)) ? state.data.items : [];
  if (!items.length) {
    box.innerHTML = `${strip}<div class="state adm-empty">
      <span class="state-icon">${icon('list', 22)}</span>
      <div class="state-title">没有符合条件的调用记录</div>
      <p class="state-desc">${esc(state.filters.start)} 至 ${esc(state.filters.end)} 内没有匹配的调用记录，可调整日期范围或筛选条件</p>
      <div class="state-actions">
        <button type="button" class="btn btn-outline btn-sm" data-action="reset">${icon('rotate', 15)}清空筛选</button>
        <button type="button" class="btn btn-ghost btn-sm" data-action="refresh">${icon('refresh', 15)}重新加载</button>
      </div>
    </div>`;
    return;
  }
  box.innerHTML = `${strip}
    <div class="adm-table-hint" aria-hidden="true">${icon('rotate', 13)}<span>左右滑动查看全部列 · 首列与操作列固定</span></div>
    <div class="adm-table-scroll">
      <table class="adm-table adm-log-table">
        <thead>
          <tr>
            <th scope="col">时间</th>
            <th scope="col">员工</th>
            <th scope="col">模型 / 渠道</th>
            <th scope="col">Tokens</th>
            <th scope="col">消费</th>
            <th scope="col">耗时 / 首字</th>
            <th scope="col">状态</th>
            <th scope="col" class="adm-log-reqid">请求 ID</th>
            <th scope="col" class="col-actions"><span class="sr-only">查看详情</span></th>
          </tr>
        </thead>
        <tbody>${items.map(logRowHtml).join('')}</tbody>
      </table>
    </div>
    ${paginationHtml()}`;
}

function updateChrome() {
  const metaEl = $('#adm-log-count');
  if (metaEl) {
    if (state.loading && state.loaded) metaEl.innerHTML = `<span class="spinner sm"></span><span>正在刷新…</span>`;
    else if (state.loaded) {
      const total = num(state.data && state.data.total);
      metaEl.textContent = `共 ${formatNumber(total)} 条记录`;
    } else metaEl.textContent = '';
  }
  const refreshBtn = root ? root.querySelector('.adm-refresh') : null;
  if (refreshBtn) refreshBtn.classList.toggle('is-spinning', !!state.loading);
  const card = $('#adm-log-card');
  if (card) card.classList.toggle('is-loading', !!(state.loading && state.loaded));
  const page = root ? root.querySelector('.adm-page') : null;
  if (page) page.setAttribute('aria-busy', state.loading ? 'true' : 'false');
  updateExportButton();
}

function updateExportButton() {
  if (!exportBtnEl || !exportBtnEl.isConnected || !state) return;
  exportBtnEl.disabled = !!state.exporting || !!state.loading;
  exportBtnEl.innerHTML = state.exporting
    ? `<span class="spinner sm"></span><span>正在导出…</span>`
    : `${icon('download', 16)}<span>导出 CSV</span>`;
}

/* --------------------------------------------------------------------------
 * Detail modal
 * ------------------------------------------------------------------------ */
function detailItem(label, value, opts = {}) {
  const cls = opts.mono ? ' is-mono' : '';
  return `<div class="adm-detail-item${opts.span ? ' span-2' : ''}"><div class="adm-detail-k">${esc(label)}</div><div class="adm-detail-v${cls}">${value}</div></div>`;
}

function openLogDetail(item) {
  if (!alignAlive()) return;
  const ok = Number(item.status) === 1;
  const reqId = String(item.request_id || '');
  const tokens = totalTokens(item);
  const errMsg = String(item.error_message || '');
  const errCode = String(item.error_code || '');
  let otherHtml = '';
  if (item.other !== undefined && item.other !== null && item.other !== '') {
    let otherText = '';
    if (typeof item.other === 'string') otherText = item.other;
    else { try { otherText = JSON.stringify(item.other, null, 2); } catch { otherText = String(item.other); } }
    if (otherText && otherText !== '{}') {
      otherHtml = `<details class="adm-help adm-detail-other"><summary>${icon('code', 15)}<span>其他附加信息（other）</span><span class="adm-adv-hint">原始数据</span>${icon('chevron-down', 15)}</summary><div class="adm-help-body"><pre class="adm-code-block">${esc(otherText)}</pre></div></details>`;
    }
  }
  const content = `<div class="adm-log-detail">
    <div class="adm-detail-hero ${ok ? 'is-ok' : 'is-error'}">
      <span class="adm-detail-hero-ico" aria-hidden="true">${icon(ok ? 'check-circle' : 'alert-circle', 21)}</span>
      <div class="adm-detail-hero-main">
        <div class="adm-detail-hero-title">${ok ? '调用成功' : '调用失败'}<span class="badge ${ok ? 'badge-success' : 'badge-danger'}"><span class="dot"></span>${ok ? '成功' : '失败'}</span></div>
        <div class="adm-detail-hero-sub">${esc((item.model_name || '未知模型') + (item.model_deleted ? '（已删除）' : ''))}${item.channel_name ? ` · ${esc(item.channel_name)}` : ''} · ${esc(formatDateTime(item.created_at, { seconds: true }))}</div>
      </div>
      <div class="adm-detail-hero-amt"><span>本次消费</span><b>${esc(formatSpend(item.spend))}</b></div>
    </div>
    ${!ok ? `<div class="adm-error-box" role="alert">
      <div class="adm-error-box-title">${icon('alert', 14)}<span>错误信息${errCode ? ` · <code>${esc(errCode)}</code>` : ''}</span></div>
      <pre class="adm-error-pre">${esc(errMsg || '未提供错误信息')}</pre>
    </div>` : ''}
    <div class="adm-detail-grid">
      ${detailItem('时间', esc(formatDateTime(item.created_at, { seconds: true })))}
      ${detailItem('计费时段', esc(item.tier || '—'))}
      ${detailItem('员工', `${esc(item.employee_name || '未知员工')} <span class="muted">@${esc(item.employee_username || '—')}</span>${item.employee_id !== null && item.employee_id !== undefined ? ` <span class="muted">#${esc(item.employee_id)}</span>` : ''}`)}
      ${detailItem('API Key / 令牌', `${esc(item.token_name || '—')}${item.token_id !== null && item.token_id !== undefined ? ` <span class="muted">#${esc(item.token_id)}</span>` : ''}`)}
      ${detailItem('模型', `<span class="mono">${esc((item.model_name || '—') + (item.model_deleted ? '（已删除）' : ''))}</span>`)}
      ${detailItem('上游模型', `<span class="mono">${esc(item.upstream_model || '—')}</span>`)}
      ${detailItem('渠道', `${esc(item.channel_name || '—')}${item.channel_id !== null && item.channel_id !== undefined ? ` <span class="muted">#${esc(item.channel_id)}</span>` : ''}`)}
      ${detailItem('端点 / 流式', `${esc(item.endpoint || '—')} <span class="muted">· ${Number(item.stream) === 1 ? '流式' : '非流式'}</span>`)}
      ${detailItem('输入 Tokens', esc(formatNumber(item.prompt_tokens)))}
      ${detailItem('输出 Tokens', esc(formatNumber(item.completion_tokens)))}
      ${detailItem('缓存命中 Tokens', esc(formatNumber(item.cache_read_tokens)))}
      ${detailItem('缓存写入 Tokens', esc(formatNumber(item.cache_creation_tokens)))}
      ${detailItem('Tokens 合计', `<b>${esc(formatNumber(tokens))}</b>`)}
      ${detailItem('消费 / quota', `<b>${esc(formatSpend(item.spend))}</b> <span class="muted">· ${esc(formatNumber(item.quota))} quota</span>`)}
      ${detailItem('耗时', `${esc(latencyText(item))}${num(item.latency_ms) > 0 ? ` <span class="muted">· ${esc(formatNumber(item.latency_ms))} ms</span>` : ''}`)}
      ${detailItem('首字耗时', item.first_token_ms === null || item.first_token_ms === undefined ? '—' : `${esc(formatNumber(item.first_token_ms))} ms`)}
      ${detailItem('请求 ID', reqId ? `<span class="mono break">${esc(reqId)}</span>` : '—', { span: true })}
    </div>
    ${otherHtml}
  </div>`;
  const footer = `<button type="button" class="btn btn-outline btn-sm" data-detail-copy-reqid${reqId ? '' : ' disabled'}>${icon('copy', 15)}<span>复制请求 ID</span></button>
    <button type="button" class="btn btn-primary btn-sm" data-modal-close>关闭</button>`;
  const handle = openModal({ title: '调用详情', subtitle: `日志 #${item.id}${reqId ? ` · ${shortReqId(reqId)}` : ''}`, size: 'lg', content, footer, initialFocus: '[data-modal-close]' });
  handle.query('[data-detail-copy-reqid]')?.addEventListener('click', async (event) => {
    const btn = event.currentTarget;
    if (!reqId) return;
    const okCopy = await copyText(reqId);
    if (okCopy) {
      toast('已复制请求 ID', 'success');
      btn.innerHTML = `${icon('check', 15)}<span>已复制</span>`;
      setTimeout(() => { if (btn.isConnected) btn.innerHTML = `${icon('copy', 15)}<span>复制请求 ID</span>`; }, 1600);
    } else {
      toast('复制失败，请手动选中请求 ID 复制', 'error');
    }
  });
}

function alignAlive() { return alive && !!root; }

/* --------------------------------------------------------------------------
 * Actions: export / page / reset / copy
 * ------------------------------------------------------------------------ */
async function exportCsv() {
  if (!alive || !state || state.exporting || state.loading) return;
  state.exporting = true;
  updateExportButton();
  try {
    const qs = buildQuery(buildLogQuery({ includePaging: false }));
    const filename = await downloadFile(`/api/admin/logs/export${qs ? `?${qs}` : ''}`);
    if (alive) toast(`已导出 ${filename || 'CSV 文件'}`, 'success');
  } catch (err) {
    if (alive) toast((err && err.message) || '导出失败，请稍后重试', 'error');
  } finally {
    if (state) state.exporting = false;
    if (alive) updateExportButton();
  }
}

function goPage(page) {
  if (!alive || !state || !state.data) return;
  const pages = Math.max(1, num(state.data.pages, 1));
  const target = Math.max(1, Math.min(pages, page));
  if (target === state.filters.page) return;
  state.filters.page = target;
  load().then(() => {
    if (!alive) return;
    const card = $('#adm-log-card');
    if (card) { try { card.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch { /* noop */ } }
  });
}

function resetFilters() {
  const d = defaultFilters();
  state.filters = d;
  state.preset = detectPreset(d.start, d.end);
  syncFilterInputs();
  syncFilterOptions();
  load();
}

const debouncedSearch = debounce(() => {
  if (!alive || !state) return;
  const input = $('#adm-log-q');
  const value = input ? input.value.trim() : '';
  if (value === state.filters.q) return;
  state.filters.q = value;
  state.filters.page = 1;
  load();
}, 360);

function readDatesFromInputs() {
  const start = ($('#adm-log-start') || {}).value || '';
  const end = ($('#adm-log-end') || {}).value || '';
  if (!DATE_RE.test(start) || !DATE_RE.test(end)) {
    toast('请选择完整的开始日期与结束日期', 'warning');
    return null;
  }
  if (start > end) {
    toast('开始日期不能晚于结束日期', 'warning');
    return null;
  }
  const diff = Math.round((new Date(`${end}T00:00:00`).getTime() - new Date(`${start}T00:00:00`).getTime()) / 86400000) + 1;
  if (!Number.isFinite(diff) || diff < 1) {
    toast('日期范围无效，请重新选择', 'warning');
    return null;
  }
  if (diff > 92) {
    toast('日期范围不能超过 92 天，请缩小范围后重试', 'warning');
    return null;
  }
  return { start, end };
}

function applyDates({ start, end }, preset) {
  state.filters.start = start;
  state.filters.end = end;
  state.filters.page = 1;
  state.preset = preset || detectPreset(start, end);
  const sEl = $('#adm-log-start');
  const eEl = $('#adm-log-end');
  if (sEl) sEl.value = start;
  if (eEl) eEl.value = end;
  syncPresetButtons();
  load();
}

function onPresetClick(preset) {
  const end = todayStr();
  let start = end;
  if (preset === '7d') start = shiftDays(-6);
  else if (preset === '30d') start = shiftDays(-29);
  applyDates({ start, end }, preset);
}

function onDateChange() {
  if (!alive || !state) return;
  const r = readDatesFromInputs();
  if (!r) { syncFilterInputs(); return; }
  applyDates(r, detectPreset(r.start, r.end));
}

function syncClearButton() {
  const input = $('#adm-log-q');
  const clear = root ? root.querySelector('[data-action="clear-q"]') : null;
  if (clear && input) clear.hidden = !input.value;
}

async function copyReqId(reqId, btn) {
  if (!reqId) return;
  const ok = await copyText(reqId);
  if (ok) {
    toast('已复制请求 ID', 'success');
    if (btn && btn.isConnected) {
      const original = btn.innerHTML;
      btn.innerHTML = `${icon('check', 12)}<span class="mono">已复制</span>`;
      btn.classList.add('is-copied');
      setTimeout(() => { if (btn.isConnected) { btn.innerHTML = original; btn.classList.remove('is-copied'); } }, 1400);
    }
  } else {
    toast('复制失败，请打开详情手动复制', 'error');
  }
}

/* --------------------------------------------------------------------------
 * Events
 * ------------------------------------------------------------------------ */
function onRootClick(event) {
  if (!alive || !root || !state) return;
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;

  // Row click → detail modal (ignore interactive children inside the row).
  const row = target.closest('tr[data-log-id]');
  if (row && root.contains(row) && !target.closest('button, a, input, select, textarea, label')) {
    const item = state.data && Array.isArray(state.data.items) ? state.data.items.find((it) => Number(it.id) === Number(row.dataset.logId)) : null;
    if (item) openLogDetail(item);
    return;
  }

  const pageBtn = target.closest('[data-page]');
  if (pageBtn && root.contains(pageBtn)) {
    if (pageBtn.disabled) return;
    event.preventDefault();
    goPage(Number(pageBtn.dataset.page));
    return;
  }
  const presetBtn = target.closest('[data-preset]');
  if (presetBtn && root.contains(presetBtn)) {
    event.preventDefault();
    onPresetClick(presetBtn.dataset.preset);
    return;
  }
  const actionEl = target.closest('[data-action]');
  if (!actionEl || !root.contains(actionEl)) return;
  const action = actionEl.dataset.action;

  if (action === 'refresh' || action === 'retry') { event.preventDefault(); load(); return; }
  if (action === 'export') { event.preventDefault(); exportCsv(); return; }
  if (action === 'reset') { event.preventDefault(); resetFilters(); return; }
  if (action === 'clear-q') {
    event.preventDefault();
    const input = $('#adm-log-q');
    if (input) { input.value = ''; input.focus(); }
    syncClearButton();
    debouncedSearch.cancel();
    if (state.filters.q !== '') { state.filters.q = ''; state.filters.page = 1; load(); }
    return;
  }
  if (action === 'copy-reqid') {
    event.preventDefault();
    copyReqId(actionEl.dataset.reqid || '', actionEl);
    return;
  }
  if (action === 'detail') {
    event.preventDefault();
    const item = state.data && Array.isArray(state.data.items) ? state.data.items.find((it) => Number(it.id) === Number(actionEl.dataset.id)) : null;
    if (item) openLogDetail(item);
  }
}

function onRootChange(event) {
  if (!alive || !root || !state) return;
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (target.id === 'adm-log-start' || target.id === 'adm-log-end') { onDateChange(); return; }
  if (target.id === 'adm-log-pagesize') {
    const size = Number(target.value);
    if (PAGE_SIZES.includes(size)) {
      state.filters.page_size = size;
      state.filters.page = 1;
      load();
    }
    return;
  }
  const map = { 'adm-log-employee': 'employee_id', 'adm-log-channel': 'channel_id', 'adm-log-model': 'model', 'adm-log-status': 'status' };
  const key = map[target.id];
  if (key) {
    const value = target.value || (key === 'status' ? 'all' : '');
    if (state.filters[key] === value) return;
    state.filters[key] = value;
    state.filters.page = 1;
    load();
  }
}

function onRootInput(event) {
  if (!alive || !root) return;
  const target = event.target;
  if (target instanceof Element && target.id === 'adm-log-q') {
    syncClearButton();
    debouncedSearch();
  }
}

function onRootSubmit(event) {
  if (!alive || !root || !state) return;
  const form = event.target;
  if (!(form instanceof Element) || form.id !== 'adm-log-filter') return;
  event.preventDefault();
  debouncedSearch.cancel();
  const r = readDatesFromInputs();
  if (!r) return;
  state.filters.start = r.start;
  state.filters.end = r.end;
  state.filters.q = (($('#adm-log-q') || {}).value || '').trim();
  state.filters.page = 1;
  state.preset = detectPreset(r.start, r.end);
  syncPresetButtons();
  load();
}

function onRootKeydown(event) {
  if (!alive || !root) return;
  const target = event.target;
  if (target instanceof Element && target.id === 'adm-log-q' && event.key === 'Enter') {
    // Let the form submit handler run; it cancels the pending debounce and reloads.
    event.preventDefault();
    debouncedSearch.cancel();
    const form = $('#adm-log-filter');
    if (form) form.requestSubmit ? form.requestSubmit() : form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  }
}

/* --------------------------------------------------------------------------
 * Public lifecycle
 * ------------------------------------------------------------------------ */
export async function render(container, ctx) {
  destroy();
  alive = true;
  ctxRef = ctx || {};
  root = container;
  state = freshState();
  root.innerHTML = shellHtml();
  exportBtnEl = $('#adm-log-export');
  root.addEventListener('click', onRootClick);
  root.addEventListener('change', onRootChange);
  root.addEventListener('input', onRootInput);
  root.addEventListener('submit', onRootSubmit);
  root.addEventListener('keydown', onRootKeydown);
  syncFilterInputs();
  renderStats();
  renderList();
  updateChrome();
  await load();
}

export function destroy() {
  alive = false;
  loadSeq += 1;
  debouncedSearch.cancel();
  try { closeAllModals(); } catch { /* noop */ }
  if (root) {
    root.removeEventListener('click', onRootClick);
    root.removeEventListener('change', onRootChange);
    root.removeEventListener('input', onRootInput);
    root.removeEventListener('submit', onRootSubmit);
    root.removeEventListener('keydown', onRootKeydown);
  }
  exportBtnEl = null;
  root = null;
  ctxRef = null;
  state = null;
}
