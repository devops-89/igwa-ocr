"""Authenticated conversation history routes."""

import os
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response

from backend import history_service as svc
from backend.csrf import WRITE_OPENAPI
from backend.auth import AUTH_RESPONSES, AuthenticatedRoute, AuthenticatedUser, require_user
from backend.history_view import HistoryDetailEnvelope, HistoryListEnvelope
from backend.history_schema import (
    ConversationEnvelope,
    ConversationListEnvelope,
    ConversationRename,
    DeleteEnvelope,
    MessageListEnvelope,
)

router = APIRouter(
    prefix="/chat/conversations", tags=["conversations"],
    responses={**AUTH_RESPONSES, 409: {"description": "Stored conversation identifier is inconsistent"}}, route_class=AuthenticatedRoute,
)


def _diary_base_url(request: Request) -> str:
    return os.getenv("CHAT_DIARY_API_BASE_URL") or str(request.base_url)


@router.get(
    "", response_model=HistoryListEnvelope | ConversationListEnvelope, response_model_exclude_unset=True,
    description="Lists conversations with the case title and complainant name from associated FIR OCR metadata when available.",
)
def list_conversations(
    request: Request,
    format: Literal["flutter", "raw"] = Query(default="flutter"),
    limit: int | None = Query(default=None, description="Page size (server default and maximum are configurable)."),
    cursor: str | None = Query(default=None, max_length=512, description="`next_cursor` from the previous page."),
    q: str | None = Query(default=None, max_length=100, description="Case-insensitive title search."),
    user: AuthenticatedUser = Depends(require_user),
):
    raw = format == "raw"
    page = svc.list_conversations(
        user, limit=limit, cursor=cursor, query=q, base_url=None if raw else _diary_base_url(request),
    )
    if raw:
        return {"success": True, "data": page}
    data = {"success": True, "status_code": 200, "data": page["conversations"]}
    if page["has_more"]:
        data.update(next_cursor=page["next_cursor"], has_more=True)
    return data


@router.get("/{conversation_id}", response_model=ConversationEnvelope)
def get_conversation(conversation_id: str, user: AuthenticatedUser = Depends(require_user)):
    return {"success": True, "data": svc.get_conversation(user, conversation_id)}


@router.get("/{conversation_id}/messge", response_model=HistoryDetailEnvelope, include_in_schema=False)
@router.get("/{conversation_id}/messages", response_model=HistoryDetailEnvelope | MessageListEnvelope)
def list_messages(
    conversation_id: str,
    request: Request,
    response: Response,
    format: Literal["flutter", "raw"] = Query(default="flutter"),
    limit: int | None = Query(default=None, description="Number of messages per page in raw format."),
    cursor: str | None = Query(default=None, max_length=512, description="`next_cursor` to load older messages in raw format."),
    user: AuthenticatedUser = Depends(require_user),
):
    original_pdfs = request.url.path.endswith("/messages")
    if original_pdfs:
        response.headers["Cache-Control"] = "private, no-store"
    if format == "raw" and original_pdfs:
        return {"success": True, "data": svc.list_messages(user, conversation_id, limit=limit, cursor=cursor)}
    return {"success": True, "status_code": 200,
            "data": svc.conversation_turns(user, conversation_id, _diary_base_url(request),
                                           original_pdfs=original_pdfs)}


@router.patch("/{conversation_id}", response_model=ConversationEnvelope, openapi_extra=WRITE_OPENAPI)
def rename_conversation(
    conversation_id: str, body: ConversationRename, user: AuthenticatedUser = Depends(require_user)
):
    return {"success": True, "data": svc.rename_conversation(user, conversation_id, body.title)}


@router.delete("/{conversation_id}", response_model=DeleteEnvelope, openapi_extra=WRITE_OPENAPI)
def delete_conversation(conversation_id: str, user: AuthenticatedUser = Depends(require_user)):
    return {"success": True, "data": svc.delete_conversation(user, conversation_id)}
