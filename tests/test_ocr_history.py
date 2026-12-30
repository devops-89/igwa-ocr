import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pymongo.errors import OperationFailure

from config.settings import get_settings
from main import app
from ocr_test_auth import OTHER_USER_ID, USER_ID, bearer, token
from services.ocr import gemini_client, groq_client, history, service
from services.ocr.schemas import OCRMetadata
from test_ocr_auth import TEXT, pipeline, stored_document
from test_upload_validation import image, part, pdf

URL = "/python/ocr/upload"


def post(cid=None, *, headers=None, files=None):
    data = {} if cid is None else {"conversation_id": cid}
    with TestClient(app) as client:
        return client.post(URL, headers=bearer() if headers is None else headers, data=data,
                           files=files or [part("sample.pdf", pdf(1), "application/pdf")])


def existing(db, **changes):
    now = datetime.now(timezone.utc)
    oid = db.conversations.insert_one({
        "user_id": USER_ID, "tenantId": "br", "is_deleted": False,
        "title": "New Conversation", "title_source": "default",
        "created_at": now, "updated_at": now, "last_message_at": now, "message_count": 0,
        "next_sequence": 1, "document_id": None, "case_id": None, **changes,
    }).inserted_id
    return str(oid)


def test_new_continuing_and_independent_conversations(pipeline, mock_mongo):
    db = mock_mongo.Igwa
    body = post().json()
    cid = body["conversation_id"]
    assert post(cid.upper()).json()["conversation_id"] == cid
    assert post().json()["conversation_id"] != cid
    assert db.conversations.count_documents({"user_id": USER_ID}) == 2
    conversation = db.conversations.find_one({"_id": ObjectId(cid)})
    assert conversation["conversation_id"] == str(conversation["_id"]) == cid
    assert conversation["document_id"] is conversation["case_id"] is None
    assert conversation["message_count"] == 4 and conversation["next_sequence"] == 5
    assert conversation["created_at"] <= conversation["last_message_at"] <= conversation["updated_at"]
    messages = list(db.messages.find({"conversation_id": ObjectId(cid)}).sort("sequence_number"))
    assert [m["type"] for m in messages] == ["file_upload", "ocr_result"] * 2
    assert [m["role"] for m in messages] == ["user", "assistant"] * 2
    assert [m["sequence_number"] for m in messages] == [1, 2, 3, 4]
    assert all(m["source"] == "ocr" and m["user_id"] == USER_ID and m["status"] == "completed" for m in messages)
    assert messages[1]["references"] == {"ocr_document_id": body["document_id"], "job_id": body["job_id"]}
    assert messages[0]["request_id"] == messages[1]["request_id"] == f"ocr/{body['document_id']}"
    assert messages[1]["data"] == {"metadata_status": "completed"}
    assert TEXT not in messages[1]["content"]
    assert db.ocr_documents.find_one({"document_id": body["document_id"]})["conversation_id"] == cid


def test_old_chatbot_and_case_diary_conversations_are_compatible(pipeline, mock_mongo):
    db = mock_mongo.Igwa
    case_id = db.cases.insert_one({"createdById": ObjectId(USER_ID), "tenantId": "br", "firNumber": "123"}).inserted_id
    chatbot = existing(db, title="My existing chat", title_source="manual")
    diary = existing(db, case_id=str(case_id), title="Case diary", title_source="auto")
    for cid in (chatbot, diary):
        response = post(cid)
        assert response.status_code == 200 and response.json()["conversation_id"] == cid
        saved = db.conversations.find_one({"_id": ObjectId(cid)})
        assert "conversation_id" not in saved
    assert db.conversations.find_one({"_id": ObjectId(diary)})["case_id"] == str(case_id)
    assert db.conversations.count_documents({}) == 2


@pytest.mark.parametrize(("bad_id", "expected"), [
    ("malformed", 404), ("empty", 404), ("literal_null", 404), ("missing", 404),
    ("deleted", 404), ("foreign", 404), ("conflicting_id", 409),
    ("foreign_case", 404), ("evidence", 409), ("unstamped_evidence", 404), ("ambiguous_form", 404),
])
def test_invalid_conversations_do_not_run_ocr_or_write(bad_id, expected, pipeline, mock_mongo):
    db = mock_mongo.Igwa
    cid = {
        "malformed": "invalid", "empty": "", "literal_null": "null", "missing": str(ObjectId()),
    }.get(bad_id)
    if bad_id == "deleted":
        cid = existing(db, is_deleted=True)
    if bad_id == "foreign":
        cid = existing(db, user_id=OTHER_USER_ID)
    if bad_id == "conflicting_id":
        cid = existing(db, conversation_id=str(ObjectId()))
    if bad_id in {"foreign_case", "evidence", "unstamped_evidence"}:
        owner = OTHER_USER_ID if bad_id == "foreign_case" else USER_ID
        case_id = str(db.cases.insert_one({"createdById": owner, "tenantId": "br"}).inserted_id)
        if bad_id.endswith("evidence"):
            stamp = {"tenantId": "br"} if bad_id == "evidence" else {}
            db.evidences.insert_one({"caseId": case_id, "evidenceId": "evidence-ref", **stamp})
        cid = existing(db, case_id=case_id, document_id="evidence-ref" if bad_id.endswith("evidence") else None)
    initial = list(db.conversations.find({}))
    if bad_id == "ambiguous_form":
        response = post(files=[part("sample.pdf", pdf(1), "application/pdf"),
                               ("conversation_id", (None, str(ObjectId()))),
                               ("conversation_id", (None, str(ObjectId())))])
    else:
        response = post(cid)
    assert response.status_code == expected
    pipeline[0].assert_not_called()
    assert list(db.conversations.find({})) == initial
    assert db.messages.count_documents({}) == db.ocr_documents.count_documents({}) == 0


@pytest.mark.parametrize(("number", "station"), [("200/2026", "First"), ("100/2026", "Second")])
def test_conflicting_fir_case_leaves_existing_conversation_untouched(number, station, pipeline, mock_mongo):
    db = mock_mongo.Igwa
    ocr = pipeline[0]
    data, model, provider, _ = ocr.return_value
    ocr.return_value = (data, model, provider, OCRMetadata(
        document_class="FIR", fir_number=number, police_station=station,
    ))
    case_id = db.cases.insert_one({
        "createdById": USER_ID, "tenantId": "br", "firNumber": "100/2026", "policeStation": {"en": "First"},
    }).inserted_id
    cid = existing(db, case_id=str(case_id))
    assert post(cid).status_code == 409
    assert db.conversations.find_one({"_id": ObjectId(cid)})["next_sequence"] == 1
    assert db.messages.count_documents({}) == db.ocr_documents.count_documents({}) == 0


def test_gets_are_read_only_and_legacy_ids_are_null(pipeline, mock_mongo):
    body = post().json()
    stored_document(document_id="legacy")
    db = mock_mongo.Igwa
    snapshots = [list(collection.find({})) for collection in (db.conversations, db.messages, db.ocr_documents)]
    with TestClient(app) as client:
        for _ in range(2):
            for suffix in ("", "/metadata"):
                path = f"/python/ocr/{body['document_id']}{suffix}"
                assert client.get(path, headers=bearer()).json()["conversation_id"] == body["conversation_id"]
                assert client.get(path, headers=bearer(OTHER_USER_ID)).status_code == 404
                assert client.get(f"/python/ocr/legacy{suffix}", headers=bearer()).json()["conversation_id"] is None
    assert [list(collection.find({})) for collection in (db.conversations, db.messages, db.ocr_documents)] == snapshots


@pytest.mark.parametrize("title_source", ["auto", "manual"])
def test_background_retry_updates_existing_result_and_preserves_manual_title(title_source, pipeline, mock_mongo):
    db = mock_mongo.Igwa
    pipeline[1].return_value = None, None
    cid = existing(db, title="Manually named" if title_source == "manual" else "New Conversation",
                   title_source=title_source)
    body = post(cid).json()
    assert body["metadata_status"] == "pending"
    message_filter = {"conversation_id": ObjectId(cid), "type": "ocr_result"}
    failed = db.messages.find_one(message_filter)
    assert failed["data"]["metadata_status"] == "failed"
    assert db.ocr_documents.find_one({"document_id": body["document_id"]})["ocr_data"]["full_text"] == TEXT
    pipeline[1].return_value = OCRMetadata(document_class="FIR", fir_number="123/2026"), "model"
    for _ in range(2):
        asyncio.run(service.process_metadata_background(body["job_id"], TEXT, user_id=USER_ID, tenant_id="br", conversation_id=cid))
    updated = db.messages.find_one(message_filter)
    assert updated["_id"] == failed["_id"] and updated["data"]["metadata_status"] == "completed"
    assert db.messages.count_documents({}) == 2
    assert pipeline[1].call_count == 2
    saved = db.conversations.find_one({"_id": ObjectId(cid)})
    assert saved["title"] == ("Manually named" if title_source == "manual" else "FIR 123/2026")


def test_background_does_not_recreate_or_update_deleted_conversation(pipeline, mock_mongo):
    db = mock_mongo.Igwa

    async def metadata(*args):
        assert db.messages.find_one({"role": "assistant"})["data"]["metadata_status"] == "pending"
        db.conversations.update_one({"user_id": USER_ID}, {"$set": {"is_deleted": True}})
        return OCRMetadata(document_class="FIR", fir_number="123"), "model"

    pipeline[1].side_effect = metadata
    body = post().json()
    assert db.conversations.count_documents({}) == 1
    assert db.conversations.find_one({"_id": ObjectId(body["conversation_id"])})["is_deleted"]
    assert db.messages.find_one({"role": "assistant"})["data"]["metadata_status"] == "pending"
    assert db.ocr_documents.find_one({"document_id": body["document_id"]})["metadata_status"] == "completed"


def test_late_fir_mismatch_keeps_case_link_and_title(pipeline, mock_mongo):
    db = mock_mongo.Igwa
    case_id = db.cases.insert_one({"createdById": USER_ID, "tenantId": "br", "firNumber": "100/2026"}).inserted_id
    cid = existing(db, case_id=str(case_id))
    pipeline[1].return_value = OCRMetadata(document_class="FIR", fir_number="200/2026"), "model"
    response = post(cid)
    assert response.status_code == 200
    saved = db.conversations.find_one({"_id": ObjectId(cid)})
    assert saved["case_id"] == str(case_id) and saved["title"] == "New Conversation"
    assert db.messages.find_one({"type": "ocr_result"})["data"]["metadata_status"] == "completed"
    assert db.ocr_documents.find_one({"document_id": response.json()["document_id"]})["metadata"]["fir_number"] == "200/2026"


def test_concurrent_uploads_continue_sequence_after_existing_chat(pipeline, mock_mongo):
    db = mock_mongo.Igwa
    cid = existing(db, message_count=1, next_sequence=2)
    db.messages.insert_one({
        "conversation_id": ObjectId(cid), "user_id": USER_ID, "tenantId": "br",
        "status": "completed", "sequence_number": 1,
        "role": "user", "request_id": "example-chat",
    })
    with ThreadPoolExecutor(max_workers=3) as executor:
        responses = list(executor.map(post, [cid] * 3))
    assert [r.status_code for r in responses] == [200] * 3
    messages = list(db.messages.find({"conversation_id": ObjectId(cid)}).sort("sequence_number"))
    assert [m["sequence_number"] for m in messages] == list(range(1, 8))
    assert messages[1]["request_id"] == messages[2]["request_id"]
    saved = db.conversations.find_one({"_id": ObjectId(cid)})
    assert saved["message_count"] == 7 and saved["next_sequence"] == 8


@pytest.mark.parametrize("kind", ["pdf", "images"])
def test_provider_fallback_records_one_turn_for_multi_page_upload(kind, monkeypatch, mock_mongo):
    gemini = AsyncMock(side_effect=service.GeminiOCRError("mock failure"))
    groq = AsyncMock(return_value={"pages": [{"page_number": 1, "text": "one"}, {"page_number": 2, "text": "two"}]})
    monkeypatch.setattr(gemini_client, "extract_text", gemini)
    monkeypatch.setattr(groq_client, "extract_text", groq)
    monkeypatch.setattr(service, "extract_metadata", AsyncMock(return_value=(None, None)))
    files = [part("multi.pdf", pdf(2), "application/pdf")] if kind == "pdf" else [
        part("first.png", image(), "image/png"), part("second.png", image(), "image/png"),
    ]
    response = post(files=files)
    assert response.status_code == 200 and response.json()["ocr_data"]["full_text"] == "one\n\ntwo"
    assert response.json()["ocr_provider"] == "groq"
    gemini.assert_awaited_once()
    groq.assert_awaited_once()
    assert mock_mongo.Igwa.conversations.count_documents({}) == 1
    assert mock_mongo.Igwa.messages.count_documents({}) == 2


@pytest.mark.parametrize(("problem", "status"), [("auth", 401), ("csrf", 403), ("file", 400), ("history_disabled", 503)])
def test_preconditions_do_not_create_history(problem, status, pipeline, mock_mongo, monkeypatch):
    headers = {"Authorization": "Bearer invalid"} if problem == "auth" else bearer()
    if problem == "csrf":
        headers = {"Cookie": f"accessToken={token()}"}
    if problem == "history_disabled":
        monkeypatch.setattr(get_settings(), "chat_history_enabled", False)
    files = [part("bad.pdf", b"invalid", "application/pdf")] if problem == "file" else None
    assert post(headers=headers, files=files).status_code == status
    pipeline[0].assert_not_called()
    assert mock_mongo.Igwa.conversations.count_documents({}) == 0
    assert mock_mongo.Igwa.messages.count_documents({}) == 0


@pytest.mark.parametrize(("failure", "status"), [("ocr", 502), ("transaction", 503)])
def test_failures_return_safe_header_for_existing_conversation_only(failure, status, pipeline, mock_mongo, monkeypatch):
    db = mock_mongo.Igwa
    cid = existing(db)
    if failure == "ocr":
        pipeline[0].side_effect = HTTPException(502, "OCR provider failed to process the document")
    else:
        def unavailable(callback):
            raise OperationFailure("private connection details", code=20)

        monkeypatch.setattr(history, "_transaction", unavailable)
    response = post(cid)
    assert response.status_code == status and response.headers["X-Conversation-ID"] == cid
    assert "private" not in response.text
    new = post()
    assert new.status_code == status and "X-Conversation-ID" not in new.headers
    pipeline[1].assert_not_called()
    assert db.conversations.count_documents({}) == 1
    assert db.messages.count_documents({}) == db.ocr_documents.count_documents({}) == 0


def test_openapi_describes_optional_multipart_conversation_and_response_ids():
    schema = app.openapi()
    upload = schema["paths"][URL]["post"]
    form = upload["requestBody"]["content"]["multipart/form-data"]["schema"]
    fields = schema["components"]["schemas"][form["$ref"].split("/")[-1]]
    assert set(fields["properties"]) == {"file", "conversation_id"}
    assert fields["required"] == ["file"]
    assert {"401", "403", "404", "409", "503"} <= upload["responses"].keys()
    assert "conversation_id" in schema["components"]["schemas"]["OCRUploadResponse"]["required"]
    for name in ("OCRResultResponse", "MetadataStatusResponse"):
        assert "conversation_id" in schema["components"]["schemas"][name]["properties"]
