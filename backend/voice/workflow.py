"""Orchestrate user-approved operations through the existing IGWA APIs."""

import asyncio
from datetime import date, datetime
import hashlib
import json
from time import monotonic
from typing import Annotated, Literal
import unicodedata
from uuid import uuid4

import httpx
from bson import ObjectId
from pydantic import Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from backend.config import get_settings as chatbot_settings
from backend.db import db_errors, get_db
from backend.resource_access import _case_filter, authorize_references
from backend.service import APIError
from backend.voice import api_client, evidence, fir_catalog, transcript_service, workflow_store
from backend.voice.forwarding import forward_read, frontend_result, normalized_result
from backend.voice.diary_result import PDF_URL_FIELDS, diary_context, diary_records, exact_diary, normalize_diary, url_hash
from backend.voice.logger import log
from backend.voice.function_tools import Arguments, Identifier, Pagination, failure
from backend.voice.ocr_result import (
    document_classification, fir_classification_error, metadata_fields, ocr_state, ocr_text, ocr_text_ready,
)
from backend.voice.real_tools import READ_TOOLS, CaseSelection, Conversation, OCRSelection, ROOT, canonical_uuid, conversation_ocr_ids, rows, select_fields

Correction = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
DIARY_FIELDS = {
    "fir_number": "firNumber", "police_station": "policeStation", "district": "district",
    "fir_date": "fIRDate", "complainant_name": "complaintName", "case_number": "caseNumber",
    "incident_date": "incidentDate", "incident_location": "incidentLocation", "title": "title",
    "case_type": "caseType", "fir_document": "firDocument",
}
REQUIRED = ("fir_number", "police_station", "district", "fir_date", "complainant_name")
FIR_FIELDS = (
    "document_type", "fir_number", "police_station", "district", "case_number", "document_date",
    "fir_date", "case_type", "case_status", "incident_date", "incident_date_time", "incident_location",
    "complainant_name", "investigating_officer", "application_summary", "title",
)
FIR_LISTS = ("legal_sections", "accused_names", "witness_names", "investigation_actions_findings")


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
    fir_number: str | None = Field(None, min_length=1, max_length=80, pattern=r"\S")
    corrections: FIRCorrections | None = None
    summary: Correction | None = None


class AddProgress(CaseSelection):
    progress: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]


class EvidenceUpload(CaseSelection):
    description: str | None = Field(None, max_length=evidence.DESCRIPTION_LIMIT,
                                    description="Optional user-spoken description shared by the entire batch.")
    evidence_category: Literal[*evidence.CATEGORY_VALUES] | None = None


WORKFLOW_TOOLS = {
    "get_uploaded_firs": (fir_catalog.UploadedFirs, "List the user's own uploaded FIR records across conversations. Select explicitly by document_id."),
    "search_uploaded_fir": (fir_catalog.SearchFir, "Search owned FIRs by number, optionally narrowing by police station, district or FIR date. Never guess between matches."),
    "select_fir_document": (fir_catalog.SelectFir, "Verify and select an owned FIR by exact document_id from an unambiguous search or explicit user choice. Does not generate a diary."),
    "request_fir_upload": (Arguments, "Open the picker for a NEW PDF only. For an earlier upload use get_uploaded_firs or search_uploaded_fir and select_fir_document."),
    "get_ocr_document": READ_TOOLS["get_ocr_document"],
    "get_fir_metadata": (OCRSelection, "Read FIR metadata for the verified OCR document. Never infer missing fields."),
    "get_conversation_history": (Conversation, "Read recent completed messages in the active conversation."),
    "get_user_cases": (Pagination, "List the caller's cases newest first, including the total count."),
    "get_latest_diary": (CaseSelection, "Read the latest diary and whether progress can go into it or will roll over. A locked diary still allows new progress on the next diary."),
    "select_case": (CaseSelection, "Select an owned case after user disambiguation. Use newest only if requested."),
    "generate_case_diary": (GenerateDiary, "Prepare a diary from the verified FIR and any available original application. Pass an explicitly requested number as fir_number, never as a correction. Include only explicit corrections and summary. Client approval is required."),
    "add_case_progress": (AddProgress, "Collect the user's exact factual details and prepare progress for explicit client approval. Requires an existing diary. The progress API automatically uses or creates the next applicable diary after locking. Do not generate a diary first."),
    "request_evidence_upload": (EvidenceUpload, "Open the evidence picker for an owned case. Copy only the user's "
                                "explicit spoken description in its original language, preserving facts. Set "
                                "evidence_category only for a stated file type. Omit unspecified values without "
                                "asking. Never invent details or claim a draft was saved. Await verified upload."),
    "get_evidence_upload_status": (Arguments, "Get the current conversation's latest evidence upload attempt and verified outcome. Call for questions about whether a new upload succeeded."),
    "lock_diary": (CaseSelection, "Prepare locking the latest diary. The application must explicitly confirm the exact diary."),
}
WRITES = {"generate_case_diary", "add_case_progress", "lock_diary"}


def ocr_application(document):
    application = metadata_fields(document).get("application")
    text = application.get("text") if isinstance(application, dict) and application.get("found") is True else None
    if isinstance(text, str) and text.strip():
        return {key: application.get(key) for key in ("found", "start_page", "end_page", "text")}
    return None


def validate_fir_fields(payload):
    missing = [key for key in REQUIRED if not payload[key]]
    if missing:
        return {**failure("FIR_METADATA_REQUIRED"), "missing_fields": missing}
    for field in ("fir_date", "incident_date"):
        if payload[field] is None:
            continue
        try:
            value = payload[field].strip()
            try:
                payload[field] = date.fromisoformat(value).isoformat()
            except ValueError:
                payload[field] = datetime.strptime(value, "%d/%m/%Y").date().isoformat()
        except ValueError:
            return {**failure("FIR_METADATA_INVALID"), "invalid_fields": [field]}
    return None


def fir_payload(document_id, document, corrections, *, tenant=None, supplied_application=None):
    """Validate the same required fields for the status indicator and the write preview."""
    state = ocr_state(document)
    if state != "READY":
        return None, failure(state)
    if code := fir_classification_error(document):
        return None, failure(code)
    if not canonical_uuid(document_id):
        return None, failure("OCR_DOCUMENT_NOT_FOUND")
    meta = metadata_fields(document)
    payload = {key: value if isinstance(value := corrections.get(key, meta.get(key)), str) and value.strip() else None
               for key in FIR_FIELDS}
    for key in FIR_LISTS:
        value = corrections.get(key, meta.get(key))
        payload[key] = [item for item in value if isinstance(item, str) and item.strip()] if isinstance(value, list) else []
    if sections := corrections.get("legal_section"):
        payload["legal_sections"] = [section.strip() for section in sections.split(",") if section.strip()]
    if error := validate_fir_fields(payload):
        return None, error
    application = ocr_application(document)
    if not application and isinstance(supplied_application, str) and supplied_application.strip():
        application = {"found": True, "start_page": None, "end_page": None, "text": supplied_application}
    # Keep Bihar verbatim complaint gate. Diary validates the optional UP field.
    if not application and tenant != "up":
        return None, {**failure("FIR_APPLICATION_REQUIRED"), "missing_fields": ["application"],
                      "document_id": document_id,
                      "message": "Provide and verify the verbatim original complaint/application before generating a diary."}
    payload.update(fir_document=document_id, application=application)
    return payload, None


def approve_fir_payload(preview, edits):
    payload = dict(preview)
    for key, value in edits.items():
        if key in FIR_FIELDS:
            valid = value is None or isinstance(value, str) and bool(value.strip())
        elif key in FIR_LISTS:
            valid = isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)
        elif key in ("fir_document", "conversation_id", "application") and value == preview[key]:
            continue
        else:
            valid = False
        if not valid:
            return None, {**failure("FIR_METADATA_INVALID"), "invalid_fields": [key]}
        payload[key] = value
    return payload, validate_fir_fields(payload)


def diary_request(payload, *, summary=None):
    body = {alias: payload[key] for key, alias in DIARY_FIELDS.items()
            if payload[key] is not None or key == "case_number"}
    if payload["application"]:
        body["application"] = payload["application"]["text"]
    body.update(summary=summary,
                conversation_id=payload["conversation_id"])
    if payload["legal_sections"]:
        body["legalSection"] = ", ".join(payload["legal_sections"])
    if payload["accused_names"]:
        body["accusedPersons"] = payload["accused_names"]
    return body


def document_diagnostics(document_id, result, *, tenant):
    state = ocr_state(result)
    _, error = fir_payload(document_id, result, {}, tenant=tenant)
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
            {"firNumber": payload["fir_number"], **_case_filter(owner)},
            {"policeStation": 1, "district": 1},
        )
        with cases:
            return [str(case["_id"]) for case in cases if all(
                names(case.get(DIARY_FIELDS[key])) & names(payload[key]) for key in ("police_station", "district")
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
        self.restored_evidence = {}
        self.supplied_application: tuple[str, str] | None = None
        self.awaiting_fir = False
        self.upload_requested = False
        self.upload_deadline: float | None = None
        self.verified_document_id = None
        self.last_fir_status = None
        self.fir_context = None
        self.restored_document_id = None
        self.selection_required = False
        self.lock = asyncio.Lock()

    async def save(self, user, **values):
        await run_in_threadpool(workflow_store.save_context, user, self.access.conversation_id, values)
        self.context.update(values)

    async def save_diary(self, user, result):
        values = diary_context(result)
        values.pop("pdf_revision")
        result["pdf_revision"] = await run_in_threadpool(
            workflow_store.save_context, user, self.access.conversation_id, values, revise_pdfs=True,
        )
        self.context.update(values, pdf_revision=result["pdf_revision"])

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
        state = evidence.active_request(conversation)
        if state:
            try:
                await run_in_threadpool(authorize_references, user.user_id, state["case_id"])
                self.restored_evidence = state
                if state.get("status") == "completed":
                    self.restored_evidence = await self.evidence_status(state)
            except APIError as exc:
                if exc.status_code != 404:
                    raise
        if case_id != saved.get("case_id") or not case_id:
            self.context.update(diary_context({"case_id": case_id}))
            self.context["pdf_revision"] = saved.get("pdf_revision")
        self.pending = self.supplied_application = self.verified_document_id = None
        self.awaiting_fir = self.upload_requested = False
        self.upload_deadline = None
        self.last_fir_status = self.session.ocr_document_id = self.fir_context = None
        self.selection_required = False
        document_id = saved.get("document_id")
        if not document_id:
            candidates = await run_in_threadpool(conversation_ocr_ids, user, self.access.conversation_id)
            if not candidates:
                records = await run_in_threadpool(fir_catalog.find, user.user_id, {"limit": 2},
                                                  conversation_id=self.access.conversation_id)
                candidates = {item["document_id"] for item in records["firs"]}
            if len(candidates) > 1:
                self.selection_required = True
                self.fir_context = failure("FIR_AMBIGUOUS")
                return
            document_id = next(iter(candidates), None)
        self.restored_document_id = document_id
        if document_id:
            try:
                async with asyncio.timeout(min(5, self.settings.tool_request_timeout)):
                    _, self.fir_context = await self.refresh_fir(user, document_id, restoring=True)
            except TimeoutError:
                self.fir_context = failure("OCR_SERVICE_UNAVAILABLE")
            except APIError as exc:
                if exc.status_code != 409:
                    raise
                self.fir_context = failure("FIR_CHANGED")
            if not self.fir_context.get("document_id"):
                self.last_fir_status = self.fir_context["code"]

    async def read_selected(self, document_id, retrieved):
        if not retrieved:
            return await self.document(document_id)
        record = await run_in_threadpool(fir_catalog.owned_record, self.access.owner, document_id)
        document = await self.access.read_ocr(document_id, linked=True, excerpt=True,
                                              timeout=self.settings.tool_request_timeout)
        if (not document or document.get("conversation_id") != record.get("conversation_id")
                or document.get("user_id", self.access.owner) != self.access.owner):
            raise APIError(404, "ocr_document_not_found", "The selected OCR document is unavailable.")
        return document

    async def refresh_fir(self, user, document_id, *, selecting=False, restoring=False):
        document, summary = await self._check_fir(user, document_id, selecting=selecting, restoring=restoring)
        if not document and not selecting:
            self.verified_document_id = self.session.ocr_document_id = None
            self.last_fir_status = summary["code"]
            self.fir_context = summary
        return document, summary

    async def _check_fir(self, user, document_id, *, selecting, restoring):
        document_id = canonical_uuid(document_id)
        if not document_id:
            return None, failure("OCR_DOCUMENT_NOT_FOUND")
        retrieved = selecting or bool(self.context.get("fir_retrieved"))
        try:
            document = await self.read_selected(document_id, retrieved)
        except APIError as exc:
            if exc.status_code not in (403, 404) and exc.status_code < 500:
                raise
            return None, failure("OCR_DOCUMENT_NOT_FOUND" if exc.status_code in (403, 404) else "OCR_SERVICE_UNAVAILABLE")
        except (TimeoutError, httpx.HTTPError, ValueError):
            return None, failure("OCR_SERVICE_UNAVAILABLE")
        if not document or document.get("user_id", user.user_id) != user.user_id:
            return None, failure("OCR_DOCUMENT_NOT_FOUND")
        status = ocr_state(document)
        details = document_diagnostics(document_id, document, tenant=user.tenant_id)
        identity = fir_catalog.identity(document) if details["classification"] == "FIR" else {}
        error = details["diary_code"]
        verified = status == "READY" and not fir_classification_error(document)
        summary = {"ok": verified, "verified": verified,
                   "document_id": document_id, "status": status, **identity, **details}
        if error:
            summary["code"] = error
        if selecting and not summary["ok"]:
            return None, summary
        conversation = await run_in_threadpool(transcript_service.open_conversation, user, self.access.conversation_id)
        binding = conversation.get("case_id")
        cases = {item for item in (binding, self.session.case_id) if item}
        if verified and (retrieved or document_id == self.restored_document_id):
            linked = await run_in_threadpool(fir_catalog.linked_cases, user.user_id, document_id)
            if len(linked) == 1:
                summary["existing_case_id"] = linked[0]
            if cases:
                if linked:
                    compatible = cases.issubset(linked)
                else:
                    complete = all(identity.get(key) for key in ("fir_number", "police_station", "district"))
                    compatible = complete and cases.issubset(await run_in_threadpool(matching_cases, user.user_id, identity))
                if not compatible:
                    return None, failure("WORKFLOW_CONFLICT")
        values = dict(document_id=document_id, fir_retrieved=retrieved, fir_number=identity.get("fir_number"),
                      ocr_status=status, ocr_classification=details["classification"], ocr_diary_code=error)
        await run_in_threadpool(workflow_store.save_context, user, self.access.conversation_id, values,
                                expected_document=self.context.get("document_id"), expected_case=binding)
        changed = self.context.get("document_id") != document_id
        self.context.update(values)
        self.last_fir_status = status
        self.session.ocr_document_id = document_id
        self.verified_document_id = document_id if status == "READY" else None
        previous = self.fir_context
        self.fir_context = summary
        if selecting:
            if changed:
                self.supplied_application = None
            self.awaiting_fir = self.upload_requested = self.selection_required = False
            self.upload_deadline = None
        if selecting or (not restoring and previous and previous != summary):
            self.emit("fir.context", **summary)
        return document, summary

    def notice(self, kind, **fields):
        self.emit(kind, **fields)
        self.cue({"event": kind, **fields})

    def emit_evidence_request(self, state):
        fields = evidence.request_event(state, self.access.conversation_id)
        self.emit("upload_required", **fields)
        self.emit("evidence.upload.request", **fields)

    def restore_evidence_events(self):
        state = self.restored_evidence
        if not state:
            return
        public = state if state.get("verified") else evidence.public_state(state)
        if public["status"] == "pending" and self.settings.enable_workflow_writes:
            self.emit_evidence_request(state)
        else:
            self.emit("evidence.upload.status", ok=True, **public)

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
            self.selection_required = False
            self.supplied_application = self.fir_context = self.restored_document_id = None
            await self.save(user, document_id=document_id, ocr_status="processing", fir_number=None,
                            fir_retrieved=False, ocr_classification=None, ocr_diary_code="OCR_PENDING")
            self.session.ocr_document_id = document_id
            if ocr_text_ready(result):
                self.verified_document_id = document_id
            self.emit("upload_completed", document_id=document_id, **document_diagnostics(document_id, result, tenant=user.tenant_id))
        stop = monotonic() + self.settings.ocr_request_timeout
        announced = False
        while True:
            status = ocr_state(result)
            if status != "OCR_PENDING":
                async with self.lock:
                    if self.context.get("document_id") != document_id:
                        return failure("UPLOAD_REPLACED")
                    diagnostics = document_diagnostics(document_id, result, tenant=user.tenant_id)
                    metadata = metadata_fields(result)
                    values = dict(ocr_status=status,
                                  fir_number=metadata.get("fir_number") if diagnostics["classification"] == "FIR" else None,
                                  ocr_classification=diagnostics["classification"],
                                  ocr_diary_code=diagnostics["diary_code"])
                    await run_in_threadpool(workflow_store.save_context, await self.access.authorize(),
                                            self.access.conversation_id, values, expected_document=document_id)
                    self.context.update(values)
                    self.emit("ocr_completed", document_id=document_id, status=status,
                              ready=status == "READY", **diagnostics)
                    self.finish_upload(status, document_id=document_id, diagnostics=diagnostics)
                return {"ok": status == "READY", "code": status}
            if not announced:
                self.notice("ocr_processing", document_id=document_id, **document_diagnostics(document_id, result, tenant=user.tenant_id))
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

    async def latest(self, case_id, listing=None):
        if listing is None:
            listing = await self.access.diary_read(f"/case/{case_id}/diaries")
        diaries = diary_records(listing, case_id)
        return diaries[-1] if diaries else None

    async def pdf_listing(self, case_id, diary_id=None):
        try:
            response = await self.access.diary_read(f"/case/{case_id}/diaries")
        except (APIError, TimeoutError, httpx.HTTPError, ValueError) as exc:
            log("diary_pdf_lookup_unavailable", self.session.session_id, request_id=self.request_id,
                diary_id=diary_id, error_type=type(exc).__name__)
            return None
        return response if response.get("case_id", case_id) == case_id and response.get("success") is not False else {}

    async def selection_snapshot(self, user, case_id, *, forward=False):
        listing = await self.pdf_listing(case_id)
        if forward and listing and isinstance(listing.get("diaries"), list):
            forward_read(listing)
        diary_id = self.context.get("diary_id") if self.context.get("case_id") == case_id else None
        row = exact_diary(listing or {}, case_id, diary_id)
        if not diary_id:
            row = await self.latest(case_id, listing or {})
            diary_id = row["diary_id"] if row else None
        data = self.diary_result(row or {}, case_id, diary_id, listing=listing)
        await self.save_diary(user, data)
        return data

    async def sync_case_selection(self):
        async with self.lock:
            case_id = self.session.case_id
            if case_id and case_id != self.context.get("case_id"):
                user = await self.access.authorize()
                await run_in_threadpool(authorize_references, user.user_id, case_id)
                self.emit("diary.pdf.context", **await self.selection_snapshot(user, case_id))

    def diary_result(self, source, case_id, diary_id, *, write=False, record=None, listing=None):
        result = normalize_diary(source, case_id, diary_id, write=write, record=record, listing=listing)
        log("diary_pdf_normalized", self.session.session_id, request_id=self.request_id,
            case_id=case_id, diary_id=diary_id,
            upstream_hashes={field: url_hash(value) for field in ("diary_pdf_url", "pdf_download_url", "pdf_url", "download_url")
                             if isinstance(value := source.get(field), str)},
            lookup_hashes={field: url_hash(value) for field in ("pdf_url", "download_url")
                           if isinstance(value := (record or {}).get(field), str)},
            normalized_hash=result["pdf_url_hash"])
        return result

    async def execute(self, name, args):
        async with self.lock:
            user = await self.access.authorize()
            if name in ("get_uploaded_firs", "search_uploaded_fir"):
                result = await run_in_threadpool(fir_catalog.find, user.user_id, args)
                if name == "search_uploaded_fir":
                    self.selection_required = result["ambiguous"] or not result["firs"] or (
                        result["firs"][0]["document_id"] != self.verified_document_id
                    )
                    if not result["firs"]:
                        return failure("FIR_NOT_FOUND")
                    if result["ambiguous"]:
                        return {**failure("FIR_AMBIGUOUS"), **result}
                return {"ok": True, **result}
            if name == "select_fir_document":
                if self.pending and self.pending["expires"] > monotonic():
                    return failure("CONFIRMATION_ALREADY_PENDING")
                if self.awaiting_fir and self.upload_deadline is None:
                    return failure("OCR_PENDING")
                document, result = await self.refresh_fir(user, args["document_id"], selecting=True)
                if document:
                    forward_read(document)
                else:
                    self.selection_required = True
                return result
            if name == "request_fir_upload":
                return self.request_upload(replace=True)
            if name == "get_evidence_upload_status":
                state = await self.evidence_state(user)
                if state.get("case_id"):
                    await run_in_threadpool(authorize_references, user.user_id, state["case_id"])
                if state.get("receipt_ids") and state["status"] in ("pending", "unverified"):
                    result = await self.verify_evidence(user, state, state["receipt_ids"])
                    self.emit("evidence.upload.status", **result)
                    return result
                return {"ok": True, **await self.evidence_status(state)}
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
                if data.get("conversation_id", cid) != cid or response.get("conversation_id", cid) != cid:
                    return failure("RESOURCE_NOT_FOUND")
                items = [row for row in items if row.get("status") == "completed"
                         and row.get("conversation_id", cid) == cid]
                forward_read({**response, "data": {**data, "messages": items}})
                return {"ok": True, "messages": [
                    select_fields(row, "role", "content", "sequence_number", "source", "type")
                    for row in items
                ]}
            if name in ("get_ocr_document", "get_fir_metadata"):
                if name == "get_ocr_document" and self.session.attached_ocr_ids and self.access.uses_attached_ocr(args):
                    return await self.access.read_attached_ocr(user, args)
                if name == "get_fir_metadata":
                    args = {**args, "excerpt_query": "", "text_offset": None}
                if self.awaiting_fir and (name == "get_fir_metadata" or not self.verified_document_id):
                    return failure("OCR_NOT_VERIFIED")
                if not self.context.get("document_id") and not self.verified_document_id and self.last_fir_status not in (
                    None, "processing", "READY", "UNSUPPORTED_DOCUMENT", "OCR_METADATA_UNAVAILABLE"
                ):
                    return failure("OCR_NOT_VERIFIED")
                current = self.verified_document_id or self.context.get("document_id")
                if current:
                    if args.get("document_id") and canonical_uuid(args["document_id"]) != current:
                        return failure("OCR_DOCUMENT_MISMATCH")
                    document, summary = await self.refresh_fir(user, current)
                    if not document:
                        return summary
                    state = ocr_state(document)
                    if not ocr_text_ready(document):
                        return failure(state)
                    if name == "get_fir_metadata":
                        if state != "READY":
                            return failure(state)
                        if code := fir_classification_error(document):
                            return failure(code)
                    elif document.get("metadata_status") != "completed" or not metadata_fields(document):
                        if not args.get("excerpt_query") and args.get("text_offset") is None:
                            return failure("OCR_METADATA_UNAVAILABLE")
                        document = {**document, "metadata": None}
                    forward_read(document)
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
                return {"ok": True, **await self.selection_snapshot(user, case_id, forward=True)}
            if name == "get_latest_diary":
                listing = await self.access.diary_read(f"/case/{case_id}/diaries")
                diary = await self.latest(case_id, listing)
                if not diary or not ObjectId.is_valid(diary.get("diary_id")):
                    data = self.diary_result({}, case_id, None, listing=listing)
                    await self.save_diary(user, data)
                    return {**failure("DIARY_NOT_FOUND"), **data}
                forward_read(listing)
                data = self.diary_result(diary, case_id, diary["diary_id"], listing=listing)
                await self.save_diary(user, data)
                return {"ok": True, "case_id": case_id, "diary": data,
                        "progress_target": "next_diary" if diary.get("is_locked") is True else "date_appropriate_diary"}
            if not self.settings.enable_workflow_writes:
                return failure("WRITE_DISABLED")
            state = await run_in_threadpool(
                evidence.create_request, user, self.access.conversation_id, case_id,
                description=args.get("description"), evidence_category=args.get("evidence_category"),
            )
            self.emit_evidence_request(state)
            return {"ok": True, "upload_required": True, **evidence.public_state(state)}

    async def evidence_status(self, state):
        public = evidence.public_state(state)
        if public["verified"] and public.get("diary_id"):
            case_id, diary_id = public["case_id"], public["diary_id"]
            listing = await self.pdf_listing(case_id, diary_id)
            row = exact_diary(listing or {}, case_id, diary_id)
            details = normalize_diary(row or {}, case_id, diary_id).get("diary_details")
            if details:
                public["diary_details"] = details
        return public

    async def evidence_state(self, user):
        doc = await run_in_threadpool(transcript_service.open_conversation, user, self.access.conversation_id)
        return evidence.active_request(doc)

    async def evidence_control(self, control):
        async with self.lock:
            if not self.settings.enable_workflow_writes:
                return failure("WRITE_DISABLED")
            user = await self.access.authorize()
            state = await self.evidence_state(user)
            if state.get("request_id") != control.request_id:
                return failure("EVIDENCE_REQUEST_INVALID")
            await run_in_threadpool(authorize_references, user.user_id, state["case_id"])
            if state["status"] not in ("pending", "unverified"):
                return {"ok": True, **await self.evidence_status(state)}
            if control.type == "evidence.upload.completed":
                if len(set(control.evidence_ids)) != len(control.evidence_ids):
                    return failure("EVIDENCE_IDS_INVALID")
                if state.get("receipt_ids") and set(state["receipt_ids"]) != set(control.evidence_ids):
                    return failure("EVIDENCE_IDS_INVALID")
                return await self.verify_evidence(user, state, control.evidence_ids)
            else:
                status, code = {"cancelled": ("cancelled", "EVIDENCE_CANCELLED"),
                                "upload_error": ("failed", "EVIDENCE_UPLOAD_FAILED"),
                                "outcome_unknown": ("unverified", "EVIDENCE_OUTCOME_UNKNOWN")}[control.reason]
                fields = {"status": status, "code": code}
            return await self.finish_evidence(user, state, fields)

    async def verify_evidence(self, user, state, ids):
        fields = await evidence.verify(user, self.access, state, ids)
        if fields["status"] == "unverified" and fields["code"] == "EVIDENCE_LOOKUP_UNAVAILABLE":
            fields["receipt_ids"] = ids
        return await self.finish_evidence(user, state, fields)

    async def finish_evidence(self, user, state, fields):
        if not await run_in_threadpool(evidence.update_request, user, self.access.conversation_id,
                                       state["request_id"], ("pending", "unverified"), **fields):
            return failure("EVIDENCE_REQUEST_INVALID")
        result = {"ok": True, **evidence.public_state({**state, **fields})}
        if result["verified"]:
            case_id, diary_id = state["case_id"], fields["diary_id"]
            listing = await self.pdf_listing(case_id, diary_id)
            # Only the listing-level download URL represents the complete case.
            if listing and "pdf_download_url" in listing:
                listing = {**listing, "case_pdf_url": listing["pdf_download_url"]}
            row = exact_diary(listing or {}, case_id, diary_id)
            diary = self.diary_result(row or {}, case_id, diary_id, listing=listing)
            if not diary["case_pdf_url"] and fields.get("pdf_status") == "failed":
                diary["case_pdf_status"] = "failed"
            if self.session.case_id in (None, case_id):
                self.session.case_id = case_id
                await self.save_diary(user, diary)
            if "diary_details" in diary:
                result["diary_details"] = diary["diary_details"]
            result["diary"] = {key: value for key, value in diary.items() if key not in PDF_URL_FIELDS}
            result.update(pdf_download_url=diary["case_pdf_url"], case_pdf_status=diary["case_pdf_status"])
        return result

    async def fir_request(self, user, args):
        document_id = self.context.get("document_id")
        if self.awaiting_fir:
            if self.last_fir_status:
                return None, failure(self.last_fir_status)
            if not self.upload_requested:
                return None, self.request_upload()
            return None, failure("OCR_NOT_VERIFIED")
        if self.selection_required:
            return None, failure("FIR_SELECTION_REQUIRED")
        if not document_id:
            if self.last_fir_status:
                return None, failure(self.last_fir_status)
            available = await run_in_threadpool(fir_catalog.find, user.user_id, {})
            if available["firs"]:
                return None, {**failure("FIR_SELECTION_REQUIRED"), **available}
            return None, self.request_upload()
        document, summary = await self.refresh_fir(user, document_id)
        if not document:
            return None, summary
        if args.get("fir_number") and fir_catalog.normalized("fir_number", args["fir_number"]) != (
            fir_catalog.normalized("fir_number", summary.get("fir_number", ""))
        ):
            return None, failure("FIR_CHANGED")
        corrections = {key: value for key, value in (args.get("corrections") or {}).items() if value is not None}
        narrative = (self.supplied_application[1] if self.supplied_application
                     and self.supplied_application[0] == document_id else None)
        payload, error = fir_payload(document_id, document or {}, corrections,
                                     tenant=user.tenant_id, supplied_application=narrative)
        if error:
            return None, error
        cases = await run_in_threadpool(matching_cases, user.user_id, payload)
        conversation = await run_in_threadpool(transcript_service.open_conversation, user, self.access.conversation_id)
        bound = conversation.get("case_id")
        if bound and (bound not in cases or self.session.case_id not in (None, bound)):
            return None, failure("WORKFLOW_CONFLICT")
        linked_case = summary.get("existing_case_id")
        if linked_case:
            if linked_case not in cases:
                return None, failure("WORKFLOW_CONFLICT")
            listing = await self.pdf_listing(linked_case)
            if not listing or not isinstance(listing.get("diaries"), list):
                return None, failure("DIARY_LOOKUP_UNAVAILABLE")
            if diary := await self.latest(linked_case, listing):
                result = {"ok": True, "diary_reused": True,
                          **self.diary_result(diary, linked_case, diary["diary_id"], listing=listing)}
                return None, await asyncio.to_thread(frontend_result, result, diary, "verified_existing_diary")
            if listing["diaries"]:
                return None, failure("DIARY_LOOKUP_UNAVAILABLE")
        if len(cases) > 1:
            case_id = self.session.case_id
            listing = await self.pdf_listing(case_id) if case_id in cases else None
            if listing and (diary := await self.latest(case_id, listing)):
                diary_id = diary.get("diary_id")
                if ObjectId.is_valid(diary_id):
                    result = {"ok": True, "diary_reused": True,
                              **self.diary_result(diary, case_id, diary_id, listing=listing)}
                    return None, await asyncio.to_thread(frontend_result, result, diary, "verified_existing_diary")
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
            document, summary = await self.refresh_fir(user, document_id)
            if not document:
                return summary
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
            if args.get("fir_number"):
                number = fir_catalog.normalized("fir_number", args["fir_number"])
                selected = self.context.get("fir_number") or ""
                if self.selection_required or not selected or fir_catalog.normalized("fir_number", selected) != number:
                    self.selection_required = True
                    results = await run_in_threadpool(fir_catalog.find, user.user_id, {"fir_number": args["fir_number"]})
                    if not results["firs"]:
                        return failure("FIR_NOT_FOUND")
                    if results["ambiguous"]:
                        return {**failure("FIR_AMBIGUOUS"), **results}
                    if self.awaiting_fir and self.upload_deadline is None:
                        return failure("OCR_PENDING")
                    _, selected_result = await self.refresh_fir(user, results["firs"][0]["document_id"], selecting=True)
                    if not selected_result["ok"]:
                        return selected_result
            body, error = await self.fir_request(user, args)
            if error:
                if error["ok"]:
                    if self.session.case_id == error["case_id"]:
                        await self.save_diary(user, error)
                    self.emit("diary_generated", **error)
                    return normalized_result(error)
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
                preview["progress_target"] = "next_diary" if diary.get("is_locked") is True else "date_appropriate_diary"

        body["conversation_id"] = self.access.conversation_id
        if name == "generate_case_diary":
            preview = dict(body)
        identifier = str(uuid4())
        self.pending = {"actor": (user.user_id, user.tenant_id, self.access.conversation_id),
                        "id": identifier, "name": name, "path": path, "body": body, "case_id": case_id,
                        "expires": monotonic() + 90, "args": args}
        fields = {"verified_document_id": body["fir_document"]} if name == "generate_case_diary" else {}
        self.emit("confirmation_required", confirmation_id=identifier, operation=name, preview=preview,
                  expires_in_seconds=90, **fields)
        if name == "add_case_progress":
            return {**failure("CONFIRMATION_REQUIRED"), "progress_target": preview["progress_target"]}
        return failure("CONFIRMATION_REQUIRED")

    async def confirm(self, confirmation_id, approved, payload=None):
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
            if payload is not None and name != "generate_case_diary":
                return name, failure("CONFIRMATION_INVALID")
            user = await self.access.authorize()
            if action["actor"] != (user.user_id, user.tenant_id, self.access.conversation_id):
                return name, failure("CONFIRMATION_INVALID")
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
                if stored_document and stored_document != action["body"]["fir_document"]:
                    return name, failure("FIR_CHANGED")
                current, error = await self.fir_request(user, action["args"])
                expected = {key: value for key, value in action["body"].items() if key != "conversation_id"}
                if error or current != expected:
                    return name, (error if error and not error["ok"] else failure("FIR_CHANGED"))
                if payload is not None:
                    edited, error = approve_fir_payload(action["body"], payload)
                    if error:
                        return name, error
                    identity_fields = ("fir_number", "police_station", "district")
                    if any(edited[key] != expected[key] for key in identity_fields):
                        cases = await run_in_threadpool(matching_cases, user.user_id, edited)
                        if len(cases) > 1:
                            return name, failure("FIR_MULTIPLE_CASES")
                        if any(item and item not in cases for item in (self.session.case_id, conversation.get("case_id"))):
                            return name, failure("WORKFLOW_CONFLICT")
                    action = {**action, "body": edited}
            return name, await self.submit(user, action)

    async def submit(self, user, action):
        name, body, path = (action[key] for key in ("name", "body", "path"))
        if name == "generate_case_diary":
            body = diary_request(body, summary=action.get("args", {}).get("summary"))
        # Dedupe independently of Gemini call IDs and socket identity.
        identity = body
        if name == "add_case_progress":
            identity = {**body, "progress": " ".join(unicodedata.normalize("NFC", body["progress"]).split())}
        fingerprint = json.dumps([user.user_id, path, identity], sort_keys=True, ensure_ascii=False)
        key = hashlib.sha256(fingerprint.encode()).hexdigest()
        attempt, prior = await run_in_threadpool(workflow_store.claim, user, self.access.conversation_id, key)
        if not attempt:
            if not prior:
                return failure("WRITE_OUTCOME_UNKNOWN")
            case_id = await run_in_threadpool(authorize_references, user.user_id, prior["case_id"])
            diary_id = prior["diary_id"]
            listing = await self.pdf_listing(case_id, diary_id)
            record = exact_diary(listing or {}, case_id, diary_id)
            if not record or (name == "lock_diary" and record.get("is_locked") is not True):
                return failure("WRITE_OUTCOME_UNKNOWN")
            snapshot = self.diary_result(record or {}, case_id, diary_id, listing=listing)
            prior.pop("diary_details", None)
            result = {**prior, **snapshot, "duplicate": True}
            # The stored write aliases describe a past case PDF publication.
            result.update(pdf_download_url=snapshot["case_pdf_url"], download_url=snapshot["case_pdf_url"])
            self.session.case_id = case_id
            await self.save_diary(user, result)
            return await asyncio.to_thread(frontend_result, result, record, "verified_existing_diary")

        trace = api_client.tool_context.set((self.session.session_id, self.request_id, name, action["id"]))
        try:
            upstream = await api_client.request("POST", self.settings.diary_api_base_url, path, self.access.token,
                                                body=body, timeout=self.settings.diary_request_timeout)
        except APIError as exc:
            if isinstance(exc.__cause__, (httpx.ReadTimeout, httpx.WriteTimeout)):
                return failure("WRITE_OUTCOME_UNKNOWN")
            code = exc.detail["code"]
            if exc.status_code in (401, 403, 404, 422) or code == "service_connectivity_failure" or exc.status_code >= 500:
                category = ("tenant_disabled" if code == "tenant_disabled" else
                            "token_expired" if code == "token_expired" else
                            "invalid_token" if exc.status_code == 401 else
                            "permission_denied" if exc.status_code == 403 else
                            "resource_not_found" if exc.status_code == 404 else
                            "validation_failed" if exc.status_code == 422 else
                            "service_connectivity_failure" if code == "service_connectivity_failure" else
                            "backend_service_failure")
                return failure(code.upper(), status=exc.status_code, category=category)
            return failure("WRITE_OUTCOME_UNKNOWN")
        except TimeoutError:
            # The overall deadline can expire after Diary committed the write.
            return failure("WRITE_OUTCOME_UNKNOWN")
        except httpx.TransportError:
            return failure("SERVICE_CONNECTIVITY_FAILURE", category="service_connectivity_failure")
        except Exception:
            return failure("WRITE_OUTCOME_UNKNOWN")
        finally:
            api_client.tool_context.reset(trace)
        if not isinstance(upstream, dict) or upstream.get("partial") or upstream.get("ok") is False or (
            str(upstream.get("status")).casefold() in {"failed", "partial", "error", "unknown", "pending"}
        ):
            return failure("WRITE_OUTCOME_UNKNOWN")
        case_id = upstream.get("case_id") or action["case_id"]
        diary_id = upstream.get("diary_id")
        if (upstream.get("success") is not True or upstream.get("conversation_id") != self.access.conversation_id
                or not ObjectId.is_valid(case_id)
                or not ObjectId.is_valid(diary_id) or (action["case_id"] and case_id != action["case_id"])
                or (name == "generate_case_diary" and upstream.get("db_saved") is not True
                    and upstream.get("diary_reused") is not True)
                or (name == "add_case_progress" and not ObjectId.is_valid(upstream.get("entry_id")))
                or (name == "lock_diary" and (upstream.get("is_locked") is not True
                                                or path != f"{ROOT}/diary/{diary_id}/lock"))):
            return failure("WRITE_OUTCOME_UNKNOWN")
        case_id = await run_in_threadpool(authorize_references, user.user_id, case_id)
        listing = await self.pdf_listing(case_id, diary_id)
        record = exact_diary(listing or {}, case_id, diary_id)
        if name == "lock_diary" and record is not None and record.get("is_locked") is False:
            log("diary_pdf_lookup_inconsistent", self.session.session_id, request_id=self.request_id, diary_id=diary_id)
            return failure("WRITE_OUTCOME_UNKNOWN")
        result = {"ok": True, **self.diary_result(upstream, case_id, diary_id, write=True, record=record, listing=listing)}
        if name == "generate_case_diary":
            result["diary_reused"] = upstream.get("diary_reused") is True
        if name == "add_case_progress":
            result["entry_id"] = upstream["entry_id"]
        if name == "lock_diary":
            result["is_locked"] = True
        receipt = {k: v for k, v in result.items() if k != "diary_details"}
        await run_in_threadpool(workflow_store.complete, user, self.access.conversation_id, key, attempt, receipt)
        self.session.case_id = case_id
        await self.save_diary(user, result)
        return await asyncio.to_thread(frontend_result, result, upstream)
