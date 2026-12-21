"""Localize log presentation only. Stored timestamps and the process timezone stay unchanged."""

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from uvicorn.logging import AccessFormatter

IST = ZoneInfo("Asia/Kolkata")
_PREFIX = "%(asctime)s %(levelname)s %(name)s: "


def format_ist(instant: datetime) -> str:
    local = instant.astimezone(IST)
    return f"{local:%d-%m-%Y %H:%M:%S}.{local.microsecond // 1000:03d} IST"


class _ISTTime:
    def formatTime(self, record, datefmt=None):
        return format_ist(datetime.fromtimestamp(record.created, IST))


class ISTFormatter(_ISTTime, logging.Formatter):
    def __init__(self):
        super().__init__(_PREFIX + "%(message)s")


class ISTAccessFormatter(_ISTTime, AccessFormatter):
    """Retain Uvicorn's request line, client address and HTTP status phrase."""

    def __init__(self):
        super().__init__(_PREFIX + '%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False)


def configure_logging() -> None:
    """Reuse existing console handlers, including those installed by each Uvicorn worker."""
    logging.basicConfig()
    # Don't enable verbose HTTP client or WebSocket transport logs globally.
    for name in ("chatbot", "igwa.voice", "rag"):
        logger = logging.getLogger(name)
        if logger.level == logging.NOTSET:
            logger.setLevel(logging.INFO)
    standard = ISTFormatter()
    access = ISTAccessFormatter()
    for name in (None, "uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi"):
        for handler in logging.getLogger(name).handlers:
            # Leave file sinks, test capture and other host-managed handlers alone.
            if type(handler) is logging.StreamHandler:
                handler.setFormatter(access if name == "uvicorn.access" else standard)
