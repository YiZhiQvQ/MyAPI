/* ==========================================================================
 * MyAPI Admin · channels.js
 * 渠道：概览 / 渠道卡片 / 新建与编辑（provider 目录、JSON 校验）/ 启停 /
 * 解除熔断 / 删除
 * Pure ES module — imports shared runtime helpers from ./core.js.
 * ========================================================================== */

import {
  api,
  toast,
  confirmDialog,
  openModal,
  closeAllModals,
  icon,
  escapeHtml,
  formatMoney,
  formatNumber,
  formatDateTime,
  formatTime,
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
const QUOTA_TIMEOUT_MS = 8000;

const FALLBACK_PROVIDERS = [
  { key: 'deepseek', label: 'DeepSeek', description: 'DeepSeek 官方 API，支持 Anthropic 与 OpenAI 协议', default_base_url: 'https://api.deepseek.com', supports_anthropic: true, supports_openai: true },
  { key: 'minimax', label: 'MiniMax', description: 'MiniMax 开放平台，支持 OpenAI 兼容协议', default_base_url: 'https://api.minimaxi.com', supports_anthropic: false, supports_openai: true },
  { key: 'generic-openai', label: '通用 OpenAI 兼容', description: '任意 OpenAI Chat Completions 兼容服务，需填写 Base URL', default_base_url: '', supports_anthropic: false, supports_openai: true },
  { key: 'generic-anthropic', label: '通用 Anthropic 兼容', description: '任意 Anthropic Messages 兼容服务，需填写 Base URL', default_base_url: '', supports_anthropic: true, supports_openai: false },
];

function freshState() {
  return {
    items: [],
    providers: [],
    models: [],
    loaded: false,
    loading: true,
    error: '',
    quotas: new Map(),
    quotaLoading: true,
    quotaError: '',
    quotaUpdatedAt: 0,
    quotaGeneratedAt: 0,
    quotaSeq: 0,
    quotaAbort: null,
    busy: new Set(),
  };
}

function splitList(raw) {
  if (Array.isArray(raw)) return raw.map((x) => String(x).trim()).filter(Boolean);
  return String(raw === null || raw === undefined ? '' : raw).split(/[\n,]+/).map((x) => x.trim()).filter(Boolean);
}

function formatSpend(value) {
  const n = num(value);
  return n > 0 && n < 0.01 ? formatMoney(n, 4) : formatMoney(n, 2);
}

function truncate(text, max = 140) {
  const s = String(text === null || text === undefined ? '' : text);
  return s.length > max ? `${s.slice(0, max)}…` : s;
}

function providersOf() {
  return state && Array.isArray(state.providers) && state.providers.length ? state.providers : FALLBACK_PROVIDERS;
}

function providerMeta(key) {
  return providersOf().find((p) => String(p.key) === String(key)) || null;
}

function quotaUpdatedLabel(ts) {
  if (!ts) return '';
  const text = formatTime(ts);
  return text && text !== '—' ? `更新于 ${text}` : '';
}

function percentTextOf(quota) {
  const display = String((quota && quota.display) || '');
  const hit = display.match(/-?\d+(?:\.\d+)?\s*%/);
  if (hit) return hit[0].replace(/\s+/g, '');
  const value = Number(quota && quota.value);
  if (Number.isFinite(value)) return `${formatNumber(value, Number.isInteger(value) ? 0 : 1)}%`;
  return display.trim() || '暂无';
}

/** Third channel-card metric: quota text derived from /api/admin/channel-quotas. */
function quotaMetric(item) {
  if (!state || state.quotaLoading) {
    return { text: '…', title: '正在查询剩余额度…', muted: true };
  }
  const quota = state.quotas instanceof Map ? state.quotas.get(Number(item.id)) : null;
  if (!quota) {
    return {
      text: '暂无',
      title: state.quotaError ? `剩余额度查询失败：${state.quotaError}` : '暂无剩余额度数据',
      muted: true,
    };
  }
  const detail = String(quota.detail || '').trim();
  const updated = quotaUpdatedLabel(quota.fetched_at || state.quotaGeneratedAt || state.quotaUpdatedAt);
  const title = [detail, updated].filter(Boolean).join(' · ') || '暂无剩余额度数据';
  if (quota.available === false || !quota.kind || quota.kind === 'none') {
    return { text: '暂无', title, muted: true };
  }
  const display = String(quota.display || '').trim();
  if (quota.unit === 'percent' || String(quota.kind).includes('percent')) {
    return { text: percentTextOf(quota), title, muted: false };
  }
  if (quota.kind === 'balance') {
    const text = display || (quota.balance !== null && quota.balance !== undefined ? formatMoney(quota.balance, 2) : '暂无');
    return { text, title, muted: !display && (quota.balance === null || quota.balance === undefined) };
  }
  return { text: display || '暂无', title, muted: !display };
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

function cardsSkeleton(n = 4) {
  return `<div class="adm-grid-2 adm-skel-cards" aria-hidden="true">${Array.from({ length: n }, () => `
    <div class="adm-channel adm-channel-sk">
      <div class="adm-channel-top">
        <span class="skeleton skeleton-square" style="width:40px;height:40px;border-radius:13px"></span>
        <span class="adm-skel-lines" style="flex:1"><span class="skeleton skeleton-text" style="width:42%"></span><span class="skeleton skeleton-text" style="width:64%;margin-top:8px"></span></span>
      </div>
      <span class="skeleton" style="height:64px;border-radius:13px"></span>
      <span class="skeleton" style="height:20px;width:74%"></span>
      <span class="skeleton" style="height:32px;width:56%;border-radius:999px"></span>
    </div>`).join('')}</div>`;
}

function errorStateHtml(message) {
  return `<div class="adm-card"><div class="state is-error adm-empty" role="alert">
    <span class="state-icon">${icon('alert', 22)}</span>
    <div class="state-title">渠道列表加载失败</div>
    <p class="state-desc">${esc(message || '请检查网络连接后重试')}</p>
    <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="retry">${icon('refresh', 15)}重新加载</button></div>
  </div></div>`;
}

function clearFieldErrors(form) {
  form.querySelectorAll('.field-error').forEach((el) => { el.textContent = ''; });
  form.querySelectorAll('.is-invalid').forEach((el) => el.classList.remove('is-invalid'));
}

function applyFieldErrors(form, errors) {
  let first = null;
  Object.keys(errors || {}).forEach((key) => {
    const message = String(errors[key] || '');
    const errEl = form.querySelector(`[data-error-for="${key}"]`);
    if (errEl) errEl.textContent = message;
    Array.from(form.querySelectorAll(`[data-field="${key}"]`)).forEach((input) => {
      input.classList.add('is-invalid');
      if (!first) first = input;
    });
  });
  if (first) {
    try { first.focus({ preventScroll: false }); } catch { /* noop */ }
    try { first.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch { /* noop */ }
  }
}

function readField(form, name) {
  const el = form.querySelector(`[name="${name}"]`);
  if (!el) return '';
  if (el.type === 'checkbox') return el.checked;
  return el.value === null || el.value === undefined ? '' : String(el.value);
}

function mountFormModal({ title, subtitle = '', size = 'md', body, submitText = '保存', cancelText = '取消', onSubmit, onReady, initialFocus = null }) {
  const formId = `adm-ch-form-${++formSeq}`;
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
    if (!key) return;
    form.querySelectorAll(`[data-error-for="${key}"]`).forEach((el) => { el.textContent = ''; });
    form.querySelectorAll(`[data-field="${key}"]`).forEach((el) => el.classList.remove('is-invalid'));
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
 * Page shell
 * ------------------------------------------------------------------------ */
function shellHtml() {
  return `<div class="adm-page adm-channels">
    <header class="adm-head">
      <div class="adm-head-main">
        <h1 class="adm-title">渠道管理</h1>
        <p class="adm-sub">配置上游渠道、模型映射与路由规则</p>
      </div>
      <div class="adm-actions">
        <button type="button" class="icon-btn bare adm-refresh" data-action="refresh" aria-label="刷新渠道列表" title="刷新列表">${icon('refresh', 18)}</button>
        <button type="button" class="btn btn-primary" data-action="add-channel">${icon('plus', 16)}<span>新增渠道</span></button>
      </div>
    </header>
      <div class="adm-banner" role="note">${icon('route', 16)}<div>优先级数值越大越优先，同优先级按权重分配；模型映射将对外模型名映射为上游模型名；MiniMax 周额度降级由规则中心管理；<a class="btn-link" href="#/mods">前往规则中心 <span aria-hidden="true">→</span></a></div></div>
    <section class="adm-stats" id="adm-ch-stats" aria-label="渠道概览"></section>
    <div id="adm-ch-list" aria-live="polite"></div>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Renderers
 * ------------------------------------------------------------------------ */
function renderStats() {
  const box = $('#adm-ch-stats');
  if (!box) return;
  if (!state.loaded) {
    if (state.loading) { box.hidden = false; box.innerHTML = statsSkeleton(); }
    else { box.hidden = true; box.innerHTML = ''; }
    return;
  }
  box.hidden = false;
  const items = state.items;
  const enabled = items.filter((it) => Number(it.status) === 1).length;
  const banned = items.filter((it) => !!it.is_auto_banned).length;
  const failures = items.filter((it) => num(it.failure_count) > 0).length;
  const spend = items.reduce((sum, it) => sum + num(it.today_spend), 0);
  const calls = items.reduce((sum, it) => sum + num(it.today_calls), 0);
  box.innerHTML = `
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">渠道总数</span><span class="adm-stat-ico is-blue">${icon('route', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatNumber(items.length))}<span class="adm-stat-unit">条</span></div>
      <div class="adm-stat-sub">启用 ${enabled} 条 · 停用 ${Math.max(0, items.length - enabled)} 条</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">启用中</span><span class="adm-stat-ico is-mint">${icon('activity', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatNumber(enabled))}<span class="adm-stat-unit">条</span></div>
      <div class="adm-stat-sub">${items.length ? `占全部渠道的 ${formatNumber(enabled / items.length * 100, 0)}%` : '尚未配置渠道'}</div>
    </div>
    <div class="adm-stat${banned > 0 ? ' is-warn' : ''}">
      <div class="adm-stat-head"><span class="adm-stat-label">自动熔断中</span><span class="adm-stat-ico ${banned > 0 ? 'is-amber' : 'is-muted'}">${icon('alert', 16)}</span></div>
      <div class="adm-stat-val${banned > 0 ? ' is-warning-text' : ''}">${esc(formatNumber(banned))}<span class="adm-stat-unit">条</span></div>
      <div class="adm-stat-sub">${banned > 0 ? '可点击卡片上的「解除熔断」立即恢复' : '暂无渠道处于熔断状态'}${failures > 0 ? ` · ${failures} 条有失败记录` : ''}</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">今日消费</span><span class="adm-stat-ico is-violet">${icon('coins', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatSpend(spend))}</div>
      <div class="adm-stat-sub">今日调用 ${esc(formatNumber(calls))} 次 · 全部渠道汇总</div>
    </div>`;
}

function channelCard(item) {
  const id = Number(item.id);
  const provider = String(item.provider || '');
  const label = item.provider_label || (providerMeta(provider) && providerMeta(provider).label) || provider || '未知类型';
  const enabled = Number(item.status) === 1;
  const banned = !!item.is_auto_banned;
  const failures = num(item.failure_count);
  const quota = quotaMetric(item);
  const autoBan = Number(item.auto_ban) === 1;
  const models = Array.isArray(item.models) ? item.models : splitList(item.models);
  const mapping = item.model_mapping && typeof item.model_mapping === 'object' && !Array.isArray(item.model_mapping) ? item.model_mapping : {};
  // 只展示有效映射：值为非空字符串，且公开模型在渠道的模型列表中（通配渠道 * 视为全部命中）
  const mapEntries = Object.entries(mapping).filter(([from, to]) => typeof to === 'string' && to.trim() && (models.includes(from) || models.includes('*')));
  const until = num(item.auto_banned_until);
  const lastErr = item.last_error ? String(item.last_error) : '';
  const lastUsed = Number(item.last_used_at) || 0;
  const statusBadge = banned
    ? '<span class="badge badge-danger"><span class="dot"></span>自动熔断中</span>'
    : !enabled
      ? '<span class="badge badge-neutral"><span class="dot"></span>已停用</span>'
      : '<span class="badge badge-success"><span class="dot"></span>正常</span>';
  const modelTags = models.length
    ? models.map((m) => `<span class="adm-model-tag mono"${m === '*' ? ' title="通配全部模型"' : ''}>${m === '*' ? '通配全部模型（*）' : esc(m)}</span>`).join('')
    : '<span class="muted-2">未配置模型</span>';
  const mapTags = mapEntries.length
    ? mapEntries.map(([from, to]) => `<span class="adm-map-tag"><span class="mono">${esc(from)}</span>${icon('arrow-right', 11)}<span class="mono">${esc(to.trim())}</span></span>`).join('')
    : '<span class="muted-2">未设置映射（原样透传）</span>';
  const baseUrl = item.base_url || (providerMeta(provider) && providerMeta(provider).default_base_url) || '未配置';
  const cooldownHint = banned && until > 0 ? `；冷却至 ${formatDateTime(until)} 后自动探测恢复` : '';
  // 已有用量记录也可以删除；历史记录会保留并显示为「渠道名（已删除）」。
  const deleteHint = item.has_usage === true ? '删除渠道（已有用量记录会保留并标记为已删除）' : '删除渠道';
  const deleteBtn = `<button type="button" class="icon-btn sm bare adm-act is-danger" data-action="delete" data-id="${id}" aria-label="删除渠道 ${esc(item.name || '')}" title="${esc(deleteHint)}">${icon('trash', 16)}</button>`;
  return `<article class="adm-channel${enabled ? '' : ' is-off'}${banned ? ' is-banned' : ''}" data-id="${id}" aria-label="渠道 ${esc(item.name || '')}">
    <div class="adm-channel-top">
      <div class="adm-channel-id">
        <span class="adm-channel-ico" aria-hidden="true">${icon('route', 19)}</span>
        <div class="adm-channel-info">
          <div class="adm-channel-name-row">
            <h2 class="adm-channel-name">${esc(item.name || '未命名渠道')}</h2>
            <span class="badge badge-blue">${esc(label)}</span>
            ${statusBadge}
          </div>
          <div class="adm-channel-meta">
            <span class="mono adm-channel-provider">${esc(provider || 'unknown')}</span>
            <span class="adm-dot-sep" aria-hidden="true"></span>
            <span>优先级 <b class="tabular">${esc(formatNumber(item.priority))}</b></span>
            <span class="adm-dot-sep" aria-hidden="true"></span>
            <span>权重 <b class="tabular">${esc(formatNumber(item.weight))}</b></span>
            <span class="adm-dot-sep" aria-hidden="true"></span>
            <span>自动熔断 <b>${autoBan ? '开启' : '关闭'}</b></span>
          </div>
        </div>
      </div>
    </div>
    <div class="adm-channel-facts">
      <div class="adm-kv-row">
        <span class="adm-kv-k">Base URL</span>
        <span class="adm-kv-v mono adm-url" title="${esc(baseUrl)}">${esc(baseUrl)}</span>
      </div>
      <div class="adm-kv-row">
        <span class="adm-kv-k">模型</span>
        <span class="adm-kv-v"><span class="adm-tags">${modelTags}</span></span>
      </div>
      <div class="adm-kv-row">
        <span class="adm-kv-k">映射</span>
        <span class="adm-kv-v"><span class="adm-tags">${mapTags}</span></span>
      </div>
    </div>
    <div class="adm-channel-metrics">
      <div class="adm-metric">
        <span class="adm-metric-label">今日消费</span>
        <span class="adm-metric-val">${esc(formatSpend(item.today_spend))}</span>
      </div>
      <div class="adm-metric">
        <span class="adm-metric-label">今日调用</span>
        <span class="adm-metric-val">${esc(formatNumber(item.today_calls))}<small> 次</small></span>
      </div>
      <div class="adm-metric">
        <span class="adm-metric-label">剩余额度</span>
        <span class="adm-metric-val${quota.muted ? ' is-muted' : ''}" title="${esc(quota.title)}">${esc(quota.text)}</span>
      </div>
    </div>
    ${banned ? `<div class="adm-notice is-danger">${icon('alert', 15)}<div><b>自动熔断中</b>${esc(cooldownHint)}；可点击「解除熔断」立即清除失败计数并恢复调度，或等待冷却结束后自动探测</div></div>` : ''}
    ${lastErr ? `<div class="adm-channel-error" title="${esc(lastErr)}">${icon('alert-circle', 14)}<span><b>最近错误：</b>${esc(truncate(lastErr, 150))}</span></div>` : ''}
    <div class="adm-channel-foot">
      <button type="button" class="btn btn-outline btn-sm" data-action="edit" data-id="${id}">${icon('edit', 14)}<span>编辑</span></button>
      <button type="button" class="btn btn-ghost btn-sm" data-action="toggle" data-id="${id}">${icon('power', 14)}<span>${enabled ? '停用' : '启用'}</span></button>
      ${banned || failures > 0 ? `<button type="button" class="btn btn-soft btn-sm" data-action="reset-ban" data-id="${id}">${icon('rotate', 14)}<span>解除熔断</span></button>` : ''}
      <span class="adm-foot-spacer"></span>
      <span class="adm-foot-meta" title="${esc(formatDateTime(lastUsed))}">${lastUsed ? `最近使用 ${esc(relativeTime(lastUsed, '—'))}` : '尚未使用'}</span>
      ${deleteBtn}
    </div>
  </article>`;
}

function renderList() {
  const box = $('#adm-ch-list');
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
      <span class="state-icon">${icon('route', 22)}</span>
      <div class="state-title">还没有配置渠道</div>
      <p class="state-desc">新增第一个上游渠道并选择服务模型，请求会按优先级与权重路由到它</p>
      <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="add-channel">${icon('plus', 15)}新增渠道</button></div>
    </div></div>`;
    return;
  }
  box.innerHTML = `${strip}<div class="adm-grid-2">${state.items.map(channelCard).join('')}</div>`;
}

function updateChrome() {
  const refreshBtn = root ? root.querySelector('.adm-refresh') : null;
  if (refreshBtn) refreshBtn.classList.toggle('is-spinning', !!state.loading);
  const list = $('#adm-ch-list');
  if (list) list.classList.toggle('is-loading', !!(state.loading && state.loaded));
  const page = root ? root.querySelector('.adm-page') : null;
  if (page) page.setAttribute('aria-busy', state.loading ? 'true' : 'false');
}

/* --------------------------------------------------------------------------
 * Loading
 * ------------------------------------------------------------------------ */
async function load({ silent = false, refreshQuota = false } = {}) {
  if (!alive || !state) return;
  const seq = ++loadSeq;
  state.loading = true;
  state.error = '';
  updateChrome();
  if (!state.loaded) renderList();
  try {
    const data = await api('/api/admin/channels');
    if (!alive || seq !== loadSeq) return;
    state.items = Array.isArray(data && data.items) ? data.items : [];
    state.providers = Array.isArray(data && data.providers) ? data.providers.filter((p) => p && p.key) : [];
    state.models = Array.isArray(data && data.models) ? data.models.filter((m) => typeof m === 'string') : [];
    state.loaded = true;
    state.loading = false;
    state.error = '';
    renderStats();
    renderList();
    updateChrome();
    loadQuotas({ force: refreshQuota });
  } catch (err) {
    if (!alive || seq !== loadSeq) return;
    state.loading = false;
    state.error = (err && err.message) || '加载渠道列表失败，请稍后重试';
    if (!state.loaded) { renderStats(); renderList(); }
    else if (!silent) toast(state.error, 'error');
    updateChrome();
  }
}

async function loadQuotas({ force = false } = {}) {
  if (!alive || !state) return;
  const seq = ++state.quotaSeq;
  if (state.quotaAbort) { try { state.quotaAbort.abort(); } catch { /* noop */ } }
  const ctrl = new AbortController();
  state.quotaAbort = ctrl;
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    try { ctrl.abort(); } catch { /* noop */ }
  }, QUOTA_TIMEOUT_MS);
  const wasLoading = state.quotaLoading;
  state.quotaLoading = true;
  state.quotaError = '';
  if (state.loaded && !wasLoading) renderList();
  try {
    const data = await api('/api/admin/channel-quotas', {
      query: force ? { refresh: 1 } : undefined,
      signal: ctrl.signal,
    });
    if (!alive || seq !== state.quotaSeq) return;
    const map = new Map();
    const items = data && Array.isArray(data.items) ? data.items : [];
    for (const quota of items) {
      if (quota && quota.channel_id !== undefined && quota.channel_id !== null) {
        map.set(Number(quota.channel_id), quota);
      }
    }
    state.quotas = map;
    state.quotaLoading = false;
    state.quotaError = '';
    state.quotaUpdatedAt = Date.now();
    const generated = Number(data && data.generated_at);
    state.quotaGeneratedAt = Number.isFinite(generated) && generated > 0
      ? (generated > 1e12 ? generated : generated * 1000)
      : 0;
    if (state.loaded) renderList();
  } catch (error) {
    if (!alive || seq !== state.quotaSeq) return;
    if (error && error.name === 'AbortError' && !timedOut) return;
    state.quotas = new Map();
    state.quotaLoading = false;
    state.quotaError = timedOut ? '剩余额度查询超时' : ((error && error.message) || '剩余额度查询失败');
    state.quotaUpdatedAt = 0;
    state.quotaGeneratedAt = 0;
    if (state.loaded) renderList();
  } finally {
    clearTimeout(timer);
    if (state && seq === state.quotaSeq) state.quotaAbort = null;
  }
}

/* --------------------------------------------------------------------------
 * Channel actions
 * ------------------------------------------------------------------------ */
async function toggleChannel(item) {
  const id = Number(item.id);
  const name = item.name || '该渠道';
  const enabled = Number(item.status) === 1;
  if (enabled) {
    const ok = await confirmDialog({
      title: '停用渠道？',
      message: `停用「${name}」后，新请求不会再被路由到该渠道；进行中的请求不受影响；已产生的用量与账单会保留，可随时重新启用；\n\n如果这是唯一可用渠道，模型调用可能会失败`,
      confirmText: '停用渠道',
      danger: true,
      icon: 'power',
    });
    if (!ok || !alive) return;
    const resp = await api(`/api/admin/channels/${id}`, { method: 'PATCH', body: { status: 2 } });
    toast((resp && resp.message) || `已停用渠道「${name}」`, 'success');
  } else {
    const resp = await api(`/api/admin/channels/${id}`, { method: 'PATCH', body: { status: 1 } });
    toast((resp && resp.message) || `已启用渠道「${name}」`, 'success');
  }
  await load({ silent: true, refreshQuota: true });
}

async function resetBan(item) {
  const id = Number(item.id);
  const name = item.name || '该渠道';
  const resp = await api(`/api/admin/channels/${id}/reset-ban`, { method: 'POST', body: {} });
  toast((resp && resp.message) || '熔断状态已清除', 'success');
  await load({ silent: true, refreshQuota: true });
}

async function deleteChannel(item) {
  const id = Number(item.id);
  const name = item.name || '该渠道';
  const ok = await confirmDialog({
    title: '删除渠道？',
    message: `将永久删除渠道「${name}」；历史用量记录仍会保留，并显示为「${name}（已删除）」；删除后可用同一名称重新创建渠道；\n\n此操作无法撤销；仅由此渠道提供且已启用的模型会自动停用，可在模型管理中重新绑定并启用`,
    confirmText: '删除渠道',
    danger: true,
    icon: 'trash',
  });
  if (!ok || !alive) return;
  const resp = await api(`/api/admin/channels/${id}`, { method: 'DELETE' });
  toast((resp && resp.message) || '渠道已删除', 'success');
  await load({ silent: true, refreshQuota: true });
}

async function runAction(action, item) {
  if (!alive || !item || !state) return;
  if (action === 'edit') { openChannelForm(item); return; }
  const key = `${action}:${item.id}`;
  if (state.busy.has(key)) return;
  state.busy.add(key);
  try {
    if (action === 'toggle') await toggleChannel(item);
    else if (action === 'reset-ban') await resetBan(item);
    else if (action === 'delete') await deleteChannel(item);
  } catch (err) {
    if (alive) toast((err && err.message) || '操作失败，请稍后重试', 'error');
  } finally {
    if (state) state.busy.delete(key);
  }
}

/* --------------------------------------------------------------------------
 * Create / edit modal
 * ------------------------------------------------------------------------ */
/* 上游模型列表改为运行时从上游获取（POST /api/admin/channels/probe-models），
   不再维护写死的 provider → 模型名建议表；获取结果仅在本次弹窗会话内使用 */

async function openChannelForm(item = null) {
  if (!alive || !state) return;
  const isEdit = !!item;
  // 每次打开弹窗拉取最新模型目录；失败时仍可打开（可用通配全部模型）
  let catalog = [];
  let catalogError = '';
  try {
    const data = await api('/api/admin/models');
    if (!alive) return;
    catalog = Array.isArray(data && data.items)
      ? data.items.filter((m) => m && typeof m.model_name === 'string' && m.model_name)
      : [];
  } catch (err) {
    catalogError = (err && err.message) || '模型目录加载失败';
  }
  if (!alive || !state) return;

  const providers = providersOf();
  const providerKeys = providers.map((p) => String(p.key));
  const currentProvider = isEdit && item.provider ? String(item.provider) : (providerKeys.includes('deepseek') ? 'deepseek' : (providerKeys[0] || 'deepseek'));
  const providerOptions = providers.map((p) => {
    const label = String(p.label || p.key);
    const key = String(p.key);
    return `<option value="${esc(key)}"${key === currentProvider ? ' selected' : ''}>${esc(label)}（${esc(key)}）</option>`;
  }).join('');
  const itemModels = isEdit ? splitList(item.models) : [];
  const originalMapping = isEdit && item.model_mapping && typeof item.model_mapping === 'object' && !Array.isArray(item.model_mapping) ? { ...item.model_mapping } : {};
  const originalModelsSet = new Set(itemModels.filter((m) => m && m !== '*'));
  const originalWildcard = itemModels.includes('*');
  const catalogNames = new Set(catalog.map((m) => m.model_name));
  const legacyModels = isEdit ? itemModels.filter((m) => m && m !== '*' && !catalogNames.has(m)) : [];
  const showWildcard = originalWildcard || catalog.length === 0;
  let wildcardChecked = originalWildcard || (!isEdit && catalog.length === 0);
  // 初始勾选：通配开启时忽略具体模型；编辑保留原有显式模型；新建默认勾选全部启用模型
  const selected = new Set();
  if (!wildcardChecked) {
    if (isEdit) {
      [...catalog.map((m) => m.model_name), ...legacyModels].forEach((m) => { if (originalModelsSet.has(m)) selected.add(m); });
    } else {
      catalog.filter((m) => m.enabled === true || Number(m.enabled) === 1).forEach((m) => selected.add(m.model_name));
    }
  }
  // 上游映射临时状态（按公开模型 key 保存，切换勾选/Provider 不丢已填值）
  const mapState = { ...originalMapping };
  const configObj = item && item.config && typeof item.config === 'object' ? item.config : {};
  const configValue = JSON.stringify(configObj, null, 2);
  const configHasData = Object.keys(configObj).length > 0;
  const priorityValue = isEdit ? String(num(item.priority)) : '1';
  const weightValue = isEdit ? String(num(item.weight)) : '0';
  const autoBan = isEdit ? Number(item.auto_ban) === 1 : true;
  const statusValue = isEdit && Number(item.status) === 2 ? '2' : '1';
  const baseValue = isEdit ? (item.base_url || '') : '';
  const keyHint = isEdit
    ? `当前密钥：<span class="mono">${esc(item.masked_key || '已配置')}</span>；留空保持原值不变；如需更换请填写新密钥`
    : '必填；保存后只展示掩码，不再回显完整密钥';

  const allCatalog = catalog.map((m) => ({ name: m.model_name, enabled: m.enabled === true || Number(m.enabled) === 1, legacy: false }));
  const allModels = [...allCatalog, ...legacyModels.map((m) => ({ name: m, enabled: true, legacy: true }))];
  const orderedSelected = () => allModels.map((m) => m.name).filter((m) => selected.has(m));
  const chipHtml = (m) => {
    const checked = !wildcardChecked && selected.has(m.name);
    const flags = [];
    if (m.legacy) flags.push('<span class="adm-chip-flag">未登记</span>');
    else if (!m.enabled) flags.push('<span class="adm-chip-flag is-off">停用</span>');
    return `<label class="adm-model-chip adm-pick-chip${!m.enabled && !m.legacy ? ' is-off' : ''}${m.legacy ? ' is-legacy' : ''}"><input type="checkbox" name="channel_model" value="${esc(m.name)}"${checked ? ' checked' : ''}><span class="mono">${esc(m.name)}</span>${flags.join('')}${icon('check', 12)}</label>`;
  };
  const pickerChips = allModels.map(chipHtml).join('');
  const wildcardChip = `<label class="adm-model-chip adm-pick-chip adm-pick-wild"><input type="checkbox" id="ch-wildcard"${wildcardChecked ? ' checked' : ''}><span>${icon('layers', 12)}通配全部模型（*）</span>${icon('check', 12)}</label>`;
  const catalogNote = catalogError
    ? `<div class="adm-notice is-warning">${icon('alert', 15)}<div>模型目录加载失败（${esc(truncate(catalogError, 80))}），可勾选「通配全部模型（*）」或<a class="btn-link adm-inline-link" href="#/models">前往模型管理</a>查看</div></div>`
    : (catalog.length === 0
      ? `<div class="adm-notice is-info">${icon('info', 15)}<div>模型目录为空，可勾选「通配全部模型（*）」，或<a class="btn-link adm-inline-link" href="#/models">前往模型管理</a>创建模型</div></div>`
      : '');

  const body = `
    <div class="adm-form-error" role="alert" hidden></div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">基础信息</div>
      <div class="adm-form-grid">
        <div class="field">
          <label class="field-label" for="ch-name">渠道名称 <span class="req">*</span></label>
          <input id="ch-name" name="name" data-field="name" class="input" type="text" value="${esc(isEdit ? (item.name || '') : '')}" placeholder="例如 DeepSeek 主渠道" maxlength="64" autocomplete="off">
          <p class="field-hint">名称需唯一，便于在规则与日志中识别</p>
          <p class="field-error" data-error-for="name" role="alert"></p>
        </div>
        <div class="field">
          <label class="field-label" for="ch-provider">上游类型 <span class="req">*</span></label>
          <select id="ch-provider" name="provider" data-field="provider" class="select">${providerOptions}</select>
          <p class="field-hint">决定请求协议与鉴权方式；切换后 Base URL 占位会同步更新，需重新获取上游模型</p>
          <p class="field-error" data-error-for="provider" role="alert"></p>
        </div>
        <div class="field span-2">
          <div class="adm-provider-desc" id="ch-provider-desc"></div>
          <label class="field-label" for="ch-base-url">Base URL <span class="req" id="ch-base-req" hidden>*</span></label>
          <input id="ch-base-url" name="base_url" data-field="base_url" class="input mono" type="url" value="${esc(baseValue)}" placeholder="" autocomplete="off" spellcheck="false" maxlength="300">
          <p class="field-hint" id="ch-base-hint"></p>
          <p class="field-error" data-error-for="base_url" role="alert"></p>
        </div>
        <div class="field span-2">
          <label class="field-label" for="ch-key">API Key ${isEdit ? '' : '<span class="req">*</span>'}</label>
          <div class="adm-password-wrap">
            <input id="ch-key" name="key" data-field="key" class="input mono" type="password" value="" placeholder="${isEdit ? '留空保持当前密钥不变' : 'sk-...'}" autocomplete="new-password" maxlength="512" spellcheck="false" aria-describedby="ch-key-hint">
            <button type="button" class="adm-eye-btn" data-toggle-secret="ch-key" aria-label="显示或隐藏 API Key" title="显示 / 隐藏" aria-pressed="false">${icon('eye', 15)}</button>
          </div>
          <p class="field-hint" id="ch-key-hint">${keyHint}</p>
          <p class="field-error" data-error-for="key" role="alert"></p>
        </div>
      </div>
    </div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">模型与路由</div>
      <div class="field">
        <div class="adm-label-row">
          <span class="field-label" id="ch-models-label">服务模型 <span class="req">*</span></span>
          <span class="adm-model-actions">
            <button type="button" class="btn-link" data-action="ch-models-all">全选</button><span class="adm-bind-dot">·</span><button type="button" class="btn-link" data-action="ch-models-none">清空</button>
          </span>
        </div>
        ${catalogNote}
        <div class="adm-model-picker" id="ch-model-picker" data-field="models" role="group" aria-labelledby="ch-models-label">
          ${pickerChips}${showWildcard ? wildcardChip : ''}
        </div>
        <p class="field-hint" id="ch-models-hint"></p>
        <p class="field-error" data-error-for="models" role="alert"></p>
      </div>
      <div class="field" id="ch-mapping-field">
        <div class="adm-label-row adm-map-head">
          <span class="field-label">上游模型映射 <span class="adm-optional">可选</span></span>
          <span class="adm-map-head-actions">
            <span class="adm-label-note">留空表示原样透传</span>
            <button type="button" class="btn btn-outline btn-sm adm-map-fetch" id="ch-fetch-upstream">${icon('refresh', 13)}<span>获取上游模型</span></button>
          </span>
        </div>
        <p class="adm-upstream-status" id="ch-map-status" aria-live="polite"></p>
        <div class="adm-map-rows" id="ch-map-rows" data-field="model_mapping"></div>
        <p class="field-hint" id="ch-map-hint">左侧为公开模型名，右侧为发往渠道的真实模型名；可点击「获取上游模型」实时拉取后下拉选择，留空则原样透传</p>
        <p class="field-error" data-error-for="model_mapping" role="alert"></p>
      </div>
      <div class="adm-form-grid">
        <div class="field">
          <label class="field-label" for="ch-priority">优先级</label>
          <input id="ch-priority" name="priority" data-field="priority" class="input" type="number" inputmode="numeric" min="-1000" max="1000" step="1" value="${esc(priorityValue)}">
          <p class="field-hint">数值越大越优先（范围 -1000–1000）；MiniMax 周额度降级规则会把优先级调整为 -1</p>
          <p class="field-error" data-error-for="priority" role="alert"></p>
        </div>
        <div class="field">
          <label class="field-label" for="ch-weight">权重</label>
          <input id="ch-weight" name="weight" data-field="weight" class="input" type="number" inputmode="numeric" min="0" max="1000" step="1" value="${esc(weightValue)}">
          <p class="field-hint">同优先级渠道之间按权重分流（0–1000）；0 表示不参与加权分流</p>
          <p class="field-error" data-error-for="weight" role="alert"></p>
        </div>
      </div>
    </div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">可用性与熔断</div>
      <div class="adm-form-grid">
        <div class="field">
          <div class="adm-switch-row">
            <div>
              <div class="field-label" id="ch-auto-ban-label">自动熔断</div>
              <p class="field-hint">连续失败达到阈值（系统设置中配置）后自动熔断，冷却结束后探测恢复</p>
            </div>
            <label class="switch" title="自动熔断">
              <input type="checkbox" id="ch-auto-ban" name="auto_ban"${autoBan ? ' checked' : ''} aria-labelledby="ch-auto-ban-label">
              <span class="sr-only">自动熔断</span>
            </label>
          </div>
        </div>
        <div class="field">
          <label class="field-label" for="ch-status">渠道状态</label>
          <select id="ch-status" name="status" class="select">
            <option value="1"${statusValue === '1' ? ' selected' : ''}>启用</option>
            <option value="2"${statusValue === '2' ? ' selected' : ''}>停用</option>
          </select>
          <p class="field-hint">停用后请求不会路由到该渠道；重新启用会同时清除熔断状态与失败计数</p>
        </div>
      </div>
    </div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">高级配置</div>
      <details class="adm-help adm-adv"${configHasData ? ' open' : ''}>
        <summary>${icon('code', 15)}<span>高级配置 <span class="adm-optional">config JSON</span></span><span class="adm-adv-hint">通常留空即可</span>${icon('chevron-down', 15)}</summary>
        <div class="adm-help-body">
          <p class="field-hint">传递给上游的附加配置（JSON 对象），例如超时、额外的请求头等；不确定时保留 <span class="mono">{}</span>；最多 20KB</p>
          <textarea id="ch-config" name="config" data-field="config" class="textarea adm-textarea-code" rows="4" spellcheck="false" autocapitalize="off" autocomplete="off" placeholder="{ }" aria-label="高级配置 JSON">${esc(configValue)}</textarea>
          <p class="field-error" data-error-for="config" role="alert"></p>
        </div>
      </details>
    </div>`;

  mountFormModal({
    title: isEdit ? `编辑渠道 · ${item.name || ''}` : '新增渠道',
    subtitle: isEdit ? '修改上游类型、密钥、服务模型与路由参数；留空 API Key 会保留原有密钥' : '配置上游类型、凭证与模型路由；保存后即可参与路由',
    size: 'lg',
    body,
    submitText: isEdit ? '保存修改' : '创建渠道',
    initialFocus: '#ch-name',
    onReady: ({ form }) => {
      const providerSel = form.querySelector('#ch-provider');
      const baseInput = form.querySelector('#ch-base-url');
      const baseReq = form.querySelector('#ch-base-req');
      const baseHint = form.querySelector('#ch-base-hint');
      const desc = form.querySelector('#ch-provider-desc');
      const picker = form.querySelector('#ch-model-picker');
      const wildcardCb = form.querySelector('#ch-wildcard');
      const mapField = form.querySelector('#ch-mapping-field');
      const mapRows = form.querySelector('#ch-map-rows');
      const modelsHint = form.querySelector('#ch-models-hint');
      const mapHint = form.querySelector('#ch-map-hint');
      const getProvider = () => (providerSel ? providerSel.value : currentProvider);

      const syncProvider = () => {
        const meta = providerMeta(providerSel ? providerSel.value : '');
        const key = meta ? String(meta.key) : (providerSel ? providerSel.value : '');
        const isGeneric = key.indexOf('generic') === 0;
        const defaultUrl = meta && meta.default_base_url ? String(meta.default_base_url) : '';
        if (baseInput) baseInput.placeholder = defaultUrl ? `默认：${defaultUrl}` : 'https://your-upstream.example.com';
        if (baseReq) baseReq.hidden = !isGeneric;
        if (baseHint) {
          baseHint.textContent = isGeneric
            ? '通用类型必须填写完整 Base URL（以 http:// 或 https:// 开头），系统无法推断默认地址'
            : `可留空以使用该类型的默认地址${defaultUrl ? `（${defaultUrl}）` : ''}；填写时需以 http:// 或 https:// 开头，末尾斜杠会自动去除`;
        }
        if (desc) {
          if (!meta) { desc.innerHTML = ''; return; }
          const protocols = [];
          if (meta.supports_anthropic) protocols.push('Anthropic Messages');
          if (meta.supports_openai) protocols.push('OpenAI Chat Completions');
          desc.innerHTML = `<span class="adm-provider-ico">${icon('server', 14)}</span><span class="adm-provider-text">${esc(meta.description || '')}${protocols.length ? `<span class="adm-protocols"><span>支持协议</span>${protocols.map((p) => `<span class="adm-protocol">${esc(p)}</span>`).join('')}</span>` : ''}</span>`;
        }
      };

      /* ---- 上游模型：运行时从上游拉取；不再展示写死的建议 chips ---- */
      const fetchBtn = form.querySelector('#ch-fetch-upstream');
      const mapStatus = form.querySelector('#ch-map-status');
      let fetchedModels = [];
      let fetchedNames = {};
      let fetchedEndpoint = '';
      let fetchedError = '';
      let fetchingModels = false;
      const autoFilled = new Set();
      const mapPickers = new Map(); // model -> createUpstreamPicker(...)
      const pickFetched = (m) => {
        if (!fetchedModels.length) return '';
        if (fetchedModels.includes(m)) return m;
        const prov = getProvider();
        if (prov === 'deepseek' || prov === 'minimax') {
          const fam = fetchedModels.filter((x) => x.toLowerCase().includes(prov));
          if (fam.length) return fam.find((x) => x.toLowerCase().includes('flash')) || fam[0];
        }
        return fetchedModels[0] || '';
      };
      const renderFetchUi = () => {
        if (fetchBtn) {
          fetchBtn.disabled = fetchingModels;
          const lbl = fetchBtn.querySelector('span');
          if (lbl) lbl.textContent = fetchingModels ? '获取中…' : (fetchedModels.length ? '重新获取上游模型' : '获取上游模型');
        }
        if (mapStatus) {
          mapStatus.classList.remove('is-ok', 'is-error');
          mapStatus.removeAttribute('title');
          if (fetchingModels) {
            mapStatus.textContent = '正在从上游获取模型列表…';
          } else if (fetchedError) {
            mapStatus.classList.add('is-error');
            mapStatus.textContent = fetchedError;
            mapStatus.title = fetchedError;
          } else if (fetchedModels.length) {
            mapStatus.classList.add('is-ok');
            mapStatus.textContent = `已从上游获取 ${fetchedModels.length} 个模型，点击输入框右侧箭头选择`;
            if (fetchedEndpoint) mapStatus.title = `来源：${fetchedEndpoint}`;
          } else if (fetchedEndpoint) {
            mapStatus.textContent = '上游返回 0 个模型，可直接手动填写上游模型名';
          } else {
            mapStatus.textContent = '';
          }
        }
      };
      const applyMapPickers = () => {
        const items = fetchedModels.map((value) => ({ value, hint: fetchedNames[value] || '' }));
        mapPickers.forEach((p) => p.setItems(items));
      };
      const attachMapPickers = () => {
        mapPickers.forEach((p) => { try { p.destroy(); } catch { /* noop */ } });
        mapPickers.clear();
        if (!mapRows) return;
        mapRows.querySelectorAll('.adm-map-input-wrap.adm-combo').forEach((wrap) => {
          const m = wrap.getAttribute('data-map-combo') || '';
          const input = wrap.querySelector('[data-map-input]');
          if (!m || !input) return;
          mapPickers.set(m, createUpstreamPicker({
            input,
            toggle: wrap.querySelector('[data-map-toggle]'),
            list: wrap.querySelector('[data-map-list]'),
            onSelect: () => {
              const clearBtn = wrap.querySelector('[data-map-clear]');
              if (clearBtn) clearBtn.hidden = false;
              clearMappingErrors();
            },
          }));
        });
        applyMapPickers();
      };
      const fetchUpstreamModels = async ({ refresh = false } = {}) => {
        if (fetchingModels) return;
        fetchingModels = true;
        fetchedError = '';
        renderFetchUi();
        const payload = { provider: getProvider(), base_url: baseInput ? baseInput.value.trim() : '' };
        if (isEdit && item && item.id) payload.channel_id = Number(item.id);
        const keyEl = form.querySelector('#ch-key');
        const keyVal = keyEl ? keyEl.value.trim() : '';
        if (keyVal) payload.key = keyVal;
        if (refresh) payload.refresh = true;
        try {
          const resp = await api('/api/admin/channels/probe-models', { method: 'POST', body: payload });
          if (!alive) return;
          const rawItems = Array.isArray(resp && resp.items) ? resp.items : [];
          fetchedModels = [];
          fetchedNames = {};
          rawItems.forEach((x) => {
            const mid = x && x.id ? String(x.id) : '';
            if (!mid || fetchedModels.includes(mid)) return;
            fetchedModels.push(mid);
            if (x.display_name && String(x.display_name) !== mid) fetchedNames[mid] = String(x.display_name);
          });
          fetchedEndpoint = String((resp && resp.endpoint) || '');
          // 新建渠道：把仍为空的上游映射按上游列表自动预填（优先同名，否则第一个）
          if (!isEdit && fetchedModels.length) {
            let filled = false;
            orderedSelected().forEach((m) => {
              const cur = mapState[m] === undefined || mapState[m] === null ? '' : String(mapState[m]).trim();
              if (cur) return;
              const pick = pickFetched(m);
              if (pick) { mapState[m] = pick; autoFilled.add(m); filled = true; }
            });
            if (filled) renderMapRows(); else applyMapPickers();
          } else {
            applyMapPickers();
          }
        } catch (err) {
          if (!alive) return;
          fetchedModels = [];
          fetchedNames = {};
          fetchedEndpoint = '';
          fetchedError = (err && err.message) ? String(err.message) : '获取上游模型失败，可直接手动输入';
        } finally {
          fetchingModels = false;
          if (alive) { renderFetchUi(); applyMapPickers(); updateHints(); }
        }
      };

      const updateHints = () => {
        const autoOffHint = isEdit ? '；取消某模型的唯一渠道绑定并保存后，该启用模型会自动停用' : '';
        if (modelsHint) {
          if (wildcardChecked) {
            modelsHint.innerHTML = `当前为通配全部模型：不限制模型名，无需逐模型映射；未设置映射时按公开模型名原样透传${autoOffHint}`;
          } else if (catalog.length === 0) {
            modelsHint.innerHTML = `模型目录为空，可勾选「通配全部模型（*）」或前往模型管理创建模型${autoOffHint}`;
          } else {
            modelsHint.innerHTML = `从模型目录勾选服务模型；停用模型带「停用」标记仍可选${autoOffHint}；未找到目标模型可<a class="btn-link adm-inline-link" href="#/models">前往模型管理</a>创建`;
          }
        }
        if (mapHint) {
          mapHint.textContent = '左侧为公开模型名，右侧为发往渠道的真实模型名；可点击「获取上游模型」实时拉取后下拉选择，留空则原样透传';
        }
      };

      const renderMapRows = () => {
        if (!mapRows) return;
        const suggestions = fetchedModels;
        const list = orderedSelected();
        if (!list.length) {
          mapPickers.forEach((p) => { try { p.destroy(); } catch { /* noop */ } });
          mapPickers.clear();
          mapRows.innerHTML = `<div class="adm-map-empty">${icon('info', 14)}<span>${wildcardChecked ? '通配全部模型无需逐模型映射' : '勾选服务模型后在此填写上游模型映射'}</span></div>`;
          return;
        }
        mapRows.innerHTML = list.map((m) => {
          // 初始/首次：编辑已有模型无 mapping 时保留留空；新建或不含原始 mapping 时留空，等待上游列表或手动输入
          if (mapState[m] === undefined) {
            mapState[m] = (isEdit && originalModelsSet.has(m)) ? (originalMapping[m] ?? '') : pickFetched(m);
          }
          const val = mapState[m] === undefined || mapState[m] === null ? '' : String(mapState[m]);
          return `<div class="adm-map-row" data-map-model="${esc(m)}">
            <div class="adm-map-line">
              <span class="adm-map-public mono" title="${esc(m)}">${esc(m)}</span>
              <span class="adm-map-arrow" aria-hidden="true">${icon('arrow-right', 13)}</span>
              <div class="adm-map-input-wrap adm-combo" data-map-combo="${esc(m)}">
                <input class="input mono adm-map-input adm-combo-input" type="text" data-map-input="${esc(m)}" value="${esc(val)}" placeholder="${suggestions.length ? `点击选择或留空透传，例如 ${esc(suggestions[0])}` : '留空则原样透传'}" maxlength="128" autocomplete="off" spellcheck="false" aria-label="${esc(m)} 的上游模型">
                <button type="button" class="adm-combo-toggle" data-map-toggle="${esc(m)}" aria-label="展开 ${esc(m)} 的上游模型列表" aria-expanded="false" tabindex="-1" hidden>${icon('chevron-down', 13)}</button>
                <button type="button" class="adm-map-clear" data-map-clear="${esc(m)}" aria-label="清空 ${esc(m)} 的上游模型" title="清空（原样透传）"${val ? '' : ' hidden'}>${icon('close', 12)}</button>
                <ul class="adm-combo-list" data-map-list="${esc(m)}" role="listbox" hidden></ul>
              </div>
            </div>
          </div>`;
        }).join('');
        attachMapPickers();
      };

      const syncPicker = () => {
        if (wildcardCb) wildcardCb.checked = wildcardChecked;
        if (picker) {
          picker.querySelectorAll('input[name="channel_model"]').forEach((cb) => { cb.checked = !wildcardChecked && selected.has(cb.value); });
          picker.classList.toggle('is-wildcard-on', wildcardChecked);
        }
        if (mapField) mapField.hidden = wildcardChecked;
        updateHints();
        renderMapRows();
        form.querySelectorAll('[data-error-for="models"], [data-error-for="model_mapping"]').forEach((el) => { el.textContent = ''; });
        if (picker) picker.classList.remove('is-invalid');
      };

      const clearMappingErrors = () => {
        form.querySelectorAll('[data-error-for="model_mapping"]').forEach((el) => { el.textContent = ''; });
        if (mapRows) mapRows.classList.remove('is-invalid');
      };

      providerSel?.addEventListener('change', () => {
        const newProvider = getProvider();
        // 切换上游类型后，上次拉取的模型列表不再适用；清掉仅由自动预填写入的值，保留用户手填值
        autoFilled.forEach((m) => { if (mapState[m] !== undefined) mapState[m] = ''; });
        autoFilled.clear();
        fetchedModels = [];
        fetchedNames = {};
        fetchedEndpoint = '';
        fetchedError = '';
        providerSel.setAttribute('data-prev-provider', newProvider);
        syncProvider();
        renderMapRows();
        updateHints();
        renderFetchUi();
      });
      providerSel?.setAttribute('data-prev-provider', getProvider());
      syncProvider();

      // 模型勾选 / 通配切换
      picker?.addEventListener('change', (event) => {
        const target = event.target;
        if (!(target instanceof Element)) return;
        if (target.id === 'ch-wildcard') {
          wildcardChecked = !!target.checked;
          if (wildcardChecked) selected.clear();
          syncPicker();
          return;
        }
        if (target.matches('input[name="channel_model"]')) {
          const m = target.value;
          if (target.checked) {
            if (wildcardChecked) { wildcardChecked = false; selected.clear(); }
            selected.add(m);
            if (mapState[m] === undefined) {
              mapState[m] = (isEdit && originalModelsSet.has(m)) ? (originalMapping[m] ?? '') : pickFetched(m);
              if (!isEdit && mapState[m]) autoFilled.add(m);
            }
          } else {
            selected.delete(m);
          }
          syncPicker();
          // 新建渠道：首次勾选服务模型时自动拉取一次上游模型列表（失败后不再自动重试，用户可点按钮重试）
          if (!wildcardChecked && selected.size > 0 && !fetchedModels.length && !fetchingModels && !fetchedError) {
            fetchUpstreamModels();
          }
        }
      });
      form.addEventListener('click', (event) => {
        const target = event.target instanceof Element ? event.target : null;
        if (!target) return;
        const allBtn = target.closest('[data-action="ch-models-all"]');
        if (allBtn) {
          event.preventDefault();
          wildcardChecked = false;
          selected.clear();
          allModels.forEach((m) => selected.add(m.name));
          syncPicker();
          return;
        }
        const noneBtn = target.closest('[data-action="ch-models-none"]');
        if (noneBtn) {
          event.preventDefault();
          wildcardChecked = false;
          selected.clear();
          syncPicker();
          return;
        }
        const clearBtn = target.closest('[data-map-clear]');
        if (clearBtn) {
          event.preventDefault();
          const m = clearBtn.getAttribute('data-map-clear');
          mapState[m] = '';
          const input = mapRows ? mapRows.querySelector(`[data-map-input="${CSS.escape(m)}"]`) : null;
          if (input) { input.value = ''; input.focus(); }
          clearBtn.hidden = true;
          clearMappingErrors();
          return;
        }
        const fetchBtnEl = target.closest('#ch-fetch-upstream');
        if (fetchBtnEl) {
          event.preventDefault();
          fetchUpstreamModels({ refresh: fetchedModels.length > 0 || !!fetchedError });
          return;
        }
      });
      mapRows?.addEventListener('input', (event) => {
        const target = event.target;
        if (!(target instanceof Element) || !target.matches('[data-map-input]')) return;
        const m = target.getAttribute('data-map-input');
        mapState[m] = target.value;
        const row = target.closest('.adm-map-row');
        const clearInRow = row ? row.querySelector('[data-map-clear]') : null;
        if (clearInRow) clearInRow.hidden = !target.value;
        target.classList.remove('is-invalid');
        clearMappingErrors();
      });
      mapRows?.addEventListener('click', (event) => {
        const target = event.target instanceof Element ? event.target : null;
        if (!target) return;
        const clearBtn = target.closest('[data-map-clear]');
        if (!clearBtn) return;
        event.preventDefault();
        const m = clearBtn.getAttribute('data-map-clear');
        mapState[m] = '';
        const row = clearBtn.closest('.adm-map-row');
        const input = row ? row.querySelector('[data-map-input]') : null;
        if (input) { input.value = ''; input.focus(); }
        clearBtn.hidden = true;
        clearMappingErrors();
      });

      form.querySelectorAll('[data-toggle-secret]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const target = form.querySelector(`#${btn.dataset.toggleSecret}`);
          if (!target) return;
          const show = target.type === 'password';
          target.type = show ? 'text' : 'password';
          btn.setAttribute('aria-pressed', show ? 'true' : 'false');
          btn.innerHTML = icon(show ? 'eye-off' : 'eye', 15);
          btn.title = show ? '隐藏 API Key' : '显示 API Key';
          btn.setAttribute('aria-label', show ? '隐藏 API Key' : '显示 API Key');
        });
      });

      renderFetchUi();
      syncPicker();
      // 编辑已有渠道：打开时自动拉取一次上游模型（使用已保存的 Key/Base URL），供输入框下拉选择；
      // 新建渠道此时还没有凭证，不自动请求，等用户填好 Key 后点「获取上游模型」或勾选服务模型时再拉取
      if (isEdit && !wildcardChecked && orderedSelected().length > 0) fetchUpstreamModels();
    },
    onSubmit: async ({ form, handle }) => {
      const errors = {};
      const name = readField(form, 'name').trim();
      const provider = readField(form, 'provider').trim();
      const baseUrl = readField(form, 'base_url').trim();
      const keyRaw = readField(form, 'key');
      const configRaw = readField(form, 'config');
      const priorityRaw = readField(form, 'priority').trim();
      const weightRaw = readField(form, 'weight').trim();
      const enabled = Number(readField(form, 'status')) === 2 ? 2 : 1;
      const autoBan = !!readField(form, 'auto_ban');

      if (!name) errors.name = '请输入渠道名称';
      else if (name.length > 64) errors.name = '渠道名称不能超过 64 个字符';
      if (!provider) errors.provider = '请选择上游类型';
      else if (!providers.some((p) => String(p.key) === provider)) errors.provider = '上游类型不在支持列表中，请刷新后重试';
      const isGeneric = provider.indexOf('generic') === 0;
      if (!baseUrl) {
        if (isGeneric) errors.base_url = '通用类型渠道必须填写 Base URL';
      } else if (!/^https?:\/\/[^\s]+$/i.test(baseUrl)) {
        errors.base_url = 'Base URL 需以 http:// 或 https:// 开头';
      } else if (baseUrl.length > 300) {
        errors.base_url = 'Base URL 不能超过 300 个字符';
      }
      if (!isEdit && !keyRaw.trim()) errors.key = '请输入 API Key';
      else if (keyRaw.length > 512) errors.key = 'API Key 不能超过 512 个字符';

      // 服务模型与映射：通配模式 → models='*'，保留既有 mapping（编辑）或空对象；未设逐模型映射
      let modelsOut = [];
      let mappingOut = {};
      if (wildcardChecked) {
        modelsOut = ['*'];
        mappingOut = isEdit ? { ...originalMapping } : {};
      } else {
        modelsOut = orderedSelected();
        if (!modelsOut.length) {
          errors.models = '至少选择一个服务模型，或勾选「通配全部模型（*）」';
        } else {
          modelsOut.forEach((m) => {
            const raw = mapState[m];
            const val = raw === undefined || raw === null ? '' : String(raw).trim();
            if (val && val !== m) mappingOut[m] = val;
          });
          if (Object.keys(mappingOut).some((k) => k.length > 128)) errors.model_mapping = '公开模型名不能超过 128 个字符';
          if (Object.values(mappingOut).some((v) => v.length > 128)) errors.model_mapping = '上游模型名不能超过 128 个字符';
        }
      }

      const config = (() => {
        const text = String(configRaw || '').trim();
        if (!text) return {};
        try {
          const parsed = JSON.parse(text);
          if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) { errors.config = '高级配置必须是 JSON 对象（形如 {"键": "值"}）'; return null; }
          return parsed;
        } catch (e) {
          errors.config = `高级配置不是合法的 JSON：${e && e.message ? e.message : '语法错误'}`;
          return null;
        }
      })();
      let configOut = {};
      if (config) {
        let rawLen = 0;
        try { rawLen = JSON.stringify(config).length; } catch { rawLen = 0; }
        if (rawLen > 20000) errors.config = '高级配置过大（最多 20KB）';
        else configOut = config;
      }

      let priority = 0;
      if (priorityRaw === '') errors.priority = '请输入优先级（-1000–1000 的整数）';
      else if (!/^-?\d+$/.test(priorityRaw) || Number(priorityRaw) < -1000 || Number(priorityRaw) > 1000) errors.priority = '优先级需为 -1000–1000 之间的整数';
      else priority = Number(priorityRaw);
      let weight = 0;
      if (weightRaw === '') errors.weight = '请输入权重（0–1000 的整数）';
      else if (!/^\d+$/.test(weightRaw) || Number(weightRaw) < 0 || Number(weightRaw) > 1000) errors.weight = '权重需为 0–1000 之间的整数';
      else weight = Number(weightRaw);

      if (errors.config) {
        form.querySelectorAll('details.adm-adv').forEach((d) => { d.open = true; });
      }
      if (Object.keys(errors).length) {
        const err = new Error('请检查表单中标红的字段');
        err.fieldErrors = errors;
        throw err;
      }

      const payload = {
        name,
        provider,
        base_url: baseUrl,
        models: modelsOut.join(','),
        model_mapping: mappingOut,
        priority,
        weight,
        status: enabled,
        auto_ban: autoBan,
        config: configOut,
      };
      if (!isEdit || keyRaw) payload.key = keyRaw;

      try {
        if (!isEdit) {
          const resp = await api('/api/admin/channels', { method: 'POST', body: payload });
          handle.close();
          toast((resp && resp.message) || '渠道已创建', 'success');
        } else {
          const resp = await api(`/api/admin/channels/${Number(item.id)}`, { method: 'PATCH', body: payload });
          handle.close();
          toast((resp && resp.message) || ((resp && resp.channel && resp.channel.name) ? `渠道「${resp.channel.name}」已更新` : '渠道已更新'), 'success');
        }
      } catch (err) {
        const message = (err && err.message) || '';
        const mapped = {};
        if (/模型|models/.test(message) && !/上游模型/.test(message)) mapped.models = message;
        if (/上游模型|映射|model_mapping/.test(message)) mapped.model_mapping = message;
        if (Object.keys(mapped).length) applyFieldErrors(form, mapped);
        throw err;
      }
      await load({ silent: true, refreshQuota: true });
    },
  });
}

/* --------------------------------------------------------------------------
 * Events
 * ------------------------------------------------------------------------ */
function onRootClick(event) {
  if (!alive || !root) return;
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
  const actionEl = target.closest('[data-action]');
  if (!actionEl || !root.contains(actionEl)) return;
  const action = actionEl.dataset.action;
  if (action === 'add-channel') { event.preventDefault(); openChannelForm(null); return; }
  if (action === 'refresh') { event.preventDefault(); load({ refreshQuota: true }); return; }
  if (action === 'retry') { event.preventDefault(); load({ refreshQuota: true }); return; }
  if (action === 'edit' || action === 'toggle' || action === 'reset-ban' || action === 'delete') {
    event.preventDefault();
    const item = state.items.find((it) => Number(it.id) === Number(actionEl.dataset.id));
    if (item) runAction(action, item);
  }
}

/* --------------------------------------------------------------------------
 * Public lifecycle
 * ------------------------------------------------------------------------ */
export async function render(container, ctx) {
  destroy();
  alive = true;
  root = container;
  state = freshState();
  root.innerHTML = shellHtml();
  root.addEventListener('click', onRootClick);
  renderStats();
  renderList();
  updateChrome();
  await load();
}

export function destroy() {
  alive = false;
  loadSeq += 1;
  if (state) {
    state.quotaSeq += 1;
    if (state.quotaAbort) { try { state.quotaAbort.abort(); } catch { /* noop */ } state.quotaAbort = null; }
    state.busy.clear();
  }
  try { closeAllModals(); } catch { /* noop */ }
  if (root) root.removeEventListener('click', onRootClick);
  root = null;
  state = null;
}
