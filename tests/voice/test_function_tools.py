import asyncio

from backend.voice.function_tools import REGISTRY
from backend.voice.session_manager import VoiceSession
from backend.voice.tool_executor import ToolExecutor


def test_tools_validate_confirm_and_deduplicate():
    async def run():
        session = VoiceSession("auto")
        executor = ToolExecutor(session, True)
        assert (await executor.execute("1", "unknown", {}))["code"] == "UNKNOWN_FUNCTION"
        assert (await executor.execute("2", "get_cases", {"page": "2"}))["code"] == "INVALID_ARGUMENTS"
        assert (await executor.execute("3", "generate_case_diary", {"document_id": "demo"}))["code"] == "FIR_REQUIRED"
        assert (await executor.execute("4", "add_case_progress", {"case_id": "a", "progress_text": "b"}))["code"] == "DIARY_REQUIRED"
        assert (await executor.execute("5", "get_current_time", {}))["timezone"] == "Asia/Kolkata"
        session.simulate_upload()
        args = {"document_id": session.document_id}
        prepared = await executor.execute("6", "generate_case_diary", args)
        assert prepared["code"] == "CONFIRMATION_REQUIRED"
        assert session.workflow == "FIR_UPLOADED"
        token = session.pending["confirmation_id"]
        assert (await executor.execute("6", "generate_case_diary", args)) == prepared
        assert session.pending["confirmation_id"] == token
        assert (await executor.confirm("wrong", True))[1]["code"] == "CONFIRMATION_INVALID"
        assert (await executor.confirm(token, True))[1]["ok"]
        assert (await executor.confirm(token, True))[1]["code"] == "CONFIRMATION_INVALID"
        assert (await executor.execute("7", "generate_case_diary", args))["code"] == "DIARY_EXISTS"
        progress = {"case_id": session.case_id, "progress_text": "Demo progress"}
        assert (await executor.execute("8", "add_case_progress", progress))["code"] == "CONFIRMATION_REQUIRED"
        assert (await executor.confirm(session.pending["confirmation_id"], False))[1]["code"] == "CONFIRMATION_CANCELLED"
        assert not session.progress
        await executor.execute("9", "add_case_progress", progress)
        assert (await executor.confirm(session.pending["confirmation_id"], True))[1]["ok"]
        assert session.progress == ["Demo progress"]
        other = ToolExecutor(VoiceSession("auto"), True)
        assert (await other.execute("1", "get_case_status", {"case_id": session.case_id}))["code"] == "CASE_NOT_FOUND"

    asyncio.run(run())


def test_tool_timeout(monkeypatch):
    async def slow(session):
        await asyncio.sleep(1)

    model, _, description = REGISTRY["get_current_time"]
    monkeypatch.setitem(REGISTRY, "get_current_time", (model, slow, description))
    executor = ToolExecutor(VoiceSession("auto"), True, timeout=.01)
    result = asyncio.run(executor.execute("1", "get_current_time", {}))
    assert result["code"] == "TOOL_TIMEOUT"
