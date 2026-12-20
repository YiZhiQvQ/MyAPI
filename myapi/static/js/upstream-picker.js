/* ==========================================================================
 * MyAPI Admin · upstream-picker.js
 * 上游模型下拉选择器（自定义 combobox）
 *
 * 原生 datalist 会按输入框当前值过滤候选：输入框里已有 "deepseek-flash"
 * 时下拉只剩同名项，无法改选其它模型；这里改用独立 listbox：点击输入框/
 * 箭头展开完整候选列表（不按旧值过滤），输入时再按关键字筛选；仍允许
 * 直接手动输入任意模型名
 * ========================================================================== */

let uid = 0;

function normalize(item) {
  if (item && typeof item === 'object') {
    const value = String(item.value !== undefined ? item.value : (item.id !== undefined ? item.id : '')).trim();
    if (!value) return null;
    const hint = item.hint !== undefined ? String(item.hint || '') : (item.display_name && item.display_name !== value ? String(item.display_name) : '');
    return { value, hint };
  }
  const text = String(item === null || item === undefined ? '' : item).trim();
  return text ? { value: text, hint: '' } : null;
}

/**
 * Attach a custom model picker (combobox + listbox) to an input.
 * @param {object} opts
 * @param {HTMLInputElement} opts.input
 * @param {HTMLButtonElement|null} opts.toggle  chevron button
 * @param {HTMLElement} opts.list                <ul role="listbox">
 * @param {Function} [opts.onSelect]             called after a value is picked
 * @returns {{setItems: Function, open: Function, close: Function, isOpen: Function, destroy: Function}}
 */
export function createUpstreamPicker({ input, toggle, list, onSelect } = {}) {
  if (!input || !list) return { setItems() {}, open() {}, close() {}, isOpen() { return false; }, destroy() {} };
  const root = input.closest('.adm-combo') || input.parentElement;
  const id = ++uid;
  const listId = list.id || `adm-combo-list-${id}`;
  list.id = listId;
  list.setAttribute('role', 'listbox');
  list.hidden = true;
  input.setAttribute('role', 'combobox');
  input.setAttribute('aria-autocomplete', 'list');
  input.setAttribute('aria-controls', listId);
  input.setAttribute('aria-expanded', 'false');
  input.setAttribute('autocomplete', 'off');
  let items = [];
  let options = []; // filtered [{value,hint}]
  let active = -1;
  let opened = false;
  let filtering = false;
  let suppressInput = false;
  // 弹窗本身在 document capture 阶段监听 Esc；这里在 window capture 更早拦截，
  // 列表打开时 Esc 只关列表，不关整个弹窗
  const onWinKey = (event) => {
    if (event.key === 'Escape' && opened) {
      event.preventDefault();
      event.stopImmediatePropagation();
      close();
    }
  };

  const setExpanded = (value) => {
    input.setAttribute('aria-expanded', value ? 'true' : 'false');
    if (toggle) toggle.setAttribute('aria-expanded', value ? 'true' : 'false');
    if (root) root.classList.toggle('is-open', !!value);
  };

  const syncActive = () => {
    const nodes = list.querySelectorAll('.adm-combo-opt');
    nodes.forEach((node, idx) => {
      const on = idx === active;
      node.classList.toggle('is-active', on);
      node.setAttribute('aria-selected', on ? 'true' : 'false');
      if (on) {
        input.setAttribute('aria-activedescendant', node.id);
        try { node.scrollIntoView({ block: 'nearest' }); } catch { /* noop */ }
      }
    });
    if (active < 0) input.removeAttribute('aria-activedescendant');
  };

  const render = () => {
    if (!options.length) {
      const empty = items.length
        ? '<li class="adm-combo-empty" role="presentation">没有匹配的模型，可直接使用当前输入值</li>'
        : '<li class="adm-combo-empty" role="presentation">暂无候选模型，可直接手动输入上游模型名</li>';
      list.innerHTML = empty;
      return;
    }
    list.innerHTML = options.map((opt, idx) => {
      const safeVal = String(opt.value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
      const safeHint = String(opt.hint || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
      return `<li class="adm-combo-opt${idx === active ? ' is-active' : ''}" id="${listId}-opt-${idx}" role="option" data-value="${safeVal}" aria-selected="${idx === active ? 'true' : 'false'}"><span class="adm-combo-opt-name mono">${safeVal}</span>${safeHint ? `<span class="adm-combo-opt-hint" title="${safeHint}">${safeHint}</span>` : ''}</li>`;
    }).join('');
  };

  const place = () => {
    if (!root) return;
    list.classList.remove('is-up');
    list.style.maxHeight = '';
    const r = root.getBoundingClientRect();
    const body = root.closest('.modal-body');
    const bottomLimit = body ? body.getBoundingClientRect().bottom : window.innerHeight;
    const below = bottomLimit - r.bottom;
    const above = r.top - (body ? body.getBoundingClientRect().top : 0);
    // 下方空间不足且上方更宽裕时向上展开，避免被弹窗滚动容器裁切
    if (below < 190 && above > below) {
      list.classList.add('is-up');
      list.style.maxHeight = Math.max(120, Math.min(240, Math.floor(above - 10))) + 'px';
    } else if (body) {
      list.style.maxHeight = Math.max(120, Math.min(240, Math.floor(below - 10))) + 'px';
    }
  };

  const open = ({ filter = false } = {}) => {
    if (!items.length) return;
    filtering = !!filter;
    const q = filtering ? String(input.value || '').trim().toLowerCase() : '';
    options = q ? items.filter((x) => x.value.toLowerCase().includes(q) || (x.hint || '').toLowerCase().includes(q)) : items.slice();
    const current = String(input.value || '').trim();
    active = options.findIndex((x) => x.value === current);
    if (active < 0) active = -1;
    // 输入框贴近弹窗滚动区底部时，先把该行滚到中间，尽量让下拉列表向下展开
    const bodyEl = root ? root.closest('.modal-body') : null;
    if (bodyEl && root) {
      const rr = root.getBoundingClientRect();
      const br = bodyEl.getBoundingClientRect();
      if (br.bottom - rr.bottom < 210 && typeof input.scrollIntoView === 'function') {
        try { input.scrollIntoView({ block: 'center' }); } catch { /* noop */ }
      }
    }
    list.hidden = false;
    opened = true;
    window.addEventListener('keydown', onWinKey, true);
    setExpanded(true);
    render();
    place();
  };

  const close = () => {
    if (!opened) return;
    opened = false;
    window.removeEventListener('keydown', onWinKey, true);
    filtering = false;
    list.hidden = true;
    setExpanded(false);
    input.removeAttribute('aria-activedescendant');
  };

  const choose = (value) => {
    input.value = value;
    input.classList.remove('is-invalid');
    close();
    try { input.focus({ preventScroll: true }); } catch { /* noop */ }
    suppressInput = true;
    try { input.dispatchEvent(new Event('input', { bubbles: true })); } catch { /* noop */ }
    suppressInput = false;
    if (typeof onSelect === 'function') onSelect(value);
  };

  const onInputClick = () => {
    // 点击输入框：始终展开完整候选（不按当前值过滤），让用户可改选其它模型
    if (!items.length) return;
    if (!opened) open({ filter: false });
  };

  const onInput = () => {
    if (suppressInput) return;
    if (!items.length) return;
    open({ filter: true });
  };

  const onKeyDown = (event) => {
    const key = event.key;
    if (key === 'ArrowDown' || key === 'ArrowUp') {
      if (!items.length) return;
      event.preventDefault();
      if (!opened) { open({ filter: false }); return; }
      if (!options.length) return;
      if (active < 0) active = key === 'ArrowDown' ? 0 : options.length - 1;
      else active = (active + (key === 'ArrowDown' ? 1 : -1) + options.length) % options.length;
      syncActive();
      return;
    }
    if (key === 'Enter') {
      if (!opened || active < 0 || !options[active]) return;
      event.preventDefault();
      event.stopPropagation();
      choose(options[active].value);
      return;
    }
    if (key === 'Escape') {
      if (!opened) return;
      event.preventDefault();
      event.stopPropagation();
      close();
      return;
    }
    if (key === 'Tab') { close(); }
  };

  const onToggleDown = (event) => { event.preventDefault(); };
  const onToggleClick = (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (!items.length) return;
    if (opened) close(); else { open({ filter: false }); try { input.focus({ preventScroll: true }); } catch { /* noop */ } }
  };

  const onListMouseDown = (event) => {
    // 保持输入框焦点，避免 mousedown 先触发 blur/外部点击关闭
    event.preventDefault();
  };

  const onListClick = (event) => {
    const target = event.target instanceof Element ? event.target : null;
    const opt = target ? target.closest('.adm-combo-opt') : null;
    if (!opt) return;
    event.preventDefault();
    event.stopPropagation();
    const value = opt.getAttribute('data-value');
    if (value !== null) choose(value);
  };

  const onListMove = (event) => {
    const target = event.target instanceof Element ? event.target : null;
    const opt = target ? target.closest('.adm-combo-opt') : null;
    const idx = opt ? Number(opt.getAttribute('id').split('-').pop()) : -1;
    if (idx >= 0 && Number.isFinite(idx) && idx !== active) { active = idx; syncActive(); }
  };

  const onDocDown = (event) => {
    if (!opened) return;
    const target = event.target instanceof Node ? event.target : null;
    if (target && root && root.contains(target)) return;
    close();
  };

  input.addEventListener('click', onInputClick);
  input.addEventListener('input', onInput);
  input.addEventListener('keydown', onKeyDown);
  list.addEventListener('mousedown', onListMouseDown);
  list.addEventListener('click', onListClick);
  list.addEventListener('mousemove', onListMove);
  document.addEventListener('pointerdown', onDocDown, true);
  if (toggle) {
    toggle.addEventListener('mousedown', onToggleDown);
    toggle.addEventListener('click', onToggleClick);
  }

  const setItems = (next) => {
    items = (Array.isArray(next) ? next : []).map(normalize).filter(Boolean);
    if (!items.length) {
      close();
      options = [];
      list.innerHTML = '';
      if (toggle) toggle.hidden = true;
      return;
    }
    if (toggle) toggle.hidden = false;
    if (opened) open({ filter: filtering });
  };

  return {
    setItems,
    open: () => open({ filter: false }),
    close,
    isOpen: () => opened,
    destroy: () => {
      close();
      document.removeEventListener('pointerdown', onDocDown, true);
      input.removeEventListener('click', onInputClick);
      input.removeEventListener('input', onInput);
      input.removeEventListener('keydown', onKeyDown);
      list.removeEventListener('mousedown', onListMouseDown);
      list.removeEventListener('click', onListClick);
      list.removeEventListener('mousemove', onListMove);
      if (toggle) {
        toggle.removeEventListener('mousedown', onToggleDown);
        toggle.removeEventListener('click', onToggleClick);
      }
    },
  };
}
