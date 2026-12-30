"""Owner-scoped lookup of existing OCR records. Never copy their conversation or case."""

from backend.tenancy import read_scope
from datetime import datetime
import re
import unicodedata

from bson import ObjectId
from pydantic import Field

from backend.db import db_errors, get_db, get_ocr_db
from backend.resource_access import _case_filter, authorize_saved
from backend.service import APIError
from backend.voice.function_tools import Arguments
from backend.voice.ocr_result import document_classification, metadata_fields
from backend.voice.real_tools import canonical_uuid


class UploadedFirs(Arguments):
    offset: int = Field(0, ge=0, le=10000)
    limit: int = Field(10, ge=1, le=20)


class SearchFir(UploadedFirs):
    fir_number: str = Field(min_length=1, max_length=80, pattern=r"\S")
    police_station: str | None = Field(None, min_length=1, max_length=200)
    district: str | None = Field(None, min_length=1, max_length=200)
    fir_date: str | None = Field(None, min_length=1, max_length=40)


class SelectFir(Arguments):
    document_id: str = Field(min_length=36, max_length=36)


IDENTITY = ("fir_number", "police_station", "district", "fir_date")


def identity(record):
    fields = metadata_fields(record)
    return {key: fields[key].strip()[:200] for key in IDENTITY
            if isinstance(fields.get(key), str) and fields[key].strip()}


def normalized(key, value):
    value = unicodedata.normalize("NFKC", value).strip().casefold()
    if key == "fir_number":
        value = "".join(value.split())
        match = re.fullmatch(r"(\d+)[/-](?:20)?(\d{2})", value)
        if match:
            return f"{int(match[1])}/{int(match[2]):02d}"
    if key == "fir_date":
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
            try:
                return datetime.strptime(value, fmt).date().isoformat()
            except ValueError:
                pass
    return " ".join(value.split())


def _visible_parent(owner, record):
    cid = record.get("conversation_id")
    if not isinstance(cid, str) or not ObjectId.is_valid(cid):
        return False
    parent = get_db().conversations.find_one(
        {"_id": ObjectId(cid), "user_id": owner, **read_scope(owner), "is_deleted": False},
        {"case_id": 1, "document_id": 1, "conversation_id": 1},
    )
    if not parent or parent.get("conversation_id", cid) != cid:
        return False
    try:
        authorize_saved(owner, parent)
    except APIError as exc:
        if exc.status_code != 404:
            raise
        return False
    return True


def owned_record(owner, document_id):
    with db_errors():
        record = get_ocr_db().ocr_documents.find_one(
            {**read_scope(owner), "user_id": owner, "document_id": document_id, "deleted_at": None},
            {"conversation_id": 1, "document_id": 1},
        )
        if not record or not _visible_parent(owner, record):
            raise APIError(404, "ocr_document_not_found", "OCR document not found.")
    return record


def linked_cases(owner, document_id):
    """Only an exact document link can identify an existing case across conversations."""
    with db_errors():
        return [str(row["_id"]) for row in get_db().cases.find(
            {"firDocument": document_id, **_case_filter(owner)}, {"_id": 1}
        ).limit(2)]


def find(owner, args, *, conversation_id=None):
    query = {**read_scope(owner), "user_id": owner, "deleted_at": None, "$or": [{"isFir": True}, {"is_fir": True}]}
    if conversation_id:
        query["conversation_id"] = conversation_id
        # The upload can finish before the service has classified it or saved
        # an OCR history message. Only consider such records in this chat.
        query["$or"].append({"status": {"$in": ["pending", "processing", "queued"]}})
    projection = {"conversation_id": 1, "document_id": 1, "isFir": 1, "is_fir": 1, "status": 1, "metadata_status": 1,
                  "document_class": 1, "metadata.document_class": 1, "metadata.document_type": 1,
                  **{f"metadata.{key}": 1 for key in IDENTITY}}
    filters = {k: normalized(k, args[k]) for k in IDENTITY if args.get(k)}
    matches = []
    count = 0
    offset, limit = args.get("offset", 0), args.get("limit", 10)
    with db_errors():
        with get_ocr_db().ocr_documents.find(query, projection).sort("_id", -1) as cursor:
            for record in cursor:
                doc = canonical_uuid(record.get("document_id"))
                fields = identity(record)
                if not doc or any(normalized(k, fields.get(k, "")) != v for k, v in filters.items()):
                    continue
                classification = document_classification(record)
                if classification == "NON_FIR" or not _visible_parent(owner, record):
                    continue
                count += 1
                if count <= offset:
                    continue
                if count > offset + limit:
                    break
                matches.append({"document_id": doc, **fields, "classification": classification,
                                "ocr_status": record.get("status"), "metadata_status": record.get("metadata_status")})
    return {"firs": matches, "has_more": count > offset + limit, "ambiguous": count > 1}
