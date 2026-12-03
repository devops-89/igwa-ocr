"""Primary Gemini model -> fallback Gemini model -> Groq. Real key manager, fake SDK clients, no network."""
import asyncio
import json
import socket
from types import SimpleNamespace

import fitz
import pytest

from config.settings import get_settings
from services.ocr import gemini_client, groq_client, service
from services.ocr import gemini_key_manager as km

PRIMARY, FALLBACK = "primary-model", "fallback-model"
OCR = {"pages": [{"page_number": 1, "text": "हिंदी text"}],
       "metadata": {"document_type": "Application", "document_class": "APPLICATION"}}


class ApiError(Exception):
    def __init__(self, code, message="provider error"):
        super().__init__(message)
        self.code, self.message = code, message


class FakeFile:
    def __init__(self):
        doc = fitz.open()
        doc.new_page().insert_text((72, 100), "x", fontsize=11)
        self.filename, self.content_type, self._data = "a.pdf", "application/pdf", doc.tobytes()

    async def read(self, n=-1):
        data, self._data = self._data, b""
        return data


@pytest.fixture
def gemini(monkeypatch):
    """Installs a real key manager whose clients answer per model: errors[model] is raised, else `reply`."""
    monkeypatch.setattr(get_settings(), "gemini_model", PRIMARY)
    monkeypatch.setattr(get_settings(), "gemini_fallback_model", FALLBACK)
    state = SimpleNamespace(calls=[], errors={}, reply=OCR, now=0.0, groq=0)

    def factory(key, policy):
        async def generate_content(*, model, contents, config):
            state.calls.append((model, key))
            if model in state.errors:
                raise state.errors[model]
            return SimpleNamespace(text=json.dumps(state.reply), candidates=[])

        return SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))

    def install(keys=3):
        policy = km.Policy(shared_failover_max_keys=2, shared_failure_cooldown_seconds=10,
                           overall_budget_seconds=60, request_timeout_seconds=30)
        state.manager = km.GeminiKeyManager([f"k{i}" for i in range(1, keys + 1)], policy,
                                            client_factory=factory, clock=lambda: state.now)
        km.set_manager(state.manager)
        return state

    async def groq(data, mime, done=None):
        state.groq += 1
        return {"pages": OCR["pages"]}

    monkeypatch.setattr(groq_client, "extract_text", groq)
    state.install = install
    return state.install()


def ocr():
    return asyncio.run(service.process_ocr(FakeFile()))


def models(state):
    return [model for model, _ in state.calls]


def test_healthy_primary_never_touches_the_fallback(gemini):
    result = ocr()
    assert models(gemini) == [PRIMARY] and result.ocr_model == PRIMARY and gemini.groq == 0


@pytest.mark.parametrize("error", [ApiError(503, "high demand"), ApiError(504, "deadline"),
                                   ApiError(404, "model not found")], ids=["503", "504", "404"])
def test_unavailable_primary_uses_the_fallback_model(gemini, error):
    gemini.errors[PRIMARY] = error
    result = ocr()
    assert models(gemini) == [PRIMARY, PRIMARY, FALLBACK] and gemini.groq == 0
    assert result.ocr_provider == "gemini" and result.ocr_model == FALLBACK
    assert result.metadata_model == FALLBACK and result.metadata.document_type == "Application"


@pytest.mark.parametrize("keys", [1, 2])
def test_keys_benched_by_the_primary_still_serve_the_fallback(gemini, keys):
    gemini.install(keys)
    gemini.errors[PRIMARY] = ApiError(503)
    assert ocr().ocr_model == FALLBACK and gemini.groq == 0


def test_next_request_skips_the_blocked_primary_but_returns_to_it_later(gemini):
    gemini.errors[PRIMARY] = ApiError(503)
    ocr()
    gemini.calls.clear()
    assert ocr().ocr_model == FALLBACK and models(gemini) == [FALLBACK]  # breaker: no wasted primary calls
    gemini.calls.clear()
    gemini.errors.clear()
    gemini.now = 11.0
    assert ocr().ocr_model == PRIMARY and models(gemini) == [PRIMARY]


def test_groq_takes_over_only_when_both_models_fail(gemini):
    gemini.errors = {PRIMARY: ApiError(503), FALLBACK: ApiError(503)}
    result = ocr()
    assert models(gemini) == [PRIMARY, PRIMARY, FALLBACK, FALLBACK]
    assert gemini.groq == 1 and result.ocr_provider == "groq"


@pytest.mark.parametrize("error,attempts", [
    (ApiError(400, "bad request"), 1), (ApiError(429, "quota"), 3), (socket.gaierror("dns"), 2),
], ids=["bad-request", "rate-limit", "network"])
def test_errors_another_model_cannot_fix_do_not_switch_models(gemini, error, attempts):
    gemini.errors[PRIMARY] = error
    ocr()
    assert models(gemini) == [PRIMARY] * attempts and gemini.groq == 1


@pytest.mark.parametrize("fallback", ["", PRIMARY], ids=["empty", "same-as-primary"])
def test_fallback_can_be_disabled(gemini, monkeypatch, fallback):
    monkeypatch.setattr(get_settings(), "gemini_fallback_model", fallback)
    gemini.errors[PRIMARY] = ApiError(503)
    ocr()
    assert models(gemini) == [PRIMARY, PRIMARY] and gemini.groq == 1


def test_separate_metadata_request_uses_and_reports_the_fallback(gemini):
    gemini.errors[PRIMARY] = ApiError(503)
    gemini.reply = {"document_type": "FIR"}
    metadata, model = asyncio.run(service.extract_metadata("job", "text"))
    assert metadata.document_type == "FIR" and model == FALLBACK
    assert "source_model" not in metadata.model_dump()
    assert models(gemini) == [PRIMARY, PRIMARY, FALLBACK]


def test_model_cannot_choose_the_reported_model_name(gemini):
    gemini.reply = OCR | {"ocr_model": "made-up"}
    assert ocr().ocr_model == PRIMARY
    assert "source_model" not in gemini_client.OCRMetadata.model_json_schema()["properties"]
