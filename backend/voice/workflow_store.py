"""Persistence for voice workflow state and at-most-once upstream submissions."""

from uuid import uuid4

from pymongo.write_concern import WriteConcern

from backend.db import db_errors
from backend.history_repo import DuplicateKeyError, utcnow
from backend.history_service import _repo, resolve_conversation
from backend.service import APIError


def save_context(user, conversation_id, values):
    with db_errors():
        repo = _repo()
        doc = resolve_conversation(repo, user, conversation_id)
        result = repo.conversations.update_one(
            {"_id": doc["_id"], "user_id": user.user_id, "is_deleted": False},
            {"$set": {f"voice_workflow.{key}": value for key, value in values.items()}},
        )
        if not result.matched_count:
            raise APIError(404, "conversation_not_found", "Conversation not found.")


def claim(user, conversation_id, key):
    # Separate from messages: the downstream service owns its action history.
    # A pending claim survives a worker crash, timeout, or WebSocket reconnect.
    with db_errors():
        repo = _repo()
        doc = resolve_conversation(repo, user, conversation_id)
        requests = repo.database["voice_workflow_requests"].with_options(write_concern=WriteConcern(w="majority"))
        scope = {"_id": key, "user_id": user.user_id, "conversation_id": doc["_id"]}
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
            {"_id": key, "user_id": user.user_id, "conversation_id": doc["_id"], "attempt": attempt},
            {"$set": {"result": result, "completed_at": utcnow()}},
        )
