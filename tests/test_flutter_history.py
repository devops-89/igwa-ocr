from datetime import datetime, timezone
from unittest.mock import patch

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
    blob = "https://test.public.blob.vercel-storage.com"
    case_url = f"{blob}/cases/fir-05-case.pdf"
    url = f"{blob}/diaries/fir-05-current.pdf"
    evidence_url = f"{blob}/evidences/photo-upload-id.jpg"
    case = mongo.cases.insert_one({"tenantId": "br", "createdById": owner, "title": {"en": "Case"},
                                   "firNumber": "FIR/05", "legalSections": "BNS 103", "casePdfUrl": case_url}).inserted_id
    case_id = str(case)
    diary = mongo.case_diaries.insert_one({"tenantId": "br", "caseId": case_id, "diaryNo": 1, "contentRevision": 3,
                                          "pdfRevision": 3, "pdfUrl": url}).inserted_id
    old_url = f"https://diary.example.test/python/api/download-pdf/{diary}?v=2"
    at = datetime(2026, 12, 4, 5, 8, 10, tzinfo=timezone.utc)
    oid = mongo.conversations.insert_one({"tenantId": "br",
        "user_id": owner, "case_id": case_id, "title": "Case", "is_deleted": False,
        "created_at": at, "updated_at": at, "last_message_at": at,
    }).inserted_id
    cid = str(oid)
    refs = {"case_id": case_id, "diary_id": str(diary)}
    mongo.ocr_documents.insert_one({"tenantId": "br",
        "document_id": "doc", "job_id": "job", "user_id": owner, "conversation_id": cid,
        "status": "completed", "filename": "FIR.pdf", "isFir": True,
        "ocr_data": {"pages": [{"page_number": 1, "text": "FIR"}], "full_text": "FIR"},
    })
    evidence = mongo.evidences.insert_one({"tenantId": "br",
        "caseId": case_id, "diaryId": str(diary), "evidenceId": "EVD-1",
        "evidenceCategory": "PHOTOGRAPH", "originalFilename": "photo.jpg", "localPath": "private/path",
        "blobUrl": evidence_url, "url": "https://diary.example.test/old-evidence-url",
    }).inserted_id
    for n, (kind, data, references, submitted) in enumerate([
        ("ocr_result", {}, {"ocr_document_id": "doc", "job_id": "job"}, {}),
        ("diary_generated", {"diary_number": "01", "pdf_download_url": old_url}, refs, {}),
        ("paraphrase", {"paraphrased_text": "Rephrased."}, {}, {"text": "Draft."}),
        ("progress_added", {"pdf_download_url": old_url}, {**refs, "entry_id": "entry"}, {}),
        ("evidence_added", {"evidence": [{"evidence_id": "EVD-1"}]}, refs,
         {"files": [{"filename": "photo.jpg", "category": "PHOTOGRAPH"}]}),
    ]):
        common = {"tenantId": "br","user_id": owner, "conversation_id": oid, "request_id": str(n),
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
        "case_title": None, "complainant_name": None,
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
    assert detail["case_data"]["casePdfUrl"] == case_url
    assert detail["case_data"]["legalSections"] == ["BNS 103"]
    assert [turn["action"] for turn in detail["turns"]] == [
        "ocr", "create_case_diary", "paraphrase", "case_progress", "upload_evidence",
    ]
    assert detail["turns"][0]["response"]["ocr_data"]["full_text"] == "FIR"
    assert detail["turns"][1]["response"]["pdf_download_url"] == url
    assert detail["turns"][2]["request"]["text"] == "Draft."
    assert detail["turns"][3]["response"]["entry_id"] == "entry"
    assert detail["turns"][3]["response"]["pdf_download_url"] == case_url
    assert detail["turns"][4]["request"]["evidence_category"] == ["PHOTOGRAPH"]
    item = detail["turns"][4]["response"]["evidence"][0]
    assert item["url"] == evidence_url
    assert "localPath" not in item and "blobUrl" not in item
    assert detail["turns"][0]["request"]["files"] == [
        {"file_name": "FIR.pdf", "file_url": None, "content_type": "application/pdf"},
    ]
    legacy = hc.get(f"{ROOT}/{cid}/messge", headers=hc.alice).json()["data"]
    assert legacy["turns"][0]["request"]["files"] == ["FIR.pdf"]
    assert legacy["turns"][1:] == detail["turns"][1:]
    assert hc.get(f"{ROOT}/{cid}/messages", headers=hc.bob).status_code == 404
    assert hc.get(ROOT, headers=hc.bob).json()["data"] == []
    raw = hc.get(f"{ROOT}/{cid}/messages", params={"format": "raw"}, headers=hc.alice).json()["data"]
    raw_pdfs = {msg["type"]: msg["data"].get("pdf_download_url") for msg in raw["messages"]}
    assert raw_pdfs["diary_generated"] == url
    assert raw_pdfs["progress_added"] == case_url
    mongo.evidences.update_one({"_id": evidence}, {"$set": {
        "blobUrl": "https://test.private.blob.vercel-storage.com/photo.jpg",
    }})
    mongo.case_diaries.update_one({"_id": diary}, {"$set": {"contentRevision": 4}})
    detail = hc.get(f"{ROOT}/{cid}/messages", headers=hc.alice).json()["data"]
    assert detail["latest_diary_url"] is None
    assert detail["turns"][1]["response"]["pdf_download_url"] is None
    assert detail["turns"][4]["response"]["evidence"][0]["url"] == (
        f"https://diary.example.test/python/api/evidence/{evidence}/file"
    )
    updated_url = f"{blob}/diaries/fir-05-republished.pdf"
    updated_case_url = f"{blob}/cases/fir-05-republished.pdf"
    mongo.cases.update_one({"_id": case}, {"$set": {"casePdfUrl": updated_case_url}})
    mongo.case_diaries.update_one({"_id": diary}, {"$set": {"pdfRevision": 4, "pdfUrl": updated_url}})
    detail = hc.get(f"{ROOT}/{cid}/messages", headers=hc.alice).json()["data"]
    assert detail["latest_diary_url"] == updated_url
    assert all("diary_details" not in t["response"] for t in detail["turns"])
    for locked in (False, True):
        mongo.case_diaries.update_one({"_id": diary}, {"$set": {"isLocked": locked}})
        if locked:
            mongo.case_diaries.insert_one({"tenantId": "br", "caseId": case_id, "diaryNo": 2, "isLocked": False})
        turns = hc.get(f"{ROOT}/{cid}/messages", headers=hc.alice).json()["data"]["turns"]
        for turn in turns:
            if turn["action"] in ("create_case_diary", "case_progress", "upload_evidence"):
                assert turn["response"]["diary_details"] == {
                    "diary_id": str(diary), "diaryNo": "01", "isDiaryLocked": locked,
                }
            else:
                assert "diary_details" not in turn["response"]
    assert detail["turns"][1]["response"]["pdf_download_url"] == updated_url
    assert detail["turns"][3]["response"]["pdf_download_url"] == updated_case_url
    mongo.cases.update_one({"_id": case}, {"$set": {"createdById": str(hc.users["bob"])}})
    assert hc.get(f"{ROOT}/{cid}/messages", headers=hc.alice).status_code == 404
    assert cid not in {item["conversation_id"] for item in hc.get(ROOT, headers=hc.alice).json()["data"]}


def test_conversation_list_batches_owned_fir_metadata(hc, mongo, monkeypatch):
    owner = str(hc.users["alice"])
    case_id = str(mongo.cases.insert_one({"tenantId": "br", "createdById": owner, "firNumber": "FIR 05/26"}).inserted_id)
    now = datetime(2026, 12, 4, tzinfo=timezone.utc)
    case_chat, other_case_chat, query_chat = mongo.conversations.insert_many([
        {"tenantId": "br", "user_id": owner, "case_id": association, "title": "My chat title", "is_deleted": False,
         "created_at": now, "updated_at": now, "last_message_at": now}
        for association in (case_id, case_id, None)
    ]).inserted_ids
    expected = {"title": "  चोरी की प्राथमिकी  ", "complainant_name": "सीमा देवी", "fir_number": "05/26"}
    uploads = [
        (case_chat, case_chat, str(hc.users["bob"]), {"title": "Other owner's FIR"}, True),
        (case_chat, other_case_chat, owner, {"title": "Wrong conversation"}, True),
        (case_chat, case_chat, owner, {"title": "Wrong FIR", "fir_number": "04/26"}, True),
        (case_chat, case_chat, owner, {"title": "Non-FIR upload"}, False),
        (case_chat, case_chat, owner, expected, True),
        (other_case_chat, other_case_chat, owner, {"title": "English title"}, True),
        (query_chat, query_chat, owner, {"title": "Unassociated FIR"}, True),
    ]
    for sequence, (conversation, stored_conversation, document_owner, metadata, is_fir) in enumerate(uploads):
        document_id = f"document-{sequence}"
        mongo.messages.insert_one({"tenantId": "br",
            "conversation_id": conversation, "user_id": owner, "role": "assistant", "source": "ocr",
            "type": "ocr_result", "status": "completed", "sequence_number": sequence,
            "request_id": f"ocr/{document_id}",
            "references": {"ocr_document_id": document_id, "job_id": document_id},
        })
        mongo.ocr_documents.insert_one({"tenantId": "br",
            "document_id": document_id, "job_id": document_id, "user_id": document_owner,
            "conversation_id": str(stored_conversation), "status": "completed", "isFir": is_fir,
            "metadata": metadata,
        })

    lookups = []
    find = mongo.ocr_documents.find

    def track_lookup(*args, **kwargs):
        lookups.append(args[0])
        return find(*args, **kwargs)

    monkeypatch.setattr(mongo.ocr_documents, "find", track_lookup)
    for mode in ("flutter", "raw"):
        response = hc.get(ROOT, params={"format": mode}, headers=hc.alice)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        items = data if mode == "flutter" else data["conversations"]
        by_id = {item["conversation_id"]: item for item in items}
        assert by_id[str(case_chat)]["title"] == "My chat title"
        assert by_id[str(case_chat)]["case_title"] == expected["title"]
        assert by_id[str(case_chat)]["complainant_name"] == expected["complainant_name"]
        assert by_id[str(other_case_chat)]["case_title"] == "English title"
        assert by_id[str(other_case_chat)]["complainant_name"] is None
        assert by_id[str(query_chat)]["case_title"] is None
        assert by_id[str(query_chat)]["complainant_name"] is None

    assert len(lookups) == 2
    assert all(query["user_id"] == owner and "document-6" not in query["document_id"]["$in"] for query in lookups)
    schemas = hc.get("/openapi.json").json()["components"]["schemas"]
    for schema in ("ConversationSummaryListItem", "ConversationListItem"):
        assert {"case_title", "complainant_name"} <= schemas[schema]["properties"].keys()


def test_production_lock_history(hc, mongo):
    owner = str(hc.users["alice"])
    cid = ObjectId("6b2bc0b136306d0f42e36f1a")
    case = ObjectId("6b2a40c2ff81135e5c98b00a")
    diary = ObjectId("6b2bc13586be02f6cb59dcdb")
    lock = ObjectId("6b2bc1db86be02f6cb59dce4")
    at = datetime(2026, 12, 23, 12, 43, 7, 111000, tzinfo=timezone.utc)
    blob = "https://test.public.blob.vercel-storage.com"
    case_url = f"{blob}/cases/case.pdf"
    mongo.cases.insert_one({"tenantId": "br", "_id": case, "createdById": owner, "casePdfUrl": case_url})
    mongo.conversations.insert_one({"tenantId": "br",
        "_id": cid, "case_id": str(case), "user_id": owner, "title": "Case", "is_deleted": False,
        "created_at": at, "updated_at": at, "last_message_at": at,
    })
    for number, did, mid, sequence in [(2, diary, lock, 42), (1, ObjectId(), ObjectId(), 20)]:
        # The older pair exercises BSON references and is inserted out of order.
        case_ref, diary_ref = (str(case), str(did)) if number == 2 else (case, did)
        pdf = f"{blob}/diaries/{number}.pdf"
        mongo.case_diaries.insert_one({"tenantId": "br",
            "_id": did, "caseId": case_ref, "diaryNo": number, "isLocked": True, "status": "LOCKED",
            "createdById": owner if number == 2 else ObjectId(owner), "pdfUrl": pdf, "downloadUrl": pdf,
            "contentRevision": 6, "pdfRevision": 6, "deletedAt": None,
        })
        common = {"tenantId": "br",
            "conversation_id": cid, "user_id": owner, "source": "case_diary", "status": "completed",
            "request_id": f"case_diary/lock/{did}", "created_at": at,
            "references": {"case_id": case_ref, "diary_id": diary_ref},
        }
        mongo.messages.insert_many([
            {**common, "role": "user", "type": "text", "content": "Lock this case diary.",
             "sequence_number": sequence - 1, "data": {"action": "diary_lock_request"}},
            {**common, "_id": mid, "role": "assistant", "type": "diary_locked",
             "sequence_number": sequence, "content": "Case Diary locked successfully.",
             "data": {"is_locked": True, "status": "LOCKED", "locked_at": "2026-12-23T12:43:00.609000",
                      "pdf_status": "current", "pdf_download_url": case_url}},
        ])

    path = f"{ROOT}/{cid}/messages"
    assert hc.get(path, headers=hc.bob).status_code == 404
    with patch.object(mongo.case_diaries, "find", wraps=mongo.case_diaries.find) as queries:
        data = hc.get(path, headers=hc.alice).json()["data"]
    # One latest-diary lookup for the summary and one batch for both referenced diaries.
    assert queries.call_count == 2
    assert data["message_count"] == 4
    assert [t["response"]["diary_number"] for t in data["turns"]] == ["01", "02"]
    assert data["turns"][0]["response"]["pdf_download_url"] == f"{blob}/diaries/1.pdf"
    assert data["turns"][1] == {
        "id": str(lock), "action": "lock_diary", "created_at": "2026-12-23T12:43:07.111Z",
        "request": {"conversation_id": str(cid), "diary_id": str(diary)},
        "response": {
            "success": True, "conversation_id": str(cid), "diary_id": str(diary), "case_id": str(case),
            "diary_details": {"diary_id": str(diary), "diaryNo": "02", "isDiaryLocked": True},
            "diary_number": "02", "isDiaryLocked": True, "entry_id": None,
            "message": "Case Diary locked successfully.", "pdf_download_url": f"{blob}/diaries/2.pdf",
        },
    }
    mongo.case_diaries.update_one({"_id": diary}, {"$set": {"pdfRevision": 5}})
    assert hc.get(path, headers=hc.alice).json()["data"]["turns"][1]["response"]["pdf_download_url"] is None
    mongo.case_diaries.update_one({"_id": diary}, {"$set": {"createdById": hc.users["bob"]}})
    assert hc.get(path, headers=hc.alice).json()["data"]["turns"] == data["turns"][:1]
    assert mongo.messages.count_documents({"conversation_id": cid}) == 4
