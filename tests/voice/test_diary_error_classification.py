import asyncio

import httpx
import pytest

from backend.service import APIError
from backend.voice import api_client


@pytest.mark.parametrize(("status", "body", "expected_status", "expected_code"), [
    (401, {"detail": {"code": "token_expired"}}, 401, "token_expired"),
    (401, {"detail": {"code": "invalid_token"}}, 401, "invalid_token"),
    (403, {"detail": {"code": "tenant_disabled"}}, 403, "tenant_disabled"),
    (403, {"detail": {"code": "forbidden"}}, 403, "permission_denied"),
    (404, {"detail": {"code": "not_found"}}, 404, "resource_not_found"),
    (422, {"detail": [{"msg": "sensitive validation detail"}]}, 422, "validation_failed"),
    (500, {"detail": "internal data"}, 503, "diary_service_unavailable"),
    (502, {"detail": "internal data"}, 503, "diary_service_unavailable"),
    (503, {"detail": "internal data"}, 503, "diary_service_unavailable"),
])
def test_downstream_http_errors_are_classified_and_sanitized(monkeypatch, status, body, expected_status, expected_code):
    async def respond(request):
        assert request.headers["Authorization"] == "Bearer original-token"
        return httpx.Response(status, json=body)

    original = httpx.AsyncClient
    monkeypatch.setattr(api_client.httpx, "AsyncClient", lambda **kwargs: original(
        transport=httpx.MockTransport(respond), **kwargs))
    with pytest.raises(APIError) as caught:
        asyncio.run(api_client.request("GET", "https://diary.example", "/python/api/cases", "original-token"))
    assert caught.value.status_code == expected_status
    assert caught.value.detail["code"] == expected_code
    assert "sensitive" not in str(caught.value.detail)


def test_network_error_has_connectivity_classification(monkeypatch):
    async def respond(request):
        raise httpx.ConnectError("private host detail", request=request)

    original = httpx.AsyncClient
    monkeypatch.setattr(api_client.httpx, "AsyncClient", lambda **kwargs: original(
        transport=httpx.MockTransport(respond), **{key: value for key, value in kwargs.items() if key != "transport"}))
    with pytest.raises(APIError) as caught:
        asyncio.run(api_client.request("GET", "https://diary.example", "/python/api/cases", "token"))
    assert caught.value.detail["code"] == "service_connectivity_failure"
    assert "private host detail" not in str(caught.value.detail)


def test_direct_tool_execution_returns_sanitized_structured_error():
    try:
        from backend.voice.session_manager import VoiceSession
        from backend.voice.tool_executor import ToolExecutor
    except ImportError as exc:
        pytest.skip(f"voice runtime dependency is unavailable: {exc.name}")

    class Handler:
        async def execute(self, name, args):
            raise APIError(403, "tenant_disabled", "private upstream detail")

    result = asyncio.run(ToolExecutor(VoiceSession("hi"), True, real=Handler()).read("get_cases", {}))
    assert result == {"ok": False, "code": "TENANT_DISABLED", "status": 403, "category": "tenant_disabled"}
