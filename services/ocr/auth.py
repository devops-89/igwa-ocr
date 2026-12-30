"""Validate account-backend credentials using the Diary and Chatbot conventions."""

import hmac
import logging
import re
import time
from typing import Annotated
from urllib.parse import unquote, urlsplit

import jwt
from bson import ObjectId
from services.ocr import legacy_bihar
from fastapi import Depends, HTTPException, Request
from fastapi.routing import APIRoute
from fastapi.security import APIKeyCookie, HTTPBearer
from pymongo.errors import PyMongoError
from starlette.concurrency import run_in_threadpool

from config.database import get_mongo_client
from config.settings import get_auth_settings

logger = logging.getLogger(__name__)
_TENANT_STATES = {"br": "bihar", "up": "uttar pradesh"}
_BEARER = re.compile(r"Bearer +([^\s,]+)", re.IGNORECASE | re.ASCII)
_JWT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", re.ASCII)
_BAD_PERCENT_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_BAD_CSRF_VALUE = re.compile(r"[\x00-\x1f\x7f,]")
_SIGNED_CSRF = re.compile(r"v1\.(\d{1,12})\.([a-f0-9]{32})\.([a-f0-9]{64})", re.ASCII)


def trusted_origins() -> list[str]:
    origins = []
    for value in get_auth_settings().allowed_origins.split(","):
        value = value.strip().rstrip("/")
        if not value:
            continue
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or "*" in value or value != f"{url.scheme}://{url.netloc}"):
            raise ValueError("DIARY_ALLOWED_ORIGINS must contain exact HTTP(S) origins.")
        origins.append(value)
    return origins


def _cookie_values(request: Request, name: str) -> list[str]:
    # Inspect raw headers before Starlette collapses duplicate cookie names.
    values = []
    folded = re.compile(rf",\s*{re.escape(name)}\s*(?:=|$)")
    for header in request.headers.getlist("cookie"):
        if folded.search(header):
            # A comma cannot delimit cookies in a Cookie request header.
            return ["", ""]
        for part in header.split(";"):
            key, _, value = part.partition("=")
            if key.strip() == name:
                values.append(value)
    return values


def _unauthorized() -> HTTPException:
    return HTTPException(401, "Invalid or missing access token.", headers={"WWW-Authenticate": "Bearer"})


def _extract_token(request: Request) -> tuple[str, bool]:
    cookies = _cookie_values(request, "accessToken")
    authorization = request.headers.getlist("authorization")
    if len(authorization) > 1 or len(cookies) > 1 or any("," in value for value in cookies):
        raise _unauthorized()
    if authorization:
        bearer = _BEARER.fullmatch(authorization[0])
        if bearer is None or not _JWT.fullmatch(bearer[1]):
            raise _unauthorized()
        return bearer[1], False
    if not cookies or not _JWT.fullmatch(cookies[0]):
        raise _unauthorized()
    return cookies[0], True


def _decode(token: str) -> dict:
    settings = get_auth_settings()
    key = settings.jwt_secret.get_secret_value()
    type_claim = settings.diary_jwt_type_claim
    access_type = settings.diary_jwt_access_type
    if (not key or settings.jwt_algorithm != "HS256" or settings.jwt_user_claim != "sub"
            or bool(type_claim) != bool(access_type)
            or (not type_claim and not settings.diary_jwt_access_key_only)):
        raise HTTPException(503, "Access token verification is not configured.")

    required = ["exp", "sub", *settings.diary_jwt_required_claims.split()]
    if type_claim and type_claim != "header.typ":
        required.append(type_claim)
    try:
        decoded = jwt.decode_complete(
            token, key, algorithms=["HS256"], issuer=settings.jwt_issuer, audience=settings.jwt_audience,
            options={"require": required},
        )
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
        raise _unauthorized() from None
    claims = decoded["payload"]
    token_type = decoded["header"].get("typ") if type_claim == "header.typ" else claims.get(type_claim)
    if (type(claims["exp"]) is not int or (type_claim and token_type != access_type)
            or not isinstance(claims["sub"], str) or not ObjectId.is_valid(claims["sub"])):
        raise _unauthorized()
    return claims


def _state_code(value: object) -> str:
    if not isinstance(value, str) or not value.isascii():
        raise _unauthorized()
    code = value.strip().lower()
    if code not in _TENANT_STATES:
        raise _unauthorized()
    return code


def _resolve_tenant(claims: dict, user: dict) -> str:
    """Resolve the canonical tenant from mutually consistent token and account claims."""
    code = _state_code(claims.get("stateIsoCode"))
    state = claims.get("state")
    if not isinstance(state, str) or state.strip().lower() != _TENANT_STATES[code]:
        raise _unauthorized()
    trusted_code = _state_code(user["stateIsoCode"]) if "stateIsoCode" in user else user.get("tenantId")
    trusted_state = user.get("state")
    if (trusted_code != code or user.get("tenantId", code) != code
            or (trusted_state is not None and (not isinstance(trusted_state, str)
                or trusted_state.strip().lower() != _TENANT_STATES[trusted_code]))):
        raise _unauthorized()
    return code


def _check_user(claims: dict, request=None) -> tuple[str, str]:
    user_id = ObjectId(claims["sub"])
    try:
        user = get_mongo_client()["Igwa"]["users"].find_one(
            {"_id": user_id}, legacy_bihar.ACCOUNT_FIELDS
        )
    except PyMongoError as exc:
        logger.error("OCR authentication user lookup failed: %s", type(exc).__name__)
        raise HTTPException(503, "Authentication is temporarily unavailable.") from None
    if user is None or user.get("status") != "ACTIVE" or user.get("deletedAt") is not None:
        raise _unauthorized()
    version_claim = get_auth_settings().jwt_token_version_claim.strip() or "tokenVersion"
    if version_claim in claims and (
        type(claims[version_claim]) is not int or claims[version_claim] != user.get("tokenVersion")
    ):
        raise _unauthorized()
    if legacy_bihar.legacy_account(claims, user, version_claim):
        if request is not None:
            request.state.legacy = True
        return str(user_id), "br"
    code = _resolve_tenant(claims, user)
    if claims.get("tenantId", code) != code or any(
            item.get("isoCode", code) != code for item in (claims, user)):
        raise _unauthorized()
    return str(user_id), code


def _validate_csrf(request: Request, *, cookie_auth: bool, user_id: str) -> None:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    cookies = _cookie_values(request, "csrf-token")
    if not cookie_auth and not cookies:
        return
    error = HTTPException(403, "Request failed CSRF validation.")
    origins = request.headers.getlist("origin")
    if cookie_auth and origins and (len(origins) != 1 or origins[0] not in request.app.state.ocr_origins):
        raise error
    headers = request.headers.getlist("x-csrf-token")
    if len(cookies) != 1 or len(headers) != 1 or _BAD_PERCENT_ESCAPE.search(cookies[0]):
        raise error
    try:
        cookie = unquote(cookies[0], encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        raise error from None
    header = headers[0]
    if (not cookie.strip() or not header.strip() or _BAD_CSRF_VALUE.search(cookie)
            or _BAD_CSRF_VALUE.search(header) or not hmac.compare_digest(cookie.encode(), header.encode())):
        raise error

    # Match the optional Chatbot validator for signed CSRF tokens, without issuing tokens here.
    settings = get_auth_settings()
    if settings.csrf_mode.strip().lower() == "signed_token" and cookie.startswith("v1."):
        signed = _SIGNED_CSRF.fullmatch(cookie)
        secret = settings.csrf_secret.get_secret_value()
        if signed is None or not secret:
            raise error
        expiry, nonce, signature = signed.groups()
        expires = int(expiry)
        expected = hmac.digest(secret.encode(), f"v1:{user_id}:{expires}:{nonce}".encode(), "sha256").hex()
        if expires <= time.time() or not hmac.compare_digest(signature, expected):
            raise error


def _authenticate(request: Request) -> tuple[str, str]:
    token, cookie_auth = _extract_token(request)
    user_id, tenant_id = _check_user(_decode(token), request)
    _validate_csrf(request, cookie_auth=cookie_auth, user_id=user_id)
    return user_id, tenant_id


class AuthenticatedRoute(APIRoute):
    """Require authentication before FastAPI reads a multipart body."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def authenticated(request: Request):
            try:
                request.state.ocr_user_id, request.state.ocr_tenant_id = await run_in_threadpool(
                    _authenticate, request
                )
                uid = request.state.ocr_user_id if getattr(request.state, "legacy", False) else None
                binding = legacy_bihar.legacy_user.set(uid)
                try:
                    response = await handler(request)
                finally:
                    legacy_bihar.legacy_user.reset(binding)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), "Cache-Control": "private, no-store"}
                raise
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return authenticated


_bearer_doc = HTTPBearer(auto_error=False)
_cookie_doc = APIKeyCookie(name="accessToken", auto_error=False)


def _authenticated_user(request: Request, _bearer=Depends(_bearer_doc), _cookie=Depends(_cookie_doc)) -> str:
    return request.state.ocr_user_id


AuthenticatedUser = Annotated[str, Depends(_authenticated_user)]


def _authenticated_tenant(request: Request) -> str:
    return request.state.ocr_tenant_id


AuthenticatedTenant = Annotated[str, Depends(_authenticated_tenant)]
