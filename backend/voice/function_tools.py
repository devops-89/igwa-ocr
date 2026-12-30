from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from zoneinfo import ZoneInfo

from backend.voice.session_manager import VoiceSession

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Case(Arguments):
    case_id: Identifier


class Document(Arguments):
    document_id: Identifier


class Progress(Case):
    progress_text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]


class Pagination(Arguments):
    page: int = Field(1, ge=1, le=1000)
    limit: int = Field(10, ge=1, le=25)


async def get_current_time(session: VoiceSession) -> dict:
    zone = ZoneInfo("Asia/Kolkata")
    return {"ok": True, "datetime": datetime.now(zone).isoformat(), "timezone": zone.key}


def cases(session: VoiceSession) -> list[dict]:
    items = [{"case_id": f"DEMO-{n:03}", "status": "demo open"} for n in range(1, 24)]
    if session.case_id:
        items.insert(0, {"case_id": session.case_id, "status": "demo diary generated", "progress_count": len(session.progress)})
    return items


async def get_case_status(session: VoiceSession, case_id: str) -> dict:
    case = next((item for item in cases(session) if item["case_id"] == case_id), None)
    return {"ok": bool(case), "demo": True, "case": case, "code": None if case else "CASE_NOT_FOUND"}


async def request_fir_upload(session: VoiceSession) -> dict:
    return {"ok": True, "demo": True, "upload_required": not session.document_id, "document_id": session.document_id}


async def generate_case_diary(session: VoiceSession, document_id: str) -> dict:
    if session.workflow == "DIARY_GENERATED":
        return failure("DIARY_EXISTS")
    if session.workflow != "FIR_UPLOADED" or document_id != session.document_id:
        return failure("FIR_REQUIRED")
    session.case_id = f"demo-case-{session.session_id[:8]}"
    session.workflow = "DIARY_GENERATED"
    return {"ok": True, "demo": True, "case_id": session.case_id, "document_id": document_id}


async def add_case_progress(session: VoiceSession, case_id: str, progress_text: str) -> dict:
    if session.workflow != "DIARY_GENERATED" or case_id != session.case_id:
        return failure("DIARY_REQUIRED")
    if len(session.progress) >= 100:
        return failure("PROGRESS_LIMIT")
    session.progress.append(progress_text)
    return {"ok": True, "demo": True, "case_id": case_id, "progress_count": len(session.progress)}


async def get_cases(session: VoiceSession, page: int = 1, limit: int = 10) -> dict:
    items = cases(session)
    start = (page - 1) * limit
    return {"ok": True, "demo": True, "cases": items[start:start+limit], "page": page, "limit": limit, "total": len(items)}


def failure(code: str, **details) -> dict:
    # Callers may attach only bounded, sanitized classification fields.
    allowed = {"status", "category"}
    return {"ok": False, "code": code, **{key: value for key, value in details.items() if key in allowed}}


REGISTRY = {
    "get_current_time": (Arguments, get_current_time, "Return the time in Asia/Kolkata."),
    "get_case_status": (Case, get_case_status, "Find a demo case by ID."),
    "request_fir_upload": (Arguments, request_fir_upload, "Check if a simulated FIR upload is needed."),
    "generate_case_diary": (Document, generate_case_diary, "Prepare demo diary generation for browser confirmation."),
    "add_case_progress": (Progress, add_case_progress, "Prepare the user's exact progress for browser confirmation."),
    "get_cases": (Pagination, get_cases, "List paginated demo cases."),
}

MUTATIONS = {"generate_case_diary", "add_case_progress"}
