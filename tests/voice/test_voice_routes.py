"""Voice integration exercises the real app and history with in-memory dependencies."""

from contextlib import asynccontextmanager
import asyncio

from bson import ObjectId
from google.genai import types
import pytest
from starlette.websockets import WebSocketDisconnect

from backend.voice import routes
from backend.voice.settings import get_settings
from tests.test_chat_history import auth, hc, make_token, mongo, users
from tests.conftest import FakeRag

BASE = "/python/chat/voice"
LIVE = BASE + "/live"
ORIGIN = "https://testserver"


class FakeLive:
    def __init__(self, settings):
        self.settings = settings
        self.audio = asyncio.Queue()
        self.failure = None
        self.transcripts = None

    @asynccontextmanager
    async def connect(self, language, handle, *, context=None):
        if self.failure:
            raise self.failure
        self.language = language
        self.context = context
        yield self

    async def send_audio(self, connection, data):
        await self.audio.put(data)

    async def receive(self, connection):
        while True:
            audio = await self.audio.get()
            interrupted = audio[0] != 0
            user_text, assistant_text = next(self.transcripts) if self.transcripts is not None else (
                "Explain Section 302 of the IPC.", "Earlier voice answer.",
            )
            yield types.LiveServerMessage(server_content=types.LiveServerContent(
                input_transcription=types.Transcription(text=user_text, finished=True),
                output_transcription=types.Transcription(text=assistant_text, finished=not interrupted),
                model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
                    mime_type="audio/pcm;rate=24000", data=b"\0\0",
                ))]),
                turn_complete=not interrupted,
            ))
            if interrupted:
                yield types.LiveServerMessage(server_content=types.LiveServerContent(
                    interrupted=True, turn_complete=True,
                ))


@pytest.fixture
def voice(hc, monkeypatch):
    monkeypatch.setenv("ENABLE_VOICE_CHAT", "true")
    monkeypatch.setenv("VOICE_ENABLE_REAL_READ_TOOLS", "false")
    monkeypatch.setenv("GEMINI_API_KEY", "unit-test-key")
    monkeypatch.setenv("CHATBOT_CORS_ORIGINS", ORIGIN)
    monkeypatch.setenv("COOKIE_AUTH_ENABLED", "true")
    from backend.config import get_settings as chatbot_settings

    chatbot_settings.cache_clear()
    get_settings.cache_clear()
    instances = []

    def service(settings):
        result = FakeLive(settings)
        instances.append(result)
        return result

    monkeypatch.setattr(routes, "GeminiLiveService", service)
    yield hc, instances
    get_settings.cache_clear()
    chatbot_settings.cache_clear()


def receive_until(socket, kind):
    for _ in range(32):
        event = socket.receive()
        assert event["type"] == "websocket.send", event
        if event.get("text") is None:
            continue
        import json
        data = json.loads(event["text"])
        assert data["type"] != "error", data
        if data["type"] == kind:
            return data
    pytest.fail(f"Did not receive {kind}")


def test_http_routes(voice):
    client, instances = voice
    assert client.get(BASE + "/health").json()["enabled"] is True
    assert client.get(BASE + "/demo").status_code == 401
    assert client.get(BASE + "/demo", headers=client.alice).status_code == 200
    assert client.get(BASE + "/assets/audio-capture-worklet.js").status_code == 200
    status = client.get(BASE + "/config/status", headers=client.alice).json()
    assert status["configured"] and "unit-test-key" not in str(status)
    assert not status["production_writes"] and not status["real_read_tools"]
    assert not instances


@pytest.mark.parametrize("credential", ["missing", "invalid", "expired", "revoked", "inactive"])
def test_rejects_before_provider(voice, mongo, credential):
    client, instances = voice
    headers = {
        "missing": {}, "invalid": {"Authorization": "Bearer invalid"},
        "expired": auth(client.users["alice"], exp_delta=-3600),
        "revoked": auth(client.users["alice"], tokenVersion=2),
        "inactive": client.alice,
    }[credential]
    if credential == "inactive":
        mongo.users.update_one({"_id": client.users["alice"]}, {"$set": {"status": "INACTIVE"}})
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(LIVE, headers=headers):
            pytest.fail("Unauthorized WebSocket accepted")
    assert not instances and mongo.conversations.count_documents({}) == 0


def test_cookie_origin_and_csrf(voice):
    client, instances = voice
    headers = {"Cookie": f"accessToken={make_token(client.users['alice'])}; csrf-token=voice-csrf-proof"}
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(LIVE, headers={**headers, "Origin": "https://other.test"}):
            pytest.fail("Cross-origin WebSocket accepted")
    with client.websocket_connect(LIVE, headers={**headers, "Origin": ORIGIN}) as socket:
        socket.send_json({"type": "session.start"})
        assert socket.receive_json()["code"] == "csrf_invalid"
    assert not instances
    with client.websocket_connect(LIVE, headers={**headers, "Origin": ORIGIN}) as socket:
        socket.send_json({"type": "session.start", "csrf_token": "voice-csrf-proof"})
        assert receive_until(socket, "session.started")["conversation_id"]
        socket.send_json({"type": "session.end"})


def test_conversation_validation_and_isolation(voice, mongo):
    client, instances = voice
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start"})
        cid = receive_until(socket, "session.started")["conversation_id"]
        with client.websocket_connect(LIVE, headers=client.bob) as second:
            second.send_json({"type": "session.start"})
            other = receive_until(second, "session.started")["conversation_id"]
            assert cid != other and len(client.app.state.voice_sessions.sessions) == 2
        socket.send_json({"type": "session.end"})
    for invalid in (cid, "", "malformed", str(ObjectId())):
        with client.websocket_connect(LIVE, headers=client.bob) as socket:
            socket.send_json({"type": "session.start", "conversation_id": invalid})
            assert socket.receive_json()["code"] == "conversation_not_found"
    assert client.delete("/python/chat/conversations/" + cid, headers=client.alice).status_code == 200
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start", "conversation_id": cid})
        assert socket.receive_json()["code"] == "conversation_not_found"
    assert len(instances) == 2 and mongo.conversations.count_documents({}) == 2
    assert not client.app.state.voice_sessions.sessions


@pytest.mark.parametrize("language", ["bho", "bn"])
def test_switched_transcripts_share_one_voice_session(voice, mongo, language):
    client, instances = voice
    turns = {
        "bho": ("एफआईआर 42/2025 के बारे में भोजपुरी में बताईं।", "एफआईआर नंबर 42/2025 बा।"),
        "bn": ("এবার বাংলায় বলুন।", "এফআইআর নম্বর 42/2025।"),
    }
    other_language = "bn" if language == "bho" else "bho"
    expected = [turns[language], turns[other_language]]
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start", "language": language})
        cid = receive_until(socket, "session.started")["conversation_id"]
        assert instances[0].language == language
        instances[0].transcripts = iter(expected)
        for sequence in (1, 3):
            socket.send_bytes(bytes(640))
            assert receive_until(socket, "history.saved")["sequence_number"] == sequence
            assert receive_until(socket, "history.saved")["sequence_number"] == sequence + 1
        socket.send_json({"type": "session.end"})

    assert len(instances) == 1
    rows = list(mongo.messages.find({"source": "voice"}).sort("sequence_number", 1))
    assert [m["role"] for m in rows] == ["user", "assistant"] * 2
    assert [m["content"] for m in rows] == [line for turn in expected for line in turn]
    assert mongo.conversations.find_one({"_id": ObjectId(cid)})["message_count"] == 4


def test_text_voice_and_text_share_history(voice, mongo):
    client, instances = voice
    first = client.post("/python/chat", headers=client.alice, json={"query": "Explain Section 420 of the IPC."})
    assert first.status_code == 200, first.json()
    cid = first.json()["conversation_id"]
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start", "conversation_id": cid})
        assert receive_until(socket, "session.started")["conversation_id"] == cid
        assert [turn["role"] for turn in instances[0].context["messages"]] == ["user", "assistant"]
        socket.send_bytes(bytes(640))
        assert receive_until(socket, "history.saved")["sequence_number"] == 3
        assert receive_until(socket, "history.saved")["sequence_number"] == 4
        socket.send_json({"type": "session.end"})
    rows = list(mongo.messages.find({"source": "voice"}).sort("sequence_number", 1))
    assert [m["role"] for m in rows] == ["user", "assistant"]
    assert len({m["request_id"] for m in rows}) == 1
    doc = mongo.conversations.find_one({"_id": ObjectId(cid)})
    assert doc["message_count"] == 4 and doc["next_sequence"] == 5 and doc["last_message_at"]
    history = client.get(f"/python/chat/conversations/{cid}/messages?format=raw", headers=client.alice)
    assert history.status_code == 200
    assert "Earlier voice answer." in history.text
    response = client.post("/python/chat", headers=client.alice, json={
        "query": "What is its punishment under the IPC?", "conversation_id": cid,
    })
    assert response.status_code == 200, response.json()
    assert "Explain Section 302 of the IPC." in str(FakeRag.last["scenario"])


def test_interruption_and_invalid_audio(voice, mongo):
    client, _ = voice
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start"})
        receive_until(socket, "session.started")
        socket.send_bytes(b"\1" + bytes(639))
        receive_until(socket, "assistant.interrupted")
        assert receive_until(socket, "history.saved")["role"] == "user"
        assert receive_until(socket, "history.saved")["role"] == "assistant"
        socket.send_bytes(bytes(639))
        assert socket.receive_json()["code"] == "INVALID_AUDIO"
    assert mongo.messages.find_one({"role": "assistant"})["status"] == "cancelled"
    assert mongo.conversations.find_one()["message_count"] == 1


def test_provider_failure_releases_capacity(voice, monkeypatch):
    client, _ = voice

    def unavailable(settings):
        provider = FakeLive(settings)
        provider.failure = routes.VoiceError("GEMINI_MODEL", "Unavailable test model")
        return provider

    monkeypatch.setattr(routes, "GeminiLiveService", unavailable)
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start"})
        assert socket.receive_json()["code"] == "GEMINI_MODEL"
    assert not client.app.state.voice_sessions.sessions


def test_real_tools_revalidate_and_scope_data(voice, mongo, monkeypatch):
    client, _ = voice
    from backend.auth import AuthenticatedUser
    from backend.voice import real_tools, transcript_service
    from backend.voice.settings import Settings
    from backend.voice.session_manager import VoiceSession
    from backend.voice.tool_executor import ToolExecutor

    user = AuthenticatedUser(str(client.users["alice"]), "bihar", "br")
    cid = str(transcript_service.open_conversation(user, None)["_id"])
    owned = str(mongo.cases.insert_one({"tenantId": "br", "createdById": user.user_id, "status": "OPEN"}).inserted_id)
    other = str(mongo.cases.insert_one({"tenantId": "br", "createdById": str(client.users["bob"]), "status": "CLOSED"}).inserted_id)
    latest_id = str(ObjectId())
    calls = []

    async def read(base_url, path, token, params=None):
        calls.append((path, params))
        return {"success": True, "case_id": owned, "diaries": [{"diary_id": str(ObjectId())}, {
            "diary_id": latest_id, "status": "OPEN", "download_url": "must-not-cross-provider",
        }]}

    monkeypatch.setattr(real_tools.api_client, "read", read)
    token = make_token(client.users["alice"], tokenVersion=3)
    gateway = real_tools.RealReads(Settings(), token, user.user_id, cid)
    executor = ToolExecutor(VoiceSession("auto"), False, real=gateway)

    async def run():
        assert (await executor.execute("1", "get_case_status", {"case_id": owned}))["status"] == "OPEN"
        assert (await executor.execute("2", "get_latest_diary", {"case_id": other}))["code"] == "RESOURCE_NOT_FOUND"
        assert not calls
        diary = await executor.execute("3", "get_latest_diary", {"case_id": owned})
        assert diary["diary"] == {"diary_id": latest_id, "status": "OPEN"}
        assert calls == [(f"/python/api/case/{owned}/diaries", None)]
        assert (await executor.execute("4", "get_conversation_history", {"conversation_id": other}))["code"] == "RESOURCE_NOT_FOUND"
        assert (await executor.execute("5", "lock_diary", {"case_id": owned}))["code"] == "WRITE_DISABLED"
        mongo.users.update_one({"_id": client.users["alice"]}, {"$set": {"tokenVersion": 4}})
        assert (await executor.execute("3", "get_latest_diary", {"case_id": owned}))["code"] == "TOKEN_REVOKED"
        assert len(calls) == 1

    asyncio.run(run())


def test_history_retries_and_start_retries_are_idempotent(voice, mongo):
    client, _ = voice
    from backend.auth import AuthenticatedUser
    from backend.voice import transcript_service

    user = AuthenticatedUser(str(client.users["alice"]), "bihar", "br")
    conversation_ids = []
    for _ in range(2):
        with client.websocket_connect(LIVE, headers=client.alice) as socket:
            socket.send_json({"type": "session.start", "request_id": "client-reconnect-123"})
            conversation_ids.append(receive_until(socket, "session.started")["conversation_id"])
            socket.send_json({"type": "session.end"})
    assert len(set(conversation_ids)) == 1
    cid = conversation_ids[0]
    item = {"type": "transcript.user", "text": "Explain Section 420 of the IPC."}
    assert transcript_service.persist(user, cid, "voice/stable/1", item) == 1
    assert transcript_service.persist(user, cid, "voice/stable/1", item) == 1
    assert mongo.messages.count_documents({}) == 1
    doc = mongo.conversations.find_one({"_id": ObjectId(cid)})
    assert doc["message_count"] == 1 and doc["next_sequence"] == 3
    assert doc["title_source"] == "auto" and doc["title"] != "New Chat"


def test_gemini_resumes_without_reinserting_turn(voice, monkeypatch, mongo):
    client, _ = voice
    connections = []

    class RotatingLive(FakeLive):
        @asynccontextmanager
        async def connect(self, language, handle, *, context=None):
            connections.append((handle, context))
            yield self

        async def receive(self, connection):
            if len(connections) == 1:
                async for message in super().receive(connection):
                    yield message
                    yield types.LiveServerMessage(session_resumption_update=types.LiveServerSessionResumptionUpdate(
                        resumable=True, new_handle="mock-handle",
                    ))
                    yield types.LiveServerMessage(go_away=types.LiveServerGoAway())
                    return
            yield types.LiveServerMessage(server_content=types.LiveServerContent(
                input_transcription=types.Transcription(text="Explain Section 302 of the IPC.", finished=True),
                output_transcription=types.Transcription(text="Earlier voice answer.", finished=True),
                turn_complete=True,
            ))
            async for message in super().receive(connection):
                yield message

    monkeypatch.setattr(routes, "GeminiLiveService", RotatingLive)
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start"})
        receive_until(socket, "session.started")
        socket.send_bytes(bytes(640))
        receive_until(socket, "history.saved")
        receive_until(socket, "history.saved")
        assert receive_until(socket, "session.recovered")["resumed"] is True
        socket.send_json({"type": "session.end"})
    assert connections == [(None, None), ("mock-handle", None)]
    assert mongo.messages.count_documents({}) == 2
