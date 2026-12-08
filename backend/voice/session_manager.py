from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic
from typing import Literal
from uuid import uuid4

from backend.voice.exceptions import VoiceError


@dataclass
class Message:
    role: str
    sequence_number: int
    content: str = ""

    def update(self, fragment: str, final: bool = False, interrupted: bool = False) -> dict:
        self.content = (self.content + fragment)[:12000]
        return {"type": f"transcript.{self.role}", "text": self.content,
                "sequence_number": self.sequence_number, "is_final": final, "interrupted": interrupted}


@dataclass
class VoiceSession:
    language: str
    session_id: str = field(default_factory=lambda: str(uuid4()))
    status: str = "connected"
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    started: float = field(default_factory=monotonic)
    activity: float = field(default_factory=monotonic)
    conversation_id: str | None = None
    case_id: str | None = None
    document_id: str | None = None
    ocr_document_id: str | None = None
    attached_ocr_ids: tuple[str, ...] = ()
    microphone_muted: bool = False
    assistant_speaking: bool = False
    workflow: Literal["NO_FIR", "FIR_UPLOADED", "DIARY_GENERATED"] = "NO_FIR"
    progress: list[str] = field(default_factory=list)
    messages: deque[Message] = field(default_factory=lambda: deque(maxlen=200))
    partials: dict[str, Message] = field(default_factory=dict)
    sequence: int = 0
    pending: dict | None = None

    def transcript(self, role: str, fragment: str, final: bool = False, interrupted: bool = False) -> dict | None:
        message = self.partials.get(role)
        if not message:
            if not fragment:
                return None
            self.sequence += 1
            message = Message(role, self.sequence)
            self.partials[role] = message
            self.messages.append(message)
        if final or interrupted:
            self.partials.pop(role)
        return message.update(fragment, final, interrupted)

    def simulate_upload(self) -> None:
        if self.workflow == "NO_FIR":
            self.document_id = f"demo-fir-{uuid4().hex[:10]}"
            self.workflow = "FIR_UPLOADED"


class SessionManager:
    def __init__(self, capacity: int):
        self.capacity = capacity
        self.sessions: dict[str, VoiceSession] = {}

    def create(self, language: str) -> VoiceSession:
        if len(self.sessions) >= self.capacity:
            raise VoiceError("SESSION_LIMIT", "All voice sessions are in use.", retryable=True)
        session = VoiceSession(language)
        self.sessions[session.session_id] = session
        return session

    def release(self, session: VoiceSession) -> None:
        session.status = "closed"
        self.sessions.pop(session.session_id, None)
