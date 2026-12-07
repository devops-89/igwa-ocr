"""Voice settings use the chatbot's existing environment loader."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

ROOT = Path(__file__).resolve().parent
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,119}$")]


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    enabled: bool = False
    development_demo: bool = False
    development_dashboard: bool = False
    gemini_live_model: Identifier = "gemini-4-live"
    gemini_voice: Identifier = "Kore"
    input_sample_rate: int = Field(16000, ge=16000, le=16000)
    output_sample_rate: int = Field(24000, ge=24000, le=24000)
    audio_chunk_ms: int = Field(20, ge=20, le=40)
    audio_bytes_per_second: int = Field(40000, ge=32000, le=128000)
    audio_burst_bytes: int = Field(64000, ge=1280, le=256000)
    control_per_second: int = Field(10, ge=1, le=100)
    control_burst: int = Field(20, ge=1, le=200)
    tool_per_minute: int = Field(30, ge=1, le=300)
    tool_burst: int = Field(8, ge=1, le=50)
    connect_per_minute: int = Field(30, ge=1, le=600)
    connect_burst: int = Field(10, ge=1, le=100)
    connect_global_per_minute: int = Field(300, ge=1, le=6000)
    connect_global_burst: int = Field(60, ge=1, le=500)
    auth_timeout: float = Field(8, gt=0, le=60)
    start_message_timeout: float = Field(8, gt=0, le=60)
    initialization_timeout: float = Field(35, gt=0, le=120)
    max_concurrent_sessions: int = Field(5, ge=1, le=50)
    session_idle_timeout: int = Field(300, ge=1, le=3600)
    max_session_duration: int = Field(900, ge=1, le=3600)
    enable_transcription: bool = True
    enable_function_calling: bool = True
    enable_session_resumption: bool = True
    enable_mock_tools: bool = False
    enable_real_read_tools: bool = False
    enable_workflow_writes: bool = False
    ocr_request_timeout: float = Field(180, gt=0, le=600)
    diary_request_timeout: float = Field(120, gt=0, le=600)
    tool_request_timeout: float = Field(30, gt=0, le=180)
    chatbot_api_base_url: str = "http://127.0.0.1:8020"
    diary_api_base_url: str = "http://127.0.0.1:8010"
    ocr_api_base_url: str = "http://127.0.0.1:8030"

    @property
    def api_key(self) -> str:
        keys = ",".join(os.getenv(name, "") for name in ("GEMINI_API_KEY", "GEMINI_API_KEYS"))
        return next((key.strip() for key in keys.split(",") if key.strip()), "")

    @property
    def mock_tools_enabled(self) -> bool:
        return self.development_demo and self.enable_function_calling and self.enable_mock_tools

    @property
    def workflow_enabled(self) -> bool:
        return self.enable_function_calling and self.enable_real_read_tools and not self.mock_tools_enabled

    @property
    def workflow_writes_enabled(self) -> bool:
        return self.workflow_enabled and self.enable_workflow_writes


@lru_cache
def get_settings() -> Settings:
    names = {
        "enabled": "ENABLE_VOICE_CHAT",
        "gemini_live_model": "GEMINI_LIVE_MODEL",
        "gemini_voice": "GEMINI_VOICE",
        "diary_api_base_url": "IGWA_DIARY_BASE_URL",
        "ocr_api_base_url": "IGWA_OCR_BASE_URL",
        "chatbot_api_base_url": "IGWA_CHATBOT_BASE_URL",
        "enable_function_calling": "ENABLE_FUNCTION_CALLING",
        "enable_mock_tools": "ENABLE_MOCK_TOOLS",
        "ocr_request_timeout": "OCR_REQUEST_TIMEOUT",
        "diary_request_timeout": "DIARY_REQUEST_TIMEOUT",
        "tool_request_timeout": "TOOL_REQUEST_TIMEOUT",
    }
    legacy = {"diary_api_base_url": "DIARY_API_BASE_URL", "ocr_api_base_url": "OCR_API_BASE_URL"}
    values = {}
    for field in Settings.model_fields:
        fallback = legacy.get(field, f"VOICE_{field.upper()}")
        for variable in (names.get(field, fallback), fallback):
            if variable in os.environ:
                values[field] = os.environ[variable]
                break
    return Settings(**values)

