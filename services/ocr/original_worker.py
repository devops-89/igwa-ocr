"""Single supervised worker per OCR spool. Run with python -m services.ocr.original_worker."""

import asyncio
import logging
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pymongo.errors import PyMongoError

from config.settings import get_settings
from services.ocr import storage
from services.ocr.original_spool import connect

logger = logging.getLogger(__name__)
BLOB_API = "https://vercel.com/api/blob"
MAX_ATTEMPTS = 5
ORPHAN_GRACE = 24 * 3600
RETENTION = 48 * 3600
JOB_COLUMNS = "document_id,user_id,filename,size,created,due,status,attempts,attempted,uploaded,error,store_id"


class BlobError(Exception):
    """Carries only a safe, locally constructed error code."""


class PrivateBlob:
    def __init__(self, settings, client):
        self.client = client
        self.timeout = settings.ocr_original_blob_upload_timeout
        token = settings.ocr_original_blob_token.get_secret_value().strip()
        match = re.fullmatch(r"vercel_blob_rw_([A-Za-z0-9]+)_[A-Za-z0-9_-]+", token)
        self.store_id = match[1] if match else None
        self.headers = {"authorization": f"Bearer {token}", "x-api-version": "13"}

    async def request(self, method, path, **kwargs):
        if not self.store_id:
            raise BlobError("InvalidBlobCredentials")
        headers = {"x-vercel-blob-store-id": self.store_id, **self.headers, **kwargs.pop("headers", {})}
        async with asyncio.timeout(self.timeout):
            response = await self.client.request(method, BLOB_API + path, headers=headers, **kwargs)
        if not response.is_success:
            raise BlobError(f"BlobHTTP{response.status_code}")
        return response

    async def put(self, key, payload):
        response = await self.request(
            "PUT", "/", params={"pathname": key}, content=payload,
            headers={"x-vercel-blob-access": "private", "x-content-type": "application/pdf",
                     "x-add-random-suffix": "0", "x-allow-overwrite": "1"},
        )
        result = response.json()
        url = result.get("url") if isinstance(result, dict) else None
        if not isinstance(url, str) or result.get("pathname") != key:
            raise BlobError("UnexpectedBlobReference")
        scheme, host, path, query, fragment = urlsplit(url)
        expected_host = f"{self.store_id}.private.blob.vercel-storage.com".lower()
        if (scheme, host.lower(), path, query, fragment) != ("https", expected_host, f"/{key}", "", ""):
            raise BlobError("UnexpectedBlobReference")

    async def delete(self, key):
        await self.request("POST", "/delete", json={"urls": [key]})


def update_job(db, document_id, **changes):
    # The columns are supplied by the worker, never by request data.
    assignments = ", ".join(f"{column}=?" for column in changes)
    with db:
        db.execute(f"UPDATE uploads SET {assignments} WHERE document_id=?", (*changes.values(), document_id))


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc) if value is not None else None


def publish(job, key):
    completed = job["status"] == "completed"
    return storage.update_original_file(
        job["document_id"], user_id=job["user_id"], original_file={
            "filename": job["filename"],
            "storage_provider": "vercel_blob",
            "storage_store_id": job["store_id"] if completed else None,
            "storage_key": key if completed else None,
            "content_type": "application/pdf",
            "file_size": job["size"],
            "upload_status": job["status"],
            "retry_count": max(0, job["attempts"] - 1),
            "uploaded_at": utc(job["uploaded"]),
            "last_attempt_at": utc(job["attempted"]),
            "last_error": job["error"],
        },
    )


def try_publish(job, key):
    try:
        return publish(job, key)
    except PyMongoError as exc:
        logger.warning("event=ocr_original_mongo_failed document_id=%s error=%s",
                       job["document_id"], type(exc).__name__)
        return None


async def attempt(db, job, blob, key):
    document_id = job["document_id"]
    attempts = job["attempts"] + 1
    started = time.time()
    update_job(db, document_id, status="uploading", attempts=attempts, attempted=started,
               store_id=job["store_id"] or blob.store_id)
    current = db.execute(f"SELECT {JOB_COLUMNS} FROM uploads WHERE document_id=?", (document_id,)).fetchone()
    try_publish(current, key)
    logger.info("event=ocr_original_upload_started document_id=%s attempt=%d", document_id, attempts)
    try:
        if current["store_id"] and current["store_id"] != blob.store_id:
            raise BlobError("BlobStoreChanged")
        payload, = db.execute("SELECT payload FROM uploads WHERE document_id=?", (document_id,)).fetchone()
        await blob.put(key, payload)
    except (BlobError, httpx.HTTPError, TimeoutError, ValueError) as exc:
        error = str(exc) if isinstance(exc, BlobError) else type(exc).__name__
        logger.warning("event=ocr_original_upload_failed document_id=%s error=%s duration_s=%.3f",
                       document_id, error, time.time() - started)
        if attempts < MAX_ATTEMPTS:
            delay = 5 * 2**(attempts - 1)
            update_job(db, document_id, status="pending", due=time.time() + delay, error=error)
            logger.info("event=ocr_original_retry_scheduled document_id=%s delay_s=%d", document_id, delay)
        else:
            exhaust(db, document_id, error)
    else:
        update_job(db, document_id, status="completed", uploaded=time.time(), error=None, payload=None,
                   due=time.time())
        logger.info("event=ocr_original_upload_completed document_id=%s duration_s=%.3f",
                    document_id, time.time() - started)
        logger.info("event=ocr_original_cleanup_completed document_id=%s", document_id)
    if attempts < MAX_ATTEMPTS:
        current = db.execute(f"SELECT {JOB_COLUMNS} FROM uploads WHERE document_id=?", (document_id,)).fetchone()
        if current["status"] == "pending":
            try_publish(current, key)


def exhaust(db, document_id, error):
    update_job(db, document_id, status="failed", error=error, payload=None, due=time.time())
    logger.warning("event=ocr_original_max_retries document_id=%s", document_id)
    logger.info("event=ocr_original_cleanup_completed document_id=%s", document_id)


async def process_one(db, blob):
    now = time.time()
    job = db.execute(f"SELECT {JOB_COLUMNS} FROM uploads WHERE due<=? ORDER BY due LIMIT 1", (now,)).fetchone()
    if job is None:
        return False
    document_id = job["document_id"]
    key = f"ocr-documents/{job['user_id']}/{document_id}/original.pdf"
    age = now - job["created"]
    if job["status"] in ("pending", "uploading"):
        if age >= RETENTION or job["attempts"] >= MAX_ATTEMPTS:
            exhaust(db, document_id, "UploadExpiredOrInterrupted")
        else:
            await attempt(db, job, blob, key)
        return True

    matched = try_publish(job, key)
    done = matched is True
    if done:
        logger.info("event=ocr_original_mongo_updated document_id=%s status=%s", document_id, job["status"])
    if matched is False and age >= ORPHAN_GRACE:
        # No OCR history was committed. Remove an object that may have been
        # accepted even if the worker observed a timeout.
        try:
            if job["store_id"]:
                if job["store_id"] != blob.store_id:
                    raise BlobError("BlobStoreChanged")
                await blob.delete(key)
            done = True
        except (BlobError, httpx.HTTPError, TimeoutError):
            logger.warning("event=ocr_original_orphan_cleanup_failed document_id=%s", document_id)
    if done or age >= RETENTION:
        if not done:
            logger.error("event=ocr_original_reconciliation_expired document_id=%s", document_id)
        with db:
            db.execute("DELETE FROM uploads WHERE document_id=?", (document_id,))
    else:
        update_job(db, document_id, due=now + 15)
    return True


async def run(settings):
    directory = Path(settings.ocr_original_spool_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A separate database holds the OS-backed writer lock for the worker's
    # lifetime. SQLite releases it on process exit, including abrupt exits.
    with closing(sqlite3.connect(directory / "worker-lock.sqlite3", timeout=0)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        with closing(connect(str(directory))) as db:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(settings.ocr_original_blob_upload_timeout,
                                      connect=settings.ocr_original_blob_connect_timeout),
                limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
                trust_env=False,
            ) as client:
                blob = PrivateBlob(settings, client)
                while True:
                    try:
                        if await process_one(db, blob):
                            continue
                    except Exception as exc:
                        logger.error("event=ocr_original_worker_error error=%s", type(exc).__name__)
                    await asyncio.sleep(1)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = get_settings()
    if not settings.ocr_original_spool_dir:
        raise SystemExit("OCR_ORIGINAL_SPOOL_DIR is required")
    asyncio.run(run(settings))

