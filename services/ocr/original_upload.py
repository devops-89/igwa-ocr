"""Best-effort original PDF uploads owned by the OCR API process."""

import asyncio
import logging
import re
from contextlib import suppress
from datetime import datetime, timezone

import httpx
from pymongo import timeout as mongo_timeout

from services.ocr import storage

logger = logging.getLogger(__name__)
BLOB_API = "https://vercel.com/api/blob/"
MAX_ACTIVE = 4
MAX_BYTES = 64 * 1024**2
RETRY_DELAYS = (0.5, 1.0)


class BlobError(Exception):
    def __init__(self, code, *, retryable=False):
        super().__init__(code)
        self.retryable = retryable


class PublicBlob:
    def __init__(self, settings):
        self.token = settings.blob_read_write_token.get_secret_value().strip()
        match = re.fullmatch(r"vercel_blob_rw_([A-Za-z0-9]+)_[A-Za-z0-9_-]+", self.token)
        self.store_id = match[1] if match else None
        self.connect_timeout = settings.ocr_original_blob_connect_timeout
        self.upload_timeout = settings.ocr_original_blob_upload_timeout

    async def put(self, key, payload):
        if not self.store_id:
            raise BlobError("InvalidBlobCredentials")
        async with asyncio.timeout(self.upload_timeout):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.upload_timeout, connect=self.connect_timeout),
                trust_env=False, follow_redirects=False,
            ) as client:
                response = await client.put(
                    BLOB_API, params={"pathname": key}, content=payload,
                    headers={
                        "authorization": f"Bearer {self.token}", "x-api-version": "13",
                        "x-vercel-blob-store-id": self.store_id, "x-vercel-blob-access": "public",
                        "x-content-type": "application/pdf", "x-add-random-suffix": "0",
                        "x-allow-overwrite": "1",
                    },
                )
        status = response.status_code
        if not response.is_success:
            raise BlobError(f"BlobHTTP{status}", retryable=status in (408, 429) or status >= 500)
        result = response.json()
        expected = f"https://{self.store_id.lower()}.public.blob.vercel-storage.com/{key}"
        if not isinstance(result, dict) or result.get("pathname") != key or result.get("url") != expected:
            raise BlobError("UnexpectedBlobReference")
        return result["url"]


def _publish(document_id, user_id, tenant_id, changes):
    with mongo_timeout(5):
        return storage.update_original_file(
            document_id, user_id=user_id, tenant_id=tenant_id, original_file=changes
        )


class OriginalUploads:
    def __init__(self):
        self.tasks = {}
        self.retained_bytes = 0
        self.closing = False

    def offer(self, settings, document_id, user_id, tenant_id, filename, payload):
        """Return initial storage metadata and a commit signal, without waiting for capacity."""
        identity = (user_id, tenant_id, document_id)
        if identity in self.tasks:
            return None, None
        size = len(payload)
        initial = dict(
            filename=filename, storage_provider="vercel_blob", storage_store_id=None,
            storage_key=None, storage_url=None, content_type="application/pdf", file_size=size,
            upload_status="pending", retry_count=0, uploaded_at=None, last_attempt_at=None,
            last_error=None,
        )
        if self.closing or len(self.tasks) >= MAX_ACTIVE or self.retained_bytes + size > MAX_BYTES:
            logger.warning("event=ocr_original_rejected document_id=%s error=UploadCapacity", document_id)
            return dict(initial, upload_status="failed", last_error="UploadCapacity"), None

        committed = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(self._run(settings, identity, payload, committed))
        self.tasks[identity] = task
        self.retained_bytes += size
        task.add_done_callback(lambda done: self._finished(identity, size, done))
        return initial, committed

    def _finished(self, identity, size, task):
        del self.tasks[identity]
        self.retained_bytes -= size
        if not task.cancelled() and task.exception() is not None:
            logger.error("event=ocr_original_task_failed document_id=%s error=%s",
                         identity[1], type(task.exception()).__name__)

    async def _run(self, settings, identity, payload, committed):
        user_id, tenant_id, document_id = identity
        key = f"ocr-documents/{user_id}/{document_id}/original.pdf"
        upload = asyncio.create_task(self._upload(settings, document_id, key, payload))
        del payload
        try:
            if not await asyncio.shield(committed):
                return
            if not upload.done():
                await self._publish(document_id, user_id, tenant_id, {"upload_status": "uploading"})
            result = await upload
        except asyncio.CancelledError:
            logger.warning("event=ocr_original_cancelled document_id=%s", document_id)
            if not committed.done() or not committed.result():
                raise
            result = dict(upload_status="failed", last_error="UploadCancelled")
        except Exception as exc:
            logger.warning("event=ocr_original_task_failed document_id=%s error=%s",
                           document_id, type(exc).__name__)
            result = dict(upload_status="failed", last_error=type(exc).__name__)
        finally:
            if not upload.done():
                upload.cancel()
            # Drain the child even when OCR fails or shutdown interrupts the parent.
            with suppress(asyncio.CancelledError, Exception):
                await upload

        for delay in (*RETRY_DELAYS, None):
            if await self._publish(document_id, user_id, tenant_id, result):
                return
            if delay is not None:
                await asyncio.sleep(delay)

    @staticmethod
    async def _publish(document_id, user_id, tenant_id, changes):
        try:
            matched = await asyncio.to_thread(_publish, document_id, user_id, tenant_id, changes)
            if not matched:
                logger.warning("event=ocr_original_document_missing document_id=%s", document_id)
            return True
        except Exception as exc:
            logger.warning("event=ocr_original_mongo_failed document_id=%s error=%s",
                           document_id, type(exc).__name__)
            return False

    async def _upload(self, settings, document_id, key, payload):
        blob = PublicBlob(settings)
        for attempt, delay in enumerate((*RETRY_DELAYS, None)):
            now = datetime.now(timezone.utc)
            changes = dict(retry_count=attempt, last_attempt_at=now)
            try:
                url = await blob.put(key, payload)
            except Exception as exc:
                error = str(exc) if isinstance(exc, BlobError) else type(exc).__name__
                retryable = exc.retryable if isinstance(exc, BlobError) else isinstance(
                    exc, (httpx.TransportError, TimeoutError)
                )
                logger.warning("event=ocr_original_upload_failed document_id=%s error=%s", document_id, error)
                if delay is None or not retryable:
                    return dict(changes, upload_status="failed", last_error=error)
                await asyncio.sleep(delay)
            else:
                return dict(changes, upload_status="completed", uploaded_at=datetime.now(timezone.utc),
                            storage_key=key, storage_store_id=blob.store_id, storage_url=url, last_error=None)

    async def shutdown(self):
        self.closing = True
        if self.tasks:
            tasks = tuple(self.tasks.values())
            for task in tasks:
                task.cancel()
            _, pending = await asyncio.wait(tasks, timeout=6)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=1)
