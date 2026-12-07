"""Orchestrate user-approved operations through the existing IGWA APIs."""

import asyncio
from datetime import date, datetime
import hashlib
import json
from time import monotonic
from typing import Annotated
import unicodedata
from urllib.parse import urlsplit
from uuid import uuid4

from bson import ObjectId
from pydantic import Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from backend.config import get_settings as chatbot_settings
from backend.db import db_errors, get_db
from backend.resource_access import _case_filter, authorize_references
from backend.service import APIError
from backend.voice import api_client, transcript_service, workflow_store
from backend.voice.function_tools import Arguments, Identifier, Pagination, failure
from backend.voice.ocr_result import (
    document_classification, fir_classification_error, metadata_fields, ocr_state, ocr_text, ocr_text_ready,
)
from backend.voice.real_tools import CaseSelection, Conversation, DIARY_FIELDS, OCRSelection, ROOT, bounded_fields, canonical_uuid, conversation_ocr_ids, rows, select_fields

Correction = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
FIR_FIELDS = {
    "fir_number": "firNumber", "police_station": "policeStation", "district": "district",
    "fir_date": "fIRDate", "complainant_name": "complaintName", "case_number": "caseNumber",
    "incident_date": "incidentDate", "incident_location": "incidentLocation", "title": "title",
    "case_type": "caseType",
}
REQUIRED = ("firNumber", "policeStation", "district", "fIRDate", "complaintName")


class FIRCorrections(Arguments):
    fir_number: Correction | None = None
    police_station: Correction | None = None
    district: Correction | None = None
    fir_date: Correction | None = None
    complainant_name: Correction | None = None
    case_number: Correction | None = None
    incident_date: Correction | None = None
    incident_location: Correction | None = None
    legal_section: Correction | None = None
    accused_names: list[Correction] | None = Field(None, max_length=20)


class GenerateDiary(Arguments):
    corrections: FIRCorrections | None = None
    summary: Correction | None = None


class AddProgress(CaseSelection):
    progress: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]


WORKFLOW_TOOLS = {
    "request_fir_upload": (Arguments, "Open the FIR PDF upload flow. A pending response means the user can now select a file, not that OCR succeeded."),
    "get_ocr_document": (OCRSelection, "Read selected fields or a targeted OCR excerpt from an owned document, including non-FIR documents."),
    "get_fir_metadata": (OCRSelection, "Read FIR metadata for the verified OCR document. Never infer missing fields."),
    "get_conversation_history": (Conversation, "Read recent completed messages in the active conversation."),
    "get_user_cases": (Pagination, "List the caller's cases newest first, including the total count."),
    "get_latest_diary": (CaseSelection, "Read the latest diary's metadata and available PDF URL."),
    "select_case": (CaseSelection, "Select an owned case after user disambiguation. Use newest only if requested."),
    "generate_case_diary": (GenerateDiary, "Prepare diary generation from the verified FIR and its original application. Include only corrections and a separate diary summary explicitly supplied by the user. Client approval is required."),
    "add_case_progress": (AddProgress, "Prepare the user's exact factual progress text for client approval."),
    "request_evidence_upload": (CaseSelection, "Ask the application to upload evidence to the selected case and conversation."),
    "lock_diary": (CaseSelection, "Prepare locking the latest diary. The application must explicitly confirm the exact diary."),
}
WRITES = {"generate_case_diary", "add_case_progress", "lock_diary"}


def pdf_url(value):
    if isinstance(value, str) and len(value) <= 2048:
        try:
            url = urlsplit(value)
            if url.scheme == "https" and url.hostname and not (url.username or url.password or url.query or url.fragment):
                return value
        except ValueError:
            pass
    return None


def ocr_application(document):
    application = metadata_fields(document).get("application")
    text = application.get("text") if isinstance(application, dict) and application.get("found") is True else None
    return text if isinstance(text, str) and text.strip() else None


def fir_payload(document_id, document, corrections, *, supplied_application=None, summary=None):
    """Validate the same required fields for the status indicator and the write preview."""
    state = ocr_state(document)
    if state != "READY":
        return None, failure(state)
    if code := fir_classification_error(document):
        return None, failure(code)
    if not canonical_uuid(document_id):
        return None, failure("OCR_DOCUMENT_NOT_FOUND")
    meta = metadata_fields(document)
    payload = {alias: value for key, alias in FIR_FIELDS.items()
               if isinstance(value := corrections.get(key, meta.get(key)), str) and value.strip()}
    sections = corrections.get("legal_section") or ", ".join(bounded_fields(meta, ["legal_sections"]).get("legal_sections", []))
    if sections:
        payload["legalSection"] = sections
    accused = corrections.get("accused_names") or bounded_fields(meta, ["accused_names"]).get("accused_names")
    if accused:
        payload["accusedPersons"] = accused
    missing = [key for key in REQUIRED if key not in payload]
    if missing:
        return None, {**failure("FIR_METADATA_REQUIRED"), "missing_fields": missing}
    for field in ("fIRDate", "incidentDate"):
        if field not in payload:
            continue
        try:
            value = payload[field].strip()
            try:
                payload[field] = date.fromisoformat(value).isoformat()
            except ValueError:
                payload[field] = datetime.strptime(value, "%d/%m/%Y").date().isoformat()
        except ValueError:
            return None, {**failure("FIR_METADATA_INVALID"), "invalid_fields": [field]}
    narrative = ocr_application(document) or supplied_application
    if not isinstance(narrative, str) or not narrative.strip():
        return None, {**failure("FIR_APPLICATION_REQUIRED"), "missing_fields": ["application"],
                      "document_id": document_id,
                      "message": "Provide and verify the verbatim original complaint/application before generating a diary."}
    payload.update(firDocument=document_id, application=narrative, caseNumber=payload.get("caseNumber"), summary=summary)
    return payload, None


def document_diagnostics(document_id, result):
    state = ocr_state(result)
    _, error = fir_payload(document_id, result, {})
    metadata = metadata_fields(result)
    data = result.get("ocr_data")
    pages = data.get("pages") if isinstance(data, dict) else None
    kind = metadata.get("document_type")
    return {
        "ocr_status": result.get("status"),
        "metadata_status": result.get("metadata_status"),
        "metadata_code": "OCR_METADATA_UNAVAILABLE" if state == "READY"
        and (result.get("metadata_status") != "completed" or not metadata) else None,
        "page_count": len(pages) if isinstance(pages, list) else None,
        "text_char_count": len(ocr_text(result)),
        "document_type": kind[:250] if isinstance(kind, str) else None,
        "classification": document_classification(result),
        "qna_ready": ocr_text_ready(result),
        "diary_eligible": error is None,
        "diary_code": error["code"] if error else None,
        **({key: error[key] for key in ("missing_fields", "invalid_fields") if key in error} if error else {}),
    }


def matching_cases(owner, payload):
    # Match the Diary service's FIR identity rules before its single-result lookup.
    def names(value):
        values = value.values() if isinstance(value, dict) else [value]
        return {"".join(unicodedata.normalize("NFC", str(item or "")).replace("थाना", "").split()).casefold()
                for item in values} - {""}

    with db_errors():
        cases = get_db()["cases"].find(
            {"firNumber": payload["firNumber"], **_case_filter(owner)},
            {"policeStation": 1, "district": 1},
        )
        with cases:
            return [str(case["_id"]) for case in cases if all(
                names(case.get(key)) & names(payload[key]) for key in ("policeStation", "district")
            )]


class VoiceWorkflow:
    def __init__(self, access, session, emit, cue, *, request_id=None):
        self.access = access
        self.session = session
        self.settings = access.settings
        self.emit = emit
        self.cue = cue
        self.request_id = request_id
        self.context = {}
        self.pending = None
        self.supplied_application: tuple[str, str] | None = None
        self.awaiting_fir = False
        self.upload_requested = False
        self.upload_deadline: float | None = None
        self.verified_document_id = None
        self.last_fir_status = None
        self.lock = asyncio.Lock()

    async def save(self, user, **values):
        await run_in_threadpool(workflow_store.save_context, user, self.access.conversation_id, values)
        self.context.update(values)

    async def restore(self, user, conversation):
        saved = conversation.get("voice_workflow") or {}
        case_id = saved.get("case_id") or conversation.get("case_id")
        if case_id:
            try:
                case_id = await run_in_threadpool(authorize_references, user.user_id, case_id)
            except APIError as exc:
                if exc.status_code != 404:
                    raise
                case_id = None
        self.session.case_id = case_id
        self.context = {**saved, "case_id": case_id}
        self.last_fir_status = saved.get("ocr_status")
        if not self.context.get("document_id"):
            candidates = await run_in_threadpool(conversation_ocr_ids, user, self.access.conversation_id)
            if len(candidates) == 1:
                self.context["document_id"] = next(iter(candidates))
        if case_id != saved.get("case_id") or not case_id:
            self.context.update(diary_id=None, diary_status=None, latest_diary_url=None)

    def notice(self, kind, **fields):
        self.emit(kind, **fields)
        self.cue({"event": kind, **fields})

    async def document(self, document_id):
        return await self.access.read_ocr(document_id, excerpt=True, timeout=self.settings.ocr_request_timeout)

    async def uploaded(self, document_id):
        document_id = canonical_uuid(document_id)
        user = await self.access.authorize()
        if not document_id:
            return failure("RESOURCE_NOT_FOUND")
        result = await self.document(document_id)
        if result is None:
            return failure("RESOURCE_NOT_FOUND")
        # Serialize changes to the selected FIR, but do not hold the lock while polling.
        async with self.lock:
            self.awaiting_fir = True
            self.verified_document_id = None
            self.last_fir_status = None
            await self.save(user, document_id=document_id, ocr_status="processing", fir_number=None)
            self.session.ocr_document_id = document_id
            if ocr_text_ready(result):
                self.verified_document_id = document_id
            self.emit("upload_completed", document_id=document_id, **document_diagnostics(document_id, result))
        stop = monotonic() + self.settings.ocr_request_timeout
        announced = False
        while True:
            status = ocr_state(result)
            if status != "OCR_PENDING":
                async with self.lock:
                    if self.context.get("document_id") != document_id:
                        return failure("UPLOAD_REPLACED")
                    diagnostics = document_diagnostics(document_id, result)
                    metadata = metadata_fields(result)
                    await self.save(await self.access.authorize(), ocr_status=status,
                                    fir_number=metadata.get("fir_number") if diagnostics["classification"] == "FIR" else None,
                                    ocr_classification=diagnostics["classification"],
                                    ocr_diary_code=diagnostics["diary_code"])
                    self.emit("ocr_completed", document_id=document_id, status=status,
                              ready=status == "READY", **diagnostics)
                    self.finish_upload(status, document_id=document_id, diagnostics=diagnostics)
                return {"ok": status == "READY", "code": status}
            if not announced:
                self.notice("ocr_processing", document_id=document_id, **document_diagnostics(document_id, result))
                announced = True
            remaining = stop - monotonic()
            if remaining <= 0:
                return failure("OCR_PENDING")
            await asyncio.sleep(min(2, remaining))
            await self.access.authorize()
            async with asyncio.timeout(max(.01, stop - monotonic())):
                if result.get("status") == "completed":
                    metadata = await self.access.read_ocr(
                        document_id, timeout=min(10, self.settings.ocr_request_timeout),
                    )
                    if metadata:
                        result = {**result, **metadata}
                else:
                    result = await self.document(document_id) or result

    def request_upload(self, *, replace=False):
        if self.verified_document_id and not replace and not self.awaiting_fir:
            return {"ok": True, "code": "FIR_ALREADY_VERIFIED", "document_id": self.verified_document_id}
        if self.upload_requested:
            return {**failure("FIR_UPLOAD_REQUIRED"), "upload_required": True, "ready": False}
        self.awaiting_fir = self.upload_requested = True
        self.upload_deadline = monotonic() + max(60, self.settings.ocr_request_timeout)
        self.verified_document_id = None
        self.last_fir_status = None
        self.emit("upload_required", upload_kind="fir", method="POST", path="/python/ocr/upload",
                  conversation_id=self.access.conversation_id, file_field="file",
                  timeout_seconds=self.settings.ocr_request_timeout)
        return {**failure("FIR_UPLOAD_REQUIRED"), "upload_required": True, "ready": False}

    def begin_verification(self):
        # Direct clients may submit a pre-uploaded document. After a failed or
        # cancelled attempt, an explicit request opens the next upload.
        if not self.upload_requested and self.last_fir_status not in (None, "READY", "processing"):
            return False
        self.awaiting_fir = self.upload_requested = True
        self.upload_deadline = None
        self.verified_document_id = None
        self.last_fir_status = None
        return True

    def finish_upload(self, status, *, document_id=None, diagnostics=None):
        self.awaiting_fir = self.upload_requested = False
        self.upload_deadline = None
        self.last_fir_status = status
        if status == "READY":
            self.verified_document_id = document_id
        elif status not in ("OCR_TIMEOUT", "OCR_PENDING"):
            self.verified_document_id = None
        if document_id:
            classification = {key: diagnostics[key] for key in
                              ("metadata_status", "classification", "diary_eligible", "diary_code")
                              if diagnostics and key in diagnostics}
            self.cue({"event": "ocr_completed", "document_id": document_id, "status": status,
                      "ready": status == "READY", **classification})
        else:
            self.cue({"event": "ocr_upload_outcome", "code": status, "ready": False})

    async def choose(self, user, args):
        case_id, error = await self.access.resolve(user, args)
        if error:
            if error["code"] == "CASE_AMBIGUOUS":
                self.emit("case_selection_required", cases=error.get("cases", []))
            return case_id, error
        return case_id, None

    async def latest(self, case_id):
        response = await self.access.diary_read(f"/case/{case_id}/diaries")
        diaries = rows(response, "diaries")
        return diaries[-1] if diaries else None

    async def execute(self, name, args):
        async with self.lock:
            user = await self.access.authorize()
            if name == "request_fir_upload":
                return self.request_upload(replace=True)
            if name == "get_user_cases":
                return await self.access.execute("get_cases", args)
            if name == "get_conversation_history":
                cid = self.access.conversation_id
                if args["conversation_id"] != cid or not ObjectId.is_valid(cid):
                    return failure("RESOURCE_NOT_FOUND")
                response = await api_client.request(
                    "GET", self.settings.chatbot_api_base_url, f"/python/chat/conversations/{cid}/messages",
                    self.access.token, params={"format": "raw", "limit": 10},
                    timeout=self.settings.tool_request_timeout, api_key=chatbot_settings().chatbot_api_key,
                )
                data = response.get("data")
                if not isinstance(data, dict):
                    return failure("TOOL_RESPONSE_INVALID")
                items = rows(data, "messages")
                return {"ok": True, "messages": [
                    select_fields(row, "role", "content", "sequence_number", "source", "type")
                    for row in items if row.get("status") == "completed"
                ]}
            if name in ("get_ocr_document", "get_fir_metadata"):
                if name == "get_fir_metadata":
                    args = {**args, "excerpt_query": ""}
                if self.awaiting_fir and (name == "get_fir_metadata" or not self.verified_document_id):
                    return failure("OCR_NOT_VERIFIED")
                if not self.verified_document_id and self.last_fir_status not in (
                    None, "processing", "READY", "UNSUPPORTED_DOCUMENT", "OCR_METADATA_UNAVAILABLE"
                ):
                    return failure("OCR_NOT_VERIFIED")
                current = self.verified_document_id or self.context.get("document_id")
                if current:
                    if args.get("document_id") and canonical_uuid(args["document_id"]) != current:
                        return failure("OCR_DOCUMENT_MISMATCH")
                    document = await self.document(current) or {}
                    state = ocr_state(document)
                    if not ocr_text_ready(document):
                        return failure(state)
                    if name == "get_fir_metadata":
                        if code := fir_classification_error(document):
                            return failure(code)
                    elif document.get("metadata_status") != "completed" or not metadata_fields(document):
                        if not args.get("excerpt_query"):
                            return failure("OCR_METADATA_UNAVAILABLE")
                        document = {**document, "metadata": None}
                    result = await self.access.ocr_fields(current, args, result=document)
                    return {**result, "classification": document_classification(document),
                            "metadata_status": document.get("metadata_status")}
                return await self.access.ocr_document(user, args)
            if name in WRITES:
                if not self.settings.enable_workflow_writes:
                    return failure("WRITE_DISABLED")
                return await self.prepare(user, name, args)
            case_id, error = await self.choose(user, args)
            if error:
                return error
            if name == "select_case":
                await self.save(user, case_id=case_id, diary_id=None, latest_diary_url=None, diary_status=None)
                return {"ok": True, "case_id": case_id}
            if name == "get_latest_diary":
                diary = await self.latest(case_id)
                if not diary or not ObjectId.is_valid(diary.get("diary_id")):
                    return failure("DIARY_NOT_FOUND")
                data = select_fields(diary, *DIARY_FIELDS, "pdf_status")
                if url := pdf_url(diary.get("pdf_url")):
                    data["pdf_url"] = url
                await self.save(user, case_id=case_id, diary_id=diary["diary_id"],
                                latest_diary_url=url, diary_status=data.get("status"))
                return {"ok": True, "case_id": case_id, "diary": data}
            if not self.settings.enable_workflow_writes:
                return failure("WRITE_DISABLED")
            if not await self.latest(case_id):
                return failure("DIARY_REQUIRED")
            conversation = await run_in_threadpool(transcript_service.open_conversation, user, self.access.conversation_id)
            if conversation.get("case_id") not in (None, case_id):
                return failure("WORKFLOW_CONFLICT")
            self.emit("upload_required", upload_kind="evidence", method="POST",
                      path=f"{ROOT}/{case_id}/evidence/upload", case_id=case_id,
                      conversation_id=self.access.conversation_id, file_field="files",
                      category_field="evidence_category")
            return {"ok": True, "upload_required": True}

    async def fir_request(self, user, args):
        document_id = self.context.get("document_id")
        if self.awaiting_fir:
            if self.last_fir_status:
                return None, failure(self.last_fir_status)
            if not self.upload_requested:
                return None, self.request_upload()
            return None, failure("OCR_NOT_VERIFIED")
        if self.last_fir_status not in (
            None, "processing", "READY", "UNSUPPORTED_DOCUMENT", "OCR_METADATA_UNAVAILABLE"
        ):
            return None, failure(self.last_fir_status)
        if not document_id:
            return None, self.request_upload()
        document = await self.document(document_id)
        corrections = {key: value for key, value in (args.get("corrections") or {}).items() if value is not None}
        narrative = (self.supplied_application[1] if self.supplied_application
                     and self.supplied_application[0] == document_id else None)
        payload, error = fir_payload(document_id, document or {}, corrections, supplied_application=narrative,
                                     summary=args.get("summary"))
        if error:
            return None, error
        cases = await run_in_threadpool(matching_cases, user.user_id, payload)
        if len(cases) > 1:
            case_id = self.session.case_id
            if case_id in cases and (diary := await self.latest(case_id)):
                diary_id = diary.get("diary_id")
                if ObjectId.is_valid(diary_id):
                    result = {"ok": True, "case_id": case_id, "diary_id": diary_id, "diary_reused": True,
                              "diary_pdf_url": pdf_url(diary.get("pdf_url"))}
                    return None, result
            self.emit("case_selection_required", cases=[{"id": case_id} for case_id in cases[:10]])
            return None, failure("FIR_MULTIPLE_CASES")
        if self.session.case_id and self.session.case_id not in cases:
            return None, failure("WORKFLOW_CONFLICT")
        return payload, None

    async def provide_application(self, document_id, text):
        async with self.lock:
            if not self.settings.enable_workflow_writes:
                return failure("WRITE_DISABLED")
            user = await self.access.authorize()
            conversation = await run_in_threadpool(transcript_service.open_conversation, user, self.access.conversation_id)
            selected = (conversation.get("voice_workflow") or {}).get("document_id")
            if self.awaiting_fir or document_id != self.context.get("document_id") or selected not in (None, document_id):
                return failure("FIR_CHANGED")
            document = await self.document(document_id) or {}
            if ocr_state(document) != "READY":
                return failure("OCR_NOT_VERIFIED")
            if code := fir_classification_error(document):
                return failure(code)
            if ocr_application(document):
                return failure("FIR_APPLICATION_ALREADY_AVAILABLE")
            if not text.strip():
                return failure("FIR_APPLICATION_REQUIRED")
            self.supplied_application = (document_id, text)
            return {"ok": True, "document_id": document_id}

    async def prepare(self, user, name, args):
        if self.pending and self.pending["expires"] > monotonic():
            return failure("CONFIRMATION_ALREADY_PENDING")
        if name == "generate_case_diary":
            body, error = await self.fir_request(user, args)
            if error:
                if error["ok"]:
                    await self.save(user, case_id=error["case_id"], diary_id=error["diary_id"],
                                    latest_diary_url=error["diary_pdf_url"])
                    self.emit("diary_generated", **error)
                return error
            path = f"{ROOT}/process-fir-payload"
            case_id = None
        else:
            case_id, error = await self.choose(user, args)
            if error:
                return error
            conversation = await run_in_threadpool(transcript_service.open_conversation, user, self.access.conversation_id)
            if conversation.get("case_id") not in (None, case_id):
                return failure("WORKFLOW_CONFLICT")
            diary = await self.latest(case_id)
            if not diary or not ObjectId.is_valid(diary.get("diary_id")):
                return failure("DIARY_REQUIRED")
            diary_id = diary["diary_id"]
            preview = {"case_id": case_id, "diary_id": diary_id, "diary_number": diary.get("diary_number")}
            if name == "lock_diary":
                if diary.get("is_locked"):
                    return failure("DIARY_ALREADY_LOCKED")
                path, body = f"{ROOT}/diary/{diary_id}/lock", {}
            else:
                path, body = f"{ROOT}/case/{case_id}/progress", {"progress": args["progress"]}
                preview["progress"] = args["progress"]

        body["conversation_id"] = self.access.conversation_id
        if name == "generate_case_diary":
            preview = dict(body)
        identifier = str(uuid4())
        self.pending = {"id": identifier, "name": name, "path": path, "body": body, "case_id": case_id,
                        "expires": monotonic() + 90, "args": args}
        fields = {"verified_document_id": body["firDocument"]} if name == "generate_case_diary" else {}
        self.emit("confirmation_required", confirmation_id=identifier, operation=name, preview=preview,
                  expires_in_seconds=90, **fields)
        return failure("CONFIRMATION_REQUIRED")

    async def confirm(self, confirmation_id, approved):
        async with self.lock:
            action = self.pending
            if not action or action["id"] != confirmation_id:
                return None, failure("CONFIRMATION_INVALID")
            self.pending = None
            name = action["name"]
            if not self.settings.enable_workflow_writes:
                return name, failure("WRITE_DISABLED")
            if not approved or action["expires"] <= monotonic():
                return name, failure("CONFIRMATION_CANCELLED" if not approved else "CONFIRMATION_EXPIRED")
            user = await self.access.authorize()
            case_id = action["case_id"]
            if case_id:
                await run_in_threadpool(authorize_references, user.user_id, case_id)
                conversation = await run_in_threadpool(transcript_service.open_conversation, user, self.access.conversation_id)
                if self.session.case_id != case_id or conversation.get("case_id") not in (None, case_id):
                    return name, failure("WORKFLOW_CONFLICT")
                if name == "lock_diary":
                    diary = await self.latest(case_id)
                    if not diary or action["path"] != f"{ROOT}/diary/{diary.get('diary_id')}/lock":
                        return name, failure("DIARY_CHANGED")
                    if diary.get("is_locked"):
                        return name, failure("DIARY_ALREADY_LOCKED")
            else:
                conversation = await run_in_threadpool(transcript_service.open_conversation, user, self.access.conversation_id)
                stored_document = (conversation.get("voice_workflow") or {}).get("document_id")
                if stored_document and stored_document != action["body"]["firDocument"]:
                    return name, failure("FIR_CHANGED")
                current, error = await self.fir_request(user, action["args"])
                expected = {key: value for key, value in action["body"].items() if key != "conversation_id"}
                if error or current != expected:
                    return name, (error if error and not error["ok"] else failure("FIR_CHANGED"))
            return name, await self.submit(user, action)

    async def submit(self, user, action):
        name, body, path = (action[key] for key in ("name", "body", "path"))
        # Dedupe independently of Gemini call IDs and socket identity.
        identity = body
        if name == "add_case_progress":
            identity = {**body, "progress": " ".join(unicodedata.normalize("NFC", body["progress"]).split())}
        fingerprint = json.dumps([user.user_id, path, identity], sort_keys=True, ensure_ascii=False)
        key = hashlib.sha256(fingerprint.encode()).hexdigest()
        attempt, prior = await run_in_threadpool(workflow_store.claim, user, self.access.conversation_id, key)
        if not attempt:
            return {**prior, "duplicate": True} if prior else failure("WRITE_OUTCOME_UNKNOWN")

        trace = api_client.tool_context.set((self.session.session_id, self.request_id, name, action["id"]))
        try:
            upstream = await api_client.request("POST", self.settings.diary_api_base_url, path, self.access.token,
                                                body=body, timeout=self.settings.diary_request_timeout)
        except Exception:
            # A transport error or failed response can occur after the service committed.
            return failure("WRITE_OUTCOME_UNKNOWN")
        finally:
            api_client.tool_context.reset(trace)
        case_id = upstream.get("case_id") or action["case_id"]
        diary_id = upstream.get("diary_id")
        if (upstream.get("success") is not True or upstream.get("conversation_id") != self.access.conversation_id or not ObjectId.is_valid(case_id)
                or not ObjectId.is_valid(diary_id) or (action["case_id"] and case_id != action["case_id"])
                or (name == "generate_case_diary" and not (upstream.get("db_saved") or upstream.get("diary_reused")))
                or (name == "add_case_progress" and not ObjectId.is_valid(upstream.get("entry_id")))
                or (name == "lock_diary" and upstream.get("is_locked") is not True)):
            return failure("WRITE_OUTCOME_UNKNOWN")
        case_id = await run_in_threadpool(authorize_references, user.user_id, case_id)
        result = {"ok": True, "case_id": case_id, "diary_id": diary_id,
                  "pdf_status": upstream.get("pdf_status") if upstream.get("pdf_status") in ("current", "failed") else None,
                  "diary_pdf_url": pdf_url(upstream.get("diary_pdf_url")),
                  "pdf_download_url": pdf_url(upstream.get("pdf_download_url"))}
        if name == "generate_case_diary":
            result["diary_reused"] = upstream.get("diary_reused") is True
        if name == "add_case_progress":
            result["entry_id"] = upstream["entry_id"]
        if name == "lock_diary":
            result["is_locked"] = True
        await run_in_threadpool(workflow_store.complete, user, self.access.conversation_id, key, attempt, result)
        self.session.case_id = case_id
        await self.save(user, case_id=case_id, diary_id=diary_id, latest_diary_url=result["diary_pdf_url"],
                        diary_status="LOCKED" if name == "lock_diary" else "OPEN")
        return result
