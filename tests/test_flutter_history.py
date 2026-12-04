from datetime import datetime, timezone

from bson import ObjectId

from tests.test_chat_history import chat, hc, mongo, users  # noqa: F401

ROOT = "/python/chat/conversations"


def test_flutter_history_envelopes(hc, mongo, monkeypatch):
    monkeypatch.setenv("CHAT_DIARY_API_BASE_URL", "https://diary.example.test")
    query_id = chat(hc, hc.alice).json()["conversation_id"]
    query = hc.get(f"{ROOT}/{query_id}/messages", headers=hc.alice).json()["data"]
    assert query["chat_type"] == "query" and query["case_data"] is None
    assert query["turns"][0]["action"] == "chat"
    assert query["turns"][0]["request"]["query"]
    assert query["turns"][0]["response"]["answer"]

    owner = str(hc.users["alice"])
    case = mongo.cases.insert_one({"createdById": owner, "title": {"en": "Case"},
                                   "firNumber": "FIR/05", "legalSections": "BNS 103"}).inserted_id
    case_id = str(case)
    diary = mongo.case_diaries.insert_one({"caseId": case_id, "diaryNo": 1, "contentRevision": 3}).inserted_id
    url = f"https://diary.example.test/python/api/download-pdf/{diary}?v=3"
    at = datetime(2026, 12, 4, 5, 8, 10, tzinfo=timezone.utc)
    oid = mongo.conversations.insert_one({
        "user_id": owner, "case_id": case_id, "title": "Case", "is_deleted": False,
        "created_at": at, "updated_at": at, "last_message_at": at,
    }).inserted_id
    cid = str(oid)
    refs = {"case_id": case_id, "diary_id": str(diary)}
    mongo.ocr_documents.insert_one({
        "document_id": "doc", "job_id": "job", "user_id": owner, "conversation_id": cid,
        "status": "completed", "filename": "FIR.pdf", "isFir": True,
        "ocr_data": {"pages": [{"page_number": 1, "text": "FIR"}], "full_text": "FIR"},
    })
    evidence = mongo.evidences.insert_one({
        "caseId": case_id, "diaryId": str(diary), "evidenceId": "EVD-1",
        "evidenceCategory": "PHOTOGRAPH", "originalFilename": "photo.jpg", "localPath": "private/path",
        "blobUrl": "https://private.example.test/object",
    }).inserted_id
    for n, (kind, data, references, submitted) in enumerate([
        ("ocr_result", {}, {"ocr_document_id": "doc", "job_id": "job"}, {}),
        ("diary_generated", {"diary_number": "01"}, refs, {}),
        ("paraphrase_result", {"paraphrased_text": "Rephrased."}, {}, {"text": "Draft."}),
        ("progress_added", {}, {**refs, "entry_id": "entry"}, {}),
        ("evidence_added", {"evidence": [{"evidence_id": "EVD-1"}]}, refs,
         {"files": [{"filename": "photo.jpg", "category": "PHOTOGRAPH"}]}),
    ]):
        common = {"user_id": owner, "conversation_id": oid, "request_id": str(n),
                  "created_at": at, "updated_at": at, "status": "completed", "source": "case_diary"}
        mongo.messages.insert_many([
            {**common, "role": "user", "type": "text", "data": submitted,
             "sequence_number": n * 2 + 1, "content": "Input"},
            {**common, "role": "assistant", "type": kind, "references": references,
             "data": data, "sequence_number": n * 2 + 2},
        ])

    listing = hc.get(ROOT, headers=hc.alice)
    assert listing.status_code == 200
    result = listing.json()
    assert set(result) == {"success", "status_code", "data"}
    assert result["status_code"] == 200
    listed = {item["conversation_id"]: item for item in result["data"]}
    assert listed[cid] == {
        "conversation_id": cid, "chat_type": "case_diary", "title": "Case", "case_id": case_id,
        "fir_number": "FIR/05", "latest_diary_url": url, "message_count": 10,
        "created_at": "2026-12-04T05:08:10.000Z", "updated_at": "2026-12-04T05:08:10.000Z",
    }
    assert listed[query_id]["fir_number"] is None and listed[query_id]["latest_diary_url"] is None
    first = hc.get(ROOT, params={"limit": 1}, headers=hc.alice).json()
    second = hc.get(ROOT, params={"limit": 1, "cursor": first["next_cursor"]}, headers=hc.alice).json()
    assert first["data"][0]["conversation_id"] != second["data"][0]["conversation_id"]

    response = hc.get(f"{ROOT}/{cid}/messages", headers=hc.alice)
    assert response.status_code == 200, response.text
    detail = response.json()["data"]
    assert detail["id"] == cid and detail["diary_id"] == str(diary)
    assert detail["case_data"]["legalSections"] == ["BNS 103"]
    assert [turn["action"] for turn in detail["turns"]] == [
        "ocr", "create_case_diary", "paraphrase", "case_progress", "upload_evidence",
    ]
    assert detail["turns"][0]["response"]["ocr_data"]["full_text"] == "FIR"
    assert detail["turns"][1]["response"]["pdf_download_url"] == url
    assert detail["turns"][2]["request"]["text"] == "Draft."
    assert detail["turns"][3]["response"]["entry_id"] == "entry"
    assert detail["turns"][4]["request"]["evidence_category"] == ["PHOTOGRAPH"]
    item = detail["turns"][4]["response"]["evidence"][0]
    assert item["url"] == f"https://diary.example.test/python/api/evidence/{evidence}/file"
    assert "localPath" not in item and "blobUrl" not in item
    assert hc.get(f"{ROOT}/{cid}/messge", headers=hc.alice).json() == response.json()
    assert hc.get(f"{ROOT}/{cid}/messages", headers=hc.bob).status_code == 404
    assert hc.get(ROOT, headers=hc.bob).json()["data"] == []
    mongo.cases.update_one({"_id": case}, {"$set": {"createdById": str(hc.users["bob"])}})
    assert hc.get(f"{ROOT}/{cid}/messages", headers=hc.alice).status_code == 404
    assert cid not in {item["conversation_id"] for item in hc.get(ROOT, headers=hc.alice).json()["data"]}
