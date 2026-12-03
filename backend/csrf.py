"""Validate the account backend's double-submit CSRF credentials."""

import hmac
import re
import secrets
import time
from hashlib import sha256
from urllib.parse import unquote

from fastapi import Request

from backend.config import get_settings
from backend.service import APIError

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_BAD_PERCENT_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_SIGNED_TOKEN = re.compile(r"v1\.(\d{1,12})\.([a-f0-9]{32})\.([a-f0-9]{64})", re.ASCII)
_BAD_VALUE = re.compile(r"[\x00-\x1f\x7f,]")


WRITE_OPENAPI = {
    "parameters": [{
        "name": get_settings().csrf_header_name,
        "in": "header",
        "required": False,
        "schema": {"type": "string"},
        "description": "Required for cookie-authenticated writes and Bearer writes carrying the CSRF cookie.",
    }],
}


def cookie_values(request: Request, name: str) -> list[str]:
    """Read all occurrences before Starlette collapses repeated cookie names."""
    values = []
    for header in request.headers.getlist("cookie"):
        for part in header.split(";"):
            key, _, value = part.partition("=")
            if key.strip() == name:
                values.append(value)
    return values


def _sign(secret: str, user_id: str, expires: int, nonce: str) -> str:
    return hmac.new(secret.encode(), f"v1:{user_id}:{expires}:{nonce}".encode(), sha256).hexdigest()


def issue_token(user_id: str) -> tuple[str, int]:
    """Create a signed, user-bound, expiring CSRF token (``signed_token`` mode)."""
    settings = get_settings()
    if settings.csrf_mode != "signed_token" or not settings.csrf_secret:
        raise APIError(503, "csrf_not_configured", "CSRF token issuing is not configured on this server.")
    expires = int(time.time()) + settings.csrf_token_ttl_seconds
    nonce = secrets.token_hex(16)
    return f"v1.{expires}.{nonce}.{_sign(settings.csrf_secret, user_id, expires, nonce)}", expires


def enforce(request: Request, *, cookie_auth: bool, user_id: str) -> None:
    if request.method in SAFE_METHODS:
        return

    settings = get_settings()
    cookies = cookie_values(request, settings.csrf_cookie_name)
    if not cookie_auth and not cookies:
        return

    if cookie_auth:
        origins = request.headers.getlist("origin")
        if origins and (len(origins) != 1 or origins[0] not in settings.cors_origins):
            raise APIError(403, "untrusted_origin", "This origin is not allowed to make cookie-authenticated requests.")

    headers = request.headers.getlist(settings.csrf_header_name)
    error = APIError(403, "csrf_invalid", "Request failed CSRF validation.")
    if len(cookies) != 1 or len(headers) != 1 or _BAD_PERCENT_ESCAPE.search(cookies[0]):
        raise error
    try:
        cookie = unquote(cookies[0], encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        raise error from None
    header = headers[0]
    if (not cookie.strip() or not header.strip() or _BAD_VALUE.search(cookie) or _BAD_VALUE.search(header)
            or not hmac.compare_digest(cookie.encode(), header.encode())):
        raise error

    if settings.csrf_mode == "signed_token" and cookie.startswith("v1."):
        signed = _SIGNED_TOKEN.fullmatch(cookie)
        if not settings.csrf_secret or not signed:
            raise error
        expiry, nonce, signature = signed.groups()
        expires = int(expiry)
        if expires <= time.time() or not hmac.compare_digest(
            signature, _sign(settings.csrf_secret, user_id, expires, nonce)
        ):
            raise error
