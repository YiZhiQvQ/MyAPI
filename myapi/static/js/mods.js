/* ==========================================================================
 * MyAPI Admin · mods.js
 * 规则中心：概览 / 规则卡片 / 启用开关 / 声明式 when+then 编辑（模板 + 帮助）/
 * JS 脚本编辑（模板 + 宿主 API 帮助）/ 内置规则配置 / 立即执行（真实生效）/
 * 删除自定义规则 / 最近执行记录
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
  formatNumber,
  formatMoney,
  formatDateTime,
  relativeTime,
} from './core.js';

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
    mods: [],
    runs: [],
    meta: { scheduler: {}, conditionHelp: FALLBACK_CONDITION_HELP, actionHelp: FALLBACK_ACTION_HELP, jsTemplate: FALLBACK_JS_TEMPLATE, dailyBudgetOverview: null, raw: {} },
    runFilter: 'all',
    runsExpanded: false,
    quotaPerUnit: 1000000,
    loaded: false,
    loading: true,
    error: '',
    busy: new Set(),
  };
}

/* --------------------------------------------------------------------------
 * Labels / status metadata
 * ------------------------------------------------------------------------ */
const TRIGGER_LABELS = { request: '每次请求', schedule: '定时调度', both: '请求 + 调度' };
const TRIGGER_SHORT = { request: '请求', schedule: '调度', both: '请求 + 调度', manual: '手动' };
const SCOPE_LABELS = { request: '请求上下文', tokens: '逐令牌检查', channels: '逐渠道检查', subscriptions: '逐订阅检查' };
const KIND_INFO = {
  builtin: { label: '内置', badge: 'badge-neutral', tile: 'is-violet', icon: 'shield' },
  declarative: { label: '声明式', badge: 'badge-blue', tile: 'is-blue', icon: 'code' },
  javascript: { label: 'JS 脚本', badge: 'badge-cyan', tile: 'is-cyan', icon: 'zap' },
};

function runInfo(status) {
  const key = String(status || '').toLowerCase();
  if (key === 'ok' || key === 'success') return { tone: 'ok', label: '成功', badge: 'badge-success', icon: 'check-circle' };
  if (key === 'skipped' || key === 'skip') return { tone: 'skipped', label: '已跳过', badge: 'badge-info', icon: 'info' };
  if (key === 'error' || key === 'failed' || key === 'fail') return { tone: 'error', label: '失败', badge: 'badge-danger', icon: 'alert' };
  return { tone: 'neutral', label: key || '未知状态', badge: 'badge-neutral', icon: 'info' };
}

function kindInfo(kind) {
  return KIND_INFO[kind] || { label: kind || '规则', badge: 'badge-neutral', tile: 'is-muted', icon: 'code' };
}

/* --------------------------------------------------------------------------
 * Fallback help data (used only when the backend does not provide meta[*])
 * ------------------------------------------------------------------------ */
const FALLBACK_CONDITION_HELP = [
  { key: 'always', label: '始终命中（缺省 when={} 等价于 always）', example: '{"always":true}' },
  { key: 'all / any / not', label: '组合条件：全部满足 / 任一满足 / 取反（可嵌套）', example: '{"all":[{"model":"my-model"},{"any":[{"hour_range":[9,12]},{"weekday_range":[6,7]}]}]}' },
  { key: 'model', label: '模型等于指定值', example: '{"model":"my-model"}' },
  { key: 'modelStartsWith', label: '模型以指定前缀开头', example: '{"modelStartsWith":"my-"}' },
  { key: 'user / user_in', label: '按员工用户名匹配（in 为数组）', example: '{"user_in":["user04","user05"]}' },
  { key: 'token_name', label: '按 API Key 名称匹配', example: '{"token_name":"user04"}' },
  { key: 'hour_in / hour_range', label: '按本地小时匹配；range 为左闭右开', example: '{"hour_range":[9,12]}' },
  { key: 'weekday_range', label: '按星期匹配（周一=1，周日=7，两端包含）', example: '{"weekday_range":[1,5]}' },
  { key: 'token_used_today_gte', label: '有效当日已用额度 ≥ 阈值（quota）', example: '{"token_used_today_gte":50000000}' },
  { key: 'quota_used_percent_gte', label: '当前订阅预算使用率 ≥ 百分比', example: '{"quota_used_percent_gte":97}' },
  { key: 'channel_name / request_path', label: '按渠道名 / 请求接口路径匹配', example: '{"request_path":"/v1/messages"}' },
  { key: 'field / op / value', label: '通用写法：field 可为 model、user、user_id、token_name、token_id、hour、weekday、request_path、channel_name、token_used_today、quota_used_percent、stream；op 支持 eq、ne、gt、gte、lt、lte、in、contains、startswith、endswith、regex', example: '{"field":"model","op":"eq","value":"my-model"}' },
];

const FALLBACK_ACTION_HELP = [
  { type: 'request.set_model', label: '改写请求模型', example: '{"type":"request.set_model","value":"my-model"}' },
  { type: 'request.set_param', label: '改写请求参数（支持点路径）', example: '{"type":"request.set_param","path":"temperature","value":0.2}' },
  { type: 'request.set_header', label: '追加发往上游的请求头', example: '{"type":"request.set_header","name":"x-trace-source","value":"myapi"}' },
  { type: 'route.force_channel', label: '强制优先使用某渠道（名称或 id）', example: '{"type":"route.force_channel","channel":"Deepseek"}' },
  { type: 'route.priority_replace', label: '仅本次请求临时改写渠道优先级', example: '{"type":"route.priority_replace","channel":"MiniMax","priority":5}' },
  { type: 'reject', label: '直接拒绝请求（返回指定状态码）', example: '{"type":"reject","status":429,"message":"当前时段暂停使用，请稍后再试","code":"time_window_blocked"}' },
  { type: 'usage.multiply', label: '叠加计费倍率（如 2 表示双倍计费）', example: '{"type":"usage.multiply","value":2}' },
  { type: 'on_error.retry_with', label: '失败时优先改用指定渠道重试', example: '{"type":"on_error.retry_with","channel":"Deepseek"}' },
  { type: 'token.disable / token.enable', label: '定时启用/停用令牌（scope=tokens）', example: '{"type":"token.disable"}' },
  { type: 'subscription.reset', label: '定时重置订阅用量（scope=subscriptions）', example: '{"type":"subscription.reset"}' },
  { type: 'channel.disable / channel.enable', label: '定时启用/停用渠道（scope=channels）', example: '{"type":"channel.disable"}' },
  { type: 'channel.set_priority', label: '定时调整渠道优先级（scope=channels）', example: '{"type":"channel.set_priority","priority":1}' },
];

const FALLBACK_JS_TEMPLATE = [
  '// 可用钩子：onRequest(ctx) / onRoute(ctx, channels) / onResponse(ctx, resp) / onUsage(ctx, usage) / onSchedule(ctx)',
  '// 宿主 API：api.log(msg)、api.getOption(key)、api.setOption(key, value)、api.getChannel(id)、',
  '//          api.setChannelPriority(id, priority)、api.getToken(id)、api.setTokenStatus(id, status)、',
  '//          api.getUser(id)、api.addAudit({action, summary, target_type, target_id})',
  'function onRequest(ctx) {',
  "  api.log('model=' + ctx.request.model + ' user=' + ctx.user.username + ' hour=' + ctx.hour);",
  '  // 示例：对 test-user 员工在 22:00–07:00 拒绝请求',
  "  // if (ctx.user.username === 'test-user' && (ctx.hour >= 22 || ctx.hour < 7)) {",
  "  //   ctx.reject = { status: 403, message: '当前时段不可用', code: 'time_blocked' };",
  '  // }',
  '}',
  '',
].join('\n');

const JS_HOST_API = [
  ['api.log(msg) / api.notify(msg)', '写入运行日志 / 通知摘要'],
  ['api.getOption(key) / api.getOptions()', '读取单个 / 全部系统选项'],
  ['api.setOption(key, value)', '写入持久化选项（禁止修改 system.secret_key）'],
  ['api.getChannel(id)', '读取渠道快照（不含密钥）'],
  ['api.setChannelPriority(id, priority)', '调整渠道优先级（-1000–1000）'],
  ['api.getToken(id)', '读取令牌快照（不含密钥）'],
  ['api.setTokenStatus(id, status)', '启用 / 停用令牌（1 / 2）'],
  ['api.getUser(id)', '读取员工快照'],
  ['api.addAudit({action, summary, target_type, target_id})', '写入审计日志'],
];

const JS_HOOKS = [
  ['onRequest(ctx)', '请求进入后、选渠道前：可改 ctx.body、ctx.route、ctx.upstream_headers、ctx.usage_multiplier，或设置 ctx.reject = {status, message, code}'],
  ['onRoute(ctx, channels)', '重排候选渠道：返回渠道 id 数组或渠道对象数组；返回空则保持当前顺序'],
  ['onResponse(ctx, resp)', '拿到上游响应后：可改 ctx.usage / ctx.usage_multiplier，或返回 {usage:{...}}'],
  ['onUsage(ctx, usage)', '计费前修改 usage 并 return usage；ctx.usage_multiplier 生效'],
  ['onSchedule(ctx)', '定时钩子：ctx={now, mod}；返回字符串或 {summary, detail} 对象'],
];

/* --------------------------------------------------------------------------
 * Declarative & JS templates
 * ------------------------------------------------------------------------ */
const DECL_TEMPLATES = [
  {
    id: 'force-channel',
    label: '按用户强制渠道',
    name: '按用户强制渠道',
    description: '把指定员工（示例 user01、user02）的请求强制优先路由到 Deepseek 渠道',
    trigger: 'request', scope: 'request', schedule_every: 0, cron_expr: '',
    when: { user_in: ['user01', 'user02'] },
    then: [{ type: 'route.force_channel', channel: 'Deepseek' }],
    hint: '请将 when.user_in 中的用户名与 then.channel 的渠道名（或渠道 id）替换为实际值；渠道不存在时该动作会失败并写入运行记录',
  },
  {
    id: 'work-hours',
    label: '非工作时段拒绝',
    name: '非工作时段拒绝请求',
    description: '每天 00:00–09:00 与 18:00–24:00 拒绝请求（按本地时区）；可按需补充 weekday_range 仅限制工作日',
    trigger: 'request', scope: 'request', schedule_every: 0, cron_expr: '',
    when: { any: [{ hour_range: [0, 9] }, { hour_range: [18, 24] }] },
    then: [{ type: 'reject', status: 403, message: '当前为非工作时段，请在工作时间使用', code: 'off_hours' }],
    hint: 'hour_range 为左闭右开区间，如 [9,12] 表示 9:00–11:59；reject.status 取 400–599',
  },
  {
    id: 'peak-multiplier',
    label: '高峰计费倍率',
    name: '高峰时段计费倍率',
    description: '工作日 09:00–12:00 的调用按 1.5 倍计费；其他时段按正常价格',
    trigger: 'request', scope: 'request', schedule_every: 0, cron_expr: '',
    when: { all: [{ weekday_range: [1, 5] }, { hour_range: [9, 12] }] },
    then: [{ type: 'usage.multiply', value: 1.5 }],
    hint: 'weekday_range 两端都包含（周一=1，周日=7）；usage.multiply.value 为大于 0 的倍率（最大 1000）',
  },
  {
    id: 'daily-cap',
    label: '每日预算封顶（逐令牌）',
    name: '每日预算封顶（逐令牌）',
    description: '每分钟检查每个启用令牌的预算使用率，达到 100% 时停用令牌并标记为预算自动停用；次日由「每日订阅重置」恢复',
    trigger: 'schedule', scope: 'tokens', schedule_every: 60, cron_expr: '',
    when: { quota_used_percent_gte: 100 },
    then: [{ type: 'token.disable' }],
    hint: 'quota_used_percent_gte 基于当前订阅预算使用率；token.disable 仅可用于 scope=tokens 的定时/混合规则；系统已内置更完整的「每日预算封顶（按员工预算）」规则，通常无需重复创建',
  },
  {
    id: 'subscription-reset',
    label: '每日订阅重置',
    name: '每日订阅重置（自定义示例）',
    description: '每天 00:00–00:59 每 5 分钟将到期的日/周/月订阅用量归零（重复执行是幂等的）',
    trigger: 'schedule', scope: 'subscriptions', schedule_every: 300, cron_expr: '',
    when: { hour_range: [0, 1] },
    then: [{ type: 'subscription.reset' }],
    hint: '系统已内置「每日订阅重置」规则并处理周期边界；此模板仅用于演示或自定义重置窗口；subscription.reset 仅可用于 scope=subscriptions',
  },
  {
    id: 'allow-all',
    label: '无条件放行',
    name: '无条件放行（空白模板）',
    description: '不设条件、不执行动作的空白规则，适合作为起点：when 为 {} 表示始终命中，then 为 [] 表示不执行任何动作',
    trigger: 'request', scope: 'request', schedule_every: 0, cron_expr: '',
    when: {},
    then: [],
    hint: '空 then 不会产生任何副作用；可先保存，再逐步添加条件与动作',
  },
];

function jsTemplates() {
  const base = (state && state.meta && state.meta.jsTemplate) || FALLBACK_JS_TEMPLATE;
  return [
    { id: 'base', label: '基础模板（请求日志）', description: '后端提供的基础模板：在每次请求时记录员工与模型，不改变请求', script: base, trigger: 'request', scope: 'request' },
    {
      id: 'reject-night',
      label: '请求拦截示例（onRequest）',
      description: '对 test-user 员工在 22:00–07:00 拒绝请求',
      script: "function onRequest(ctx) {\n  if (ctx.user.username === 'test-user' && (ctx.hour >= 22 || ctx.hour < 7)) {\n    ctx.reject = { status: 403, message: '当前时段不可用', code: 'time_blocked' };\n  }\n}\n",
      trigger: 'request', scope: 'request',
    },
    {
      id: 'schedule-probe',
      label: '定时任务示例（onSchedule）',
      description: '每 5 分钟读取一次渠道快照并写入审计日志（不会发网络请求）',
      script: "function onSchedule(ctx) {\n  const ch = api.getChannel(1);\n  if (!ch) return { summary: '渠道 #1 不存在', detail: {} };\n  api.addAudit({ action: 'mod.probe', summary: '定时巡检渠道 ' + ch.name, target_type: 'channel', target_id: ch.id });\n  return { summary: '已巡检渠道 ' + ch.name, detail: { channel_id: ch.id, at: ctx.now } };\n}\n",
      trigger: 'schedule', scope: 'channels', schedule_every: 300, cron_expr: '',
    },
  ];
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

function cardsSkeleton(n = 3) {
  return `<div class="adm-mod-list adm-skel-mods" aria-hidden="true">${Array.from({ length: n }, () => `
    <div class="adm-mod adm-mod-sk">
      <div class="adm-mod-top">
        <span class="skeleton skeleton-square" style="width:38px;height:38px;border-radius:12px"></span>
        <span class="adm-skel-lines" style="flex:1"><span class="skeleton skeleton-text" style="width:34%"></span><span class="skeleton skeleton-text" style="width:70%;margin-top:8px"></span><span class="skeleton skeleton-text" style="width:52%;margin-top:8px"></span></span>
        <span class="skeleton adm-skel-pill" style="width:38px;height:22px"></span>
      </div>
      <span class="skeleton" style="height:52px;border-radius:12px"></span>
      <span class="skeleton" style="height:32px;width:58%;border-radius:999px"></span>
    </div>`).join('')}</div>`;
}

function runsSkeleton(n = 4) {
  return `<div class="adm-skel" aria-hidden="true">${Array.from({ length: n }, () => `
    <div class="adm-skel-row">
      <span class="skeleton skeleton-circle adm-skel-av" style="width:28px;height:28px"></span>
      <span class="adm-skel-lines"><span class="skeleton skeleton-text" style="width:36%"></span><span class="skeleton skeleton-text" style="width:58%"></span></span>
      <span class="skeleton adm-skel-pill short"></span>
    </div>`).join('')}</div>`;
}

function errorStateHtml(message) {
  return `<div class="adm-card"><div class="state is-error adm-empty" role="alert">
    <span class="state-icon">${icon('alert', 22)}</span>
    <div class="state-title">规则中心加载失败</div>
    <p class="state-desc">${esc(message || '请检查网络连接后重试')}</p>
    <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="retry">${icon('refresh', 15)}重新加载</button></div>
  </div></div>`;
}

function truncate(text, max = 80) {
  const s = String(text === null || text === undefined ? '' : text);
  return s.length > max ? `${s.slice(0, max)}…` : s;
}

function formatInterval(sec) {
  const s = Math.max(0, Math.round(num(sec)));
  if (s > 0 && s % 86400 === 0) return `${s / 86400} 天`;
  if (s > 0 && s % 3600 === 0) return `${s / 3600} 小时`;
  if (s > 0 && s % 60 === 0) return `${s / 60} 分钟`;
  return `${s} 秒`;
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
  const formId = `adm-mod-form-${++formSeq}`;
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

function helpListHtml(items, keyField) {
  return (items || []).map((item) => {
    const key = item && (item[keyField] || item.key || item.type || '');
    const label = item && item.label ? item.label : '';
    const example = item && item.example ? item.example : '';
    return `<div class="adm-help-item">
      <div class="adm-help-head"><span class="adm-help-key">${esc(key)}</span><span class="adm-help-label">${esc(label)}</span></div>
      ${example ? `<code class="adm-help-example">${esc(example)}</code>` : ''}
    </div>`;
  }).join('');
}

/* --------------------------------------------------------------------------
 * Page shell
 * ------------------------------------------------------------------------ */
function shellHtml() {
  return `<div class="adm-page adm-mods">
    <header class="adm-head">
      <div class="adm-head-main">
        <h1 class="adm-title">规则中心</h1>
        <p class="adm-sub">管理定时任务与请求规则</p>
      </div>
      <div class="adm-actions">
        <button type="button" class="icon-btn bare adm-refresh" data-action="refresh" aria-label="刷新规则与执行记录" title="刷新">${icon('refresh', 18)}</button>
        <button type="button" class="btn btn-primary" data-action="add-rule">${icon('plus', 16)}<span>新建规则</span></button>
      </div>
    </header>
    <section class="adm-stats" id="adm-mod-stats" aria-label="规则引擎概览"></section>
    <div id="adm-mod-alert"></div>
    <div id="adm-mod-list" aria-live="polite"></div>
    <section class="adm-card adm-runs" id="adm-runs" aria-label="最近执行记录">
      <div class="adm-runs-head">
        <div class="adm-runs-title-wrap">
          <h2 class="adm-card-title">最近执行记录</h2>
          <p class="adm-card-sub" id="adm-runs-sub">调度、手动与请求触发的执行结果 · 最多展示最近 50 条</p>
        </div>
        <div class="adm-runs-tools">
          <label class="adm-filter">
            <span class="adm-filter-label">规则</span>
            <select id="adm-run-filter" class="select adm-select-sm" aria-label="按规则筛选运行记录"><option value="all">全部规则</option></select>
          </label>
          <button type="button" class="icon-btn sm bare adm-refresh adm-refresh-runs" data-action="refresh" aria-label="刷新执行记录" title="刷新执行记录">${icon('refresh', 16)}</button>
        </div>
      </div>
      <div id="adm-runs-list"></div>
    </section>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Overview
 * ------------------------------------------------------------------------ */
function startOfToday() {
  const d = new Date();
  d.setHours(0, 0, 0, 0);
  return Math.floor(d.getTime() / 1000);
}

function renderStats() {
  const box = $('#adm-mod-stats');
  if (!box) return;
  if (!state.loaded) {
    if (state.loading) { box.hidden = false; box.innerHTML = statsSkeleton(); }
    else { box.hidden = true; box.innerHTML = ''; }
    return;
  }
  box.hidden = false;
  const mods = state.mods;
  const runs = state.runs;
  const sched = state.meta.scheduler || {};
  const enabled = mods.filter((m) => Number(m.enabled) === 1).length;
  const builtin = mods.filter((m) => m.kind === 'builtin').length;
  const custom = mods.length - builtin;
  const running = !!sched.running;
  const lastTick = num(sched.last_tick_at);
  const tickCount = num(sched.tick_count);
  const todayStart = startOfToday();
  const todayRuns = runs.filter((r) => num(r.created_at) >= todayStart);
  const todayFailed = todayRuns.filter((r) => r.status === 'error').length;
  const latestErrRun = runs.find((r) => r.status === 'error');
  const schedErr = sched.last_error ? String(sched.last_error) : '';
  const errText = latestErrRun
    ? `${latestErrRun.mod_name || '规则'}：${latestErrRun.summary || '执行失败'}`
    : (schedErr || '');
  const hasErr = !!errText;
  box.innerHTML = `
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">启用规则</span><span class="adm-stat-ico is-blue">${icon('shield', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatNumber(enabled))}<span class="adm-stat-unit">/ ${esc(formatNumber(mods.length))} 条</span></div>
      <div class="adm-stat-sub">内置 ${builtin} 条 · 自定义 ${custom} 条 · 按优先级升序执行</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">调度器</span><span class="adm-stat-ico ${running ? 'is-mint' : 'is-amber'}">${icon('clock', 16)}</span></div>
      <div class="adm-stat-val adm-sched-val">${running ? '<span class="adm-live-dot" aria-hidden="true"></span>运行中' : '已停止'}</div>
      <div class="adm-stat-sub">${running
        ? `最近 tick ${lastTick ? esc(relativeTime(lastTick, '—')) : '等待首次调度'} · 累计 ${esc(formatNumber(tickCount))} 次`
        : '定时规则不会自动触发，仍可手动执行'}</div>
    </div>
    <div class="adm-stat">
      <div class="adm-stat-head"><span class="adm-stat-label">今日执行</span><span class="adm-stat-ico is-violet">${icon('activity', 16)}</span></div>
      <div class="adm-stat-val">${esc(formatNumber(todayRuns.length))}<span class="adm-stat-unit">次</span></div>
      <div class="adm-stat-sub">其中失败 ${esc(formatNumber(todayFailed))} 次 · 基于最近 ${esc(formatNumber(runs.length))} 条运行记录</div>
    </div>
    <div class="adm-stat${hasErr ? ' is-warn' : ''}">
      <div class="adm-stat-head"><span class="adm-stat-label">最近错误</span><span class="adm-stat-ico ${hasErr ? 'is-amber' : 'is-mint'}">${icon(hasErr ? 'alert' : 'check-circle', 16)}</span></div>
      <div class="adm-stat-val${hasErr ? ' is-warning-text' : ' is-success-text'}">${hasErr ? '需要关注' : '一切正常'}</div>
      <div class="adm-stat-sub adm-stat-ellipsis" title="${esc(errText)}">${esc(hasErr ? errText : '调度器与规则执行均无异常')}</div>
    </div>`;
}

function renderAlert() {
  const box = $('#adm-mod-alert');
  if (!box || !state) return;
  if (!state.loaded) { box.innerHTML = ''; return; }
  const sched = state.meta.scheduler || {};
  const notices = [];
  if (sched.last_error) {
    notices.push(`<div class="adm-notice is-danger" role="alert">${icon('alert', 16)}<div><b>调度器最近错误：</b>${esc(String(sched.last_error))}</div></div>`);
  }
  if (!sched.running) {
    notices.push(`<div class="adm-notice is-warning">${icon('alert', 16)}<div><b>调度器当前已停止：</b>定时规则（schedule / both）不会自动触发，请求型规则与手动执行仍可用；请检查服务启动日志或稍后刷新</div></div>`);
  }
  box.innerHTML = notices.join('');
}

/* --------------------------------------------------------------------------
 * Rule cards
 * ------------------------------------------------------------------------ */
function scheduleText(mod) {
  const every = num(mod.schedule_every);
  const cron = String(mod.cron_expr || '').trim();
  if (every > 0) return `每 ${formatInterval(every)}`;
  if (cron) return `cron ${cron}`;
  return '';
}

function triggerChipsHtml(mod) {
  const chips = [];
  const trigger = String(mod.trigger || '');
  chips.push(`<span class="adm-tag">${icon(trigger === 'request' ? 'zap' : 'clock', 12)}${esc(TRIGGER_LABELS[trigger] || trigger || '未知触发')}</span>`);
  if (trigger !== 'request') {
    const s = scheduleText(mod);
    if (s) chips.push(`<span class="adm-tag is-mono">${esc(s)}</span>`);
  }
  chips.push(`<span class="adm-tag">${icon('layers', 12)}${esc(SCOPE_LABELS[mod.scope] || mod.scope || '—')}</span>`);
  chips.push(`<span class="adm-tag">${icon('flag', 12)}优先级 ${esc(String(mod.priority === undefined || mod.priority === null ? '—' : mod.priority))}</span>`);
  return chips.join('');
}

function dailyBudgetOverview() {
  const ov = state && state.meta && state.meta.dailyBudgetOverview;
  return ov && typeof ov === 'object' && !Array.isArray(ov) ? ov : null;
}

function budgetYuanLabel(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return String(value === undefined || value === null ? '' : value);
  return formatMoney(n, Number.isInteger(n) ? 0 : 2);
}

// Text shared by the date-cap rule card and the builtin edit modal, e.g.
// "按员工每日预算执行 · 26 人（¥50 × 25，¥10 × 1）".  The overview is a
// read-only snapshot from GET /api/admin/mods meta.daily_budget_overview.
function dailyBudgetOverviewText() {
  const ov = dailyBudgetOverview();
  if (!ov) return '';
  const employees = num(ov.employees);
  if (!employees) {
    const def = Number(ov.default_budget);
    return Number.isFinite(def)
      ? `按员工每日预算执行 · 暂无有效日预算员工（默认 ${budgetYuanLabel(def)}）`
      : '按员工每日预算执行 · 暂无有效日预算员工';
  }
  let parts = [];
  const counts = ov.counts_by_budget && typeof ov.counts_by_budget === 'object' && !Array.isArray(ov.counts_by_budget)
    ? ov.counts_by_budget
    : null;
  if (counts) {
    parts = Object.keys(counts)
      .filter((k) => Number(counts[k]) > 0)
      .map((k) => `${budgetYuanLabel(k)} × ${formatNumber(counts[k])}`);
  }
  if (!parts.length && Array.isArray(ov.budgets)) {
    const tally = new Map();
    for (const b of ov.budgets) {
      const key = String(b && b.daily_budget_yuan !== undefined ? b.daily_budget_yuan : '');
      if (key === '') continue;
      tally.set(key, (tally.get(key) || 0) + 1);
    }
    parts = Array.from(tally.entries()).map(([k, n]) => `${budgetYuanLabel(k)} × ${formatNumber(n)}`);
  }
  return `按员工每日预算执行 · ${formatNumber(employees)} 人${parts.length ? `（${parts.join('，')}）` : ''}`;
}

function configSummary(mod) {
  const cfg = (mod.config && typeof mod.config === 'object' && !Array.isArray(mod.config)) ? mod.config : {};
  const type = String(mod.builtin_key || '');
  const qpu = state.quotaPerUnit || 1000000;
  if (type === 'daily_cap') {
    return dailyBudgetOverviewText() || '按员工每日预算执行（预算来源：员工与额度 → 每日预算）';
  }
  if (type === 'minimax_priority') {
    const parts = [];
    if (cfg.channel_id !== undefined) parts.push(`渠道 #${cfg.channel_id}`);
    if (cfg.threshold_percent !== undefined) parts.push(`阈值 ${cfg.threshold_percent}%`);
    if (cfg.normal_priority !== undefined || cfg.demote_priority !== undefined) parts.push(`正常 ${cfg.normal_priority === undefined ? '—' : cfg.normal_priority} / 降级 ${cfg.demote_priority === undefined ? '—' : cfg.demote_priority}`);
    return parts.length ? parts.join(' · ') : '使用默认配置';
  }
  if (type === 'subscription_reset') return '按订阅周期自动重置，无需额外配置';
  const keys = Object.keys(cfg);
  if (!keys.length) return '';
  let text = '';
  try { text = JSON.stringify(cfg); } catch { text = ''; }
  return text ? `config: ${truncate(text, 90)}` : '';
}

function lastRunHtml(mod) {
  if (!mod.last_run_at) {
    return `<div class="adm-mod-run is-never">
      <span class="adm-mod-run-ico">${icon('clock', 15)}</span>
      <div class="adm-mod-run-main">
        <div class="adm-mod-run-line"><span class="adm-mod-run-status">尚未执行</span></div>
        <div class="adm-mod-run-summary">${mod.trigger === 'request' ? '将在下一次匹配的请求经过路由时执行；也可点击「立即执行」用示例上下文试运行' : '等待调度器触发，或点击「立即执行」立即运行一次'}</div>
      </div>
    </div>`;
  }
  const info = runInfo(mod.last_status);
  const dur = num(mod.last_duration_ms);
  const message = String(mod.last_message || '');
  return `<div class="adm-mod-run is-${info.tone}">
    <span class="adm-mod-run-ico">${icon(info.icon, 15)}</span>
    <div class="adm-mod-run-main">
      <div class="adm-mod-run-line">
        <span class="adm-mod-run-status">上次执行 · ${esc(info.label)}</span>
        <span class="adm-mod-run-time" title="${esc(formatDateTime(mod.last_run_at, { seconds: true }))}">${esc(relativeTime(mod.last_run_at, '—'))}${dur > 0 ? ` · ${esc(formatNumber(dur))} ms` : ''}</span>
      </div>
      <div class="adm-mod-run-summary">${esc(message || (info.tone === 'ok' ? '执行成功' : info.tone === 'skipped' ? '本次执行已跳过' : '执行失败，未返回摘要信息'))}</div>
    </div>
  </div>`;
}

function modCardHtml(mod) {
  const id = Number(mod.id);
  const kind = String(mod.kind || 'declarative');
  const info = kindInfo(kind);
  const enabled = Number(mod.enabled) === 1;
  const isBuiltin = kind === 'builtin';
  const isMinimax = isBuiltin && mod.builtin_key === 'minimax_priority';
  const minimaxOff = isMinimax && !enabled;
  const lastBad = mod.last_status === 'error';
  const summary = isBuiltin ? configSummary(mod) : '';
  return `<article class="adm-mod${enabled ? '' : ' is-off'}" data-mod-id="${id}" aria-label="规则 ${esc(mod.name || '')}">
    <div class="adm-mod-top">
      <span class="adm-mod-tile ${info.tile}" aria-hidden="true">${icon(isBuiltin ? 'shield' : (kind === 'javascript' ? 'zap' : 'code'), 18)}</span>
      <div class="adm-mod-main">
        <div class="adm-mod-title-row">
          <h2 class="adm-mod-name">${esc(mod.name || '未命名规则')}</h2>
          <span class="badge ${info.badge}" title="${esc(mod.kind_label || info.label)}">${esc(info.label)}</span>
          ${enabled ? '' : '<span class="badge badge-neutral"><span class="dot"></span>已停用</span>'}
          ${lastBad ? '<span class="badge badge-danger"><span class="dot"></span>上次执行失败</span>' : ''}
          ${enabled && !lastBad && mod.last_status === 'skipped' ? '<span class="badge badge-info"><span class="dot"></span>上次已跳过</span>' : ''}
        </div>
        ${mod.description ? `<p class="adm-mod-desc">${esc(mod.description)}</p>` : ''}
        <div class="adm-mod-triggers">${triggerChipsHtml(mod)}</div>
        ${summary ? `<div class="adm-mod-config"><span class="adm-mod-config-k">${icon('settings', 12)}<span>当前配置</span></span><span class="adm-mod-config-v">${esc(summary)}</span></div>` : ''}
        ${minimaxOff ? `<div class="adm-notice is-warning adm-mod-tip">${icon('alert', 15)}<div><b>MiniMax 规则当前已停用</b>：启用后将每分钟探测 MiniMax 周额度，达到阈值时自动降低渠道优先级，回落后恢复；若 Docker 部署使用 MiniMax 渠道，建议启用<button type="button" class="btn-link adm-inline-enable" data-action="toggle" data-id="${id}">立即启用 ${icon('arrow-right', 12)}</button></div></div>` : ''}
      </div>
      <div class="adm-mod-switch">
        <button type="button" class="switch" role="switch" aria-checked="${enabled ? 'true' : 'false'}" aria-label="${enabled ? '停用' : '启用'}规则：${esc(mod.name || '')}" data-action="toggle" data-id="${id}" title="${enabled ? '点击停用规则' : '点击启用规则'}"><span class="sr-only">启用状态</span></button>
        <span class="adm-mod-switch-label">${enabled ? '已启用' : '已停用'}</span>
      </div>
    </div>
    ${lastRunHtml(mod)}
    <div class="adm-mod-foot">
      <button type="button" class="btn btn-outline btn-sm" data-action="edit" data-id="${id}">${icon('edit', 14)}<span>编辑</span></button>
      <button type="button" class="btn btn-soft btn-sm" data-action="run" data-id="${id}">${icon('play', 14)}<span>立即执行</span></button>
      <button type="button" class="btn btn-ghost btn-sm" data-action="runs" data-id="${id}">${icon('list', 14)}<span>运行记录</span></button>
      ${isBuiltin
        ? `<span class="adm-foot-spacer"></span><span class="adm-foot-meta">${icon('lock', 12)} 内置规则仅可调整启用、调度与配置</span>`
        : `<span class="adm-foot-spacer"></span><button type="button" class="icon-btn sm bare adm-act is-danger" data-action="delete" data-id="${id}" aria-label="删除规则：${esc(mod.name || '')}" title="删除规则">${icon('trash', 16)}</button>`}
    </div>
  </article>`;
}

function renderMods() {
  const box = $('#adm-mod-list');
  if (!box) return;
  if (!state.loaded) {
    box.innerHTML = state.loading ? cardsSkeleton(3) : errorStateHtml(state.error);
    return;
  }
  const strip = state.error
    ? `<div class="adm-inline-error adm-inline-error-standalone" role="alert">${icon('alert-circle', 15)}<span>刷新失败：${esc(state.error)}</span><button type="button" class="btn-link" data-action="retry">重试</button></div>`
    : '';
  if (!state.mods.length) {
    box.innerHTML = `${strip}<div class="adm-card"><div class="state adm-empty">
      <span class="state-icon">${icon('shield', 22)}</span>
      <div class="state-title">还没有规则</div>
      <p class="state-desc">新建一条声明式或 JS 规则，用来自动调整路由、拒绝请求、限制预算或定时重置订阅</p>
      <div class="state-actions"><button type="button" class="btn btn-primary btn-sm" data-action="add-rule">${icon('plus', 15)}新建规则</button></div>
    </div></div>`;
    return;
  }
  box.innerHTML = `${strip}<div class="adm-mod-list">${state.mods.map(modCardHtml).join('')}</div>`;
}

/* --------------------------------------------------------------------------
 * Runs panel
 * ------------------------------------------------------------------------ */
function syncRunFilterOptions() {
  const sel = $('#adm-run-filter');
  if (!sel) return;
  const current = state.runFilter || 'all';
  sel.innerHTML = `<option value="all">全部规则</option>${state.mods.map((m) => `<option value="${esc(String(m.id))}">${esc(m.name || `规则 #${m.id}`)}</option>`).join('')}`;
  sel.value = current !== 'all' && state.mods.some((m) => String(m.id) === current) ? current : 'all';
}

function runDetailText(detail) {
  if (detail === undefined || detail === null || detail === '') return '';
  if (typeof detail === 'string') return detail.trim();
  if (typeof detail !== 'object') return String(detail);
  try {
    if (!Array.isArray(detail) && !Object.keys(detail).length) return '';
    return JSON.stringify(detail, null, 2);
  } catch { return ''; }
}

function runRowHtml(run) {
  const info = runInfo(run.status);
  const detailText = runDetailText(run.detail);
  const trigger = String(run.trigger || '');
  const dur = num(run.duration_ms);
  return `<div class="adm-run is-${info.tone}">
    <span class="adm-run-ico" aria-hidden="true">${icon(info.icon, 15)}</span>
    <div class="adm-run-main">
      <div class="adm-run-line">
        <span class="adm-run-mod">${esc(run.mod_name || '（已删除规则）')}</span>
        <span class="badge ${info.badge}">${esc(info.label)}</span>
        <span class="adm-tag adm-tag-xs">${icon(trigger === 'manual' ? 'play' : trigger === 'request' ? 'zap' : 'clock', 11)}${esc(TRIGGER_SHORT[trigger] || trigger || '—')}</span>
        <span class="adm-run-spacer"></span>
        <span class="adm-run-dur">${dur > 0 ? `${esc(formatNumber(dur))} ms` : '—'}</span>
        <span class="adm-run-time" title="${esc(formatDateTime(run.created_at, { seconds: true }))}">${esc(relativeTime(run.created_at, '—'))}</span>
      </div>
      <div class="adm-run-summary">${esc(run.summary || '（无摘要）')}</div>
      ${detailText ? `<details class="adm-run-detail"${info.tone === 'error' ? ' open' : ''}><summary>${icon('code', 12)}<span>${info.tone === 'error' ? '展开错误详情' : '查看详情'}</span>${icon('chevron-down', 12)}</summary><pre class="adm-code-block">${esc(detailText)}</pre></details>` : ''}
    </div>
  </div>`;
}

function renderRuns() {
  const box = $('#adm-runs-list');
  if (!box) return;
  if (!state.loaded) {
    box.innerHTML = state.loading ? runsSkeleton(4) : '';
    syncRunFilterOptions();
    return;
  }
  syncRunFilterOptions();
  const allRuns = state.runs;
  const filtered = state.runFilter === 'all' ? allRuns : allRuns.filter((r) => String(r.mod_id) === state.runFilter);
  const COLLAPSED = 12;
  const visible = state.runsExpanded ? filtered : filtered.slice(0, COLLAPSED);
  const sub = $('#adm-runs-sub');
  if (sub) {
    const target = state.runFilter !== 'all' ? state.mods.find((m) => String(m.id) === state.runFilter) : null;
    const base = target
      ? `规则「${target.name || ''}」的执行记录`
      : '调度、手动与请求触发的执行结果';
    sub.textContent = filtered.length > COLLAPSED
      ? `${base} · 当前显示 ${visible.length} / ${filtered.length} 条（最多最近 50 条）`
      : `${base} · 最多展示最近 50 条`;
  }
  if (!filtered.length) {
    const filteredByRule = state.runFilter !== 'all';
    box.innerHTML = `<div class="state adm-empty is-compact">
      <span class="state-icon">${icon('list', 20)}</span>
      <div class="state-title">${filteredByRule ? '该规则还没有执行记录' : '还没有执行记录'}</div>
      <p class="state-desc">${filteredByRule ? '调度器触发或点击「立即执行」后，结果会出现在这里' : '调度器触发、请求命中或手动执行规则后，运行记录会出现在这里'}</p>
      ${filteredByRule ? `<div class="state-actions"><button type="button" class="btn btn-outline btn-sm" data-action="show-all-runs">${icon('list', 14)}查看全部规则记录</button></div>` : ''}
    </div>`;
    return;
  }
  const more = filtered.length > COLLAPSED
    ? `<div class="adm-runs-more"><button type="button" class="btn btn-ghost btn-sm" data-action="toggle-runs" aria-expanded="${state.runsExpanded ? 'true' : 'false'}">${state.runsExpanded ? '收起执行记录' : `显示全部 ${filtered.length} 条执行记录`}${icon('chevron-down', 13)}</button></div>`
    : '';
  box.innerHTML = `<div class="adm-run-list">${visible.map(runRowHtml).join('')}</div>${more}`;
}

function applyRunFilter(value) {
  if (!alive || !state) return;
  state.runFilter = String(value || 'all');
  state.runsExpanded = false;
  renderRuns();
  if (value && value !== 'all') {
    const panel = $('#adm-runs');
    if (panel) { try { panel.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch { /* noop */ } }
  }
}

/* --------------------------------------------------------------------------
 * Loading
 * ------------------------------------------------------------------------ */
function updateChrome() {
  if (!root || !state) return;
  const loading = !!state.loading;
  root.querySelectorAll('.adm-refresh').forEach((btn) => btn.classList.toggle('is-spinning', loading));
  const modList = $('#adm-mod-list');
  if (modList) modList.classList.toggle('is-loading', !!(loading && state.loaded));
  const runsList = $('#adm-runs-list');
  if (runsList) runsList.classList.toggle('is-loading', !!(loading && state.loaded));
  const page = root.querySelector('.adm-page');
  if (page) page.setAttribute('aria-busy', loading ? 'true' : 'false');
}

async function load({ silent = false } = {}) {
  if (!alive || !state) return;
  const seq = ++loadSeq;
  state.loading = true;
  state.error = '';
  updateChrome();
  if (!state.loaded) { renderStats(); renderAlert(); renderMods(); renderRuns(); }
  try {
    const [modsRes, settingsRes] = await Promise.allSettled([
      api('/api/admin/mods', { query: { runs: 50 } }),
      api('/api/admin/settings'),
    ]);
    if (modsRes.status !== 'fulfilled') throw modsRes.reason;
    if (!alive || seq !== loadSeq) return;
    const data = modsRes.value || {};
    if (settingsRes.status === 'fulfilled') {
      const q = Number(settingsRes.value && settingsRes.value.quota_per_unit);
      if (Number.isFinite(q) && q > 0) state.quotaPerUnit = q;
    }
    const meta = data.meta && typeof data.meta === 'object' ? data.meta : {};
    state.mods = Array.isArray(data.items) ? data.items : [];
    state.runs = Array.isArray(data.runs) ? data.runs : [];
    state.meta = {
      scheduler: meta.scheduler && typeof meta.scheduler === 'object' ? meta.scheduler : {},
      conditionHelp: Array.isArray(meta.condition_help) && meta.condition_help.length ? meta.condition_help : FALLBACK_CONDITION_HELP,
      actionHelp: Array.isArray(meta.action_help) && meta.action_help.length ? meta.action_help : FALLBACK_ACTION_HELP,
      jsTemplate: typeof meta.js_template === 'string' && meta.js_template.trim() ? meta.js_template : FALLBACK_JS_TEMPLATE,
      dailyBudgetOverview: meta.daily_budget_overview && typeof meta.daily_budget_overview === 'object' && !Array.isArray(meta.daily_budget_overview) ? meta.daily_budget_overview : null,
      raw: meta,
    };
    const ids = new Set(state.mods.map((m) => String(m.id)));
    if (state.runFilter !== 'all' && !ids.has(state.runFilter)) state.runFilter = 'all';
    state.loaded = true;
    state.loading = false;
    state.error = '';
    renderStats();
    renderAlert();
    renderMods();
    renderRuns();
    updateChrome();
  } catch (err) {
    if (!alive || seq !== loadSeq) return;
    state.loading = false;
    state.error = (err && err.message) || '加载规则中心失败，请稍后重试';
    if (!state.loaded) { renderStats(); renderMods(); renderRuns(); }
    else if (!silent) toast(state.error, 'error');
    updateChrome();
  }
}

/* --------------------------------------------------------------------------
 * Actions: toggle / run / delete
 * ------------------------------------------------------------------------ */
async function toggleMod(mod, btn) {
  if (!alive || !state) return;
  const id = Number(mod.id);
  const busyKey = `toggle:${id}`;
  if (state.busy.has(busyKey)) return;
  const next = Number(mod.enabled) !== 1;
  state.busy.add(busyKey);
  if (btn) {
    btn.disabled = true;
    btn.classList.add('is-loading');
    btn.setAttribute('aria-checked', next ? 'true' : 'false');
  }
  try {
    const resp = await api(`/api/admin/mods/${id}/toggle`, { method: 'POST', body: { enabled: next } });
    if (!alive) return;
    const updated = resp && resp.mod ? resp.mod : { ...mod, enabled: next ? 1 : 0 };
    state.mods = state.mods.map((m) => (Number(m.id) === id ? { ...m, ...updated } : m));
    renderStats();
    renderAlert();
    renderMods();
    renderRuns();
    updateChrome();
    const nm = updated.name || mod.name || '规则';
    toast(next ? `已启用规则「${nm}」，立即生效` : `已停用规则「${nm}」`, 'success');
  } catch (err) {
    if (btn && btn.isConnected) {
      btn.disabled = false;
      btn.classList.remove('is-loading');
      btn.setAttribute('aria-checked', next ? 'false' : 'true');
    }
    if (alive) toast((err && err.message) || '切换规则状态失败，已恢复原状态', 'error');
  } finally {
    if (state) state.busy.delete(busyKey);
  }
}

function openRunResultModal(mod, result) {
  if (!alive) return;
  const info = runInfo(result && result.status);
  const detailText = runDetailText(result && result.detail);
  const dur = num(result && result.duration_ms);
  const runId = result && result.run_id;
  const handle = openModal({
    title: '执行结果',
    subtitle: `${mod && mod.name ? mod.name : '规则'} · 手动执行`,
    size: 'md',
    content: `<div class="adm-run-result is-${info.tone}">
      <div class="adm-run-result-head">
        <span class="adm-run-result-ico" aria-hidden="true">${icon(info.icon, 20)}</span>
        <div class="adm-run-result-main">
          <div class="adm-run-result-title">${esc(info.label)}<span class="badge ${info.badge}"><span class="dot"></span>${esc(info.label)}</span></div>
          <div class="adm-run-result-sub">${esc(formatDateTime(Math.floor(Date.now() / 1000), { seconds: true }))}${dur > 0 ? ` · 耗时 ${esc(formatNumber(dur))} ms` : ''}${runId ? ` · 记录 #${esc(String(runId))}` : ''}</div>
        </div>
      </div>
      <div class="adm-run-result-label">执行摘要</div>
      <div class="adm-run-result-summary">${esc((result && result.summary) || '规则未返回摘要信息')}</div>
      ${detailText ? `<details class="adm-help adm-run-result-detail" open>
        <summary>${icon('code', 15)}<span>详细数据 detail</span><span class="adm-adv-hint">${info.tone === 'error' ? '用于排查失败原因' : '规则返回的附加信息'}</span>${icon('chevron-down', 15)}</summary>
        <div class="adm-help-body"><pre class="adm-code-block">${esc(detailText)}</pre></div>
      </details>` : ''}
      <div class="adm-notice ${info.tone === 'error' ? 'is-danger' : 'is-info'}">${icon(info.tone === 'error' ? 'alert' : 'info', 15)}<div>${info.tone === 'error' ? '本次执行失败，错误已记录到运行记录；请根据摘要与详情排查规则配置或依赖' : '本次为手动执行，结果已写入运行记录；规则的真实副作用（如渠道优先级、令牌状态、订阅额度）已生效'}</div></div>
    </div>`,
    footer: `<button type="button" class="btn btn-primary btn-sm" data-modal-close>知道了</button>`,
  });
  return handle;
}

async function runModNow(mod, btn) {
  if (!alive || !state) return;
  const id = Number(mod.id);
  const busyKey = `run:${id}`;
  if (state.busy.has(busyKey)) return;
  const name = mod.name || '该规则';
  const isBuiltin = mod.kind === 'builtin';
  const ok = await confirmDialog({
    title: '立即执行规则？',
    message: `将立即真实执行一次「${name}」；\n\n${isBuiltin || mod.trigger !== 'request'
      ? '这会真实修改渠道优先级、令牌状态或订阅额度等数据，并产生实际效果'
      : '请求型规则会用示例上下文试运行，可能改写或拒绝请求、叠加计费倍率；请确认规则逻辑符合预期'}\n\n本次执行会写入运行记录；${isBuiltin ? '内置规则会按当前配置实际运行' : ''}`,
    confirmText: '立即执行',
    icon: 'play',
  });
  if (!ok || !alive) return;
  state.busy.add(busyKey);
  const original = btn ? btn.innerHTML : '';
  if (btn && btn.isConnected) {
    btn.disabled = true;
    btn.classList.add('is-busy');
    btn.innerHTML = `<span class="spinner sm"></span><span>执行中…</span>`;
  }
  try {
    const resp = await api(`/api/admin/mods/${id}/run`, { method: 'POST', body: {} });
    const result = (resp && resp.result) || {};
    const info = runInfo(result.status);
    await load({ silent: true });
    if (!alive) return;
    if (info.tone === 'ok') toast(result.summary ? `执行成功：${result.summary}` : '规则执行成功', 'success');
    else if (info.tone === 'skipped') toast(result.summary ? `已跳过：${result.summary}` : '规则本次已跳过', 'info');
    else toast(result.summary ? `执行失败：${result.summary}` : '规则执行失败，请查看运行记录', 'error');
    openRunResultModal(mod, result);
  } catch (err) {
    if (alive) toast((err && err.message) || '规则执行失败，请稍后重试', 'error');
  } finally {
    if (state) state.busy.delete(busyKey);
    if (btn && btn.isConnected) {
      btn.disabled = false;
      btn.classList.remove('is-busy');
      btn.innerHTML = original;
    }
  }
}

async function deleteMod(mod) {
  if (!alive || !state) return;
  if (mod.kind === 'builtin') { toast('内置规则不可删除，可将其停用', 'warning'); return; }
  const id = Number(mod.id);
  const name = mod.name || '该规则';
  const ok = await confirmDialog({
    title: '删除规则？',
    message: `将永久删除自定义规则「${name}」；删除后立即停止生效，历史运行记录仍会保留（显示为已删除规则）；\n\n内置规则不可删除；此操作无法撤销`,
    confirmText: '删除规则',
    danger: true,
    icon: 'trash',
  });
  if (!ok || !alive) return;
  try {
    await api(`/api/admin/mods/${id}`, { method: 'DELETE' });
    if (!alive) return;
    if (state.runFilter === String(id)) state.runFilter = 'all';
    toast(`已删除规则「${name}」`, 'success');
    await load({ silent: true });
  } catch (err) {
    if (alive) toast((err && err.message) || '删除规则失败，请稍后重试', 'error');
  }
}

async function runAction(action, mod, btn) {
  if (!alive || !mod || !state) return;
  if (action === 'edit') {
    if (mod.kind === 'builtin') openBuiltinForm(mod);
    else openRuleForm(mod);
    return;
  }
  if (action === 'toggle') { toggleMod(mod, btn); return; }
  if (action === 'run') { runModNow(mod, btn); return; }
  if (action === 'runs') { applyRunFilter(String(mod.id)); return; }
  if (action === 'delete') {
    const key = `delete:${mod.id}`;
    if (state.busy.has(key)) return;
    state.busy.add(key);
    try { await deleteMod(mod); } finally { if (state) state.busy.delete(key); }
  }
}

/* --------------------------------------------------------------------------
 * Builtin rule edit modal
 * ------------------------------------------------------------------------ */
function builtinInfo(mod) {
  const key = String(mod.builtin_key || '');
  const qpu = state.quotaPerUnit || 1000000;
  if (key === 'subscription_reset') {
    return {
      hint: '按照订阅周期（daily / weekly / monthly）自动把到期订阅的用量归零，并按员工每日预算恢复被自动停用的令牌（预算内恢复、预算用尽保持；管理员/无有效日预算的遗留停用恢复）；无需额外配置项，建议保持 config 为 {}',
      items: ['config：建议保持 {}', 'schedule_every：检查频率（秒），最短 5 秒；实际重置按订阅周期边界幂等执行'],
    };
  }
  if (key === 'daily_cap') {
    const overviewText = dailyBudgetOverviewText();
    const qpuText = `当前 1 元 = ${formatNumber(qpu)} quota`;
    return {
      hint: '按员工当前 active 日订阅的每日预算执行：对每个启用令牌统计所属员工有效当日消费（从 max(本地自然日 00:00, 订阅 last_reset_at) 起算），达到该员工每日预算即停用其全部启用令牌并标记 auto_disabled=1；次日由「每日订阅重置」规则恢复',
      items: [
        `预算来源：员工与额度 → 每日预算（默认 ¥50，可逐人修改）；${qpuText}。改预算后下一次请求即生效，规则在 60 秒内按新预算执行`,
        overviewText ? `当前员工预算：${overviewText.replace(/^按员工每日预算执行 · /, '')}` : '当前员工预算：暂无有效日预算员工',
        '管理员账号（role ≥ 100）豁免；无 active 订阅、每日预算 ≤ 0 的员工跳过；周/月/never 订阅由 relay 按周期预算负责，不能拿月预算当日预算',
        'config：无需配置，可保持 {"mode": "employee_daily_budget"} 或留空 {}；旧 threshold_quota 已废弃，填写会被后端拒绝并提示到「员工与额度」修改',
        'schedule_every：检查频率（秒），最短 5 秒；默认 60 秒',
      ],
    };
  }
  if (key === 'minimax_priority') {
    return {
      hint: '定时探测 MiniMax 周额度使用率：达到 threshold_percent 时把渠道 priority 设为 demote_priority，回落到阈值以下恢复 normal_priority；探测失败不改优先级并记录错误；渠道不存在、无 key 或 demo key 时会跳过且不发请求',
      items: [
        'channel_id：要调整的 MiniMax 渠道 id（正整数）',
        'threshold_percent：触发降级的周额度使用率百分比（0–100）',
        'normal_priority / demote_priority：正常 / 降级时的渠道优先级（-1000–1000）',
        'quota_url：可选，额度探测地址；必须为 http(s) URL 或留空使用默认地址',
      ],
    };
  }
  return { hint: '按内置规则要求填写 config JSON 对象', items: [] };
}

function openBuiltinForm(mod) {
  if (!alive || !state) return;
  const cfg = (mod.config && typeof mod.config === 'object' && !Array.isArray(mod.config)) ? mod.config : {};
  const enabled = Number(mod.enabled) === 1;
  const every = num(mod.schedule_every) || 60;
  const minimax = mod.builtin_key === 'minimax_priority';
  const info = builtinInfo(mod);
  const budgetText = mod.builtin_key === 'daily_cap' ? dailyBudgetOverviewText() : '';
  const configText = JSON.stringify(cfg, null, 2);
  const body = `
    <div class="adm-form-error" role="alert" hidden></div>
    <div class="adm-notice is-info">${icon('lock', 16)}<div><b>内置规则</b>：行为由系统代码提供，仅可调整启用状态、调度间隔与 <code>config</code> JSON；名称、触发方式、作用域与优先级保持锁定，修改会在下次调度或立即执行时生效</div></div>
    ${minimax && !enabled ? `<div class="adm-notice is-warning">${icon('alert', 16)}<div><b>MiniMax 规则当前已停用</b>：启用后将每分钟探测 MiniMax 周额度，达到阈值时自动把渠道优先级降为 <code>${esc(String(cfg.demote_priority === undefined ? '降级值' : cfg.demote_priority))}</code>，回落后恢复；Docker 部署使用 MiniMax 渠道时建议启用</div></div>` : ''}
    <div class="adm-locked-grid">
      <div class="adm-locked-item"><span>规则名称</span><b>${esc(mod.name || '—')}</b></div>
      <div class="adm-locked-item"><span>规则类型</span><b>${esc(mod.kind_label || '内置规则')}${mod.builtin_key ? ` · ${esc(mod.builtin_key)}` : ''}</b></div>
      <div class="adm-locked-item"><span>触发方式</span><b>${esc(TRIGGER_LABELS[mod.trigger] || mod.trigger || '—')}</b></div>
      <div class="adm-locked-item"><span>作用域</span><b>${esc(SCOPE_LABELS[mod.scope] || mod.scope || '—')}</b></div>
      <div class="adm-locked-item"><span>优先级</span><b>${esc(String(mod.priority === undefined || mod.priority === null ? '—' : mod.priority))}</b></div>
      <div class="adm-locked-item"><span>最近运行</span><b>${esc(mod.last_run_at ? `${runInfo(mod.last_status).label} · ${relativeTime(mod.last_run_at, '—')}` : '尚未执行')}</b></div>
    </div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">运行参数</div>
      <div class="adm-form-grid">
        <div class="field">
          <div class="adm-switch-row">
            <div>
              <div class="field-label" id="mod-builtin-enabled-label">启用规则</div>
              <p class="field-hint">停用后不再自动调度；仍可点击「立即执行」手动运行</p>
            </div>
            <label class="switch" title="启用规则">
              <input type="checkbox" id="mod-builtin-enabled" name="enabled"${enabled ? ' checked' : ''} aria-labelledby="mod-builtin-enabled-label">
              <span class="sr-only">启用规则</span>
            </label>
          </div>
        </div>
        <div class="field">
          <label class="field-label" for="mod-builtin-every">调度间隔 <span class="req">*</span></label>
          <div class="adm-input-suffix">
            <input id="mod-builtin-every" name="schedule_every" data-field="schedule" class="input" type="number" inputmode="numeric" min="5" max="31536000" step="1" value="${esc(String(every))}">
            <span class="suffix">秒</span>
          </div>
          <p class="field-hint">最短 5 秒（当前约每 ${esc(formatInterval(every))} 检查一次）；内置规则不支持 cron 表达式</p>
          <p class="field-error" data-error-for="schedule" role="alert"></p>
        </div>
      </div>
    </div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">规则配置 config</div>
      ${budgetText ? `<div class="adm-notice is-info">${icon('users', 16)}<div><b>当前员工每日预算</b>：${esc(budgetText.replace(/^按员工每日预算执行 · /, ''))}。预算在「员工与额度」中逐人修改，规则自动按最新预算执行；此处无需填写阈值</div></div>` : ''}
      <p class="field-hint">${esc(info.hint)}</p>
      <textarea id="mod-builtin-config" name="config" data-field="config" class="textarea adm-textarea-code" rows="9" spellcheck="false" autocapitalize="off" autocomplete="off" aria-label="内置规则 config JSON">${esc(configText)}</textarea>
      <p class="field-error" data-error-for="config" role="alert"></p>
      <details class="adm-help">
        <summary>${icon('info', 15)}<span>字段说明</span><span class="adm-adv-hint">config JSON 对象</span>${icon('chevron-down', 15)}</summary>
        <div class="adm-help-body">
          ${info.items.map((it) => `<div class="adm-help-item"><span class="adm-help-label">${esc(it)}</span></div>`).join('')}
          <div class="adm-help-item"><span class="adm-help-label">不确定时请保持当前值或默认值；非法配置会在保存时被后端拒绝并给出原因</span></div>
        </div>
      </details>
    </div>`;

  mountFormModal({
    title: `编辑内置规则 · ${mod.name || ''}`,
    subtitle: mod.description || '内置规则由系统提供，仅开放启用、调度间隔与 config',
    size: 'lg',
    body,
    submitText: '保存修改',
    initialFocus: '#mod-builtin-enabled',
    onSubmit: async ({ form, handle }) => {
      const errors = {};
      const nextEnabled = !!readField(form, 'enabled');
      const everyRaw = readField(form, 'schedule_every').trim();
      const everyNum = Number(everyRaw);
      if (everyRaw === '' || !/^\d+$/.test(everyRaw) || !Number.isFinite(everyNum) || everyNum < 5 || everyNum > 31536000) {
        errors.schedule = '调度间隔需为 5–31,536,000 之间的整数（秒）';
      }
      const rawCfg = readField(form, 'config').trim();
      let configOut = {};
      if (rawCfg) {
        try {
          const parsed = JSON.parse(rawCfg);
          if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) errors.config = 'config 必须是 JSON 对象（形如 {"key": value}）';
          else configOut = parsed;
        } catch (e) {
          errors.config = `config 不是合法的 JSON：${e && e.message ? e.message : '语法错误'}`;
        }
      }
      if (Object.keys(errors).length) {
        const err = new Error('请检查表单中标红的字段');
        err.fieldErrors = errors;
        throw err;
      }
      const resp = await api(`/api/admin/mods/${Number(mod.id)}`, {
        method: 'PATCH',
        body: { enabled: nextEnabled, schedule_every: everyNum, config: configOut },
      });
      handle.close();
      toast((resp && resp.mod && resp.mod.name) ? `内置规则「${resp.mod.name}」已更新` : '内置规则已更新', 'success');
      await load({ silent: true });
    },
  });
}

/* --------------------------------------------------------------------------
 * Custom rule create / edit modal
 * ------------------------------------------------------------------------ */
function scopeOptionsHtml(trigger) {
  if (trigger === 'request') return '<option value="request">请求上下文（request）</option>';
  return `<option value="tokens">逐令牌（tokens）</option>
    <option value="channels">逐渠道（channels）</option>
    <option value="subscriptions">逐订阅（subscriptions）</option>`;
}

function openRuleForm(mod = null) {
  if (!alive || !state) return;
  const isEdit = !!mod;
  const kind = isEdit ? String(mod.kind || 'declarative') : 'declarative';
  const initialTrigger = isEdit ? (['request', 'schedule', 'both'].includes(mod.trigger) ? mod.trigger : 'request') : 'request';
  let initialScope = isEdit ? String(mod.scope || 'request') : 'request';
  if (initialTrigger === 'request') initialScope = 'request';
  else if (!['tokens', 'channels', 'subscriptions'].includes(initialScope)) initialScope = 'tokens';
  const enabled = isEdit ? Number(mod.enabled) === 1 : true;
  const priority = isEdit ? String(num(mod.priority, 50)) : '50';
  const scheduleEvery = isEdit ? String(num(mod.schedule_every)) : '0';
  const cronExpr = isEdit ? String(mod.cron_expr || '') : '';
  const whenText = isEdit ? JSON.stringify(mod.when && typeof mod.when === 'object' && !Array.isArray(mod.when) ? mod.when : {}, null, 2) : '{}';
  const thenText = isEdit ? JSON.stringify(Array.isArray(mod.then) ? mod.then : [], null, 2) : '[]';
  const scriptText = isEdit && typeof mod.script === 'string' && mod.script.trim() ? mod.script : (state.meta.jsTemplate || FALLBACK_JS_TEMPLATE);
  const declTplOptions = DECL_TEMPLATES.map((t) => `<option value="${esc(t.id)}">${esc(t.label)}</option>`).join('');
  const jsTplOptions = jsTemplates().map((t) => `<option value="${esc(t.id)}">${esc(t.label)}</option>`).join('');
  const triggerOptions = [['request', '每次请求（request）'], ['schedule', '定时调度（schedule）'], ['both', '请求 + 调度（both）']]
    .map(([v, l]) => `<option value="${v}"${v === initialTrigger ? ' selected' : ''}>${esc(l)}</option>`).join('');
  const scopeOptions = scopeOptionsHtml(initialTrigger);
  const kindPicker = isEdit
    ? `<div class="adm-kind-fixed"><span class="adm-mod-tile ${kindInfo(kind).tile}" aria-hidden="true">${icon(kind === 'javascript' ? 'zap' : 'code', 16)}</span><div><b>${esc(kindInfo(kind).label)}</b><span>规则类型创建后不可更改；如需切换类型，请新建规则后删除旧规则</span></div></div>`
    : `<div class="adm-type-picker" role="radiogroup" aria-label="规则类型">
        <label class="adm-type-card">
          <input type="radio" name="kind" value="declarative"${kind === 'declarative' ? ' checked' : ''}>
          <span class="adm-type-card-title">${icon('code', 16)}<span>声明式规则</span><span class="adm-type-rec">推荐</span></span>
          <span class="adm-type-card-desc">用 when 条件 + then 动作描述行为，无需写代码；支持请求改写、拒绝、计费倍率与定时令牌/渠道/订阅操作</span>
        </label>
        <label class="adm-type-card">
          <input type="radio" name="kind" value="javascript"${kind === 'javascript' ? ' checked' : ''}>
          <span class="adm-type-card-title">${icon('zap', 16)}<span>JS 脚本</span></span>
          <span class="adm-type-card-desc">在隔离沙箱中运行 onRequest / onRoute / onUsage / onSchedule 等钩子，适合复杂逻辑；保存与运行由后端沙箱校验</span>
        </label>
      </div>`;

  const body = `
    <div class="adm-form-error" role="alert" hidden></div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">规则类型</div>
      ${kindPicker}
    </div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">基本信息</div>
      <div class="adm-form-grid">
        <div class="field">
          <label class="field-label" for="mod-name">规则名称 <span class="req">*</span></label>
          <input id="mod-name" name="name" data-field="name" class="input" type="text" value="${esc(isEdit ? (mod.name || '') : '')}" placeholder="例如 工作时段拒绝" maxlength="80" autocomplete="off">
          <p class="field-error" data-error-for="name" role="alert"></p>
        </div>
        <div class="field">
          <label class="field-label" for="mod-priority">优先级</label>
          <input id="mod-priority" name="priority" data-field="priority" class="input" type="number" inputmode="numeric" min="0" max="1000" step="1" value="${esc(priority)}">
          <p class="field-hint">0–1000 的整数，数值越小越先执行（内置规则默认 10）</p>
          <p class="field-error" data-error-for="priority" role="alert"></p>
        </div>
        <div class="field span-2">
          <label class="field-label" for="mod-description">描述</label>
          <textarea id="mod-description" name="description" data-field="description" class="textarea adm-textarea-sm" rows="2" maxlength="500" placeholder="说明规则的目的、影响范围与注意事项，便于团队协作">${esc(isEdit ? (mod.description || '') : '')}</textarea>
          <p class="field-error" data-error-for="description" role="alert"></p>
        </div>
        <div class="field span-2">
          <div class="adm-switch-row">
            <div>
              <div class="field-label" id="mod-enabled-label">启用规则</div>
              <p class="field-hint">保存后立即生效；停用后不再参与请求或调度，仍可手动执行</p>
            </div>
            <label class="switch" title="启用规则">
              <input type="checkbox" id="mod-enabled" name="enabled"${enabled ? ' checked' : ''} aria-labelledby="mod-enabled-label">
              <span class="sr-only">启用规则</span>
            </label>
          </div>
        </div>
      </div>
    </div>
    <div class="adm-form-section">
      <div class="adm-form-section-title">触发方式与作用域</div>
      <div class="adm-form-grid">
        <div class="field">
          <label class="field-label" for="mod-trigger">触发方式 <span class="req">*</span></label>
          <select id="mod-trigger" name="trigger" class="select">${triggerOptions}</select>
        </div>
        <div class="field">
          <label class="field-label" for="mod-scope">作用域 scope <span class="req">*</span></label>
          <select id="mod-scope" name="scope" class="select">${scopeOptions}</select>
          <p class="field-hint" id="mod-scope-hint"></p>
        </div>
        <div class="field" data-schedule-field>
          <label class="field-label" for="mod-schedule-every">调度间隔</label>
          <div class="adm-input-suffix">
            <input id="mod-schedule-every" name="schedule_every" data-field="schedule" class="input" type="number" inputmode="numeric" min="0" max="31536000" step="1" value="${esc(scheduleEvery)}">
            <span class="suffix">秒</span>
          </div>
          <p class="field-hint">最短 5 秒；与 cron 二选一（填写间隔会清空 cron）</p>
        </div>
        <div class="field" data-schedule-field>
          <label class="field-label" for="mod-cron">cron 表达式</label>
          <input id="mod-cron" name="cron_expr" data-field="schedule" class="input mono" type="text" value="${esc(cronExpr)}" placeholder="例如 0 9 * * 1-5" autocomplete="off" spellcheck="false" maxlength="255">
          <p class="field-hint">5 段：分 时 日 月 周（本地时区）；与间隔二选一（填写 cron 会将间隔置 0）</p>
        </div>
        <p class="field-hint span-2" id="mod-trigger-hint"></p>
        <p class="field-error span-2" data-error-for="schedule" role="alert"></p>
      </div>
    </div>
    <div class="adm-form-section" data-kind-section="declarative"${kind === 'declarative' ? '' : ' hidden'}>
      <div class="adm-form-section-title">声明式逻辑</div>
      <div class="field">
        <label class="field-label" for="mod-decl-tpl">从模板开始 <span class="adm-optional">可选</span></label>
        <select id="mod-decl-tpl" class="select"><option value="">选择模板并自动填充 when / then 与触发设置…</option>${declTplOptions}</select>
        <p class="field-hint">模板会覆盖当前 when、then 与触发/作用域设置；名称与描述仅在为空时填入</p>
        <div class="adm-template-hint" id="mod-tpl-hint" hidden></div>
      </div>
      <div class="adm-form-grid">
        <div class="field">
          <label class="field-label" for="mod-when"><span class="adm-code-label">when</span> 条件 <span class="adm-json-badge">JSON 对象</span></label>
          <textarea id="mod-when" name="when" data-field="when" class="textarea adm-textarea-code" rows="7" spellcheck="false" autocapitalize="off" autocomplete="off" placeholder='{ "user_in": ["user01"] }'>${esc(whenText)}</textarea>
          <p class="field-hint">满足条件时才执行 then；<span class="mono">{}</span> 或 <span class="mono">{"always": true}</span> 表示始终命中</p>
          <p class="field-error" data-error-for="when" role="alert"></p>
        </div>
        <div class="field">
          <label class="field-label" for="mod-then"><span class="adm-code-label">then</span> 动作 <span class="adm-json-badge">JSON 数组</span></label>
          <textarea id="mod-then" name="then" data-field="then" class="textarea adm-textarea-code" rows="7" spellcheck="false" autocapitalize="off" autocomplete="off" placeholder='[{ "type": "reject", "status": 403, "message": "…" }]'>${esc(thenText)}</textarea>
          <p class="field-hint">按顺序执行的动作数组；例如 <span class="mono">[{"type":"reject","status":403,"message":"…"}]</span>；空数组 <span class="mono">[]</span> 不执行任何动作</p>
          <p class="field-error" data-error-for="then" role="alert"></p>
        </div>
      </div>
      <details class="adm-help">
        <summary>${icon('filter', 15)}<span>条件 when 可用写法</span><span class="adm-adv-hint">${esc(String(state.meta.conditionHelp.length))} 项</span>${icon('chevron-down', 15)}</summary>
        <div class="adm-help-body">${helpListHtml(state.meta.conditionHelp, 'key')}</div>
      </details>
      <details class="adm-help">
        <summary>${icon('play', 15)}<span>动作 then 可用类型</span><span class="adm-adv-hint">${esc(String(state.meta.actionHelp.length))} 项</span>${icon('chevron-down', 15)}</summary>
        <div class="adm-help-body">${helpListHtml(state.meta.actionHelp, 'type')}</div>
      </details>
      <div class="adm-notice is-info">${icon('info', 15)}<div>请求动作（<span class="mono">request.*</span> / <span class="mono">route.*</span> / <span class="mono">reject</span> / <span class="mono">usage.multiply</span> / <span class="mono">on_error.retry_with</span>）需要 <b>trigger=request</b> 且 <b>scope=request</b>；定时动作（令牌 / 渠道 / 订阅）需要 <b>trigger=schedule 或 both</b> 且 scope 对应 tokens / channels / subscriptions</div></div>
    </div>
    <div class="adm-form-section" data-kind-section="javascript"${kind === 'javascript' ? '' : ' hidden'}>
      <div class="adm-form-section-title">JavaScript 脚本</div>
      <div class="field">
        <label class="field-label" for="mod-js-tpl">从模板开始 <span class="adm-optional">可选</span></label>
        <select id="mod-js-tpl" class="select"><option value="">选择模板并自动填充脚本与触发设置…</option>${jsTplOptions}</select>
        <p class="field-hint">模板会覆盖当前脚本内容；名称与描述仅在为空时填入</p>
        <div class="adm-template-hint" id="mod-js-tpl-hint" hidden></div>
      </div>
      <div class="field">
        <label class="field-label" for="mod-script"><span class="adm-code-label">script</span> 脚本内容 <span class="req">*</span></label>
        <textarea id="mod-script" name="script" data-field="script" class="textarea adm-textarea-code adm-script-area" rows="17" spellcheck="false" autocapitalize="off" autocomplete="off" wrap="off" placeholder="function onRequest(ctx) { … }" aria-describedby="mod-script-hint">${esc(scriptText)}</textarea>
        <p class="field-hint" id="mod-script-hint">在隔离沙箱中运行，无网络 / 文件 / 进程权限；保存时后端会做语法校验，运行错误会写入执行记录；支持 Tab 缩进（2 空格）</p>
        <p class="field-error" data-error-for="script" role="alert"></p>
      </div>
      <details class="adm-help">
        <summary>${icon('zap', 15)}<span>钩子函数说明</span><span class="adm-adv-hint">${JS_HOOKS.length} 个钩子</span>${icon('chevron-down', 15)}</summary>
        <div class="adm-help-body">${JS_HOOKS.map(([k, v]) => `<div class="adm-help-item"><div class="adm-help-head"><span class="adm-help-key">${esc(k)}</span></div><div class="adm-help-label">${esc(v)}</div></div>`).join('')}</div>
      </details>
      <details class="adm-help">
        <summary>${icon('server', 15)}<span>宿主 API 帮助</span><span class="adm-adv-hint">${JS_HOST_API.length} 项</span>${icon('chevron-down', 15)}</summary>
        <div class="adm-help-body">${JS_HOST_API.map(([k, v]) => `<div class="adm-help-item"><div class="adm-help-head"><span class="adm-help-key">${esc(k)}</span></div><div class="adm-help-label">${esc(v)}</div></div>`).join('')}</div>
      </details>
      <div class="adm-notice is-warning">${icon('alert', 15)}<div>JS 规则运行在受控沙箱中，但 <span class="mono">api.setOption</span> / <span class="mono">setChannelPriority</span> / <span class="mono">setTokenStatus</span> / <span class="mono">addAudit</span> 会在钩子成功返回后真实落库；请先在测试环境验证逻辑</div></div>
    </div>`;

  mountFormModal({
    title: isEdit ? `编辑规则 · ${mod.name || ''}` : '新建规则',
    subtitle: isEdit ? '修改后保存立即生效；规则类型不可更改' : '选择声明式或 JS 脚本，从模板开始或从空白编写；保存后按优先级顺序生效',
    size: 'xl',
    body,
    submitText: isEdit ? '保存修改' : '创建规则',
    initialFocus: isEdit ? '#mod-name' : '#mod-name',
    onReady: ({ form }) => {
      const triggerSel = form.querySelector('#mod-trigger');
      const scopeSel = form.querySelector('#mod-scope');
      const scopeHint = form.querySelector('#mod-scope-hint');
      const triggerHint = form.querySelector('#mod-trigger-hint');
      const scheduleFields = Array.from(form.querySelectorAll('[data-schedule-field]'));
      const everyInput = form.querySelector('#mod-schedule-every');
      const cronInput = form.querySelector('#mod-cron');
      const tplHint = form.querySelector('#mod-tpl-hint');
      const jsTplHint = form.querySelector('#mod-js-tpl-hint');

      const rebuildScopes = (preferred) => {
        const trigger = triggerSel ? triggerSel.value : 'request';
        const prev = preferred !== undefined ? preferred : (scopeSel ? scopeSel.value : 'request');
        let options;
        let next;
        if (trigger === 'request') {
          options = [['request', '请求上下文（request）']];
          next = 'request';
        } else {
          options = [['tokens', '逐令牌（tokens）'], ['channels', '逐渠道（channels）'], ['subscriptions', '逐订阅（subscriptions）']];
          next = ['tokens', 'channels', 'subscriptions'].includes(prev) ? prev : 'tokens';
        }
        if (scopeSel) {
          scopeSel.innerHTML = options.map(([v, l]) => `<option value="${v}">${esc(l)}</option>`).join('');
          scopeSel.value = next;
        }
      };
      const syncTrigger = (preferredScope) => {
        const trigger = triggerSel ? triggerSel.value : 'request';
        scheduleFields.forEach((el) => { el.hidden = trigger === 'request'; });
        rebuildScopes(preferredScope);
        if (scopeHint) {
          scopeHint.textContent = trigger === 'request'
            ? '请求型规则固定为 request：在每次请求进入路由前执行'
            : '定时/混合规则按 scope 选择逐令牌、逐渠道或逐订阅执行';
        }
        if (triggerHint) {
          triggerHint.textContent = trigger === 'request'
            ? '请求动作（改写、拒绝、计费倍率等）必须使用 trigger=request + scope=request；请求型规则会在每次匹配的请求上真实生效'
            : (trigger === 'both'
              ? 'both 表示请求与定时都尝试触发；声明式请求动作仍要求 trigger=request，因此 both 仅适合定时动作（令牌 / 渠道 / 订阅）'
              : '定时规则由调度器执行：scope 为 tokens / channels / subscriptions 时分别对每个令牌、渠道、订阅求值；调度间隔 > 0 时按间隔执行；间隔为 0 时使用 cron');
        }
      };
      triggerSel?.addEventListener('change', () => syncTrigger());
      everyInput?.addEventListener('input', () => {
        const v = Number(everyInput.value);
        if (Number.isFinite(v) && v > 0 && cronInput && cronInput.value.trim()) cronInput.value = '';
      });
      cronInput?.addEventListener('input', () => {
        if (cronInput.value.trim() && everyInput) everyInput.value = '0';
      });
      syncTrigger(initialScope);

      // Kind switcher (create only)
      const kindRadios = Array.from(form.querySelectorAll('input[name="kind"]'));
      const kindSections = Array.from(form.querySelectorAll('[data-kind-section]'));
      const syncKind = () => {
        const sel = form.querySelector('input[name="kind"]:checked');
        const current = sel ? sel.value : kind;
        kindSections.forEach((sec) => { sec.hidden = sec.dataset.kindSection !== current; });
      };
      kindRadios.forEach((r) => r.addEventListener('change', syncKind));
      syncKind();

      // Declarative template apply
      const declTpl = form.querySelector('#mod-decl-tpl');
      declTpl?.addEventListener('change', () => {
        const tpl = DECL_TEMPLATES.find((t) => t.id === declTpl.value);
        if (!tpl) { if (tplHint) tplHint.hidden = true; return; }
        const setVal = (sel, val) => { const el = form.querySelector(sel); if (el) el.value = val; };
        const nameEl = form.querySelector('[name="name"]');
        const descEl = form.querySelector('[name="description"]');
        if (nameEl && !nameEl.value.trim()) nameEl.value = tpl.name || '';
        if (descEl && !descEl.value.trim()) descEl.value = tpl.description || '';
        setVal('[name="when"]', JSON.stringify(tpl.when, null, 2));
        setVal('[name="then"]', JSON.stringify(tpl.then, null, 2));
        if (triggerSel) triggerSel.value = tpl.trigger;
        syncTrigger(tpl.scope);
        if (everyInput) everyInput.value = tpl.trigger === 'request' ? '0' : String(tpl.schedule_every || 0);
        if (cronInput) cronInput.value = tpl.cron_expr || '';
        clearFieldErrors(form);
        form.querySelector('.adm-form-error')?.setAttribute('hidden', '');
        if (tplHint) { tplHint.hidden = !tpl.hint; tplHint.textContent = tpl.hint || ''; }
      });

      // JS template apply
      const jsTpl = form.querySelector('#mod-js-tpl');
      jsTpl?.addEventListener('change', () => {
        const tpl = jsTemplates().find((t) => t.id === jsTpl.value);
        if (!tpl) { if (jsTplHint) jsTplHint.hidden = true; return; }
        const scriptEl = form.querySelector('[name="script"]');
        if (scriptEl) scriptEl.value = tpl.script || '';
        const nameEl = form.querySelector('[name="name"]');
        const descEl = form.querySelector('[name="description"]');
        if (nameEl && !nameEl.value.trim()) nameEl.value = tpl.label || '';
        if (descEl && !descEl.value.trim()) descEl.value = tpl.description || '';
        if (tpl.trigger && triggerSel) triggerSel.value = tpl.trigger;
        syncTrigger(tpl.scope);
        if (tpl.trigger === 'schedule' || tpl.trigger === 'both') {
          if (everyInput) everyInput.value = String(tpl.schedule_every || 0);
          if (cronInput) cronInput.value = tpl.cron_expr || '';
        }
        clearFieldErrors(form);
        form.querySelector('.adm-form-error')?.setAttribute('hidden', '');
        if (jsTplHint) { jsTplHint.hidden = false; jsTplHint.textContent = '模板已填入；请根据实际员工 / 渠道 / 选项键调整脚本；保存时后端会做语法与钩子校验'; }
      });

      // Typing in a field clears its own validation hint (errors are re-validated on submit).
      form.addEventListener('input', (event) => {
        const target = event.target;
        if (!(target instanceof Element)) return;
        const key = target.getAttribute('data-field');
        if (key) {
          form.querySelectorAll(`[data-error-for="${key}"]`).forEach((el) => { el.textContent = ''; });
          form.querySelectorAll(`[data-field="${key}"]`).forEach((el) => el.classList.remove('is-invalid'));
        }
      });

      // Tab inserts two spaces in the JS editor.
      const scriptArea = form.querySelector('#mod-script');
      scriptArea?.addEventListener('keydown', (event) => {
        if (event.key !== 'Tab' || event.shiftKey || event.ctrlKey || event.metaKey || event.altKey) return;
        event.preventDefault();
        const start = scriptArea.selectionStart;
        const end = scriptArea.selectionEnd;
        const value = scriptArea.value;
        scriptArea.value = `${value.slice(0, start)}  ${value.slice(end)}`;
        const pos = start + 2;
        try { scriptArea.setSelectionRange(pos, pos); } catch { /* noop */ }
      });
    },
    onSubmit: async ({ form, handle }) => {
      const errors = {};
      const name = readField(form, 'name').trim();
      const description = readField(form, 'description').trim();
      const priorityRaw = readField(form, 'priority').trim();
      const trigger = readField(form, 'trigger') || 'request';
      const scopeValue = readField(form, 'scope') || 'request';
      const enabledNow = !!readField(form, 'enabled');
      const selectedKindEl = form.querySelector('input[name="kind"]:checked');
      const actualKind = isEdit ? kind : (selectedKindEl ? selectedKindEl.value : 'declarative');

      if (!name) errors.name = '请输入规则名称';
      else if (name.length > 80) errors.name = '规则名称不能超过 80 个字符';
      if (description.length > 500) errors.description = '描述不能超过 500 个字符';
      let priority = 50;
      if (priorityRaw === '' || !/^\d+$/.test(priorityRaw) || Number(priorityRaw) < 0 || Number(priorityRaw) > 1000) {
        errors.priority = '优先级需为 0–1000 之间的整数';
      } else priority = Number(priorityRaw);
      if (!['request', 'schedule', 'both'].includes(trigger)) errors.trigger = '触发方式无效';
      if (['tokens', 'channels', 'subscriptions', 'request'].includes(scopeValue) === false) errors.scope = '作用域无效';

      let everyNum = 0;
      let cronText = '';
      if (trigger !== 'request') {
        const everyRaw = readField(form, 'schedule_every').trim();
        cronText = readField(form, 'cron_expr').trim();
        const everyParsed = everyRaw === '' ? 0 : Number(everyRaw);
        if (!Number.isFinite(everyParsed) || !/^\d+$/.test(everyRaw || '0')) errors.schedule = '调度间隔需为不小于 0 的整数（秒）';
        else if (everyParsed !== 0 && (everyParsed < 5 || everyParsed > 31536000)) errors.schedule = '调度间隔需为 5–31,536,000 秒，或填 0 改用 cron 表达式';
        else if (everyParsed > 0 && cronText) errors.schedule = '调度间隔与 cron 表达式只能二选一，请清空其中一个';
        else if (everyParsed === 0 && !cronText) errors.schedule = '定时规则必须设置调度间隔（≥5 秒）或 5 段 cron 表达式';
        else if (everyParsed === 0 && cronText && cronText.split(/\s+/).length !== 5) errors.schedule = 'cron 表达式需为 5 段（分 时 日 月 周），例如 0 9 * * 1-5';
        if (!errors.schedule) everyNum = everyParsed;
      }

      let whenOut = {};
      let thenOut = [];
      let script = '';
      if (actualKind === 'declarative') {
        const whenRaw = readField(form, 'when').trim();
        const thenRaw = readField(form, 'then').trim();
        if (whenRaw) {
          try {
            const parsed = JSON.parse(whenRaw);
            if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) errors.when = 'when 必须是 JSON 对象，例如 {"user_in":["user01"]}';
            else whenOut = parsed;
          } catch (e) { errors.when = `when 不是合法的 JSON：${e && e.message ? e.message : '语法错误'}`; }
        }
        if (thenRaw) {
          try {
            const parsed = JSON.parse(thenRaw);
            if (!Array.isArray(parsed)) errors.then = 'then 必须是 JSON 数组，例如 [{"type":"reject","status":403,"message":"…"}]';
            else thenOut = parsed;
          } catch (e) { errors.then = `then 不是合法的 JSON：${e && e.message ? e.message : '语法错误'}`; }
        }
        if (!errors.when && !errors.then) {
          if (trigger === 'request' && scopeValue !== 'request') errors.scope = '请求型声明式规则要求 scope=request';
          if (trigger !== 'request' && !['tokens', 'channels', 'subscriptions'].includes(scopeValue)) errors.scope = '定时声明式规则要求 scope 为 tokens / channels / subscriptions';
        }
      } else {
        script = readField(form, 'script');
        if (!script.trim()) errors.script = '请填写 JS 脚本内容';
        else if (!/\b(onRequest|onRoute|onResponse|onUsage|onSchedule)\b/.test(script)) errors.script = '脚本需至少定义 onRequest / onRoute / onResponse / onUsage / onSchedule 中的一个钩子函数';
      }
      if (Object.keys(errors).length) {
        const err = new Error('请检查表单中标红的字段');
        err.fieldErrors = errors;
        throw err;
      }

      const payload = {
        name,
        description,
        enabled: enabledNow,
        priority,
        trigger,
        scope: trigger === 'request' ? 'request' : scopeValue,
        schedule_every: trigger === 'request' ? 0 : everyNum,
        cron_expr: trigger === 'request' ? '' : cronText,
      };
      if (actualKind === 'declarative') {
        payload.when = whenOut;
        payload.then = thenOut;
      } else {
        payload.script = script;
      }

      if (!isEdit) {
        payload.kind = actualKind;
        payload.config = {};
        const resp = await api('/api/admin/mods', { method: 'POST', body: payload });
        handle.close();
        toast((resp && resp.message) || '规则已创建，保存后立即生效', 'success');
        await load({ silent: true });
      } else {
        const resp = await api(`/api/admin/mods/${Number(mod.id)}`, { method: 'PATCH', body: payload });
        handle.close();
        toast((resp && resp.mod && resp.mod.name) ? `规则「${resp.mod.name}」已更新` : '规则已更新', 'success');
        await load({ silent: true });
      }
    },
  });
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
  if (action === 'add-rule') { event.preventDefault(); openRuleForm(null); return; }
  if (action === 'refresh') { event.preventDefault(); load(); return; }
  if (action === 'retry') { event.preventDefault(); load(); return; }
  if (action === 'show-all-runs') { event.preventDefault(); applyRunFilter('all'); return; }
  if (action === 'toggle-runs') {
    event.preventDefault();
    state.runsExpanded = !state.runsExpanded;
    renderRuns();
    return;
  }
  if (action === 'edit' || action === 'toggle' || action === 'run' || action === 'runs' || action === 'delete') {
    event.preventDefault();
    const mod = state.mods.find((m) => Number(m.id) === Number(actionEl.dataset.id));
    if (mod) runAction(action, mod, actionEl);
  }
}

function onRootChange(event) {
  if (!alive || !root || !state) return;
  const target = event.target;
  if (target instanceof Element && target.id === 'adm-run-filter') {
    state.runFilter = target.value || 'all';
    state.runsExpanded = false;
    renderRuns();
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
  root.addEventListener('change', onRootChange);
  renderStats();
  renderAlert();
  renderMods();
  renderRuns();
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
    root.removeEventListener('change', onRootChange);
  }
  root = null;
  state = null;
}
