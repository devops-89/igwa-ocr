"""Authorize optional Case Diary case and evidence references in chat."""
from backend.tenancy import read_scope
from bson import ObjectId

from backend.db import db_errors, get_db
from backend.service import APIError

# Case Diary uses this placeholder for records without a real assignee.
_DEFAULT_USER_ID = "6aec365be5ba87fba1199c6b"


def _case_filter(user_id: str) -> dict:
    identities = [user_id, ObjectId(user_id)]
    access = [{"createdById": {"$in": identities}}]
    if user_id != _DEFAULT_USER_ID:
        access.append({"createdById": None, "assignedToId": {"$in": identities}, "assignedById": {"$nin": identities}})
    return {**read_scope(user_id), "deletedAt": None, "$or": access}


def allowed_case_ids(user_id: str) -> list[str]:
    with db_errors():
        return [str(oid) for oid in get_db()["cases"].distinct("_id", _case_filter(user_id))]


def authorize_references(user_id: str, case_id: str | None, document_id: str | None = None) -> str | None:
    """Return the canonical case ID without exposing evidence metadata or file locations."""
    if case_id is None and document_id is None:
        return None
    missing = APIError(404, "resource_not_found", "Case or document not found.")
    with db_errors():
        if case_id is not None:
            if not isinstance(case_id, str) or not ObjectId.is_valid(case_id):
                raise missing
            oid = ObjectId(case_id)
            if get_db()["cases"].find_one({"_id": oid, **_case_filter(user_id)}, {"_id": 1}) is None:
                raise missing
            case_id = str(oid)
        if document_id is not None:
            identities = [{"evidenceId": document_id}]
            if ObjectId.is_valid(document_id):
                identities.append({"_id": ObjectId(document_id)})
            scope = case_id if case_id is not None else {"$in": allowed_case_ids(user_id)}
            matches = list(get_db()["evidences"].find(
                {"caseId": scope, **read_scope(user_id), "deletedAt": None, "$or": identities}, {"caseId": 1}
            ).limit(2))
            if len(matches) != 1:
                raise missing
            case_id = matches[0]["caseId"]
    return case_id


def authorize_saved(user_id: str, record: dict) -> None:
    case_id = record.get("case_id")
    document_id = record.get("document_id")
    if document_id and not case_id:
        raise APIError(404, "resource_not_found", "Case or document not found.")
    authorize_references(user_id, case_id, document_id)
