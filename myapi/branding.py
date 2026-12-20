"""Single source of truth for user-facing product copy.

The visible brand name, tagline and version are resolved here and injected
into templates (``<meta name="myapi-*">``) and the admin "使用文档" payload.
Frontend modules read them from those meta tags / ``window.MyAPI`` instead of
hard-coding literals.  Only the *display* brand is configurable (the
``site.name`` system setting); technical identifiers (Python package ``myapi``,
``MYAPI_*`` environment variables, container/image names, paths, release
archive names and the upgrade protocol) intentionally remain stable.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from . import __version__

# Defaults used when ``site.name`` is empty/unavailable.
DEFAULT_PRODUCT_NAME = "MyAPI"
PRODUCT_TAGLINE = "用量中心"
PRODUCT_SUBTITLE = "员工用量与预算管理"
OWNER_LABEL = "管理员控制台"
MAX_PRODUCT_NAME_CHARS = 60


def normalize_product_name(site_name: Any = None) -> str:
    """Return the safe display brand name (falls back to :data:`DEFAULT_PRODUCT_NAME`)."""
    if site_name is None:
        return DEFAULT_PRODUCT_NAME
    try:
        text = str(site_name).strip()
    except Exception:
        return DEFAULT_PRODUCT_NAME
    text = " ".join(text.split())
    if not text:
        return DEFAULT_PRODUCT_NAME
    if len(text) > MAX_PRODUCT_NAME_CHARS:
        text = text[:MAX_PRODUCT_NAME_CHARS].rstrip()
    return text or DEFAULT_PRODUCT_NAME


def template_context(site_name: Any = None) -> Dict[str, Any]:
    """Branding values consumed by HTML templates and the docs API."""
    name = normalize_product_name(site_name)
    return {
        "product_name": name,
        "product_default_name": DEFAULT_PRODUCT_NAME,
        "product_tagline": PRODUCT_TAGLINE,
        "product_subtitle": PRODUCT_SUBTITLE,
        "product_owner_label": OWNER_LABEL,
        "product_version": __version__,
        "product_version_label": "%s v%s" % (name, __version__),
        "product_title": "%s %s" % (name, PRODUCT_TAGLINE),
    }


def docs_context(site_name: Any = None) -> Dict[str, Any]:
    """Values the in-app documentation page and renderer substitute."""
    name = normalize_product_name(site_name)
    return {
        "brand": name,
        "brand_default": DEFAULT_PRODUCT_NAME,
        "tagline": PRODUCT_TAGLINE,
        "subtitle": PRODUCT_SUBTITLE,
        "version": __version__,
    }


__all__ = [
    "DEFAULT_PRODUCT_NAME",
    "PRODUCT_TAGLINE",
    "PRODUCT_SUBTITLE",
    "OWNER_LABEL",
    "MAX_PRODUCT_NAME_CHARS",
    "normalize_product_name",
    "template_context",
    "docs_context",
]
