/* ==========================================================================
 * MyAPI Admin · tokens.js
 * API 令牌：筛选 / 列表 / 新建（展示一次完整 key）/ 编辑 / 查看并复制 /
 * 轮换 / 启停 / 删除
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
  relativeTime,
  formatDateTime,
  renderAvatar,
  copyText,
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
let menuCtx = null;
let formSeq = 0;

const $ = (sel, el = root) => (el ? el.querySelector(sel) : null);
const esc = (v) => escapeHtml(v === null || v === undefined ? '' : v);
const num = (v, fb = 0) => { const n = Number(v); return Number.isFinite(n) ? n : fb; };

function freshState() {
  return {
    items: [],
    employees: [],
    models: [],
    total: 0,
    loaded: false,
    loading: true,
    error: '',
    filters: { employee_id: '', status: 'all', q: '' },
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

function pad2(n) { return String(n).padStart(2, '0'); }

/* Expiry helpers: the main field is a strict local `YYYY-MM-DD HH:mm` text input.
 * Native date/time controls are only used inside the optional picker panel. */
function formatLocalLabel(date) {
  if (!(date instanceof Date) || Number.isNaN(date.getTime())) return '';
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
}

function tsToLocalLabel(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return '';
  return formatLocalLabel(new Date(n * 1000));
}

const EXPIRY_RE = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2})$/;

function parseLocalLabel(raw, { requireFuture = true } = {}) {
  const text = String(raw === null || raw === undefined ? '' : raw).trim();
  if (!text) return { ok: true, seconds: 0, text: '' };
  const m = EXPIRY_RE.exec(text);
  if (!m) return { ok: false, error: '格式应为 YYYY-MM-DD HH:mm，例如 2026-12-31 23:59' };
  const y = Number(m[1]);
  const mo = Number(m[2]);
  const d = Number(m[3]);
  const h = Number(m[4]);
  const mi = Number(m[5]);
  if (mo < 1 || mo > 12 || d < 1 || d > 31 || h > 23 || mi > 59) {
    return { ok: false, error: '日期或时间超出有效范围，请重新填写' };
  }
  const date = new Date(y, mo - 1, d, h, mi, 0, 0);
  if (date.getFullYear() !== y || date.getMonth() !== mo - 1 || date.getDate() !== d || date.getHours() !== h || date.getMinutes() !== mi) {
    return { ok: false, error: '该日期不存在，请检查后重新填写' };
  }
  const seconds = Math.floor(date.getTime() / 1000);
  if (requireFuture && seconds <= Math.floor(Date.now() / 1000)) {
    return { ok: false, error: '过期时间必须晚于当前时间；留空表示永不过期' };
  }
  return { ok: true, seconds, text, date };
}

function expiryPanelDate(raw) {
  const parsed = parseLocalLabel(raw, { requireFuture: false });
  if (parsed.ok && parsed.date) return parsed.date;
  const d = new Date();
  d.setSeconds(0, 0);
  const add = (5 - (d.getMinutes() % 5)) % 5 || 5;
  d.setMinutes(d.getMinutes() + add);
  d.setDate(d.getDate() + 7);
  return d;
}

function quickExpiryDate(kind) {
  const d = new Date();
  d.setSeconds(0, 0);
  if (kind === '7d') d.setDate(d.getDate() + 7);
  else if (kind === '30d') d.setDate(d.getDate() + 30);
  else if (kind === '90d') d.setDate(d.getDate() + 90);
  else if (kind === '1y') {
    const day = d.getDate();
    d.setFullYear(d.getFullYear() + 1);
    if (d.getDate() !== day) d.setDate(0);
  }
  return d;
}

function isExpired(ts) {
  const n = Number(ts);
  return Number.isFinite(n) && n > 0 && n * 1000 <= Date.now();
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

function skeletonRows(n = 6) {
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
    <div class="state-title">令牌列表加载失败</div>
    <p class="state-desc">${esc(message || '请检查网络连接后重试')}</p>
    <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="retry">${icon('refresh', 15)}重新加载</button></div>
  </div>`;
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
    const inputs = Array.from(form.querySelectorAll(`[data-field="${key}"]`));
    inputs.forEach((input) => {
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
  const formId = `adm-tok-form-${++formSeq}`;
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
    let key = target.getAttribute('data-field');
    if (!key && target.getAttribute('name') === 'model_limit') key = 'model_limits';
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
 * Row dropdown menu
 * ------------------------------------------------------------------------ */
function closeRowMenu({ restoreFocus = false } = {}) {
  if (!menuCtx) return;
  const current = menuCtx;
  menuCtx = null;
  try { current.cleanup(); } catch { /* noop */ }
  if (restoreFocus && current.anchor && current.anchor.isConnected) {
    try { current.anchor.focus({ preventScroll: true }); } catch { /* noop */ }
  }
}

function openRowMenu(anchor, items, onPick) {
  closeRowMenu();
  const menu = document.createElement('div');
  menu.className = 'adm-menu';
  menu.setAttribute('role', 'menu');
  menu.innerHTML = items.map((it) => {
    if (it.divider) return '<div class="adm-menu-sep" role="separator"></div>';
    const locked = !!(it.disabled || it.locked);
    const nativeDisabled = it.disabled ? ' disabled' : '';
    const aria = it.locked ? ' aria-disabled="true"' : '';
    const tip = locked && it.disabledHint ? ` title="${esc(it.disabledHint)}"` : '';
    return `<button type="button" role="menuitem" class="adm-menu-item${it.danger ? ' is-danger' : ''}${it.locked ? ' is-locked' : ''}" data-menu-action="${esc(it.action)}"${nativeDisabled}${aria}${tip}>${icon(it.icon || 'more', 15)}<span>${esc(it.label)}</span>${it.locked ? icon('lock', 12, 'adm-menu-lock') : ''}</button>`;
  }).join('');
  document.body.appendChild(menu);
  const rect = anchor.getBoundingClientRect();
  const mw = menu.offsetWidth;
  const mh = menu.offsetHeight;
  let left = Math.min(window.innerWidth - mw - 10, Math.max(10, rect.right - mw));
  let top = rect.bottom + 6;
  if (top + mh > window.innerHeight - 10) top = Math.max(10, Math.min(window.innerHeight - mh - 10, rect.top - mh - 6));
  menu.style.left = `${Math.round(left)}px`;
  menu.style.top = `${Math.round(top)}px`;
  anchor.setAttribute('aria-expanded', 'true');

  const onPointerDown = (event) => {
    const target = event.target;
    if (!(target instanceof Node)) return;
    if (menu.contains(target)) return;
    if (anchor === target || anchor.contains(target)) return;
    closeRowMenu();
  };
  const onKeyDown = (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeRowMenu({ restoreFocus: true });
      return;
    }
    if (event.key === 'Tab') { closeRowMenu(); return; }
    const focusables = Array.from(menu.querySelectorAll('.adm-menu-item:not([disabled])'));
    if (!focusables.length) return;
    const current = focusables.indexOf(document.activeElement);
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      focusables[(current + 1 + focusables.length) % focusables.length].focus();
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      focusables[(current - 1 + focusables.length) % focusables.length].focus();
    } else if (event.key === 'Home') {
      event.preventDefault();
      focusables[0].focus();
    } else if (event.key === 'End') {
      event.preventDefault();
      focusables[focusables.length - 1].focus();
    }
  };
  const onScroll = () => closeRowMenu();
  const onResize = () => closeRowMenu();
  document.addEventListener('pointerdown', onPointerDown, true);
  document.addEventListener('keydown', onKeyDown, true);
  window.addEventListener('scroll', onScroll, true);
  window.addEventListener('resize', onResize);
  const cleanup = () => {
    document.removeEventListener('pointerdown', onPointerDown, true);
    document.removeEventListener('keydown', onKeyDown, true);
    window.removeEventListener('scroll', onScroll, true);
    window.removeEventListener('resize', onResize);
    if (anchor.isConnected) anchor.setAttribute('aria-expanded', 'false');
    menu.remove();
  };
  menuCtx = { menu, anchor, cleanup };

  menu.addEventListener('click', (event) => {
    const btn = event.target instanceof Element ? event.target.closest('[data-menu-action]') : null;
    if (!btn || btn.disabled) return;
    event.preventDefault();
    const action = btn.dataset.menuAction;
    closeRowMenu();
    onPick(action);
  });
  requestAnimationFrame(() => {
    if (menuCtx && menuCtx.menu === menu) {
      const first = menu.querySelector('.adm-menu-item:not([disabled])');
      if (first) { try { first.focus({ preventScroll: true }); } catch { /* noop */ } }
    }
  });
}

/* --------------------------------------------------------------------------
 * Key modal (create / rotate / reveal fallback)
 * ------------------------------------------------------------------------ */
function openKeyModal({ title, subtitle, key, tokenName = '', note = '', warn = false }) {
  const handle = openModal({
    title,
    subtitle,
    size: 'md',
    dismissible: false,
    closeOnEsc: true,
    content: `<div class="adm-secret-wrap">
      <div class="adm-notice ${warn ? 'is-danger' : 'is-warning'}">${icon(warn ? 'alert' : 'alert', 16)}<div>${esc(note)}</div></div>
      <div class="adm-secret">
        <div class="adm-secret-top">
          <span class="adm-secret-label">${icon('key', 13)} API Key${tokenName ? ` · ${esc(tokenName)}` : ''}</span>
          <span class="badge ${warn ? 'badge-warning' : 'badge-blue'}">${warn ? '新密钥 · 旧密钥已失效' : '仅本次展示'}</span>
        </div>
        <code class="adm-secret-key" id="adm-key-value" tabindex="0">${esc(key)}</code>
        <div class="adm-secret-actions">
          <button type="button" class="btn btn-primary btn-sm" data-copy-key>${icon('copy', 15)}<span>复制完整密钥</span></button>
          <span class="adm-secret-hint">请粘贴到安全的位置保存，不要通过聊天或邮件明文传递</span>
        </div>
      </div>
    </div>`,
    footer: '<button type="button" class="btn btn-outline" data-modal-close>我已保存，完成</button>',
  });
  const copyBtn = handle.query('[data-copy-key]');
  copyBtn?.addEventListener('click', async () => {
    const ok = await copyText(key);
    if (ok) {
      toast('已复制完整密钥', 'success');
      copyBtn.innerHTML = `${icon('check', 15)}<span>已复制</span>`;
      setTimeout(() => {
        if (copyBtn.isConnected) copyBtn.innerHTML = `${icon('copy', 15)}<span>复制完整密钥</span>`;
      }, 1800);
    } else {
      toast('复制失败，请手动选中密钥后复制', 'error');
      const code = handle.query('#adm-key-value');
      if (code) {
        try {
          const range = document.createRange();
          range.selectNodeContents(code);
          const selection = window.getSelection();
          selection?.removeAllRanges();
          selection?.addRange(range);
        } catch { /* noop */ }
      }
    }
  });
  return handle;
}

/* --------------------------------------------------------------------------
 * Page shell
 * ------------------------------------------------------------------------ */
function shellHtml() {
  return `<div class="adm-page adm-tokens">
    <header class="adm-head">
      <div class="adm-head-main">
        <h1 class="adm-title">API 令牌</h1>
        <p class="adm-sub">管理 API 密钥、可用模型与访问限制</p>
      </div>
      <div class="adm-actions">
        <button type="button" class="icon-btn bare adm-refresh" data-action="refresh" aria-label="刷新令牌列表" title="刷新列表">${icon('refresh', 18)}</button>
        <button type="button" class="btn btn-primary" data-action="add-token">${icon('plus', 16)}<span>新建令牌</span></button>
      </div>
    </header>
      <div class="adm-banner" role="note">${icon('lock', 16)}<div><b>密钥安全提示</b>：密钥仅在创建、轮换或点击查看时完整展示，请妥善保存；<code>allow_ips</code> 留空表示不限制来源，生产环境建议配置公司网段；查看完整密钥会写入审计日志</div></div>
    <section class="adm-stats" id="adm-tok-stats" aria-label="令牌概览"></section>
    <section class="adm-toolbar" aria-label="筛选令牌">
      <label class="adm-filter">
        <span class="adm-filter-label">员工</span>
        <select id="adm-tok-employee" class="select" aria-label="按所属员工筛选"><option value="">全部员工</option></select>
      </label>
      <label class="adm-filter">
        <span class="adm-filter-label">状态</span>
        <select id="adm-tok-status" class="select" aria-label="按状态筛选">
          <option value="all">全部状态</option>
          <option value="1">启用</option>
          <option value="2">停用</option>
        </select>
      </label>
      <div class="search-field adm-search-grow">
        ${icon('search', 16)}
        <input id="adm-tok-q" class="input" type="search" placeholder="搜索令牌名称、员工或 Key 尾部…" aria-label="搜索令牌" autocomplete="off" maxlength="80" spellcheck="false">
        <button type="button" class="search-clear" data-action="clear-q" aria-label="清除搜索" title="清除搜索" hidden>${icon('close', 13)}</button>
      </div>
      <span class="adm-toolbar-spacer"></span>
      <span class="adm-toolbar-meta" id="adm-tok-count" aria-live="polite"></span>
    </section>
    <section class="adm-card adm-table-card" id="adm-tok-card" aria-label="令牌列表">
      <div id="adm-tok-list"></div>
    </section>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Renderers
 * ------------------------------------------------------------------------ */
function renderStats() {
  const box = $('#adm-tok-stats');
  if (!box) return;
  if (!state.loaded) {
    if (state.loading) { box.hidden = false; box.innerHTML = statsSkeleton(); }
    else { box.hidden = true; box.innerHTML = ''; }
    return;
  }
  box.hidden = false;
  const items = state.items;
  const auto = items.filter((it) => Number(it.auto_disabled) === 1).length;
  const active = items.filter((it) => Number(it.status) === 1 && Number(it.auto_disabled) !== 1).length;
  const off = Math.max(0, items.length - active - auto);
  const spend = items.reduce((sum, it) => sum + num(it.today_spend), 0);
  const calls = items.reduce((sum, it) => sum + num(it.today_calls), 0);
  box.innerHTML = `
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">令牌 · 当前筛选</span><span class="adm-stat-ico is-blue">${icon('key', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatNumber(items.length))}<span class="adm-stat-unit">个</span></div>
      <div class="adm-stat-sub">启用 ${active} / 停用 ${off} / 预算停用 ${auto}</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">启用中</span><span class="adm-stat-ico is-mint">${icon('check-circle', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatNumber(active))}<span class="adm-stat-unit">个</span></div>
      <div class="adm-stat-sub">可正常调用 API 的令牌数量</div>
    </div>
    <div class="adm-stat${auto > 0 ? ' is-warn' : ''}">
      <div class="adm-stat-head"><span class="adm-stat-label">预算自动停用</span><span class="adm-stat-ico ${auto > 0 ? 'is-amber' : 'is-muted'}">${icon('alert', 16)}</span></div>
      <div class="adm-stat-val${auto > 0 ? ' is-warning-text' : ''}">${esc(formatNumber(auto))}<span class="adm-stat-unit">个</span></div>
      <div class="adm-stat-sub">${auto > 0 ? '重置员工额度 / 启用 / 轮换后可恢复' : '暂无因预算自动停用的令牌'}</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">今日消费</span><span class="adm-stat-ico is-violet">${icon('coins', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatSpend(spend))}</div>
      <div class="adm-stat-sub">今日调用 ${esc(formatNumber(calls))} 次 · 按令牌汇总</div>
    </div>`;
}

function statusCell(item) {
  const status = Number(item.status);
  const auto = Number(item.auto_disabled) === 1;
  const expired = isExpired(item.expires_at);
  let badge;
  if (auto) badge = `<span class="badge badge-warning" title="因达到预算上限被自动停用；重置员工额度、启用或轮换后恢复"><span class="dot"></span>预算停用</span>`;
  else if (status === 1 && expired) badge = `<span class="badge badge-warning" title="已超过有效期，调用会被拒绝"><span class="dot"></span>已过期</span>`;
  else if (status === 1) badge = '<span class="badge badge-success"><span class="dot"></span>启用</span>';
  else badge = '<span class="badge badge-neutral"><span class="dot"></span>停用</span>';
  return badge + (auto ? '<span class="adm-status-note">达到预算上限后自动停用</span>' : '');
}

function ipCell(item) {
  const list = splitList(item.allow_ips);
  if (!list.length) return '<span class="muted-2">不限制</span>';
  const shown = list.slice(0, 2).map((ip) => `<span class="adm-ip-tag mono">${esc(ip)}</span>`).join('');
  const more = list.length > 2 ? `<span class="adm-ip-more" title="${esc(list.join('\n'))}">+${list.length - 2}</span>` : '';
  return `<span class="adm-tags" title="${esc(list.join('\n'))}">${shown}${more}</span>`;
}

function modelCell(item) {
  if (Number(item.model_limits_enabled) !== 1) return '<span class="muted-2">不限</span>';
  const list = splitList(item.model_limits);
  if (!list.length) return '<span class="muted-2">未配置（拒绝全部）</span>';
  const shown = list.slice(0, 2).map((m) => `<span class="adm-model-tag mono">${esc(m)}</span>`).join('');
  const more = list.length > 2 ? `<span class="adm-ip-more" title="${esc(list.join('\n'))}">+${list.length - 2}</span>` : '';
  return `<span class="adm-tags" title="${esc(list.join('\n'))}">${shown}${more}</span>`;
}

function rowHtml(item) {
  const id = Number(item.id);
  const empName = item.employee_name || item.employee_username || '未知员工';
  const name = item.name || '未命名令牌';
  const expires = Number(item.expires_at) > 0 ? Number(item.expires_at) : 0;
  const expired = isExpired(expires);
  const expiryText = !expires ? '永不过期' : `${expired ? '已于' : '有效期至'} ${formatDateTime(expires)}`;
  const todaySpend = num(item.today_spend);
  const lastUsed = Number(item.accessed_at) || Number(item.last_active_at) || 0;
  return `<tr data-id="${id}" class="${Number(item.status) === 1 ? '' : 'is-off'}">
    <td>
      <div class="adm-token-cell">
        <div class="adm-token-title"><span class="adm-token-name">${esc(name)}</span></div>
        <div class="adm-token-key-row">
          <button type="button" class="adm-key-btn" data-action="reveal" data-id="${id}" aria-label="查看并复制「${esc(name)}」的完整密钥（写入审计日志）" title="点击查看并复制完整密钥（写入审计日志）">
            ${icon('key', 12)}<span class="mono">${esc(item.masked_key || 'sk-••••••••')}</span>${icon('eye', 13)}
          </button>
          <span class="adm-token-expiry${expired ? ' is-expired' : ''}">${esc(expiryText)}</span>
        </div>
      </div>
    </td>
    <td>
      <span class="adm-user adm-user-static">
        ${renderAvatar(empName, { size: 28 })}
        <span class="adm-user-meta">
          <span class="adm-user-name"><span class="adm-name-text">${esc(empName)}</span></span>
          <span class="adm-user-sub">@${esc(item.employee_username || '')}</span>
        </span>
      </span>
    </td>
    <td>${statusCell(item)}</td>
    <td>${ipCell(item)}</td>
    <td>${modelCell(item)}</td>
    <td class="num"><span class="adm-two-line"><b>${esc(formatSpend(todaySpend))}</b><small>今日 ${esc(formatNumber(item.today_calls))} 次</small></span></td>
    <td><span class="adm-relative" title="${esc(formatDateTime(lastUsed))}">${esc(relativeTime(lastUsed, '从未'))}</span></td>
    <td class="col-actions">
      <div class="adm-acts">
        <button type="button" class="icon-btn sm bare adm-act" data-action="edit" data-id="${id}" aria-label="编辑令牌「${esc(name)}」" title="编辑">${icon('edit', 16)}</button>
        <button type="button" class="icon-btn sm bare adm-act" data-action="menu" data-id="${id}" aria-haspopup="menu" aria-expanded="false" aria-label="更多操作：${esc(name)}" title="更多操作">${icon('more', 16)}</button>
      </div>
    </td>
  </tr>`;
}

function renderList() {
  const box = $('#adm-tok-list');
  if (!box) return;
  if (!state.loaded) {
    box.innerHTML = state.loading ? skeletonRows(6) : errorStateHtml(state.error);
    return;
  }
  const strip = state.error
    ? `<div class="adm-inline-error" role="alert">${icon('alert-circle', 15)}<span>刷新失败：${esc(state.error)}</span><button type="button" class="btn-link" data-action="retry">重试</button></div>`
    : '';
  if (!state.items.length) {
    const filtered = !!(state.filters.q || state.filters.employee_id || state.filters.status !== 'all');
    box.innerHTML = `${strip}<div class="state adm-empty">
      <span class="state-icon">${icon('key', 22)}</span>
      <div class="state-title">${filtered ? '没有符合条件的令牌' : '还没有 API 令牌'}</div>
      <p class="state-desc">${filtered ? '试试调整搜索关键词、所属员工或状态筛选' : '为员工创建第一个 API 令牌；创建时会完整展示一次密钥，请立即复制保存'}</p>
      <div class="state-actions">${filtered
        ? `<button type="button" class="btn btn-outline btn-sm" data-action="reset-filters">${icon('rotate', 15)}清空筛选</button>`
        : `<button type="button" class="btn btn-primary btn-sm" data-action="add-token">${icon('plus', 15)}新建令牌</button>`}</div>
    </div>`;
    return;
  }
  box.innerHTML = `${strip}
    <div class="adm-table-hint" aria-hidden="true">${icon('rotate', 13)}<span>左右滑动查看全部列 · 首列与操作列固定</span></div>
    <div class="adm-table-scroll">
      <table class="adm-table adm-tok-table">
        <thead>
          <tr>
            <th scope="col">令牌</th>
            <th scope="col">所属员工</th>
            <th scope="col">状态</th>
            <th scope="col">IP 白名单</th>
            <th scope="col">模型限制</th>
            <th scope="col">今日消费</th>
            <th scope="col">最近使用</th>
            <th scope="col" class="col-actions">操作</th>
          </tr>
        </thead>
        <tbody>${state.items.map(rowHtml).join('')}</tbody>
      </table>
    </div>`;
}

function syncEmployeeOptions() {
  const sel = $('#adm-tok-employee');
  if (!sel) return;
  const current = state.filters.employee_id;
  const emps = state.employees.slice();
  if (current && !emps.some((e) => String(e.id) === String(current))) {
    emps.push({ id: current, username: `#${current}`, display_name: `员工 #${current}` });
  }
  sel.innerHTML = `<option value="">全部员工</option>${emps.map((e) => {
    const name = e.display_name || e.username || `员工 #${e.id}`;
    const uname = e.username || '';
    const label = uname && uname !== name ? `${name}（@${uname}）` : name;
    return `<option value="${esc(String(e.id))}">${esc(label)}</option>`;
  }).join('')}`;
  sel.value = current && emps.some((e) => String(e.id) === String(current)) ? String(current) : '';
}

function updateChrome() {
  const metaEl = $('#adm-tok-count');
  if (metaEl) {
    if (state.loading && state.loaded) metaEl.innerHTML = `<span class="spinner sm"></span><span>正在刷新…</span>`;
    else if (state.loaded) metaEl.textContent = state.total ? `共 ${formatNumber(state.total)} 个令牌` : '';
    else metaEl.textContent = '';
  }
  const refreshBtn = root ? root.querySelector('.adm-refresh') : null;
  if (refreshBtn) refreshBtn.classList.toggle('is-spinning', !!state.loading);
  const card = $('#adm-tok-card');
  if (card) card.classList.toggle('is-loading', !!(state.loading && state.loaded));
  const page = root ? root.querySelector('.adm-page') : null;
  if (page) page.setAttribute('aria-busy', state.loading ? 'true' : 'false');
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
    const query = {};
    if (state.filters.employee_id) query.employee_id = state.filters.employee_id;
    if (state.filters.status && state.filters.status !== 'all') query.status = state.filters.status;
    if (state.filters.q) query.q = state.filters.q;
    const data = await api('/api/admin/tokens', { query });
    if (!alive || seq !== loadSeq) return;
    state.items = Array.isArray(data && data.items) ? data.items : [];
    state.employees = Array.isArray(data && data.employees) ? data.employees : state.employees;
    state.models = Array.isArray(data && data.models) ? data.models.filter((m) => typeof m === 'string') : state.models;
    state.total = Number.isFinite(Number(data && data.total)) ? Number(data.total) : state.items.length;
    state.loaded = true;
    state.loading = false;
    state.error = '';
    syncEmployeeOptions();
    renderStats();
    renderList();
    updateChrome();
  } catch (err) {
    if (!alive || seq !== loadSeq) return;
    state.loading = false;
    state.error = (err && err.message) || '加载令牌列表失败，请稍后重试';
    if (!state.loaded) { renderStats(); renderList(); }
    else if (!silent) toast(state.error, 'error');
    updateChrome();
  }
}

/* --------------------------------------------------------------------------
 * Reveal / copy full key
 * ------------------------------------------------------------------------ */
// The masked-key button goes through three visual states: idle (mask + eye),
// busy (spinner) and copied (check flash, ~1.6s).  Keep the *idle* markup and
// the flash timer per button so the flash restores what the user saw before
// the click -- not the transient spinner markup, which used to leak back and
// spin forever after the "已复制" flash ended.
const keyBtnIdleHtml = new WeakMap();
const keyBtnFlashTimers = new WeakMap();

function cancelFlashCheck(btn) {
  if (!btn) return;
  const timer = keyBtnFlashTimers.get(btn);
  if (timer) {
    clearTimeout(timer);
    keyBtnFlashTimers.delete(btn);
  }
}

function flashCheck(btn, idleHtml) {
  if (!btn) return;
  cancelFlashCheck(btn);
  btn.innerHTML = `${icon('check', 15)}<span>已复制</span>`;
  btn.classList.add('is-copied');
  const timer = setTimeout(() => {
    keyBtnFlashTimers.delete(btn);
    if (btn.isConnected) {
      btn.innerHTML = idleHtml;
      btn.classList.remove('is-copied');
    }
  }, 1600);
  keyBtnFlashTimers.set(btn, timer);
}

async function revealToken(item, btn) {
  if (!alive || !state) return;
  const keyId = `reveal:${item.id}`;
  if (state.busy.has(keyId)) return;
  state.busy.add(keyId);
  const original = btn ? btn.innerHTML : '';
  // Remember the real idle markup only when we are not already in the copied
  // flash state (a quick second click during the flash must still restore the
  // masked key afterwards, not the "已复制" label).
  if (btn && !btn.classList.contains('is-copied')) keyBtnIdleHtml.set(btn, original);
  const idleHtml = btn ? (keyBtnIdleHtml.get(btn) || original) : '';
  if (btn) {
    cancelFlashCheck(btn);
    btn.classList.remove('is-copied');
    btn.disabled = true;
    btn.classList.add('is-busy');
    btn.innerHTML = `<span class="spinner sm"></span><span class="mono">${esc(item.masked_key || '正在获取…')}</span>`;
  }
  try {
    const data = await api(`/api/admin/tokens/${Number(item.id)}/reveal`);
    const key = data && data.key ? String(data.key) : '';
    if (!key) { toast('未获取到完整密钥，请稍后重试', 'error'); return; }
    const ok = await copyText(key);
    if (ok) {
      toast(`已复制「${item.name || '令牌'}」的完整密钥`, 'success');
      if (btn && btn.isConnected) {
        btn.classList.remove('is-busy');
        btn.disabled = false;
        flashCheck(btn, idleHtml);
      }
    } else {
      openKeyModal({
        title: '完整密钥',
        subtitle: `${item.name || '令牌'} · ${item.employee_name || ''}`,
        key,
        tokenName: item.name || '',
        note: '浏览器未允许自动复制，请手动选中密钥并复制；查看完整密钥的行为已写入审计日志，请妥善保管',
      });
    }
  } catch (err) {
    if (alive) toast((err && err.message) || '获取完整密钥失败，请稍后重试', 'error');
  } finally {
    if (state) state.busy.delete(keyId);
    if (btn && btn.isConnected) {
      btn.disabled = false;
      btn.classList.remove('is-busy');
      // Copy-success path keeps the "已复制" flash; every other path restores the masked key.
      if (!btn.classList.contains('is-copied') && btn.querySelector('.spinner')) btn.innerHTML = idleHtml || original;
    }
  }
}

/* --------------------------------------------------------------------------
 * Token actions
 * ------------------------------------------------------------------------ */
async function rotateToken(item) {
  const name = item.name || '该令牌';
  const ok = await confirmDialog({
    title: '轮换令牌密钥？',
    message: `将立即为「${name}」生成全新密钥，旧密钥在轮换成功的一瞬间失效；\n\n正在使用旧密钥的客户端会立刻调用失败，请确认可以立即更新相关配置；\n\n新密钥只展示一次，请准备好复制`,
    confirmText: '轮换密钥',
    danger: true,
    icon: 'rotate',
  });
  if (!ok || !alive) return;
  const resp = await api(`/api/admin/tokens/${Number(item.id)}/rotate`, { method: 'POST', body: {} });
  const key = resp && resp.key ? String(resp.key) : (resp && resp.token && resp.token.key ? String(resp.token.key) : '');
  toast((resp && resp.message) || '令牌已轮换，旧密钥立即失效', 'success');
  await load({ silent: true });
  if (key && alive) {
    openKeyModal({
      title: '密钥已轮换',
      subtitle: `${resp.token && resp.token.name ? resp.token.name : name} · ${item.employee_name || ''}`,
      key,
      tokenName: (resp.token && resp.token.name) || name,
      note: '旧密钥已立即失效，请使用新密钥更新相关配置；完整密钥仅本次展示，关闭后可在列表中点击掩码再次查看并复制（写入审计日志）',
      warn: true,
    });
  }
}

async function toggleToken(item) {
  const id = Number(item.id);
  const name = item.name || '该令牌';
  const active = Number(item.status) === 1;
  const enabling = !active;
  if (enabling) {
    const auto = Number(item.auto_disabled) === 1;
    const ok = await confirmDialog({
      title: auto ? '启用并恢复令牌？' : '启用令牌？',
      message: auto
        ? `「${name}」此前因预算达到上限被自动停用；启用后将恢复调用并清除「自动停用」标记；请确认该员工当前预算充足，否则调用可能继续被预算策略拦截`
        : `启用后，持有「${name}」密钥的客户端即可继续调用 API`,
      confirmText: auto ? '启用并恢复' : '启用令牌',
      icon: 'power',
    });
    if (!ok || !alive) return;
    await api(`/api/admin/tokens/${id}`, { method: 'PATCH', body: { status: 1 } });
    toast(`已启用令牌「${name}」`, 'success');
  } else {
    const ok = await confirmDialog({
      title: '停用令牌？',
      message: `停用「${name}」后，使用该密钥的调用会立即被拒绝；已产生的用量与账单会保留，可随时重新启用；\n\n停用不会删除密钥本身`,
      confirmText: '停用令牌',
      danger: true,
      icon: 'power',
    });
    if (!ok || !alive) return;
    await api(`/api/admin/tokens/${id}`, { method: 'PATCH', body: { status: 2 } });
    toast(`已停用令牌「${name}」`, 'success');
  }
  await load({ silent: true });
}

async function deleteToken(item) {
  const name = item.name || '该令牌';
  if (item.has_usage === true) {
    toast('该令牌已有用量记录，请改为停用', 'warning');
    return;
  }
  if (item.has_usage !== false) {
    toast('暂无法确认该令牌是否已有用量记录，请刷新后重试', 'warning');
    return;
  }
  const ok = await confirmDialog({
    title: '删除令牌？',
    message: `将永久删除令牌「${name}」；仅当该令牌没有任何用量记录时才可删除；若已有用量，请改为停用；\n\n此操作无法撤销，使用该密钥的客户端将立即失效`,
    confirmText: '删除令牌',
    danger: true,
    icon: 'trash',
  });
  if (!ok || !alive) return;
  try {
    await api(`/api/admin/tokens/${Number(item.id)}`, { method: 'DELETE' });
    toast(`已删除令牌「${name}」`, 'success');
  } catch (err) {
    if (err && err.status === 409) {
      toast((err && err.message) || '该令牌已有用量记录，请改为停用', 'error');
      return;
    }
    throw err;
  }
  await load({ silent: true });
}

async function runRowAction(action, item) {
  if (!alive || !item || !state) return;
  if (action === 'edit') { openTokenForm(item); return; }
  if (action === 'reveal') { return; }
  const key = `${action}:${item.id}`;
  if (state.busy.has(key)) return;
  state.busy.add(key);
  try {
    if (action === 'rotate') await rotateToken(item);
    else if (action === 'toggle') await toggleToken(item);
    else if (action === 'delete') await deleteToken(item);
  } catch (err) {
    if (alive) toast((err && err.message) || '操作失败，请稍后重试', 'error');
  } finally {
    if (state) state.busy.delete(key);
  }
}

/* --------------------------------------------------------------------------
 * Create / edit modal
 * ------------------------------------------------------------------------ */
function openTokenForm(item = null) {
  if (!alive || !state) return;
  const isEdit = !!item;
  const emps = state.employees.slice();
  const presetEmp = !isEdit ? String(state.filters.employee_id || '') : '';
  if (presetEmp && !emps.some((e) => String(e.id) === presetEmp)) {
    emps.push({ id: presetEmp, username: `#${presetEmp}`, display_name: `员工 #${presetEmp}` });
  }
  const empOptions = emps.map((e) => {
    const name = e.display_name || e.username || `员工 #${e.id}`;
    const uname = e.username || '';
    const label = uname && uname !== name ? `${name}（@${uname}）` : name;
    return `<option value="${esc(String(e.id))}"${presetEmp === String(e.id) ? ' selected' : ''}>${esc(label)}</option>`;
  }).join('');

  // Enabled catalogue models come from state.models (GET /tokens → meta.models, backed by models table).
  // Existing limits that are no longer in the enabled catalogue are kept as grey "已停用" chips so
  // editing a token never silently drops an old restriction.
  const enabledModels = (state.models || []).filter((m) => typeof m === 'string' && m);
  const enabledSet = new Set(enabledModels);
  const currentLimits = isEdit ? splitList(item.model_limits) : [];
  const legacyModels = currentLimits.filter((m) => !enabledSet.has(m));
  const modelList = [...enabledModels, ...legacyModels.filter((m) => !enabledModels.includes(m))];
  const limitsEnabled = isEdit ? Number(item.model_limits_enabled) === 1 : enabledModels.length > 0;
  const checkedSet = new Set(isEdit ? currentLimits : enabledModels);
  const modelChips = modelList.map((m) => {
    const legacy = !enabledSet.has(m);
    const checked = checkedSet.has(m);
    return `<label class="tok-chip${checked ? ' is-checked' : ''}${legacy ? ' is-legacy' : ''}" title="${legacy ? '该模型已停用或不在当前可用目录中，保留勾选可维持原有访问限制' : esc(m)}"><input type="checkbox" name="model_limit" value="${esc(m)}"${checked ? ' checked' : ''}><span class="tok-chip-name mono">${esc(m)}</span>${legacy ? '<span class="tok-chip-tag">已停用</span>' : ''}<span class="tok-chip-check" aria-hidden="true">${icon('check', 12)}</span></label>`;
  }).join('');
  const modelEmpty = !enabledModels.length
    ? `<div class="tok-model-empty">${icon('info', 15)}<span>当前没有可用模型，请前往模型管理创建</span><a class="btn-link tok-model-link" href="#/models" data-tok-models-link>前往模型管理 ${icon('arrow-right', 13)}</a></div>`
    : '';

  const expiryValue = isEdit ? tsToLocalLabel(item.expires_at) : '';
  const expiryExpired = isEdit && isExpired(item.expires_at);
  const allowIps = isEdit ? (item.allow_ips || '') : '';
  const expiryCtl = { open: false, commit: () => true };

  const body = `
    <div class="adm-form-error" role="alert" hidden></div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">基础信息</div>
      <div class="adm-form-grid">
        ${isEdit ? '' : `
        <div class="field">
          <label class="field-label" for="tok-employee">所属员工 <span class="req">*</span></label>
          <select id="tok-employee" name="user_id" data-field="user_id" class="select" aria-describedby="tok-employee-hint">
            <option value="">请选择员工…</option>${empOptions}
          </select>
          <p class="field-hint" id="tok-employee-hint">令牌归属于该员工，消耗计入其每日预算；创建后不可更换所属员工</p>
          <p class="field-error" data-error-for="user_id" role="alert"></p>
        </div>`}
        <div class="field">
          <label class="field-label" for="tok-name">令牌名称 <span class="req">*</span></label>
          <input id="tok-name" name="name" data-field="name" class="input" type="text" value="${esc(isEdit ? (item.name || '') : '')}" placeholder="例如 user01 主密钥" maxlength="64" autocomplete="off">
          <p class="field-error" data-error-for="name" role="alert"></p>
        </div>
        <div class="field span-2 tok-expiry-field">
          <label class="field-label" for="tok-expires">过期时间</label>
          <div class="tok-expiry-row">
            <input id="tok-expires" name="expires_at" data-field="expires_at" class="input tok-expiry-input" type="text" autocomplete="off" spellcheck="false" placeholder="例如 2026-12-31 23:59" value="${esc(expiryValue)}" aria-describedby="tok-expires-hint tok-expires-error">
            <button type="button" class="btn btn-outline tok-expiry-btn" id="tok-expiry-trigger" data-tok-action="toggle-expiry" aria-expanded="false" aria-controls="tok-expiry-panel">${icon('calendar', 15)}<span>选择</span></button>
          </div>
          <p class="field-hint" id="tok-expires-hint">本地时间，24 小时制；留空表示永不过期${expiryExpired ? '；当前有效期已过，令牌目前无法调用，请更新为未来时间或清空' : ''}</p>
          <p class="field-error" id="tok-expires-error" data-error-for="expires_at" role="alert"></p>
          <div id="tok-expiry-mount"></div>
        </div>
      </div>
    </div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">访问控制</div>
      <div class="field">
        <label class="field-label" for="tok-allow-ips">IP 白名单</label>
        <textarea id="tok-allow-ips" name="allow_ips" data-field="allow_ips" class="textarea adm-textarea-sm" rows="2" placeholder="留空表示不限制来源，例如 192.168.0.0/16, 10.0.0.5" spellcheck="false">${esc(allowIps)}</textarea>
        <p class="field-hint">支持单个 IP 或 CIDR，多个用逗号或换行分隔；留空表示不限制来源；生产环境建议配置公司网段</p>
        <p class="field-error" data-error-for="allow_ips" role="alert"></p>
      </div>
      <div class="field">
        <div class="adm-switch-row">
          <div>
            <div class="field-label" id="tok-models-label">限制可用模型</div>
            <p class="field-hint">关闭后该令牌可调用所有已上架模型；开启后仅可使用下方勾选的模型</p>
          </div>
          <label class="switch" title="限制可用模型">
            <input type="checkbox" id="tok-limits-enabled" name="model_limits_enabled"${limitsEnabled ? ' checked' : ''} aria-labelledby="tok-models-label">
            <span class="sr-only">限制可用模型</span>
          </label>
        </div>
        <div id="tok-model-wrap" class="tok-models-wrap"${limitsEnabled ? '' : ' hidden'}>
          <div class="tok-models-box" data-field="model_limits">
            ${modelEmpty}
            <div class="tok-models-head">
              <span class="tok-models-summary">已选 <b id="tok-selected-count">${checkedSet.size}</b> / ${modelList.length} 个模型</span>
              <div class="tok-models-actions">
                <button type="button" class="btn-link tok-mini" data-tok-models="all"${modelList.length ? '' : ' disabled'}>全选</button>
                <span class="tok-models-sep" aria-hidden="true">·</span>
                <button type="button" class="btn-link tok-mini" data-tok-models="none"${modelList.length ? '' : ' disabled'}>清空</button>
              </div>
            </div>
            ${modelList.length ? `<div class="tok-chips" role="group" aria-label="选择允许的模型">${modelChips}</div>` : ''}
          </div>
          <p class="field-hint tok-models-hint">模型列表来自模型管理；新建模型后，默认全模型令牌会自动包含</p>
        </div>
        <p class="field-error" data-error-for="model_limits" role="alert"></p>
      </div>
    </div>`;

  mountFormModal({
    title: isEdit ? `编辑令牌 · ${item.name || ''}` : '新建 API 令牌',
    subtitle: isEdit ? '修改名称、来源 IP、可用模型与有效期；不会改变密钥本身' : '创建后完整密钥仅展示一次，请确认所属员工与访问范围',
    size: 'lg',
    body,
    submitText: isEdit ? '保存修改' : '创建令牌',
    initialFocus: isEdit ? '#tok-name' : '#tok-employee',
    onReady: ({ form, handle }) => {
      /* ----- models chips: select all / clear / legacy disabled chips ----- */
      const sw = form.querySelector('#tok-limits-enabled');
      const wrap = form.querySelector('#tok-model-wrap');
      const countEl = form.querySelector('#tok-selected-count');
      const syncWrap = () => { if (wrap && sw) wrap.hidden = !sw.checked; };
      sw?.addEventListener('change', syncWrap);
      syncWrap();
      const updateChips = () => {
        const boxes = Array.from(form.querySelectorAll('input[name="model_limit"]'));
        boxes.forEach((cb) => { const chip = cb.closest('.tok-chip'); if (chip) chip.classList.toggle('is-checked', cb.checked); });
        if (countEl) countEl.textContent = String(boxes.filter((cb) => cb.checked).length);
      };
      form.addEventListener('change', (ev) => {
        const t = ev.target;
        if (t instanceof Element && t.matches('input[name="model_limit"]')) updateChips();
      });

      /* ----- expiry picker: in-flow panel mounted only while open ----- */
      const expiryInput = form.querySelector('#tok-expires');
      const trigger = form.querySelector('#tok-expiry-trigger');
      const mount = form.querySelector('#tok-expiry-mount');
      let panel = null;
      let dateEl = null;
      let timeEl = null;
      let previewEl = null;
      let panelErr = null;
      let panelOpen = false;

      const clearPanelError = () => { if (panelErr) { panelErr.textContent = ''; panelErr.hidden = true; } };
      const setPanelError = (msg) => { if (panelErr) { panelErr.textContent = msg || ''; panelErr.hidden = !msg; } };
      const updatePreview = () => {
        if (!previewEl || !dateEl || !timeEl) return;
        const d = dateEl.value || '';
        const t = timeEl.value || '';
        if (d && t) { previewEl.textContent = `将设置为 ${d} ${t}`; previewEl.classList.remove('is-empty'); }
        else { previewEl.textContent = '请选择日期和时间'; previewEl.classList.add('is-empty'); }
      };
      const onWinKey = (ev) => {
        if (!panel || !document.body.contains(panel)) { window.removeEventListener('keydown', onWinKey, true); return; }
        if (!panelOpen) return;
        if (ev.key === 'Escape') {
          ev.preventDefault();
          ev.stopImmediatePropagation();
          closePanel({ focus: true });
        }
      };
      const onDocDown = (ev) => {
        if (!panel || !document.body.contains(panel)) { document.removeEventListener('pointerdown', onDocDown, true); return; }
        if (!panelOpen) return;
        const t = ev.target;
        if (t instanceof Node && (panel.contains(t) || (trigger && trigger.contains(t)))) return;
        closePanel({ focus: false });
      };
      const panelMarkup = () => `<div class="dt-panel" id="tok-expiry-panel" role="group" aria-label="选择过期时间">
          <div class="dt-panel-head"><span class="dt-panel-title">${icon('calendar', 14)}<span>选择过期时间</span></span><span class="dt-panel-tz">本地时间 · 24 小时制</span></div>
          <div class="dt-panel-fields">
            <label class="dt-field"><span>日期</span><input type="date" class="input dt-date" name="expiry_date" data-field="expires_at" aria-label="过期日期"></label>
            <label class="dt-field"><span>时间</span><input type="time" class="input dt-time" name="expiry_time" data-field="expires_at" aria-label="过期时间（24 小时制）" step="60"></label>
          </div>
          <div class="dt-quick" role="group" aria-label="快捷设置">
            <button type="button" class="dt-quick-btn" data-tok-quick="7d">7 天后</button>
            <button type="button" class="dt-quick-btn" data-tok-quick="30d">30 天后</button>
            <button type="button" class="dt-quick-btn" data-tok-quick="90d">90 天后</button>
            <button type="button" class="dt-quick-btn" data-tok-quick="1y">1 年后</button>
            <button type="button" class="dt-quick-btn dt-quick-clear" data-tok-quick="never">永不过期</button>
          </div>
          <p class="dt-preview is-empty" id="tok-expiry-preview" aria-live="polite"></p>
          <p class="field-error dt-error" id="tok-expiry-panel-error" role="alert" hidden></p>
          <div class="dt-panel-actions">
            <button type="button" class="btn btn-ghost btn-sm" data-tok-action="cancel-expiry">取消</button>
            <button type="button" class="btn btn-primary btn-sm" data-tok-action="apply-expiry">确定</button>
          </div>
        </div>`;

      const closePanel = ({ focus = true, toInput = false } = {}) => {
        if (!panelOpen) return;
        panelOpen = false;
        expiryCtl.open = false;
        window.removeEventListener('keydown', onWinKey, true);
        document.removeEventListener('pointerdown', onDocDown, true);
        if (panel) { panel.remove(); }
        panel = null; dateEl = null; timeEl = null; previewEl = null; panelErr = null;
        if (trigger) trigger.setAttribute('aria-expanded', 'false');
        if (focus) { try { (toInput ? expiryInput : trigger)?.focus({ preventScroll: false }); } catch { /* noop */ } }
      };

      const openPanel = () => {
        if (panelOpen || !mount) return;
        const base = expiryPanelDate(expiryInput ? expiryInput.value : '');
        mount.innerHTML = panelMarkup();
        panel = mount.firstElementChild;
        dateEl = panel.querySelector('.dt-date');
        timeEl = panel.querySelector('.dt-time');
        previewEl = panel.querySelector('#tok-expiry-preview');
        panelErr = panel.querySelector('#tok-expiry-panel-error');
        dateEl.value = `${base.getFullYear()}-${pad2(base.getMonth() + 1)}-${pad2(base.getDate())}`;
        timeEl.value = `${pad2(base.getHours())}:${pad2(base.getMinutes())}`;
        const onEdit = () => { clearPanelError(); updatePreview(); };
        dateEl.addEventListener('input', onEdit);
        dateEl.addEventListener('change', onEdit);
        timeEl.addEventListener('input', onEdit);
        timeEl.addEventListener('change', onEdit);
        updatePreview();
        panelOpen = true;
        expiryCtl.open = true;
        if (trigger) trigger.setAttribute('aria-expanded', 'true');
        window.addEventListener('keydown', onWinKey, true);
        document.addEventListener('pointerdown', onDocDown, true);
        try { dateEl.focus({ preventScroll: false }); } catch { /* noop */ }
        try { panel.scrollIntoView({ block: 'nearest' }); } catch { /* noop */ }
      };

      const applyPanel = () => {
        if (!panelOpen || !dateEl || !timeEl) return true;
        const d = dateEl.value || '';
        const t = timeEl.value || '';
        if (!d || !t) { setPanelError('请选择日期和时间'); return false; }
        const combined = `${d} ${t}`;
        const parsed = parseLocalLabel(combined, { requireFuture: true });
        if (!parsed.ok) { setPanelError(parsed.error); return false; }
        if (expiryInput) {
          expiryInput.value = combined;
          expiryInput.classList.remove('is-invalid');
          const errEl = form.querySelector('#tok-expires-error');
          if (errEl) errEl.textContent = '';
          const box = form.querySelector('.adm-form-error');
          if (box && !box.hidden) { box.hidden = true; box.textContent = ''; }
        }
        closePanel({ focus: true, toInput: true });
        return true;
      };
      expiryCtl.commit = () => applyPanel();

      const handleQuick = (kind) => {
        if (!panelOpen) return;
        if (kind === 'never') {
          if (expiryInput) {
            expiryInput.value = '';
            expiryInput.classList.remove('is-invalid');
            const errEl = form.querySelector('#tok-expires-error');
            if (errEl) errEl.textContent = '';
            const box = form.querySelector('.adm-form-error');
            if (box && !box.hidden) { box.hidden = true; box.textContent = ''; }
          }
          closePanel({ focus: true, toInput: true });
          return;
        }
        const d = quickExpiryDate(kind);
        if (dateEl) dateEl.value = `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
        if (timeEl) timeEl.value = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
        clearPanelError();
        updatePreview();
        try { dateEl?.focus({ preventScroll: true }); } catch { /* noop */ }
      };

      form.addEventListener('click', (ev) => {
        const target = ev.target instanceof Element ? ev.target : null;
        if (!target) return;
        const link = target.closest('[data-tok-models-link]');
        if (link) {
          // Close the modal first so the models route is not covered by the dialog.
          try { handle.close(); } catch { /* noop */ }
          return;
        }
        const quickBtn = target.closest('[data-tok-models]');
        if (quickBtn && form.contains(quickBtn)) {
          ev.preventDefault();
          const mode = quickBtn.getAttribute('data-tok-models');
          form.querySelectorAll('input[name="model_limit"]').forEach((cb) => { cb.checked = mode === 'all'; });
          updateChips();
          return;
        }
        const act = target.closest('[data-tok-action]');
        if (act && form.contains(act)) {
          const action = act.getAttribute('data-tok-action');
          if (action === 'toggle-expiry') { ev.preventDefault(); if (panelOpen) closePanel({ focus: true }); else openPanel(); }
          else if (action === 'cancel-expiry') { ev.preventDefault(); closePanel({ focus: true }); }
          else if (action === 'apply-expiry') { ev.preventDefault(); applyPanel(); }
          return;
        }
        const quick = target.closest('[data-tok-quick]');
        if (quick && form.contains(quick)) {
          ev.preventDefault();
          handleQuick(quick.getAttribute('data-tok-quick'));
        }
      });

      expiryInput?.addEventListener('input', () => {
        if (panelOpen) closePanel({ focus: false });
      });
    },
    onSubmit: async ({ form, handle }) => {
      if (expiryCtl.open) {
        const committed = expiryCtl.commit();
        if (!committed) return;
      }
      const errors = {};
      const name = readField(form, 'name').trim();
      const allowIpsVal = readField(form, 'allow_ips').trim();
      const enabled = !!readField(form, 'model_limits_enabled');
      const limits = Array.from(form.querySelectorAll('input[name="model_limit"]:checked')).map((el) => el.value);
      const userId = readField(form, 'user_id');
      const expiryRaw = readField(form, 'expires_at').trim();
      if (!name) errors.name = '请输入令牌名称';
      else if (name.length > 64) errors.name = '令牌名称不能超过 64 个字符';
      if (!isEdit) {
        if (!userId) errors.user_id = '请选择所属员工';
        else if (!emps.some((e) => String(e.id) === String(userId))) errors.user_id = '所选员工不存在，请刷新后重试';
      }
      if (allowIpsVal.length > 1000) errors.allow_ips = 'IP 白名单内容过长（最多 1000 字符）';
      if (enabled && !limits.length) errors.model_limits = '已开启模型限制，请至少勾选一个模型；或关闭模型限制';
      let expiresAt = 0;
      const expiry = parseLocalLabel(expiryRaw, { requireFuture: true });
      if (!expiry.ok) errors.expires_at = expiry.error;
      else expiresAt = expiry.seconds || 0;
      if (Object.keys(errors).length) {
        const err = new Error('请检查表单中标红的字段');
        err.fieldErrors = errors;
        throw err;
      }
      if (!isEdit) {
        const payload = {
          user_id: Number(userId),
          name,
          allow_ips: allowIpsVal,
          model_limits_enabled: enabled,
          model_limits: limits.join(','),
          expires_at: expiresAt,
        };
        const resp = await api('/api/admin/tokens', { method: 'POST', body: payload });
        handle.close();
        const key = resp && resp.key ? String(resp.key) : (resp && resp.token && resp.token.key ? String(resp.token.key) : '');
        toast((resp && resp.message) || '令牌已创建，请妥善保存完整密钥', 'success');
        await load({ silent: true });
        if (key && alive) {
          const tok = (resp && resp.token) || {};
          openKeyModal({
            title: '令牌已创建 · 保存完整密钥',
            subtitle: `${tok.name || name} · ${tok.employee_name || ''}`,
            key,
            tokenName: tok.name || name,
            note: '完整密钥仅展示一次，请立即复制保存；之后可在列表中点击掩码查看并复制（会写入审计日志）',
          });
        }
      } else {
        const payload = {
          name,
          allow_ips: allowIpsVal,
          model_limits_enabled: enabled,
          model_limits: limits.join(','),
          expires_at: expiresAt,
        };
        const resp = await api(`/api/admin/tokens/${Number(item.id)}`, { method: 'PATCH', body: payload });
        handle.close();
        toast((resp && resp.message) || '令牌已更新', 'success');
        await load({ silent: true });
      }
    },
  });
}

/* --------------------------------------------------------------------------
 * Events
 * ------------------------------------------------------------------------ */
const onSearchDebounced = debounce(() => {
  if (!alive || !state) return;
  const input = $('#adm-tok-q');
  state.filters.q = input ? input.value.trim() : '';
  load();
}, 280);

function syncClearButton() {
  const input = $('#adm-tok-q');
  const clear = root ? root.querySelector('[data-action="clear-q"]') : null;
  if (clear && input) clear.hidden = !input.value;
}

function resetFilters() {
  state.filters = { employee_id: '', status: 'all', q: '' };
  const q = $('#adm-tok-q');
  if (q) q.value = '';
  onSearchDebounced.cancel();
  const status = $('#adm-tok-status');
  if (status) status.value = 'all';
  syncEmployeeOptions();
  syncClearButton();
  load();
}

function onRootClick(event) {
  if (!alive || !root) return;
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
  const actionEl = target.closest('[data-action]');
  if (!actionEl || !root.contains(actionEl)) return;
  const action = actionEl.dataset.action;

  if (action === 'add-token') { event.preventDefault(); openTokenForm(null); return; }
  if (action === 'refresh') { event.preventDefault(); load(); return; }
  if (action === 'retry') { event.preventDefault(); load(); return; }
  if (action === 'reset-filters') { event.preventDefault(); resetFilters(); return; }
  if (action === 'clear-q') {
    event.preventDefault();
    const input = $('#adm-tok-q');
    if (input) { input.value = ''; input.focus(); }
    state.filters.q = '';
    onSearchDebounced.cancel();
    syncClearButton();
    load();
    return;
  }
  if (action === 'reveal') {
    event.preventDefault();
    const item = state.items.find((it) => Number(it.id) === Number(actionEl.dataset.id));
    if (item) revealToken(item, actionEl);
    return;
  }
  if (action === 'edit') {
    event.preventDefault();
    const item = state.items.find((it) => Number(it.id) === Number(actionEl.dataset.id));
    if (item) runRowAction('edit', item);
    return;
  }
  if (action === 'menu') {
    event.preventDefault();
    const item = state.items.find((it) => Number(it.id) === Number(actionEl.dataset.id));
    if (!item) return;
    if (menuCtx && menuCtx.anchor === actionEl) { closeRowMenu(); return; }
    const active = Number(item.status) === 1;
    const auto = Number(item.auto_disabled) === 1;
    const hasUsage = item.has_usage === true;
    const canDelete = item.has_usage === false;
    const deleteHint = hasUsage
      ? '已有用量记录，请改为停用'
      : (item.has_usage !== false ? '暂无法确认是否已有用量记录，请刷新后重试' : '');
    const items = [
      { action: 'edit', icon: 'edit', label: '编辑令牌' },
      { action: 'rotate', icon: 'rotate', label: '轮换密钥' },
      { action: 'toggle', icon: 'power', label: active ? '停用令牌' : (auto ? '启用并恢复令牌' : '启用令牌'), danger: active },
      { divider: true },
      { action: 'delete', icon: 'trash', label: '删除令牌', danger: true, locked: !canDelete, disabledHint: deleteHint },
    ];
    openRowMenu(actionEl, items, (picked) => { runRowAction(picked, item); });
  }
}

function onRootInput(event) {
  if (!alive || !root) return;
  const target = event.target;
  if (target instanceof Element && target.id === 'adm-tok-q') {
    syncClearButton();
    onSearchDebounced();
  }
}

function onRootChange(event) {
  if (!alive || !root || !state) return;
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (target.id === 'adm-tok-employee') {
    state.filters.employee_id = target.value || '';
    load();
  } else if (target.id === 'adm-tok-status') {
    state.filters.status = target.value || 'all';
    load();
  }
}

function onRootKeydown(event) {
  if (!alive || !root) return;
  const target = event.target;
  if (target instanceof Element && target.id === 'adm-tok-q' && event.key === 'Enter') {
    event.preventDefault();
    onSearchDebounced.cancel();
    state.filters.q = target.value.trim();
    load();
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
  root.addEventListener('click', onRootClick);
  root.addEventListener('input', onRootInput);
  root.addEventListener('change', onRootChange);
  root.addEventListener('keydown', onRootKeydown);
  renderStats();
  renderList();
  updateChrome();
  await load();
}

export function destroy() {
  alive = false;
  loadSeq += 1;
  onSearchDebounced.cancel();
  closeRowMenu();
  if (state) state.busy.clear();
  try { closeAllModals(); } catch { /* noop */ }
  if (root) {
    root.removeEventListener('click', onRootClick);
    root.removeEventListener('input', onRootInput);
    root.removeEventListener('change', onRootChange);
    root.removeEventListener('keydown', onRootKeydown);
  }
  root = null;
  state = null;
  ctxRef = null;
}
