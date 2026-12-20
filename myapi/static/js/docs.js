/* ==========================================================================
 * MyAPI Admin · docs.js
 * 使用文档：从 GET /api/admin/docs 读取 docs/USER_GUIDE.md 的安全渲染结果，
 * 提供目录导航、全文搜索、打印 / 导出 PDF、移动端目录、空错态与重试。
 * 品牌/版本来自接口（单一来源 myapi/branding.py）；本模块不硬编码产品名/版本。
 * Pure ES module — imports shared runtime helpers from ./core.js.
 * ========================================================================== */

import {
  api,
  ApiError,
  icon,
  escapeHtml,
} from './core.js';
import { BRAND } from './brand.js';

let root = null;
let ctxRef = null;
let alive = false;
let state = null;
let scrollHandler = null;
let searchTimer = null;
const searchInput = { el: null };

const $ = (sel, el = root) => (el ? el.querySelector(sel) : null);
const esc = (v) => escapeHtml(v === null || v === undefined ? '' : v);

function formatDate(epoch) {
  const n = Number(epoch);
  if (!Number.isFinite(n) || n <= 0) return '';
  try {
    const d = new Date(n * 1000);
    const p = (x) => String(x).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  } catch {
    return '';
  }
}

/* --------------------------------------------------------------------------
 * Lifecycle
 * ------------------------------------------------------------------------ */

export async function render(container, ctx) {
  root = container;
  ctxRef = ctx || null;
  alive = true;
  state = {
    loading: true,
    error: null,
    data: null,
    query: '',
    activeId: '',
    expanded: null,
  };
  paintShell();
  bindRootOnce();
  await load();
}

export function destroy() {
  alive = false;
  if (scrollHandler) {
    window.removeEventListener('scroll', scrollHandler);
    scrollHandler = null;
  }
  if (searchTimer) {
    clearTimeout(searchTimer);
    searchTimer = null;
  }
  searchInput.el = null;
  root = null;
  ctxRef = null;
  state = null;
}

async function load() {
  if (!alive || !state) return;
  state.loading = true;
  state.error = null;
  renderBody();
  try {
    const data = await api('/api/admin/docs', { skipAuthRedirect: false });
    if (!alive || !state) return;
    if (!data || !Array.isArray(data.sections)) throw new ApiError('文档数据格式异常', 500, 'docs_bad_payload');
    state.data = data;
    state.loading = false;
    state.error = null;
    state.activeId = (data.sections[0] && data.sections[0].id) || '';
    paintShellData();
    renderBody();
    bindScrollSpy();
  } catch (error) {
    if (!alive || !state) return;
    state.loading = false;
    state.error = error;
    if (error instanceof ApiError && error.status === 401) return;
    renderBody();
  }
}

/* --------------------------------------------------------------------------
 * Shell / hero
 * ------------------------------------------------------------------------ */

function shellHtml() {
  return `
    <div class="docs-page">
      <header class="docs-hero adm-panel">
        <div class="docs-hero-main">
          <div class="docs-eyebrow">${icon('file-text', 14)}<span>帮助中心 · 正式文档</span></div>
          <h1 class="docs-title">使用文档</h1>
          <p class="docs-lead" id="docs-lead">面向管理员与日常运营人员的操作手册。</p>
          <div class="docs-meta" id="docs-meta"></div>
        </div>
        <div class="docs-hero-actions">
          <button type="button" class="btn btn-outline btn-sm" data-docs-action="refresh" title="重新加载文档">${icon('refresh', 15)}<span>刷新文档</span></button>
          <button type="button" class="btn btn-primary btn-sm" data-docs-action="print" title="打印或另存为 PDF">${icon('file-text', 15)}<span>打印 / 导出 PDF</span></button>
        </div>
      </header>
      <div id="docs-body" aria-live="polite"></div>
    </div>`;
}

function paintShell() {
  if (!root) return;
  root.innerHTML = shellHtml();
  const body = $('.docs-page');
  if (body) body.classList.add('docs-ready');
}

function paintShellData() {
  if (!alive || !state || !state.data) return;
  const d = state.data;
  const brand = d.brand || BRAND.name || BRAND.defaultName || '';
  const version = d.version || BRAND.version || '';
  const title = d.title || `${brand} 使用文档`;
  const lead = $('.docs-lead');
  if (lead) {
    const parts = [];
    if (brand) parts.push(`${brand} ${d.tagline || BRAND.tagline || ''}`.trim());
    if (version) parts.push(`v${version}`);
    lead.textContent = `${parts.join(' · ')} — 面向管理员与日常运营人员的正式操作手册，覆盖预算、趋势、规则、升级与排障。`;
  }
  const meta = $('#docs-meta');
  if (meta) {
    const item = (label, value, iconName) => (value ? `<span class="docs-meta-item">${icon(iconName || 'info', 13)}<span>${esc(label)}</span><strong>${esc(value)}</strong></span>` : '');
    const updated = formatDate(d.updated_at);
    const chip = [
      item('适用版本', version ? `v${version}` : '', 'shield'),
      item('更新日期', updated, 'clock'),
      item('章节', `${(d.sections || []).length} 节`, 'list'),
      item('文档来源', d.filename || 'docs/USER_GUIDE.md', 'file-text'),
    ].join('');
    meta.innerHTML = chip;
  }
  const topDoc = document.querySelector('.page-wrap');
  if (topDoc) topDoc.setAttribute('data-docs-brand', brand);
}

/* --------------------------------------------------------------------------
 * Body: loading / error / content
 * ------------------------------------------------------------------------ */

function skeletonHtml() {
  return `<div class="docs-layout docs-loading" aria-busy="true">
    <aside class="docs-toc adm-panel docs-skel-toc">${Array.from({ length: 6 }, (_, i) => `<span class="skeleton skeleton-text" style="width:${60 + (i % 3) * 12}%"></span>`).join('')}</aside>
    <div class="docs-content adm-panel">
      <span class="skeleton skeleton-text" style="width:38%;height:28px"></span>
      <span class="skeleton skeleton-text" style="width:92%;margin-top:14px"></span>
      <span class="skeleton skeleton-text" style="width:86%;margin-top:8px"></span>
      <span class="skeleton skeleton-text" style="width:70%;margin-top:8px"></span>
      ${Array.from({ length: 3 }, () => `<div class="docs-skel-block"><span class="skeleton skeleton-text" style="width:32%"></span><span class="skeleton skeleton-text" style="width:94%;margin-top:10px"></span><span class="skeleton skeleton-text" style="width:78%;margin-top:6px"></span></div>`).join('')}
    </div>
  </div>`;
}

function errorHtml(error) {
  const err = error || {};
  const status = Number(err.status) || 0;
  let title = '使用文档加载失败';
  let desc = err.message || '读取使用文档时出现问题，请稍后重试。';
  if (status === 404) {
    title = '使用文档尚未部署';
    desc = err.message || '缺少 docs/USER_GUIDE.md。请使用完整发布包重新部署后重试。';
  } else if (status === 403) {
    title = '无权查看使用文档';
    desc = err.message || '请使用管理员账号登录后查看。';
  } else if (status === 0) {
    title = '无法连接服务';
    desc = err.message || '网络连接失败，请检查网络或服务状态后重试。';
  }
  return `<div class="card state is-error docs-error">
    <span class="state-icon">${icon('file-text', 22)}</span>
    <div class="state-title">${esc(title)}</div>
    <p class="state-desc">${esc(desc)}</p>
    <div class="state-actions">
      <button type="button" class="btn btn-primary btn-sm" data-docs-action="refresh">${icon('refresh', 15)}<span>重新加载</span></button>
    </div>
  </div>`;
}

function contentHtml() {
  const d = state.data;
  const sections = d.sections || [];
  if (!sections.length) {
    return `<div class="card state docs-empty"><span class="state-icon">${icon('file-text', 22)}</span><div class="state-title">文档暂无内容</div><p class="state-desc">docs/USER_GUIDE.md 中没有可显示的章节。</p></div>`;
  }
  const toc = sections.map((s) => `
    <a class="docs-toc-link" href="javascript:void(0)" data-doc-target="${esc(s.id)}" data-doc-section="${esc(s.id)}">
      <span class="docs-toc-num">${String(s.number || '').padStart(2, '0')}</span>
      <span class="docs-toc-text">${esc(s.title)}</span>
    </a>`).join('');
  const mobileOptions = sections.map((s) => `<option value="${esc(s.id)}">${esc(String(s.number || '').padStart(2, '0'))} ${esc(s.title)}</option>`).join('');
  const intro = d.intro_html ? `<div class="docs-intro">${d.intro_html}</div>` : '';
  const body = sections.map((s) => `
    <section class="docs-section" id="${esc(s.id)}" data-doc-id="${esc(s.id)}">
      <h2 class="docs-h2"><span class="docs-h2-num">${String(s.number || '').padStart(2, '0')}</span><span>${esc(s.title)}</span></h2>
      <div class="docs-section-body">${s.html || ''}</div>
    </section>`).join('');
  const brand = d.brand || BRAND.name || '';
  const version = d.version || BRAND.version || '';
  return `
    <div class="docs-layout">
      <aside class="docs-toc adm-panel" aria-label="文档目录">
        <div class="docs-toc-head">${icon('list', 15)}<span>目录</span><span class="docs-toc-count">${sections.length}</span></div>
        <nav class="docs-toc-list" id="docs-toc-list">${toc}</nav>
        <div class="docs-toc-foot">
          <span>${esc(brand)}${version ? ` v${esc(version)}` : ''}</span>
          <span>按章节顺序阅读或使用搜索</span>
        </div>
      </aside>
      <div class="docs-main">
        <div class="docs-toolbar adm-panel">
          <div class="docs-mobile-toc">
            <label class="docs-mobile-toc-label" for="docs-mobile-select">${icon('list', 14)}<span>跳转到章节</span></label>
            <select id="docs-mobile-select" class="select input input-sm">${mobileOptions}</select>
          </div>
          <div class="docs-search">
            <span class="docs-search-ico" aria-hidden="true">${icon('search', 16)}</span>
            <input id="docs-search-input" class="input input-sm docs-search-input" type="search" placeholder="搜索文档标题或内容，例如：每日预算、回滚、小时" autocomplete="off" spellcheck="false" aria-label="搜索使用文档" maxlength="80">
            <button type="button" class="docs-search-clear" data-docs-action="clear-search" aria-label="清除搜索" title="清除搜索" hidden>${icon('close', 14)}</button>
          </div>
          <span class="docs-search-count" id="docs-search-count" role="status"></span>
          <button type="button" class="btn btn-ghost btn-sm docs-top-btn" data-docs-action="top" title="回到顶部">${icon('arrow-up-right', 14)}<span>回到顶部</span></button>
        </div>
        <div class="docs-search-empty" id="docs-search-empty" hidden>
          <div class="docs-search-empty-title">没有匹配「<span id="docs-search-empty-q"></span>」的章节</div>
          <p class="docs-search-empty-desc">可尝试更短的关键词，例如「预算」「升级」「回滚」「导入」「令牌」，或清除搜索查看完整文档。</p>
          <button type="button" class="btn btn-outline btn-sm" data-docs-action="clear-search">清除搜索</button>
        </div>
        <article class="docs-content adm-panel" aria-label="使用文档正文">
          ${intro}
          <div id="docs-sections">${body}</div>
          <footer class="docs-foot">
            <div class="docs-foot-line">${esc(brand)}${version ? ` v${esc(version)}` : ''} · 使用文档</div>
            <div>文档来源 <code>docs/USER_GUIDE.md</code> · 与发布包一同版本化 · 以实际页面与发布说明为准</div>
          </footer>
        </article>
      </div>
    </div>`;
}

function renderBody() {
  if (!alive || !state || !root) return;
  const host = $('#docs-body');
  if (!host) return;
  if (state.loading) {
    host.innerHTML = skeletonHtml();
    return;
  }
  if (state.error) {
    host.innerHTML = errorHtml(state.error);
    return;
  }
  host.innerHTML = contentHtml();
  bindContentEvents();
  applySearch();
  if (state.activeId) setActiveToc(state.activeId);
}

/* --------------------------------------------------------------------------
 * Events
 * ------------------------------------------------------------------------ */

function bindContentEvents() {
  const input = $('#docs-search-input');
  searchInput.el = input;
  if (input) {
    input.value = state.query || '';
    input.addEventListener('input', () => {
      if (!alive || !state) return;
      state.query = input.value || '';
      const clear = $('[data-docs-action="clear-search"]');
      if (clear) clear.hidden = !state.query;
      if (searchTimer) clearTimeout(searchTimer);
      searchTimer = setTimeout(() => { if (alive) applySearch(); }, 90);
    });
    input.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape' && state.query) {
        state.query = '';
        input.value = '';
        applySearch();
        ev.preventDefault();
      }
    });
  }
  const select = $('#docs-mobile-select');
  if (select) {
    select.addEventListener('change', () => {
      if (select.value) scrollToSection(select.value);
    });
  }
  const clear = $('[data-docs-action="clear-search"]');
  if (clear) clear.hidden = !state.query;
}

function onRootClick(event) {
  if (!alive || !state || !root) return;
  const target = event.target instanceof Element ? event.target.closest('[data-docs-action], [data-doc-target]') : null;
  if (!target || !root.contains(target)) return;
  const action = target.getAttribute('data-docs-action');
  if (action === 'print') {
    try { window.print(); } catch { /* noop */ }
    return;
  }
  if (action === 'refresh') {
    load();
    return;
  }
  if (action === 'top') {
    scrollToTop();
    return;
  }
  if (action === 'clear-search') {
    if (!state) return;
    state.query = '';
    const input = $('#docs-search-input');
    if (input) { input.value = ''; input.focus(); }
    applySearch();
    return;
  }
  const docTarget = target.getAttribute('data-doc-target');
  if (docTarget) {
    scrollToSection(docTarget);
  }
}

/* --------------------------------------------------------------------------
 * Search / TOC / scroll
 * ------------------------------------------------------------------------ */

function applySearch() {
  if (!alive || !state || !state.data) return;
  const q = String(state.query || '').trim().toLowerCase();
  const sections = Array.from(root.querySelectorAll('.docs-section'));
  const links = Array.from(root.querySelectorAll('.docs-toc-link'));
  let visible = 0;
  for (const sec of sections) {
    const id = sec.getAttribute('data-doc-id');
    const item = (state.data.sections || []).find((s) => s.id === id);
    const hay = `${(item && item.title) || ''} ${(item && item.plain) || ''} ${sec.textContent || ''}`.toLowerCase();
    const hit = !q || hay.includes(q);
    sec.hidden = !hit;
    if (hit) visible += 1;
  }
  for (const link of links) {
    const id = link.getAttribute('data-doc-target');
    const item = (state.data.sections || []).find((s) => s.id === id);
    const hay = `${(item && item.title) || ''} ${(item && item.plain) || ''}`.toLowerCase();
    link.hidden = !!q && !hay.includes(q);
  }
  const count = $('#docs-search-count');
  if (count) count.textContent = q ? `匹配 ${visible} / ${sections.length} 节` : '';
  const empty = $('#docs-search-empty');
  const emptyQ = $('#docs-search-empty-q');
  if (empty) empty.hidden = !(q && visible === 0);
  if (emptyQ) emptyQ.textContent = q;
  const intro = root.querySelector('.docs-intro');
  if (intro) intro.hidden = !!q;
  const clear = root.querySelector('[data-docs-action="clear-search"]');
  if (clear) clear.hidden = !state.query;
}

function scrollToTop() {
  try { window.scrollTo({ top: 0, behavior: 'smooth' }); } catch { window.scrollTo(0, 0); }
}

function scrollToSection(id) {
  if (!root) return;
  const sec = root.querySelector(`#${CSS.escape(id)}`);
  if (!sec) return;
  // Clear search if the target is currently filtered out, so the jump works.
  if (sec.hidden) {
    state.query = '';
    const input = $('#docs-search-input');
    if (input) input.value = '';
    applySearch();
  }
  const topbar = document.getElementById('topbar');
  const offset = (topbar ? topbar.getBoundingClientRect().height : 0) + 18;
  const y = sec.getBoundingClientRect().top + window.scrollY - offset;
  try { window.scrollTo({ top: Math.max(0, y), behavior: 'smooth' }); } catch { window.scrollTo(0, Math.max(0, y)); }
  setActiveToc(id);
  const select = $('#docs-mobile-select');
  if (select) select.value = id;
}

function setActiveToc(id) {
  if (!root || !id) return;
  state.activeId = id;
  root.querySelectorAll('.docs-toc-link').forEach((link) => {
    const on = link.getAttribute('data-doc-target') === id;
    link.classList.toggle('is-active', on);
    if (on) link.setAttribute('aria-current', 'location');
    else link.removeAttribute('aria-current');
  });
  const select = $('#docs-mobile-select');
  if (select && select.value !== id) select.value = id;
}

function bindScrollSpy() {
  if (!alive) return;
  if (scrollHandler) window.removeEventListener('scroll', scrollHandler);
  let ticking = false;
  scrollHandler = () => {
    if (!alive || ticking) return;
    ticking = true;
    window.requestAnimationFrame(() => {
      ticking = false;
      if (!alive || !root) return;
      const topbar = document.getElementById('topbar');
      const offset = (topbar ? topbar.getBoundingClientRect().height : 0) + 90;
      const sections = Array.from(root.querySelectorAll('.docs-section')).filter((s) => !s.hidden);
      if (!sections.length) return;
      let current = sections[0].id;
      for (const sec of sections) {
        if (sec.getBoundingClientRect().top <= offset) current = sec.id;
        else break;
      }
      if (current && current !== state.activeId) setActiveToc(current);
    });
  };
  window.addEventListener('scroll', scrollHandler, { passive: true });
}

/* Delegated root listener — bound once per mounted root element. */
function bindRootOnce() {
  if (!root || root.dataset.docsBound === '1') return;
  root.dataset.docsBound = '1';
  root.addEventListener('click', onRootClick);
}
