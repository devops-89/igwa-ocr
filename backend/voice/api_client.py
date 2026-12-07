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
            if response.status_code in (401, 403, 404):
                raise APIError(404, "resource_not_found", "The requested resource is unavailable.")
            if response.status_code == 409:
                raise APIError(409, "workflow_conflict", "The selected conversation or case has changed.")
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
