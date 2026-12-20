/* ==========================================================================
 * MyAPI · login.js
 * Standalone login page logic. Uses its own fetch() so an invalid password
 * (401) is shown inline instead of triggering core api()'s 401 redirect.
 * ========================================================================== */

import { icon } from './core.js';

const form = document.getElementById('login-form');
const usernameInput = document.getElementById('username');
const passwordInput = document.getElementById('password');
const toggleBtn = document.getElementById('toggle-password');
const submitBtn = document.getElementById('login-submit');
const submitLabel = document.getElementById('login-submit-label');
const errorBox = document.getElementById('login-error');
const errorIcon = document.getElementById('login-error-icon');
const errorText = document.getElementById('login-error-text');

if (form && usernameInput && passwordInput && submitBtn) {
  let submitting = false;
  let passwordVisible = false;

  function clearFieldState(input) {
    if (!input) return;
    input.classList.remove('is-invalid');
    input.removeAttribute('aria-invalid');
  }

  function clearError() {
    if (!errorBox) return;
    errorBox.hidden = true;
    if (errorText) errorText.textContent = '';
    clearFieldState(usernameInput);
    clearFieldState(passwordInput);
  }

  function showError(message, opts = {}) {
    if (!errorBox) return;
    if (errorIcon) errorIcon.innerHTML = icon('alert-circle', 16);
    if (errorText) errorText.textContent = String(message || '登录失败，请稍后重试');
    errorBox.hidden = false;
    const fields = Array.isArray(opts.fields) ? opts.fields : [];
    [usernameInput, passwordInput].forEach((input) => {
      if (fields.includes(input)) {
        input.classList.add('is-invalid');
        input.setAttribute('aria-invalid', 'true');
      } else {
        clearFieldState(input);
      }
    });
    // Re-trigger the entrance animation when consecutive errors occur.
    errorBox.style.animation = 'none';
    void errorBox.offsetWidth;
    errorBox.style.animation = '';
  }

  function setSubmitting(active, { success = false } = {}) {
    submitting = !!active;
    form.setAttribute('aria-busy', active ? 'true' : 'false');
    submitBtn.disabled = !!active;
    submitBtn.classList.toggle('is-loading', !!active && !success);
    submitBtn.classList.toggle('is-success', !!success);
    if (submitLabel) submitLabel.textContent = success ? '登录成功，正在进入…' : (active ? '登录中…' : '登录');
    usernameInput.readOnly = !!active;
    passwordInput.readOnly = !!active;
    if (toggleBtn) toggleBtn.disabled = !!active;
  }

  function pickDetail(payload) {
    if (!payload || typeof payload !== 'object') return '';
    const detail = payload.detail !== undefined ? payload.detail : payload.message;
    if (typeof detail === 'string' && detail.trim()) return detail.trim().slice(0, 200);
    if (Array.isArray(detail) && detail.length) {
      const first = detail[0];
      if (typeof first === 'string') return first.slice(0, 200);
      if (first && typeof first === 'object' && typeof first.msg === 'string') return first.msg.slice(0, 200);
    }
    return '';
  }

  async function readJson(response) {
    try { return await response.json(); } catch { return null; }
  }

  /* ---------- password visibility ---------- */
  if (toggleBtn) {
    toggleBtn.addEventListener('click', () => {
      if (submitting) return;
      passwordVisible = !passwordVisible;
      const caret = passwordInput.selectionStart;
      passwordInput.type = passwordVisible ? 'text' : 'password';
      toggleBtn.setAttribute('aria-pressed', passwordVisible ? 'true' : 'false');
      toggleBtn.setAttribute('aria-label', passwordVisible ? '隐藏密码' : '显示密码');
      toggleBtn.title = passwordVisible ? '隐藏密码' : '显示密码';
      toggleBtn.innerHTML = icon(passwordVisible ? 'eye-off' : 'eye', 18);
      try {
        passwordInput.focus({ preventScroll: true });
        const pos = caret === null || caret === undefined ? passwordInput.value.length : caret;
        passwordInput.setSelectionRange(pos, pos);
      } catch { /* noop */ }
    });
  }

  /* ---------- clear inline error while editing ---------- */
  usernameInput.addEventListener('input', () => { clearFieldState(usernameInput); if (errorBox && !errorBox.hidden) { errorBox.hidden = true; } });
  passwordInput.addEventListener('input', () => { clearFieldState(passwordInput); if (errorBox && !errorBox.hidden) { errorBox.hidden = true; } });

  /* ---------- submit ---------- */
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (submitting) return;

    const username = usernameInput.value.trim();
    const password = passwordInput.value;

    if (!username) {
      showError('请输入用户名', { fields: [usernameInput] });
      usernameInput.focus();
      return;
    }
    if (!password) {
      showError('请输入密码', { fields: [passwordInput] });
      passwordInput.focus();
      return;
    }

    clearError();
    setSubmitting(true);

    const controller = new AbortController();
    const timeout = setTimeout(() => { try { controller.abort(); } catch { /* noop */ } }, 15000);

    try {
      const response = await fetch('/api/auth/login', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify({ username, password }),
        signal: controller.signal,
      });
      clearTimeout(timeout);
      const payload = await readJson(response);

      if (!response.ok) {
        let message;
        let fields = [];
        if (response.status === 401) {
          message = '用户名或密码错误，请重新输入';
          fields = [usernameInput, passwordInput];
        } else if (response.status === 429) {
          message = pickDetail(payload) || '尝试次数过多，请稍后再试';
        } else if (response.status === 403) {
          message = pickDetail(payload) || '该账号没有管理权限，请使用管理员账号登录';
          fields = [usernameInput];
        } else if (response.status >= 500) {
          message = '服务暂时不可用，请稍后重试';
        } else {
          message = pickDetail(payload) || '登录失败，请检查输入后重试';
        }
        setSubmitting(false);
        showError(message, { fields });
        if (response.status === 401) {
          try { passwordInput.focus(); passwordInput.select(); } catch { /* noop */ }
        } else if (!username) {
          usernameInput.focus();
        }
        return;
      }

      // Success: hold the success state for a beat, then enter the console.
      setSubmitting(true, { success: true });
      window.location.href = '/';
    } catch (error) {
      clearTimeout(timeout);
      setSubmitting(false);
      if (error && error.name === 'AbortError') {
        showError('请求超时，请检查网络连接后重试');
      } else {
        showError('无法连接服务器，请检查网络后重试');
      }
    }
  });

  /* ---------- initial focus ---------- */
  const focusInitial = () => {
    try {
      if (!usernameInput.value) usernameInput.focus({ preventScroll: true });
    } catch { /* noop */ }
  };
  if (document.readyState === 'complete') setTimeout(focusInitial, 60);
  else window.addEventListener('load', () => setTimeout(focusInitial, 60), { once: true });
}
