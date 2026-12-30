"""Existing OCR records, restored voice sessions and explicit diary approvals."""

import asyncio
from uuid import uuid4

from bson import ObjectId
from google.genai import types
import pytest

from backend.service import APIError
from backend.voice import routes, transcript_service, workflow
from backend.voice.forwarding import collect_reads
from backend.voice.settings import get_settings
from tests.test_chat_history import hc, mongo, users
from tests.voice.test_voice_routes import FakeLive, LIVE, receive_until, voice
from tests.voice.test_workflow import APPLICATION, flow


def test_websocket_restores_verified_fir_and_approves_after_reconnect(flow, voice, monkeypatch):
    client, _ = voice
    _, cid, _, _, doc, _, _, posts, _, build = flow
    original, _ = build()
    headers = {"Authorization": "Bearer " + original.access.token}
    monkeypatch.setenv("VOICE_ENABLE_REAL_READ_TOOLS", "true")
    monkeypatch.setenv("VOICE_ENABLE_WORKFLOW_WRITES", "true")
    get_settings.cache_clear()
    contexts = []

    class Provider(FakeLive):
        async def receive(self, connection):
            contexts.append(self.context)
            if len(contexts) > 1:
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
                    types.FunctionCall(id="generate", name="generate_case_diary", args={}),
                ]))
            await asyncio.Future()

        async def send_control(self, *args):
            pass

        async def send_tools(self, *args):
            pass

    monkeypatch.setattr(routes, "GeminiLiveService", Provider)
    start = {"type": "session.start", "conversation_id": cid, "language": "hi"}
    with client.websocket_connect(LIVE, headers=headers) as socket:
        socket.send_json(start)
        receive_until(socket, "session.started")
        socket.send_json({"type": "upload_completed", "document_id": doc})
        assert receive_until(socket, "ocr_completed")["diary_eligible"]
        socket.send_json({"type": "session.end"})
        while socket.receive()["type"] != "websocket.close":
            pass
    with client.websocket_connect(LIVE, headers=headers) as socket:
        socket.send_json(start)
        assert receive_until(socket, "session.started")["conversation_id"] == cid
        restored = receive_until(socket, "fir.context")
        assert restored["verified"] and restored["document_id"] == doc and restored["fir_number"] == "42/2026"
        review = receive_until(socket, "confirmation_required")
        assert review["verified_document_id"] == doc and not posts
        assert contexts[-1]["fir_context"]["diary_eligible"]
        assert APPLICATION not in str(contexts[-1]) and "ocr_data" not in str(contexts[-1])
        socket.send_json({"type": "workflow.confirm", "confirmation_id": review["confirmation_id"]})
        result = receive_until(socket, "workflow.result")["result"]
        assert result["ok"] and result["api_response"]["case_diary"]["entries"][0]["markdown"] == "Full diary"
        assert "api_response" not in receive_until(socket, "diary_generated")
        assert len(posts) == 1
        socket.send_json({"type": "session.end"})


def test_fir_search_selection_and_reuse_across_conversations(flow, mongo, monkeypatch):
    user, cid, case, _, doc, foreign, _, posts, events, build = flow
    mongo.ocr_documents.delete_one({"document_id": doc})
    source = str(transcript_service.open_conversation(user, None)["_id"])
    other = str(uuid4())
    metadata = {"fir_number": "86/2024", "police_station": "Station", "district": "District",
                "fir_date": "2026-12-06", "complainant_name": "Fixture",
                "application": {"found": True, "text": APPLICATION, "start_page": 1, "end_page": 2}}
    mongo.cases.update_one({"_id": ObjectId(case)}, {"$set": {"firNumber": "86/2024"}})
    for identity, owner, fields in (
        (doc, user.user_id, metadata),
        (other, user.user_id, {**metadata, "police_station": "West", "district": "Other", "fir_date": "2024-08-21"}),
        (foreign, str(ObjectId()), metadata),
    ):
        mongo.ocr_documents.insert_one({"tenantId": "br", "document_id": identity, "conversation_id": source, "user_id": owner,
                                        "isFir": True, "metadata": fields, "metadata_status": "completed",
                                        "status": "completed", "ocr_data": {"full_text": "Private FIR"}})
    request = workflow.api_client.request
    reads = []

    async def existing(method, base, path, token, **kwargs):
        if method == "POST":
            return await request(method, base, path, token, **kwargs)
        assert method == "GET" and path == f"/python/ocr/{doc}"
        reads.append(path)
        return {"success": True, **mongo.ocr_documents.find_one({"document_id": doc}, {"_id": 0})}

    monkeypatch.setattr(workflow.api_client, "request", existing)

    async def run():
        current, tool = build()
        await current.restore(user, transcript_service.open_conversation(user, cid))
        assert current.verified_document_id is None and not current.session.case_id
        listing = await tool.execute("list", "get_uploaded_firs", {})
        assert {item["document_id"] for item in listing["firs"]} == {doc, other}
        assert "application" not in str(listing)
        args = {"fir_number": "86/24"}
        ambiguous = await tool.execute("search", "search_uploaded_fir", args)
        assert ambiguous["code"] == "FIR_AMBIGUOUS" and len(ambiguous["firs"]) == 2
        assert (await tool.execute("ambiguous", "generate_case_diary", args))["code"] == "FIR_AMBIGUOUS"
        assert not current.pending and not posts and not reads
        assert (await tool.execute("other", "select_fir_document", {"document_id": foreign}))["code"] == "OCR_DOCUMENT_NOT_FOUND"
        for field, value in (("district", "District"), ("police_station", "station"), ("fir_date", "06/12/2026")):
            match = await tool.execute(field, "search_uploaded_fir", {**args, field: value})
            assert match["ok"] and [r["document_id"] for r in match["firs"]] == [doc]
        with collect_reads() as responses:
            selected = await tool.execute("select", "select_fir_document", {"document_id": doc})
        assert selected["verified"] and responses[0]["ocr_data"]["full_text"] == "Private FIR"
        assert "ocr_data" not in selected and not current.session.case_id
        assert (await tool.execute("review", "generate_case_diary", args))["code"] == "CONFIRMATION_REQUIRED"
        stale = current.pending["id"]
        resumed, tool = build()
        await resumed.restore(user, transcript_service.open_conversation(user, cid))
        assert resumed.verified_document_id == resumed.session.ocr_document_id == doc
        assert resumed.last_fir_status == "READY" and not resumed.session.case_id
        assert not (await resumed.confirm(stale, True))[1]["ok"] and not posts
        for index in range(2):
            assert (await tool.execute(str(index), "generate_case_diary", args))["code"] == "CONFIRMATION_REQUIRED"
            assert resumed.pending["body"]["conversation_id"] == cid
            result = (await resumed.confirm(resumed.pending["id"], True))[1]
            assert result["ok"]
            if index:
                assert result["duplicate"] and result["api_response_source"] == "verified_existing_diary"
        assert len(posts) == 1 and posts[0][1]["firDocument"] == doc
        assert not any(kind == "upload_required" for kind, _ in events)
        mongo.ocr_documents.update_one({"document_id": doc}, {"$set": {"deleted_at": "deleted"}})
        fresh, tool = build()
        await fresh.restore(user, transcript_service.open_conversation(user, cid))
        assert fresh.last_fir_status == "OCR_DOCUMENT_NOT_FOUND" and not fresh.verified_document_id
        assert (await tool.execute("retry", "generate_case_diary", {}))["code"] == "OCR_DOCUMENT_NOT_FOUND"
        assert len(posts) == 1

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["OCR_PENDING", "OCR_METADATA_UNAVAILABLE", "OCR_DOCUMENT_NOT_FOUND",
                                    "OCR_SERVICE_UNAVAILABLE", "NON_FIR_DOCUMENT"])
def test_restore_failures_do_not_request_upload_or_write(flow, monkeypatch, outcome):
    user, cid, _, _, doc, _, _, posts, events, build = flow
    current, _ = build()
    resumed, tool = build()
    original = resumed.document

    async def unavailable(identity):
        if outcome == "OCR_SERVICE_UNAVAILABLE":
            raise TimeoutError
        if outcome == "OCR_DOCUMENT_NOT_FOUND":
            raise APIError(404, "resource_not_found", "Missing")
        record = await original(identity)
        if outcome == "OCR_PENDING":
            return {**record, "status": "processing"}
        if outcome == "NON_FIR_DOCUMENT":
            return {**record, "isFir": False, "metadata": {"document_type": "Application"}}
        return {**record, "metadata": {}}

    async def run():
        assert (await current.uploaded(doc))["ok"]
        monkeypatch.setattr(resumed, "document", unavailable)
        await resumed.restore(user, transcript_service.open_conversation(user, cid))
        assert not resumed.fir_context["ok"] and resumed.fir_context["code"] == outcome
        assert (await tool.execute("blocked", "generate_case_diary", {}))["code"] == outcome
        assert not posts and not any(kind == "upload_required" for kind, _ in events)
        monkeypatch.setattr(resumed, "document", original)
        assert (await tool.execute("retry", "generate_case_diary", {}))["code"] == "CONFIRMATION_REQUIRED"
        assert resumed.verified_document_id == doc and not posts

    asyncio.run(run())


def test_disconnect_mid_ocr_then_recover_in_new_workflow(flow):
    user, cid, _, _, doc, _, state, posts, events, build = flow

    async def run():
        current, _ = build()
        state["ocr_status"] = "processing"
        task = asyncio.create_task(current.uploaded(doc))
        async with asyncio.timeout(3):
            while not any(kind == "ocr_processing" for kind, _ in events):
                await asyncio.sleep(.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        resumed, tool = build()
        await resumed.restore(user, transcript_service.open_conversation(user, cid))
        assert resumed.last_fir_status == "OCR_PENDING" and not resumed.verified_document_id
        state["ocr_status"] = "completed"
        assert (await tool.execute("generate", "generate_case_diary", {}))["code"] == "CONFIRMATION_REQUIRED"
        saved = transcript_service.open_conversation(user, cid)["voice_workflow"]
        assert saved["ocr_status"] == "READY" and saved["ocr_classification"] == "FIR"
        assert saved["document_id"] == doc and saved["fir_number"] == "42/2026" and not posts

    asyncio.run(run())


def test_number_lookup_existing_diary_and_case_conflict(flow, mongo):
    user, cid, case, _, doc, _, state, posts, events, build = flow
    mongo.ocr_documents.insert_one({"tenantId": "br", "document_id": doc, "user_id": user.user_id, "conversation_id": cid,
                                    "status": "completed", "metadata_status": "completed", "isFir": True,
                                    "metadata": {"fir_number": "42/2026"}})
    mongo.cases.update_one({"_id": ObjectId(case)}, {"$set": {"firDocument": doc}})
    state["diary"] = True

    async def run():
        fresh_id = str(transcript_service.open_conversation(user, None)["_id"])
        current, tool = build(fresh_id)
        await current.restore(user, transcript_service.open_conversation(user, fresh_id))
        missing = await tool.execute("missing", "generate_case_diary", {"fir_number": "99/26"})
        assert missing["code"] == "FIR_NOT_FOUND" and not current.pending
        result = await tool.execute("existing", "generate_case_diary", {"fir_number": "42/26"})
        assert result["diary_reused"] and result["case_id"] == case and not posts
        assert current.session.case_id is None and not current.pending
        assert events[-1][0] == "diary_generated"
        assert events[-1][1]["api_response_source"] == "verified_existing_diary"
        assert "api_response" not in result
        stored = transcript_service.open_conversation(user, fresh_id)
        assert not stored.get("case_id") and not stored["voice_workflow"].get("case_id")
        assert stored["voice_workflow"]["document_id"] == doc

        unrelated = str(mongo.cases.insert_one({"tenantId": "br", "createdById": user.user_id, "firNumber": "99/26"}).inserted_id)
        mongo.conversations.update_one({"_id": ObjectId(fresh_id)}, {"$set": {"case_id": unrelated}})
        resumed, tool = build(fresh_id)
        await resumed.restore(user, transcript_service.open_conversation(user, fresh_id))
        assert resumed.last_fir_status == "WORKFLOW_CONFLICT" and not resumed.verified_document_id
        blocked = await tool.execute("blocked", "select_fir_document", {"document_id": doc})
        assert blocked["code"] == "WORKFLOW_CONFLICT" and not posts

    asyncio.run(run())


def test_stale_session_cannot_overwrite_new_selection(flow, mongo):
    user, cid, _, _, doc, _, _, posts, _, build = flow
    current, tool = build()

    async def run():
        await current.uploaded(doc)
        other = str(uuid4())
        mongo.conversations.update_one({"_id": ObjectId(cid)}, {"$set": {"voice_workflow.document_id": other}})
        assert (await tool.execute("stale", "generate_case_diary", {}))["code"] == "FIR_CHANGED"
        assert not posts and not current.pending
        assert transcript_service.open_conversation(user, cid)["voice_workflow"]["document_id"] == other

    asyncio.run(run())
