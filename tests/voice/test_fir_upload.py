"""Regression coverage for the terminal PDF client and verified OCR gating."""

import asyncio
import json
from threading import Event
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace

import httpx
import pytest
from bson import ObjectId
from google.genai import types

import test_voice_live as client_script
from backend.voice import routes, workflow
from backend.voice.session_manager import VoiceSession
from backend.voice.settings import Settings, get_settings
from tests.test_chat_history import auth, hc, mongo, users
from tests.voice.test_voice_routes import LIVE, receive_until, voice
from tests.voice.test_workflow import flow


@pytest.mark.parametrize("matching_conversation", [True, False, None])
def test_terminal_upload_posts_exact_pdf_and_checks_response(tmp_path, monkeypatch, capsys, matching_conversation):
    pdf = tmp_path / "approved.pdf"
    contents = b"%PDF-1.7\nsensitive fixture bytes"
    pdf.write_bytes(contents)
    token = "test-secret-token"
    cid = "test-conversation"
    doc = "a55ce045-74b6-4da2-b60d-c90ef25ed730"
    requests = []

    async def respond(request):
        requests.append(request.url.path)
        multipart = await request.aread()
        assert request.method == "POST" and request.url.path == "/python/ocr/upload"
        assert request.headers["Authorization"] == "Bearer " + token
        assert b'name="conversation_id"\r\n\r\n' + cid.encode() in multipart
        assert b'name="file"; filename="approved.pdf"' in multipart
        assert contents in multipart
        if matching_conversation is None:
            return httpx.Response(409)
        return httpx.Response(200, json={"success": True, "document_id": doc,
                                       "conversation_id": cid if matching_conversation else "unrelated"})

    make_client = httpx.AsyncClient
    monkeypatch.setattr(client_script.httpx, "AsyncClient", lambda **kwargs: make_client(
        transport=httpx.MockTransport(respond), **kwargs,
    ))

    async def verify():
        queue = asyncio.Queue()
        sent = asyncio.Queue()
        async def send(message):
            sent.put_nowait(json.loads(message))
        queue.put_nowait({"type": "upload_required", "path": "/python/ocr/upload", "method": "POST",
                          "file_field": "file", "upload_kind": "fir", "conversation_id": cid})
        task = asyncio.create_task(client_script.run_workflow(
            SimpleNamespace(send=send), queue, token, cid, pdf, False, debug=True,
        ))
        try:
            event = await asyncio.wait_for(sent.get(), 2)
            if matching_conversation is None:
                assert event == {"type": "upload_failed", "reason": "conversation_conflict"}
            elif matching_conversation:
                assert event == {"type": "upload_completed", "document_id": doc}
            else:
                assert event == {"type": "upload_failed", "reason": "upload_error"}
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(verify())
    output = capsys.readouterr().out
    assert requests == ["/python/ocr/upload"]
    assert "approved.pdf" in output and "upload_started" in output and ('"status": 409' if matching_conversation is None else '"status": 200') in output
    assert token not in output and "sensitive fixture" not in output


def test_auto_upload_uses_authenticated_socket_without_gemini_tool(voice, monkeypatch):
    client, _ = voice
    monkeypatch.setenv("VOICE_ENABLE_REAL_READ_TOOLS", "true")
    get_settings.cache_clear()
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start", "fir_upload_expected": True})
        cid = receive_until(socket, "session.started")["conversation_id"]
        socket.send_json({"type": "fir.upload.request"})
        event = receive_until(socket, "upload_required")
        assert event["conversation_id"] == cid and event["file_field"] == "file"
        socket.send_json({"type": "session.end"})


def test_newly_verified_fir_bypasses_stale_case_and_rejects_other_ids(flow):
    _, _, _, foreign_case, doc, foreign_doc, _, _, _, build = flow
    orchestrator, executor = build()
    orchestrator.session.case_id = foreign_case
    orchestrator.context["document_id"] = foreign_doc

    async def verify():
        orchestrator.awaiting_fir = True
        args = {"fields": ["fir_number"]}
        assert (await executor.execute("before", "get_fir_metadata", args))["code"] == "OCR_NOT_VERIFIED"
        assert (await orchestrator.uploaded(doc))["ok"]
        result = await executor.execute("verified", "get_fir_metadata", args)
        assert result["document_id"] == doc and result["metadata"]["fir_number"] == "42/2026"
        assert (await executor.execute("stale", "get_ocr_document", {
            "document_id": foreign_doc, "excerpt_query": "fixture",
        }))["code"] == "OCR_DOCUMENT_MISMATCH"

    asyncio.run(verify())


def test_conversation_audio_and_transcripts_continue_while_fir_is_unverified():
    settings = Settings(enable_real_read_tools=True)
    session = VoiceSession("auto", conversation_id="test")
    bridge = routes.Bridge(None, session, settings, None, "", "")
    bridge.orchestrator.awaiting_fir = True
    acknowledgement = types.LiveServerContent(
        output_transcription=types.Transcription(text="Select an FIR PDF to continue.", finished=True),
        model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
            data=b"\0\0", mime_type="audio/pcm;rate=24000",
        ))]),
    )
    bridge.server_content(acknowledgement)
    assert any(isinstance(item, bytes) for item in bridge.outbound.items)
    assert bridge.assistant_final["text"] == "Select an FIR PDF to continue."


def test_cancelled_native_call_is_removed_before_provider_write():
    async def run():
        delivery = asyncio.Queue()

        async def send_tools(connection, responses):
            delivery.put_nowait(responses)

        bridge = routes.Bridge(None, VoiceSession("auto"), Settings(), SimpleNamespace(send_tools=send_tools), "", "")
        results = asyncio.Queue()
        cancelled = set()
        async with bridge.provider_write_lock:
            sender = asyncio.create_task(bridge.send_results(None, results, cancelled))
            results.put_nowait([
                types.FunctionResponse(id="cancel-me", name="request_fir_upload", response={"ready": False}),
                types.FunctionResponse(id="another-call", name="get_current_time", response={"ok": True}),
            ])
            await asyncio.sleep(0)
            cancelled.add("cancel-me")
        try:
            assert [response.id for response in await asyncio.wait_for(delivery.get(), 1)] == ["another-call"]
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("language", ["auto", "bho", "bn"])
@pytest.mark.parametrize(("outcome", "code"), [
    ("conflict", "CONVERSATION_CONFLICT"), ("standalone", "CONVERSATION_CONFLICT"),
    ("ready", "READY"), ("bad_ocr", "OCR_FAILED"), ("http_failure", "UPLOAD_ERROR"),
    ("cancel_picker", "CANCELLED"), ("cancel_processing", "CANCELLED"),
    ("ocr_timeout", "OCR_TIMEOUT"), ("picker_timeout", "FIR_UPLOAD_TIMEOUT"),
])
def test_native_fir_upload_lifecycle(voice, monkeypatch, mongo, outcome, code, language):
    client, _ = voice
    monkeypatch.setenv("VOICE_ENABLE_REAL_READ_TOOLS", "true")
    if outcome == "ocr_timeout":
        monkeypatch.setenv("OCR_REQUEST_TIMEOUT", "0.2")
    get_settings.cache_clear()
    call_id = "native-fir-call"
    document_id = "a55ce045-74b6-4da2-b60d-c90ef25ed730"
    cid = None
    responses = []
    cues = []
    native_response_sent = Event()
    allow_metadata = Event()

    if outcome == "picker_timeout":
        request_upload = workflow.VoiceWorkflow.request_upload

        def expire_selection(self, **kwargs):
            result = request_upload(self, **kwargs)
            self.upload_deadline = routes.monotonic() + .05
            return result

        monkeypatch.setattr(workflow.VoiceWorkflow, "request_upload", expire_selection)

    async def request(method, base, path, bearer, **kwargs):
        assert method == "GET" and path in (
            f"/python/ocr/{document_id}", f"/python/ocr/{document_id}/metadata",
        )
        assert bearer == client.alice["Authorization"].split()[-1]
        if path.endswith("/metadata"):
            while not allow_metadata.is_set():
                await asyncio.sleep(.01)
        return {
            "success": True, "job_id": document_id, "document_id": document_id, "conversation_id": cid,
            "status": "failed" if outcome == "bad_ocr" else "completed",
            "metadata_status": "completed" if allow_metadata.is_set() or outcome == "bad_ocr" else "pending",
            "isFir": allow_metadata.is_set(), "metadata": {"fir_number": "fixture"},
            "ocr_data": {"pages": [{"page_number": 1}], "full_text": "fixture OCR"},
        }

    class Provider:
        def __init__(self, settings):
            self.events = asyncio.Queue()

        @asynccontextmanager
        async def connect(self, language, handle, *, context=None):
            yield self

        async def receive(self, connection):
            yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
                types.FunctionCall(id=call_id, name="request_fir_upload", args={}),
            ]))
            while True:
                yield await self.events.get()

        async def send_tools(self, connection, results):
            responses.extend(results)
            native_response_sent.set()

        async def send_control(self, connection, kind, value):
            if kind == "text":
                data = json.loads(value.removeprefix("IGWA application event: "))
                if data["event"] != "ocr_processing":
                    cues.append(data)
                    await self.reply("FIR outcome received.")

        async def send_audio(self, connection, data):
            if data[0]:
                await self.events.put(types.LiveServerMessage(server_content=types.LiveServerContent(
                    interrupted=True, turn_complete=True,
                )))
            await self.reply("Conversation continues.", user="Follow-up")

        async def reply(self, text, user=None):
            await self.events.put(types.LiveServerMessage(server_content=types.LiveServerContent(
                input_transcription=types.Transcription(text=user, finished=True) if user else None,
                output_transcription=types.Transcription(text=text, finished=True),
                model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
                    mime_type="audio/pcm;rate=24000", data=b"\0\0",
                ))]),
                turn_complete=True,
            )))

    def expect(socket, kind):
        while True:
            frame = socket.receive()
            assert frame["type"] == "websocket.send", frame
            if frame.get("text"):
                event = json.loads(frame["text"])
                if event["type"] == kind:
                    return event

    monkeypatch.setattr(routes, "GeminiLiveService", Provider)
    monkeypatch.setattr(workflow.api_client, "request", request)
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start", "language": language})
        started = expect(socket, "session.started")
        cid = started["conversation_id"]
        mongo.ocr_documents.insert_one({"tenantId": "br", "user_id": str(client.users["alice"]),
                                         "conversation_id": cid, "document_id": document_id})
        assert expect(socket, "upload_required")["conversation_id"] == cid
        assert native_response_sent.wait(2)
        assert [(item.id, item.name, item.response) for item in responses] == [
            (call_id, "request_fir_upload", {"ok": False, "code": "FIR_UPLOAD_REQUIRED",
                                            "upload_required": True, "ready": False}),
        ]
        chunk = bytes(started["input_rate"] * started["chunk_ms"] * 2 // 1000)
        socket.send_bytes(chunk)
        assert expect(socket, "transcript.assistant")["text"] == "Conversation continues."

        if outcome in ("ready", "bad_ocr", "ocr_timeout", "cancel_processing"):
            socket.send_json({"type": "upload_completed", "document_id": document_id})
            assert expect(socket, "upload_completed")["document_id"] == document_id
        if outcome in ("ready", "ocr_timeout", "cancel_processing"):
            assert expect(socket, "ocr_processing")["document_id"] == document_id
        if outcome == "ready":
            socket.send_bytes(b"\1" + chunk[1:])
            expect(socket, "assistant.interrupted")
            assert expect(socket, "transcript.assistant")["text"] == "Conversation continues."
            allow_metadata.set()
        if code == "CONVERSATION_CONFLICT":
            conflict = ({"type": "conversation_conflict"} if outcome == "standalone" else
                        {"type": "upload_failed", "reason": "conversation_conflict"})
            socket.send_json(conflict)
            socket.send_json(conflict)
        if outcome in ("cancel_picker", "cancel_processing", "http_failure"):
            socket.send_json({"type": "upload_failed",
                              "reason": "upload_error" if outcome == "http_failure" else "cancelled"})

        if outcome in ("ready", "bad_ocr"):
            event = expect(socket, "ocr_completed")
            assert event["status"] == code and event["ready"] == (outcome == "ready")
            stored = mongo.conversations.find_one({"_id": ObjectId(cid)})["voice_workflow"]
            assert (stored["document_id"], stored["ocr_status"]) == (document_id, code)
        else:
            assert expect(socket, "error")["code"] == code
        assert expect(socket, "transcript.assistant")["text"] == "FIR outcome received."
        assert len(responses) == len(cues) == 1
        assert cues[0].get("status", cues[0].get("code")) == code
        expect(socket, "assistant.audio_started")

        socket.send_bytes(chunk)
        assert expect(socket, "transcript.assistant")["text"] == "Conversation continues."
        assert len(cues) == 1
        socket.send_json({"type": "session.end"})
        while socket.receive()["type"] != "websocket.close":
            pass
    history = client.get(f"/python/chat/conversations/{cid}/messages?format=raw", headers=client.alice).json()
    assert any(message["content"] == "Conversation continues." for message in history["data"]["messages"])


def test_client_auto_upload_sends_control_before_audio(monkeypatch):
    sends = []

    async def send(message):
        sends.append(json.loads(message)["type"])

    async def receive(*args, **kwargs):
        pass

    monkeypatch.setattr(client_script, "receive_audio", receive)
    monkeypatch.setattr(client_script, "end_session", receive)
    device = SimpleNamespace(active=True)
    sd = SimpleNamespace(RawInputStream=lambda **kw: nullcontext(device),
                         RawOutputStream=lambda **kw: nullcontext(device))
    session = {"input_rate": 16000, "output_rate": 24000, "chunk_ms": 20,
               "conversation_id": "test", "workflow_enabled": True}
    asyncio.run(client_script.stream(SimpleNamespace(send=send), sd, session, auto_upload=True))
    assert sends == ["fir.upload.request"]
