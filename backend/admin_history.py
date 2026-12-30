"""Read-only history inspection. The authenticated actor never becomes the owner."""
from backend.tenancy import tenant_id
from backend.auth import identity
from uuid import UUID, uuid4
from collections import defaultdict, deque
from threading import Lock
from time import monotonic
from typing import Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from backend import history_service as svc
from backend.admin_view import AdminView
from backend.auth import ACTIVE_STATUS, AuthenticatedRoute, AuthenticatedUser, require_user
from backend.db import db_errors, get_db
from backend.history_repo import HistoryRepo
from backend.history_schema import ConversationListEnvelope, MessageListEnvelope
from backend.history_view import ConversationDetail, HistoryDetailEnvelope, HistoryListEnvelope, Turn
from backend.history_routes import _diary_base_url
from backend.service import APIError, _audit

_windows = defaultdict(deque)
_lock = Lock()
READS_PER_MINUTE = 60


def require_super_admin(user: AuthenticatedUser = Depends(require_user)):
    if user.role != "SUPER_ADMIN":
        raise APIError(403, "forbidden", "Super Admin access required.")
    return user


def _safe_id(value):
    return value if ObjectId.is_valid(value) else "-"


class AuditedRoute(AuthenticatedRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def audited(request: Request):
            status = 500
            try:
                response = await handler(request)
                status = response.status_code
                return response
            except HTTPException as exc:
                status = exc.status_code
                raise
            except RequestValidationError:
                status = 422
                raise
            finally:
                actor = getattr(request.state, "chatbot_user", None)
                await run_in_threadpool(
                    _audit, str(uuid4()), self.name, status=status,
                    actor_id=getattr(actor, "user_id", None),
                    target_id=getattr(request.state, "admin_history_target_id", "-"),
                    conversation_id=_safe_id(request.path_params.get("conversation_id")),
                )

        return audited


def target_owner(request: Request,
                 identity_id: UUID = Path(alias="identityId", description="Target user's IGWA identity UUID"),
                 admin: AuthenticatedUser = Depends(require_super_admin)):
    with _lock:
        now = monotonic()
        window = _windows[admin.user_id]
        while window and window[0] <= now - 60:
            window.popleft()
        if len(window) >= READS_PER_MINUTE:
            raise APIError(429, "rate_limited", "Too many history requests.",
                           headers={"Retry-After": str(int(window[0] + 60 - now) + 1)})
        window.append(now)
    with db_errors():
        # Check uniqueness before filtering out inactive or deleted accounts.
        matches = list(get_db().users.find(
            {"identityId": str(identity_id)}, {"_id": 1, "status": 1, "deletedAt": 1, "state": 1, "stateIsoCode": 1}
        ).limit(2))
    if len(matches) != 1:
        raise APIError(404, "user_not_found", "User not found.")
    target = matches[0]
    request.state.admin_history_target_id = str(target["_id"])
    if target.get("deletedAt") is not None or target.get("status") != ACTIVE_STATUS:
        raise APIError(404, "user_not_found", "User not found.")
    try:
        state, code = identity(target)
    except APIError:
        raise APIError(404, "user_not_found", "User not found.") from None
    if code != admin.tenant_id:
        raise APIError(404, "user_not_found", "User not found.")
    return AuthenticatedUser(request.state.admin_history_target_id, state, code, source="admin_history")


router = APIRouter(prefix="/chat/admin/user/{identityId}/conversations", tags=["admin history"],
                   route_class=AuditedRoute)


def _flutter(data, cursor, more):
    result = {"success": True, "status_code": 200, "data": data}
    if more:
        result.update(next_cursor=cursor, has_more=True)
    return result


@router.get("", response_model=HistoryListEnvelope | ConversationListEnvelope, response_model_exclude_unset=True)
def admin_conversations(request: Request, format: Literal["flutter", "raw"] = "flutter",
                        limit: int | None = None, cursor: str | None = Query(None, max_length=512),
                        q: str | None = Query(None, max_length=100),
                        owner: AuthenticatedUser = Depends(target_owner)):
    size = svc._page_size(limit)
    uid = owner.user_id
    with db_errors():
        repo = HistoryRepo(get_db())
        docs, token, more = repo.list_conversations(
            uid, limit=size, cursor=cursor, query=(q or "").strip(), case_ids=None,
            visible=lambda _: True,
        )
        view = AdminView(repo, uid, _diary_base_url(request), docs)
        docs = [d for d in docs if view.visible(d)]
        items = svc.serialize_conversations(
            repo, uid, docs, view if format == "flutter" else None, max_refs=size * 10,
        )
    if format == "raw":
        return {"success": True, "data": {"conversations": items, "next_cursor": token, "has_more": more}}
    return _flutter(items, token, more)


def _with_requests(repo, uid, cid, answers):
    if not answers:
        return []
    keys = [a["request_id"] for a in answers if a.get("request_id")]
    previous = [a["sequence_number"] - 1 for a in answers if not a.get("request_id")]
    requests = repo.messages.find({
        "conversation_id": cid, "tenantId": tenant_id(), "user_id": uid, "role": "user", "status": "completed",
        "$or": [{"request_id": {"$in": keys}}, {"sequence_number": {"$in": previous}}],
    }).limit(len(answers))
    return sorted([*requests, *answers], key=lambda m: m["sequence_number"])


class AdminTurn(Turn):
    action: Literal["ocr", "create_case_diary", "chat", "paraphrase", "case_progress", "upload_evidence", "lock_diary"]


class AdminDetail(ConversationDetail):
    turns: list[AdminTurn]


class AdminEnvelope(HistoryDetailEnvelope):
    data: AdminDetail
    next_cursor: str | None = None
    has_more: bool = False


@router.get("/{conversation_id}/messages", response_model=AdminEnvelope | MessageListEnvelope,
            response_model_exclude_unset=True)
def admin_messages(request: Request, conversation_id: str, format: Literal["flutter", "raw"] = "flutter",
                   limit: int | None = None, cursor: str | None = Query(None, max_length=512),
                   owner: AuthenticatedUser = Depends(target_owner)):
    size = svc._page_size(limit)
    uid = owner.user_id
    with db_errors():
        repo = HistoryRepo(get_db())
        doc = svc._owned_conversation(repo, owner, conversation_id)
        messages, token, more = repo.list_messages(
            uid, doc["_id"], limit=size, cursor=cursor, completed_answers=format == "flutter",
        )
        if format == "flutter":
            messages = _with_requests(repo, uid, doc["_id"], messages)
        view = AdminView(repo, uid, _diary_base_url(request), [doc], messages)
        if format == "raw":
            return {"success": True, "data": {"messages": svc.serialize_messages(view, doc, messages),
                                              "next_cursor": token, "has_more": more}}
        return _flutter(view.detail(doc, original_pdfs=True, messages=messages), token, more)

