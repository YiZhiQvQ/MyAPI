/* ==========================================================================
 * MyAPI Admin · settings.js
 * 系统设置：基础设置 / 计费表达式（帮助 + 示例估算 + 校验）/ 路由与熔断 /
 * 默认日预算 / 账户安全修改密码 / 运行状态健康卡（可刷新）
 * Pure ES module — imports shared runtime helpers from ./core.js.
 * ========================================================================== */

import {
  api,
  toast,
  confirmDialog,
  closeAllModals,
  icon,
  escapeHtml,
  formatMoney,
  formatNumber,
  formatDateTime,
  formatTime,
  relativeTime,
  renderAvatar,
} from './core.js';
import { BRAND } from './brand.js';

/* --------------------------------------------------------------------------
 * Module state & constants
 * ------------------------------------------------------------------------ */
let root = null;
let ctxRef = null;
let alive = false;
let state = null;

const $ = (sel, el = root) => (el ? el.querySelector(sel) : null);
const esc = (v) => escapeHtml(v === null || v === undefined ? '' : v);
const num = (v, fb = 0) => { const n = Number(v); return Number.isFinite(n) ? n : fb; };
const pad2 = (n) => String(n).padStart(2, '0');

const DEFAULT_BILLING_FALLBACK = 'p*2 + cr*0.04 + c*8';

const FALLBACK_VARS = [
  { name: 'p', label: '非缓存输入 tokens（含缓存写入）' },
  { name: 'c', label: '输出 tokens' },
  { name: 'cr', label: '缓存命中读取 tokens' },
];
const FALLBACK_FUNCS = [
  { name: 'weekday([tz])', label: '星期几（周一=1 … 周日=7）' },
  { name: 'hour([tz])', label: '本地小时（0–23）' },
  { name: 'tier(name, expr)', label: '设置计费时段名称并返回 expr 的数值' },
];

const TZ_NAMES = {
  '-8': 'America/Los_Angeles', '-5': 'America/New_York', '0': 'UTC', '1': 'Europe/Berlin',
  '7': 'Asia/Bangkok', '8': 'Asia/Shanghai（北京时间）', '9': 'Asia/Tokyo', '10': 'Australia/Sydney', '12': 'Pacific/Auckland',
};

function tzLabel(offset) {
  const sign = offset >= 0 ? '+' : '-';
  return `UTC${sign}${pad2(Math.abs(offset))}:00`;
}

function tzOptionsHtml() {
  const out = [];
  for (let o = -12; o <= 14; o += 1) {
    const extra = TZ_NAMES[String(o)];
    out.push(`<option value="${o}">${esc(tzLabel(o))}${extra ? ` · ${esc(extra)}` : ''}</option>`);
  }
  return out.join('');
}

function freshState() {
  return {
    settings: null,
    baseline: null,
    snapshot: '',
    estimate: null,
    health: null,
    healthUpdatedAt: 0,
    loaded: false,
    loading: true,
    error: '',
    saving: false,
    dirty: false,
    healthBusy: false,
    passwordBusy: false,
    redirectTimer: null,
    forceLeave: false,
  };
}

function truncate(text, max = 80) {
  const s = String(text === null || text === undefined ? '' : text);
  return s.length > max ? `${s.slice(0, max)}…` : s;
}

function formatUptime(sec) {
  const n = Number(sec);
  if (!Number.isFinite(n) || n < 0) return '—';
  const s = Math.round(n);
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d} 天 ${h} 小时`;
  if (h > 0) return `${h} 小时 ${m} 分`;
  return `${m} 分 ${s % 60} 秒`;
}

/* --------------------------------------------------------------------------
 * Page shell
 * ------------------------------------------------------------------------ */
function settingsSkeleton() {
  return `<div class="adm-settings-skeleton" aria-hidden="true">
    <div class="adm-panel">
      <span class="skeleton skeleton-text" style="width:22%"></span>
      <span class="skeleton" style="height:76px;border-radius:14px;margin-top:18px"></span>
      <span class="skeleton" style="height:112px;border-radius:14px;margin-top:10px"></span>
    </div>
    <div class="adm-settings-grid">
      ${Array.from({ length: 2 }, () => `<div class="adm-settings-col">
        <div class="adm-panel"><span class="skeleton skeleton-text" style="width:32%"></span><span class="skeleton" style="height:40px;border-radius:12px;margin-top:16px"></span><span class="skeleton" style="height:40px;border-radius:12px;margin-top:10px"></span><span class="skeleton" style="height:62px;border-radius:12px;margin-top:14px"></span></div>
        <div class="adm-panel"><span class="skeleton skeleton-text" style="width:28%"></span><span class="skeleton" style="height:40px;border-radius:12px;margin-top:16px"></span><span class="skeleton" style="height:40px;border-radius:12px;margin-top:10px"></span></div>
      </div>`).join('')}
    </div>
  </div>`;
}

function errorHtml(message) {
  return `<div class="adm-card"><div class="state is-error adm-empty" role="alert">
    <span class="state-icon">${icon('alert', 22)}</span>
    <div class="state-title">系统设置加载失败</div>
    <p class="state-desc">${esc(message || '请检查网络连接后重试')}</p>
    <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="retry-settings">${icon('refresh', 15)}重新加载</button></div>
  </div></div>`;
}

function shellHtml() {
  return `<div class="adm-page adm-settings">
    <header class="adm-head">
      <div class="adm-head-main">
        <h1 class="adm-title">系统设置</h1>
        <p class="adm-sub">配置计费、路由、预算与账户安全</p>
      </div>
      <div class="adm-actions">
        <span class="adm-dirty-pill" id="adm-dirty-pill" hidden>${icon('info', 14)}<span>有未保存的修改</span></span>
        <button type="submit" form="adm-settings-form" class="btn btn-primary" id="adm-save-top" data-save-btn>${icon('check', 16)}<span>保存设置</span></button>
      </div>
    </header>
    <div id="adm-settings-body">${settingsSkeleton()}</div>
    <div class="adm-savebar" id="adm-savebar" hidden>
      <div class="adm-savebar-info">${icon('alert', 15)}<span>有未保存的修改</span><span class="adm-savebar-hint">保存后立即生效；未保存离开将丢失当前修改</span></div>
      <div class="adm-savebar-actions">
        <button type="button" class="btn btn-ghost btn-sm" data-action="discard">放弃修改</button>
        <button type="submit" form="adm-settings-form" class="btn btn-primary btn-sm" data-save-btn>${icon('check', 15)}<span>保存设置</span></button>
      </div>
    </div>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Panel markup (rendered after settings load)
 * ------------------------------------------------------------------------ */
function billingPanelHtml(vars, funcs) {
  const billing = (state.settings && state.settings.billing) || {};
  const exprs = billing.expressions && typeof billing.expressions === 'object' && !Array.isArray(billing.expressions) ? billing.expressions : {};
  const configuredCount = Object.keys(exprs).length;
  const varChips = vars.map((v) => `<span class="adm-chip-help" title="${esc(v.label || '')}"><code>${esc(v.name || '')}</code><span>${esc(v.label || '')}</span></span>`).join('');
  const funcChips = funcs.map((f) => `<span class="adm-chip-help" title="${esc(f.label || '')}"><code>${esc(f.name || '')}</code><span>${esc(f.label || '')}</span></span>`).join('');
  return `<section class="adm-panel adm-panel-wide" id="adm-billing-panel" aria-labelledby="adm-billing-title">
    <div class="adm-panel-head">
      <span class="adm-panel-ico is-blue" aria-hidden="true">${icon('coins', 18)}</span>
      <div class="adm-panel-headmain">
        <h2 class="adm-panel-title" id="adm-billing-title">计费</h2>
        <p class="adm-panel-sub">按 tokens 计算 quota，消费金额 = quota ÷ 每元 quota；默认兜底表达式仅用于未单独配置计费的模型；修改仅影响之后产生的调用，不重算历史账单</p>
      </div>
      <span class="badge badge-blue">核心</span>
    </div>
    <div class="adm-form-error" id="adm-billing-error" role="alert" hidden></div>
    <div class="set-billing-note" role="note">
      <span class="set-billing-note-icon" aria-hidden="true">${icon('layers', 18)}</span>
      <div class="set-billing-note-main">
        <div class="set-billing-note-title">按模型计费已集中到模型管理</div>
        <p class="set-billing-note-desc">每个模型可单独选择官方价格预设或自定义表达式；已配置独立计费的模型：<b id="set-configured-count">${configuredCount}</b> 个</p>
      </div>
      <a class="btn btn-primary btn-sm set-billing-note-link" href="#/models">前往模型管理 ${icon('arrow-right', 14)}</a>
    </div>
    <div class="field">
      <div class="adm-label-row">
        <label class="field-label" for="set-default-expr">默认兜底表达式 <span class="req">*</span></label>
        <button type="button" class="btn-link" data-action="fill-default-expr">${icon('sparkles', 13)}<span>填入兜底公式</span></button>
      </div>
      <textarea id="set-default-expr" name="default_expr" data-field="default_expr" class="textarea adm-textarea-code" rows="3" spellcheck="false" autocapitalize="off" autocomplete="off" placeholder="p*2 + cr*0.04 + c*8" aria-describedby="set-default-expr-hint"></textarea>
      <p class="field-hint" id="set-default-expr-hint">仅用于未单独配置计费的模型；支持三元表达式、比较与逻辑运算、括号与字符串；例如 <span class="mono">p*2 + cr*0.04 + c*8</span></p>
      <p class="field-error" data-error-for="default_expr" role="alert"></p>
    </div>
    <details class="set-billing-help">
      <summary><span class="set-billing-help-caret" aria-hidden="true">${icon('chevron-right', 14)}</span><span class="set-billing-help-title">变量与函数帮助</span><span class="set-billing-help-hint">p / c / cr · weekday / hour / tier</span></summary>
      <div class="set-billing-help-body">
        <div class="adm-help-chips" aria-label="表达式变量与函数帮助">
          <div class="adm-help-chips-group"><span class="adm-help-chips-title">变量</span>${varChips}</div>
          <div class="adm-help-chips-group"><span class="adm-help-chips-title">函数</span>${funcChips}</div>
        </div>
      </div>
    </details>
    <div id="adm-sample" class="adm-sample"></div>
    <div class="adm-advanced-box">
      <div class="adm-advanced-head"><span class="adm-adv-tag">${icon('lock', 12)}<span>高级</span></span><span>quota 换算</span></div>
      <div class="adm-form-grid">
        <div class="field">
          <label class="field-label" for="set-quota-per-unit">每元 quota <span class="req">*</span></label>
          <input id="set-quota-per-unit" name="quota_per_unit" data-field="quota_per_unit" class="input" type="number" inputmode="numeric" min="1" max="1000000000" step="1">
          <p class="field-hint">默认 1,000,000 quota = ¥1；已有历史数据（日志、订阅或令牌用量）时不可修改，只能重新导入或新建数据库；空库/无历史数据时可修改</p>
          <p class="field-error" data-error-for="quota_per_unit" role="alert"></p>
        </div>
        <div class="field">
          <div class="adm-field-note">${icon('info', 14)}<div>当前 <span class="mono">1 元 = <b id="adm-qpu-current">—</b> quota</span>（已保存值）；已有历史数据时该字段不可修改；空库修改并保存后，示例估算会按新配置重新计算</div></div>
        </div>
      </div>
    </div>
  </section>`;
}

function basicPanelHtml() {
  return `<section class="adm-panel" id="adm-basic-panel" aria-labelledby="adm-basic-title">
    <div class="adm-panel-head">
      <span class="adm-panel-ico is-blue" aria-hidden="true">${icon('settings', 18)}</span>
      <div class="adm-panel-headmain"><h2 class="adm-panel-title" id="adm-basic-title">基础设置</h2><p class="adm-panel-sub">站点名称与业务时区；时区决定「今天」的边界，影响自然日统计、每日额度重置、cron 调度与计费时段</p></div>
    </div>
    <div class="adm-form-grid">
      <div class="field span-2">
        <label class="field-label" for="set-site-name">站点名称 <span class="req">*</span></label>
          <input id="set-site-name" name="site_name" data-field="site_name" class="input" type="text" maxlength="40" autocomplete="off" placeholder="${esc(BRAND.defaultName)}">
        <p class="field-hint">显示在页面标题与品牌位置，1–40 个字符</p>
        <p class="field-error" data-error-for="site_name" role="alert"></p>
      </div>
      <div class="field span-2">
        <label class="field-label" for="set-timezone">业务时区 <span class="adm-opt-tag">高级</span></label>
        <select id="set-timezone" name="timezone_offset" data-field="timezone_offset" class="select">${tzOptionsHtml()}</select>
        <p class="field-hint">用于自然日统计、每日额度重置、规则 cron 与计费表达式中的 hour / weekday；历史日志的时间戳不会被改写</p>
        <p class="field-error" data-error-for="timezone_offset" role="alert"></p>
      </div>
    </div>
    <div class="adm-notice is-warning">${icon('alert', 15)}<div><b>修改时区属于敏感操作：</b>「今日」消费、每日预算重置与日界都会改变；例如从 UTC+08:00 改为 UTC+00:00，原本今天 00:00–08:00 的消费会归入前一天；请在低峰期修改，并确认业务实际所在时区</div></div>
  </section>`;
}

function routingPanelHtml() {
  return `<section class="adm-panel" id="adm-routing-panel" aria-labelledby="adm-routing-title">
    <div class="adm-panel-head">
      <span class="adm-panel-ico is-amber" aria-hidden="true">${icon('route', 18)}</span>
      <div class="adm-panel-headmain"><h2 class="adm-panel-title" id="adm-routing-title">路由与熔断</h2><p class="adm-panel-sub">渠道连续失败达到阈值后自动熔断；冷却期内请求会跳过该渠道，冷却结束后自动探测恢复</p></div>
    </div>
    <div class="adm-form-grid">
      <div class="field">
        <label class="field-label" for="set-auto-ban-threshold">自动熔断阈值 <span class="req">*</span></label>
        <div class="adm-input-suffix">
          <input id="set-auto-ban-threshold" name="auto_ban_threshold" data-field="auto_ban_threshold" class="input" type="number" inputmode="numeric" min="1" max="100" step="1">
          <span class="suffix">次</span>
        </div>
        <p class="field-hint">连续失败达到此次数后熔断（1–100，默认 5）；仅对开启「自动熔断」的渠道生效</p>
        <p class="field-error" data-error-for="auto_ban_threshold" role="alert"></p>
      </div>
      <div class="field">
        <label class="field-label" for="set-auto-ban-cooldown">熔断冷却时间 <span class="req">*</span></label>
        <div class="adm-input-suffix">
          <input id="set-auto-ban-cooldown" name="auto_ban_cooldown_sec" data-field="auto_ban_cooldown_sec" class="input" type="number" inputmode="numeric" min="0" max="86400" step="1">
          <span class="suffix">秒</span>
        </div>
        <p class="field-hint">0–86400 秒；冷却结束后自动尝试恢复；也可在渠道管理页手动「解除熔断」立即恢复</p>
        <p class="field-error" data-error-for="auto_ban_cooldown_sec" role="alert"></p>
      </div>
    </div>
  </section>`;
}

function budgetPanelHtml() {
  return `<section class="adm-panel" id="adm-budget-panel" aria-labelledby="adm-budget-title">
    <div class="adm-panel-head">
      <span class="adm-panel-ico is-mint" aria-hidden="true">${icon('wallet', 18)}</span>
      <div class="adm-panel-headmain"><h2 class="adm-panel-title" id="adm-budget-title">默认日预算</h2><p class="adm-panel-sub">新建成员时自动创建的默认每日预算；不会追溯修改已有成员与令牌的当前预算</p></div>
    </div>
    <div class="adm-form-grid">
      <div class="field">
        <label class="field-label" for="set-default-budget">默认每日预算 <span class="req">*</span></label>
        <div class="input-affix">
          <span class="affix">¥</span>
          <input id="set-default-budget" name="default_daily_budget" data-field="default_daily_budget" class="input" type="number" inputmode="decimal" min="0" max="1000000000" step="0.01">
        </div>
        <p class="field-hint">仅影响之后新建的成员及默认计划；设为 0 时不分配预算（调用会被预算策略拦截）</p>
        <p class="field-error" data-error-for="default_daily_budget" role="alert"></p>
      </div>
      <div class="field">
        <div class="adm-plan-chip">
          <span class="adm-plan-chip-k">${icon('layers', 14)}<span>默认计划</span></span>
          <span class="adm-plan-chip-v" id="adm-plan-name">—</span>
          <span class="adm-plan-chip-hint">保存后计划名称同步为「每日 ¥X」</span>
        </div>
      </div>
    </div>
  </section>`;
}

function healthPanelHtml() {
  return `<section class="adm-panel adm-panel-health" id="adm-health-panel" aria-labelledby="adm-health-title">
    <div class="adm-panel-head">
      <span class="adm-panel-ico is-violet" aria-hidden="true">${icon('activity', 18)}</span>
      <div class="adm-panel-headmain"><h2 class="adm-panel-title" id="adm-health-title">运行状态</h2><p class="adm-panel-sub">服务健康、内存预算、数据库、调度器、渠道与规则引擎</p></div>
      <button type="button" class="icon-btn sm bare adm-health-refresh" data-action="refresh-health" aria-label="刷新健康状态" title="刷新健康状态">${icon('refresh', 16)}</button>
    </div>
    <div id="adm-health-body"><div class="adm-health-loading"><span class="skeleton" style="height:54px;border-radius:12px"></span><span class="skeleton" style="height:120px;border-radius:12px;margin-top:10px"></span></div></div>
  </section>`;
}

function accountPanelHtml() {
  const u = (ctxRef && ctxRef.user) || {};
  const name = u.display_name || u.username || '管理员';
  const role = Number(u.role) >= 100 ? '管理员' : '成员';
  return `<section class="adm-panel adm-panel-account" id="adm-account-panel" aria-labelledby="adm-account-title">
    <div class="adm-panel-head">
      <span class="adm-panel-ico is-rose" aria-hidden="true">${icon('lock', 18)}</span>
      <div class="adm-panel-headmain"><h2 class="adm-panel-title" id="adm-account-title">账户安全</h2><p class="adm-panel-sub">修改当前登录管理员的密码；此操作独立于上方设置保存，不会触发设置提交</p></div>
      <span class="badge badge-neutral">${icon('shield', 12)} 敏感操作</span>
    </div>
    <div class="adm-account-grid">
      <div class="adm-account-card">
        ${renderAvatar(name, { size: 46, ring: true })}
        <div class="adm-account-info">
          <div class="adm-account-name">${esc(name)}<span class="badge badge-blue">${esc(role)}</span></div>
          <div class="adm-account-sub">@${esc(u.username || '—')}${u.email ? ` · ${esc(u.email)}` : ''}</div>
          <div class="adm-account-note">${icon('info', 13)}<span>密码修改成功后，当前会话会立即失效，需要使用新密码重新登录</span></div>
        </div>
      </div>
      <form class="adm-form adm-password-form" id="adm-password-form" novalidate>
        <div class="adm-form-error" role="alert" hidden></div>
        <div class="adm-success-box" id="adm-pwd-success" role="status" hidden></div>
        <div class="adm-form-grid">
          <div class="field span-2">
            <label class="field-label" for="pwd-current">当前密码 <span class="req">*</span></label>
            <input id="pwd-current" name="current_password" data-field="current_password" class="input" type="password" autocomplete="current-password" maxlength="128" placeholder="输入当前登录密码">
            <p class="field-error" data-error-for="current_password" role="alert"></p>
          </div>
          <div class="field">
            <label class="field-label" for="pwd-new">新密码 <span class="req">*</span></label>
            <input id="pwd-new" name="new_password" data-field="new_password" class="input" type="password" autocomplete="new-password" maxlength="128" placeholder="8–128 位">
            <p class="field-hint">8–128 位，建议混合字母、数字与符号</p>
            <p class="field-error" data-error-for="new_password" role="alert"></p>
          </div>
          <div class="field">
            <label class="field-label" for="pwd-confirm">确认新密码 <span class="req">*</span></label>
            <input id="pwd-confirm" name="confirm_password" data-field="confirm_password" class="input" type="password" autocomplete="new-password" maxlength="128" placeholder="再次输入新密码">
            <p class="field-error" data-error-for="confirm_password" role="alert"></p>
          </div>
        </div>
        <div class="adm-password-actions">
          <span class="adm-password-note">${icon('shield', 13)}<span>修改后需重新登录；当前未保存的设置修改不会保留</span></span>
          <button type="submit" class="btn btn-danger" data-password-submit>${icon('lock', 15)}<span>更新密码并重新登录</span></button>
        </div>
      </form>
    </div>
  </section>`;
}

function renderBody() {
  const body = $('#adm-settings-body');
  if (!body || !state.settings) return;
  const billing = state.settings.billing || {};
  const vars = Array.isArray(billing.variables) && billing.variables.length ? billing.variables : FALLBACK_VARS;
  const funcs = Array.isArray(billing.functions) && billing.functions.length ? billing.functions : FALLBACK_FUNCS;
  body.innerHTML = `
    <div class="adm-settings-error" id="adm-settings-error" role="alert" hidden></div>
    <form class="adm-settings-form" id="adm-settings-form" novalidate>
      ${billingPanelHtml(vars, funcs)}
      <div class="adm-settings-grid">
        <div class="adm-settings-col">
          ${basicPanelHtml()}
          ${routingPanelHtml()}
        </div>
        <div class="adm-settings-col">
          ${budgetPanelHtml()}
          ${healthPanelHtml()}
        </div>
      </div>
    </form>
    ${accountPanelHtml()}`;
  fillForm(state.settings);
}

/* --------------------------------------------------------------------------
 * Form read & fill
 * ------------------------------------------------------------------------ */
function readSettingsForm() {
  const val = (id) => { const el = document.getElementById(id); return el ? String(el.value) : ''; };
  const numOrNull = (raw) => { const t = String(raw).trim(); if (t === '') return null; const n = Number(t); return Number.isFinite(n) ? n : null; };
  const tzRaw = val('set-timezone');
  const budgetRaw = val('set-default-budget').trim();
  return {
    site_name: val('set-site-name').trim(),
    timezone_offset: tzRaw === '' ? null : Number(tzRaw),
    quota_per_unit: numOrNull(val('set-quota-per-unit')),
    default_daily_budget: budgetRaw === '' ? null : Number(budgetRaw),
    // The settings page only edits the default fallback expression. Per-model expressions are
    // owned by the models API and must never be sent (or cleared) from here.
    billing: {
      default_expr: val('set-default-expr').trim(),
    },
    routing: {
      auto_ban_threshold: numOrNull(val('set-auto-ban-threshold')),
      auto_ban_cooldown_sec: numOrNull(val('set-auto-ban-cooldown')),
    },
  };
}

function fillForm(settings) {
  if (!settings) return;
  state.settings = settings;
  state.estimate = null;
  const set = (id, value) => { const el = document.getElementById(id); if (el) el.value = value === null || value === undefined ? '' : String(value); };
  set('set-site-name', settings.site_name || '');
  set('set-timezone', String(num(settings.timezone_offset, 8)));
  set('set-quota-per-unit', String(num(settings.quota_per_unit, 1000000)));
  set('set-default-budget', settings.default_daily_budget !== null && settings.default_daily_budget !== undefined ? String(settings.default_daily_budget) : '');
  const billing = settings.billing || {};
  set('set-default-expr', billing.default_expr || '');
  const routing = settings.routing || {};
  set('set-auto-ban-threshold', String(num(routing.auto_ban_threshold, 5)));
  set('set-auto-ban-cooldown', String(num(routing.auto_ban_cooldown_sec, 300)));
  const exprs = billing.expressions && typeof billing.expressions === 'object' && !Array.isArray(billing.expressions) ? billing.expressions : {};
  const countEl = $('#set-configured-count');
  if (countEl) countEl.textContent = String(Object.keys(exprs).length);
  const qpu = num(settings.quota_per_unit, 1000000);
  const qpuEl = $('#adm-qpu-current');
  if (qpuEl) qpuEl.textContent = formatNumber(qpu);
  const planEl = $('#adm-plan-name');
  if (planEl) planEl.textContent = settings.default_plan_name || '—';
  clearSettingsErrors();
  renderSample();
  renderHealth();
  state.baseline = readSettingsForm();
  state.snapshot = JSON.stringify(state.baseline);
  state.dirty = false;
  updateDirtyUI();
}

/* --------------------------------------------------------------------------
 * Sample estimate
 * ------------------------------------------------------------------------ */
function renderSample() {
  const box = $('#adm-sample');
  if (!box) return;
  const billing = state.settings && state.settings.billing ? state.settings.billing : {};
  const sample = state.estimate || billing.sample || null;
  const qpu = num(state.settings && state.settings.quota_per_unit, 1000000);
  const defaultExpr = String(billing.default_expr || '').trim();
  if (!sample || typeof sample !== 'object' || sample.quota === null || sample.quota === undefined) {
    box.innerHTML = `<div class="adm-sample-head"><span class="adm-sample-title">${icon('sparkles', 15)}<span>示例估算</span></span><span class="badge badge-neutral">暂无估算</span></div>
      <p class="adm-sample-note">无法按当前保存的配置估算示例；请修正默认兜底表达式并保存成功后重试</p>`;
    return;
  }
  const p = num(sample.p, 1000000);
  const c = num(sample.c, 100000);
  const cr = num(sample.cr, 500000);
  const sampleExpr = sample.expression ? String(sample.expression) : '';
  const usingDefault = !!state.estimate || billing.source === 'default' || !sampleExpr || !defaultExpr || sampleExpr.trim() === defaultExpr;
  const shownExpr = usingDefault ? defaultExpr : '';
  box.innerHTML = `<div class="adm-sample-head">
      <span class="adm-sample-title">${icon('sparkles', 15)}<span>示例估算</span></span>
      <span class="adm-sample-badge">${usingDefault ? '按已保存的默认兜底表达式与当前时间估算 · 保存后刷新' : '按已保存的计费配置与当前时间估算 · 保存后刷新'}</span>
    </div>
    <div class="adm-sample-grid">
      <div class="adm-sample-inputs">
        <div class="adm-sample-input"><span class="k">输入 <code>p</code></span><span class="v mono">${esc(formatNumber(p))}</span></div>
        <div class="adm-sample-input"><span class="k">输出 <code>c</code></span><span class="v mono">${esc(formatNumber(c))}</span></div>
        <div class="adm-sample-input"><span class="k">缓存命中 <code>cr</code></span><span class="v mono">${esc(formatNumber(cr))}</span></div>
      </div>
      <div class="adm-sample-arrow" aria-hidden="true">${icon('arrow-right', 18)}</div>
      <div class="adm-sample-result">
        <div class="adm-sample-yuan">${esc(formatMoney(sample.yuan, 4))}</div>
        <div class="adm-sample-meta">
          <span>quota <b class="mono">${esc(formatNumber(sample.quota))}</b></span>
          <span class="adm-sample-tier">${icon('clock', 12)}tier <b>${esc(sample.tier || 'default')}</b></span>
        </div>
      </div>
    </div>
    <div class="adm-sample-note">示例用量：输入 1,000,000（未命中缓存）+ 缓存命中 500,000 + 输出 100,000 tokens；1 元 = ${esc(formatNumber(qpu))} quota；修改默认兜底表达式并保存成功后刷新此估算；按模型计费请在模型管理中维护${shownExpr ? `；当前示例使用：<code class="adm-sample-expr" title="${esc(shownExpr)}">${esc(truncate(shownExpr, 68))}</code>` : ''}</div>`;
}

/** Estimate the saved default fallback expression via the models API.
 *  Falls back to GET /settings billing.sample when the endpoint is unavailable. */
async function refreshDefaultEstimate() {
  if (!alive || !state || !state.settings) return;
  const billing = state.settings.billing || {};
  const expr = String(billing.default_expr || '').trim();
  if (!expr) { state.estimate = null; renderSample(); return; }
  try {
    const resp = await api('/api/admin/models/estimate', { method: 'POST', body: { mode: 'default' } });
    if (!alive || !state) return;
    const sample = resp && resp.sample;
    state.estimate = sample && sample.quota !== null && sample.quota !== undefined ? sample : null;
  } catch {
    if (!alive || !state) return;
    state.estimate = null;
  }
  renderSample();
}

/* --------------------------------------------------------------------------
 * Health card
 * ------------------------------------------------------------------------ */
function healthBadge(h) {
  const healthy = !!h && h.status === 'ok' && !(h.db && h.db.ok === false);
  const degraded = healthy && (
    (h.channels && Number(h.channels.auto_banned) > 0) ||
    (h.scheduler && h.scheduler.running === false) ||
    (h.mods && Number(h.mods.errors) > 0)
  );
  if (!healthy) return { key: 'down', label: '服务异常', badge: 'badge-danger', dot: 'is-bad' };
  if (degraded) return { key: 'warn', label: '需要关注', badge: 'badge-warning', dot: 'is-warn' };
  return { key: 'ok', label: '运行正常', badge: 'badge-success', dot: 'is-ok' };
}

function renderHealth() {
  const box = $('#adm-health-body');
  if (!box) return;
  const h = state.health;
  if (!h || typeof h !== 'object') {
    box.innerHTML = `<div class="state is-compact adm-empty"><span class="state-icon">${icon('activity', 20)}</span><div class="state-title">暂无健康数据</div><p class="state-desc">点击右上角刷新按钮重新获取服务运行状态</p></div>`;
    return;
  }
  const meta = healthBadge(h);
  const rssRaw = num(h.rss_mb, 0);
  const usedRaw = num(h.memory_used_mb, rssRaw);
  const rss = usedRaw > 0 ? usedRaw : rssRaw;
  const budget = num(h.memory_budget_mb, 150) || 150;
  const privateMetric = String(h.memory_metric || 'rss') === 'private_commit';
  const rssTitle = privateMetric
    ? `私有内存 ${rss.toFixed(1)} MB / 内存预算 ${budget} MB（进程工作集 RSS ${rssRaw.toFixed(1)} MB，含共享页）`
    : `RSS ${rss.toFixed(1)} MB / 内存预算 ${budget} MB`;
  const rssPct = Math.max(0, Math.min(100, (rss / budget) * 100));
  const rssTone = rssPct >= 92 ? 'danger' : rssPct >= 75 ? 'warning' : 'normal';
  const dbOk = !(h.db && h.db.ok === false);
  const dbSize = h.db && h.db.size_mb !== undefined && h.db.size_mb !== null ? formatNumber(h.db.size_mb, 2) : null;
  const sched = h.scheduler || {};
  const running = !!sched.running;
  const lastTick = num(sched.last_tick_at);
  const tickCount = num(sched.tick_count);
  const schedErr = sched.last_error ? String(sched.last_error) : '';
  const channels = h.channels || {};
  const chEnabled = num(channels.enabled);
  const chTotal = num(channels.total);
  const chBanned = num(channels.auto_banned);
  const mods = h.mods || {};
  const modEnabled = num(mods.enabled);
  const modErrors = num(mods.errors);
  const updatedTs = state.healthUpdatedAt ? Math.floor(state.healthUpdatedAt / 1000) : 0;
  const conc = h.concurrency && typeof h.concurrency === 'object' ? h.concurrency : null;
  const concEnabled = !conc || conc.enabled !== false;
  const concActive = num(conc && conc.in_flight);
  const concGlobal = num(conc && conc.global_limit, 64);
  const concPerToken = num(conc && conc.per_token_limit, 24);
  const concWaiting = num(conc && conc.waiting);
  const concPeak = num(conc && conc.peak);
  const concRejected = num(conc && conc.rejected);
  const concQueued = num(conc && conc.queued_total);
  const concTimeout = num(conc && conc.queue_timeout_sec, 45);
  const concTitle = conc
    ? `全局在途 ${concActive} / ${concGlobal} 路；单令牌上限 ${concPerToken} 路；排队上限 ${concTimeout} 秒；累计排队 ${concQueued} 次，最长等待 ${formatNumber(conc.max_wait_ms || 0, 0)} ms；累计拒绝 ${concRejected} 次`
    : '服务尚未提供并发指标';
  box.innerHTML = `<div class="adm-health">
    <div class="adm-health-top">
      <span class="badge ${meta.badge}"><span class="dot"></span>${esc(meta.label)}</span>
      <span class="adm-health-version">${esc(BRAND.name)} v${esc(h.version || (state.settings && state.settings.version) || '—')}</span>
      <span class="adm-health-time">${updatedTs ? `更新于 ${esc(formatTime(updatedTs, { seconds: true }))}` : ''}</span>
    </div>
<div class="adm-rss" title="${esc(rssTitle)}">
  <div class="adm-rss-head">
    <span class="adm-rss-label">${icon('cpu', 14)}<span>内存占用</span><span class="adm-rss-budget">预算 ${esc(formatNumber(budget, 0))} MB</span></span>
    <span class="adm-rss-val"><b>${esc(formatNumber(rss, 1))} MB</b> <span>/ ${esc(formatNumber(budget, 0))} MB</span></span>
  </div>
  <div class="adm-progress lg tone-${rssTone}" role="progressbar" aria-label="内存预算使用率" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(rssPct)}"><i style="width:${rssPct.toFixed(1)}%"></i></div>
  <div class="adm-rss-foot">已使用内存预算的 <b>${esc(formatNumber(rssPct, 1))}%</b>${rssPct >= 90 ? ` · 接近 ${esc(formatNumber(budget, 0))} MB 预算上限，请关注` : rssPct >= 75 ? ' · 使用率偏高，请留意' : ' · 余量充足'}${privateMetric ? ` · 私有内存口径（不含共享页）；工作集 RSS ${esc(formatNumber(rssRaw, 1))} MB` : ''}</div>
</div>
    <div class="adm-health-grid">
      <div class="adm-health-item"><span class="k">数据库</span><span class="v ${dbOk ? 'is-ok' : 'is-bad'}">${dbOk ? '正常' : '异常'}${dbSize !== null ? ` · ${esc(dbSize)} MB` : ''}</span></div>
      <div class="adm-health-item"><span class="k">运行时长</span><span class="v">${esc(formatUptime(h.uptime_seconds))}</span></div>
      <div class="adm-health-item"><span class="k">调度器</span><span class="v ${running ? 'is-ok' : 'is-bad'}">${running ? '运行中' : '已停止'}${lastTick ? ` · 最近 tick ${esc(relativeTime(lastTick, '—'))}` : ''}</span></div>
      <div class="adm-health-item"><span class="k">调度累计</span><span class="v">${esc(formatNumber(tickCount))} 次</span></div>
      <div class="adm-health-item"><span class="k">渠道</span><span class="v ${chBanned > 0 ? 'is-warn' : ''}">启用 ${esc(formatNumber(chEnabled))} / ${esc(formatNumber(chTotal))}${chBanned > 0 ? ` · 熔断 ${esc(formatNumber(chBanned))}` : ' · 无熔断'}</span></div>
      <div class="adm-health-item"><span class="k">规则</span><span class="v ${modErrors > 0 ? 'is-bad' : ''}">启用 ${esc(formatNumber(modEnabled))} · ${modErrors > 0 ? `错误 ${esc(formatNumber(modErrors))}` : '无错误'}</span></div>
      <div class="adm-health-item" title="${esc(concTitle)}"><span class="k">并发保护</span><span class="v ${concRejected > 0 ? 'is-warn' : ''}">${concEnabled ? '已启用' : '已关闭'}${conc ? ` · 在途 ${esc(formatNumber(concActive))} / ${esc(formatNumber(concGlobal))}` : ''}</span></div>
      <div class="adm-health-item" title="${esc(concTitle)}"><span class="k">并发详情</span><span class="v">${conc ? `单 Key ${esc(formatNumber(concPerToken))} · 等待 ${esc(formatNumber(concWaiting))} · 排队 ${esc(formatNumber(concQueued))} · 拒绝 ${esc(formatNumber(concRejected))}` : '—'}</span></div>
    </div>
    ${schedErr ? `<div class="adm-notice is-danger adm-health-alert">${icon('alert', 15)}<div><b>调度器错误：</b>${esc(schedErr)}</div></div>` : ''}
    <div class="adm-health-foot">
      <button type="button" class="btn btn-outline btn-sm" data-action="refresh-health">${icon('refresh', 14)}<span>刷新健康状态</span></button>
      <a class="btn-link" href="#/channels">渠道管理 ${icon('arrow-right', 12)}</a>
      <a class="btn-link" href="#/mods">规则中心 ${icon('arrow-right', 12)}</a>
    </div>
  </div>`;
}

function updateHealthButton() {
  if (!root || !state) return;
  root.querySelectorAll('[data-action="refresh-health"]').forEach((btn) => {
    if (btn.classList.contains('adm-health-refresh')) {
      btn.disabled = !!state.healthBusy;
      btn.classList.toggle('is-spinning', !!state.healthBusy);
      btn.title = state.healthBusy ? '正在刷新健康状态…' : '刷新健康状态';
    } else {
      btn.disabled = !!state.healthBusy;
    }
  });
}

async function refreshHealth() {
  if (!alive || !state || state.healthBusy) return;
  state.healthBusy = true;
  updateHealthButton();
  try {
    const health = await api('/api/health', { skipAuthRedirect: true });
    if (!alive) return;
    state.health = health || null;
    state.healthUpdatedAt = Date.now();
    if (state.settings) state.settings.health = state.health;
    renderHealth();
    toast('健康状态已更新', 'success');
  } catch (err) {
    if (alive) toast((err && err.message) || '刷新健康状态失败，请稍后重试', 'error');
  } finally {
    if (state) state.healthBusy = false;
    if (alive) updateHealthButton();
  }
}

/* --------------------------------------------------------------------------
 * Dirty tracking & save bar
 * ------------------------------------------------------------------------ */
function updateDirtyUI() {
  if (!root || !state) return;
  const dirty = !!state.dirty;
  const saving = !!state.saving;
  const bar = $('#adm-savebar');
  if (bar) {
    bar.hidden = !(dirty || saving);
    bar.classList.toggle('has-dirty', dirty && !saving);
  }
  const pill = $('#adm-dirty-pill');
  if (pill) pill.hidden = !dirty || saving;
  root.querySelectorAll('[data-save-btn]').forEach((btn) => {
    const label = btn.querySelector('span:not(.spinner)');
    if (label && btn.dataset.baseLabel === undefined) btn.dataset.baseLabel = label.textContent || '保存设置';
    btn.disabled = saving || !dirty;
    btn.title = saving ? '正在保存…' : (!dirty ? '当前没有未保存的修改' : '保存设置');
    if (label) label.textContent = saving ? '保存中…' : (btn.dataset.baseLabel || '保存设置');
    let spinner = btn.querySelector('.spinner');
    if (saving && !spinner) {
      spinner = document.createElement('span');
      spinner.className = 'spinner sm';
      btn.prepend(spinner);
    } else if (!saving && spinner) {
      spinner.remove();
    }
  });
}

function markDirty() {
  if (!state || !state.baseline) return;
  const current = readSettingsForm();
  state.dirty = JSON.stringify(current) !== JSON.stringify(state.baseline);
  updateDirtyUI();
}

function clearFieldErrors(form) {
  if (!form) return;
  form.querySelectorAll('.field-error').forEach((el) => { el.textContent = ''; });
  form.querySelectorAll('.is-invalid').forEach((el) => el.classList.remove('is-invalid'));
}

function hideBanners() {
  ['#adm-settings-error', '#adm-billing-error'].forEach((sel) => {
    const el = $(sel);
    if (el) { el.hidden = true; el.textContent = ''; }
  });
}

function clearSettingsErrors() {
  hideBanners();
  clearFieldErrors($('#adm-settings-form'));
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
    try { first.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch { /* noop */ }
  }
}

function readField(form, name) {
  const el = form.querySelector(`[name="${name}"]`);
  if (!el) return '';
  return el.value === null || el.value === undefined ? '' : String(el.value);
}

/* --------------------------------------------------------------------------
 * Save
 * ------------------------------------------------------------------------ */
function validateForm(current) {
  const errors = {};
  const site = current.site_name;
  if (!site) errors.site_name = '请输入站点名称';
  else if (site.length > 40) errors.site_name = '站点名称不能超过 40 个字符';
  if (!Number.isInteger(current.timezone_offset) || current.timezone_offset < -12 || current.timezone_offset > 14) errors.timezone_offset = '请选择有效的业务时区（UTC-12 至 UTC+14）';
  if (!Number.isInteger(current.quota_per_unit) || current.quota_per_unit < 1 || current.quota_per_unit > 1000000000) errors.quota_per_unit = '每元 quota 需为 1–1,000,000,000 之间的整数';
  if (current.default_daily_budget === null || !Number.isFinite(current.default_daily_budget) || current.default_daily_budget < 0 || current.default_daily_budget > 1000000000) errors.default_daily_budget = '请输入 0–1,000,000,000 之间的默认日预算（元）';
  if (!Number.isInteger(current.routing.auto_ban_threshold) || current.routing.auto_ban_threshold < 1 || current.routing.auto_ban_threshold > 100) errors.auto_ban_threshold = '自动熔断阈值需为 1–100 之间的整数';
  if (!Number.isInteger(current.routing.auto_ban_cooldown_sec) || current.routing.auto_ban_cooldown_sec < 0 || current.routing.auto_ban_cooldown_sec > 86400) errors.auto_ban_cooldown_sec = '熔断冷却秒数需为 0–86400 之间的整数';
  if (!current.billing.default_expr) errors.default_expr = '默认兜底表达式不能为空';
  return { errors };
}

function showValidationErrors({ errors }) {
  const form = $('#adm-settings-form');
  if (!form) return;
  clearFieldErrors(form);
  Object.keys(errors).forEach((key) => {
    const errEl = form.querySelector(`[data-error-for="${key}"]`);
    if (errEl) errEl.textContent = errors[key];
    form.querySelectorAll(`[data-field="${key}"]`).forEach((el) => el.classList.add('is-invalid'));
  });
  const first = form.querySelector('.is-invalid');
  if (first) {
    try { first.focus({ preventScroll: false }); } catch { /* noop */ }
    try { first.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch { /* noop */ }
  }
  toast('请检查标红的字段后再保存', 'error');
}

function showSaveError(message, err = null) {
  const form = $('#adm-settings-form');
  const code = err && err.code ? String(err.code) : '';
  const isQuotaLock = code === 'quota_per_unit_locked'
    || ((err && err.status === 409) && /quota|每元|历史|数据库/i.test(message))
    || /quota_per_unit|每元\s*quota|历史数据/i.test(message);
  const isBilling = isQuotaLock || /计费|表达式|billing|兜底/i.test(message);
  const box = isBilling ? $('#adm-billing-error') : $('#adm-settings-error');
  if (box) {
    box.hidden = false;
    box.innerHTML = `${icon('alert-circle', 15)}<span></span>`;
    box.querySelector('span').textContent = message;
    try { box.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch { /* noop */ }
  }
  if (form && isBilling) {
    if (/默认(计费|兜底)表达式/.test(message)) {
      const el = form.querySelector('#set-default-expr');
      if (el) el.classList.add('is-invalid');
      const errEl = form.querySelector('[data-error-for="default_expr"]');
      if (errEl) errEl.textContent = message;
      try { el?.focus({ preventScroll: false }); } catch { /* noop */ }
    }
    if (isQuotaLock) {
      const el = form.querySelector('#set-quota-per-unit');
      if (el) {
        el.classList.add('is-invalid');
        try { el.focus({ preventScroll: false }); } catch { /* noop */ }
        try { el.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch { /* noop */ }
      }
      const errEl = form.querySelector('[data-error-for="quota_per_unit"]');
      if (errEl) errEl.textContent = message;
    }
  }
}

async function saveSettings() {
  if (!alive || !state || state.saving) return;
  if (!state.loaded || !state.settings) return;
  if (!state.dirty) { toast('当前没有未保存的修改', 'info'); return; }
  hideBanners();
  const current = readSettingsForm();
  const validation = validateForm(current);
  if (Object.keys(validation.errors).length) {
    showValidationErrors(validation);
    return;
  }
  const base = state.baseline || readSettingsForm();
  const payload = {};
  if (current.site_name !== base.site_name) payload.site_name = current.site_name;
  if (current.timezone_offset !== base.timezone_offset) payload.timezone_offset = current.timezone_offset;
  if (current.quota_per_unit !== base.quota_per_unit) payload.quota_per_unit = current.quota_per_unit;
  if (current.default_daily_budget !== base.default_daily_budget) payload.default_daily_budget = current.default_daily_budget;
  // Only the fallback expression is owned by this page. Per-model expressions live in the
  // models API; never send `billing.expressions` from settings (it would overwrite them).
  if (current.billing.default_expr !== base.billing.default_expr) {
    payload.billing = { default_expr: current.billing.default_expr };
  }
  const routing = {};
  if (current.routing.auto_ban_threshold !== base.routing.auto_ban_threshold) routing.auto_ban_threshold = current.routing.auto_ban_threshold;
  if (current.routing.auto_ban_cooldown_sec !== base.routing.auto_ban_cooldown_sec) routing.auto_ban_cooldown_sec = current.routing.auto_ban_cooldown_sec;
  if (Object.keys(routing).length) payload.routing = routing;
  if (!Object.keys(payload).length) {
    state.dirty = false;
    updateDirtyUI();
    toast('没有需要保存的变更', 'info');
    return;
  }
  state.saving = true;
  updateDirtyUI();
  const scrollY = window.scrollY || window.pageYOffset || 0;
  try {
    const resp = await api('/api/admin/settings', { method: 'PUT', body: payload });
    if (!alive) return;
    const next = resp && typeof resp === 'object' ? resp : state.settings;
    state.settings = next;
    state.health = next.health || state.health;
    state.healthUpdatedAt = Date.now();
    state.saving = false;
    fillForm(next);
    refreshDefaultEstimate();
    try { window.scrollTo({ top: scrollY, left: 0, behavior: 'auto' }); } catch { /* noop */ }
    toast((resp && resp.message) || '设置已保存', 'success');
    if (ctxRef && typeof ctxRef.refreshShell === 'function') {
      try { Promise.resolve(ctxRef.refreshShell()).catch(() => {}); } catch { /* noop */ }
    }
  } catch (err) {
    if (!alive) return;
    state.saving = false;
    updateDirtyUI();
    const message = ((err && err.message) || '保存设置失败，请稍后重试').replace(/默认计费表达式/g, '默认兜底表达式');
    showSaveError(message, err);
    toast(message, 'error');
  }
}

async function discardChanges() {
  if (!alive || !state || state.saving || !state.dirty) return;
  const ok = await confirmDialog({
    title: '放弃未保存的修改？',
    message: '将还原为上次保存成功的设置，当前所有未保存的输入都会丢失',
    confirmText: '放弃修改',
    danger: true,
    icon: 'rotate',
  });
  if (!ok || !alive || !state.settings) return;
  fillForm(state.settings);
  refreshDefaultEstimate();
  toast('已还原为上次保存的设置', 'info');
}

/* --------------------------------------------------------------------------
 * Account password
 * ------------------------------------------------------------------------ */
async function submitPassword(form) {
  if (!alive || !state || state.passwordBusy) return;
  clearFieldErrors(form);
  const errBox = form.querySelector('.adm-form-error');
  if (errBox) { errBox.hidden = true; errBox.textContent = ''; }
  const successBox = form.querySelector('#adm-pwd-success');
  if (successBox) successBox.hidden = true;
  const current = readField(form, 'current_password');
  const next = readField(form, 'new_password');
  const confirm = readField(form, 'confirm_password');
  const errors = {};
  if (!current) errors.current_password = '请输入当前密码';
  if (!next) errors.new_password = '请输入新密码';
  else if (next.length < 8 || next.length > 128) errors.new_password = '新密码长度需为 8–128 位';
  else if (next === current) errors.new_password = '新密码不能与当前密码相同';
  if (!confirm) errors.confirm_password = '请再次输入新密码';
  else if (confirm !== next) errors.confirm_password = '两次输入的新密码不一致';
  if (Object.keys(errors).length) { applyFieldErrors(form, errors); return; }
  const btn = form.querySelector('[data-password-submit]');
  const original = btn ? btn.innerHTML : '';
  state.passwordBusy = true;
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `<span class="spinner sm"></span><span>正在更新…</span>`;
  }
  try {
    const resp = await api('/api/auth/change-password', { method: 'POST', body: { current_password: current, new_password: next } });
    if (!alive) return;
    state.forceLeave = true;
    try { form.reset(); } catch { /* noop */ }
    if (successBox) {
      successBox.hidden = false;
      successBox.innerHTML = `${icon('check-circle', 16)}<div><b>密码已更新</b>：${esc((resp && resp.message) || '请重新登录')}；正在前往登录页…</div>`;
    }
    toast((resp && resp.message) || '密码已更新，请重新登录', 'success');
    state.redirectTimer = setTimeout(() => { try { window.location.replace('/login'); } catch { /* noop */ } }, 1500);
  } catch (err) {
    if (!alive) return;
    const message = (err && err.message) || '修改密码失败，请稍后重试';
    if (err && err.status === 400 && /当前密码|密码错误|原密码/.test(message)) {
      applyFieldErrors(form, { current_password: message });
    } else if (errBox) {
      errBox.hidden = false;
      errBox.innerHTML = `${icon('alert-circle', 15)}<span></span>`;
      errBox.querySelector('span').textContent = message;
      try { errBox.scrollIntoView({ block: 'nearest' }); } catch { /* noop */ }
    }
    if (btn && btn.isConnected) { btn.disabled = false; btn.innerHTML = original; }
  } finally {
    if (state) state.passwordBusy = false;
    if (state && btn && btn.isConnected && !state.forceLeave) { btn.disabled = false; btn.innerHTML = original; }
  }
}

/* --------------------------------------------------------------------------
 * Load
 * ------------------------------------------------------------------------ */
async function load() {
  if (!alive || !state) return;
  state.loading = true;
  state.error = '';
  const body = $('#adm-settings-body');
  if (body) body.innerHTML = settingsSkeleton();
  state.dirty = false;
  updateDirtyUI();
  updateHealthButton();
  try {
    const data = await api('/api/admin/settings');
    if (!alive || !state) return;
    state.settings = data && typeof data === 'object' ? data : {};
    state.health = state.settings.health || null;
    state.healthUpdatedAt = Date.now();
    state.loaded = true;
    state.loading = false;
    state.estimate = null;
    renderBody();
    refreshDefaultEstimate();
    updateHealthButton();
  } catch (err) {
    if (!alive || !state) return;
    state.loaded = false;
    state.loading = false;
    state.error = (err && err.message) || '加载系统设置失败，请稍后重试';
    if (body) body.innerHTML = errorHtml(state.error);
    updateDirtyUI();
  }
}

/* --------------------------------------------------------------------------
 * Events
 * ------------------------------------------------------------------------ */
function onRootClick(event) {
  if (!alive || !root || !state) return;
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
  const actionEl = target.closest('[data-action]');
  if (!actionEl || !root.contains(actionEl)) return;
  const action = actionEl.dataset.action;

  if (action === 'retry-settings') { event.preventDefault(); load(); return; }
  if (action === 'refresh-health') { event.preventDefault(); refreshHealth(); return; }
  if (action === 'discard') { event.preventDefault(); discardChanges(); return; }
  if (action === 'fill-default-expr') {
    event.preventDefault();
    const el = $('#set-default-expr');
    if (el) {
      el.value = DEFAULT_BILLING_FALLBACK;
      el.classList.remove('is-invalid');
      const errEl = root.querySelector('[data-error-for="default_expr"]');
      if (errEl) errEl.textContent = '';
      hideBanners();
      markDirty();
      try { el.focus({ preventScroll: false }); } catch { /* noop */ }
    }
    toast('已填入兜底公式，保存后生效', 'info');
    return;
  }
}

function onRootInput(event) {
  if (!alive || !root || !state) return;
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (target.closest('#adm-settings-form')) {
    if (target.classList.contains('is-invalid')) target.classList.remove('is-invalid');
    const field = target.closest('.field');
    const errEl = field ? field.querySelector('.field-error') : null;
    if (errEl) errEl.textContent = '';
    if (!state.saving) hideBanners();
    markDirty();
  } else if (target.closest('#adm-password-form')) {
    target.classList.remove('is-invalid');
    const form = target.closest('#adm-password-form');
    const key = target.getAttribute('name');
    const errEl = form && key ? form.querySelector(`[data-error-for="${key}"]`) : null;
    if (errEl) errEl.textContent = '';
    const errBox = form ? form.querySelector('.adm-form-error') : null;
    if (errBox && !state.passwordBusy) errBox.hidden = true;
  }
}

function onRootChange(event) {
  if (!alive || !root || !state) return;
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (target.closest('#adm-settings-form')) {
    if (!state.saving) hideBanners();
    markDirty();
  }
}

function onRootSubmit(event) {
  if (!alive || !root || !state) return;
  const form = event.target;
  if (!(form instanceof Element)) return;
  if (form.id === 'adm-settings-form') {
    event.preventDefault();
    saveSettings();
  } else if (form.id === 'adm-password-form') {
    event.preventDefault();
    submitPassword(form);
  }
}

function onBeforeUnload(event) {
  if (state && state.dirty && !state.forceLeave) {
    event.preventDefault();
    event.returnValue = '';
    return '';
  }
  return undefined;
}

async function onRouteGuard() {
  // SPA navigation does not fire beforeunload; app.js asks this guard before
  // switching routes.  Keep the user on the page unless they explicitly
  // confirm discarding the unsaved settings edits.
  if (!alive || !state || !state.dirty || state.forceLeave) return true;
  const ok = await confirmDialog({
    title: '放弃未保存的修改？',
    message: '系统设置中有尚未保存的修改，离开后这些修改将丢失。',
    confirmText: '放弃并离开',
    cancelText: '留在本页',
    danger: true,
    icon: 'rotate',
  });
  if (!ok || !alive || !state) return false;
  state.dirty = false;
  state.forceLeave = true;
  updateDirtyUI();
  return true;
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
  root.addEventListener('submit', onRootSubmit);
  window.addEventListener('beforeunload', onBeforeUnload);
  if (ctxRef && typeof ctxRef.setRouteGuard === 'function') ctxRef.setRouteGuard(onRouteGuard);
  updateDirtyUI();
  await load();
}

export function destroy() {
  alive = false;
  window.removeEventListener('beforeunload', onBeforeUnload);
  if (ctxRef && typeof ctxRef.setRouteGuard === 'function') ctxRef.setRouteGuard(null);
  if (state && state.redirectTimer) { clearTimeout(state.redirectTimer); state.redirectTimer = null; }
  try { closeAllModals(); } catch { /* noop */ }
  if (root) {
    root.removeEventListener('click', onRootClick);
    root.removeEventListener('input', onRootInput);
    root.removeEventListener('change', onRootChange);
    root.removeEventListener('submit', onRootSubmit);
  }
  root = null;
  state = null;
}
