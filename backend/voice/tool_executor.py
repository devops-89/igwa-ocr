import asyncio
import logging
import hashlib
from time import monotonic
from uuid import uuid4

from pydantic import ValidationError

from backend.voice import api_client
from backend.voice.function_tools import MUTATIONS, REGISTRY, failure
from backend.voice.session_manager import VoiceSession
from backend.voice.logger import log
from backend.voice.real_tools import READ_TOOLS, WRITE_TOOLS
from backend.voice.workflow import WORKFLOW_TOOLS, WRITES
from backend.service import APIError


class ToolExecutor:
    def __init__(self, session: VoiceSession, enabled: bool, timeout: float = 4, *, real=None, functions=True, validate_writes=False, request_id=None, workflow=None):
        self.session = session
        self.enabled = enabled
        self.timeout = timeout
        self.real = real
        self.workflow = workflow
        self.functions = functions
        self.validate_writes = validate_writes
        self.request_id = request_id
        self.results: dict[str, dict] = {}
        self.workflow_calls: set[str] = set()

    async def execute(self, call_id, name, args):
        start = monotonic()
        # Provider identifiers may contain arbitrary strings. Log a stable fingerprint.
        safe_id = hashlib.sha256((call_id or "").encode()).hexdigest()[:16]
        tool = name if name in REGISTRY or name in READ_TOOLS or name in WRITE_TOOLS or name in WORKFLOW_TOOLS else "unknown"
        context = api_client.tool_context.set((self.session.session_id, self.request_id, tool, safe_id))
        result = failure("TOOL_CANCELLED")
        try:
            result = await self._execute(call_id, name, args)
            return result
        finally:
            api_client.tool_context.reset(context)
            log("tool_completed", self.session.session_id, request_id=self.request_id,
                tool=tool, call_id=safe_id, success=result["ok"], result=result.get("code") or "OK",
                duration_ms=round((monotonic() - start) * 1000))

    async def _execute(self, call_id: str | None, name: str, args: dict) -> dict:
        if not self.functions:
            return failure("UNKNOWN_FUNCTION")
        if self.workflow is not None and name in WORKFLOW_TOOLS:
            if not call_id or len(call_id) > 160:
                return failure("INVALID_CALL_ID")
            try:
                parsed = WORKFLOW_TOOLS[name][0].model_validate(args).model_dump()
            except ValidationError:
                return failure("INVALID_ARGUMENTS")
            if name in WRITES:
                if call_id in self.workflow_calls:
                    return failure("DUPLICATE_TOOL_CALL")
                if len(self.workflow_calls) >= 512:
                    return failure("TOOL_LIMIT")
                self.workflow_calls.add(call_id)
            return await self.read(name, parsed, handler=self.workflow)
        if not self.enabled and name in WRITE_TOOLS:
            return await self.validate_write(name, args)
        production_read = self.real is not None and name in READ_TOOLS
        if not production_read and (name not in REGISTRY or (not self.enabled and name != "get_current_time")):
            return failure("UNKNOWN_FUNCTION")
        if not call_id or len(call_id) > 160:
            return failure("INVALID_CALL_ID")
        if not production_read and call_id in self.results:
            return self.results[call_id]
        if len(self.results) >= 512:
            return failure("TOOL_LIMIT")
        try:
            schema = READ_TOOLS[name][0] if production_read else REGISTRY[name][0]
            parsed = schema.model_validate(args).model_dump()
        except ValidationError:
            result = failure("INVALID_ARGUMENTS")
        else:
            if production_read:
                return await self.read(name, parsed)
            result = await self.prepare(name, parsed) if name in MUTATIONS else await self.run(name, parsed)
        if not production_read:
            self.results[call_id] = result
        return result

    async def read(self, name, args, *, handler=None):
        try:
            async with asyncio.timeout(self.timeout):
                return await (handler or self.real).execute(name, args)
        except APIError as exc:
            return failure(exc.detail["code"].upper(), status=exc.status_code,
                           category=_error_category(exc.status_code, exc.detail["code"]))
        except TimeoutError:
            return failure("SERVICE_CONNECTIVITY_FAILURE", category="service_connectivity_failure")
        except Exception as exc:
            log("tool_failed", self.session.session_id, level=logging.ERROR, error_type=type(exc).__name__)
            return failure("TOOL_FAILED")

    async def validate_write(self, name, args):
        if not self.validate_writes:
            return failure("WRITE_DISABLED")
        try:
            WRITE_TOOLS[name].model_validate(args)
        except ValidationError:
            return failure("INVALID_ARGUMENTS")
        return failure("WRITE_NOT_IMPLEMENTED")

    async def prepare(self, name: str, args: dict) -> dict:
        session = self.session
        if name == "generate_case_diary":
            if session.workflow == "DIARY_GENERATED":
                return failure("DIARY_EXISTS")
            if session.workflow != "FIR_UPLOADED" or args["document_id"] != session.document_id:
                return failure("FIR_REQUIRED")
        if name == "add_case_progress" and (session.workflow != "DIARY_GENERATED" or args["case_id"] != session.case_id):
            return failure("DIARY_REQUIRED")
        session.pending = {"confirmation_id": str(uuid4()), "operation": name, "arguments": args,
                           "expires": monotonic() + 90}
        return failure("CONFIRMATION_REQUIRED")

    async def confirm(self, confirmation_id: str, approved: bool) -> tuple[str | None, dict]:
        pending = self.session.pending
        if not pending or pending["confirmation_id"] != confirmation_id:
            return None, failure("CONFIRMATION_INVALID")
        self.session.pending = None
        name = pending["operation"]
        if monotonic() > pending["expires"]:
            return name, failure("CONFIRMATION_EXPIRED")
        if not approved:
            return name, failure("CONFIRMATION_CANCELLED")
        return name, await self.run(name, pending["arguments"])

    async def run(self, name: str, args: dict) -> dict:
        try:
            return await asyncio.wait_for(REGISTRY[name][1](self.session, **args), self.timeout)
        except TimeoutError:
            return failure("TOOL_TIMEOUT")
        except APIError as exc:
            return failure(exc.detail["code"].upper(), status=exc.status_code,
                           category=_error_category(exc.status_code, exc.detail["code"]))
        except Exception as exc:
            log("tool_failed", self.session.session_id, level=logging.ERROR, error_type=type(exc).__name__)
            return failure("TOOL_FAILED")


def _error_category(status, code):
    if code == "tenant_disabled":
        return "tenant_disabled"
    if status == 401:
        return "token_expired" if code == "token_expired" else "invalid_token"
    if status == 403:
        return "permission_denied"
    if status == 404:
        return "resource_not_found"
    if status == 422:
        return "validation_failed"
    if code == "service_connectivity_failure":
        return "service_connectivity_failure"
    if status and status >= 500:
        return "backend_service_failure"
    return "service_failure"
