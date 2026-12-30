"""Centralized timeline regression tests. No live providers or databases."""
from datetime import datetime, timezone

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo.errors import ServerSelectionTimeoutError

from backend.auth import AuthenticatedUser
from backend.history_repo import HistoryRepo
from backend.history_schema import TimelineEvent
from backend.history_service import record_event
from backend.service import APIError
from tests.conftest import FakeRag
from tests.test_chat_history import LEGAL_Q, hc, mongo, users  # noqa: F401 (fixtures)

BASE = "/python/chat"
CHAT_PATHS = [f"{BASE}/"]


@pytest.mark.parametrize("path", CHAT_PATHS)
def test_new_chat_and_continuation(hc, mongo, path):
    first = hc.post(path, headers=hc.alice, json={
        "query": LEGAL_Q, "conversation_id": None, "source": "Private FIR context for conversation one",
    }).json()
    cid = first["conversation_id"]
    assert first["answer"]
    alternate = path
    continued = hc.post(alternate, headers=hc.alice, json={"query": "What comes next?", "conversation_id": cid})
    assert continued.status_code == 200 and continued.json()["conversation_id"] == cid
    assert "Private FIR context for conversation one" in FakeRag.last["scenario"]
    assert mongo["conversations"].count_documents({}) == 1

    other = hc.post(path, headers=hc.alice, json={"query": LEGAL_Q, "conversation_id": None}).json()
    assert other["conversation_id"] != cid
    assert "Private FIR context for conversation one" not in str(FakeRag.last)
    owner = str(hc.users["alice"])
    assert mongo["conversations"].count_documents({"user_id": owner}) == 2
    for conversation, expected in ((cid, 4), (other["conversation_id"], 2)):
        assert mongo["messages"].count_documents({
            "conversation_id": ObjectId(conversation), "user_id": owner, "type": "text", "source": "chatbot",
        }) == expected


@pytest.mark.parametrize("path", CHAT_PATHS)
@pytest.mark.parametrize("value", ["", " " * 30, "0" * 100, [], {}, 12, False, str(ObjectId())])
def test_invalid_or_nonexistent_id_never_creates(hc, mongo, path, value):
    response = hc.post(path, headers=hc.alice, json={"query": LEGAL_Q, "conversation_id": value})
    assert response.status_code == 404
    assert mongo["conversations"].count_documents({}) == mongo["messages"].count_documents({}) == 0


def test_create_route_removed_and_auth_still_precedes_writes(hc, mongo):
    path = f"{BASE}/conversations"
    assert hc.post(path, headers=hc.alice, json={}).status_code == 405
    assert hc.get(path, headers=hc.alice).json()["data"] == []
    paths = hc.get("/openapi.json").json()["paths"]
    assert set(paths[path]) == {"get"}
    for chat_path in CHAT_PATHS:
        assert "post" in paths[chat_path]
        assert hc.post(chat_path, json={"query": LEGAL_Q, "conversation_id": None}).status_code == 401
        assert hc.post(chat_path, headers=hc.alice, json={"query": " ", "conversation_id": None}).status_code == 422
        assert hc.post(chat_path, headers=hc.alice, json={
            "query": LEGAL_Q, "conversation_id": None, "session_id": "legacy",
        }).status_code == 400
    assert mongo["conversations"].count_documents({}) == mongo["messages"].count_documents({}) == 0


def test_failure_exposes_id_and_retry_repairs_count_without_model_reexecution(hc, mongo, monkeypatch):
    original = HistoryRepo.touch

    def fail_after_completion(repo, owner, cid, **kwargs):
        if repo.message_count(owner, cid) == 2:
            raise ServerSelectionTimeoutError("temporary")
        original(repo, owner, cid, **kwargs)

    payload = {"query": LEGAL_Q, "conversation_id": None, "request_id": "recoverable"}
    with monkeypatch.context() as patch:
        patch.setattr(HistoryRepo, "touch", fail_after_completion)
        response = hc.post(CHAT_PATHS[0], json=payload, headers=hc.alice)
    assert response.status_code == 503
    cid = response.json()["conversation_id"]
    assert hc.get(f"{BASE}/conversations/{cid}", headers=hc.alice).json()["data"]["message_count"] == 2
    FakeRag.last = None
    replay = hc.post(CHAT_PATHS[0], json={**payload, "conversation_id": cid}, headers=hc.alice).json()
    assert replay["replayed"] and replay["conversation_id"] == cid and FakeRag.last is None
    assert mongo["conversations"].find_one({"_id": ObjectId(cid)})["message_count"] == 2


def test_model_failure_id_and_unmodified_request_recovery(hc, monkeypatch):
    body = {"query": LEGAL_Q, "conversation_id": None, "request_id": "first-send"}
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise RuntimeError("provider unavailable")
        patch.setattr(FakeRag, "analyze_gemini", fail)
        failure = hc.post(CHAT_PATHS[0], json=body, headers=hc.alice)
    assert failure.status_code == 502
    cid = failure.json()["conversation_id"]
    result = hc.post(CHAT_PATHS[0], json=body, headers=hc.alice).json()
    assert result["conversation_id"] == cid
    changed = hc.post(CHAT_PATHS[0], headers=hc.alice, json={**body, "source": "changed case facts"})
    assert changed.status_code == 409
    assert hc.delete(f"{BASE}/conversations/{cid}", headers=hc.alice).status_code == 200
    assert hc.post(CHAT_PATHS[0], json=body, headers=hc.alice).status_code == 404


def test_authorized_late_association_preserves_existing_links(hc, mongo):
    alice = str(hc.users["alice"])
    case_a = mongo["cases"].insert_one({"tenantId": "br", "createdById": alice}).inserted_id
    case_b = mongo["cases"].insert_one({"tenantId": "br", "createdById": alice}).inserted_id
    private_case = mongo["cases"].insert_one({"tenantId": "br", "createdById": str(hc.users["bob"])}).inserted_id
    document = mongo["evidences"].insert_one({"tenantId": "br", "caseId": str(case_a)}).inserted_id
    second_document = mongo["evidences"].insert_one({"tenantId": "br", "caseId": str(case_a)}).inserted_id
    cid = hc.post(CHAT_PATHS[0], headers=hc.alice, json={"query": LEGAL_Q}).json()["conversation_id"]
    payload = {"query": LEGAL_Q, "conversation_id": cid}
    assert hc.post(CHAT_PATHS[0], headers=hc.alice, json={**payload, "case_id": str(private_case)}).status_code == 404
    assert hc.post(CHAT_PATHS[0], headers=hc.alice, json={**payload, "case_id": str(case_a)}).status_code == 200
    assert hc.post(CHAT_PATHS[0], headers=hc.alice, json={**payload, "document_id": str(document)}).status_code == 200
    assert hc.post(CHAT_PATHS[0], headers=hc.alice, json={**payload, "document_id": str(second_document)}).status_code == 409
    assert hc.post(CHAT_PATHS[0], headers=hc.alice, json={**payload, "case_id": str(case_b)}).status_code == 409
    doc = mongo["conversations"].find_one({"_id": ObjectId(cid)})
    assert (doc["case_id"], doc["document_id"], doc["message_count"]) == (str(case_a), str(document), 6)
    assert hc.delete(f"{BASE}/conversations/{cid}", headers=hc.alice).status_code == 200
    assert mongo["cases"].find_one({"_id": case_a}) and mongo["evidences"].find_one({"_id": document})


def test_extended_timeline_and_historical_rows_are_readable_after_app_restart(hc, mongo, monkeypatch):
    from api import create_app

    clock = datetime(2025, 1, 1, tzinfo=timezone.utc)
    date = [clock]
    monkeypatch.setattr("backend.history_repo.utcnow", lambda: date[0])
    owner = AuthenticatedUser(str(hc.users["alice"]), "bihar", "br")
    ocr = TimelineEvent(role="assistant", type="ocr_result", source="ocr", status="completed",
                        content="Private module display", data={"pages": 2}, references={"ocr_id": "stored-id"})
    first = record_event(owner, None, ocr, operation_id="upload-1")
    assert first == record_event(owner, None, ocr, operation_id="upload-1")
    cid = first["conversation_id"]
    pending = TimelineEvent(role="user", type="diary_request", source="case_diary", status="pending")
    record_event(owner, cid, pending, operation_id="diary-1")
    date[0] = clock.replace(day=2)
    assert hc.post(CHAT_PATHS[0], headers=hc.alice, json={"query": LEGAL_Q, "conversation_id": cid}).status_code == 200
    assert "Private module display" not in str(FakeRag.last)
    # Historical chat messages lack the timeline fields.
    mongo["messages"].update_many({"source": "chatbot"}, {"$unset": {
        key: "" for key in ("type", "source", "data", "references", "request_fingerprint")
    }})
    with TestClient(create_app()) as restarted:
        response = restarted.get(f"{BASE}/conversations/{cid}/messages?format=raw", headers=hc.alice)
        entries = response.json()["data"]["messages"]
        assert [entry["sequence_number"] for entry in entries] == [1, 2, 3, 4]
        assert entries[0]["created_at"] == entries[1]["created_at"]
        assert (entries[0]["type"], entries[0]["source"], entries[0]["data"], entries[0]["references"]) == (
            "ocr_result", "ocr", {"pages": 2}, {"ocr_id": "stored-id"},
        )
        assert entries[1]["status"] == "pending"
        assert entries[2]["type"] == "text" and entries[2]["source"] == "chatbot"
        detail = restarted.get(f"{BASE}/conversations/{cid}", headers=hc.alice).json()["data"]
        assert detail["last_message_at"].startswith("2025-01-02") and detail["message_count"] == 3
    with pytest.raises(APIError) as forbidden:
        record_event(AuthenticatedUser(str(hc.users["bob"]), "bihar", "br"), cid, ocr, operation_id="bad")
    assert forbidden.value.status_code == 404


def test_reclaimed_worker_cannot_overwrite_or_fail_the_current_reply(hc, mongo, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from threading import Event

    entered = Event()
    release = Event()
    original = FakeRag.analyze_gemini

    def first_model_call(self, *args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
            return "Superseded model answer", [], None
        return original(self, *args, **kwargs)

    monkeypatch.setattr(FakeRag, "analyze_gemini", first_model_call)
    payload = {"query": LEGAL_Q, "conversation_id": None, "request_id": "reclaimed"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(hc.post, CHAT_PATHS[0], headers=hc.alice, json=payload)
        try:
            assert entered.wait(5)
            assert hc.post(CHAT_PATHS[0], headers=hc.alice, json=payload).status_code == 409
            mongo["messages"].update_one({"role": "assistant"}, {
                "$set": {"updated_at": datetime.now(timezone.utc) - timedelta(hours=1)},
            })
            winner = hc.post(CHAT_PATHS[0], headers=hc.alice, json=payload)
            assert winner.status_code == 200
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 409

    cid = winner.json()["conversation_id"]
    messages = hc.get(f"{BASE}/conversations/{cid}/messages?format=raw", headers=hc.alice).json()["data"]["messages"]
    assert len(messages) == 2 and messages[1]["content"] == winner.json()["answer"]
    assert mongo["conversations"].count_documents({}) == 1
    assert mongo["conversations"].find_one({"_id": ObjectId(cid)})["message_count"] == 2
