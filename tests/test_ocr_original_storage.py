import asyncio
from contextlib import asynccontextmanager
from time import perf_counter

import httpx
import pytest
from pydantic import SecretStr
from pymongo.errors import ServerSelectionTimeoutError

from config.settings import get_settings
from main import app
from ocr_test_auth import OTHER_USER_ID, USER_ID, bearer
from services.ocr import original_upload as uploads, storage
from test_ocr_auth import pipeline  # noqa: F401
from test_upload_validation import pdf


@pytest.fixture
def enabled(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "blob_read_write_token", SecretStr("vercel_blob_rw_store123_fake"))
    monkeypatch.setattr(uploads, "RETRY_DELAYS", (0, 0))
    return settings


@asynccontextmanager
async def api():
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, app.state.original_uploads


async def post(client, payload, user=USER_ID):
    return await client.post("/python/ocr/upload", headers=bearer(user),
                             files={"file": ("fir.pdf", payload, "application/pdf")})


async def drain(manager):
    tasks = tuple(manager.tasks.values())
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=5)
        assert not pending
    assert not manager.tasks and manager.retained_bytes == 0


def blob_url(key):
    return f"https://store123.public.blob.vercel-storage.com/{key}"


@pytest.mark.parametrize("finishes_first", [True, False])
def test_pdf_round_trip(enabled, pipeline, monkeypatch, mock_mongo, tmp_path, finishes_first):
    payload = pdf(1)
    result = pipeline[0].return_value
    requests = []
    ocr_bytes = []
    mongo = mock_mongo.Igwa.ocr_documents
    real_client = httpx.AsyncClient

    async def exercise():
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def put(request):
            key = request.url.params["pathname"]
            assert request.url.host == "vercel.com"
            assert request.method == "PUT"
            assert request.headers["authorization"] == "Bearer vercel_blob_rw_store123_fake"
            assert request.headers["x-vercel-blob-access"] == "public"
            assert request.headers["x-content-type"] == "application/pdf"
            assert request.headers["x-add-random-suffix"] == "0"
            assert await request.aread() == payload
            requests.append(key)
            started.set()
            await release.wait()
            finished.set()
            return httpx.Response(200, json={"pathname": key, "url": blob_url(key)})

        def blob_client(**kwargs):
            assert kwargs["follow_redirects"] is False
            return real_client(transport=httpx.MockTransport(put), **kwargs)

        async def ocr(data, *args):
            ocr_bytes.append(data)
            await started.wait()
            if finishes_first:
                release.set()
                await finished.wait()
                assert mongo.count_documents({}) == 0
            return result

        pipeline[0].side_effect = ocr
        async with api() as (client, manager):
            with monkeypatch.context() as patch:
                patch.setattr(uploads.httpx, "AsyncClient", blob_client)
                response = await asyncio.wait_for(post(client, payload), 5)
                assert response.status_code == 200
                document_id = response.json()["document_id"]
                key = f"ocr-documents/{USER_ID}/{document_id}/original.pdf"
                if not finishes_first:
                    assert not finished.is_set()
                    release.set()
                await drain(manager)
            assert requests == [key]
            assert ocr_bytes == [payload]
            record = mongo.find_one({"document_id": document_id})
            assert record["original_file"] == {
                "filename": "fir.pdf", "storage_provider": "vercel_blob",
                "storage_key": key, "storage_url": blob_url(key), "storage_store_id": "store123",
                "file_size": len(payload), "content_type": "application/pdf", "upload_status": "completed",
                "retry_count": 0, "last_error": None,
                "last_attempt_at": record["original_file"]["last_attempt_at"],
                "uploaded_at": record["original_file"]["uploaded_at"],
            }
            assert record["original_file"]["uploaded_at"] is not None
            assert record["ocr_data"] == response.json()["ocr_data"]
            assert mock_mongo.Igwa.messages.count_documents({"references.ocr_document_id": document_id}) == 2
            assert not storage.update_original_file(document_id, user_id=OTHER_USER_ID, tenant_id="br",
                                                    original_file={"upload_status": "failed"})
            assert (await client.get(f"/python/ocr/{document_id}", headers=bearer(OTHER_USER_ID))).status_code == 404
            owned = await client.get(f"/python/ocr/{document_id}", headers=bearer())
            assert "original_file" not in owned.json()
            assert list(tmp_path.iterdir()) == []

    monkeypatch.chdir(tmp_path)
    asyncio.run(exercise())


@pytest.mark.parametrize("delay", [60, 120])
def test_response_returns_during_slow_upload(enabled, pipeline, monkeypatch, ocr_collection, delay):
    async def exercise():
        started = asyncio.Event()

        async def slow(self, key, payload):
            started.set()
            await asyncio.sleep(delay)
            return blob_url(key)

        monkeypatch.setattr(uploads.PublicBlob, "put", slow)
        async with api() as (client, manager):
            before = perf_counter()
            response = await asyncio.wait_for(post(client, pdf(1)), 5)
            assert response.status_code == 200
            await asyncio.wait_for(started.wait(), 2)
            assert perf_counter() - before < 5
            assert len(manager.tasks) == 1
            assert manager.retained_bytes > 0
        assert not manager.tasks and manager.retained_bytes == 0
        record = ocr_collection.find_one({"document_id": response.json()["document_id"]})
        assert record["original_file"]["last_error"] == "UploadCancelled"

    asyncio.run(exercise())


@pytest.mark.parametrize(("mode", "error", "count"), [
    ("connection", "ConnectError", 3),
    ("invalid", "InvalidBlobCredentials", 0),
    ("unauthorized", "BlobHTTP403", 1),
    ("unexpected_url", "UnexpectedBlobReference", 1),
    ("timeout", "TimeoutError", 3),
    ("crash", "RuntimeError", 1),
    ("retry", None, 2),
])
def test_best_effort_failures(enabled, pipeline, monkeypatch, ocr_collection, caplog, mode, error, count):
    requests = []
    real_client = httpx.AsyncClient

    async def put(request):
        requests.append(request)
        assert request.headers["x-vercel-blob-access"] == "public"
        key = request.url.params["pathname"]
        if mode == "connection" or (mode == "retry" and len(requests) == 1):
            raise httpx.ConnectError("sensitive failure body")
        if mode == "unauthorized":
            return httpx.Response(403, text="sensitive failure body")
        if mode == "timeout":
            await asyncio.sleep(60)
        if mode == "unexpected_url":
            return httpx.Response(200, json={"pathname": key, "url": blob_url(key) + "?unexpected=query"})
        if mode == "crash":
            raise RuntimeError("sensitive failure body")
        return httpx.Response(200, json={"pathname": key, "url": blob_url(key)})

    if mode == "timeout":
        monkeypatch.setattr(enabled, "ocr_original_blob_upload_timeout", 0.02)
    if mode == "invalid":
        monkeypatch.setattr(enabled, "blob_read_write_token", SecretStr("invalid-secret"))

    async def exercise():
        async with api() as (client, manager):
            with monkeypatch.context() as patch:
                patch.setattr(uploads.httpx, "AsyncClient",
                              lambda **kwargs: real_client(transport=httpx.MockTransport(put), **kwargs))
                response = await post(client, pdf(1))
                assert response.status_code == 200
                await drain(manager)
            state = ocr_collection.find_one({"document_id": response.json()["document_id"]})["original_file"]
            assert state["upload_status"] == ("failed" if error else "completed")
            assert state["last_error"] == error
            assert state["retry_count"] == max(0, count - 1)
            assert len(requests) == count
            assert len({request.url for request in requests}) <= 1

    asyncio.run(exercise())
    assert "sensitive failure body" not in caplog.text
    assert "invalid-secret" not in caplog.text
    assert "vercel_blob_rw_store123_fake" not in caplog.text


@pytest.mark.parametrize("limit", ["tasks", "bytes"])
def test_concurrent_upload_bounds(enabled, pipeline, monkeypatch, ocr_collection, limit):
    payload = pdf(1)
    monkeypatch.setattr(uploads, "MAX_ACTIVE", 2 if limit == "tasks" else 4)
    monkeypatch.setattr(uploads, "MAX_BYTES", 2 * len(payload) if limit == "bytes" else 64 * 1024**2)

    async def exercise():
        release = asyncio.Event()
        active = {}

        async def put(self, key, data):
            active[key] = data
            await release.wait()
            return blob_url(key)

        monkeypatch.setattr(uploads.PublicBlob, "put", put)
        async with api() as (client, manager):
            responses = await asyncio.wait_for(asyncio.gather(
                post(client, payload, USER_ID), post(client, payload, OTHER_USER_ID),
            ), 5)
            rejected = await asyncio.wait_for(post(client, payload), 5)
            assert all(response.status_code == 200 for response in [*responses, rejected])
            assert len(manager.tasks) == len(active) == 2
            assert manager.retained_bytes == 2 * len(payload)
            first = responses[0].json()["document_id"]
            assert manager.offer(enabled, first, USER_ID, "br", "fir.pdf", payload) == (None, None)
            assert ocr_collection.find_one({"document_id": rejected.json()["document_id"]})["original_file"][
                "last_error"] == "UploadCapacity"
            assert {key.split("/")[1] for key in active} == {USER_ID, OTHER_USER_ID}
            release.set()
            await drain(manager)
            assert ocr_collection.count_documents({"original_file.upload_status": "completed"}) == 2

    asyncio.run(exercise())


def test_terminal_mongo_retry_preserves_fields(enabled, pipeline, monkeypatch, ocr_collection):
    terminal_attempts = 0
    update = storage.update_original_file

    async def put(self, key, payload):
        return blob_url(key)

    def flaky(document_id, *, user_id, tenant_id, original_file):
        nonlocal terminal_attempts
        if original_file["upload_status"] == "completed":
            terminal_attempts += 1
            if terminal_attempts == 1:
                ocr_collection.update_one({"document_id": document_id},
                                          {"$set": {"original_file.extra": True}})
                raise ServerSelectionTimeoutError("private Mongo connection details")
        return update(document_id, user_id=user_id, tenant_id=tenant_id, original_file=original_file)

    monkeypatch.setattr(uploads.PublicBlob, "put", put)
    monkeypatch.setattr(storage, "update_original_file", flaky)

    async def exercise():
        async with api() as (client, manager):
            response = await post(client, pdf(1))
            assert response.status_code == 200
            await drain(manager)
            document = ocr_collection.find_one({"document_id": response.json()["document_id"]})
            assert document["original_file"]["extra"]
            assert document["original_file"]["upload_status"] == "completed"
            assert terminal_attempts == 2
            assert not update(document["document_id"], user_id=USER_ID, tenant_id="br", original_file={"upload_status": "uploading"})

    asyncio.run(exercise())


def test_ocr_failure_cancels_transfer(enabled, pipeline, monkeypatch, ocr_collection):
    from fastapi import HTTPException

    async def exercise():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def put(self, key, payload):
            started.set()
            try:
                await asyncio.sleep(120)
            finally:
                cancelled.set()

        async def ocr(*args):
            await started.wait()
            raise HTTPException(502, "simulated OCR failure")

        monkeypatch.setattr(uploads.PublicBlob, "put", put)
        pipeline[0].side_effect = ocr
        async with api() as (client, manager):
            response = await asyncio.wait_for(post(client, pdf(1)), 5)
            assert response.status_code == 502
            await drain(manager)
            assert cancelled.is_set()
            assert ocr_collection.count_documents({}) == 0

    asyncio.run(exercise())
