import sys
import types

import pytest
from fastapi.testclient import TestClient


class FakeRag:
    def __init__(self, **kwargs):
        pass

    def analyze_gemini(self, scenario, follow_up=None, allow_groq_fallback=True, image_attachments=None,
                       chat_history=None, max_output_tokens=1200, ocr_context=None):
        FakeRag.last = dict(scenario=scenario, follow_up=follow_up, history=chat_history,
                            images=image_attachments, max_output_tokens=max_output_tokens, ocr_context=ocr_context)
        return "उत्तर: BNS धारा 103 लागू।", [{"source": "bns.pdf", "text": "line one\nline two"}], None

@pytest.fixture(autouse=True)
def _never_touch_real_mongodb(monkeypatch):
    """Tests must not reach the real database named in .env (chat-history tests inject their own)."""
    monkeypatch.setenv("MONGODB_URI", "")
    for name in ("DIARY_JWT_ACCESS_SECRET", "DIARY_JWT_ALGORITHM", "DIARY_JWT_USER_CLAIM",
                 "DIARY_JWT_TYPE_CLAIM", "DIARY_JWT_ACCESS_TYPE", "DIARY_JWT_ISSUER", "DIARY_JWT_AUDIENCE",
                 "DIARY_JWT_REQUIRED_CLAIMS", "DIARY_ALLOWED_ORIGINS", "JWT_ISSUER", "JWT_AUDIENCE",
                 "CHATBOT_API_KEY", "CHATBOT_PRELOAD_RAG", "CORS_ALLOWED_ORIGINS", "CHATBOT_CORS_ORIGINS"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("DIARY_JWT_ACCESS_KEY_ONLY", "true")
    monkeypatch.setenv("JWT_ALGORITHM", "HS256")
    monkeypatch.setenv("JWT_USER_ID_CLAIM", "sub")
    monkeypatch.setenv("CHAT_HISTORY_ENABLED", "true")


@pytest.fixture
def client(tmp_path, monkeypatch):
    stub = types.ModuleType("rag")
    stub.chunk_text = lambda t: [t[i:i + 50] for i in range(0, len(t), 50)]
    stub.LocalFAISSRag = FakeRag
    monkeypatch.setitem(sys.modules, "rag", stub)
    monkeypatch.setenv("CHATBOT_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("CHATBOT_SESSIONS_DIR", str(tmp_path / "sessions"))

    import api
    from config import get_settings
    get_settings.cache_clear(); api.get_rag_provider.cache_clear()
    with TestClient(api.create_app(), raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def legacy_client(monkeypatch, client):
    """Authenticate existing file-session and chat behavior tests with a local account."""
    from backend import db
    from config import get_settings
    import mongomock
    from tests.test_chat_history import SECRET, auth

    database = mongomock.MongoClient()["legacy_test"]
    account = database["users"].insert_one({"status": "ACTIVE", "state": "bihar", "stateIsoCode": "br"}).inserted_id
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("CHAT_HISTORY_ENABLED", "false")
    get_settings.cache_clear()
    client.headers.update(auth(account))
    client.user_id = str(account)
    from backend.auth import actor, AuthenticatedUser
    binding = actor.set(AuthenticatedUser(str(account), "bihar", "br"))
    db.override_database(database)
    try:
        yield client
    finally:
        actor.reset(binding)
        db.override_database(None)
        get_settings.cache_clear()
