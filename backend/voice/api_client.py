"""Bounded reads from fixed, authenticated IGWA service endpoints."""

import asyncio
from contextvars import ContextVar
import json
import re
from time import monotonic
from urllib.parse import urlsplit

import httpx

from backend.service import APIError
from backend.voice.logger import log

_MAX_RESPONSE_BYTES = 2_000_000


def _error_payload(payload):
    """Extract only a small public error code; never forward upstream text/details."""
    try:
        value = json.loads(payload)
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    detail = value.get("detail")
    if isinstance(detail, dict):
        code = detail.get("code")
        return code if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", code) else None
    return None


async def _downstream_error(response):
    status = response.status_code
    payload = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=4096):
        payload.extend(chunk)
        if len(payload) > 32768:
            payload.clear()
            break
    return classify_downstream_error(status, payload)


def classify_downstream_error(status, payload=b""):
    code = _error_payload(payload) if payload else None
    if status == 401:
        return APIError(401, code if code in {"token_expired", "invalid_token"} else "authentication_failed",
                        "The Diary service rejected the access token.")
    if status == 403:
        if code == "tenant_disabled":
            return APIError(403, "tenant_disabled", "The Diary service is not enabled for this state.")
        return APIError(403, "permission_denied", "The Diary service denied this operation.")
    if status == 404:
        return APIError(404, "resource_not_found", "The requested Diary resource was not found.")
    if status == 422:
        return APIError(422, "validation_failed", "The Diary service rejected the request.")
    if status in (500, 502, 503):
        return APIError(503, "diary_service_unavailable", "The Diary service is temporarily unavailable.")
    return APIError(503, "diary_service_unavailable", "The Diary service is temporarily unavailable.")


tool_context = ContextVar("voice_tool_context", default=None)


def missing_fields(fields):
    if fields and (context := tool_context.get()):
        session_id, request_id, name, call_id = context
        log("tool_missing_fields", session_id, request_id=request_id, tool=name, call_id=call_id,
            fields=fields)


async def read(base_url, path, token, params=None):
    return await request("GET", base_url, path, token, params=params)


async def request(method, base_url, path, token, *, params=None, body=None, timeout=3, api_key=None):
    started = monotonic()
    status = None
    success = False

    def record_status(code):
        nonlocal status
        status = code

    try:
        async with asyncio.timeout(timeout):
            result = await _request(method, base_url, path, token, params, body, timeout, record_status, api_key)
        success = True
        return result
    except httpx.TransportError as exc:
        raise APIError(503, "service_connectivity_failure", "The Diary service could not be reached.") from exc
    finally:
        if context := tool_context.get():
            session_id, request_id, name, call_id = context
            # IDs in routes identify confidential records. Log only endpoint templates.
            endpoint = re.sub(r"/(?:[0-9a-f]{24}|[0-9a-f-]{36})(?=/|$)", "/{id}", path)
            log("tool_upstream", session_id, request_id=request_id, tool=name, call_id=call_id,
                endpoint=endpoint, status=status, duration_ms=round((monotonic() - started) * 1000),
                success=success)


async def _request(method, base_url, path, token, params, body, timeout, record_status, api_key):
    url = urlsplit(base_url)
    local = url.hostname in ("localhost", "127.0.0.1", "::1")
    if (url.scheme != "https" and not (url.scheme == "http" and local)
            or not url.hostname or url.username or url.password or url.path not in ("", "/")
            or url.query or url.fragment):
        raise APIError(503, "tool_unavailable", "The voice data service is unavailable.")
    if not path.startswith("/python/") or path.startswith("//") or ".." in path or "?" in path or "#" in path:
        raise APIError(503, "tool_unavailable", "The voice data service is unavailable.")
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=min(5, timeout)), trust_env=False,
                                 follow_redirects=False) as client:
        async with client.stream(
            method, base_url.rstrip("/") + path, params=params, json=body,
            headers=headers,
        ) as response:
            record_status(response.status_code)
            if response.status_code == 409:
                raise APIError(409, "workflow_conflict", "The selected conversation or case has changed.")
            if response.status_code >= 400:
                raise await _downstream_error(response)
            response.raise_for_status()
            payload = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                payload.extend(chunk)
                if len(payload) > _MAX_RESPONSE_BYTES:
                    raise APIError(503, "tool_result_too_large", "The data service response exceeded the limit.")
    result = json.loads(payload)
    if not isinstance(result, dict):
        raise APIError(503, "tool_unavailable", "The voice data service is unavailable.")
    if path.startswith("/python/ocr/") and path.endswith("/metadata"):
        # OCR MetadataStatusResponse has no success envelope.
        if not isinstance(result.get("metadata_status"), str):
            missing_fields(["metadata_status"])
            raise APIError(503, "tool_response_invalid", "The OCR metadata response is incomplete.")
    elif result.get("success") is not True:
        raise APIError(503, "tool_unavailable", "The voice data service is unavailable.")
    return result
