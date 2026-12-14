"""Per-operation frontend data, separate from model and persistence payloads."""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import re

from backend.voice.api_client import _MAX_RESPONSE_BYTES
from backend.voice.diary_result import PDF_URL_FIELDS, pdf_url

_reads = ContextVar("voice_read_responses", default=None)
_PRIVATE = re.compile(
    r"password|passwd|secret|credential|authorization|cookie|apikey|token|privatekey|"
    r"trace|stack|debug|internal|exception|headers|systemprompt|connectionstring|accesskey|"
    r"^auth$|jwt|bearer|sessionid|^errors?$|^rawerror$|^private$|^env$|^config$|^requestbody$"
)


def _public(value, case_id, depth=0):
    if depth > 48:
        raise ValueError
    if isinstance(value, list):
        return [_public(item, case_id, depth + 1) for item in value]
    if not isinstance(value, dict):
        if isinstance(value, str) and value.lower().startswith(("bearer ", "basic ")):
            return None
        return value
    result = {}
    for key, item in value.items():
        name = re.sub("[^a-z0-9]", "", key.lower())
        if _PRIVATE.search(name) or key.startswith("_") and key != "_id":
            continue
        if case_id and name == "caseid" and item not in (None, case_id):
            raise ValueError
        if key in PDF_URL_FIELDS and item and not pdf_url(item):
            continue
        result[key] = _public(item, case_id, depth + 1)
    return result


def normalized_result(result):
    return {key: value for key, value in result.items() if not key.startswith("api_response")}


def frontend_result(result, response, source="downstream"):
    if not result["ok"] or response is None:
        return result
    try:
        public = _public(response, result.get("case_id"))
        encoded = json.dumps(public, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(encoded.encode()) > _MAX_RESPONSE_BYTES:
            return {**result, "api_response_omitted": "too_large"}
    except (TypeError, ValueError, RecursionError):
        return {**result, "api_response_omitted": "invalid_response"}
    return {**result, "api_response": public, "api_response_source": source}


@contextmanager
def collect_reads():
    # Scope to one tool invocation, including tools that scan multiple diaries.
    responses = []
    token = _reads.set(responses)
    try:
        yield responses
    finally:
        _reads.reset(token)


def forward_read(response):
    responses = _reads.get()
    if responses is not None and response and response.get("success") is not False:
        responses.append(response)
