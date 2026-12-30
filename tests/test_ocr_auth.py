import asyncio
import hmac
import importlib
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pymongo.errors import ServerSelectionTimeoutError

import main
from ocr_test_auth import OTHER_USER_ID, USER_ID, bearer, token
from services.ocr import service, storage
from services.ocr.schemas import MetadataStatus, OCRData, OCRMetadata, OCRPage, OCRResultResponse, OCRStatus, OCRUploadResponse
from test_upload_validation import pdf

UPLOAD = "/python/ocr/upload"
DOCUMENT = "/python/ocr/sample"
METADATA = f"{DOCUMENT}/metadata"
ORIGIN = "https://frontend.example.test"
TEXT = "पहली पंक्ति\nOCR content"


@pytest.fixture
def pipeline(monkeypatch):
    data = OCRData(pages=[OCRPage(page_number=1, text=TEXT)], full_text=TEXT)
    ocr = AsyncMock(return_value=(data, "test-ocr", "gemini", None))
    metadata = AsyncMock(return_value=(OCRMetadata(fir_number="123"), "test-metadata"))
    monkeypatch.setattr(service, "_run_ocr", ocr)
    monkeypatch.setattr(service, "extract_metadata", metadata)
    return ocr, metadata


def stored_document(user_id=USER_ID, document_id="sample", *, job_id=None):
    now = datetime.now(timezone.utc)
    record = OCRResultResponse(
        document_id=document_id, job_id=job_id or document_id, filename="sample.pdf",
        status=OCRStatus.COMPLETED, ocr_model="test", metadata_status=MetadataStatus.PENDING,
        created_at=now, updated_at=now,
    )
    storage.prepare_collection().insert_one({"user_id": user_id, "tenantId": "br", **record.model_dump()})


def upload(client, headers, *, params=None):
    return client.post(
        UPLOAD, headers=headers, params=params,
        files={"file": ("sample.pdf", pdf(1), "application/pdf")},
        data={"user_id": OTHER_USER_ID},
    )


@pytest.mark.parametrize("endpoint", [UPLOAD, DOCUMENT, METADATA])
@pytest.mark.parametrize("case", [
    "missing", "expired", "signature", "malformed", "blank", "no_fallback", "duplicate_headers",
    "folded_headers", "duplicate_cookies", "folded_cookies", "refresh", "nonexistent", "inactive",
    "deleted", "version", "bad_subject", "bad_expiry", "query_token",
])
def test_auth_rejection_precedes_ocr_and_document_access(
    endpoint, case, mock_mongo, ocr_collection, pipeline, monkeypatch,
):
    lookup = Mock(side_effect=AssertionError("Unauthorized OCR lookup"))
    monkeypatch.setattr(storage, "find", lookup)
    cookie = f"accessToken={token()}"
    headers = {
        "missing": [],
        "expired": [("Authorization", f"Bearer {token(exp=1)}")],
        "signature": [("Authorization", f"Bearer {token(secret='a' * 32)}")],
        "malformed": [("Authorization", "Basic value")],
        "blank": [("Authorization", ""), ("Cookie", cookie)],
        "no_fallback": [("Authorization", "Bearer bad"), ("Cookie", cookie)],
        "duplicate_headers": [("Authorization", bearer()["Authorization"])] * 2,
        "folded_headers": [("Authorization", f"Bearer {token()}, Bearer {token()}")],
        "duplicate_cookies": [("Cookie", cookie)] * 2,
        "folded_cookies": [("Cookie", f"{cookie}; unrelated=x, {cookie}")],
        "refresh": [("Authorization", f"Bearer {token(tokenType='refresh')}")],
        "nonexistent": list(bearer("000000000000000000000099").items()),
        "inactive": list(bearer().items()),
        "deleted": list(bearer().items()),
        "version": [("Authorization", f"Bearer {token(tokenVersion=2)}")],
        "bad_subject": [("Authorization", f"Bearer {token('bad-subject')}")],
        "bad_expiry": [("Authorization", f"Bearer {token(exp=str(int(time.time()) + 600))}")],
        "query_token": [],
    }[case]
    if case in {"deleted", "inactive"}:
        account_change = {"deletedAt": datetime.now(timezone.utc)} if case == "deleted" else {"status": "DISABLED"}
        mock_mongo.Igwa.users.update_one({"_id": ObjectId(USER_ID)}, {"$set": account_change})

    params = {"accessToken": token()} if case == "query_token" else None
    with TestClient(main.app) as client:
        response = client.request("POST" if endpoint == UPLOAD else "GET", endpoint, headers=headers, params=params)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    pipeline[0].assert_not_called()
    pipeline[1].assert_not_called()
    lookup.assert_not_called()
    assert ocr_collection.count_documents({}) == 0


@pytest.mark.parametrize(("case", "expected"), [
    ("bearer", 200), ("bearer_invalid_cookie", 200), ("cookie", 200), ("cookie_no_origin", 200),
    ("cookie_missing_pair", 403), ("cookie_missing_header", 403), ("cookie_mismatch", 403),
    ("bearer_with_csrf", 200), ("bearer_missing_header", 403), ("untrusted_origin", 403),
    ("duplicate_origin", 403), ("duplicate_csrf_cookie", 403), ("duplicate_csrf_header", 403),
    ("invalid_csrf_cookie", 403), ("encoded_csrf_cookie", 200),
])
def test_upload_csrf(case, expected, pipeline, monkeypatch, ocr_collection):
    monkeypatch.setitem(main.app.state._state, "ocr_origins", [ORIGIN])
    auth = f"accessToken={token()}"
    csrf = f"{auth}; csrf-token=test"
    headers = {
        "bearer": list(bearer().items()),
        "bearer_invalid_cookie": [*bearer().items(), ("Cookie", "accessToken=invalid")],
        "cookie": [("Cookie", csrf), ("X-CSRF-TOKEN", "test"), ("Origin", ORIGIN)],
        "cookie_no_origin": [("Cookie", csrf), ("X-CSRF-TOKEN", "test")],
        "cookie_missing_pair": [("Cookie", auth)],
        "cookie_missing_header": [("Cookie", csrf)],
        "cookie_mismatch": [("Cookie", csrf), ("X-CSRF-TOKEN", "wrong")],
        "bearer_with_csrf": [*bearer().items(), ("Cookie", csrf), ("X-CSRF-TOKEN", "test")],
        "bearer_missing_header": [*bearer().items(), ("Cookie", csrf)],
        "untrusted_origin": [("Cookie", csrf), ("X-CSRF-TOKEN", "test"), ("Origin", "https://untrusted.test")],
        "duplicate_origin": [("Cookie", csrf), ("X-CSRF-TOKEN", "test"), ("Origin", ORIGIN), ("Origin", ORIGIN)],
        "duplicate_csrf_cookie": [("Cookie", f"{csrf}; csrf-token=test"), ("X-CSRF-TOKEN", "test")],
        "duplicate_csrf_header": [("Cookie", csrf), ("X-CSRF-TOKEN", "test"), ("X-CSRF-TOKEN", "test")],
        "invalid_csrf_cookie": [("Cookie", f"{auth}; csrf-token=%XX"), ("X-CSRF-TOKEN", "%XX")],
        "encoded_csrf_cookie": [("Cookie", f"{auth}; csrf-token=test%2Btoken+literal"), ("X-CSRF-TOKEN", "test+token+literal")],
    }[case]
    with TestClient(main.app) as client:
        response = upload(client, headers, params={"user_id": OTHER_USER_ID})
    assert response.status_code == expected
    if expected == 403:
        pipeline[0].assert_not_called()
        pipeline[1].assert_not_called()
        assert ocr_collection.count_documents({}) == 0
    else:
        pipeline[0].assert_called_once()
        assert set(response.json()) == set(OCRUploadResponse.model_fields)
        saved = ocr_collection.find_one({"document_id": response.json()["document_id"]})
        assert saved["user_id"] == USER_ID and saved["metadata_status"] == "completed"
        assert saved["metadata"]["fir_number"] == "123"


@pytest.mark.parametrize("state,code", [("Bihar", "br"), ("Uttar Pradesh", "up")])
@pytest.mark.parametrize("jwt_upper,db_upper", [(False, False), (True, False), (False, True), (True, True)])
def test_tenant_authentication_and_persistence(
    state, code, jwt_upper, db_upper, pipeline, mock_mongo, ocr_collection,
):
    user_id = "000000000000000000000003"
    jwt_code = code.upper() if jwt_upper else code
    db_code = code.upper() if db_upper else code
    if jwt_upper and db_upper:
        jwt_code, db_code = f" {jwt_code} ", f" {db_code} "
    mock_mongo.Igwa.users.insert_one({
        "_id": ObjectId(user_id), "status": "ACTIVE", "deletedAt": None, "tokenVersion": 1,
        "state": state, "stateIsoCode": db_code, "tenantId": code,
    })
    headers = {"Authorization": f"Bearer {token(user_id, state=state, stateIsoCode=jwt_code)}"}
    with TestClient(main.app) as client:
        response = upload(client, headers)
        assert response.status_code == 200
        body = response.json()
        stored = ocr_collection.find_one({"document_id": body["document_id"]})
        conversation = mock_mongo.Igwa.conversations.find_one({"_id": ObjectId(body["conversation_id"])})
        messages = list(mock_mongo.Igwa.messages.find({"conversation_id": ObjectId(body["conversation_id"])}))
        assert stored["user_id"] == user_id and stored["tenantId"] == code
        assert conversation["user_id"] == user_id and conversation["tenantId"] == code
        assert len(messages) == 2 and all(message["tenantId"] == code for message in messages)
        assert client.get(f"/python/ocr/{body['document_id']}", headers=headers).status_code == 200

        # Even the same authenticated user cannot cross the tenant boundary in storage.
        stored["tenantId"] = "br" if code == "up" else "up"
        ocr_collection.replace_one({"document_id": body["document_id"]}, stored)
        assert client.get(f"/python/ocr/{body['document_id']}", headers=headers).status_code == 404


@pytest.mark.parametrize("account_code", ["XX", " UP ", None, 42, " "])
def test_account_state_code_must_agree_with_bihar_tenant(account_code, mock_mongo, pipeline):
    mock_mongo.Igwa.users.update_one(
        {"_id": ObjectId(USER_ID)}, {"$set": {"stateIsoCode": account_code}},
    )
    with TestClient(main.app) as client:
        assert upload(client, bearer()).status_code == 401
    pipeline[0].assert_not_called()


@pytest.mark.parametrize("claims", [
    {"state": None, "stateIsoCode": None},
    {"state": "uttar pradesh", "stateIsoCode": "br"},
    {"state": "bihar", "stateIsoCode": "xx"},
    {"state": "Bihar", "stateIsoCode": " BR ", "tenantId": "up"},
    {"state": "Uttar Pradesh", "stateIsoCode": "UP"},
    {"state": "uttar pradesh", "stateIsoCode": "up"},
])
def test_tenant_claims_must_match_account(claims, pipeline):
    auth = token(**claims)
    with TestClient(main.app) as client:
        response = client.get(DOCUMENT, headers={"Authorization": f"Bearer {auth}"})
    assert response.status_code == 401
    pipeline[0].assert_not_called()


@pytest.mark.parametrize("failed_metadata", [False, True])
def test_ownership_survives_background_and_app_recreation(failed_metadata, monkeypatch, pipeline, ocr_collection):
    if failed_metadata:
        pipeline[1].return_value = (None, None)
    with TestClient(main.app) as client:
        upload_response = upload(client, bearer())
    assert upload_response.status_code == 200
    body = upload_response.json()
    doc_path = f"/python/ocr/{body['document_id']}"
    job_path = f"/python/ocr/{body['job_id']}/metadata"
    ocr_collection.insert_one({"document_id": "legacy", "job_id": "legacy", "user_id": None})
    ocr_collection.insert_one({"document_id": "missing-owner", "job_id": "missing-owner"})
    stored_document(document_id="different-document", job_id="different-job")
    fresh_app = importlib.reload(main).app
    with TestClient(fresh_app) as client:
        for headers in (bearer(), {"Cookie": f"accessToken={token()}"},
                        {**bearer(), "Cookie": "accessToken=invalid"}):
            document = client.get(doc_path, headers=headers)
            metadata = client.get(job_path, headers=headers)
            assert document.status_code == metadata.status_code == 200
            assert document.headers["cache-control"] == "private, no-store"
            assert set(document.json()) == set(OCRResultResponse.model_fields)
            assert document.json()["ocr_data"]["full_text"] == TEXT
            assert metadata.json()["metadata_status"] == ("failed" if failed_metadata else "completed")
        for path in (doc_path, job_path):
            response = client.get(path, headers=bearer(OTHER_USER_ID))
            assert response.status_code == 404
            assert response.json() == {"detail": "OCR document not found"}
        for name in ("legacy", "missing-owner", "unknown"):
            assert client.get(f"/python/ocr/{name}", headers=bearer()).status_code == 404
            assert client.get(f"/python/ocr/{name}/metadata", headers=bearer()).status_code == 404
        assert client.get("/python/ocr/different-job/metadata", headers=bearer()).status_code == 200
        assert client.get("/python/ocr/different-document/metadata", headers=bearer()).status_code == 404
    saved = ocr_collection.find_one({"document_id": body["document_id"]})
    assert saved["user_id"] == USER_ID and saved["ocr_data"]["full_text"] == TEXT
    assert ocr_collection.count_documents({"document_id": body["document_id"]}) == 1


def test_background_cannot_claim_another_users_pending_record(pipeline, ocr_collection):
    stored_document()
    asyncio.run(service.process_metadata_background("sample", TEXT, user_id=OTHER_USER_ID, tenant_id="br"))
    pipeline[1].assert_not_called()
    assert ocr_collection.find_one({"document_id": "sample"})["metadata_status"] == "pending"


def test_issuer_audience_and_access_only_signing_key(test_auth_settings, monkeypatch):
    stored_document()
    monkeypatch.setattr(test_auth_settings, "jwt_issuer", "account-backend")
    monkeypatch.setattr(test_auth_settings, "jwt_audience", "frontend")
    monkeypatch.setattr(test_auth_settings, "diary_jwt_type_claim", "")
    monkeypatch.setattr(test_auth_settings, "diary_jwt_access_type", "")
    valid = token(iss="account-backend", aud="frontend")
    with TestClient(main.app) as client:
        assert client.get(DOCUMENT, headers={"Authorization": f"Bearer {valid}"}).status_code == 503
        monkeypatch.setattr(test_auth_settings, "diary_jwt_access_key_only", True)
        assert client.get(DOCUMENT, headers={"Authorization": f"Bearer {valid}"}).status_code == 200
        for invalid in (token(iss="wrong", aud="frontend"), token(iss="account-backend", aud="wrong"),
                        token(secret="refresh-signing-secret-for-tests", iss="account-backend", aud="frontend")):
            assert client.get(DOCUMENT, headers={"Authorization": f"Bearer {invalid}"}).status_code == 401


def test_signed_csrf_is_bound_to_user(test_auth_settings, pipeline, monkeypatch):
    secret = "test-csrf-signing-key"
    monkeypatch.setattr(test_auth_settings, "csrf_mode", "signed_token")
    monkeypatch.setattr(test_auth_settings, "csrf_secret", SecretStr(secret))
    expiry, nonce = int(time.time()) + 600, "f" * 32
    signature = hmac.digest(secret.encode(), f"v1:{USER_ID}:{expiry}:{nonce}".encode(), "sha256").hex()
    csrf = f"v1.{expiry}.{nonce}.{signature}"
    with TestClient(main.app) as client:
        for user_id, status in ((USER_ID, 200), (OTHER_USER_ID, 403)):
            headers = {"Cookie": f"accessToken={token(user_id)}; csrf-token={csrf}", "X-CSRF-TOKEN": csrf}
            assert upload(client, headers).status_code == status


def test_user_lookup_outage_returns_503_without_ocr(pipeline, mock_mongo, monkeypatch, caplog):
    def unavailable(*args, **kwargs):
        raise ServerSelectionTimeoutError("private connection details")

    monkeypatch.setattr(type(mock_mongo.Igwa.users), "find_one", unavailable)
    with TestClient(main.app) as client:
        response = upload(client, bearer())
    assert response.status_code == 503
    assert "private connection details" not in response.text + caplog.text
    pipeline[0].assert_not_called()


def test_swagger_health_and_preflight_remain_accessible(test_auth_settings, monkeypatch):
    monkeypatch.setattr(test_auth_settings, "allowed_origins", ORIGIN)
    # Restore main.app when monkeypatch unwinds, after testing a freshly configured app.
    monkeypatch.setattr(main, "app", main.app)
    app = importlib.reload(main).app
    with TestClient(app) as client:
        assert client.get("/docs").status_code == 200
        assert client.get("/python/ocr/health").status_code == 200
        schema = client.get("/openapi.json").json()
        for path, method in ((UPLOAD, "post"), ("/python/ocr/{document_id}", "get"),
                             ("/python/ocr/{job_id}/metadata", "get")):
            operation = schema["paths"][path][method]
            assert operation["security"] == [{"HTTPBearer": []}, {"APIKeyCookie": []}]
            assert "401" in operation["responses"]
        assert schema["components"]["securitySchemes"]["APIKeyCookie"]["name"] == "accessToken"
        assert "403" in schema["paths"][UPLOAD]["post"]["responses"]
        assert schema["paths"][UPLOAD]["post"]["parameters"][0]["name"] == "X-CSRF-TOKEN"
        headers = {"Origin": ORIGIN, "Access-Control-Request-Method": "POST",
                   "Access-Control-Request-Headers": "content-type,x-csrf-token"}
        preflight = client.options(UPLOAD, headers=headers)
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == ORIGIN
        assert preflight.headers["access-control-allow-credentials"] == "true"
        headers["Origin"] = "https://untrusted.test"
        assert "access-control-allow-origin" not in client.options(UPLOAD, headers=headers).headers
