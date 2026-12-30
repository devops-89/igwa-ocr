"""Owner-scoped batch lookups for one page of administrative history."""
from backend.tenancy import tenant_id
from bson import ObjectId

from backend.history_view import HistoryView, _iso
from backend.resource_access import _case_filter
from backend.service import APIError

def _ids(values):
    return [ObjectId(v) for v in set(values) if isinstance(v, str) and ObjectId.is_valid(v)]

class AdminView(HistoryView):
    def __init__(self, repo, owner, base_url, docs, messages=()):
        super().__init__(repo, owner, base_url)
        db = repo.database
        ids = _ids(d.get("case_id") for d in docs)
        self.cases = {str(c["_id"]): c for c in db.cases.find(
            {"_id": {"$in": ids}, **_case_filter(owner)}, {"rawFirMetadata": 0}
        )} if ids else {}
        refs = [m.get("references") or {} for m in messages]
        self.diaries = {}
        if self.cases:
            scope = {"caseId": {"$in": list(self.cases)}, "tenantId": tenant_id(), "deletedAt": None}
            fields = {key: 1 for key in (
                "caseId", "contentRevision", "pdfRevision", "pdfUrl", "downloadUrl",
                "diaryNo", "diaryDate", "createdAt", "isLocked",
            )}
            for row in db.case_diaries.aggregate([
                {"$match": scope}, {"$sort": {"diaryNo": -1, "_id": -1}},
                {"$project": fields}, {"$group": {"_id": "$caseId", "latest": {"$first": "$$ROOT"}}},
            ]):
                self.diaries[row["_id"], None] = row["latest"]
            ids = _ids(r.get("diary_id") for r in refs)
            if ids:
                for d in db.case_diaries.find({**scope, "_id": {"$in": ids}}, fields):
                    self.diaries[d["caseId"], str(d["_id"])] = d

        legacy = [{"caseId": d["caseId"], "caseDiaryId": str(d["_id"]), "$or": [
            {"updatedAt": None}, {"updatedAt": {"$gt": d["createdAt"]}}
        ]} for d in self.diaries.values() if d.get("createdAt") and not d.get("isLocked")
                  and "contentRevision" not in d and "pdfRevision" not in d]
        self.edited = set(db.case_diary_entries.distinct(
            "caseDiaryId", {"tenantId": tenant_id(), "deletedAt": None, "$or": legacy}
        )) if legacy else set()

        keys = [d["document_id"] for d in [*docs, *refs] if d.get("document_id")]
        evidence_ids = {item["evidence_id"] for m in messages
                        for item in (m.get("data") or {}).get("evidence") or []
                        if isinstance(item, dict) and item.get("evidence_id")}
        self.evidence = {}
        self.links = {}
        if (keys or evidence_ids) and self.cases:
            records = db.evidences.find({
                "caseId": {"$in": list(self.cases)}, "tenantId": tenant_id(), "deletedAt": None,
                "$or": [{"_id": {"$in": _ids(keys)}}, {"evidenceId": {"$in": keys + list(evidence_ids)}}],
            })
            for row in records:
                case = row["caseId"]
                for key in {row.get("evidenceId"), str(row["_id"])}:
                    self.links.setdefault((case, key), set()).add(row["_id"])
                self.evidence[case, row.get("diaryId"), row.get("evidenceId")] = row

        self.ocr = {}
        if messages:
            self._check_messages(docs[0], refs, messages)

    def visible(self, doc):
        case, key = doc.get("case_id"), doc.get("document_id")
        return ((case is None or case in self.cases)
                and (key is None or len(self.links.get((case, key), ())) == 1))

    def _check_messages(self, doc, refs, messages):
        case = doc.get("case_id")
        missing = APIError(404, "resource_not_found", "Case or document not found.")
        if not self.visible(doc):
            raise missing
        required = set()
        for ref, message in zip(refs, messages):
            if ref.get("case_id", case) != case or not self.visible({"case_id": case, **ref}):
                raise missing
            if ref.get("diary_id") and not self.diary(case, ref["diary_id"]):
                raise missing
            if "ocr_document_id" in ref or message.get("type") == "ocr_result":
                required.add((ref.get("ocr_document_id"), ref.get("job_id")))
            for item in (message.get("data") or {}).get("files") or []:
                if isinstance(item, dict):
                    key = item.get("ocr_document_id") or item.get("document_id")
                    if key:
                        required.add((key, None))
        if not required:
            return
        ids = {key for key, _ in required if isinstance(key, str) and key}
        records = self.repo.database.ocr_documents.find({
            "document_id": {"$in": list(ids)}, "tenantId": tenant_id(), "user_id": self.owner,
            "conversation_id": str(doc["_id"]), "deleted_at": None, "status": "completed",
        }, {"_id": 0, "document_id": 1, "job_id": 1, "status": 1, "filename": 1,
            "isFir": 1, "ocr_data": 1, "metadata": 1, "metadata_status": 1, "message": 1})
        for row in records:
            self.ocr[row["document_id"], row.get("job_id")] = row
            self.ocr[row["document_id"], None] = row
        if not required.issubset(self.ocr):
            raise missing

    def _case(self, case_id):
        return self.cases.get(case_id)

    def _diary(self, case_id, diary_id=None):
        return self.diaries.get((case_id, diary_id))

    def _edited(self, diary):
        return str(diary["_id"]) in self.edited

    def _evidence_records(self, case_id, diary_id, ids, fields):
        return [self.evidence[case_id, diary_id, key] for key in ids
                if (case_id, diary_id, key) in self.evidence]

    def _ocr(self, cid, document_id, job_id):
        return self.ocr.get((document_id, job_id))

    def _turn(self, doc, case_id, message, previous):
        if message.get("type") != "diary_locked":
            return super()._turn(doc, case_id, message, previous)
        refs = message.get("references") or {}
        if not case_id or refs.get("case_id") != case_id or not refs.get("diary_id"):
            return None
        request = {"conversation_id": str(doc["_id"]), "case_id": case_id, "diary_id": refs["diary_id"]}
        return {"id": str(message["_id"]), "action": "lock_diary", "request": request,
                "response": {**self.message_data(case_id, message), **request, "success": True,
                             "message": message.get("content", "")},
                "created_at": _iso(message["created_at"])}