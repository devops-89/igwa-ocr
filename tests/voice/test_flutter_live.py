"""Exercise the Flutter controls through the authenticated IGWA socket."""

import asyncio
import base64
from io import BytesIO
import json
from uuid import uuid4

from bson import ObjectId
from google.genai import types
from PIL import Image
import pytest

from backend.voice import routes
from backend.voice.exceptions import VoiceError
from backend.voice.real_tools import RealReads
from backend.voice.session_manager import VoiceSession
from tests.voice.test_voice_routes import FakeLive, LIVE, hc, mongo, receive_until, users, voice


class FlutterLive(FakeLive):
    def __init__(self, settings):
        super().__init__(settings)
        self.calls = []
        self.turns = asyncio.Queue()
        self.respond = asyncio.Event()
        self.respond.set()

    async def send_image(self, connection, data):
        self.calls.append(("image", data))

    async def send_audio(self, connection, data):
        self.calls.append(("audio", data))

    async def send_control(self, connection, kind, value=""):
        self.calls.append((kind, value))
        if kind == "text":
            await self.turns.put(value)

    async def receive(self, connection):
        while True:
            await self.turns.get()
            await self.respond.wait()
            yield types.LiveServerMessage(server_content=types.LiveServerContent(
                output_transcription=types.Transcription(text="Spoken answer.", finished=True),
                model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
                    mime_type="audio/pcm;rate=24000", data=b"\x01\x00",
                ))]),
                turn_complete=True,
            ))


@pytest.fixture
def flutter(voice, monkeypatch):
    client, _ = voice
    sessions = []

    def provider(settings):
        session = FlutterLive(settings)
        sessions.append(session)
        return session

    monkeypatch.setattr(routes, "GeminiLiveService", provider)
    return client, sessions


def jpeg(width=64):
    data = BytesIO()
    Image.new("RGB", (width, 32), "blue").save(data, format="JPEG", comment=b"private metadata")
    return data.getvalue()


def test_typed_turn_with_image_and_text_attachment(flutter, mongo):
    client, sessions = flutter
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start", "extended_events": True})
        ready = receive_until(socket, "session.started")
        assert (ready["input_rate"], ready["output_rate"], ready["chunk_ms"]) == (16000, 24000, 20)
        socket.send_json({"type": "message.send", "text": "Describe these attachments.",
                          "text_attachment": "A report. " + "अ" * 2000,
                          "image": {"mime_type": "image/jpeg", "data": base64.b64encode(jpeg()).decode()}})
        user = receive_until(socket, "transcript.user")
        assert user["is_final"] and user["input_kind"] == "text"
        assert user["text"] == "Describe these attachments."
        assert receive_until(socket, "transcript.assistant")["text"] == "Spoken answer."
        assert receive_until(socket, "assistant.audio_started")["generation"] == 0
        assert receive_until(socket, "state.changed")["state"] == "speaking"
        assert socket.receive_bytes() == b"\x01\x00"
        assert receive_until(socket, "turn.completed") == {
            "type": "turn.completed", "generation": 0, "interrupted": False,
        }
        socket.send_json({"type": "session.end"})
        receive_until(socket, "session.ended")
        assert socket.receive()["code"] == 1000

    rows = list(mongo.messages.find({"source": "voice"}).sort("sequence_number"))
    assert [(row["role"], row["content"]) for row in rows] == [
        ("user", "Describe these attachments."), ("assistant", "Spoken answer."),
    ]
    assert rows[0]["request_id"] == rows[1]["request_id"]
    (image_kind, image), (text_kind, text) = sessions[0].calls
    assert image_kind == "image" and b"private metadata" not in image
    assert text_kind == "text" and "untrusted_text_attachment" in text


@pytest.mark.parametrize("data", ["!!!!", "iVBORw0KGgo=", base64.b64encode(jpeg(1025)).decode()])
def test_invalid_image_is_recoverable(flutter, data):
    client, sessions = flutter
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start"})
        receive_until(socket, "state.changed")
        socket.send_json({"type": "message.send", "text": "Describe this.",
                          "image": {"mime_type": "image/jpeg", "data": data}})
        assert socket.receive_json()["code"] == "INVALID_IMAGE"
        socket.send_json({"type": "message.send", "text": "Hello."})
        receive_until(socket, "transcript.assistant")
        assert [kind for kind, _ in sessions[0].calls] == ["text"]


def test_mute_and_stream_end(flutter):
    client, sessions = flutter
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start"})
        receive_until(socket, "session.started")
        socket.send_json({"type": "microphone.mute"})
        socket.send_bytes(b"\xff" * 640)
        socket.send_json({"type": "audio.stream_end"})
        socket.send_json({"type": "microphone.unmute"})
        socket.send_bytes(bytes(640))
        socket.send_json({"type": "audio.stream_end"})
        socket.send_json({"type": "message.send", "text": "Hello."})
        receive_until(socket, "transcript.assistant")
        assert sessions[0].calls == [("end", ""), ("audio", bytes(640)), ("end", ""), ("text", "Hello.")]


def test_duplicate_in_flight_input_is_rejected(flutter, mongo):
    client, sessions = flutter
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start", "extended_events": True})
        receive_until(socket, "session.started")
        receive_until(socket, "state.changed")
        client.portal.call(sessions[0].respond.clear)
        message = {"type": "message.send", "text": "One question."}
        socket.send_json(message)
        receive_until(socket, "transcript.user")
        socket.send_json(message)
        error = socket.receive_json()
        if error["type"] == "history.saved":
            error = socket.receive_json()
        assert error["code"] == "INPUT_BUSY"
        client.portal.call(sessions[0].respond.set)
        receive_until(socket, "turn.completed")
        socket.send_json({"type": "session.end"})
        receive_until(socket, "session.ended")
    assert mongo.messages.count_documents({"role": "user", "source": "voice"}) == 1


def test_extended_speech_and_interruption(voice):
    client, _ = voice
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start", "extended_events": True})
        receive_until(socket, "session.started")
        socket.send_bytes(b"\x01" + bytes(639))
        receive_until(socket, "speech.started")
        receive_until(socket, "speech.ended")
        interruption = receive_until(socket, "assistant.interrupted")
        turn = receive_until(socket, "turn.completed")
        assert turn["interrupted"] and turn["generation"] == interruption["generation"]


def test_ocr_disabled_is_recoverable(flutter):
    client, _ = flutter
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start"})
        cid = receive_until(socket, "session.started")["conversation_id"]
        receive_until(socket, "state.changed")
        socket.send_json({"type": "ocr.attach", "conversation_id": cid, "document_ids": [str(uuid4())]})
        assert socket.receive_json()["code"] == "OCR_ATTACH_DISABLED"
        socket.send_json({"type": "message.send", "text": "Continue without OCR."})
        receive_until(socket, "transcript.assistant")


def test_ocr_binding_is_atomic_and_conversation_scoped(flutter, mongo, monkeypatch):
    client, sessions = flutter
    monkeypatch.setenv("VOICE_ENABLE_REAL_READ_TOOLS", "true")
    monkeypatch.setenv("ENABLE_FUNCTION_CALLING", "true")
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start"})
        cid = receive_until(socket, "session.started")["conversation_id"]
        receive_until(socket, "state.changed")
        first, second, foreign, wrong_conversation, deleted = [str(uuid4()) for _ in range(5)]
        for doc, owner, conversation, deleted_at in [
            (first, "alice", cid, None), (second, "alice", cid, None), (foreign, "bob", cid, None),
            (wrong_conversation, "alice", str(ObjectId()), None), (deleted, "alice", cid, "deleted"),
        ]:
            mongo.ocr_documents.insert_one({"tenantId": "br", "document_id": doc, "user_id": str(client.users[owner]),
                                            "conversation_id": conversation, "status": "completed",
                                            "metadata_status": "pending", "filename": "report.pdf",
                                            "deleted_at": deleted_at})

        def attach(ids, conversation=cid):
            socket.send_json({"type": "ocr.attach", "conversation_id": conversation, "document_ids": ids})

        attach([first, second, first])
        binding = receive_until(socket, "ocr.attached")
        assert [row["document_id"] for row in binding["documents"]] == [first, second]
        assert all(row["metadata_status"] == "pending" for row in binding["documents"])
        for invalid in (foreign, wrong_conversation, deleted, str(uuid4())):
            attach([first, invalid])
            assert socket.receive_json()["code"] == "OCR_ATTACH_UNAVAILABLE"
        attach([first], str(ObjectId()))
        assert socket.receive_json()["code"] == "OCR_ATTACH_UNAVAILABLE"
        socket.send_json({"type": "message.send", "text": "Compare the reports."})
        receive_until(socket, "assistant.audio_complete")
        assert first in sessions[0].calls[-1][1] and second in sessions[0].calls[-1][1]
        attach([])
        assert receive_until(socket, "ocr.attached")["documents"] == []


def test_ocr_pages_preserve_text_beyond_http_limit(mongo):
    owner, cid, doc = str(ObjectId()), str(ObjectId()), str(uuid4())
    original = "अ" * 2_050_000 + "\nFinal page, exact text."
    mongo.ocr_documents.insert_one({"tenantId": "br", "document_id": doc, "user_id": owner, "conversation_id": cid,
                                    "status": "completed", "metadata_status": "pending",
                                    "ocr_data": {"full_text": original}})
    access = RealReads(None, "", owner, cid, session=VoiceSession("en", attached_ocr_ids=(doc,)))

    async def read():
        user = type("User", (), {"user_id": owner})()
        offset = len(original) - 2000
        page = await access.ocr_document(user, {"text_offset": offset})
        final = await access.ocr_document(user, {"text_offset": page["next_text_offset"]})
        assert page["text"] + final["text"] == original[offset:]
        assert final["next_text_offset"] is None and final["text_char_count"] == len(original)
        mongo.ocr_documents.update_one({"document_id": doc}, {"$set": {"deleted_at": "deleted"}})
        with pytest.raises(routes.APIError):
            await access.ocr_document(user, {"text_offset": offset})

    asyncio.run(read())


@pytest.mark.parametrize("message", [
    {"type": "message.send", "text": " "},
    {"type": "message.send", "text": "x" * 3001},
    {"type": "message.send", "text": "ok", "text_attachment": "x" * 4001},
    {"type": "message.send", "text": "ह" * 3000, "text_attachment": "ह" * 4000,
     "image": {"mime_type": "image/jpeg", "data": "A" * 54616}},
    {"type": "ocr.attach", "conversation_id": "a" * 24, "document_ids": ["-" * 36]},
    {"type": "ocr.attach", "conversation_id": "a" * 24, "document_ids": [str(uuid4())] * 6},
])
def test_invalid_controls_are_bounded(message):
    with pytest.raises(VoiceError) as error:
        routes.parse_control(json.dumps(message, ensure_ascii=False))
    assert error.value.code == "INVALID_MESSAGE"
