"""Exercise the local OCR and Diary persistence adapters against the chatbot test API."""

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest

from backend.history_repo import utcnow
from backend.resource_access import _case_filter
from tests.conftest import FakeRag
from tests.test_chat_history import hc, mongo, users  # noqa: F401 (fixtures)

WORKSPACE = Path(__file__).resolve().parents[2]


def _module(monkeypatch, name, **attrs):
    module = ModuleType(name)
    module.__dict__.update(attrs)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _load(monkeypatch, name, path):
    module = _module(monkeypatch, name, __file__=str(path), __package__=name.rpartition(".")[0])
    exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
    return module


@pytest.mark.parametrize("legacy", [False, True])
def test_local_adapters_share_one_ocr_chat_diary_progress_evidence_timeline(hc, mongo, monkeypatch, legacy):
    ocr_dir = WORKSPACE / "Igwa_ocr" / "services" / "ocr"
    diary_dir = WORKSPACE / "igwa_diary" / "igwa_diary"
    if not (ocr_dir / "history.py").is_file() or not (diary_dir / "history.py").is_file():
        pytest.skip("Local OCR and Case Diary source checkouts are required for the adapter integration test")

    _module(monkeypatch, "services", __path__=[])
    ocr_package = _module(monkeypatch, "services.ocr", __path__=[])
    _module(monkeypatch, "config.database", get_mongo_client=lambda: mongo.client)
    _module(monkeypatch, "config.settings", get_settings=lambda: SimpleNamespace(
        chat_history_enabled=True, mongodb_db_name="Igwa",
    ))
    policy = ocr_package.legacy_bihar = _load(monkeypatch, "services.ocr.legacy_bihar", ocr_dir / "legacy_bihar.py")
    schemas = _load(monkeypatch, "services.ocr.schemas", ocr_dir / "schemas.py")
    storage = _load(monkeypatch, "services.ocr.storage", ocr_dir / "storage.py")
    ocr_package.storage = storage
    ocr_history = _load(monkeypatch, "services.ocr.history", ocr_dir / "history.py")
    monkeypatch.setattr(storage, "_collection", lambda: mongo.ocr_documents)
    monkeypatch.setattr(ocr_history, "_db", lambda: mongo)
    # Mongomock has no sessions. Run the production persistence callback against the isolated database.
    monkeypatch.setattr(ocr_history, "_transaction", lambda callback: callback(None))

    package = _module(monkeypatch, "igwa_diary", __path__=[])
    states = package.state_config = _load(monkeypatch, "igwa_diary.state_config", diary_dir / "state_config.py")
    package.legacy_bihar = _load(monkeypatch, "igwa_diary.legacy_bihar", diary_dir / "legacy_bihar.py")
    scoped = _load(monkeypatch, "igwa_diary.tenant_db", diary_dir / "tenant_db.py")
    owner = str(hc.users["alice"])
    if legacy:
        import jwt
        import time
        from backend import auth
        from tests.test_chat_history import SECRET
        monkeypatch.setenv("IGWA_LEGACY_BIHAR_USER_IDS", owner)
        mongo.users.update_one({"_id": hc.users["alice"]}, {"$unset": {"state": "", "stateIsoCode": ""}})
        token = jwt.encode(dict(sub=owner, exp=int(time.time())+300, tokenVersion=3), SECRET)
        hc.alice = {"Authorization": "Bearer " + token}
        user = auth.verify_access_token(token)
        assert user.legacy
        auth.actor.set(user)
        policy.legacy_user.set(owner)
    states.actor.set(states.Actor(owner, "br", legacy))
    scoped_db = scoped.ScopedDatabase(mongo, _case_filter)
    package.database = _module(monkeypatch, "igwa_diary.database", get_db=lambda: scoped_db,
                               case_access_filter=_case_filter, get_mongo_client=lambda: mongo.client,
                               get_db_name=lambda: mongo.name)
    if legacy:
        # Feed the same signed bytes to the three production verifiers.
        import asyncio
        from fastapi import Request
        from pydantic import SecretStr
        monkeypatch.setenv("DIARY_JWT_ACCESS_SECRET", SECRET)
        monkeypatch.setenv("DIARY_JWT_USER_CLAIM", "sub")
        monkeypatch.setenv("DIARY_JWT_ALGORITHM", "HS256")
        diary_auth = _load(monkeypatch, "igwa_diary.auth", diary_dir / "auth.py")
        request = Request({"type": "http", "method": "GET", "headers": [
            (b"authorization", hc.alice["Authorization"].encode())]})
        assert asyncio.run(diary_auth.require_user(request)) == owner
        assert request.state.legacy and request.state.tenant_id == "br"
        settings = SimpleNamespace(jwt_secret=SecretStr(SECRET), jwt_algorithm="HS256", jwt_user_claim="sub",
            diary_jwt_type_claim="", diary_jwt_access_type="", diary_jwt_access_key_only=True,
            diary_jwt_required_claims="", jwt_issuer=None, jwt_audience=None, jwt_token_version_claim="tokenVersion")
        monkeypatch.setattr(sys.modules["config.settings"], "get_auth_settings", lambda: settings, raising=False)
        ocr_auth = _load(monkeypatch, "services.ocr.auth", ocr_dir / "auth.py")
        monkeypatch.setattr(ocr_auth, "get_mongo_client", lambda: {"Igwa": mongo})
        assert ocr_auth._check_user(ocr_auth._decode(token)) == (owner, "br")
    diary_history = _load(monkeypatch, "igwa_diary.history", diary_dir / "history.py")
    monkeypatch.setattr(diary_history.DiaryHistory, "transaction", staticmethod(lambda callback: callback(None)))

    owner = str(hc.users["alice"])
    upload = ocr_history.resolve(owner, "br", None)
    doc_id = str(uuid4())
    output = schemas.OCRUploadResponse(
        conversation_id=upload.id, document_id=doc_id, job_id=doc_id, filename="fir.pdf",
        status="completed", ocr_model="stub-provider", ocr_data={"full_text": "FIR records a stolen motorcycle."},
        metadata_status="pending",
    )
    ocr_history.persist_upload(upload, output, utcnow(), utcnow())
    for status in ("processing", "completed"):
        ocr_history.finish_metadata(
            doc_id, user_id=owner, tenant_id="br", conversation_id=output.conversation_id,
            metadata_status=schemas.MetadataStatus(status),
            metadata={"fir_number": "12/2026"} if status == "completed" else None,
            isFir=status == "completed",
        )
    if legacy:
        for collection in (mongo.conversations, mongo.messages, mongo.ocr_documents):
            assert collection.find_one()["tenantId"] == "br"
            collection.update_many({}, {"$unset": {"tenantId": ""}})
    stored_ocr = mongo.ocr_documents.find_one({"document_id": doc_id})

    response = hc.post("/python/chat/", json={
        "conversation_id": output.conversation_id, "query": "Summarize this FIR.",
    }, headers=hc.alice)
    assert response.status_code == 200 and response.json()["conversation_id"] == output.conversation_id
    context = json.loads(FakeRag.last["ocr_context"])[0]
    assert "stolen motorcycle" in context["text_excerpt"] and context["metadata"]["fir_number"] == "12/2026"

    case = {"tenantId": "br", "_id": hc.users["alice"], "createdById": owner, "firNumber": "12/2026"}
    url = "https://test.public.blob.vercel-storage.com/cases/locked.pdf"
    diary_url = "https://test.public.blob.vercel-storage.com/diaries/locked.pdf"
    case["casePdfUrl"] = url
    if legacy:
        case.pop("tenantId")
    else:
        case["templateVersion"] = "v1"
    mongo.cases.insert_one(case)
    case_id = str(case["_id"])
    diary = diary_history.DiaryHistory.resolve(owner, output.conversation_id, case=case)
    evidence = mongo.evidences.insert_one({"tenantId": "br", "caseId": case_id}).inserted_id
    diary_id = str(mongo.case_diaries.insert_one({"tenantId": "br", "caseId": case_id, "diaryNo": 1, "isLocked": True,
                                                    "pdfUrl": diary_url}).inserted_id)
    operations = [
        ("generation", ("text", "diary_generated"), {"case_id": case_id}),
        ("progress", ("progress_request", "progress_added"), {"case_id": case_id}),
        ("evidence", ("evidence_upload", "evidence_added"), {"case_id": case_id, "evidence_id": str(evidence)}),
        ("lock/" + diary_id, ("text", "diary_locked"), {"case_id": case_id, "diary_id": diary_id}),
    ]
    for operation_id, (request_type, result_type), refs in operations:
        lock = result_type == "diary_locked"
        data = {"is_locked": True, "status": "LOCKED", "pdf_download_url": url} if lock else {}
        events = [
            ("user", request_type, operation_id, refs, {}),
            ("assistant", result_type, "Case Diary locked successfully." if lock else f"{operation_id} completed",
             {**refs, "diary_id": diary_id}, data),
        ]
        assert diary.record(operation_id, case_id, events)
        if lock:
            assert diary.record(operation_id, case_id, events)

    assert diary.record_paraphrase("rewrite-1", "Original text.", "Rewritten text.") == "Rewritten text."
    flutter_path = f"/python/chat/conversations/{output.conversation_id}/messages"
    timeline_path = f"{flutter_path}?format=raw"
    timeline = hc.get(timeline_path, headers=hc.alice).json()["data"]["messages"]
    assert [row["type"] for row in timeline] == [
        "file_upload", "ocr_result", "text", "text", "text", "diary_generated", "progress_request",
        "progress_added", "evidence_upload", "evidence_added", "text", "diary_locked", "paraphrase", "paraphrase",
    ]
    assert [row["sequence_number"] for row in timeline] == list(range(1, 15))
    assert [row["content"] for row in timeline[-2:]] == ["Original text.", "Rewritten text."]
    assert [row["source"] for row in timeline[-2:]] == ["paraphrase", "paraphrase"]
    page = hc.get(flutter_path, params={"format": "raw", "limit": 2}, headers=hc.alice).json()["data"]
    assert page["messages"] == timeline[-2:]
    older = hc.get(flutter_path, params={"format": "raw", "limit": 2, "cursor": page["next_cursor"]}, headers=hc.alice)
    assert older.json()["data"]["messages"] == timeline[-4:-2]
    detail = hc.get(flutter_path, headers=hc.alice).json()["data"]
    assert [turn["action"] for turn in detail["turns"]] == [
        "ocr", "chat", "create_case_diary", "case_progress", "upload_evidence", "lock_diary", "paraphrase",
    ]
    details = {"diary_id": diary_id, "diaryNo": "01", "isDiaryLocked": True}
    for operation in detail["turns"][2:6]:
        assert operation["response"]["diary_details"] == details
    locked = detail["turns"][-2]
    assert locked["request"] == {"conversation_id": output.conversation_id, "diary_id": diary_id}
    assert locked["response"] == {
        "diary_details": details,
        "success": True, "conversation_id": output.conversation_id, "case_id": case_id,
        "diary_id": diary_id, "diary_number": "01", "isDiaryLocked": True, "entry_id": None,
        "pdf_download_url": diary_url, "message": "Case Diary locked successfully.",
    }
    turn = detail["turns"][-1]
    assert turn["request"]["text"] == "Original text."
    assert turn["response"]["data"]["paraphrased_text"] == "Rewritten text."
    assert hc.get(flutter_path, headers=hc.bob).status_code == 404
    assert timeline[1]["data"]["metadata_status"] == "completed"
    assert hc.get(timeline_path, headers=hc.bob).status_code == 404
    assert mongo.conversations.count_documents({}) == 1
    doc = mongo.conversations.find_one()
    assert doc["case_id"] == case_id and doc["document_id"] is None and doc["message_count"] == 14
    assert mongo.ocr_documents.find_one({"document_id": doc_id}) == stored_ocr

    mongo.case_diaries.update_one({"caseId": case_id}, {"$set": {"isLocked": False}})
    unverified = hc.get(flutter_path, headers=hc.alice).json()["data"]
    assert all(turn["action"] != "lock_diary" for turn in unverified["turns"])

    diary_first = diary_history.DiaryHistory.resolve(owner, None, case=case)
    diary_record = mongo.conversations.find_one({"_id": diary_first.conversation_id})
    assert diary_record.get("conversation_id", str(diary_record["_id"])) == str(diary_record["_id"])
    continued = hc.post("/python/chat/", headers=hc.alice, json={
        "conversation_id": str(diary_first.conversation_id), "query": "Which witnesses should police interview?",
    })
    assert continued.status_code == 200 and continued.json()["conversation_id"] == str(diary_first.conversation_id)
    assert mongo.conversations.count_documents({}) == 2
