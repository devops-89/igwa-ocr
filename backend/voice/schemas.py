from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Start(Control):
    type: Literal["session.start"]
    conversation_id: str | None = None
    request_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")] | None = None
    fir_upload_expected: bool = False
    csrf_token: Annotated[str, Field(max_length=1024)] | None = None
    language: Literal["auto", "en", "hi", "hinglish", "bho", "bn"] = "auto"
    extended_events: bool = False


class Simple(Control):
    type: Literal["microphone.mute", "microphone.unmute", "audio.stream_end",
                  "session.end", "fir.simulate", "fir.upload.request", "conversation_conflict"]


DocumentId = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")]


class OcrAttachment(Control):
    type: Literal["ocr.attach"]
    conversation_id: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{24}$")]
    document_ids: Annotated[list[DocumentId], Field(max_length=5)]


class ImageAttachment(Control):
    mime_type: Literal["image/jpeg"]
    data: Annotated[str, Field(min_length=4, max_length=54616)]


class TextMessage(Control):
    type: Literal["message.send"]
    text: Annotated[str, Field(min_length=1, max_length=3000)]
    text_attachment: Annotated[str, Field(min_length=1, max_length=4000)] | None = None
    image: ImageAttachment | None = None

    @field_validator("text", "text_attachment")
    @classmethod
    def require_visible_text(cls, value):
        if value is not None and (not value.strip() or "\x00" in value):
            raise ValueError("Expected non-empty plain text")
        return value


class Confirmation(Control):
    type: Literal["workflow.confirm", "workflow.cancel"]
    payload: dict[str, object] | None = None
    confirmation_id: Annotated[str, Field(min_length=36, max_length=36)]


class DiaryConfirmation(Confirmation):
    type: Literal["workflow.confirm"]
    payload: dict[str, object]


class UploadCompleted(Control):
    type: Literal["upload_completed"]
    document_id: Annotated[str, Field(pattern=r"^[0-9a-fA-F-]{36}$")]


class UploadFailed(Control):
    type: Literal["upload_failed"]
    reason: Literal["unsupported_file", "upload_error", "cancelled", "conversation_conflict"]

EvidenceRequestId = Annotated[str, Field(pattern=r"^[0-9a-fA-F-]{36}$")]


class EvidenceCompleted(Control):
    type: Literal["evidence.upload.completed"]
    request_id: EvidenceRequestId
    evidence_ids: Annotated[list[Annotated[str, Field(min_length=1, max_length=128)]], Field(min_length=1, max_length=10)]


class EvidenceFailed(Control):
    type: Literal["evidence.upload.failed"]
    request_id: EvidenceRequestId
    reason: Literal["cancelled", "upload_error", "outcome_unknown"]


class ApplicationProvided(Control):
    type: Literal["fir.application.provide"]
    document_id: Annotated[str, Field(pattern=r"^[0-9a-fA-F-]{36}$")]
    text: Annotated[str, Field(min_length=1, max_length=12000)]
    verified: Literal[True]


class Metric(Control):
    type: Literal["metrics.playback", "metrics.interruption"]
    milliseconds: Annotated[float, Field(ge=0, le=10000, allow_inf_nan=False)]


LargeClientEvent = TypeAdapter(Annotated[ApplicationProvided | TextMessage | DiaryConfirmation, Field(discriminator="type")])
ClientEvent = TypeAdapter(Annotated[
    Start | Simple | Confirmation | UploadCompleted | UploadFailed | EvidenceCompleted | EvidenceFailed
    | ApplicationProvided | Metric | OcrAttachment | TextMessage,
    Field(discriminator="type"),
])
