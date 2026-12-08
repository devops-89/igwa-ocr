"""Single shared MongoDB client (connection pool) for the whole process.

PyMongo's ``MongoClient`` is thread-safe and pools connections, so one instance
is created lazily, reused for every request (the API's endpoints are synchronous
and run in FastAPI's threadpool) and closed on application shutdown.
"""

import logging
import threading
from time import monotonic
from contextlib import contextmanager
from typing import Iterator

from pymongo import ASCENDING, DESCENDING, MongoClient, timeout
from pymongo.database import Database
from pymongo.errors import ConfigurationError, PyMongoError

from backend.config import get_settings
from backend.service import APIError

logger = logging.getLogger("chatbot.db")

CONVERSATIONS = "conversations"
MESSAGES = "messages"

_lock = threading.Lock()
_client: MongoClient | None = None
_db_override: Database | None = None  # tests inject an isolated/mocked database here


def override_database(db: Database | None) -> None:
    """Use ``db`` instead of the configured MongoDB (tests only); ``None`` restores normal behaviour."""
    global _db_override
    _db_override = db


def get_client() -> MongoClient:
    global _client
    settings = get_settings()
    if not settings.mongodb_uri:
        raise APIError(503, "history_unavailable", "Chat history storage is not configured.")
    if _client is None:
        with _lock:
            if _client is None:
                _client = MongoClient(
                    settings.mongodb_uri,  # TLS settings come from the URI; validation is never disabled
                    appname="igwa-ai",
                    tz_aware=True,
                    maxPoolSize=settings.mongodb_max_pool_size,
                    serverSelectionTimeoutMS=settings.mongodb_timeout_ms,
                    connectTimeoutMS=settings.mongodb_timeout_ms,
                    socketTimeoutMS=max(settings.mongodb_timeout_ms * 4, 20000),
                    retryWrites=True,
                )
    return _client


def get_db() -> Database:
    if _db_override is not None:
        return _db_override
    return get_client()[get_settings().mongodb_db_name]


def get_ocr_db() -> Database:
    return _db_override if _db_override is not None else get_client()["Igwa"]


def close_client() -> None:
    global _client
    with _lock:
        if _client is not None:
            try:
                _client.close()
            finally:
                _client = None


def failure_reason(exc: Exception) -> str:
    if isinstance(exc, ConfigurationError):
        detail = str(exc).lower()
        if "dns" in detail or "query name does not exist" in detail or "resolve" in detail:
            return "mongodb_dns_timeout" if "timed out" in detail or "timeout" in detail else "mongodb_dns_error"
        return "mongodb_configuration_error"
    if isinstance(exc, PyMongoError) and exc.timeout:
        return "mongodb_timeout"
    return type(exc).__name__


@contextmanager
def db_errors(code: str = "history_unavailable") -> Iterator[None]:
    """Translate driver failures into a safe 503 (no connection details or content leak)."""
    try:
        yield
    except PyMongoError as exc:
        logger.error("MongoDB operation failed (%s): %s", code, failure_reason(exc))
        raise APIError(503, code, "Chat history storage is temporarily unavailable.") from exc


def ensure_indexes(db: Database | None = None) -> None:
    """Create the indexes for the two chat-history collections. Idempotent; touches no other collection."""
    db = db if db is not None else get_db()
    conversations, messages = db[CONVERSATIONS], db[MESSAGES]

    # Conversation list: newest first for one user, _id as the stable tie-break for cursors.
    conversations.create_index(
        [("user_id", ASCENDING), ("is_deleted", ASCENDING), ("last_message_at", DESCENDING), ("_id", DESCENDING)],
        name="user_recent_conversations",
    )
    # Makes "create conversation for this request_id" atomic/idempotent when a client sends one.
    conversations.create_index(
        [("user_id", ASCENDING), ("creation_request_id", ASCENDING)],
        name="user_creation_request_unique",
        unique=True,
        partialFilterExpression={"creation_request_id": {"$type": "string"}},
    )

    # Ordered reads and the concurrency-safe sequence guarantee.
    messages.create_index(
        [("conversation_id", ASCENDING), ("sequence_number", ASCENDING)],
        name="conversation_sequence_unique",
        unique=True,
    )
    messages.create_index([("user_id", ASCENDING), ("conversation_id", ASCENDING)], name="user_conversation")
    messages.create_index([("conversation_id", ASCENDING), ("created_at", ASCENDING)], name="conversation_created")
    # Request idempotency: one user message and one assistant message per request_id.
    messages.create_index(
        [("conversation_id", ASCENDING), ("role", ASCENDING), ("request_id", ASCENDING)],
        name="conversation_role_request_unique",
        unique=True,
    )


def startup() -> None:
    """Application startup hook. Never fatal: legacy chat keeps working if MongoDB is down."""
    settings = get_settings()
    if not settings.chat_history_enabled or not (settings.mongodb_uri or _db_override is not None):
        logger.info("Persistent chat history is disabled or MongoDB is not configured.")
        return
    started = monotonic()
    try:
        with timeout(settings.mongodb_timeout_ms / 1000):
            ensure_indexes()
        logger.info("Chat history indexes verified (elapsed_ms=%d).", (monotonic() - started) * 1000)
    except Exception as exc:  # Startup must keep HTTP diagnostics available.
        logger.error("Could not verify chat history indexes: %s (driver=%s elapsed_ms=%d)",
                     failure_reason(exc), type(exc).__name__, (monotonic() - started) * 1000)
