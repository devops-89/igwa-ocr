import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pymongo.errors import ServerSelectionTimeoutError

from config.settings import get_settings
from main import app
from ocr_test_auth import OTHER_USER_ID, USER_ID, bearer
from services.ocr import original_spool as spool, original_worker as worker, storage
from services.ocr.schemas import OCRUploadResponse
from test_ocr_auth import pipeline  # noqa: F401
from test_ocr_history import post
from test_upload_validation import part, pdf


@pytest.fixture
def enabled(monkeypatch, tmp_path):
    settings = get_settings()
    monkeypatch.setattr(settings, "ocr_original_spool_dir", str(tmp_path / "spool"))
    monkeypatch.setattr(settings, "ocr_original_blob_token", SecretStr("vercel_blob_rw_store123_fake"))
    return settings


class Blob:
    store_id = "store123"

    def __init__(self, error=None):
        self.error = error
        self.calls = []
        self.deleted = []

    async def put(self, key, payload):
        self.calls.append((key, payload))
        if self.error:
            raise self.error

    async def delete(self, key):
        self.deleted.append(key)


def connect(settings):
    return closing(spool.connect(settings.ocr_original_spool_dir))


def step(db, blob):
    return asyncio.run(worker.process_one(db, blob))


def flush_staging():
    spool._staging.submit(lambda: None).result(timeout=10)


def read_job(db, document_id):
    return db.execute("SELECT * FROM uploads WHERE document_id=?", (document_id,)).fetchone()


def test_storage_before_ocr_and_chat_reference(enabled, pipeline, mock_mongo):
    payload = pdf(1)
    result = pipeline[0].return_value
    blob = Blob()

    async def run_ocr(data, mime, document_id, settings):
        flush_staging()
        with connect(enabled) as db:
            assert await worker.process_one(db, blob)
            assert await worker.process_one(db, blob)
            assert read_job(db, document_id)["status"] == "completed"
        assert mock_mongo.Igwa.ocr_documents.count_documents({}) == 0
        return result

    pipeline[0].side_effect = run_ocr
    response = post(files=[part("sample.pdf", payload, "application/pdf")])
    assert response.status_code == 200
    body = response.json()
    document_id = body["document_id"]
    key = f"ocr-documents/{USER_ID}/{document_id}/original.pdf"
    with connect(enabled) as db:
        worker.update_job(db, document_id, due=0)
        assert step(db, blob)
        assert not step(db, blob)
        assert read_job(db, document_id) is None
    document = mock_mongo.Igwa.ocr_documents.find_one({"document_id": document_id})
    assert document["original_file"]["storage_key"] == key
    assert document["original_file"]["upload_status"] == "completed"
    assert document["ocr_data"] == body["ocr_data"]
    assert blob.calls == [(key, payload)]
    assert mock_mongo.Igwa.messages.count_documents({"references.ocr_document_id": document_id}) == 2
    with TestClient(app) as client:
        assert client.get(f"/python/ocr/{document_id}", headers=bearer(OTHER_USER_ID)).status_code == 404
        assert "original_file" not in client.get(f"/python/ocr/{document_id}", headers=bearer()).json()


def test_ocr_returns_during_real_sixty_second_upload(enabled, pipeline, ocr_collection):
    started = Event()
    uploaded = Event()
    blob = Blob()
    result = pipeline[0].return_value

    async def slow_put(key, payload):
        started.set()
        await asyncio.sleep(60)
        uploaded.set()

    blob.put = slow_put

    async def run_ocr(*args):
        assert started.wait(10)
        return result

    pipeline[0].side_effect = run_ocr

    def consume():
        with connect(enabled) as db:
            deadline = time.monotonic() + 10
            while not step(db, blob):
                assert time.monotonic() < deadline
                time.sleep(0.02)
            step(db, blob)

    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(consume)
        response = post()
        assert response.status_code == 200 and not uploaded.is_set()
        assert set(response.json()) == set(OCRUploadResponse.model_fields)
        assert ocr_collection.find_one({"document_id": response.json()["document_id"]})
        future.result(timeout=70)
    assert uploaded.is_set()
    assert ocr_collection.find_one({"document_id": response.json()["document_id"]})["original_file"][
        "upload_status"] == "completed"


@pytest.mark.parametrize(("error", "recover"), [
    (httpx.ConnectError("offline"), False),
    (worker.BlobError("BlobHTTP403"), False),
    (httpx.WriteTimeout("slow"), True),
    (TimeoutError(), False),
])
def test_cloud_failure_retries_and_response_compatibility(enabled, pipeline, ocr_collection, error, recover):
    response = post()
    assert response.status_code == 200
    body = response.json()
    assert set(body) == set(OCRUploadResponse.model_fields)
    document_id = body["document_id"]
    original_record = ocr_collection.find_one({"document_id": document_id})
    flush_staging()
    blob = Blob(error)
    with connect(enabled) as db:
        assert step(db, blob)
        job = read_job(db, document_id)
        assert job["due"] > time.time() and job["status"] == "pending"
        if recover:
            blob.error = None
        for _ in range(1 if recover else worker.MAX_ATTEMPTS - 1):
            worker.update_job(db, document_id, due=0)
            assert step(db, blob)
        terminal = read_job(db, document_id)
        assert terminal["payload"] is None
        assert terminal["status"] == ("completed" if recover else "failed")
        assert step(db, blob)
        assert read_job(db, document_id) is None
    record = ocr_collection.find_one({"document_id": document_id})
    assert {key: value for key, value in record.items() if key != "original_file"} == original_record
    assert record["original_file"]["retry_count"] == (1 if recover else worker.MAX_ATTEMPTS - 1)
    assert len({key for key, _ in blob.calls}) == 1


def test_concurrent_uploads_restart_and_duplicate_execution(enabled, pipeline, ocr_collection):
    with ThreadPoolExecutor(4) as executor:
        results = list(executor.map(lambda _: post(), range(4)))
    assert all(response.status_code == 200 for response in results)
    ids = {response.json()["document_id"] for response in results}
    assert len(ids) == 4
    flush_staging()
    first = next(iter(ids))
    with connect(enabled) as db:
        worker.update_job(db, first, status="uploading", attempts=1, store_id=Blob.store_id)
    blob = Blob()
    with connect(enabled) as restarted:
        while step(restarted, blob):
            pass
        assert len(blob.calls) == 4
        assert restarted.execute("SELECT count(*) FROM uploads").fetchone()[0] == 0
    for document in ocr_collection.find({"document_id": {"$in": list(ids)}}):
        assert document["original_file"]["upload_status"] == "completed"
        assert document["original_file"]["retry_count"] == int(document["document_id"] == first)


def test_worker_process_death_releases_lock_and_recovers_upload(enabled, pipeline, ocr_collection):
    document_id = post().json()["document_id"]
    flush_staging()
    marker = Path(enabled.ocr_original_spool_dir) / "started"
    script = """
import asyncio
from pathlib import Path
import sys
from config.settings import get_settings
from services.ocr import original_worker as worker

class InterruptedBlob:
    store_id = 'store123'

    def __init__(self, *args):
        pass

    async def put(self, *args):
        Path(sys.argv[2]).touch()
        await asyncio.Event().wait()

worker.PrivateBlob = InterruptedBlob
worker.try_publish = lambda *args: None
settings = get_settings()
settings.ocr_original_spool_dir = sys.argv[1]
asyncio.run(worker.run(settings))
"""
    child = subprocess.Popen([sys.executable, "-c", script, enabled.ocr_original_spool_dir, str(marker)])
    try:
        deadline = time.monotonic() + 15
        while not marker.exists():
            assert child.poll() is None and time.monotonic() < deadline
            time.sleep(0.025)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            asyncio.run(worker.run(enabled))
    finally:
        child.kill()
        child.wait(timeout=10)

    with closing(sqlite3.connect(Path(enabled.ocr_original_spool_dir) / "worker-lock.sqlite3")) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        with connect(enabled) as db:
            assert read_job(db, document_id)["status"] == "uploading"
            blob = Blob()
            assert step(db, blob) and step(db, blob) and not step(db, blob)
    assert ocr_collection.find_one({"document_id": document_id})["original_file"]["retry_count"] == 1
    assert len(blob.calls) == 1


def test_registration_failure_preserves_result(enabled, pipeline, ocr_collection, monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(spool, "register", fail)
    response = post()
    flush_staging()
    assert response.status_code == 200
    assert "event=ocr_original_registration_failed" in caplog.text
    assert "original_file" not in ocr_collection.find_one({"document_id": response.json()["document_id"]})


def test_mongo_outage_reconciles_without_reupload(enabled, pipeline, ocr_collection, monkeypatch):
    document_id = post().json()["document_id"]
    flush_staging()
    blob = Blob()

    def offline(*args, **kwargs):
        raise ServerSelectionTimeoutError("test outage")

    with connect(enabled) as db:
        with monkeypatch.context() as patch:
            patch.setattr(storage, "update_original_file", offline)
            assert step(db, blob) and step(db, blob)
            assert read_job(db, document_id)["status"] == "completed"
            assert read_job(db, document_id)["payload"] is None
        worker.update_job(db, document_id, due=0)
        assert step(db, blob) and not step(db, blob)
    assert len(blob.calls) == 1
    assert ocr_collection.find_one({"document_id": document_id})["original_file"]["upload_status"] == "completed"


def test_concurrent_metadata_writes_and_ownership(enabled, pipeline, ocr_collection):
    body = post().json()
    document_id = body["document_id"]
    flush_staging()
    assert not storage.update_original_file(document_id, user_id=OTHER_USER_ID, original_file={})
    assert "original_file" not in ocr_collection.find_one({"document_id": document_id})
    assert storage.find("document_id", document_id, user_id=USER_ID).document_id == document_id

    def consume():
        with connect(enabled) as db:
            blob = Blob()
            while step(db, blob):
                pass

    with ThreadPoolExecutor(2) as executor:
        upload = executor.submit(consume)
        metadata = executor.submit(ocr_collection.update_one, {"document_id": document_id},
                                   {"$set": {"metadata.application_summary": "updated"}})
        upload.result()
        assert metadata.result().matched_count == 1
    record = ocr_collection.find_one({"document_id": document_id})
    assert record["metadata"]["application_summary"] == "updated"
    assert record["original_file"]["upload_status"] == "completed"


def test_orphan_cleanup_and_disk_quota(enabled, monkeypatch):
    monkeypatch.setattr(enabled, "ocr_original_spool_max_mb", 1)
    with pytest.raises(BufferError):
        spool.register(enabled, "too-big", USER_ID, "doc.pdf", b"x" * (1024**2 + 1))
    spool.register(enabled, "orphan", USER_ID, "doc.pdf", pdf(1))
    blob = Blob()
    with connect(enabled) as db:
        step(db, blob)
        worker.update_job(db, "orphan", created=time.time() - worker.ORPHAN_GRACE - 1)
        step(db, blob)
        assert read_job(db, "orphan") is None
    assert blob.deleted == [f"ocr-documents/{USER_ID}/orphan/original.pdf"]


def test_vercel_private_request_contract_and_deadline(enabled, monkeypatch):
    payload = pdf(1)
    key = f"ocr-documents/{USER_ID}/doc/original.pdf"
    monkeypatch.setattr(enabled, "ocr_original_blob_upload_timeout", 0.05)

    should_timeout = True

    async def handle(request):
        assert request.url.host == "vercel.com"
        assert request.method == "PUT" and request.url.params["pathname"] == key
        assert request.headers["x-vercel-blob-access"] == "private"
        assert request.headers["x-vercel-blob-store-id"] == "store123"
        assert request.headers["x-add-random-suffix"] == "0"
        assert request.content == payload
        if should_timeout:
            await asyncio.sleep(0.1)
        return httpx.Response(200, json={
            "pathname": key, "url": f"https://store123.private.blob.vercel-storage.com/{key}",
        })

    async def run():
        nonlocal should_timeout
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            blob = worker.PrivateBlob(enabled, client)
            with pytest.raises(TimeoutError):
                await blob.put(key, payload)
            should_timeout = False
            await blob.put(key, payload)
            enabled.ocr_original_blob_token = SecretStr("invalid")
            with pytest.raises(worker.BlobError, match="InvalidBlobCredentials"):
                await worker.PrivateBlob(enabled, client).put(key, payload)

    asyncio.run(run())
