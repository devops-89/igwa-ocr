"""Conversation-scoped evidence upload receipts verified against the Diary API."""

from backend.tenancy import read_scope
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from starlette.concurrency import run_in_threadpool

from backend.db import db_errors
from backend.history_repo import utcnow
from backend.history_service import _repo, resolve_conversation
from backend.resource_access import authorize_references
from backend.service import APIError
from backend.voice import api_client

CATEGORY_VALUES = ("PHOTOGRAPH", "PDF_REPORT", "DOCUMENT", "VIDEO", "AUDIO", "OTHER")
DESCRIPTION_LIMIT = 2000
TTL = timedelta(minutes=10)
ROOT = "/python/api"


def picker_defaults(state):
    return {"description": state.get("description"), "evidence_category": state.get("evidence_category")}


def request_event(state, conversation_id):
    case_id = state["case_id"]
    return {"upload_kind": "evidence", "request_id": state["request_id"], "case_id": case_id,
            "conversation_id": conversation_id, "method": "POST", "path": f"{ROOT}/{case_id}/evidence/upload",
            "file_field": "files", "category_field": "evidence_category", "description_field": "description",
            **picker_defaults(state)}


def create_request(user, conversation_id, case_id, *, description=None, evidence_category=None):
    with db_errors():
        repo = _repo()
        doc = resolve_conversation(repo, user, conversation_id)
        if doc.get("case_id") not in (None, case_id):
            raise APIError(409, "workflow_conflict", "The conversation is linked to a different case.")
        scope = {"_id": doc["_id"], **read_scope(user.user_id), "user_id": user.user_id, "is_deleted": False}
        key = "voice_workflow.evidence_upload"
        now = utcnow()
        state = {"request_id": str(uuid4()), "case_id": case_id, "status": "pending",
                 "description": description or None, "evidence_category": evidence_category,
                 "requested_at": now, "expires_at": now + TTL, "first_sequence": doc.get("next_sequence", 1)}
        result = repo.conversations.update_one(
            {**scope, "case_id": {"$in": [None, case_id]},
             "$or": [{f"{key}.status": {"$ne": "pending"}}, {f"{key}.expires_at": {"$lte": now}}]},
            {"$set": {key: state}},
        )
        if result.matched_count:
            return state
        current = repo.conversations.find_one({**scope, "case_id": {"$in": [None, case_id]}}, {key: 1})
        saved = ((current or {}).get("voice_workflow") or {}).get("evidence_upload")
        if not saved or saved["case_id"] != case_id or public_state(saved)["status"] != "pending":
            raise APIError(409, "evidence_upload_pending", "Finish or cancel the pending evidence upload.")
        return saved


def active_request(doc):
    return (doc.get("voice_workflow") or {}).get("evidence_upload") or {}


def update_request(user, conversation_id, request_id, statuses, **fields):
    with db_errors():
        repo = _repo()
        doc = resolve_conversation(repo, user, conversation_id)
        key = "voice_workflow.evidence_upload"
        changes = {"$set": {f"{key}.{name}": value for name, value in fields.items()}}
        if fields.get("status") in ("completed", "cancelled", "failed", "unverified"):
            # The officer may have edited or removed the draft before submitting.
            changes["$unset"] = {f"{key}.description": "", f"{key}.evidence_category": ""}
        return bool(repo.conversations.update_one(
            {"_id": doc["_id"], **read_scope(user.user_id), "user_id": user.user_id, "is_deleted": False,
             f"{key}.request_id": request_id, f"{key}.status": {"$in": statuses}},
            changes,
        ).matched_count)


def recorded_batch(user, conversation_id, state, evidence_ids):
    """Require a new Diary-written receipt for this exact batch in this conversation."""
    with db_errors():
        repo = _repo()
        doc = resolve_conversation(repo, user, conversation_id)
        query = {"conversation_id": doc["_id"], **read_scope(user.user_id), "user_id": user.user_id, "source": "case_diary",
                 "type": "evidence_added", "status": "completed", "references.case_id": state["case_id"],
                 "created_at": {"$gte": state["requested_at"]},
                 "sequence_number": {"$gte": state["first_sequence"]}, "data.evidence.evidence_id": evidence_ids[0]}
        for message in repo.messages.find(query, {"data.evidence": 1, "references.diary_id": 1, "data.pdf_status": 1}):
            items = message.get("data", {}).get("evidence", [])
            if len(items) == len(evidence_ids) and {row.get("evidence_id") for row in items} == set(evidence_ids):
                return message
        return None


def usable_url(value):
    if isinstance(value, str) and len(value) <= 8192 and not any(
        char.isspace() or ord(char) < 32 or char == "\\" for char in value
    ):
        try:
            parts = urlsplit(value)
            if parts.scheme == "https" and parts.hostname and parts.username is None and parts.password is None and not parts.fragment:
                return value
        except ValueError:
            pass
    return None


def evidence_reference(row, *, links=False):
    fields = ("evidenceId", "evidenceNo", "evidenceCategory", "originalFilename", "diaryId")
    result = {name: row.get(name) for name in fields}
    if links:
        result["url"] = usable_url(row.get("url"))
    return result


async def case_evidence(settings, token, case_id):
    result = await api_client.read(settings.diary_api_base_url, f"{ROOT}/case/{case_id}/evidence", token)
    items = result.get("evidence")
    if result.get("case_id") != case_id or not isinstance(items, list) or any(
        not isinstance(row, dict) or row.get("caseId") != case_id for row in items
    ):
        raise APIError(502, "evidence_response_invalid", "The evidence service returned an invalid case listing.")
    return items


def public_state(state):
    if not state:
        return {"status": "none", "verified": False}
    result = {key: state[key] for key in ("request_id", "case_id", "status", "code", "evidence_ids",
                                         "count", "categories", "diary_id", "pdf_status") if key in state}
    if state["status"] == "pending" and state["expires_at"] <= utcnow().replace(tzinfo=state["expires_at"].tzinfo):
        result.update(status="unverified", code="EVIDENCE_REQUEST_EXPIRED")
    result["verified"] = result["status"] == "completed"
    return result


async def verify(user, access, state, evidence_ids):
    case_id = state["case_id"]
    await run_in_threadpool(authorize_references, user.user_id, case_id)
    try:
        items = await case_evidence(access.settings, access.token, case_id)
    except (APIError, TimeoutError, httpx.HTTPError, ValueError):
        return {"status": "unverified", "code": "EVIDENCE_LOOKUP_UNAVAILABLE"}
    receipt = await run_in_threadpool(recorded_batch, user, access.conversation_id, state, evidence_ids)
    refs = {row.get("evidenceId"): row for row in items if row.get("uploadedById") == user.user_id}
    diary_id = (receipt or {}).get("references", {}).get("diary_id")
    if not diary_id or any(identifier not in refs or refs[identifier].get("diaryId") != diary_id for identifier in evidence_ids):
        return {"status": "unverified", "code": "EVIDENCE_BATCH_NOT_VERIFIED"}
    return {"status": "completed", "code": "EVIDENCE_VERIFIED", "evidence_ids": evidence_ids,
            "count": len(evidence_ids), "categories": sorted({refs[key]["evidenceCategory"] for key in evidence_ids}),
            "diary_id": diary_id, "pdf_status": receipt["data"].get("pdf_status")}
