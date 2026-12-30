"""OCR and Case Diary shared MongoDB contract tests."""
import json
from uuid import uuid4

import pytest
from bson import ObjectId

from backend.history_repo import HistoryRepo, utcnow
from tests.conftest import FakeRag
from tests.test_chat_history import hc, mongo, users  # noqa: F401 (fixtures)

BASE = "/python/chat"
CHAT_PATHS = (f"{BASE}/",)


def conversation(db, owner, **fields):
    oid = ObjectId()
    now = utcnow()
    db.conversations.insert_one({"tenantId": "br",
        "_id": oid, "conversation_id": str(oid), "user_id": owner, "title": "New Conversation",
        "title_source": "auto", "is_deleted": False, "message_count": 0, "next_sequence": 1,
        "created_at": now, "updated_at": now, "last_message_at": None, **fields,
    })
    return oid


def ocr(db, owner, cid, *, filename="report.pdf", text="FIR lists a theft.", status="pending",
        stored_owner=None, stored_cid=None, stored_job=None):
    oid = str(uuid4())
    now = utcnow()
    sequence = HistoryRepo(db).allocate_sequences(owner, cid, 2)
    db.ocr_documents.insert_one({"tenantId": "br",
        "document_id": oid, "job_id": stored_job or oid, "conversation_id": str(stored_cid or cid),
        "user_id": stored_owner or owner, "filename": filename, "status": "completed",
        "ocr_data": {"full_text": text},
        "metadata_status": status, "metadata": {"fir_number": "metadata-marker"},
    })
    base = {"tenantId": "br", "conversation_id": cid, "user_id": owner, "source": "ocr", "status": "completed",
            "request_id": f"ocr/{oid}", "content": "", "created_at": now, "updated_at": now}
    db.messages.insert_many([
        {**base, "role": "user", "type": "file_upload", "sequence_number": sequence,
         "references": {"ocr_document_id": oid}, "data": {"filename": filename}},
        {**base, "role": "assistant", "type": "ocr_result", "sequence_number": sequence + 1,
         "references": {"ocr_document_id": oid, "job_id": oid}, "data": {"metadata_status": status}},
    ])
    return oid


@pytest.mark.parametrize("path", CHAT_PATHS)
@pytest.mark.parametrize("explicit", [False, True])
def test_new_id_is_stored_once_and_message_refs_are_bson(hc, mongo, path, explicit):
    payload = {"query": "Explain this FIR", "request_id": "first", **({"conversation_id": None} if explicit else {})}
    response = hc.post(path, json=payload, headers=hc.alice)
    cid = response.json()["conversation_id"]
    doc = mongo.conversations.find_one()
    assert doc["conversation_id"] == cid == str(doc["_id"])
    assert isinstance(doc["_id"], ObjectId)
    assert mongo.messages.count_documents({"conversation_id": doc["_id"]}) == 2
    assert hc.post(path, json=payload, headers=hc.alice).json()["conversation_id"] == cid
    assert mongo.conversations.count_documents({}) == 1


def test_legacy_id_and_inconsistent_id_handling(hc, mongo):
    owner = str(hc.users["alice"])
    cid = conversation(mongo, owner)
    mongo.conversations.update_one({"_id": cid}, {"$unset": {"conversation_id": ""}})
    response = hc.post(CHAT_PATHS[0], json={"conversation_id": str(cid), "query": "Explain the FIR"}, headers=hc.alice)
    assert response.json()["conversation_id"] == str(cid)
    assert "conversation_id" not in mongo.conversations.find_one({"_id": cid})
    mongo.conversations.update_one({"_id": cid}, {"$set": {"conversation_id": str(ObjectId())}})
    for path in CHAT_PATHS:
        assert hc.post(path, json={"conversation_id": str(cid), "query": "Explain the FIR"}, headers=hc.alice).status_code == 409
    detail = f"{BASE}/conversations/{cid}"
    for method, path, fields in [("GET", detail, {}), ("GET", f"{detail}/messages", {}),
                                 ("PATCH", detail, {"json": {"title": "No"}}), ("DELETE", detail, {})]:
        assert hc.request(method, path, headers=hc.alice, **fields).status_code == 409
    assert hc.get(detail, headers=hc.bob).status_code == 404
    assert mongo.messages.count_documents({}) == 2


def test_null_activity_pagination_across_module_rows(hc, mongo):
    owner = str(hc.users["alice"])
    ids = [conversation(mongo, owner) for _ in range(3)]
    mongo.conversations.update_one({"_id": ids[0]}, {"$set": {"last_message_at": utcnow()}})
    cursor = None
    seen = []
    for _ in ids:
        response = hc.get(f"{BASE}/conversations", headers=hc.alice,
                          params={"limit": 1, **({"cursor": cursor} if cursor else {})})
        data = response.json()
        seen.append(data["data"][0]["conversation_id"])
        cursor = data.get("next_cursor")
    assert seen == list(map(str, [ids[0], ids[2], ids[1]]))
    assert cursor is None


def test_latest_ocr_metadata_is_used_without_copying_or_writing_ocr(hc, mongo):
    owner = str(hc.users["alice"])
    cid = conversation(mongo, owner)
    oid = ocr(mongo, owner, cid)
    for status in ("pending", "processing", "failed", "skipped", "completed"):
        mongo.ocr_documents.update_one({"document_id": oid}, {"$set": {"metadata_status": status}})
        before = mongo.ocr_documents.find_one({"document_id": oid})
        response = hc.post(CHAT_PATHS[0], json={"conversation_id": str(cid), "query": "Summarize this FIR."}, headers=hc.alice)
        assert response.status_code == 200 and response.json()["conversation_id"] == str(cid)
        rows = json.loads(FakeRag.last["ocr_context"])
        assert rows[0]["metadata_status"] == status and "FIR lists a theft" in rows[0]["text_excerpt"]
        assert ("metadata-marker" in FakeRag.last["ocr_context"]) == (status == "completed")
        assert "FIR lists a theft" not in FakeRag.last["scenario"] and "FIR lists a theft" not in response.text
        assert mongo.ocr_documents.find_one({"document_id": oid}) == before
    assert mongo.messages.count_documents({"source": "ocr"}) == 2
    doc = mongo.conversations.find_one()
    assert doc.get("document_id") is None and doc.get("case_context") is None
    assert doc["message_count"] == 12 and doc["next_sequence"] == 13
    assert hc.post(CHAT_PATHS[0], headers=hc.alice, json={
        "conversation_id": str(cid), "query": "Summarize this FIR.", "document_id": oid,
    }).status_code == 404


def test_document_selection_and_scope_ignore_cross_tenant_or_mismatched_records(hc, mongo):
    owner = str(hc.users["alice"])
    cid = conversation(mongo, owner)
    old = ocr(mongo, owner, cid, filename="alpha.pdf", text="Alpha FIR fact. " * 3000)
    ocr(mongo, owner, cid, filename="bravo.pdf", text="Bravo FIR fact.")
    ocr(mongo, owner, cid, filename="foreign.pdf", text="foreign-user-secret", stored_owner=str(hc.users["bob"]))
    ocr(mongo, owner, cid, filename="foreign-conversation.pdf", text="foreign-conversation-secret", stored_cid=ObjectId())
    ocr(mongo, owner, cid, filename="wrong-job.pdf", text="wrong-job-secret", stored_job=str(uuid4()))
    for question, names in [
        ("Summarize FIR alpha.pdf", {"alpha.pdf"}),
        ("Compare FIR alpha.pdf and bravo.pdf", {"alpha.pdf", "bravo.pdf"}),
        ("Compare all documents in this FIR", {"alpha.pdf", "bravo.pdf"}),
    ]:
        response = hc.post(CHAT_PATHS[0], json={"conversation_id": str(cid), "query": question}, headers=hc.alice)
        assert response.status_code == 200
        context = FakeRag.last["ocr_context"]
        rows = json.loads(context)
        assert {row["filename"] for row in rows} == names
        assert "secret" not in context
        assert any(row["ocr_document_id"] == old and row["text_truncated"] for row in rows)
    FakeRag.last = None
    assert hc.post(CHAT_PATHS[0], json={"conversation_id": str(cid), "query": "Summarize the FIR"}, headers=hc.bob).status_code == 404
    assert FakeRag.last is None


def test_ocr_facts_do_not_enable_an_unrelated_question(hc, mongo):
    owner = str(hc.users["alice"])
    cid = conversation(mongo, owner)
    ocr(mongo, owner, cid)
    FakeRag.last = None
    response = hc.post(CHAT_PATHS[0], json={
        "conversation_id": str(cid), "query": "Give me a biryani recipe.",
    }, headers=hc.alice)
    assert response.status_code == 200 and response.json()["guardrail"] is True
    assert FakeRag.last is None
