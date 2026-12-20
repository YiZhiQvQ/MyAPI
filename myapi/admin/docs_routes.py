"""Admin API for the in-app user guide ("使用文档").

Single source: ``docs/USER_GUIDE.md`` at the application base directory (in the
Docker image: ``/app/docs/USER_GUIDE.md``).  The Markdown subset is rendered by
``myapi.docs_render``; brand/version placeholders come from ``myapi.branding``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from fastapi import APIRouter, Depends, Request

from .. import branding, docs_render
from ..auth import get_current_admin
from ..db import get_option
from ..errors import ApiError

router = APIRouter(prefix="/api/admin/docs", tags=["docs"])

USER_GUIDE_REL = ("docs", "USER_GUIDE.md")


def _guide_path(request: Request) -> Path:
    base = Path(getattr(request.app.state.settings, "base_dir", None) or Path.cwd())
    return base.joinpath(*USER_GUIDE_REL)


def _site_name(request: Request) -> Any:
    db = getattr(request.app.state, "db", None)
    if db is None:
        return None
    try:
        return get_option(db, "site.name")
    except Exception:
        return None


@router.get("")
def get_user_guide(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    """Return the rendered user guide (admin only; content is read-only local docs)."""
    path = _guide_path(request)
    try:
        is_file = path.is_file()
    except OSError:
        is_file = False
    if not is_file:
        raise ApiError(404, "使用文档尚未部署（缺少 docs/USER_GUIDE.md），请重新部署完整发布包", "docs_unavailable")
    try:
        text = path.read_text(encoding="utf-8")
        updated_at = int(path.stat().st_mtime)
    except OSError as exc:
        raise ApiError(500, "读取使用文档失败，请稍后重试", "docs_unreadable")
    except UnicodeDecodeError:
        raise ApiError(500, "使用文档编码异常（需 UTF-8）", "docs_unreadable")

    values = branding.docs_context(_site_name(request))
    guide = docs_render.build_guide(text, values, updated_at=updated_at)
    guide.update(
        {
            "ok": True,
            "brand": values["brand"],
            "tagline": values["tagline"],
            "subtitle": values["subtitle"],
            "version": values["version"],
            "filename": "docs/USER_GUIDE.md",
        }
    )
    return guide
