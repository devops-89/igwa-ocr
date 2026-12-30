"""Persist finalized Live transcripts using the shared chat-history repository."""

from backend.tenancy import read_scope
from backend import history_service
from backend.db import db_errors
from backend.history_context import generate_title
from backend.history_repo import DuplicateKeyError
from backend.service import APIError


def open_conversation(user, conversation_id, *, request_id=None):
    with db_errors():
        repo = history_service._repo()
        return history_service.resolve_conversation(repo, user, conversation_id, request_id=request_id)


def load_context(user, conversation_id, include_case_data):
    with db_errors():
        repo = history_service._repo()
        doc = history_service.resolve_conversation(repo, user, conversation_id)
        case_linked = any(doc.get(key) for key in ("case_id", "document_id", "case_context"))
        ocr_scope = {"conversation_id": doc["_id"], **read_scope(user.user_id), "user_id": user.user_id,
                     "source": "ocr", "type": "ocr_result", "status": "completed"}
        has_ocr = repo.messages.find_one(ocr_scope, {"_id": 1}) is not None
        if (case_linked or has_ocr) and not include_case_data:
            return {}
        history, summary = history_service._build_context(
            repo, user.user_id, doc, doc.get("next_sequence", 1),
        )
        # Case records and OCR excerpts are retrieved on demand through authorized tools.
        return {"summary": (summary or "")[:1500], "messages": history}



def persist(user, conversation_id, turn_key, item):
    owner = user.user_id
    role = item["type"].split(".")[1]
    text = item["text"].strip()
    with db_errors("history_write_failed"):
        repo = history_service._repo()
        cid = history_service.resolve_conversation(repo, user, conversation_id)["_id"]
        stored = repo.find_by_request(owner, cid, role, turn_key)
        if stored is None:
            question = repo.find_by_request(owner, cid, "user", turn_key) if role == "assistant" else None
            if question:
                sequence = question["sequence_number"] + 1
            else:
                sequence = repo.allocate_sequences(owner, cid, 2 if role == "user" else 1)
            if sequence is None:
                raise APIError(404, "conversation_not_found", "Conversation not found.")
            try:
                stored = repo.new_message(
                    owner, cid, role=role, content=text, sequence_number=sequence,
                    request_id=turn_key, source="voice",
                    status="cancelled" if item.get("interrupted") else "completed",
                )
            except DuplicateKeyError:
                stored = repo.find_by_request(owner, cid, role, turn_key)
                if stored is None:
                    raise
        if role == "user":
            repo.set_auto_title(owner, cid, generate_title(stored["content"]))
        repo.touch(owner, cid, at=stored["updated_at"])
        return stored["sequence_number"]


def recent_messages(user, conversation_id):
    with db_errors():
        repo = history_service._repo()
        doc = history_service.resolve_conversation(repo, user, conversation_id)
        rows = repo.completed_before(user.user_id, doc["_id"], doc.get("next_sequence", 1), 10)
        return list(reversed(rows))
