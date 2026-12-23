from google.genai import types
import pytest
from pydantic import ValidationError

from backend.voice.gemini_live import GeminiLiveService
from backend.voice.settings import Settings, get_settings


def test_voice_configuration_parses_env_strings(monkeypatch):
    monkeypatch.setenv("VOICE_INPUT_SAMPLE_RATE", "16000")
    monkeypatch.setenv("VOICE_OUTPUT_SAMPLE_RATE", "24000")
    get_settings.cache_clear()
    try:
        assert get_settings().input_sample_rate == 16000
        monkeypatch.setenv("VOICE_INPUT_SAMPLE_RATE", "22050")
        get_settings.cache_clear()
        with pytest.raises(ValidationError):
            get_settings()
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("language", ["en", "hi", "hinglish"])
def test_adaptive_voice_answers_without_an_application_token_cap(language):
    config = GeminiLiveService(Settings()).configuration(language, None)
    assert config.max_output_tokens is None
    assert config.generation_config is None or config.generation_config.max_output_tokens is None
    prompt = config.system_instruction
    assert "Speak short" not in prompt
    assert "simple factual answers brief" in prompt
    assert "explicit requests for a short or detailed answer" in prompt
    assert "Where relevant and verified" in prompt
    assert "conditions, exceptions and limitations" in prompt
    assert "Never invent legal sections" in prompt


def test_provider_configuration_keeps_native_audio_and_gates_tools():
    provider = GeminiLiveService(Settings())
    config = provider.configuration("hinglish", None, initial_history=True)
    assert config.response_modalities == [types.Modality.AUDIO]
    assert config.history_config.initial_history_in_client_content
    assert config.speech_config.voice_config.prebuilt_voice_config.voice_name == "Kore"
    assert config.input_audio_transcription is not None
    assert config.output_audio_transcription is not None
    assert config.realtime_input_config.activity_handling == types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS
    assert [tool.name for tool in config.tools[0].function_declarations] == ["get_current_time"]
    provider = GeminiLiveService(Settings(enable_real_read_tools=True, enable_mock_tools=True, enable_workflow_writes=True))
    config = provider.configuration("auto", "test-handle")
    names = {tool.name for tool in config.tools[0].function_declarations}
    assert {
        "request_fir_upload", "get_ocr_document", "get_fir_metadata", "get_user_cases",
        "get_case_details", "select_case", "get_latest_diary", "generate_case_diary",
        "add_case_progress", "get_case_evidence", "request_evidence_upload", "lock_diary",
    } <= names
    assert config.session_resumption.handle == "test-handle"
    read_only = GeminiLiveService(Settings(enable_real_read_tools=True)).configuration("auto", None)
    names = {tool.name for tool in read_only.tools[0].function_declarations}
    assert {"request_fir_upload", "get_ocr_document", "get_latest_diary"} <= names
    assert not names.intersection({"generate_case_diary", "add_case_progress", "lock_diary", "request_evidence_upload"})
