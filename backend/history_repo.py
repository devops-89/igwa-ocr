"""MongoDB access for conversations and messages.

Every query is scoped by ``user_id`` (taken from the verified token, never from
the client) and, for conversations, ``is_deleted: False``. IDs are converted to
``ObjectId`` and cursors are decoded into typed values, so request data can never
inject Mongo operators into a filter.
"""

from backend.tenancy import read_scope, tenant_id
import base64
import json
import re
from collections.abc import Callable
from itertools import islice
from datetime import datetime, timedelta, timezone
from typing import Any

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from backend.db import CONVERSATIONS, MESSAGES
from backend.history_schema import MessageRole, MessageSource, MessageStatus, MessageType
from backend.resource_access import _case_filter
from backend.service import APIError

__all__ = ["DuplicateKeyError", "HistoryRepo", "parse_object_id", "utcnow"]


def utcnow() -> datetime:
    """Timezone-aware UTC "now" truncated to milliseconds (BSON precision) so cursors compare exactly."""
    now = datetime.now(timezone.utc)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _fir_number(value) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"^fir\s*[:#/-]?\s*", "", value.strip(), flags=re.IGNORECASE).replace(" ", "").casefold()


def parse_object_id(value: str | None, *, code: str = "conversation_not_found") -> ObjectId:
    """Malformed IDs get the same 404 as unknown ones, so IDs cannot be probed."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{24}", value):
        raise APIError(404, code, "Conversation not found.")
    return ObjectId(value)


def _encode_cursor(payload: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> dict[str, Any]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise APIError(400, "invalid_cursor", "The pagination cursor is invalid.") from exc


# ---------------------------------------------------------------------
# Public (API-facing) projections
# ---------------------------------------------------------------------

def validate_conversation_identifier(doc: dict[str, Any]) -> None:
    if "conversation_id" in doc and doc["conversation_id"] != str(doc["_id"]):
        raise APIError(409, "conversation_id_conflict", "Conversation identifier is inconsistent.")


def conversation_public(doc: dict[str, Any]) -> dict[str, Any]:
    validate_conversation_identifier(doc)
    return {
        "conversation_id": str(doc["_id"]),
        "title": doc["title"],
        "summary": doc.get("summary"),
        "message_count": doc.get("message_count", 0),
        "created_at": _aware(doc["created_at"]),
        "updated_at": _aware(doc["updated_at"]),
        "last_message_at": _aware(doc["last_message_at"]),
    }


def message_public(doc: dict[str, Any]) -> dict[str, Any]:
    metadata = dict(doc.get("metadata") or {})
    return {
        "message_id": str(doc["_id"]),
        "conversation_id": str(doc["conversation_id"]),
        "role": doc["role"],
        "type": doc.get("type", "text"),
        "source": doc.get("source", "chatbot"),
        "data": doc.get("data") or {},
        "references": doc.get("references") or {},
        "content": doc.get("content", ""),
        "sequence_number": doc["sequence_number"],
        "status": doc["status"],
        "request_id": doc.get("request_id"),
        "sources": metadata.get("sources") or [],
        "metadata": {k: v for k, v in metadata.items() if k != "sources"},
        "created_at": _aware(doc["created_at"]),
        "updated_at": _aware(doc["updated_at"]),
    }


class HistoryRepo:
    def __init__(self, db: Database):
        self.database = db
        self.conversations = db[CONVERSATIONS]
        self.messages = db[MESSAGES]

    # ------------------------------ conversations ------------------------------

    def create_conversation(
        self,
        user_id: str,
        *,
        title: str,
        title_source: str,
        creation_request_id: str | None = None,
        case_id: str | None = None,
        document_id: str | None = None,
    ) -> dict[str, Any]:
        now = utcnow()
        oid = ObjectId()
        fields = {
            "_id": oid,
            "conversation_id": str(oid),
            "chat_type": "case_diary" if case_id else "query",
            "title": title,
            "title_source": title_source,  # default | auto | manual - auto titles never overwrite manual ones
            "summary": None,
            "summary_upto_sequence": 0,
            "case_context": None,
            "case_id": case_id,
            "document_id": document_id,
            "message_count": 0,
            "next_sequence": 1,
            "created_at": now,
            "updated_at": now,
            "last_message_at": None,
            "deleted_at": None,
        }
        if creation_request_id is None:
            doc = {"tenantId": tenant_id(), "user_id": user_id, "is_deleted": False, **fields}
            self.conversations.insert_one(doc)
            return doc

        # Atomic get-or-create so a retried "new conversation" request cannot create two.
        key = {"tenantId": tenant_id(), "user_id": user_id, "creation_request_id": f"{tenant_id()}/{creation_request_id}"}
        fields["is_deleted"] = False
        for attempt in range(2):
            try:
                return self.conversations.find_one_and_update(
                    key, {"$setOnInsert": fields}, upsert=True, return_document=ReturnDocument.AFTER
                )
            except DuplicateKeyError:
                if attempt:
                    raise
        raise AssertionError("unreachable")

    def get_conversation(self, user_id: str, conversation_id: ObjectId) -> dict[str, Any] | None:
        return self.conversations.find_one({"_id": conversation_id, **read_scope(user_id), "user_id": user_id, "is_deleted": False})

    def list_conversations(
        self, user_id: str, *, limit: int, cursor: str | None, query: str | None, case_ids: list[str] | None,
        visible: Callable[[dict[str, Any]], bool]
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        filt: dict[str, Any] = {
            **read_scope(user_id), "user_id": user_id, "is_deleted": False,
        }
        if case_ids is not None:
            filt.setdefault("$and", []).append({"$or": [{"case_id": None, "document_id": None}, {"case_id": {"$in": case_ids}}]})
        if query:
            filt["title"] = {"$regex": re.escape(query), "$options": "i"}  # escaped: literal text only
        if cursor:
            payload = _decode_cursor(cursor)
            try:
                at = datetime.fromtimestamp(int(payload["t"]) / 1000, tz=timezone.utc) if payload["t"] is not None else None
                oid = ObjectId(str(payload["i"]))
            except (KeyError, TypeError, ValueError, OverflowError, InvalidId) as exc:
                raise APIError(400, "invalid_cursor", "The pagination cursor is invalid.") from exc
            filt["$or"] = [{"last_message_at": at, "_id": {"$lt": oid}}]
            if at is not None:
                filt["$or"].extend([{"last_message_at": {"$lt": at}}, {"last_message_at": None}])

        with self.conversations.find(filt, {"case_context": 0}).sort([("last_message_at", -1), ("_id", -1)]) as cursor:
            if case_ids is None:
                # Admin reads authorize the bounded page in bulk before serialization.
                cursor.limit(limit + 1)
            docs = list(islice(filter(visible, cursor), limit + 1))
        has_more = len(docs) > limit
        docs = docs[:limit]
        next_cursor = None
        if has_more and docs:
            last = docs[-1]
            at = _aware(last["last_message_at"])
            stamp = int(at.timestamp() * 1000) if at is not None else None
            next_cursor = _encode_cursor({"t": stamp, "i": str(last["_id"])})
        return docs, next_cursor, has_more

    def rename(self, user_id: str, conversation_id: ObjectId, title: str) -> dict[str, Any] | None:
        return self.conversations.find_one_and_update(
            {"_id": conversation_id, **read_scope(user_id), "user_id": user_id, "is_deleted": False},
            {"$set": {"title": title, "title_source": "manual", "updated_at": utcnow()}},
            return_document=ReturnDocument.AFTER,
        )

    def soft_delete(self, user_id: str, conversation_id: ObjectId) -> bool:
        now = utcnow()
        result = self.conversations.update_one(
            {"_id": conversation_id, **read_scope(user_id), "user_id": user_id, "is_deleted": False},
            {"$set": {"is_deleted": True, "deleted_at": now, "updated_at": now}},
        )
        return result.modified_count == 1

    def set_auto_title(self, user_id: str, conversation_id: ObjectId, title: str) -> bool:
        result = self.conversations.update_one(
            {"_id": conversation_id, **read_scope(user_id), "user_id": user_id, "is_deleted": False, "title_source": "default"},
            {"$set": {"title": title, "title_source": "auto"}},
        )
        return result.modified_count == 1

    def allocate_sequences(self, user_id: str, conversation_id: ObjectId, count: int) -> int | None:
        """Atomically reserve ``count`` consecutive sequence numbers; returns the first (None if no access)."""
        before = self.conversations.find_one_and_update(
            {"_id": conversation_id, **read_scope(user_id), "user_id": user_id, "is_deleted": False},
            {"$inc": {"next_sequence": count}},
            return_document=ReturnDocument.BEFORE,
        )
        if before is None:
            return None
        return int(before.get("next_sequence", 1))

    def associate(self, user_id: str, current: dict, case_id: str | None, document_id: str | None) -> dict | None:
        """Compare both references so concurrent operations cannot overwrite a link."""
        return self.conversations.find_one_and_update(
            {"_id": current["_id"], **read_scope(user_id), "user_id": user_id, "is_deleted": False,
             "case_id": current.get("case_id"), "document_id": current.get("document_id")},
            {"$set": {"case_id": case_id, "document_id": document_id}, "$max": {"updated_at": utcnow()}},
            return_document=ReturnDocument.AFTER,
        )

    def save_case_context(
        self, user_id: str, conversation_id: ObjectId, case_context: str | None, sequence: int
    ) -> None:
        if case_context:
            self.conversations.update_one(
                {"_id": conversation_id, **read_scope(user_id), "user_id": user_id, "is_deleted": False,
                 "$or": [{"case_context_sequence": None}, {"case_context_sequence": {"$lt": sequence}}]},
                {"$set": {"case_context": case_context, "case_context_sequence": sequence}},
            )

    def save_summary(self, user_id: str, conversation_id: ObjectId, summary: str, upto_sequence: int) -> None:
        self.conversations.update_one(
            {"_id": conversation_id, **read_scope(user_id), "user_id": user_id, "is_deleted": False,
             "$or": [{"summary_upto_sequence": None}, {"summary_upto_sequence": {"$lt": upto_sequence}}]},
            {"$set": {"summary": summary or None, "summary_upto_sequence": upto_sequence}},
        )

    def message_count(self, user_id: str, conversation_id: ObjectId) -> int:
        return self.messages.count_documents({
            "conversation_id": conversation_id, **read_scope(user_id), "user_id": user_id, "status": "completed",
        })

    def fir_ocr_metadata(self, user_id: str, conversation_cases: dict[ObjectId, str], *, max_refs: int | None = None) -> dict[ObjectId, dict]:
        if not conversation_cases:
            return {}
        messages = self.messages.find(
            {"conversation_id": {"$in": list(conversation_cases)}, **read_scope(user_id), "user_id": user_id,
             "source": "ocr", "role": "assistant", "type": "ocr_result", "status": "completed"},
            {"conversation_id": 1, "references": 1},
        ).sort("sequence_number", 1)
        if max_refs:
            messages = messages.limit(max_refs)
        references = []
        for message in messages:
            refs = message.get("references") or {}
            document_id, job_id = refs.get("ocr_document_id"), refs.get("job_id")
            if isinstance(document_id, str) and document_id and isinstance(job_id, str) and job_id:
                references.append((message["conversation_id"], document_id, job_id))
        if not references:
            return {}

        cases = self.database.cases.find(
            {"_id": {"$in": [ObjectId(case_id) for case_id in set(conversation_cases.values())]},
             **_case_filter(user_id)}, {"firNumber": 1},
        )
        fir_numbers = {str(case["_id"]): _fir_number(case.get("firNumber")) for case in cases}
        documents = self.database.ocr_documents.find(
            {"document_id": {"$in": list({document_id for _, document_id, _ in references})},
             **read_scope(user_id), "user_id": user_id, "status": "completed", "deleted_at": None, "isFir": True},
            {"conversation_id": 1, "document_id": 1, "job_id": 1,
             "metadata.title": 1, "metadata.complainant_name": 1, "metadata.fir_number": 1},
        )
        by_reference = {
            (doc.get("conversation_id"), doc["document_id"], doc.get("job_id")): doc.get("metadata") or {}
            for doc in documents
        }
        result = {}
        for conversation_id, document_id, job_id in references:
            metadata = by_reference.get((str(conversation_id), document_id, job_id))
            expected = fir_numbers.get(conversation_cases[conversation_id])
            if metadata is None or expected is None:
                continue
            detected = _fir_number(metadata.get("fir_number"))
            if expected and detected and expected != detected:
                continue
            result.setdefault(conversation_id, metadata)
        return result

    def message_counts(self, user_id: str, conversation_ids: list[ObjectId]) -> dict[ObjectId, int]:
        return {
            row["_id"]: row["count"]
            for row in self.messages.aggregate([
                {"$match": {
                    **read_scope(user_id), "user_id": user_id, "conversation_id": {"$in": conversation_ids}, "status": "completed",
                }},
                {"$group": {"_id": "$conversation_id", "count": {"$sum": 1}}},
            ])
        }

    def touch(self, user_id: str, conversation_id: ObjectId, *, at: datetime) -> None:
        # Completed messages are append-only. A slower reconciliation must not lower the count.
        count = self.message_count(user_id, conversation_id)
        scope = {"_id": conversation_id, **read_scope(user_id), "user_id": user_id, "is_deleted": False}
        activity = {"message_count": count, "updated_at": at}
        initialized = self.conversations.update_one(
            {**scope, "last_message_at": None},
            {"$set": {"last_message_at": at}, "$max": activity},
        )
        if not initialized.matched_count:
            self.conversations.update_one(scope, {"$max": {**activity, "last_message_at": at}})

    # -------------------------------- messages --------------------------------

    def new_message(
        self,
        user_id: str,
        conversation_id: ObjectId,
        *,
        role: MessageRole,
        content: str,
        sequence_number: int,
        request_id: str,
        status: MessageStatus,
        type: MessageType = "text",
        source: MessageSource = "chatbot",
        data: dict[str, Any] | None = None,
        references: dict[str, str] | None = None,
        request_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        now = utcnow()
        doc = {
            "conversation_id": conversation_id,
            "tenantId": tenant_id(), "user_id": user_id,
            "role": role,
            "type": type,
            "source": source,
            "data": data or {},
            "references": references or {},
            "content": content,
            "sequence_number": sequence_number,
            "request_id": request_id,
            "status": status,
            "metadata": {},
            "created_at": now,
            "updated_at": now,
        }
        if request_fingerprint is not None:
            doc["request_fingerprint"] = request_fingerprint
        if status == "processing":
            doc["attempt_id"] = ObjectId()
        doc["_id"] = self.messages.insert_one(doc).inserted_id  # DuplicateKeyError = retry / race
        return doc

    def find_by_request(self, user_id: str, conversation_id: ObjectId, role: str, request_id: str) -> dict[str, Any] | None:
        return self.messages.find_one({"conversation_id": conversation_id, **read_scope(user_id), "user_id": user_id, "role": role, "request_id": request_id})

    def claim_assistant(self, user_id: str, message_id: ObjectId, stale_after_seconds: int) -> dict[str, Any] | None:
        """Atomically move a failed/cancelled/stale-processing reply back to processing (None = lost the race)."""
        now = utcnow()
        stale_before = now - timedelta(seconds=stale_after_seconds)
        return self.messages.find_one_and_update(
            {
                "_id": message_id,
                **read_scope(user_id), "user_id": user_id,
                "role": "assistant",
                "$or": [
                    {"status": {"$in": ["failed", "cancelled", "pending"]}},
                    {"status": "processing", "updated_at": {"$lt": stale_before}},
                ],
            },
            {"$set": {"status": "processing", "content": "", "metadata": {}, "updated_at": now, "attempt_id": ObjectId()}},
            return_document=ReturnDocument.AFTER,
        )

    def complete_assistant(
        self, user_id: str, message_id: ObjectId, attempt_id: ObjectId, content: str, metadata: dict[str, Any],
    ) -> dict | None:
        """Complete only the worker's current claim and return the persisted result."""
        return self.messages.find_one_and_update(
            {"_id": message_id, **read_scope(user_id), "user_id": user_id, "role": "assistant", "status": "processing",
             "attempt_id": attempt_id},
            {"$set": {"status": "completed", "content": content, "metadata": metadata, "updated_at": utcnow()}},
            return_document=ReturnDocument.AFTER,
        )

    def end_assistant(self, user_id: str, message_id: ObjectId, attempt_id: ObjectId, status: str, metadata: dict[str, Any]) -> None:
        self.messages.update_one(
            {"_id": message_id, **read_scope(user_id), "user_id": user_id, "role": "assistant", "status": "processing", "attempt_id": attempt_id},
            {"$set": {"status": status, "metadata": metadata, "updated_at": utcnow()}},
        )

    def list_messages(
        self, user_id: str, conversation_id: ObjectId, *, limit: int, cursor: str | None,
        completed_answers: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        """The newest ``limit`` messages older than ``cursor``, returned oldest-first."""
        filt: dict[str, Any] = {"conversation_id": conversation_id, **read_scope(user_id), "user_id": user_id}
        if completed_answers:
            filt.update(role="assistant", status="completed")
        if cursor:
            payload = _decode_cursor(cursor)
            before = payload.get("s")
            if not isinstance(before, int) or isinstance(before, bool):
                raise APIError(400, "invalid_cursor", "The pagination cursor is invalid.")
            filt["sequence_number"] = {"$lt": before}
        docs = list(self.messages.find(filt).sort("sequence_number", -1).limit(limit + 1))
        has_more = len(docs) > limit
        docs = docs[:limit]
        next_cursor = _encode_cursor({"s": docs[-1]["sequence_number"]}) if has_more and docs else None
        docs.reverse()
        return docs, next_cursor, has_more

    def completed_before(
        self, user_id: str, conversation_id: ObjectId, sequence: int, limit: int
    ) -> list[dict[str, Any]]:
        """Newest-first completed messages of this conversation that precede ``sequence``."""
        return list(
            self.messages.find(
                {
                    "conversation_id": conversation_id,
                    **read_scope(user_id), "user_id": user_id,
                    "status": "completed",
                    "source": {"$in": [None, "chatbot", "voice"]},
                    "type": {"$in": [None, "text"]},
                    "sequence_number": {"$lt": sequence},
                },
                {"role": 1, "content": 1, "sequence_number": 1},
            )
            .sort("sequence_number", -1)
            .limit(limit)
        )

    def user_messages_between(
        self, user_id: str, conversation_id: ObjectId, after: int, before: int, limit: int = 100
    ) -> list[dict[str, Any]]:
        questions = list(self.messages.find(
            {
                "conversation_id": conversation_id,
                **read_scope(user_id), "user_id": user_id,
                "role": "user",
                "status": "completed",
                "source": {"$in": [None, "chatbot", "voice"]},
                "type": {"$in": [None, "text"]},
                "sequence_number": {"$gt": after, "$lt": before},
            },
            {"content": 1, "sequence_number": 1},
        ).sort("sequence_number", 1).limit(limit))
        answers = self.messages.distinct("sequence_number", {
            "conversation_id": conversation_id,
            **read_scope(user_id), "user_id": user_id,
            "role": "assistant",
            "status": "completed",
            "source": {"$in": [None, "chatbot", "voice"]},
            "type": {"$in": [None, "text"]},
            "sequence_number": {"$in": [m["sequence_number"] + 1 for m in questions]},
        })
        answered = set(answers)
        return [m for m in questions if m["sequence_number"] + 1 in answered]
