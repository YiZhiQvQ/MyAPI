/* ==========================================================================
 * MyAPI · app.js
 * Shell, auth boot, hash router and lazy page loading.
 *
 * Routes: #/overview (default) · #/employees · #/logs · #/tokens
 *         #/models · #/channels · #/mods · #/settings · #/upgrade · #/docs
 * Every page module exports:  export async function render(container, ctx)
 * and optionally:            export function destroy()
 * ctx = { user, route, navigate(hash), refreshShell(), openEmployeeUsage(id) }
 * ========================================================================== */

import {
  api,
  ApiError,
  icon,
  escapeHtml,
  renderAvatar,
  toast,
  setGlobalLoading,
} from './core.js';
import { BRAND } from './brand.js';

/* --------------------------------------------------------------------------
 * Route table
 * ------------------------------------------------------------------------ */
const ROUTES = [
  { key: 'overview', label: '用量总览', icon: 'overview', group: 'monitor', file: './dashboard.js', admin: false },
  { key: 'employees', label: '员工与额度', icon: 'users', group: 'monitor', file: './employees.js', admin: true },
  { key: 'logs', label: '用量明细', icon: 'list', group: 'monitor', file: './logs.js', admin: true },
  { key: 'tokens', label: '令牌', icon: 'key', group: 'config', file: './tokens.js', admin: true },
  { key: 'models', label: '模型管理', icon: 'layers', group: 'config', file: './models.js', admin: true },
  { key: 'channels', label: '渠道', icon: 'route', group: 'config', file: './channels.js', admin: true },
  { key: 'mods', label: '规则中心', icon: 'shield', group: 'config', file: './mods.js', admin: true },
  { key: 'settings', label: '系统设置', icon: 'settings', group: 'config', file: './settings.js', admin: true },
  { key: 'upgrade', label: '系统升级', icon: 'refresh', group: 'config', file: './upgrade.js', admin: true },
  { key: 'docs', label: '使用文档', icon: 'file-text', group: 'help', file: './docs.js', admin: true },
];
const ROUTE_MAP = new Map(ROUTES.map((route) => [route.key, route]));
const NAV_GROUPS = [
  { key: 'monitor', label: '监控' },
  { key: 'config', label: '配置' },
  { key: 'help', label: '帮助' },
];

// Brand/version come from <meta name="myapi-*"> rendered by myapi/branding.py.
// Never hard-code user-facing product names or version numbers in page code.
const APP_VERSION = BRAND.version;
const BRAND_NAME = BRAND.name || BRAND.defaultName || '';
const BRAND_TITLE = [BRAND_NAME, BRAND.tagline].filter(Boolean).join(' ');

// Cache-busting token: index.html loads this file as app.js?v=<asset_version>;
// forward the same token to lazily imported page modules and on-demand CSS so
// a deploy is visible after a normal refresh even behind a CDN that caches
// *.js/*.css by extension (Cloudflare kept the previous release for hours).
const ASSET_VERSION = (() => {
  try { return new URL(import.meta.url).searchParams.get('v') || ''; } catch { return ''; }
})();

function versionedAsset(path, cacheBust = false) {
  const params = [];
  if (ASSET_VERSION) params.push(`v=${encodeURIComponent(ASSET_VERSION)}`);
  if (cacheBust) params.push(`t=${Date.now()}`);
  if (!params.length) return path;
  return `${path}${path.includes('?') ? '&' : '?'}${params.join('&')}`;
}

/* --------------------------------------------------------------------------
 * DOM refs & runtime state
 * ------------------------------------------------------------------------ */
const $ = (id) => document.getElementById(id);
const els = {
  body: document.body,
  page: $('page'),
  sidebar: $('sidebar'),
  sidebarNav: $('sidebar-nav'),
  sidebarFoot: $('sidebar-foot'),
  sidebarScrim: $('sidebar-scrim'),
  menuBtn: $('menu-btn'),
  crumb: $('crumb-current'),
  health: $('topbar-health'),
  healthText: $('topbar-health-text'),
  userWrap: $('user-menu-wrap'),
  userChip: $('user-chip'),
  userName: $('topbar-username'),
  userAvatar: $('topbar-avatar'),
  userMenu: $('user-menu'),
  userMenuHead: $('user-menu-head'),
  logoutBtn: $('topbar-logout'),
};

const state = {
  user: null,
  booted: false,
  routeKey: 'overview',
  routeSeq: 0,
  routeModule: null,
  routeDestroy: null,
  routeProgressVisible: false,
  routeProgressTimer: null,
  healthTimer: null,
  healthLastAt: 0,
  loggingOut: false,
  sidebarOpen: false,
  userMenuOpen: false,
  routeGuard: null,
  lastHash: window.location.hash || '#/overview',
  suppressHash: null,
};

let bootMarkup = '';
let adminCssState = 'idle'; // idle | loading | loaded | missing
let adminCssPromise = null;
const mobileQuery = window.matchMedia('(max-width: 1024px)');

/* --------------------------------------------------------------------------
 * Shell rendering
 * ------------------------------------------------------------------------ */
function renderNav() {
  if (!els.sidebarNav) return;
  const html = NAV_GROUPS.map((group) => {
    const links = ROUTES.filter((route) => route.group === group.key).map((route) => `
      <a class="nav-link" href="#/${route.key}" data-route="${route.key}">
        ${icon(route.icon, 18)}
        <span class="nav-link-text">${escapeHtml(route.label)}</span>
      </a>`).join('');
    return `<div class="nav-group" role="group" aria-label="${escapeHtml(group.label)}">
      <div class="nav-label">${escapeHtml(group.label)}</div>
      ${links}
    </div>`;
  }).join('');
  els.sidebarNav.innerHTML = html;
}

function displayNameOf(user) {
  if (!user) return '—';
  return String(user.display_name || user.name || user.username || '未命名用户');
}
function roleLabelOf(user) {
  if (!user) return '';
  return Number(user.role) >= 100 ? '管理员' : '成员';
}

function renderShellUser() {
  const user = state.user;
  if (!user) return;
  const name = displayNameOf(user);
  const role = roleLabelOf(user);
  if (els.userName) els.userName.textContent = name;
  if (els.userAvatar) els.userAvatar.innerHTML = renderAvatar(name, { size: 28 });
  if (els.userMenuHead) {
    els.userMenuHead.innerHTML = `
      ${renderAvatar(name, { size: 36, ring: true })}
      <div class="user-menu-head-info">
        <div class="user-menu-head-name">${escapeHtml(name)}</div>
        <div class="user-menu-head-sub">@${escapeHtml(user.username || '')} · ${escapeHtml(role)}</div>
      </div>`;
  }
  if (els.sidebarFoot) {
    els.sidebarFoot.innerHTML = `
      <div class="sidebar-user">
        ${renderAvatar(name, { size: 32 })}
        <div class="sidebar-user-info">
          <div class="sidebar-user-name">${escapeHtml(name)}</div>
          <div class="sidebar-user-role">@${escapeHtml(user.username || '')} · ${escapeHtml(role)}</div>
        </div>
        <button type="button" class="sidebar-logout" data-action="logout" aria-label="退出登录" title="退出登录">${icon('logout', 16)}</button>
      </div>
      <div class="sidebar-version">${escapeHtml(BRAND_NAME)}${APP_VERSION ? ` v${escapeHtml(APP_VERSION)}` : ''}</div>`;
  }
  if (els.userChip) els.userChip.setAttribute('aria-label', `账户菜单：${name}（${role}）`);
}

function updateRouteChrome(key) {
  const route = ROUTE_MAP.get(key) || ROUTES[0];
  document.title = [route.label, BRAND_NAME].filter(Boolean).join(' · ');
  if (els.crumb) els.crumb.textContent = route.label;
  if (els.sidebarNav) {
    els.sidebarNav.querySelectorAll('.nav-link').forEach((link) => {
      const active = link.dataset.route === key;
      link.classList.toggle('is-active', active);
      if (active) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });
  }
}

/* --------------------------------------------------------------------------
 * Health pill (topbar)
 * ------------------------------------------------------------------------ */
function setHealthPill(kind, text) {
  if (!els.health) return;
  els.health.classList.remove('is-ok', 'is-warn', 'is-down', 'is-unknown');
  els.health.classList.add(`is-${kind}`);
  if (els.healthText) els.healthText.textContent = text;
  els.health.setAttribute('aria-label', `服务状态：${text}；点击查看系统状态`);
  els.health.title = `服务状态：${text} · 点击查看系统状态`;
}

async function refreshHealth() {
  try {
    const health = await api('/api/health', { skipAuthRedirect: true });
    state.healthLastAt = Date.now();
    if (!health || typeof health !== 'object') throw new Error('bad health payload');
    const dbOk = !health.db || health.db.ok !== false;
    const healthy = health.status === 'ok' && dbOk;
    const degraded = healthy && (
      (health.channels && Number(health.channels.auto_banned) > 0) ||
      (health.scheduler && health.scheduler.running === false) ||
      (health.mods && Number(health.mods.errors) > 0)
    );
    if (!healthy) setHealthPill('down', '服务异常');
    else if (degraded) setHealthPill('warn', '需关注');
    else setHealthPill('ok', '运行正常');
    return health;
  } catch (error) {
    if (error instanceof ApiError && (error.status === 401 || error.status === 403)) return null;
    state.healthLastAt = Date.now();
    setHealthPill('unknown', '状态未知');
    return null;
  }
}

function startHealthPolling() {
  stopHealthPolling();
  state.healthTimer = setInterval(() => {
    if (document.visibilityState === 'visible') refreshHealth();
  }, 45000);
}
function stopHealthPolling() {
  if (state.healthTimer) { clearInterval(state.healthTimer); state.healthTimer = null; }
}

/* --------------------------------------------------------------------------
 * Sidebar drawer (mobile)
 * ------------------------------------------------------------------------ */
function isMobile() { return mobileQuery.matches; }

function openSidebar() {
  if (!els.sidebar) return;
  state.sidebarOpen = true;
  els.body.classList.add('sidebar-open', 'no-scroll');
  if (els.menuBtn) els.menuBtn.setAttribute('aria-expanded', 'true');
  if ('inert' in HTMLElement.prototype && els.sidebar) els.sidebar.inert = false;
  closeUserMenu();
  const first = els.sidebar.querySelector('.nav-link.is-active') || els.sidebar.querySelector('.nav-link');
  if (first) {
    // Wait for the slide-in to be visible enough for focus.
    setTimeout(() => { if (state.sidebarOpen) { try { first.focus({ preventScroll: true }); } catch { /* noop */ } } }, 60);
  }
}

function closeSidebar(restoreFocus = false) {
  if (!state.sidebarOpen) return;
  state.sidebarOpen = false;
  els.body.classList.remove('sidebar-open', 'no-scroll');
  if (els.menuBtn) els.menuBtn.setAttribute('aria-expanded', 'false');
  if ('inert' in HTMLElement.prototype && els.sidebar && isMobile()) els.sidebar.inert = true;
  if (restoreFocus && isMobile() && els.menuBtn) {
    try { els.menuBtn.focus({ preventScroll: true }); } catch { /* noop */ }
  }
}

function syncSidebarForViewport() {
  if (!els.sidebar) return;
  if (isMobile()) {
    if (!state.sidebarOpen && 'inert' in HTMLElement.prototype) els.sidebar.inert = true;
  } else {
    state.sidebarOpen = false;
    els.body.classList.remove('sidebar-open');
    if (els.menuBtn) els.menuBtn.setAttribute('aria-expanded', 'false');
    if ('inert' in HTMLElement.prototype) els.sidebar.inert = false;
    // Only drop the scroll lock if a modal/drawer is not holding it.
    if (!document.body.classList.contains('modal-open') && !document.getElementById('drawer-root')?.children.length) {
      els.body.classList.remove('no-scroll');
    }
  }
}

/* --------------------------------------------------------------------------
 * User menu
 * ------------------------------------------------------------------------ */
function openUserMenu() {
  if (!els.userMenu || state.userMenuOpen) return;
  state.userMenuOpen = true;
  els.userMenu.hidden = false;
  if (els.userChip) els.userChip.setAttribute('aria-expanded', 'true');
  const first = els.userMenu.querySelector('[role="menuitem"]');
  if (first) setTimeout(() => { if (state.userMenuOpen) { try { first.focus({ preventScroll: true }); } catch { /* noop */ } } }, 20);
}
function closeUserMenu(restoreFocus = false) {
  if (!state.userMenuOpen || !els.userMenu) return;
  state.userMenuOpen = false;
  els.userMenu.hidden = true;
  if (els.userChip) {
    els.userChip.setAttribute('aria-expanded', 'false');
    if (restoreFocus) { try { els.userChip.focus({ preventScroll: true }); } catch { /* noop */ } }
  }
}

/* --------------------------------------------------------------------------
 * Logout
 * ------------------------------------------------------------------------ */
async function doLogout() {
  if (state.loggingOut) return;
  state.loggingOut = true;
  closeUserMenu();
  closeSidebar(false);
  if (els.logoutBtn) els.logoutBtn.disabled = true;
  try {
    await api('/api/auth/logout', { method: 'POST', body: {}, skipAuthRedirect: true });
  } catch { /* even if the call fails, leave the shell */ }
  window.location.replace('/login');
}

/* --------------------------------------------------------------------------
 * Admin CSS (optional, loaded on demand — never blocks the page)
 * ------------------------------------------------------------------------ */
async function ensureAdminCss(force = false) {
  if (adminCssState === 'loaded') return true;
  if (force) adminCssState = 'idle';
  if (adminCssState === 'loading' && adminCssPromise) return adminCssPromise;
  adminCssState = 'loading';
  adminCssPromise = (async () => {
    try {
      const cssUrl = versionedAsset('/static/css/admin.css', force);
      let res = await fetch(cssUrl, { method: 'HEAD', credentials: 'same-origin', cache: 'no-store' });
      if (!res.ok && res.status === 405) {
        res = await fetch(cssUrl, { method: 'GET', credentials: 'same-origin', cache: 'no-store' });
      }
      if (!res.ok) {
        adminCssState = 'missing';
        return false;
      }
      await new Promise((resolve) => {
        const link = document.createElement('link');
        link.id = 'admin-css';
        link.rel = 'stylesheet';
        link.href = cssUrl;
        let done = false;
        const finish = () => { if (!done) { done = true; resolve(); } };
        link.addEventListener('load', finish, { once: true });
        link.addEventListener('error', finish, { once: true });
        document.head.appendChild(link);
        setTimeout(finish, 1500);
      });
      adminCssState = 'loaded';
      return true;
    } catch {
      adminCssState = 'missing';
      return false;
    } finally {
      adminCssPromise = null;
    }
  })();
  return adminCssPromise;
}

/* --------------------------------------------------------------------------
 * Router
 * ------------------------------------------------------------------------ */
function readRouteKey() {
  const raw = window.location.hash.replace(/^#\/?/, '').split('?')[0].trim();
  if (!raw) return 'overview';
  return ROUTE_MAP.has(raw) ? raw : null;
}

function navigate(hash) {
  const target = String(hash || '').startsWith('#') ? String(hash) : `#/${String(hash || '').replace(/^\/+/, '')}`;
  if (window.location.hash === target) {
    // Same route: re-run the loader so pages can refresh themselves.
    if (state.booted) loadRoute();
    else window.location.hash = target;
    return;
  }
  window.location.hash = target;
}

function beginRouteProgress() {
  endRouteProgress();
  state.routeProgressTimer = setTimeout(() => {
    state.routeProgressVisible = true;
    setGlobalLoading(true);
  }, 110);
}
function endRouteProgress() {
  if (state.routeProgressTimer) { clearTimeout(state.routeProgressTimer); state.routeProgressTimer = null; }
  if (state.routeProgressVisible) {
    state.routeProgressVisible = false;
    setGlobalLoading(false);
  }
}

function makeContext(routeKey) {
  return {
    user: state.user,
    route: routeKey,
    navigate,
    refreshShell,
    openEmployeeUsage,
    setRouteGuard(fn) {
      state.routeGuard = typeof fn === 'function' ? fn : null;
    },
  };
}

async function refreshShell() {
  try {
    const data = await api('/api/auth/me', { skipAuthRedirect: true });
    if (data && data.user) {
      state.user = data.user;
      renderShellUser();
    }
  } catch (error) {
    if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
      window.location.replace('/login');
      return null;
    }
  }
  await refreshHealth();
  return state.user;
}

async function openEmployeeUsage(id) {
  if (id === undefined || id === null || id === '') return;
  try {
    const mod = await import(versionedAsset('./dashboard.js'));
    if (typeof mod.openEmployeeDrawer === 'function') mod.openEmployeeDrawer(Number(id));
  } catch (error) {
    toast('无法打开员工用量详情，请稍后重试', 'error');
  }
}

function bindRouteErrorActions(root, routeKey, bust) {
  root.querySelectorAll('[data-route-retry]').forEach((btn) => {
    btn.addEventListener('click', () => loadRoute({ bust: true }));
  });
  root.querySelectorAll('[data-route-home]').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (routeKey === 'overview') loadRoute();
      else navigate('#/overview');
    });
  });
}

function renderRouteError(routeKey, error, isImportError) {
  const route = ROUTE_MAP.get(routeKey) || ROUTES[0];
  const fileName = route.file.replace('./', '');
  const errorText = error && error.message ? String(error.message) : '未知错误';
  const title = isImportError ? '页面模块尚未就绪' : '页面加载失败';
  const desc = isImportError
    ? `「${route.label}」所用的页面模块（${fileName}）尚未提供或加载失败；请确认静态资源已完整部署后重试`
    : `「${route.label}」在渲染时遇到问题；你可以重试，或先返回用量总览`;
  const mount = document.createElement('div');
  mount.className = 'page route-error-page';
  mount.innerHTML = `
    <div class="card state is-error route-error">
      <span class="state-icon">${icon(isImportError ? 'sparkles' : 'alert', 22)}</span>
      <div class="state-title">${escapeHtml(title)}</div>
      <p class="state-desc">${escapeHtml(desc)}</p>
      <details class="route-error-detail">
        <summary>技术信息</summary>
        <code>${escapeHtml(errorText)}</code>
      </details>
      <div class="state-actions">
        <button type="button" class="btn btn-primary btn-sm" data-route-retry>${icon('refresh', 15)}重新加载</button>
        <button type="button" class="btn btn-outline btn-sm" data-route-home>${routeKey === 'overview' ? '刷新总览' : '返回用量总览'}</button>
      </div>
    </div>`;
  bindRouteErrorActions(mount, routeKey, true);
  return mount;
}

async function loadRoute({ bust = false } = {}) {
  if (!els.page) return;
  const seq = ++state.routeSeq;
  let key = readRouteKey();
  if (!key) {
    key = 'overview';
    try { history.replaceState(null, '', '#/overview'); } catch { /* noop */ }
  }
  state.routeKey = key;
  state.lastHash = window.location.hash || '#/overview';
  const route = ROUTE_MAP.get(key) || ROUTES[0];

  // Tear down the previous page first.
  const prevDestroy = state.routeDestroy;
  state.routeDestroy = null;
  state.routeModule = null;
  if (prevDestroy) {
    try { prevDestroy(); } catch (error) { console.error('[MyAPI] page destroy failed:', error); }
  }
  closeUserMenu();
  closeSidebar(false);
  document.dispatchEvent(new CustomEvent('myapi:routechange', { detail: { route: key } }));

  updateRouteChrome(key);
  beginRouteProgress();

  let module = null;
  if (route.admin) {
    try { await ensureAdminCss(bust); } catch { /* optional stylesheet */ }
  }
  if (seq !== state.routeSeq) return;

  try {
    const specifier = versionedAsset(route.file, bust);
    module = await import(specifier);
  } catch (error) {
    if (seq !== state.routeSeq) return;
    endRouteProgress();
    console.error(`[MyAPI] failed to load page module "${route.file}":`, error);
    els.page.replaceChildren(renderRouteError(key, error, true));
    return;
  }
  if (seq !== state.routeSeq) return;

  if (!module || typeof module.render !== 'function') {
    endRouteProgress();
    els.page.replaceChildren(renderRouteError(key, new Error(`${route.file} 未导出 render(container, ctx)`), true));
    return;
  }

  const mount = document.createElement('div');
  mount.className = 'page';
  els.page.replaceChildren(mount);
  try { window.scrollTo({ top: 0, left: 0, behavior: 'auto' }); } catch { /* noop */ }

  try {
    await module.render(mount, makeContext(key));
  } catch (error) {
    if (seq !== state.routeSeq) {
      try { module.destroy?.(); } catch { /* noop */ }
      return;
    }
    endRouteProgress();
    console.error(`[MyAPI] page "${key}" render failed:`, error);
    try { module.destroy?.(); } catch { /* noop */ }
    els.page.replaceChildren(renderRouteError(key, error, false));
    return;
  }

  if (seq !== state.routeSeq) {
    try { module.destroy?.(); } catch { /* noop */ }
    return;
  }

  state.routeModule = module;
  state.routeDestroy = typeof module.destroy === 'function' ? module.destroy.bind(module) : null;
  endRouteProgress();
}

/* --------------------------------------------------------------------------
 * Boot & error screen
 * ------------------------------------------------------------------------ */
function renderBootError(title, message, { showLogin = false } = {}) {
  els.body.classList.remove('is-booting', 'sidebar-open');
  state.sidebarOpen = false;
  if (els.page) {
    els.page.innerHTML = `
      <div class="boot-error state is-error" role="alert">
        <span class="state-icon">${icon('alert', 22)}</span>
        <div class="state-title">${escapeHtml(title)}</div>
        <p class="state-desc">${escapeHtml(message)}</p>
        <div class="state-actions">
          <button type="button" class="btn btn-primary btn-sm" data-boot-retry>${icon('refresh', 15)}重新连接</button>
          ${showLogin ? `<a class="btn btn-outline btn-sm" href="/login">前往登录页</a>` : ''}
        </div>
      </div>`;
    els.page.querySelector('[data-boot-retry]')?.addEventListener('click', () => {
      els.body.classList.add('is-booting');
      els.page.innerHTML = bootMarkup;
      boot();
    });
  }
}

async function boot() {
  if (!state.booted) els.body.classList.add('is-booting');
  let me = null;
  try {
    me = await api('/api/auth/me', { skipAuthRedirect: true });
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      window.location.replace('/login');
      return;
    }
    if (error instanceof ApiError && error.status === 403) {
      renderBootError('当前账号没有管理权限', `请使用管理员账号登录${BRAND_TITLE ? ' ' + BRAND_TITLE : ''}`, { showLogin: true });
      return;
    }
    renderBootError(
      `无法连接${BRAND_NAME ? ' ' + BRAND_NAME : ''} 服务`,
      error instanceof ApiError ? error.message : '连接服务时出现问题，请确认服务已启动后重试',
      { showLogin: false }
    );
    return;
  }
  const user = me && me.user ? me.user : (me && me.id ? me : null);
  if (!user) {
    window.location.replace('/login');
    return;
  }
  state.user = user;
  state.booted = true;
  renderShellUser();
  syncSidebarForViewport();
  els.body.classList.remove('is-booting');
  startHealthPolling();
  refreshHealth();
  await loadRoute();
}

/* --------------------------------------------------------------------------
 * Global shell event bindings (run once)
 * ------------------------------------------------------------------------ */
function bindShell() {
  if (els.menuBtn) {
    els.menuBtn.addEventListener('click', () => {
      if (state.sidebarOpen) closeSidebar(true);
      else openSidebar();
    });
  }
  if (els.sidebarScrim) {
    els.sidebarScrim.addEventListener('click', () => closeSidebar(true));
  }
  if (els.sidebarNav) {
    els.sidebarNav.addEventListener('click', (event) => {
      const link = event.target instanceof Element ? event.target.closest('.nav-link') : null;
      if (!link) return;
      if (isMobile() && state.sidebarOpen) closeSidebar(false);
      closeUserMenu();
    });
  }
  if (els.sidebarFoot) {
    els.sidebarFoot.addEventListener('click', (event) => {
      const btn = event.target instanceof Element ? event.target.closest('[data-action="logout"]') : null;
      if (btn) { event.preventDefault(); doLogout(); }
    });
  }
  if (els.userChip) {
    els.userChip.addEventListener('click', () => {
      if (state.userMenuOpen) closeUserMenu();
      else openUserMenu();
    });
  }
  if (els.logoutBtn) els.logoutBtn.addEventListener('click', doLogout);

  if (els.userMenu) {
    els.userMenu.addEventListener('keydown', (event) => {
      const items = Array.from(els.userMenu.querySelectorAll('[role="menuitem"]:not([disabled])'));
      if (!items.length) return;
      const current = items.indexOf(document.activeElement);
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        items[(current + 1 + items.length) % items.length].focus();
      } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        items[(current - 1 + items.length) % items.length].focus();
      } else if (event.key === 'Home') {
        event.preventDefault();
        items[0].focus();
      } else if (event.key === 'End') {
        event.preventDefault();
        items[items.length - 1].focus();
      } else if (event.key === 'Tab') {
        closeUserMenu();
      }
    });
  }

  document.addEventListener('pointerdown', (event) => {
    if (!state.userMenuOpen) return;
    if (els.userWrap && event.target instanceof Node && !els.userWrap.contains(event.target)) closeUserMenu();
  });

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      if (state.userMenuOpen) {
        event.preventDefault();
        closeUserMenu(true);
        return;
      }
      if (state.sidebarOpen) {
        event.preventDefault();
        closeSidebar(true);
      }
    }
    if (event.key === 'ArrowDown' && document.activeElement === els.userChip && !state.userMenuOpen) {
      event.preventDefault();
      openUserMenu();
    }
  });

  window.addEventListener('hashchange', async () => {
    if (!state.booted) return;
    const target = window.location.hash;
    // A cancelled guard restores the previous hash; ignore that synthetic event.
    if (state.suppressHash) {
      const expected = state.suppressHash;
      state.suppressHash = null;
      if (target === expected) return;
    }
    if (state.routeGuard && target !== state.lastHash) {
      let allowed = false;
      try {
        allowed = !!(await state.routeGuard(target));
      } catch (error) {
        console.error('[MyAPI] route guard failed:', error);
        allowed = false;
      }
      if (!allowed) {
        if (window.location.hash !== state.lastHash) {
          state.suppressHash = state.lastHash;
          window.location.hash = state.lastHash;
        }
        return;
      }
    }
    state.lastHash = target;
    loadRoute();
  });

  const onViewportChange = () => syncSidebarForViewport();
  if (typeof mobileQuery.addEventListener === 'function') mobileQuery.addEventListener('change', onViewportChange);
  else if (typeof mobileQuery.addListener === 'function') mobileQuery.addListener(onViewportChange);

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && state.booted) {
      if (Date.now() - state.healthLastAt > 20000) refreshHealth();
    }
  });

  window.addEventListener('pagehide', () => {
    stopHealthPolling();
  });

  // Aborted navigations (route changes / drawer races) are expected; never let them surface as unhandled errors.
  window.addEventListener('unhandledrejection', (event) => {
    const reason = event.reason;
    if (reason && (reason.name === 'AbortError' || reason.code === 20)) event.preventDefault();
  });
}

function init() {
  bootMarkup = els.page ? els.page.innerHTML : '';
  renderNav();
  bindShell();
  // Expose a small shell bridge for admin modules that prefer events/globals over ctx.
  try {
    window.MyAPI = Object.freeze({
      brand: BRAND_NAME,
      defaultBrand: BRAND.defaultName,
      tagline: BRAND.tagline,
      version: APP_VERSION,
      navigate,
      refreshShell,
      openEmployeeUsage,
      openEmployeeDrawer: openEmployeeUsage,
      getUser: () => state.user,
    });
  } catch { /* noop */ }
  boot();
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true });
else init();
