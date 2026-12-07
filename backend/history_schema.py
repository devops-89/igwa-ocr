"""Pydantic models for the conversation / message API."""

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
TITLE_MAX_LENGTH = 120


def clean_title(value: str) -> str:
    value = re.sub(r"\s+", " ", _CONTROL_CHARS.sub(" ", value)).strip()
    if not value:
        raise ValueError("Title must not be blank.")
    if len(value) > TITLE_MAX_LENGTH:
        raise ValueError(f"Title must not exceed {TITLE_MAX_LENGTH} characters.")
    return value


class ConversationRename(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str

    @field_validator("title")
    @classmethod
    def _title(cls, value: str) -> str:
        return clean_title(value)


class ConversationOut(BaseModel):
    conversation_id: str
    title: str
    summary: str | None = None
    message_count: int = 0
    created_at: datetime
    updated_at: datetime
    last_message_at: datetime | None


class ConversationCaseMetadata(BaseModel):
    case_title: str | None = Field(None, description="Title from the associated FIR OCR metadata.")
    complainant_name: str | None = Field(None, description="Complainant name from the associated FIR OCR metadata.")


class ConversationListItem(ConversationOut, ConversationCaseMetadata):
    pass


class ConversationListData(BaseModel):
    conversations: list[ConversationListItem]
    next_cursor: str | None = None
    has_more: bool = False


MessageType = Literal[
    "text", "file_upload", "ocr_result", "case_created", "diary_request", "diary_generated",
    "progress_request", "progress_added", "evidence_upload", "evidence_added", "diary_locked", "paraphrase", "error",
]
MessageSource = Literal["chatbot", "voice", "ocr", "case_diary", "paraphrase", "system"]
MessageRole = Literal["user", "assistant"]
MessageStatus = Literal["pending", "processing", "completed", "failed", "cancelled"]


class TimelineEvent(BaseModel):
    """Internal event supplied by a trusted backend module."""

    model_config = ConfigDict(extra="forbid")
    role: MessageRole
    type: MessageType
    source: Literal["ocr", "case_diary", "system"]
    status: Literal["pending", "completed", "failed"]
    content: str = Field(default="", max_length=100_000)
    data: dict[str, Any] = Field(default_factory=dict)
    references: dict[str, str] = Field(default_factory=dict)


class MessageOut(BaseModel):
    message_id: str
    conversation_id: str
    role: MessageRole
    type: MessageType = "text"
    source: MessageSource = "chatbot"
    data: dict[str, Any] = Field(default_factory=dict)
    references: dict[str, str] = Field(default_factory=dict)
    content: str
    sequence_number: int
    status: MessageStatus
    request_id: str | None = None
    sources: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class MessageListData(BaseModel):
    messages: list[MessageOut]
    next_cursor: str | None = Field(default=None, description="Pass as `cursor` to load older messages.")
    has_more: bool = False


class ConversationEnvelope(BaseModel):
    success: bool = True
    data: ConversationOut


class ConversationListEnvelope(BaseModel):
    success: bool = True
    data: ConversationListData


class MessageListEnvelope(BaseModel):
    success: bool = True
    data: MessageListData


class DeleteEnvelope(BaseModel):
    success: bool = True
    data: dict[str, Any]
