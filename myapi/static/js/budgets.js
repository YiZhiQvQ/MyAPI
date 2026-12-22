/* ==========================================================================
 * MyAPI Admin · budgets.js
 * 预算管理（v1.4.5）：全站总预算 / 成员 5 小时 · 1 天 · 1 个月预算 / 用量重置
 * Pure ES module — imports shared runtime helpers from ./core.js.
 *
 * Lifecycle: export async function render(container, ctx) + export function destroy()
 * All network writes re-read GET /api/admin/budgets after success.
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
  formatPercent,
  formatDateTime,
  formatClock,
  renderAvatar,
  debounce,
} from './core.js';

/* --------------------------------------------------------------------------
 * Constants & module state
 * ------------------------------------------------------------------------ */

const PERIOD_KEYS = ['5h', '1d', '1m'];
const MAX_AMOUNT = 1000000000;

const PERIOD_FALLBACK = {
  '5h': { label: '5 小时', tag: '滚动窗口', description: '滚动最近 5 小时，无固定重置时刻', tone: 'blue', icon: 'clock' },
  '1d': { label: '1 天', tag: '自然日', description: '本地自然日，每日 00:00 重置', tone: 'teal', icon: 'calendar' },
  '1m': { label: '1 个月', tag: '自然月', description: '本地自然月，每月 1 日 00:00 重置', tone: 'indigo', icon: 'coins' },
};

const STATUS_LABEL = { ok: '正常', warning: '接近上限', exhausted: '已用尽' };
const LEGACY_UNIT = { day: '日', week: '周', month: '月', never: '长期' };

let root = null;
let ctxRef = null;
let alive = false;
let loadSeq = 0;
let formSeq = 0;
let state = null;

const $ = (sel, el = root) => (el ? el.querySelector(sel) : null);
const esc = (value) => escapeHtml(value === null || value === undefined ? '' : value);
const num = (value, fallback = 0) => {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
};

function freshState() {
  return {
    loaded: false,
    loading: true,
    error: '',
    data: null,
    fetchedAt: 0,
    filters: { q: '', status: 'all' },
    busy: new Set(),
  };
}

/* --------------------------------------------------------------------------
 * Small pure helpers
 * ------------------------------------------------------------------------ */

function normalizeData(raw) {
  const data = raw && typeof raw === 'object' ? raw : {};
  const periods = Array.isArray(data.periods) ? data.periods : [];
  const globalRaw = data.global && typeof data.global === 'object' ? data.global : {};
  const globalRules = Array.isArray(globalRaw.rules) ? globalRaw.rules.filter(Boolean) : [];
  const members = Array.isArray(data.members) ? data.members.filter(Boolean) : [];
  const summary = data.summary && typeof data.summary === 'object' ? data.summary : {};
  return {
    ...data,
    periods,
    global: { ...globalRaw, has_rules: globalRules.length > 0, rule_count: globalRules.length, rules: globalRules },
    members,
    summary,
  };
}

function periodInfo(key, data) {
  const base = PERIOD_FALLBACK[key] || { label: String(key || ''), tag: '', description: '', tone: 'blue', icon: 'clock' };
  const source = data && Array.isArray(data.periods) ? data.periods : [];
  const fromApi = source.find((item) => item && item.key === key);
  return {
    key,
    label: (fromApi && fromApi.label) || base.label,
    tag: base.tag,
    description: (fromApi && fromApi.description) || base.description,
    tone: base.tone,
    icon: base.icon,
  };
}

function orderedRules(rules) {
  const map = new Map();
  (Array.isArray(rules) ? rules : []).forEach((rule) => {
    if (rule && PERIOD_KEYS.includes(rule.period)) map.set(rule.period, rule);
  });
  return PERIOD_KEYS.map((key) => map.get(key)).filter(Boolean);
}

function memberHasRules(member) {
  if (!member || !member.rules) return false;
  return PERIOD_KEYS.some((key) => !!member.rules[key]);
}

function statusTone(status) {
  if (status === 'warning') return 'warning';
  if (status === 'exhausted') return 'exhausted';
  return 'ok';
}

function rulePercent(rule) {
  const limit = num(rule && rule.amount_yuan);
  const used = num(rule && rule.used_yuan);
  if (limit <= 0) return 100;
  const raw = rule ? rule.used_percent : null;
  if (raw !== null && raw !== undefined && raw !== '' && Number.isFinite(Number(raw))) {
    return Math.max(0, Number(raw));
  }
  return Math.max(0, (used / limit) * 100);
}

function pctLabel(pct) {
  const n = Math.max(0, num(pct));
  const digits = n >= 100 ? 0 : (n > 0 && n < 10 ? 2 : 1);
  return formatPercent(n, digits);
}

function barWidth(pct) {
  const clamped = Math.max(0, Math.min(100, num(pct)));
  if (clamped <= 0) return 0;
  return Math.max(clamped, 1.5);
}

function numberToInput(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '';
  return String(Number(n.toFixed(6)));
}

function statusBadge(status) {
  const tone = statusTone(status);
  return `<span class="bud-status is-${tone}"><i aria-hidden="true"></i>${esc(STATUS_LABEL[tone] || '正常')}</span>`;
}

function nowHint(rule) {
  if (!rule) return '当前未设置该周期';
  const tone = statusTone(rule.status);
  const cls = tone === 'ok' ? '' : ` tone-${tone}`;
  return `<span class="bud-now${cls}">当前已用 ${esc(formatMoney(rule.used_yuan, 2))} / 上限 ${esc(formatMoney(rule.amount_yuan, 2))} · ${esc(pctLabel(rulePercent(rule)))}</span>`;
}

function legacyLabel(legacy) {
  const period = String((legacy && legacy.period) || 'day');
  const unit = LEGACY_UNIT[period] || period || '日';
  return `回退旧订阅 ${formatMoney(legacy && legacy.amount_yuan, 2)}/${unit}`;
}

function findMember(rawId) {
  const id = Number(rawId);
  if (!Number.isFinite(id) || id <= 0 || !state || !state.loaded || !state.data) return null;
  const members = Array.isArray(state.data.members) ? state.data.members : [];
  return members.find((member) => Number(member.id) === id) || null;
}

/* --------------------------------------------------------------------------
 * Page shell
 * ------------------------------------------------------------------------ */

function shellHtml() {
  return `<div class="adm-page bud-page">
    <header class="adm-head bud-head">
      <div class="adm-head-main">
        <h1 class="adm-title">预算管理</h1>
        <p class="adm-sub">为成员与全站设置 5 小时 / 1 天 / 1 个月预算，超限自动拦截。</p>
      </div>
      <div class="adm-actions bud-head-actions">
        <button type="button" class="icon-btn bare adm-refresh bud-refresh" id="bud-refresh" data-action="refresh" aria-label="刷新预算数据" title="刷新预算数据">${icon('refresh', 18)}</button>
        <button type="button" class="btn btn-primary bud-top-edit" id="bud-top-edit" data-action="edit-global" disabled>${icon('edit', 16)}<span>编辑总预算</span></button>
      </div>
    </header>
    <div id="bud-alert" class="bud-alert" role="alert" hidden></div>
    <section class="bud-rules" id="bud-rules" aria-label="预算规则说明"></section>
    <section class="bud-stats" id="bud-stats" aria-label="预算概览"></section>
    <div id="bud-fatal" class="bud-fatal" hidden></div>
    <section class="bud-section bud-global-sec" id="bud-global-sec" aria-labelledby="bud-global-title">
      <header class="bud-section-head">
        <div class="bud-section-main">
          <div class="bud-section-title-row">
            <span class="bud-section-ico" aria-hidden="true">${icon('wallet', 17)}</span>
            <h2 class="bud-section-title" id="bud-global-title">全站总预算</h2>
            <span class="bud-pill" id="bud-global-count" hidden></span>
          </div>
          <p class="bud-section-desc">全站所有请求的消费合计（含管理员）。任一周期超限，新请求将被拒绝并返回 429。</p>
        </div>
        <div class="bud-section-actions">
          <button type="button" class="btn btn-outline btn-sm" id="bud-global-reset-all" data-action="reset-global-all" hidden>${icon('rotate', 15)}<span>重置全部用量</span></button>
          <button type="button" class="btn btn-primary btn-sm" id="bud-global-edit" data-action="edit-global" disabled>${icon('edit', 15)}<span>编辑总预算</span></button>
        </div>
      </header>
      <div id="bud-global-body" class="bud-global-body"></div>
    </section>
    <section class="bud-section bud-members-sec" id="bud-members-sec" aria-labelledby="bud-members-title">
      <header class="bud-section-head">
        <div class="bud-section-main">
          <div class="bud-section-title-row">
            <span class="bud-section-ico is-teal" aria-hidden="true">${icon('users', 17)}</span>
            <h2 class="bud-section-title" id="bud-members-title">成员预算</h2>
            <span class="bud-pill" id="bud-member-pill" hidden></span>
          </div>
          <p class="bud-section-desc">可为每位成员单独设置 5 小时 / 1 天 / 1 个月预算；未设置的周期不限制。成员预算与全站总预算同时生效，任一超限即拦截。</p>
        </div>
      </header>
      <div class="bud-toolbar">
        <div class="search-field bud-search">
          ${icon('search', 16)}
          <input id="bud-q" class="input" type="search" placeholder="搜索姓名或用户名…" aria-label="搜索成员姓名或用户名" autocomplete="off" maxlength="80" spellcheck="false">
          <button type="button" class="search-clear" data-action="clear-q" aria-label="清除搜索" title="清除搜索" hidden>${icon('close', 13)}</button>
        </div>
        <label class="bud-filter">
          <span class="bud-filter-label">预算状态</span>
          <select id="bud-status" class="select" aria-label="按预算状态筛选">
            <option value="all">全部成员</option>
            <option value="set">已设置预算</option>
            <option value="unset">未设置预算</option>
            <option value="alert">预警 / 已用尽</option>
          </select>
        </label>
        <span class="bud-toolbar-spacer"></span>
        <span class="bud-toolbar-meta" id="bud-count" aria-live="polite">正在加载…</span>
      </div>
      <div id="bud-member-body" class="bud-member-body"></div>
    </section>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Rule explainer strip / stats
 * ------------------------------------------------------------------------ */

function renderRules() {
  const box = $('#bud-rules');
  if (!box) return;
  const data = state && state.data;
  box.innerHTML = `<div class="bud-rules-grid">
    ${PERIOD_KEYS.map((key) => {
      const p = periodInfo(key, data);
      return `<div class="bud-rule">
        <span class="bud-pmark is-${p.tone}" aria-hidden="true">${icon(p.icon, 15)}</span>
        <div class="bud-rule-body">
          <div class="bud-rule-title"><span>${esc(p.label)}</span><span class="bud-rule-tag">${esc(p.tag)}</span></div>
          <p class="bud-rule-desc">${esc(p.description)}</p>
        </div>
      </div>`;
    }).join('')}
  </div>
  <div class="bud-rules-foot">${icon('info', 14)}<p>成员预算与全站总预算<strong>同时生效</strong>，任一周期超限即拦截请求（429）。管理员不受成员预算限制，总预算对全站所有请求生效（含管理员）。用量 = 窗口内消费 + 在途预占；重置只清用量，不改上限。</p></div>`;
}

function statsSkeletonHtml() {
  return Array.from({ length: 4 }, () => `
    <div class="bud-stat bud-stat-sk" aria-hidden="true">
      <div class="bud-stat-head">
        <span class="skeleton skeleton-text" style="display:block;width:42%;height:11px"></span>
        <span class="skeleton" style="display:block;width:26px;height:26px;border-radius:8px"></span>
      </div>
      <span class="skeleton" style="display:block;width:48%;height:24px;margin-top:11px;border-radius:7px"></span>
      <span class="skeleton skeleton-text" style="display:block;width:76%;margin-top:11px"></span>
    </div>`).join('');
}

function renderStats() {
  const box = $('#bud-stats');
  if (!box) return;
  if (!state.loaded) {
    box.innerHTML = `<span class="bud-sr">正在加载预算概览…</span>${statsSkeletonHtml()}`;
    return;
  }
  const summary = (state.data && state.data.summary) || {};
  const members = num(summary.members);
  const withBudget = num(summary.members_with_budget);
  const without = num(summary.members_without_budget, Math.max(0, members - withBudget));
  const coverPct = members > 0 ? Math.max(0, Math.min(100, (withBudget / members) * 100)) : 0;
  const globalRules = num(summary.global_rules);
  const memberRules = num(summary.member_rules);
  const totalRules = num(summary.total_rules, globalRules + memberRules);
  const warning = num(summary.warning_rules);
  const exhausted = num(summary.exhausted_rules);

  const coverageSub = members <= 0
    ? '暂无普通成员账号'
    : (without > 0 ? `<b>${esc(formatNumber(without))}</b> 位成员尚未设置成员预算` : '所有成员均已设置成员预算');
  const rulesSub = globalRules > 0
    ? `成员预算规则 ${esc(formatNumber(memberRules))} 条 · 共 <b>${esc(formatNumber(totalRules))}</b> 条规则生效`
    : `全站尚未设置总预算 · 成员预算规则 ${esc(formatNumber(memberRules))} 条`;

  box.innerHTML = `
    <div class="bud-stat">
      <div class="bud-stat-head"><span class="bud-stat-label">成员预算覆盖</span><span class="bud-stat-ico is-blue" aria-hidden="true">${icon('users', 16)}</span></div>
      <div class="bud-stat-val">${esc(formatNumber(withBudget))}<span class="bud-stat-of"> / ${esc(formatNumber(members))}</span><span class="bud-stat-unit">位成员</span></div>
      <div class="bud-stat-bar" aria-hidden="true"><i style="width:${coverPct.toFixed(1)}%"></i></div>
      <div class="bud-stat-sub">${coverageSub}</div>
    </div>
    <div class="bud-stat">
      <div class="bud-stat-head"><span class="bud-stat-label">总预算规则</span><span class="bud-stat-ico is-mint" aria-hidden="true">${icon('wallet', 16)}</span></div>
      <div class="bud-stat-val">${esc(formatNumber(globalRules))}<span class="bud-stat-unit">条</span></div>
      <div class="bud-stat-sub">${rulesSub}</div>
    </div>
    <div class="bud-stat${warning > 0 ? ' is-warning' : ''}">
      <div class="bud-stat-head"><span class="bud-stat-label">预算预警</span><span class="bud-stat-ico ${warning > 0 ? 'is-amber' : 'is-muted'}" aria-hidden="true">${icon('alert', 16)}</span></div>
      <div class="bud-stat-val${warning > 0 ? ' is-warning-text' : ''}">${esc(formatNumber(warning))}<span class="bud-stat-unit">条</span></div>
      <div class="bud-stat-sub">${warning > 0 ? '全部规则中，使用率达到 80% 且尚未用尽' : '暂无接近上限的预算规则'}</div>
    </div>
    <div class="bud-stat${exhausted > 0 ? ' is-danger' : ''}">
      <div class="bud-stat-head"><span class="bud-stat-label">已用尽</span><span class="bud-stat-ico ${exhausted > 0 ? 'is-red' : 'is-muted'}" aria-hidden="true">${icon('alert-circle', 16)}</span></div>
      <div class="bud-stat-val${exhausted > 0 ? ' is-danger-text' : ''}">${esc(formatNumber(exhausted))}<span class="bud-stat-unit">条</span></div>
      <div class="bud-stat-sub">${exhausted > 0 ? '已达上限，后续请求将被拦截（429）' : '所有预算规则均有剩余额度'}</div>
    </div>`;
}

function renderAlert() {
  const box = $('#bud-alert');
  if (!box) return;
  const show = !!(state && state.error && state.loaded);
  box.hidden = !show;
  if (!show) {
    box.innerHTML = '';
    return;
  }
  box.innerHTML = `${icon('alert-circle', 17)}<span><b>刷新失败：</b>${esc(state.error)}。当前显示的是上次成功加载的数据。</span><button type="button" class="btn btn-outline btn-sm" data-action="retry">${icon('refresh', 14)}重试</button>`;
}

/* --------------------------------------------------------------------------
 * Global budget section
 * ------------------------------------------------------------------------ */

function globalSkeletonHtml() {
  return `<span class="bud-sr">正在加载全站总预算…</span><div class="bud-global-grid" aria-hidden="true">
    ${Array.from({ length: 3 }, () => `
      <div class="bud-gcard bud-gcard-sk">
        <div class="bud-gcard-top">
          <span class="skeleton" style="display:block;width:104px;height:30px;border-radius:8px"></span>
          <span class="skeleton skeleton-pill" style="display:block;width:64px;height:22px"></span>
        </div>
        <span class="skeleton" style="display:block;width:58%;height:28px;margin-top:3px;border-radius:7px"></span>
        <span class="skeleton" style="display:block;width:100%;height:8px;border-radius:999px"></span>
        <span class="skeleton skeleton-text" style="display:block;width:82%"></span>
        <span class="skeleton" style="display:block;width:100%;height:32px;margin-top:2px;border-radius:8px"></span>
      </div>`).join('')}
  </div>`;
}

function emptyGlobalHtml() {
  return `<div class="state bud-empty bud-global-empty">
    <span class="state-icon" aria-hidden="true">${icon('wallet', 22)}</span>
    <div class="state-title">尚未设置全站总预算</div>
    <p class="state-desc">未启用时，成员仅受各自的成员预算约束；未设置成员预算的成员需有有效的旧订阅额度，否则无法调用。</p>
    <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="edit-global">${icon('plus', 15)}添加总预算规则</button></div>
  </div>`;
}

function globalCardHtml(rule) {
  const period = PERIOD_KEYS.includes(rule.period) ? rule.period : '5h';
  const p = periodInfo(period, state.data);
  const status = statusTone(rule.status);
  const pct = rulePercent(rule);
  const pctText = pctLabel(pct);
  const width = barWidth(pct);
  const amount = num(rule.amount_yuan);
  const used = num(rule.used_yuan);
  const usedText = formatMoney(used, 2);
  const limitText = formatMoney(amount, 2);
  const resetKey = `global-reset:${period}`;
  const busy = state.busy.has(resetKey);
  const windowNote = rule.window_note || p.description;
  const nextReset = num(rule.next_reset_at);
  const resetInfo = nextReset > 0
    ? `下次重置 ${formatDateTime(nextReset)}`
    : (period === '5h' ? '额度随消费滚动释放' : '按周期自然重置');
  const isOver = used > amount + 1e-9;
  const remainingText = isOver
    ? `已超出 ${formatMoney(used - amount, 2)}`
    : `剩余 ${formatMoney(num(rule.remaining_yuan, Math.max(0, amount - used)), 2)}`;
  const title = `${p.label}总预算 · ${STATUS_LABEL[status] || '正常'} · 已用 ${usedText} / 上限 ${limitText}（${pctText}）· ${windowNote}`;

  return `<article class="bud-gcard is-${status}" data-period="${esc(period)}" aria-label="${esc(p.label)}总预算" title="${esc(title)}">
    <div class="bud-gcard-top">
      <div class="bud-gcard-type">
        <span class="bud-pmark is-${p.tone}" aria-hidden="true">${icon(p.icon, 15)}</span>
        <div class="bud-gcard-type-text">
          <div class="bud-gcard-name">${esc(p.label)}</div>
          <div class="bud-gcard-tag">${esc(p.tag)}</div>
        </div>
      </div>
      ${statusBadge(status)}
    </div>
    <div class="bud-gcard-figures">
      <div class="bud-gcard-fig">
        <span class="bud-gcard-cap">已用</span>
        <span class="bud-gcard-used${usedText.length > 10 ? ' is-long' : ''}">${esc(usedText)}</span>
      </div>
      <div class="bud-gcard-fig is-limit">
        <span class="bud-gcard-cap">上限</span>
        <span class="bud-gcard-limit${limitText.length > 10 ? ' is-long' : ''}">${esc(limitText)}</span>
      </div>
    </div>
    <div class="bud-gcard-progress">
      <div class="bud-bar lg tone-${status}" role="progressbar" aria-label="${esc(p.label)}总预算使用进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(Math.min(100, pct))}" aria-valuetext="已用 ${esc(pctText)}"><i style="width:${width.toFixed(2)}%"></i></div>
      <div class="bud-gcard-progress-meta">
        <span class="bud-gcard-pct tone-${status}">已用 ${esc(pctText)}</span>
        <span class="bud-gcard-remain${isOver ? ' is-over' : ''}">${esc(remainingText)}</span>
      </div>
    </div>
    <div class="bud-gcard-meta">
      <span class="bud-gcard-meta-item"><span class="bud-meta-ico" aria-hidden="true">${icon('clock', 13)}</span><span>${esc(windowNote)}</span></span>
      <span class="bud-gcard-meta-item"><span class="bud-meta-ico" aria-hidden="true">${icon('rotate', 13)}</span><span>${esc(resetInfo)}</span></span>
    </div>
    <div class="bud-gcard-acts">
      <button type="button" class="btn btn-outline btn-sm bud-gbtn" data-action="reset-global" data-period="${esc(period)}" data-busy-key="${esc(resetKey)}" aria-label="重置 ${esc(p.label)}总预算用量"${busy ? ' disabled' : ''}>${icon('rotate', 14)}<span>重置用量</span></button>
      <button type="button" class="btn btn-soft btn-sm bud-gbtn" data-action="edit-global" data-period="${esc(period)}" aria-label="编辑 ${esc(p.label)}总预算">${icon('edit', 14)}<span>编辑</span></button>
    </div>
  </article>`;
}

function renderGlobal() {
  const box = $('#bud-global-body');
  if (!box) return;
  if (!state.loaded) {
    box.innerHTML = globalSkeletonHtml();
    return;
  }
  const rules = orderedRules(state.data && state.data.global ? state.data.global.rules : []);
  if (!rules.length) {
    box.innerHTML = emptyGlobalHtml();
    return;
  }
  box.innerHTML = `<div class="bud-global-grid">${rules.map((rule) => globalCardHtml(rule)).join('')}</div>`;
}

/* --------------------------------------------------------------------------
 * Members section: toolbar + table/cards
 * ------------------------------------------------------------------------ */

function memberSkeletonHtml() {
  return `<div class="bud-skel" aria-hidden="true">
    ${Array.from({ length: 5 }, () => `
      <div class="bud-skel-row">
        <span class="skeleton skeleton-circle" style="display:block;width:34px;height:34px;flex:none"></span>
        <span class="bud-skel-lines">
          <span class="skeleton skeleton-text" style="display:block;width:40%"></span>
          <span class="skeleton skeleton-text" style="display:block;width:24%"></span>
        </span>
        <span class="skeleton bud-skel-rest" style="display:block"></span>
        <span class="skeleton bud-skel-rest" style="display:block"></span>
        <span class="skeleton bud-skel-rest small" style="display:block"></span>
      </div>`).join('')}
  </div>`;
}

function matchesFilters(member, q, status) {
  if (status === 'set' && !member.has_budget) return false;
  if (status === 'unset' && member.has_budget) return false;
  if (status === 'alert' && member.worst_status !== 'warning' && member.worst_status !== 'exhausted') return false;
  if (!q) return true;
  const name = String(member.display_name || '').toLowerCase();
  const username = String(member.username || '').toLowerCase();
  return name.includes(q) || username.includes(q) || (`@${username}`).includes(q);
}

function memberPeriodHtml(member, key) {
  const name = member.display_name || member.username || '未命名成员';
  const p = periodInfo(key, state.data);
  const rule = member.rules ? member.rules[key] : null;
  if (!rule) {
    return `<div class="bud-none" title="${esc(name)} 未设置 ${esc(p.label)}预算"><span class="bud-cell-label">${esc(p.label)}</span><span class="bud-none-text">未设置</span></div>`;
  }
  const status = statusTone(rule.status);
  const pct = rulePercent(rule);
  const pctText = pctLabel(pct);
  const width = barWidth(pct);
  const usedText = formatMoney(rule.used_yuan, 2);
  const limitText = formatMoney(rule.amount_yuan, 2);
  const windowNote = rule.window_note || p.description;
  const title = `${p.label}预算 · ${STATUS_LABEL[status] || '正常'} · 已用 ${usedText} / 上限 ${limitText}（${pctText}）· ${windowNote}`;
  return `<div class="bud-mini" title="${esc(title)}">
    <span class="bud-cell-label">${esc(p.label)}</span>
    <div class="bud-mini-top">
      <span class="bud-mini-amt"><span class="bud-mini-cap">已用</span> <b>${esc(usedText)}</b><span class="bud-mini-sep">/</span><span class="bud-mini-lim">${esc(limitText)}</span></span>
      <span class="bud-mini-pct tone-${status}">${esc(pctText)}</span>
    </div>
    <div class="bud-bar tone-${status}" role="progressbar" aria-label="${esc(p.label)}预算使用进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(Math.min(100, pct))}" aria-valuetext="已用 ${esc(pctText)}"><i style="width:${width.toFixed(2)}%"></i></div>
  </div>`;
}

function memberRowHtml(member) {
  const id = num(member.id);
  const name = member.display_name || member.username || `成员 #${id}`;
  const enabled = Number(member.status) === 1;
  const rules = member.rules || {};
  const hasRules = memberHasRules(member);
  const setCount = PERIOD_KEYS.filter((key) => !!rules[key]).length;
  const legacy = member.legacy_fallback;
  const legacyHtml = legacy
    ? `<span class="bud-legacy" title="未设置成员预算，回退到旧订阅额度">${icon('info', 12)}<span>${esc(legacyLabel(legacy))}</span></span>`
    : '';
  const resetKey = `member-reset:${id}`;
  const resetBtn = hasRules
    ? `<button type="button" class="btn btn-ghost btn-sm bud-row-btn bud-row-reset" data-action="reset-member" data-id="${esc(id)}" data-busy-key="${esc(resetKey)}"${state.busy.has(resetKey) || state.loading ? ' disabled' : ''} aria-label="重置 ${esc(name)} 的预算用量" title="重置该成员的预算用量">${icon('rotate', 14)}<span>重置</span></button>`
    : `<button type="button" class="btn btn-ghost btn-sm bud-row-btn bud-row-reset" data-action="reset-member" data-id="${esc(id)}" disabled aria-label="重置 ${esc(name)} 的预算用量（未设置成员预算）" title="尚未设置成员预算，无需重置">${icon('rotate', 14)}<span>重置</span></button>`;

  return `<tr class="bud-mrow${enabled ? '' : ' is-off'}" data-member-id="${esc(id)}">
    <td class="bud-col-member">
      <div class="bud-member">
        ${renderAvatar(name, { size: 36, className: 'bud-avatar' })}
        <div class="bud-member-main">
          <div class="bud-member-name">
            <span class="bud-member-name-text">${esc(name)}</span>
            <span class="bud-account-state ${enabled ? 'is-on' : 'is-off'}"><i aria-hidden="true"></i>${enabled ? '启用' : '停用'}</span>
          </div>
          <div class="bud-member-sub">@${esc(member.username || '')}${hasRules ? ` · 已设 ${setCount} 个周期` : ' · 未设置成员预算'}</div>
          ${legacyHtml}
        </div>
      </div>
    </td>
    ${PERIOD_KEYS.map((key) => `<td class="bud-col-period" data-label="${esc(periodInfo(key, state.data).label)}">${memberPeriodHtml(member, key)}</td>`).join('')}
    <td class="bud-col-actions">
      <div class="bud-row-acts">
        <button type="button" class="btn btn-outline btn-sm bud-row-btn" data-action="edit-member" data-id="${esc(id)}" aria-label="设置 ${esc(name)} 的成员预算">${icon('edit', 14)}<span>设置预算</span></button>
        ${resetBtn}
      </div>
    </td>
  </tr>`;
}

function renderMembers() {
  const box = $('#bud-member-body');
  if (!box) return;
  const countEl = $('#bud-count');

  if (!state.loaded) {
    box.innerHTML = memberSkeletonHtml();
    if (countEl) countEl.textContent = state.loading ? '正在加载…' : '';
    return;
  }

  const all = Array.isArray(state.data.members) ? state.data.members : [];
  const q = state.filters.q;
  const status = state.filters.status;
  const list = all.filter((member) => matchesFilters(member, q, status));

  if (countEl) {
    const stamp = state.fetchedAt
      ? `<span class="bud-toolbar-dot" aria-hidden="true">·</span><span class="bud-toolbar-time" title="数据加载于 ${esc(formatDateTime(state.fetchedAt, { seconds: true }))}">更新于 ${esc(formatClock(state.fetchedAt).slice(0, 5))}</span>`
      : '';
    countEl.innerHTML = `显示 <b>${esc(formatNumber(list.length))}</b> / ${esc(formatNumber(all.length))} 位成员${stamp}`;
  }

  if (!all.length) {
    box.innerHTML = `<div class="state bud-empty is-compact">
      <span class="state-icon" aria-hidden="true">${icon('users', 22)}</span>
      <div class="state-title">还没有成员</div>
      <p class="state-desc">添加成员后，即可为其设置 5 小时 / 1 天 / 1 个月预算。</p>
      <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="go-members">${icon('users', 15)}前往成员管理</button></div>
    </div>`;
    return;
  }

  if (!list.length) {
    box.innerHTML = `<div class="state bud-empty is-compact" role="status">
      <span class="state-icon" aria-hidden="true">${icon('search', 22)}</span>
      <div class="state-title">没有匹配的成员</div>
      <p class="state-desc">没有找到符合当前搜索或筛选条件的成员，试试更换关键词或清除筛选。</p>
      <div class="state-actions"><button type="button" class="btn btn-outline btn-sm" data-action="clear-filters">${icon('rotate', 15)}清除筛选</button></div>
    </div>`;
    return;
  }

  box.innerHTML = `<div class="bud-table-scroll">
    <table class="bud-table" aria-label="成员预算列表">
      <caption class="bud-sr">成员预算与用量明细（5 小时 / 1 天 / 1 个月）</caption>
      <thead>
        <tr>
          <th scope="col" class="bud-col-member">成员</th>
          ${PERIOD_KEYS.map((key) => {
            const p = periodInfo(key, state.data);
            return `<th scope="col" class="bud-col-period">${esc(p.label)}<span class="bud-th-tag">${esc(p.tag)}</span></th>`;
          }).join('')}
          <th scope="col" class="bud-col-actions">操作</th>
        </tr>
      </thead>
      <tbody>${list.map((member) => memberRowHtml(member)).join('')}</tbody>
    </table>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Chrome sync (loading state, busy buttons, counts)
 * ------------------------------------------------------------------------ */

function updateChrome() {
  if (!root || !state) return;
  const loaded = state.loaded;
  const globalRules = loaded ? orderedRules(state.data && state.data.global ? state.data.global.rules : []) : [];
  const hasGlobal = globalRules.length > 0;

  const topEdit = $('#bud-top-edit');
  if (topEdit) {
    topEdit.disabled = !loaded;
    // Until the overview is known, keep the neutral "编辑" label (never flash "添加").
    topEdit.innerHTML = (!loaded || hasGlobal)
      ? `${icon('edit', 16)}<span>编辑总预算</span>`
      : `${icon('plus', 16)}<span>添加总预算</span>`;
  }

  const globalEdit = $('#bud-global-edit');
  if (globalEdit) {
    globalEdit.disabled = !loaded;
    globalEdit.innerHTML = (!loaded || hasGlobal)
      ? `${icon('edit', 15)}<span>编辑总预算</span>`
      : `${icon('plus', 15)}<span>添加总预算</span>`;
  }

  const resetAll = $('#bud-global-reset-all');
  if (resetAll) {
    const busy = state.busy.has('global-reset:all');
    resetAll.hidden = !hasGlobal;
    resetAll.disabled = busy || state.loading;
    resetAll.classList.toggle('is-busy', busy);
    if (busy) resetAll.setAttribute('aria-busy', 'true'); else resetAll.removeAttribute('aria-busy');
  }

  const refresh = $('#bud-refresh');
  if (refresh) {
    refresh.disabled = state.loading;
    refresh.classList.toggle('is-spinning', state.loading);
    if (state.loading) refresh.setAttribute('aria-busy', 'true'); else refresh.removeAttribute('aria-busy');
  }

  const globalCount = $('#bud-global-count');
  if (globalCount) {
    globalCount.hidden = !hasGlobal;
    globalCount.textContent = hasGlobal ? `${globalRules.length} 条规则` : '';
  }

  const memberPill = $('#bud-member-pill');
  if (memberPill) {
    if (loaded && state.data) {
      const summary = state.data.summary || {};
      memberPill.hidden = false;
      memberPill.textContent = `${formatNumber(num(summary.members_with_budget))} / ${formatNumber(num(summary.members))} 已设置`;
    } else {
      memberPill.hidden = true;
      memberPill.textContent = '';
    }
  }

  root.querySelectorAll('[data-busy-key]').forEach((btn) => {
    const key = btn.getAttribute('data-busy-key') || '';
    const busy = state.busy.has(key);
    btn.disabled = busy || state.loading;
    btn.classList.toggle('is-busy', busy);
    if (busy) btn.setAttribute('aria-busy', 'true'); else btn.removeAttribute('aria-busy');
  });
}

/* --------------------------------------------------------------------------
 * Data loading & full re-render
 * ------------------------------------------------------------------------ */

function fatalHtml(message) {
  return `<div class="state bud-empty is-error" role="alert">
    <span class="state-icon" aria-hidden="true">${icon('alert', 22)}</span>
    <div class="state-title">预算数据加载失败</div>
    <p class="state-desc">${esc(message || '请检查网络连接后重试')}</p>
    <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="retry">${icon('refresh', 15)}重新加载</button></div>
  </div>`;
}

function renderAll() {
  if (!root || !state) return;
  const stats = $('#bud-stats');
  const fatal = $('#bud-fatal');
  const globalSec = $('#bud-global-sec');
  const membersSec = $('#bud-members-sec');

  if (!state.loaded && state.error) {
    for (const el of [stats, globalSec, membersSec]) { if (el) el.hidden = true; }
    if (fatal) {
      fatal.hidden = false;
      fatal.innerHTML = fatalHtml(state.error);
    }
    const countEl = $('#bud-count');
    if (countEl) countEl.textContent = '';
    updateChrome();
    return;
  }

  if (fatal) {
    fatal.hidden = true;
    fatal.innerHTML = '';
  }
  for (const el of [stats, globalSec, membersSec]) { if (el) el.hidden = false; }

  renderAlert();
  renderStats();
  renderGlobal();
  renderMembers();
  updateChrome();
}

async function load() {
  if (!alive || !state) return;
  const seq = ++loadSeq;
  state.loading = true;
  state.error = '';
  if (!state.loaded) renderAll();
  else { renderAlert(); updateChrome(); }

  try {
    const data = await api('/api/admin/budgets');
    if (!alive || !state || seq !== loadSeq) return;
    if (!data || typeof data !== 'object' || data.ok === false) {
      throw new Error((data && data.detail) || '预算数据格式异常，请稍后重试');
    }
    state.data = normalizeData(data);
    state.loaded = true;
    state.loading = false;
    state.error = '';
    state.fetchedAt = Date.now();
    renderRules();
    renderAll();
  } catch (err) {
    if (!alive || !state || seq !== loadSeq) return;
    state.loading = false;
    state.error = (err && err.message) ? err.message : '加载预算数据失败，请稍后重试';
    renderAll();
  }
}

/* --------------------------------------------------------------------------
 * Toolbar interactions
 * ------------------------------------------------------------------------ */

function syncClearButton() {
  const input = $('#bud-q');
  const clearBtn = root ? root.querySelector('[data-action="clear-q"]') : null;
  if (clearBtn) clearBtn.hidden = !(input && input.value);
}

function applySearchNow(input) {
  if (!state || !input) return;
  onSearchDebounced.cancel();
  state.filters.q = String(input.value || '').trim().toLowerCase();
  renderMembers();
}

const onSearchDebounced = debounce(() => {
  if (!alive || !state) return;
  const input = $('#bud-q');
  state.filters.q = input ? String(input.value || '').trim().toLowerCase() : '';
  renderMembers();
}, 160);

function clearSearch() {
  const input = $('#bud-q');
  onSearchDebounced.cancel();
  if (input) {
    input.value = '';
    try { input.focus({ preventScroll: true }); } catch { /* noop */ }
  }
  if (state) state.filters.q = '';
  syncClearButton();
  if (state) renderMembers();
}

function clearFilters() {
  onSearchDebounced.cancel();
  const input = $('#bud-q');
  const select = $('#bud-status');
  if (input) input.value = '';
  if (select) select.value = 'all';
  if (state) state.filters = { q: '', status: 'all' };
  syncClearButton();
  if (state) renderMembers();
  if (input) {
    try { input.focus({ preventScroll: true }); } catch { /* noop */ }
  }
}

function onRootInput(event) {
  if (!alive || !root) return;
  const target = event.target;
  if (target instanceof Element && target.id === 'bud-q') {
    syncClearButton();
    onSearchDebounced();
  }
}

function onRootChange(event) {
  if (!alive || !root || !state) return;
  const target = event.target;
  if (target instanceof Element && target.id === 'bud-status') {
    const next = target.value;
    state.filters.status = ['all', 'set', 'unset', 'alert'].includes(next) ? next : 'all';
    renderMembers();
  }
}

function onRootKeydown(event) {
  if (!alive || !root || !state) return;
  const target = event.target;
  if (!(target instanceof Element) || target.id !== 'bud-q') return;
  if (event.key === 'Enter') {
    event.preventDefault();
    applySearchNow(target);
  } else if (event.key === 'Escape' && target.value) {
    event.preventDefault();
    clearSearch();
  }
}

/* --------------------------------------------------------------------------
 * Modal form plumbing
 * ------------------------------------------------------------------------ */

function clearFieldErrors(form) {
  form.querySelectorAll('.field-error').forEach((el) => { el.textContent = ''; });
  form.querySelectorAll('.is-invalid').forEach((el) => {
    el.classList.remove('is-invalid');
    el.removeAttribute('aria-invalid');
  });
}

function applyFieldErrors(form, errors) {
  let first = null;
  Object.keys(errors || {}).forEach((key) => {
    const message = String(errors[key] || '');
    if (!message) return;
    const errEl = form.querySelector(`[data-error-for="${key}"]`);
    if (errEl) errEl.textContent = message;
    const input = form.querySelector(`[data-period-input="${key}"]`);
    if (input) {
      input.classList.add('is-invalid');
      input.setAttribute('aria-invalid', 'true');
      if (!first) first = input;
    }
  });
  if (first) {
    try { first.focus({ preventScroll: false }); } catch { /* noop */ }
    try { first.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch { /* noop */ }
  }
}

function readAmount(input) {
  if (input.validity && input.validity.badInput) return { error: '请输入有效的数字金额' };
  const raw = String(input.value === null || input.value === undefined ? '' : input.value).trim();
  if (raw === '') return { empty: true };
  const value = Number(raw);
  if (!Number.isFinite(value)) return { error: '请输入有效的数字金额' };
  if (value < 0) return { error: '预算金额不能为负数' };
  if (value > MAX_AMOUNT) return { error: '预算金额不能超过 1,000,000,000 元' };
  return { value };
}

function collectRules(form) {
  const errors = {};
  const rules = [];
  PERIOD_KEYS.forEach((key) => {
    const input = form.querySelector(`[data-period-input="${key}"]`);
    if (!input) return;
    const parsed = readAmount(input);
    if (parsed.error) errors[key] = parsed.error;
    else if (!parsed.empty) rules.push({ period: key, amount: parsed.value });
  });
  return { rules, errors };
}

function budgetFieldHtml(options) {
  const { key, value, hint, placeholder, data, idPrefix } = options;
  const p = periodInfo(key, data);
  const inputId = `${idPrefix}-${key}`;
  const errId = `${idPrefix}-err-${key}`;
  return `<div class="bud-field" data-field-row="${key}">
    <div class="bud-field-head">
      <label class="bud-field-name" for="${esc(inputId)}">
        <span class="bud-pmark is-${p.tone}" aria-hidden="true">${icon(p.icon, 14)}</span>
        <span>${esc(p.label)}</span>
        <span class="bud-field-tag">${esc(p.tag)}</span>
      </label>
      <span class="bud-field-now">${hint}</span>
    </div>
    <div class="bud-field-body">
      <span class="bud-money">
        <span class="bud-money-cur" aria-hidden="true">¥</span>
        <input class="input bud-input" id="${esc(inputId)}" type="number" inputmode="decimal" min="0" max="${MAX_AMOUNT}" step="0.01" placeholder="${esc(placeholder)}" value="${esc(value)}" data-period-input="${key}" aria-describedby="${esc(errId)}" autocomplete="off" spellcheck="false">
        <span class="bud-money-unit" aria-hidden="true">元</span>
      </span>
      <p class="bud-field-desc">${esc(p.description)}</p>
    </div>
    <p class="field-error bud-field-err" id="${esc(errId)}" data-error-for="${key}"></p>
  </div>`;
}

function mountBudgetForm(options) {
  const formId = `bud-form-${++formSeq}`;
  const handle = openModal({
    title: options.title,
    subtitle: options.subtitle || '',
    size: options.size || 'md',
    className: 'bud-modal',
    content: `<form class="bud-form" id="${formId}" novalidate autocomplete="off">${options.formHtml}</form>`,
    footer: `<button type="button" class="btn btn-ghost" data-modal-close>取消</button><button type="submit" form="${formId}" class="btn btn-primary bud-submit" data-submit><span>${esc(options.submitText || '保存')}</span></button>`,
    initialFocus: options.initialFocus || '[data-period-input]',
  });
  const form = handle.query(`#${formId}`);
  const submitBtn = handle.query('[data-submit]');
  const errorBox = form ? form.querySelector('.bud-form-error') : null;

  const setError = (message) => {
    if (!errorBox) return;
    if (!message) {
      errorBox.hidden = true;
      errorBox.textContent = '';
      return;
    }
    errorBox.hidden = false;
    errorBox.innerHTML = `${icon('alert-circle', 15)}<span></span>`;
    const text = errorBox.querySelector('span');
    if (text) text.textContent = String(message);
    try { errorBox.scrollIntoView({ block: 'nearest' }); } catch { /* noop */ }
  };

  form.addEventListener('input', (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const key = target.getAttribute('data-period-input');
    if (!key) return;
    target.classList.remove('is-invalid');
    target.removeAttribute('aria-invalid');
    const errEl = form.querySelector(`[data-error-for="${key}"]`);
    if (errEl) errEl.textContent = '';
    setError('');
  });

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (submitBtn.disabled) return;
    setError('');
    clearFieldErrors(form);
    const original = submitBtn.innerHTML;
    submitBtn.disabled = true;
    submitBtn.setAttribute('aria-busy', 'true');
    submitBtn.innerHTML = '<span class="spinner sm"></span><span>处理中…</span>';
    try {
      await options.onSubmit({ form, handle, setError, submitBtn });
    } catch (err) {
      if (err && err.fieldErrors) {
        applyFieldErrors(form, err.fieldErrors);
      } else {
        setError(err && err.message ? err.message : '操作失败，请稍后重试');
      }
    } finally {
      if (submitBtn.isConnected) {
        submitBtn.disabled = false;
        submitBtn.removeAttribute('aria-busy');
        submitBtn.innerHTML = original;
      }
    }
  });

  return { handle, form, submitBtn, setError };
}

/* --------------------------------------------------------------------------
 * Global budget editor
 * ------------------------------------------------------------------------ */

function openGlobalEditor(focusPeriod) {
  if (!alive || !state || !state.loaded || state.busy.size) return;
  const rules = orderedRules(state.data.global ? state.data.global.rules : []);
  const byPeriod = {};
  rules.forEach((rule) => { byPeriod[rule.period] = rule; });
  const hadRules = rules.length > 0;

  const fieldsHtml = PERIOD_KEYS.map((key) => budgetFieldHtml({
    key,
    value: byPeriod[key] ? numberToInput(byPeriod[key].amount_yuan) : '',
    hint: nowHint(byPeriod[key] || null),
    placeholder: '不启用',
    data: state.data,
    idPrefix: 'bud-global',
  })).join('');

  const formHtml = `<div class="bud-form-lead">
      <span class="bud-form-lead-ico" aria-hidden="true">${icon('wallet', 16)}</span>
      <p>全站总预算对全站所有请求的消费合计生效（含管理员）。未填写的周期不启用；任一周期用尽后，新请求会返回 429。</p>
    </div>
    <div class="bud-fields">${fieldsHtml}</div>
    <p class="bud-form-tip">${icon('info', 14)}<span>留空 = 不启用该周期；填 0 表示该周期立即用尽并拦截。金额范围 0–1,000,000,000 元。</span></p>
    <div class="bud-form-error" role="alert" hidden></div>`;

  const focusSel = focusPeriod && PERIOD_KEYS.includes(focusPeriod)
    ? `[data-period-input="${focusPeriod}"]`
    : '[data-period-input="5h"]';

  mountBudgetForm({
    title: '编辑全站总预算',
    subtitle: '修改后立即生效，所有成员与管理员的新请求都会按新规则校验',
    formHtml,
    submitText: '保存总预算',
    initialFocus: focusSel,
    onSubmit: async ({ form, handle }) => {
      const parsed = collectRules(form);
      if (Object.keys(parsed.errors).length) {
        applyFieldErrors(form, parsed.errors);
        return;
      }
      if (!parsed.rules.length && hadRules) {
        const ok = await confirmDialog({
          title: '清空全站总预算？',
          message: '清空后全站将没有总预算约束；未设置成员预算的成员将沿用旧订阅额度，若也没有有效的旧订阅额度则无法调用。\n\n已设置的成员预算不受影响。\n\n确定清空全部总预算吗？',
          confirmText: '清空总预算',
          cancelText: '取消',
          danger: true,
        });
        if (!ok) return;
      }
      const res = await api('/api/admin/budgets/global', { method: 'PUT', body: { rules: parsed.rules } });
      handle.close();
      toast((res && res.message) || '全站总预算已保存', res && res.changed === false ? 'info' : 'success');
      await load();
    },
  });
}

/* --------------------------------------------------------------------------
 * Member budget editor
 * ------------------------------------------------------------------------ */

function openMemberEditor(member) {
  if (!alive || !state || !state.loaded || !member || state.busy.size) return;
  const id = num(member.id);
  const name = member.display_name || member.username || `成员 #${id}`;
  const rules = member.rules || {};
  const hadRules = memberHasRules(member);
  const legacy = member.legacy_fallback;
  const legacyNote = legacy
    ? `<p class="bud-form-note">${icon('info', 13)}<span>该成员当前未设置成员预算，${esc(legacyLabel(legacy))}。</span></p>`
    : '';

  const fieldsHtml = PERIOD_KEYS.map((key) => budgetFieldHtml({
    key,
    value: rules[key] ? numberToInput(rules[key].amount_yuan) : '',
    hint: nowHint(rules[key] || null),
    placeholder: '不设置',
    data: state.data,
    idPrefix: `bud-member-${id}`,
  })).join('');

  const formHtml = `<div class="bud-form-lead">
      <span class="bud-form-lead-ico" aria-hidden="true">${icon('user', 16)}</span>
      <p>成员预算与全站总预算<strong>同时生效</strong>，任一周期超限即拦截请求（429）。未填写的周期不设成员预算；管理员不受成员预算限制。</p>
    </div>
    ${legacyNote}
    <div class="bud-fields">${fieldsHtml}</div>
    <p class="bud-form-tip">${icon('info', 14)}<span>留空 = 不设置该周期；填 0 表示该周期立即用尽并拦截。金额范围 0–1,000,000,000 元。清空全部周期会同步清零旧日 / 月订阅额度。</span></p>
    <div class="bud-form-error" role="alert" hidden></div>`;

  mountBudgetForm({
    title: `设置成员预算 · ${name}`,
    subtitle: `@${member.username || ''}${hadRules ? '' : ' · 当前未设置成员预算'}`,
    formHtml,
    submitText: '保存成员预算',
    initialFocus: '[data-period-input="5h"]',
    onSubmit: async ({ form, handle }) => {
      const parsed = collectRules(form);
      if (Object.keys(parsed.errors).length) {
        applyFieldErrors(form, parsed.errors);
        return;
      }
      if (!parsed.rules.length && hadRules) {
        const ok = await confirmDialog({
          title: `清空 ${name} 的成员预算？`,
          message: '清空后该成员将没有成员预算，仅受全站总预算约束；若全站也未设置总预算，该成员将无法调用。\n\n旧的每日 / 每月订阅额度也会同步清零。\n\n确定清空吗？',
          confirmText: '清空成员预算',
          cancelText: '取消',
          danger: true,
        });
        if (!ok) return;
      }
      const res = await api(`/api/admin/budgets/members/${encodeURIComponent(id)}`, { method: 'PUT', body: { rules: parsed.rules } });
      handle.close();
      toast((res && res.message) || '成员预算已保存', res && res.changed === false ? 'info' : 'success');
      await load();
    },
  });
}

/* --------------------------------------------------------------------------
 * Reset flows
 * ------------------------------------------------------------------------ */

async function runAction(key, fn) {
  if (!alive || !state || state.busy.has(key)) return;
  const st = state;
  st.busy.add(key);
  updateChrome();
  try {
    await fn();
  } catch (err) {
    toast((err && err.message) || '操作失败，请稍后重试', 'error');
  } finally {
    st.busy.delete(key);
    if (alive && state === st) updateChrome();
  }
}

function handleResetGlobal(period) {
  if (!state || !state.loaded || !PERIOD_KEYS.includes(period)) return;
  const rule = orderedRules(state.data.global ? state.data.global.rules : []).find((item) => item.period === period);
  if (!rule) return;
  runAction(`global-reset:${period}`, async () => {
    const p = periodInfo(period, state.data);
    const ok = await confirmDialog({
      title: `重置总预算用量 · ${p.label}`,
      message: `将清零「${p.label}」周期的已用统计，预算上限 ${formatMoney(rule.amount_yuan, 2)} 保持不变。\n\n重置后从此刻重新累计，此前的消费不再计入该周期。\n\n确定继续吗？`,
      confirmText: '重置用量',
      cancelText: '取消',
      icon: 'rotate',
    });
    if (!ok) return;
    try {
      const res = await api('/api/admin/budgets/reset', { method: 'POST', body: { scope: 'global', period } });
      toast((res && res.message) || '预算用量已重置', 'success');
    } catch (err) {
      if (err && err.status && err.status !== 401) load();
      throw err;
    }
    await load();
  });
}

function handleResetGlobalAll() {
  if (!state || !state.loaded) return;
  const rules = orderedRules(state.data.global ? state.data.global.rules : []);
  if (!rules.length) return;
  runAction('global-reset:all', async () => {
    const labelsText = rules.map((rule) => periodInfo(rule.period, state.data).label).join('、');
    const ok = await confirmDialog({
      title: '重置全部总预算用量',
      message: `将清零全站已启用的 ${rules.length} 条总预算规则（${labelsText}）的已用统计，预算上限保持不变。\n\n重置后从此刻重新累计，此前的消费不再计入这些周期。\n\n确定继续吗？`,
      confirmText: '全部重置',
      cancelText: '取消',
      icon: 'rotate',
    });
    if (!ok) return;
    try {
      const res = await api('/api/admin/budgets/reset', { method: 'POST', body: { scope: 'global', period: 'all' } });
      toast((res && res.message) || '总预算用量已全部重置', 'success');
    } catch (err) {
      if (err && err.status && err.status !== 401) load();
      throw err;
    }
    await load();
  });
}

function openMemberReset(member) {
  if (!alive || !state || !state.loaded || !member || state.busy.size) return;
  const id = num(member.id);
  const name = member.display_name || member.username || `成员 #${id}`;
  const items = PERIOD_KEYS
    .map((key) => ({ key, rule: member.rules ? member.rules[key] : null }))
    .filter((item) => !!item.rule);
  if (!items.length) return;

  const labelsText = items.map((item) => periodInfo(item.key, state.data).label).join('、');
  const radioHtml = items.map(({ key, rule }) => {
    const p = periodInfo(key, state.data);
    const status = statusTone(rule.status);
    const statusText = status === 'exhausted' ? ' · 已用尽' : (status === 'warning' ? ' · 接近上限' : '');
    return `<label class="bud-radio">
      <input type="radio" name="bud-reset-period" value="${esc(key)}" data-reset-radio>
      <span class="bud-radio-mark" aria-hidden="true"></span>
      <span class="bud-radio-body">
        <span class="bud-radio-title">${esc(p.label)}<span class="bud-radio-tag is-${p.tone}">${esc(p.tag)}</span></span>
        <span class="bud-radio-desc">已用 ${esc(formatMoney(rule.used_yuan, 2))} / 上限 ${esc(formatMoney(rule.amount_yuan, 2))} · ${esc(pctLabel(rulePercent(rule)))}${esc(statusText)}</span>
      </span>
    </label>`;
  }).join('');

  const formHtml = `<div class="bud-form-lead">
      <span class="bud-form-lead-ico" aria-hidden="true">${icon('rotate', 16)}</span>
      <div><strong>只清零用量统计，不改变预算上限。</strong><p>重置后从当前时刻重新累计，被重置周期此前的消费不再计入。</p></div>
    </div>
    <fieldset class="bud-reset-set">
      <legend class="bud-reset-legend">选择要重置的周期</legend>
      <label class="bud-radio is-selected">
        <input type="radio" name="bud-reset-period" value="all" checked data-reset-radio>
        <span class="bud-radio-mark" aria-hidden="true"></span>
        <span class="bud-radio-body">
          <span class="bud-radio-title">全部周期<span class="bud-radio-tag">${items.length} 个</span></span>
          <span class="bud-radio-desc">重置 ${esc(labelsText)} 的已用统计</span>
        </span>
      </label>
      ${radioHtml}
    </fieldset>
    <p class="bud-form-tip">${icon('info', 14)}<span>若包含 1 天周期，会同时恢复因预算自动停用的令牌；被重置的 1 天 / 1 个月周期也会同步清零旧订阅的日 / 月计数。</span></p>
    <div class="bud-form-error" role="alert" hidden></div>`;

  const mounted = mountBudgetForm({
    title: `重置预算用量 · ${name}`,
    subtitle: `@${member.username || ''} · 仅重置所选周期的已用统计`,
    formHtml,
    submitText: '重置用量',
    initialFocus: 'input[name="bud-reset-period"]',
    onSubmit: async ({ form, handle }) => {
      const checked = form.querySelector('input[name="bud-reset-period"]:checked');
      const selected = checked ? checked.value : 'all';
      const period = ['all', ...PERIOD_KEYS].includes(selected) ? selected : 'all';
      const res = await api('/api/admin/budgets/reset', { method: 'POST', body: { scope: 'member', user_id: id, period } });
      handle.close();
      toast((res && res.message) || '预算用量已重置', 'success');
      await load();
    },
  });

  const form = mounted.form;
  const syncRadios = () => {
    form.querySelectorAll('.bud-radio').forEach((label) => {
      const input = label.querySelector('input[type="radio"]');
      label.classList.toggle('is-selected', !!(input && input.checked));
    });
  };
  form.addEventListener('change', (event) => {
    const target = event.target;
    if (target instanceof Element && target.matches('input[name="bud-reset-period"]')) syncRadios();
  });
  syncRadios();
}

/* --------------------------------------------------------------------------
 * Root event delegation & lifecycle
 * ------------------------------------------------------------------------ */

function onRootClick(event) {
  if (!alive || !root) return;
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
  const actionEl = target.closest('[data-action]');
  if (!actionEl || !root.contains(actionEl)) return;
  const action = actionEl.getAttribute('data-action') || '';

  if (action === 'refresh' || action === 'retry') {
    event.preventDefault();
    if (state && !state.loading) load();
    return;
  }
  if (action === 'edit-global') {
    event.preventDefault();
    openGlobalEditor(actionEl.getAttribute('data-period') || '');
    return;
  }
  if (action === 'edit-member') {
    event.preventDefault();
    const member = findMember(actionEl.getAttribute('data-id'));
    if (member) openMemberEditor(member);
    return;
  }
  if (action === 'reset-member') {
    event.preventDefault();
    const member = findMember(actionEl.getAttribute('data-id'));
    if (member) openMemberReset(member);
    return;
  }
  if (action === 'reset-global') {
    event.preventDefault();
    handleResetGlobal(actionEl.getAttribute('data-period') || '');
    return;
  }
  if (action === 'reset-global-all') {
    event.preventDefault();
    handleResetGlobalAll();
    return;
  }
  if (action === 'clear-q') {
    event.preventDefault();
    clearSearch();
    return;
  }
  if (action === 'clear-filters') {
    event.preventDefault();
    clearFilters();
    return;
  }
  if (action === 'go-members') {
    event.preventDefault();
    if (ctxRef && typeof ctxRef.navigate === 'function') ctxRef.navigate('#/employees');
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
  root.addEventListener('keydown', onRootKeydown);
  renderRules();
  renderAll();
  syncClearButton();
  await load();
}

export function destroy() {
  alive = false;
  loadSeq += 1;
  onSearchDebounced.cancel();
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
