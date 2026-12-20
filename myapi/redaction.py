"""Redaction of upstream error text (upstreams may echo auth headers / keys).

Kept independent of FastAPI/relay so both protocol error formatting and relay
diagnostics can use the same rules without circular imports.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Iterable, List, Optional, Sequence

GENERIC_KEY_RE = re.compile(r"sk-[A-Za-z0-9_\-]{12,}")
BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{8,}")
HEADER_KV_RE = re.compile(
    r"(?i)((?:authorization|x-api-key|api[_-]?key)\s*[\"']?\s*[:=]\s*[\"']?)([^\"'\r\n,;}]+)"
)
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def collect_secrets(candidates: Iterable[Mapping[str, Any]]) -> List[str]:
    """Channel keys (and their sk-less forms) that must never appear in any output."""
    out: List[str] = []
    for channel in candidates or []:
        key = str(channel.get("key") or "").strip()
        if not key:
            continue
        variants = [key]
        if key.lower().startswith("sk-"):
            variants.append(key[3:])
        for variant in variants:
            if len(variant) >= 6 and variant not in out:
                out.append(variant)
    out.sort(key=len, reverse=True)
    return out


def redact_text(text: Any, secrets: Optional[Sequence[str]] = None, limit: int = 1000) -> str:
    """Remove channel keys / auth header values / generic key-like tokens from text.

    Also collapses control characters and whitespace and truncates to ``limit``.
    Safe for normal error messages (only key-shaped content is replaced).
    """
    if text is None:
        return ""
    out = str(text)
    for secret in secrets or []:
        if secret and len(secret) >= 6:
            out = out.replace(secret, "[REDACTED]")
    out = HEADER_KV_RE.sub(lambda m: m.group(1) + "[REDACTED]", out)
    out = BEARER_RE.sub("Bearer [REDACTED]", out)
    out = GENERIC_KEY_RE.sub("[REDACTED_KEY]", out)
    out = out.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    out = CONTROL_RE.sub(" ", out)
    out = " ".join(out.split())
    if limit and len(out) > limit:
        out = out[:limit]
    return out


def redact_obj(obj: Any, secrets: Optional[Sequence[str]] = None, max_str: int = 1000) -> Any:
    """Recursively redact string values of a JSON-like structure."""
    if isinstance(obj, str):
        return redact_text(obj, secrets, max_str)
    if isinstance(obj, Mapping):
        return {str(k): redact_obj(v, secrets, max_str) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v, secrets, max_str) for v in obj]
    return obj


__all__ = [
    "collect_secrets",
    "redact_text",
    "redact_obj",
]
