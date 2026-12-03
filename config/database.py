"""Shared MongoDB configuration and connection pool."""

import logging
from threading import Lock

from pymongo import MongoClient
from pymongo.errors import ConfigurationError

from config.settings import get_settings

logger = logging.getLogger(__name__)
_client: MongoClient | None = None
_client_lock = Lock()


def get_mongo_uri() -> str:
    return get_settings().mongodb_uri.get_secret_value().strip()


def get_db_name() -> str:
    return get_settings().mongodb_db_name.strip()


def get_mongo_client() -> MongoClient:
    """Returns singleton MongoClient instance with connection pooling."""
    global _client
    with _client_lock:
        if _client is None:
            uri = get_mongo_uri()
            if not uri:
                raise ConfigurationError("MONGODB_URI is required")
            _client = MongoClient(
                uri,
                serverSelectionTimeoutMS=5000,
                connectTimeoutMS=5000,
                socketTimeoutMS=10000,
                maxPoolSize=50,
                minPoolSize=5,
            )
            logger.info("MongoDB client initialized.")
        return _client


def get_db():
    """Returns MongoDB database instance."""
    client = get_mongo_client()
    return client[get_db_name()]


