import time

import jwt
from bson import ObjectId
from fastapi.testclient import TestClient

import main
from ocr_test_auth import JWT_SECRET, USER_ID
from test_ocr_auth import pipeline, upload, stored_document


def test_legacy_fir_and_stamped_upload(pipeline, mock_mongo, ocr_collection, monkeypatch):
    db = mock_mongo.Igwa
    db.users.update_one({"_id": ObjectId(USER_ID)}, {"$unset": {"state": "", "stateIsoCode": "", "tenantId": ""}})
    token = jwt.encode(dict(sub=USER_ID, exp=int(time.time())+300, tokenType="access", tokenVersion=1), JWT_SECRET)
    headers = {"Authorization": "Bearer " + token}
    stored_document()
    ocr_collection.update_one({}, {"$unset": {"tenantId": ""}})
    with TestClient(main.app) as client:
        path = "/python/ocr/sample"
        assert client.get(path, headers=headers).status_code == 401
        monkeypatch.setenv("IGWA_LEGACY_BIHAR_USER_IDS", USER_ID)
        assert client.get(path, headers=headers).status_code == 200
        assert "tenantId" not in ocr_collection.find_one()
        parent = db.conversations.insert_one(dict(user_id=USER_ID, is_deleted=False)).inserted_id
        ocr_collection.update_one({}, {"$set": {"conversation_id": str(parent)}})
        assert client.get(path, headers=headers).status_code == 200
        db.conversations.update_one({"_id": parent}, {"$set": {"tenantId": "up"}})
        assert client.get(path, headers=headers).status_code == 404
        ocr_collection.update_one({}, {"$set": {"tenantId": "up"}})
        assert client.get(path, headers=headers).status_code == 404
        response = upload(client, headers)
        assert response.status_code == 200
        assert ocr_collection.find_one({"document_id": response.json()["document_id"]})["tenantId"] == "br"
        assert db.conversations.find_one({"_id": ObjectId(response.json()["conversation_id"])})["tenantId"] == "br"
        assert db.messages.count_documents({"tenantId": "br"}) == 2
        db.users.update_one({"_id": ObjectId(USER_ID)}, {"$set": {"status": "DISABLED"}})
        assert client.get(path, headers=headers).status_code == 401
