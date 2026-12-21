"""Logging tests run Uvicorn configuration in a child so pytest handlers stay intact."""
import json
import logging
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.logging_config import ISTFormatter, format_ist


def test_ist_time_and_exception():
    instant = datetime(2026, 12, 31, 18, 30, 0, 7000, tzinfo=timezone.utc)
    try:
        raise ValueError("sample failure")
    except ValueError:
        record = logging.LogRecord("chatbot.api", logging.ERROR, __file__, 1,
                                   "request %s", ("abc",), sys.exc_info())
    record.created = instant.timestamp()
    result = ISTFormatter().format(record)
    assert result.startswith("01-01-2027 00:00:00.007 IST ERROR chatbot.api: request abc\nTraceback")
    assert result.endswith("ValueError: sample failure")
    assert record.created == instant.timestamp()


def test_audit_retains_utc(tmp_path, monkeypatch):
    from backend import service

    path = tmp_path / "events.jsonl"
    monkeypatch.setattr(service, "get_settings", lambda: SimpleNamespace(audit_log_path=path))
    service._audit("req", "test")
    event = json.loads(path.read_text())
    instant = datetime.fromisoformat(event["timestamp"])
    assert instant.tzinfo == timezone.utc
    assert event["timestamp_ist"] == format_ist(instant)


@pytest.mark.parametrize("config", ["default", "backend/uvicorn_logging.json"])
def test_worker_logging(config):
    code = """
import logging, sys, uvicorn
from datetime import datetime, timezone
from backend.logging_config import configure_logging

options = {} if sys.argv[1] == "default" else {"log_config": sys.argv[1]}
def emit(name, msg, args=()):
    logging.getLogger(name).info(msg, *args)

def fixed_time(*args, **kwargs):
    record = logging.LogRecord(*args, **kwargs)
    record.created = datetime(2026, 12, 21, 12, 0, 45, 125000, tzinfo=timezone.utc).timestamp()
    return record

logging.setLogRecordFactory(fixed_time)
logging.getLogger().setLevel(logging.INFO)

for _ in range(2):
    uvicorn.Config("api:app", **options)
    if options:
        emit("uvicorn.error", "supervisor")
    configure_logging()
    configure_logging()
    for name in ("chatbot.api", "chatbot.auth", "chatbot.history", "chatbot.db", "igwa.voice",
                 "backend.transcription.routes", "google_genai.models", "rag", "asyncio", "uvicorn.error"):
        emit(name, "event %s", ("ok",))
    emit("uvicorn.access", '%s - "%s %s HTTP/%s" %d', ("client", "GET", "/python/health", "1.1", 200))
"""
    result = subprocess.run([sys.executable, "-c", code, config], cwd=Path(__file__).resolve().parents[1],
                            check=True, capture_output=True, text=True, timeout=30)
    prefix = "21-12-2026 17:30:45.125 IST INFO "
    assert result.stdout.splitlines() == [prefix + 'uvicorn.access: client - "GET /python/health HTTP/1.1" 200 OK'] * 2
    lines = result.stderr.splitlines()
    assert len(lines) == (20 if config == "default" else 22)
    assert all(line.startswith(prefix) and lines.count(line) == 2 for line in lines)
