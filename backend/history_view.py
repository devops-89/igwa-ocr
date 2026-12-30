"""Read models for the Flutter conversation history."""

from backend.tenancy import read_scope
from datetime import timezone
from functools import lru_cache
from typing import Any, Literal
from urllib.parse import urlsplit

from bson import ObjectId
from pydantic import BaseModel

from backend.history_repo import conversation_public
from backend.history_pdf import pdf_fields, pdf_reference
from backend.history_schema import ConversationCaseMetadata
from backend.resource_access import _case_filter
from backend.service import APIError


class ConversationSummary(BaseModel):
    conversation_id: str
    chat_type: Literal["case_diary", "query"]
    title: str
    case_id: str | None
    fir_number: str | None
    latest_diary_url: str | None
    message_count: int
    created_at: str
    updated_at: str


class Turn(BaseModel):
    id: str
    action: Literal["ocr", "create_case_diary", "chat", "paraphrase", "case_progress", "upload_evidence", "lock_diary"]
    request: dict[str, Any]
    response: dict[str, Any]
    created_at: str


class ConversationDetail(ConversationSummary):
    id: str
    diary_id: str | None
    case_data: dict[str, Any] | None
    turns: list[Turn]


class ConversationSummaryListItem(ConversationSummary, ConversationCaseMetadata):
    pass


class HistoryListEnvelope(BaseModel):
    success: bool = True
    status_code: int = 200
    data: list[ConversationSummaryListItem]
    next_cursor: str | None = None
    has_more: bool = False


class HistoryDetailEnvelope(BaseModel):
    success: bool = True
    status_code: int = 200
    data: ConversationDetail


def _iso(value):
    return (value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"))


def _localized(value):
    if isinstance(value, dict):
        return value.get("hi") or value.get("org") or value.get("en")
    return value


def _ocr_files(files, upload, response):
    upload = upload or {}
    document_id = response["document_id"]
    upload_id = pdf_reference(upload)
    primary_id = document_id if upload_id in (None, document_id) else None
    filename = (upload.get("data") or {}).get("filename")
    if upload_id == document_id and filename and (not files or (len(files) == 1 and isinstance(files[0], str))):
        files = [filename]

    entries = []
    for file in files:
        if isinstance(file, dict):
            name = file.get("file_name") or file.get("filename")
            reference = file.get("ocr_document_id") or file.get("document_id")
        else:
            name = file
            # A legacy list of names has no per-file IDs. A single file can use the paired result ID.
            reference = primary_id if len(files) == 1 else None
        if isinstance(name, str) and name:
            entries.append((name, reference if isinstance(reference, str) else None))
    return entries


def _public_blob_url(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname == parsed.netloc.lower()
                and parsed.hostname.endswith(".public.blob.vercel-storage.com") and parsed.path):
            return value
    except ValueError:
        pass
    return None


def _case_data(case):
    fields = (
        "status", "title", "firNumber", "firDate", "firDocument", "policeStation", "district",
        "firRegisteredBy", "accusedPersons", "legalSections", "incidentDate", "incidentLocation",
        "casePreview",
    )
    data = {field: _localized(case.get(field)) for field in fields}
    data["firDate"] = data["firDate"] or _localized(case.get("fIRDate"))
    data["legalSections"] = data["legalSections"] or _localized(case.get("legalSection"))
    for field in ("accusedPersons", "legalSections"):
        value = data[field]
        data[field] = [text for item in (value if isinstance(value, list) else [value])
                       if isinstance(text := _localized(item), str)]
    for field in ("firDate", "incidentDate"):
        value = data[field]
        if hasattr(value, "isoformat"):
            data[field] = value.isoformat()[:10]
    return {"id": str(case["_id"]), **data, "casePdfUrl": _public_blob_url(case.get("casePdfUrl"))}


_DIARY_FIELDS = {key: 1 for key in (
    "caseId", "contentRevision", "pdfRevision", "pdfUrl", "downloadUrl", "createdById",
    "diaryNo", "diaryDate", "createdAt", "isLocked",
)}


class HistoryView:
    def __init__(self, repo, owner, base_url):
        self._turn_diaries = {}
        self.repo = repo
        self.owner = owner
        self.base_url = base_url.rstrip("/")
        self.case = lru_cache(maxsize=None)(self._case)
        self.diary = lru_cache(maxsize=None)(self._diary)

    def _case(self, case_id):
        if not ObjectId.is_valid(case_id):
            return None
        return self.repo.database.cases.find_one(
            {"_id": ObjectId(case_id), **_case_filter(self.owner)}, {"rawFirMetadata": 0},
        )

    def _diary(self, case_id, diary_id=None):
        if not case_id or (diary_id is not None and not ObjectId.is_valid(diary_id)):
            return None
        if diary_id is not None and case_id in self._turn_diaries:
            return self._turn_diaries[case_id].get(ObjectId(diary_id))
        scope = {"caseId": {"$in": [case_id, ObjectId(case_id)]}, **read_scope(self.owner), "deletedAt": None}
        if diary_id is not None:
            scope["_id"] = ObjectId(diary_id)
        return self.repo.database.case_diaries.find_one(
            scope, _DIARY_FIELDS,
            sort=[("diaryNo", -1), ("_id", -1)],
        )

    def diary_url(self, diary):
        if not diary:
            return None
        url = _public_blob_url(diary.get("pdfUrl")) or _public_blob_url(diary.get("downloadUrl"))
        if not url:
            return None
        if "contentRevision" in diary or "pdfRevision" in diary:
            revision = diary.get("pdfRevision")
            return url if revision is not None and revision == (diary.get("contentRevision") or 0) else None
        if diary.get("isLocked"):
            return url
        if not diary.get("createdAt"):
            return None
        edited = self._edited(diary)
        return None if edited else url

    def message_data(self, case_id, message):
        data = dict(message.get("data") or {})
        refs = message.get("references") or {}
        url_fields = ("pdf_download_url", "download_url", "diary_pdf_url", "case_pdf_url", "pdf_url")
        if not any(field in data for field in url_fields):
            return data
        if message.get("type") not in ("diary_generated", "progress_added", "evidence_added", "diary_locked"):
            return data
        case = self.case(case_id) if case_id == refs.get("case_id") else None
        diary_id = refs.get("diary_id")
        diary = self.diary(case_id, diary_id) if case and diary_id else None
        for field in url_fields:
            if field not in data:
                continue
            # The old download-pdf route addresses an individual diary. The Diary
            # service's other pdf_download_url/download_url values address the case.
            old_url = data[field]
            legacy_diary_path = (isinstance(old_url, str) and
                                 old_url.split("?", 1)[0].endswith(f"/download-pdf/{diary_id}"))
            if field in ("diary_pdf_url", "pdf_url") or (legacy_diary_path and message.get("type") != "progress_added"):
                data[field] = self.diary_url(diary)
            else:
                data[field] = _public_blob_url(case.get("casePdfUrl")) if diary else None
        return data

    def summary(self, doc, count, case, diary):
        public = conversation_public(doc)
        case_id = str(case["_id"]) if case else None
        fir = _localized(case.get("firNumber")) if case else None
        return {
            "conversation_id": public["conversation_id"],
            "chat_type": "case_diary" if case_id or doc.get("chat_type") == "case_diary" else "query",
            "title": public["title"], "case_id": case_id,
            "fir_number": str(fir) if fir is not None else None,
            "latest_diary_url": self.diary_url(diary),
            "message_count": count,
            "created_at": _iso(public["created_at"]), "updated_at": _iso(public["updated_at"]),
        }

    def detail(self, doc, *, original_pdfs=False, messages=None):
        case = self.case(doc.get("case_id"))
        if doc.get("case_id") and case is None:
            raise APIError(404, "conversation_not_found", "Conversation not found.")
        case_id = str(case["_id"]) if case else None
        diary = self.diary(case_id)
        scope = {"conversation_id": doc["_id"], **read_scope(self.owner), "user_id": self.owner, "status": "completed"}
        turns = []
        uploads = []
        pending = {}
        if messages is None:
            messages = list(self.repo.messages.find(scope).sort("sequence_number", 1))
            if case_id:
                ids = {ObjectId(ref["diary_id"]) for message in messages
                       if (ref := message.get("references")) and str(ref.get("case_id")) == case_id
                       and ObjectId.is_valid(ref.get("diary_id"))}
                self._turn_diaries[case_id] = {d["_id"]: d for d in self.repo.database.case_diaries.find(
                    {"caseId": {"$in": [case_id, ObjectId(case_id)]}, **read_scope(self.owner), "deletedAt": None, "_id": {"$in": list(ids)}},
                    _DIARY_FIELDS,
                )} if ids else {}
        for message in messages:
            source = message.get("source") or "chatbot"
            sequence = message["sequence_number"]
            request_id = message.get("request_id")
            if message["role"] == "user":
                pending[(source, request_id or sequence)] = message
            elif message["role"] == "assistant":
                previous = pending.pop((source, request_id or sequence - 1), None)
                turn = self._turn(doc, case_id, message, previous)
                if turn:
                    turns.append(turn)
                    if original_pdfs and turn["action"] == "ocr":
                        response = turn["response"]
                        files = _ocr_files(turn["request"]["files"], previous, response)
                        uploads.append((turn["request"], files))
                        data = {
                            key: value for key, value in (message.get("data") or {}).items()
                            if key not in {"file_upload_status", "file_url", "content_type",
                                           "file_size", "file_url_expires_at"}
                        }
                        if data:
                            response["data"] = data
        if uploads:
            originals = pdf_fields(self.owner, doc["_id"],
                                   (ref for _, files in uploads for _, ref in files),
                                   include_stored_content_type=True)
            for request, files in uploads:
                request["files"] = [
                    {"file_name": name, "file_url": originals.get(ref, {}).get("file_url"),
                     "content_type": originals.get(ref, {}).get("content_type") or
                     ("application/pdf" if name.lower().endswith(".pdf") else None)}
                    for name, ref in files
                ]
        summary = self.summary(doc, self.repo.message_count(self.owner, doc["_id"]), case, diary)
        return {
            **summary, "id": summary["conversation_id"], "diary_id": str(diary["_id"]) if diary else None,
            "case_data": _case_data(case) if case else None, "turns": turns,
        }

    def _evidence(self, case_id, diary_id, summaries):
        fields = (
            "caseId", "firNumber", "evidenceNo", "evidenceId", "evidenceCategory", "description",
            "originalFilename", "fileSize", "mimeType", "diaryId", "paragraphNo",
        )
        ids = [item["evidence_id"] for item in summaries if item.get("evidence_id")]
        if not ids:
            return []
        records = self._evidence_records(case_id, diary_id, ids, fields)
        items = {}
        for record in records:
            oid = str(record["_id"])
            name = record.get("originalFilename")
            stored = record.get("blobUrl")
            url = _public_blob_url(stored)
            if not stored:
                url = _public_blob_url(record.get("url")) or _public_blob_url(record.get("fileUrl"))
            if not url and record.get("localPath"):
                url = f"{self.base_url}/python/api/evidence/{oid}/file"
            items[record["evidenceId"]] = {
                **{field: record[field] for field in fields if field in record},
                "_id": oid, "storedFilename": name, "url": url,
            }
        return [items[evidence_id] for evidence_id in ids if evidence_id in items]

    def _turn(self, doc, case_id, message, previous):
        cid = str(doc["_id"])
        kind = message.get("type", "text")
        refs = message.get("references") or {}
        payload = message.get("data") or {}
        previous = previous or {}
        submitted = previous.get("data") or {}
        request = {"conversation_id": cid}
        response = {"success": True, "conversation_id": cid}
        if kind == "text" and message.get("source", "chatbot") in (None, "chatbot", "voice"):
            action = "chat"
            request["query"] = previous.get("content", "")
            request["source"] = submitted.get("source")
            response.update(answer=message.get("content", ""), sources=(message.get("metadata") or {}).get("sources") or [])
        elif kind == "ocr_result":
            action = "ocr"
            document_id, job_id = refs.get("ocr_document_id"), refs.get("job_id")
            if not isinstance(document_id, str) or not isinstance(job_id, str):
                return None
            ocr = self._ocr(cid, document_id, job_id)
            if ocr is None:
                return None
            response.update(ocr)
            response.setdefault("message", message.get("content", ""))
            request.update(query=submitted.get("query", ""), files=submitted.get("files") or
                           ([ocr["filename"]] if ocr.get("filename") else []))
        elif kind in ("paraphrase", "paraphrase_result"):
            action = "paraphrase"
            request["text"] = submitted.get("text", previous.get("content", ""))
            if isinstance(submitted.get("is_edited"), bool):
                request["is_edited"] = submitted["is_edited"]
            response["data"] = {"paraphrased_text": payload.get("paraphrased_text", message.get("content", ""))}
        elif kind in ("diary_generated", "progress_added", "evidence_added", "diary_locked"):
            if not case_id or str(refs.get("case_id")) != case_id or not refs.get("diary_id"):
                return None
            diary = self.diary(case_id, refs["diary_id"])
            if diary is None:
                return None
            if kind == "diary_locked":
                if payload.get("is_locked") is not True or diary.get("isLocked") is not True:
                    return None
                # Older diaries may only carry ownership through the authorized case.
                creator = diary.get("createdById")
                if creator is not None and str(creator) != self.owner:
                    return None
                action = "lock_diary"
                request["diary_id"] = str(diary["_id"])
                number = diary.get("diaryNo")
                response.update(
                    case_id=case_id, diary_id=request["diary_id"], message=message.get("content", ""),
                    diary_number=str(number).zfill(2) if number is not None else None,
                    isDiaryLocked=payload["is_locked"], entry_id=refs.get("entry_id"),
                    pdf_download_url=self.diary_url(diary),
                )
            else:
                case = self.case(case_id)
                pdf_url = (_public_blob_url(case.get("casePdfUrl")) if kind == "progress_added"
                           else self.diary_url(diary))
                response.update(self.message_data(case_id, message), case_id=case_id, diary_id=str(diary["_id"]),
                                message=message.get("content", ""), pdf_download_url=pdf_url)
                if kind == "diary_generated":
                    action = "create_case_diary"
                    response["case_diary"] = {"diary_number": payload.get("diary_number"), "entries": []}
                elif kind == "progress_added":
                    action = "case_progress"
                    request["progress"] = previous.get("content", "")
                    response["entry_id"] = refs.get("entry_id")
                else:
                    action = "upload_evidence"
                    files = submitted.get("files") or []
                    request.update(description=submitted.get("description"),
                                   files=[file["filename"] for file in files if file.get("filename")],
                                   evidence_category=[file["category"] for file in files if file.get("category")])
                    response.update(
                        diary_no=diary.get("diaryNo"), diary_date=diary.get("diaryDate"),
                        uploaded_at=_iso(message["created_at"]),
                        evidence=self._evidence(case_id, str(diary["_id"]), payload.get("evidence") or []),
                    )
            response.pop("diary_details", None)
            number, locked = diary.get("diaryNo"), diary.get("isLocked")
            if str(number).isdigit() and isinstance(locked, bool):
                response["diary_details"] = {
                    "diary_id": str(diary["_id"]), "diaryNo": str(number).zfill(2), "isDiaryLocked": locked,
                }
        else:
            return None
        return {"id": str(message["_id"]), "action": action, "request": request, "response": response,
                "created_at": _iso(message["created_at"])}

    def _edited(self, diary):
        return self.repo.database.case_diary_entries.find_one(
            {"caseId": diary["caseId"], "caseDiaryId": str(diary["_id"]), **read_scope(self.owner), "deletedAt": None,
             "$or": [{"updatedAt": None}, {"updatedAt": {"$gt": diary["createdAt"]}}]}, {"_id": 1},
        )

    def _evidence_records(self, case_id, diary_id, ids, fields):
        return self.repo.database.evidences.find(
            {"caseId": case_id, "diaryId": diary_id, **read_scope(self.owner), "deletedAt": None, "evidenceId": {"$in": ids}},
            {field: 1 for field in (*fields, "localPath", "blobUrl", "url", "fileUrl")},
        )

    def _ocr(self, cid, document_id, job_id):
        return self.repo.database.ocr_documents.find_one(
            {"document_id": document_id, "job_id": job_id, **read_scope(self.owner), "user_id": self.owner,
             "conversation_id": cid, "status": "completed", "deleted_at": None},
            {"_id": 0, "document_id": 1, "job_id": 1, "status": 1, "filename": 1,
             "isFir": 1, "ocr_data": 1, "metadata": 1, "metadata_status": 1, "message": 1},
        )
