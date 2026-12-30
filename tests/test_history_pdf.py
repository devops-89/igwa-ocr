from datetime import datetime, timezone
from uuid import uuid4

import pytest
from bson import ObjectId
from pymongo.errors import ExecutionTimeout

from backend import history_pdf
from backend.blob_signer import worker
from tests.test_chat_history import hc, mongo, users  # noqa: F401


BLOB_BASE = "https://teststore.public.blob.vercel-storage.com"


@pytest.fixture
def history(hc, mongo):
    owner = str(hc.users["alice"])
    cid = ObjectId()
    now = datetime.now(timezone.utc)
    mongo.conversations.insert_one({"tenantId": "br",
        "_id": cid, "user_id": owner, "is_deleted": False, "title": "PDF history",
        "created_at": now, "updated_at": now, "last_message_at": now,
    })

    def upload(state="completed", *, ref=None, record_owner=owner, record_cid=str(cid), result=False):
        new = ref is None
        ref = ref or str(uuid4())
        if new and state != "missing":
            record = {"tenantId": "br", "document_id": ref, "user_id": record_owner, "conversation_id": record_cid,
                      "job_id": ref, "status": "completed", "filename": "FIR.pdf"}
            if state != "legacy":
                record["original_file"] = {
                    "upload_status": state, "storage_url": f"{BLOB_BASE}/{ref}/original.pdf",
                    "content_type": "application/pdf", "file_size": 425, "last_error": "internal",
                }
            mongo.ocr_documents.insert_one(record)
        seq = mongo.messages.count_documents({"conversation_id": cid}) + 1
        common = {"conversation_id": cid, "user_id": owner, "source": "ocr", "status": "completed",
                  "request_id": f"upload/{seq}", "created_at": now, "updated_at": now}
        mongo.messages.insert_one({"tenantId": "br",
            **common, "role": "user", "type": "file_upload", "sequence_number": seq,
            "references": {"ocr_document_id": ref}, "data": {"filename": "FIR.pdf"},
        })
        if result:
            mongo.messages.insert_one({"tenantId": "br",
                **common, "role": "assistant", "type": "ocr_result", "sequence_number": seq + 1,
                "references": {"ocr_document_id": ref, "job_id": ref},
            })
        return ref

    return f"/python/chat/conversations/{cid}/messages", upload


def test_raw_page_batched_deduplicated_and_stable(hc, mongo, history, monkeypatch):
    url, upload = history
    older = upload()
    a, b = upload(), upload()
    upload(ref=a)
    queries = []
    collection = mongo.ocr_documents
    find = type(collection).find

    def observed_find(self, scope, projection=None, *args, **kwargs):
        if self.name == "ocr_documents":
            queries.append((scope, projection))
        return find(self, scope, projection, *args, **kwargs)

    monkeypatch.setattr(type(collection), "find", observed_find)
    params = {"format": "raw", "limit": 3}
    response = hc.get(url, params=params, headers=hc.alice)
    assert response.headers["cache-control"] == "private, no-store"
    page = response.json()["data"]
    messages = page["messages"]
    assert [m["sequence_number"] for m in messages] == [2, 3, 4]
    assert len(queries) == 1
    scope, projection = queries[0]
    assert set(scope["document_id"]["$in"]) == {a, b}
    assert scope["user_id"] == str(hc.users["alice"])
    assert set(projection) == {"_id", "document_id", *[
        f"original_file.{field}" for field in ("content_type", "file_size", "upload_status", "storage_url")
    ]}
    first, second, repeated = [m["data"] for m in messages]
    assert first == repeated
    assert first["file_url"] == f"{BLOB_BASE}/{a}/original.pdf"
    assert second["file_url"] == f"{BLOB_BASE}/{b}/original.pdf"
    assert first["filename"] == "FIR.pdf"
    assert first["file_upload_status"] == "completed"
    assert first["content_type"] == "application/pdf" and first["file_size"] == 425
    assert first["file_url_expires_at"] is None
    fresh = hc.get(url, params=params, headers=hc.alice).json()["data"]["messages"][0]["data"]
    assert fresh == first
    params["cursor"] = page["next_cursor"]
    page = hc.get(url, params=params, headers=hc.alice).json()["data"]
    assert [m["references"]["ocr_document_id"] for m in page["messages"]] == [older]
    assert not page["has_more"]


@pytest.mark.parametrize("state", ["pending", "uploading", "failed", "legacy", "missing", "other-owner", "other-chat"])
def test_unavailable_or_incomplete_history(hc, history, state):
    url, upload = history
    if state == "other-owner":
        upload(record_owner=str(hc.users["bob"]))
    elif state == "other-chat":
        upload(record_cid=str(ObjectId()))
    else:
        upload(state)
    response = hc.get(url, params={"format": "raw"}, headers=hc.alice)
    assert response.status_code == 200
    data = response.json()["data"]["messages"][0]["data"]
    incomplete = state in ("pending", "uploading", "failed")
    assert data["file_upload_status"] == (state if incomplete else "unavailable")
    assert data["file_url"] is None and data["file_url_expires_at"] is None
    assert data["file_size"] == (425 if incomplete else None)
    assert data["content_type"] == ("application/pdf" if incomplete else None)
    assert hc.get(url, params={"format": "raw"}, headers=hc.bob).status_code == 404


def test_default_flutter_turn_and_legacy_alias(hc, mongo, history):
    url, upload = history
    ref = upload(result=True)
    mongo.messages.update_one({"role": "user"}, {"$set": {"data.filename": "Original.pdf"}})
    mongo.ocr_documents.update_one({"document_id": ref}, {"$unset": {"original_file.content_type": ""}})
    detail = hc.get(url, headers=hc.alice).json()["data"]
    turn = detail["turns"][0]
    assert turn["request"]["files"] == [{
        "file_name": "Original.pdf", "file_url": f"{BLOB_BASE}/{ref}/original.pdf",
        "content_type": "application/pdf",
    }]
    assert "data" not in turn["response"]
    legacy = hc.get(url.removesuffix("messages") + "messge", headers=hc.alice).json()["data"]
    assert "data" not in legacy["turns"][0]["response"]
    assert legacy["turns"][0]["request"]["files"] == ["FIR.pdf"]


def test_flutter_multiple_uploads_use_document_ids_in_one_batch(hc, mongo, history, monkeypatch):
    url, upload = history
    first = upload()
    second = upload("pending")
    foreign = upload(record_owner=str(hc.users["bob"]))
    primary = upload("legacy", result=True)
    mongo.messages.update_one({"request_id": "upload/4", "role": "user"}, {"$set": {
        "data.files": [{"filename": "FIR.pdf", "ocr_document_id": ref}
                       for ref in (first, second, foreign, primary)],
    }})
    mongo.messages.update_one({"role": "assistant"}, {"$set": {"data": {
        "file_upload_status": "completed", "file_url": "stale", "content_type": "application/pdf",
        "file_size": 425, "file_url_expires_at": None, "existing": "preserved",
    }}})
    mongo.ocr_documents.update_one({"document_id": second}, {"$set": {
        "original_file.content_type": "application/octet-stream",
    }})
    calls = []
    find = mongo.ocr_documents.find

    def observe(scope, *args, **kwargs):
        if isinstance(scope["document_id"], dict):
            calls.append(scope)
        return find(scope, *args, **kwargs)

    monkeypatch.setattr(mongo.ocr_documents, "find", observe)
    turn, = hc.get(url, headers=hc.alice).json()["data"]["turns"]
    assert turn["request"]["files"] == [
        {"file_name": "FIR.pdf", "file_url": f"{BLOB_BASE}/{first}/original.pdf", "content_type": "application/pdf"},
        {"file_name": "FIR.pdf", "file_url": None, "content_type": "application/octet-stream"},
        {"file_name": "FIR.pdf", "file_url": None, "content_type": "application/pdf"},
        {"file_name": "FIR.pdf", "file_url": None, "content_type": "application/pdf"},
    ]
    assert turn["response"]["data"] == {"existing": "preserved"}
    assert len(calls) == 1 and calls[0]["document_id"]["$in"] == [first, second, foreign, primary]


def test_flutter_empty_files(hc, mongo, history):
    url, upload = history
    ref = upload(result=True)
    mongo.ocr_documents.update_one({"document_id": ref}, {"$unset": {"filename": ""}})
    mongo.messages.update_one({"role": "user"}, {"$unset": {"data.filename": ""}})
    turn, = hc.get(url, headers=hc.alice).json()["data"]["turns"]
    assert turn["request"]["files"] == []


def test_flutter_legacy_filenames_are_preserved_without_guessing_document_ids(hc, mongo, history):
    url, upload = history
    upload(result=True)
    mongo.messages.update_one({"role": "user"}, {"$set": {"data.files": ["FIR.pdf", "FIR.pdf"]}})
    turn, = hc.get(url, headers=hc.alice).json()["data"]["turns"]
    assert turn["request"]["files"] == [
        {"file_name": "FIR.pdf", "file_url": None, "content_type": "application/pdf"},
        {"file_name": "FIR.pdf", "file_url": None, "content_type": "application/pdf"},
    ]


@pytest.mark.parametrize("failure", ["missing-url", "malformed-url", "non-string-url", "mongo"])
def test_failure_isolated(hc, mongo, history, monkeypatch, failure):
    url, upload = history
    ref = upload()
    scope = {"document_id": ref}
    if failure == "mongo":
        def mongo_error():
            raise ExecutionTimeout("private database details")

        monkeypatch.setattr(history_pdf, "get_ocr_db", mongo_error)
    elif failure == "missing-url":
        mongo.ocr_documents.update_one(scope, {"$unset": {"original_file.storage_url": ""}})
    else:
        invalid = {"malformed-url": "https://[", "non-string-url": {"url": "invalid"}}
        mongo.ocr_documents.update_one(scope, {"$set": {"original_file.storage_url": invalid[failure]}})
    response = hc.get(url, params={"format": "raw"}, headers=hc.alice)
    assert response.status_code == 200
    assert "internal" not in response.text
    data = response.json()["data"]["messages"][0]["data"]
    assert data["file_url"] is None and data["file_upload_status"] == "unavailable"
    assert mongo.ocr_documents.find_one(scope)["original_file"]["upload_status"] == "completed"


def test_worker_timeout_retires_stalled_process(monkeypatch):
    from io import StringIO
    from threading import Event
    from types import SimpleNamespace

    stopped = Event()

    class StalledOutput:
        def readline(self):
            stopped.wait()
            return ""

    process = SimpleNamespace(stdin=StringIO(), stdout=StalledOutput(),
                              poll=lambda: None, kill=stopped.set, wait=lambda **kwargs: None)
    monkeypatch.setattr(worker, "_spawn", lambda: process)
    signer = worker.Signer()
    assert signer.exchange({}) == {}
    assert stopped.is_set()
    assert signer.process is None
