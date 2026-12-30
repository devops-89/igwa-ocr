"""Persistent, user-scoped chat history: conversation CRUD and the chat turn lifecycle.

Turn lifecycle (no database transaction is held while the LLM runs):

1. resolve/create the conversation (ownership enforced by ``user_id`` in every query)
2. idempotently store the user message and a ``processing`` assistant placeholder; both
   sequence numbers are reserved with one atomic ``$inc``
3. load bounded context from *this* conversation only
4. run guardrails + the existing RAG pipeline
5. mark the assistant message ``completed`` (or ``failed``/``cancelled``) and update the conversation
"""

import hashlib
import json
import logging
import time
import uuid
from typing import Any

from backend import service as base_service
from backend.config import get_settings
from backend.db import db_errors, get_db
from backend.auth import AuthenticatedUser
from backend.tenancy import tenant_id
from backend.guardrails import GUARDRAIL_REFUSAL_MESSAGE, is_degenerate_output, is_police_investigation_query
from backend.history_context import (
    DEFAULT_TITLE,
    estimate_tokens,
    conversation_scenario,
    generate_title,
    select_context,
    update_summary,
)
from backend.history_schema import TimelineEvent
from backend.history_pdf import pdf_fields, pdf_reference
from backend.history_view import HistoryView
from backend.history_repo import (
    DuplicateKeyError,
    HistoryRepo,
    conversation_public,
    message_public,
    parse_object_id,
    validate_conversation_identifier,
)
from backend.ocr_context import is_document_question, load_ocr_context
from backend.resource_access import allowed_case_ids, authorize_references, authorize_saved
from backend.schema import ChatRequest
from backend.service import APIError

logger = logging.getLogger("chatbot.history")


def _repo() -> HistoryRepo:
    return HistoryRepo(get_db())


def _not_found() -> APIError:
    return APIError(404, "conversation_not_found", "Conversation not found.")


def _page_size(limit: int | None) -> int:
    settings = get_settings()
    if limit is None:
        return min(settings.chat_default_page_size, settings.chat_max_page_size)
    if not 1 <= limit <= settings.chat_max_page_size:
        raise APIError(422, "invalid_pagination", f"limit must be between 1 and {settings.chat_max_page_size}.")
    return limit


# ---------------------------------------------------------------------
# Conversation CRUD
# ---------------------------------------------------------------------

def create_conversation(
    repo: HistoryRepo, user: AuthenticatedUser, *, request_id: str | None = None,
    case_id: str | None = None, document_id: str | None = None,
) -> dict[str, Any]:
    case_id = authorize_references(user.user_id, case_id, document_id)
    try:
        doc = repo.create_conversation(
            user.user_id, title=DEFAULT_TITLE, title_source="default", creation_request_id=request_id,
            case_id=case_id, document_id=document_id,
        )
    except DuplicateKeyError as exc:
        raise APIError(409, "request_id_conflict", "This request_id was already used for another conversation.") from exc
    if doc["is_deleted"]:
        raise _not_found()
    authorize_saved(user.user_id, doc)
    validate_conversation_identifier(doc)
    return doc


def _conversation_public(repo: HistoryRepo, user: AuthenticatedUser, doc: dict) -> dict:
    # A write can fail between message persistence and updating the conversation.
    return {**conversation_public(doc), "message_count": repo.message_count(user.user_id, doc["_id"])}


def list_conversations(
    user: AuthenticatedUser, *, limit: int | None, cursor: str | None, query: str | None,
    base_url: str | None = None,
) -> dict[str, Any]:
    size = _page_size(limit)
    with db_errors():
        repo = _repo()
        docs, next_cursor, has_more = repo.list_conversations(
            user.user_id, limit=size, cursor=cursor, query=(query or "").strip() or None,
            case_ids=allowed_case_ids(user.user_id), visible=lambda doc: _references_visible(user, doc),
        )
        view = HistoryView(repo, user.user_id, base_url) if base_url is not None else None
        conversations = serialize_conversations(repo, user.user_id, docs, view)
    return {
        "conversations": conversations,
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


def serialize_conversations(repo, owner, docs, view, *, max_refs=None):
    counts = repo.message_counts(owner, [doc["_id"] for doc in docs]) if docs else {}
    metadata = repo.fir_ocr_metadata(
        owner, {doc["_id"]: doc["case_id"] for doc in docs if doc.get("case_id")}, max_refs=max_refs,
    )

    def ocr_fields(doc):
        fields = metadata.get(doc["_id"], {})
        return {"case_title": fields.get("title"), "complainant_name": fields.get("complainant_name")}

    if view is None:
        conversations = [
            {**conversation_public(doc), "message_count": counts.get(doc["_id"], 0), **ocr_fields(doc)}
            for doc in docs
        ]
    else:
        conversations = []
        for doc in docs:
            case = view.case(doc.get("case_id"))
            if doc.get("case_id") and case is None:
                continue
            diary = view.diary(str(case["_id"])) if case else None
            conversations.append({**view.summary(doc, counts.get(doc["_id"], 0), case, diary), **ocr_fields(doc)})
    return conversations


def _references_visible(user: AuthenticatedUser, record: dict) -> bool:
    try:
        authorize_saved(user.user_id, record)
    except APIError as exc:
        if exc.status_code != 404:
            raise
        return False
    return True


def _owned_conversation(repo: HistoryRepo, user: AuthenticatedUser, conversation_id: str) -> dict[str, Any]:
    doc = repo.get_conversation(user.user_id, parse_object_id(conversation_id))
    if doc is None:  # missing, deleted and someone else's are indistinguishable by design
        raise _not_found()
    authorize_saved(user.user_id, doc)
    validate_conversation_identifier(doc)
    return doc


def get_conversation(user: AuthenticatedUser, conversation_id: str) -> dict[str, Any]:
    with db_errors():
        repo = _repo()
        return _conversation_public(repo, user, _owned_conversation(repo, user, conversation_id))


def conversation_turns(
    user: AuthenticatedUser, conversation_id: str, base_url: str, *, original_pdfs: bool = False,
) -> dict[str, Any]:
    with db_errors():
        repo = _repo()
        doc = _owned_conversation(repo, user, conversation_id)
        return HistoryView(repo, user.user_id, base_url).detail(doc, original_pdfs=original_pdfs)


def list_messages(
    user: AuthenticatedUser, conversation_id: str, *, limit: int | None, cursor: str | None
) -> dict[str, Any]:
    size = _page_size(limit)
    with db_errors():
        repo = _repo()
        conversation = _owned_conversation(repo, user, conversation_id)
        docs, next_cursor, has_more = repo.list_messages(
            user.user_id, conversation["_id"], limit=size, cursor=cursor
        )
        view = HistoryView(repo, user.user_id, "")
        messages = serialize_messages(view, conversation, docs)
    return {"messages": messages, "next_cursor": next_cursor, "has_more": has_more}


def serialize_messages(view, conversation, docs):
    messages = [
        {**message_public(doc), "data": view.message_data(conversation.get("case_id"), doc)}
        for doc in docs
    ]
    references = [pdf_reference(message) for message in messages]
    originals = pdf_fields(view.owner, conversation["_id"], references)
    for message, reference in zip(messages, references):
        if reference:
            message["data"].update(originals[reference])
    return messages


def rename_conversation(user: AuthenticatedUser, conversation_id: str, title: str) -> dict[str, Any]:
    with db_errors():
        repo = _repo()
        owned = _owned_conversation(repo, user, conversation_id)
        doc = repo.rename(user.user_id, owned["_id"], title)
        if doc is None:
            raise _not_found()
        return _conversation_public(repo, user, doc)


def delete_conversation(user: AuthenticatedUser, conversation_id: str) -> dict[str, Any]:
    """Soft delete: the data is retained but unreachable through every user-facing API."""
    with db_errors():
        repo = _repo()
        owned = _owned_conversation(repo, user, conversation_id)
        deleted = repo.soft_delete(user.user_id, owned["_id"])
    if not deleted:
        raise _not_found()
    return {"conversation_id": str(owned["_id"]), "deleted": True}


# ---------------------------------------------------------------------
# Chat turn
# ---------------------------------------------------------------------

def resolve_conversation(
    repo: HistoryRepo, user: AuthenticatedUser, conversation_id: str | None, *,
    request_id: str | None = None, case_id: str | None = None, document_id: str | None = None,
) -> dict[str, Any]:
    """Resolve an owned conversation for chat or a trusted module operation."""
    if user.tenant_id != tenant_id():
        raise _not_found()
    if conversation_id is None:
        return create_conversation(repo, user, request_id=request_id, case_id=case_id, document_id=document_id)

    return _owned_conversation(repo, user, conversation_id)


def associate_references(
    repo: HistoryRepo, user: AuthenticatedUser, conversation: dict,
    case_id: str | None, document_id: str | None,
) -> dict:
    if case_id is None and document_id is None:
        return conversation
    for _ in range(3):
        old_case, old_document = conversation.get("case_id"), conversation.get("document_id")
        canonical_case = authorize_references(
            user.user_id, case_id if case_id is not None else old_case, document_id,
        )
        if old_case is not None and canonical_case != old_case:
            raise APIError(409, "case_association_conflict", "Conversation is linked to a different case.")
        if old_document is not None and document_id is not None and old_document != document_id:
            raise APIError(409, "document_association_conflict", "Conversation is linked to different evidence.")
        document_id = document_id if document_id is not None else old_document
        if (canonical_case, document_id) == (old_case, old_document):
            return conversation
        updated = repo.associate(user.user_id, conversation, canonical_case, document_id)
        if updated is not None:
            return updated
        conversation = _owned_conversation(repo, user, str(conversation["_id"]))
    raise APIError(409, "association_conflict", "The conversation associations changed. Retry the request.")


def record_event(
    user: AuthenticatedUser, conversation_id: str | None, event: TimelineEvent, *, operation_id: str,
) -> dict:
    """Append an authorized, display-only event from a trusted module. Modules authorize their own resources."""
    if not operation_id or len(operation_id) > 128:
        raise ValueError("operation_id must contain between 1 and 128 characters")
    key = f"{event.source}/{operation_id}"
    with db_errors("history_write_failed"):
        repo = _repo()
        conversation = resolve_conversation(
            repo, user, conversation_id, request_id=key,
            case_id=event.references.get("case_id"), document_id=event.references.get("document_id"),
        )
        conversation = associate_references(
            repo, user, conversation, event.references.get("case_id"), event.references.get("document_id"),
        )
        cid = conversation["_id"]
        values = event.model_dump()
        stored = repo.find_by_request(user.user_id, cid, event.role, key)
        if stored is None:
            sequence = repo.allocate_sequences(user.user_id, cid, 1)
            if sequence is None:
                raise _not_found()
            try:
                stored = repo.new_message(user.user_id, cid, sequence_number=sequence, request_id=key, **values)
            except DuplicateKeyError:
                stored = repo.find_by_request(user.user_id, cid, event.role, key)
        if stored is None or any(stored.get(field) != value for field, value in values.items()):
            raise APIError(409, "request_id_reused", "This operation ID was already used with a different event.")
        _owned_conversation(repo, user, str(cid))
        repo.touch(user.user_id, cid, at=stored["updated_at"])
        return message_public(stored)


def _begin_turn(
    repo: HistoryRepo, user_id: str, conversation_id: Any, query: str, key: str, fingerprint: str
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Idempotently create (or find) the user message and its assistant message for ``key``.

    Returns ``("run" | "replay", user_message, assistant_message)``.
    """
    timeout = get_settings().chat_processing_timeout_seconds
    for _ in range(3):  # a few passes cover losing a race against a concurrent retry of the same request
        user_msg = repo.find_by_request(user_id, conversation_id, "user", key)
        if user_msg is None:
            first = repo.allocate_sequences(user_id, conversation_id, 2)
            if first is None:
                raise _not_found()
            try:
                user_msg = repo.new_message(
                    user_id, conversation_id, role="user", content=query,
                    sequence_number=first, request_id=key, status="completed", request_fingerprint=fingerprint,
                )
            except DuplicateKeyError:
                continue
        if user_msg["content"] != query or user_msg.get("request_fingerprint", fingerprint) != fingerprint:
            raise APIError(409, "request_id_reused", "This request_id was already used with a different message.")

        assistant = repo.find_by_request(user_id, conversation_id, "assistant", key)
        if assistant is None:
            repo.touch(user_id, conversation_id, at=user_msg["created_at"])
            try:
                assistant = repo.new_message(
                    user_id, conversation_id, role="assistant", content="",
                    sequence_number=user_msg["sequence_number"] + 1, request_id=key, status="processing",
                )
            except DuplicateKeyError:
                continue
            return "run", user_msg, assistant

        if assistant["status"] == "completed":
            return "replay", user_msg, assistant
        claimed = repo.claim_assistant(user_id, assistant["_id"], timeout)
        if claimed is None:
            raise APIError(409, "request_in_progress", "This request is already being processed.")
        return "run", user_msg, claimed

    raise APIError(409, "request_in_progress", "This request is already being processed.")


def _build_context(
    repo: HistoryRepo, user_id: str, conversation: dict[str, Any], user_sequence: int, ocr_tokens: int = 0
) -> tuple[list[dict[str, Any]], str | None]:
    """Bounded history of this conversation (only answered, completed turns) and its rolling summary."""
    settings = get_settings()
    docs = repo.completed_before(user_id, conversation["_id"], user_sequence, settings.chat_context_max_messages)
    history = select_context(
        docs,
        max_messages=settings.chat_context_max_messages,
        max_tokens=settings.chat_context_max_tokens - ocr_tokens,
    )
    summary = conversation.get("summary")

    # Questions that fell out of the window are folded into a short deterministic summary (no LLM call).
    window_start = history[0]["sequence_number"] if history else user_sequence
    summarised_upto = conversation.get("summary_upto_sequence", 0)
    if window_start - 1 > summarised_upto:
        older = repo.user_messages_between(user_id, conversation["_id"], summarised_upto, window_start)
        if older:
            summary = update_summary(summary, [m["content"] for m in older])
            repo.save_summary(user_id, conversation["_id"], summary, window_start - 1)
    return history, summary


def _response_from_assistant(
    conversation: dict[str, Any], user_msg: dict[str, Any], assistant: dict[str, Any], *, replayed: bool = False
) -> dict[str, Any]:
    meta = assistant.get("metadata") or {}
    case_context = conversation.get("case_context")
    return {
        "success": True,
        "conversation_id": str(conversation["_id"]),
        "conversation_title": conversation["title"],
        "user_message_id": str(user_msg["_id"]),
        "assistant_message_id": str(assistant["_id"]),
        "answer": assistant.get("content", ""),
        "sources": meta.get("sources") or [],
        "warn": bool(meta.get("warn", False)),
        "guardrail": bool(meta.get("guardrail", False)),
        "source": case_context,
        "case_facts": case_context,
        "model": meta.get("model"),
        "replayed": True if replayed else None,
    }


def _generate(
    payload: ChatRequest, conversation: dict[str, Any], history: list[dict[str, Any]],
    summary: str | None, ocr_context: str | None = None,
) -> dict[str, Any]:
    """Guardrails + RAG. Pure compute: no database access, so no connection/transaction is held."""
    context = base_service.build_case_context(payload) or conversation.get("case_context")
    chat_history = [{"role": m["role"], "content": m["content"]} for m in history]

    if context:
        scenario = context + (f"\n\nCONVERSATION SUMMARY:\n{summary}" if summary and not payload.summary else "")
        follow_up: str | None = payload.query
    else:
        prior = conversation_scenario(summary, history)
        scenario = prior or payload.query
        follow_up = payload.query if prior else None

    ocr_guardrail_context = ocr_context if is_document_question(payload.query) else None
    guardrail_text = " ".join([payload.query, context or "", ocr_guardrail_context or "",
                               *(m["content"] for m in chat_history)])
    if not is_police_investigation_query(guardrail_text):
        return {"answer": GUARDRAIL_REFUSAL_MESSAGE, "sources": [], "warn": False, "guardrail": True,
                "model": None, "context": context}

    answer, retrieved, provider = base_service.get_rag_provider().analyze_gemini(
        scenario,
        follow_up=follow_up,
        allow_groq_fallback=True,
        chat_history=chat_history,
        max_output_tokens=base_service.get_output_token_limit(payload.query, has_case_context=bool(context or ocr_context)),
        **({"ocr_context": ocr_context} if ocr_context else {}),
    )
    return {
        "answer": answer,
        "sources": base_service.format_sources(retrieved),
        "warn": is_degenerate_output(answer),
        "guardrail": False,
        "model": provider,
        "context": context,
    }


def _safe_end(repo: HistoryRepo, user_id: str, assistant: dict, status: str, error_type: str) -> None:
    try:
        repo.end_assistant(user_id, assistant["_id"], assistant["attempt_id"], status, {"error_type": error_type})
    except Exception:  # noqa: BLE001 - never mask the original failure
        logger.error("Could not record %s status for an assistant message.", status)


def chat_turn(user: AuthenticatedUser, payload: ChatRequest, http_request_id: str) -> dict[str, Any]:
    key = payload.request_id or uuid.uuid4().hex
    fingerprint = hashlib.sha256(json.dumps(
        payload.model_dump(mode="json", exclude={"conversation_id", "session_id", "request_id"}),
        sort_keys=True,
    ).encode()).hexdigest()
    started = time.perf_counter()

    with db_errors():
        repo = _repo()
        conversation = resolve_conversation(
            repo, user, payload.conversation_id, request_id=payload.request_id,
            case_id=payload.case_id, document_id=payload.document_id,
        )
    cid = conversation["_id"]
    try:
        return _run_turn(repo, user, conversation, payload, key, fingerprint, http_request_id, started)
    except APIError as exc:
        if exc.status_code in {409, 502, 503}:
            exc.detail["conversation_id"] = str(cid)
        raise


def _run_turn(
    repo: HistoryRepo, user: AuthenticatedUser, conversation: dict, payload: ChatRequest,
    key: str, fingerprint: str, http_request_id: str, started: float,
) -> dict:
    cid = conversation["_id"]
    owner = user.user_id
    assistant = None
    try:
        with db_errors():
            if payload.case_id is not None or payload.document_id is not None:
                existing = repo.find_by_request(owner, cid, "user", key)
                if existing and (
                    existing["content"] != payload.query
                    or existing.get("request_fingerprint", fingerprint) != fingerprint
                ):
                    raise APIError(409, "request_id_reused", "This request_id was already used with a different message.")
            conversation = associate_references(repo, user, conversation, payload.case_id, payload.document_id)
            mode, user_msg, assistant = _begin_turn(repo, owner, cid, payload.query, key, fingerprint)
            if mode == "replay":
                if user_msg.get("request_fingerprint"):
                    _finish_conversation(repo, user, payload, user_msg, assistant)
                else:
                    repo.touch(owner, cid, at=assistant["updated_at"])
                return _response_from_assistant(
                    _owned_conversation(repo, user, str(cid)), user_msg, assistant, replayed=True,
                )
            conversation = _owned_conversation(repo, user, str(cid))
            ocr_context = load_ocr_context(
                repo, owner, cid, payload.query, user_msg["sequence_number"],
                max_tokens=get_settings().chat_context_max_tokens // 2,
            )
            history, summary = _build_context(
                repo, owner, conversation, user_msg["sequence_number"], estimate_tokens(ocr_context or ""),
            )
    except APIError:
        if assistant is not None and assistant["status"] == "processing":
            _safe_end(repo, owner, assistant, "failed", "HistoryWriteFailed")
        raise

    try:
        result = _generate(payload, conversation, history, summary, ocr_context)
    except BaseException as exc:  # record cancellation and preserve the original exception
        is_error = isinstance(exc, Exception)
        _safe_end(repo, owner, assistant, "failed" if is_error else "cancelled", type(exc).__name__)
        base_service._audit(http_request_id, "chat.failed", error_type=type(exc).__name__)
        if not is_error:
            raise
        logger.warning("Chat analysis failed (%s).", type(exc).__name__)
        raise APIError(502, "upstream_failure", "The chatbot could not complete this request.") from exc

    metadata = {
        "model": result["model"],
        "sources": result["sources"],
        "guardrail": result["guardrail"],
        "warn": result["warn"],
        "input_tokens": None,
        "output_tokens": None,
        "response_time_ms": int((time.perf_counter() - started) * 1000),
    }
    try:
        with db_errors("history_write_failed"):
            _owned_conversation(repo, user, str(cid))
            stored = repo.complete_assistant(owner, assistant["_id"], assistant["attempt_id"], result["answer"], metadata)
            if stored is None:
                raise APIError(409, "request_in_progress", "This request was reclaimed by another attempt.")
            _finish_conversation(repo, user, payload, user_msg, stored)
            conversation = _owned_conversation(repo, user, str(cid))
    except APIError:
        _safe_end(repo, owner, assistant, "failed", "HistoryWriteFailed")
        raise

    base_service._audit(
        http_request_id, "chat.completed",
        source_count=len(result["sources"]), guardrail=result["guardrail"], provider=result["model"],
    )
    return _response_from_assistant({**conversation, "case_context": result["context"]}, user_msg, stored)


def _finish_conversation(
    repo: HistoryRepo, user: AuthenticatedUser, payload: ChatRequest, user_msg: dict, assistant: dict,
) -> None:
    cid = user_msg["conversation_id"]
    owner = user.user_id
    repo.save_case_context(owner, cid, base_service.build_case_context(payload), user_msg["sequence_number"])
    repo.set_auto_title(owner, cid, generate_title(payload.query))
    repo.touch(owner, cid, at=assistant["updated_at"])
