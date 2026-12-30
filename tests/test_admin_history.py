import json
from uuid import uuid4

import pytest
from bson import ObjectId

from tests.test_chat_history import auth, chat, hc, mongo, users  # noqa: F401


ALICE = str(uuid4())
BOB = str(uuid4())


def path(identity_id=ALICE):
    return f"/python/chat/admin/user/{identity_id}/conversations"


@pytest.fixture
def admin(hc, mongo):
    mongo.users.update_one({"_id": hc.users["alice"]}, {"$set": {"identityId": ALICE}})
    mongo.users.update_one({"_id": hc.users["bob"]}, {"$set": {"role": "SUPER_ADMIN", "identityId": BOB}})
    return hc.bob


def test_authorization_and_audit(hc, admin, mongo, tmp_path):
    url = path()
    assert hc.get(url).status_code == 401
    assert hc.get(url, headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert hc.get(url, headers=auth(hc.users["alice"], role="SUPER_ADMIN")).status_code == 403
    assert hc.get(url + "?q=private-title", headers=admin).status_code == 200
    mongo.users.update_one({"_id": hc.users["bob"]}, {"$set": {"role": "USER"}})
    assert hc.get(url, headers=admin).status_code == 403
    text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    logs = [json.loads(line) for line in text.splitlines()]
    assert [row["status"] for row in logs] == [401, 401, 403, 200, 403]
    assert logs[3]["actor_id"] == str(hc.users["bob"])
    assert logs[3]["target_id"] == str(hc.users["alice"])
    assert "private-title" not in text and admin["Authorization"] not in text


def test_ownership(hc, admin, mongo):
    url = path()
    cid = chat(hc, hc.alice).json()["conversation_id"]
    suffix = f"/{cid}/messages"
    assert hc.get(path(uuid4()), headers=admin).status_code == 404
    assert hc.get(path(BOB) + suffix, headers=admin).status_code == 404
    assert hc.get("/python/chat/conversations" + suffix, headers=admin).status_code == 404
    assert hc.delete(url + "/" + cid, headers=admin).status_code in (404, 405)
    mongo.conversations.update_one({"_id": ObjectId(cid)}, {"$set": {"is_deleted": True}})
    assert hc.get(url, headers=admin).json()["data"] == []
    assert hc.get(url + suffix, headers=admin).status_code == 404


@pytest.mark.parametrize("fmt", ["flutter", "raw"])
def test_pages_and_references(hc, admin, mongo, fmt):
    url = path()
    cid = chat(hc, hc.alice).json()["conversation_id"]
    chat(hc, hc.alice, conversation_id=cid)
    chat(hc, hc.alice)
    suffix = f"/{cid}/messages"
    for route in ("", suffix):
        params = {"format": fmt}
        expected = hc.get("/python/chat/conversations" + route, params=params, headers=hc.alice)
        result = hc.get(url + route, params=params, headers=admin)
        assert result.status_code == 200
        assert result.json() == expected.json()
        assert hc.get(url + route + "?limit=101", headers=admin).status_code == 422
        params["limit"] = 1
        pages = []
        while True:
            body = hc.get(url + route, params=params, headers=admin).json()
            page = body["data"] if fmt == "raw" else body
            rows = page["messages" if route else "conversations"] if fmt == "raw" else (
                body["data"]["turns"] if route else body["data"])
            assert len(rows) == 1 and rows[0] not in pages
            pages.extend(rows)
            if not page.get("has_more"):
                break
            params["cursor"] = page["next_cursor"]
        assert len(pages) == (4 if route and fmt == "raw" else 2)
    mongo.ocr_documents.insert_one({"tenantId": "br", "document_id": "foreign", "conversation_id": cid,
                                    "status": "completed", "user_id": str(hc.users["bob"])})
    mongo.messages.update_many({"conversation_id": ObjectId(cid), "role": "assistant"},
                               {"$set": {"references": {"ocr_document_id": "foreign"}}})
    assert hc.get(url + suffix + "?format=" + fmt, headers=admin).status_code == 404
    foreign = mongo.cases.insert_one({"tenantId": "br", "createdById": str(hc.users["bob"])}).inserted_id
    mongo.conversations.update_one({"_id": ObjectId(cid)}, {"$set": {"case_id": str(foreign)}})
    assert hc.get(url + suffix, headers=admin).status_code == 404


def test_rate(hc, admin, monkeypatch):
    monkeypatch.setattr("backend.admin_history.READS_PER_MINUTE", 1)
    assert hc.get(path(), headers=admin).status_code == 200
    assert hc.get(path(BOB), headers=admin).status_code == 429



def test_mixed_history(hc, admin, mongo):
    uid = str(hc.users["alice"])
    cid = chat(hc, hc.alice).json()["conversation_id"]
    oid = ObjectId(cid)
    mongo.messages.update_many({"conversation_id": oid}, {"$set": {"source": "voice"}})
    case = str(mongo.cases.insert_one({"tenantId": "br", "createdById": uid}).inserted_id)
    mongo.conversations.update_one({"_id": oid}, {"$set": {"case_id": case}})
    diary = str(mongo.case_diaries.insert_one({"tenantId": "br", "caseId": case, "diaryNo": 1, "isLocked": True}).inserted_id)
    refs = {"case_id": case, "diary_id": diary}
    pdf = "https://example.org/fir.pdf"
    mongo.ocr_documents.insert_one({"tenantId": "br",
        "document_id": "doc", "job_id": "job", "user_id": uid, "conversation_id": cid,
        "status": "completed", "filename": "FIR.pdf",
        "original_file": {"upload_status": "completed", "storage_url": pdf},
    })
    mongo.evidences.insert_one({"tenantId": "br", "caseId": case, "diaryId": diary, "evidenceId": "E1",
                                "originalFilename": "e.jpg"})
    at = mongo.conversations.find_one({"_id": oid})["created_at"]
    for i, kind in enumerate(["ocr_result", "diary_generated", "progress_added", "evidence_added", "diary_locked"]):
        common = {"tenantId": "br","user_id": uid, "conversation_id": oid, "status": "completed", "request_id": str(i),
                  "created_at": at, "updated_at": at, "source": "ocr" if not i else "case_diary"}
        mongo.messages.insert_many([
            {**common, "role": "user", "sequence_number": 3 + 2*i, "type": "text", "content": "request"},
            {**common, "role": "assistant", "sequence_number": 4 + 2*i, "type": kind,
             "references": refs if i else {"ocr_document_id": "doc", "job_id": "job"},
             "data": {"evidence": [{"evidence_id": "E1"}]} if i == 3 else {}},
        ])
    suffix = f"/{cid}/messages"
    actual = hc.get(path() + suffix, headers=admin).json()["data"]
    expected = hc.get("/python/chat/conversations" + suffix, headers=hc.alice).json()["data"]
    assert actual["turns"][:-1] == expected["turns"]
    assert [row["action"] for row in actual["turns"]] == [
        "chat", "ocr", "create_case_diary", "case_progress", "upload_evidence", "lock_diary",
    ]
    assert actual["turns"][1]["request"]["files"][0]["file_url"] == pdf
    assert actual["turns"][4]["response"]["evidence"][0]["originalFilename"] == "e.jpg"
    assert hc.get(path(), headers=admin).json() == hc.get("/python/chat/conversations", headers=hc.alice).json()


@pytest.mark.parametrize("change", [{"status": "INACTIVE"}, {"deletedAt": "deleted"}, None])
def test_target_resolution(hc, admin, mongo, change):
    cid = chat(hc, hc.alice).json()["conversation_id"]
    if change is None:
        mongo.users.insert_one({"identityId": ALICE, "status": "ACTIVE"})
    else:
        mongo.users.update_one({"_id": hc.users["alice"]}, {"$set": change})
    for suffix in ("", f"/{cid}/messages"):
        assert hc.get(path() + suffix, headers=admin).status_code == 404
        assert hc.get(path(uuid4()) + suffix, headers=admin).status_code == 404
        assert hc.get(path(hc.users["alice"]) + suffix, headers=admin).status_code == 422


def test_admin_openapi(hc):
    paths = hc.app.openapi()["paths"]
    for suffix in ("", "/{conversation_id}/messages"):
        params = paths[path("{identityId}") + suffix]["get"]["parameters"]
        assert not any(p["name"] == "user_id" for p in params)
        identity = next(p for p in params if p["name"] == "identityId")
        assert identity["in"] == "path" and identity["schema"]["format"] == "uuid"
