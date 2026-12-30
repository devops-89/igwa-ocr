"""Resolve stored original OCR PDF metadata for the messages history route."""

from urllib.parse import urlsplit

from pymongo import timeout
from pymongo.errors import PyMongoError

from backend.db import get_ocr_db
from backend.tenancy import read_scope
from backend.service import APIError


_PROJECTION = {
    "_id": 0,
    "document_id": 1,
    "original_file.upload_status": 1,
    "original_file.storage_url": 1,
    "original_file.content_type": 1,
    "original_file.file_size": 1,
}


def pdf_reference(message):
    if message.get("type") == "file_upload" and message.get("source") == "ocr":
        references = message.get("references")
        if isinstance(references, dict):
            ref = references.get("ocr_document_id")
            if isinstance(ref, str) and ref:
                return ref
    return None


def _stored_url(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and url.path and url.username is None:
            return value
    except ValueError:
        pass
    return None


def pdf_fields(owner, conversation_id, references, *, include_stored_content_type=False):
    fields = {
        doc_id: dict(file_upload_status="unavailable", file_url=None, content_type=None,
                     file_size=None, file_url_expires_at=None)
        for doc_id in references if doc_id
    }
    if not fields:
        return fields
    try:
        with timeout(0.25):
            records = list(get_ocr_db().ocr_documents.find(
                {"document_id": {"$in": list(fields)}, **read_scope(owner), "user_id": owner,
                 "conversation_id": str(conversation_id), "deleted_at": None},
                _PROJECTION,
            ))
    except (APIError, PyMongoError):
        return fields

    for record in records:
        original = record.get("original_file")
        doc_id = record.get("document_id")
        if not isinstance(original, dict) or not isinstance(doc_id, str) or doc_id not in fields:
            continue
        data = fields[doc_id]
        size = original.get("file_size")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            data["file_size"] = size
        content_type = original.get("content_type")
        if isinstance(content_type, str) and (include_stored_content_type or content_type == "application/pdf"):
            data["content_type"] = content_type
        state = original.get("upload_status")
        if state in ("pending", "uploading", "failed"):
            data["file_upload_status"] = state
        elif state == "completed" and (url := _stored_url(original.get("storage_url"))):
            data.update(file_url=url, file_upload_status="completed")
    return fields
