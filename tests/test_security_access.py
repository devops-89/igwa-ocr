"""Access-control regressions with mocked accounts, case storage and providers."""
import json
from pathlib import Path

import jwt
import pytest
from bson import ObjectId

from backend.config import get_settings
from tests.conftest import FakeRag
from tests.test_chat_history import LEGAL_Q, SECRET, chat, hc, mongo, users  # noqa: F401 (fixtures)


@pytest.mark.parametrize(("method", "path"), [
    ("POST", "/python/chat/"),
    ("GET", "/python/chat/csrf-token"), ("GET", "/python/chat/conversations"),
    ("GET", "/python/chat/conversations/example"),
    ("GET", "/python/chat/conversations/example/messages"),
    ("PATCH", "/python/chat/conversations/example"), ("DELETE", "/python/chat/conversations/example"),
])
def test_business_routes_authenticate_before_parsing_or_using_resources(hc, method, path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("An anonymous request reached protected logic.")

    from backend import db, service
    monkeypatch.setattr(db, "get_db", unexpected)
    monkeypatch.setattr(service, "get_rag_provider", unexpected)
    headers = {"Content-Type": "application/json"}
    response = hc.request(method, path, headers=headers, content="{" if method in {"POST", "PATCH"} else None)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("overrides", [{"sub": None}, {"sub": 123}, {"exp": "9999999999"}, {"exp": True}])
def test_required_jwt_claim_types(hc, overrides):
    claims = {"state": "bihar", "stateIsoCode": "br", "sub": str(hc.users["alice"]), "exp": 9999999999, **overrides}
    token = jwt.encode(claims, SECRET, algorithm="HS256")
    assert hc.get("/python/chat/conversations", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_diary_jwt_configuration_verifies_type_issuer_audience_and_other_claims(hc, monkeypatch):
    for key, value in {
        "JWT_SECRET": "", "DIARY_JWT_ACCESS_SECRET": SECRET,
        "DIARY_JWT_TYPE_CLAIM": "kind", "DIARY_JWT_ACCESS_TYPE": "access",
        "DIARY_JWT_ISSUER": "igwa-test", "DIARY_JWT_AUDIENCE": "igwa-chat",
        "DIARY_JWT_REQUIRED_CLAIMS": "iat", "DIARY_JWT_ACCESS_KEY_ONLY": "false",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    claims = {"state": "bihar", "stateIsoCode": "br", "sub": str(hc.users["alice"]), "exp": 9999999999, "iat": 1700000000,
              "iss": "igwa-test", "aud": "igwa-chat", "kind": "access"}

    def status(payload):
        token = jwt.encode(payload, SECRET, algorithm="HS256")
        return hc.get("/python/chat/conversations", headers={"Authorization": f"Bearer {token}"}).status_code

    assert status(claims) == 200
    for replacement in ({"kind": "refresh"}, {"iss": "wrong"}, {"aud": "wrong"}):
        assert status({**claims, **replacement}) == 401
    for required in ("sub", "iat", "kind"):
        assert status({key: value for key, value in claims.items() if key != required}) == 401


def test_file_session_ownership_and_cache_isolation(hc, monkeypatch):
    from backend import service
    monkeypatch.setenv("CHAT_HISTORY_ENABLED", "false")
    get_settings.cache_clear()
    # Deliberately use the same session ID in separate user namespaces.
    monkeypatch.setattr(service, "_generate_session_id", lambda: "same-session")
    alice, bob = hc.alice, hc.bob

    first = hc.post("/python/chat/", json={"query": LEGAL_Q, "source": "Alice private FIR facts"}, headers=alice)
    assert first.json()["session_id"] == "same-session"
    assert chat(hc, bob, session_id="same-session").status_code == 404

    hc.post("/python/chat/", json={"query": LEGAL_Q, "source": "Bob private FIR facts"}, headers=bob)
    assert chat(hc, bob, session_id="same-session").status_code == 200
    assert "Alice private FIR facts" not in str(FakeRag.last)


def test_ownerless_legacy_records_and_client_user_ids_cannot_grant_access(hc, mongo):
    root = Path(get_settings().sessions_dir)
    root.mkdir()
    (root / "old.json").write_text('{"source":"private legacy content"}', encoding="utf-8")
    missing_owner = mongo["conversations"].insert_one({"tenantId": "br", "is_deleted": False}).inserted_id
    assert hc.get(f"/python/chat/conversations/{missing_owner}", headers=hc.alice).status_code == 404
    assert chat(hc, hc.alice, user_id=str(hc.users["bob"])).status_code == 422
    assert hc.get("/python/chat/conversations", headers={
        **hc.alice, "X-User-ID": str(hc.users["bob"]),
    }, params={"user_id": str(hc.users["bob"])}).json()["data"] == []

    alice = chat(hc, hc.alice, request_id="shared-retry-id").json()["conversation_id"]
    bob = chat(hc, hc.bob, request_id="shared-retry-id").json()["conversation_id"]
    assert alice != bob
    for user, cid in [("alice", alice), ("bob", bob)]:
        owner = str(hc.users[user])
        assert mongo["conversations"].find_one({"_id": ObjectId(cid)})["user_id"] == owner
        assert mongo["messages"].count_documents({"conversation_id": ObjectId(cid), "user_id": owner}) == 2


def test_case_and_evidence_references_scope_chat_and_recheck_access(hc, mongo, monkeypatch):
    alice_id, bob_id = hc.users["alice"], hc.users["bob"]
    case = mongo["cases"].insert_one({"tenantId": "br", "createdById": alice_id, "assignedToId": bob_id}).inserted_id
    evidence = mongo["evidences"].insert_one({"tenantId": "br",
        "caseId": str(case), "evidenceId": "EVD-123", "localPath": "private/FIR.pdf",
    }).inserted_id
    cid = str(case)

    assert chat(hc, hc.bob, case_id=cid).status_code == 404
    assert chat(hc, hc.bob, document_id=str(evidence)).status_code == 404
    assert chat(hc, hc.bob, document_id="private/FIR.pdf").status_code == 404
    assert hc.get(f"/python/chat/documents/{evidence}", headers=hc.bob).status_code == 404
    assert mongo["conversations"].count_documents({}) == 0

    response = chat(hc, hc.alice, document_id="EVD-123", source="Alice private FIR facts")
    assert response.status_code == 200 and "private/FIR.pdf" not in response.text
    assert "private/FIR.pdf" not in str(FakeRag.last)
    conversation_id = response.json()["conversation_id"]
    monkeypatch.setenv("CHAT_HISTORY_ENABLED", "false")
    get_settings.cache_clear()
    session = hc.post("/python/chat/", headers=hc.alice, json={"query": LEGAL_Q, "case_id": cid}).json()["session_id"]
    monkeypatch.setenv("CHAT_HISTORY_ENABLED", "true")
    get_settings.cache_clear()
    mongo["evidences"].update_one({"_id": evidence}, {"$set": {"deletedAt": True}})
    assert hc.get(f"/python/chat/conversations/{conversation_id}/messages", headers=hc.alice).status_code == 404
    assert hc.get("/python/chat/conversations", headers=hc.alice).json()["data"] == []

    mongo["cases"].update_one({"_id": case}, {"$unset": {"createdById": ""}})
    assert chat(hc, hc.alice, session_id=session).status_code == 404
    # Case Diary permits an explicit assignment on a legacy case.
    assert chat(hc, hc.bob, case_id=cid).status_code == 200
    assert hc.get(f"/python/chat/conversations/{conversation_id}", headers=hc.bob).status_code == 404


def test_rag_excludes_private_files_from_fresh_incremental_and_cached_retrieval(tmp_path, monkeypatch):
    from tests.test_rag_fallback import _load_rag_with_stubbed_embeddings

    rag = _load_rag_with_stubbed_embeddings(monkeypatch)
    monkeypatch.setattr(rag.embedding_model, "encode", lambda texts, **kwargs: [[1, 0, 0] for _ in texts], raising=False)
    data = tmp_path / "data"
    data.mkdir()
    (data / "bnss_first_schedule_classifications.json").write_text('["shared statute"]', encoding="utf-8")
    (data / "alice.json").write_text('["private Alice FIR"]', encoding="utf-8")
    cache = tmp_path / "storage"
    provider = rag.LocalFAISSRag(str(data), str(cache), shared_only=True)
    assert [result["source"] for result in provider.search("FIR")] == ["bnss_first_schedule_classifications.json"]
    (data / "bob.json").write_text('["private Bob FIR"]', encoding="utf-8")
    provider._incremental_update()
    assert provider.index.ntotal == 1

    # Simulate a legacy shared index that already contains unclassified private data.
    rag.LocalFAISSRag(str(data), str(cache))
    assert "private Alice FIR" in (cache / "chunks.json").read_text(encoding="utf-8")
    provider = rag.LocalFAISSRag(str(data), str(cache), shared_only=True)
    assert ["shared statute"] == [json.loads(result["text"]) for result in provider.search("FIR")]
