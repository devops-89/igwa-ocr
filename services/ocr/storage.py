"""MongoDB storage for OCR results and their background metadata state."""

from datetime import datetime, timezone
from functools import lru_cache

from bson import BSON, ObjectId
from bson.codec_options import CodecOptions
from pymongo import IndexModel
from pymongo.errors import DocumentTooLarge, OperationFailure
from pymongo.write_concern import WriteConcern

from config.database import get_mongo_client
from services.ocr.legacy_bihar import legacy_user, read_scope
from services.ocr.schemas import MetadataStatus, OCRResultResponse, OCRUploadResponse

_MAX_BSON_SIZE = 16 * 1024 * 1024
METADATA_SIZE_ERROR = "Metadata exceeds MongoDB's document size limit."


def _collection():
    return get_mongo_client()["Igwa"].get_collection(
        "ocr_documents", codec_options=CodecOptions(tz_aware=True), write_concern=WriteConcern(w="majority")
    )


@lru_cache(maxsize=1)
def _ensure_indexes(collection):
    collection.create_indexes([
        IndexModel("document_id", unique=True),
        IndexModel("job_id"),
        IndexModel("user_id", partialFilterExpression={"user_id": {"$type": "string"}}),
    ])


def prepare_collection():
    collection = _collection()
    _ensure_indexes(collection)
    return collection


def insert(
    response: OCRUploadResponse, created_at: datetime, updated_at: datetime, *,
    user_id: str, tenant_id: str, session=None, original_file: dict | None = None,
) -> None:
    document = response.model_dump(mode="json")
    document.update(user_id=user_id, tenantId=tenant_id, created_at=created_at, updated_at=updated_at)
    # Include the BSON overhead of the ObjectId PyMongo will add during insert.
    size = len(BSON.encode({"_id": ObjectId(), **document}))
    if response.metadata_status == MetadataStatus.PENDING:
        # Leave room to replace the BSON null with a terminal error string.
        size += len(METADATA_SIZE_ERROR.encode("utf-8")) + 5
    if size > _MAX_BSON_SIZE:
        raise DocumentTooLarge("OCR result exceeds MongoDB's document size limit")
    if original_file is not None and size + len(BSON.encode({"original_file": original_file})) <= _MAX_BSON_SIZE:
        document["original_file"] = original_file
    collection = _collection() if session is not None else prepare_collection()
    collection.insert_one(document, session=session)


def find(field: str, identifier: str, *, user_id: str, tenant_id: str) -> OCRResultResponse | None:
    document = _collection().find_one({field: identifier, "user_id": user_id, **read_scope(user_id, tenant_id)})
    if document is not None and legacy_user.get() == user_id:
        if document.get("deleted_at") is not None:
            return None
        cid = document.get("conversation_id")
        if cid is not None:
            from services.ocr.history import Conversation
            if not isinstance(cid, str) or not ObjectId.is_valid(cid):
                return None
            parent = Conversation(user_id, tenant_id, ObjectId(cid))
            parent.authorized_case(parent.owned())
    return OCRResultResponse.model_validate(document) if document is not None else None


def update_original_file(document_id: str, *, user_id: str, tenant_id: str, original_file: dict) -> bool:
    """Publish storage state to an existing owned OCR record without touching OCR fields."""
    query = {"document_id": document_id, "user_id": user_id, **read_scope(user_id, tenant_id),
             "original_file.upload_status": {"$in": ["pending", "uploading"]}}
    if original_file.get("upload_status") == "uploading":
        # A status write already running in a thread may finish after cancellation.
        query["original_file.upload_status"] = "pending"
    return _collection().update_one(
        query, {"$set": {f"original_file.{field}": value for field, value in original_file.items()}},
    ).matched_count == 1


def update_metadata(
    document_id: str, *, user_id: str, tenant_id: str, conversation_id: str | None = None,
    session=None, **changes: object
) -> bool:
    changes["updated_at"] = datetime.now(timezone.utc)
    if changes["metadata_status"] == MetadataStatus.PROCESSING:
        current_status = {"$in": [MetadataStatus.PENDING, MetadataStatus.FAILED]}
    else:
        current_status = MetadataStatus.PROCESSING
    try:
        result = _collection().update_one(
            {"document_id": document_id, "user_id": user_id, **read_scope(user_id, tenant_id),
             "conversation_id": conversation_id,
             "metadata_status": current_status},
            {"$set": changes}, session=session,
        )
    except OperationFailure as exc:
        if exc.code in (10334, 17419):
            raise DocumentTooLarge("Updated OCR result exceeds MongoDB's document size limit") from None
        raise
    return result.matched_count == 1
