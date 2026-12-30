import time

import jwt
from bson import ObjectId

from backend import auth
from backend.voice import fir_catalog, transcript_service, workflow_store
from tests.test_chat_history import SECRET, hc, mongo, users


def test_claimless_voice_history_and_reconnect(hc, mongo, monkeypatch):
    uid = hc.users["alice"]
    owner = str(uid)
    mongo.users.update_one({"_id": uid}, {"$unset": {"state": "", "stateIsoCode": ""}})
    token = jwt.encode(dict(sub=owner, exp=int(time.time())+300, tokenVersion=3), SECRET)
    headers = {"Authorization": "Bearer " + token}
    path = "/python/chat/conversations"
    assert hc.get(path, headers=headers).status_code == 401
    monkeypatch.setenv("IGWA_LEGACY_BIHAR_USER_IDS", owner)
    user = auth.verify_access_token(token)
    assert user.legacy and user.tenant_id == "br"
    auth.actor.set(user)
    doc = transcript_service.open_conversation(user, None)
    cid = doc["_id"]
    assert doc["tenantId"] == "br"
    mongo.conversations.update_one({"_id": cid}, {"$unset": {"tenantId": ""},
                                   "$set": {"voice_workflow.case_id": None}})
    mongo.ocr_documents.insert_one(dict(user_id=owner, document_id="original", conversation_id=str(cid)))
    assert fir_catalog.owned_record(owner, "original")["document_id"] == "original"
    mongo.voice_workflow_requests.insert_one(dict(_id="old", user_id=owner, conversation_id=cid,
                                                   result={"done": True}))
    assert workflow_store.claim(user, str(cid), "old") == (None, {"done": True})
    assert workflow_store.claim(user, str(cid), "new")[0]
    assert mongo.voice_workflow_requests.find_one({"tenantId": "br"})
    assert auth.verify_access_token(token) == user
    assert transcript_service.open_conversation(user, str(cid))["_id"] == cid
    assert hc.get(path, headers=headers).status_code == 200
    assert "tenantId" not in mongo.conversations.find_one({"_id": cid})
    for tenant in ("up", None, ["br", "up"]):
        mongo.conversations.update_one({"_id": cid}, {"$set": {"tenantId": tenant}})
        assert hc.get(path + "/" + str(cid), headers=headers).status_code == 404
    mongo.users.update_one({"_id": uid}, {"$set": {"state": "Uttar Pradesh", "stateIsoCode": "up"}})
    assert hc.get(path, headers=headers).status_code == 401
