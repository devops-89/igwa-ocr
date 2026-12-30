"""Run with python -B tools/check_diary_tenants.py from Chatbot. No external services."""
import asyncio
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4

root = Path(__file__).resolve().parents[1]
diary = root.parent / "igwa_diary"
sys.path.insert(0, str(root))
sys.path.extend(map(str, (diary, diary / "tests", diary / ".venv/Lib/site-packages")))

import httpx
from bson import ObjectId
from backend import auth, db, history_service
from backend.config import get_settings
from backend.history_routes import _diary_base_url
from backend.voice import workflow, real_tools, transcript_service, settings
from backend.voice.session_manager import VoiceSession
from diary_test_support import IsolatedDiaryTest, USER_A, token, api
from igwa_diary.llm_client import LLMClient
from igwa_diary.formatters.html_formatter import jinja_env


async def exercise(test, code, state, has_application):
    base = "http://127.0.0.1:8010"
    os.environ.update(DIARY_ENV="local", DIARY_ENABLE_UP="true", IGWA_DIARY_BASE_URL=base,
                      CHAT_DIARY_API_BASE_URL=base, VOICE_ENABLE_REAL_READ_TOOLS="true",
                      VOICE_ENABLE_WORKFLOW_WRITES="true", DIARY_REQUEST_TIMEOUT="90")
    get_settings.cache_clear()
    settings.get_settings.cache_clear()
    config = settings.get_settings()
    assert config.diary_api_base_url == _diary_base_url(None) == base
    test.db.users.insert_one(dict(_id=ObjectId(USER_A), status="ACTIVE", state=state, stateIsoCode=code))
    bearer = token(state=state, stateIsoCode=code)
    user = auth.verify_access_token(bearer)
    auth.actor.set(user)
    cid = str(transcript_service.open_conversation(user, None)["_id"])
    doc = str(uuid4())
    record = dict(document_id=doc, job_id=doc, tenantId=code, user_id=USER_A, conversation_id=cid,
                  status="completed", metadata_status="completed", isFir=True,
                  metadata=dict(fir_number="42/2026", fir_date="2026-12-06", district="District",
                                police_station="Station", complainant_name="Synthetic",
                                application=dict(found=True, text="Synthetic complaint.")),
                  ocr_data=dict(full_text="Synthetic complaint."))
    if not has_application:
        record["metadata"]["application"] = dict(found=False, text="")
        record["ocr_data"]["full_text"] = "Synthetic FIR"
    test.db.ocr_documents.insert_one(record)
    session = VoiceSession("auto", conversation_id=cid)
    access = real_tools.RealReads(config, bearer, USER_A, cid, session=session)
    flow = workflow.VoiceWorkflow(access, session, lambda *a, **k: None, lambda event: None)
    transport = httpx.ASGITransport(app=api.app, client=("127.0.0.1", 50000))
    original = httpx.AsyncClient

    async def dispatch(request):
        assert request.headers["authorization"] == "Bearer " + bearer
        if request.url.path.startswith("/python/ocr/"):
            return httpx.Response(200, json=dict(success=True, **{k:v for k,v in record.items() if k != "_id"}))
        if request.url.path.endswith("/process-fir-payload"):
            posted = json.loads(request.content)
            if has_application:
                assert posted["application"] == "Synthetic complaint."
            else:
                assert "application" not in posted
        response = await transport.handle_async_request(request)
        print(code, request.method, request.url.path, response.status_code, flush=True)
        if response.status_code >= 400:
            print((await response.aread())[:400])
        return response

    def client(**kwargs):
        return original(transport=httpx.MockTransport(dispatch), **kwargs)

    async def write(name, **args):
        preview = await flow.prepare(user, name, args)
        assert preview["code"] == "CONFIRMATION_REQUIRED", preview
        _, result = await flow.confirm(flow.pending["id"], True)
        assert result["ok"], result
        assert result["api_response"]["diary_details"]["diary_id"] == result["diary_id"]
        return result

    with patch.object(httpx, "AsyncClient", client), patch.object(
        jinja_env, "get_template", wraps=jinja_env.get_template
    ) as rendered:
        assert (await flow.uploaded(doc))["ok"]
        first = await write("generate_case_diary")
        expected = {"br": "br/v1/form_120a_paged.html", "up": "up/v1/case_diary.html"}
        rendered.assert_any_call(expected[code])
        case = first["case_id"]
        assert test.db.cases.find_one({"_id": ObjectId(case), "tenantId": code})
        await write("add_case_progress", progress="Synthetic visit")
        async with client(base_url=base, headers={"Authorization": "Bearer " + bearer}) as http:
            path = "/python/api"
            upload = await http.post(f"{path}/{case}/evidence/upload",
                                     data=dict(evidence_category="OTHER", conversation_id=cid),
                                     files={"files": ("note.txt", b"test", "text/plain")})
            assert upload.status_code == 200
            for url in ("/cases", f"/case/{case}/evidence"):
                assert (await http.get(path + url)).status_code == 200
            await write("lock_diary")
            pdf = await http.get(path + "/download-pdf/" + first["diary_id"])
            assert pdf.content.startswith(b"%PDF")
            next_diary = await write("add_case_progress", progress="Second synthetic visit")
            assert next_diary["diary_id"] != first["diary_id"]
        messages = list(test.db.messages.find({"conversation_id": ObjectId(cid)}).sort("sequence_number"))
        assert messages and all(m["tenantId"] == code for m in messages)
        assert [m["sequence_number"] for m in messages] == list(range(1, len(messages)+1))
        assert history_service.get_conversation(user, cid)["message_count"] == len(messages)
        print(code, "verified", len(messages), "messages", len(pdf.content), "PDF bytes")


if __name__ == "__main__":
    for code, state, has_application in (
        ("up", "uttar pradesh", False), ("up", "uttar pradesh", True), ("br", "bihar", True)
    ):
        test = IsolatedDiaryTest()
        try:
            test.setUp()
            db.override_database(test.db)
            with patch.object(LLMClient, "is_available", return_value=False):
                asyncio.run(exercise(test, code, state, has_application))
        finally:
            db.override_database(None)
            test.doCleanups()
