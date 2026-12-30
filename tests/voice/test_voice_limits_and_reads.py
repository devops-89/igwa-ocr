import asyncio
from types import SimpleNamespace

from bson import ObjectId
import pytest

from backend.voice import rate_limit, real_tools, routes
from backend.voice.exceptions import VoiceError
from backend.voice.session_manager import VoiceSession
from backend.voice.settings import Settings
from backend.voice.tool_executor import ToolExecutor
from tests.test_chat_history import make_token
from tests.voice.test_voice_routes import voice, auth, hc, mongo, users


def browser_events(events, settings, monkeypatch, *, interval=0):
    clock = 0.0
    monkeypatch.setattr(rate_limit, "monotonic", lambda: clock)
    iterator = iter(events)

    async def receive():
        nonlocal clock
        event = next(iterator, {"type": "websocket.disconnect"})
        if "bytes" in event:
            clock += interval
        return {"type": "websocket.receive", **event}

    session = VoiceSession("auto", conversation_id="test")
    bridge = routes.Bridge(SimpleNamespace(receive=receive), session, settings, None, "", "")
    bridge.online = True
    return bridge


def test_five_minutes_of_audio_and_separate_controls(monkeypatch):
    frame = {"bytes": bytes(640)}
    control = {"text": '{"type":"metrics.playback","milliseconds":1}'}

    def stream():
        for number in range(15001):
            yield frame
            if number % 50 == 0:
                yield control

    bridge = browser_events(stream(), Settings(control_per_second=1, control_burst=2),
                            monkeypatch, interval=.020)
    asyncio.run(bridge.read_browser())
    assert bridge.received == 15001


def test_audio_burst_and_control_flood_have_independent_budgets(monkeypatch):
    frame = {"bytes": bytes(640)}
    control = {"text": '{"type":"metrics.playback","milliseconds":1}'}
    settings = Settings(control_burst=1, audio_burst_bytes=1280)
    for events, category in (([frame, control, frame, frame], "Microphone"),
                             ([frame, control, frame, control], "control")):
        bridge = browser_events(events, settings, monkeypatch)
        with pytest.raises(VoiceError, match=category) as error:
            asyncio.run(bridge.read_browser())
        assert error.value.code == "MESSAGE_RATE"
        assert bridge.received == 2

    bridge = browser_events([{"bytes": bytes(639)}], settings, monkeypatch)
    with pytest.raises(VoiceError) as error:
        asyncio.run(bridge.read_browser())
    assert error.value.code == "INVALID_AUDIO"


def test_connection_budgets(monkeypatch):
    monkeypatch.setattr(rate_limit, "monotonic", lambda: 0)
    limits = rate_limit.ConnectionLimits(Settings(connect_burst=1, connect_global_burst=3))
    assert limits.allow("peer-1") is None
    assert limits.allow("peer-1") == "peer_budget"
    assert limits.allow("peer-2") is None
    assert limits.allow("peer-3") == "global_budget"


def test_tool_budget_counts_each_call_in_a_batch(monkeypatch):
    from google.genai import types

    session = VoiceSession("auto", conversation_id="test")

    async def receive(_):
        yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
            types.FunctionCall(id=str(i), name="get_cases") for i in range(3)
        ]))

    service = SimpleNamespace(receive=receive)
    bridge = routes.Bridge(None, session, Settings(tool_burst=2), service, "", "")
    with pytest.raises(VoiceError) as error:
        asyncio.run(bridge.receive_provider(None, asyncio.Queue(), set()))
    assert error.value.code == "TOOL_LIMIT"


def test_authorized_case_fields_and_progress(voice, mongo, monkeypatch):
    from backend.auth import AuthenticatedUser
    from backend.voice import transcript_service

    client, _ = voice
    owner = str(client.users["alice"])
    stranger = str(client.users["bob"])
    case = str(mongo.cases.insert_one({"tenantId": "br",
        "createdById": owner, "firNumber": "286/2026", "title": {"hi": "Test case"},
        "legalSections": {"hi": ["BNS 303"]}, "firDocument": "85e30739-3d30-44d4-bd3a-78794f451daa",
        "rawFirMetadata": {"complainant": {"name": "Test complainant"}},
    }).inserted_id)
    another = str(mongo.cases.insert_one({"tenantId": "br", "createdById": owner}).inserted_id)
    inaccessible = str(mongo.cases.insert_one({"tenantId": "br", "createdById": stranger}).inserted_id)
    first_diary = str(mongo.case_diaries.insert_one({"tenantId": "br", "caseId": case, "diaryNo": 1}).inserted_id)
    last_diary = str(mongo.case_diaries.insert_one({"tenantId": "br", "caseId": case, "diaryNo": 2}).inserted_id)
    evidence = str(mongo.case_diary_entries.insert_one({"tenantId": "br",
        "caseId": case, "caseDiaryId": first_diary, "evidenceUpload": True,
    }).inserted_id)
    token = make_token(client.users["alice"], tokenVersion=3)
    cid = str(transcript_service.open_conversation(AuthenticatedUser(owner, "bihar", "br"), None)["_id"])
    mongo.ocr_documents.insert_one({"tenantId": "br", "user_id": owner, "conversation_id": cid,
                                     "document_id": "85e30739-3d30-44d4-bd3a-78794f451daa"})
    listing = [dict(id=case, title="Test case"), dict(id=another)]
    calls = []

    def entry(identity, text, created, history=None):
        return dict(entry_id=identity, case_id=case, diary_id=first_diary, description=text,
                    created_at=created, history=[{"action": "CREATED"}] if history is None else history)

    async def read(base, path, bearer, params=None):
        assert bearer == token
        calls.append(path)
        if path.endswith("/cases"):
            return {"data": listing[:params["limit"]], "meta": {"total": len(listing)}}
        if path.startswith("/python/ocr/"):
            return {
                "document_id": path.removesuffix("/metadata").rsplit("/", 1)[-1],
                "job_id": path.removesuffix("/metadata").rsplit("/", 1)[-1],
                "conversation_id": cid,
                "metadata": {"case_number": "C-2026", "complainant_name": "Test complainant"},
                "ocr_data": {"full_text": "preamble " * 200 + "registration mark " + "following " * 100},
            }
        if path.endswith("/diaries"):
            return {"diaries": [dict(diary_id=first_diary, diary_no=1), dict(diary_id=last_diary, diary_no=2)]}
        if path.endswith(f"/{last_diary}/progress"):
            return {"case_id": case, "diary_id": last_diary, "progress": []}
        if path.endswith(f"/{first_diary}/progress"):
            return {"case_id": case, "diary_id": first_diary, "progress": [
                entry("new", "Verified progress text", "2026-12-06T19:00:00"),
                entry("old", "Earlier entry", "2026-12-06T18:00:00Z"),
                entry(evidence, "Evidence-upload paragraph", "2026-12-06T20:00:00"),
                entry("closing", "System paragraph", "2026-12-06T21:00:00", []),
            ]}
        if path.endswith("/evidence"):
            return {"evidence": [{"evidenceId": "E1", "description": "Test evidence"}]}
        raise AssertionError(path)

    monkeypatch.setattr(real_tools.api_client, "read", read)
    session = VoiceSession("auto", conversation_id=cid)
    executor = ToolExecutor(session, False, real=real_tools.RealReads(Settings(), token, owner, cid, session=session))

    async def checks():
        from backend.voice.forwarding import collect_reads

        with collect_reads() as responses:
            assert (await executor.execute("1", "get_cases", {}))["pagination"]["total"] == 2
        assert responses == [{"data": listing, "meta": {"total": 2}}]
        assert (await executor.execute("2", "get_case_details", {"fields": ["fir_number"]}))["code"] == "CASE_AMBIGUOUS"
        fields = ["fir_number", "complainant_names", "complainant_count", "legal_sections",
                  "case_number", "incident_location"]
        result = await executor.execute("3", "get_case_details", {"selection": "newest", "fields": fields})
        assert result["fir_number"] == "286/2026"
        assert result["case_number"] == "C-2026"
        assert result["complainant_names"] == ["Test complainant"]
        assert result["recorded_complainant_count"] == 1
        assert result["legal_sections"] == ["BNS 303"]
        assert set(result["missing_fields"]) == {"incident_location", "complainant_count"}
        assert session.case_id == case and session.ocr_document_id
        assert (await executor.execute("foreign-ocr", "get_ocr_document", {
            "document_id": "fc136cda-5050-4c8c-98cb-8c36e4578484",
        }))["code"] == "RESOURCE_NOT_FOUND"
        ocr = await executor.execute("4", "get_ocr_document", {
            "fields": ["complainant_name"], "excerpt_query": "registration mark",
        })
        assert ocr["metadata"]["complainant_name"] == "Test complainant"
        assert "registration mark" in ocr["metadata"]["excerpt"] and len(ocr["metadata"]["excerpt"]) <= 800
        with collect_reads() as responses:
            progress = await executor.execute("5", "get_diary_progress", {})
        assert [item["diary_id"] for item in responses] == [last_diary, first_diary]
        assert [item["entry_id"] for item in responses[1]["progress"]] == ["new", "old"]
        assert progress["progress"][0]["description"] == "Verified progress text"
        assert progress["progress"][0]["created_at_ist"] == "2026-12-07T00:30:00+05:30"
        assert progress["has_more"]
        older = await executor.execute("6", "get_diary_progress", {
            "diary_offset": progress["next_diary_offset"], "entry_offset": progress["next_entry_offset"],
        })
        assert older["progress"][0]["description"] == "Earlier entry"
        assert (await executor.execute("7", "get_case_evidence", {}))["evidence"][0]["description"] == "Test evidence"
        before = len(calls)
        assert (await executor.execute("8", "get_diary_progress", {"case_id": inaccessible}))["code"] == "RESOURCE_NOT_FOUND"
        assert len(calls) == before
        session.case_id = None
        listing[:] = listing[:1]
        assert (await executor.execute("9", "get_case_details", {"fields": ["fir_number"]}))["case_id"] == case

    asyncio.run(checks())

    async def broken(*args):
        raise OSError("unavailable")

    monkeypatch.setattr(real_tools.api_client, "read", broken)
    assert asyncio.run(executor.execute("10", "get_cases", {}))["code"] == "TOOL_FAILED"


def test_upstream_metadata_contract_and_sanitized_logs(monkeypatch, caplog):
    import logging
    import httpx

    document_id = "85e30739-3d30-44d4-bd3a-78794f451daa"
    token = "test-bearer-secret"
    confidential = "test confidential metadata"

    async def respond(request):
        assert request.headers["authorization"] == "Bearer " + token
        assert request.url.path == f"/python/ocr/{document_id}/metadata"
        return httpx.Response(200, json={
            "job_id": document_id, "metadata_status": "completed",
            "metadata": {"complainant_name": confidential},
        })

    create_client = httpx.AsyncClient
    monkeypatch.setattr(real_tools.api_client.httpx, "AsyncClient", lambda **kwargs: create_client(
        transport=httpx.MockTransport(respond), **kwargs,
    ))
    caplog.set_level(logging.INFO, logger="igwa.voice")
    ctx = real_tools.api_client.tool_context.set(("test-session", "test-request", "get_ocr_document", "call-hash"))
    try:
        result = asyncio.run(real_tools.api_client.read(
            "http://127.0.0.1:8030", f"/python/ocr/{document_id}/metadata", token,
        ))
    finally:
        real_tools.api_client.tool_context.reset(ctx)
    assert result["metadata"]["complainant_name"] == confidential
    message = next(record.getMessage() for record in caplog.records if record.name == "igwa.voice")
    assert "/python/ocr/{id}/metadata" in message and '"status": 200' in message
    assert not any(value in message for value in (token, document_id, confidential))
