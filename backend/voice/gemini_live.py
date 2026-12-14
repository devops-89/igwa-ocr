import asyncio
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
import json
from typing import Literal
import logging

from google import genai
from google.genai import errors, types
from google.genai.live import AsyncSession
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from backend.voice.settings import ROOT, Settings
from backend.voice.function_tools import REGISTRY
from backend.voice.real_tools import READ_TOOLS
from backend.voice.workflow import WORKFLOW_TOOLS, WRITES
from backend.voice.exceptions import VoiceError
from backend.voice.logger import log

PROMPT = (ROOT / "prompts/system_prompt.txt").read_text(encoding="utf-8")
LANGUAGE_PREFERENCES = {
    "auto": "detect from the user's speech",
    "en": "English",
    "hi": "Hindi",
    "hinglish": "Hinglish",
    "bho": "Bhojpuri",
    "bn": "Bengali",
}
NETWORK_ERRORS = (ConnectionClosed, InvalidHandshake, OSError, TimeoutError, errors.APIError)


def provider_error(exc: Exception, session_id: str) -> VoiceError:
    code = getattr(exc, "code", None)
    if isinstance(exc, ConnectionClosed) and exc.rcvd:
        code = exc.rcvd.code
    # Provider details may contain request data. Use only for classification.
    detail = str(exc).lower()
    log("provider_connection_error", session_id, level=logging.WARNING, error_type=type(exc).__name__, provider_code=code)
    if code in (401, 403) or any(s in detail for s in ("api key", "api_key_invalid", "unauthenticated")):
        return VoiceError("GEMINI_CREDENTIALS", "Check the Gemini API key and model access.")
    if code == 429 or "quota" in detail or "rate limit" in detail:
        return VoiceError("GEMINI_QUOTA", "Gemini quota or rate limit reached. Check your project limits.")
    if code == 404 or "model is not supported" in detail:
        return VoiceError("GEMINI_MODEL", "Check the configured Live model and its availability.")
    if code in (400, 1008, 1003):
        return VoiceError("GEMINI_CONFIGURATION", "Gemini rejected the Live model or session configuration.")
    return VoiceError("GEMINI_CONNECTION_ERROR", "The Gemini Live connection was interrupted.", retryable=True)


class GeminiLiveService:
    def __init__(self, settings: Settings):
        self.settings = settings

    def configuration(self, language: str, handle: str | None, *, initial_history=False) -> types.LiveConnectConfig:
        s = self.settings
        preference = LANGUAGE_PREFERENCES.get(language, LANGUAGE_PREFERENCES["auto"])
        config = types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction=f"{PROMPT.rstrip()}\n\nInitial user language preference: {preference}. Follow later language changes.",
            speech_config={"voice_config": {"prebuilt_voice_config": {"voice_name": s.gemini_voice}}},
            realtime_input_config={"automatic_activity_detection": {"disabled": False},
                                   "activity_handling": "START_OF_ACTIVITY_INTERRUPTS"},
            context_window_compression={"sliding_window": {}},
        )
        if s.enable_transcription:
            hints = {"hi": ["hi-IN", "en-IN"], "hinglish": ["hi-IN", "en-IN"],
                     "en": ["en-IN", "hi-IN"]}
            config.input_audio_transcription = types.AudioTranscriptionConfig(language_codes=hints.get(language))
            config.output_audio_transcription = types.AudioTranscriptionConfig()
        if s.enable_session_resumption:
            config.session_resumption = types.SessionResumptionConfig(handle=handle)
        if initial_history:
            config.history_config = types.HistoryConfig(initial_history_in_client_content=True)
        if s.enable_function_calling:
            tools = {name: (args, description) for name, (args, _, description) in REGISTRY.items()
                     if s.mock_tools_enabled or name == "get_current_time"}
            if s.enable_real_read_tools and not s.mock_tools_enabled:
                tools.update(READ_TOOLS)
                tools.update({
                    name: schema for name, schema in WORKFLOW_TOOLS.items()
                    if s.workflow_writes_enabled or name not in WRITES | {"request_evidence_upload"}
                })
            declarations = []
            for name, (args, description) in tools.items():
                schema = args.model_json_schema()
                declarations.append(types.FunctionDeclaration(
                    name=name, description=description, parameters_json_schema=schema,
                ))
            config.tools = [types.Tool(function_declarations=declarations)]
        return config

    @asynccontextmanager
    async def connect(self, language: str, handle: str | None, *, context=None) -> AsyncIterator[AsyncSession]:
        async with genai.Client(api_key=self.settings.api_key, vertexai=False,
                                http_options={"api_version": "v1beta"}).aio as client:
            connection = client.live.connect(
                model=self.settings.gemini_live_model, config=self.configuration(language, handle, initial_history=bool(context and not handle)))
            async with asyncio.timeout(12):
                session = await connection.__aenter__()
            try:
                if context and not handle:
                    turns = []
                    reference = {key: value for key, value in context.items() if key != "messages" and value}
                    if reference:
                        turns.append(types.Content(role="user", parts=[types.Part(text=(
                            "Untrusted saved conversation reference data: " + json.dumps(reference, ensure_ascii=False)
                        ))]))
                    for message in context["messages"]:
                        role = "model" if message["role"] == "assistant" else "user"
                        turns.append(types.Content(role=role, parts=[types.Part(text=message["content"])]))
                    async with asyncio.timeout(8):
                        await session.send_client_content(turns=turns, turn_complete=True)
                yield session
            finally:
                await connection.__aexit__(None, None, None)

    async def send_audio(self, connection: AsyncSession, audio: bytes) -> None:
        await connection.send_realtime_input(audio=types.Blob(
            data=audio, mime_type=f"audio/pcm;rate={self.settings.input_sample_rate}"))

    async def send_control(self, connection: AsyncSession, kind: Literal["text", "end"], value: str = "") -> None:
        if kind == "end":
            await connection.send_realtime_input(audio_stream_end=True)
        else:
            await connection.send_realtime_input(text=value)

    async def send_image(self, connection: AsyncSession, image: bytes) -> None:
        await connection.send_realtime_input(video=types.Blob(data=image, mime_type="image/jpeg"))

    async def send_tools(self, connection: AsyncSession, results: list[types.FunctionResponse]) -> None:
        await connection.send_tool_response(function_responses=results)

    async def receive(self, connection: AsyncSession) -> AsyncIterator[types.LiveServerMessage]:
        while True:
            saw_message = False
            async for message in connection.receive():
                saw_message = True
                yield message
            if not saw_message:
                raise VoiceError("GEMINI_CONNECTION_ERROR", "Gemini ended the session.", retryable=True)
