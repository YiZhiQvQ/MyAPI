/* ==========================================================================
 * MyAPI Admin · models.js
 * 模型管理：模型目录 / 计费方案（预设 / 默认兜底 / 自定义表达式）/ 渠道绑定与上游映射
 * Pure ES module — imports shared runtime helpers from ./core.js
 * ========================================================================== */

import {
  api,
  toast,
  confirmDialog,
  openModal,
  closeAllModals,
  icon,
  escapeHtml,
  formatNumber,
  formatDateTime,
  relativeTime,
} from './core.js';
import { createUpstreamPicker } from './upstream-picker.js';

/* --------------------------------------------------------------------------
 * Module state & tiny helpers
 * ------------------------------------------------------------------------ */
let root = null;
let alive = false;
let loadSeq = 0;
let state = null;
let formSeq = 0;

const $ = (sel, el = root) => (el ? el.querySelector(sel) : null);
const esc = (v) => escapeHtml(v === null || v === undefined ? '' : v);
const num = (v, fb = 0) => { const n = Number(v); return Number.isFinite(n) ? n : fb; };

function freshState() {
  return {
    items: [],
    meta: normalizeMeta(null),
    loaded: false,
    loading: true,
    error: '',
    filters: { q: '', status: 'all' },
    busy: new Set(),
  };
}

function normalizeMeta(raw) {
  const m = raw && typeof raw === 'object' ? raw : {};
  const fallbackDefault = {
    label: '使用默认兜底表达式',
    expression: '',
    summary: '使用系统默认兜底表达式计费',
  };
  return {
    presets: Array.isArray(m.presets) ? m.presets.filter((p) => p && typeof p === 'object' && p.key) : [],
    default: m.default && typeof m.default === 'object' ? m.default : fallbackDefault,
    customHelp: m.custom_help && typeof m.custom_help === 'object' ? m.custom_help : { variables: [], functions: [], note: '' },
    providers: Array.isArray(m.providers) ? m.providers.filter((p) => p && p.key) : [],
    channels: Array.isArray(m.channels) ? m.channels.filter((c) => c && c.id !== undefined) : [],
    quotaPerUnit: num(m.quota_per_unit, 1000000) || 1000000,
    currency: m.currency || 'CNY',
    sampleInput: m.sample_input && typeof m.sample_input === 'object' ? m.sample_input : { p: 1000000, c: 100000, cr: 500000 },
  };
}

function providerLabel(providerKey) {
  const key = String(providerKey || '');
  const meta = state && state.meta ? state.meta : { providers: [] };
  const info = (meta.providers || []).find((p) => String(p.key) === key);
  if (info && info.label) return String(info.label);
  if (key === 'deepseek') return 'DeepSeek';
  if (key === 'minimax') return 'MiniMax';
  if (key === 'generic-openai') return '通用 OpenAI 兼容';
  if (key === 'generic-anthropic') return '通用 Anthropic 兼容';
  return key || '未知类型';
}

function channelStatusText(status) {
  return Number(status) === 1 ? '启用' : '停用';
}

/* --------------------------------------------------------------------------
 * Render helpers
 * ------------------------------------------------------------------------ */
function statsSkeleton() {
  return Array.from({ length: 4 }, () => `
    <div class="adm-stat adm-stat-sk" aria-hidden="true">
      <span class="skeleton skeleton-text" style="width:38%"></span>
      <span class="skeleton" style="width:54%;height:26px;margin-top:12px;border-radius:8px"></span>
      <span class="skeleton skeleton-text" style="width:66%;margin-top:10px"></span>
    </div>`).join('');
}

function cardsSkeleton(n = 4) {
  return `<div class="adm-models-grid" aria-hidden="true">${Array.from({ length: n }, () => `
    <div class="adm-model-card adm-model-card-sk">
      <div class="adm-model-top">
        <span class="skeleton" style="width:36px;height:36px;border-radius:8px;flex:none"></span>
        <div style="flex:1;min-width:0">
          <span class="skeleton skeleton-text" style="display:block;width:36%"></span>
          <span class="skeleton skeleton-text" style="display:block;width:58%;margin-top:8px"></span>
        </div>
      </div>
      <span class="skeleton" style="display:block;height:96px;border-radius:8px"></span>
      <span class="skeleton" style="display:block;height:52px;border-radius:8px"></span>
      <span class="skeleton" style="display:block;height:32px;width:64%;border-radius:8px"></span>
    </div>`).join('')}</div>`;
}

function errorStateHtml(message) {
  return `<div class="adm-card"><div class="state is-error adm-empty" role="alert">
    <span class="state-icon">${icon('alert', 22)}</span>
    <div class="state-title">模型列表加载失败</div>
    <p class="state-desc">${esc(message || '请检查网络连接后重试')}</p>
    <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="retry">${icon('refresh', 15)}重新加载</button></div>
  </div></div>`;
}

function localizeTierText(text) {
  return String(text === null || text === undefined ? '' : text)
    .replace(/\boff_peak\b/g, '空闲')
    .replace(/\bpeak\b/g, '高峰')
    .replace(/\bflat\b/g, '按量')
    .replace(/\bdefault\b/g, '默认');
}

function humanizePricingMessage(text) {
  return String(text === null || text === undefined ? '' : text)
    .replace(/pricing\.expression\s*无效\s*[:：]\s*/g, '自定义计费表达式无效：')
    .replace(/pricing\.preset_key\s*无效\s*[:：]\s*/g, '计费预设无效：')
    .replace(/pricing\.expression/g, '自定义计费表达式')
    .replace(/pricing\.preset_key/g, '计费预设')
    .replace(/pricing\./g, '');
}

function pricingMeta(model) {
  const p = model && model.pricing && typeof model.pricing === 'object' ? model.pricing : {};
  const mode = ['preset', 'custom', 'default'].includes(String(p.mode)) ? String(p.mode) : 'default';
  let badge = { label: '默认兜底', cls: 'badge-neutral', mode };
  if (mode === 'preset') badge = { label: p.preset_label || '预设计费', cls: 'badge-blue', mode };
  else if (mode === 'custom') badge = { label: '自定义表达式', cls: 'badge-cyan', mode };
  return { mode, badge, priceSummary: localizeTierText(p.price_summary || ''), expression: String(p.expression || ''), customExpression: p.custom_expression ? String(p.custom_expression) : '', presetKey: p.preset_key || '' };
}

function bindingHtml(binding) {
  const name = binding.name || binding.channel_name || `渠道 #${binding.id}`;
  const upstream = String(binding.upstream_model || '').trim();
  const wildcard = !!binding.wildcard;
  const title = `${name} → ${upstream || '原样透传'}${wildcard ? '（通配全部模型）' : ''}`;
  return `<span class="adm-binding-chip${wildcard ? ' is-wildcard' : ''}" title="${esc(title)}">
    <span class="adm-binding-channel">${esc(name)}</span>${icon('arrow-right', 11)}<span class="mono adm-binding-up">${esc(upstream || '原样透传')}</span>${wildcard ? '<span class="adm-binding-wild">通配</span>' : ''}
  </span>`;
}

/* --------------------------------------------------------------------------
 * Page shell
 * ------------------------------------------------------------------------ */
function shellHtml() {
  return `<div class="adm-page adm-models">
    <header class="adm-head">
      <div class="adm-head-main">
        <h1 class="adm-title">模型管理</h1>
        <p class="adm-sub">管理模型、计费方案与渠道映射</p>
      </div>
      <div class="adm-actions">
        <button type="button" class="icon-btn bare adm-refresh" data-action="refresh" aria-label="刷新模型列表" title="刷新列表">${icon('refresh', 18)}</button>
        <button type="button" class="btn btn-primary" data-action="add-model">${icon('plus', 16)}<span>新建模型</span></button>
      </div>
    </header>
    <section class="adm-stats" id="adm-model-stats" aria-label="模型概览"></section>
    <section class="adm-toolbar" aria-label="筛选模型">
      <div class="search-field">
        ${icon('search', 16)}
        <input id="adm-model-q" class="input" type="search" placeholder="搜索模型标识或显示名称" aria-label="搜索模型" autocomplete="off" maxlength="80" spellcheck="false">
        <button type="button" class="search-clear" data-action="clear-q" aria-label="清除搜索" title="清除搜索" hidden>${icon('close', 13)}</button>
      </div>
      <label class="adm-filter">
        <span class="adm-filter-label">状态</span>
        <select id="adm-model-status" class="select" aria-label="按状态筛选">
          <option value="all">全部状态</option>
          <option value="enabled">启用</option>
          <option value="disabled">停用</option>
        </select>
      </label>
      <span class="adm-toolbar-spacer"></span>
      <span class="adm-toolbar-meta" id="adm-model-count" aria-live="polite"></span>
    </section>
    <div id="adm-model-list" aria-live="polite"></div>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Stats & list
 * ------------------------------------------------------------------------ */
function renderStats() {
  const box = $('#adm-model-stats');
  if (!box) return;
  if (!state.loaded) {
    if (state.loading) { box.hidden = false; box.innerHTML = statsSkeleton(); }
    else { box.hidden = true; box.innerHTML = ''; }
    return;
  }
  box.hidden = false;
  const items = state.items;
  const enabled = items.filter((m) => m.enabled === true || Number(m.enabled) === 1).length;
  const bound = items.filter((m) => Array.isArray(m.channels) && m.channels.length > 0).length;
  const unbound = Math.max(0, items.length - bound);
  const listed = items.filter((m) => (m.enabled === true || Number(m.enabled) === 1) && (m.visible === true || Number(m.visible) === 1)).length;
  box.innerHTML = `
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">模型总数</span><span class="adm-stat-ico">${icon('layers', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatNumber(items.length))}<span class="adm-stat-unit">个</span></div>
      <div class="adm-stat-sub">启用 ${enabled} 个 · 停用 ${items.length - enabled} 个</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">启用中</span><span class="adm-stat-ico">${icon('check-circle', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatNumber(enabled))}<span class="adm-stat-unit">个</span></div>
      <div class="adm-stat-sub">${listed} 个在 /v1/models 中列出</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">已绑定模型</span><span class="adm-stat-ico">${icon('route', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatNumber(bound))}<span class="adm-stat-unit">个</span></div>
      <div class="adm-stat-sub">至少绑定一个渠道的模型数量</div>
    </div>
    <div class="adm-stat${unbound > 0 ? ' is-warn' : ''}">
      <div class="adm-stat-head"><span class="adm-stat-label">未绑定模型</span><span class="adm-stat-ico${unbound > 0 ? ' is-amber' : ''}">${icon('alert', 16)}</span></div>
      <div class="adm-stat-val${unbound > 0 ? ' is-warning-text' : ''}">${esc(formatNumber(unbound))}<span class="adm-stat-unit">个</span></div>
      <div class="adm-stat-sub">${unbound > 0 ? '未绑定渠道的模型暂不可调用' : '全部模型已绑定渠道'}</div>
    </div>`;
}

function filteredItems() {
  if (!state) return [];
  const q = String(state.filters.q || '').trim().toLowerCase();
  return state.items.filter((m) => {
    const enabled = m.enabled === true || Number(m.enabled) === 1;
    if (state.filters.status === 'enabled' && !enabled) return false;
    if (state.filters.status === 'disabled' && enabled) return false;
    if (!q) return true;
    return String(m.model_name || '').toLowerCase().includes(q) || String(m.display_name || '').toLowerCase().includes(q);
  });
}

function modelCardHtml(model) {
  const id = Number(model.id);
  const name = String(model.model_name || '');
  const displayName = String(model.display_name || '');
  const enabled = model.enabled === true || Number(model.enabled) === 1;
  const visible = model.visible === true || Number(model.visible) === 1;
  const bindings = Array.isArray(model.channels) ? model.channels : [];
  const pricing = pricingMeta(model);
  const logCount = num(model.log_count);
  const hasUsage = model.has_usage === true || logCount > 0;
  const canDelete = model.can_delete === true;
  const deleteReason = String(model.delete_block_reason || '当前不可删除该模型');
  const delBtn = canDelete
    ? `<button type="button" class="btn btn-danger btn-sm adm-model-del" data-action="delete" data-id="${id}" aria-label="删除模型 ${esc(name)}" title="删除模型">${icon('trash', 14)}<span>删除</span></button>`
    : `<button type="button" class="btn btn-outline btn-sm adm-model-del is-locked" data-action="delete" data-id="${id}" aria-disabled="true" aria-label="不能删除模型 ${esc(name)}：${esc(deleteReason)}" title="${esc(deleteReason)}">${icon('trash', 14)}<span>删除</span></button>`;
  const lockNote = canDelete
    ? ''
    : `<div class="adm-model-lock-note" title="${esc(deleteReason)}">${icon('lock', 12)}<span>不可删除：${esc(deleteReason)}</span></div>`;
  const summaryText = pricing.priceSummary || (pricing.mode === 'custom' ? '自定义计费表达式' : (pricing.expression || '使用默认兜底表达式'));
  const exprText = pricing.mode === 'custom' ? (pricing.customExpression || pricing.expression || '') : '';
  // 近期性能：最近 10 次调用的平均首字 TTFT + 输出吞吐 TPS（仅成功调用计入指标；非流式无独立首字，不计入 TTFT）。
  const recent = (model.recent_perf && typeof model.recent_perf === 'object') ? model.recent_perf : {};
  const rLimit = Math.max(1, Math.round(num(recent.sample_limit, 10)));
  const rCalls = Math.max(0, Math.round(num(recent.calls)));
  const rOk = Math.max(0, Math.round(num(recent.ok_calls)));
  const rTtftRaw = recent.avg_ttft_ms;
  const rTtft = rTtftRaw !== null && rTtftRaw !== undefined && Number.isFinite(Number(rTtftRaw)) ? Number(rTtftRaw) : null;
  const rTpsRaw = recent.tps;
  const rTps = rTpsRaw !== null && rTpsRaw !== undefined && Number.isFinite(Number(rTpsRaw)) ? Number(rTpsRaw) : null;
  const rTtftN = Math.max(0, Math.round(num(recent.ttft_samples)));
  const rTpsN = Math.max(0, Math.round(num(recent.tps_samples)));
  const rTtftText = rTtft === null ? '—' : (rTtft >= 1000 ? `${(rTtft / 1000).toFixed(2)} s` : `${Math.round(rTtft)} ms`);
  const rTpsText = rTps === null ? '—' : `${rTps.toFixed(1)} tps`;
  const perfHtml = `<div class="adm-model-perf" aria-label="近期模型性能">
      <div class="adm-model-perf-head">
        <span class="adm-model-perf-k">${icon('activity', 13)}<span>近期性能</span></span>
        <span class="adm-model-perf-calls">${rCalls ? `最近 ${esc(formatNumber(rCalls))} 次调用${rOk === rCalls ? '' : `（成功 ${esc(formatNumber(rOk))} 次）`}` : '暂无调用'}</span>
      </div>
      <div class="adm-model-perf-row">
        <div class="adm-model-perf-cell" title="平均首字 TTFT：取最近 ${rLimit} 次调用，仅统计其中成功的流式调用（${rTtftN} 条样本）；非流式没有独立首字时间，不计入">
          <span class="adm-model-perf-name">平均首字 TTFT</span>
          <b class="adm-model-perf-val">${esc(rTtftText)}</b>
          <span class="adm-model-perf-sub">${rTtftN ? `流式样本 ${esc(formatNumber(rTtftN))} 条` : '暂无可统计样本'}</span>
        </div>
        <div class="adm-model-perf-cell" title="输出吞吐 TPS：输出 Tokens ÷ 生成耗时；流式扣除首字耗时（use_time − first_token_ms），非流式按总耗时；取自最近 ${rLimit} 次调用中成功的有效样本 ${rTpsN} 条">
          <span class="adm-model-perf-name">吞吐 TPS</span>
          <b class="adm-model-perf-val">${esc(rTpsText)}</b>
          <span class="adm-model-perf-sub">${rTpsN ? `有效样本 ${esc(formatNumber(rTpsN))} 条` : '暂无可统计样本'}</span>
        </div>
      </div>
    </div>`;
  return `<article class="adm-model-card${enabled ? '' : ' is-off'}${bindings.length === 0 ? ' is-unbound' : ''}" data-model-id="${id}" aria-label="模型 ${esc(name)}">
    <div class="adm-model-top">
      <span class="adm-mod-tile is-blue" aria-hidden="true">${icon('layers', 18)}</span>
      <div class="adm-model-headmain">
        <div class="adm-model-title-row">
          <h2 class="adm-model-title mono">${esc(name || '未命名模型')}</h2>
          ${enabled ? '<span class="badge badge-success"><span class="dot"></span>启用</span>' : '<span class="badge badge-neutral"><span class="dot"></span>停用</span>'}
          ${visible ? '' : '<span class="badge badge-neutral">不在 /v1/models 列出</span>'}
          ${bindings.length === 0 ? '<span class="badge badge-warning"><span class="dot"></span>未绑定渠道</span>' : ''}
        </div>
        ${displayName && displayName !== name ? `<div class="adm-model-display">${esc(displayName)}</div>` : ''}
        ${model.description ? `<p class="adm-model-desc">${esc(model.description)}</p>` : ''}
      </div>
    </div>
    <div class="adm-model-facts">
      <div class="adm-model-fact-head">
        <span class="adm-model-fact-k">${icon('coins', 13)}<span>计费方案</span></span>
        <span class="badge ${pricing.badge.cls}">${esc(pricing.badge.label)}</span>
      </div>
      <div class="adm-model-price" title="${esc(summaryText)}">${esc(summaryText)}</div>
      ${exprText ? `<code class="adm-model-expr mono" title="${esc(exprText)}">${esc(exprText)}</code>` : ''}
    </div>
    <div class="adm-model-bindings">
      <div class="adm-model-fact-head">
        <span class="adm-model-fact-k">${icon('route', 13)}<span>渠道映射</span></span>
        <span class="adm-model-binding-count">${bindings.length ? `${esc(formatNumber(bindings.length))} 个渠道` : '未绑定'}</span>
      </div>
    ${bindings.length
        ? `<div class="adm-tags adm-model-binding-tags">${bindings.map(bindingHtml).join('')}</div>`
        : `<div class="adm-model-unbound">${icon('alert', 14)}<span>未绑定渠道，暂不可调用</span></div>`}
    </div>
    ${perfHtml}
    ${lockNote}
    <div class="adm-model-foot">
      <span class="adm-model-calls">${hasUsage ? `${icon('activity', 13)}<span>调用 ${esc(formatNumber(logCount || 1))} 次</span>` : `${icon('activity', 13)}<span>暂无调用</span>`}</span>
      <span class="adm-foot-spacer"></span>
      <button type="button" class="btn btn-outline btn-sm" data-action="edit" data-id="${id}">${icon('edit', 14)}<span>编辑</span></button>
      <button type="button" class="btn btn-ghost btn-sm" data-action="toggle" data-id="${id}">${icon('power', 14)}<span>${enabled ? '停用' : '启用'}</span></button>
      ${delBtn}
    </div>
  </article>`;
}

function renderList() {
  const box = $('#adm-model-list');
  if (!box) return;
  if (!state.loaded) {
    box.innerHTML = state.loading ? cardsSkeleton(4) : errorStateHtml(state.error);
    return;
  }
  const strip = state.error
    ? `<div class="adm-inline-error adm-inline-error-standalone" role="alert">${icon('alert-circle', 15)}<span>刷新失败：${esc(state.error)}</span><button type="button" class="btn-link" data-action="retry">重试</button></div>`
    : '';
  if (!state.items.length) {
    box.innerHTML = `${strip}<div class="adm-card"><div class="state adm-empty">
      <span class="state-icon">${icon('layers', 22)}</span>
      <div class="state-title">尚未创建模型</div>
      <p class="state-desc">创建模型后可设置计费方案并绑定渠道</p>
      <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="add-model">${icon('plus', 15)}新建模型</button></div>
    </div></div>`;
    return;
  }
  const items = filteredItems();
  if (!items.length) {
    box.innerHTML = `${strip}<div class="adm-card"><div class="state adm-empty">
      <span class="state-icon">${icon('search', 22)}</span>
      <div class="state-title">没有符合条件的模型</div>
      <p class="state-desc">请调整搜索关键词或状态筛选</p>
      <div class="state-actions"><button type="button" class="btn btn-outline btn-sm" data-action="reset-filters">${icon('rotate', 15)}清空筛选</button></div>
    </div></div>`;
    return;
  }
  box.innerHTML = `${strip}<div class="adm-models-grid">${items.map(modelCardHtml).join('')}</div>`;
}

function updateChrome() {
  if (!root || !state) return;
  const countEl = $('#adm-model-count');
  if (countEl) {
    if (state.loading && state.loaded) countEl.innerHTML = `<span class="spinner sm"></span><span>正在刷新…</span>`;
    else if (state.loaded) countEl.textContent = `共 ${formatNumber(filteredItems().length)} 个模型`;
    else countEl.textContent = '';
  }
  const refreshBtn = root.querySelector('.adm-refresh');
  if (refreshBtn) refreshBtn.classList.toggle('is-spinning', !!state.loading);
  const list = $('#adm-model-list');
  if (list) list.classList.toggle('is-loading', !!(state.loading && state.loaded));
  const page = root.querySelector('.adm-page');
  if (page) page.setAttribute('aria-busy', state.loading ? 'true' : 'false');
  const clear = root.querySelector('[data-action="clear-q"]');
  const q = $('#adm-model-q');
  if (clear && q) clear.hidden = !q.value;
}

function syncFilterInputs() {
  const q = $('#adm-model-q');
  const st = $('#adm-model-status');
  if (q) q.value = state.filters.q || '';
  if (st) st.value = state.filters.status || 'all';
}

function resetFilters() {
  state.filters = { q: '', status: 'all' };
  syncFilterInputs();
  renderList();
  updateChrome();
}

/* --------------------------------------------------------------------------
 * Loading
 * ------------------------------------------------------------------------ */
async function load({ silent = false } = {}) {
  if (!alive || !state) return;
  const seq = ++loadSeq;
  state.loading = true;
  state.error = '';
  updateChrome();
  if (!state.loaded) renderList();
  try {
    const data = await api('/api/admin/models');
    if (!alive || seq !== loadSeq) return;
    state.items = Array.isArray(data && data.items) ? data.items : [];
    state.meta = normalizeMeta(data && data.meta);
    state.loaded = true;
    state.loading = false;
    state.error = '';
    renderStats();
    renderList();
    updateChrome();
  } catch (err) {
    if (!alive || seq !== loadSeq) return;
    state.loading = false;
    state.error = (err && err.message) || '加载模型列表失败，请稍后重试';
    if (!state.loaded) { renderStats(); renderList(); }
    else if (!silent) toast(state.error, 'error');
    updateChrome();
  }
}

/* --------------------------------------------------------------------------
 * Actions: toggle / delete
 * ------------------------------------------------------------------------ */
async function toggleModel(model, btn) {
  if (!alive || !state || !model) return;
  const id = Number(model.id);
  const name = model.model_name || '该模型';
  const busyKey = `toggle:${id}`;
  if (state.busy.has(busyKey)) return;
  const enabling = !(model.enabled === true || Number(model.enabled) === 1);
  if (!enabling) {
    const ok = await confirmDialog({
      title: '停用模型？',
      message: `停用「${name}」后，调用该模型的请求会被拒绝，模型也不会出现在 /v1/models 列表中（visible 设置保留）；已有用量与计费不受影响，可随时重新启用`,
      confirmText: '停用模型',
      danger: true,
      icon: 'power',
    });
    if (!ok || !alive) return;
  }
  state.busy.add(busyKey);
  const original = btn ? btn.innerHTML : '';
  if (btn && btn.isConnected) {
    btn.disabled = true;
    btn.classList.add('is-busy');
    btn.innerHTML = `<span class="spinner sm"></span><span>处理中…</span>`;
  }
  try {
    const resp = await api(`/api/admin/models/${id}`, { method: 'PATCH', body: { enabled: enabling } });
    if (!alive) return;
    toast((resp && resp.message) || (enabling ? `已启用模型「${name}」` : `已停用模型「${name}」`), 'success');
    await load({ silent: true });
  } catch (err) {
    if (btn && btn.isConnected) { btn.disabled = false; btn.classList.remove('is-busy'); btn.innerHTML = original; }
    if (alive) toast((err && err.message) || '切换模型状态失败，请稍后重试', 'error');
  } finally {
    if (state) state.busy.delete(busyKey);
  }
}

async function deleteModel(model) {
  if (!alive || !state || !model) return;
  const id = Number(model.id);
  const name = model.model_name || '该模型';
  if (model.can_delete !== true) {
    toast(String(model.delete_block_reason || '当前不可删除该模型，请改为停用'), 'warning');
    return;
  }
  const ok = await confirmDialog({
    title: '删除模型？',
    message: `将删除模型「${name}」，并移除其计费配置、渠道映射与令牌限制中的引用；历史用量记录仍会保留并显示为「${name}（已删除）」；\n\n若有渠道仅绑定该模型，或令牌仅允许该模型，它们会被自动停用（可在对应页面调整后重新启用）；此操作无法撤销`,
    confirmText: '删除模型',
    danger: true,
    icon: 'trash',
  });
  if (!ok || !alive) return;
  try {
    const resp = await api(`/api/admin/models/${id}`, { method: 'DELETE' });
    if (!alive) return;
    toast((resp && resp.message) || `已删除模型「${name}」`, 'success');
    await load({ silent: true });
  } catch (err) {
    if (!alive) return;
    toast((err && err.message) || '删除模型失败，请稍后重试', 'error');
    // 409 可能来自过期状态：刷新后按 can_delete 锁定入口
    if (err && err.status === 409) await load({ silent: true });
  }
}

/* --------------------------------------------------------------------------
 * Modal helpers
 * ------------------------------------------------------------------------ */
function clearFieldErrors(form) {
  form.querySelectorAll('.field-error').forEach((el) => { el.textContent = ''; });
  form.querySelectorAll('.is-invalid').forEach((el) => el.classList.remove('is-invalid'));
}

function applyFieldErrors(form, errors) {
  let first = null;
  Object.keys(errors || {}).forEach((key) => {
    const message = String(errors[key] || '');
    if (!message) return;
    const errEl = form.querySelector(`[data-error-for="${key}"]`);
    if (errEl) errEl.textContent = message;
    Array.from(form.querySelectorAll(`[data-field="${key}"]`)).forEach((input) => {
      input.classList.add('is-invalid');
      if (!first && typeof input.focus === 'function') first = input;
    });
  });
  if (first) {
    try { first.focus({ preventScroll: false }); } catch { /* noop */ }
    try { first.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch { /* noop */ }
  }
}

function readField(form, name) {
  const el = form.querySelector(`[name="${name}"]`);
  if (!el) return '';
  if (el.type === 'checkbox') return el.checked;
  return el.value === null || el.value === undefined ? '' : String(el.value);
}

function mountFormModal({ title, subtitle = '', size = 'md', body, submitText = '保存', cancelText = '取消', onSubmit, onReady, initialFocus = null }) {
  const formId = `adm-model-form-${++formSeq}`;
  const handle = openModal({
    title,
    subtitle,
    size,
    initialFocus,
    content: `<form class="adm-form" id="${formId}" novalidate>${body}</form>`,
    footer: `<button type="button" class="btn btn-ghost" data-modal-close>${esc(cancelText)}</button>
      <button type="submit" form="${formId}" class="btn btn-primary" data-form-submit>${esc(submitText)}</button>`,
  });
  const form = handle.query(`#${formId}`);
  const submitBtn = handle.query('[data-form-submit]');
  const clearOwnErrors = (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const key = target.getAttribute('data-field');
    if (key) {
      form.querySelectorAll(`[data-error-for="${key}"]`).forEach((el) => { el.textContent = ''; });
      form.querySelectorAll(`[data-field="${key}"]`).forEach((el) => el.classList.remove('is-invalid'));
    }
    if (target.name === 'pricing_choice') {
      form.querySelectorAll('[data-error-for="pricing"], [data-error-for="pricing_expr"]').forEach((el) => { el.textContent = ''; });
      form.querySelectorAll('.adm-price-option').forEach((el) => el.classList.remove('is-invalid'));
    }
    const box = form.querySelector('.adm-form-error');
    if (box && !box.hidden) { box.hidden = true; box.textContent = ''; }
  };
  form.addEventListener('input', clearOwnErrors);
  form.addEventListener('change', clearOwnErrors);
  const setError = (message) => {
    const box = form.querySelector('.adm-form-error');
    if (!box) return;
    box.hidden = !message;
    if (!message) { box.textContent = ''; return; }
    box.innerHTML = `${icon('alert-circle', 15)}<span></span>`;
    box.querySelector('span').textContent = String(message);
    try { box.scrollIntoView({ block: 'nearest' }); } catch { /* noop */ }
  };
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (submitBtn.disabled) return;
    setError('');
    clearFieldErrors(form);
    const original = submitBtn.innerHTML;
    submitBtn.disabled = true;
    submitBtn.innerHTML = `<span class="spinner sm"></span><span>处理中…</span>`;
    try {
      await onSubmit({ form, handle, setError, submitBtn });
    } catch (err) {
      if (err && err.fieldErrors) { applyFieldErrors(form, err.fieldErrors); return; }
      setError(err && err.message ? err.message : '操作失败，请稍后重试');
    } finally {
      if (submitBtn.isConnected) { submitBtn.disabled = false; submitBtn.innerHTML = original; }
    }
  });
  if (onReady) onReady({ form, handle, submitBtn, setError });
  return { handle, form, submitBtn, setError };
}

/* --------------------------------------------------------------------------
 * Model create / edit modal
 * ------------------------------------------------------------------------ */
function priceOptionHtml({ value, title, description, summary, expression, checked, badge, wide = false }) {
  return `<label class="adm-price-option${checked ? ' is-checked' : ''}${wide ? ' is-wide' : ''}"${description ? ` title="${esc(description)}"` : ''}>
    <input type="radio" name="pricing_choice" value="${esc(value)}"${checked ? ' checked' : ''}>
    <span class="adm-price-option-body">
      <span class="adm-price-option-head">
        <span class="adm-price-option-title">${esc(title)}${badge ? `<span class="badge ${badge.cls} badge-sm">${esc(badge.label)}</span>` : ''}</span>
        <span class="adm-price-option-radio" aria-hidden="true"></span>
      </span>
      ${description ? `<span class="adm-price-option-desc">${esc(description)}</span>` : ''}
      ${summary ? `<span class="adm-price-option-summary">${esc(summary)}</span>` : ''}
      ${expression ? `<code class="adm-price-option-expr mono" title="${esc(expression)}">${esc(expression)}</code>` : ''}
    </span>
  </label>`;
}

function bindRowHtml(ch, { isEdit, originalUpstream, checked }) {
  const id = Number(ch.id);
  const provider = String(ch.provider || '');
  const label = ch.provider_label || providerLabel(provider);
  const status = Number(ch.status) === 1;
  const wildcard = !!ch.wildcard;
  if (wildcard) {
    return `<div class="adm-channel-bind is-wildcard" data-channel-id="${id}">
      <label class="adm-bind-check">
        <input type="checkbox" checked disabled data-wildcard-auto aria-label="通配渠道 ${esc(ch.name || '')} 自动覆盖全部模型">
        <span class="adm-bind-info">
          <span class="adm-bind-name">${esc(ch.name || `渠道 #${id}`)}<span class="badge badge-neutral badge-sm">通配全部模型</span><span class="badge ${status ? 'badge-success' : 'badge-neutral'} badge-sm">${channelStatusText(ch.status)}</span></span>
          <span class="adm-bind-meta">${esc(label)} · 通配渠道自动覆盖所有模型，无需填写上游模型</span>
        </span>
      </label>
      <div class="adm-bind-wild-note">${icon('info', 13)}<span>未设置映射时按公开模型名原样透传；该渠道在「渠道」页以 * 通配全部模型</span></div>
    </div>`;
  }
  const value = isEdit ? (originalUpstream !== undefined ? originalUpstream : '') : '';
  const inputId = `adm-up-channel-${id}`;
  const dlId = `adm-up-dl-${id}`;
  const errKey = `upstream_${id}`;
  return `<div class="adm-channel-bind${checked ? ' is-checked' : ''}" data-channel-id="${id}" data-provider="${esc(provider)}">
    <div class="adm-bind-main">
      <label class="adm-bind-check">
        <input type="checkbox" name="model_channel" value="${id}" data-channel-check${checked ? ' checked' : ''} aria-label="由此渠道 ${esc(ch.name || '')} 提供该模型">
        <span class="adm-bind-info">
          <span class="adm-bind-name">${esc(ch.name || `渠道 #${id}`)}<span class="badge badge-blue badge-sm">${esc(label)}</span><span class="badge ${status ? 'badge-success' : 'badge-neutral'} badge-sm">${channelStatusText(ch.status)}</span></span>
          <span class="adm-bind-meta">${esc(label)} · 优先级 ${esc(String(ch.priority === undefined || ch.priority === null ? '—' : ch.priority))}${status ? '' : ' · 停用渠道不参与路由'}</span>
        </span>
      </label>
    </div>
    <div class="adm-upstream-wrap">
      <div class="adm-upstream-head">
        <label class="adm-upstream-label" for="${inputId}">上游模型</label>
        <button type="button" class="btn-link adm-upstream-fetch" data-action="fetch-upstream" data-channel="${id}" aria-label="获取 ${esc(ch.name || '')} 的上游模型列表">${icon('refresh', 12)}<span>获取上游模型</span></button>
      </div>
      <div class="adm-combo adm-upstream-combo">
        <input id="${inputId}" class="input mono adm-upstream-input adm-combo-input" type="text" data-upstream-channel="${id}" data-field="${esc(errKey)}" value="${esc(value)}" placeholder="${checked ? '点击选择上游模型，或直接输入' : '勾选渠道后可填写'}" maxlength="128" autocomplete="off" spellcheck="false" aria-label="${esc(ch.name || '')} 的上游模型" aria-describedby="us-${id}" ${checked ? '' : 'disabled'}>
        <button type="button" class="adm-combo-toggle" data-upstream-toggle="${id}" aria-label="展开 ${esc(ch.name || '')} 的上游模型列表" aria-expanded="false" tabindex="-1" hidden>${icon('chevron-down', 14)}</button>
        <ul class="adm-combo-list" id="${dlId}" data-upstream-list="${id}" role="listbox" hidden></ul>
      </div>
      <p class="adm-upstream-status" id="us-${id}" data-upstream-status="${id}" aria-live="polite"></p>
    </div>
    <p class="field-error" data-error-for="${esc(errKey)}" role="alert"></p>
  </div>`;
}

function mapServerError(message, code) {
  const m = humanizePricingMessage(message || '');
  const c = String(code || '');
  const errors = {};
  if (c === 'model_exists' || /模型标识|model_name|已存在/.test(m)) errors.model_name = m;
  if (/显示名称|display_name|显示名/.test(m)) errors.display_name = m;
  if (/描述|description/.test(m)) errors.description = m;
  if (/上游模型|upstream_model|upstream/.test(m)) errors.channels = m;
  else if (/渠道|channel_needs_model|model_requires_channel|绑定|channel_id/.test(m)) errors.channels = m;
  if (/表达式|expression|preset_key|preset|计费方案|计费表达式|计费预设/.test(m)) {
    errors.pricing = m;
    errors.pricing_expr = m;
  }
  return errors;
}

function openModelForm(model = null) {
  if (!alive || !state) return;
  const isEdit = !!model;
  const meta = state.meta;
  const presets = meta.presets.slice();
  const def = meta.default || {};
  const modelName = isEdit ? String(model.model_name || '') : '';
  const displayName = isEdit ? String(model.display_name || '') : '';
  const description = isEdit ? String(model.description || '') : '';
  const channels = meta.channels.slice();
  const hasChannels = channels.length > 0;
  const enabled = isEdit ? (model.enabled === true || Number(model.enabled) === 1) : hasChannels;
  const visible = isEdit ? (model.visible !== false && Number(model.visible) !== 0) : true;

  const originalExplicit = new Map();
  const pricing = isEdit ? pricingMeta(model) : null;
  if (isEdit && Array.isArray(model.channels)) {
    model.channels.forEach((b) => {
      if (!b || b.wildcard) return;
      const cid = Number(b.id !== undefined ? b.id : b.channel_id);
      if (Number.isFinite(cid)) originalExplicit.set(cid, String(b.upstream_model === undefined || b.upstream_model === null ? '' : b.upstream_model));
    });
  }
  let choice = 'default';
  let customExpr = '';
  if (isEdit && pricing) {
    if (pricing.mode === 'preset' && pricing.presetKey) {
      if (presets.some((p) => String(p.key) === pricing.presetKey)) choice = `preset:${pricing.presetKey}`;
      else { choice = 'custom'; customExpr = pricing.expression || ''; }
    } else if (pricing.mode === 'custom') {
      choice = 'custom';
      customExpr = pricing.customExpression || pricing.expression || '';
    } else {
      choice = 'default';
    }
  } else {
    choice = presets.length ? `preset:${presets[0].key}` : 'default';
  }
  const enabledWildcard = channels.some((c) => c.wildcard && Number(c.status) === 1);

  const presetCards = presets.map((p, idx) => priceOptionHtml({
    value: `preset:${p.key}`,
    title: p.label || p.key,
    description: p.description || '',
    summary: localizeTierText(p.summary || ''),
    expression: '',
    checked: choice === `preset:${p.key}`,
    wide: presets.length % 2 === 1 && idx === presets.length - 1,
  })).join('');
  const defaultCard = priceOptionHtml({
    value: 'default',
    title: def.label || '使用默认兜底表达式',
    description: '不在模型管理中单独配置表达式时使用系统默认计费',
    summary: localizeTierText(def.summary || ''),
    expression: def.expression || '',
    checked: choice === 'default',
    wide: true,
  });
  const customCard = priceOptionHtml({
    value: 'custom',
    title: '自定义表达式',
    description: '按 tokens 自行编写计费表达式，保存前会校验语法',
    summary: '',
    expression: '',
    checked: choice === 'custom',
    wide: true,
  });

  const help = meta.customHelp || {};
  const vars = Array.isArray(help.variables) ? help.variables : [];
  const funcs = Array.isArray(help.functions) ? help.functions : [];
  const helpHtml = (vars.length || funcs.length || help.note) ? `<details class="adm-help adm-price-help">
    <summary>${icon('info', 15)}<span>变量与函数帮助</span><span class="adm-adv-hint">自定义表达式</span>${icon('chevron-down', 15)}</summary>
    <div class="adm-help-body">
      ${vars.length ? `<div class="adm-help-item"><div class="adm-help-head"><span class="adm-help-key">变量</span></div>${vars.map((v) => `<div class="adm-help-label"><code>${esc(v.name || '')}</code> ${esc(v.label || '')}</div>`).join('')}</div>` : ''}
      ${funcs.length ? `<div class="adm-help-item"><div class="adm-help-head"><span class="adm-help-key">函数</span></div>${funcs.map((f) => `<div class="adm-help-label"><code>${esc(f.name || '')}</code> ${esc(f.label || '')}</div>`).join('')}</div>` : ''}
      ${help.note ? `<div class="adm-help-item"><span class="adm-help-label">${esc(help.note)}</span></div>` : ''}
      <div class="adm-help-item"><span class="adm-help-label">最终消费金额 = quota ÷ 每元 quota；当前 1 元 = ${esc(formatNumber(meta.quotaPerUnit))} quota；表达式里的系数即「元/百万 tokens」</span></div>
    </div>
  </details>` : '';

  const bindRows = channels.map((ch) => {
    const cid = Number(ch.id);
    const checked = originalExplicit.has(cid);
    return bindRowHtml(ch, { isEdit, originalUpstream: originalExplicit.get(cid), checked });
  }).join('');
  const noChannelNote = hasChannels ? '' : `<div class="adm-notice is-warning">${icon('alert', 15)}<div>尚未配置渠道，启用模型前需先创建渠道并绑定；当前可先停用保存，之后在<button type="button" class="btn-link adm-inline-link" data-action="go-channels">渠道页</button>创建渠道后再启用</div></div>`;

  const body = `
    <div class="adm-form-error" role="alert" hidden></div>
    <section class="adm-form-section">
      <div class="adm-form-section-title"><span class="adm-step-no">1</span><span>基本信息</span></div>
      <div class="adm-form-grid">
        <div class="field">
          <label class="field-label" for="mod-model-name">模型标识 <span class="req">*</span></label>
          <input id="mod-model-name" name="model_name" data-field="model_name" class="input mono" type="text" value="${esc(modelName)}" placeholder="例如 my-model-test" maxlength="64" autocomplete="off" spellcheck="false" autocapitalize="off" ${isEdit ? 'readonly aria-readonly="true"' : ''}>
          <p class="field-hint">${isEdit ? '模型标识是调用请求中的 model 名，创建后不可修改' : '1–64 位，字母或数字开头，可含 . _ : / @ + -；创建后不可修改'}</p>
          <p class="field-error" data-error-for="model_name" role="alert"></p>
        </div>
        <div class="field">
          <label class="field-label" for="mod-display-name">显示名称</label>
          <input id="mod-display-name" name="display_name" data-field="display_name" class="input" type="text" value="${esc(displayName)}" placeholder="留空使用模型标识" maxlength="80" autocomplete="off">
          <p class="field-hint">留空使用模型标识；用于管理、日志与筛选展示</p>
          <p class="field-error" data-error-for="display_name" role="alert"></p>
        </div>
        <div class="field span-2">
          <label class="field-label" for="mod-description">描述</label>
          <textarea id="mod-description" name="description" data-field="description" class="textarea adm-textarea-sm" rows="2" maxlength="500" placeholder="说明模型用途、价格依据或注意事项">${esc(description)}</textarea>
          <p class="field-error" data-error-for="description" role="alert"></p>
        </div>
        <div class="field">
          <div class="adm-switch-row">
            <div>
              <div class="field-label" id="mod-enabled-label">启用模型</div>
              <p class="field-hint">停用后调用会被拒绝，且不在 /v1/models 列出；已有用量不受影响</p>
            </div>
            <label class="switch" title="启用模型">
              <input type="checkbox" id="mod-enabled" name="enabled"${enabled ? ' checked' : ''} aria-labelledby="mod-enabled-label">
              <span class="sr-only">启用模型</span>
            </label>
          </div>
        </div>
        <div class="field">
          <div class="adm-switch-row">
            <div>
              <div class="field-label" id="mod-visible-label">在 /v1/models 中列出</div>
              <p class="field-hint">关闭后仍可调用，但不会出现在 /v1/models 列表</p>
            </div>
            <label class="switch" title="在 /v1/models 中列出">
              <input type="checkbox" id="mod-visible" name="visible"${visible ? ' checked' : ''} aria-labelledby="mod-visible-label">
              <span class="sr-only">在 /v1/models 中列出</span>
            </label>
          </div>
        </div>
      </div>
    </section>
    <section class="adm-form-section">
      <div class="adm-form-section-title"><span class="adm-step-no">2</span><span>计费方案</span></div>
      <div class="adm-price-options" role="radiogroup" aria-label="计费方案">
        ${presetCards}
        ${defaultCard}
        ${customCard}
      </div>
      <p class="adm-price-auto" id="mod-price-auto-hint" aria-live="polite" hidden></p>
      <div class="adm-price-custom" id="adm-custom-pricing"${choice === 'custom' ? '' : ' hidden'}>
        <div class="field">
          <label class="field-label" for="mod-price-expr">自定义计费表达式 <span class="req">*</span></label>
          <textarea id="mod-price-expr" name="pricing_expr" data-field="pricing_expr" class="textarea adm-textarea-code" rows="4" spellcheck="false" autocapitalize="off" autocomplete="off" placeholder='例如 tier("flat", p*1 + cr*0.10 + c*4)'>${esc(customExpr)}</textarea>
          <div class="adm-price-actions">
            <button type="button" class="btn btn-outline btn-sm" data-action="estimate-pricing">${icon('activity', 14)}<span>校验表达式</span></button>
            <span class="adm-price-estimate" id="mod-price-estimate" aria-live="polite"></span>
          </div>
          <p class="field-error" data-error-for="pricing_expr" role="alert"></p>
          ${helpHtml}
        </div>
      </div>
      <p class="field-error" data-error-for="pricing" role="alert"></p>
      <div id="adm-pricing-mismatch" aria-live="polite"></div>
    </section>
    <section class="adm-form-section">
      <div class="adm-form-section-title"><span class="adm-step-no">3</span><span>渠道与上游映射</span></div>
      ${noChannelNote}
      ${hasChannels ? `<div class="adm-bind-toolbar">
        <span class="field-hint">勾选提供该模型的渠道并填写上游模型；启用中的模型至少需要绑定一个渠道${enabledWildcard ? '（已有启用的通配渠道自动覆盖）' : ''}</span>
        <span class="adm-bind-actions"><button type="button" class="btn-link" data-action="bind-all">全选</button><span class="adm-bind-dot">·</span><button type="button" class="btn-link" data-action="bind-none">清空</button></span>
      </div>
      <div class="adm-channel-bind-list" data-field="channels" role="group" aria-label="渠道绑定">${bindRows}</div>
      <div id="adm-bind-mismatch" aria-live="polite"></div>
      <p class="field-hint adm-bind-prop-hint">启用后会出现在令牌可选列表；已开启「限制可用模型」的令牌不会自动加入新模型，需要到令牌页手动勾选</p>
      <p class="field-hint">上游模型为发往渠道的真实模型名；可点击渠道行内「获取上游模型」从上游实时拉取后下拉选择，也可直接输入</p>` : ''}
      <p class="field-error" data-error-for="channels" role="alert"></p>
    </section>`;

  const initialEstimate = isEdit && pricing && pricing.mode === 'custom' && !!customExpr;

  mountFormModal({
    title: isEdit ? `编辑模型 · ${modelName}` : '新建模型',
    subtitle: isEdit ? '修改显示信息、计费方案与渠道绑定；模型标识不可修改' : '配置模型标识、计费方案与渠道绑定后即可调用',
    size: 'lg',
    body,
    submitText: isEdit ? '保存修改' : '创建模型',
    initialFocus: isEdit ? '#mod-display-name' : '#mod-model-name',
    onReady: ({ form }) => {
      const customBox = form.querySelector('#adm-custom-pricing');
      const exprInput = form.querySelector('#mod-price-expr');
      const estimateEl = form.querySelector('#mod-price-estimate');
      const estimateBtn = form.querySelector('[data-action="estimate-pricing"]');
      let exprOk = !!initialEstimate;
      let pricingTouched = isEdit;
      const autoHint = form.querySelector('#mod-price-auto-hint');
      const mismatchBoxes = [form.querySelector('#adm-pricing-mismatch'), form.querySelector('#adm-bind-mismatch')].filter(Boolean);
      const PRESET_FAMILY = (key) => {
        const k = String(key || '');
        if (k.indexOf('deepseek') === 0) return 'deepseek';
        if (k.indexOf('minimax') === 0) return 'minimax';
        return '';
      };
      const presetLabelOf = (value) => {
        const p = presets.find((x) => `preset:${x.key}` === value);
        return p ? (p.label || p.key) : value;
      };

      /* ---- 上游模型：从上游实时获取，不再使用写死的建议列表 ---- */
      const upstreamState = new Map(); // channelId -> {loading, done, items, names, error}
      const upstreamPickers = new Map(); // channelId -> createUpstreamPicker(...)
      const rowForChannel = (id) => form.querySelector(`.adm-channel-bind[data-channel-id="${id}"]`);
      const renderUpstreamState = (id) => {
        const row = rowForChannel(id);
        if (!row) return;
        const st = upstreamState.get(id) || {};
        const rowCb = row.querySelector('[data-channel-check]');
        const rowChecked = rowCb ? rowCb.checked : true;
        const btn = row.querySelector('[data-action="fetch-upstream"]');
        const status = row.querySelector('[data-upstream-status]');
        const picker = upstreamPickers.get(id);
        if (picker) {
          picker.setItems((st.items || []).map((value) => ({ value, hint: (st.names && st.names[value]) || '' })));
        }
        if (btn) {
          const lbl = btn.querySelector('span');
          btn.disabled = !!st.loading || !rowChecked;
          if (lbl) lbl.textContent = st.loading ? '获取中…' : (st.done ? '重新获取' : '获取上游模型');
        }
        if (status) {
          status.classList.remove('is-ok', 'is-error');
          status.removeAttribute('title');
          if (st.loading) {
            status.textContent = '正在从上游获取模型列表…';
          } else if (st.error) {
            status.classList.add('is-error');
            status.textContent = st.error;
            status.title = st.error;
          } else if (st.items && st.items.length) {
            status.classList.add('is-ok');
            status.textContent = `已从上游获取 ${st.items.length} 个模型，点击输入框右侧箭头选择，或直接输入`;
          } else if (st.done) {
            status.textContent = '上游返回 0 个模型，可直接手动输入上游模型名';
          } else {
            status.textContent = '';
          }
        }
      };
      const pickUpstreamDefault = (id) => {
        const st = upstreamState.get(id) || {};
        const items = st.items || [];
        if (!items.length) return '';
        if (modelName && items.includes(modelName)) return modelName;
        const ch = channels.find((c) => Number(c.id) === Number(id));
        const family = String((ch && ch.provider) || '');
        if (family === 'deepseek' || family === 'minimax') {
          const fam = items.filter((x) => x.toLowerCase().includes(family));
          // 同家族优先选 flash（更常用的默认档），否则取家族第一个
          if (fam.length) return fam.find((x) => x.toLowerCase().includes('flash')) || fam[0];
        }
        return items[0];
      };
      const fetchUpstream = async (id, { refresh = false } = {}) => {
        const st = upstreamState.get(id) || {};
        if (st.loading) return;
        const rowEl = rowForChannel(id);
        const rowCb = rowEl ? rowEl.querySelector('[data-channel-check]') : null;
        if (rowCb && !rowCb.checked) return;
        if (st.done && !refresh) { renderUpstreamState(id); return; }
        upstreamState.set(id, { ...st, loading: true, error: '' });
        renderUpstreamState(id);
        try {
          const resp = await api('/api/admin/channels/probe-models', {
            method: 'POST',
            body: refresh ? { channel_id: id, refresh: true } : { channel_id: id },
          });
          const rawItems = Array.isArray(resp && resp.items) ? resp.items : [];
          const items = [];
          const names = {};
          rawItems.forEach((x) => {
            const mid = x && x.id ? String(x.id) : '';
            if (!mid) return;
            items.push(mid);
            if (x.display_name && String(x.display_name) !== mid) names[mid] = String(x.display_name);
          });
          upstreamState.set(id, { loading: false, done: true, items, names, error: '' });
          renderUpstreamState(id);
          // 新建模型：输入框为空时用上游列表自动填入（优先与对外模型同名，否则取第一个）
          const row = rowForChannel(id);
          const input = row ? row.querySelector('[data-upstream-channel]') : null;
          if (!isEdit && input && !input.value.trim()) {
            const pick = pickUpstreamDefault(id);
            if (pick) {
              input.value = pick;
              input.classList.remove('is-invalid');
              form.querySelectorAll(`[data-error-for="upstream_${id}"]`).forEach((el) => { el.textContent = ''; });
            }
          }
        } catch (err) {
          upstreamState.set(id, {
            loading: false, done: true, items: [],
            error: (err && err.message) ? String(err.message) : '获取上游模型失败，可直接手动输入',
          });
          renderUpstreamState(id);
        }
      };

      const renderEstimate = () => {
        if (!estimateEl) return;
        if (exprOk) {
          estimateEl.innerHTML = `${icon('check-circle', 14)}<span>校验通过，表达式有效</span>`;
          estimateEl.classList.toggle('is-ok', true);
          estimateEl.classList.toggle('is-empty', false);
        } else {
          estimateEl.innerHTML = `<span>${exprInput && exprInput.value.trim() ? '表达式已修改，点击「校验表达式」重新校验' : '点击「校验表达式」检查语法；保存时也会再次校验'}</span>`;
          estimateEl.classList.remove('is-ok');
          estimateEl.classList.add('is-empty');
        }
      };
      const syncPricing = () => {
        const picked = form.querySelector('input[name="pricing_choice"]:checked');
        const val = picked ? picked.value : 'default';
        form.querySelectorAll('.adm-price-option').forEach((el) => {
          const input = el.querySelector('input[name="pricing_choice"]');
          el.classList.toggle('is-checked', !!(input && input.checked));
        });
        if (customBox) customBox.hidden = val !== 'custom';
        form.querySelectorAll('[data-error-for="pricing"], [data-error-for="pricing_expr"]').forEach((el) => { el.textContent = ''; });
        form.querySelectorAll('.adm-price-option').forEach((el) => el.classList.remove('is-invalid'));
        form.querySelectorAll('.is-invalid').forEach((el) => { if (el.id === 'mod-price-expr') el.classList.remove('is-invalid'); });
        if (val === 'custom') renderEstimate();
        renderMismatch();
      };
      function renderMismatch() {
        const clear = () => mismatchBoxes.forEach((box) => { box.innerHTML = ''; });
        const pickedRadio = form.querySelector('input[name="pricing_choice"]:checked');
        const pickedVal = pickedRadio ? pickedRadio.value : 'default';
        if (pickedVal.indexOf('preset:') !== 0) { clear(); return; }
        const pFam = PRESET_FAMILY(pickedVal.slice('preset:'.length));
        if (!pFam) { clear(); return; }
        const rows = Array.from(form.querySelectorAll('[data-channel-check]:checked'));
        if (!rows.length) { clear(); return; }
        const fams = new Set();
        let hasOther = false;
        rows.forEach((cb) => {
          const row = cb.closest('.adm-channel-bind');
          const prov = row ? String(row.getAttribute('data-provider') || '') : '';
          if (prov === 'deepseek' || prov === 'minimax') fams.add(prov);
          else hasOther = true;
        });
        if (hasOther || fams.size !== 1) { clear(); return; }
        const cFam = Array.from(fams)[0];
        if (cFam === pFam) { clear(); return; }
        const wantMinimax = cFam === 'minimax';
        let target = wantMinimax ? 'preset:minimax-m3.1-flash' : 'preset:deepseek-flash';
        if (!form.querySelector(`input[name="pricing_choice"][value="${CSS.escape(target)}"]`)) {
          const alt = presets.find((p) => PRESET_FAMILY(p.key) === cFam);
          target = alt ? `preset:${alt.key}` : '';
        }
        const text = wantMinimax
          ? '当前计费预设为 DeepSeek，绑定渠道仅含 MiniMax；建议改用 MiniMax 计费'
          : '当前计费预设为 MiniMax，绑定渠道仅含 DeepSeek；建议改用 DeepSeek 计费';
        const btnLabel = wantMinimax ? '改用 MiniMax M3.1 Flash 计费' : '改用 DeepSeek Flash 计费';
        const html = `<div class="adm-notice is-warning adm-pr-mismatch">${icon('alert', 15)}<div class="adm-pr-mismatch-main"><span>${esc(text)}</span>${target ? `<button type="button" class="btn btn-outline btn-sm adm-fix-pricing" data-action="fix-pricing-mismatch" data-target="${esc(target)}">${esc(btnLabel)}</button>` : ''}</div></div>`;
        mismatchBoxes.forEach((box) => { box.innerHTML = html; });
      }
      function autoRecommendPricing() {
        if (isEdit || pricingTouched) return;
        const rows = Array.from(form.querySelectorAll('[data-channel-check]:checked'));
        const providers = new Set();
        rows.forEach((cb) => {
          const row = cb.closest('.adm-channel-bind');
          const prov = row ? String(row.getAttribute('data-provider') || '') : '';
          if (prov) providers.add(prov);
        });
        const onlyMinimax = providers.size === 1 && providers.has('minimax');
        let target = onlyMinimax ? 'preset:minimax-m3.1-flash' : 'preset:deepseek-flash';
        if (!form.querySelector(`input[name="pricing_choice"][value="${CSS.escape(target)}"]`)) {
          const fam = onlyMinimax ? 'minimax' : 'deepseek';
          const alt = presets.find((p) => PRESET_FAMILY(p.key) === fam);
          if (!alt) return;
          target = `preset:${alt.key}`;
        }
        const radio = form.querySelector(`input[name="pricing_choice"][value="${CSS.escape(target)}"]`);
        if (!radio) return;
        const picked = form.querySelector('input[name="pricing_choice"]:checked');
        if (!picked || picked.value !== target) {
          radio.checked = true;
          syncPricing();
        }
        if (autoHint) {
          autoHint.hidden = false;
          autoHint.innerHTML = `${icon('info', 13)}<span>已根据所选渠道推荐计费方案：${esc(presetLabelOf(target))}</span>`;
        }
      }
      const runEstimate = async () => {
        if (!exprInput) return;
        const expr = exprInput.value.trim();
        const errEl = form.querySelector('[data-error-for="pricing_expr"]');
        if (errEl) errEl.textContent = '';
        exprInput.classList.remove('is-invalid');
        if (!expr) {
          if (errEl) errEl.textContent = '请输入自定义计费表达式';
          exprInput.classList.add('is-invalid');
          try { exprInput.focus(); } catch { /* noop */ }
          return;
        }
        if (estimateBtn) { estimateBtn.disabled = true; estimateBtn.classList.add('is-busy'); }
        const original = estimateBtn ? estimateBtn.innerHTML : '';
        if (estimateBtn) estimateBtn.innerHTML = `<span class="spinner sm"></span><span>正在校验…</span>`;
        try {
          const resp = await api('/api/admin/models/estimate', { method: 'POST', body: { expression: expr } });
          exprOk = !!(resp && resp.sample);
          renderEstimate();
        } catch (err) {
          exprOk = false;
          renderEstimate();
          if (errEl) errEl.textContent = humanizePricingMessage((err && err.message) || '表达式校验失败，请检查后重试');
          exprInput.classList.add('is-invalid');
        } finally {
          if (estimateBtn && estimateBtn.isConnected) { estimateBtn.disabled = false; estimateBtn.classList.remove('is-busy'); estimateBtn.innerHTML = original; }
        }
      };

      form.addEventListener('change', (event) => {
        const target = event.target;
        if (!(target instanceof Element)) return;
        if (target.name === 'pricing_choice') {
          pricingTouched = true;
          if (autoHint) autoHint.hidden = true;
          syncPricing();
          return;
        }
        if (target.matches('[data-channel-check]')) {
          const row = target.closest('.adm-channel-bind');
          if (!row) return;
          const input = row.querySelector('[data-upstream-channel]');
          const checked = !!target.checked;
          row.classList.toggle('is-checked', checked);
          if (input) {
            input.disabled = !checked;
          }
          const key = input ? input.getAttribute('data-field') : '';
          if (key) {
            form.querySelectorAll(`[data-error-for="${key}"]`).forEach((el) => { el.textContent = ''; });
            if (input) input.classList.remove('is-invalid');
          }
          form.querySelectorAll('[data-error-for="channels"]').forEach((el) => { el.textContent = ''; });
          autoRecommendPricing();
          renderMismatch();
          renderUpstreamState(Number(target.value));
          if (checked) fetchUpstream(Number(target.value));
        }
      });
      form.addEventListener('input', (event) => {
        const target = event.target;
        if (!(target instanceof Element)) return;
        if (target.id === 'mod-price-expr') {
          // 表达式变化后旧的校验结果不再可信
          if (exprOk) { exprOk = false; renderEstimate(); }
        }
        if (target.matches('[data-upstream-channel]')) {
          const key = target.getAttribute('data-field');
          if (key) form.querySelectorAll(`[data-error-for="${key}"]`).forEach((el) => { el.textContent = ''; });
          form.querySelectorAll('[data-error-for="channels"]').forEach((el) => { el.textContent = ''; });
        }
      });
      form.addEventListener('click', (event) => {
        const target = event.target instanceof Element ? event.target : null;
        if (!target) return;
        const fixBtn = target.closest('[data-action="fix-pricing-mismatch"]');
        if (fixBtn) {
          event.preventDefault();
          const targetVal = fixBtn.getAttribute('data-target') || '';
          const radio = form.querySelector(`input[name="pricing_choice"][value="${CSS.escape(targetVal)}"]`);
          if (radio) {
            pricingTouched = true;
            if (autoHint) autoHint.hidden = true;
            radio.checked = true;
            syncPricing();
          }
          return;
        }
        const estBtn = target.closest('[data-action="estimate-pricing"]');
        if (estBtn) { event.preventDefault(); runEstimate(); return; }
        const fetchBtn = target.closest('[data-action="fetch-upstream"]');
        if (fetchBtn) {
          event.preventDefault();
          const cid = Number(fetchBtn.getAttribute('data-channel'));
          const st = upstreamState.get(cid);
          fetchUpstream(cid, { refresh: !!(st && st.done) });
          return;
        }
        const allBtn = target.closest('[data-action="bind-all"]');
        if (allBtn) {
          event.preventDefault();
          form.querySelectorAll('[data-channel-check]').forEach((cb) => {
            if (cb.checked) return;
            cb.checked = true;
            cb.dispatchEvent(new Event('change', { bubbles: true }));
          });
          autoRecommendPricing();
          renderMismatch();
          return;
        }
        const noneBtn = target.closest('[data-action="bind-none"]');
        if (noneBtn) {
          event.preventDefault();
          form.querySelectorAll('[data-channel-check]').forEach((cb) => {
            if (!cb.checked) return;
            cb.checked = false;
            cb.dispatchEvent(new Event('change', { bubbles: true }));
          });
          autoRecommendPricing();
          renderMismatch();
          return;
        }
        const goCh = target.closest('[data-action="go-channels"]');
        if (goCh) {
          event.preventDefault();
          const handle = form.closest('.modal-card');
          closeAllModals();
          if (ctxRef && typeof ctxRef.navigate === 'function') ctxRef.navigate('#/channels');
          else { window.location.hash = '#/channels'; }
        }
      });
      form.querySelectorAll('.adm-upstream-combo').forEach((combo) => {
        const comboInput = combo.querySelector('[data-upstream-channel]');
        const cid = Number(comboInput ? comboInput.getAttribute('data-upstream-channel') : NaN);
        if (!Number.isFinite(cid)) return;
        upstreamPickers.set(cid, createUpstreamPicker({
          input: comboInput,
          toggle: combo.querySelector('[data-upstream-toggle]'),
          list: combo.querySelector('[data-upstream-list]'),
          onSelect: () => {
            form.querySelectorAll(`[data-error-for="upstream_${cid}"]`).forEach((el) => { el.textContent = ''; });
            form.querySelectorAll('[data-error-for="channels"]').forEach((el) => { el.textContent = ''; });
          },
        }));
      });
      form.querySelectorAll('.adm-channel-bind').forEach((row) => {
        const cb = row.querySelector('[data-channel-check]');
        if (cb) renderUpstreamState(Number(cb.value));
      });
      form.querySelectorAll('[data-channel-check]:checked').forEach((cb) => {
        fetchUpstream(Number(cb.value));
      });
      syncPricing();
    },
    onSubmit: async ({ form, handle }) => {
      const errors = {};
      const nameInput = form.querySelector('#mod-model-name');
      const modelNameVal = (nameInput ? nameInput.value : '').trim();
      const displayNameVal = readField(form, 'display_name').trim();
      const descVal = readField(form, 'description').trim();
      const enabledVal = !!readField(form, 'enabled');
      const visibleVal = !!readField(form, 'visible');
      const pickedEl = form.querySelector('input[name="pricing_choice"]:checked');
      const picked = pickedEl ? pickedEl.value : 'default';
      const exprInput = form.querySelector('#mod-price-expr');

      if (!isEdit) {
        if (!modelNameVal) errors.model_name = '请输入模型标识';
        else if (!/^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,63}$/.test(modelNameVal)) errors.model_name = '模型标识需为 1–64 位，以字母或数字开头，可包含字母、数字及 . _ : / @ + -';
      }
      if (displayNameVal.length > 80) errors.display_name = '显示名称不能超过 80 个字符';
      if (descVal.length > 500) errors.description = '描述不能超过 500 个字符';

      let pricingPayload = { mode: 'default' };
      if (picked.indexOf('preset:') === 0) {
        const key = picked.slice('preset:'.length);
        if (!presets.some((p) => String(p.key) === key)) errors.pricing = '所选计费预设已失效，请重新选择';
        else pricingPayload = { mode: 'preset', preset_key: key };
      } else if (picked === 'custom') {
        const expr = exprInput ? exprInput.value.trim() : '';
        if (!expr) {
          errors.pricing_expr = '请输入自定义计费表达式';
          errors.pricing = '请输入自定义计费表达式';
        } else {
          pricingPayload = { mode: 'custom', expression: expr };
        }
      }

      // 渠道显式绑定
      const selected = [];
      form.querySelectorAll('input[name="model_channel"]:checked').forEach((cb) => {
        const cid = Number(cb.value);
        const row = cb.closest('.adm-channel-bind');
        const input = row ? row.querySelector('[data-upstream-channel]') : null;
        const up = input ? input.value.trim() : '';
        selected.push({ channel_id: cid, upstream_model: up, row });
      });
      selected.forEach((sel) => {
        if (!sel.upstream_model) {
          errors[`upstream_${sel.channel_id}`] = '请填写上游模型（发往该渠道的模型名）';
        } else if (sel.upstream_model.length > 128) {
          errors[`upstream_${sel.channel_id}`] = '上游模型不能超过 128 个字符';
        }
      });
      if (enabledVal && selected.length === 0 && !enabledWildcard) {
        errors.channels = '启用中的模型至少需要绑定一个渠道';
      }
      if (Object.keys(errors).length) {
        const err = new Error('请检查表单中标红的字段');
        err.fieldErrors = errors;
        throw err;
      }

      const channelsPayload = selected.map((s) => ({ channel_id: s.channel_id, upstream_model: s.upstream_model }));
      let payload;
      if (isEdit) {
        payload = {
          display_name: displayNameVal || modelNameVal,
          description: descVal,
          enabled: enabledVal,
          visible: visibleVal,
          pricing: pricingPayload,
          channels: channelsPayload,
        };
      } else {
        payload = {
          model_name: modelNameVal,
          display_name: displayNameVal || modelNameVal,
          description: descVal,
          enabled: enabledVal,
          visible: visibleVal,
          pricing: pricingPayload,
          channels: channelsPayload,
        };
      }

      try {
        const resp = await api(isEdit ? `/api/admin/models/${Number(model.id)}` : '/api/admin/models', { method: isEdit ? 'PATCH' : 'POST', body: payload });
        const actionLabel = isEdit ? '模型已更新' : '模型已创建';
        let okMessage = actionLabel;
        if (isEdit || channelsPayload.length > 0 || enabledWildcard) okMessage += '，渠道映射已同步';
        handle.close();
        toast(okMessage, 'success');
        await load({ silent: true });
      } catch (err) {
        const code = err && err.code ? String(err.code) : '';
        const rawMessage = (err && err.message) || '';
        const friendly = humanizePricingMessage(rawMessage);
        const mapped = mapServerError(friendly, code);
        if (!isEdit && code === 'model_exists') mapped.model_name = friendly || '模型标识已存在';
        const keys = Object.keys(mapped);
        if (keys.length) {
          // 表达式错误需要切到自定义区块才能看到输入框
          if (mapped.pricing_expr && !form.querySelector('#adm-custom-pricing')?.hidden) {
            const ta = form.querySelector('#mod-price-expr');
            if (ta) ta.classList.add('is-invalid');
          }
          applyFieldErrors(form, mapped);
        }
        // 顶部错误条由 mountFormModal 读取 err.message，这里统一清洗内部字段路径后抛回
        if (err && friendly && friendly !== rawMessage) {
          try { err.message = friendly; } catch { /* noop */ }
        }
        throw err;
      }
    },
  });
}

/* --------------------------------------------------------------------------
 * Events & lifecycle
 * ------------------------------------------------------------------------ */
let ctxRef = null;

function onRootClick(event) {
  if (!alive || !root || !state) return;
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
  const actionEl = target.closest('[data-action]');
  if (!actionEl || !root.contains(actionEl)) return;
  const action = actionEl.dataset.action;
  if (action === 'add-model') { event.preventDefault(); openModelForm(null); return; }
  if (action === 'refresh') { event.preventDefault(); load(); return; }
  if (action === 'retry') { event.preventDefault(); load(); return; }
  if (action === 'reset-filters') { event.preventDefault(); resetFilters(); return; }
  if (action === 'clear-q') {
    event.preventDefault();
    const q = $('#adm-model-q');
    if (q) { q.value = ''; q.focus(); }
    state.filters.q = '';
    renderList();
    updateChrome();
    return;
  }
  if (action === 'edit' || action === 'toggle' || action === 'delete') {
    event.preventDefault();
    const model = state.items.find((m) => Number(m.id) === Number(actionEl.dataset.id));
    if (!model) return;
    if (action === 'edit') { openModelForm(model); return; }
    if (action === 'toggle') { toggleModel(model, actionEl); return; }
    if (action === 'delete') {
      if (model.can_delete !== true) { toast(String(model.delete_block_reason || '当前不可删除该模型，请改为停用'), 'warning'); return; }
      deleteModel(model);
    }
  }
}

function onRootInput(event) {
  if (!alive || !root || !state) return;
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (target.id === 'adm-model-q') {
    state.filters.q = target.value || '';
    renderList();
    updateChrome();
  }
}

function onRootChange(event) {
  if (!alive || !root || !state) return;
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (target.id === 'adm-model-status') {
    state.filters.status = target.value || 'all';
    renderList();
    updateChrome();
  }
}

export async function render(container, ctx) {
  destroy();
  alive = true;
  ctxRef = ctx || {};
  root = container;
  state = freshState();
  root.innerHTML = shellHtml();
  root.addEventListener('click', onRootClick);
  root.addEventListener('input', onRootInput);
  root.addEventListener('change', onRootChange);
  renderStats();
  renderList();
  updateChrome();
  await load();
}

export function destroy() {
  alive = false;
  loadSeq += 1;
  if (state) state.busy.clear();
  try { closeAllModals(); } catch { /* noop */ }
  if (root) {
    root.removeEventListener('click', onRootClick);
    root.removeEventListener('input', onRootInput);
    root.removeEventListener('change', onRootChange);
  }
  root = null;
  state = null;
  ctxRef = null;
}
