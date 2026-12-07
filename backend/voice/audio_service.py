from collections import deque
import re

from backend.voice.settings import Settings
from backend.voice.exceptions import VoiceError


def valid_input(frame: bytes, settings: Settings) -> bool:
    return len(frame) == settings.input_sample_rate * settings.audio_chunk_ms * 2 // 1000


def provider_pcm(data: bytes, mime: str | None, expected_rate: int) -> bytes | None:
    if not mime or not mime.lower().startswith("audio/"):
        return None
    kind, *parameters = mime.lower().split(";")
    metadata = dict(re.findall(r"(\w+)\s*=\s*(\d+)", ";".join(parameters)))
    if (kind != "audio/pcm" or metadata.get("rate", str(expected_rate)) != str(expected_rate)
            or metadata.get("channels", "1") != "1" or len(data) % 2):
        raise VoiceError("AUDIO_FORMAT", "The provider returned an unsupported audio format.")
    return data


def drop_audio(queue: deque) -> None:
    controls = [item for item in queue if not isinstance(item, bytes)]
    queue.clear()
    queue.extend(controls)
