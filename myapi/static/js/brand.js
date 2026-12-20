/* ==========================================================================
 * MyAPI · brand.js
 * Display brand/version, read from <meta name="myapi-*"> rendered by
 * myapi/branding.py.  This file is intentionally a SEPARATE, stable module:
 * app.js/docs.js/settings.js/upgrade.js import it directly instead of adding a
 * new named export to core.js.  Cloudflare can keep an older core.js cached
 * for hours (static module imports are unversioned), so a new module must
 * never fail just because a previously cached core.js lacks a new export.
 * Keep this module tiny and backward compatible; it reads values at runtime.
 * ========================================================================== */

function metaContent(name) {
  try {
    const el = document.querySelector(`meta[name="${name}"]`);
    return el ? String(el.getAttribute('content') || '') : '';
  } catch {
    return '';
  }
}

export const BRAND = Object.freeze({
  name: metaContent('myapi-brand'),
  defaultName: metaContent('myapi-brand-default'),
  tagline: metaContent('myapi-tagline'),
  ownerLabel: metaContent('myapi-owner-label'),
  version: metaContent('myapi-version'),
});
