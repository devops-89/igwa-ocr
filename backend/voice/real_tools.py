"""Authorized, bounded voice reads from the IGWA repositories and services."""

from backend.tenancy import actor, read_scope, tenant_id
from datetime import datetime, timezone
import re
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from bson import ObjectId
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from backend.auth import verify_access_token
from backend.db import db_errors, get_db, get_ocr_db
from backend.resource_access import _case_filter, authorize_references
from backend.service import APIError
from backend import history_service
from backend.voice import api_client, transcript_service
from backend.voice.forwarding import forward_read
from backend.voice.diary_result import DIARY_FIELDS, case_pdf, diary_records, normalize_diary
from backend.voice.function_tools import Arguments, Case, Document, Identifier, Pagination, Progress, failure
from backend.voice.ocr_result import metadata_fields, ocr_text

ROOT = "/python/api"
IST = ZoneInfo("Asia/Kolkata")
CASE_FIELDS = {
    "status": "status", "title": "title", "fir_number": "firNumber", "fir_date": "firDate",
    "police_station": "policeStation", "district": "district", "incident_date": "incidentDate",
    "incident_location": "incidentLocation", "accused_persons": "accusedPersons",
    "legal_sections": "legalSections", "summary": "summary",
}
OCR_FIELDS = (
    "document_type", "fir_number", "case_number", "fir_date", "document_date", "police_station",
    "district", "incident_date", "incident_date_time", "incident_location", "complainant_name",
    "accused_names", "legal_sections", "application_summary", "document_narrative",
)
CaseField = Literal[
    "status", "title", "fir_number", "case_number", "fir_date", "police_station", "district",
    "incident_date", "incident_location", "accused_persons", "legal_sections", "summary",
    "complainant_names", "complainant_count", "ocr_document_id",
]


class Conversation(Arguments):
    conversation_id: str


class CaseSelection(Arguments):
    case_id: Identifier | None = None
    selection: Literal["current", "newest"] = "current"


class CaseDetails(CaseSelection):
    fields: list[CaseField] = Field(max_length=15)


class OCRSelection(CaseSelection):
    document_id: Identifier | None = None
    fields: list[Literal[
        "document_type", "fir_number", "case_number", "fir_date", "document_date", "police_station",
        "district", "incident_date", "incident_date_time", "incident_location", "complainant_name",
        "accused_names", "legal_sections", "application_summary", "document_narrative",
    ]] = Field(default_factory=list, max_length=16)
    excerpt_query: str = Field("", max_length=120)
    text_offset: int | None = Field(None, ge=0, le=16_777_216)


class DiaryList(CaseSelection):
    include_pdf_url: bool = False
    offset: int = Field(0, ge=0, le=10000)
    limit: int = Field(5, ge=1, le=10)


class DiaryProgress(CaseSelection):
    diary_id: Identifier | None = None
    diary_offset: int = Field(0, ge=0, le=10000)
    entry_offset: int = Field(0, ge=0, le=10000)
    limit: int = Field(1, ge=1, le=5)


class EvidenceList(CaseSelection):
    count_only: bool = False
    offset: int = Field(0, ge=0, le=10000)
    limit: int = Field(5, ge=1, le=10)


READ_TOOLS = {
    "get_cases": (Pagination, "List the authenticated user's cases newest first, with total count."),
    "get_case_status": (CaseSelection, "Read status of an owned case. Omit ID for the selected or sole case."),
    "get_case_details": (CaseDetails, "Read selected fields of an owned case. An empty fields list requests a case overview."),
    "get_ocr_document": (OCRSelection, "Use for questions about attached documents. Read owned OCR metadata, a query-matched excerpt, or text pages (text_offset=0 then next_text_offset). If multiple documents match, identify the document before reading."),
    "get_latest_diary": (CaseSelection, "Read metadata for the latest diary. For actual investigation text use get_diary_progress."),
    "get_case_diaries": (DiaryList, "List recent diaries for an owned case, optionally including current PDF URLs."),
    "get_diary_progress": (DiaryProgress, "Get actual investigation progress text, latest first. Increase limit for previous entries or select a diary from get_case_diaries."),
    "get_case_evidence": (EvidenceList, "Count or list authorized evidence metadata for an owned case."),
    "get_conversation_history": (Conversation, "Read recent completed messages from the current conversation."),
}

WRITE_TOOLS = {
    "request_fir_upload": Arguments, "process_ocr": Document, "generate_case_diary": Document,
    "add_case_progress": Progress, "upload_evidence": Case, "lock_diary": Case,
}


def select_fields(item, *fields, text_limit=300):
    return {key: value[:text_limit] if isinstance(value, str) else value
            for key in fields if isinstance(value := item.get(key), (str, int, bool))}


def text_value(value, limit=300):
    if isinstance(value, dict):
        value = value.get("hi") or value.get("org") or value.get("en")
    if isinstance(value, str) and value.strip():
        return value.strip()[:limit]
    return None


def date_value(value):
    # Diary stores case dates as calendar dates encoded at midnight in MongoDB.
    # Preserve the recorded calendar day. Creation timestamps are handled separately.
    if isinstance(value, datetime):
        return value.date().isoformat()
    return text_value(value)


def timestamp(value):
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def canonical_uuid(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def case_record(owner, case_id, requested):
    with db_errors():
        db = get_db()
        projection = {CASE_FIELDS[key]: 1 for key in requested if key in CASE_FIELDS}
        projection.update({"firDocument": 1})
        if "fir_date" in requested:
            projection["fIRDate"] = 1
        if "legal_sections" in requested:
            projection["legalSection"] = 1
        if {"complainant_names", "complainant_count"}.intersection(requested):
            projection["rawFirMetadata.complainant.name"] = 1
        doc = db["cases"].find_one({"_id": ObjectId(case_id), **_case_filter(owner)}, projection)
        if doc and "summary" in requested and not text_value(doc.get("summary")):
            diary = db["case_diaries"].find_one({
                "$or": [{"caseId": {"$in": [case_id, ObjectId(case_id)]}},
                        {"caseId": None, "case": {"$in": [case_id, ObjectId(case_id)]}}],
                **read_scope(owner), "deletedAt": None, "diaryNo": {"$in": [1, "1", "01"]},
            }, {"summary": 1}, sort=[("_id", 1)])
            if diary:
                doc["summary"] = diary.get("summary")
    if doc is None:
        raise APIError(404, "resource_not_found", "Case not found.")
    return doc


def bounded_fields(source, fields):
    result = {}
    for field in fields:
        raw = source.get(field)
        if isinstance(raw, list):
            values = [value for item in raw[:30] if (value := text_value(item))]
            if values:
                result[field] = values
        elif value := text_value(raw, 1000 if field in ("summary", "application_summary", "document_narrative") else 300):
            result[field] = value
    return result


def rows(result, key):
    data = result.get(key)
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        api_client.missing_fields([key])
        raise APIError(503, "tool_response_invalid", "The data service response is incomplete.")
    return data



def evidence_progress_ids(owner, case_id, diary_id):
    """The upstream progress response omits the stored evidenceUpload marker."""
    with db_errors():
        db = get_db()
        if not db["cases"].find_one({"_id": ObjectId(case_id), **_case_filter(owner)}, {"_id": 1}):
            raise APIError(404, "resource_not_found", "Case not found.")
        if not db["case_diaries"].find_one(
            {"_id": ObjectId(diary_id), "caseId": case_id, **read_scope(owner), "deletedAt": None}, {"_id": 1},
        ):
            raise APIError(404, "resource_not_found", "Diary not found.")
        return {str(oid) for oid in db["case_diary_entries"].distinct("_id", {
            "caseId": case_id, "caseDiaryId": diary_id, **read_scope(owner), "deletedAt": None, "evidenceUpload": True,
        })}


def conversation_ocr_ids(user, conversation_id):
    with db_errors():
        repo = history_service._repo()
        conversation = history_service.resolve_conversation(repo, user, conversation_id)
        values = repo.messages.distinct("references.ocr_document_id", {
            **read_scope(user.user_id), "user_id": user.user_id, "conversation_id": conversation["_id"],
            "source": "ocr", "type": "ocr_result", "status": "completed",
        })
    return {document_id for value in values if (document_id := canonical_uuid(value))}


def attached_ocr_records(owner, conversation_id, document_ids, *, include_content=False, include_text=False):
    projection = {"_id": 0, "document_id": 1, "filename": 1, "status": 1, "metadata_status": 1}
    if include_content:
        projection["metadata"] = 1
    if include_text:
        projection["ocr_data.full_text"] = 1
    with db_errors():
        records = list(get_ocr_db().ocr_documents.find(
            {**read_scope(owner), "user_id": owner, "conversation_id": conversation_id,
             "document_id": {"$in": list(document_ids)}, "deleted_at": None},
            projection,
        ))
    by_id = {record["document_id"]: record for record in records}
    if any(document_id not in by_id for document_id in document_ids):
        raise APIError(404, "resource_not_found", "An OCR document is unavailable in this conversation.")
    return [by_id[document_id] for document_id in document_ids]


class RealReads:
    def __init__(self, settings, token, owner, conversation_id, *, session=None):
        self.settings = settings
        self.token = token
        self.owner = owner
        self.identity = actor.get(None)
        self.conversation_id = conversation_id
        self.session = session

    async def authorize(self):
        user = await run_in_threadpool(verify_access_token, self.token)
        if (user.user_id != self.owner or self.identity is None
                or user.tenant_id != self.identity.tenant_id or user.tenant_id != tenant_id()):
            raise APIError(401, "invalid_token", "The access token is invalid.")
        await run_in_threadpool(transcript_service.open_conversation, user, self.conversation_id)
        return user

    async def attach_ocr(self, conversation_id, refs):
        if conversation_id != self.conversation_id:
            raise APIError(404, "resource_not_found", "The OCR conversation is unavailable.")
        user = await self.authorize()
        document_ids = tuple(dict.fromkeys(map(canonical_uuid, refs)))
        if None in document_ids:
            raise APIError(400, "invalid_document_id", "An OCR document ID is invalid.")
        records = await run_in_threadpool(attached_ocr_records, user.user_id, conversation_id, document_ids)
        self.session.attached_ocr_ids = document_ids
        return records

    def uses_attached_ocr(self, args):
        ids = self.session.attached_ocr_ids if self.session else ()
        explicit = args.get("document_id")
        return bool(ids and (not explicit or canonical_uuid(explicit) in ids)
                    and not args.get("case_id") and args.get("selection") != "newest")

    async def read_attached_ocr(self, user, args):
        ids = self.session.attached_ocr_ids
        document_id = canonical_uuid(args.get("document_id"))
        if not document_id and len(ids) != 1:
            return {**failure("OCR_DOCUMENT_AMBIGUOUS"), "document_ids": list(ids)}
        document_id = document_id or ids[0]
        record, = await run_in_threadpool(
            attached_ocr_records, user.user_id, self.conversation_id, (document_id,),
            include_content=True, include_text=bool(args.get("excerpt_query")) or args.get("text_offset") is not None,
        )
        if record.get("status") != "completed":
            return failure("OCR_FAILED" if record.get("status") == "failed" else "OCR_PENDING")
        result = await self.ocr_fields(document_id, args, result=record)
        return {**result, "metadata_status": record.get("metadata_status")}

    async def diary_read(self, path, params=None):
        return await api_client.read(self.settings.diary_api_base_url, ROOT + path, self.token, params)

    async def cases(self, page, limit, *, forward=False):
        result = await self.diary_read("/cases", {"page": page, "limit": limit})
        data = rows(result, "data")
        meta = result.get("meta")
        if not isinstance(meta, dict) or type(meta.get("total")) is not int or meta["total"] < 0:
            api_client.missing_fields(["meta.total"])
            raise APIError(503, "tool_response_invalid", "The case count is unavailable.")
        if forward:
            forward_read(result)
        return data, meta

    async def resolve(self, user, args):
        case_id = args.get("case_id")
        if not case_id and args.get("selection") == "newest":
            data, _ = await self.cases(1, 1)
            case_id = data[0].get("id") if data else None
            if not case_id:
                return None, failure("CASE_NOT_FOUND")
        if not case_id and self.session:
            case_id = self.session.case_id
        if not case_id:
            conversation = await run_in_threadpool(transcript_service.open_conversation, user, self.conversation_id)
            case_id = conversation.get("case_id")
        if not case_id:
            data, meta = await self.cases(1, 5)
            if meta["total"] != 1:
                return None, {**failure("CASE_AMBIGUOUS" if meta["total"] else "CASE_NOT_FOUND"),
                              "cases": [select_fields(row, "id", "title", "firNumber") for row in data[:5]]}
            case_id = data[0].get("id") if data else None
            if not case_id:
                return None, failure("TOOL_RESPONSE_INVALID")
        case_id = await run_in_threadpool(authorize_references, user.user_id, case_id)
        if self.session and case_id != self.session.case_id:
            self.session.case_id = case_id
            self.session.ocr_document_id = None
        return case_id, None

    async def read_ocr(self, document_id, *, linked=False, excerpt=False, timeout=None):
        document_id = canonical_uuid(document_id)
        if not document_id:
            return None
        from backend.voice.fir_catalog import owned_record
        try:
            record = await run_in_threadpool(owned_record, self.owner, document_id)
        except APIError as exc:
            if exc.status_code != 404:
                raise
            raise APIError(404, "resource_not_found", "OCR document not found.") from None
        # OCR assigns job_id=document_id on upload. Metadata-only reads avoid
        # transferring the original document text across services.
        suffix = "" if excerpt else "/metadata"
        path = f"/python/ocr/{document_id}{suffix}"
        if timeout is None:
            result = await api_client.read(self.settings.ocr_api_base_url, path, self.token)
        else:
            result = await api_client.request("GET", self.settings.ocr_api_base_url, path, self.token, timeout=timeout)
        key = "document_id" if excerpt else "job_id"
        if result.get(key) != document_id or result.get("conversation_id") != record.get("conversation_id") or (
            not linked and result.get("conversation_id") != self.conversation_id
        ):
            raise APIError(404, "resource_not_found", "OCR document not found.")
        return result

    async def case_details(self, user, case_id, requested):
        doc = await run_in_threadpool(case_record, user.user_id, case_id, requested)
        document_id = canonical_uuid(doc.get("firDocument"))
        if self.session:
            self.session.ocr_document_id = None
        source = {key: doc.get(field) for key, field in CASE_FIELDS.items()}
        source["fir_date"] = date_value(source["fir_date"] or doc.get("fIRDate"))
        source["incident_date"] = date_value(source["incident_date"])
        source["legal_sections"] = source["legal_sections"] or doc.get("legalSection")
        for key in ("accused_persons", "legal_sections"):
            value = source[key]
            if isinstance(value, dict):
                value = value.get("hi") or value.get("org") or value.get("en")
            source[key] = value
        case = bounded_fields(source, requested)
        raw = doc.get("rawFirMetadata") or {}
        complainant = raw.get("complainant") or {}
        name = text_value(complainant.get("name"))
        ocr_fields = {"case_number", "complainant_names", "complainant_count", "ocr_document_id"}
        if document_id and any(field in ocr_fields and (field not in ("complainant_names", "complainant_count") or not name)
                               for field in requested):
            try:
                ocr = await self.read_ocr(document_id, linked=True)
            except APIError as exc:
                if exc.status_code != 404:
                    raise
                ocr = None
            if ocr:
                if self.session:
                    self.session.ocr_document_id = document_id
                forward_read(ocr)
                metadata = ocr.get("metadata") or {}
                if "case_number" in requested and (number := text_value(metadata.get("case_number"))):
                    case["case_number"] = number
                name = name or text_value(metadata.get("complainant_name"))
                if "ocr_document_id" in requested:
                    case["ocr_document_id"] = document_id
        if name and "complainant_names" in requested:
            case["complainant_names"] = [name]
        if name and "complainant_count" in requested:
            case["recorded_complainant_count"] = 1
        # Both upstream structured schemas represent one complainant field, not a total.
        missing = [field for field in requested if field not in case]
        api_client.missing_fields(missing)
        return {"ok": True, "case_id": case_id, **case, "missing_fields": missing}

    async def ocr_document(self, user, args, *, current_document_id=None):
        if current_document_id:
            explicit = args.get("document_id")
            if explicit and canonical_uuid(explicit) != current_document_id:
                return failure("OCR_DOCUMENT_MISMATCH")
            return await self.ocr_fields(current_document_id, args)
        if self.uses_attached_ocr(args):
            return await self.read_attached_ocr(user, args)
        explicit = args.get("document_id")
        case_requested = (args.get("case_id") or args.get("selection") == "newest"
                          or (self.session and self.session.case_id))
        if not explicit and not case_requested:
            ids = await run_in_threadpool(conversation_ocr_ids, user, self.conversation_id)
            if len(ids) > 1:
                return failure("OCR_DOCUMENT_AMBIGUOUS")
            explicit = next(iter(ids), None)
        linked_id = None
        if not explicit or case_requested:
            case_id, error = await self.resolve(user, args)
            if error:
                return error
            doc = await run_in_threadpool(case_record, user.user_id, case_id, [])
            linked_id = canonical_uuid(doc.get("firDocument"))
        document_id = explicit or linked_id
        linked = bool(linked_id and canonical_uuid(document_id) == linked_id)
        result = await self.ocr_fields(document_id, args, linked=linked)
        if self.session and linked and result.get("ok"):
            self.session.ocr_document_id = linked_id
        return result

    async def ocr_fields(self, document_id, args, *, linked=False, result=None):
        query = args.get("excerpt_query", "")
        offset = args.get("text_offset")
        if result is None:
            result = await self.read_ocr(document_id, linked=linked, excerpt=bool(query) or offset is not None)
            forward_read(result)
        if not result:
            return failure("OCR_DOCUMENT_NOT_FOUND")
        fields = args.get("fields") or ([] if query else OCR_FIELDS[:7])
        metadata = bounded_fields(metadata_fields(result), fields)
        missing = [field for field in fields if field not in metadata]
        if offset is not None:
            full_text = ocr_text(result)
            chunk = full_text[offset:offset + 1800]
            end = offset + len(chunk)
            return {"ok": True, "document_id": canonical_uuid(document_id), "metadata": metadata,
                    "missing_fields": missing, "text": chunk, "text_offset": offset,
                    "text_char_count": len(full_text), "next_text_offset": end if end < len(full_text) else None}
        if query:
            full_text = ocr_text(result)
            terms = re.findall(r"[^\s,.;:!?।]+", query.casefold())[:8]
            matches = [match.start() for term in terms if len(term) >= 2
                       if (match := re.search(re.escape(term), full_text, re.IGNORECASE))]
            if matches and len(full_text) > 1:
                size = min(800, len(full_text) // 2)
                start = max(0, min(matches) - min(180, size // 3))
                metadata["excerpt"] = full_text[start:start + size]
            if not metadata.get("excerpt"):
                missing.append("excerpt")
        api_client.missing_fields(missing)
        return {"ok": True, "document_id": canonical_uuid(document_id), "metadata": metadata,
                "missing_fields": missing}

    async def progress(self, user, case_id, diaries, args):
        offset = args["diary_offset"]
        candidates = diaries[offset:offset + 5]
        if args["diary_id"]:
            candidates = [row for row in diaries if row.get("diary_id") == args["diary_id"]]
            if not candidates:
                return failure("DIARY_NOT_FOUND")
        entries = []
        scanned = 0
        for diary in candidates:
            diary_id = diary.get("diary_id")
            if not ObjectId.is_valid(diary_id):
                api_client.missing_fields(["diary_id"])
                return failure("TOOL_RESPONSE_INVALID")
            result = await self.diary_read(f"/diary/{diary_id}/progress")
            if result.get("case_id") != case_id or result.get("diary_id") != diary_id:
                return failure("TOOL_RESPONSE_INVALID")
            scanned += 1
            evidence_ids = await run_in_threadpool(evidence_progress_ids, user.user_id, case_id, diary_id)
            recent = []
            visible = []
            for item in rows(result, "progress"):
                if item.get("entry_id") in evidence_ids:
                    continue
                history = item.get("history")
                if not history or not isinstance(history[0], dict) or history[0].get("action") != "CREATED":
                    continue
                if item.get("case_id") != case_id or item.get("diary_id") != diary_id:
                    continue
                visible.append(item)
                created = timestamp(item.get("created_at"))
                row = select_fields(item, "entry_id", "para_number", "description", "activity_date",
                                    "activity_time", "action_location", text_limit=1600)
                row["diary_id"] = diary_id
                if created:
                    row["created_at_ist"] = created.astimezone(IST).isoformat()
                description = item.get("description")
                if not isinstance(description, str) or not description.strip():
                    api_client.missing_fields(["description"])
                    row.pop("description", None)
                    row["missing_fields"] = ["description"]
                elif len(description) > 1600:
                    row["description_truncated"] = True
                recent.append((created, row))
            forward_read({**result, "progress": visible})
            # The API returns ascending entryNumber. Preserve that order as the tie breaker.
            recent.reverse()
            if recent and all(created is not None for created, _ in recent):
                recent.sort(key=lambda pair: pair[0], reverse=True)
            skip = args["entry_offset"] if scanned == 1 else 0
            count = args["limit"] - len(entries)
            entries.extend(row for _, row in recent[skip:skip + count])
            if len(recent) > skip + count:
                return {"ok": True, "case_id": case_id, "progress": entries, "has_more": True,
                        "next_diary_offset": offset + scanned - 1, "next_entry_offset": skip + count}
            if len(entries) >= args["limit"]:
                break
        more = not args["diary_id"] and offset + scanned < len(diaries)
        return {"ok": True, "case_id": case_id, "progress": entries, "has_more": more,
                "next_diary_offset": offset + scanned if more else None, "next_entry_offset": 0}

    async def execute(self, name, args):
        user = await self.authorize()
        if name == "get_conversation_history":
            if args["conversation_id"] != self.conversation_id:
                return failure("RESOURCE_NOT_FOUND")
            page = await run_in_threadpool(transcript_service.recent_messages, user, self.conversation_id)
            return {"ok": True, "messages": [select_fields(row, "role", "content", "sequence_number") for row in page]}
        if name == "get_ocr_document":
            return await self.ocr_document(user, args)
        if name == "get_cases":
            data, meta = await self.cases(args["page"], args["limit"], forward=True)
            return {"ok": True, "cases": [
                select_fields(row, "id", "status", "title", "firNumber", "createdAt")
                for row in data[:args["limit"]]
            ], "pagination": select_fields(meta, "page", "limit", "total", "has_next")}

        case_id, error = await self.resolve(user, args)
        if error:
            return error
        if name == "get_case_status":
            result = await self.case_details(user, case_id, ["status"])
            result.pop("missing_fields")
            return result
        if name == "get_case_details":
            requested = args.get("fields") or (list(CASE_FIELDS) + ["complainant_names", "case_number", "ocr_document_id"])
            return await self.case_details(user, case_id, requested)
        if name == "get_case_evidence":
            result = await self.diary_read(f"/case/{case_id}/evidence")
            evidence = rows(result, "evidence")
            if result.get("case_id", case_id) != case_id:
                return failure("TOOL_RESPONSE_INVALID")
            forward_read(result)
            if args["count_only"]:
                return {"ok": True, "case_id": case_id, "count": len(evidence)}
            start, limit = args["offset"], args["limit"]
            return {"ok": True, "case_id": case_id, "count": len(evidence), "evidence": [
                select_fields(row, "evidenceId", "evidenceNo", "evidenceCategory", "description",
                              "originalFilename", "mimeType", "fileSize", "diaryId", "paragraphNo",
                              text_limit=800)
                for row in evidence[start:start + limit]
            ], "has_more": start + limit < len(evidence)}
        result = await self.diary_read(f"/case/{case_id}/diaries")
        diaries = list(reversed(diary_records(result, case_id)))
        if name in ("get_latest_diary", "get_case_diaries"):
            if result.get("case_id", case_id) != case_id or not isinstance(result.get("diaries"), list):
                return failure("TOOL_RESPONSE_INVALID")
            forward_read({**result, "diaries": list(reversed(diaries))})
        if name == "get_latest_diary":
            if not diaries:
                return failure("DIARY_NOT_FOUND")
            return {"ok": True, "case_id": case_id, "diary": select_fields(diaries[0], *DIARY_FIELDS)}
        if name == "get_case_diaries":
            start, limit = args["offset"], args["limit"]
            items = []
            for row in diaries[start:start + limit]:
                item = normalize_diary(row, case_id, row["diary_id"], listing=result)
                if not args["include_pdf_url"]:
                    item = select_fields(item, *DIARY_FIELDS, "pdf_status")
                items.append(item)
            return {"ok": True, "case_id": case_id, "count": len(diaries), "diaries": items,
                    "has_more": start + limit < len(diaries),
                    **(case_pdf(result, case_id) if args["include_pdf_url"] else {})}
        return await self.progress(user, case_id, diaries, args)
