import pytest

from backend.voice.session_manager import SessionManager
from backend.voice.exceptions import VoiceError


def test_session_isolation_capacity_and_cleanup():
    manager = SessionManager(2)
    a = manager.create("en")
    b = manager.create("hi")
    assert a.session_id != b.session_id
    assert a.created_at.utcoffset().total_seconds() == 0
    a.simulate_upload()
    assert b.document_id is None
    first = a.transcript("user", "Hel")
    complete = a.transcript("user", "lo", final=True)
    assert first["sequence_number"] == complete["sequence_number"]
    assert complete["text"] == "Hello"
    assert len(b.messages) == 0
    with pytest.raises(VoiceError, match="in use"):
        manager.create("auto")
    manager.release(a)
    assert a.status == "closed"
    assert list(manager.sessions) == [b.session_id]
