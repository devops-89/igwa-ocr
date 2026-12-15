import asyncio
import base64
import json
import threading
from contextlib import asynccontextmanager

import pytest
from starlette.websockets import WebSocketDisconnect

from backend.transcription import routes

PATH = "/python/chat/voice/transcribe"
START = {"type": "session.start", "language": "hi"}
END = {"type": "audio.stream_end"}
PCM = bytes(3200)


class Peer:
    def __init__(self):
        self.sent = []
        self.events = asyncio.Queue()
        self.closed = threading.Event()
        self.finals = ["one", " two"]
        self.setup = {"setupComplete": {}}

    async def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        if "setup" in msg:
            await self.events.put(self.setup)
        elif "audio" in msg["realtimeInput"]:
            await self.events.put({"serverContent": {"interimInputTranscription": {"text": "o"}}})
        else:
            for text in self.finals:
                await self.events.put({"serverContent": {"inputTranscription": {"text": text}}})

    async def recv(self):
        event = await self.events.get()
        if "inputTranscription" in event.get("serverContent", {}):
            await asyncio.sleep(.01)
        return json.dumps(event)


@pytest.fixture
def peer(monkeypatch):
    fake = Peer()

    @asynccontextmanager
    async def connect(url, **options):
        assert url == routes.URL + "?key=fake"
        assert options["logger"].disabled
        try:
            yield fake
        finally:
            fake.closed.set()

    monkeypatch.setattr(routes, "connect", connect)
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    monkeypatch.delenv("GEMINI_TRANSCRIBE_MODEL", raising=False)
    monkeypatch.setenv("GEMINI_TRANSCRIBE_ENABLED", "true")
    monkeypatch.setenv("GEMINI_TRANSCRIBE_FINALIZATION_TIMEOUT_SECONDS", ".15")
    return fake


def start(ws):
    ws.send_json(START)
    assert ws.receive_json() == {"type": "session.started"}


def test_flush(legacy_client, peer):
    with legacy_client.websocket_connect(PATH) as ws:
        start(ws)
        ws.send_bytes(b"")
        ws.send_bytes(PCM)
        assert ws.receive_json() == {"type": "transcript.interim", "text": "o"}
        ws.send_json(END)
        for text in peer.finals:
            assert ws.receive_json() == {"type": "transcript.final", "text": text}
        assert ws.receive_json() == {"type": "session.completed"}
    assert peer.sent == [
        {"setup": {"model": "models/gemini-3.5-transcribe-live",
                   "generationConfig": {"responseModalities": ["TEXT"]},
                   "inputAudioTranscription": {"languageCodes": ["hi-IN"], "mode": "VERBATIM"}}},
        {"realtimeInput": {"audio": {"mimeType": "audio/pcm;rate=16000",
                                     "data": base64.b64encode(PCM).decode()}}},
        {"realtimeInput": {"audioStreamEnd": True}},
    ]
    assert peer.closed.is_set()


def test_timeout(legacy_client, peer):
    peer.finals = []
    with legacy_client.websocket_connect(PATH) as ws:
        start(ws)
        ws.send_bytes(PCM)
        ws.send_json(END)
        assert ws.receive_json()["type"] == "transcript.interim"
        assert ws.receive_json()["code"] == "transcription_incomplete"
    assert peer.closed.is_set()


@pytest.mark.parametrize("header", [None, "Bearer invalid"])
def test_auth(client, peer, header):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(PATH, headers={"Authorization": header} if header else {}):
            pytest.fail()
    assert not peer.sent


def test_disabled(legacy_client, peer, monkeypatch):
    monkeypatch.delenv("GEMINI_TRANSCRIBE_ENABLED")
    with pytest.raises(WebSocketDisconnect):
        with legacy_client.websocket_connect(PATH):
            pytest.fail()
    assert not peer.sent


def test_disconnect(legacy_client, peer):
    with legacy_client.websocket_connect(PATH) as ws:
        start(ws)
        with pytest.raises(WebSocketDisconnect):
            with legacy_client.websocket_connect(PATH):
                pytest.fail()
        ws.close()
        assert peer.closed.wait(2)


def test_error(legacy_client, peer):
    peer.setup = {"error": {"message": "sensitive"}}
    with legacy_client.websocket_connect(PATH) as ws:
        ws.send_json(START)
        event = ws.receive_json()
        assert event["code"] == "upstream_error"
        assert "sensitive" not in str(event)


@pytest.mark.parametrize("length", [2, 1281, 16002])
def test_invalid_audio(legacy_client, peer, length):
    with legacy_client.websocket_connect(PATH) as ws:
        start(ws)
        ws.send_bytes(bytes(length))
        assert ws.receive_json()["code"] == "invalid_audio"


def test_no_client_config(legacy_client, peer):
    with legacy_client.websocket_connect(PATH) as ws:
        ws.send_json(dict(START, model="other"))
        assert ws.receive_json()["code"] == "invalid_start"
    assert not peer.sent


@pytest.mark.parametrize("frame,code", [(PCM, "overloaded"), (bytes(16000), "rate_limit")])
def test_ingress_limits(frame, code):
    class Flood:
        async def receive(self):
            return {"type": "websocket.receive", "bytes": frame}

    async def exercise():
        queue = asyncio.Queue(4)
        ready = asyncio.Event()
        ready.set()
        with pytest.raises(routes.Failure) as failure:
            await routes.read_client(Flood(), queue, ready)
        assert failure.value.event["code"] == code
        assert queue.qsize() <= 4

    asyncio.run(exercise())


def test_setup_timeout_cleanup(legacy_client, peer, monkeypatch):
    async def stall():
        await asyncio.Future()

    original = asyncio.timeout

    def short_timeout(seconds):
        return original(.2 if seconds == 10 else seconds)

    monkeypatch.setattr(peer, "recv", stall)
    monkeypatch.setattr(routes.asyncio, "timeout", short_timeout)
    with legacy_client.websocket_connect(PATH) as ws:
        ws.send_json(START)
        assert ws.receive_json()["code"] == "timeout"
    assert peer.closed.is_set()
