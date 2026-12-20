/* ==========================================================================
 * MyAPI Admin · employees.js
 * 员工与额度：列表 / 筛选 / 新增（可选首个 API Key）/ 编辑 / 重置密码 /
 * 重置今日额度 / 启用停用 / 删除 / 用量抽屉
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
  formatPercent,
  formatNumber,
  relativeTime,
  formatDateTime,
  renderAvatar,
  copyText,
  budgetStatusMeta,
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
    total: 0,
    loaded: false,
    loading: true,
    error: '',
    filters: { q: '', status: 'all' },
    defaultBudget: null,
    busy: new Set(),
  };
}

/* --------------------------------------------------------------------------
 * Small shared render helpers (kept local so the module stays self-contained)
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

function emptyStateHtml({ iconName = 'users', title, desc, action = '' }) {
  return `<div class="state adm-empty">
    <span class="state-icon">${icon(iconName, 22)}</span>
    <div class="state-title">${esc(title)}</div>
    <p class="state-desc">${esc(desc)}</p>
    ${action ? `<div class="state-actions">${action}</div>` : ''}
  </div>`;
}

function errorStateHtml(message) {
  return `<div class="state is-error adm-empty" role="alert">
    <span class="state-icon">${icon('alert', 22)}</span>
    <div class="state-title">员工列表加载失败</div>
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
      if (!first && input.focus) first = input;
    });
  });
  if (first) {
    try { first.focus({ preventScroll: false }); } catch { /* noop */ }
    try { first.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch { /* noop */ }
  }
}

function mountFormModal({ title, subtitle = '', size = 'md', body, submitText = '保存', cancelText = '取消', onSubmit, onReady, initialFocus = null, danger = false }) {
  const formId = `adm-emp-form-${++formSeq}`;
  const handle = openModal({
    title,
    subtitle,
    size,
    initialFocus,
    content: `<form class="adm-form" id="${formId}" novalidate>${body}</form>`,
    footer: `<button type="button" class="btn btn-ghost" data-modal-close>${esc(cancelText)}</button>
      <button type="submit" form="${formId}" class="btn ${danger ? 'btn-danger-solid' : 'btn-primary'}" data-form-submit>${esc(submitText)}</button>`,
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
      if (err && err.fieldErrors) {
        applyFieldErrors(form, err.fieldErrors);
        return;
      }
      setError(err && err.message ? err.message : '操作失败，请稍后重试');
    } finally {
      if (submitBtn.isConnected) {
        submitBtn.disabled = false;
        submitBtn.innerHTML = original;
      }
    }
  });
  if (onReady) onReady({ form, handle, submitBtn, setError });
  return { handle, form, submitBtn, setError };
}

function readField(form, name) {
  const el = form.querySelector(`[name="${name}"]`);
  if (!el) return '';
  if (el.type === 'checkbox') return el.checked;
  return el.value === null || el.value === undefined ? '' : String(el.value);
}

/* --------------------------------------------------------------------------
 * Row dropdown menu (position: fixed; Esc / outside click / scroll closes)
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
 * Key reveal modal (one-time plaintext key)
 * ------------------------------------------------------------------------ */
function openKeyModal({ title, subtitle, key, tokenName = '', note = '' }) {
  const handle = openModal({
    title,
    subtitle,
    size: 'md',
    dismissible: false,
    closeOnEsc: true,
    content: `<div class="adm-secret-wrap">
      <div class="adm-notice is-warning">${icon('alert', 16)}<div>${esc(note)}</div></div>
      <div class="adm-secret">
        <div class="adm-secret-top">
          <span class="adm-secret-label">${icon('key', 13)} API Key${tokenName ? ` · ${esc(tokenName)}` : ''}</span>
          <span class="badge badge-blue">仅本次展示</span>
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
 * Page shell & rendering
 * ------------------------------------------------------------------------ */
function shellHtml() {
  return `<div class="adm-page adm-employees">
    <header class="adm-head">
      <div class="adm-head-main">
        <h1 class="adm-title">员工与额度</h1>
        <p class="adm-sub">管理员工账号、每日预算与访问权限</p>
      </div>
      <div class="adm-actions">
        <button type="button" class="icon-btn bare adm-refresh" data-action="refresh" aria-label="刷新员工列表" title="刷新列表">${icon('refresh', 18)}</button>
        <button type="button" class="btn btn-primary" data-action="add-employee">${icon('plus', 16)}<span>新增员工</span></button>
      </div>
    </header>
    <section class="adm-stats" id="adm-emp-stats" aria-label="员工概览"></section>
    <section class="adm-toolbar" aria-label="筛选员工">
      <div class="search-field">
        ${icon('search', 16)}
        <input id="adm-emp-q" class="input" type="search" placeholder="搜索姓名、用户名或邮箱…" aria-label="搜索员工" autocomplete="off" maxlength="80" spellcheck="false">
        <button type="button" class="search-clear" data-action="clear-q" aria-label="清除搜索" title="清除搜索" hidden>${icon('close', 13)}</button>
      </div>
      <label class="adm-filter">
        <span class="adm-filter-label">状态</span>
        <select id="adm-emp-status" class="select" aria-label="按状态筛选">
          <option value="all">全部状态</option>
          <option value="1">启用</option>
          <option value="2">停用</option>
        </select>
      </label>
      <span class="adm-toolbar-spacer"></span>
      <span class="adm-toolbar-meta" id="adm-emp-count" aria-live="polite"></span>
    </section>
    <section class="adm-card adm-table-card" id="adm-emp-card" aria-label="员工列表">
      <div id="adm-emp-list"></div>
    </section>
  </div>`;
}

function renderStats() {
  const box = $('#adm-emp-stats');
  if (!box) return;
  if (!state.loaded) {
    if (state.loading) {
      box.hidden = false;
      box.innerHTML = statsSkeleton();
    } else {
      box.hidden = true;
      box.innerHTML = '';
    }
    return;
  }
  box.hidden = false;
  const items = state.items;
  const active = items.filter((it) => Number(it.status) === 1).length;
  const today = items.reduce((sum, it) => sum + num(it.today_spend), 0);
  const todayCalls = items.reduce((sum, it) => sum + num(it.today_calls), 0);
  const month = items.reduce((sum, it) => sum + num(it.month_spend), 0);
  const monthCalls = items.reduce((sum, it) => sum + num(it.month_calls), 0);
  const warning = items.filter((it) => it.budget_status === 'warning').length;
  const over = items.filter((it) => it.budget_status === 'over').length;
  const alerts = warning + over;
  box.innerHTML = `
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">员工 · 当前筛选</span><span class="adm-stat-ico is-blue">${icon('users', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatNumber(items.length))}<span class="adm-stat-unit">人</span></div>
      <div class="adm-stat-sub"><span class="adm-dot-text is-success">${active} 人启用</span>${items.length - active > 0 ? ` · ${items.length - active} 人停用` : ''}</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">今日消费合计</span><span class="adm-stat-ico is-mint">${icon('coins', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatMoney(today))}</div>
      <div class="adm-stat-sub">今日调用 ${esc(formatNumber(todayCalls))} 次 · 实时统计</div>
    </div>
    <div class="adm-stat${alerts > 0 ? ' is-warn' : ''}">
      <div class="adm-stat-head"><span class="adm-stat-label">预算预警</span><span class="adm-stat-ico ${alerts > 0 ? 'is-amber' : 'is-muted'}">${icon('alert', 16)}</span></div>
      <div class="adm-stat-val${alerts > 0 ? ' is-warning-text' : ''}">${esc(formatNumber(alerts))}<span class="adm-stat-unit">人</span></div>
      <div class="adm-stat-sub">${warning} 人接近上限（≥80%） · ${over} 人已超限${alerts === 0 ? ' · 预算充足' : ''}</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">本月消费合计</span><span class="adm-stat-ico is-violet">${icon('trend-up', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatMoney(month))}</div>
      <div class="adm-stat-sub">本月调用 ${esc(formatNumber(monthCalls))} 次 · 自 1 日起</div>
    </div>`;
}

function budgetCell(item) {
  const limit = num(item.daily_limit);
  const spent = num(item.today_spend);
  const status = String(item.budget_status || '');
  const meta = budgetStatusMeta(status);
  if (status === 'no_budget' || limit <= 0) {
    return `<div class="adm-budget" title="未设置有效日预算（${esc(meta.label)}）">
      <div class="adm-budget-line"><span class="adm-budget-val">${esc(formatMoney(spent))}</span><span class="adm-budget-total">未设预算</span></div>
      <div class="adm-progress tone-muted" role="presentation"><i style="width:0%"></i></div>
    </div>`;
  }
  const pct = Math.max(0, num(item.budget_pct));
  const width = Math.min(100, pct);
  const tone = status === 'over' ? 'danger' : status === 'warning' ? 'warning' : status === 'disabled' ? 'muted' : 'normal';
  const pctText = `${formatPercent(pct, pct >= 100 ? 0 : 1)}`;
  const stateLabel = status === 'over' ? '已超限' : status === 'warning' ? '接近上限' : '正常';
  return `<div class="adm-budget" title="今日已用 ${esc(formatMoney(spent))} / 日预算 ${esc(formatMoney(limit))} · ${esc(stateLabel)}">
    <div class="adm-budget-line">
      <span class="adm-budget-val">${esc(formatMoney(spent))}</span><span class="adm-budget-sep">/</span><span class="adm-budget-total">${esc(formatMoney(limit))}</span>
      <span class="adm-budget-pct tone-${tone}">${esc(pctText)}</span>
    </div>
    <div class="adm-progress tone-${tone}" role="progressbar" aria-label="今日预算使用进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(Math.min(100, pct))}"><i style="width:${width > 0 ? Math.max(width, 2).toFixed(1) : 0}%"></i></div>
  </div>`;
}

function tokenCell(item) {
  const total = num(item.token_count);
  const active = num(item.active_token_count);
  if (total <= 0) return '<span class="muted-2">—</span>';
  return `<span class="adm-ratio" title="启用 ${active} 个 / 共 ${total} 个令牌"><b>${active}</b><span>/</span>${total}</span>`;
}

function rowHtml(item) {
  const id = Number(item.id);
  const name = item.display_name || item.username || '未命名员工';
  const active = Number(item.status) === 1;
  const isSelf = ctxRef && ctxRef.user && Number(ctxRef.user.id) === id;
  const isAdmin = Number(item.role) >= 100;
  const limit = num(item.daily_limit);
  return `<tr data-id="${id}" class="${active ? '' : 'is-off'}">
    <td>
      <button type="button" class="adm-user adm-user-btn" data-action="usage" data-id="${id}" title="查看 ${esc(name)} 的用量详情" aria-label="查看 ${esc(name)} 的用量详情">
        ${renderAvatar(name, { size: 36 })}
        <span class="adm-user-meta">
          <span class="adm-user-name"><span class="adm-name-text">${esc(name)}</span>${isAdmin ? '<span class="badge badge-blue badge-sm">管理员</span>' : ''}${isSelf ? '<span class="badge badge-blue badge-sm">当前账号</span>' : ''}</span>
          <span class="adm-user-sub">@${esc(item.username || '')}${item.email ? ` · ${esc(item.email)}` : ''}</span>
        </span>
      </button>
    </td>
    <td>${active
      ? '<span class="badge badge-success"><span class="dot"></span>启用</span>'
      : '<span class="badge badge-neutral"><span class="dot"></span>停用</span>'}</td>
    <td class="num">${limit > 0 ? esc(formatMoney(limit)) : '<span class="muted-2">未设预算</span>'}</td>
    <td>${budgetCell(item)}</td>
    <td class="num cell-strong">${esc(formatMoney(item.month_spend))}</td>
    <td class="num"><span class="adm-two-line"><b>${esc(formatNumber(item.month_calls))}</b><small>今日 ${esc(formatNumber(item.today_calls))}</small></span></td>
    <td class="num">${tokenCell(item)}</td>
    <td class="adm-col-hide"><span class="adm-relative" title="${esc(formatDateTime(item.last_active_at))}">${esc(relativeTime(item.last_active_at, '从未'))}</span></td>
    <td class="col-actions">
      <div class="adm-acts">
        <button type="button" class="icon-btn sm bare adm-act" data-action="usage" data-id="${id}" aria-label="查看 ${esc(name)} 的用量" title="查看用量">${icon('activity', 16)}</button>
        <button type="button" class="icon-btn sm bare adm-act" data-action="edit" data-id="${id}" aria-label="编辑 ${esc(name)}" title="编辑">${icon('edit', 16)}</button>
        <button type="button" class="icon-btn sm bare adm-act" data-action="menu" data-id="${id}" aria-haspopup="menu" aria-expanded="false" aria-label="更多操作：${esc(name)}" title="更多操作">${icon('more', 16)}</button>
      </div>
    </td>
  </tr>`;
}

function renderList() {
  const box = $('#adm-emp-list');
  if (!box) return;
  if (!state.loaded) {
    if (state.loading) {
      box.innerHTML = skeletonRows(6);
    } else {
      box.innerHTML = errorStateHtml(state.error);
    }
    return;
  }
  const strip = state.error
    ? `<div class="adm-inline-error" role="alert">${icon('alert-circle', 15)}<span>刷新失败：${esc(state.error)}</span><button type="button" class="btn-link" data-action="retry">重试</button></div>`
    : '';
  if (!state.items.length) {
    const filtered = !!(state.filters.q || state.filters.status !== 'all');
    box.innerHTML = `${strip}${emptyStateHtml({
      iconName: 'users',
      title: filtered ? '没有符合条件的员工' : '还没有员工',
      desc: filtered ? '请调整搜索关键词或状态筛选' : '新增员工后可设置每日预算，并同时创建首个 API Key',
      action: filtered
        ? `<button type="button" class="btn btn-outline btn-sm" data-action="reset-filters">${icon('rotate', 15)}清空筛选</button>`
        : `<button type="button" class="btn btn-primary btn-sm" data-action="add-employee">${icon('plus', 15)}新增员工</button>`,
    })}`;
    return;
  }
  box.innerHTML = `${strip}
    <div class="adm-table-hint" aria-hidden="true">${icon('rotate', 13)}<span>左右滑动查看全部列 · 首列与操作列固定</span></div>
    <div class="adm-table-scroll">
      <table class="adm-table adm-emp-table">
        <thead>
          <tr>
            <th scope="col">员工</th>
            <th scope="col">状态</th>
            <th scope="col">日预算</th>
            <th scope="col">今日已用</th>
            <th scope="col">本月消费</th>
            <th scope="col">调用次数</th>
            <th scope="col" title="启用 / 总数">令牌</th>
            <th scope="col" class="adm-col-hide">最近活跃</th>
            <th scope="col" class="col-actions">操作</th>
          </tr>
        </thead>
        <tbody>${state.items.map(rowHtml).join('')}</tbody>
      </table>
    </div>`;
}

function updateChrome() {
  const metaEl = $('#adm-emp-count');
  if (metaEl) {
    if (state.loading && !state.loaded) metaEl.textContent = '';
    else if (state.loading && state.loaded) metaEl.innerHTML = `<span class="spinner sm"></span><span>正在刷新…</span>`;
    else if (!state.error || state.loaded) metaEl.textContent = state.total ? `共 ${formatNumber(state.total)} 位员工` : '';
    else metaEl.textContent = '';
  }
  const refreshBtn = root ? root.querySelector('.adm-refresh') : null;
  if (refreshBtn) refreshBtn.classList.toggle('is-spinning', !!state.loading);
  const card = $('#adm-emp-card');
  if (card) card.classList.toggle('is-loading', !!(state.loading && state.loaded));
  const page = root ? root.querySelector('.adm-page') : null;
  if (page) page.setAttribute('aria-busy', state.loading ? 'true' : 'false');
}

/* --------------------------------------------------------------------------
 * Data loading
 * ------------------------------------------------------------------------ */
async function loadDefaultBudget() {
  try {
    const settings = await api('/api/admin/settings');
    if (!alive) return;
    const value = Number(settings && settings.default_daily_budget);
    if (Number.isFinite(value)) state.defaultBudget = value;
  } catch { /* optional hint only */ }
}

async function load({ silent = false } = {}) {
  if (!alive || !state) return;
  const seq = ++loadSeq;
  state.loading = true;
  state.error = '';
  updateChrome();
  if (!state.loaded) renderList();
  try {
    const query = {};
    if (state.filters.q) query.q = state.filters.q;
    if (state.filters.status && state.filters.status !== 'all') query.status = state.filters.status;
    const data = await api('/api/admin/employees', { query });
    if (!alive || seq !== loadSeq) return;
    state.items = Array.isArray(data && data.items) ? data.items : [];
    state.total = Number.isFinite(Number(data && data.total)) ? Number(data.total) : state.items.length;
    state.loaded = true;
    state.loading = false;
    state.error = '';
    renderStats();
    renderList();
    updateChrome();
  } catch (err) {
    if (!alive || seq !== loadSeq) return;
    state.loading = false;
    state.error = (err && err.message) || '加载员工列表失败，请稍后重试';
    if (!state.loaded) {
      renderStats();
      renderList();
    } else if (!silent) {
      toast(state.error, 'error');
    }
    updateChrome();
  }
}

/* --------------------------------------------------------------------------
 * Row actions: usage / reset password / reset quota / toggle / delete
 * ------------------------------------------------------------------------ */
function openUsage(emp) {
  if (!emp) return;
  const id = Number(emp.id);
  if (ctxRef && typeof ctxRef.openEmployeeUsage === 'function') {
    try { ctxRef.openEmployeeUsage(id); return; } catch { /* fall through to local fallback */ }
  }
  openUsageFallback(emp);
}

async function openUsageFallback(emp) {
  const name = emp.display_name || emp.username || '员工';
  const handle = openModal({
    title: '员工用量',
    subtitle: `${name} · @${emp.username || ''}`,
    size: 'lg',
    content: `<div class="adm-usage-fallback" aria-busy="true">
      <div class="adm-stats">${statsSkeleton()}</div>
    </div>`,
    footer: `<button type="button" class="btn btn-outline btn-sm" data-fallback-logs>${icon('list', 15)}查看完整明细</button><button type="button" class="btn btn-primary btn-sm" data-modal-close>关闭</button>`,
  });
  handle.query('[data-fallback-logs]')?.addEventListener('click', () => {
    try { sessionStorage.setItem('myapi.logs.initial', JSON.stringify({ employee_id: Number(emp.id) })); } catch { /* noop */ }
    handle.close();
    if (ctxRef && typeof ctxRef.navigate === 'function') ctxRef.navigate('#/logs');
    else window.location.hash = '#/logs';
  });
  try {
    const data = await api(`/api/admin/employees/${Number(emp.id)}/usage`);
    if (!handle.isOpen || !alive) return;
    const s = (data && data.summary) || {};
    const e = (data && data.employee) || emp;
    const limit = num(e.daily_limit);
    const spent = num(e.today_spend);
    const pct = limit > 0 ? Math.min(100, (spent / limit) * 100) : 0;
    const tone = pct >= 100 ? 'danger' : pct >= 80 ? 'warning' : 'normal';
    handle.setContent(`<div class="adm-usage-fallback">
      <div class="adm-notice is-info">${icon('info', 16)}<div>今日预算：<b>${esc(formatMoney(spent))}</b> / ${limit > 0 ? esc(formatMoney(limit)) : '未设预算'}${limit > 0 ? `（${esc(formatPercent(pct, 1))}）` : ''}；区间用量基于默认时间范围</div></div>
      ${limit > 0 ? `<div class="adm-progress tone-${tone} lg" role="progressbar" aria-label="今日预算使用进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(pct)}"><i style="width:${pct.toFixed(1)}%"></i></div>` : ''}
      <div class="adm-stats">
        <div class="adm-stat"><div class="adm-stat-head"><span class="adm-stat-label">区间消费</span><span class="adm-stat-ico is-blue">${icon('coins', 16)}</span></div><div class="adm-stat-val">${esc(formatMoney(s.spend))}</div><div class="adm-stat-sub">调用 ${esc(formatNumber(s.calls))} 次</div></div>
        <div class="adm-stat"><div class="adm-stat-head"><span class="adm-stat-label">成功率</span><span class="adm-stat-ico is-mint">${icon('activity', 16)}</span></div><div class="adm-stat-val">${s.success_rate === null || s.success_rate === undefined ? '—' : esc(formatPercent(s.success_rate, 1))}</div><div class="adm-stat-sub">失败 ${esc(formatNumber(s.failed_calls))} 次</div></div>
        <div class="adm-stat"><div class="adm-stat-head"><span class="adm-stat-label">Tokens</span><span class="adm-stat-ico is-violet">${icon('cpu', 16)}</span></div><div class="adm-stat-val">${esc(formatNumber(s.tokens))}</div><div class="adm-stat-sub">输入 ${esc(formatNumber(s.prompt_tokens))} · 输出 ${esc(formatNumber(s.completion_tokens))}</div></div>
        <div class="adm-stat"><div class="adm-stat-head"><span class="adm-stat-label">日均消费</span><span class="adm-stat-ico is-amber">${icon('calendar', 16)}</span></div><div class="adm-stat-val">${esc(formatMoney(num(s.spend) / Math.max(1, num((data.range || {}).days, 1))))}</div><div class="adm-stat-sub">活跃 ${esc(formatNumber(s.active_days))} 天</div></div>
      </div>
    </div>`);
  } catch (err) {
    if (!handle.isOpen || !alive) return;
    handle.setContent(`<div class="state is-error is-compact" role="alert"><span class="state-icon">${icon('alert', 20)}</span><div class="state-title">用量详情加载失败</div><p class="state-desc">${esc((err && err.message) || '请稍后重试')}</p></div>`);
  }
}

async function resetQuota(emp) {
  const name = emp.display_name || emp.username || '该员工';
  const ok = await confirmDialog({
    title: '重置今日额度？',
    message: `将把「${name}」当前订阅的已用额度归零，并恢复其因预算自动停用的令牌；\n\n重置后本周期将从此刻重新累计消费；已产生的用量记录与账单不会被删除`,
    confirmText: '重置今日额度',
    icon: 'rotate',
  });
  if (!ok || !alive) return;
  const resp = await api(`/api/admin/employees/${Number(emp.id)}/reset-quota`, { method: 'POST', body: {} });
  toast((resp && resp.message) || '今日额度已重置', 'success');
  await load({ silent: true });
}

async function toggleEmployee(emp) {
  const id = Number(emp.id);
  const name = emp.display_name || emp.username || '该员工';
  const enabling = Number(emp.status) !== 1;
  if (enabling) {
    await api(`/api/admin/employees/${id}`, { method: 'PATCH', body: { status: 1 } });
    toast(`已启用员工「${name}」`, 'success');
  } else {
    if (ctxRef && ctxRef.user && Number(ctxRef.user.id) === id) {
      toast('不能停用当前登录账号', 'warning');
      return;
    }
    const ok = await confirmDialog({
      title: '停用员工？',
      message: `停用「${name}」后，该员工将无法登录，其名下令牌也无法继续调用 API；已有用量与账单会保留；\n\n可随时重新启用`,
      confirmText: '停用员工',
      danger: true,
      icon: 'power',
    });
    if (!ok || !alive) return;
    await api(`/api/admin/employees/${id}`, { method: 'PATCH', body: { status: 2 } });
    toast(`已停用员工「${name}」`, 'success');
  }
  await load({ silent: true });
}

async function deleteEmployee(emp) {
  const id = Number(emp.id);
  const name = emp.display_name || emp.username || '该员工';
  if (ctxRef && ctxRef.user && Number(ctxRef.user.id) === id) {
    toast('不能删除当前登录账号', 'warning');
    return;
  }
  if (emp.has_usage === true) {
    toast('该员工已有用量记录，请改为停用', 'warning');
    return;
  }
  if (emp.has_usage !== false) {
    toast('暂无法确认该员工是否已有用量记录，请刷新后重试', 'warning');
    return;
  }
  const ok = await confirmDialog({
    title: '删除员工？',
    message: `将永久删除员工「${name}」及其登录账号；仅当该员工没有任何用量记录时才可删除；若已有用量，请改为停用；\n\n此操作无法撤销`,
    confirmText: '删除员工',
    danger: true,
    icon: 'trash',
  });
  if (!ok || !alive) return;
  try {
    await api(`/api/admin/employees/${id}`, { method: 'DELETE' });
    toast(`已删除员工「${name}」`, 'success');
  } catch (err) {
    if (err && err.status === 409) {
      toast((err && err.message) || '该员工已有用量记录，请改为停用', 'error');
      return;
    }
    throw err;
  }
  await load({ silent: true });
}

async function runRowAction(action, emp) {
  if (!alive || !emp || !state) return;
  if (action === 'usage') { openUsage(emp); return; }
  if (action === 'edit') { openEmployeeForm(emp); return; }
  const key = `${action}:${emp.id}`;
  if (state.busy.has(key)) return;
  state.busy.add(key);
  try {
    if (action === 'reset-password') await openResetPassword(emp);
    else if (action === 'reset-quota') await resetQuota(emp);
    else if (action === 'toggle') await toggleEmployee(emp);
    else if (action === 'delete') await deleteEmployee(emp);
  } catch (err) {
    if (alive) toast((err && err.message) || '操作失败，请稍后重试', 'error');
  } finally {
    if (state) state.busy.delete(key);
  }
}

/* --------------------------------------------------------------------------
 * Employee create / edit modal
 * ------------------------------------------------------------------------ */
function statusOptions(current, isSelf) {
  const value = Number(current) === 2 ? 2 : 1;
  const self = isSelf && value === 1;
  return `<option value="1"${value === 1 ? ' selected' : ''}>启用</option><option value="2"${value === 2 ? ' selected' : ''}${self ? ' disabled' : ''}>${self ? '停用（当前登录账号不可用）' : '停用'}</option>`;
}

function openEmployeeForm(emp = null) {
  if (!alive) return;
  const isEdit = !!emp;
  const isSelf = isEdit && ctxRef && ctxRef.user && Number(ctxRef.user.id) === Number(emp.id);
  const defBudget = state.defaultBudget;
  const budgetPlaceholder = defBudget !== null && defBudget !== undefined
    ? `留空使用系统默认 ¥${Number(defBudget).toFixed(2)}`
    : '留空使用系统默认日预算';
  const budgetValue = isEdit ? String(num(emp.daily_limit)) : '';
  const body = `
    <div class="adm-form-error" role="alert" hidden></div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">${isEdit ? '账号信息' : '账号信息'}</div>
      <div class="adm-form-grid">
        <div class="field">
          <label class="field-label" for="emp-username">用户名 <span class="req">*</span></label>
          <input id="emp-username" name="username" data-field="username" class="input" type="text" value="${esc(emp ? emp.username : '')}" ${isEdit ? 'readonly aria-readonly="true"' : ''} placeholder="例如 zhangsan" autocomplete="off" maxlength="32" spellcheck="false" autocapitalize="off">
          <p class="field-hint">${isEdit ? '用户名用于登录，创建后不可修改' : '2–32 位，支持字母、数字、下划线、点和连字符'}</p>
          <p class="field-error" data-error-for="username" role="alert"></p>
        </div>
        <div class="field">
          <label class="field-label" for="emp-display-name">姓名 / 显示名 <span class="req">*</span></label>
          <input id="emp-display-name" name="display_name" data-field="display_name" class="input" type="text" value="${esc(emp ? (emp.display_name || '') : '')}" placeholder="例如 张三" maxlength="64" autocomplete="off">
          <p class="field-error" data-error-for="display_name" role="alert"></p>
        </div>
        ${isEdit ? '' : `
        <div class="field">
          <label class="field-label" for="emp-password">初始密码 <span class="req">*</span></label>
          <input id="emp-password" name="password" data-field="password" class="input" type="password" value="" placeholder="至少 8 位" autocomplete="new-password" maxlength="128" aria-describedby="emp-password-hint">
          <p class="field-hint" id="emp-password-hint">8–128 位</p>
          <p class="field-error" data-error-for="password" role="alert"></p>
        </div>`}
        <div class="field">
          <label class="field-label" for="emp-email">邮箱</label>
          <input id="emp-email" name="email" data-field="email" class="input" type="email" value="${esc(emp ? (emp.email || '') : '')}" placeholder="name@example.com（可选）" maxlength="120" autocomplete="off" spellcheck="false">
          <p class="field-error" data-error-for="email" role="alert"></p>
        </div>
        <div class="field">
          <label class="field-label" for="emp-budget">每日预算 <span class="req">*</span></label>
          <div class="input-affix">
            <span class="affix">¥</span>
            <input id="emp-budget" name="daily_budget" data-field="daily_budget" class="input" type="number" inputmode="decimal" min="0" max="1000000000" step="0.01" value="${esc(budgetValue)}" placeholder="${esc(budgetPlaceholder)}">
          </div>
          <p class="field-hint">${isEdit ? '保存后立即更新当前预算；设为 0 时该员工的调用会被预算拦截' : '留空使用默认日预算；设为 0 时该员工的调用会被预算拦截'}</p>
          <p class="field-error" data-error-for="daily_budget" role="alert"></p>
        </div>
        <div class="field">
          <label class="field-label" for="emp-status">账号状态</label>
          <select id="emp-status" name="status" class="select">${statusOptions(emp ? emp.status : 1, isSelf)}</select>
          <p class="field-hint">${isSelf ? '当前登录账号不能停用或删除' : '停用后员工无法登录，令牌也不能调用'}</p>
        </div>
        <div class="field span-2">
          <label class="field-label" for="emp-note">备注</label>
          <textarea id="emp-note" name="note" class="textarea" rows="2" maxlength="500" placeholder="内部备注，例如所属项目、预算说明…">${esc(emp ? (emp.note || '') : '')}</textarea>
          <p class="field-error" data-error-for="note" role="alert"></p>
        </div>
      </div>
    </div>
    ${isEdit ? '' : `
    <div class="adm-form-section">
      <div class="adm-form-section-title">首个 API Key</div>
      <label class="check adm-check-line">
        <input type="checkbox" id="emp-create-token" name="create_token" checked>
        <span><b class="adm-check-title">同时创建首个 API Key</b><span class="adm-check-sub">默认启用全部已上架模型，可在创建后于「令牌」页调整 IP 白名单与模型限制</span></span>
      </label>
      <div id="emp-token-fields" class="adm-form-grid">
        <div class="field">
          <label class="field-label" for="emp-token-name">令牌名称</label>
          <input id="emp-token-name" name="token_name" data-field="token_name" class="input" type="text" value="默认密钥" placeholder="默认密钥" maxlength="64" autocomplete="off">
          <p class="field-error" data-error-for="token_name" role="alert"></p>
        </div>
        <div class="field">
          <label class="field-label" for="emp-allow-ips">IP 白名单</label>
          <input id="emp-allow-ips" name="allow_ips" data-field="allow_ips" class="input" type="text" value="" placeholder="留空表示不限制来源" autocomplete="off" spellcheck="false">
          <p class="field-hint">支持 IP 或 CIDR，多个用逗号分隔</p>
          <p class="field-error" data-error-for="allow_ips" role="alert"></p>
        </div>
      </div>
    </div>`}`;

  mountFormModal({
    title: isEdit ? `编辑员工 · ${emp.display_name || emp.username}` : '新增员工',
    subtitle: isEdit ? '修改员工资料与每日预算；用户名不可修改' : '创建员工账号并设置每日预算，可同时创建首个 API Key',
    size: 'lg',
    body,
    submitText: isEdit ? '保存修改' : '创建员工',
    initialFocus: isEdit ? '#emp-display-name' : '#emp-username',
    onReady: ({ form }) => {
      const createCb = form.querySelector('#emp-create-token');
      const tokenFields = form.querySelector('#emp-token-fields');
      const syncTokenFields = () => { if (tokenFields) tokenFields.hidden = !(createCb && createCb.checked); };
      if (createCb) createCb.addEventListener('change', syncTokenFields);
      syncTokenFields();
    },
    onSubmit: async ({ form, handle }) => {
      const errors = {};
      const username = readField(form, 'username').trim();
      const displayName = readField(form, 'display_name').trim();
      const email = readField(form, 'email').trim();
      const status = Number(readField(form, 'status')) === 2 ? 2 : 1;
      const budgetRaw = readField(form, 'daily_budget').trim();
      if (!isEdit) {
        if (!/^[A-Za-z0-9_.-]{2,32}$/.test(username)) errors.username = '用户名需为 2–32 位字母、数字、下划线、点或短横线';
        const password = readField(form, 'password');
        if (!password) errors.password = '请设置初始密码';
        else if (password.length < 8 || password.length > 128) errors.password = '密码长度需为 8–128 位';
      }
      if (!displayName) errors.display_name = '请输入姓名或显示名';
      else if (displayName.length > 64) errors.display_name = '姓名不能超过 64 个字符';
      if (email && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) errors.email = '邮箱格式不正确';
      let budget;
      if (budgetRaw === '') {
        if (isEdit) errors.daily_budget = '请输入每日预算（元），可填写 0';
      } else {
        budget = Number(budgetRaw);
        if (!Number.isFinite(budget) || budget < 0 || budget > 1e9) errors.daily_budget = '请输入 0–1,000,000,000 之间的金额';
        else budget = Math.round(budget * 100) / 100;
      }
      let createToken = false;
      let tokenName = '默认密钥';
      let allowIps = '';
      if (!isEdit) {
        createToken = !!readField(form, 'create_token');
        if (createToken) {
          tokenName = readField(form, 'token_name').trim();
          allowIps = readField(form, 'allow_ips').trim();
          if (!tokenName) errors.token_name = '请填写令牌名称，或取消勾选创建首个 API Key';
          else if (tokenName.length > 64) errors.token_name = '令牌名称不能超过 64 个字符';
          if (allowIps.length > 1000) errors.allow_ips = 'IP 白名单内容过长';
        }
      }
      if (Object.keys(errors).length) {
        const err = new Error('请检查表单中标红的字段');
        err.fieldErrors = errors;
        throw err;
      }
      if (!isEdit) {
        const payload = {
          username,
          display_name: displayName,
          password: readField(form, 'password'),
          email,
          note: readField(form, 'note').trim(),
          status,
          create_token: createToken,
        };
        if (budget !== undefined) payload.daily_budget = budget;
        if (createToken) { payload.token_name = tokenName; payload.allow_ips = allowIps; }
        const resp = await api('/api/admin/employees', { method: 'POST', body: payload });
        handle.close();
        const token = resp && resp.token;
        const key = token && token.key ? String(token.key) : '';
        toast((resp && resp.message) || '员工已创建', 'success');
        await load({ silent: true });
        if (key && alive) {
          openKeyModal({
            title: '员工已创建 · 保存首个 API Key',
            subtitle: `${displayName}（@${username}）· ${token.name || tokenName}`,
            key,
            tokenName: token.name || tokenName,
            note: '完整密钥仅展示一次，请立即复制保存；之后可在「令牌」页查看并复制（会记录审计日志）',
          });
        }
      } else {
        const payload = {
          display_name: displayName,
          email,
          note: readField(form, 'note').trim(),
        };
        if (budget !== undefined) payload.daily_budget = budget;
        if (!isSelf) payload.status = status;
        const resp = await api(`/api/admin/employees/${Number(emp.id)}`, { method: 'PATCH', body: payload });
        handle.close();
        toast((resp && resp.message) || '员工信息已更新', 'success');
        await load({ silent: true });
      }
    },
  });
}

/* --------------------------------------------------------------------------
 * Reset password modal
 * ------------------------------------------------------------------------ */
function openResetPassword(emp) {
  const name = emp.display_name || emp.username || '该员工';
  const body = `
    <div class="adm-form-error" role="alert" hidden></div>
    <div class="adm-notice is-info">${icon('info', 16)}<div>将重置 <b>${esc(name)}</b>（@${esc(emp.username || '')}）的登录密码；重置后该员工需使用新密码登录；其 API Key、用量与预算不受影响</div></div>
    <div class="adm-form-grid">
      <div class="field">
        <label class="field-label" for="emp-new-password">新密码 <span class="req">*</span></label>
        <input id="emp-new-password" name="new_password" data-field="new_password" class="input" type="password" value="" placeholder="至少 8 位" autocomplete="new-password" maxlength="128">
        <p class="field-hint">8–128 位，建议包含字母、数字与符号</p>
        <p class="field-error" data-error-for="new_password" role="alert"></p>
      </div>
      <div class="field">
        <label class="field-label" for="emp-confirm-password">确认新密码 <span class="req">*</span></label>
        <input id="emp-confirm-password" name="confirm_password" data-field="confirm_password" class="input" type="password" value="" placeholder="再次输入新密码" autocomplete="new-password" maxlength="128">
        <p class="field-error" data-error-for="confirm_password" role="alert"></p>
      </div>
    </div>`;
  mountFormModal({
    title: '重置登录密码',
    subtitle: `${name} · @${emp.username || ''}`,
    size: 'md',
    body,
    submitText: '重置密码',
    initialFocus: '#emp-new-password',
    onSubmit: async ({ form, handle }) => {
      const pwd = readField(form, 'new_password');
      const confirm = readField(form, 'confirm_password');
      const errors = {};
      if (!pwd) errors.new_password = '请输入新密码';
      else if (pwd.length < 8 || pwd.length > 128) errors.new_password = '密码长度需为 8–128 位';
      if (!confirm) errors.confirm_password = '请再次输入新密码';
      else if (confirm !== pwd) errors.confirm_password = '两次输入的密码不一致';
      if (Object.keys(errors).length) {
        const err = new Error('请检查表单中标红的字段');
        err.fieldErrors = errors;
        throw err;
      }
      const resp = await api(`/api/admin/employees/${Number(emp.id)}/reset-password`, { method: 'POST', body: { new_password: pwd } });
      handle.close();
      toast((resp && resp.message) || '密码已重置', 'success');
    },
  });
}

/* --------------------------------------------------------------------------
 * Events
 * ------------------------------------------------------------------------ */
const onSearchDebounced = debounce(() => {
  if (!alive || !state) return;
  const input = $('#adm-emp-q');
  state.filters.q = input ? input.value.trim() : '';
  load();
}, 280);

function syncClearButton() {
  const input = $('#adm-emp-q');
  const clear = root ? root.querySelector('[data-action="clear-q"]') : null;
  if (clear && input) clear.hidden = !input.value;
}

function resetFilters() {
  state.filters = { q: '', status: 'all' };
  const q = $('#adm-emp-q');
  if (q) q.value = '';
  onSearchDebounced.cancel();
  const status = $('#adm-emp-status');
  if (status) status.value = 'all';
  syncClearButton();
  load();
}

function onRootClick(event) {
  if (!alive || !root) return;
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;

  // Row click (ignore interactive children) → usage.
  const row = target.closest('tr[data-id]');
  if (row && root.contains(row) && !target.closest('button, a, input, select, textarea, label')) {
    const item = state.items.find((it) => Number(it.id) === Number(row.dataset.id));
    if (item) openUsage(item);
    return;
  }

  const actionEl = target.closest('[data-action]');
  if (!actionEl || !root.contains(actionEl)) return;
  const action = actionEl.dataset.action;

  if (action === 'add-employee') { event.preventDefault(); openEmployeeForm(null); return; }
  if (action === 'refresh') { event.preventDefault(); load(); return; }
  if (action === 'retry') { event.preventDefault(); load(); return; }
  if (action === 'reset-filters') { event.preventDefault(); resetFilters(); return; }
  if (action === 'clear-q') {
    event.preventDefault();
    const input = $('#adm-emp-q');
    if (input) { input.value = ''; input.focus(); }
    state.filters.q = '';
    onSearchDebounced.cancel();
    syncClearButton();
    load();
    return;
  }
  if (action === 'menu') {
    event.preventDefault();
    const item = state.items.find((it) => Number(it.id) === Number(actionEl.dataset.id));
    if (!item) return;
    if (menuCtx && menuCtx.anchor === actionEl) { closeRowMenu(); return; }
    const isSelf = !!(ctxRef && ctxRef.user && Number(ctxRef.user.id) === Number(item.id));
    const active = Number(item.status) === 1;
    const hasUsage = item.has_usage === true;
    const canDelete = item.has_usage === false && !isSelf;
    const deleteHint = isSelf
      ? '当前登录账号不能删除'
      : (hasUsage ? '已有用量记录，请改为停用' : (item.has_usage !== false ? '暂无法确认是否已有用量记录，请刷新后重试' : ''));
    const items = [
      { action: 'usage', icon: 'activity', label: '查看用量' },
      { action: 'edit', icon: 'edit', label: '编辑员工' },
      { divider: true },
      { action: 'reset-password', icon: 'lock', label: '重置密码' },
      { action: 'reset-quota', icon: 'rotate', label: '重置今日额度' },
      { action: 'toggle', icon: 'power', label: active ? '停用员工' : '启用员工', danger: active, disabled: active && isSelf, disabledHint: '当前登录账号不能停用' },
      { divider: true },
      { action: 'delete', icon: 'trash', label: '删除员工', danger: true, locked: !canDelete, disabledHint: deleteHint },
    ];
    openRowMenu(actionEl, items, (picked) => { runRowAction(picked, item); });
    return;
  }
  if (action === 'usage' || action === 'edit') {
    event.preventDefault();
    const item = state.items.find((it) => Number(it.id) === Number(actionEl.dataset.id));
    if (item) runRowAction(action, item);
  }
}

function onRootInput(event) {
  if (!alive || !root) return;
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (target.id === 'adm-emp-q') {
    syncClearButton();
    onSearchDebounced();
  }
}

function onRootChange(event) {
  if (!alive || !root || !state) return;
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (target.id === 'adm-emp-status') {
    state.filters.status = target.value || 'all';
    load();
  }
}

function onRootKeydown(event) {
  if (!alive || !root) return;
  const target = event.target;
  if (target instanceof Element && target.id === 'adm-emp-q' && event.key === 'Enter') {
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
  loadDefaultBudget();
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
