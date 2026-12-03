"""Persistent chat history tests. They run against an in-memory MongoDB mock, never the real ``Igwa`` database."""

import os
import threading
import uuid
import time
from datetime import datetime, timedelta, timezone

import jwt
import mongomock
import pytest
from bson import ObjectId
from pymongo.errors import ServerSelectionTimeoutError

from backend import db as dbmod
from backend.history_context import (
    DEFAULT_TITLE,
    conversation_scenario,
    estimate_tokens,
    generate_title,
    select_context,
    update_summary,
)
from tests.conftest import FakeRag

SECRET = "unit-test-secret-not-a-real-credential-0123456789"
LEGAL_Q = "Explain Section 302 of the IPC in this FIR case."


def make_token(user_id, *, secret=SECRET, exp_delta=3600, **claims):
    payload = {"sub": str(user_id), "exp": datetime.now(timezone.utc) + timedelta(seconds=exp_delta), **claims}
    return jwt.encode(payload, secret, algorithm="HS256")


def auth(user_id, **kw):
    return {"Authorization": f"Bearer {make_token(user_id, **kw)}"}


@pytest.fixture
def mongo(monkeypatch):
    """In-memory mock by default. Set IGWA_TEST_MONGODB_URI to run against a real server in a
    throwaway ``igwa_test_<random>`` database that is dropped afterwards (never the ``Igwa`` database)."""
    monkeypatch.setenv("JWT_SECRET", SECRET)
    real_uri = os.getenv("IGWA_TEST_MONGODB_URI")
    if real_uri:
        from pymongo import MongoClient
        real_client = MongoClient(real_uri, tz_aware=True, serverSelectionTimeoutMS=8000)
        name = f"igwa_test_{uuid.uuid4().hex[:12]}"
        database = real_client[name]
    else:
        database = mongomock.MongoClient(tz_aware=True)["igwa_test"]
    dbmod.override_database(database)
    yield database
    dbmod.override_database(None)
    if real_uri:
        assert database.name.startswith("igwa_test_")
        real_client.drop_database(database.name)
        real_client.close()


@pytest.fixture
def users(mongo):
    ids = {}
    for name in ("alice", "bob"):
        res = mongo["users"].insert_one({"email": f"{name}@example.test", "status": "ACTIVE", "deletedAt": None,
                                         "tokenVersion": 3, "role": "USER"})
        ids[name] = res.inserted_id
    return ids


@pytest.fixture
def hc(mongo, users, client):
    client.users = users
    client.alice = auth(users["alice"])
    client.bob = auth(users["bob"])
    return client


def chat(hc, headers, query=LEGAL_Q, **extra):
    return hc.post("/python/chat/api/v1/chat", json={"query": query, **extra}, headers=headers)


# --------------------------------------------------------------- conversations CRUD

def test_create_and_get_conversation(hc):
    created = chat(hc, hc.alice, conversation_id=None)
    assert created.status_code == 200 and created.json()["success"] is True
    cid = created.json()["conversation_id"]
    got = hc.get(f"/python/chat/api/conversations/{cid}", headers=hc.alice)
    assert got.status_code == 200
    data = got.json()["data"]
    assert data["conversation_id"] == cid and data["title"] == created.json()["conversation_title"]
    assert data["created_at"].endswith(("Z", "+00:00"))


def test_list_is_user_scoped_newest_first_and_paginated(hc):
    ids = []
    for i in range(5):
        cid = chat(hc, hc.alice).json()["conversation_id"]
        assert hc.patch(f"/python/chat/api/conversations/{cid}", json={"title": f"c{i}"}, headers=hc.alice).status_code == 200
        ids.append(cid)
    chat(hc, hc.bob)

    page1 = hc.get("/python/chat/api/conversations?limit=2", headers=hc.alice).json()["data"]
    assert [c["title"] for c in page1["conversations"]] == ["c4", "c3"] and page1["has_more"]
    page2 = hc.get(f"/python/chat/api/conversations?limit=2&cursor={page1['next_cursor']}", headers=hc.alice).json()["data"]
    page3 = hc.get(f"/python/chat/api/conversations?limit=2&cursor={page2['next_cursor']}", headers=hc.alice).json()["data"]
    seen = [c["conversation_id"] for p in (page1, page2, page3) for c in p["conversations"]]
    assert seen == ids[::-1] and not page3["has_more"] and page3["next_cursor"] is None

    found = hc.get("/python/chat/api/conversations?q=C3", headers=hc.alice).json()["data"]["conversations"]
    assert [c["title"] for c in found] == ["c3"]
    # Regex metacharacters are literal text, not a pattern.
    assert hc.get("/python/chat/api/conversations?q=.*", headers=hc.alice).json()["data"]["conversations"] == []


def test_pagination_validation(hc):
    assert hc.get("/python/chat/api/conversations?limit=0", headers=hc.alice).status_code == 422
    assert hc.get("/python/chat/api/conversations?limit=101", headers=hc.alice).status_code == 422
    assert hc.get("/python/chat/api/conversations?limit=abc", headers=hc.alice).status_code == 422
    assert hc.get("/python/chat/api/conversations?cursor=%%%", headers=hc.alice).status_code == 400


def test_rename_validates_and_preserves_manual_title(hc):
    cid = chat(hc, hc.alice).json()["conversation_id"]
    assert hc.patch(f"/python/chat/api/conversations/{cid}", json={"title": "  "}, headers=hc.alice).status_code == 422
    assert hc.patch(f"/python/chat/api/conversations/{cid}", json={"title": "x" * 121}, headers=hc.alice).status_code == 422
    r = hc.patch(f"/python/chat/api/conversations/{cid}", json={"title": "My   renamed\tchat"}, headers=hc.alice)
    assert r.status_code == 200 and r.json()["data"]["title"] == "My renamed chat"

    assert chat(hc, hc.alice, conversation_id=cid).status_code == 200
    assert hc.get(f"/python/chat/api/conversations/{cid}", headers=hc.alice).json()["data"]["title"] == "My renamed chat"


def test_soft_delete_hides_conversation_and_messages(hc, mongo):
    first = chat(hc, hc.alice).json()
    cid = first["conversation_id"]
    assert hc.delete(f"/python/chat/api/conversations/{cid}", headers=hc.alice).json()["data"]["deleted"] is True
    for method, url in (("get", f"/python/chat/api/conversations/{cid}"), ("get", f"/python/chat/api/conversations/{cid}/messages"),
                        ("delete", f"/python/chat/api/conversations/{cid}")):
        assert getattr(hc, method)(url, headers=hc.alice).status_code == 404
    assert hc.get("/python/chat/api/conversations", headers=hc.alice).json()["data"]["conversations"] == []
    assert chat(hc, hc.alice, conversation_id=cid).status_code == 404
    # Soft delete: documents are retained for the retention policy to act on.
    assert mongo["conversations"].find_one({"_id": ObjectId(cid)})["is_deleted"] is True
    assert mongo["messages"].count_documents({"conversation_id": ObjectId(cid)}) == 2


# --------------------------------------------------------------- authentication / IDOR

def test_unauthenticated_and_bad_tokens_rejected(hc):
    assert hc.get("/python/chat/api/conversations").status_code == 401
    assert hc.get("/python/chat/api/conversations", headers={"Authorization": "Basic abc"}).status_code == 401
    assert hc.get("/python/chat/api/conversations", headers={"Authorization": "Bearer junk"}).json()["code"] == "invalid_token"
    wrong_key = {"Authorization": f"Bearer {make_token(hc.users['alice'], secret='x' * 40)}"}
    assert hc.get("/python/chat/api/conversations", headers=wrong_key).status_code == 401
    expired = auth(hc.users["alice"], exp_delta=-10)
    assert hc.get("/python/chat/api/conversations", headers=expired).json()["code"] == "token_expired"
    # alg=none and tokens without exp are refused.
    none_token = jwt.encode({"sub": str(hc.users["alice"])}, key=None, algorithm="none")
    assert hc.get("/python/chat/api/conversations", headers={"Authorization": f"Bearer {none_token}"}).status_code == 401
    no_exp = jwt.encode({"sub": str(hc.users["alice"])}, SECRET, algorithm="HS256")
    assert hc.get("/python/chat/api/conversations", headers={"Authorization": f"Bearer {no_exp}"}).status_code == 401


def test_unknown_inactive_or_revoked_accounts_rejected(hc, mongo):
    assert hc.get("/python/chat/api/conversations", headers=auth(ObjectId())).status_code == 401
    assert hc.get("/python/chat/api/conversations", headers=auth("not-an-object-id")).status_code == 401
    assert hc.get("/python/chat/api/conversations", headers=auth(hc.users["alice"], tokenVersion=99)).json()["code"] == "token_revoked"
    assert hc.get("/python/chat/api/conversations", headers=auth(hc.users["alice"], tokenVersion=3)).status_code == 200
    mongo["users"].update_one({"_id": hc.users["bob"]}, {"$set": {"status": "SUSPENDED"}})
    assert hc.get("/python/chat/api/conversations", headers=hc.bob).status_code == 401


def test_auth_fails_closed_without_secret(hc, monkeypatch):
    from config import get_settings
    monkeypatch.delenv("JWT_SECRET"); get_settings.cache_clear()
    assert hc.get("/python/chat/api/conversations", headers=hc.alice).status_code == 503


def test_cross_user_access_is_indistinguishable_from_missing(hc):
    cid = chat(hc, hc.alice).json()["conversation_id"]
    missing = f"/python/chat/api/conversations/{ObjectId()}"
    for url in (f"/python/chat/api/conversations/{cid}", f"/python/chat/api/conversations/{cid}/messages"):
        theirs = hc.get(url, headers=hc.bob)
        assert theirs.status_code == 404 and theirs.json()["code"] == "conversation_not_found"
    assert hc.get(missing, headers=hc.bob).json()["message"] == hc.get(f"/python/chat/api/conversations/{cid}", headers=hc.bob).json()["message"]
    assert hc.patch(f"/python/chat/api/conversations/{cid}", json={"title": "pwn"}, headers=hc.bob).status_code == 404
    assert hc.delete(f"/python/chat/api/conversations/{cid}", headers=hc.bob).status_code == 404
    assert chat(hc, hc.bob, conversation_id=cid).status_code == 404
    # Nothing changed for the owner.
    assert hc.get(f"/python/chat/api/conversations/{cid}", headers=hc.alice).json()["data"]["title"] != "pwn"
    assert len(hc.get(f"/python/chat/api/conversations/{cid}/messages", headers=hc.alice).json()["data"]["messages"]) == 2


def test_invalid_conversation_ids_and_operator_injection(hc):
    for bad in ("nope", "123", "{\"$ne\":1}", "0" * 23):
        assert hc.get(f"/python/chat/api/conversations/{bad}", headers=hc.alice).status_code == 404
    r = hc.post("/python/chat/api/v1/chat", json={"query": "FIR section", "conversation_id": "zzz"}, headers=hc.alice)
    assert r.status_code == 404
    r = hc.post("/python/chat/api/v1/chat", json={"query": "FIR section", "conversation_id": {"$ne": None}}, headers=hc.alice)
    assert r.status_code == 404


# --------------------------------------------------------------- chat turn

def test_chat_without_conversation_id_creates_conversation_and_stores_both_messages(hc, mongo):
    r = chat(hc, hc.alice, "How can I prepare a case diary for a criminal investigation FIR?", request_id="req-1")
    assert r.status_code == 200
    body = r.json()
    assert body["success"] is True and body["answer"].startswith("उत्तर")
    assert body["sources"][0]["snippet"] == "line one line two" and body["guardrail"] is False
    assert body["conversation_title"] == "Prepare a case diary for a criminal investigation FIR"

    msgs = hc.get(f"/python/chat/api/conversations/{body['conversation_id']}/messages", headers=hc.alice).json()["data"]["messages"]
    assert [(m["role"], m["sequence_number"], m["status"]) for m in msgs] == [("user", 1, "completed"), ("assistant", 2, "completed")]
    assert msgs[0]["message_id"] == body["user_message_id"] and msgs[1]["message_id"] == body["assistant_message_id"]
    assert msgs[1]["sources"] and msgs[1]["metadata"]["model"] is None and "response_time_ms" in msgs[1]["metadata"]
    conv = hc.get(f"/python/chat/api/conversations/{body['conversation_id']}", headers=hc.alice).json()["data"]
    assert conv["message_count"] == 2
    stored = mongo["messages"].find_one({"role": "user"})
    assert stored["user_id"] == str(hc.users["alice"]) and isinstance(stored["created_at"], datetime)


def test_continue_conversation_follow_up_uses_context_of_same_conversation_only(hc):
    first = chat(hc, hc.alice, LEGAL_Q).json()
    cid = first["conversation_id"]
    other = chat(hc, hc.alice, "Explain Section 69 BNS rape FIR procedure").json()["conversation_id"]
    assert other != cid

    r = chat(hc, hc.alice, "What is the punishment under this section?", conversation_id=cid)
    assert r.status_code == 200 and r.json()["conversation_id"] == cid
    assert FakeRag.last["follow_up"] == "What is the punishment under this section?"
    assert "Section 302" in FakeRag.last["scenario"]            # retrieval sees the referent
    assert "Section 69" not in FakeRag.last["scenario"]         # other conversations never leak in
    assert [m["role"] for m in FakeRag.last["history"]] == ["user", "assistant"]
    assert "Section 69" not in str(FakeRag.last["history"])
    # The current question is not duplicated in the history sent to the model.
    assert all(m["content"] != "What is the punishment under this section?" for m in FakeRag.last["history"])

    chat(hc, hc.alice, "Which witnesses should be examined in the FIR?", conversation_id=cid)
    msgs = hc.get(f"/python/chat/api/conversations/{cid}/messages", headers=hc.alice).json()["data"]["messages"]
    assert [m["sequence_number"] for m in msgs] == [1, 2, 3, 4, 5, 6]


def test_case_context_is_persisted_and_reused(hc):
    src = "तहरीर: दुकान से चोरी, FIR 12/2026 theft case"
    cid = chat(hc, hc.alice, "Which BNS sections apply to this FIR?", source=src).json()["conversation_id"]
    assert FakeRag.last["scenario"].startswith("SOURCE DATA:")
    chat(hc, hc.alice, "Which witnesses?", conversation_id=cid)
    assert FakeRag.last["scenario"].startswith("SOURCE DATA:") and FakeRag.last["follow_up"] == "Which witnesses?"


def test_title_not_overwritten_after_first_message(hc):
    cid = chat(hc, hc.alice, "Explain FIR registration procedure").json()["conversation_id"]
    title = hc.get(f"/python/chat/api/conversations/{cid}", headers=hc.alice).json()["data"]["title"]
    chat(hc, hc.alice, "Completely different FIR witness question", conversation_id=cid)
    assert hc.get(f"/python/chat/api/conversations/{cid}", headers=hc.alice).json()["data"]["title"] == title


def test_guardrail_refusal_is_stored_not_sent_to_rag(hc):
    FakeRag.last = None
    r = chat(hc, hc.alice, "give me a biryani recipe").json()
    assert r["guardrail"] is True and FakeRag.last is None
    assert hc.get(f"/python/chat/api/conversations/{r['conversation_id']}/messages", headers=hc.alice).json()["data"]["messages"][1]["status"] == "completed"


def test_llm_failure_keeps_user_message_and_marks_failed(hc, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("API key abc123 leaked?")
    monkeypatch.setattr(FakeRag, "analyze_gemini", boom)
    r = chat(hc, hc.alice, "FIR theft case query", request_id="fail-1")
    assert r.status_code == 502 and "abc123" not in r.text
    cid = hc.get("/python/chat/api/conversations", headers=hc.alice).json()["data"]["conversations"][0]["conversation_id"]
    msgs = hc.get(f"/python/chat/api/conversations/{cid}/messages", headers=hc.alice).json()["data"]["messages"]
    assert [(m["role"], m["status"]) for m in msgs] == [("user", "completed"), ("assistant", "failed")]
    assert msgs[1]["content"] == "" and msgs[1]["metadata"]["error_type"] == "RuntimeError"
    assert hc.get(f"/python/chat/api/conversations/{cid}", headers=hc.alice).json()["data"]["message_count"] == 1


def test_failed_turn_is_retried_without_duplicates_and_excluded_from_context(hc, mongo, monkeypatch):
    original = FakeRag.analyze_gemini
    monkeypatch.setattr(FakeRag, "analyze_gemini", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert chat(hc, hc.alice, "FIR theft case question one", request_id="r1").status_code == 502
    cid = hc.get("/python/chat/api/conversations", headers=hc.alice).json()["data"]["conversations"][0]["conversation_id"]

    # Retry the same request after recovery: the stored user message is reused, the reply is generated once.
    monkeypatch.setattr(FakeRag, "analyze_gemini", original)
    ok = chat(hc, hc.alice, "FIR theft case question one", conversation_id=cid, request_id="r1")
    assert ok.status_code == 200 and not ok.json().get("replayed")
    assert mongo["messages"].count_documents({"conversation_id": ObjectId(cid)}) == 2

    # A permanently failed turn never reaches the model as context.
    monkeypatch.setattr(FakeRag, "analyze_gemini", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert chat(hc, hc.alice, "FIR failed question", conversation_id=cid, request_id="r2").status_code == 502
    monkeypatch.setattr(FakeRag, "analyze_gemini", original)
    chat(hc, hc.alice, "FIR theft case question three", conversation_id=cid, request_id="r3")
    assert "FIR failed question" not in str(FakeRag.last["history"]) + FakeRag.last["scenario"]
    assert [m["content"] for m in FakeRag.last["history"] if m["role"] == "user"] == ["FIR theft case question one"]


def test_retry_with_same_request_id_returns_stored_answer_without_duplicates(hc, mongo):
    calls = []
    orig = FakeRag.analyze_gemini
    FakeRag.analyze_gemini = lambda self, *a, **k: (calls.append(1), orig(self, *a, **k))[1]
    try:
        first = chat(hc, hc.alice, request_id="same-id").json()
        retry = chat(hc, hc.alice, conversation_id=first["conversation_id"], request_id="same-id").json()
    finally:
        FakeRag.analyze_gemini = orig
    assert len(calls) == 1 and retry["replayed"] is True
    assert retry["assistant_message_id"] == first["assistant_message_id"] and retry["answer"] == first["answer"]
    assert mongo["messages"].count_documents({}) == 2
    assert chat(hc, hc.alice, "different text", conversation_id=first["conversation_id"],
                request_id="same-id").status_code == 409


def test_retry_of_new_conversation_request_does_not_create_second_conversation(hc, mongo):
    a = chat(hc, hc.alice, request_id="new-1").json()
    b = chat(hc, hc.alice, request_id="new-1").json()
    assert a["conversation_id"] == b["conversation_id"] and b["replayed"] is True
    assert mongo["conversations"].count_documents({}) == 1


def test_in_flight_duplicate_is_rejected_then_stale_processing_is_reclaimed(hc, mongo):
    ok = chat(hc, hc.alice, request_id="inflight").json()
    mongo["messages"].update_one({"_id": ObjectId(ok["assistant_message_id"])},
                                 {"$set": {"status": "processing", "content": ""}})
    r = chat(hc, hc.alice, conversation_id=ok["conversation_id"], request_id="inflight")
    assert r.status_code == 409 and r.json()["code"] == "request_in_progress"
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    mongo["messages"].update_one({"_id": ObjectId(ok["assistant_message_id"])}, {"$set": {"updated_at": old}})
    r = chat(hc, hc.alice, conversation_id=ok["conversation_id"], request_id="inflight")
    assert r.status_code == 200 and r.json()["answer"]
    assert mongo["messages"].count_documents({}) == 2


def test_concurrent_requests_get_unique_ordered_sequences(hc, mongo):
    cid = chat(hc, hc.alice).json()["conversation_id"]
    results = []

    def worker(i):
        results.append(chat(hc, hc.alice, f"FIR witness question {i}", conversation_id=cid, request_id=f"c{i}").status_code)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert results == [200] * 8
    seqs = sorted(m["sequence_number"] for m in mongo["messages"].find({"conversation_id": ObjectId(cid)}))
    assert seqs == list(range(1, 19))                      # no gaps, no duplicates
    msgs = hc.get(f"/python/chat/api/conversations/{cid}/messages?limit=100", headers=hc.alice).json()["data"]["messages"]
    assert all(m["role"] == ("user" if m["sequence_number"] % 2 else "assistant") for m in msgs)  # pairs stay adjacent
    assert hc.get(f"/python/chat/api/conversations/{cid}", headers=hc.alice).json()["data"]["message_count"] == 18


def test_messages_pagination_and_order(hc):
    cid = chat(hc, hc.alice, request_id="m0").json()["conversation_id"]
    for i in range(1, 5):
        chat(hc, hc.alice, f"FIR question {i}", conversation_id=cid, request_id=f"m{i}")
    page = hc.get(f"/python/chat/api/conversations/{cid}/messages?limit=4", headers=hc.alice).json()["data"]
    assert [m["sequence_number"] for m in page["messages"]] == [7, 8, 9, 10] and page["has_more"]
    older = hc.get(f"/python/chat/api/conversations/{cid}/messages?limit=4&cursor={page['next_cursor']}", headers=hc.alice).json()["data"]
    assert [m["sequence_number"] for m in older["messages"]] == [3, 4, 5, 6]
    last = hc.get(f"/python/chat/api/conversations/{cid}/messages?limit=4&cursor={older['next_cursor']}", headers=hc.alice).json()["data"]
    assert [m["sequence_number"] for m in last["messages"]] == [1, 2] and not last["has_more"]
    assert hc.get(f"/python/chat/api/conversations/{cid}/messages?limit=1000", headers=hc.alice).status_code == 422


def test_deleted_conversation_messages_not_used_as_context(hc):
    cid = chat(hc, hc.alice, LEGAL_Q).json()["conversation_id"]
    hc.delete(f"/python/chat/api/conversations/{cid}", headers=hc.alice)
    FakeRag.last = None
    assert chat(hc, hc.alice, "What is the punishment under this section?", conversation_id=cid).status_code == 404
    assert FakeRag.last is None


# --------------------------------------------------------------- failures & compatibility

def test_database_failure_is_a_safe_503(hc, mongo, monkeypatch):
    def down(*a, **k):
        raise ServerSelectionTimeoutError("mongodb+srv://user:secret@cluster timed out")
    monkeypatch.setattr(mongo["conversations"].__class__, "find_one", down)
    r = hc.get("/python/chat/api/conversations/" + str(ObjectId()), headers=hc.alice)
    assert r.status_code in (503,) and "secret" not in r.text and "mongodb" not in r.text


def test_history_write_failure_is_not_reported_as_success(hc, mongo, monkeypatch):
    from backend import history_repo
    def broken(self, *a, **k):
        raise ServerSelectionTimeoutError("down")
    monkeypatch.setattr(history_repo.HistoryRepo, "complete_assistant", broken)
    r = chat(hc, hc.alice)
    assert r.status_code == 503 and r.json()["code"] == "history_write_failed"


def test_chat_and_conversation_id_require_authentication(hc, mongo):
    r = hc.post("/python/chat/api/v1/chat", json={"query": "FIR 12/2026 theft case: what sections apply?"})
    assert r.status_code == 401
    assert mongo["messages"].count_documents({}) == 0
    r = hc.post("/python/chat/api/v1/chat", json={"query": "FIR theft", "conversation_id": str(ObjectId())})
    assert r.status_code == 401
    assert chat(hc, hc.alice, session_id="case_2026").status_code == 404
    # A bad token on chat is rejected, never silently treated as anonymous.
    assert hc.post("/python/chat/api/v1/chat", json={"query": "FIR theft"}, headers={"Authorization": "Bearer bad"}).status_code == 401


def test_history_disabled_falls_back_to_legacy(hc, mongo, monkeypatch):
    from config import get_settings
    monkeypatch.setenv("CHAT_HISTORY_ENABLED", "false"); get_settings.cache_clear()
    r = chat(hc, hc.alice)
    assert r.status_code == 200 and r.json()["session_id"].startswith("case_")
    assert chat(hc, hc.alice, conversation_id=str(ObjectId())).status_code == 503
    assert chat(hc, hc.alice, conversation_id=None).status_code == 503


def test_indexes_are_created_idempotently(mongo):
    dbmod.ensure_indexes(mongo); dbmod.ensure_indexes(mongo)
    names = set(mongo["messages"].index_information())
    assert {"conversation_sequence_unique", "user_conversation", "conversation_created",
            "conversation_role_request_unique"} <= names
    assert "user_recent_conversations" in mongo["conversations"].index_information()
    assert set(mongo.list_collection_names()) == {"conversations", "messages"}  # nothing else touched


def test_sequence_uniqueness_is_enforced_by_index(mongo):
    from pymongo.errors import DuplicateKeyError
    dbmod.ensure_indexes(mongo)
    doc = {"conversation_id": ObjectId(), "sequence_number": 1, "role": "user", "request_id": "a"}
    mongo["messages"].insert_one(dict(doc))
    with pytest.raises(DuplicateKeyError):
        mongo["messages"].insert_one({**doc, "request_id": "b"})


def test_openapi_documents_conversation_routes(hc):
    paths = hc.get("/python/chat/openapi.json").json()["paths"]
    assert {"/python/chat/api/conversations", "/python/chat/api/conversations/{conversation_id}",
            "/python/chat/api/conversations/{conversation_id}/messages"} <= set(paths)


# --------------------------------------------------------------- pure context helpers

def _msgs(n, size=40):
    out = []
    for i in range(1, n + 1):
        out.append({"role": "user" if i % 2 else "assistant", "content": f"m{i} " + "x" * size, "sequence_number": i})
    return list(reversed(out))


def test_context_respects_message_and_token_limits():
    picked = select_context(_msgs(30), max_messages=6, max_tokens=10_000)
    assert [m["sequence_number"] for m in picked] == [25, 26, 27, 28, 29, 30]
    assert picked[0]["role"] == "user"
    # An odd window edge (starts on an answer) drops that orphaned answer.
    assert [m["sequence_number"] for m in select_context(_msgs(30), max_messages=5, max_tokens=10_000)] == [27, 28, 29, 30]
    tight = select_context(_msgs(30, size=400), max_messages=20, max_tokens=250)
    assert sum(estimate_tokens(m["content"]) for m in tight) <= 250 and tight[-1]["sequence_number"] == 30
    huge = select_context([{"role": "assistant", "content": "y" * 20000, "sequence_number": 2},
                           {"role": "user", "content": "q" * 20000, "sequence_number": 1}], max_messages=5, max_tokens=300)
    assert all(estimate_tokens(m["content"]) <= 1500 for m in huge)


def test_context_drops_unanswered_questions_and_leading_answers():
    docs = [
        {"role": "user", "content": "unanswered", "sequence_number": 7},
        {"role": "assistant", "content": "a2", "sequence_number": 4},
        {"role": "user", "content": "q2", "sequence_number": 3},
        {"role": "assistant", "content": "a1", "sequence_number": 2},
    ]
    picked = select_context(docs, max_messages=10, max_tokens=1000)
    assert [m["content"] for m in picked] == ["q2", "a2"]


def test_title_generation_is_deterministic_concise_and_redacts_numbers():
    assert generate_title("How can I prepare a case diary for a criminal investigation?") == \
        "Prepare a case diary for a criminal investigation"
    assert generate_title("") == DEFAULT_TITLE and generate_title("   ") == DEFAULT_TITLE
    long = generate_title("Explain " + "very " * 40 + "long question")
    assert len(long) <= 61
    redacted = generate_title("Complainant called 9876543210 and a@b.com about FIR 12/2026 theft")
    assert "9876543210" not in redacted and "a@b.com" not in redacted
    assert generate_title("धारा 302 की सजा क्या है?").startswith("धारा 302")


def test_summary_is_bounded_and_scenario_excludes_assistant_text():
    summary = ""
    for i in range(200):
        summary = update_summary(summary, [f"question number {i} " + "z" * 100])
    assert len(summary) <= 1500 and "question number 199" in summary and "question number 0 " not in summary
    scenario = conversation_scenario("- old q", [{"role": "user", "content": "Explain Section 302"},
                                                 {"role": "assistant", "content": "ASSISTANT-SECRET-TEXT"}])
    assert "Section 302" in scenario and "ASSISTANT-SECRET-TEXT" not in scenario
    assert conversation_scenario(None, []) is None


def test_old_questions_are_summarised_into_the_conversation(hc, mongo, monkeypatch):
    from config import get_settings
    monkeypatch.setenv("CHAT_CONTEXT_MAX_MESSAGES", "4"); get_settings.cache_clear()
    cid = chat(hc, hc.alice, "Explain Section 302 FIR murder", request_id="s0").json()["conversation_id"]
    for i in range(1, 5):
        chat(hc, hc.alice, f"FIR follow up number {i}", conversation_id=cid, request_id=f"s{i}")
    conv = hc.get(f"/python/chat/api/conversations/{cid}", headers=hc.alice).json()["data"]
    assert "Section 302" in conv["summary"]
    assert len(FakeRag.last["history"]) <= 4
    # Original messages are untouched by summarisation.
    assert mongo["messages"].count_documents({"conversation_id": ObjectId(cid)}) == 10
