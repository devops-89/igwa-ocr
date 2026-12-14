"""Gemini input deltas through the native socket, Mongo writer and history API."""

import asyncio
import json
import re

from google.genai import types
import pytest

from backend.voice.gemini_live import GeminiLiveService
from backend.voice.settings import Settings
from backend.voice.speech_script import speech_text
from tests.test_chat_history import hc, mongo, users
from tests.voice.test_voice_routes import FakeLive, LIVE, receive_until, voice


@pytest.mark.parametrize(("language", "codes"), [
    ("hi", ["hi-IN", "en-IN"]), ("hinglish", ["hi-IN", "en-IN"]),
    ("en", ["en-IN", "hi-IN"]), ("auto", None),
])
def test_input_language_hints_only(language, codes):
    config = GeminiLiveService(Settings()).configuration(language, None)
    assert config.input_audio_transcription.language_codes == codes
    assert config.output_audio_transcription.language_codes is None


@pytest.mark.parametrize(("language", "chunks", "finished", "expected"), [
    ("hi", ["Mu", "jhe ek case study banani hai. Is ", "chiz mein kya aap meri help kar sakte ho?"], True,
     "मुझे एक case study बनानी है। इस चीज़ में क्या आप मेरी help कर सकते हो?"),
    ("hi", ["Mere ", "paas ek FIR hai jise upload kar", "ke main banana chahta hoon."], False,
     "मेरे पास एक FIR है जिसे अपलोड करके मैं बनाना चाहता हूँ।"),
    ("hi", ["Hello IGWA", ", what is the main reason for this delay?"], True,
     "Hello IGWA, what is the main reason for this delay?"),
    ("en", ["Please upload ", "the FIR and add progress to my case diary."], True,
     "Please upload the FIR and add progress to my case diary."),
    ("auto", ["मुझे FIR ", "ka status batao"], False, "मुझे FIR का status बताओ"),
])
def test_spoken_script_on_socket_and_in_history(voice, mongo, monkeypatch, language, chunks, finished, expected):
    async def receive(self, connection):
        assert await self.audio.get() == bytes(640)
        for i, chunk in enumerate(chunks):
            yield types.LiveServerMessage(server_content=types.LiveServerContent(
                input_transcription=types.Transcription(text=chunk, finished=finished and i == len(chunks) - 1),
            ))
        yield types.LiveServerMessage(server_content=types.LiveServerContent(
            output_transcription=types.Transcription(text="Assistant reply.", finished=True),
            model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
                mime_type="audio/pcm;rate=24000", data=b"\0\0",
            ))]), turn_complete=True,
        ))
        await asyncio.Future()

    monkeypatch.setattr(FakeLive, "receive", receive)
    client, _ = voice
    with client.websocket_connect(LIVE, headers=client.alice) as socket:
        socket.send_json({"type": "session.start", "language": language})
        cid = receive_until(socket, "session.started")["conversation_id"]
        socket.send_bytes(bytes(640))
        events = []
        audio = []
        while len([e for e in events if e["type"] == "history.saved"]) < 2:
            frame = socket.receive()
            if frame.get("bytes"):
                audio.append(frame["bytes"])
            else:
                events.append(json.loads(frame["text"]))
        socket.send_json({"type": "session.end"})
    turns = [e for e in events if e["type"] == "transcript.user"]
    assert len(turns) >= 2 and all(not e["is_final"] for e in turns[:-1])
    assert turns[-1]["is_final"] and turns[-1]["text"] == expected
    assert {e["sequence_number"] for e in turns} == {1}
    for event in turns:
        for token in event["text"].split():
            if token.isascii():
                assert token in expected
    assert audio == [b"\0\0"]
    assert [e["text"] for e in events if e["type"] == "transcript.assistant"] == ["Assistant reply."]
    assert [e["role"] for e in events if e["type"] == "history.saved"] == ["user", "assistant"]
    assert mongo.messages.find_one({"source": "voice", "role": "user"})["content"] == expected
    page = client.get(f"/python/chat/conversations/{cid}/messages?format=raw", headers=client.alice)
    assert page.status_code == 200
    assert [m["content"] for m in page.json()["data"]["messages"] if m["role"] == "user"] == [expected]


def test_english_homographs_and_hindi_context():
    english = "Is the banana on the main road? Hello IGWA. FIR 42/2026."
    assert speech_text(english, final=True) == english
    assert speech_text("main ek diary banana chahta hoon.", final=True) == "मैं एक diary बनाना चाहता हूँ।"
    assert speech_text("kripya apne mukadme ke baare mein bataiye", final=True) == "कृपया अपने मुकदमे के बारे में बताइए"
    assert speech_text("maine likhvaaya hai", final=True) == "मैंने लिखवाया है"


def test_every_partial_boundary_preserves_only_english_latin_words():
    for text in (
        "mujhe ek case study banani hai. Is chiz mein kya aap meri help kar sakte ho?",
        "Mere paas ek FIR hai jise upload karke main banana chahta hoon.",
        "main case diary banana chahta hoon",
    ):
        for end in range(1, len(text) + 1):
            partial = speech_text(text[:end], final=False)
            assert set(re.findall("[a-zA-Z]+", partial)) <= {"case", "study", "help", "FIR", "upload", "diary"}
