"""Exercise the authenticated IGWA voice WebSocket with a microphone and speaker."""

import argparse
import asyncio
from contextlib import ExitStack, suppress
from getpass import GetPassWarning, getpass
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import json
import os
import re
from pathlib import Path
from queue import Empty, Full, Queue
import sys
from threading import Lock, Thread
from urllib.parse import quote, urlsplit
from uuid import UUID
import warnings

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

CHATBOT_URL = os.getenv("IGWA_CHATBOT_BASE_URL", "http://127.0.0.1:8020").rstrip("/")
OCR_URL = os.getenv("IGWA_OCR_BASE_URL", "http://127.0.0.1:8030").rstrip("/")
URL = "ws" + CHATBOT_URL.removeprefix("http") + "/python/chat/voice/live"
INPUT_RATE = 16000
OUTPUT_RATE = 24000
CHUNK_MS = 20
INPUT_SAMPLES = INPUT_RATE * CHUNK_MS // 1000
OUTPUT_SAMPLES = OUTPUT_RATE * CHUNK_MS // 1000
PLAYBACK_LIMIT = OUTPUT_RATE * 2 * 2  # Two seconds of PCM16.
SILENCE = bytes(OUTPUT_SAMPLES * 2)


class ClientError(Exception):
    pass


class Audio:
    def __init__(self):
        self.microphone = Queue(maxsize=8)
        self.playback = bytearray()
        self.playback_lock = Lock()

    def capture(self, data, frames, time_info, status):
        if frames != INPUT_SAMPLES:
            return
        frame = bytes(data)
        try:
            self.microphone.put_nowait(frame)
        except Full:
            with suppress(Empty):
                self.microphone.get_nowait()
            self.microphone.put_nowait(frame)

    def render(self, output, frames, time_info, status):
        size = frames * 2
        with self.playback_lock:
            count = min(size, len(self.playback))
            block = bytes(self.playback[:count])
            del self.playback[:count]
        output[:] = block + SILENCE[:size - count]

    def enqueue(self, pcm):
        with self.playback_lock:
            overflow = len(self.playback) + len(pcm) - PLAYBACK_LIMIT
            if overflow > 0:
                del self.playback[:overflow]
            self.playback.extend(pcm[-PLAYBACK_LIMIT:])

    def interrupt(self, speaker):
        with self.playback_lock:
            self.playback.clear()
        # Abort discards audio already handed to PortAudio. Stop would drain it.
        speaker.abort()
        speaker.start()


def control(message):
    try:
        event = json.loads(message)
    except (ValueError, TypeError) as exc:
        raise ClientError("The server sent an invalid voice event.") from exc
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise ClientError("The server sent an invalid voice event.")
    return event


def server_error(event):
    return f"{event.get('code', 'ERROR')} — {event.get('message', 'Voice server error.')}"


def debug_event(enabled, event, **fields):
    if enabled:
        print("[debug]", json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


async def initialize(ws, conversation_id, language, *, fir_upload_expected=False, timeout=45):
    await ws.send(json.dumps({
        "type": "session.start",
        "conversation_id": conversation_id,
        "language": language,
        "fir_upload_expected": fir_upload_expected,
    }))
    try:
        async with asyncio.timeout(timeout):
            while True:
                event = control(await ws.recv())
                if event["type"] == "error":
                    raise ClientError(server_error(event))
                if event["type"] == "session.started":
                    return event
    except TimeoutError as exc:
        raise ClientError(f"The socket opened, but session.start did not initialize within {timeout:g} seconds.") from exc


async def send_audio(ws, audio, microphone, speaker, ready):
    next_send = 0.0
    clock = asyncio.get_running_loop().time
    while True:
        if not microphone.active or not speaker.active:
            raise ClientError("The microphone or speaker stopped unexpectedly.")
        try:
            frame = audio.microphone.get_nowait()
        except Empty:
            await asyncio.sleep(0.005)
            continue
        if ready.is_set():
            # Limit catch-up bursts after a delayed WebSocket write or event-loop stall.
            if (delay := next_send - clock()) > 0:
                await asyncio.sleep(delay)
            if ready.is_set():
                await ws.send(frame)
                next_send = clock() + 1 / 60
        await asyncio.sleep(0)


async def receive_audio(ws, audio, speaker, ready, workflow_events=None, *, debug=False):
    async for message in ws:
        if isinstance(message, bytes):
            if len(message) % 2:
                raise ClientError("The server sent an incomplete PCM16 sample.")
            audio.enqueue(message)
            continue

        event = control(message)
        kind = event["type"]
        if kind in ("tool_started", "tool_completed"):
            debug_event(debug, kind, tool=event.get("tool"), ok=event.get("ok"), code=event.get("code"))
        elif kind in ("upload_completed", "ocr_processing", "ocr_completed"):
            fields = ("document_id", "status", "ready", "ocr_status", "page_count", "text_char_count", "metadata_status")
            debug_event(debug, kind, **{field: event[field] for field in fields if field in event})
            if kind == "ocr_completed":
                print(f"[Verified OCR] {event.get('document_id')} ? {event.get('status')}", flush=True)
        elif kind in ("assistant.interrupted", "assistant.reset"):
            audio.interrupt(speaker)
            if kind == "assistant.interrupted":
                print("[Assistant interrupted]", flush=True)
        elif kind == "session.reconnecting":
            ready.clear()
            print("[Voice backend reconnecting]", flush=True)
        elif kind == "session.recovered":
            ready.set()
            print("[Voice backend reconnected]", flush=True)
        elif kind in ("transcript.user", "transcript.assistant") and event.get("is_final") and not debug:
            role = "You" if kind == "transcript.user" else "Assistant"
            suffix = " [interrupted]" if event.get("interrupted") else ""
            print(f"{role}{suffix} — {event.get('text', '')}", flush=True)
        elif kind == "workflow.confirmation":
            operation = event.get("operation", "requested operation")
            print(f"[Tool requires confirmation for {operation}. Confirmation skipped.]", flush=True)
        elif workflow_events is not None and kind in ("upload_required", "confirmation_required"):
            if kind == "upload_required":
                debug_event(debug, kind, upload_kind=event.get("upload_kind"), path=event.get("path"))
            try:
                workflow_events.put_nowait(event)
            except asyncio.QueueFull:
                print("[Workflow queue busy]", file=sys.stderr)
        elif not debug and kind in ("case_selection_required", "diary_generated", "progress_added",
                                   "diary_locked", "workflow.result"):
            print("[Tool result]", json.dumps(event, ensure_ascii=False), flush=True)
        elif kind == "error":
            print(f"[Server error] {server_error(event)}", file=sys.stderr, flush=True)


async def end_session(ws):
    """Let the server flush transcripts and close the socket before checking history."""
    try:
        async with asyncio.timeout(20):
            await ws.send('{"type":"session.end"}')
            async for message in ws:
                if isinstance(message, str):
                    event = control(message)
                    if event["type"] == "error":
                        print(f"[Server error] {server_error(event)}", file=sys.stderr)

    except ConnectionClosed:
        return
    except TimeoutError:
        print("The server did not acknowledge shutdown by closing the socket.", file=sys.stderr)


def validate_service_url(value):
    url = urlsplit(value)
    if (not url.hostname or url.username or url.password or url.query or url.fragment or url.path
            or (url.scheme != "https" and not (
                url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1")
            ))):
        raise ClientError("Service URLs must be HTTPS or local loopback HTTP.")
    return url


async def approve(event):
    print(f"Review {event['operation']} ? {json.dumps(event['preview'], ensure_ascii=False)}", flush=True)
    loop = asyncio.get_running_loop()
    answer = loop.create_future()

    def publish(value):
        if not answer.done():
            answer.set_result(value)

    def prompt():
        try:
            value = input("Type APPROVE to submit this operation: ").strip() == "APPROVE"
        except (EOFError, OSError):
            value = False
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(publish, value)

    Thread(target=prompt, daemon=True).start()
    return await answer


async def run_workflow(ws, events, token, conversation_id, fir_pdf, confirm_writes, *, debug=False):
    while True:
        event = await events.get()
        if event["type"] == "confirmation_required":
            approved = confirm_writes and await approve(event)
            await ws.send(json.dumps({"type": "workflow.confirm" if approved else "workflow.cancel",
                                      "confirmation_id": event["confirmation_id"]}))
            continue
        if event.get("upload_kind") != "fir" or not fir_pdf:
            print("[No pending FIR PDF for this upload request.]", flush=True)
            continue
        if (event.get("conversation_id") != conversation_id or event.get("path") != "/python/ocr/upload"
                or event.get("method") != "POST" or event.get("file_field") != "file"):
            print("[Unexpected FIR upload request. No file was sent.]", file=sys.stderr)
            continue
        try:
            validate_service_url(OCR_URL)
            timeout = min(600, max(1, float(event.get("timeout_seconds", 180))))
            debug_event(debug, "upload_started", filename=fir_pdf.name, path="/python/ocr/upload")
            async with asyncio.timeout(timeout):
                async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
                    with fir_pdf.open("rb") as pdf:
                        response = await client.post(
                            OCR_URL + "/python/ocr/upload", headers={"Authorization": f"Bearer {token}"},
                            data={"conversation_id": conversation_id},
                            files={"file": (fir_pdf.name, pdf, "application/pdf")},
                        )
            debug_event(debug, "upload_http_response", status=response.status_code)
            if response.status_code == 409:
                fir_pdf = None
                await ws.send('{"type":"upload_failed","reason":"conversation_conflict"}')
                continue
            response.raise_for_status()
            result = response.json()
            if (not isinstance(result, dict) or result.get("success") is not True
                    or result.get("conversation_id") != conversation_id):
                raise ClientError("OCR did not confirm an upload in this conversation.")
            raw_id = result.get("document_id")
            if not isinstance(raw_id, str) or str(UUID(raw_id)) != raw_id.lower():
                raise ClientError("OCR returned an invalid document ID.")
            document_id = raw_id.lower()
            debug_event(debug, "upload_accepted", document_id=document_id)
            await ws.send(json.dumps({"type": "upload_completed", "document_id": document_id}))
            fir_pdf = None
        except (ClientError, httpx.HTTPError, OSError, TimeoutError, ValueError, KeyError, TypeError) as exc:
            debug_event(debug, "upload_failed", error_type=type(exc).__name__)
            print("[FIR upload failed. No OCR result was submitted to the voice server.]", file=sys.stderr)
            await ws.send('{"type":"upload_failed","reason":"upload_error"}')


async def stream(ws, sd, session, *, token="", fir_pdf=None, confirm_writes=False, auto_upload=False, debug=False):
    audio = Audio()
    sender = receiver = workflow = None
    with ExitStack() as devices:
        try:
            if (session.get("input_rate"), session.get("output_rate"), session.get("chunk_ms")) != (
                INPUT_RATE, OUTPUT_RATE, CHUNK_MS,
            ):
                raise ClientError("The server announced an unsupported audio format.")
            microphone = devices.enter_context(sd.RawInputStream(
                samplerate=INPUT_RATE, blocksize=INPUT_SAMPLES, channels=1,
                dtype="int16", latency="low", callback=audio.capture,
            ))
            speaker = devices.enter_context(sd.RawOutputStream(
                samplerate=OUTPUT_RATE, blocksize=OUTPUT_SAMPLES, channels=1,
                dtype="int16", latency="low", callback=audio.render,
            ))
            ready = asyncio.Event()
            ready.set()
            print("Microphone live. Wear headphones and keep the volume low to reduce echo. "
                  "Press Ctrl+C to end.", flush=True)
            if auto_upload:
                await ws.send('{"type":"fir.upload.request"}')
                debug_event(debug, "auto_upload_requested")
            sender = asyncio.create_task(send_audio(ws, audio, microphone, speaker, ready))
            tasks = [sender]
            workflow_events = asyncio.Queue(maxsize=4) if session.get("workflow_enabled") else None
            if workflow_events is not None:
                workflow = asyncio.create_task(run_workflow(
                    ws, workflow_events, token, session["conversation_id"], fir_pdf, confirm_writes, debug=debug,
                ))
                tasks.append(workflow)
            receiver = asyncio.create_task(receive_audio(ws, audio, speaker, ready, workflow_events, debug=debug))
            tasks.append(receiver)
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            print("The voice server closed the session.")
        finally:
            if sender is not None:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            if workflow is not None:
                workflow.cancel()
                await asyncio.gather(workflow, return_exceptions=True)
            # Release the audio devices before waiting for the server's history flush.
            if receiver is not None and not receiver.done():
                receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)
            try:
                devices.close()
            finally:
                await end_session(ws)


def verify_history(token, session):
    conversation_id = quote(session["conversation_id"], safe="")
    prefix = f"voice/{session['session_id']}/"
    path = f"/python/chat/conversations/{conversation_id}/messages?format=raw"
    base = validate_service_url(CHATBOT_URL)
    connection_type = HTTPSConnection if base.scheme == "https" else HTTPConnection
    connection = connection_type(base.hostname, base.port, timeout=10)
    try:
        connection.request("GET", path, headers={"Authorization": f"Bearer {token}"})
        response = connection.getresponse()
        if response.status != 200:
            print(f"History check failed with HTTP {response.status}.", file=sys.stderr)
            return
        messages = json.load(response)["data"]["messages"]
        matches = [
            row for row in messages
            if row.get("source") == "voice"
            and (row.get("request_id") or "").startswith(prefix)
            and row.get("status") in ("completed", "cancelled")
            and row.get("content", "").strip()
        ]
        if not matches:
            print("History API returned no finalized transcripts from this session on the latest page.")
            return
        counts = ", ".join(
            f"{sum(row.get('role') == role for row in matches)} {role}"
            for role in ("user", "assistant")
        )
        print(f"History API verified finalized voice transcripts on the latest page ({counts}).")
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"History check failed ({type(exc).__name__}).", file=sys.stderr)
    finally:
        connection.close()


async def main(token, conversation_id, language, sd, *, fir_pdf=None, confirm_writes=False,
               auto_upload=False, debug=False, open_timeout=15, session_timeout=45):
    session = None
    result = 0
    try:
        validate_service_url(CHATBOT_URL)
        if fir_pdf:
            debug_event(debug, "selected_pdf", filename=fir_pdf.name)
        async with connect(
            URL, additional_headers={"Authorization": f"Bearer {token}"},
            proxy=None, open_timeout=open_timeout, close_timeout=3, max_queue=16, max_size=2_100_000,
        ) as ws:
            try:
                session = await initialize(ws, conversation_id, language, fir_upload_expected=fir_pdf is not None,
                                           timeout=session_timeout)
            except asyncio.CancelledError:
                await end_session(ws)
                raise
            print(f"conversation_id = {session['conversation_id']}", flush=True)
            if session.get("mock_tools"):
                print("This backend session has mock tools enabled. Live records require real read tools.")
            if fir_pdf and not session.get("workflow_enabled"):
                raise ClientError("The voice server did not enable the FIR workflow.")
            if fir_pdf and not auto_upload:
                print("Ask IGWA to request the FIR upload. Spoken responses pause until OCR is verified.", flush=True)
            await stream(ws, sd, session, token=token, fir_pdf=fir_pdf, confirm_writes=confirm_writes,
                         auto_upload=auto_upload, debug=debug)
    except asyncio.CancelledError:
        print("Voice session ended.")
    except InvalidStatus as exc:
        status = exc.response.status_code
        try:
            body = json.loads(exc.response.body)
            code = body.get("code", "") if isinstance(body, dict) else ""
        except (ValueError, TypeError):
            code = ""
        reason = f" [{code}]" if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,50}", code) else ""
        print(f"WebSocket handshake rejected (HTTP {status}){reason}.", file=sys.stderr)
        result = 1
    except TimeoutError:
        print(f"WebSocket opening handshake timed out after {open_timeout:g} seconds.", file=sys.stderr)
        result = 1
    except ConnectionClosed as exc:
        code = exc.rcvd.code if exc.rcvd else 1006
        print(f"The voice server disconnected (WebSocket code {code}).", file=sys.stderr)
        result = 1
    except sd.PortAudioError as exc:
        print(f"Microphone or speaker error: {exc}", file=sys.stderr)
        result = 1
    except (ClientError, InvalidHandshake, OSError) as exc:
        print(f"Voice client error: {exc}", file=sys.stderr)
        result = 1
    finally:
        if session is not None:
            await asyncio.to_thread(verify_history, token, session)
    return result


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--conversation-id", help="Continue this conversation. Omit to start a new one.")
    parser.add_argument("--language", choices=("auto", "en", "hi", "hinglish", "bho", "bn"), default="auto")
    parser.add_argument("--fir-pdf", type=Path, help="Upload this PDF when IGWA requests an FIR.")
    parser.add_argument("--confirm-writes", action="store_true", help="Enable interactive write confirmations.")
    parser.add_argument("--debug", action="store_true", help="Log upload and tool diagnostics without transcript text.")
    parser.add_argument("--auto-upload", action="store_true", help="Request the supplied FIR upload when the session starts.")
    parser.add_argument("--open-timeout", type=float, default=15, help="WebSocket opening timeout in seconds.")
    parser.add_argument("--session-timeout", type=float, default=45, help="Wait for session.started in seconds.")
    args = parser.parse_args()
    if not all(0 < timeout <= 300 for timeout in (args.open_timeout, args.session_timeout)):
        parser.error("Timeouts must be between 0 and 300 seconds, excluding zero.")
    if args.auto_upload and not args.fir_pdf:
        parser.error("--auto-upload requires --fir-pdf.")
    if args.fir_pdf and (args.fir_pdf.suffix.lower() != ".pdf" or not args.fir_pdf.is_file()):
        parser.error("--fir-pdf must point to an existing PDF.")

    try:
        import sounddevice as sd
    except (ImportError, OSError) as exc:
        parser.exit(1, f"Could not load sounddevice/PortAudio: {exc}\n")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            token = getpass("IGWA JWT access token: ").strip()
        if not token:
            parser.error("An IGWA JWT access token is required.")
        conversation_id = (args.conversation_id or "").strip() or None
        return asyncio.run(main(token, conversation_id, args.language, sd, fir_pdf=args.fir_pdf,
                                confirm_writes=args.confirm_writes, auto_upload=args.auto_upload, debug=args.debug,
                                open_timeout=args.open_timeout, session_timeout=args.session_timeout))
    except GetPassWarning:
        parser.exit(1, "Hidden token entry is unavailable. Run this client in a terminal.\n")
    except (KeyboardInterrupt, EOFError):
        return 130


if __name__ == "__main__":
    sys.exit(cli())
