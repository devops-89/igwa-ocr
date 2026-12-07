from pathlib import Path
import shutil
import subprocess

import pytest

from backend.voice.settings import Settings
from backend.voice.routes import Channel
from backend.voice.audio_service import drop_audio, provider_pcm, valid_input
from backend.voice.exceptions import VoiceError


def test_frames():
    settings = Settings()
    assert valid_input(bytes(640), settings)
    assert not valid_input(bytes(641), settings)
    assert not valid_input(bytes(320), settings)
    assert provider_pcm(bytes(4), "audio/pcm;rate=24000;channels=1", 24000) == bytes(4)
    assert provider_pcm(bytes(4), "image/jpeg", 24000) is None
    for mime in ("audio/pcm;rate=16000", "audio/wav", "audio/pcm;channels=2"):
        with pytest.raises(VoiceError, match="format"):
            provider_pcm(bytes(4), mime, 24000)
    with pytest.raises(VoiceError, match="format"):
        provider_pcm(bytes(3), "audio/pcm", 24000)


def test_bounded_queue_and_cleanup():
    queue = Channel(3)
    for item in (b"old", {"type": "state.changed"}, b"new", b"newest"):
        queue.put(item)
    assert list(queue.items) == [{"type": "state.changed"}, b"new", b"newest"]
    drop_audio(queue.items)
    assert list(queue.items) == [{"type": "state.changed"}]


def test_worklet_conversion_and_interruption():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed for the offline AudioWorklet harness")
    script = Path(__file__).with_name("worklets.cjs")
    subprocess.run([node, str(script)], cwd=script.parents[2], check=True, timeout=10)
