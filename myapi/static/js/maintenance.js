/* ==========================================================================
 * MyAPI Admin · maintenance.js (v1.6.0 数据维护)
 * 清理过期用量数据、压缩历史日志附加字段、回收 SQLite 空间并查看升级备份
 * Pure ES module — imports shared runtime helpers from ./core.js.
 *
 * Lifecycle: export async function render(container, ctx) + export function destroy()
 * 1s polling only while a maintenance job is running; the form keeps unsaved edits
 * across background refreshes and only changed settings are submitted.
 * ========================================================================== */

import {
  api,
  toast,
  confirmDialog,
  closeAllModals,
  icon,
  escapeHtml,
  formatNumber,
  formatPercent,
  formatDateTime,
  formatDateStr,
} from './core.js';

/* --------------------------------------------------------------------------
 * Constants & module state
 * ------------------------------------------------------------------------ */

const SETTING_KEYS = [
  'logs_retention_days',
  'logs_trim_days',
  'mod_runs_retention_days',
  'audit_logs_retention_days',
  'auto_enabled',
  'auto_hour',
  'vacuum_enabled',
];
const BOOL_KEYS = ['auto_enabled', 'vacuum_enabled'];
const DEFAULT_SETTINGS = {
  logs_retention_days: 90,
  logs_trim_days: 7,
  mod_runs_retention_days: 7,
  audit_logs_retention_days: 365,
  auto_enabled: true,
  auto_hour: 4,
  vacuum_enabled: true,
};
const PHASE_LABELS = {
  waiting_idle: '正在等待在途请求完成',
  prepare: '正在准备维护',
  logs_retention: '正在清理过期日志',
  logs_trim: '正在压缩历史日志附加字段',
  aux_tables: '正在清理规则运行记录',
  checkpoint: '正在整理数据库写入',
  vacuum: '正在整理数据库空间',
  incremental_vacuum: '正在回收空闲页',
  idle: '即将完成',
};
const POLL_INTERVAL_MS = 1000;
const RETENTION_RANGE_DAYS = 92;
const KEY_TABLES = ['logs', 'mod_runs', 'audit_logs'];

let root = null;
let alive = false;
let loadSeq = 0;
let state = null;

const $ = (sel, el = root) => (el ? el.querySelector(sel) : null);
const esc = (value) => escapeHtml(value === null || value === undefined ? '' : value);
const num = (value, fallback = 0) => {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
};
const str = (value) => (value === null || value === undefined ? '' : String(value));
const bool = (value, fallback = false) => {
  if (typeof value === 'boolean') return value;
  if (value === 1 || value === 0) return value === 1;
  return fallback;
};
const pad2 = (n) => String(n).padStart(2, '0');
const clampPct = (value) => Math.max(0, Math.min(100, Math.round(num(value))));

/* --------------------------------------------------------------------------
 * Small pure helpers
 * ------------------------------------------------------------------------ */

function freshState() {
  return {
    loaded: false,
    loading: true,
    fatal: '',
    alert: '',
    viewBuilt: false,
    data: null,
    savedSettings: { ...DEFAULT_SETTINGS },
    form: { ...DEFAULT_SETTINGS },
    formError: '',
    saving: false,
    starting: null, // null | true (vacuum) | false (cleanup only)
    running: false,
    phase: '',
    progress: 0,
    started_at: 0,
    trigger: '',
    relay_paused: false,
    pollTimer: null,
    pollBusy: false,
    pollFailures: 0,
    sawRunning: false,
  };
}

function normalizeSettings(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const out = {};
  for (const key of SETTING_KEYS) {
    if (BOOL_KEYS.includes(key)) out[key] = bool(src[key], DEFAULT_SETTINGS[key]);
    else out[key] = Math.round(num(src[key], DEFAULT_SETTINGS[key]));
  }
  return out;
}

function normalizeOverview(raw) {
  const data = raw && typeof raw === 'object' ? raw : {};
  const objectOr = (value) => (value && typeof value === 'object' && !Array.isArray(value) ? value : {});
  const backupsRaw = objectOr(data.backups);
  const backupsItems = Array.isArray(backupsRaw.items) ? backupsRaw.items.filter((item) => item && typeof item === 'object') : [];
  return {
    ...data,
    now: num(data.now),
    running: !!data.running,
    phase: str(data.phase),
    progress: clampPct(data.progress),
    started_at: num(data.started_at),
    trigger: str(data.trigger),
    relay_paused: !!data.relay_paused,
    relay_wait_timeout_sec: num(data.relay_wait_timeout_sec),
    auto_task_running: !!data.auto_task_running,
    next_auto_at: num(data.next_auto_at),
    settings: normalizeSettings(data.settings),
    limits: objectOr(data.limits),
    database: objectOr(data.database),
    logs: objectOr(data.logs),
    mod_runs: objectOr(data.mod_runs),
    audit_logs: objectOr(data.audit_logs),
    quota_reservations: objectOr(data.quota_reservations),
    tables: Array.isArray(data.tables) ? data.tables.filter((t) => t && typeof t === 'object') : [],
    backups: {
      ...backupsRaw,
      items: backupsItems,
      count: num(backupsRaw.count, backupsItems.length),
      total_mb: num(backupsRaw.total_mb),
      protected_count: num(backupsRaw.protected_count),
      protected_mb: num(backupsRaw.protected_mb),
      auto_keep: num(backupsRaw.auto_keep, 2),
    },
    history: Array.isArray(data.history) ? data.history.filter((run) => run && typeof run === 'object') : [],
    last_run: data.last_run && typeof data.last_run === 'object' ? data.last_run : null,
  };
}

function settingDiff() {
  if (!state || !state.form || !state.savedSettings) return {};
  const diff = {};
  for (const key of SETTING_KEYS) {
    if (state.form[key] !== state.savedSettings[key]) diff[key] = state.form[key];
  }
  return diff;
}

function isDirty() {
  return Object.keys(settingDiff()).length > 0;
}

function formatMB(value) {
  return `${formatNumber(num(value), 2)} MB`;
}

function sizeLabel(bytes) {
  const b = Math.max(0, num(bytes));
  if (b === 0) return '0 MB';
  if (b < 1024) return `${formatNumber(b)} B`;
  if (b < 1024 * 1024) return `${formatNumber(b / 1024, 1)} KB`;
  return `${formatNumber(b / (1024 * 1024), 2)} MB`;
}

function formatDuration(ms) {
  const n = Math.max(0, num(ms));
  if (n < 1000) return `${formatNumber(n)} ms`;
  if (n < 60000) {
    const seconds = n / 1000;
    return `${formatNumber(seconds, seconds < 10 ? 2 : 1)} 秒`;
  }
  const minutes = Math.floor(n / 60000);
  const seconds = Math.round((n % 60000) / 1000);
  return seconds ? `${minutes} 分 ${seconds} 秒` : `${minutes} 分`;
}

function phaseLabel(phase) {
  return PHASE_LABELS[str(phase)] || '正在维护数据库';
}

function triggerText(trigger) {
  const key = str(trigger);
  if (key === 'auto') return '自动';
  if (key === 'manual') return '手动';
  return key || '—';
}

function triggerLongText(trigger) {
  return str(trigger) === 'auto' ? '自动触发' : '手动触发';
}

function runStartedText() {
  const started = num(state && state.started_at);
  return started ? `开始于 ${formatDateTime(started, { seconds: true })}` : '正在启动维护任务';
}

function emptyStateHtml(iconName, title, desc) {
  return `<div class="mnt-empty">
    <span class="mnt-empty-ico" aria-hidden="true">${icon(iconName, 18)}</span>
    <div class="mnt-empty-title">${esc(title)}</div>
    ${desc ? `<p class="mnt-empty-desc">${esc(desc)}</p>` : ''}
  </div>`;
}

function autoNextInfo() {
  const data = (state && state.data) || {};
  const form = (state && state.form) || { ...DEFAULT_SETTINGS };
  const saved = (state && state.savedSettings) || { ...DEFAULT_SETTINGS };
  const formAuto = !!form.auto_enabled;
  const savedAuto = !!saved.auto_enabled;
  const hourChanged = Number(form.auto_hour) !== Number(saved.auto_hour);
  if (!formAuto) {
    return { text: savedAuto ? '自动维护已关闭，保存后不再自动执行' : '自动维护已关闭', tone: 'muted' };
  }
  if (!savedAuto || hourChanged) return { text: `保存后按每天 ${pad2(num(form.auto_hour))}:00 执行`, tone: 'dirty' };
  if (!data.auto_task_running) return { text: '当前调度器未运行，自动维护不会触发', tone: 'warn' };
  if (num(data.next_auto_at) > 0) return { text: `下次自动维护：${formatDateTime(data.next_auto_at)}`, tone: '' };
  return { text: '下次自动维护时间待计算', tone: 'muted' };
}

function vacuumInfo(run) {
  if (run && run.vacuumed) {
    return { text: run.converted_auto_vacuum ? '已整理空间并转为增量回收' : '已整理空间', tone: 'ok' };
  }
  switch (str(run && run.vacuum_skipped)) {
    case 'busy': return { text: '有请求进行中，本次未整理空间', tone: 'warn' };
    case 'disabled': return { text: '本次跳过空间整理', tone: 'muted' };
    case 'nothing_to_reclaim': return { text: '无需整理空间', tone: 'muted' };
    case 'error': return { text: '整理空间失败', tone: 'danger' };
    default: return { text: '未整理空间', tone: 'muted' };
  }
}

/* --------------------------------------------------------------------------
 * Page shell, skeleton, content skeleton
 * ------------------------------------------------------------------------ */

function pageShellHtml() {
  return `<div class="adm-page mnt-page">
    <header class="adm-head mnt-head">
      <div class="adm-head-main">
        <h1 class="adm-title">数据维护</h1>
        <p class="adm-sub">清理过期数据、压缩历史日志并回收数据库空间</p>
      </div>
      <div class="adm-actions mnt-head-actions">
        <button type="button" class="icon-btn bare adm-refresh mnt-refresh" id="mnt-refresh" data-action="refresh" aria-label="刷新维护数据" title="刷新维护数据">${icon('refresh', 18)}</button>
      </div>
    </header>
    <div id="mnt-body"></div>
  </div>`;
}

function skeletonHtml() {
  const stat = `<div class="adm-stat mnt-stat mnt-skel-stat" aria-hidden="true">
      <div class="mnt-skel-row"><span class="skeleton skeleton-text" style="width:38%"></span><span class="skeleton mnt-skel-ico"></span></div>
      <span class="skeleton mnt-skel-value"></span>
      <span class="skeleton skeleton-text" style="width:82%"></span>
      <span class="skeleton skeleton-text" style="width:58%"></span>
    </div>`;
  const card = (lines) => `<div class="adm-card mnt-card mnt-skel-card" aria-hidden="true">
      <div class="mnt-skel-row"><span class="skeleton mnt-skel-ico"></span><span class="skeleton skeleton-text" style="width:34%"></span></div>
      ${Array.from({ length: lines }, (_, i) => `<span class="skeleton skeleton-text" style="width:${[92, 78, 64][i % 3]}%"></span>`).join('')}
    </div>`;
  return `<div class="mnt-skeleton" aria-busy="true" aria-label="正在加载维护数据">
    <span class="sr-only">正在加载维护数据</span>
    <div class="adm-stats mnt-stats">${stat}${stat}${stat}${stat}</div>
    <div class="mnt-grid">
      <div class="mnt-col">${card(6)}${card(8)}</div>
      <div class="mnt-col">${card(7)}${card(4)}</div>
    </div>
    ${card(4)}
  </div>`;
}

function renderSkeleton() {
  const body = $('#mnt-body');
  if (body) body.innerHTML = skeletonHtml();
  state.viewBuilt = false;
}

function fatalHtml(message) {
  return `<div class="adm-card mnt-fatal" role="alert">
    <div class="state is-error mnt-fatal-state">
      <span class="state-icon" aria-hidden="true">${icon('alert', 22)}</span>
      <div class="state-title">维护信息加载失败</div>
      <p class="state-desc">${esc(message || '请检查网络连接后重试')}</p>
      <div class="state-actions">
        <button type="button" class="btn btn-primary btn-sm" data-action="retry" title="重新加载维护数据">${icon('refresh', 15)}<span>重新加载</span></button>
      </div>
    </div>
  </div>`;
}

function renderFatal() {
  const body = $('#mnt-body');
  if (body) body.innerHTML = fatalHtml(state.fatal);
  state.viewBuilt = false;
}

/* --------------------------------------------------------------------------
 * Content skeleton (built once per successful load)
 * ------------------------------------------------------------------------ */

function retentionOptions(choices, current, zeroLabel) {
  const list = (Array.isArray(choices) && choices.length ? choices : []).map((v) => Math.round(num(v)));
  const currentValue = Math.round(num(current, 90));
  if (!list.includes(currentValue)) list.push(currentValue);
  return list.map((n) => `<option value="${n}"${n === currentValue ? ' selected' : ''}>${esc(n === 0 ? zeroLabel : `${n} 天`)}</option>`).join('');
}

function hourOptions(choices, current) {
  const source = Array.isArray(choices) && choices.length ? choices : Array.from({ length: 24 }, (_, i) => i);
  const list = [...new Set(source.map((v) => Math.round(num(v))).filter((v) => v >= 0 && v <= 23))].sort((a, b) => a - b);
  const currentValue = Math.round(num(current, 4));
  if (!list.includes(currentValue)) list.push(currentValue);
  return list.map((h) => `<option value="${h}"${h === currentValue ? ' selected' : ''}>每天 ${pad2(h)}:00</option>`).join('');
}

function formHtml() {
  const data = (state && state.data) || {};
  const limits = data.limits || {};
  const choices = limits.choices || {};
  const defaults = limits.defaults || {};
  const form = (state && state.form) || { ...DEFAULT_SETTINGS };
  const minRetention = num(limits.log_retention_min_nonzero, 35);
  const defaultRetention = num(defaults.logs_retention_days, 90);
  return `<form id="mnt-form" class="mnt-form" novalidate autocomplete="off">
    <div id="mnt-form-error" class="mnt-inline-error" role="alert" hidden></div>
    <div class="mnt-fields">
      <div class="mnt-field">
        <div class="mnt-field-top">
          <label class="mnt-field-label" for="mnt-logs-retention">日志保留天数</label>
          <select id="mnt-logs-retention" class="select mnt-select" data-setting="logs_retention_days" aria-describedby="mnt-hint-retention mnt-hint-retention-range">${retentionOptions(choices.logs_retention_days, form.logs_retention_days, '永久保留')}</select>
        </div>
        <p class="mnt-hint" id="mnt-hint-retention"><span class="mnt-form-stat" data-stat="logs_retention_days"></span><span class="mnt-hint-sep"> · </span><span>超过保留期的用量日志将被永久删除；非 0 最低 ${minRetention} 天，避免影响 1 个月预算与月度统计；默认 ${defaultRetention} 天</span></p>
        <p class="mnt-hint is-warn" id="mnt-hint-retention-range" hidden>${icon('alert', 13)}<span>保留少于 ${RETENTION_RANGE_DAYS} 天时「自定义」${RETENTION_RANGE_DAYS} 天范围可能缺失最旧几天</span></p>
      </div>
      <div class="mnt-field">
        <div class="mnt-field-top">
          <label class="mnt-field-label" for="mnt-logs-trim">历史日志附加字段压缩</label>
          <select id="mnt-logs-trim" class="select mnt-select" data-setting="logs_trim_days" aria-describedby="mnt-hint-trim">${retentionOptions(choices.logs_trim_days, form.logs_trim_days, '不压缩')}</select>
        </div>
        <p class="mnt-hint" id="mnt-hint-trim"><span class="mnt-form-stat" data-stat="logs_trim_days"></span><span class="mnt-hint-sep"> · </span><span id="mnt-hint-trim-text"></span></p>
      </div>
      <div class="mnt-field">
        <div class="mnt-field-top">
          <label class="mnt-field-label" for="mnt-mod-runs-retention">规则运行记录保留</label>
          <select id="mnt-mod-runs-retention" class="select mnt-select" data-setting="mod_runs_retention_days" aria-describedby="mnt-hint-mod">${retentionOptions(choices.mod_runs_retention_days, form.mod_runs_retention_days, '永久保留')}</select>
        </div>
        <p class="mnt-hint" id="mnt-hint-mod"><span class="mnt-form-stat" data-stat="mod_runs_retention_days"></span><span class="mnt-hint-sep"> · </span><span>超过保留期的规则运行记录将被永久删除；0 为永久保留</span></p>
      </div>
      <div class="mnt-field">
        <div class="mnt-field-top">
          <label class="mnt-field-label" for="mnt-audit-retention">审计日志保留</label>
          <select id="mnt-audit-retention" class="select mnt-select" data-setting="audit_logs_retention_days" aria-describedby="mnt-hint-audit">${retentionOptions(choices.audit_logs_retention_days, form.audit_logs_retention_days, '永久保留')}</select>
        </div>
        <p class="mnt-hint" id="mnt-hint-audit"><span class="mnt-form-stat" data-stat="audit_logs_retention_days"></span><span class="mnt-hint-sep"> · </span><span>超过保留期的审计日志将被永久删除；0 为永久保留</span></p>
      </div>
      <div class="mnt-field">
        <div class="mnt-field-top">
          <label class="mnt-field-label" for="mnt-auto-enabled">自动维护</label>
          <label class="switch mnt-switch" title="自动维护开关">
            <input type="checkbox" id="mnt-auto-enabled" data-setting="auto_enabled"${form.auto_enabled ? ' checked' : ''} aria-describedby="mnt-hint-auto mnt-auto-next">
          </label>
        </div>
        <p class="mnt-hint" id="mnt-hint-auto">由调度器在设定小时执行一次；若当天错过不补；需调度器运行</p>
        <div class="mnt-auto-row">
          <div class="mnt-auto-hour">
            <label class="mnt-mini-label" for="mnt-auto-hour">每日执行时段</label>
            <select id="mnt-auto-hour" class="select mnt-select mnt-select-sm" data-setting="auto_hour" aria-describedby="mnt-auto-next">${hourOptions(limits.auto_hour_choices, form.auto_hour)}</select>
          </div>
          <span class="mnt-sched-state" id="mnt-sched-state"></span>
        </div>
        <p class="mnt-auto-next" id="mnt-auto-next" aria-live="polite"></p>
      </div>
      <div class="mnt-field">
        <div class="mnt-field-top">
          <label class="mnt-field-label" for="mnt-vacuum-enabled">清理后整理空间</label>
          <label class="switch mnt-switch" title="清理后整理空间开关">
            <input type="checkbox" id="mnt-vacuum-enabled" data-setting="vacuum_enabled"${form.vacuum_enabled ? ' checked' : ''} aria-describedby="mnt-hint-vacuum mnt-hint-vacuum-off">
          </label>
        </div>
        <p class="mnt-hint" id="mnt-hint-vacuum">开启后首次整理会把数据库转为增量回收并 VACUUM 一次，可能需数秒至数十秒；之后每次清理后用增量回收 + WAL 截断</p>
        <p class="mnt-hint" id="mnt-hint-vacuum-off">关闭则只删数据、不回收文件，数据库文件不会变小；自动维护遵循此开关，手动「立即清理并优化」始终整理空间</p>
      </div>
    </div>
    <div class="mnt-form-foot">
      <div class="mnt-form-foot-note">${icon('info', 13)}<span>保存后生效；刷新页面会丢失未保存的修改</span></div>
      <div class="mnt-form-btns">
        <button type="button" class="btn btn-outline" id="mnt-reset-defaults" data-action="reset-defaults" title="将表单填入默认值，保存后生效">重置为默认</button>
        <button type="submit" class="btn btn-primary" id="mnt-save" title="保存维护设置，保存后生效">${icon('check', 15)}<span>保存设置</span></button>
      </div>
    </div>
  </form>`;
}

function contentHtml() {
  return `<div id="mnt-alert" class="mnt-alert" role="alert" hidden></div>
  <div id="mnt-running-slot"></div>
  <div id="mnt-run-error" class="mnt-alert mnt-run-error" role="alert" hidden></div>
  <section id="mnt-stats" class="adm-stats mnt-stats" aria-label="存储概览"></section>
  <div class="mnt-grid">
    <div class="mnt-col">
      <section class="adm-card mnt-card mnt-run-card" aria-labelledby="mnt-run-title">
        <header class="mnt-card-head">
          <div class="mnt-card-headmain">
            <div class="mnt-card-title-row">
              <span class="mnt-card-ico is-blue" aria-hidden="true">${icon('play', 17)}</span>
              <h2 class="mnt-card-title" id="mnt-run-title">立即维护</h2>
              <span class="mnt-pill">按当前策略</span>
            </div>
            <p class="mnt-card-desc">按当前策略清理过期数据、压缩附加字段并整理数据库空间</p>
          </div>
        </header>
        <div id="mnt-run-summary"></div>
        <div id="mnt-run-buttons" class="mnt-run-actions"></div>
        <p class="mnt-run-foot">${icon('info', 13)}<span>「立即清理并优化」始终整理空间，首次可能需数秒至数十秒；「仅清理不整理空间」只删除数据，数据库文件不会变小</span></p>
        <div id="mnt-unsaved-note" class="mnt-unsaved-note" hidden>${icon('alert', 14)}<span>保留策略有未保存的修改，立即维护仍按已保存策略执行</span></div>
      </section>
      <section class="adm-card mnt-card mnt-policy-card" aria-labelledby="mnt-policy-title">
        <header class="mnt-card-head">
          <div class="mnt-card-headmain">
            <div class="mnt-card-title-row">
              <span class="mnt-card-ico is-violet" aria-hidden="true">${icon('settings', 17)}</span>
              <h2 class="mnt-card-title" id="mnt-policy-title">保留策略</h2>
              <span class="mnt-pill is-dirty" id="mnt-dirty-pill" hidden>有未保存修改</span>
            </div>
            <p class="mnt-card-desc">保存后生效，自动维护与立即维护按此策略确定清理范围</p>
          </div>
        </header>
        ${formHtml()}
      </section>
    </div>
    <div class="mnt-col">
      <section class="adm-card mnt-card mnt-storage-card" aria-labelledby="mnt-storage-title">
        <header class="mnt-card-head">
          <div class="mnt-card-headmain">
            <div class="mnt-card-title-row">
              <span class="mnt-card-ico is-teal" aria-hidden="true">${icon('database', 17)}</span>
              <h2 class="mnt-card-title" id="mnt-storage-title">存储构成</h2>
            </div>
            <p class="mnt-card-desc">日志字段、各表行数与空闲页占用</p>
          </div>
        </header>
        <div id="mnt-storage-body"></div>
      </section>
      <section class="adm-card mnt-card mnt-backup-card" aria-labelledby="mnt-backup-title">
        <header class="mnt-card-head">
          <div class="mnt-card-headmain">
            <div class="mnt-card-title-row">
              <span class="mnt-card-ico is-amber" aria-hidden="true">${icon('shield', 17)}</span>
              <h2 class="mnt-card-title" id="mnt-backup-title">升级数据库备份</h2>
            </div>
            <p class="mnt-card-desc">升级前自动留存，当前可回滚的备份始终受保护</p>
          </div>
          <span class="mnt-pill" id="mnt-backup-pill" hidden></span>
        </header>
        <div id="mnt-backup-body"></div>
      </section>
    </div>
  </div>
  <section class="adm-card mnt-card mnt-history-card" aria-labelledby="mnt-history-title">
    <header class="mnt-card-head">
      <div class="mnt-card-headmain">
        <div class="mnt-card-title-row">
          <span class="mnt-card-ico is-blue" aria-hidden="true">${icon('clock', 17)}</span>
          <h2 class="mnt-card-title" id="mnt-history-title">最近维护记录</h2>
        </div>
        <p class="mnt-card-desc">保留最近 10 次维护记录，最新在前</p>
      </div>
      <span class="mnt-pill" id="mnt-history-pill" hidden></span>
    </header>
    <div id="mnt-history-body"></div>
  </section>`;
}

function buildContentView() {
  const body = $('#mnt-body');
  if (!body) return;
  body.innerHTML = contentHtml();
  state.viewBuilt = true;
}

/* --------------------------------------------------------------------------
 * Section renderers
 * ------------------------------------------------------------------------ */

function renderAlert() {
  const el = $('#mnt-alert');
  if (!el) return;
  if (!state.alert) {
    el.hidden = true;
    el.innerHTML = '';
    return;
  }
  el.hidden = false;
  el.innerHTML = `<span class="mnt-alert-ico" aria-hidden="true">${icon('alert', 16)}</span>
    <div class="mnt-alert-main"><b>刷新失败</b><span>${esc(state.alert)}</span></div>
    <button type="button" class="btn btn-outline btn-sm mnt-alert-btn" data-action="refresh" title="重新加载维护数据">${icon('refresh', 14)}<span>重试</span></button>`;
}

function renderRunError() {
  const el = $('#mnt-run-error');
  if (!el) return;
  const run = state.data && state.data.last_run;
  const show = !state.running && run && run.status === 'error';
  if (!show) {
    el.hidden = true;
    el.innerHTML = '';
    return;
  }
  el.hidden = false;
  el.innerHTML = `<span class="mnt-alert-ico" aria-hidden="true">${icon('alert-circle', 16)}</span>
    <div class="mnt-alert-main"><b>最近一次维护失败</b><span>${esc(run.message || '维护执行失败，请查看最近维护记录')}</span></div>
    <span class="mnt-alert-time">${esc(formatDateTime(run.finished_at || run.started_at, { seconds: true }))}</span>`;
}

function runningHtml() {
  const phase = state.phase || 'waiting_idle';
  const label = phaseLabel(phase);
  const pct = clampPct(state.progress);
  return `<section class="mnt-running" data-phase="${esc(phase)}" aria-label="维护运行状态">
    <span class="mnt-running-ico" aria-hidden="true">${icon('refresh', 18)}</span>
    <div class="mnt-running-main">
      <div class="mnt-running-top">
        <div class="mnt-running-title">正在维护数据库<span class="mnt-running-tag">${esc(triggerLongText(state.trigger))}</span></div>
        <div class="mnt-running-pct" aria-hidden="true">${pct}%</div>
      </div>
      <div class="mnt-running-phase" id="mnt-running-phase" aria-live="polite">${esc(label)}</div>
      <div class="mnt-progress" id="mnt-running-bar" role="progressbar" aria-label="维护进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}" aria-valuetext="${esc(label)}，${pct}%"><i style="width:${pct}%"></i></div>
      <div class="mnt-running-meta">
        <span>${icon('clock', 13)}<span data-run-started>${esc(runStartedText())}</span></span>
        <span>${icon('info', 13)}<span>维护期间新的转发请求会短暂等待，通常数秒至数十秒</span></span>
      </div>
    </div>
  </section>`;
}

function renderRunning() {
  const slot = $('#mnt-running-slot');
  if (!slot) return;
  if (!state.running) {
    if (slot.firstChild) slot.innerHTML = '';
    return;
  }
  const phase = state.phase || 'waiting_idle';
  const label = phaseLabel(phase);
  const pct = clampPct(state.progress);
  const card = slot.querySelector('.mnt-running');
  if (!card) {
    slot.innerHTML = runningHtml();
    return;
  }
  card.setAttribute('data-phase', phase);
  const phaseEl = card.querySelector('.mnt-running-phase');
  if (phaseEl) phaseEl.textContent = label;
  const pctEl = card.querySelector('.mnt-running-pct');
  if (pctEl) pctEl.textContent = `${pct}%`;
  const bar = card.querySelector('.mnt-progress');
  if (bar) {
    bar.setAttribute('aria-valuenow', String(pct));
    bar.setAttribute('aria-valuetext', `${label}，${pct}%`);
    const fill = bar.querySelector('i');
    if (fill) fill.style.width = `${pct}%`;
  }
  const tag = card.querySelector('.mnt-running-tag');
  if (tag) tag.textContent = triggerLongText(state.trigger);
  const started = card.querySelector('[data-run-started]');
  if (started) started.textContent = runStartedText();
}

function renderStats() {
  const host = $('#mnt-stats');
  if (!host) return;
  const data = state.data;
  const saved = state.savedSettings;
  const db = data.database || {};
  const logs = data.logs || {};
  const backups = data.backups || {};
  const pageKb = Math.max(1, Math.round(num(db.page_size, 4096) / 1024));
  const pageCount = num(db.page_count);
  const logRange = logs.rows > 0
    ? `最早 ${formatDateStr(logs.oldest_at)} → 最新 ${formatDateStr(logs.newest_at)}`
    : '暂无日志数据';
  const retentionText = saved.logs_retention_days === 0 ? '永久保留' : `保留 ${formatNumber(saved.logs_retention_days)} 天`;
  const backupSub1 = backups.count > 0
    ? `${formatNumber(backups.count)} 份 · 受保护 ${formatNumber(backups.protected_count)} 份`
    : '暂无升级数据库备份';
  const backupSub2 = backups.count > 0
    ? `受保护 ${formatMB(backups.protected_mb)} · 自动保留最近 ${formatNumber(backups.auto_keep)} 份`
    : '成功升级后自动生成';
  host.innerHTML = `
    <article class="adm-stat mnt-stat">
      <div class="adm-stat-head">
        <span class="adm-stat-label">数据库文件</span>
        <span class="mnt-stat-ico is-blue" aria-hidden="true">${icon('database', 15)}</span>
      </div>
      <div class="adm-stat-val">${esc(formatNumber(db.file_mb, 2))}<span class="adm-stat-unit">MB</span></div>
      <div class="mnt-stat-subs">
        <div class="adm-stat-sub">WAL ${esc(formatMB(db.wal_mb))}<span class="mnt-sep">·</span>可回收 ${esc(formatMB(db.reclaimable_mb))}</div>
        <div class="adm-stat-sub">${esc(formatNumber(pageCount))} 页 × ${esc(formatNumber(pageKb))} KB<span class="mnt-sep">·</span>空闲 ${esc(formatNumber(db.freelist_count))} 页</div>
      </div>
    </article>
    <article class="adm-stat mnt-stat">
      <div class="adm-stat-head">
        <span class="adm-stat-label">用量日志</span>
        <span class="mnt-stat-ico is-teal" aria-hidden="true">${icon('list', 15)}</span>
      </div>
      <div class="adm-stat-val">${esc(formatNumber(logs.rows))}<span class="adm-stat-unit">条</span></div>
      <div class="mnt-stat-subs">
        <div class="adm-stat-sub">${esc(logRange)}</div>
        <div class="adm-stat-sub">${esc(retentionText)}</div>
      </div>
    </article>
    <article class="adm-stat mnt-stat">
      <div class="adm-stat-head">
        <span class="adm-stat-label">历史附加字段</span>
        <span class="mnt-stat-ico is-violet" aria-hidden="true">${icon('file-text', 15)}</span>
      </div>
      <div class="adm-stat-val">${esc(formatNumber(logs.other_mb, 2))}<span class="adm-stat-unit">MB</span></div>
      <div class="mnt-stat-subs">
        <div class="adm-stat-sub">${esc(formatNumber(logs.other_large_rows))} 条超过 512 B</div>
        <div class="adm-stat-sub">压缩候选 ${esc(formatNumber(logs.trim_candidate_rows))} 条 / ${esc(formatMB(logs.trim_candidate_mb))}</div>
      </div>
    </article>
    <article class="adm-stat mnt-stat">
      <div class="adm-stat-head">
        <span class="adm-stat-label">升级数据库备份</span>
        <span class="mnt-stat-ico is-amber" aria-hidden="true">${icon('shield', 15)}</span>
      </div>
      <div class="adm-stat-val">${esc(formatNumber(backups.total_mb, 2))}<span class="adm-stat-unit">MB</span></div>
      <div class="mnt-stat-subs">
        <div class="adm-stat-sub">${esc(backupSub1)}</div>
        <div class="adm-stat-sub">${esc(backupSub2)}</div>
      </div>
    </article>`;
}

function runPlanItems() {
  const data = state.data;
  const saved = state.savedSettings;
  const logs = data.logs || {};
  const db = data.database || {};
  const items = [];
  items.push({
    label: '用量日志',
    html: saved.logs_retention_days === 0
      ? '永久保留，不删除过期日志'
      : `删除 <b>${formatNumber(saved.logs_retention_days)}</b> 天前的用量日志 · 当前约 <b>${formatNumber(logs.expired_rows)}</b> 条过期`,
  });
  items.push({
    label: '附加字段',
    html: saved.logs_trim_days === 0
      ? '不压缩历史附加字段'
      : `压缩 <b>${formatNumber(saved.logs_trim_days)}</b> 天前日志的附加字段 · 候选 <b>${formatNumber(logs.trim_candidate_rows)}</b> 条 / <b>${formatMB(logs.trim_candidate_mb)}</b>`,
  });
  items.push({
    label: '运行记录',
    html: saved.mod_runs_retention_days === 0
      ? '永久保留规则运行记录'
      : `清理 <b>${formatNumber(saved.mod_runs_retention_days)}</b> 天前的规则运行记录 · 当前约 <b>${formatNumber(data.mod_runs.expired_rows)}</b> 条`,
  });
  items.push({
    label: '审计日志',
    html: saved.audit_logs_retention_days === 0
      ? '永久保留审计日志'
      : `清理 <b>${formatNumber(saved.audit_logs_retention_days)}</b> 天前的审计日志 · 当前约 <b>${formatNumber(data.audit_logs.expired_rows)}</b> 条`,
  });
  items.push({
    label: '过期预占',
    html: `清理已过期的额度预占 · 当前 <b>${formatNumber(data.quota_reservations.expired_rows)}</b> 条`,
  });
  items.push({
    label: '空间整理',
    html: saved.vacuum_enabled
      ? `清理后整理空间 · 当前可回收 <b>${formatMB(db.reclaimable_mb)}</b>`
      : `自动维护不整理空间 · 当前可回收 <b>${formatMB(db.reclaimable_mb)}</b>`,
  });
  return items;
}

function renderRunButtons() {
  const host = $('#mnt-run-buttons');
  if (!host) return;
  const running = !!state.running;
  const starting = state.starting !== null;
  const busy = running || starting;
  const primaryStarting = state.starting === true;
  const cleanStarting = state.starting === false;
  const primaryLabel = primaryStarting ? '正在启动…' : (running ? '维护进行中' : '立即清理并优化');
  const cleanLabel = cleanStarting ? '正在启动…' : '仅清理不整理空间';
  const primaryIcon = primaryStarting || (running && !starting)
    ? `<span class="mnt-spin" aria-hidden="true"></span>`
    : icon('play', 15);
  const cleanIcon = cleanStarting ? `<span class="mnt-spin" aria-hidden="true"></span>` : icon('trash', 15);
  host.innerHTML = `
    <button type="button" class="btn btn-primary mnt-run-btn" id="mnt-run-primary" data-action="run" data-vacuum="true"${busy ? ' disabled' : ''} aria-busy="${busy ? 'true' : 'false'}" aria-label="立即清理并优化：按当前策略清理并整理数据库空间" title="按当前策略清理并整理数据库空间">
      ${primaryIcon}<span>${esc(primaryLabel)}</span>
    </button>
    <button type="button" class="btn btn-outline mnt-run-btn" id="mnt-run-clean" data-action="run" data-vacuum="false"${busy ? ' disabled' : ''} aria-busy="${busy ? 'true' : 'false'}" aria-label="仅清理不整理空间：按当前策略删除过期数据" title="仅清理不整理空间，数据库文件不会变小">
      ${cleanIcon}<span>${esc(cleanLabel)}</span>
    </button>`;
}

function renderRunCard() {
  const summary = $('#mnt-run-summary');
  if (summary) {
    summary.innerHTML = `<ul class="mnt-plan" aria-label="当前策略将执行的内容">${runPlanItems().map((item) => `<li><span class="mnt-plan-label">${esc(item.label)}</span><span class="mnt-plan-val">${item.html}</span></li>`).join('')}</ul>`;
  }
  renderRunButtons();
  const unsaved = $('#mnt-unsaved-note');
  if (unsaved) unsaved.hidden = !isDirty();
}

function renderStorage() {
  const host = $('#mnt-storage-body');
  if (!host) return;
  const data = state.data;
  const db = data.database || {};
  const logs = data.logs || {};
  const fileB = Math.max(0, num(db.file_bytes));
  const otherB = Math.max(0, num(logs.other_bytes));
  const errorB = Math.max(0, num(logs.error_message_bytes));
  const requestB = Math.max(0, num(logs.request_id_bytes));
  const measured = otherB + errorB + requestB;
  const totalB = Math.max(fileB, measured);
  const restB = Math.max(0, fileB - measured);
  const pct = (bytes) => (totalB > 0 ? (bytes / totalB) * 100 : 0);
  const segments = [
    { cls: 'is-other', name: '历史附加字段 other', bytes: otherB },
    { cls: 'is-error', name: '错误信息 error_message', bytes: errorB },
    { cls: 'is-req', name: '请求 ID request_id', bytes: requestB },
    { cls: 'is-rest', name: '其它估算', bytes: restB, extra: '其余表数据、索引与空闲页' },
  ];
  const bar = segments
    .filter((seg) => seg.bytes > 0)
    .map((seg) => `<i class="${seg.cls}" style="width:${pct(seg.bytes).toFixed(3)}%" title="${esc(seg.name)} ${esc(sizeLabel(seg.bytes))}（${esc(formatPercent(pct(seg.bytes), 2))}）"></i>`)
    .join('') || '<i class="is-rest" style="width:100%"></i>';
  const legend = segments.map((seg) => `<li>
      <span class="mnt-lg-dot ${seg.cls}" aria-hidden="true"></span>
      <span class="mnt-lg-name">${esc(seg.name)}${seg.extra ? `<small>${esc(seg.extra)}</small>` : ''}</span>
      <span class="mnt-lg-val">${esc(sizeLabel(seg.bytes))}</span>
      <span class="mnt-lg-pct">${esc(formatPercent(pct(seg.bytes), 2))}</span>
    </li>`).join('');
  const barLabel = `数据库文件构成：${segments.map((seg) => `${seg.name} ${sizeLabel(seg.bytes)}`).join('，')}`;

  const tables = data.tables
    .map((item) => ({ name: str(item.name), rows: num(item.rows) }))
    .filter((item) => item.name);
  tables.sort((a, b) => {
    const ai = KEY_TABLES.indexOf(a.name);
    const bi = KEY_TABLES.indexOf(b.name);
    if (ai === -1 && bi === -1) return 0;
    if (ai === -1) return 1;
    if (bi === -1) return -1;
    return ai - bi;
  });
  const tablesHtml = tables.length
    ? `<ul class="mnt-tables" aria-label="各表行数">${tables.map((item) => `<li class="mnt-table-item${KEY_TABLES.includes(item.name) ? ' is-key' : ''}" title="${esc(item.name)}：${esc(formatNumber(item.rows))} 行"><span class="mnt-table-name">${esc(item.name)}</span><span class="mnt-table-rows">${esc(formatNumber(item.rows))}</span></li>`).join('')}</ul>`
    : `<p class="mnt-hint">暂无表数据</p>`;

  const autoVac = num(db.auto_vacuum);
  const autoNote = autoVac === 2
    ? `<div class="mnt-inline-note is-ok">${icon('check-circle', 14)}<span>数据库已启用增量回收，后续维护仅回收空闲页</span></div>`
    : `<div class="mnt-inline-note is-info">${icon('info', 14)}<span>首次维护会将数据库转为增量回收并 VACUUM 一次，期间会短暂阻塞写入</span></div>`;

  host.innerHTML = `
    <div class="mnt-subhead">
      <span class="mnt-subtitle">数据库文件构成</span>
      <span class="mnt-submeta">按字节占比</span>
    </div>
    <div class="mnt-bar" role="img" aria-label="${esc(barLabel)}">${bar}</div>
    <ul class="mnt-legend" aria-label="数据库文件构成明细">${legend}</ul>
    ${autoNote}
    <div class="mnt-subhead mnt-subhead-gap">
      <span class="mnt-subtitle">各表行数</span>
      <span class="mnt-submeta">${esc(formatNumber(tables.length))} 张表</span>
    </div>
    ${tablesHtml}
    <p class="mnt-footnote">${icon('info', 13)}<span>数据库 = 表数据 + 索引 + 空闲页；当前空闲页 ${esc(formatNumber(db.freelist_count))} 页，约可回收 ${esc(formatMB(db.reclaimable_mb))}</span></p>`;
}

function renderBackups() {
  const host = $('#mnt-backup-body');
  if (!host) return;
  const backups = (state.data && state.data.backups) || {};
  const items = Array.isArray(backups.items) ? backups.items : [];
  const pill = $('#mnt-backup-pill');
  if (pill) {
    pill.hidden = false;
    pill.textContent = `${formatNumber(num(backups.count, items.length))} 份 · ${formatMB(backups.total_mb)}`;
  }
  let html = '';
  if (!items.length) {
    html += emptyStateHtml('database', '未发现升级数据库备份', '升级前数据库备份位于 data/backups，成功升级后自动生成');
  } else {
    html += `<ul class="mnt-backups" aria-label="升级数据库备份列表">${items.map((item) => {
      const name = str(item.name);
      const protectedItem = !!item.protected;
      const badge = protectedItem
        ? `<span class="badge badge-success mnt-backup-badge" title="当前可回滚的备份（last-success），始终保留">${icon('shield', 12)}回滚保护中</span>`
        : `<span class="badge badge-neutral mnt-backup-badge" title="超过保留数量时会被轮转删除，删除后不可恢复">可被轮转</span>`;
      return `<li class="mnt-backup">
        <span class="mnt-backup-ico" aria-hidden="true">${icon('database', 15)}</span>
        <div class="mnt-backup-main">
          <div class="mnt-backup-name" title="${esc(name)}">${esc(name)}</div>
          <div class="mnt-backup-meta">${esc(formatMB(item.size_mb))}<span class="mnt-sep">·</span>${esc(formatNumber(item.age_days))} 天前<span class="mnt-sep">·</span>修改于 ${esc(formatDateTime(item.modified_at))}</div>
        </div>
        ${badge}
      </li>`;
    }).join('')}</ul>`;
  }
  const keep = formatNumber(num(backups.auto_keep, 2));
  html += `<div class="mnt-note">${icon('info', 14)}<p>升级 worker 在每次成功升级后自动轮转：保留最近 ${keep} 份升级前数据库备份与 ${keep} 份应用备份；当前可回滚的备份（last-success）始终保留；被轮转删除的旧备份不可恢复</p></div>`;
  host.innerHTML = html;
}

function historyItemHtml(run) {
  const ok = str(run.status) !== 'error';
  const before = run.before && typeof run.before === 'object' ? run.before : {};
  const after = run.after && typeof run.after === 'object' ? run.after : {};
  const finished = num(run.finished_at) || num(run.started_at);
  const deletedLogs = num(run.deleted_logs);
  const trimmedLogs = num(run.trimmed_logs);
  const trimmedBytes = num(run.trimmed_bytes);
  const deletedModRuns = num(run.deleted_mod_runs);
  const deletedAudit = num(run.deleted_audit_logs);
  const deletedReservations = num(run.deleted_reservations);

  const chips = [];
  const addChip = (text, { zero = false, tone = '' } = {}) => {
    chips.push(`<span class="mnt-chip${zero ? ' is-zero' : ''}${tone ? ` is-${tone}` : ''}">${esc(text)}</span>`);
  };
  addChip(`删除日志 ${formatNumber(deletedLogs)} 条`, { zero: deletedLogs === 0 });
  addChip(trimmedLogs > 0
    ? `压缩日志 ${formatNumber(trimmedLogs)} 条 / ${formatMB(trimmedBytes / (1024 * 1024))}`
    : '压缩日志 0 条', { zero: trimmedLogs === 0 });
  addChip(`清理运行记录 ${formatNumber(deletedModRuns)} 条`, { zero: deletedModRuns === 0 });
  addChip(`审计日志 ${formatNumber(deletedAudit)} 条`, { zero: deletedAudit === 0 });
  if (deletedReservations > 0) addChip(`过期预占 ${formatNumber(deletedReservations)} 条`);
  const vacuum = vacuumInfo(run);
  addChip(vacuum.text, { tone: vacuum.tone });

  const hasBefore = before.file_mb !== undefined && before.file_mb !== null && before.file_mb !== '';
  const hasAfter = after.file_mb !== undefined && after.file_mb !== null && after.file_mb !== '';
  const beforeText = hasBefore ? formatMB(before.file_mb) : '—';
  const afterText = hasAfter ? formatMB(after.file_mb) : '—';
  const freedRaw = run.freed_mb !== undefined && run.freed_mb !== null
    ? Number(run.freed_mb)
    : (run.freed_bytes !== undefined && run.freed_bytes !== null ? Number(run.freed_bytes) / (1024 * 1024) : NaN);
  const freed = Number.isFinite(freedRaw) ? freedRaw : null;
  const freedText = freed === null ? '释放 —' : (freed >= 0 ? `释放 ${formatNumber(freed, 2)} MB` : `空间增加 ${formatNumber(Math.abs(freed), 2)} MB`);
  const freedClass = freed === null ? '' : (freed > 0 ? ' is-plus' : (freed < 0 ? ' is-neg' : ''));
  const freedIcon = freed !== null && freed < 0 ? 'trend-up' : 'trend-down';
  const timeText = finished ? formatDateTime(finished, { seconds: true }) : '—';
  const runId = str(run.run_id);
  const statusIcon = ok ? 'check-circle' : 'alert-circle';
  const message = str(run.message);
  const triggerKey = str(run.trigger);

  return `<li class="mnt-hist${ok ? '' : ' is-error'}">
    <div class="mnt-hist-top">
      <span class="mnt-hist-status ${ok ? 'is-ok' : 'is-err'}">${icon(statusIcon, 15)}<span>${ok ? '成功' : '失败'}</span></span>
      <span class="mnt-hist-time"${runId ? ` title="运行编号 ${esc(runId)}"` : ''}>${esc(timeText)}</span>
      <span class="mnt-hist-tag${triggerKey === 'auto' ? ' is-auto' : ''}">${esc(triggerText(triggerKey))}</span>
      <span class="mnt-hist-dur">耗时 ${esc(formatDuration(run.duration_ms))}</span>
    </div>
    <div class="mnt-hist-chips">${chips.join('')}</div>
    <div class="mnt-hist-meta">
      <span class="mnt-hist-db">${icon('database', 13)}<span>数据库 <b>${esc(beforeText)}</b> → <b>${esc(afterText)}</b></span></span>
      <span class="mnt-hist-freed${freedClass}" data-freed-mb="${freed === null ? '' : esc(freed)}">${icon(freedIcon, 13)}<span>${esc(freedText)}</span></span>
    </div>
    ${message ? `<p class="mnt-hist-msg${ok ? '' : ' is-error'}">${icon(ok ? 'info' : 'alert-circle', 13)}<span>${esc(message)}</span></p>` : ''}
  </li>`;
}

function renderHistory() {
  const host = $('#mnt-history-body');
  if (!host) return;
  const history = (Array.isArray(state.data.history) ? state.data.history : [])
    .slice()
    .sort((a, b) => (num(b.finished_at) || num(b.started_at)) - (num(a.finished_at) || num(a.started_at)));
  const pill = $('#mnt-history-pill');
  if (pill) {
    pill.hidden = history.length === 0;
    pill.textContent = `${formatNumber(history.length)} 条`;
  }
  if (!history.length) {
    host.innerHTML = emptyStateHtml('clock', '暂无维护记录', '首次维护后在此显示');
    return;
  }
  host.innerHTML = `<ol class="mnt-history-list" aria-label="最近维护记录">${history.map((run) => historyItemHtml(run)).join('')}</ol>`;
}

/* --------------------------------------------------------------------------
 * Form sync, dirty state & chrome
 * ------------------------------------------------------------------------ */

function setSelectValue(select, key, value) {
  const raw = String(value);
  if (!Array.from(select.options).some((option) => option.value === raw)) {
    const option = document.createElement('option');
    option.value = raw;
    if (key === 'auto_hour') option.textContent = `每天 ${pad2(num(value))}:00`;
    else if (key === 'logs_retention_days' || key === 'mod_runs_retention_days' || key === 'audit_logs_retention_days') option.textContent = Number(value) === 0 ? '永久保留' : `${formatNumber(value)} 天`;
    else if (key === 'logs_trim_days') option.textContent = Number(value) === 0 ? '不压缩' : `${formatNumber(value)} 天`;
    else option.textContent = raw;
    select.appendChild(option);
  }
  select.value = raw;
}

function syncFormControls() {
  if (!root || !state) return;
  root.querySelectorAll('[data-setting]').forEach((el) => {
    const key = el.getAttribute('data-setting') || '';
    if (!(key in state.form)) return;
    const value = state.form[key];
    if (el instanceof HTMLInputElement && el.type === 'checkbox') el.checked = !!value;
    else if (el instanceof HTMLSelectElement) setSelectValue(el, key, value);
  });
}

function setFormStat(key, html, dirty) {
  const el = root ? root.querySelector(`[data-stat="${key}"]`) : null;
  if (!el) return;
  el.innerHTML = html;
  el.classList.toggle('is-dirty', !!dirty);
}

function updateChrome() {
  if (!root || !state) return;
  const btn = $('#mnt-refresh', root);
  if (!btn) return;
  const busy = !!state.loading || !!state.running;
  const disabled = busy || !!state.saving || state.starting !== null;
  btn.disabled = disabled;
  btn.classList.toggle('is-spinning', busy);
  btn.setAttribute('aria-busy', busy ? 'true' : 'false');
  const label = state.running ? '维护进行中，正在自动刷新状态' : (state.loading ? '正在刷新维护数据' : '刷新维护数据');
  btn.setAttribute('aria-label', label);
  btn.title = label;
}

function updateFormChrome() {
  if (!root || !state) return;
  const data = state.data || {};
  const form = state.form || { ...DEFAULT_SETTINGS };
  const saved = state.savedSettings || { ...DEFAULT_SETTINGS };
  const diff = settingDiff();
  const dirty = Object.keys(diff).length > 0;
  const dirtyKeys = new Set(Object.keys(diff));
  const logs = data.logs || {};
  const modRuns = data.mod_runs || {};
  const audit = data.audit_logs || {};

  const pill = $('#mnt-dirty-pill', root);
  if (pill) pill.hidden = !dirty;
  const unsaved = $('#mnt-unsaved-note', root);
  if (unsaved) unsaved.hidden = !dirty;

  const errEl = $('#mnt-form-error', root);
  if (errEl) {
    errEl.hidden = !state.formError;
    errEl.innerHTML = state.formError ? `${icon('alert-circle', 16)}<span>${esc(state.formError)}</span>` : '';
  }

  setFormStat(
    'logs_retention_days',
    dirtyKeys.has('logs_retention_days')
      ? '已修改，保存后重新统计'
      : (saved.logs_retention_days === 0 ? '永久保留，不删除日志' : `按当前设置预计删除 <b>${formatNumber(logs.expired_rows)}</b> 条`),
    dirtyKeys.has('logs_retention_days'),
  );
  setFormStat(
    'logs_trim_days',
    dirtyKeys.has('logs_trim_days')
      ? '已修改，保存后重新统计'
      : (saved.logs_trim_days === 0 ? '当前不压缩' : `压缩候选 <b>${formatNumber(logs.trim_candidate_rows)}</b> 条 / <b>${formatMB(logs.trim_candidate_mb)}</b>`),
    dirtyKeys.has('logs_trim_days'),
  );
  setFormStat(
    'mod_runs_retention_days',
    dirtyKeys.has('mod_runs_retention_days')
      ? '已修改，保存后重新统计'
      : (saved.mod_runs_retention_days === 0 ? '永久保留，不清理' : `预计清理 <b>${formatNumber(modRuns.expired_rows)}</b> 条`),
    dirtyKeys.has('mod_runs_retention_days'),
  );
  setFormStat(
    'audit_logs_retention_days',
    dirtyKeys.has('audit_logs_retention_days')
      ? '已修改，保存后重新统计'
      : (saved.audit_logs_retention_days === 0 ? '永久保留，不清理' : `预计清理 <b>${formatNumber(audit.expired_rows)}</b> 条`),
    dirtyKeys.has('audit_logs_retention_days'),
  );

  const warn = $('#mnt-hint-retention-range', root);
  if (warn) warn.hidden = !(Number(form.logs_retention_days) !== 0 && Number(form.logs_retention_days) < RETENTION_RANGE_DAYS);

  const trimHint = $('#mnt-hint-trim-text', root);
  if (trimHint) {
    trimHint.textContent = Number(form.logs_trim_days) === 0
      ? '当前不压缩历史附加字段，全部日志的 other 保持原样'
      : `早于所选天数的日志会把 other 原始扩展字段重置为 {}（只用于排障，系统不读取），最近 ${formatNumber(form.logs_trim_days)} 天保持原样`;
  }

  const sched = $('#mnt-sched-state', root);
  if (sched) {
    const autoRunning = !!data.auto_task_running;
    sched.className = `mnt-sched-state ${autoRunning ? 'is-ok' : 'is-warn'}`;
    sched.innerHTML = `<i aria-hidden="true"></i>${autoRunning ? '调度器运行中' : '调度器未运行'}`;
  }
  const nextEl = $('#mnt-auto-next', root);
  if (nextEl) {
    const info = autoNextInfo();
    nextEl.textContent = info.text;
    nextEl.className = `mnt-auto-next${info.tone ? ` is-${info.tone}` : ''}`;
  }

  root.querySelectorAll('[data-setting]').forEach((el) => {
    let disabled = !!state.saving;
    if (el.getAttribute('data-setting') === 'auto_hour') disabled = disabled || !form.auto_enabled;
    el.disabled = disabled;
  });

  const saveBtn = $('#mnt-save', root);
  if (saveBtn) {
    saveBtn.disabled = !!state.saving || !dirty;
    saveBtn.setAttribute('aria-busy', state.saving ? 'true' : 'false');
    saveBtn.innerHTML = state.saving
      ? `<span class="mnt-spin" aria-hidden="true"></span><span>保存中…</span>`
      : `${icon('check', 15)}<span>保存设置</span>`;
    saveBtn.title = state.saving ? '正在保存维护设置' : '保存维护设置，保存后生效';
  }
  const resetBtn = $('#mnt-reset-defaults', root);
  if (resetBtn) {
    const defaults = normalizeSettings((data.limits && data.limits.defaults) || DEFAULT_SETTINGS);
    resetBtn.disabled = !!state.saving || SETTING_KEYS.every((key) => form[key] === defaults[key]);
    resetBtn.title = '将表单填入默认值，保存后生效';
  }
  updateChrome();
}

function renderAllFromData() {
  if (!root || !state || !state.data || !state.viewBuilt) return;
  renderAlert();
  renderRunning();
  renderRunError();
  renderStats();
  renderRunCard();
  renderStorage();
  renderBackups();
  renderHistory();
  updateFormChrome();
}

/* --------------------------------------------------------------------------
 * Overview loading
 * ------------------------------------------------------------------------ */

function applyOverview(data, { resetForm = false } = {}) {
  const dirty = isDirty();
  state.data = data;
  const nextSettings = normalizeSettings(data.settings);
  state.savedSettings = nextSettings;
  if (resetForm || !state.form || !dirty) state.form = { ...nextSettings };
  state.running = !!data.running;
  if (state.running) {
    state.phase = data.phase || 'waiting_idle';
    state.progress = clampPct(data.progress);
    state.started_at = num(data.started_at);
    state.trigger = data.trigger || state.trigger || 'manual';
    state.relay_paused = !!data.relay_paused;
    state.sawRunning = true;
  } else {
    state.phase = '';
    state.progress = 0;
    state.relay_paused = false;
    state.sawRunning = false;
  }
  state.loaded = true;
  state.loading = false;
}

async function loadData({ mode = 'initial', resetForm = false } = {}) {
  if (!alive || !state) return;
  const seq = ++loadSeq;
  if (mode === 'initial') {
    stopPolling();
    state.loading = true;
    state.fatal = '';
    state.alert = '';
    state.formError = '';
    state.sawRunning = false;
    renderSkeleton();
    updateChrome();
  } else if (mode === 'manual') {
    stopPolling();
    state.loading = true;
    state.alert = '';
    updateChrome();
  }
  try {
    const raw = await api('/api/admin/maintenance');
    if (!alive || !state || seq !== loadSeq) return;
    if (!raw || typeof raw !== 'object' || raw.ok === false) {
      throw new Error((raw && raw.detail) || '维护数据格式异常，请稍后重试');
    }
    const data = normalizeOverview(raw);
    applyOverview(data, { resetForm: resetForm || mode === 'initial' || mode === 'manual' });
    state.fatal = '';
    state.alert = '';
    state.loading = false;
    if (!state.viewBuilt) {
      buildContentView();
      syncFormControls();
    } else if (!isDirty()) {
      syncFormControls();
    }
    renderAllFromData();
    if (state.running) startPolling();
    else stopPolling();
  } catch (error) {
    if (!alive || !state || seq !== loadSeq) return;
    state.loading = false;
    const message = error && error.message ? error.message : '加载维护数据失败，请稍后重试';
    if (!state.loaded || !state.viewBuilt || mode === 'initial') {
      state.loaded = false;
      state.fatal = message;
      state.savedSettings = { ...DEFAULT_SETTINGS };
      state.form = { ...DEFAULT_SETTINGS };
      renderFatal();
      updateChrome();
      return;
    }
    state.alert = `刷新维护数据失败：${message}`;
    renderAlert();
    updateChrome();
    if (mode === 'manual') toast('刷新维护数据失败', 'error');
  }
}

/* --------------------------------------------------------------------------
 * Running job: polling + completion
 * ------------------------------------------------------------------------ */

function applyStatus(status) {
  const running = !!status.running;
  state.running = running;
  if (running) {
    state.phase = str(status.phase) || state.phase || 'waiting_idle';
    state.progress = clampPct(status.progress);
    state.started_at = num(status.started_at, state.started_at);
    state.trigger = str(status.trigger) || state.trigger || 'manual';
    state.relay_paused = !!status.relay_paused;
    state.sawRunning = true;
  } else {
    state.phase = '';
    state.progress = 0;
    state.relay_paused = false;
  }
  state.pollFailures = 0;
  if (state.data) {
    state.data.running = running;
    if (running) {
      state.data.phase = state.phase;
      state.data.progress = state.progress;
      state.data.started_at = state.started_at;
      state.data.trigger = state.trigger;
      state.data.relay_paused = state.relay_paused;
    }
    if ('auto_task_running' in status) state.data.auto_task_running = !!status.auto_task_running;
    if ('next_auto_at' in status) state.data.next_auto_at = num(status.next_auto_at);
    if ('last_run' in status) state.data.last_run = status.last_run && typeof status.last_run === 'object' ? status.last_run : null;
    if (Array.isArray(status.history)) state.data.history = status.history.filter((run) => run && typeof run === 'object');
  }
}

function startPolling() {
  if (!alive || !state || state.pollTimer) return;
  state.pollFailures = 0;
  state.pollTimer = setInterval(() => { pollOnce(); }, POLL_INTERVAL_MS);
}

function stopPolling() {
  if (state && state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  if (state) state.pollBusy = false;
}

function announceRunResult(run) {
  if (run && run.status === 'error') toast('维护执行失败，请查看最近维护记录', 'error');
  else toast('维护完成', 'success');
}

async function finishRun() {
  if (!alive || !state) return;
  stopPolling();
  state.running = false;
  state.sawRunning = false;
  state.alert = '';
  const seq = ++loadSeq;
  try {
    const raw = await api('/api/admin/maintenance');
    if (!alive || !state || seq !== loadSeq) return;
    if (!raw || typeof raw !== 'object' || raw.ok === false) throw new Error((raw && raw.detail) || '维护数据格式异常');
    const data = normalizeOverview(raw);
    applyOverview(data, { resetForm: false });
    state.loading = false;
    state.alert = '';
    if (!state.viewBuilt) {
      buildContentView();
      syncFormControls();
    } else if (!isDirty()) {
      syncFormControls();
    }
    renderAllFromData();
    if (state.running) {
      startPolling();
      return;
    }
    announceRunResult(state.data.last_run);
  } catch (error) {
    if (!alive || !state || seq !== loadSeq) return;
    state.loading = false;
    state.running = false;
    state.alert = '维护已完成，但刷新统计数据失败，请点击重试';
    if (!state.viewBuilt) {
      buildContentView();
      syncFormControls();
    }
    renderAllFromData();
    renderAlert();
    announceRunResult(state.data && state.data.last_run);
  }
}

async function pollOnce() {
  if (!alive || !state || state.pollBusy) return;
  state.pollBusy = true;
  try {
    const status = await api('/api/admin/maintenance/status');
    if (!alive || !state || !status || typeof status !== 'object') return;
    const wasRunning = !!state.running;
    applyStatus(status);
    if (state.running) {
      renderRunning();
      return;
    }
    stopPolling();
    renderRunning();
    renderRunButtons();
    renderRunError();
    updateChrome();
    updateFormChrome();
    if (wasRunning || state.sawRunning) await finishRun();
  } catch (error) {
    if (!alive || !state) return;
    state.pollFailures = num(state.pollFailures) + 1;
    if (state.pollFailures === 3) {
      const meta = $('.mnt-running-meta');
      if (meta && !meta.querySelector('.mnt-running-warn')) {
        const warn = document.createElement('span');
        warn.className = 'mnt-running-warn';
        warn.innerHTML = `${icon('alert', 13)}<span>状态查询暂时失败，正在重试</span>`;
        meta.appendChild(warn);
      }
    }
  } finally {
    if (state) state.pollBusy = false;
  }
}

/* --------------------------------------------------------------------------
 * User actions
 * ------------------------------------------------------------------------ */

async function handleRefresh(forceInitial = false) {
  if (!alive || !state || state.loading || state.running || state.saving || state.starting !== null) return;
  if (isDirty()) {
    const ok = await confirmDialog({
      title: '刷新维护数据',
      message: '刷新会丢弃尚未保存的修改\n是否继续',
      confirmText: '继续刷新',
      cancelText: '取消',
      icon: 'refresh',
    });
    if (!ok || !alive || !state) return;
  }
  const initial = forceInitial || !state.loaded || !state.viewBuilt;
  await loadData({ mode: initial ? 'initial' : 'manual', resetForm: true });
}

function resetDefaults() {
  if (!alive || !state || state.saving || !state.data) return;
  const defaults = normalizeSettings((state.data.limits && state.data.limits.defaults) || DEFAULT_SETTINGS);
  state.form = { ...defaults };
  state.formError = '';
  syncFormControls();
  updateFormChrome();
  toast('已填入默认值，保存后生效', 'info');
}

async function recoverRunState() {
  if (!alive || !state) return;
  try {
    const status = await api('/api/admin/maintenance/status');
    if (!alive || !state || !status || typeof status !== 'object') return;
    if (status.running) {
      applyStatus(status);
      renderRunning();
      renderRunButtons();
      updateChrome();
      updateFormChrome();
      startPolling();
    } else {
      await loadData({ mode: 'silent' });
    }
  } catch {
    // Status probe failed too: keep the current view, the admin can refresh manually.
  }
}

async function handleRun(vacuum) {
  if (!alive || !state || state.running || state.starting !== null || state.loading || state.saving) return;
  const data = state.data;
  if (!data) return;
  const logs = data.logs || {};
  const db = data.database || {};
  const lines = ['将按当前策略永久删除过期数据，删除后不可恢复'];
  lines.push(`当前候选：日志 ${formatNumber(logs.expired_rows)} 条、压缩 ${formatNumber(logs.trim_candidate_rows)} 条、规则记录 ${formatNumber((data.mod_runs || {}).expired_rows)} 条、审计 ${formatNumber((data.audit_logs || {}).expired_rows)} 条、过期预占 ${formatNumber((data.quota_reservations || {}).expired_rows)} 条`);
  if (vacuum) {
    lines.push(Number(db.auto_vacuum) !== 2
      ? '首次整理空间会将数据库转为增量回收并 VACUUM 一次'
      : '本次会整理数据库空间并回收空闲页');
  } else {
    lines.push('本次仅清理数据，不整理数据库空间，数据库文件不会变小');
  }
  lines.push('维护期间新的转发请求会短暂等待，通常数秒至数十秒');
  lines.push('建议在访问低谷时执行');
  if (isDirty()) lines.push('表单修改尚未保存，本次仍按已保存策略执行');
  const ok = await confirmDialog({
    title: vacuum ? '确认立即清理并优化' : '确认仅清理不整理空间',
    message: lines.join('\n'),
    confirmText: '开始维护',
    cancelText: '取消',
    danger: true,
  });
  if (!ok || !alive || !state) return;

  state.starting = vacuum;
  renderRunButtons();
  updateChrome();
  try {
    const res = await api('/api/admin/maintenance/run', { method: 'POST', body: { vacuum } });
    if (!alive || !state) return;
    state.starting = null;
    const run = (res && res.run) || {};
    state.running = true;
    state.phase = 'waiting_idle';
    state.progress = 1;
    state.started_at = num(run.started_at, Math.floor(Date.now() / 1000));
    state.trigger = str(run.trigger) || 'manual';
    state.relay_paused = true;
    state.sawRunning = true;
    state.pollFailures = 0;
    if (state.data) {
      state.data.running = true;
      state.data.phase = state.phase;
      state.data.progress = state.progress;
      state.data.started_at = state.started_at;
      state.data.trigger = state.trigger;
      state.data.relay_paused = true;
    }
    renderRunning();
    renderRunButtons();
    updateChrome();
    startPolling();
    toast((res && res.message) || '维护已开始', 'info');
  } catch (error) {
    if (!alive || !state) return;
    state.starting = null;
    renderRunButtons();
    updateChrome();
    const message = error && error.message ? error.message : '启动维护失败，请稍后重试';
    toast(message, 'error');
    await recoverRunState();
  }
}

async function saveSettings() {
  if (!alive || !state || state.saving) return;
  const diff = settingDiff();
  if (!Object.keys(diff).length) {
    toast('没有需要保存的修改', 'info');
    return;
  }
  state.saving = true;
  state.formError = '';
  updateFormChrome();
  try {
    const res = await api('/api/admin/maintenance/settings', { method: 'PUT', body: diff });
    if (!alive || !state) return;
    const next = normalizeSettings(res && res.settings ? res.settings : { ...state.savedSettings, ...diff });
    state.savedSettings = next;
    state.form = { ...next };
    state.saving = false;
    state.formError = '';
    if (state.data) {
      state.data.settings = { ...next };
      if (res && res.next_auto_at !== undefined && res.next_auto_at !== null) state.data.next_auto_at = num(res.next_auto_at);
    }
    syncFormControls();
    updateFormChrome();
    toast((res && res.message) || '维护设置已保存', 'success');
    renderAllFromData();
    await loadData({ mode: 'silent' });
  } catch (error) {
    if (!alive || !state) return;
    state.saving = false;
    const message = error && error.message ? error.message : '保存维护设置失败，请稍后重试';
    state.formError = message;
    updateFormChrome();
    toast(message, 'error');
  }
}

/* --------------------------------------------------------------------------
 * Root event delegation & lifecycle
 * ------------------------------------------------------------------------ */

function onRootClick(event) {
  if (!alive || !root || !state) return;
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
  const actionEl = target.closest('[data-action]');
  if (!actionEl || !root.contains(actionEl)) return;
  const action = actionEl.getAttribute('data-action') || '';
  if (action === 'refresh' || action === 'retry') {
    event.preventDefault();
    handleRefresh(action === 'retry');
    return;
  }
  if (action === 'reset-defaults') {
    event.preventDefault();
    resetDefaults();
    return;
  }
  if (action === 'run') {
    event.preventDefault();
    handleRun(actionEl.getAttribute('data-vacuum') === 'true');
  }
}

function onRootChange(event) {
  if (!alive || !state || state.saving) return;
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
  const field = target.closest('[data-setting]');
  if (!field || !root || !root.contains(field)) return;
  const key = field.getAttribute('data-setting') || '';
  if (!(key in state.form)) return;
  if (field instanceof HTMLInputElement && field.type === 'checkbox') {
    state.form[key] = !!field.checked;
  } else if (field instanceof HTMLSelectElement) {
    const value = Number(field.value);
    if (Number.isFinite(value)) state.form[key] = Math.round(value);
  }
  state.formError = '';
  updateFormChrome();
}

function onRootSubmit(event) {
  if (!alive || !state) return;
  const form = event.target;
  if (!(form instanceof HTMLFormElement) || form.id !== 'mnt-form') return;
  event.preventDefault();
  saveSettings();
}

export async function render(container, ctx) {
  void ctx;
  destroy();
  alive = true;
  root = container;
  state = freshState();
  root.innerHTML = pageShellHtml();
  root.addEventListener('click', onRootClick);
  root.addEventListener('change', onRootChange);
  root.addEventListener('submit', onRootSubmit);
  await loadData({ mode: 'initial' });
}

export function destroy() {
  alive = false;
  loadSeq += 1;
  stopPolling();
  try { closeAllModals(); } catch { /* noop */ }
  if (root) {
    root.removeEventListener('click', onRootClick);
    root.removeEventListener('change', onRootChange);
    root.removeEventListener('submit', onRootSubmit);
  }
  root = null;
  state = null;
}
