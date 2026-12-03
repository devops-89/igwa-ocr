"""``/python/chat/conversations`` routes. All require a verified bearer token; ownership is enforced in the service."""

from fastapi import APIRouter, Depends, Query

from backend import history_service as svc
from backend.csrf import WRITE_OPENAPI
from backend.auth import AUTH_RESPONSES, AuthenticatedRoute, AuthenticatedUser, require_user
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


@router.get("", response_model=ConversationListEnvelope)
def list_conversations(
    limit: int | None = Query(default=None, description="Page size (server default and maximum are configurable)."),
    cursor: str | None = Query(default=None, max_length=512, description="`next_cursor` from the previous page."),
    q: str | None = Query(default=None, max_length=100, description="Case-insensitive title search."),
    user: AuthenticatedUser = Depends(require_user),
):
    return {"success": True, "data": svc.list_conversations(user, limit=limit, cursor=cursor, query=q)}


@router.get("/{conversation_id}", response_model=ConversationEnvelope)
def get_conversation(conversation_id: str, user: AuthenticatedUser = Depends(require_user)):
    return {"success": True, "data": svc.get_conversation(user, conversation_id)}


@router.get("/{conversation_id}/messages", response_model=MessageListEnvelope)
def list_messages(
    conversation_id: str,
    limit: int | None = Query(default=None, description="Number of messages per page."),
    cursor: str | None = Query(default=None, max_length=512, description="`next_cursor` to load older messages."),
    user: AuthenticatedUser = Depends(require_user),
):
    return {"success": True, "data": svc.list_messages(user, conversation_id, limit=limit, cursor=cursor)}


@router.patch("/{conversation_id}", response_model=ConversationEnvelope, openapi_extra=WRITE_OPENAPI)
def rename_conversation(
    conversation_id: str, body: ConversationRename, user: AuthenticatedUser = Depends(require_user)
):
    return {"success": True, "data": svc.rename_conversation(user, conversation_id, body.title)}


@router.delete("/{conversation_id}", response_model=DeleteEnvelope, openapi_extra=WRITE_OPENAPI)
def delete_conversation(conversation_id: str, user: AuthenticatedUser = Depends(require_user)):
    return {"success": True, "data": svc.delete_conversation(user, conversation_id)}
