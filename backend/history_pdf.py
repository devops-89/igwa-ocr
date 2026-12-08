"""Resolve and sign original OCR PDFs for the messages history route."""

import os
import re
from collections import OrderedDict
from datetime import datetime, timezone
from hashlib import sha256
from threading import Lock
from time import time
from urllib.parse import urlsplit

from pymongo import timeout
from pymongo.errors import PyMongoError

from backend.blob_signer.worker import sign_batch
from backend.db import get_ocr_db
from backend.service import APIError


_DELEGATIONS = OrderedDict()
_DELEGATIONS_LOCK = Lock()
_PROJECTION = {
    "_id": 0,
    "document_id": 1,
    **{f"original_file.{key}": 1 for key in (
        "upload_status", "content_type", "file_size", "storage_provider", "storage_store_id", "storage_key"
    )},
}


def pdf_reference(message):
    if message.get("type") == "file_upload" and message.get("source") == "ocr":
        ref = (message.get("references") or {}).get("ocr_document_id")
        if isinstance(ref, str) and ref:
            return ref
    return None


def _sign(credential, keys):
    try:
        ttl = int(os.getenv("OCR_PDF_URL_TTL_SECONDS", "900"))
    except ValueError:
        return {}
    if not 1 <= ttl <= 86400:
        return {}
    fingerprint = sha256(credential.encode()).digest()
    minimum_expiry = time() * 1000 + (ttl + 2) * 1000
    cached = {}
    with _DELEGATIONS_LOCK:
        for key in keys:
            cache_key = (fingerprint, key)
            token = _DELEGATIONS.pop(cache_key, None)
            if token and token["validUntil"] >= minimum_expiry:
                _DELEGATIONS[cache_key] = cached[key] = token
    result = sign_batch({"keys": keys, "ttl": ttl, "cached": cached, "credential": credential})
    with _DELEGATIONS_LOCK:
        for key, token in result.get("issued", {}).items():
            _DELEGATIONS[(fingerprint, key)] = token
        while len(_DELEGATIONS) > 512:
            _DELEGATIONS.popitem(last=False)
    return result.get("links", {})


def _link(store_id, key, signed):
    try:
        url, milliseconds = signed
        expires = datetime.fromtimestamp(milliseconds / 1000, timezone.utc)
        parts = urlsplit(url)
        if (
            expires > datetime.now(timezone.utc)
            and (parts.scheme, parts.netloc, parts.path)
            == ("https", f"{store_id.lower()}.private.blob.vercel-storage.com", f"/{key}")
            and parts.query and not parts.fragment
        ):
            return {"file_url": url, "file_url_expires_at": expires.isoformat().replace("+00:00", "Z")}
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return {}


def pdf_fields(owner, conversation_id, references):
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
                {"document_id": {"$in": list(fields)}, "user_id": owner,
                 "conversation_id": str(conversation_id), "deleted_at": None},
                _PROJECTION,
            ))
    except (APIError, PyMongoError):
        return fields

    credential = os.getenv("OCR_ORIGINAL_BLOB_TOKEN", "").strip()
    match = re.fullmatch(r"vercel_blob_rw_([A-Za-z0-9]+)_[A-Za-z0-9_-]+", credential)
    store_id = match[1] if match else None
    keys = {}
    for record in records:
        original = record.get("original_file")
        if not isinstance(original, dict) or original.get("storage_provider") != "vercel_blob":
            continue
        doc_id = record["document_id"]
        data = fields[doc_id]
        size = original.get("file_size")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            data["file_size"] = size
        if original.get("content_type") == "application/pdf":
            data["content_type"] = "application/pdf"
        state = original.get("upload_status")
        if state in ("pending", "uploading", "failed"):
            data["file_upload_status"] = state
        elif state == "completed" and store_id and data["content_type"]:
            key = original.get("storage_key")
            if (original.get("storage_store_id") == store_id
                    and key == f"ocr-documents/{owner}/{doc_id}/original.pdf"
                    and re.fullmatch(r"ocr-documents/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/original\.pdf", key)):
                keys[key] = doc_id
    if keys:
        signed = _sign(credential, list(keys))
        for key, value in signed.items():
            if key in keys and (link := _link(store_id, key, value)):
                fields[keys[key]].update(link, file_upload_status="completed")
    return fields
