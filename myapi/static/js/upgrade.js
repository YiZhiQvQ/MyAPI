/* ==========================================================================
 * MyAPI Admin · upgrade.js
 * 系统升级：当前版本 / 在线升级环境、上传官方 zip 发布包（raw fetch）、
 * 轮询升级进度与步骤、终态结果（success / failed / rolled_back）、
 * 可选手动回滚、升级历史。
 *
 * 后端契约（upgrade-dev）：
 *   GET  /api/admin/upgrade           → 当前版本、supported、worker、limits、
 *                                       pending、last（含 steps/backup/log_path）、history
 *   POST /api/admin/upgrade/upload    → raw zip，202 {ok, request}
 *   POST /api/admin/upgrade/rollback  → 202 {ok, rollback}
 *   last.state ∈ validating | backing_up | extracting | building |
 *                smoke_testing | switching | verifying | rolling_back |
 *                success | failed | rolled_back
 *   steps[].status ∈ running | ok | failed | warning | skipped
 * 所有时间戳为 epoch 秒整数；这里仍兼容 ISO 字符串与毫秒。
 *
 * Pure ES module — imports shared runtime helpers from ./core.js.
 * ========================================================================== */

import {
  api,
  ApiError,
  toast,
  confirmDialog,
  closeAllModals,
  icon,
  escapeHtml,
  formatDateTime,
  formatClock,
  relativeTime,
} from './core.js';
import { BRAND } from './brand.js';

/* --------------------------------------------------------------------------
 * Module state & constants
 * ------------------------------------------------------------------------ */
let root = null;
let ctxRef = null;
let alive = false;
let state = null;

const UPGRADE_API = '/api/admin/upgrade';
const UPLOAD_API = '/api/admin/upgrade/upload';
const ROLLBACK_API = '/api/admin/upgrade/rollback';
const POLL_MS = 2000;
const MAX_POLLS = 900; // ~30 分钟；构建超时 600s，留足回滚与健康检查余量
const RELOAD_DELAY_MS = 2000;

const $ = (sel, el = root) => (el ? el.querySelector(sel) : null);
const esc = (value) => escapeHtml(value === null || value === undefined ? '' : value);

const TERMINAL_STATES = new Set(['success', 'failed', 'rolled_back', 'cancelled', 'canceled', 'error']);

function freshState() {
  return {
    loaded: false,
    loading: false,         // loadInitial() flips this to true; the shell already starts with a skeleton
    error: null,            // { status, message, is404 }
    data: null,
    supported: false,
    maxUploadMb: 0,
    maxUploadBytes: 0,
    lastUpdatedAt: 0,
    built: false,

    // 已选发布包
    file: null,
    fileIssue: '',
    sha: '',
    shaState: 'idle',       // idle | computing | ready | unsupported
    shaSeq: 0,

    // 上传
    uploading: false,
    uploadError: '',
    uploadErrorStatus: 0,
    uploadAbort: null,

    // 刷新 / 轮询
    refreshing: false,
    fetchAbort: null,
    polling: false,
    pollTimer: null,
    pollAbort: null,
    pollCount: 0,
    pollFailures: 0,
    idlePolls: 0,
    pollError: '',
    pollStoppedReason: '',  // '' | 'idle' | 'timeout' | 'http'
    watching: false,
    terminalKey: '',
    announcedKey: '',

    // 终态 → 自动刷新
    reloadPending: false,
    reloadAt: 0,
    reloadTimer: null,

    // 回滚
    rollbackRequested: false,
    rollbackBusy: false,
    rollbackInfo: null,
  };
}

/* --------------------------------------------------------------------------
 * Small formatters / state vocabulary
 * ------------------------------------------------------------------------ */
function normState(raw) {
  return String(raw === null || raw === undefined ? '' : raw).trim().toLowerCase().replace(/[\s-]+/g, '_');
}

function isTerminalState(raw) {
  return TERMINAL_STATES.has(normState(raw));
}

/** Accept epoch seconds, epoch milliseconds, numeric strings and ISO strings. */
function tsMs(value) {
  if (value === null || value === undefined || value === '') return 0;
  if (typeof value === 'number') {
    if (!Number.isFinite(value) || value <= 0) return 0;
    return value > 1e12 ? value : value * 1000;
  }
  if (typeof value === 'string') {
    const s = value.trim();
    if (!s) return 0;
    if (/^\d+(\.\d+)?$/.test(s)) {
      const n = Number(s);
      if (!Number.isFinite(n) || n <= 0) return 0;
      return n > 1e12 ? n : n * 1000;
    }
    const parsed = Date.parse(s);
    return Number.isNaN(parsed) ? 0 : parsed;
  }
  return 0;
}

function fmtDateTime(value) {
  const ms = tsMs(value);
  return ms ? formatDateTime(ms, { seconds: true }) : '—';
}
function fmtShortDate(value) {
  const ms = tsMs(value);
  return ms ? formatDateTime(ms) : '—';
}
function fmtClock(value) {
  const ms = tsMs(value);
  return ms ? formatClock(ms) : '—';
}

function formatBytes(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return '—';
  if (n < 1024) return `${Math.round(n)} B`;
  const kb = n / 1024;
  if (kb < 1024) return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`;
  const mb = kb / 1024;
  return `${mb < 10 ? mb.toFixed(2) : mb.toFixed(1)} MB`;
}

function formatAge(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s < 60) return `${s} 秒前`;
  if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
  return `${Math.floor(s / 3600)} 小时前`;
}

function durationText(ms) {
  if (!Number.isFinite(ms) || ms < 0) return '';
  const seconds = Math.round(ms / 1000);
  if (seconds < 60) return `${seconds} 秒`;
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  if (minutes < 60) return rest ? `${minutes} 分 ${rest} 秒` : `${minutes} 分`;
  const hours = Math.floor(minutes / 60);
  const restMin = minutes % 60;
  return restMin ? `${hours} 小时 ${restMin} 分` : `${hours} 小时`;
}

function recordDuration(rec, { live = false } = {}) {
  if (!rec || typeof rec !== 'object') return '';
  const rawMs = rec.duration_ms === null || rec.duration_ms === undefined || rec.duration_ms === '' ? NaN : Number(rec.duration_ms);
  if (Number.isFinite(rawMs) && rawMs >= 0) return durationText(rawMs);
  const rawSec = rec.duration_seconds === null || rec.duration_seconds === undefined || rec.duration_seconds === '' ? NaN : Number(rec.duration_seconds);
  if (Number.isFinite(rawSec) && rawSec >= 0) return durationText(rawSec * 1000);
  const start = tsMs(rec.started_at) || tsMs(rec.uploaded_at);
  if (!start) return '';
  let end = tsMs(rec.finished_at);
  if (!end) {
    if (!live) return '';
    end = Date.now();
  }
  if (end < start) return '';
  return durationText(end - start);
}

function versionLabel(value) {
  const s = String(value === null || value === undefined ? '' : value).trim();
  if (!s) return '—';
  return /^v/i.test(s) ? s : `v${s}`;
}

function versionChangeHtml(from, to) {
  if (from && to) return `${esc(versionLabel(from))} <span class="upg-arrow" aria-hidden="true">→</span> ${esc(versionLabel(to))}`;
  if (to) return esc(versionLabel(to));
  if (from) return esc(versionLabel(from));
  return '—';
}

function codeHtml(text) {
  return `<code class="upg-code">${esc(text)}</code>`;
}

const STEP_NAMES = {
  preflight: '升级前检查',
  recover: '恢复上次中断的任务',
  validate: '校验升级包',
  validating: '校验升级包',
  validation: '校验升级包',
  verify_package: '校验升级包',
  ensure_lock: '获取部署锁',
  backup: '备份数据与旧版本',
  backing_up: '备份数据与旧版本',
  extract: '解压新版本',
  extracting: '解压新版本',
  build: '构建新镜像',
  building: '构建新镜像',
  smoke: '冒烟测试',
  smoke_test: '冒烟测试',
  smoke_testing: '冒烟测试',
  switch: '切换服务',
  switching: '切换服务',
  verify: '验证新版本服务',
  verifying: '验证新版本服务',
  health: '健康检查',
  health_check: '健康检查',
  public_health: '公网健康检查',
  release_record: '写入发布记录',
  force_fail: '强制失败（隐藏测试开关）',
  rollback: '回滚',
  rolling_back: '回滚',
  cleanup: '清理临时文件',
  done: '完成',
  finish: '收尾',
};

function stepName(raw) {
  const s = String(raw === null || raw === undefined ? '' : raw).trim();
  if (!s) return '步骤';
  if (/[\u3400-\u9fff]/.test(s)) return s;
  const key = s.toLowerCase().replace(/[\s-]+/g, '_');
  return STEP_NAMES[key] || s;
}

function stepStatusMeta(raw) {
  const key = normState(raw);
  if (['ok', 'success', 'succeeded', 'done', 'completed', 'passed', 'pass'].includes(key)) {
    return { tone: 'success', icon: 'check-circle', label: '完成' };
  }
  if (['running', 'active', 'in_progress', 'started', 'current'].includes(key)) {
    return { tone: 'running', icon: 'refresh', label: '进行中' };
  }
  if (['failed', 'fail', 'error', 'errored'].includes(key)) {
    return { tone: 'danger', icon: 'alert-circle', label: '失败' };
  }
  if (['warning', 'warn', 'warned'].includes(key)) {
    return { tone: 'warning', icon: 'alert', label: '警告' };
  }
  if (['skipped', 'skip', 'ignored'].includes(key)) {
    return { tone: 'skipped', icon: 'check', label: '已跳过' };
  }
  if (['pending', 'queued', 'waiting', 'todo', 'not_started'].includes(key)) {
    return { tone: 'pending', icon: 'clock', label: '等待中' };
  }
  return { tone: 'pending', icon: 'clock', label: key ? String(raw).trim() : '未开始' };
}

function stateMeta(raw) {
  const key = normState(raw);
  let label = key ? String(raw).trim() : '未知状态';
  let tone = 'muted';
  let badgeClass = 'badge-neutral';
  let iconName = 'info';
  switch (key) {
    case 'success':
      label = '升级成功'; tone = 'success'; badgeClass = 'badge-success'; iconName = 'check-circle'; break;
    case 'failed':
    case 'error':
      label = '升级失败'; tone = 'danger'; badgeClass = 'badge-danger'; iconName = 'alert-circle'; break;
    case 'rolled_back':
      label = '已回滚'; tone = 'warning'; badgeClass = 'badge-warning'; iconName = 'rotate'; break;
    case 'validating':
      label = '校验升级包'; tone = 'running'; badgeClass = 'badge-info'; iconName = 'refresh'; break;
    case 'backing_up':
      label = '备份中'; tone = 'running'; badgeClass = 'badge-info'; iconName = 'refresh'; break;
    case 'extracting':
      label = '解压新版本'; tone = 'running'; badgeClass = 'badge-info'; iconName = 'refresh'; break;
    case 'building':
      label = '构建新镜像'; tone = 'running'; badgeClass = 'badge-info'; iconName = 'refresh'; break;
    case 'smoke_testing':
      label = '冒烟测试'; tone = 'running'; badgeClass = 'badge-info'; iconName = 'refresh'; break;
    case 'switching':
      label = '切换服务'; tone = 'running'; badgeClass = 'badge-info'; iconName = 'refresh'; break;
    case 'verifying':
      label = '健康检查'; tone = 'running'; badgeClass = 'badge-info'; iconName = 'refresh'; break;
    case 'rolling_back':
      label = '回滚中'; tone = 'rolling'; badgeClass = 'badge-warning'; iconName = 'rotate'; break;
    case 'pending':
      label = '已上传 · 等待 worker'; tone = 'queued'; badgeClass = 'badge-info'; iconName = 'clock'; break;
    case 'cancelled':
    case 'canceled':
      label = '已取消'; tone = 'muted'; badgeClass = 'badge-neutral'; iconName = 'info'; break;
    default:
      if (key) {
        const terminal = isTerminalState(key);
        tone = terminal ? 'muted' : 'running';
        badgeClass = terminal ? 'badge-neutral' : 'badge-info';
        iconName = terminal ? 'info' : 'refresh';
      }
      break;
  }
  return { key, label, tone, badgeClass, iconName };
}

function stateBadge(raw) {
  const meta = stateMeta(raw);
  const live = meta.tone === 'running' || meta.tone === 'queued' || meta.tone === 'rolling';
  const ico = live
    ? `<span class="upg-spin upg-badge-spin${meta.tone === 'rolling' ? ' upg-spin-warn' : ''}" aria-hidden="true"></span>`
    : icon(meta.iconName, 13);
  return `<span class="badge ${meta.badgeClass} upg-badge">${ico}<span>${esc(meta.label)}</span></span>`;
}

/* --------------------------------------------------------------------------
 * Backend payload helpers
 * ------------------------------------------------------------------------ */
function pendingRecord(pending, data) {
  const p = pending && typeof pending === 'object' ? pending : {};
  const current = data && data.current_version ? data.current_version : '';
  return {
    request_id: p.request_id || p.id || '',
    state: 'pending',
    from_version: current,
    to_version: p.version || '',
    message: '',
    filename: p.filename || '',
    size: p.size,
    sha256: p.sha256 || '',
    uploaded_at: p.uploaded_at || '',
    requested_by: p.requested_by || '',
    steps: [],
  };
}

/**
 * Decide what the status card should show:
 *   active  → last is running (worker has claimed the task; pending may linger briefly)
 *   pending → request.json exists and worker has not written a running status yet
 *   terminal→ last is a finished record and no newer pending upload exists
 *   none    → no pending and no last
 */
function taskInfo(data) {
  const pending = data && data.pending && typeof data.pending === 'object' && !Array.isArray(data.pending) ? data.pending : null;
  const last = data && data.last && typeof data.last === 'object' && !Array.isArray(data.last) ? data.last : null;
  const lastState = last ? normState(last.state) : '';
  const lastTerminal = !!last && isTerminalState(lastState);
  const sameReq = !!(pending && last && pending.request_id && last.request_id && String(pending.request_id) === String(last.request_id));
  if (last && !lastTerminal && (lastState || !pending)) {
    return { mode: 'active', rec: last, pending, last };
  }
  if (pending && !(lastTerminal && sameReq)) {
    return { mode: 'pending', rec: pendingRecord(pending, data), pending, last };
  }
  if (last) {
    return { mode: lastTerminal ? 'terminal' : 'active', rec: last, pending, last };
  }
  return { mode: 'none', rec: null, pending: null, last: null };
}

function isTaskActive(data) {
  if (!data || typeof data !== 'object') return false;
  if (data.rollback_pending === true) return true;
  const info = taskInfo(data);
  return info.mode === 'pending' || info.mode === 'active';
}

function isTaskTerminal(data) {
  if (!data || typeof data !== 'object') return false;
  if (data.rollback_pending === true) return false;
  return taskInfo(data).mode === 'terminal';
}

function terminalKey(rec) {
  if (!rec || typeof rec !== 'object') return '';
  return `${rec.request_id || ''}|${normState(rec.state)}|${rec.finished_at || rec.updated_at || ''}`;
}

/** 手动回滚的展示条件（与后端约定一致）。 */
function rollbackAllowed(data) {
  if (!alive || !state || !data || typeof data !== 'object' || !state.supported) return false;
  if (state.reloadPending) return false;
  const last = data.last;
  if (!last || typeof last !== 'object') return false;
  if (normState(last.state) !== 'success') return false;
  if (data.pending || data.rollback_pending) return false;
  if (data.rollback_available === false) return false;
  if (!(data.rollback_available === true || last.rollback_available === true)) return false;
  return !isTaskActive(data);
}

function extractDetail(payload) {
  let detail = payload;
  if (payload && typeof payload === 'object' && !Array.isArray(payload)) {
    if (payload.detail !== undefined) detail = payload.detail;
    else if (payload.message !== undefined) detail = payload.message;
    else if (payload.error !== undefined) detail = payload.error;
  }
  if (typeof detail === 'string') return detail.trim();
  if (Array.isArray(detail)) {
    return detail.map((item) => {
      if (typeof item === 'string') return item;
      if (item && typeof item === 'object') return item.msg || item.message || '';
      return '';
    }).filter(Boolean).join('；');
  }
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message.trim();
  return '';
}

function uploadFallback(status) {
  if (status === 400) return '发布包校验未通过，请确认上传的是官方 myapi-vX.Y.Z zip 发布包。';
  if (status === 401) return '登录已过期，请重新登录后再上传。';
  if (status === 403) return '当前账号没有执行升级的权限（需要管理员）。';
  if (status === 404) return '后端尚未提供升级接口（HTTP 404），请确认后端版本。';
  if (status === 409) return '当前已有升级任务排队或进行中，请等待完成后再上传。';
  if (status === 413) return state && state.maxUploadMb
    ? `发布包超过大小上限（最大 ${state.maxUploadMb} MB），请选择更小的发布包。`
    : '发布包超过大小上限，请选择更小的发布包。';
  if (status === 503) return '升级 worker 暂不可用，无法接受升级任务；请稍后重试或检查部署主机上的升级 worker。';
  if (status === 429) return '操作过于频繁，请稍后再试。';
  return '上传失败，请稍后重试。';
}

function validateFile(file) {
  const name = String(file && file.name ? file.name : '');
  if (!file) return '请选择 .zip 发布包。';
  if (!/\.zip$/i.test(name)) return '仅支持 .zip 格式的官方发布包，请重新选择。';
  if (!(Number(file.size) > 0)) return '文件为空，请选择有效的发布包。';
  if (state && state.maxUploadBytes && Number(file.size) > state.maxUploadBytes) {
    return `发布包大小 ${formatBytes(file.size)} 超过上限 ${formatBytes(state.maxUploadBytes)}，请选择更小的发布包。`;
  }
  return '';
}

function canPickFile() {
  return !!(alive && state && state.loaded && state.supported && !state.uploading && !state.rollbackBusy && !isTaskActive(state.data));
}

function normalizePending(req, file, localSha) {
  const src = req && typeof req === 'object' && !Array.isArray(req) ? req : {};
  const sizeNum = Number(src.size);
  return {
    request_id: src.request_id || src.id || '',
    filename: src.filename || (file && file.name) || '',
    size: Number.isFinite(sizeNum) && sizeNum >= 0 ? sizeNum : (file ? file.size : 0),
    sha256: src.sha256 || localSha || '',
    version: src.version || '',
    uploaded_at: src.uploaded_at || Math.floor(Date.now() / 1000),
    requested_by: src.requested_by || '',
  };
}

/* --------------------------------------------------------------------------
 * HTML fragments: banners, meta, steps, recovery
 * ------------------------------------------------------------------------ */
function spinnerHtml() {
  return '<span class="upg-spin" aria-hidden="true"></span>';
}

function bannerHtml(tone, iconHtml, title, desc, actionsHtml = '') {
  return `<div class="upg-banner is-${tone}" role="status">
    <span class="upg-banner-ico" aria-hidden="true">${iconHtml}</span>
    <div class="upg-banner-main">
      <div class="upg-banner-title">${esc(title)}</div>
      ${desc ? `<p class="upg-banner-desc">${esc(desc)}</p>` : ''}
      ${actionsHtml ? `<div class="upg-banner-actions">${actionsHtml}</div>` : ''}
    </div>
  </div>`;
}

function metaHtml(items) {
  const list = (Array.isArray(items) ? items : []).filter((it) => {
    if (!it) return false;
    if (it.html !== undefined) return String(it.html).trim() !== '';
    return it.value !== undefined && it.value !== null && String(it.value).trim() !== '';
  });
  if (!list.length) return '';
  return `<dl class="upg-meta">${list.map((it) => `<div class="upg-meta-item${it.wide ? ' is-wide' : ''}">
      <dt class="upg-meta-label">${esc(it.label)}</dt>
      <dd class="upg-meta-val">${it.html !== undefined ? it.html : esc(String(it.value))}</dd>
    </div>`).join('')}</dl>`;
}

function stepHtml(step) {
  const s = step && typeof step === 'object' ? step : { name: String(step === null || step === undefined ? '' : step) };
  const meta = stepStatusMeta(s.status);
  const ico = meta.tone === 'running'
    ? '<span class="upg-spin upg-spin-sm" aria-hidden="true"></span>'
    : icon(meta.icon, 14);
  const detail = s.detail !== undefined && s.detail !== null && String(s.detail).trim()
    ? `<p class="upg-step-detail">${esc(String(s.detail))}</p>`
    : '';
  const at = tsMs(s.at);
  return `<li class="upg-step is-${meta.tone}">
    <span class="upg-step-ico" aria-hidden="true">${ico}</span>
    <div class="upg-step-main">
      <div class="upg-step-top">
        <span class="upg-step-name">${esc(stepName(s.name))}</span>
        <span class="upg-step-state">${esc(meta.label)}</span>
        ${at ? `<span class="upg-step-at" title="步骤更新时间">${esc(formatClock(at))}</span>` : ''}
      </div>
      ${detail}
    </div>
  </li>`;
}

function stepsSectionHtml(rec, mode) {
  const steps = rec && Array.isArray(rec.steps) ? rec.steps : [];
  if (!steps.length) {
    let hint = '';
    if (mode === 'pending') hint = '发布包已排队，worker 接单后会在此显示每一步的执行情况。';
    else if (mode === 'active') hint = 'worker 尚未上报步骤详情，页面会自动刷新。';
    else if (mode === 'terminal') hint = '本次升级未记录步骤详情。';
    if (!hint) return '';
    return `<div class="upg-steps">
      <div class="upg-steps-head"><span class="upg-steps-title">执行步骤</span></div>
      <p class="upg-steps-empty">${icon('info', 14)}<span>${esc(hint)}</span></p>
    </div>`;
  }
  return `<div class="upg-steps">
    <div class="upg-steps-head">
      <span class="upg-steps-title">执行步骤</span>
      <span class="upg-steps-count">共 ${steps.length} 步</span>
    </div>
    <ol class="upg-steps-list">${steps.map((step) => stepHtml(step)).join('')}</ol>
  </div>`;
}

function progressHtml(rec, mode) {
  if (mode === 'pending') {
    return `<div class="upg-progress-row">
      <span class="upg-progress-label">升级进度</span>
      <div class="adm-progress lg upg-progress is-indeterminate" role="progressbar" aria-label="升级进度" aria-valuetext="等待 worker 接单"><i></i></div>
      <span class="upg-progress-text">等待接单</span>
    </div>`;
  }
  const steps = rec && Array.isArray(rec.steps) ? rec.steps : [];
  if (!steps.length) return '';
  const total = steps.length;
  let done = 0;
  steps.forEach((s) => {
    const tone = stepStatusMeta(s && s.status).tone;
    // 已跳过的步骤不算完成，避免失败/回滚时进度条错误地显示 100%
    if (tone === 'success' || tone === 'danger' || tone === 'warning') done += 1;
  });
  const st = normState(rec && rec.state);
  let pct = Math.round((done / total) * 100);
  let tone = '';
  if (st === 'success') { pct = 100; done = total; tone = 'tone-success'; }
  else if (st === 'failed') { tone = 'tone-danger'; }
  else if (st === 'rolled_back' || st === 'rolling_back') { tone = 'tone-warning'; }
  pct = Math.max(0, Math.min(100, pct));
  return `<div class="upg-progress-row">
    <span class="upg-progress-label">升级进度</span>
    <div class="adm-progress lg upg-progress ${tone}" role="progressbar" aria-label="升级进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}" aria-valuetext="已完成 ${done} / ${total} 步"><i style="width:${pct}%"></i></div>
    <span class="upg-progress-text">已完成 ${done} / ${total} 步</span>
  </div>`;
}

function recoveryHtml(rec) {
  const source = rec && typeof rec === 'object' ? rec : {};
  const backup = source.backup && typeof source.backup === 'object' && !Array.isArray(source.backup) ? source.backup : null;
  const labels = { db: '数据库备份', app: '应用备份', dir: '备份目录', log: '升级日志' };
  const entries = [];
  const push = (label, value) => {
    const text = value === null || value === undefined ? '' : String(value).trim();
    if (!text) return;
    if (entries.some((e) => e.value === text)) return;
    entries.push({ label, value: text });
  };
  if (backup) {
    ['db', 'app', 'dir', 'log'].forEach((key) => push(labels[key], backup[key]));
  } else if (typeof source.backup === 'string') {
    push('备份位置', source.backup);
  }
  push('升级日志', source.log_path);
  push('备份目录', source.backup_dir);
  if (!entries.length) {
    const rid = source.request_id ? String(source.request_id) : '<request_id>';
    push('数据库备份', `data/backups/pre-upgrade-${rid}.db`);
    push('应用备份', `deploy-backups/pre-upgrade-${rid}-app.tar.gz`);
    push('升级日志', 'data/upgrades/worker.log');
  } else if (!entries.some((e) => e.label === '升级日志')) {
    push('升级日志', 'data/upgrades/worker.log');
  }
  return `<div class="upg-recovery">
    <div class="upg-recovery-title">${icon('database', 15)}<span>备份与日志位置</span></div>
    <ul class="upg-recovery-list">${entries.map((e) => `<li><span class="upg-recovery-label">${esc(e.label)}</span><code class="upg-code upg-recovery-path">${esc(e.value)}</code></li>`).join('')}</ul>
    <p class="upg-recovery-hint">以上路径位于部署主机上的 ${esc(BRAND.name)} 安装目录；如需人工恢复，请先查看日志并保留现场，再按项目部署文档处理，切勿直接覆盖数据库。</p>
  </div>`;
}

function rollbackRowHtml(data) {
  if (!rollbackAllowed(data)) return '';
  const last = data.last || {};
  const target = last.from_version || (data.release && data.release.previous_version) || '';
  const targetText = target ? versionLabel(target) : '升级前的版本';
  const busy = !!state.rollbackBusy;
  return `<div class="upg-rollback">
    <div class="upg-rollback-info">${icon('info', 15)}<span>如需撤销本次升级，可将 ${esc(BRAND.name)} 回滚到 ${esc(targetText)}；仅回滚 ${esc(BRAND.name)} 应用与对应数据库备份，现有服务、数据与 <code class="upg-code">.env</code> 配置保留，回滚期间服务会短暂不可用。</span></div>
    <button type="button" class="btn btn-danger upg-rollback-btn" data-action="rollback" ${busy ? 'disabled' : ''}>${busy ? '<span class="spinner sm" aria-hidden="true"></span><span>正在提交回滚…</span>' : `${icon('rotate', 15)}<span>回滚到上一版本</span>`}</button>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Page fragments
 * ------------------------------------------------------------------------ */
function skeletonHtml() {
  const fact = `<div class="upg-fact">
      <span class="skeleton skeleton-text" style="width:38%"></span>
      <span class="skeleton" style="width:58%;height:26px;margin-top:5px;border-radius:8px"></span>
      <span class="skeleton skeleton-text" style="width:72%;margin-top:5px"></span>
    </div>`;
  const step = '<span class="skeleton upg-skel-step"></span>';
  return `<div class="upg-skeleton" role="status" aria-label="正在加载升级状态">
    <div class="upg-skel-overview adm-card" aria-hidden="true">${fact}${fact}${fact}</div>
    <div class="upg-grid" aria-hidden="true">
      <div class="upg-col-main">
        <div class="adm-card upg-card">
          <div class="upg-skel-head"><span class="skeleton skeleton-text" style="width:28%"></span><span class="skeleton skeleton-pill" style="width:92px;height:22px"></span></div>
          <span class="skeleton" style="height:58px;border-radius:10px;margin-top:14px"></span>
          <div class="upg-skel-steps">${step}${step}${step}</div>
        </div>
        <div class="adm-card upg-card">
          <span class="skeleton skeleton-text" style="width:26%"></span>
          <span class="skeleton" style="height:74px;border-radius:12px;margin-top:14px"></span>
          <span class="skeleton" style="width:156px;height:40px;border-radius:9px;margin-top:12px"></span>
        </div>
      </div>
      <aside class="upg-col-side" aria-hidden="true">
        <div class="adm-panel upg-guide">
          <span class="skeleton skeleton-text" style="width:36%"></span>
          <span class="skeleton" style="height:48px;border-radius:9px;margin-top:8px"></span>
          <span class="skeleton" style="height:48px;border-radius:9px;margin-top:4px"></span>
          <span class="skeleton" style="height:48px;border-radius:9px;margin-top:4px"></span>
          <span class="skeleton" style="height:48px;border-radius:9px;margin-top:4px"></span>
        </div>
      </aside>
    </div>
    <div class="adm-card upg-card" aria-hidden="true">
      <span class="skeleton skeleton-text" style="width:22%"></span>
      <span class="skeleton" style="height:34px;border-radius:8px;margin-top:12px"></span>
      <span class="skeleton" style="height:34px;border-radius:8px;margin-top:8px"></span>
      <span class="skeleton" style="height:34px;border-radius:8px;margin-top:8px"></span>
    </div>
  </div>`;
}

function errorHtml(error) {
  const err = error || {};
  const status = Number(err.status) || 0;
  const is404 = !!err.is404 || status === 404;
  let title = '升级状态加载失败';
  let desc = err.message || '加载升级状态时出现问题，请稍后重试。';
  if (is404) {
    title = '后端尚未提供升级接口';
    desc = `当前 ${BRAND.name} 后端尚未注册 /api/admin/upgrade 接口（HTTP 404），可能是后端版本较旧或升级模块未启用。请先更新后端部署，再点击“重新检测”。`;
  } else if (status === 403) {
    title = '无权访问升级接口';
    desc = err.message || '当前账号没有访问升级接口的权限，请使用管理员账号登录。';
  } else if (status === 0) {
    title = '无法连接升级服务';
    desc = err.message || '网络连接失败，请检查网络或服务状态后重试。';
  }
  return `<div class="adm-card upg-error-card">
    <div class="state is-error adm-empty upg-error" role="alert">
      <span class="state-icon">${icon(is404 ? 'server' : 'alert', 22)}</span>
      <div class="state-title">${esc(title)}</div>
      <p class="state-desc">${esc(desc)}</p>
      <details class="upg-error-detail">
        <summary>技术信息</summary>
        <code>HTTP ${esc(String(status || '—'))}${err.message ? ` · ${esc(String(err.message))}` : ''}</code>
      </details>
      <div class="state-actions">
        <button type="button" class="btn btn-primary upg-retry-btn" data-action="retry-load">${icon('refresh', 15)}<span>重新检测</span></button>
      </div>
    </div>
  </div>`;
}

function overviewHtml(data) {
  const cur = data.current_version || (typeof window !== 'undefined' && window.MyAPI && window.MyAPI.version) || '';
  const build = data.current_build ? String(data.current_build) : '';
  const release = data.release && typeof data.release === 'object' ? data.release : null;
  const installed = release && release.installed_at ? `安装于 ${fmtShortDate(release.installed_at)}` : '';
  const buildParts = [];
  if (build) buildParts.push(`当前构建 ${codeHtml(build)}`);
  if (installed) buildParts.push(esc(installed));
  const buildSub = buildParts.length ? buildParts.join(' · ') : '当前构建未提供';
  const worker = data.worker && typeof data.worker === 'object' ? data.worker : {};
  const supported = data.supported === true;
  const ageRaw = worker.heartbeat_age_seconds;
  const age = ageRaw === null || ageRaw === undefined || ageRaw === '' ? NaN : Number(ageRaw);
  let heartbeat = '';
  if (Number.isFinite(age) && age >= 0) heartbeat = `最近心跳 ${formatAge(age)}`;
  else if (tsMs(worker.last_seen_at)) heartbeat = `最近心跳 ${relativeTime(tsMs(worker.last_seen_at))}`;
  const workerSub = supported
    ? `升级 worker 在线${heartbeat ? ` · ${heartbeat}` : ''}`
    : `升级 worker 未运行或心跳超时${heartbeat ? ` · ${heartbeat}` : ''}`;
  const limit = state.maxUploadMb
    ? `${state.maxUploadMb} MB`
    : (state.maxUploadBytes ? formatBytes(state.maxUploadBytes) : '以服务端为准');
  return `<section class="upg-overview adm-card" aria-label="当前版本与升级环境">
    <div class="upg-fact">
      <span class="upg-fact-label">${icon('layers', 14)}<span>当前版本</span></span>
      <span class="upg-version">${esc(versionLabel(cur))}</span>
      <span class="upg-fact-sub">${buildSub}</span>
    </div>
    <div class="upg-fact">
      <span class="upg-fact-label">${icon('server', 14)}<span>在线升级</span></span>
      <span class="upg-fact-status ${supported ? 'is-ok' : 'is-off'}"><span class="upg-status-dot" aria-hidden="true"></span>${supported ? '可用' : '不可用'}</span>
      <span class="upg-fact-sub">${esc(workerSub)}</span>
    </div>
    <div class="upg-fact">
      <span class="upg-fact-label">${icon('upload', 14)}<span>发布包上限</span></span>
      <span class="upg-fact-val">${esc(limit)}</span>
      <span class="upg-fact-sub">仅接受官方 <code class="upg-code">.zip</code> 发布包</span>
    </div>
  </section>`;
}

function noticeHtml(data) {
  if (data && data.supported === true) return '';
  const worker = data && data.worker && typeof data.worker === 'object' ? data.worker : {};
  const lastSeen = tsMs(worker.last_seen_at);
  const seenText = lastSeen ? `最近一次心跳：${fmtDateTime(lastSeen)}` : '尚未检测到升级 worker 心跳';
  return `<div class="upg-alert is-warn" role="alert">
    <span class="upg-alert-ico" aria-hidden="true">${icon('alert', 20)}</span>
    <div class="upg-alert-main">
      <div class="upg-alert-title">当前部署不支持在线升级</div>
              <p class="upg-alert-desc">部署主机未安装或未运行升级 worker，本部署不支持在线升级；请按项目部署文档更新镜像或代码后重启服务。</p>
      <p class="upg-alert-hint">${esc(seenText)}。上传与回滚入口已禁用；待 worker 安装并启动后，点击右上角刷新按钮重新检测。</p>
    </div>
  </div>`;
}

function guideHtml() {
  return `<section class="upg-guide adm-panel" aria-labelledby="upg-guide-title">
    <div class="adm-panel-head">
      <span class="adm-panel-ico is-blue" aria-hidden="true">${icon('shield', 18)}</span>
      <div class="adm-panel-headmain">
        <h2 class="adm-panel-title" id="upg-guide-title">升级说明</h2>
                <p class="adm-panel-sub">只升级 ${esc(BRAND.name)} 应用；由部署主机上的升级 worker 在后台自动执行</p>
      </div>
    </div>
    <ol class="upg-guide-list">
      <li>
        <span class="upg-guide-ico" aria-hidden="true">${icon('upload', 15)}</span>
        <div><b>上传官方发布包</b><p>选择官方 <code class="upg-code">myapi-vX.Y.Z-zip</code> 发布包；仅接受 <code class="upg-code">.zip</code>，单包不超过 <span id="upg-guide-limit">服务端限制</span>。</p></div>
      </li>
      <li>
        <span class="upg-guide-ico" aria-hidden="true">${icon('layers', 15)}</span>
                <div><b>仅升级 ${esc(BRAND.name)}</b><p>现有服务、数据库与数据目录、<code class="upg-code">.env</code> 配置均保留，不会被本次升级覆盖。</p></div>
      </li>
      <li>
        <span class="upg-guide-ico" aria-hidden="true">${icon('rotate', 15)}</span>
        <div><b>自动校验与失败回滚</b><p>worker 依次校验发布包、备份、构建、冒烟测试并切换；任何一步失败会自动回滚到旧版本。</p></div>
      </li>
      <li>
        <span class="upg-guide-ico" aria-hidden="true">${icon('clock', 15)}</span>
        <div><b>升级期间服务短暂不可用</b><p>构建与切换阶段服务会短暂中断，请避开业务高峰，并保持本页面打开以查看进度。</p></div>
      </li>
    </ol>
    <div class="upg-keep" aria-label="升级影响范围">
      <span class="upg-keep-chip is-ok">${icon('check', 13)}<span>仅升级 ${esc(BRAND.name)}</span></span>
              <span class="upg-keep-chip is-ok">${icon('check', 13)}<span>保留现有服务</span></span>
      <span class="upg-keep-chip is-ok">${icon('check', 13)}<span>保留数据</span></span>
      <span class="upg-keep-chip is-ok">${icon('check', 13)}<span>保留 .env</span></span>
      <span class="upg-keep-chip is-warn">${icon('rotate', 13)}<span>失败自动回滚</span></span>
      <span class="upg-keep-chip is-warn">${icon('alert', 13)}<span>短暂不可用</span></span>
    </div>
  </section>`;
}

function uploadCardHtml() {
  return `<section class="upg-upload adm-card" aria-labelledby="upg-upload-title">
    <div class="upg-card-head">
      <div class="upg-card-headmain">
        <h2 class="adm-card-title" id="upg-upload-title">上传发布包</h2>
                <p class="adm-card-sub">选择官方 zip 发布包并上传；上传成功后会立即排队，由部署主机上的升级 worker 执行校验与升级</p>
      </div>
      <span class="badge badge-outline upg-limit-badge" id="upg-limit-badge">仅支持 .zip</span>
    </div>
    <div class="upg-dropzone" id="upg-dropzone">
      <button type="button" class="upg-pick-btn" id="upg-pick-btn" data-action="pick-file">
        ${icon('upload', 17)}<span id="upg-pick-label">选择发布包</span>
      </button>
      <div id="upg-file-info" class="upg-file-info"></div>
      <input type="file" id="upg-file-input" class="upg-file-input" accept=".zip,application/zip" tabindex="-1" aria-hidden="true">
    </div>
    <div class="upg-actions">
      <button type="button" class="btn btn-primary upg-submit" id="upg-upload-btn" data-action="upload" disabled>${icon('upload', 16)}<span>上传并升级</span></button>
      <span class="upg-upload-hint" id="upg-upload-hint" role="status">正在加载升级环境…</span>
    </div>
    <div class="upg-upload-progress" id="upg-upload-progress" hidden>
      <span class="upg-indeterminate" aria-hidden="true"></span>
      <span class="upg-upload-progress-text">正在上传发布包，请保持页面打开…</span>
    </div>
    <div class="upg-inline-msg" id="upg-upload-msg" role="alert" hidden></div>
  </section>`;
}

/* --------------------------------------------------------------------------
 * Status card
 * ------------------------------------------------------------------------ */
function statusHtml(data) {
  const info = taskInfo(data);
  const rbPending = !!(data && data.rollback_pending);
  const rbRequested = !!(state && state.rollbackRequested);
  const rec = info.rec || {};
  const rawState = info.mode === 'pending' ? 'pending' : normState(rec.state);
  const meta = stateMeta(rawState);
  const queuedRollback = rbPending && (info.mode === 'none' || (info.mode === 'terminal' && normState(rec.state) === 'success'));
  const isReloading = info.mode === 'terminal' && rawState === 'success' && !!state.reloadPending;
  const polling = !!(state && state.polling);

  let title = '升级状态';
  let sub = '当前没有正在进行的升级';
  let badge = stateBadge(rawState);
  let body = '';

  if (info.mode === 'none' && !queuedRollback) {
    title = '升级状态';
    sub = '当前没有正在进行的升级';
    badge = '';
    body = `<div class="upg-empty">
      <span class="upg-empty-ico" aria-hidden="true">${icon('refresh', 22)}</span>
      <div class="upg-empty-title">暂无升级记录</div>
      <p class="upg-empty-desc">${state.supported
        ? '当前没有排队或进行中的升级。上传官方发布包后，这里会显示每一步的实时进度与结果。'
        : '当前部署不支持在线升级。待升级 worker 就绪后，可在此查看升级进度与历史。'}</p>
    </div>`;
  } else if (queuedRollback) {
    title = '正在回滚';
    sub = '回滚请求已提交，等待 worker 处理';
    badge = `<span class="badge badge-warning upg-badge"><span class="upg-spin upg-badge-spin upg-spin-warn" aria-hidden="true"></span><span>回滚排队中</span></span>`;
    const rbInfo = state.rollbackInfo && typeof state.rollbackInfo === 'object' ? state.rollbackInfo : {};
    const cur = data.current_version || rec.to_version;
    const target = rbInfo.target_version || rec.from_version || (data.release && data.release.previous_version);
    body = bannerHtml(
      'warning',
      spinnerHtml(),
      '回滚请求已提交，等待 worker 处理…',
      'worker 接单后会恢复升级前的应用与数据；期间服务可能短暂不可用，请保持页面打开，状态会自动刷新。'
    ) + metaHtml([
      { label: '当前版本', value: versionLabel(cur) },
      { label: '回滚目标', value: versionLabel(target) },
      { label: '提交时间', value: rbInfo.requested_at ? fmtDateTime(rbInfo.requested_at) : '' },
      { label: '请求 ID', html: rbInfo.request_id ? codeHtml(rbInfo.request_id) : '', wide: true },
    ]);
  } else if (info.mode === 'pending') {
    title = '当前升级';
            sub = '发布包已上传，等待升级 worker 接单';
    const p = info.pending || {};
    body = bannerHtml(
      'info',
      spinnerHtml(),
              '已上传，等待升级 worker 接单…',
      'worker 会定期检查任务队列，接单后自动校验发布包并开始升级。请保持页面打开；升级期间服务可能短暂不可用。'
    ) + metaHtml([
      { label: '目标版本', value: versionLabel(p.version || rec.to_version) },
      { label: '发布包', value: p.filename || rec.filename || '', wide: true },
      { label: '大小', value: p.size ? formatBytes(p.size) : '' },
      { label: '上传时间', value: fmtDateTime(p.uploaded_at || rec.uploaded_at) },
      { label: '上传人', value: p.requested_by || rec.requested_by || '' },
      { label: '请求 ID', html: p.request_id ? codeHtml(p.request_id) : '', wide: true },
      { label: 'SHA-256', html: p.sha256 ? codeHtml(p.sha256) : '', wide: true },
    ]) + progressHtml(rec, 'pending') + stepsSectionHtml(rec, 'pending');
  } else if (info.mode === 'active') {
    const rolling = rawState === 'rolling_back';
    title = rolling ? '正在回滚' : '当前升级';
    sub = rolling ? 'worker 正在恢复旧版本，请稍候' : 'worker 正在执行升级，请保持页面打开';
    const dur = recordDuration(rec, { live: true });
    body = (rolling
      ? bannerHtml('warning', spinnerHtml(), '正在回滚到上一版本…', 'worker 正在恢复旧版本应用与数据；期间服务可能短暂不可用，请保持页面打开。')
      : bannerHtml('info', spinnerHtml(), `正在执行：${meta.label}`, '升级期间服务可能短暂不可用；请保持页面打开，不要关闭页面或重复上传发布包。')
    ) + metaHtml([
      { label: '版本变化', html: versionChangeHtml(rec.from_version || data.current_version, rec.to_version) },
      { label: '开始时间', value: fmtDateTime(rec.started_at || rec.uploaded_at) },
      { label: '已用时', value: dur ? `已用时 ${dur}` : '' },
      { label: '最近更新', value: fmtDateTime(rec.updated_at) },
      { label: '请求 ID', html: rec.request_id ? codeHtml(rec.request_id) : '', wide: true },
      { label: '发布包', value: rec.filename || '', wide: true },
    ]) + progressHtml(rec, 'active') + stepsSectionHtml(rec, 'active');
  } else {
    // 终态：success / failed / rolled_back / 其它终态
    const key = rawState;
    if (key === 'success') {
      title = isReloading ? '升级完成' : '上次升级';
      sub = isReloading ? '新版本已切换完成，页面即将刷新' : '最近一次升级已成功完成';
      if (isReloading) {
        body = bannerHtml(
          'success',
          icon('check-circle', 18),
          '升级完成，正在刷新…',
          '新版本已通过健康检查并完成切换，页面将在约 2 秒内自动刷新；如未自动跳转，请点击“立即刷新”。',
          `<button type="button" class="btn btn-outline upg-banner-btn" data-action="reload-now">${icon('refresh', 15)}<span>立即刷新</span></button>`
        );
      } else {
        body = bannerHtml('success', icon('check-circle', 18), '升级成功', rec.message || '新版本已通过健康检查并完成切换。');
      }
    } else if (key === 'rolled_back') {
      title = rbRequested ? '回滚结果' : '上次升级';
      sub = rbRequested ? `回滚已完成，${BRAND.name} 已恢复到升级前的版本` : '升级未成功，worker 已回滚到升级前的版本';
      body = bannerHtml(
        'warning',
        icon('rotate', 18),
        rbRequested ? '回滚完成，已恢复到上一版本' : '升级未成功，已自动回滚到上一版本',
        rec.message || 'worker 已恢复升级前的应用与数据；请查看失败步骤与备份日志，确认服务运行正常。'
      );
    } else if (key === 'failed') {
      title = rbRequested ? '回滚结果' : '上次升级';
      sub = rbRequested ? '回滚未成功，请按提示人工处理' : '最近一次升级未成功，请查看失败原因';
      body = bannerHtml(
        'danger',
        icon('alert-circle', 18),
        rbRequested ? '回滚失败，请人工介入' : '升级失败',
        rec.message || (rbRequested
          ? '回滚未能完成，请按下方备份与日志提示人工恢复服务。'
                  : '升级未完成；请查看失败步骤与备份日志，如服务异常请按项目部署文档处理。')
      );
    } else {
      body = bannerHtml(
        meta.tone === 'warning' ? 'warning' : meta.tone === 'success' ? 'success' : 'muted',
        icon(meta.iconName, 18),
        meta.label,
        rec.message || '本次升级未成功完成。'
      );
    }

    const dur = recordDuration(rec, { live: false });
    body += metaHtml([
      { label: '版本变化', html: versionChangeHtml(rec.from_version, rec.to_version) },
      { label: '开始时间', value: fmtDateTime(rec.started_at) },
      { label: '结束时间', value: rec.finished_at ? fmtDateTime(rec.finished_at) : '' },
      { label: '耗时', value: dur },
      { label: '请求 ID', html: rec.request_id ? codeHtml(rec.request_id) : '', wide: true },
      { label: '发布包', value: rec.filename || '', wide: true },
    ]);
    body += progressHtml(rec, 'terminal');
    body += stepsSectionHtml(rec, 'terminal');
    if (key === 'failed' || key === 'rolled_back') body += recoveryHtml(rec);
    if (key === 'success') body += rollbackRowHtml(data);
  }

  /* 轮询错误 / 超时提示 */
  let notices = '';
  if (state.pollError) {
    notices += `<div class="upg-inline-msg is-warning upg-poll-note" role="status">${icon('alert', 15)}<span>${esc(state.pollError)}</span></div>`;
  }

  /* 底部自动刷新说明 */
  const clock = state.lastUpdatedAt ? fmtClock(state.lastUpdatedAt) : '—';
  let footLeft;
  if (isReloading) footLeft = `${icon('refresh', 13)}<span>升级完成，即将自动刷新</span>`;
  else if (polling) footLeft = `<span class="upg-live"><span class="upg-live-dot" aria-hidden="true"></span>每 2 秒自动刷新</span>`;
  else if (state.pollStoppedReason === 'timeout') footLeft = `${icon('info', 13)}<span>自动刷新已超时停止，请手动刷新</span>`;
  else if (info.mode === 'pending' || info.mode === 'active' || rbPending) footLeft = `${icon('info', 13)}<span>自动刷新未开启，请点击右上角刷新</span>`;
  else footLeft = `${icon('check', 13)}<span>状态已是最新</span>`;
  const foot = `<div class="upg-status-foot">
    <span class="upg-foot-left">${footLeft}</span>
    <span class="upg-foot-right">上次刷新 ${esc(clock)}</span>
  </div>`;

  return `<section class="upg-status-card adm-card" aria-labelledby="upg-status-title">
    <div class="upg-status-head">
      <div class="upg-status-headmain">
        <h2 class="adm-card-title" id="upg-status-title">${esc(title)}</h2>
        <p class="adm-card-sub">${esc(sub)}</p>
      </div>
      ${badge ? `<div class="upg-status-badges">${badge}</div>` : ''}
    </div>
    ${body}
    ${notices}
    ${foot}
  </section>`;
}

/* --------------------------------------------------------------------------
 * History
 * ------------------------------------------------------------------------ */
function historyRowHtml(item) {
  const rec = item && typeof item === 'object' ? item : {};
  const st = normState(rec.state || rec.status);
  const timeMs = tsMs(rec.finished_at) || tsMs(rec.started_at) || tsMs(rec.at);
  const timeText = timeMs ? formatDateTime(timeMs) : '—';
  const timeFull = timeMs ? formatDateTime(timeMs, { seconds: true }) : '';
  const from = rec.from_version;
  const to = rec.to_version || rec.version;
  let ver = '—';
  if (from && to) ver = `${versionLabel(from)} → ${versionLabel(to)}`;
  else if (to) ver = versionLabel(to);
  else if (from) ver = versionLabel(from);
  const dur = recordDuration(rec, { live: !isTerminalState(st) });
  const msg = rec.message ? String(rec.message) : '';
  return `<tr>
    <td data-label="时间" title="${esc(timeFull)}"><span class="upg-hist-time">${esc(timeText)}</span></td>
    <td data-label="版本"><span class="upg-hist-ver">${esc(ver)}</span></td>
    <td data-label="状态">${stateBadge(st)}</td>
    <td data-label="耗时"><span class="upg-hist-dur">${esc(dur || '—')}</span></td>
    <td data-label="消息"><span class="upg-hist-msg" title="${esc(msg)}">${esc(msg || '—')}</span></td>
  </tr>`;
}

function historyHtml(data) {
  const history = Array.isArray(data.history) ? data.history.slice(0, 10) : [];
  return `<section class="upg-history adm-card" aria-labelledby="upg-history-title">
    <div class="upg-card-head">
      <div class="upg-card-headmain">
        <h2 class="adm-card-title" id="upg-history-title">升级历史</h2>
        <p class="adm-card-sub">最近 10 次升级记录，最新在前；失败与回滚记录同样保留</p>
      </div>
      <span class="badge badge-outline upg-hist-count">共 ${history.length} 条</span>
    </div>
    ${history.length ? `<div class="upg-hist-wrap">
      <table class="upg-hist-table">
        <caption class="upg-sr">最近升级记录</caption>
        <thead><tr><th scope="col">时间</th><th scope="col">版本</th><th scope="col">状态</th><th scope="col">耗时</th><th scope="col">消息</th></tr></thead>
        <tbody>${history.map((item) => historyRowHtml(item)).join('')}</tbody>
      </table>
    </div>` : `<div class="upg-empty upg-empty-sm">
      <span class="upg-empty-ico" aria-hidden="true">${icon('clock', 20)}</span>
      <div class="upg-empty-title">暂无升级记录</div>
      <p class="upg-empty-desc">完成第一次升级后，这里会保留最近 10 次的结果与消息。</p>
    </div>`}
  </section>`;
}

function contentHtml() {
  return `<div class="upg-content">
    <div id="upg-overview-slot"></div>
    <div id="upg-notice-slot"></div>
    <div class="upg-grid">
      <div class="upg-col-main">
        <div id="upg-status-slot"></div>
        ${uploadCardHtml()}
      </div>
      <aside class="upg-col-side">${guideHtml()}</aside>
    </div>
    <div id="upg-history-slot"></div>
  </div>`;
}

function shellHtml() {
  return `<div class="adm-page adm-upgrade">
    <header class="adm-head">
      <div class="adm-head-main">
        <h1 class="adm-title">系统升级</h1>
                <p class="adm-sub">上传官方发布包，由部署主机上的升级 worker 自动完成校验、备份、构建、冒烟测试、切换与失败回滚</p>
      </div>
      <div class="adm-actions">
        <button type="button" class="icon-btn bare adm-refresh" id="upg-refresh-btn" data-action="refresh" aria-label="刷新升级状态" title="刷新升级状态">${icon('refresh', 18)}</button>
      </div>
    </header>
    <div id="upg-body" aria-busy="true">${skeletonHtml()}</div>
    <div id="upg-live" class="upg-sr" role="status" aria-live="polite" aria-atomic="true"></div>
  </div>`;
}

/* --------------------------------------------------------------------------
 * Region rendering
 * ------------------------------------------------------------------------ */
function setRegion(selector, html) {
  const el = $(selector);
  if (el) el.innerHTML = html;
}

function announce(text) {
  const el = $('#upg-live');
  if (el) el.textContent = String(text === null || text === undefined ? '' : text);
}

function announceStatus(data) {
  if (!state) return;
  const info = taskInfo(data);
  const rec = info.rec || {};
  const st = info.mode === 'pending' ? 'pending' : normState(rec.state);
  const steps = Array.isArray(rec.steps) ? rec.steps : [];
  const sig = `${info.mode}|${st}|${rec.request_id || ''}|${steps.map((s) => `${(s && s.name) || ''}:${(s && s.status) || ''}`).join(',')}|${rec.message || ''}`;
  if (sig === state.announcedKey) return;
  state.announcedKey = sig;
  const meta = stateMeta(st);
  let text = `升级状态：${meta.label}`;
  if (info.mode === 'active') {
    const lastStep = steps.length ? steps[steps.length - 1] : null;
    if (lastStep) text += `；当前步骤 ${stepName(lastStep.name)}（${stepStatusMeta(lastStep.status).label}）`;
  } else if (info.mode === 'pending') {
    text += '，等待升级 worker 接单';
  } else if (info.mode === 'terminal' && rec.message) {
    text += `；${rec.message}`;
  }
  announce(text);
}

function renderRegions() {
  if (!alive || !state || !state.built || !state.data) return;
  setRegion('#upg-overview-slot', overviewHtml(state.data));
  setRegion('#upg-notice-slot', noticeHtml(state.data));
  setRegion('#upg-status-slot', statusHtml(state.data));
  setRegion('#upg-history-slot', historyHtml(state.data));
  const guideLimit = $('#upg-guide-limit');
  if (guideLimit) guideLimit.textContent = state.maxUploadMb ? `${state.maxUploadMb} MB` : '服务端限制';
  syncRefreshButton();
  syncControls();
}

function buildContent() {
  const body = $('#upg-body');
  if (!body) return;
  body.setAttribute('aria-busy', 'false');
  body.innerHTML = contentHtml();
  state.built = true;
  renderRegions();
  renderFileInfo();
  renderUploadMessage();
}

function renderFileInfo() {
  if (!alive || !state) return;
  const box = $('#upg-file-info');
  if (!box) return;
  const file = state.file;
  if (!file) {
    const limitText = state.maxUploadMb ? `（最大 ${state.maxUploadMb} MB）` : '';
    box.innerHTML = `<div class="upg-pick-empty">${icon('file-text', 16)}<span>尚未选择发布包 · 仅支持官方 <code class="upg-code">.zip</code>${esc(limitText)}</span></div>`;
    return;
  }
  let shaLine = '';
  if (state.shaState === 'computing') {
    shaLine = `<span class="upg-file-sha is-muted"><span class="upg-spin upg-spin-xs" aria-hidden="true"></span><span>正在计算 SHA-256…</span></span>`;
  } else if (state.shaState === 'ready' && state.sha) {
    shaLine = `<span class="upg-file-sha">SHA-256 <code class="upg-code upg-sha">${esc(state.sha)}</code></span>`;
  } else if (state.shaState === 'unsupported') {
    shaLine = `<span class="upg-file-sha is-muted">${icon('info', 12)}<span>当前浏览器环境不支持本地 SHA-256 校验，将跳过本地校验（服务端仍会校验发布包）。</span></span>`;
  }
  const stateText = state.fileIssue ? '本地检查未通过' : '已选择，准备上传';
  box.innerHTML = `<div class="upg-file-row">
      <span class="upg-file-ico" aria-hidden="true">${icon('file-text', 18)}</span>
      <div class="upg-file-main">
        <div class="upg-file-name" title="${esc(file.name)}">${esc(file.name)}</div>
        <div class="upg-file-meta"><span>${esc(formatBytes(file.size))}</span><span class="upg-dot-sep" aria-hidden="true">·</span><span>${esc(stateText)}</span></div>
      </div>
      <button type="button" class="icon-btn bare upg-file-clear" data-action="clear-file" aria-label="移除已选发布包" title="移除已选发布包">${icon('close', 16)}</button>
    </div>
    ${shaLine}`;
}

function renderUploadMessage() {
  if (!alive || !state) return;
  const box = $('#upg-upload-msg');
  if (!box) return;
  const text = state.uploadError || state.fileIssue;
  if (!text) {
    box.hidden = true;
    box.innerHTML = '';
    return;
  }
  box.hidden = false;
  box.className = `upg-inline-msg ${state.uploadError ? 'is-error' : 'is-warning'}`;
  box.innerHTML = `${icon(state.uploadError ? 'alert-circle' : 'alert', 15)}<span>${esc(text)}</span>`;
}

function syncRefreshButton() {
  if (!state) return;
  const btn = $('#upg-refresh-btn');
  if (!btn) return;
  const busy = !!(state.loading || state.refreshing);
  btn.disabled = busy;
  btn.classList.toggle('is-spinning', busy);
  btn.setAttribute('aria-busy', busy ? 'true' : 'false');
}

function syncControls() {
  if (!alive || !state || !state.built) return;
  const loaded = !!state.loaded;
  const supported = !!state.supported;
  const active = isTaskActive(state.data);
  const uploading = !!state.uploading;
  const rollbackBusy = !!state.rollbackBusy;
  const file = state.file;
  const fileOk = !!file && !state.fileIssue;
  // 升级/回滚进行中时不允许再挑选新发布包；上一次失败后仍可更换文件重试
  const pickable = loaded && supported && !uploading && !rollbackBusy && !active;

  const pick = $('#upg-pick-btn');
  if (pick) pick.disabled = !pickable;
  const pickLabel = $('#upg-pick-label');
  if (pickLabel) pickLabel.textContent = file ? '更换发布包' : '选择发布包';
  const zone = $('#upg-dropzone');
  if (zone) {
    zone.classList.toggle('is-disabled', !pickable);
    if (!pickable) zone.classList.remove('is-dragover');
  }
  const input = $('#upg-file-input');
  if (input) input.disabled = !pickable;
  const clear = $('[data-action="clear-file"]');
  if (clear) clear.disabled = uploading;

  const btn = $('#upg-upload-btn');
  if (btn) {
    const canUpload = loaded && supported && fileOk && !uploading && !rollbackBusy && !active;
    btn.disabled = !canUpload;
    const mode = uploading ? 'busy' : 'idle';
    if (btn.dataset.mode !== mode) {
      btn.dataset.mode = mode;
      btn.innerHTML = uploading
        ? '<span class="spinner sm" aria-hidden="true"></span><span>正在上传…</span>'
        : `${icon('upload', 16)}<span>上传并升级</span>`;
    }
    btn.setAttribute('aria-busy', uploading ? 'true' : 'false');
  }

  const hint = $('#upg-upload-hint');
  if (hint) {
    let text;
    if (uploading) text = '正在上传发布包，请保持页面打开…';
    else if (rollbackBusy) text = '正在提交回滚请求，请稍候…';
    else if (!loaded) text = '正在加载升级环境…';
    else if (!supported) text = '当前部署不支持在线升级，上传已禁用';
    else if (active) text = '已有升级或回滚任务，完成后才能上传新的发布包';
    else if (fileOk) text = `将上传 ${formatBytes(file.size)}，上传后自动排队升级`;
    else if (file && state.fileIssue) text = '当前文件未通过本地检查，请重新选择';
    else text = '请选择官方 .zip 发布包';
    if (hint.textContent !== text) hint.textContent = text;
  }

  const progress = $('#upg-upload-progress');
  if (progress) progress.hidden = !uploading;

  const limitBadge = $('#upg-limit-badge');
  if (limitBadge) {
    const text = state.maxUploadMb ? `单包上限 ${state.maxUploadMb} MB` : '仅支持 .zip';
    if (limitBadge.textContent !== text) limitBadge.textContent = text;
  }
}

function renderErrorState() {
  if (!alive || !state) return;
  const body = $('#upg-body');
  if (!body) return;
  state.built = false;
  body.setAttribute('aria-busy', 'false');
  body.innerHTML = errorHtml(state.error || {});
  syncRefreshButton();
}

function showSkeleton() {
  if (!alive || !state) return;
  const body = $('#upg-body');
  if (!body) return;
  state.built = false;
  body.setAttribute('aria-busy', 'true');
  body.innerHTML = skeletonHtml();
  syncRefreshButton();
}

/* --------------------------------------------------------------------------
 * Data ingestion / polling
 * ------------------------------------------------------------------------ */
function ingestData(data) {
  if (!alive || !state) return;
  const safe = data && typeof data === 'object' && !Array.isArray(data) ? data : {};
  state.data = safe;
  state.supported = safe.supported === true;
  const limits = safe.limits && typeof safe.limits === 'object' ? safe.limits : {};
  const mb = Number(limits.max_upload_mb);
  state.maxUploadMb = Number.isFinite(mb) && mb > 0 ? mb : 0;
  const bytes = Number(limits.max_upload_bytes);
  state.maxUploadBytes = Number.isFinite(bytes) && bytes > 0
    ? bytes
    : (state.maxUploadMb ? Math.round(state.maxUploadMb * 1024 * 1024) : 0);
  state.lastUpdatedAt = Date.now();
  state.loaded = true;
  state.error = null;
  if (safe.rollback_pending === true) state.rollbackRequested = true;

  if (state.file) {
    const issue = validateFile(state.file);
    if (issue !== state.fileIssue) {
      state.fileIssue = issue;
      renderFileInfo();
      renderUploadMessage();
    }
  }
  if (!state.built) buildContent();
  else renderRegions();
  announceStatus(safe);
}

function beginWatch(delay = POLL_MS) {
  if (!alive || !state) return;
  state.watching = true;
  state.idlePolls = 0;
  state.pollError = '';
  state.pollStoppedReason = '';
  if (!state.polling) {
    state.polling = true;
    state.pollCount = 0;
    state.pollFailures = 0;
    schedulePoll(delay);
  }
  renderRegions();
}

function schedulePoll(delay) {
  if (!alive || !state) return;
  if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
  state.pollTimer = setTimeout(() => {
    if (!alive || !state) return;
    state.pollTimer = null;
    pollTick();
  }, Math.max(250, Number(delay) || POLL_MS));
}

function stopPolling() {
  if (!state) return;
  if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
  if (state.pollAbort) {
    try { state.pollAbort.abort(); } catch { /* noop */ }
    state.pollAbort = null;
  }
  state.polling = false;
}

async function loadInitial() {
  if (!alive || !state || state.loading) return;
  state.loading = true;
  state.refreshing = false;
  state.built = false;
  state.data = null;
  state.error = null;
  state.watching = false;
  state.polling = false;
  state.pollCount = 0;
  state.pollFailures = 0;
  state.idlePolls = 0;
  state.pollError = '';
  state.pollStoppedReason = '';
  state.terminalKey = '';
  state.announcedKey = '';
  state.reloadPending = false;
  state.reloadAt = 0;
  state.rollbackBusy = false;
  state.rollbackRequested = false;
  state.rollbackInfo = null;
  if (state.reloadTimer) { clearTimeout(state.reloadTimer); state.reloadTimer = null; }
  if (state.fetchAbort) { try { state.fetchAbort.abort(); } catch { /* noop */ } state.fetchAbort = null; }
  stopPolling();
  showSkeleton();

  const ctrl = new AbortController();
  state.fetchAbort = ctrl;
  try {
    const data = await api(UPGRADE_API, { signal: ctrl.signal });
    if (!alive || !state || ctrl.signal.aborted) return;
    if (state.fetchAbort === ctrl) state.fetchAbort = null;
    state.loading = false;
    ingestData(data);
    if (isTaskActive(data)) {
      state.watching = true;
      beginWatch();
    } else {
      state.watching = false;
      if (isTaskTerminal(data)) state.terminalKey = terminalKey(taskInfo(data).rec);
      renderRegions();
    }
    syncRefreshButton();
  } catch (error) {
    if (error && (error.name === 'AbortError' || error.code === 20)) return;
    if (!alive || !state) return;
    if (state.fetchAbort === ctrl) state.fetchAbort = null;
    state.loading = false;
    if (error instanceof ApiError && error.status === 401) return;
    state.error = {
      status: error instanceof ApiError ? error.status : 0,
      message: error && error.message ? String(error.message) : '网络连接失败，请检查网络后重试',
      is404: error instanceof ApiError && error.status === 404,
    };
    renderErrorState();
  }
}

async function refreshNow(options = {}) {
  if (!alive || !state || state.loading || state.refreshing) return;
  if (!state.loaded || state.error) { await loadInitial(); return; }
  const silent = !!(options && options.silent);
  state.refreshing = true;
  syncRefreshButton();
  const wasWatching = !!state.watching;
  stopPolling();
  const ctrl = new AbortController();
  state.fetchAbort = ctrl;
  try {
    const data = await api(UPGRADE_API, { signal: ctrl.signal });
    if (!alive || !state || ctrl.signal.aborted) return;
    if (state.fetchAbort === ctrl) state.fetchAbort = null;
    state.refreshing = false;
    ingestData(data);
    if (isTaskActive(data)) {
      beginWatch();
    } else if (isTaskTerminal(data) && wasWatching) {
      handleTerminal(data);
    } else {
      state.watching = false;
      if (isTaskTerminal(data)) state.terminalKey = terminalKey(taskInfo(data).rec);
      renderRegions();
    }
    syncRefreshButton();
  } catch (error) {
    if (error && (error.name === 'AbortError' || error.code === 20)) return;
    if (!alive || !state) return;
    if (state.fetchAbort === ctrl) state.fetchAbort = null;
    state.refreshing = false;
    if (error instanceof ApiError && error.status === 401) return;
    if (!silent) toast(error instanceof ApiError && error.message ? error.message : '刷新升级状态失败，请稍后重试', 'error');
    if (state.loaded && isTaskActive(state.data)) beginWatch();
    else renderRegions();
    syncRefreshButton();
  }
}

function silentResync() {
  setTimeout(() => {
    if (!alive || !state || !state.loaded) return;
    refreshNow({ silent: true });
  }, 350);
}

async function pollTick() {
  if (!alive || !state || !state.polling) return;
  const ctrl = new AbortController();
  state.pollAbort = ctrl;
  state.pollCount += 1;
  try {
    const data = await api(UPGRADE_API, { signal: ctrl.signal });
    if (!alive || !state || ctrl.signal.aborted || !state.polling) return;
    if (state.pollAbort === ctrl) state.pollAbort = null;
    state.pollFailures = 0;
    state.pollError = '';
    state.lastUpdatedAt = Date.now();
    ingestData(data);
    if (isTaskTerminal(data)) {
      handleTerminal(data);
      return;
    }
    if (isTaskActive(data)) {
      state.idlePolls = 0;
      state.watching = true;
      if (state.pollCount >= MAX_POLLS) {
        stopPolling();
        state.watching = false;
        state.pollStoppedReason = 'timeout';
        announce('自动刷新超时，请手动刷新查看升级状态');
        renderRegions();
        return;
      }
      renderRegions();
      schedulePoll(POLL_MS);
      return;
    }
    state.idlePolls += 1;
    if (state.idlePolls >= 3) {
      stopPolling();
      state.watching = false;
      state.pollStoppedReason = 'idle';
      renderRegions();
      return;
    }
    renderRegions();
    schedulePoll(POLL_MS);
  } catch (error) {
    if (!alive || !state || ctrl.signal.aborted) return;
    if (error && (error.name === 'AbortError' || error.code === 20)) return;
    if (state.pollAbort === ctrl) state.pollAbort = null;
    if (error instanceof ApiError && error.status === 401) {
      stopPolling();
      state.watching = false;
      return;
    }
    if (error instanceof ApiError && (error.status === 403 || error.status === 404)) {
      stopPolling();
      state.watching = false;
      state.pollStoppedReason = 'http';
      state.pollError = error.status === 404
        ? '刷新失败：后端尚未提供升级接口（HTTP 404）；请点击右上角刷新重试。'
        : `刷新失败：${error.message || '没有访问升级接口的权限'}。`;
      renderRegions();
      return;
    }
    state.pollFailures += 1;
    state.pollError = '暂时无法连接升级服务，正在自动重试…（升级期间服务可能短暂不可用）';
    if (state.pollCount >= MAX_POLLS) {
      stopPolling();
      state.watching = false;
      state.pollStoppedReason = 'timeout';
      renderRegions();
      return;
    }
    renderRegions();
    schedulePoll(POLL_MS);
  }
}

function handleTerminal(data) {
  if (!alive || !state) return;
  stopPolling();
  const info = taskInfo(data);
  const rec = info.rec || {};
  const st = normState(rec.state);
  const key = terminalKey(rec);
  const wasWatching = !!state.watching;
  state.watching = false;
  state.pollStoppedReason = '';
  state.terminalKey = key;
  if (!wasWatching) {
    renderRegions();
    return;
  }
  if (st === 'success') {
    state.reloadPending = true;
    state.reloadAt = Date.now() + RELOAD_DELAY_MS;
    if (state.reloadTimer) clearTimeout(state.reloadTimer);
    state.reloadTimer = setTimeout(() => {
      state.reloadTimer = null;
      if (alive && state && state.reloadPending) {
        try { window.location.reload(); } catch { /* noop */ }
      }
    }, RELOAD_DELAY_MS);
    toast('升级完成，正在刷新页面…', 'success');
    announce('升级完成，正在刷新页面');
  } else {
    const rb = !!state.rollbackRequested;
    const rolled = st === 'rolled_back';
    let msg;
    if (rolled) msg = rb ? '回滚完成，已恢复到上一版本' : '升级未成功，已自动回滚到上一版本';
    else msg = rb ? '回滚失败，请查看日志并人工处理' : '升级失败，请查看失败原因与备份日志';
    toast(msg, rolled ? 'warning' : 'error', { duration: 6000 });
    announce(msg);
  }
  renderRegions();
}

/* --------------------------------------------------------------------------
 * File selection (local SHA-256 is best-effort)
 * ------------------------------------------------------------------------ */
function resetFileInput() {
  const input = $('#upg-file-input');
  if (input) {
    try { input.value = ''; } catch { /* noop */ }
  }
}

async function computeSha(file) {
  if (!alive || !state || state.file !== file) return;
  const seq = state.shaSeq;
  const subtle = typeof crypto !== 'undefined' && crypto && crypto.subtle && typeof crypto.subtle.digest === 'function';
  if (!subtle || typeof file.arrayBuffer !== 'function') {
    state.shaState = 'unsupported';
    renderFileInfo();
    return;
  }
  state.shaState = 'computing';
  renderFileInfo();
  try {
    const buffer = await file.arrayBuffer();
    const digest = await crypto.subtle.digest('SHA-256', buffer);
    if (!alive || !state || state.shaSeq !== seq || state.file !== file) return;
    const bytes = new Uint8Array(digest);
    let hex = '';
    for (let i = 0; i < bytes.length; i += 1) hex += bytes[i].toString(16).padStart(2, '0');
    state.sha = hex;
    state.shaState = 'ready';
    renderFileInfo();
  } catch {
    if (!alive || !state || state.shaSeq !== seq || state.file !== file) return;
    state.shaState = 'unsupported';
    renderFileInfo();
  }
}

function selectFile(file) {
  if (!state || state.uploading || !file) return;
  if (!state.loaded || !state.supported || isTaskActive(state.data)) return;
  state.uploadError = '';
  state.uploadErrorStatus = 0;
  state.file = file;
  state.fileIssue = validateFile(file);
  state.sha = '';
  state.shaState = 'idle';
  state.shaSeq += 1;
  renderFileInfo();
  renderUploadMessage();
  syncControls();
  if (!state.fileIssue) computeSha(file);
}

function clearFile() {
  if (!state || state.uploading) return;
  state.file = null;
  state.fileIssue = '';
  state.sha = '';
  state.shaState = 'idle';
  state.shaSeq += 1;
  resetFileInput();
  renderFileInfo();
  renderUploadMessage();
  syncControls();
}

/* --------------------------------------------------------------------------
 * Upload (raw fetch; never through api() which JSON-encodes bodies)
 * ------------------------------------------------------------------------ */
async function uploadSelected() {
  if (!alive || !state || state.uploading || state.rollbackBusy) return;
  if (!state.supported) { toast('当前部署不支持在线升级', 'warning'); syncControls(); return; }
  if (isTaskActive(state.data)) { toast('已有升级或回滚任务，请等待完成后再上传', 'warning'); syncControls(); return; }
  const file = state.file;
  if (!file) { toast('请先选择 .zip 发布包', 'warning'); return; }
  if (state.fileIssue) { toast(state.fileIssue, 'warning'); return; }

  const ctrl = new AbortController();
  state.uploading = true;
  state.uploadAbort = ctrl;
  state.uploadError = '';
  state.uploadErrorStatus = 0;
  renderUploadMessage();
  renderRegions();
  announce(`正在上传发布包：${file.name}`);

  try {
    let res;
    try {
      res = await fetch(UPLOAD_API, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/zip',
          'X-Filename': encodeURIComponent(file.name),
          'Accept': 'application/json',
        },
        body: file,
        signal: ctrl.signal,
      });
    } catch (error) {
      if (error && error.name === 'AbortError') return;
      if (!alive || !state) return;
      state.uploadError = '网络连接失败，发布包未上传成功；请检查网络后重试。';
      state.uploadErrorStatus = 0;
      announce('上传失败：网络连接失败');
      toast(state.uploadError, 'error');
      return;
    }
    if (!alive || !state || ctrl.signal.aborted) return;

    let text = '';
    try { text = await res.text(); } catch { text = ''; }
    let payload = null;
    if (text) { try { payload = JSON.parse(text); } catch { payload = null; } }

    if (res.status === 401) {
      state.uploading = false;
      state.uploadAbort = null;
      window.location.replace('/login');
      return;
    }

    if (!res.ok) {
      const detail = extractDetail(payload);
      const message = detail || uploadFallback(res.status);
      state.uploadError = message;
      state.uploadErrorStatus = res.status;
      announce(`上传失败：${message}`);
      toast(message, res.status === 409 ? 'warning' : 'error', { duration: 6000 });
      if (res.status === 409 || res.status === 503) silentResync();
      return;
    }

    // 202 {ok:true, request:{...}} → 立即显示待处理，再开始轮询
    const req = payload && typeof payload === 'object' ? (payload.request || payload.pending || payload) : {};
    const pending = normalizePending(req, file, state.sha);
    state.uploading = false;
    state.uploadAbort = null;
    state.file = null;
    state.fileIssue = '';
    state.sha = '';
    state.shaState = 'idle';
    state.shaSeq += 1;
    state.uploadError = '';
    state.uploadErrorStatus = 0;
    state.rollbackRequested = false;
    state.rollbackInfo = null;
    state.rollbackBusy = false;
    state.watching = true;
    state.idlePolls = 0;
    state.terminalKey = '';
    resetFileInput();
    state.data = Object.assign({}, state.data || {}, { pending, rollback_pending: false });
    renderFileInfo();
    renderUploadMessage();
    renderRegions();
    beginWatch(900);
    toast('发布包已上传，等待升级 worker 处理', 'success');
    announce('发布包已上传，等待升级 worker 处理');
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    if (!alive || !state) return;
    state.uploadError = '上传过程中出现异常，请稍后重试。';
    state.uploadErrorStatus = 0;
    announce('上传失败：上传过程中出现异常');
  } finally {
    if (state && state.uploadAbort === ctrl) {
      state.uploading = false;
      state.uploadAbort = null;
      if (alive) {
        renderUploadMessage();
        renderRegions();
      }
    }
  }
}

/* --------------------------------------------------------------------------
 * Optional manual rollback (backend: POST /api/admin/upgrade/rollback)
 * ------------------------------------------------------------------------ */
async function requestRollback() {
  if (!alive || !state || state.rollbackBusy || state.uploading) return;
  if (!rollbackAllowed(state.data)) return;
  const last = state.data.last || {};
  const from = last.from_version || (state.data.release && state.data.release.previous_version) || '';
  const to = last.to_version || state.data.current_version || '';
  const ok = await confirmDialog({
    title: '回滚到上一版本？',
    message: `将把 ${BRAND.name} 从 ${versionLabel(to)} 回滚到 ${versionLabel(from)}。\n仅回滚 ${BRAND.name} 应用与对应数据库备份；数据目录中的其它内容与 .env 配置保留。回滚期间服务会短暂不可用。`,
    confirmText: '确认回滚',
    cancelText: '取消',
    danger: true,
    icon: 'rotate',
  });
  if (!ok || !alive || !state) return;
  if (!rollbackAllowed(state.data)) {
    toast('当前升级状态已变化，暂时无法回滚；请刷新后重试', 'warning');
    return;
  }
  state.rollbackBusy = true;
  renderRegions();
  try {
    const payload = await api(ROLLBACK_API, { method: 'POST' });
    if (!alive || !state) return;
    const rb = payload && typeof payload === 'object' && payload.rollback && typeof payload.rollback === 'object' ? payload.rollback : {};
    state.rollbackBusy = false;
    state.rollbackRequested = true;
    state.rollbackInfo = rb;
    state.data = Object.assign({}, state.data || {}, { rollback_pending: true });
    state.watching = true;
    state.idlePolls = 0;
    state.terminalKey = '';
    state.pollError = '';
    renderRegions();
    beginWatch(700);
    toast('回滚请求已提交，等待升级 worker 处理', 'success');
    announce('回滚请求已提交，正在等待升级 worker 处理');
  } catch (error) {
    if (!alive || !state) return;
    state.rollbackBusy = false;
    if (error instanceof ApiError && error.status === 401) return;
    const message = error instanceof ApiError && error.message ? error.message : '提交回滚请求失败，请稍后重试';
    toast(message, 'error', { duration: 6000 });
    renderRegions();
    if (error instanceof ApiError && error.status === 409) silentResync();
  }
}

/* --------------------------------------------------------------------------
 * Event handlers (delegated on root)
 * ------------------------------------------------------------------------ */
function openFilePicker() {
  if (!canPickFile()) return;
  const input = $('#upg-file-input');
  if (!input || input.disabled) return;
  try {
    input.value = '';
    input.click();
  } catch { /* noop */ }
}

function onRootClick(event) {
  if (!alive || !state) return;
  const target = event.target instanceof Element ? event.target.closest('[data-action]') : null;
  if (!target || !root || !root.contains(target)) return;
  if (target.disabled) return;
  const action = target.getAttribute('data-action');
  if (action === 'refresh') {
    if (!state.loaded || state.error) loadInitial();
    else refreshNow();
  } else if (action === 'retry-load') {
    loadInitial();
  } else if (action === 'pick-file') {
    openFilePicker();
  } else if (action === 'clear-file') {
    clearFile();
  } else if (action === 'upload') {
    uploadSelected();
  } else if (action === 'reload-now') {
    state.reloadPending = true;
    try { window.location.reload(); } catch { /* noop */ }
  } else if (action === 'rollback') {
    requestRollback();
  }
}

function onRootChange(event) {
  if (!alive || !state) return;
  const target = event.target;
  if (!(target instanceof Element) || target.id !== 'upg-file-input') return;
  const files = target.files;
  const file = files && files.length ? files[0] : null;
  if (file) selectFile(file);
  try { target.value = ''; } catch { /* noop */ }
}

function dropzoneOf(event) {
  const t = event.target;
  if (!(t instanceof Element)) return null;
  const zone = t.closest('.upg-dropzone');
  return zone && root && root.contains(zone) ? zone : null;
}

function onRootDragOver(event) {
  if (!alive || !state) return;
  const zone = dropzoneOf(event);
  if (!zone || !canPickFile()) return;
  event.preventDefault();
  try { if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy'; } catch { /* noop */ }
  zone.classList.add('is-dragover');
}

function onRootDragLeave(event) {
  if (!alive || !state) return;
  const zone = dropzoneOf(event);
  if (!zone) return;
  const related = event.relatedTarget;
  if (related instanceof Node && zone.contains(related)) return;
  zone.classList.remove('is-dragover');
}

function onRootDrop(event) {
  if (!alive || !state) return;
  const zone = dropzoneOf(event);
  if (!zone) return;
  event.preventDefault();
  zone.classList.remove('is-dragover');
  if (!canPickFile()) return;
  const files = event.dataTransfer && event.dataTransfer.files;
  const file = files && files.length ? files[0] : null;
  if (file) selectFile(file);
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
  root.addEventListener('change', onRootChange);
  root.addEventListener('dragover', onRootDragOver);
  root.addEventListener('dragleave', onRootDragLeave);
  root.addEventListener('drop', onRootDrop);
  await loadInitial();
}

export function destroy() {
  alive = false;
  if (state) {
    if (state.pollTimer) { clearTimeout(state.pollTimer); state.pollTimer = null; }
    if (state.reloadTimer) { clearTimeout(state.reloadTimer); state.reloadTimer = null; }
    if (state.pollAbort) { try { state.pollAbort.abort(); } catch { /* noop */ } state.pollAbort = null; }
    if (state.fetchAbort) { try { state.fetchAbort.abort(); } catch { /* noop */ } state.fetchAbort = null; }
    if (state.uploadAbort) { try { state.uploadAbort.abort(); } catch { /* noop */ } state.uploadAbort = null; }
    state.shaSeq += 1;
    state = null;
  }
  try { closeAllModals(); } catch { /* noop */ }
  if (root) {
    root.removeEventListener('click', onRootClick);
    root.removeEventListener('change', onRootChange);
    root.removeEventListener('dragover', onRootDragOver);
    root.removeEventListener('dragleave', onRootDragLeave);
    root.removeEventListener('drop', onRootDrop);
  }
  root = null;
  ctxRef = null;
}
