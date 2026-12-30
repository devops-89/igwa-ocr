"""Workflow tests use the real voice authorization and isolated Mongo fixtures."""

import asyncio
import json
from pathlib import Path
import shutil
import subprocess

from bson import ObjectId
from google.genai import types
import pytest

from backend.auth import AuthenticatedUser
from backend.service import APIError
from backend.voice import real_tools, routes, transcript_service, workflow
from backend.voice.diary_result import exact_diary, normalize_diary, url_hash, without_pdf_urls
from backend.voice.session_manager import VoiceSession
from backend.voice.settings import Settings, get_settings
from backend.voice.tool_executor import ToolExecutor
from tests.test_chat_history import auth, hc, make_token, mongo, users
from tests.voice.test_dashboard import BASE as DASHBOARD, ORIGIN as DASHBOARD_ORIGIN, browser, initialize
from tests.voice.test_voice_routes import FakeLive, LIVE, receive_until, voice

APPLICATION = "  सेवा में,\n\n  मैंने मूल आवेदन प्रस्तुत किया।  \n"
DIARY_PDF = "https://Fixture.public.blob.vercel-storage.com/case_diaries/Diary%2fVersion-A.pdf"
CASE_PDF = "https://Fixture.public.blob.vercel-storage.com/case_diaries/Complete%2fV2.pdf"


@pytest.mark.parametrize(("operation", "variant"), [
    ("generate_case_diary", "create"), ("generate_case_diary", "reuse"),
    ("add_case_progress", "opened"), ("add_case_progress", "next"),
    ("lock_diary", "lock"), ("add_case_progress", "missing"), ("generate_case_diary", "failed"),
])
def test_write_pdf_matches_exact_affected_rest_row(flow, monkeypatch, operation, variant):
    user, cid, case, foreign_case, doc, _, _, _, _, build = flow
    orchestration, _ = build()
    affected, other = str(ObjectId()), str(ObjectId())
    details = {"diary_id": affected, "diaryNo": "02", "isDiaryLocked": variant == "lock"}
    lookup_calls, write_calls = [], []
    path = {"generate_case_diary": "/python/api/process-fir-payload",
            "add_case_progress": f"/python/api/case/{case}/progress",
            "lock_diary": f"/python/api/diary/{affected}/lock"}[operation]
    row = {"case_id": case, "diary_id": affected, "status": "LOCKED" if variant == "lock" else "OPEN",
           "is_locked": variant == "lock", "pdf_status": "current",
           ("download_url" if variant in ("reuse", "next") else "pdf_url"): DIARY_PDF}
    neighbor = {"case_id": case, "diary_id": other, "status": "OPEN", "pdf_status": "current",
                "pdf_url": "https://example.invalid/neighbor.pdf"}
    case_url = None if variant == "failed" else CASE_PDF
    listing = {"case_id": case, "diaries": [row, neighbor], "case_pdf_url": case_url,
               "case_pdf_status": "current" if case_url else "outdated"}
    if variant == "missing":
        listing["diaries"] = [{**row, "case_id": foreign_case}, neighbor]
    if variant == "failed":
        row.update(pdf_status="outdated")

    async def diary_read(endpoint):
        lookup_calls.append(endpoint)
        return listing

    async def post(method, base, route, bearer, **kwargs):
        assert method == "POST" and route == path and bearer == orchestration.access.token
        write_calls.append(route)
        result = {
            "success": True, "conversation_id": cid, "case_id": case, "diary_id": affected, "diary_details": details,
            "entry_id": str(ObjectId()), "db_saved": True, "diary_reused": variant == "reuse",
            "pdf_status": "failed" if variant == "failed" else "current",
            "case_pdf_url": "https://example.invalid/older-case.pdf" if case_url else None,
            "case_pdf_status": "current" if case_url else "failed",
            ("download_url" if variant == "next" else "pdf_download_url"): case_url,
        }
        if variant in ("create", "opened", "lock"):
            result["diary_pdf_url"] = DIARY_PDF
        if operation == "lock_diary":
            result.update(status="LOCKED", is_locked=True)
        return result

    monkeypatch.setattr(orchestration.access, "diary_read", diary_read)
    body = {"conversation_id": cid, "progress": "Test note"}
    if operation == "generate_case_diary":
        document = asyncio.run(orchestration.document(doc))
        body, error = workflow.fir_payload(doc, document, {})
        assert error is None
        body["conversation_id"] = cid
    monkeypatch.setattr(workflow.api_client, "request", post)
    action = {"name": operation, "body": body, "path": path, "case_id": case, "id": "approved-test"}
    result = asyncio.run(orchestration.submit(user, action))
    expected = None if variant in ("missing", "failed") else DIARY_PDF
    assert result["ok"] and result["diary_id"] == affected and result["diary_pdf_url"] == expected
    assert result["diary_details"] == details
    assert result["api_response"]["diary_id"] == affected
    assert result["api_response"]["case_pdf_url"] != case_url or case_url is None
    assert result["api_response_source"] == "downstream"
    assert "api_response" not in without_pdf_urls(result)
    assert result["pdf_url_hash"] == url_hash(expected)
    assert result["case_pdf_url"] == result["pdf_download_url"] == case_url
    assert lookup_calls == [f"/case/{case}/diaries"] and write_calls == [path]
    stored = transcript_service.open_conversation(user, cid)["voice_workflow"]
    assert (stored["case_id"], stored["diary_id"], stored["latest_diary_url"]) == (case, affected, expected)
    assert stored["diary_pdf_url"] == expected and stored["case_pdf_url"] == case_url
    assert stored["diary_status"] == ("LOCKED" if variant == "lock" else None if variant == "missing" else "OPEN")
    assert stored["pdf_status"] == ("outdated" if variant == "failed" else "current" if expected else None)
    assert stored["case_pdf_status"] == ("failed" if variant == "failed" else "current")


def test_latest_diary_read_returns_nested_exact_url_and_hides_urls_from_gemini(flow, monkeypatch):
    user, cid, case, _, _, _, _, _, _, build = flow
    orchestration, tool = build()
    latest = str(ObjectId())

    async def read(_):
        return {"case_id": case, "case_pdf_url": CASE_PDF, "case_pdf_status": "current", "diaries": [
            {"case_id": case, "diary_id": str(ObjectId()), "pdf_url": CASE_PDF},
            {"case_id": case, "diary_id": latest, "download_url": DIARY_PDF, "pdf_status": "current", "status": "OPEN"},
        ]}

    monkeypatch.setattr(orchestration.access, "diary_read", read)
    result = asyncio.run(tool.execute("latest", "get_latest_diary", {"case_id": case}))
    assert result["diary"]["diary_id"] == latest and result["diary"]["pdf_url"] == DIARY_PDF
    assert result["diary"]["case_pdf_url"] == CASE_PDF
    assert "case_pdf_url" not in without_pdf_urls(result)["diary"]
    assert "pdf_url" not in without_pdf_urls(result)["diary"]
    assert transcript_service.open_conversation(user, cid)["voice_workflow"]["latest_diary_url"] == DIARY_PDF
    assert exact_diary({"case_id": "wrong", "diaries": [{"diary_id": latest}]}, case, latest) is None
    assert normalize_diary({"pdf_url": "http://insecure.invalid/blob"}, case, latest)["diary_pdf_url"] is None
    listing = asyncio.run(orchestration.access.execute("get_case_diaries", {
        "case_id": case, "offset": 0, "limit": 2, "include_pdf_url": True,
    }))
    assert listing["case_pdf_url"] == CASE_PDF and listing["count"] == 2
    assert listing["diaries"][0]["diary_pdf_url"] == DIARY_PDF
    assert listing["diaries"][1]["diary_id"] != latest


def test_individual_pdf_survives_missing_or_failed_case_pdf():
    case, diary_id = str(ObjectId()), str(ObjectId())
    source = {"case_id": case, "diary_pdf_url": DIARY_PDF, "pdf_status": "failed",
              "case_pdf_url": None, "case_pdf_status": "failed"}
    result = normalize_diary(source, case, diary_id, write=True)
    assert result["diary_pdf_url"] == DIARY_PDF and result["pdf_status"] == "current"
    assert result["case_pdf_url"] is None and result["case_pdf_status"] == "failed"
    legacy = normalize_diary({"download_url": CASE_PDF, "diary_pdf_url": DIARY_PDF}, case, diary_id, write=True)
    assert legacy["download_url"] == CASE_PDF and legacy["case_pdf_url"] is None


def test_locked_diary_progress_approval_uses_case_progress_and_new_pdf(flow, monkeypatch):
    user, cid, case, _, _, _, _, _, events, build = flow
    orchestration, tool = build()
    old = {"case_id": case, "diary_id": str(ObjectId()), "status": "LOCKED", "is_locked": True,
           "pdf_url": "https://example.invalid/locked.pdf", "pdf_status": "current"}
    new = {"case_id": case, "diary_id": str(ObjectId()), "status": "OPEN", "is_locked": False,
           "pdf_url": DIARY_PDF, "pdf_status": "current"}
    rows, posted = [], []

    async def read(path):
        assert path == f"/case/{case}/diaries"
        return {"case_id": case, "diaries": rows, "case_pdf_url": CASE_PDF if posted else None}

    async def post(method, base, path, token, *, body, timeout):
        assert method == "POST" and path == f"/python/api/case/{case}/progress"
        assert body == {"conversation_id": cid, "progress": "Exact user note"}
        posted.append(body)
        rows.append(new)
        return {"success": True, "case_id": case, "diary_id": new["diary_id"], "conversation_id": cid,
                "entry_id": str(ObjectId()), "pdf_download_url": CASE_PDF, "pdf_status": "current"}

    monkeypatch.setattr(orchestration.access, "diary_read", read)
    monkeypatch.setattr(workflow.api_client, "request", post)

    async def run():
        args = {"case_id": case, "progress": "Exact user note"}
        assert (await tool.execute("empty", "add_case_progress", args))["code"] == "DIARY_REQUIRED"
        rows.append(old)
        original = old.copy()
        assert (await tool.execute("review", "add_case_progress", args))["code"] == "CONFIRMATION_REQUIRED"
        review = events[-1][1]
        assert review["preview"]["progress_target"] == "next_diary" and not posted
        _, result = await orchestration.confirm(review["confirmation_id"], True)
        assert result["ok"] and result["diary_id"] == new["diary_id"] and result["diary_pdf_url"] == DIARY_PDF
        assert result["case_pdf_url"] == CASE_PDF
        assert rows[0] == original and len(posted) == 1
        saved = transcript_service.open_conversation(user, cid)["voice_workflow"]
        assert saved["diary_id"] == new["diary_id"] and saved["latest_diary_url"] == DIARY_PDF

    asyncio.run(run())


@pytest.fixture
def flow(voice, mongo, monkeypatch, request):
    client, _ = voice
    user = AuthenticatedUser(str(client.users["alice"]), "bihar", "br")
    token = make_token(client.users["alice"], tokenVersion=3)
    legacy = getattr(request, "param", False)
    if legacy:
        import jwt
        import time
        from backend.auth import actor, verify_access_token
        from tests.test_chat_history import SECRET
        monkeypatch.setenv("IGWA_LEGACY_BIHAR_USER_IDS", user.user_id)
        mongo.users.update_one({"_id": client.users["alice"]}, {"$unset": {"state": "", "stateIsoCode": ""}})
        token = jwt.encode(dict(sub=user.user_id, exp=int(time.time())+300, tokenVersion=3), SECRET)
        user = verify_access_token(token)
        assert user.legacy
        actor.set(user)
    cid = str(transcript_service.open_conversation(user, None)["_id"])
    if legacy:
        mongo.conversations.update_one({"_id": ObjectId(cid)}, {"$unset": {"tenantId": ""}})
    case = str(mongo.cases.insert_one({"tenantId": "br",
        "createdById": user.user_id, "firNumber": "42/2026", "policeStation": "Station", "district": "District",
    }).inserted_id)
    other = str(mongo.cases.insert_one({"tenantId": "br", "createdById": str(client.users["bob"])}).inserted_id)
    diary = str(ObjectId())
    doc = "a55ce045-74b6-4da2-b60d-c90ef25ed730"
    mongo.ocr_documents.insert_one({"user_id": user.user_id, "tenantId": "br", "conversation_id": cid, "document_id": doc})
    foreign = "b55ce045-74b6-4da2-b60d-c90ef25ed730"
    metadata = {"fir_number": "42/2026", "fir_date": "2026-12-06", "complainant_name": "Fixture complainant",
                "police_station": "Station", "district": "District",
                "application": {"found": True, "start_page": 2, "end_page": 2, "text": APPLICATION}}
    state = {"diary": False, "locked": False, "ocr_status": "completed", "fail_post": False}
    requests, events = [], []

    async def read(base, path, bearer, params=None):
        assert bearer == token
        if path == "/python/api/cases":
            return {"data": [{"id": case}], "meta": {"total": 1}}
        if path == f"/python/api/case/{case}/diaries":
            return {"diaries": [{"diary_id": diary, "is_locked": state["locked"]}] if state["diary"] else []}
        if path.startswith("/python/ocr/"):
            return await request("GET", base, path, bearer)
        raise AssertionError(path)

    async def request(method, base, path, bearer, *, body=None, timeout=None):
        assert bearer == token
        if method == "GET":
            identity = path.removesuffix("/metadata").rsplit("/", 1)[-1]
            return {"success": True, "document_id": identity, "job_id": identity, "metadata": metadata,
                    "conversation_id": cid if identity == doc else str(ObjectId()), "status": state["ocr_status"],
                    "metadata_status": "completed", "isFir": True,
                    "ocr_data": {"full_text": "Fixture FIR text\n" + APPLICATION + "\nUnrelated OCR text."}}
        assert body["conversation_id"] == cid
        requests.append((path, body))
        if state["fail_post"]:
            raise TimeoutError
        response = {"success": True, "case_id": case, "diary_id": diary, "conversation_id": cid,
                    "diary_pdf_url": "https://example.invalid/diary.pdf", "pdf_status": "current"}
        if path.endswith("/process-fir-payload"):
            assert body["application"] == state.get("application", APPLICATION) and body["fIRDate"] == "2026-12-06"
            state["diary"] = True
            response["db_saved"] = True
            response["case_diary"] = {"entries": [{"markdown": "Full diary", "apiKey": "private"}]}
        elif path.endswith("/progress"):
            response["entry_id"] = str(ObjectId())
        elif path.endswith("/lock"):
            if state.get("lock_error") == "failed":
                return {"success": False, "status": "failed"}
            state["locked"] = response["is_locked"] = True
        else:
            raise AssertionError(path)
        return response

    monkeypatch.setattr(workflow.api_client, "read", read)
    monkeypatch.setattr(workflow.api_client, "request", request)

    def build(conversation_id=cid):
        session = VoiceSession("auto", conversation_id=conversation_id)
        settings = Settings(enable_real_read_tools=True, enable_workflow_writes=True)
        access = real_tools.RealReads(settings, token, user.user_id, conversation_id, session=session)
        orchestration = workflow.VoiceWorkflow(access, session, lambda kind, **fields: events.append((kind, fields)),
                                                lambda event: None)
        return orchestration, ToolExecutor(session, False, real=access, workflow=orchestration)

    return user, cid, case, other, doc, foreign, state, requests, events, build


@pytest.mark.parametrize("progress", [
    "Fixture progress",
    "गवाह के बयान दर्ज कइल गइल।",
    "সাক্ষীর বক্তব্য নথিভুক্ত করা হয়েছে।",
])
@pytest.mark.parametrize("lock_error", [None, "timeout", "failed"])
@pytest.mark.parametrize("flow", [False, True], indirect=True, ids=["modern", "legacy"])
def test_upload_fir_diary_progress_and_confirmed_lock(flow, progress, mongo, lock_error):
    user, cid, case, other, doc, foreign, state, requests, events, build = flow
    orchestration, tool = build()

    async def run():
        assert (await tool.execute("0", "add_case_progress", {"progress": "Fixture progress"}))["code"] == "DIARY_REQUIRED"
        assert (await tool.execute("1", "generate_case_diary", {}))["code"] == "FIR_UPLOAD_REQUIRED"
        assert events[-1][1]["conversation_id"] == cid
        with pytest.raises(APIError, match="OCR document not found"):
            await orchestration.uploaded(foreign)
        state["ocr_status"] = "failed"
        assert (await orchestration.uploaded(doc))["code"] == "OCR_FAILED"
        assert (await tool.execute("2", "generate_case_diary", {}))["code"] == "OCR_FAILED"
        state["ocr_status"] = "completed"
        assert (await orchestration.uploaded(doc))["ok"]
        meta = await tool.execute("3", "get_fir_metadata", {"fields": ["fir_number"]})
        assert meta["metadata"]["fir_number"] == "42/2026"
        assert (await tool.execute("4", "select_case", {"case_id": other}))["code"] == "RESOURCE_NOT_FOUND"

        async def approve(call_id, name, args):
            assert (await tool.execute(call_id, name, args))["code"] == "CONFIRMATION_REQUIRED"
            assert (await tool.execute(call_id, name, args))["code"] == "DUPLICATE_TOOL_CALL"
            event, payload = events[-1]
            assert event == "confirmation_required"
            operation, result = await orchestration.confirm(payload["confirmation_id"], True)
            assert operation == name and result["ok"]
            return result

        assert (await approve("5", "generate_case_diary", {}))["case_id"] == case
        result = await approve("6", "add_case_progress", {"progress": progress})
        assert result["entry_id"]
        duplicate = await approve("7", "add_case_progress", {"progress": progress.replace(" ", "  ")})
        assert duplicate["entry_id"] == result["entry_id"] and duplicate["duplicate"]
        assert duplicate["api_response_source"] == "verified_existing_diary"
        assert duplicate["api_response"]["diary_id"] == result["diary_id"]
        assert len(requests) == 2

        reconnected, resumed_tools = build()
        await reconnected.restore(user, transcript_service.open_conversation(user, cid))
        assert reconnected.context["document_id"] == doc and reconnected.context["diary_id"]
        second_id = str(transcript_service.open_conversation(user, None)["_id"])
        second, _ = build(second_id)
        await second.restore(user, transcript_service.open_conversation(user, second_id))
        assert not second.context.get("document_id")
        assert (await resumed_tools.execute("8", "lock_diary", {}))["code"] == "CONFIRMATION_REQUIRED"
        confirmation = events[-1][1]["confirmation_id"]
        assert not state["locked"]
        assert not (await orchestration.confirm(confirmation, True))[1]["ok"]
        assert not (await reconnected.confirm(confirmation, False))[1]["ok"]
        assert not state["locked"]
        assert (await resumed_tools.execute("9", "lock_diary", {}))["code"] == "CONFIRMATION_REQUIRED"
        confirmation = events[-1][1]["confirmation_id"]
        state["lock_error"] = lock_error
        state["fail_post"] = lock_error == "timeout"
        result = (await reconnected.confirm(confirmation, True))[1]
        if lock_error:
            assert result["code"] == "WRITE_OUTCOME_UNKNOWN"
            assert not state["locked"]
            assert mongo.messages.count_documents({"type": "diary_locked"}) == 0
            return
        assert result["is_locked"]
        await reconnected.confirm(confirmation, True)
        assert len(requests) == 3
        assert mongo.voice_workflow_requests.count_documents({"result.api_response": {"$exists": True}}) == 0
        assert mongo.voice_workflow_requests.count_documents({"result.ok": True}) == 3

    asyncio.run(run())


@pytest.mark.parametrize(("status", "code", "expected", "category"), [
    (401, "token_expired", "TOKEN_EXPIRED", "token_expired"),
    (401, "invalid_token", "INVALID_TOKEN", "invalid_token"),
    (403, "tenant_disabled", "TENANT_DISABLED", "tenant_disabled"),
    (403, "permission_denied", "PERMISSION_DENIED", "permission_denied"),
    (404, "resource_not_found", "RESOURCE_NOT_FOUND", "resource_not_found"),
    (422, "validation_failed", "VALIDATION_FAILED", "validation_failed"),
    (503, "diary_service_unavailable", "DIARY_SERVICE_UNAVAILABLE", "backend_service_failure"),
])
def test_workflow_confirm_preserves_downstream_error_classification(flow, monkeypatch, status, code, expected, category):
    from backend.service import APIError

    _, _, _, _, doc, _, state, _, events, build = flow
    orchestration, tool = build()

    original = workflow.api_client.request

    async def fail(method, base, path, *args, **kwargs):
        if method != "POST" or path != "/python/api/process-fir-payload":
            return await original(method, base, path, *args, **kwargs)
        raise APIError(status, code, "sanitized fixture")

    monkeypatch.setattr(workflow.api_client, "request", fail)

    async def run():
        state["ocr_status"] = "completed"
        assert (await orchestration.uploaded(doc))["ok"]
        # The first confirmation prepares a diary write. Its simulated failure is classified too.
        prepared = await tool.execute("generate", "generate_case_diary", {})
        assert prepared["code"] == "CONFIRMATION_REQUIRED"
        operation, result = await orchestration.confirm(events[-1][1]["confirmation_id"], True)
        assert operation == "generate_case_diary"
        assert result["code"] == expected and result["category"] == category and result["status"] == status

    asyncio.run(run())


def test_up_optional_application_does_not_override_classification_or_allow_edits():
    doc = "431bc4c9-43e4-43e4-a27c-122ba637eae2"
    record = dict(status="completed", metadata_status="completed", isFir=True,
                  ocr_data={"full_text": "FIR body only"},
                  metadata=dict(fir_number="42", district="District", police_station="Station",
                                fir_date="2026-12-01", complainant_name="Name",
                                application={"found": False, "text": ""}))
    assert workflow.document_diagnostics(doc, record, tenant="up")["diary_eligible"]
    assert workflow.document_diagnostics(doc, record, tenant="br")["diary_code"] == "FIR_APPLICATION_REQUIRED"
    preview, error = workflow.fir_payload(doc, record, {}, tenant="up")
    assert not error and preview["application"] is None
    assert "application" not in workflow.diary_request(dict(preview, conversation_id="test"))
    _, error = workflow.approve_fir_payload(preview, {"application": {"found": True, "text": "edit"}})
    assert error["code"] == "FIR_METADATA_INVALID"
    record["isFir"] = False
    record["metadata"]["document_type"] = "APPLICATION"
    assert not workflow.document_diagnostics(doc, record, tenant="up")["diary_eligible"]


@pytest.mark.parametrize("application", [None, {"found": False}, {"found": True, "text": None}, {"found": True, "text": "  "}])
def test_missing_narrative_requires_user_source_before_complete_approved_post(flow, monkeypatch, application):
    _, cid, case, _, doc, foreign, state, requests, events, build = flow
    orchestration, tool = build()
    original = orchestration.access.read_ocr
    narrative = "    मूल आवेदन\n\nमेरा बयान।  \n"
    state["application"] = narrative

    async def read(document_id, **kwargs):
        result = await original(document_id, **kwargs)
        return {**result, "metadata": {**result["metadata"], "application": application, "case_number": "CD-1"}}

    monkeypatch.setattr(orchestration.access, "read_ocr", read)

    async def run():
        assert (await orchestration.uploaded(doc))["ok"]
        result = await tool.execute("missing", "generate_case_diary", {})
        assert result["code"] == "FIR_APPLICATION_REQUIRED" and orchestration.pending is None
        assert not requests
        assert (await orchestration.provide_application(foreign, narrative))["code"] == "FIR_CHANGED"
        assert (await orchestration.provide_application(doc, "   "))["code"] == "FIR_APPLICATION_REQUIRED"
        assert (await orchestration.provide_application(doc, narrative))["ok"]
        assert (await tool.execute("review", "generate_case_diary", {"summary": "Officer-supplied summary."}))["code"] == "CONFIRMATION_REQUIRED"
        event, review = events[-1]
        assert event == "confirmation_required" and review["verified_document_id"] == doc
        assert review["preview"]["application"] == {
            "found": True, "start_page": None, "end_page": None, "text": narrative,
        }
        assert review["preview"]["case_number"] == "CD-1"
        assert "summary" not in review["preview"]
        assert not requests
        _, outcome = await orchestration.confirm(review["confirmation_id"], True)
        assert outcome["ok"] and outcome["case_id"] == case and ObjectId.is_valid(outcome["diary_id"])
        assert outcome["diary_pdf_url"] == "https://example.invalid/diary.pdf"
        assert requests == [("/python/api/process-fir-payload", {
            "firNumber": "42/2026", "policeStation": "Station", "district": "District",
            "fIRDate": "2026-12-06", "complaintName": "Fixture complainant", "caseNumber": "CD-1",
            "firDocument": doc, "conversation_id": cid, "application": narrative, "summary": "Officer-supplied summary.",
        })]
        assert not state["locked"]

    asyncio.run(run())


def test_edited_fir_review_preserves_ocr_application_and_posts_legacy_contract(flow, monkeypatch):
    _, cid, case, _, doc, foreign, state, requests, events, build = flow
    orchestration, tool = build()
    read = orchestration.access.read_ocr
    narrative = "  Original complaint\n" + ("A full paragraph.\n" * 4500) + "  Signed\n"
    state["application"] = narrative
    metadata = {
        "document_type": "FIR", "document_date": "2026-12-06",
        "case_type": "CRIMINAL", "case_status": "ACTIVE",
        "incident_date": "05/12/2026", "incident_date_time": "2026-12-05T15:00",
        "incident_location": "Market", "witness_names": ["Witness"],
        "legal_sections": ["BNS 303", "BNS 3(5)"], "accused_names": ["Accused"],
        "investigating_officer": "Officer", "application_summary": "OCR summary",
        "investigation_actions_findings": ["Visited the scene"], "title": "Market incident",
        "application": {"found": True, "start_page": 2, "end_page": 5, "text": narrative},
    }

    async def read_ocr(document_id, **kwargs):
        result = await read(document_id, **kwargs)
        return {**result, "metadata": {**result["metadata"], **metadata}}

    monkeypatch.setattr(orchestration.access, "read_ocr", read_ocr)

    async def run():
        assert (await orchestration.uploaded(doc))["ok"]

        async def approve(call_id, edits):
            assert (await tool.execute(call_id, "generate_case_diary", {}))["code"] == "CONFIRMATION_REQUIRED"
            _, review = events[-1]
            assert review["preview"] == {
                **metadata, "incident_date": "2026-12-05", "fir_number": "42/2026",
                "fir_date": "2026-12-06", "complainant_name": "Fixture complainant",
                "police_station": "Station", "district": "District", "case_number": None,
                "fir_document": doc, "conversation_id": cid,
            }
            message = routes.parse_control(json.dumps({
                "type": "workflow.confirm", "confirmation_id": review["confirmation_id"], "payload": edits,
            }))
            return await orchestration.confirm(message.confirmation_id, True, message.payload)

        for index, edits in enumerate((
            {"fir_document": foreign}, {"conversation_id": str(ObjectId())},
            {"application": {**metadata["application"], "text": narrative[:300]}},
            {"legal_sections": "BNS 303"}, {"fir_date": None}, {"incident_date": "yesterday"},
            {"summary": "Unexpected frontend summary"},
        )):
            assert not (await approve(f"invalid-{index}", edits))[1]["ok"]
        assert not requests
        edits = {"incident_location": "Corrected market", "legal_sections": ["BNS 304", "BNS 3(5)"],
                 "accused_names": []}
        operation, result = await approve("edited", edits)
        assert operation == "generate_case_diary" and result["ok"] and result["case_id"] == case
        assert ObjectId.is_valid(result["diary_id"])
        assert requests == [("/python/api/process-fir-payload", {
            "firNumber": "42/2026", "policeStation": "Station", "district": "District",
            "fIRDate": "2026-12-06", "complaintName": "Fixture complainant", "caseNumber": None,
            "caseType": "CRIMINAL", "incidentDate": "2026-12-05", "incidentLocation": "Corrected market",
            "legalSection": "BNS 304, BNS 3(5)", "title": "Market incident",
            "firDocument": doc, "conversation_id": cid, "application": narrative, "summary": None,
        })]
        assert (await approve("retry", edits))[1]["duplicate"]
        assert len(requests) == 1

    asyncio.run(run())


def test_uncertain_write_is_never_reissued_after_reconnect(flow):
    user, cid, case, _, _, _, state, requests, events, build = flow
    state.update(diary=True, fail_post=True)

    async def run():
        for i in range(2):
            flow, tool = build()
            await flow.restore(user, transcript_service.open_conversation(user, cid))
            args = {"case_id": case, "progress": "Fixture progress"}
            assert (await tool.execute(str(i), "add_case_progress", args))["code"] == "CONFIRMATION_REQUIRED"
            _, result = await flow.confirm(events[-1][1]["confirmation_id"], True)
            assert result["code"] == "WRITE_OUTCOME_UNKNOWN"
        assert len(requests) == 1

    asyncio.run(run())


@pytest.mark.parametrize(("fields", "classification", "diary_code"), [
    ({"isFir": True}, "FIR", None),
    ({"isFir": False, "metadata": {"document_type": "Case Diary / Investigation Report"}},
     "NON_FIR", "NON_FIR_DOCUMENT"),
    ({"isFir": False, "metadata": {"document_class": "OTHER", "document_type": "Receipt"}},
     "NON_FIR", "NON_FIR_DOCUMENT"),
    ({"isFir": False, "metadata": {"document_type": "Police Record"}}, "UNCLEAR", "FIR_CLASSIFICATION_UNCLEAR"),
    ({"isFir": False, "metadata": {"document_class": "UNCLEAR", "document_type": "FIR"}},
     "UNCLEAR", "FIR_CLASSIFICATION_UNCLEAR"),
    ({"isFir": False, "is_fir": True}, "UNCLEAR", "FIR_CLASSIFICATION_UNCLEAR"),
    ({"isFir": "true"}, "UNCLEAR", "FIR_CLASSIFICATION_UNCLEAR"),
    ({"isFir": True, "metadata": {"fir_number": 123}}, "FIR", "FIR_METADATA_REQUIRED"),
    ({"isFir": True, "metadata": None, "metadata_status": "failed"}, "UNCLEAR", "OCR_METADATA_UNAVAILABLE"),
])
def test_document_classification_separates_ocr_readiness_from_diary_fields(flow, monkeypatch, fields, classification, diary_code):
    _, _, _, _, doc, _, _, writes, events, build = flow
    orchestration, tool = build()
    original = orchestration.access.read_ocr

    async def read(document_id, **kwargs):
        return {**await original(document_id, **kwargs), **fields}

    monkeypatch.setattr(orchestration.access, "read_ocr", read)

    async def run():
        assert (await orchestration.uploaded(doc))["ok"]
        event = events[-1][1]
        assert event["ready"] and event["qna_ready"]
        assert event["classification"] == classification
        assert event["diary_eligible"] == (diary_code is None)
        assert event["diary_code"] == diary_code
        assert orchestration.context["document_id"] == doc
        answer = await tool.execute("read", "get_ocr_document", {"excerpt_query": "Fixture"})
        assert answer["ok"] and "excerpt" in answer["metadata"] and answer["document_id"] == doc
        assert (await tool.execute("progress", "add_case_progress", {"progress": "Fixture"}))["code"] == "DIARY_REQUIRED"
        result = await tool.execute("write", "generate_case_diary", {})
        assert result["code"] == (diary_code or "CONFIRMATION_REQUIRED")
        assert not writes
        if diary_code is None:
            preview = events[-1][1]["preview"]
            assert preview["application"]["text"] == APPLICATION and preview["case_number"] is None
            assert "summary" not in preview
            _, confirmed = await orchestration.confirm(events[-1][1]["confirmation_id"], True)
            assert confirmed["ok"] and len(writes) == 1

    asyncio.run(run())


def test_websocket_upload_notification_and_native_call_id(voice, monkeypatch, mongo):
    client, _ = voice
    monkeypatch.setenv("VOICE_ENABLE_REAL_READ_TOOLS", "true")
    get_settings.cache_clear()
    doc = "a55ce045-74b6-4da2-b60d-c90ef25ed730"
    active_conversation = None
    responses = []

    async def request(method, base, path, token, **kwargs):
        assert method == "GET" and path == f"/python/ocr/{doc}"
        return {"document_id": doc, "conversation_id": active_conversation, "status": "completed",
                "metadata_status": "completed", "metadata": {"fir_number": "42/2026"}, "isFir": True,
                "ocr_data": {"pages": [{"page_number": 1}], "full_text": "Fixture FIR text"}}

    class Provider(FakeLive):
        async def receive(self, connection):
            yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
                types.FunctionCall(id="original-call", name="request_fir_upload", args={}),
            ]))
            await asyncio.Future()

        async def send_tools(self, connection, results):
            responses.extend(results)

        async def send_control(self, connection, kind, value):
            pass

    monkeypatch.setattr(workflow.api_client, "request", request)
    monkeypatch.setattr(routes, "GeminiLiveService", Provider)
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start"})
        active_conversation = receive_until(socket, "session.started")["conversation_id"]
        mongo.ocr_documents.insert_one({"tenantId": "br", "user_id": str(client.users["alice"]),
                                         "conversation_id": active_conversation, "document_id": doc})
        upload = receive_until(socket, "upload_required")
        assert upload["path"] == "/python/ocr/upload"
        socket.send_json({"type": "upload_completed", "document_id": doc})
        result = receive_until(socket, "ocr_completed")
        assert result["ready"] and result["page_count"] == 1 and result["text_char_count"] == len("Fixture FIR text")
        assert "Fixture FIR text" not in str(result)
        assert len(responses) == 1 and responses[0].id == "original-call"
        socket.send_json({"type": "session.end"})


@pytest.mark.parametrize("edit_review", [False, True])
def test_dashboard_websocket_confirms_diary_payload(browser, flow, monkeypatch, edit_review):
    client, _ = browser
    _, cid, case, _, doc, _, _, requests, _, build = flow
    orchestration, _ = build()
    assert asyncio.run(orchestration.uploaded(doc))["ok"]
    monkeypatch.setenv("VOICE_ENABLE_REAL_READ_TOOLS", "true")
    monkeypatch.setenv("VOICE_ENABLE_WORKFLOW_WRITES", "true")
    get_settings.cache_clear()

    class Provider(FakeLive):
        async def receive(self, connection):
            yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
                types.FunctionCall(id="generate-review", name="generate_case_diary", args={}),
            ]))
            await asyncio.Future()

        async def send_tools(self, connection, results):
            pass

        async def send_control(self, connection, kind, value):
            pass

    monkeypatch.setattr(routes, "GeminiLiveService", Provider)
    headers = {**client.alice, "Authorization": f"Bearer {orchestration.access.token}"}
    with client.websocket_connect(DASHBOARD_ORIGIN.replace("http:", "ws:") + DASHBOARD + "/live",
                                  headers={"Origin": DASHBOARD_ORIGIN}) as socket:
        initialize(socket, headers["Authorization"], writes=True, conversation_id=cid)
        assert receive_until(socket, "session.started")["workflow_writes"]
        review = receive_until(socket, "confirmation_required")
        assert review["verified_document_id"] == review["preview"]["fir_document"] == doc
        assert review["preview"]["application"]["text"] == APPLICATION
        assert "summary" not in review["preview"]
        assert not requests
        edits = {"legal_sections": ["BNS 303", "BNS 3(5)"]} if edit_review else {}
        confirmation = {"type": "workflow.confirm", "confirmation_id": review["confirmation_id"]}
        if edits:
            confirmation["payload"] = edits
        if node := shutil.which("node"):
            click = subprocess.run(
                [node, str(Path(__file__).with_name("dashboard_review.cjs")), "--approve-diary"],
                input=json.dumps({"review": review, "conversationId": cid, "edits": edits}),
                capture_output=True, text=True, check=True, timeout=10,
            )
            assert json.loads(click.stdout) == confirmation
            confirmation = json.loads(click.stdout)
        socket.send_json(confirmation)
        full = receive_until(socket, "workflow.result")["result"]
        assert full["api_response"]["case_diary"] == {"entries": [{"markdown": "Full diary"}]}
        result = receive_until(socket, "diary_generated")
        assert "api_response" not in result
        assert result["ok"] and result["case_id"] == case
        assert len(requests) == 1
        sections = edits.get("legal_sections", review["preview"]["legal_sections"])
        assert requests[0][1].get("legalSection") == (", ".join(sections) or None)
        assert requests[0][1]["application"] == APPLICATION
        socket.send_json({"type": "session.end"})


def test_pending_metadata_and_missing_fir_fields(flow, monkeypatch):
    _, _, _, _, doc, _, _, requests, events, build = flow
    orchestration, tool = build()
    current = {"status": "completed", "metadata_status": "pending", "isFir": False,
               "ocr_data": {"full_text": "Fixture FIR text"}}

    async def document(identity):
        assert identity == doc
        return current.copy()

    async def metadata(identity, **kwargs):
        assert identity == doc
        return {"metadata_status": "completed", "metadata": {"fir_number": "42/2026"}, "isFir": True,
                "ocr_data": {"pages": [{"page_number": 1}], "full_text": "Fixture FIR text"}}

    async def skip_delay(seconds):
        pass

    monkeypatch.setattr(orchestration, "document", document)
    monkeypatch.setattr(orchestration.access, "read_ocr", metadata)
    monkeypatch.setattr(workflow.asyncio, "sleep", skip_delay)

    async def run():
        assert (await orchestration.uploaded(doc))["ok"]
        assert [kind for kind, _ in events] == ["upload_completed", "ocr_processing", "ocr_completed"]
        current.update(metadata_status="completed", isFir=True, metadata={"fir_number": "42/2026"},
                       ocr_data={"full_text": "Fixture FIR text"})
        missing = await tool.execute("missing", "generate_case_diary", {})
        assert missing["code"] == "FIR_METADATA_REQUIRED"
        assert "complainant_name" in missing["missing_fields"]
        assert (await tool.execute("injection", "generate_case_diary", {
            "corrections": {"user_id": "invalid"},
        }))["code"] == "INVALID_ARGUMENTS"
        assert not requests

    asyncio.run(run())


def test_workflow_case_selection_requires_disambiguation(flow, mongo, monkeypatch):
    user, _, case, _, _, _, _, _, events, build = flow
    second = str(mongo.cases.insert_one({"tenantId": "br", "createdById": user.user_id}).inserted_id)
    orchestration, tool = build()

    async def list_cases(base, path, token, params=None):
        if path == f"/python/api/case/{second}/diaries":
            return {"case_id": second, "case_pdf_url": None, "diaries": []}
        assert path == "/python/api/cases"
        return {"data": [{"id": case}, {"id": second}], "meta": {"total": 2}}

    monkeypatch.setattr(workflow.api_client, "read", list_cases)

    async def run():
        assert (await tool.execute("ambiguous", "select_case", {}))["code"] == "CASE_AMBIGUOUS"
        assert events[-1][0] == "case_selection_required"
        selected = await tool.execute("selected", "select_case", {"case_id": second})
        assert selected["case_id"] == second
        assert selected["case_pdf_url"] is None and selected["diary_pdf_url"] is None
        assert orchestration.session.case_id == second

    asyncio.run(run())

def test_voice_evidence_defaults_replay_scope_and_expiration(flow, mongo):
    user, cid, case, foreign, _, _, _, _, events, build = flow
    name = "request_evidence_upload"
    draft = {"case_id": case, "description": "क" * 2000, "evidence_category": "VIDEO"}

    async def run():
        _, tool = build()
        for i, invalid in enumerate(({"description": "क" * 2001}, {"evidence_category": "IMAGE"})):
            assert (await tool.execute(str(i), name, {**draft, **invalid}))["code"] == "INVALID_ARGUMENTS"
        assert (await tool.execute("foreign", name, {**draft, "case_id": foreign}))["code"] == "RESOURCE_NOT_FOUND"
        assert not events
        first = await tool.execute("create", name, draft)
        assert first["status"] == "pending" and not first["verified"] and "description" not in first
        kind, payload = events[-1]
        assert kind == "evidence.upload.request" and payload["description"] == draft["description"]
        again = await tool.execute("again", name, {"case_id": case, "description": "Replacement"})
        assert again["request_id"] == first["request_id"] and events[-1] == (kind, payload)
        resumed, executor = build()
        await resumed.restore(user, transcript_service.open_conversation(user, cid))
        resumed.restore_evidence_events()
        assert events[-1] == (kind, payload)
        mongo.conversations.update_one({"_id": ObjectId(cid)}, {"$set": {
            "voice_workflow.evidence_upload.expires_at": workflow.evidence.utcnow() - workflow.evidence.TTL,
        }})
        expired = await executor.execute("status", "get_evidence_upload_status", {})
        assert expired["code"] == "EVIDENCE_REQUEST_EXPIRED" and not expired["verified"]
        await resumed.restore(user, transcript_service.open_conversation(user, cid))
        resumed.restore_evidence_events()
        assert events[-1][0] == "evidence.upload.status" and "description" not in events[-1][1]
        fresh = await executor.execute("fresh", name, {"case_id": case})
        assert fresh["request_id"] != first["request_id"]
        assert events[-1][1]["description"] is None and events[-1][1]["evidence_category"] is None

    asyncio.run(run())


def test_response_forwarding_read_bridge(flow):
    _, _, case, other, _, _, state, _, _, build = flow
    orchestration, executor = build()
    state["diary"] = True

    async def run():
        bridge = object.__new__(routes.Bridge)
        bridge.orchestrator = orchestration
        bridge.session = orchestration.session
        bridge.executor = executor
        bridge.outbound = routes.Channel(16)
        calls, results = asyncio.Queue(), asyncio.Queue()
        task = asyncio.create_task(bridge.run_tools(calls, set(), results))
        try:
            for identity in (case, other):
                await calls.put([types.FunctionCall(id=identity, name="get_latest_diary", args={"case_id": identity})])
                response, = await asyncio.wait_for(results.get(), 3)
                assert "api_response" not in response.response
                event = bridge.outbound.items[-1]
                assert event["type"] == "tool_completed"
                if identity == case:
                    assert event["result"]["api_response"]["diaries"][0]["diary_id"] == response.response["diary"]["diary_id"]
                else:
                    assert not event["ok"] and "api_response" not in str(event)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_forwarding_limits_and_credentials():
    from backend.voice.forwarding import frontend_result

    result = {"ok": True}
    response = {"nested": [{"access_token": "secret", "traceback": "secret", "markdown": "verified"}]}
    assert frontend_result(result, response)["api_response"] == {"nested": [{"markdown": "verified"}]}
    assert frontend_result(result, {"text": "x" * 2000000})["api_response_omitted"] == "too_large"
    assert "api_response" not in frontend_result({"ok": False}, response)


@pytest.mark.parametrize("outcome", [{"success": False}, {"partial": True}, {"entry_id": None}, {"status": "failed"}])
def test_forwarding_unverified_response_is_not_replayed(flow, monkeypatch, outcome):
    _, cid, case, _, _, _, state, _, events, build = flow
    state["diary"] = True
    calls = []

    async def post(*args, **kwargs):
        calls.append(args[0])
        return {"success": True, "conversation_id": cid, "case_id": case, "diary_id": str(ObjectId()),
                "entry_id": str(ObjectId()), "markdown": "must not escape", **outcome}

    monkeypatch.setattr(workflow.api_client, "request", post)

    async def run():
        for i in range(2):
            orchestration, executor = build()
            result = await executor.execute(str(i), "add_case_progress", {"case_id": case, "progress": "Note"})
            assert result["code"] == "CONFIRMATION_REQUIRED"
            _, result = await orchestration.confirm(events[-1][1]["confirmation_id"], True)
            assert not result["ok"] and result["code"] == "WRITE_OUTCOME_UNKNOWN"
            assert "api_response" not in result
        assert calls == ["POST"]

    asyncio.run(run())
