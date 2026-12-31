"""Exercise the dashboard through the real voice and history routes."""

import asyncio
import json
from pathlib import Path
import shutil
import subprocess
from threading import Event

import httpx
import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from google.genai import types
from starlette.websockets import WebSocketDisconnect

from backend.voice import dashboard, routes, workflow
from backend.voice.diary_result import url_hash
from backend.voice.settings import get_settings
from tests.test_chat_history import hc, mongo, users
from tests.voice.test_voice_routes import FakeLive, receive_until, voice

BASE = "/voice-test"
ORIGIN = "http://127.0.0.1:8020"
DOCUMENT = "a55ce045-74b6-4da2-b60d-c90ef25ed730"


def test_context_revalidates_saved_diary_and_pdf_version(browser, mongo, monkeypatch):
    client, _ = browser
    owner = str(client.users["alice"])
    case = str(mongo.cases.insert_one({"tenantId": "br", "createdById": owner}).inserted_id)
    diary_id = str(ObjectId())
    user = dashboard.auth.AuthenticatedUser(owner, "bihar", "br")
    from backend.voice.transcript_service import open_conversation

    conversation = open_conversation(user, None)
    mongo.conversations.update_one({"_id": conversation["_id"]}, {"$set": {"voice_workflow": {
        "case_id": case, "diary_id": diary_id, "latest_diary_url": "https://example.invalid/stale.pdf",
        "case_pdf_url": "https://example.invalid/stale-case.pdf",
        "pdf_status": "current", "diary_status": "OPEN", "pdf_revision": 3,
    }}})
    current = "https://Example.invalid/Diary%2fV2.pdf"
    exact = {"case_id": case, "diary_id": diary_id, "status": "LOCKED", "pdf_status": "current", "download_url": current}
    cumulative = "https://Example.invalid/Complete%2fV9.pdf?sig=A%2fB"
    case_pdf = {"case_pdf_url": cumulative, "case_pdf_status": "current"}
    calls = []

    async def read(base, path, token):
        calls.append((path, token))
        return {"case_id": case, **case_pdf, "diaries": [exact, {"case_id": case, "diary_id": str(ObjectId()),
                                                     "pdf_status": "current", "pdf_url": "https://example.invalid/other.pdf"}]}

    monkeypatch.setattr(dashboard.api_client, "read", read)
    path = BASE + "/context/" + str(conversation["_id"])
    assert client.get(path, headers=client.bob).status_code == 404
    assert not calls
    restored = client.get(path, headers=client.alice).json()
    assert calls == [(f"/python/api/case/{case}/diaries", client.alice["Authorization"].split()[-1])]
    assert restored["diary_id"] == diary_id and restored["diary_status"] == "LOCKED"
    assert restored["latest_diary_url"] == current and restored["pdf_url_hash"] == url_hash(current)
    assert restored["diary_pdf_url"] == current and restored["case_pdf_url"] == cumulative
    assert restored["pdf_revision"] == 3
    if node := shutil.which("node"):
        subprocess.run(
            [node, str(Path(__file__).with_name("dashboard_review.cjs")), "--pdf-snapshot"],
            input=json.dumps({"snapshot": restored, "case_pdf_url": case_pdf["case_pdf_url"],
                              "diary_pdf_url": exact["download_url"]}),
            text=True, check=True, timeout=10,
        )
    case_pdf.update(case_pdf_url=None, case_pdf_status="outdated")
    restored = client.get(path, headers=client.alice).json()
    assert restored["case_pdf_url"] is None and restored["diary_pdf_url"] == current
    exact["pdf_status"] = "outdated"
    restored = client.get(path, headers=client.alice).json()
    assert restored["pdf_status"] == "outdated" and restored["latest_diary_url"] is None


@pytest.fixture
def browser(voice, monkeypatch):
    original, providers = voice
    from backend.config import get_settings as chatbot_settings

    monkeypatch.setenv("VOICE_DEVELOPMENT_DASHBOARD", "true")
    monkeypatch.setenv("CHATBOT_CORS_ORIGINS", ORIGIN)
    chatbot_settings.cache_clear()
    get_settings.cache_clear()
    client = TestClient(original.app, base_url=ORIGIN, client=("127.0.0.1", 50000))
    client.alice, client.bob, client.users = original.alice, original.bob, original.users
    yield client, providers
    chatbot_settings.cache_clear()
    get_settings.cache_clear()


def initialize(socket, auth, *, writes=False, **fields):
    socket.send_json({"token": auth.split()[-1], "allow_writes": writes,
                      "start": {"type": "session.start", **fields}})


def test_dashboard_and_assets_require_flag_and_loopback(browser, monkeypatch):
    client, _ = browser
    page = client.get(BASE)
    assert page.status_code == 200 and "Voice testing dashboard" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert "no-store" in page.headers["cache-control"]
    assert client.get(BASE + "/assets/audio-capture-worklet.js").status_code == 200
    assert client.get(BASE + "/assets/index.html").status_code == 404
    remote = TestClient(client.app, base_url=ORIGIN, client=("192.0.2.2", 50000))
    assert remote.get(BASE).status_code == 404
    assert client.get(BASE, headers={"Host": "example.test"}).status_code == 404
    monkeypatch.setenv("VOICE_DEVELOPMENT_DASHBOARD", "false")
    get_settings.cache_clear()
    assert client.get(BASE).status_code == 404
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(ORIGIN.replace("http:", "ws:") + BASE + "/live", headers={"Origin": ORIGIN}):
            pytest.fail("Disabled bridge accepted")


@pytest.mark.parametrize("origin", [None, "http://localhost:8020", "https://bad.example", ORIGIN + ", https://bad.example"])
def test_rejects_wrong_or_missing_origin(browser, origin):
    client, providers = browser
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(ORIGIN.replace("http:", "ws:") + BASE + "/live", headers={"Origin": origin} if origin else {}):
            pytest.fail("Cross-origin bridge accepted")
    assert not providers


def test_invalid_token_before_session_start(browser, mongo):
    client, providers = browser
    with client.websocket_connect(ORIGIN.replace("http:", "ws:") + BASE + "/live?token=ignored", headers={"Origin": ORIGIN}) as socket:
        initialize(socket, "invalid")
        event = socket.receive_json()
        assert event["code"] == "invalid_token" and event["http_status"] == 401
        assert socket.receive()["type"] == "websocket.close"
    assert not providers
    assert mongo.conversations.count_documents({}) == 0


@pytest.mark.parametrize("graceful", [True, False])
def test_voice_bridge_cleanup_and_history_ownership(browser, monkeypatch, graceful):
    client, providers = browser
    released = Event()
    release = routes.SessionManager.release

    def record_release(manager, session):
        release(manager, session)
        released.set()

    monkeypatch.setattr(routes.SessionManager, "release", record_release)
    with client.websocket_connect(ORIGIN.replace("http:", "ws:") + BASE + "/live", headers={"Origin": ORIGIN}) as socket:
        initialize(socket, client.alice["Authorization"], language="hi")
        started = receive_until(socket, "session.started")
        cid = started["conversation_id"]
        socket.send_bytes(bytes(started["input_rate"] * started["chunk_ms"] * 2 // 1000))
        assert receive_until(socket, "transcript.user")["text"]
        if graceful:
            socket.send_json({"type": "session.end"})
            while socket.receive()["type"] != "websocket.close":
                pass
        else:
            socket.close(code=1001)
        assert released.wait(timeout=5)
    assert not client.app.state.voice_sessions.sessions and len(providers) == 1
    assert client.get(BASE + "/history", headers=client.alice).json()["data"]["conversations"][0]["conversation_id"] == cid
    messages = client.get(BASE + f"/history/{cid}/messages", headers=client.alice).json()["data"]["messages"]
    assert any(row["source"] == "voice" for row in messages)
    assert client.get(BASE + f"/history/{cid}/messages", headers=client.bob).status_code == 404


@pytest.mark.parametrize("conflict", [False, True])
def test_upload_forwards_real_contract_and_waits_for_ocr_events(browser, monkeypatch, mongo, conflict):
    client, _ = browser
    monkeypatch.setenv("VOICE_ENABLE_REAL_READ_TOOLS", "true")
    get_settings.cache_clear()
    pdf = b"%PDF-1.7\nfixture"
    cid = None
    active_document = DOCUMENT
    metadata_pending = False
    result = {"success": True, "document_id": DOCUMENT, "status": "completed", "metadata_status": "completed",
              "isFir": True, "ocr_data": {"pages": [{"page_number": 1}], "full_text": "fixture OCR"},
              "metadata": {"fir_number": "42/2026"}}

    class Provider(FakeLive):
        async def send_control(self, connection, kind, value):
            pass

    async def read(method, base, path, token, **kwargs):
        assert method == "GET" and path in (f"/python/ocr/{active_document}", f"/python/ocr/{active_document}/metadata")
        assert "Bearer " + token == client.alice["Authorization"]
        return {**result, "conversation_id": cid, "document_id": active_document, "job_id": active_document,
                "metadata_status": "pending" if metadata_pending and not path.endswith("/metadata") else "completed"}

    async def respond(request):
        assert request.headers["Authorization"] == client.alice["Authorization"]
        if request.method == "POST":
            assert request.url.path == "/python/ocr/upload"
            multipart = await request.aread()
            assert b'name="conversation_id"\r\n\r\n' + cid.encode() in multipart
            assert b'name="file"; filename="test.pdf"' in multipart and pdf in multipart
            if conflict:
                return httpx.Response(409, json={"detail": "private upstream detail"})
        else:
            assert request.url.path == f"/python/ocr/{active_document}"
        if request.method == "POST":
            mongo.ocr_documents.insert_one({"tenantId": "br", "user_id": str(client.users["alice"]),
                                             "conversation_id": cid, "document_id": active_document})
        return httpx.Response(200, json={**result, "document_id": active_document, "conversation_id": cid})

    make_client = httpx.AsyncClient

    def mock_client(**kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(respond))
        return make_client(**kwargs)

    monkeypatch.setattr(dashboard.httpx, "AsyncClient", mock_client)
    monkeypatch.setattr(routes, "GeminiLiveService", Provider)
    monkeypatch.setattr(workflow.api_client, "request", read)
    with client.websocket_connect(ORIGIN.replace("http:", "ws:") + BASE + "/live", headers={"Origin": ORIGIN}) as socket:
        initialize(socket, client.alice["Authorization"])
        cid = receive_until(socket, "session.started")["conversation_id"]
        path = f"{BASE}/ocr/{cid}"
        socket.send_json({"type": "fir.upload.request"})
        event = receive_until(socket, "upload_required")
        assert event["conversation_id"] == cid and event["path"] == "/python/ocr/upload"
        headers = {**client.alice, "Origin": ORIGIN, "Content-Type": "application/pdf", "X-PDF-Name": "test.pdf"}
        assert client.post(path, headers={**headers, "Origin": "http://elsewhere.test"}, content=pdf).status_code == 403
        assert client.post(path, headers={**headers, **client.bob}, content=pdf).status_code == 404
        assert client.post(path, headers=headers, content=b"invalid").status_code == 400
        response = client.post(path, headers=headers, content=pdf)
        if conflict:
            assert response.status_code == 409
            assert response.json()["code"] == "conversation_conflict"
            assert "private upstream detail" not in response.text
            return
        assert response.status_code == 200, response.text
        assert response.json() == {"document_id": DOCUMENT}
        assert client.get(path + "/" + DOCUMENT, headers=client.alice).status_code == 404
        socket.send_json({"type": "upload_completed", "document_id": DOCUMENT})
        assert receive_until(socket, "upload_completed")["document_id"] == DOCUMENT
        completed = receive_until(socket, "ocr_completed")
        assert completed["ready"] and completed["status"] == "READY"
        assert completed["page_count"] == 1 and "fixture OCR" not in str(completed)
        assert client.get(path + "/" + DOCUMENT, headers=client.alice).json()["text"] == "fixture OCR"
        assert client.get(path + "/" + DOCUMENT, headers=client.bob).status_code == 404

        active_document = "b55ce045-74b6-4da2-b60d-c90ef25ed730"
        metadata_pending = True
        result.update(isFir=False, metadata={"document_type": "Case Diary / Investigation Report"})
        socket.send_json({"type": "fir.upload.request"})
        assert receive_until(socket, "upload_required")["conversation_id"] == cid
        assert client.post(path, headers=headers, content=pdf).json()["document_id"] == active_document
        socket.send_json({"type": "upload_completed", "document_id": active_document})
        assert receive_until(socket, "ocr_processing")["document_id"] == active_document
        assert client.get(path + "/" + DOCUMENT, headers=client.alice).status_code == 404
        available = client.get(path + "/" + active_document, headers=client.alice).json()
        assert available["text"] == "fixture OCR"
        completed = receive_until(socket, "ocr_completed")
        assert completed["ready"] and completed["classification"] == "NON_FIR"
        assert completed["diary_code"] == "NON_FIR_DOCUMENT"
        details = client.get(path + "/" + active_document, headers=client.alice).json()
        assert details["text"] == "fixture OCR" and details["qna_ready"] and not details["diary_eligible"]
        mongo.conversations.update_one({"_id": ObjectId(cid)}, {"$set": {"voice_workflow.ocr_status": "UNSUPPORTED_DOCUMENT"}})
        assert client.get(path + "/" + active_document, headers=client.alice).status_code == 200
        socket.send_json({"type": "session.end"})


@pytest.mark.parametrize(("server_writes", "writes", "choice", "executed"), [
    (True, False, "workflow.confirm", False), (False, True, "workflow.confirm", False),
    (True, True, "workflow.cancel", False), (True, True, "workflow.confirm", True),
])
def test_diary_confirmation_contract(browser, mongo, monkeypatch, server_writes, writes, choice, executed):
    client, _ = browser
    monkeypatch.setenv("VOICE_ENABLE_REAL_READ_TOOLS", "true")
    monkeypatch.setenv("VOICE_ENABLE_WORKFLOW_WRITES", str(server_writes))
    get_settings.cache_clear()
    case = str(mongo.cases.insert_one({"tenantId": "br", "createdById": str(client.users["alice"])}).inserted_id)
    diary = str(ObjectId())
    submitted = []

    class Provider(FakeLive):
        async def receive(self, connection):
            yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
                types.FunctionCall(id="lock-fixture", name="lock_diary", args={"case_id": case}),
            ]))
            await asyncio.Future()

        async def send_tools(self, connection, results):
            pass

        async def send_control(self, connection, kind, value):
            pass

    async def read(base, path, token, params=None):
        assert path == f"/python/api/case/{case}/diaries"
        return {"case_id": case, "diaries": [{"diary_id": diary, "is_locked": bool(submitted),
                                             "diary_pdf_url": "https://example.test/test.pdf" if submitted else None}],
                "case_pdf_url": "https://Example.test/Complete%2fLocked.pdf" if submitted else None}

    async def write(method, base, path, token, *, body, timeout):
        assert method == "POST" and path == f"/python/api/diary/{diary}/lock"
        submitted.append(body)
        return {"success": True, "case_id": case, "diary_id": diary, "conversation_id": body["conversation_id"],
                "is_locked": True, "diary_pdf_url": "https://example.test/test.pdf"}

    monkeypatch.setattr(routes, "GeminiLiveService", Provider)
    monkeypatch.setattr(workflow.api_client, "read", read)
    monkeypatch.setattr(workflow.api_client, "request", write)
    with client.websocket_connect(ORIGIN.replace("http:", "ws:") + BASE + "/live", headers={"Origin": ORIGIN}) as socket:
        initialize(socket, client.alice["Authorization"], writes=writes)
        started = receive_until(socket, "session.started")
        cid = started["conversation_id"]
        assert started["workflow_writes_configured"] is server_writes
        assert started["workflow_writes"] is (server_writes and writes)
        if not started["workflow_writes"]:
            assert receive_until(socket, "tool_completed")["code"] == "WRITE_DISABLED"
            assert not submitted
            socket.send_json({"type": "session.end"})
            return
        event = receive_until(socket, "confirmation_required")
        assert event["preview"]["diary_id"] == diary and event["operation"] == "lock_diary"
        assert not submitted
        socket.send_json({"type": choice, "confirmation_id": event["confirmation_id"]})
        result = receive_until(socket, "workflow.result")["result"]
        assert result["ok"] is executed
        assert submitted == ([{"conversation_id": cid}] if executed else [])
        if executed:
            event = receive_until(socket, "diary_locked")
            assert event["diary_pdf_url"] == result["diary_pdf_url"] == "https://example.test/test.pdf"
            assert event["case_pdf_url"] == result["case_pdf_url"] == "https://Example.test/Complete%2fLocked.pdf"
            assert event["pdf_url_hash"] == result["pdf_url_hash"] == url_hash(event["diary_pdf_url"])
        else:
            assert result["code"] == "CONFIRMATION_CANCELLED"
        socket.send_json({"type": "session.end"})

