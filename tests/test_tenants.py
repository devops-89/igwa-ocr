"""Synthetic tenant and transfer regressions. No downstream network requests."""
import asyncio
import time

import jwt
import pytest
from bson import ObjectId

from backend import auth, history_service
from backend.history_pdf import pdf_fields
from backend.resource_access import authorize_references
from backend.service import APIError
from backend.voice import fir_catalog, transcript_service, workflow_store
from tests.test_chat_history import SECRET, auth as headers, hc, mongo, users, make_token
from tests.test_admin_history import admin, path
from tests.voice.test_voice_routes import LIVE, receive_until, voice
from tests.voice.test_workflow import flow

UP = {"state": "uttar pradesh", "stateIsoCode": "up"}
BR = {"state": "bihar", "stateIsoCode": "br"}


@pytest.mark.parametrize("claims", [
    {}, {"isoCode": "br", "state": "bihar"}, {**BR, "stateIsoCode": " br"},
    {**BR, "stateIsoCode": "xx"}, {**BR, "stateIsoCode": ["br"]}, {**BR, "state": "uttar pradesh"},
    {**BR, "isoCode": "up"}, {**BR, "isoCode": None}, UP, {**BR, "tokenVersion": 2},
])
def test_rejected_identity(hc, claims):
    token = jwt.encode(dict(sub=str(hc.users["alice"]), exp=int(time.time()) + 60, **claims), SECRET)
    response = hc.get("/python/chat/conversations", headers={"Authorization": "Bearer " + token})
    assert response.status_code == 401


def test_transfer_and_same_request_id(hc, mongo, admin):
    uid = hc.users["alice"]
    owner = str(uid)
    previous = None
    for identity in (BR, UP):
        mongo.users.update_one({"_id": uid}, {"$set": identity})
        user = auth.verify_access_token(make_token(uid, **identity))
        binding = auth.actor.set(user)
        try:
            cid = transcript_service.open_conversation(user, None, request_id="same")["_id"]
            assert cid != previous
            if previous:
                assert hc.get(path(), headers=admin).status_code == 404
                assert hc.get("/python/chat/conversations", headers=hc.alice).status_code == 401
                for method in ("get", "delete"):
                    assert getattr(hc, method)(f"/python/chat/conversations/{previous}",
                                               headers=headers(uid, **identity)).status_code == 404
                with pytest.raises(APIError):
                    transcript_service.open_conversation(user, str(previous))
            previous = cid
            assert workflow_store.claim(user, str(cid), "same")[0]
            assert workflow_store.claim(user, str(cid), "same")[0] is None
            transcript_service.persist(user, str(cid), "same", {"type": "transcript.user", "text": "Test"})
            for other in (None, "br" if user.tenant_id == "up" else "up"):
                mongo.messages.insert_one(dict(user_id=owner, conversation_id=cid, tenantId=other,
                                               role="assistant", request_id=f"foreign/{other}",
                                               sequence_number=3 if other else 4, status="completed"))
                case = mongo.cases.insert_one(dict(createdById=owner, tenantId=other)).inserted_id
                with pytest.raises(APIError):
                    authorize_references(owner, str(case))
                authorized = mongo.cases.insert_one(dict(createdById=owner, tenantId=user.tenant_id)).inserted_id
                mongo.evidences.insert_one(dict(caseId=str(authorized), tenantId=other, evidenceId="foreign"))
                with pytest.raises(APIError):
                    authorize_references(owner, str(authorized), "foreign")
                mongo.ocr_documents.insert_one(dict(tenantId=other, user_id=owner, document_id=str(case),
                    conversation_id=str(cid), original_file=dict(upload_status="completed",
                                                                storage_url="https://example.test/file")))
                assert pdf_fields(owner, cid, [str(case)])[str(case)]["file_url"] is None
                with pytest.raises(APIError):
                    fir_catalog.owned_record(owner, str(case))
            assert history_service.get_conversation(user, str(cid))["message_count"] == 1
            assert len(transcript_service.recent_messages(user, str(cid))) == 1
        finally:
            auth.actor.reset(binding)


def test_concurrent_voice_and_reconnect(voice, mongo):
    client, _ = voice
    uid = client.users["bob"]
    mongo.users.update_one({"_id": uid}, {"$set": UP})
    up = headers(uid, state="  Uttar Pradesh ", stateIsoCode="UP", isoCode="up")
    with client.websocket_connect(LIVE, headers=client.alice) as br, client.websocket_connect(LIVE, headers=up) as ws:
        for socket, tenant in ((br, "br"), (ws, "up")):
            socket.send_json({"type": "session.start"})
            cid = receive_until(socket, "session.started")["conversation_id"]
            assert mongo.conversations.find_one({"_id": ObjectId(cid)})["tenantId"] == tenant
    with client.websocket_connect(LIVE, headers=up) as ws:
        ws.send_json({"type": "session.start", "conversation_id": cid})
        assert receive_until(ws, "session.started")["conversation_id"] == cid


def test_transfer_invalidates_pending_confirmation(flow, mongo):
    user, _, _, _, doc, _, _, writes, _, build = flow
    orchestration, _ = build()

    async def run():
        assert (await orchestration.uploaded(doc))["ok"]
        await orchestration.prepare(user, "generate_case_diary", {})
        key = orchestration.pending["id"]
        mongo.users.update_one({"_id": ObjectId(user.user_id)}, {"$set": UP})
        with pytest.raises(APIError) as exc:
            await orchestration.confirm(key, True)
        assert exc.value.status_code == 401 and not writes
    asyncio.run(run())
