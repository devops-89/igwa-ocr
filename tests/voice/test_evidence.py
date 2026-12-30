"""Evidence receipts, multipart forwarding, ownership and separated upload state."""

import asyncio

import httpx
import pytest
from bson import ObjectId
from google.genai import types

from backend.history_repo import utcnow
from backend.voice import dashboard, routes, workflow
from backend.voice.settings import get_settings
from tests.test_chat_history import hc, mongo, users
from tests.voice.test_dashboard import BASE, ORIGIN, browser, initialize
from tests.voice.test_voice_routes import FakeLive, receive_until, voice

LIVE = "ws://127.0.0.1:8020" + BASE + "/live"


@pytest.mark.parametrize("variant", ["image", "pdf", "multi", "cancel", "failure", "old_receipt", "case_pdf_failed",
                                     "edited", "removed", "empty", "expired"])
def test_native_evidence_upload_status_and_dashboard_proxy(browser, mongo, monkeypatch, variant):
    client, _ = browser
    monkeypatch.setenv("VOICE_ENABLE_REAL_READ_TOOLS", "true")
    monkeypatch.setenv("VOICE_ENABLE_WORKFLOW_WRITES", "true")
    get_settings.cache_clear()
    owner = str(client.users["alice"])
    case = str(mongo.cases.insert_one({"tenantId": "br", "createdById": owner}).inserted_id)
    diary_id = str(ObjectId())
    details = {"diary_id": diary_id, "diaryNo": "01", "isDiaryLocked": False}
    cid = None
    references = []
    posts = []
    cues = []
    requested = False
    defaults = {
        "image": ("घटनास्थल के मुख्य द्वार की तस्वीर।", "PHOTOGRAPH"),
        "pdf": ("Copy of the inspection report.", "PDF_REPORT"),
        "multi": ("Attachments from the inspection.", None),
        "edited": ("Original wording", "PHOTOGRAPH"),
        "removed": ("Remove before submission", "PHOTOGRAPH"),
    }
    description, category = defaults.get(variant, (None, None))
    args = {"case_id": case}
    if description:
        args["description"] = description
    if category:
        args["evidence_category"] = category
    final_text = {"edited": "Officer's edit", "removed": "", "empty": ""}.get(variant, description or "Exhibit")

    class Provider(FakeLive):
        async def receive(self, connection):
            nonlocal requested
            if not requested:
                requested = True
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
                    types.FunctionCall(id="evidence-request", name="request_evidence_upload", args=args),
                ]))
            await asyncio.Future()

        async def send_tools(self, connection, results):
            pass

        async def send_control(self, connection, kind, value):
            cues.append(value)

    cumulative = "https://Example.test/Complete%2fEvidence.pdf"
    download_only = variant == "image"

    async def read(base, path, token, params=None):
        assert token == client.alice["Authorization"].split()[-1]
        if path == f"/python/api/case/{case}/diaries":
            url = cumulative if posts and variant != "case_pdf_failed" else None
            return {"case_id": case, "pdf_download_url": url,
                    **({} if download_only else {"case_pdf_url": url}),
                    "case_pdf_status": "failed" if posts and variant == "case_pdf_failed" else "current",
                    "diaries": [{"case_id": case, "diary_id": diary_id, "diary_details": details, "is_locked": False,
                                                   "pdf_url": "https://example.test/diary.pdf", "pdf_status": "current"}]}
        assert path == f"/python/api/case/{case}/evidence"
        return {"case_id": case, "evidence": references, "count": len(references)}

    parts = [("photo.png", b"image evidence", "image/png", "PHOTOGRAPH")]
    if variant == "pdf":
        parts = [("report.pdf", b"%PDF evidence", "application/pdf", "PDF_REPORT")]
    if variant == "multi":
        parts += [("report.pdf", b"%PDF evidence", "application/pdf", "PDF_REPORT")]

    async def forward(method, base, path, *, token, timeout, data, files):
        assert method == "POST" and path == f"/python/api/{case}/evidence/upload"
        assert token == client.alice["Authorization"].split()[-1]
        assert data["conversation_id"] == cid and data["description"] == final_text
        assert data["evidence_category"] == [part[3] for part in parts]
        assert [(field, name, file.read(), mime) for field, (name, file, mime) in files] == [
            ("files", name, contents, mime) for name, contents, mime, _ in parts
        ]
        posts.append(path)
        references.extend({"caseId": case, "evidenceId": f"Evidence/{index}", "diaryId": diary_id,
                           "uploadedById": owner, "originalFilename": part[0], "evidenceCategory": part[3],
                           "url": "https://example.test/private?signature=fixture"} for index, part in enumerate(parts))
        mongo.messages.insert_one({"tenantId": "br",
            "conversation_id": ObjectId(cid), "user_id": owner, "type": "evidence_added", "role": "assistant",
            "source": "case_diary", "status": "completed", "content": "Evidence recorded.",
            "references": {"case_id": case, "diary_id": diary_id},
            "data": {"evidence": [{"evidence_id": item["evidenceId"]} for item in references],
                     "pdf_status": "failed" if variant == "case_pdf_failed" else "current"},
            "sequence_number": 0 if variant == "old_receipt" else 2, "created_at": utcnow(), "updated_at": utcnow(),
        })
        failed = variant == "case_pdf_failed"
        return httpx.Response(502 if failed else 200, json={
            "success": not failed, "case_id": case, "conversation_id": cid, "diary_id": diary_id,
            "evidence": references, "pdf_status": "failed" if failed else "current",
        })

    monkeypatch.setattr(routes, "GeminiLiveService", Provider)
    monkeypatch.setattr(workflow.api_client, "read", read)
    monkeypatch.setattr(dashboard, "upstream", forward)
    with client.websocket_connect(LIVE, headers={"Origin": ORIGIN}) as socket:
        initialize(socket, client.alice["Authorization"], writes=True)
        cid = receive_until(socket, "session.started")["conversation_id"]
        event = receive_until(socket, "upload_required")
        assert receive_until(socket, "evidence.upload.request") == {**event, "type": "evidence.upload.request"}
        assert event["description"] == description and event["evidence_category"] == category
        assert event["upload_kind"] == "evidence" and event["file_field"] == "files"
        assert event["category_field"] == "evidence_category" and event["conversation_id"] == cid
        req = event["request_id"]
        saved = mongo.conversations.find_one({"_id": ObjectId(cid), "user_id": owner})["voice_workflow"]["evidence_upload"]
        assert saved["case_id"] == case and saved["request_id"] == req
        assert saved["description"] == description and saved["evidence_category"] == category
        assert client.get(f"{BASE}/context/{cid}", headers=client.bob).status_code == 404
        pending = client.get(f"{BASE}/context/{cid}", headers=client.alice).json()["evidence_upload"]
        assert pending["description"] == description and pending["evidence_category"] == category
        if variant == "expired":
            mongo.conversations.update_one({"_id": ObjectId(cid)}, {"$set": {
                "voice_workflow.evidence_upload.expires_at": utcnow() - workflow.evidence.TTL,
            }})
            expired = client.post(f"{BASE}/evidence/{cid}/{case}/{req}", headers={**client.alice, "Origin": ORIGIN},
                                  files={"files": ("photo.png", b"sample", "image/png")},
                                  data={"evidence_category": "PHOTOGRAPH"})
            assert expired.status_code == 409 and not posts
            outcome = client.get(f"{BASE}/context/{cid}", headers=client.alice).json()["evidence_upload"]
            assert outcome["code"] == "EVIDENCE_REQUEST_EXPIRED" and not outcome["verified"]
            assert "description" not in outcome and "evidence_category" not in outcome
            socket.send_json({"type": "session.end"})
            return
        if variant in ("cancel", "failure"):
            socket.send_json({"type": "evidence.upload.failed", "request_id": req,
                              "reason": "cancelled" if variant == "cancel" else "upload_error"})
            outcome = receive_until(socket, "evidence.upload.status")
            assert outcome["status"] == ("cancelled" if variant == "cancel" else "failed")
            assert not outcome["verified"] and not posts
        else:
            # Evidence can be uploaded with no classified FIR. Preserve a separately selected document.
            selected = "a55ce045-74b6-4da2-b60d-c90ef25ed730"
            mongo.conversations.update_one({"_id": ObjectId(cid)}, {"$set": {
                "voice_workflow.document_id": selected, "voice_workflow.ocr_status": "READY",
            }})
            uri = f"{BASE}/evidence/{cid}/{case}/{req}"
            submission = {"files": [("files", (name, content, mime)) for name, content, mime, _ in parts],
                          "data": {"evidence_category": [part[3] for part in parts], "description": final_text,
                                   "conversation_id": str(ObjectId())}}
            if variant == "empty":
                submission["data"].pop("description")
            if variant == "image":
                for invalid in ({"description": "a" * 2001}, {"evidence_category": ["PICTURE"]}):
                    response = client.post(uri, headers={**client.alice, "Origin": ORIGIN},
                                           files=submission["files"], data={**submission["data"], **invalid})
                    assert response.status_code == 422 and not posts
            assert client.post(uri, headers={**client.bob, "Origin": ORIGIN}, **submission).status_code == 404
            result = client.post(uri, headers={**client.alice, "Origin": ORIGIN}, **submission)
            assert result.status_code == (502 if variant == "case_pdf_failed" else 200), result.text
            assert client.post(uri, headers={**client.alice, "Origin": ORIGIN}, **submission).status_code == 409
            assert len(posts) == 1
            ids = [row["evidenceId"] for row in result.json()["evidence"]]
            socket.send_json({"type": "evidence.upload.completed", "request_id": req, "evidence_ids": ids})
            outcome = receive_until(socket, "evidence.upload.status")
            assert "description" not in outcome and "description_saved" not in outcome
            assert outcome["verified"] is (variant != "old_receipt")
            if outcome["verified"]:
                assert outcome["count"] == len(parts) and outcome["evidence_ids"] == ids
                assert outcome["categories"] == sorted({part[3] for part in parts})
                assert outcome["pdf_download_url"] == (None if variant == "case_pdf_failed" else cumulative)
                assert outcome["diary_details"] == details
                assert outcome["diary"]["diary_id"] == diary_id
                assert "pdf_revision" in outcome["diary"]
                assert "pdf_url_hash" in outcome["diary"]
                aliases = {"case_pdf_url", "diary_pdf_url", "pdf_url", "download_url", "latest_diary_url"}
                assert aliases.isdisjoint(outcome)
                assert (aliases | {"pdf_download_url"}).isdisjoint(outcome["diary"])
                socket.send_json({"type": "evidence.upload.completed", "request_id": req, "evidence_ids": ids})
                assert receive_until(socket, "evidence.upload.status")["verified"]
            context = mongo.conversations.find_one({"_id": ObjectId(cid)})["voice_workflow"]
            assert context["document_id"] == selected
            path = f"{BASE}/evidence/{cid}/{case}"
            assert client.get(path, headers=client.bob).status_code == 404
            assert client.get(path, headers=client.alice).json()["count"] == len(parts)
        socket.send_json({"type": "session.end"})
        while socket.receive()["type"] != "websocket.close":
            pass

    # Reconnect context independently fetches the full Diary listing.
    download_only = False
    context = client.get(f"{BASE}/context/{cid}", headers=client.alice).json()
    assert context["evidence_upload"]["request_id"] == req
    assert context["evidence_upload"]["status"] == outcome["status"]
    terminal = mongo.conversations.find_one({"_id": ObjectId(cid)})["voice_workflow"]["evidence_upload"]
    assert "description" not in terminal and "evidence_category" not in terminal
    assert any("evidence.upload.status" in cue for cue in cues)
    assert all(cumulative not in cue for cue in cues)
    if outcome["verified"]:
        assert context["case_pdf_url"] == outcome["pdf_download_url"]
        assert context["diary_pdf_url"] == "https://example.test/diary.pdf"
    with client.websocket_connect(LIVE, headers={"Origin": ORIGIN}) as socket:
        initialize(socket, client.alice["Authorization"], writes=True, conversation_id=cid)
        assert receive_until(socket, "session.started")["conversation_id"] == cid
        restored = receive_until(socket, "evidence.upload.status")
        assert restored["request_id"] == req and restored["status"] == outcome["status"]
        socket.send_json({"type": "session.end"})
    if posts:
        history = client.get(f"/python/chat/conversations/{cid}/messages?format=raw", headers=client.alice)
        assert any(message["type"] == "evidence_added" for message in history.json()["data"]["messages"])
