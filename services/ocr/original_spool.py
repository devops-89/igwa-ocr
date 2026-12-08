"""Bounded, best-effort handoff from OCR to a durable local queue."""

import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import BoundedSemaphore

from config.settings import Settings

logger = logging.getLogger(__name__)
_staging = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ocr-original-stage")
_slots = BoundedSemaphore(8)


def connect(directory: str) -> sqlite3.Connection:
    path = Path(directory)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path / "originals.sqlite3", timeout=2)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        db.execute("""
            CREATE TABLE IF NOT EXISTS uploads (
                document_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, filename TEXT NOT NULL,
                size INTEGER NOT NULL, payload BLOB, created REAL NOT NULL, due REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                attempted REAL, uploaded REAL, error TEXT, store_id TEXT
            )
        """)
        return db
    except BaseException:
        db.close()
        raise


def register(settings: Settings, document_id: str, user_id: str, filename: str, payload: bytes) -> None:
    with closing(connect(settings.ocr_original_spool_dir)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        count, used = db.execute(
            "SELECT count(*), coalesce(sum(CASE WHEN payload IS NOT NULL THEN size ELSE 0 END),0) FROM uploads"
        ).fetchone()
        if count >= 4096 or used + len(payload) > settings.ocr_original_spool_max_mb * 1024**2:
            raise BufferError("OCR original spool is full")
        now = time.time()
        row = db.execute(
            "INSERT INTO uploads (document_id,user_id,filename,size,payload,created,due) "
            "VALUES (?,?,?,?,zeroblob(?),?,?)",
            (document_id, user_id, filename, len(payload), len(payload), now, now),
        )
        # Avoid binding another full-size SQLite copy while OCR uses the bytes.
        with db.blobopen("uploads", "payload", row.lastrowid) as target:
            target.write(memoryview(payload))
    logger.info("event=ocr_original_scheduled document_id=%s", document_id)


def _stage(settings: Settings, document_id: str, user_id: str, filename: str, payload: bytes) -> None:
    try:
        register(settings, document_id, user_id, filename, payload)
    except Exception as exc:
        logger.warning("event=ocr_original_registration_failed document_id=%s error=%s",
                       document_id, type(exc).__name__)
    finally:
        _slots.release()


def schedule_original(settings: Settings, document_id: str, user_id: str, filename: str, payload: bytes) -> None:
    # Passing the bytes to the executor keeps them alive after UploadFile is closed.
    if not _slots.acquire(blocking=False):
        logger.warning("event=ocr_original_registration_failed document_id=%s error=StagingFull", document_id)
        return
    try:
        _staging.submit(_stage, settings, document_id, user_id, filename, payload)
    except Exception as exc:
        _slots.release()
        logger.warning("event=ocr_original_registration_failed document_id=%s error=%s",
                       document_id, type(exc).__name__)
