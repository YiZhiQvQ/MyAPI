/* ==========================================================================
 * MyAPI · core.js
 * Shared runtime: API client, toasts, modal / confirm dialogs, icons,
 * formatters, avatars, download helper and small utilities.
 * Pure ES module — no dependencies, no build step, CSP friendly.
 *
 * Admin modules: import what you need from './core.js'. See docs/FRONTEND_NOTES.md.
 * ========================================================================== */

import { BRAND } from './brand.js';

// Re-export for convenience; app/docs/settings/upgrade import brand.js directly
// so they do not depend on a freshly cached core.js.
export { BRAND };

/* --------------------------------------------------------------------------
 * 1. Errors & API client
 * ------------------------------------------------------------------------ */

export class ApiError extends Error {
  /**
   * @param {string} message  Human readable (Chinese) message.
   * @param {number} status   HTTP status, 0 for network failures.
   * @param {string} code     Optional machine code from the API.
   * @param {any} payload     Parsed response body, when available.
   */
  constructor(message, status = 0, code = '', payload = null) {
    super(message || '请求失败');
    this.name = 'ApiError';
    this.status = status;
    this.code = code || '';
    this.payload = payload;
  }
  get isAbort() { return this.status === 0 && this.name === 'AbortError'; }
}

let loginRedirecting = false;

function redirectToLogin() {
  if (loginRedirecting) return;
  if (typeof window === 'undefined') return;
  if (window.location.pathname === '/login') return;
  loginRedirecting = true;
  window.location.replace('/login');
}

/**
 * Serialize a query object. Skips null / undefined / '' values.
 * Arrays are appended as repeated keys; booleans become '1' / '0'.
 * @param {Record<string, any>|string|null|undefined} query
 * @returns {string} query string without the leading '?'
 */
export function buildQuery(query) {
  if (!query) return '';
  if (typeof query === 'string') return query.replace(/^\?/, '');
  const params = new URLSearchParams();
  for (const [key, raw] of Object.entries(query)) {
    if (raw === undefined || raw === null || raw === '') continue;
    if (Array.isArray(raw)) {
      for (const item of raw) {
        if (item === undefined || item === null || item === '') continue;
        params.append(key, typeof item === 'boolean' ? (item ? '1' : '0') : String(item));
      }
    } else {
      params.append(key, typeof raw === 'boolean' ? (raw ? '1' : '0') : String(raw));
    }
  }
  return params.toString();
}

function errorMessageFromPayload(payload, status) {
  if (payload) {
    const detail = payload.detail !== undefined ? payload.detail : payload.message;
    if (typeof detail === 'string' && detail.trim()) return detail.trim();
    if (Array.isArray(detail) && detail.length) {
      const parts = detail.map((item) => {
        if (typeof item === 'string') return item;
        if (item && typeof item === 'object') {
          const loc = Array.isArray(item.loc) ? item.loc.filter((x) => x !== 'body' && x !== 'query').join('.') : '';
          return (loc ? loc + '：' : '') + (item.msg || '参数不正确');
        }
        return '';
      }).filter(Boolean);
      if (parts.length) return parts.join('；');
    }
    if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message;
    if (typeof payload.error === 'string' && payload.error.trim()) return payload.error.trim();
  }
  if (status === 400) return '请求参数有误，请检查后重试';
  if (status === 401) return '登录已过期，请重新登录';
  if (status === 403) return '没有权限执行此操作';
  if (status === 404) return '请求的资源不存在';
  if (status === 409) return '当前状态冲突，操作未完成';
  if (status === 413) return '提交的内容过大';
  if (status === 422) return '提交的数据格式不正确';
  if (status === 429) return '操作过于频繁，请稍后再试';
  if (status >= 500) return '服务暂时不可用，请稍后重试';
  return '请求失败，请稍后重试';
}

/**
 * call the admin API with JSON + cookies.
 * On 401 it redirects to /login (unless skipAuthRedirect is true) and throws ApiError.
 *
 * @param {string} path
 * @param {{method?: string, body?: any, query?: Record<string, any>|string, signal?: AbortSignal, headers?: Record<string,string>, skipAuthRedirect?: boolean}} [options]
 * @returns {Promise<any>}
 */
export async function api(path, options = {}) {
  const {
    method = 'GET',
    body,
    query,
    signal,
    headers = {},
    skipAuthRedirect = false,
  } = options;
  const verb = String(method || 'GET').toUpperCase();
  let url = String(path);
  const qs = buildQuery(query);
  if (qs) url += (url.includes('?') ? '&' : '?') + qs;

  const init = {
    method: verb,
    credentials: 'same-origin',
    headers: { Accept: 'application/json', ...headers },
    signal,
  };
  if (body !== undefined && body !== null && verb !== 'GET' && verb !== 'HEAD') {
    if (typeof FormData !== 'undefined' && body instanceof FormData) {
      init.body = body;
    } else {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
  }

  let response;
  try {
    response = await fetch(url, init);
  } catch (error) {
    if (error && (error.name === 'AbortError' || error.code === 20)) throw error;
    throw new ApiError('网络连接失败，请检查网络后重试', 0, 'network_error');
  }

  let payload = null;
  const text = await response.text().catch(() => '');
  if (text) {
    const contentType = response.headers.get('content-type') || '';
    if (contentType.includes('json') || /^[\s]*[[{]/.test(text)) {
      try { payload = JSON.parse(text); } catch { payload = text; }
    } else {
      payload = text;
    }
  }

  if (!response.ok) {
    const isLoginCall = /\/api\/auth\/login\b/.test(url);
    if (response.status === 401 && !skipAuthRedirect && !isLoginCall) {
      redirectToLogin();
      throw new ApiError('登录已过期，请重新登录', 401, payload && payload.code ? payload.code : 'unauthorized', payload);
    }
    throw new ApiError(
      errorMessageFromPayload(payload, response.status),
      response.status,
      payload && typeof payload === 'object' && payload.code ? String(payload.code) : '',
      payload
    );
  }

  if (response.status === 204) return null;
  return payload;
}

/* --------------------------------------------------------------------------
 * 2. Small utilities
 * ------------------------------------------------------------------------ */

/** Escape a value for safe interpolation into HTML (text and attributes). */
export function escapeHtml(value) {
  if (value === null || value === undefined) return '';
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/** querySelector shorthand */
export function qs(selector, root = document) { return root ? root.querySelector(selector) : null; }
/** querySelectorAll shorthand returning a real array */
export function qsa(selector, root = document) { return root ? Array.from(root.querySelectorAll(selector)) : []; }

/** Trailing-edge debounce. The returned function carries .cancel(). */
export function debounce(fn, wait = 200) {
  let timer = null;
  let lastArgs = null;
  let lastThis = null;
  function invoke() {
    timer = null;
    const args = lastArgs;
    const ctx = lastThis;
    lastArgs = null;
    lastThis = null;
    fn.apply(ctx, args || []);
  }
  function debounced(...args) {
    lastArgs = args;
    lastThis = this;
    if (timer) clearTimeout(timer);
    timer = setTimeout(invoke, Math.max(0, Number(wait) || 0));
  }
  debounced.cancel = () => {
    if (timer) clearTimeout(timer);
    timer = null;
    lastArgs = null;
    lastThis = null;
  };
  debounced.flush = () => {
    if (timer) { clearTimeout(timer); invoke(); }
  };
  return debounced;
}

/** Simple leading+trailing throttle. */
export function throttle(fn, wait = 120) {
  let last = 0;
  let timer = null;
  let lastArgs = null;
  let lastThis = null;
  return function throttled(...args) {
    const now = Date.now();
    const remaining = wait - (now - last);
    lastArgs = args;
    lastThis = this;
    if (remaining <= 0) {
      if (timer) { clearTimeout(timer); timer = null; }
      last = now;
      fn.apply(lastThis, lastArgs);
    } else if (!timer) {
      timer = setTimeout(() => {
        timer = null;
        last = Date.now();
        fn.apply(lastThis, lastArgs);
      }, remaining);
    }
  };
}

/** Copy text to clipboard; falls back to a hidden textarea on insecure origins. */
export async function copyText(text) {
  const value = text === null || text === undefined ? '' : String(text);
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch { /* fall through to the legacy path */ }
  try {
    const area = document.createElement('textarea');
    area.value = value;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.top = '-1000px';
    area.style.left = '-1000px';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.focus();
    area.select();
    area.setSelectionRange(0, area.value.length);
    const ok = document.execCommand('copy');
    area.remove();
    return !!ok;
  } catch {
    return false;
  }
}

/* --------------------------------------------------------------------------
 * 3. Icons (hand-drawn, Lucide-style, stroke = currentColor)
 * ------------------------------------------------------------------------ */

const ICON_PATHS = {
  overview: '<path d="M3.5 20.5h17"/><rect x="4.5" y="12" width="3.7" height="7" rx="1.3"/><rect x="10.15" y="6.5" width="3.7" height="12.5" rx="1.3"/><rect x="15.8" y="9.5" width="3.7" height="9.5" rx="1.3"/>',
  users: '<circle cx="9" cy="8.2" r="3.3"/><path d="M2.8 20c.2-3.4 2.9-5.6 6.2-5.6s6 2.2 6.2 5.6"/><path d="M15.8 5.4a3.3 3.3 0 0 1 0 6"/><path d="M18.2 14.8c1.9.7 3 2.4 3.2 4.8"/>',
  user: '<circle cx="12" cy="8" r="3.6"/><path d="M4.5 20.2c.5-3.8 3.5-6.1 7.5-6.1s7 2.3 7.5 6.1"/>',
  list: '<path d="M8.5 6.5h12M8.5 12h12M8.5 17.5h12"/><circle cx="4" cy="6.5" r="1" fill="currentColor" stroke="none"/><circle cx="4" cy="12" r="1" fill="currentColor" stroke="none"/><circle cx="4" cy="17.5" r="1" fill="currentColor" stroke="none"/>',
  key: '<circle cx="8" cy="15.5" r="4"/><path d="m11 12.5 8.2-8.2"/><path d="m16.4 7.1 2.8 2.8"/><path d="m13.4 10.1 2.2 2.2"/>',
  route: '<circle cx="6" cy="19" r="2.4"/><circle cx="18" cy="5" r="2.4"/><path d="M6 16.6V9.8A4.3 4.3 0 0 1 10.3 5.5h5.3"/><path d="M8.4 19h5.9a4.2 4.2 0 0 0 4.2-4.2V7.4"/>',
  shield: '<path d="M12 3.2 4.8 6v5.4c0 4.5 3 7.6 7.2 9.4 4.2-1.8 7.2-4.9 7.2-9.4V6L12 3.2Z"/><path d="m8.9 11.9 2.2 2.2 4-4.2"/>',
  settings: '<path d="M4 6.5h7.5M17 6.5h3M4 12h2.5M11.5 12H20M4 17.5h8.5M18 17.5h2"/><circle cx="14.2" cy="6.5" r="2.3"/><circle cx="8.8" cy="12" r="2.3"/><circle cx="15.2" cy="17.5" r="2.3"/>',
  logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="m16 17 5-5-5-5"/><path d="M21 12H9"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.6-3.6"/>',
  refresh: '<path d="M20 11a8 8 0 0 0-14.5-3.6L4 9"/><path d="M4 4v5h5"/><path d="M4 13a8 8 0 0 0 14.5 3.6L20 15"/><path d="M20 20v-5h-5"/>',
  rotate: '<path d="M3 12a9 9 0 1 0 2.8-6.5L3 8"/><path d="M3 3.5V8h4.5"/>',
  download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/><path d="M12 15V3"/>',
  upload: '<path d="M12 16V4"/><path d="m7.5 8.5 4.5-4.5 4.5 4.5"/><path d="M4 20h16"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  'chevron-down': '<path d="m6 9 6 6 6-6"/>',
  'chevron-up': '<path d="m6 15 6-6 6 6"/>',
  'chevron-right': '<path d="m9 6 6 6-6 6"/>',
  'chevron-left': '<path d="m15 6-6 6 6 6"/>',
  close: '<path d="M6 6l12 12M18 6 6 18"/>',
  edit: '<path d="M12 20h8.5"/><path d="M16.2 3.8a2.1 2.1 0 0 1 3 3L7.2 18.8 3 20l1.2-4.2L16.2 3.8Z"/>',
  trash: '<path d="M3.5 6h17"/><path d="M8.5 6V4.2A1.2 1.2 0 0 1 9.7 3h4.6a1.2 1.2 0 0 1 1.2 1.2V6"/><path d="m18.6 6-.9 13.1a2 2 0 0 1-2 1.9H8.3a2 2 0 0 1-2-1.9L5.4 6"/><path d="M10 10.8v5.7M14 10.8v5.7"/>',
  copy: '<rect x="9" y="9" width="11.5" height="11.5" rx="2.6"/><path d="M5.5 15H4.2A1.7 1.7 0 0 1 2.5 13.3V4.2A1.7 1.7 0 0 1 4.2 2.5h9.1a1.7 1.7 0 0 1 1.7 1.7v1.3"/>',
  check: '<path d="m5 12.6 4.4 4.4L19 7.4"/>',
  'check-circle': '<circle cx="12" cy="12" r="9"/><path d="m8.2 12.3 2.6 2.6 5-5.2"/>',
  alert: '<path d="M10.3 3.9 2.4 17.2A2 2 0 0 0 4.1 20h15.8a2 2 0 0 0 1.7-2.8L13.7 3.9a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4.6"/><circle cx="12" cy="16.7" r=".95" fill="currentColor" stroke="none"/>',
  'alert-circle': '<circle cx="12" cy="12" r="9"/><path d="M12 7.4v5.3"/><circle cx="12" cy="16.4" r=".95" fill="currentColor" stroke="none"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11.2v5"/><circle cx="12" cy="7.9" r=".95" fill="currentColor" stroke="none"/>',
  'trend-up': '<path d="m3 17 6-6 4 4 8-8"/><path d="M15 7h6v6"/>',
  'trend-down': '<path d="m3 7 6 6 4-4 8 8"/><path d="M15 17h6v-6"/>',
  clock: '<circle cx="12" cy="12" r="8.6"/><path d="M12 7.2V12l3.2 1.9"/>',
  zap: '<path d="M13.2 2.5 4.6 13.8h6.1l-1 7.7 8.7-11.4h-6.2l1-7.6Z"/>',
  activity: '<path d="M22 12h-3.6l-3 7.2L9 4.8 6 12H2"/>',
  eye: '<path d="M2.6 12S6.2 5.4 12 5.4 21.4 12 21.4 12 17.8 18.6 12 18.6 2.6 12 2.6 12Z"/><circle cx="12" cy="12" r="3.1"/>',
  'eye-off': '<path d="M10.6 5.6A9.7 9.7 0 0 1 12 5.4c5.8 0 9.4 6.6 9.4 6.6a17.5 17.5 0 0 1-2.5 3.3"/><path d="M6.4 7.4A17 17 0 0 0 2.6 12S6.2 18.6 12 18.6a9.3 9.3 0 0 0 3.6-.7"/><path d="M9.9 9.9a3.1 3.1 0 0 0 4.3 4.3"/><path d="m3.5 3.5 17 17"/>',
  menu: '<path d="M4 7h16M4 12h16M4 17h16"/>',
  external: '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13.5V19a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h5.5"/>',
  'arrow-up-right': '<path d="M7 17 17 7"/><path d="M8.5 7H17v8.5"/>',
  'arrow-right': '<path d="M4.5 12h15"/><path d="m13.5 6 6 6-6 6"/>',
  'arrow-left': '<path d="M19.5 12h-15"/><path d="m10.5 6-6 6 6 6"/>',
  lock: '<rect x="4.5" y="10.5" width="15" height="10" rx="2.6"/><path d="M8 10.5V7.5a4 4 0 0 1 8 0v3"/>',
  play: '<path d="M7.5 4.8 19 12 7.5 19.2V4.8Z"/>',
  filter: '<path d="M3.5 5h17l-6.6 7.7v5.4l-3.8 2v-7.4L3.5 5Z"/>',
  coins: '<circle cx="12" cy="12" r="8.7"/><path d="m8.4 8 3.6 4.2L15.6 8"/><path d="M8.6 12.2h6.8M8.6 14.7h6.8M12 12.2v5.3"/>',
  cpu: '<rect x="5.5" y="5.5" width="13" height="13" rx="3"/><rect x="9.4" y="9.4" width="5.2" height="5.2" rx="1.1"/><path d="M9.5 2.5v3M14.5 2.5v3M9.5 18.5v3M14.5 18.5v3M2.5 9.5h3M2.5 14.5h3M18.5 9.5h3M18.5 14.5h3"/>',
  sparkles: '<path d="M11 3.5 12.8 8l4.5 1.8-4.5 1.8L11 16l-1.8-4.4L4.7 9.8 9.2 8 11 3.5Z"/><path d="m18.5 14 .9 2.1 2.1.9-2.1.9-.9 2.1-.9-2.1-2.1-.9 2.1-.9.9-2.1Z"/>',
  calendar: '<rect x="3.5" y="5" width="17" height="15.5" rx="3"/><path d="M3.5 9.8h17M8 3v4M16 3v4"/>',
  mail: '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="m4 7.5 8 5.5 8-5.5"/>',
  database: '<ellipse cx="12" cy="5.8" rx="7.8" ry="3"/><path d="M4.2 5.8v6.2c0 1.7 3.5 3 7.8 3s7.8-1.3 7.8-3V5.8"/><path d="M4.2 12v6.2c0 1.7 3.5 3 7.8 3s7.8-1.3 7.8-3V12"/>',
  server: '<rect x="3.5" y="4" width="17" height="7" rx="2.2"/><rect x="3.5" y="13" width="17" height="7" rx="2.2"/><path d="M7 7.5h.01M7 16.5h.01"/><path d="M11 7.5h5M11 16.5h5"/>',
  more: '<circle cx="5" cy="12" r="1.4" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none"/><circle cx="19" cy="12" r="1.4" fill="currentColor" stroke="none"/>',
  flag: '<path d="M5.5 21V4"/><path d="M5.5 4.5h11.2l-2.2 3.9 2.2 3.9H5.5"/>',
  power: '<path d="M12 3v9"/><path d="M6.3 6.5a8 8 0 1 0 11.4 0"/>',
  wallet: '<path d="M4 7.5A2.5 2.5 0 0 1 6.5 5h10A2.5 2.5 0 0 1 19 7.5V8h1.5v9.5A2.5 2.5 0 0 1 18 20H6a2.5 2.5 0 0 1-2.5-2.5V7.5Z"/><path d="M20.5 11h-4.2a2.2 2.2 0 0 0 0 4.4h4.2"/>',
  layers: '<path d="m12 3 9 5-9 5-9-5 9-5Z"/><path d="m3.5 12.5 8.5 4.7 8.5-4.7"/><path d="m3.5 16.8 8.5 4.7 8.5-4.7"/>',
  'file-text': '<path d="M14 3H6.5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2V8.5L14 3Z"/><path d="M13.5 3v5.5h5.5M8.5 13h7M8.5 17h5"/>',
  code: '<path d="m8 7-5 5 5 5M16 7l5 5-5 5M13.5 4l-3 16"/>',
  bell: '<path d="M18 8.5a6 6 0 0 0-12 0c0 6-2.5 7-2.5 7h17S18 14.5 18 8.5Z"/><path d="M10 19.5a2.2 2.2 0 0 0 4 0"/>',
};

const ICON_ALIASES = {
  dashboard: 'overview', chart: 'overview', home: 'overview', overview: 'overview',
  employee: 'users', employees: 'users', team: 'users',
  logs: 'list', log: 'list', details: 'list',
  keys: 'key', apikey: 'key', 'api-key': 'key',
  channels: 'route', channel: 'route', router: 'route',
  rules: 'shield', rule: 'shield', mods: 'shield', security: 'shield', 'shield-check': 'shield',
  config: 'settings', sliders: 'settings',
  signout: 'logout', exit: 'logout',
  reload: 'refresh', retry: 'refresh', reset: 'rotate',
  export: 'download', import: 'upload',
  add: 'plus', create: 'plus',
  x: 'close', dismiss: 'close',
  warning: 'alert', warn: 'alert', error: 'alert-circle', danger: 'alert-circle',
  success: 'check-circle', ok: 'check', done: 'check',
  money: 'coins', coin: 'coins', spend: 'coins', cost: 'coins',
  tokens: 'cpu', token: 'cpu', chip: 'cpu', spark: 'sparkles', star: 'sparkles',
  up: 'trend-up', down: 'trend-down', 'arrow-up-right': 'arrow-up-right',
  sort: 'filter', funnel: 'filter', filter: 'filter',
  visible: 'eye', hide: 'eye-off', eyeOff: 'eye-off',
  dots: 'more', ellipsis: 'more', 'more-horizontal': 'more',
  arrow: 'arrow-right', external: 'external', link: 'external',
  calendar: 'calendar', date: 'calendar', mail: 'mail', email: 'mail',
  db: 'database', storage: 'database', memory: 'cpu', server: 'server',
  file: 'file-text', doc: 'file-text', code: 'code', bell: 'bell',
};

/**
 * Build an inline SVG icon string. Safe for innerHTML interpolation.
 * @param {string} name  icon name (aliases accepted)
 * @param {number} [size=18]
 * @param {string} [className]
 * @returns {string}
 */
export function icon(name, size = 18, className = '') {
  const key = ICON_ALIASES[String(name)] || String(name);
  const body = ICON_PATHS[key] || ICON_PATHS.info;
  const px = Number.isFinite(Number(size)) ? Math.max(8, Math.round(Number(size))) : 18;
  const cls = className ? `icon ${escapeHtml(className)}` : 'icon';
  return `<svg class="${cls}" viewBox="0 0 24 24" width="${px}" height="${px}" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${body}</svg>`;
}

/* --------------------------------------------------------------------------
 * 4. Formatters
 * ------------------------------------------------------------------------ */

function toFiniteNumber(value) {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value === 'string' && value.trim() !== '') {
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  }
  return null;
}

function toDate(value) {
  const n = toFiniteNumber(value);
  if (n === null || n <= 0) return null;
  const ms = n > 1e12 ? n : n * 1000;
  const date = new Date(ms);
  return Number.isNaN(date.getTime()) ? null : date;
}

const pad2 = (n) => String(n).padStart(2, '0');

function trimZeros(text) {
  return text.indexOf('.') >= 0 ? text.replace(/\.?0+$/, '') : text;
}

/**
 * Format a CNY amount: 1189.61 → "¥1,189.61". null/undefined/NaN → "—".
 * Negative values are rendered as "-¥1.00".
 */
export function formatMoney(value, digits = 2) {
  const n = toFiniteNumber(value);
  if (n === null) return '—';
  const d = Math.max(0, Math.min(8, Number.isFinite(Number(digits)) ? Number(digits) : 2));
  const sign = n < 0 ? '-' : '';
  const body = Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  return `${sign}¥${body}`;
}

/** Format a plain number with thousands separators (no currency symbol). */
export function formatAmount(value, digits = 2) {
  const n = toFiniteNumber(value);
  if (n === null) return '—';
  const d = Math.max(0, Math.min(8, Number.isFinite(Number(digits)) ? Number(digits) : 2));
  return n.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
}

/** Thousands-separated number. digits defaults to 0. */
export function formatNumber(value, digits = 0) {
  const n = toFiniteNumber(value);
  if (n === null) return '—';
  const d = Math.max(0, Math.min(8, Number.isFinite(Number(digits)) ? Number(digits) : 0));
  return n.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
}

/** Compact number: 15273840290 → "15.27B", 2100000000 → "2.1B". */
export function formatCompact(value, digits = 2) {
  const n = toFiniteNumber(value);
  if (n === null) return '—';
  const abs = Math.abs(n);
  const sign = n < 0 ? '-' : '';
  const d = Math.max(0, Math.min(4, Number.isFinite(Number(digits)) ? Number(digits) : 2));
  if (abs >= 1e12) return sign + trimZeros((abs / 1e12).toFixed(d)) + 'T';
  if (abs >= 1e9) return sign + trimZeros((abs / 1e9).toFixed(d)) + 'B';
  if (abs >= 1e6) return sign + trimZeros((abs / 1e6).toFixed(d)) + 'M';
  if (abs >= 1e3) return sign + trimZeros((abs / 1e3).toFixed(d)) + 'K';
  if (Number.isInteger(n)) return sign + abs.toLocaleString('en-US');
  return sign + trimZeros(abs.toFixed(d));
}

/** Token counter: compact for large values (15.27B), full for small ones. */
export function formatTokens(value, digits = 2) {
  const n = toFiniteNumber(value);
  if (n === null) return '—';
  if (Math.abs(n) < 1000) return formatNumber(n, 0);
  return formatCompact(n, digits);
}

/** Percentage from an already-percent number (98.68 → "98.68%"). null → "—". */
export function formatPercent(value, digits = 1) {
  const n = toFiniteNumber(value);
  if (n === null) return '—';
  const d = Math.max(0, Math.min(4, Number.isFinite(Number(digits)) ? Number(digits) : 1));
  return `${n.toFixed(d)}%`;
}

/** "YYYY-MM-DD HH:mm" (pass {seconds:true} for seconds). Invalid → "—". */
export function formatDateTime(ts, opts = {}) {
  const date = toDate(ts);
  if (!date) return '—';
  const withSeconds = typeof opts === 'object' && opts ? !!opts.seconds : !!opts;
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${pad2(date.getHours())}:${pad2(date.getMinutes())}${withSeconds ? ':' + pad2(date.getSeconds()) : ''}`;
}

/** Smart time: today → HH:mm; this year → MM-DD HH:mm; otherwise → YYYY-MM-DD HH:mm. */
export function formatTime(ts, opts = {}) {
  const date = toDate(ts);
  if (!date) return '—';
  const withSeconds = typeof opts === 'object' && opts ? !!opts.seconds : !!opts;
  const now = new Date();
  const hm = `${pad2(date.getHours())}:${pad2(date.getMinutes())}${withSeconds ? ':' + pad2(date.getSeconds()) : ''}`;
  const sameDay = date.getFullYear() === now.getFullYear() && date.getMonth() === now.getMonth() && date.getDate() === now.getDate();
  if (sameDay) return hm;
  if (date.getFullYear() === now.getFullYear()) return `${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${hm}`;
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${hm}`;
}

/** "HH:mm:ss" for a timestamp (updated-at labels). */
export function formatClock(ts) {
  const date = toDate(ts);
  if (!date) return '—';
  return `${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}`;
}

/** "YYYY-MM-DD" in the browser's local timezone. */
export function formatDateStr(ts) {
  const date = toDate(ts);
  if (!date) return '—';
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
}

/**
 * Relative time for "最近活跃": 刚刚 / N 分钟前 / N 小时前 / N 天前 / date.
 * null, 0, invalid → fallback (default "从未").
 */
export function relativeTime(ts, fallback = '从未') {
  const date = toDate(ts);
  if (!date) return fallback;
  const now = Date.now();
  const diff = Math.max(0, now - date.getTime());
  const seconds = Math.floor(diff / 1000);
  if (seconds < 60) return '刚刚';
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days} 天前`;
  const nowDate = new Date(now);
  if (date.getFullYear() === nowDate.getFullYear()) return `${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
}

/** Budget status metadata shared by dashboard, drawer and admin pages. */
export function budgetStatusMeta(status) {
  switch (String(status || '')) {
    case 'normal': return { key: 'normal', label: '正常', tone: 'success', badgeClass: 'badge-success' };
    case 'warning': return { key: 'warning', label: '接近上限', tone: 'warning', badgeClass: 'badge-warning' };
    case 'over': return { key: 'over', label: '已超限', tone: 'danger', badgeClass: 'badge-danger' };
    case 'no_budget': return { key: 'no_budget', label: '未设预算', tone: 'muted', badgeClass: 'badge-neutral' };
    case 'disabled': return { key: 'disabled', label: '已停用', tone: 'muted', badgeClass: 'badge-neutral' };
    default: return { key: 'unknown', label: '未知', tone: 'muted', badgeClass: 'badge-neutral' };
  }
}

/* --------------------------------------------------------------------------
 * 5. Avatars
 * ------------------------------------------------------------------------ */

// Soft solid tints (background, readable foreground). No gradients.
const AVATAR_TINTS = [
  ['#eaf0ff', '#2c52e8'], // blue
  ['#e9f7f6', '#1f7a77'], // teal
  ['#fff4e5', '#b45309'], // amber
  ['#fdeee9', '#b5472b'], // terracotta
  ['#fbeef3', '#a23a62'], // rose
  ['#eef1f6', '#4b5563'], // slate
  ['#eaf6fb', '#1d6f8e'], // sky
  ['#edf3ec', '#2f6b3a'], // green
  ['#f5f1e8', '#7a5a1e'], // sand
  ['#e8ebfa', '#3949ab'], // indigo
];

function hashString(text) {
  let hash = 5381;
  const str = String(text || '');
  for (let i = 0; i < str.length; i += 1) {
    hash = ((hash << 5) + hash + str.charCodeAt(i)) >>> 0;
  }
  return hash;
}

function avatarTint(name) {
  return AVATAR_TINTS[hashString(String(name || '?')) % AVATAR_TINTS.length];
}

/** Deterministic soft background colour for an avatar. Returns a CSS colour value. */
export function avatarColor(name) {
  return avatarTint(name)[0];
}

/**
 * Pick 1–2 avatar characters:
 *  - CJK names: first two characters ("陈晨" → "陈晨")
 *  - Latin names: initials of first two words ("Ada Lovelace" → "AL"), or first two letters ("root" → "RO")
 */
export function initials(name) {
  const raw = String(name === null || name === undefined ? '' : name).trim().replace(/^@+/, '');
  if (!raw) return '?';
  const cjk = raw.match(/[\u3400-\u9fff\uf900-\ufaff]/g);
  if (cjk && cjk.length) {
    // Prefer the leading CJK characters of the display name (skip ASCII prefixes/suffixes).
    const lead = raw.match(/^[\u3400-\u9fff\uf900-\ufaff]+/);
    const chars = Array.from(lead ? lead[0] : cjk.join(''));
    return chars.slice(0, 2).join('') || '?';
  }
  const words = raw.split(/[\s._-]+/).filter(Boolean);
  if (words.length >= 2) return (Array.from(words[0])[0] + Array.from(words[1])[0]).toUpperCase();
  const chars = Array.from(raw.replace(/[^\p{L}\p{N}]/gu, ''));
  if (!chars.length) return '?';
  return chars.slice(0, 2).join('').toUpperCase();
}

/**
 * Render an avatar as an HTML string.
 * @param {string} name
 * @param {{size?: number, className?: string, title?: string, square?: boolean, ring?: boolean}} [opts]
 */
export function renderAvatar(name, opts = {}) {
  const size = Math.max(16, Number(opts.size) || 36);
  const label = String(name === null || name === undefined || name === '' ? '?' : name);
  const fontSize = Math.max(9, Math.round(size * (Array.from(initials(label)).length > 1 ? 0.34 : 0.4)));
  const classes = ['avatar'];
  if (opts.square) classes.push('square');
  if (opts.ring) classes.push('avatar-ring');
  if (opts.className) classes.push(String(opts.className));
  const title = opts.title ? ` title="${escapeHtml(opts.title)}"` : '';
  const tint = avatarTint(label);
  return `<span class="${escapeHtml(classes.join(' '))}"${title} aria-hidden="true" style="width:${size}px;height:${size}px;font-size:${fontSize}px;background:${tint[0]};color:${tint[1]}">${escapeHtml(initials(label))}</span>`;
}

/* --------------------------------------------------------------------------
 * 6. Global loading bar
 * ------------------------------------------------------------------------ */

let progressDepth = 0;

/** Reference-counted top loading bar (uses #global-progress). */
export function setGlobalLoading(active) {
  if (active) progressDepth += 1;
  else progressDepth = Math.max(0, progressDepth - 1);
  let bar = document.getElementById('global-progress');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'global-progress';
    bar.className = 'global-progress';
    bar.setAttribute('aria-hidden', 'true');
    bar.innerHTML = '<span></span>';
    document.body.appendChild(bar);
  }
  bar.classList.toggle('is-active', progressDepth > 0);
}

/* --------------------------------------------------------------------------
 * 7. Toasts
 * ------------------------------------------------------------------------ */

const TOAST_ICONS = { success: 'check-circle', error: 'alert-circle', warning: 'alert', info: 'info' };
const TOAST_TYPES = new Set(['success', 'error', 'warning', 'info']);

function getToastRoot() {
  let root = document.getElementById('toast-root');
  if (!root) {
    root = document.createElement('div');
    root.id = 'toast-root';
    root.className = 'toast-root';
    root.setAttribute('role', 'region');
    root.setAttribute('aria-label', '通知');
    root.setAttribute('aria-live', 'polite');
    document.body.appendChild(root);
  }
  return root;
}

/**
 * Show a toast. type: 'info' | 'success' | 'error' | 'warning'. Returns a dismiss() function.
 * @param {string} message
 * @param {'info'|'success'|'error'|'warning'} [type='info']
 * @param {{duration?: number, closable?: boolean}} [opts]
 */
export function toast(message, type = 'info', opts = {}) {
  const kind = TOAST_TYPES.has(type) ? type : 'info';
  const text = String(message === null || message === undefined ? '' : message).trim();
  if (!text) return () => {};
  const root = getToastRoot();
  while (root.children.length >= 4) root.firstElementChild.remove();

  const el = document.createElement('div');
  el.className = `toast toast-${kind}`;
  el.setAttribute('role', kind === 'error' ? 'alert' : 'status');
  const closable = opts.closable !== false;
  el.innerHTML = `<span class="toast-icon">${icon(TOAST_ICONS[kind] || 'info', 17)}</span><span class="toast-message"></span>${closable ? `<button type="button" class="toast-close" aria-label="关闭通知">${icon('close', 13)}</button>` : ''}`;
  el.querySelector('.toast-message').textContent = text;
  root.appendChild(el);

  let timer = null;
  let removed = false;
  const dismiss = () => {
    if (removed) return;
    removed = true;
    if (timer) { clearTimeout(timer); timer = null; }
    el.classList.add('is-leaving');
    setTimeout(() => el.remove(), 190);
  };
  const duration = Number.isFinite(Number(opts.duration))
    ? Number(opts.duration)
    : (kind === 'error' ? 5200 : kind === 'warning' ? 4200 : 3200);
  const arm = () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(dismiss, Math.max(800, duration));
  };
  arm();
  el.addEventListener('mouseenter', () => { if (timer) { clearTimeout(timer); timer = null; } });
  el.addEventListener('mouseleave', () => { if (!removed) arm(); });
  el.querySelector('.toast-close')?.addEventListener('click', dismiss);
  return dismiss;
}

/* --------------------------------------------------------------------------
 * 8. Modal system + confirmDialog
 * ------------------------------------------------------------------------ */

const modalStack = [];
let modalSeq = 0;

function getModalRoot() {
  let root = document.getElementById('modal-root');
  if (!root) {
    root = document.createElement('div');
    root.id = 'modal-root';
    document.body.appendChild(root);
  }
  return root;
}

function setModalBodyClass() {
  document.body.classList.toggle('modal-open', modalStack.length > 0);
}

function getFocusable(container) {
  if (!container) return [];
  const nodes = container.querySelectorAll(
    'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), [tabindex]:not([tabindex="-1"])'
  );
  return Array.from(nodes).filter((el) => {
    if (el.hasAttribute('hidden') || el.getAttribute('aria-hidden') === 'true') return false;
    const style = window.getComputedStyle(el);
    return style.visibility !== 'hidden' && style.display !== 'none';
  });
}

function closeModalEntry(entry) {
  if (!entry || entry.closed) return;
  entry.closed = true;
  const index = modalStack.indexOf(entry);
  if (index >= 0) modalStack.splice(index, 1);
  entry.layer.remove();
  setModalBodyClass();
  if (modalStack.length) {
    const nextTop = modalStack[modalStack.length - 1];
    try { nextTop.card.focus({ preventScroll: true }); } catch { /* noop */ }
  } else if (entry.previousActive && entry.previousActive.isConnected && typeof entry.previousActive.focus === 'function') {
    try { entry.previousActive.focus({ preventScroll: true }); } catch { /* noop */ }
  }
  if (typeof entry.onClose === 'function') {
    try { entry.onClose(); } catch (error) { console.error('[MyAPI] modal onClose failed', error); }
  }
}

function onModalKeydown(event) {
  if (!modalStack.length) return;
  const top = modalStack[modalStack.length - 1];
  if (event.key === 'Escape') {
    if (top.closeOnEsc) {
      event.preventDefault();
      event.stopImmediatePropagation();
      closeModalEntry(top);
    }
    return;
  }
  if (event.key === 'Tab') {
    event.stopImmediatePropagation();
    const focusables = getFocusable(top.card);
    if (!focusables.length) {
      event.preventDefault();
      top.card.focus({ preventScroll: true });
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (!top.card.contains(active)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus({ preventScroll: true });
    } else if (event.shiftKey && active === first) {
      event.preventDefault();
      last.focus({ preventScroll: true });
    } else if (!event.shiftKey && active === last) {
      event.preventDefault();
      first.focus({ preventScroll: true });
    }
  }
}

// Capture phase: runs before page-level Escape handlers (drawer, popovers, etc.).
document.addEventListener('keydown', onModalKeydown, true);

function applyModalContent(slot, content) {
  slot.innerHTML = '';
  if (content === null || content === undefined || content === '') return;
  if (content instanceof Node) {
    slot.appendChild(content);
  } else if (Array.isArray(content)) {
    for (const item of content) {
      if (item instanceof Node) slot.appendChild(item);
      else slot.insertAdjacentHTML('beforeend', String(item));
    }
  } else {
    slot.innerHTML = String(content);
  }
}

/**
 * Open a modal dialog. `content` / `footer` may be HTML strings or DOM nodes.
 * Returns a handle: { el, layer, body, close(), setTitle(), setSubtitle(), setContent(), setFooter(), query() }.
 * Overlay click closes only when `dismissible` is true; Esc closes when `closeOnEsc` is true.
 * Buttons with `[data-modal-close]` inside the modal close it.
 *
 * @param {{title?: string, subtitle?: string, content?: string|Node, footer?: string|Node, size?: 'sm'|'md'|'lg'|'xl', dismissible?: boolean, closeOnEsc?: boolean, showClose?: boolean, className?: string, initialFocus?: string|null, onClose?: Function}} [options]
 */
export function openModal(options = {}) {
  const {
    title = '',
    subtitle = '',
    content = '',
    footer = '',
    size = 'md',
    dismissible = true,
    closeOnEsc = true,
    showClose = true,
    className = '',
    initialFocus = null,
    onClose = null,
  } = options;
  const root = getModalRoot();
  const seq = ++modalSeq;
  const titleId = `modal-title-${seq}`;
  const sizeClass = ['sm', 'md', 'lg', 'xl'].includes(size) ? `modal-${size}` : 'modal-md';
  const layer = document.createElement('div');
  layer.className = 'modal-layer';
  layer.dataset.modalLayer = '';
  layer.innerHTML = `
    <div class="modal-backdrop" data-modal-backdrop></div>
    <div class="modal-card ${sizeClass}${className ? ' ' + escapeHtml(className) : ''}" role="dialog" aria-modal="true" aria-labelledby="${titleId}" tabindex="-1">
      <div class="modal-head">
        <div class="modal-heading">
          <h2 class="modal-title" id="${titleId}"></h2>
          <p class="modal-sub" hidden></p>
        </div>
        ${showClose ? `<button type="button" class="icon-btn sm bare modal-close" data-modal-close aria-label="关闭弹窗" title="关闭">${icon('close', 18)}</button>` : ''}
      </div>
      <div class="modal-body"></div>
      <div class="modal-foot" hidden></div>
    </div>`;
  const card = layer.querySelector('.modal-card');
  const titleEl = layer.querySelector('.modal-title');
  const subtitleEl = layer.querySelector('.modal-sub');
  const bodyEl = layer.querySelector('.modal-body');
  const footEl = layer.querySelector('.modal-foot');

  titleEl.textContent = String(title || '');
  if (subtitle) { subtitleEl.textContent = String(subtitle); subtitleEl.hidden = false; }
  applyModalContent(bodyEl, content);
  applyModalContent(footEl, footer);
  footEl.hidden = !footEl.childNodes.length;

  // Do not put the close button as the very first tab stop if the body has fields;
  // initial focus is resolved below. (Button still reachable via Shift+Tab / normal tab order.)

  const entry = {
    layer,
    card,
    dismissible: dismissible !== false,
    closeOnEsc: closeOnEsc !== false,
    closed: false,
    onClose,
    previousActive: document.activeElement,
    seq,
  };

  layer.addEventListener('click', (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    if (target.closest('[data-modal-close]')) {
      event.preventDefault();
      closeModalEntry(entry);
      return;
    }
    if (target.matches('[data-modal-backdrop]') && entry.dismissible) closeModalEntry(entry);
  });

  modalStack.push(entry);
  root.appendChild(layer);
  setModalBodyClass();

  // Initial focus: explicit selector → first form control in body → first focusable → card.
  let target = null;
  if (initialFocus) {
    try { target = card.querySelector(initialFocus); } catch { target = null; }
  }
  if (!target) {
    const bodyFocusable = getFocusable(bodyEl);
    target = bodyFocusable[0] || getFocusable(card)[0] || card;
  }
  if (target && typeof target.focus === 'function') {
    try { target.focus({ preventScroll: true }); } catch { target.focus(); }
  }

  const handle = {
    el: card,
    layer,
    body: bodyEl,
    footer: footEl,
    get isOpen() { return !entry.closed; },
    close() { closeModalEntry(entry); },
    setTitle(text) { titleEl.textContent = String(text === null || text === undefined ? '' : text); },
    setSubtitle(text) {
      const value = String(text === null || text === undefined ? '' : text);
      subtitleEl.textContent = value;
      subtitleEl.hidden = !value;
    },
    setContent(next) { applyModalContent(bodyEl, next); },
    setFooter(next) { applyModalContent(footEl, next); footEl.hidden = !footEl.childNodes.length; },
    query(selector) { return card.querySelector(selector); },
    queryAll(selector) { return Array.from(card.querySelectorAll(selector)); },
  };
  return handle;
}

/** Close the top-most modal (if any). Returns true when a modal was closed. */
export function closeModal() {
  const top = modalStack[modalStack.length - 1];
  if (!top) return false;
  closeModalEntry(top);
  return true;
}

/** Close every open modal. */
export function closeAllModals() {
  let closed = 0;
  while (modalStack.length) {
    closeModalEntry(modalStack[modalStack.length - 1]);
    closed += 1;
  }
  return closed > 0;
}

/** True when at least one modal is open. */
export function isModalOpen() { return modalStack.length > 0; }

/**
 * Confirmation dialog. Resolves true when confirmed, false when cancelled / dismissed.
 * Danger dialogs cannot be dismissed by clicking the backdrop; Esc always cancels.
 * `message` is plain text (newlines become line breaks); it is escaped for you.
 *
 * @param {{title?: string, message?: string, confirmText?: string, cancelText?: string, danger?: boolean, icon?: string}} [options]
 * @returns {Promise<boolean>}
 */
export function confirmDialog(options = {}) {
  const {
    title = '请确认',
    message = '',
    confirmText = '确认',
    cancelText = '取消',
    danger = false,
    icon: iconName = null,
  } = options;
  return new Promise((resolve) => {
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
    };
    const bodyHtml = `<div class="confirm-body">
      <span class="confirm-icon ${danger ? 'is-danger' : ''}">${icon(iconName || (danger ? 'alert' : 'info'), 20)}</span>
      <p class="confirm-message">${escapeHtml(message).replace(/\r?\n/g, '<br>')}</p>
    </div>`;
    const footerHtml = `<button type="button" class="btn btn-outline" data-confirm-cancel>${escapeHtml(cancelText)}</button>
      <button type="button" class="btn ${danger ? 'btn-danger-solid' : 'btn-primary'}" data-confirm-ok>${escapeHtml(confirmText)}</button>`;
    let handle = null;
    handle = openModal({
      title,
      content: bodyHtml,
      footer: footerHtml,
      size: 'sm',
      showClose: false,
      dismissible: !danger,
      closeOnEsc: true,
      initialFocus: danger ? '[data-confirm-cancel]' : '[data-confirm-ok]',
      onClose: () => finish(false),
    });
    handle.el.querySelector('[data-confirm-ok]')?.addEventListener('click', () => {
      finish(true);
      handle.close();
    });
    handle.el.querySelector('[data-confirm-cancel]')?.addEventListener('click', () => {
      finish(false);
      handle.close();
    });
  });
}

/* --------------------------------------------------------------------------
 * 9. File download
 * ------------------------------------------------------------------------ */

function filenameFromDisposition(header) {
  if (!header) return '';
  const star = /filename\*\s*=\s*(?:UTF-8'')?([^;]+)/i.exec(header);
  if (star && star[1]) {
    try { return decodeURIComponent(star[1].trim().replace(/^["']|["']$/g, '')); } catch { /* noop */ }
  }
  const plain = /filename\s*=\s*("([^"]+)"|([^;]+))/i.exec(header);
  if (plain) return String(plain[2] || plain[3] || '').trim();
  return '';
}

/**
 * Download a file via fetch (keeps cookies, surfaces API errors).
 * @param {string} url
 * @param {string} [filename] Optional override; otherwise Content-Disposition is used.
 * @returns {Promise<string>} the file name used
 */
export async function downloadFile(url, filename) {
  let response;
  try {
    response = await fetch(url, {
      method: 'GET',
      credentials: 'same-origin',
      headers: { Accept: 'text/csv, application/octet-stream, application/json' },
    });
  } catch (error) {
    if (error && error.name === 'AbortError') throw error;
    throw new ApiError('下载失败：网络连接异常，请稍后重试', 0, 'network_error');
  }
  if (!response.ok) {
    let payload = null;
    try { payload = await response.json(); } catch { /* not json */ }
    throw new ApiError(errorMessageFromPayload(payload, response.status), response.status, payload && payload.code ? String(payload.code) : '', payload);
  }
  const blob = await response.blob();
  let name = filename || filenameFromDisposition(response.headers.get('content-disposition')) || 'download';
  // Strip path separators from server-provided names.
  name = String(name).replace(/[\\/:*?"<>|]/g, '_') || 'download';
  const objectUrl = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = objectUrl;
  link.download = name;
  link.rel = 'noopener';
  link.style.display = 'none';
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(objectUrl), 5000);
  return name;
}

/* --------------------------------------------------------------------------
 * 10. Shared public surface (kept stable for admin modules)
 * ------------------------------------------------------------------------ */
export const MyAPI = Object.freeze({
  brand: BRAND.name,
  defaultBrand: BRAND.defaultName,
  tagline: BRAND.tagline,
  version: BRAND.version,
  api,
  ApiError,
  buildQuery,
  toast,
  confirmDialog,
  openModal,
  closeModal,
  closeAllModals,
  isModalOpen,
  escapeHtml,
  icon,
  formatMoney,
  formatAmount,
  formatCompact,
  formatTokens,
  formatNumber,
  formatPercent,
  formatDateTime,
  formatTime,
  formatClock,
  formatDateStr,
  relativeTime,
  downloadFile,
  avatarColor,
  initials,
  renderAvatar,
  debounce,
  throttle,
  copyText,
  setGlobalLoading,
  budgetStatusMeta,
});
