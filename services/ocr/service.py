"""Upload -> OCR (Gemini, then Groq) -> stored record; metadata in the same call or in the background."""
import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone

from fastapi import BackgroundTasks, HTTPException, UploadFile
from pydantic import ValidationError
from pymongo.errors import DocumentTooLarge, PyMongoError
from starlette.concurrency import run_in_threadpool

from config.settings import Settings, get_settings
from services.ocr import gemini_client, gemini_key_manager, groq_client, history, storage, utils
from services.ocr.original_upload import OriginalUploads
from services.ocr.application import attach_application, build_marked_text
from services.ocr.gemini_client import GeminiMetadataError, GeminiOCRError, Payload
from services.ocr.groq_client import GroqMetadataError, GroqOCRError
from services.ocr.schemas import (
    MetadataStatus,
    MetadataStatusResponse,
    OCRData,
    OCRMetadata,
    OCRPage,
    OCRResultResponse,
    OCRStatus,
    OCRUploadResponse,
    metadata_from_dict,
    ocr_data_from_dict,
)

logger = logging.getLogger(__name__)

def _now() -> datetime:
    return datetime.now(timezone.utc)


_OCR_FAILED = "OCR provider failed to process the document"
_REMOTE_ERRORS = (GeminiOCRError, GroqOCRError, ValidationError, ValueError, asyncio.TimeoutError)
_MAX_RETRY_AFTER_SECONDS = 10.0

# ---- OCR providers (Gemini -> Groq) ------------------------------------------------------


def _retry_delay(exc: BaseException, attempt: int) -> float | None:
    """Seconds to wait before retrying a Groq error, or None when retrying is pointless.

    Billing/auth/bad-request errors are never retried. Rate limits are retried only when the
    provider's Retry-After is short; 5xx/timeouts/connection errors use a small exponential backoff.
    """
    cause = exc.__cause__ or exc
    _status, category, _ = gemini_client.describe_provider_error(cause)
    if category == "rate_limit":
        headers = getattr(getattr(cause, "response", None), "headers", None)
        try:
            delay = float(headers.get("retry-after")) if headers is not None else None
        except (TypeError, ValueError):
            return None
        return delay if delay is not None and 0 <= delay <= _MAX_RETRY_AFTER_SECONDS else None
    if category in ("server_error", "timeout", "connection"):
        return min(1.0 * 2**attempt, 4.0)
    return None


def _error_category(exc: BaseException) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout"
    if isinstance(exc, (ValidationError, ValueError)):
        return "invalid_output"
    if getattr(exc, "category", None):
        return str(exc.category)
    return gemini_client.describe_provider_error(exc.__cause__ or exc)[1]


async def _call_gemini(payload: Payload, mime: str, timeout: float, s: Settings) -> dict:
    """One Gemini OCR request. Retries and key failover happen inside the key manager."""
    return await asyncio.wait_for(gemini_client.extract_text(payload, mime), timeout)


async def _call_groq(payload: Payload, mime: str, timeout: float, s: Settings) -> dict:
    """Groq OCR with bounded retries. Pages already obtained are kept in `done` and never requested
    again, so a retry after an HTTP 429 only sends the pages that are still missing. No retry starts
    when the remaining time could not finish it."""
    done: dict[int, str] = {}
    started = time.monotonic()
    retries = s.ocr_groq_max_retries
    for attempt in range(retries + 1):
        try:
            return await asyncio.wait_for(
                groq_client.extract_text(payload, mime, done=done),
                max(timeout - (time.monotonic() - started), 0.1))
        except GroqOCRError as exc:
            delay = _retry_delay(exc, attempt) if attempt < retries else None
            if delay is None or timeout - (time.monotonic() - started) < delay + 5.0:
                raise
            logger.warning("Groq OCR retry in %.1fs: category=%s", delay, _error_category(exc))
            await _sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)  # separate seam so tests can skip real backoff delays


def _verify_all_pages(data: OCRData, expected: int | None) -> None:
    """Reject a response that skipped, duplicated or invented pages (it falls back to Groq)."""
    if expected is not None and [p.page_number for p in data.pages] != list(range(1, expected + 1)):
        raise ValueError("provider did not return every page exactly once")


async def _run_ocr(
    payload: Payload, mime: str, document_id: str, s: Settings
) -> tuple[OCRData, str, str, OCRMetadata | None]:
    """Whole document to Gemini, then Groq. Returns (data, model, provider, metadata).

    Gemini returns the metadata in the same response; Groq OCR does not, so metadata is None there.
    """
    providers = []
    if s.ocr_enable_gemini_fallback:
        providers.append(("gemini", _call_gemini, s.gemini_model))
    if s.ocr_enable_groq_fallback:
        providers.append(("groq", _call_groq, s.groq_model))

    failures: list[str] = []
    deadline = time.monotonic() + s.ocr_overall_deadline_seconds  # Gemini + Groq share one budget
    expected = gemini_client.count_pages(payload, mime)  # None: unreadable PDF, page check skipped
    for name, call, model in providers:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            failures.append(f"{name}=deadline_exceeded")
            logger.warning("[OCR] request=%s overall deadline reached before %s", document_id, name)
            break
        if name == "groq" and failures:
            logger.warning("job=%s Groq fallback used (Gemini unavailable)", document_id)
        try:
            logger.info("%s OCR started: document_id=%s pages=%s", name, document_id, expected)
            call_started = time.perf_counter()
            raw = await call(payload, mime, remaining, s)
            call_seconds = time.perf_counter() - call_started
            timings: dict[str, float] = {}
            data = ocr_data_from_dict(raw, timings)
            _verify_all_pages(data, expected)
            metadata = metadata_from_dict(raw) if name == "gemini" else None
            if name == "gemini":  # may be the fallback model
                model = raw.get("ocr_model") or model
            logger.info(
                "job=%s OCR timing: provider=%s call=%.2fs parse_validate=%.3fs full_text_join=%.4fs "
                "pages=%d chars=%d metadata_in_same_call=%s",
                document_id, name, call_seconds, timings["parse"], timings["full_text"],
                len(data.pages), len(data.full_text), metadata is not None)
            return data, model, name, metadata
        except _REMOTE_ERRORS as exc:
            failures.append(f"{name}={_error_category(exc)}")
            logger.warning("%s OCR failed: document_id=%s reason=%s", name, document_id, failures[-1])
    logger.error("[OCR] request=%s Status: FAILED reasons=%s", document_id,
                 " ".join(failures) or "no_provider_enabled")
    raise HTTPException(status_code=502, detail=_OCR_FAILED)


# ---- metadata -----------------------------------------------------------------------------


def _is_fir(metadata: OCRMetadata | None, job_id: str) -> bool:
    """isFir from the model's classification. True only for a confident FIR.

    APPLICATION/OTHER are confirmed non-FIR (false). A missing or UNCLEAR classification also
    yields false, but is logged as an unresolved classification so it is never mistaken for a
    confirmed non-FIR.
    """
    label = metadata.document_class if metadata is not None else None
    if label == "FIR":
        logger.info("job=%s Document classified as FIR", job_id)
        return True
    if label in ("APPLICATION", "OTHER"):
        logger.info("job=%s Document classified as non-FIR (%s)", job_id, label)
        return False
    logger.warning("job=%s Document classification unresolved (%s): isFir defaults to false",
                   job_id, label or "missing")
    return False


def _finalize_metadata(metadata: OCRMetadata, pages: list[OCRPage], job_id: str) -> tuple[OCRMetadata, bool]:
    """Python-owned metadata: application text and fir_document (the uploaded document's id when the
    document is an FIR; any value the model sent is discarded). Returns (metadata, isFir)."""
    is_fir = _is_fir(metadata, job_id)
    metadata = attach_application(metadata, pages, job_id)
    return metadata.model_copy(update={"fir_document": job_id if is_fir else None}), is_fir


async def extract_metadata(
    job_id: str, ocr_text: str
) -> tuple[OCRMetadata | None, str | None]:
    """Gemini metadata extraction with Groq fallback. Returns (metadata, model).

    metadata is None only when both providers failed. Each client validates its output
    against OCRMetadata; invalid or truncated output raises and triggers the fallback.
    """
    settings = get_settings()
    timeout = settings.metadata_timeout_seconds
    try:
        logger.info("job=%s Gemini metadata extraction started", job_id)
        metadata = await asyncio.wait_for(gemini_client.extract_metadata(ocr_text), timeout)
        return metadata, metadata.source_model or settings.gemini_model
    except (GeminiMetadataError, ValidationError, asyncio.TimeoutError) as gemini_exc:
        gemini_reason = type(gemini_exc).__name__
        logger.warning("job=%s Gemini failed (%s); Groq fallback started", job_id, gemini_reason)
    try:
        metadata = await asyncio.wait_for(groq_client.extract_metadata(ocr_text), timeout)
        return metadata, settings.groq_model
    except (GroqMetadataError, ValidationError, asyncio.TimeoutError) as groq_exc:
        logger.error(
            "job=%s Metadata extraction failed gemini=%s groq=%s",
            job_id, gemini_reason, type(groq_exc).__name__,
        )
        return None, None


# ---- requests -----------------------------------------------------------------------------


async def _read_document(files: list[UploadFile], max_bytes: int) -> tuple[Payload, str, list[str]]:
    """Validate the upload: one PDF, or one or more images forming one document in upload order.

    Every file is checked before any provider is called, so one bad file rejects the whole request.
    The size limit covers all files together. Returns (payload, mime_type, filenames).
    """
    names = [utils.sanitize_filename(f.filename) for f in files]
    extensions = [utils.validate_upload_metadata(n, f.content_type) for n, f in zip(names, files)]
    utils.validate_file_combination(extensions)

    parts: list[tuple[bytes, str]] = []
    remaining = max_bytes
    for file, name, ext in zip(files, names, extensions):
        data = await utils.read_upload_limited(file, remaining, name)
        remaining -= len(data)
        mime_type = utils.validate_content_matches_extension(data, ext, name)
        if ext == "pdf":
            utils.validate_pdf_integrity(data, name)
        else:
            await asyncio.to_thread(utils.validate_image_integrity, data, name)
        parts.append((data, mime_type))

    if len(parts) == 1:
        return parts[0][0], parts[0][1], names
    return parts, gemini_client.IMAGE_SET_MIME, names


async def process_ocr(files: UploadFile | list[UploadFile]) -> OCRResultResponse:
    """Validate and OCR the upload, then prepare its job record."""
    settings = get_settings()
    files = files if isinstance(files, list) else [files]
    document = await _read_document(files, settings.max_file_size_bytes)
    return await _process_validated_document(*document, settings)


async def _process_validated_document(
    data: Payload, mime_type: str, names: list[str], settings: Settings, *, document_id: str | None = None,
) -> OCRResultResponse:
    filename = ", ".join(names)

    document_id = document_id or str(uuid.uuid4())
    gemini_key_manager.request_id_var.set(document_id)  # correlates every [OCR] log line of this request
    started = time.perf_counter()
    logger.info("OCR upload received: document_id=%s files=%d filename=%s", document_id, len(names), filename)

    ocr_data, ocr_model, ocr_provider, metadata = await _run_ocr(data, mime_type, document_id, settings)

    now = _now()
    has_text = bool(ocr_data.full_text.strip())
    if has_text and metadata is not None:
        # Same-call location -> application text cut from pages[] in Python (no extra request).
        metadata, is_fir = _finalize_metadata(metadata, ocr_data.pages, document_id)
        metadata_state = dict(
            metadata=metadata, metadata_model=ocr_model, metadata_status=MetadataStatus.COMPLETED,
            isFir=is_fir,
        )
    else:  # no usable same-call metadata: extract in the background from the OCR text
        metadata_state = dict(
            metadata_status=MetadataStatus.PENDING if has_text else MetadataStatus.SKIPPED,
            metadata_error=None if has_text else "No OCR text available for metadata extraction",
        )
    record = OCRResultResponse(
        document_id=document_id,
        job_id=document_id,
        status=OCRStatus.COMPLETED,
        filename=filename,
        ocr_model=ocr_model,
        ocr_provider=ocr_provider,
        ocr_data=ocr_data,
        created_at=now,
        updated_at=now,
        **metadata_state,
    )
    logger.info("[OCR] request=%s Provider: %s Total processing time: %.2fs Status: SUCCESS",
                document_id, ocr_provider, time.perf_counter() - started)
    return record


async def process_upload(
    files: UploadFile | list[UploadFile], background_tasks: BackgroundTasks, *,
    user_id: str, tenant_id: str, conversation_id: str | None = None,
    original_uploads: OriginalUploads | None = None,
) -> OCRUploadResponse:
    """Run OCR, store the job, schedule metadata extraction if needed and return immediately."""
    request_started = time.perf_counter()
    settings = get_settings()
    document = await _read_document(files if isinstance(files, list) else [files], settings.max_file_size_bytes)
    try:
        conversation = await run_in_threadpool(history.resolve, user_id, tenant_id, conversation_id)
    except PyMongoError as exc:
        logger.error("OCR conversation lookup failed: %s", type(exc).__name__)
        raise HTTPException(503, "Conversation history is unavailable.") from None
    document_id = str(uuid.uuid4())
    original_file = committed = None
    data, mime_type, names = document
    if (original_uploads is not None and settings.blob_read_write_token.get_secret_value().strip()
            and mime_type == "application/pdf" and isinstance(data, bytes)):
        try:
            original_file, committed = original_uploads.offer(
                settings, document_id, user_id, tenant_id, names[0], data
            )
        except Exception as exc:
            logger.warning("event=ocr_original_schedule_failed document_id=%s error=%s",
                           document_id, type(exc).__name__)
    persisted = False
    try:
        record = await _process_validated_document(*document, settings, document_id=document_id)
        response = await _persist_upload(record, conversation, original_file=original_file)
        persisted = True
    except HTTPException as exc:
        if not conversation.new and exc.status_code in {413, 502, 503}:
            raise HTTPException(exc.status_code, exc.detail, headers={
                **(exc.headers or {}), "X-Conversation-ID": conversation.id,
                "Access-Control-Expose-Headers": "X-Conversation-ID",
            }) from None
        raise
    finally:
        if committed is not None:
            committed.set_result(persisted)
    if record.metadata_status == MetadataStatus.PENDING:
        background_tasks.add_task(
            process_metadata_background, record.document_id, record.ocr_data.full_text,
            record.ocr_data.pages, user_id=user_id, tenant_id=tenant_id, conversation_id=conversation.id,
        )
        logger.info("job=%s Metadata scheduled", record.job_id)
    logger.info("job=%s OCR API total response time=%.2fs", record.job_id, time.perf_counter() - request_started)
    return response


async def _persist_upload(
    record: OCRResultResponse, conversation: history.Conversation, *, original_file: dict | None = None,
) -> OCRUploadResponse:
    job_id = record.document_id
    if record.metadata_status == MetadataStatus.COMPLETED:
        logger.info("job=%s Metadata returned with the OCR (single request)", job_id)
        message = "OCR and metadata extraction completed successfully"
    elif record.metadata_status == MetadataStatus.PENDING:
        message = "OCR completed; metadata extraction is running in the background"
    else:
        logger.warning("job=%s Metadata skipped (empty OCR text)", job_id)
        message = "OCR completed; no text found so metadata extraction was skipped"
    response = OCRUploadResponse(
        message=message, conversation_id=conversation.id,
        **record.model_dump(exclude={"success", "created_at", "updated_at", "conversation_id"}),
    )
    try:
        await run_in_threadpool(
            history.persist_upload, conversation, response, record.created_at, record.updated_at,
            original_file=original_file,
        )
    except DocumentTooLarge:
        raise HTTPException(status_code=413, detail="OCR result exceeds MongoDB's document size limit") from None
    except PyMongoError as exc:
        logger.error("job=%s OCR storage write failed: %s", job_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="OCR storage or conversation history is unavailable") from None
    return response


async def process_metadata_background(
    document_id: str, ocr_text: str, pages: list[OCRPage] | None = None, *,
    user_id: str, tenant_id: str, conversation_id: str | None = None,
) -> None:
    """Extract metadata in the background and record the result on the same job.

    With `pages`, the metadata request sees page markers, reports where the application is, and
    Python cuts the application text from those pages (still one metadata request).
    """
    job_id = document_id  # Uploads use the document ID as the metadata job ID.
    started = time.monotonic()
    if pages:
        ocr_text = build_marked_text(pages)
    try:
        claimed = await run_in_threadpool(
            storage.update_metadata, document_id, user_id=user_id, tenant_id=tenant_id,
            conversation_id=conversation_id,
            metadata_status=MetadataStatus.PROCESSING,
        )
    except PyMongoError as exc:
        logger.error("job=%s Could not start metadata processing in MongoDB: %s", job_id, type(exc).__name__)
        return
    if not claimed:
        return
    logger.info("job=%s Metadata processing started", job_id)
    try:
        metadata, model = await extract_metadata(job_id, ocr_text)
    except Exception as exc:  # task boundary: never leave the job stuck in PROCESSING
        logger.error("job=%s Metadata task crashed: %s", job_id, type(exc).__name__)
        metadata, model = None, None
    elapsed = time.monotonic() - started
    if metadata is None:
        changes = dict(
            metadata_status=MetadataStatus.FAILED,
            metadata_error="Metadata extraction could not be completed.",
            isFir=False,
        )
        logger.error("job=%s Metadata failed duration=%.2fs", job_id, elapsed)
        logger.warning("job=%s Document classification failed (metadata unavailable): isFir defaults to false",
                       job_id)
    else:
        metadata, is_fir = _finalize_metadata(metadata, pages or [], job_id)
        changes = dict(
            metadata=metadata.model_dump(mode="json"),
            metadata_model=model,
            metadata_status=MetadataStatus.COMPLETED,
            metadata_error=None,
            isFir=is_fir,
        )
    try:
        await run_in_threadpool(
            history.finish_metadata, document_id, user_id=user_id, tenant_id=tenant_id,
            conversation_id=conversation_id, **changes,
        )
    except (DocumentTooLarge, PyMongoError) as exc:
        logger.error("job=%s Metadata storage write failed: %s", job_id, type(exc).__name__)
        error = changes.get("metadata_error") or "Metadata could not be saved."
        if isinstance(exc, DocumentTooLarge):
            error = storage.METADATA_SIZE_ERROR
        try:
            await run_in_threadpool(
                history.finish_metadata, document_id, user_id=user_id, tenant_id=tenant_id,
                conversation_id=conversation_id,
                metadata_status=MetadataStatus.FAILED, metadata_error=error, isFir=False,
            )
        except (DocumentTooLarge, PyMongoError) as fallback_exc:
            logger.error("job=%s Could not save metadata failure status: %s", job_id, type(fallback_exc).__name__)
    else:
        if metadata is not None:
            logger.info("job=%s Metadata completed provider=%s duration=%.2fs", job_id, model, elapsed)


def get_metadata_status(job_id: str, *, user_id: str, tenant_id: str) -> MetadataStatusResponse:
    record = _get_stored_result("job_id", job_id, user_id=user_id, tenant_id=tenant_id)
    return MetadataStatusResponse(
        job_id=job_id,
        conversation_id=record.conversation_id,
        metadata_status=record.metadata_status,
        metadata=record.metadata,
        metadata_provider=record.metadata_model,
        metadata_error=record.metadata_error,
        isFir=record.isFir,
    )


def get_ocr_result(document_id: str, *, user_id: str, tenant_id: str) -> OCRResultResponse:
    logger.info("OCR result requested: document_id=%s", document_id)
    return _get_stored_result("document_id", document_id, user_id=user_id, tenant_id=tenant_id)


def _get_stored_result(field: str, identifier: str, *, user_id: str, tenant_id: str) -> OCRResultResponse:
    try:
        result = storage.find(field, identifier, user_id=user_id, tenant_id=tenant_id)
    except PyMongoError as exc:
        logger.error("OCR storage read failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="OCR storage is unavailable") from None
    if result is None:
        raise HTTPException(status_code=404, detail="OCR document not found")
    return result
