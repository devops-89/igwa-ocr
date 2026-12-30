"""Persistence for voice workflow state and at-most-once upstream submissions."""

from backend.tenancy import read_scope
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.write_concern import WriteConcern

from backend.db import db_errors
from backend.history_repo import DuplicateKeyError, utcnow
from backend.history_service import _repo, resolve_conversation
from backend.service import APIError


def save_context(user, conversation_id, values, *, revise_pdfs=False, expected_document=..., expected_case=...):
    with db_errors():
        repo = _repo()
        doc = resolve_conversation(repo, user, conversation_id)
        update = {"$set": {f"voice_workflow.{key}": value for key, value in values.items()}}
        if revise_pdfs:
            update["$inc"] = {"voice_workflow.pdf_revision": 1}
        scope = {"_id": doc["_id"], **read_scope(user.user_id), "user_id": user.user_id, "is_deleted": False}
        if expected_document is not ...:
            scope["voice_workflow.document_id"] = expected_document
        if expected_case is not ...:
            scope["case_id"] = expected_case
        updated = repo.conversations.find_one_and_update(
            scope, update,
            projection={"voice_workflow.pdf_revision": 1}, return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            if expected_document is not ...:
                raise APIError(409, "fir_changed", "The selected FIR changed.")
            raise APIError(404, "conversation_not_found", "Conversation not found.")
        return updated.get("voice_workflow", {}).get("pdf_revision")


def _receipt_scope(user, cid, key):
    return {"_id": f"{user.tenant_id}/{user.user_id}/{cid}/{key}",
            "tenantId": user.tenant_id, "user_id": user.user_id, "conversation_id": cid}


def claim(user, conversation_id, key):
    # Separate from messages: the downstream service owns its action history.
    # A pending claim survives a worker crash, timeout, or WebSocket reconnect.
    with db_errors():
        repo = _repo()
        doc = resolve_conversation(repo, user, conversation_id)
        requests = repo.database["voice_workflow_requests"].with_options(write_concern=WriteConcern(w="majority"))
        scope = _receipt_scope(user, doc["_id"], key)
        if getattr(user, "legacy", False):
            previous = requests.find_one(
                {"_id": key, "user_id": user.user_id, "conversation_id": doc["_id"],
                 **read_scope(user.user_id)}, {"result": 1})
            if previous is not None:
                return None, previous.get("result")
        attempt = str(uuid4())
        try:
            requests.insert_one({**scope, "attempt": attempt, "created_at": utcnow()})
        except DuplicateKeyError:
            return None, (requests.find_one(scope, {"result": 1}) or {}).get("result")
        return attempt, None


def complete(user, conversation_id, key, attempt, result):
    with db_errors():
        repo = _repo()
        doc = resolve_conversation(repo, user, conversation_id)
        requests = repo.database["voice_workflow_requests"].with_options(write_concern=WriteConcern(w="majority"))
        requests.update_one(
            {**_receipt_scope(user, doc["_id"], key), "attempt": attempt},
            {"$set": {"result": result, "completed_at": utcnow()}},
        )
