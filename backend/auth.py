"""Verification of the access token issued by the account backend.

igwa-ai never issues tokens or stores credentials. The caller's identity is the
``sub`` claim of a signed JWT (the ``users._id`` of the shared ``users``
collection). After the signature/expiry checks the account is looked up
read-only to confirm it still exists, is active and (when the token carries a
``tokenVersion``) that the token has not been revoked.

The token may arrive as ``Authorization: Bearer <jwt>`` or in the access-token
cookie. Both go  through the same verification; cookie-authenticated writes must
additionally pass ``backend.csrf.enforce``.
"""
 
import logging
import re
from backend.tenancy import actor
from backend import legacy_bihar
from dataclasses import dataclass, replace

import jwt
from bson import ObjectId
from fastapi import Depends, Request, Response
from fastapi.routing import APIRoute
from fastapi.security import APIKeyCookie, HTTPBearer
from starlette.requests import HTTPConnection
from starlette.concurrency import run_in_threadpool
from pymongo import timeout
from pymongo.errors import PyMongoError

from backend import csrf, db
from backend.config import get_settings
from backend.service import APIError

logger = logging.getLogger("chatbot.auth")

_BEARER = {"WWW-Authenticate": "Bearer"}
ACTIVE_STATUS = "ACTIVE"


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str  # str(users._id): the stable identifier used for all chat history
    state: str
    tenant_id: str
    role: str | None = None
    source: str = "bearer"
    legacy: bool = False


_STATES = {"br": ("bihar", "\u092c\u093f\u0939\u093e\u0930"),
           "up": ("uttar pradesh", "\u0909\u0924\u094d\u0924\u0930 \u092a\u094d\u0930\u0926\u0947\u0936")}


def identity(data: dict) -> tuple[str, str]:
    code = data.get("stateIsoCode")
    code = code.lower() if isinstance(code, str) and code.isascii() else None
    state = data.get("state")
    legacy = data.get("isoCode", code)
    if (code not in _STATES or not isinstance(state, str)
            or state.strip().casefold() not in _STATES[code]
            or not isinstance(legacy, str) or legacy.lower() != code):
        raise _unauthorized("invalid_tenant", "Refresh your access token or sign in again to verify your state.")
    return _STATES[code][0], code


def _unauthorized(code: str, message: str) -> APIError:
    return APIError(401, code, message, headers=_BEARER)


def _decode(token: str) -> dict:
    settings = get_settings()
    type_claim = settings.jwt_type_claim
    if (not settings.jwt_secret or settings.jwt_algorithm != "HS256" or settings.jwt_user_id_claim != "sub"
            or bool(type_claim) != bool(settings.jwt_access_type)
            or (not type_claim and not settings.jwt_access_key_only)):
        logger.error("Access token verification is not configured.")
        raise APIError(503, "auth_not_configured", "Authentication is not configured on this server.")

    required = ["exp", "sub", *settings.jwt_required_claims]
    if type_claim and type_claim != "header.typ":
        required.append(type_claim)
    try:
        decoded = jwt.decode_complete(
            token, settings.jwt_secret, algorithms=["HS256"],
            audience=settings.jwt_audience, issuer=settings.jwt_issuer,
            options={"require": required},
        )
    except jwt.ExpiredSignatureError as exc:
        raise _unauthorized("token_expired", "The access token has expired.") from exc
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError) as exc:
        raise _unauthorized("invalid_token", "The access token is invalid.") from exc

    claims = decoded["payload"]
    token_type = decoded["header"].get("typ") if type_claim == "header.typ" else claims.get(type_claim)
    if type(claims["exp"]) is not int or (type_claim and token_type != settings.jwt_access_type):
        raise _unauthorized("invalid_token", "The access token is invalid.")
    return claims


def _check_account(claims: dict) -> AuthenticatedUser:
    settings = get_settings()
    raw_id = claims.get(settings.jwt_user_id_claim)
    if not isinstance(raw_id, str) or not ObjectId.is_valid(raw_id):
        raise _unauthorized("invalid_token", "The access token is invalid.")

    try:
        with timeout(settings.mongodb_timeout_ms / 1000):
            account = db.get_db()["users"].find_one(
                {"_id": ObjectId(raw_id)},
                {**legacy_bihar.ACCOUNT_FIELDS, "role": 1},
            )
    except PyMongoError as exc:
        logger.error("User lookup failed: %s", db.failure_reason(exc))
        raise APIError(503, "auth_unavailable", "Authentication is temporarily unavailable.") from exc

    if account is None or account.get("deletedAt") is not None or account.get("status") != ACTIVE_STATUS:
        raise _unauthorized("invalid_token", "The access token is invalid.")

    token_version = claims.get(settings.jwt_token_version_claim)
    if settings.jwt_token_version_claim in claims and (
        type(token_version) is not int or token_version != account.get("tokenVersion")
    ):
        raise _unauthorized("token_revoked", "The access token is no longer valid. Please sign in again.")

    if legacy_bihar.legacy_account(claims, account, settings.jwt_token_version_claim):
        return AuthenticatedUser(str(account["_id"]), "bihar", "br", role=account.get("role"), legacy=True)
    state, code = identity(claims)
    if any(item.get("tenantId", code) != code for item in (claims, account)):
        raise _unauthorized("invalid_tenant", "Please sign in again.")
    if identity(account) != (state, code):
        raise _unauthorized("tenant_changed", "Your state assignment changed. Please sign in again.")
    return AuthenticatedUser(str(account["_id"]), state, code, role=account.get("role"))


_BEARER_HEADER = re.compile(r"Bearer +([A-Za-z0-9._~+/-]+=*)", re.IGNORECASE | re.ASCII)
AUTH_RESPONSES = {
    401: {"description": "Missing, invalid or expired access token"},
    403: {"description": "CSRF validation failed"},
    404: {"description": "Resource missing or inaccessible"},
}


def extract_token(request: HTTPConnection) -> tuple[str, str]:
    settings = get_settings()
    cookies = csrf.cookie_values(request, settings.auth_cookie_name)
    headers = request.headers.getlist("authorization")
    if len(cookies) > 1 or any("," in value for value in cookies) or len(headers) > 1:
        raise _unauthorized("ambiguous_credentials", "Duplicate access-token credentials were supplied.")
    if headers:
        bearer = _BEARER_HEADER.fullmatch(headers[0])
        if bearer is None:
            raise _unauthorized("invalid_authorization", "The Authorization header must be 'Bearer <token>'.")
        return bearer.group(1), "bearer"
    if settings.cookie_auth_enabled and cookies and cookies[0]:
        return cookies[0], "cookie"
    raise _unauthorized("authentication_required", "A bearer access token or access-token cookie is required.")


_bearer_doc = HTTPBearer(auto_error=False)
_cookie_doc = APIKeyCookie(name=get_settings().auth_cookie_name, auto_error=False)


def verify_access_token(token: str) -> AuthenticatedUser:
    return _check_account(_decode(token))


def _authenticate(request: Request) -> AuthenticatedUser:
    token, source = extract_token(request)
    user = verify_access_token(token)
    csrf.enforce(request, cookie_auth=source == "cookie", user_id=user.user_id)
    return replace(user, source=source)


class AuthenticatedRoute(APIRoute):
    """Authenticate before FastAPI parses the protected route's request body."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def authenticated(request: Request):
            request.state.chatbot_user = await run_in_threadpool(_authenticate, request)
            binding = actor.set(request.state.chatbot_user)
            try:
                return await handler(request)
            finally:
                actor.reset(binding)

        return authenticated


def require_user(
    request: Request, response: Response,
    _bearer=Depends(_bearer_doc), _cookie=Depends(_cookie_doc),
) -> AuthenticatedUser:
    """Verify the account and apply CSRF before protected route logic."""
    user = getattr(request.state, "chatbot_user", None)
    if user is None:
        user = _authenticate(request)
    response.headers["Cache-Control"] = "private, no-store"
    return user
