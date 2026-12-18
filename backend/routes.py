"""HTTP routes and application factory for the chatbot API."""

import hmac
import json
import logging
import uuid

from contextlib import asynccontextmanager

from fastapi import APIRouter, Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from backend import csrf, db, history_service
from backend.auth import AUTH_RESPONSES, AuthenticatedRoute, AuthenticatedUser, require_user
from backend.config import API_PREFIX, get_settings
from backend.history_repo import parse_object_id
from backend.history_routes import router as conversation_router
from backend.schema import (
    ChatRequest,
    ChatResponse,
    HealthResponse,
    SessionListResponse,
)
from backend.service import (
    APIError,
    chat,
    get_session,
    is_rag_loaded,
    list_sessions,
)

logger = logging.getLogger("chatbot.api")


def require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    expected = get_settings().chatbot_api_key
    if expected and (not x_api_key or not hmac.compare_digest(x_api_key, expected)):
        raise APIError(401, "unauthorized", "A valid API key is required.")


chat_router = APIRouter(
    tags=["chat"], dependencies=[Depends(require_api_key)],
    responses={**AUTH_RESPONSES, 409: {"description": "Identifier, association or retry conflict"}},
    route_class=AuthenticatedRoute,
)
session_router = APIRouter(
    prefix="/chat/sessions",
    tags=["sessions"],
    responses=AUTH_RESPONSES,
    route_class=AuthenticatedRoute,
    dependencies=[Depends(require_api_key)],
)


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", str(uuid.uuid4()))


def _dispatch_chat(payload: ChatRequest, request: Request, user: AuthenticatedUser):
    explicit_conversation = "conversation_id" in payload.model_fields_set
    if payload.conversation_id is not None:
        parse_object_id(payload.conversation_id)
    if explicit_conversation and payload.session_id:
        raise APIError(400, "ambiguous_chat", "Provide either conversation_id or session_id.")
    if payload.session_id or (not explicit_conversation and not get_settings().chat_history_enabled):
        return chat(payload, _request_id(request), user_id=user.user_id)
    if not get_settings().chat_history_enabled:
        raise APIError(503, "history_disabled", "Persistent chat history is disabled.")
    return history_service.chat_turn(user, payload, _request_id(request))


@chat_router.post(
    "/chat",
    description=(
        "Create with a null or omitted conversation_id, or continue an owned chatbot, OCR or Case Diary "
        "conversation. MongoDB chat returns conversation_id and automatically loads authorized OCR context."
    ),
    openapi_extra=csrf.WRITE_OPENAPI,
    response_model=ChatResponse,
    response_model_exclude_none=True,
)
# @chat_router.post(
#     "/chat/",
#     description=(
#         "Create with a null or omitted conversation_id, or continue an owned chatbot, OCR or Case Diary "
#         "conversation. MongoDB chat returns conversation_id and automatically loads authorized OCR context."
#     ),
#     openapi_extra=csrf.WRITE_OPENAPI,
#     response_model=ChatResponse,
#     response_model_exclude_none=True,
# )/

def chat_v1(
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
    payload: ChatRequest = Body(
        ...,
        openapi_examples={
            "simple_chat": {
                "summary": "Simple legal chat",
                "description": "Send a direct legal question without external source context.",
                "value": {
                    "query": "What steps should police take after registering an FIR under BNSS?"
                },
            },
            "source_chat": {
                "summary": "Chat with Source Data",
                "description": "Provide source data (complaint, FIR, witness statement, or case facts) and ask a query based on it.",
                "value": {
                    "source": (
                        "Complainant alleges that on 15.01.2026 at 21:00 hrs, accused intercepted her vehicle, "
                        "snatched her purse containing Rs. 5000 and mobile phone, and threatened to kill her if reported."
                    ),
                    "query": "Which BNS sections are attracted and what immediate investigative steps must the IO take under BNSS?",
                },
            },
        },
    ),
):
    return _dispatch_chat(payload, request, user)


@session_router.get("", response_model=SessionListResponse)
def get_sessions(user: AuthenticatedUser = Depends(require_user)):
    return list_sessions(user.user_id)


@session_router.get("/{session_id}")
def get_saved_session(session_id: str, user: AuthenticatedUser = Depends(require_user)):
    return get_session(user.user_id, session_id)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if get_settings().preload_rag:
        from backend.service import get_rag_provider

        get_rag_provider()
    await run_in_threadpool(db.startup)
    try:
        yield
    finally:
        await run_in_threadpool(db.close_client)


def create_app() -> FastAPI:
    application = FastAPI(
        title="IGWA Legal Chatbot API",
        description=(
            "Authenticate with a Node.js Bearer access token or the accessToken cookie. "
            "For cookie-authenticated writes, send the csrf-token cookie and its decoded value "
            "in X-CSRF-TOKEN. The same CSRF pair is required for Bearer writes carrying that cookie."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )

    settings = get_settings()
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Request-ID", settings.csrf_header_name],
        expose_headers=["X-Request-ID"],
    )

    @application.middleware("http")
    async def attach_request_id(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID")
        if not request_id or len(request_id) > 128:
            request_id = str(uuid.uuid4())
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @application.middleware("http")
    async def sanitize_raw_json_middleware(request: Request, call_next):
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                body = await request.body()
                if body:
                    try:
                        json.loads(body)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        # Decode raw body permitting non-strict control characters (e.g. unescaped newlines/tabs)
                        decoded_text = body.decode("utf-8", errors="replace")
                        parsed = json.loads(decoded_text, strict=False)
                        # Re-encode into strictly valid standard JSON bytes
                        sanitized_body = json.dumps(parsed, ensure_ascii=False).encode("utf-8")
                        request._body = sanitized_body
                        if hasattr(request, "_json"):
                            delattr(request, "_json")

                        async def receive():
                            return {"type": "http.request", "body": sanitized_body, "more_body": False}

                        request._receive = receive
            except Exception:
                # If truly malformed syntax, allow downstream RequestValidationError to handle it
                pass

        return await call_next(request)

    @application.exception_handler(HTTPException)
    async def http_error_handler(request: Request, exc: HTTPException):
        detail = exc.detail
        if isinstance(detail, dict) and "code" in detail:
            body = {**detail, "request_id": _request_id(request)}
        else:
            body = {
                "code": "http_error",
                "message": str(detail),
                "request_id": _request_id(request),
            }
        headers = {"Cache-Control": "private, no-store", **(exc.headers or {})}
        return JSONResponse(status_code=exc.status_code, content=body, headers=headers)

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        errors = [
            {"field": ".".join(str(part) for part in error["loc"]), "message": error["msg"]}
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "code": "invalid_request",
                "message": "Request validation failed.",
                "errors": errors,
                "request_id": _request_id(request),
            },
        )

    @application.exception_handler(Exception)
    async def unexpected_error_handler(request: Request, exc: Exception):
        logger.error("Unhandled API error (%s).", type(exc).__name__)
        return JSONResponse(
            status_code=500,
            content={
                "code": "internal_error",
                "message": "An unexpected error occurred.",
                "request_id": _request_id(request),
            },
        )

    router = APIRouter(prefix=API_PREFIX)

    @router.get("/", include_in_schema=False)
    def root(request: Request):
        return RedirectResponse(url=request.url_for("swagger_ui_html"))

    @router.get("/chat/csrf-token", tags=["auth"],
                dependencies=[Depends(require_api_key)], responses=AUTH_RESPONSES)
    @router.get("/api/csrf-token", tags=["auth"],
                dependencies=[Depends(require_api_key)], responses=AUTH_RESPONSES)
    def csrf_token(user: AuthenticatedUser = Depends(require_user)):
        """Issue a short-lived CSRF token (``CSRF_MODE=signed_token``) for cookie-authenticated writes.

        Writes require both the CSRF cookie and the matching header.
        """
        token, expires = csrf.issue_token(user.user_id)
        return JSONResponse(
            {"success": True, "data": {"csrf_token": token, "header_name": get_settings().csrf_header_name,
                                       "expires_at": expires}},
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/health", tags=["health"], response_model=HealthResponse)
    def health():
        return {"status": "ok", "rag_loaded": is_rag_loaded()}

    router.include_router(chat_router)
    router.include_router(session_router)
    from backend.admin_history import router as admin_history_router
    router.include_router(admin_history_router, dependencies=[Depends(require_api_key)])
    router.include_router(conversation_router, dependencies=[Depends(require_api_key)])
    from backend.voice.routes import router as voice_router
    from backend.transcription.routes import router as transcription_router

    router.include_router(voice_router)
    router.include_router(transcription_router)
    application.include_router(router)
    from backend.voice.dashboard import router as voice_dashboard_router

    application.include_router(voice_dashboard_router)
    return application


app = create_app()
