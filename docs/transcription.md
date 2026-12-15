# Stateless Flutter dictation

The existing chatbot serves /python/chat/voice/transcribe on its usual host and port.
Requires Python 3.11+ and the existing requirements. No database migration or new service.

## Backend environment

| Name | Default | Meaning |
| --- | --- | --- |
| GEMINI_TRANSCRIBE_ENABLED | false | Enable with true, yes or 1 |
| GEMINI_TRANSCRIBE_MODEL | models/gemini-3.5-transcribe-live | Backend model resource |
| GEMINI_TRANSCRIBE_FINALIZATION_TIMEOUT_SECONDS | 2 | Positive decimal seconds, maximum 20 |

Use the existing GEMINI_API_KEY secret (first nonempty comma-separated key).
Google lists [3.5 Live](https://aistudio.google.com/docs/models/gemini-3.5-transcribe)
and documents [Live 1](https://aistudio.google.com/docs/models/gemini-transcribe-live-1)
as a compatible successor. Confirm access in the deployment project before rollout.
The [Live transcription guide](https://aistudio.google.com/docs/live-api/live-transcribe)
covers the TEXT setup, BCP-47 hints, VERBATIM segments and automatic activity detection.
The [wire reference](https://aistudio.google.com/api-reference/live) describes audioStreamEnd.

## WebSocketTranscriptionService

Remove Gemini URL, model, SDK setup and API key from Flutter. Rotate any previously
distributed key in coordination with all services sharing it. Native Dart can use
WebSocket.connect with headers. Browser WebSockets cannot set Authorization.

1. Upgrade to wss://HOST/python/chat/voice/transcribe with Authorization: Bearer <ACCESS_TOKEN>.
   Disabled, invalid credentials, auth timeout (5 seconds), duplicate user or full
   capacity deny the upgrade (normally HTTP 403). No cookie or query authentication.
2. Within 10 seconds send a text frame {"type":"session.start","language":"hi"}.
   Language is optional. hi and en bias toward hi-IN and en-IN. auto (default)
   enables detection. No other fields. JSON controls are limited to 512 characters.
3. Wait for {"type":"session.started"} after Gemini setupComplete. Allow 10 seconds
   each for connection and setup. Then send binary Uint8List frames, signed little-endian
   PCM16 mono 16000 Hz without a container, base64 or JSON. Prefer 3200 bytes
   every 100 ms. Use even sizes 1280 through 16000 bytes. Zero-pad a short final
   PCM buffer to 1280 bytes. Empty frames are ignored but count toward rate limits.
4. Replace the current preview on {"type":"transcript.interim","text":"..."}.
   On {"type":"transcript.final","text":"..."} append the segment exactly once
   to committed text and clear the preview. Multiple finals are possible.
5. Stop the microphone, drain its last bytes and send {"type":"audio.stream_end"}
   once. Send nothing else. Keep listening through the full finalization window.
   {"type":"session.completed"} confirms local completion. The server closes.
6. Any {"type":"error","code":"transcription_incomplete","message":"Final transcript timed out."}
   is terminal. Keep received finals and mark the result incomplete for review.
   Treat a disconnect without completion the same way. Reconnect for a new recording.
   Use code for logic. Messages are informational.

| Error code | Meaning |
| --- | --- |
| invalid_start | Wrong start fields or language |
| invalid_message | Invalid control or unexpected message |
| invalid_sequence | Data before ready or after stop |
| invalid_audio | Invalid frame length |
| rate_limit | Over 40 frames or 48000 bytes in a one-second window |
| overloaded | Audio queue full |
| unavailable | Missing key or invalid configuration |
| timeout | Start, setup, idle, write or session deadline |
| upstream_error | Provider error, unexpected close or processing failure |
| transcription_incomplete | Unresolved audio or interim at finalization deadline |

Gemini supplies segment finals without a separate end acknowledgement or exact
audio coverage. The proxy waits the entire window for additional finals. It
flags audio sent since the last final, or an outstanding preview, as incomplete.
Silence can cause a conservative warning. A delayed earlier final can be mistaken
for coverage of later audio. No guarantee is possible for words arriving after
the deadline. PCM metadata cannot be inferred reliably from raw bytes.

## Test locally

From the project root in PowerShell, with existing development JWT/account settings
and GEMINI_API_KEY configured on the backend, use the usual port (example 8000).

~~~powershell
.venv\Scripts\python.exe -m pytest tests/test_transcription.py -q
.venv\Scripts\python.exe -m pytest -q
$env:GEMINI_TRANSCRIBE_ENABLED = 'true'
.venv\Scripts\python.exe -m uvicorn api:app --host 127.0.0.1 --port 8000
~~~

Tests use a simulated Gemini connection and mock account database. For a live
check use ws://127.0.0.1:8000/python/chat/voice/transcribe locally with a valid
development account. Speak a non-sensitive phrase, pause, speak again and stop
immediately. Check both segments, including the last word. Repeat with hi, en
and auto. Check rejection with an expired token and reconnect after disconnect.

## Production

Deploy with the flag off. Use the existing secret store, TLS endpoint and
WebSocket upgrade forwarding including Authorization. Keep protocol ping/pong
enabled and allow sufficient proxy idle time (at least 60 seconds). Disable
frame tracing, request header capture and upstream query-string logging in
servers, gateways and APM. Apply per-route connection and upgrade limits at the
edge. Cap message sizes there where supported, since ASGI receives assembled
messages. Enable on a canary, restart workers, smoke-test with the project key
and verify existing live voice and chat. Monitor aggregate errors, memory,
latency and shared Gemini quota. Roll back by disabling the flag and restarting.

Each worker admits 16 connections including authentication, one active session
per account per worker. Limits are local, so multiply by worker/replica count.
The session budget after start is 570 seconds including setup and flush. Stop
well before that limit. Client inactivity is limited to 30 seconds. The PCM
queue holds 16 frames and the Gemini receive queue has an 8-frame high-water
mark. Writes have 3-second client and 5-second provider deadlines.

Only existing JWT account verification reads MongoDB. No local audio, transcript,
session or conversation writes occur. Gemini receives microphone data. Review
provider data handling for the deployment before sending sensitive material.
The event loop, auth thread pool, database reads, bandwidth and provider quota
are shared with other endpoints.
