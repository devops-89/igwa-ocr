"""Loopback-only browser test console for the existing voice and HTTP APIs."""

import asyncio
import json
import re
from urllib.parse import unquote, urlsplit
import httpx
from anyio.to_thread import run_sync
from bson import ObjectId
from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from starlette.requests import ClientDisconnect
from starlette.datastructures import UploadFile
from backend import auth
from backend.config import get_settings as chatbot_settings
from backend.resource_access import authorize_references
from backend.service import APIError
from backend.voice import api_client, evidence, fir_catalog, transcript_service, workflow_store
from backend.voice.diary_result import diary_context, diary_records, exact_diary, normalize_diary
from backend.voice.real_tools import canonical_uuid
from backend.voice.ocr_result import metadata_fields, ocr_text, ocr_text_ready
from backend.voice.routes import STATIC, race, voice_session
from backend.voice.settings import get_settings
from backend.voice.workflow import document_diagnostics

router = APIRouter(prefix="/voice-test", include_in_schema=False)
CACHE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
PAGE_HEADERS = {
    **CACHE, "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "Permissions-Policy": "microphone=(self)",
}
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
HOST = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?")
MAX_PDF = 20 * 1024 * 1024
ASSETS = {"dashboard.js", "dashboard.css", "audio-capture-worklet.js", "audio-playback-worklet.js"}


def local(connection, *, require_origin=False):
    if not get_settings().development_dashboard or not connection.client or connection.client.host not in LOOPBACK:
        raise APIError(404, "not_found", "Dashboard unavailable.")
    hosts = connection.headers.getlist("host")
    if len(hosts) != 1 or not HOST.fullmatch(hosts[0]):
        raise APIError(404, "not_found", "Dashboard unavailable.")
    scheme = "https" if connection.scope["scheme"] in ("https", "wss") else "http"
    origins = connection.headers.getlist("origin")
    if (require_origin or origins) and origins != [f"{scheme}://{hosts[0]}"]:
        raise APIError(403, "untrusted_origin", "Use the dashboard from its own origin.")


@router.get("")
def dashboard(request: Request):
    local(request)
    return FileResponse(STATIC / "dashboard.html", headers=PAGE_HEADERS)


@router.get("/assets/{name}")
def asset(request: Request, name: str):
    local(request)
    if name not in ASSETS:
        raise APIError(404, "not_found", "Asset unavailable.")
    return FileResponse(STATIC / name, headers=CACHE)


@router.websocket("/live")
async def browser_voice(socket: WebSocket):
    try:
        local(socket, require_origin=True)
    except APIError:
        await socket.close(code=1008)
        return
    await socket.accept()
    settings = get_settings()
    try:
        async with asyncio.timeout(settings.start_message_timeout):
            frame = await socket.receive()
        if frame["type"] == "websocket.disconnect":
            return
        raw = frame.get("text")
        init = json.loads(raw) if raw and len(raw) <= 8192 else None
        if (not isinstance(init, dict) or set(init) != {"token", "allow_writes", "start"}
                or type(init["allow_writes"]) is not bool or not isinstance(init["token"], str)
                or not re.fullmatch(r"[\w.-]{1,8192}", init["token"], re.ASCII)):
            raise ValueError()
    except (TimeoutError, ValueError):
        await socket.send_json({"type": "error", "code": "INVALID_INITIALIZATION",
                                "message": "Supply a Bearer access token to initialize the bridge."})
        await socket.close(code=1008)
        return
    if settings.mock_tools_enabled:
        await socket.send_json({"type": "error", "code": "MOCK_TOOLS_ENABLED",
                                "message": "Disable mock tools before using this dashboard."})
        await socket.close(code=1008)
        return

    # Present a fresh ASGI transport to the actual voice handler. It performs
    # the normal bearer authentication, rate limits, ownership and cleanup.
    scope = {**socket.scope, "path": "/python/chat/voice/live", "raw_path": b"/python/chat/voice/live",
             "query_string": b"", "extensions": {"websocket.http.response": {}},
             "headers": [(b"authorization", ("Bearer " + init["token"]).encode("ascii")),
                         (b"origin", socket.headers["origin"].encode("ascii"))]}
    allow_writes = init["allow_writes"]
    opening = True
    start = None
    denial_status = None

    async def receive():
        nonlocal opening, start
        if opening:
            opening = False
            return {"type": "websocket.connect"}
        if start is not None:
            frame, start = start, None
            return frame
        return await socket.receive()

    async def send(message):
        nonlocal denial_status, start
        kind = message["type"]
        if kind == "websocket.accept":
            start = {"type": "websocket.receive", "text": json.dumps(init["start"])}
            return
        if kind == "websocket.http.response.start":
            denial_status = message["status"]
        elif kind == "websocket.http.response.body":
            body = json.loads(message["body"])
            await socket.send_json({"type": "error", "code": body["code"],
                                    "message": body["message"], "http_status": denial_status})
            await socket.close(code=1008)
        else:
            await socket.send(message)

    await voice_session(WebSocket(scope, receive, send), dashboard_allow_writes=allow_writes)


def service_origin(base_url):
    url = urlsplit(base_url)
    if (not url.hostname or url.username or url.password or url.path not in ("", "/")
            or url.query or url.fragment or (url.scheme != "https"
                                            and not (url.scheme == "http" and url.hostname in LOOPBACK))):
        raise APIError(503, "service_unavailable", "Service origin is unavailable.")
    return base_url.rstrip("/")


def credentials(request, *, write=False):
    local(request, require_origin=write)
    token, source = auth.extract_token(request)
    if source != "bearer":
        raise APIError(401, "authentication_required", "Supply a Bearer access token.")
    return token


async def owned(request, conversation_id, *, write=False):
    token = credentials(request, write=write)
    if not ObjectId.is_valid(conversation_id):
        raise APIError(404, "conversation_not_found", "Conversation not found.")
    user = await run_sync(auth._authenticate, request)
    auth.actor.set(user)
    conversation = await run_sync(transcript_service.open_conversation, user, conversation_id)
    if str(conversation["_id"]) != conversation_id:
        raise APIError(404, "conversation_not_found", "Conversation not found.")
    return token, conversation


async def upstream(method, base, path, *, token=None, timeout=5, **kwargs):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=timeout) as client:
                return await client.request(method, service_origin(base) + path, headers=headers, **kwargs)
    except (TimeoutError, httpx.TransportError) as exc:
        raise APIError(503, "service_connectivity_failure", "The service could not be reached.") from exc


def json_result(response):
    if not response.is_success:
        raise api_client.classify_downstream_error(response.status_code, response.content)
    try:
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except ValueError as exc:
        raise APIError(502, "invalid_service_response", "The service returned an invalid JSON response.") from exc


@router.get("/health")
async def health(request: Request):
    local(request)
    settings = get_settings()

    async def probe(base, path):
        try:
            return (await upstream("GET", base, path, timeout=2)).status_code
        except APIError:
            return None

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=request.app), base_url="http://localhost") as client:
        bot, ocr, diary = await asyncio.gather(
            client.get("/python/health"), probe(settings.ocr_api_base_url, "/python/ocr/health"),
            probe(settings.diary_api_base_url, "/python/health"),
        )
    return JSONResponse({"Chatbot": bot.status_code, "OCR": ocr, "Diary": diary}, headers=CACHE)


@router.get("/history")
@router.get("/history/{conversation_id}/messages")
async def history(request: Request, conversation_id: str | None = None, cursor: str | None = None):
    token = credentials(request)
    path = "/python/chat/conversations"
    if conversation_id is not None:
        if not ObjectId.is_valid(conversation_id):
            raise APIError(404, "conversation_not_found", "Conversation not found.")
        path += f"/{conversation_id}/messages"
    headers = {"Authorization": f"Bearer {token}"}
    if key := chatbot_settings().chatbot_api_key:
        headers["X-API-Key"] = key
    if cookies := request.headers.get("cookie"):
        headers["Cookie"] = cookies
    params = {"format": "raw", **({"cursor": cursor} if cursor else {})}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=request.app), base_url="http://localhost") as client:
        response = await client.get(path, params=params, headers=headers)
    return JSONResponse(response.json(), status_code=response.status_code, headers=CACHE)


@router.get("/context/{conversation_id}")
async def context(request: Request, conversation_id: str):
    token, conversation = await owned(request, conversation_id)
    saved = conversation.get("voice_workflow") or {}
    case_id = saved.get("case_id") or conversation.get("case_id")
    if case_id:
        try:
            case_id = await run_sync(authorize_references, conversation["user_id"], case_id)
        except APIError as exc:
            if exc.status_code != 404:
                raise
            case_id = None
    diary_id = saved.get("diary_id") if case_id else None
    listing = {}
    if case_id:
        try:
            listing = await api_client.read(get_settings().diary_api_base_url,
                                            f"/python/api/case/{case_id}/diaries", token)
        except (APIError, TimeoutError, httpx.HTTPError, ValueError):
            listing = {}
    if ObjectId.is_valid(diary_id):
        row = exact_diary(listing, case_id, diary_id)
    else:
        diaries = diary_records(listing, case_id)
        row = diaries[-1] if diaries else None
        diary_id = row["diary_id"] if row else None
    snapshot = normalize_diary(row or {}, case_id, diary_id, listing=listing)
    snapshot["pdf_revision"] = saved.get("pdf_revision")
    evidence_state = evidence.active_request(conversation)
    if evidence_state:
        try:
            await run_sync(authorize_references, conversation["user_id"], evidence_state["case_id"])
        except APIError as exc:
            if exc.status_code != 404:
                raise
            evidence_state = {}
    upload = evidence.public_state(evidence_state)
    if upload["status"] == "pending":
        upload.update(evidence.picker_defaults(evidence_state))
    return JSONResponse({
        "document_id": saved.get("document_id"), "ocr_status": saved.get("ocr_status"),
        "evidence_upload": upload,
        **diary_context(snapshot),
    }, headers=CACHE)


@router.get("/evidence/{conversation_id}/{case_id}")
async def evidence_list(request: Request, conversation_id: str, case_id: str):
    token, conversation = await owned(request, conversation_id)
    await run_sync(authorize_references, conversation["user_id"], case_id)
    items = await evidence.case_evidence(get_settings(), token, case_id)
    return JSONResponse({"case_id": case_id, "count": len(items),
                         "evidence": [evidence.evidence_reference(item, links=True) for item in items]}, headers=CACHE)


@router.post("/evidence/{conversation_id}/{case_id}/{request_id}")
async def evidence_upload(request: Request, conversation_id: str, case_id: str, request_id: str):
    token, conversation = await owned(request, conversation_id, write=True)
    settings = get_settings()
    if not settings.workflow_writes_enabled:
        raise APIError(403, "write_disabled", "Evidence writes are disabled.")
    user = auth.actor.get()
    await run_sync(authorize_references, user.user_id, case_id)
    state = evidence.active_request(conversation)
    if (state.get("request_id") != request_id or state["case_id"] != case_id
            or evidence.public_state(state)["status"] != "pending"):
        raise APIError(409, "evidence_request_invalid", "Open an active evidence upload for this case.")
    limit = 100 * 1024 * 1024
    remaining = limit + 64 * 1024

    async def receive():
        nonlocal remaining
        frame = await request.receive()
        remaining -= len(frame.get("body", b""))
        if remaining < 0:
            raise APIError(413, "file_too_large", "Evidence batch exceeds 100 MiB.")
        return frame

    limited = Request(request.scope, receive)
    async with limited.form(max_files=10, max_fields=12, max_part_size=8192) as form:
        files = form.getlist("files")
        categories = form.getlist("evidence_category")
        description = form.getlist("description")
        if (not 1 <= len(files) <= 10 or len(categories) != len(files)
                or any(category not in evidence.CATEGORY_VALUES for category in categories)
                or len(description) > 1 or any(not isinstance(value, str) or len(value) > evidence.DESCRIPTION_LIMIT
                                               for value in description)
                or any(not isinstance(item, UploadFile) or not item.filename for item in files)):
            raise APIError(422, "invalid_evidence", "Supply evidence files and one matching category per file.")
        if any((item.size or 0) > 50 * 1024 * 1024 for item in files) or sum(item.size or 0 for item in files) > limit:
            raise APIError(413, "file_too_large", "Evidence exceeds the Diary service upload limits.")
        # Recheck the request after reading the body. Claim once before forwarding.
        _, current = await owned(request, conversation_id, write=True)
        current_state = evidence.active_request(current)
        if current_state.get("request_id") != request_id or evidence.public_state(current_state)["status"] != "pending":
            raise APIError(409, "evidence_request_invalid", "The evidence upload is no longer pending.")
        attempt, _ = await run_sync(workflow_store.claim, user, conversation_id, f"evidence/{request_id}")
        if not attempt:
            raise APIError(409, "evidence_already_submitted", "This request was already submitted. Check evidence status.")
        response = await upstream(
            "POST", settings.diary_api_base_url, f"/python/api/{case_id}/evidence/upload", token=token,
            timeout=settings.diary_request_timeout,
            data={"conversation_id": conversation_id, "evidence_category": categories,
                  "description": description[0] if description else ""},
            files=[("files", (item.filename, item.file, item.content_type)) for item in files],
        )
        try:
            result = response.json()
        except ValueError:
            result = {}
        if isinstance(result, dict) and result.get("case_id") == case_id and result.get("conversation_id") == conversation_id:
            rows = result.get("evidence")
            if isinstance(rows, list) and len(rows) == len(files) and all(
                isinstance(row, dict) and isinstance(row.get("evidenceId"), str)
                and 0 < len(row["evidenceId"]) <= 128 for row in rows
            ):
                ids = [row["evidenceId"] for row in rows]
                if len(ids) == len(set(ids)):
                    await run_sync(lambda: evidence.update_request(
                        user, conversation_id, request_id, ("pending", "unverified"), receipt_ids=ids,
                    ))
            return JSONResponse(result, status_code=response.status_code, headers=CACHE)
        return JSONResponse({"code": "evidence_upload_rejected", "message": "The Diary service did not confirm the upload."},
                            status_code=response.status_code if response.is_error else 502, headers=CACHE)


@router.post("/ocr/{conversation_id}")
async def upload(request: Request, conversation_id: str):
    token, _ = await owned(request, conversation_id, write=True)
    if request.headers.get("content-type") != "application/pdf":
        raise APIError(415, "unsupported_file", "Select a PDF file.")
    filename = unquote(request.headers.get("x-pdf-name", "upload.pdf"))
    if (len(filename) > 255 or not filename.lower().endswith(".pdf")
            or any(ord(char) < 32 or char in "/\\" for char in filename)):
        raise APIError(400, "unsupported_file", "Select a PDF with a valid filename.")
    pdf = bytearray()
    async for chunk in request.stream():
        if len(pdf) + len(chunk) > MAX_PDF:
            raise APIError(413, "file_too_large", "Dashboard PDF limit is 20 MiB.")
        pdf.extend(chunk)
    if not pdf.startswith(b"%PDF-"):
        raise APIError(400, "unsupported_file", "Select a valid PDF file.")
    settings = get_settings()

    async def forward():
        nonlocal response
        response = await upstream(
            "POST", settings.ocr_api_base_url, "/python/ocr/upload", token=token,
            timeout=settings.ocr_request_timeout, data={"conversation_id": conversation_id},
            files={"file": (filename, bytes(pdf), "application/pdf")},
        )

    async def disconnected():
        while (await request.receive())["type"] != "http.disconnect":
            pass
        raise ClientDisconnect()

    response = None
    try:
        await race(forward(), disconnected())
    except ClientDisconnect:
        return JSONResponse({}, status_code=499, headers=CACHE)
    if response.status_code == 409:
        raise APIError(409, "conversation_conflict", "This FIR cannot be added to this conversation.")
    result = json_result(response)
    document_id = canonical_uuid(result.get("document_id"))
    if result.get("success") is not True or result.get("conversation_id") != conversation_id or not document_id:
        raise APIError(502, "invalid_ocr_upload", "OCR did not confirm the upload in this conversation.")
    return JSONResponse({"document_id": document_id}, status_code=response.status_code, headers=CACHE)


@router.get("/ocr/{conversation_id}/{document_id}")
async def document(request: Request, conversation_id: str, document_id: str):
    token, conversation = await owned(request, conversation_id)
    saved = conversation.get("voice_workflow") or {}
    if (not canonical_uuid(document_id) or saved.get("document_id") != document_id
            or saved.get("ocr_status") not in ("processing", "READY", "UNSUPPORTED_DOCUMENT", "OCR_METADATA_UNAVAILABLE")):
        raise APIError(404, "document_not_ready", "Verified OCR is unavailable.")
    record = await run_sync(fir_catalog.owned_record, conversation["user_id"], document_id)
    source = record.get("conversation_id")
    if not saved.get("fir_retrieved") and source != conversation_id:
        raise APIError(404, "document_not_ready", "Verified OCR is unavailable.")
    result = json_result(await upstream("GET", get_settings().ocr_api_base_url,
                                       f"/python/ocr/{document_id}", token=token, timeout=15))
    if (result.get("success") is not True or result.get("document_id") != document_id
            or result.get("user_id", conversation["user_id"]) != conversation["user_id"]
            or result.get("conversation_id") != source or not ocr_text_ready(result)):
        raise APIError(404, "document_not_ready", "Verified OCR is unavailable.")
    metadata = metadata_fields(result) if result.get("metadata_status") == "completed" else {}
    return JSONResponse({**document_diagnostics(document_id, result, tenant=auth.actor.get().tenant_id), "text": ocr_text(result),
                         "metadata": metadata}, headers=CACHE)
