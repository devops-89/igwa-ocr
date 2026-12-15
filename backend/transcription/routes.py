"""One authenticated Flutter socket per ephemeral Gemini transcription stream."""

import asyncio
import base64
import json
import logging
import os
from contextlib import suppress
from urllib.parse import urlencode

from anyio.to_thread import run_sync
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect

from backend import auth

router = APIRouter()
URL = ("wss://generativelanguage.googleapis.com/ws/"
       "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")
LANGUAGES = {"auto": [], "hi": ["hi-IN"], "en": ["en-IN"]}
# Never let frame or handshake debug logs reach application log handlers.
_silent = logging.Logger("transcription.transport")
_silent.disabled = True
_slots = asyncio.Semaphore(16)
_active = set()


class Failure(Exception):
    def __init__(self, code, message):
        self.event = {"type": "error", "code": code, "message": message}


def control(frame):
    if isinstance(frame, str) and len(frame) <= 512:
        try:
            value = json.loads(frame)
            if isinstance(value, dict):
                return value
        except (ValueError, RecursionError):
            pass
    raise Failure("invalid_message", "Expected a JSON control message.")


async def receive(ws):
    message = await ws.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect()
    return message.get("bytes") if message.get("bytes") is not None else message["text"]


async def emit(ws, event):
    async with asyncio.timeout(3):
        await ws.send_json(event)


async def read_client(ws, queue, ready):
    loop = asyncio.get_running_loop()
    reset = loop.time() + 1
    count = size = 0
    ended = False
    while True:
        async with asyncio.timeout(30):
            frame = await receive(ws)
        if ended or not ready.is_set():
            raise Failure("invalid_sequence", "Wait for session.started and stop only once.")
        if loop.time() >= reset:
            reset = loop.time() + 1
            count = size = 0
        count += 1
        if isinstance(frame, bytes):
            size += len(frame)
            if count > 40 or size > 48000:
                raise Failure("rate_limit", "Send microphone audio at real-time speed.")
            if not frame:
                continue
            if len(frame) % 2 or not 1280 <= len(frame) <= 16000:
                raise Failure("invalid_audio", "Send 1280 to 16000 even bytes of PCM16.")
        else:
            if control(frame) != {"type": "audio.stream_end"}:
                raise Failure("invalid_message", "Expected audio.stream_end.")
            ended = True
            frame = None
        try:
            queue.put_nowait(frame)
        except asyncio.QueueFull:
            raise Failure("overloaded", "Audio queue is full.") from None


async def upstream_event(peer):
    event = json.loads(await peer.recv())
    if "error" in event or "goAway" in event:
        raise Failure("upstream_error", "Transcription provider ended the session.")
    return event


async def stream(ws, peer, queue, flush):
    sent = committed = 0
    interim = False

    async def forward():
        nonlocal sent
        while (chunk := await queue.get()) is not None:
            sent += 1
            audio = {"mimeType": "audio/pcm;rate=16000",
                     "data": base64.b64encode(chunk).decode("ascii")}
            async with asyncio.timeout(5):
                await peer.send(json.dumps({"realtimeInput": {"audio": audio}}))
        async with asyncio.timeout(5):
            await peer.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))
        # Finals are segment commits, not an acknowledgement of audioStreamEnd.
        await asyncio.sleep(flush)
        if interim or sent != committed:
            raise Failure("transcription_incomplete", "Final transcript timed out.")

    async def transcripts():
        nonlocal committed, interim
        while True:
            content = (await upstream_event(peer)).get("serverContent", {})
            for field, kind in (("interimInputTranscription", "interim"),
                                ("inputTranscription", "final")):
                text = content.get(field, {}).get("text")
                if isinstance(text, str) and text:
                    through = sent
                    interim = True
                    await emit(ws, {"type": "transcript." + kind, "text": text})
                    if kind == "final":
                        committed = through
                        interim = False

    await race(forward(), transcripts())


async def race(*operations):
    tasks = [asyncio.create_task(op) for op in operations]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def provider(ws, language, queue, ready):
    key = next((v.strip() for v in os.getenv("GEMINI_API_KEY", "").split(",") if v.strip()), "")
    model = os.getenv("GEMINI_TRANSCRIBE_MODEL", "models/gemini-3.5-transcribe-live").strip()
    flush = float(os.getenv("GEMINI_TRANSCRIBE_FINALIZATION_TIMEOUT_SECONDS", "2"))
    if not key or not model.startswith("models/") or not 0 < flush <= 20:
        raise Failure("unavailable", "Transcription is unavailable.")
    setup = {"model": model, "generationConfig": {"responseModalities": ["TEXT"]},
             "inputAudioTranscription": {"languageCodes": LANGUAGES[language], "mode": "VERBATIM"}}
    async with connect(URL + "?" + urlencode({"key": key}), logger=_silent,
                       open_timeout=10, close_timeout=1, ping_interval=20, ping_timeout=10,
                       max_size=262144, max_queue=8, compression=None) as peer:
        async with asyncio.timeout(10):
            await peer.send(json.dumps({"setup": setup}))
            if "setupComplete" not in await upstream_event(peer):
                raise Failure("upstream_error", "Transcription setup failed.")
        ready.set()
        await emit(ws, {"type": "session.started"})
        await stream(ws, peer, queue, flush)


async def session(ws):
    async with asyncio.timeout(10):
        start = control(await receive(ws))
    language = start.get("language", "auto")
    if (start.get("type") != "session.start" or start.keys() - {"type", "language"}
            or not isinstance(language, str) or language not in LANGUAGES):
        raise Failure("invalid_start", "Send session.start with hi, en or auto.")
    queue = asyncio.Queue(maxsize=16)
    ready = asyncio.Event()
    async with asyncio.timeout(570):
        await race(read_client(ws, queue, ready), provider(ws, language, queue, ready))


@router.websocket("/chat/voice/transcribe")
async def transcribe(ws: WebSocket):
    if os.getenv("GEMINI_TRANSCRIBE_ENABLED", "").lower() not in {"1", "true", "yes"} or _slots.locked():
        await ws.close(code=1008)
        return
    async with _slots:
        try:
            token, source = auth.extract_token(ws)
            if source != "bearer":
                raise ValueError
            async with asyncio.timeout(5):
                user = await run_sync(auth.verify_access_token, token, abandon_on_cancel=True)
        except Exception:
            await ws.close(code=1008)
            return
        if user.user_id in _active:
            await ws.close(code=1008)
            return
        _active.add(user.user_id)
        try:
            await ws.accept()
            try:
                await session(ws)
                event = {"type": "session.completed"}
            except WebSocketDisconnect:
                return
            except Failure as exc:
                event = exc.event
            except TimeoutError:
                event = Failure("timeout", "Transcription session timed out.").event
            except Exception:
                event = Failure("upstream_error", "Transcription could not continue.").event
            with suppress(Exception):
                await emit(ws, event)
        finally:
            _active.discard(user.user_id)
            with suppress(Exception):
                async with asyncio.timeout(1):
                    await ws.close()

