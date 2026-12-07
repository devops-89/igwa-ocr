"""Settings, read once from environment variables (and .env if python-dotenv is installed)."""
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"

try:
    from dotenv import load_dotenv
    load_dotenv(ENV_FILE, override=False, encoding="utf-8-sig")
except ImportError:
    pass


API_PREFIX = "/python"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, "").strip() or default))
    except ValueError:
        return default


def _origins(*names: str) -> list[str]:
    """First non-empty origin list among ``names``; wildcards are dropped (unsafe with credentials)."""
    for name in names:
        raw = os.getenv(name, "")
        if raw.strip():
            origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip() and o.strip() != "*"]
            for origin in origins:
                url = urlsplit(origin)
                if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                        or "*" in origin or origin != f"{url.scheme}://{url.netloc}"):
                    raise ValueError("Trusted origins must contain exact HTTP(S) origins.")
            return origins
    return []


def _clean_db_name(raw: str | None) -> str:
    """Tolerate stray quotes or an inline ``# comment`` glued onto the value."""
    value = (raw or "").split("#", 1)[0].strip().strip("\"'").strip()
    return value or "Igwa"


@dataclass(frozen=True)
class Settings:
    audit_log_path: Path
    api_key: str | None      # if set, every request must send an X-API-Key header
    cors_origins: list[str]
    preload_rag: bool        # load FAISS/embeddings at startup, not on the first request
    sessions_dir: Path = Path("sessions")

    # --- MongoDB (shared with the existing user-account backend) ---
    mongodb_uri: str | None = None
    mongodb_db_name: str = "Igwa"
    mongodb_timeout_ms: int = 5000
    mongodb_max_pool_size: int = 50

    # --- Persistent chat history ---
    chat_history_enabled: bool = True
    chat_context_max_messages: int = 20
    chat_context_max_tokens: int = 6000
    chat_default_page_size: int = 20
    chat_max_page_size: int = 100
    chat_processing_timeout_seconds: int = 180  # a "processing" reply older than this may be retried

    # --- Verification of the access token issued by the account backend ---
    jwt_secret: str | None = None
    jwt_algorithm: str = "HS256"
    jwt_issuer: str | None = None
    jwt_audience: str | None = None
    jwt_user_id_claim: str = "sub"
    jwt_type_claim: str | None = None
    jwt_access_type: str | None = None
    jwt_access_key_only: bool = False
    jwt_required_claims: tuple[str, ...] = ()
    jwt_token_version_claim: str = "tokenVersion"

    # --- Cookie authentication + CSRF (cookie-authenticated writes only) ---
    cookie_auth_enabled: bool = True
    auth_cookie_name: str = "accessToken"
    csrf_cookie_name: str = "csrf-token"
    csrf_header_name: str = "X-CSRF-TOKEN"
    # The existing token endpoint can optionally issue a token for double-submit clients.
    csrf_mode: str = ""
    csrf_secret: str | None = None
    csrf_token_ttl_seconds: int = 3600

    @property
    def chatbot_api_key(self) -> str | None:
        return self.api_key


@lru_cache
def get_settings() -> Settings:
    return Settings(
        audit_log_path=Path(os.getenv("CHATBOT_AUDIT_LOG", "query_log.jsonl")),
        api_key=os.getenv("CHATBOT_API_KEY") or None,
        cors_origins=_origins("DIARY_ALLOWED_ORIGINS", "CORS_ALLOWED_ORIGINS", "CHATBOT_CORS_ORIGINS"),
        preload_rag=os.getenv("CHATBOT_PRELOAD_RAG", "false").strip().lower() in {"1", "true", "yes", "on"},
        sessions_dir=Path(os.getenv("CHATBOT_SESSIONS_DIR", "sessions")),
        mongodb_uri=os.getenv("MONGODB_URI") or None,
        mongodb_db_name=_clean_db_name(os.getenv("MONGODB_DB_NAME")),
        mongodb_timeout_ms=_env_int("MONGODB_TIMEOUT_MS", 5000, minimum=500),
        mongodb_max_pool_size=_env_int("MONGODB_MAX_POOL_SIZE", 50),
        chat_history_enabled=_env_bool("CHAT_HISTORY_ENABLED", True),
        chat_context_max_messages=_env_int("CHAT_CONTEXT_MAX_MESSAGES", 20),
        chat_context_max_tokens=_env_int("CHAT_CONTEXT_MAX_TOKENS", 6000, minimum=200),
        chat_default_page_size=_env_int("CHAT_DEFAULT_PAGE_SIZE", 20),
        chat_max_page_size=_env_int("CHAT_MAX_PAGE_SIZE", 100),
        chat_processing_timeout_seconds=_env_int("CHAT_PROCESSING_TIMEOUT_SECONDS", 180, minimum=10),
        jwt_secret=os.getenv("DIARY_JWT_ACCESS_SECRET") or os.getenv("JWT_SECRET") or None,
        jwt_algorithm=os.getenv("DIARY_JWT_ALGORITHM") or os.getenv("JWT_ALGORITHM") or "HS256",
        jwt_issuer=os.getenv("DIARY_JWT_ISSUER") or os.getenv("JWT_ISSUER") or None,
        jwt_audience=os.getenv("DIARY_JWT_AUDIENCE") or os.getenv("JWT_AUDIENCE") or None,
        jwt_user_id_claim=os.getenv("DIARY_JWT_USER_CLAIM") or os.getenv("JWT_USER_ID_CLAIM") or "sub",
        jwt_type_claim=os.getenv("DIARY_JWT_TYPE_CLAIM") or None,
        jwt_access_type=os.getenv("DIARY_JWT_ACCESS_TYPE") or None,
        jwt_access_key_only=_env_bool("DIARY_JWT_ACCESS_KEY_ONLY", False),
        jwt_required_claims=tuple(os.getenv("DIARY_JWT_REQUIRED_CLAIMS", "").split()),
        jwt_token_version_claim=os.getenv("JWT_TOKEN_VERSION_CLAIM", "tokenVersion").strip() or "tokenVersion",
        cookie_auth_enabled=_env_bool("COOKIE_AUTH_ENABLED", True),
        auth_cookie_name=os.getenv("AUTH_COOKIE_NAME", "accessToken").strip() or "accessToken",
        csrf_cookie_name=os.getenv("CSRF_COOKIE_NAME", "csrf-token").strip() or "csrf-token",
        csrf_header_name=os.getenv("CSRF_HEADER_NAME", "X-CSRF-TOKEN").strip() or "X-CSRF-TOKEN",
        csrf_mode=os.getenv("CSRF_MODE", "").strip().lower(),
        csrf_secret=os.getenv("CSRF_SECRET") or None,
        csrf_token_ttl_seconds=_env_int("CSRF_TOKEN_TTL_SECONDS", 3600, minimum=60),
    )
