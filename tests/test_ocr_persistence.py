import asyncio
import importlib

import pytest
from bson import ObjectId
from pymongo.errors import DuplicateKeyError, OperationFailure, ServerSelectionTimeoutError

from ocr_test_auth import USER_ID, authenticated_client
import main
from services.ocr import gemini_client, service, storage
from services.ocr.schemas import OCRMetadata, OCRResultResponse, OCRUploadResponse
from test_upload_validation import image, part, pdf

TEXT = "पहली पंक्ति\r\nEnglish and Unicode — café\n  अंतिम पंक्ति"


@pytest.fixture
def upload_files(monkeypatch):
    async def ocr(data, mime):
        return {
            "pages": [
                {"page_number": number, "text": TEXT}
                for number in range(1, gemini_client.count_pages(data, mime) + 1)
            ],
        }

    monkeypatch.setattr(gemini_client, "extract_text", ocr)
    return {
        "pdf": [part("sample.pdf", pdf(2), "application/pdf")],
        "single": [part("first.png", image(), "image/png")],
        "multi": [part("first.png", image(), "image/png"), part("second.png", image(), "image/png")],
    }


@pytest.mark.parametrize(("kind", "page_count"), [("pdf", 2), ("single", 1), ("multi", 2)])
def test_upload_and_background_persist_complete_response(
    kind, page_count, upload_files, ocr_collection, monkeypatch,
):
    processing = {}

    async def metadata(job_id, text):
        processing.update(ocr_collection.find_one({"job_id": job_id}))
        return OCRMetadata(application_summary="एक सारांश"), "test-model"

    monkeypatch.setattr(service, "extract_metadata", metadata)
    with authenticated_client(main.app) as client:
        response = client.post("/python/ocr/upload", files=upload_files[kind])
    assert response.status_code == 200
    body = response.json()
    assert set(body) == set(OCRUploadResponse.model_fields)
    assert body["metadata_status"] == "pending" and body["metadata"] is None
    assert body["ocr_data"]["full_text"] == "\n\n".join([TEXT] * page_count)
    assert body["ocr_data"]["pages"] == [
        {"page_number": number, "text": TEXT} for number in range(1, page_count + 1)
    ]

    assert {**{key: processing[key] for key in body}, "metadata_status": "pending"} == body
    assert processing["metadata_status"] == "processing"
    stored = ocr_collection.find_one({"document_id": body["document_id"]})
    assert isinstance(stored["_id"], ObjectId) and stored["_id"] == processing["_id"]
    assert stored["user_id"] == USER_ID and stored["created_at"].utcoffset().total_seconds() == 0
    assert stored["updated_at"] >= stored["created_at"]
    assert stored["metadata_status"] == "completed" and stored["metadata_model"] == "test-model"
    assert stored["ocr_data"] == body["ocr_data"]
    assert stored["message"] == body["message"]

    with pytest.raises(DuplicateKeyError):
        storage.insert(OCRUploadResponse(**body), stored["created_at"], stored["updated_at"], user_id=USER_ID, tenant_id="br")
    asyncio.run(service.process_metadata_background(
        body["job_id"], TEXT, user_id=USER_ID, tenant_id="br", conversation_id=body["conversation_id"],
    ))
    assert ocr_collection.count_documents({}) == 1
    assert ocr_collection.find_one({"_id": stored["_id"]}) == stored
    indexes = ocr_collection.index_information()
    assert indexes["document_id_1"]["unique"]
    assert {"job_id_1", "user_id_1"} <= indexes.keys()

    # Recreate the ASGI app and clear the process-local index initialization cache.
    storage._ensure_indexes.cache_clear()
    with authenticated_client(importlib.reload(main).app) as restarted:
        result = restarted.get(f"/python/ocr/{body['document_id']}").json()
        metadata_result = restarted.get(f"/python/ocr/{body['job_id']}/metadata").json()
        assert restarted.get("/python/ocr/unknown").status_code == 404
        assert restarted.get("/python/ocr/unknown/metadata").status_code == 404
    assert set(result) == set(OCRResultResponse.model_fields)
    assert result["metadata"] == stored["metadata"]
    assert result["ocr_data"] == body["ocr_data"]
    assert metadata_result == {
        "job_id": body["job_id"], "metadata_status": "completed", "metadata": stored["metadata"],
        "metadata_provider": "test-model", "metadata_error": None, "isFir": False,
        "conversation_id": body["conversation_id"],
    }
    assert ocr_collection.find_one({"_id": stored["_id"]}) == stored


@pytest.mark.parametrize("failure", ["provider", "oversize"])
def test_metadata_failure_preserves_ocr(failure, upload_files, ocr_collection, monkeypatch):
    async def metadata(job_id, text):
        return ((None, None) if failure == "provider" else (OCRMetadata(), "model"))

    monkeypatch.setattr(service, "extract_metadata", metadata)
    if failure == "oversize":
        update_one = type(ocr_collection).update_one

        def update(collection, query, changes, **kwargs):
            if collection.name == "ocr_documents" and changes["$set"]["metadata_status"] == "completed":
                raise OperationFailure("oversized document contents", code=17419)
            return update_one(collection, query, changes, **kwargs)

        monkeypatch.setattr(type(ocr_collection), "update_one", update)
    with authenticated_client(main.app) as client:
        response = client.post("/python/ocr/upload", files=upload_files["single"])
        body = response.json()
        status = client.get(f"/python/ocr/{body['job_id']}/metadata").json()
    assert response.status_code == 200
    saved = ocr_collection.find_one({"job_id": body["job_id"]})
    assert saved["status"] == "completed" and saved["ocr_data"]["full_text"] == TEXT
    assert saved["metadata_status"] == status["metadata_status"] == "failed"
    expected_error = ("Metadata extraction could not be completed." if failure == "provider"
                      else "Metadata exceeds MongoDB's document size limit.")
    assert saved["metadata_error"] == status["metadata_error"] == expected_error


@pytest.mark.parametrize(("failure", "expected_code"), [("connect", 503), ("write", 503), ("oversize", 413)])
def test_initial_storage_failure_prevents_success(
    failure, expected_code, upload_files, ocr_collection, monkeypatch, caplog,
):
    async def unexpected_metadata(*args):
        pytest.fail("Metadata ran after an unsuccessful upload")

    def fail_connection():
        raise ServerSelectionTimeoutError("private connection details")

    insert_one = type(ocr_collection).insert_one

    def fail_insert(collection, *args, **kwargs):
        if collection.name == "ocr_documents":
            raise OperationFailure("private write details")
        return insert_one(collection, *args, **kwargs)

    monkeypatch.setattr(service, "extract_metadata", unexpected_metadata)
    if failure == "connect":
        monkeypatch.setattr(storage, "get_mongo_client", fail_connection)
    elif failure == "write":
        monkeypatch.setattr(type(ocr_collection), "insert_one", fail_insert)
    else:
        monkeypatch.setattr(storage, "_MAX_BSON_SIZE", 256)
    with authenticated_client(main.app) as client:
        response = client.post("/python/ocr/upload", files=upload_files["single"])
        if failure == "connect":
            assert client.get("/python/ocr/unknown").status_code == 503
            assert client.get("/python/ocr/unknown/metadata").status_code == 503
    assert response.status_code == expected_code
    assert "private" not in response.text and "private" not in caplog.text
    assert ocr_collection.count_documents({}) == 0
