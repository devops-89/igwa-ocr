"""OCR adapter for the shared Chatbot and Case Diary MongoDB history contract."""

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.write_concern import WriteConcern

from config.database import get_mongo_client
from config.settings import get_settings
from services.ocr import storage
from services.ocr.legacy_bihar import read_scope
from services.ocr.schemas import MetadataStatus, OCRMetadata, OCRUploadResponse

_DEFAULT_TITLE = "New Conversation"
# The shared case authorization policy excludes the placeholder diary assignee.
_UNASSIGNED_USER = "6aec365be5ba87fba1199c6b"


def _db():
    return get_mongo_client()["Igwa"]


def _transaction(callback):
    with _db().client.start_session() as session:
        return session.with_transaction(callback, write_concern=WriteConcern("majority"))


def _now():
    return datetime.now(timezone.utc)


def _authorized_case(user_id, tenant_id, case_id, session):
    if not isinstance(case_id, str) or not ObjectId.is_valid(case_id):
        return None
    identities = [user_id, ObjectId(user_id)]
    access = [{"createdById": {"$in": identities}}]
    if user_id != _UNASSIGNED_USER:
        access.append({"createdById": None, "assignedToId": {"$in": identities}, "assignedById": {"$nin": identities}})
    return _db().cases.find_one(
        {"_id": ObjectId(case_id), **read_scope(user_id, tenant_id), "deletedAt": None, "$or": access},
        {"firNumber": 1, "policeStation": 1, "district": 1}, session=session,
    )


@dataclass(frozen=True)
class Conversation:
    user_id: str
    tenant_id: str
    oid: ObjectId
    new: bool = False
    case_id: str | None = None

    @property
    def id(self) -> str:
        return str(self.oid)

    @property
    def scope(self) -> dict:
        return {"_id": self.oid, "user_id": self.user_id, **read_scope(self.user_id, self.tenant_id), "is_deleted": False}

    def owned(self, session=None) -> dict:
        doc = _db().conversations.find_one(self.scope, session=session)
        if doc is None:
            raise HTTPException(404, "Conversation not found.")
        if "conversation_id" in doc and doc["conversation_id"] != self.id:
            raise HTTPException(409, "Conversation identifier is inconsistent.")
        return doc

    def authorized_case(self, doc, session=None):
        case_id = doc.get("case_id")
        case = None
        if case_id is not None:
            case = _authorized_case(self.user_id, self.tenant_id, case_id, session)
            if case is None:
                raise HTTPException(404, "Conversation not found.")
        evidence_id = doc.get("document_id")
        if evidence_id is not None:
            if case is None or not isinstance(evidence_id, str):
                raise HTTPException(404, "Conversation not found.")
            identities = [{"evidenceId": evidence_id}]
            if ObjectId.is_valid(evidence_id):
                identities.append({"_id": ObjectId(evidence_id)})
            matches = _db().evidences.find(
                {"caseId": str(case["_id"]), **read_scope(self.user_id, self.tenant_id), "deletedAt": None, "$or": identities},
                {"_id": 1}, session=session,
            ).limit(2)
            if len(list(matches)) != 1:
                raise HTTPException(404, "Conversation not found.")
        return case

    def compatible_case(self, doc, session=None):
        case = self.authorized_case(doc, session)
        # This upload cannot assert that it contains the same Case Diary evidence.
        if doc.get("document_id") is not None:
            raise HTTPException(409, "Conversation is linked to Case Diary evidence.")
        return case

    def create(self, now, session) -> None:
        _db().conversations.insert_one({
            "_id": self.oid, "user_id": self.user_id, "tenantId": self.tenant_id,
            "is_deleted": False, "conversation_id": self.id,
            "title": _DEFAULT_TITLE, "title_source": "auto",
            "summary": None, "summary_upto_sequence": 0, "case_context": None,
            "case_id": None, "document_id": None, "message_count": 0, "next_sequence": 1,
            "created_at": now, "updated_at": now, "last_message_at": None, "deleted_at": None,
        }, session=session)


def resolve(user_id: str, tenant_id: str, value: str | None) -> Conversation:
    if value is not None and not ObjectId.is_valid(value):
        raise HTTPException(404, "Conversation not found.")
    settings = get_settings()
    if not settings.chat_history_enabled or settings.mongodb_db_name.strip() != "Igwa":
        raise HTTPException(503, "Shared OCR conversation history is not configured.")
    if value is None:
        # Reserve the identity now. Insert the conversation with its first OCR
        # result so a failed provider or write cannot leave empty history behind.
        return Conversation(user_id, tenant_id, ObjectId(), new=True)
    history = Conversation(user_id, tenant_id, ObjectId(value))
    doc = history.owned()
    history.compatible_case(doc)
    return Conversation(user_id, tenant_id, history.oid, case_id=doc.get("case_id"))


def _auto_title(db, history, fir_number, session):
    if not isinstance(fir_number, str):
        return
    number = fir_number.strip()
    if not re.fullmatch(r"[\w/-]{1,32}", number) or not any(char.isdecimal() for char in number):
        return
    db.conversations.update_one(
        {**history.scope, "$or": [{"title_source": "default"},
                                  {"title_source": "auto", "title": _DEFAULT_TITLE}]},
        {"$set": {"title": f"FIR {number}", "title_source": "auto"}}, session=session,
    )


def _fir_identity(value: str) -> str:
    return re.sub(r"^fir\s*[:#-]?\s*", "", value.strip(), flags=re.IGNORECASE).replace(" ", "").casefold()


def _location_names(value) -> set[str]:
    names = value.values() if isinstance(value, dict) else [value]
    return {"".join(name.casefold().split()) for name in names if isinstance(name, str) and name.strip()}


def _check_fir(case: dict, metadata: OCRMetadata) -> None:
    expected = _fir_identity(str(case.get("firNumber") or ""))
    received = _fir_identity(metadata.fir_number or "")
    if expected and received and expected != received:
        raise HTTPException(409, "Conversation is linked to a different FIR.")
    # The same FIR number can occur in multiple stations. Compare recorded
    # names only when both sides have a value, including multilingual case names.
    for case_name, detected_name in ((case.get("policeStation"), metadata.police_station),
                                     (case.get("district"), metadata.district)):
        known, detected = _location_names(case_name), _location_names(detected_name)
        if known and detected and known.isdisjoint(detected):
            raise HTTPException(409, "Conversation is linked to a different FIR location.")


def persist_upload(
    history: Conversation, response: OCRUploadResponse, created_at, updated_at, *, original_file=None,
) -> None:
    storage.prepare_collection()
    db = _db()

    def write(session):
        now = _now()
        if history.new:
            history.create(now, session)
        else:
            doc = history.owned(session)
            if doc.get("case_id") != history.case_id:
                raise HTTPException(409, "Conversation associations changed. Retry the request.")
            case = history.compatible_case(doc, session)
            if case and response.isFir and response.metadata:
                _check_fir(case, response.metadata)

        storage.insert(
            response, created_at, updated_at, user_id=history.user_id, tenant_id=history.tenant_id,
            session=session, original_file=original_file,
        )
        before = db.conversations.find_one_and_update(
            {**history.scope, "case_id": history.case_id, "document_id": None},
            {"$inc": {"next_sequence": 2}}, return_document=ReturnDocument.BEFORE, session=session,
        )
        if before is None:
            raise HTTPException(409, "Conversation associations changed. Retry the request.")
        sequence = before["next_sequence"]
        common = {
            "conversation_id": history.oid, "user_id": history.user_id,
            "tenantId": history.tenant_id, "source": "ocr",
            "status": "completed", "request_id": f"ocr/{response.document_id}",
            "metadata": {}, "created_at": now, "updated_at": now,
        }
        reference = {"ocr_document_id": response.document_id}
        db.messages.insert_many([
            {**common, "role": "user", "type": "file_upload",
             "content": f"Uploaded {response.filename}", "sequence_number": sequence,
             "data": {"filename": response.filename}, "references": reference},
            {**common, "role": "assistant", "type": "ocr_result",
             "content": "OCR extraction completed successfully.", "sequence_number": sequence + 1,
             "data": {"metadata_status": response.metadata_status.value},
             "references": {**reference, "job_id": response.job_id}},
        ], session=session)
        count = db.messages.count_documents(
            {"conversation_id": history.oid, "user_id": history.user_id, **read_scope(history.user_id, history.tenant_id),
             "status": "completed"},
            session=session,
        )
        activity = {"$max": {"message_count": count, "updated_at": now}}
        if before.get("last_message_at") is None:
            activity["$set"] = {"last_message_at": now}
        else:
            activity["$max"]["last_message_at"] = now
        db.conversations.update_one(history.scope, activity, session=session)
        if response.isFir and response.metadata:
            _auto_title(db, history, response.metadata.fir_number, session)

    _transaction(write)


def finish_metadata(document_id: str, *, user_id: str, tenant_id: str, conversation_id: str | None, **changes) -> None:
    if conversation_id is None:
        storage.update_metadata(document_id, user_id=user_id, tenant_id=tenant_id, **changes)
        return
    history = Conversation(user_id, tenant_id, ObjectId(conversation_id))
    db = _db()

    def write(session):
        if not storage.update_metadata(
            document_id, user_id=user_id, tenant_id=tenant_id, conversation_id=conversation_id,
            session=session, **changes,
        ):
            return
        try:
            case = history.authorized_case(history.owned(session), session)
        except HTTPException:
            # OCR still belongs to the uploading user, even after history is deleted.
            return
        now = _now()
        message = db.messages.update_one(
            {"conversation_id": history.oid, "user_id": user_id, **read_scope(user_id, tenant_id), "role": "assistant",
             "source": "ocr", "type": "ocr_result", "request_id": f"ocr/{document_id}",
             "references.ocr_document_id": document_id, "references.job_id": document_id},
            {"$set": {"data.metadata_status": changes["metadata_status"].value, "updated_at": now}},
            session=session,
        )
        if message.matched_count:
            # Touch the conversation inside the transaction so a simultaneous
            # soft delete conflicts rather than racing the history update.
            db.conversations.update_one(history.scope, {"$max": {"updated_at": now}}, session=session)
            if changes["metadata_status"] == MetadataStatus.COMPLETED and changes.get("isFir"):
                metadata = OCRMetadata.model_validate(changes["metadata"])
                if case:
                    try:
                        _check_fir(case, metadata)
                    except HTTPException:
                        # A later mismatch can no longer reject the upload. Keep the
                        # genuine OCR metadata and leave the existing case title alone.
                        return
                _auto_title(db, history, metadata.fir_number, session)

    _transaction(write)
