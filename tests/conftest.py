"""Shared pytest configuration: no test may reach a real provider with the keys in .env.

Every test starts with an empty Gemini key pool, a blocked Groq client and no Gemini fallback model; tests
that need a provider or the fallback model install their own over these.
"""
from contextlib import contextmanager
from types import SimpleNamespace

import mongomock
import pytest
from bson import ObjectId
from pydantic import SecretStr

from config import database
from config.settings import get_auth_settings, get_settings
from services.ocr import gemini_key_manager, groq_client, storage
from ocr_test_auth import JWT_SECRET, OTHER_USER_ID, USER_ID


@pytest.fixture(autouse=True)
def mock_mongo(monkeypatch):
    client = mongomock.MongoClient(tz_aware=True)
    client.Igwa.users.insert_many([
        {"_id": ObjectId(user_id), "status": "ACTIVE", "deletedAt": None, "tokenVersion": 1,
         "state": "bihar", "stateIsoCode": "br", "tenantId": "br"}
        for user_id in (USER_ID, OTHER_USER_ID)
    ])
    monkeypatch.setattr(database, "_client", client)

    # Exercise transaction callbacks against isolated data. Mongomock does not
    # implement MongoDB sessions, rollback, or transaction retry semantics.
    @contextmanager
    def start_session():
        yield SimpleNamespace(with_transaction=lambda callback, **kwargs: callback(None))

    monkeypatch.setattr(client, "start_session", start_session)
    monkeypatch.setattr(get_settings(), "mongodb_db_name", "Igwa")
    monkeypatch.setattr(get_settings(), "chat_history_enabled", True)
    storage._ensure_indexes.cache_clear()
    yield client
    storage._ensure_indexes.cache_clear()


@pytest.fixture
def ocr_collection(mock_mongo):
    return mock_mongo.Igwa.ocr_documents


@pytest.fixture(autouse=True)
def test_auth_settings(monkeypatch):
    settings = get_auth_settings()
    monkeypatch.setattr(settings, "jwt_secret", SecretStr(JWT_SECRET))
    monkeypatch.setattr(settings, "jwt_algorithm", "HS256")
    monkeypatch.setattr(settings, "jwt_user_claim", "sub")
    monkeypatch.setattr(settings, "jwt_issuer", None)
    monkeypatch.setattr(settings, "jwt_audience", None)
    monkeypatch.setattr(settings, "diary_jwt_type_claim", "tokenType")
    monkeypatch.setattr(settings, "diary_jwt_access_type", "access")
    monkeypatch.setattr(settings, "diary_jwt_access_key_only", False)
    monkeypatch.setattr(settings, "diary_jwt_required_claims", "")
    monkeypatch.setattr(settings, "jwt_token_version_claim", "tokenVersion")
    monkeypatch.setattr(settings, "csrf_mode", "")
    return settings


@pytest.fixture(autouse=True)
def _isolate_diary_regressions(request, monkeypatch):
    if request.module.__name__ != "test_diary":
        return
    from igwa_diary import api, llm_client

    def blocked(*args, **kwargs):
        raise OSError("Real diary provider calls are blocked in tests")

    monkeypatch.setattr(api, "OUTPUT_DIR", str(request.getfixturevalue("tmp_path")))
    monkeypatch.setattr(api, "upload_pdf_to_blob", lambda *args: None)
    monkeypatch.setattr(llm_client.urllib.request, "urlopen", blocked)


@pytest.fixture(autouse=True)
def _no_real_providers(monkeypatch):
    def blocked():
        raise groq_client.GroqOCRError("real Groq calls are blocked in tests")

    monkeypatch.setattr(groq_client, "_get_client", blocked)
    monkeypatch.setattr(get_settings(), "blob_read_write_token", SecretStr(""))
    monkeypatch.setattr(get_settings(), "gemini_fallback_model", "")
    monkeypatch.setattr(gemini_key_manager, "_manager", gemini_key_manager.GeminiKeyManager([]))
