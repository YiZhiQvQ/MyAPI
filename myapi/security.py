"""Shared HTTP security response headers.

The normal response path injects these in :class:`SecurityHeadersMiddleware`.
Responses that short-circuit *before* that middleware (e.g. the concurrency
admission 429/503 produced by ``ConcurrencyMiddleware``) must apply the same
headers explicitly; keeping the constants here prevents the two copies from
drifting.
"""

from __future__ import annotations

from typing import Any

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; font-src 'self' data:; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    ),
}


def apply_security_headers(headers: Any, *, no_store: bool = False) -> None:
    """Add missing security headers; never overwrite route-specific values."""
    for key, value in SECURITY_HEADERS.items():
        if key not in headers:
            headers[key] = value
    if no_store and "Cache-Control" not in headers:
        headers["Cache-Control"] = "no-store"
__all__ = ["SECURITY_HEADERS", "apply_security_headers"]
