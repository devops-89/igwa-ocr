"""Workflow tests use the real voice authorization and isolated Mongo fixtures."""

import asyncio

from bson import ObjectId
from google.genai import types
import pytest

from backend.auth import AuthenticatedUser
from backend.service import APIError
from backend.voice import real_tools, routes, transcript_service, workflow
from backend.voice.session_manager import VoiceSession
from backend.voice.settings import Settings, get_settings
from backend.voice.tool_executor import ToolExecutor
from tests.test_chat_history import auth, hc, make_token, mongo, users
from tests.voice.test_voice_routes import FakeLive, LIVE, receive_until, voice

APPLICATION = "  सेवा में,\n\n  मैंने मूल आवेदन प्रस्तुत किया।  \n"


@pytest.fixture
def flow(voice, mongo, monkeypatch):
    client, _ = voice
    user = AuthenticatedUser(str(client.users["alice"]))
    token = make_token(client.users["alice"], tokenVersion=3)
    cid = str(transcript_service.open_conversation(user, None)["_id"])
    case = str(mongo.cases.insert_one({
        "createdById": user.user_id, "firNumber": "42/2026", "policeStation": "Station", "district": "District",
    }).inserted_id)
    other = str(mongo.cases.insert_one({"createdById": str(client.users["bob"])}).inserted_id)
    diary = str(ObjectId())
    doc = "a55ce045-74b6-4da2-b60d-c90ef25ed730"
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
        elif path.endswith("/progress"):
            response["entry_id"] = str(ObjectId())
        elif path.endswith("/lock"):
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


def test_upload_fir_diary_progress_and_confirmed_lock(flow):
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
        result = await approve("6", "add_case_progress", {"progress": "Fixture progress"})
        assert result["entry_id"]
        duplicate = await approve("7", "add_case_progress", {"progress": "Fixture  progress"})
        assert duplicate["entry_id"] == result["entry_id"] and duplicate["duplicate"]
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
        assert (await reconnected.confirm(events[-1][1]["confirmation_id"], True))[1]["is_locked"]
        assert len(requests) == 3

    asyncio.run(run())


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
        assert review["preview"] == {
            "firNumber": "42/2026", "policeStation": "Station", "district": "District",
            "fIRDate": "2026-12-06", "complaintName": "Fixture complainant", "caseNumber": "CD-1",
            "firDocument": doc, "conversation_id": cid, "application": narrative, "summary": "Officer-supplied summary.",
        }
        assert not requests
        _, outcome = await orchestration.confirm(review["confirmation_id"], True)
        assert outcome["ok"] and outcome["case_id"] == case and ObjectId.is_valid(outcome["diary_id"])
        assert outcome["diary_pdf_url"] == "https://example.invalid/diary.pdf"
        assert requests == [("/python/api/process-fir-payload", review["preview"])]
        assert not state["locked"]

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
            assert preview["application"] == APPLICATION and preview["caseNumber"] is None and preview["summary"] is None
            _, confirmed = await orchestration.confirm(events[-1][1]["confirmation_id"], True)
            assert confirmed["ok"] and len(writes) == 1

    asyncio.run(run())


def test_websocket_upload_notification_and_native_call_id(voice, monkeypatch):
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
        upload = receive_until(socket, "upload_required")
        assert upload["path"] == "/python/ocr/upload"
        socket.send_json({"type": "upload_completed", "document_id": doc})
        result = receive_until(socket, "ocr_completed")
        assert result["ready"] and result["page_count"] == 1 and result["text_char_count"] == len("Fixture FIR text")
        assert "Fixture FIR text" not in str(result)
        assert len(responses) == 1 and responses[0].id == "original-call"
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
        assert "complaintName" in missing["missing_fields"]
        assert (await tool.execute("injection", "generate_case_diary", {
            "corrections": {"user_id": "invalid"},
        }))["code"] == "INVALID_ARGUMENTS"
        assert not requests

    asyncio.run(run())


def test_workflow_case_selection_requires_disambiguation(flow, mongo, monkeypatch):
    user, _, case, _, _, _, _, _, events, build = flow
    second = str(mongo.cases.insert_one({"createdById": user.user_id}).inserted_id)
    orchestration, tool = build()

    async def list_cases(base, path, token, params=None):
        assert path == "/python/api/cases"
        return {"data": [{"id": case}, {"id": second}], "meta": {"total": 2}}

    monkeypatch.setattr(workflow.api_client, "read", list_cases)

    async def run():
        assert (await tool.execute("ambiguous", "select_case", {}))["code"] == "CASE_AMBIGUOUS"
        assert events[-1][0] == "case_selection_required"
        assert (await tool.execute("selected", "select_case", {"case_id": second}))["case_id"] == second
        assert orchestration.session.case_id == second

    asyncio.run(run())
