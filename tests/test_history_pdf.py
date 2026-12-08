import json
import shutil
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from urllib.parse import parse_qs, urlsplit

import pytest
from bson import ObjectId
from pymongo.errors import ExecutionTimeout

from backend import history_pdf
from backend.blob_signer import worker
from tests.test_chat_history import hc, mongo, users  # noqa: F401


TOKEN = "vercel_blob_rw_teststore_fake"


@pytest.fixture
def history(hc, mongo):
    owner = str(hc.users["alice"])
    cid = ObjectId()
    now = datetime.now(timezone.utc)
    mongo.conversations.insert_one({
        "_id": cid, "user_id": owner, "is_deleted": False, "title": "PDF history",
        "created_at": now, "updated_at": now, "last_message_at": now,
    })

    def upload(state="completed", *, ref=None, record_owner=owner, record_cid=str(cid), result=False):
        new = ref is None
        ref = ref or str(uuid4())
        if new and state != "missing":
            record = {"document_id": ref, "user_id": record_owner, "conversation_id": record_cid,
                      "job_id": ref, "status": "completed", "filename": "FIR.pdf"}
            if state != "legacy":
                record["original_file"] = {
                    "upload_status": state, "storage_provider": "vercel_blob", "storage_store_id": "teststore",
                    "storage_key": f"ocr-documents/{record_owner}/{ref}/original.pdf",
                    "content_type": "application/pdf", "file_size": 425, "last_error": "internal",
                }
            mongo.ocr_documents.insert_one(record)
        seq = mongo.messages.count_documents({"conversation_id": cid}) + 1
        common = {"conversation_id": cid, "user_id": owner, "source": "ocr", "status": "completed",
                  "request_id": f"upload/{seq}", "created_at": now, "updated_at": now}
        mongo.messages.insert_one({
            **common, "role": "user", "type": "file_upload", "sequence_number": seq,
            "references": {"ocr_document_id": ref}, "data": {"filename": "FIR.pdf"},
        })
        if result:
            mongo.messages.insert_one({
                **common, "role": "assistant", "type": "ocr_result", "sequence_number": seq + 1,
                "references": {"ocr_document_id": ref, "job_id": ref},
            })
        return ref

    return f"/python/chat/conversations/{cid}/messages", upload


@pytest.fixture
def signer(monkeypatch):
    monkeypatch.setenv("OCR_ORIGINAL_BLOB_TOKEN", TOKEN)
    batches = []

    def sign(credential, keys):
        assert credential == TOKEN
        batches.append(keys)
        expiry = int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp() * 1000)
        return {k: [f"https://teststore.private.blob.vercel-storage.com/{k}?fake={len(batches)}", expiry]
                for k in keys}

    monkeypatch.setattr(history_pdf, "_sign", sign)
    return batches


def test_raw_page_batched_deduplicated_and_fresh(hc, mongo, history, signer, monkeypatch):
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
    assert len(queries) == len(signer) == 1
    scope, projection = queries[0]
    assert set(scope["document_id"]["$in"]) == {a, b}
    assert scope["user_id"] == str(hc.users["alice"])
    assert set(projection) == {"_id", "document_id", *[
        f"original_file.{field}" for field in ("content_type", "file_size", "upload_status",
                                              "storage_provider", "storage_store_id", "storage_key")
    ]}
    assert len(signer[0]) == 2
    first, second, repeated = [m["data"] for m in messages]
    assert first == repeated
    assert first["file_url"] != second["file_url"]
    assert first["filename"] == "FIR.pdf"
    assert first["file_upload_status"] == "completed"
    assert first["content_type"] == "application/pdf" and first["file_size"] == 425
    assert datetime.fromisoformat(first["file_url_expires_at"]) > datetime.now(timezone.utc)
    fresh = hc.get(url, params=params, headers=hc.alice).json()["data"]["messages"][0]["data"]
    assert parse_qs(urlsplit(fresh["file_url"]).query) != parse_qs(urlsplit(first["file_url"]).query)
    params["cursor"] = page["next_cursor"]
    page = hc.get(url, params=params, headers=hc.alice).json()["data"]
    assert [m["references"]["ocr_document_id"] for m in page["messages"]] == [older]
    assert not page["has_more"]


@pytest.mark.parametrize("state", ["pending", "uploading", "failed", "legacy", "missing", "other-owner", "other-chat"])
def test_unavailable_or_incomplete_history(hc, history, signer, state):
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
    assert not signer
    assert hc.get(url, params={"format": "raw"}, headers=hc.bob).status_code == 404


def test_default_flutter_turn_and_legacy_alias(hc, history, signer):
    url, upload = history
    upload(result=True)
    detail = hc.get(url, headers=hc.alice).json()["data"]
    turn = detail["turns"][0]
    assert turn["request"]["files"] == ["FIR.pdf"]
    assert turn["response"]["data"]["file_url"]
    legacy = hc.get(url.removesuffix("messages") + "messge", headers=hc.alice).json()["data"]
    assert "data" not in legacy["turns"][0]["response"]
    assert len(signer) == 1


@pytest.mark.parametrize("failure", ["missing", "invalid", "rejected", "expired", "mongo", "wrong-key"])
def test_failure_isolated(hc, mongo, history, monkeypatch, failure):
    url, upload = history
    ref = upload()
    credential = {"missing": "", "invalid": "bad"}.get(failure, TOKEN)
    monkeypatch.setenv("OCR_ORIGINAL_BLOB_TOKEN", credential)

    def sign_batch(payload):
        if failure == "rejected":
            return {}
        if failure == "expired":
            key = f"ocr-documents/{hc.users['alice']}/{ref}/original.pdf"
            old = f"https://teststore.private.blob.vercel-storage.com/{key}?expired=1"
            return {"links": {key: [old, 1]}}
        pytest.fail("A disabled or unauthorized signer was called")

    def mongo_error():
        raise ExecutionTimeout("private database details")

    monkeypatch.setattr(history_pdf, "sign_batch", sign_batch)
    if failure == "mongo":
        monkeypatch.setattr(history_pdf, "get_ocr_db", mongo_error)
    if failure == "wrong-key":
        mongo.ocr_documents.update_one({"document_id": ref}, {"$set": {"original_file.storage_key": "other.pdf"}})
    response = hc.get(url, params={"format": "raw"}, headers=hc.alice)
    assert response.status_code == 200
    assert "internal" not in response.text
    data = response.json()["data"]["messages"][0]["data"]
    assert data["file_url"] is None and data["file_upload_status"] == "unavailable"
    assert mongo.ocr_documents.find_one({"document_id": ref})["original_file"]["upload_status"] == "completed"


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


@pytest.fixture
def sdk_control_plane(monkeypatch, tmp_path):
    undici = worker._SCRIPT.parent / "node_modules" / "undici" / "index.js"
    if not undici.exists() or not shutil.which("node"):
        pytest.skip("Install the Blob signer dependencies and Node.js to exercise the SDK")
    preload = tmp_path / "mock-control-plane.mjs"
    preload.write_text(f"import undici from {json.dumps(undici.as_uri())};\n" + """
const agent = new undici.MockAgent();
agent.disableNetConnect();
undici.setGlobalDispatcher(agent);
  agent.get('https://vercel.com').intercept({
    path: '/api/blob/signed-token', method: 'POST',
    headers: { authorization: 'Bearer vercel_blob_rw_teststore_fake' },
  }).reply(200, ({ body }) => {
    const scope = JSON.parse(body);
    if (scope.operations.join() !== 'get' || !scope.pathname.endsWith('/original.pdf')) {
      throw Error('unexpected delegation scope');
    }
    const payload = Buffer.from(JSON.stringify({ ...scope, storeId: 'store_teststore' }));
    return {
      delegationToken: payload.toString('base64url') + '.mock',
      clientSigningToken: 'test-only-delegation-key',
      validUntil: scope.validUntil,
    };
  }, { headers: { 'content-type': 'application/json' } }).persist();
""" + f"await import({json.dumps(worker._SCRIPT.as_uri())});\n", encoding="utf-8")
    monkeypatch.setattr(worker, "_SCRIPT", preload)
    signer = worker.Signer()
    calls = []

    def use_mock_control_plane(payload):
        calls.append(bool(payload["cached"]))
        return signer.exchange(payload)

    monkeypatch.setattr(history_pdf, "sign_batch", use_mock_control_plane)
    monkeypatch.setenv("OCR_ORIGINAL_BLOB_TOKEN", TOKEN)
    try:
        yield calls
    finally:
        signer.close()


def test_official_sdk_private_get_and_cached_delegation(hc, history, sdk_control_plane):
    url, upload = history
    ref = upload()

    def link():
        messages = hc.get(url, params={"format": "raw"}, headers=hc.alice).json()["data"]["messages"]
        return urlsplit(messages[0]["data"]["file_url"] or "")

    first, second = link(), link()
    assert sdk_control_plane == [False, True]
    assert first.netloc == "teststore.private.blob.vercel-storage.com"
    assert first.path == f"/ocr-documents/{hc.users['alice']}/{ref}/original.pdf"
    params = parse_qs(first.query)
    assert {"vercel-blob-delegation", "vercel-blob-signature", "vercel-blob-valid-until"} <= params.keys()
    assert "test-only-delegation-key" not in first.query
    assert first.query != second.query
