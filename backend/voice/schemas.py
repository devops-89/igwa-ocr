from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Start(Control):
    type: Literal["session.start"]
    conversation_id: str | None = None
    request_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")] | None = None
    fir_upload_expected: bool = False
    csrf_token: Annotated[str, Field(max_length=1024)] | None = None
    language: Literal["auto", "en", "hi", "hinglish"] = "auto"


class Simple(Control):
    type: Literal["microphone.mute", "microphone.unmute", "session.end", "fir.simulate", "fir.upload.request"]


class Confirmation(Control):
    type: Literal["workflow.confirm", "workflow.cancel"]
    confirmation_id: Annotated[str, Field(min_length=36, max_length=36)]


class UploadCompleted(Control):
    type: Literal["upload_completed"]
    document_id: Annotated[str, Field(pattern=r"^[0-9a-fA-F-]{36}$")]


class UploadFailed(Control):
    type: Literal["upload_failed"]
    reason: Literal["unsupported_file", "upload_error", "cancelled"]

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


ApplicationEvent = TypeAdapter(ApplicationProvided)
ClientEvent = TypeAdapter(Annotated[
    Start | Simple | Confirmation | UploadCompleted | UploadFailed | EvidenceCompleted | EvidenceFailed | ApplicationProvided | Metric,
    Field(discriminator="type"),
])
