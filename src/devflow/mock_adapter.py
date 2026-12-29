from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from devflow.adapter import AgentAdapter
from devflow.models import (
    AdapterCapabilities,
    AgentEvent,
    AgentResult,
    AuthCheckResult,
    AvailabilityResult,
    CancelResult,
    ErrorCategory,
    RoleConfig,
    RunHandle,
    RunRequest,
)


@dataclass
class MockScriptStep:
    """Scripted outcome for one MockAdapter start/resume call."""

    events: list[AgentEvent] = field(default_factory=list)
    result: AgentResult | None = None
    result_factory: Callable[[RunRequest, RunHandle], AgentResult] | None = None
    delay_seconds: float = 0.0
    on_start: Callable[[RunRequest, RunHandle], None] | None = None
    on_finish: Callable[[RunRequest, RunHandle], None] | None = None
    cancel_confirmed: bool = True
    cancel_reason: str = "terminated_cleanly"


class MockAdapter(AgentAdapter):
    """Deterministic mock adapter for P1 testing and headless demos.

    Tracks exact model invocation count (`model_call_count`) so billing/quota
    guard tests can assert zero calls when auth, billing, or quota checks fail.
    """

    def __init__(
        self,
        provider: str = "mock-codex",
        *,
        availability: AvailabilityResult | None = None,
        auth: AuthCheckResult | None = None,
        capabilities: AdapterCapabilities | None = None,
    ) -> None:
        self.provider = provider
        self.availability = availability or AvailabilityResult(installed="yes", version="mock-1.0.0")
        self.auth = auth or AuthCheckResult(
            auth_status="authenticated",
            billing_source="subscription",
            overage_risk=False,
            quota_status="available",
            reason="mock subscription active, zero overage",
            evidence={"source": "mock_check"},
        )
        self.capabilities = capabilities or AdapterCapabilities(
            supported_models=("mock-dev", "mock-review", "gpt-6.3-astra", "gemini-4-neon-high"),
            reasoning_efforts=("low", "medium", "high", "max"),
            structured_output=True,
            terminal_event=True,
            session_resume=True,
            cancel=True,
            readonly_enforcement=True,
            evidence="mock_capabilities",
        )
        self._lock = threading.Lock()
        self._scripts: deque[MockScriptStep] = deque()
        self._script_by_key: dict[tuple[str, str, str], deque[MockScriptStep]] = {}
        self._active_steps: dict[str, tuple[RunRequest, MockScriptStep]] = {}
        self._handles: dict[str, RunHandle] = {}
        self.model_call_count = 0
        self.calls: list[dict[str, Any]] = []
        self.cancelled_run_ids: list[str] = []

    def push_script(self, step: MockScriptStep) -> None:
        with self._lock:
            self._scripts.append(step)

    def push_keyed_script(self, project_id: str, stage_id: str, role: str, step: MockScriptStep) -> None:
        key = (project_id, stage_id, role)
        with self._lock:
            self._script_by_key.setdefault(key, deque()).append(step)

    def reset_call_count(self) -> None:
        with self._lock:
            self.model_call_count = 0
            self.calls.clear()

    def check_available(self) -> AvailabilityResult:
        return self.availability

    def check_auth(self, role_config: RoleConfig) -> AuthCheckResult:
        return self.auth

    def get_capabilities(self) -> AdapterCapabilities:
        return self.capabilities

    def _next_step(self, request: RunRequest) -> MockScriptStep:
        key = (request.project_id, request.stage_id, request.role_config.role)
        with self._lock:
            q = self._script_by_key.get(key)
            if q:
                return q.popleft()
            if self._scripts:
                return self._scripts.popleft()
        raise RuntimeError(f"MockAdapter({self.provider}) has no scripted step for {key}")

    def _launch(self, request: RunRequest, session_id: str | None) -> RunHandle:
        step = self._next_step(request)
        sid = session_id or f"mock-sess-{uuid.uuid4().hex[:8]}"
        handle = RunHandle(
            run_id=request.run_id,
            provider=self.provider,
            session_id=sid,
            pid=90000 + self.model_call_count,
        )
        with self._lock:
            self.model_call_count += 1
            self.calls.append(
                {
                    "run_id": request.run_id,
                    "project_id": request.project_id,
                    "stage_id": request.stage_id,
                    "role": request.role_config.role,
                    "dispatch_kind": request.dispatch_kind.value,
                    "session_id": sid,
                    "model": request.role_config.model,
                }
            )
            self._active_steps[handle.run_id] = (request, step)
            self._handles[handle.run_id] = handle
        if step.on_start is not None:
            step.on_start(request, handle)
        return handle

    def start(self, request: RunRequest) -> RunHandle:
        return self._launch(request, None)

    def resume(self, request: RunRequest, session_id: str) -> RunHandle:
        if not self.capabilities.session_resume:
            raise RuntimeError(f"{self.provider} does not support session_resume")
        return self._launch(request, session_id)

    def stream_events(self, handle: RunHandle) -> Iterator[AgentEvent]:
        with self._lock:
            entry = self._active_steps.get(handle.run_id)
        if not entry:
            return
        _, step = entry
        if step.delay_seconds > 0:
            time.sleep(step.delay_seconds)
        for ev in step.events:
            yield ev

    def cancel(self, handle: RunHandle) -> CancelResult:
        with self._lock:
            self.cancelled_run_ids.append(handle.run_id)
            entry = self._active_steps.get(handle.run_id)
        if entry is None:
            return CancelResult(cancel_requested=True, terminated=True, reason="not_running")
        _, step = entry
        return CancelResult(
            cancel_requested=True,
            terminated=step.cancel_confirmed,
            reason=step.cancel_reason,
        )

    def collect_result(self, handle: RunHandle) -> AgentResult:
        with self._lock:
            entry = self._active_steps.pop(handle.run_id, None)
        if not entry:
            return AgentResult(
                run_id=handle.run_id,
                exit_code=1,
                terminal_event=None,
                structured_output=None,
                raw_output=None,
                session_id=handle.session_id,
                error_category=ErrorCategory.PROCESS_CRASH,
                error_message="Missing active mock step",
            )
        request, step = entry
        try:
            if step.result_factory is not None:
                return step.result_factory(request, handle)
            if step.result is not None:
                return step.result
            return AgentResult(
                run_id=handle.run_id,
                exit_code=1,
                terminal_event=None,
                structured_output=None,
                raw_output=None,
                session_id=handle.session_id,
                error_category=ErrorCategory.PROCESS_CRASH,
                error_message="No result configured on MockScriptStep",
            )
        finally:
            if step.on_finish is not None:
                step.on_finish(request, handle)


def make_dev_step(
    *,
    stage_id: str,
    base_commit: str,
    candidate_commit: str,
    changed_files: list[str],
    tests_run: dict[str, str] | None = None,
    summary: str = "Implemented stage changes",
    delay_seconds: float = 0.0,
    duplicate_event: bool = False,
    required_step_denied: bool = False,
    on_start: Callable[[RunRequest, RunHandle], None] | None = None,
    on_finish: Callable[[RunRequest, RunHandle], None] | None = None,
) -> MockScriptStep:
    tests = tests_run if tests_run is not None else {"unit-1": "passed"}
    events = [
        AgentEvent(1, "started", {"stage_id": stage_id}, dedupe_key=f"{stage_id}:{candidate_commit}:start"),
        AgentEvent(
            2,
            "tool_result",
            {"tool": "edit_file", "files": changed_files},
            required_step=True,
            denied=required_step_denied,
            dedupe_key=f"{stage_id}:{candidate_commit}:edit",
        ),
    ]
    if duplicate_event:
        events.append(
            AgentEvent(
                3,
                "tool_result",
                {"tool": "edit_file", "files": changed_files},
                required_step=True,
                denied=required_step_denied,
                dedupe_key=f"{stage_id}:{candidate_commit}:edit",
            )
        )
    events.append(
        AgentEvent(
            len(events) + 1,
            "completed",
            {"status": "SUCCESS"},
            dedupe_key=f"{stage_id}:{candidate_commit}:done",
        )
    )
    payload = {
        "schema_version": 1,
        "stage_id": stage_id,
        "base_commit": base_commit,
        "candidate_commit": candidate_commit,
        "summary": summary,
        "changed_files": changed_files,
        "tests_run": tests,
        "status": "completed",
    }

    def _build(req: RunRequest, handle: RunHandle) -> AgentResult:
        return AgentResult(
            run_id=req.run_id,
            exit_code=0,
            terminal_event="result.SUCCESS",
            structured_output=payload,
            raw_output=None,
            session_id=handle.session_id,
            usage={"input_tokens": 1200, "output_tokens": 350},
            produced_commit=candidate_commit,
            changed_files=tuple(changed_files),
            tests_run=tests,
            required_step_denied=required_step_denied,
        )

    return MockScriptStep(
        events=events,
        result_factory=_build,
        delay_seconds=delay_seconds,
        on_start=on_start,
        on_finish=on_finish,
    )


def make_review_step(
    *,
    payload: dict[str, Any] | None = None,
    raw_output: str | None = None,
    terminal_event: str | None = "turn.completed",
    exit_code: int = 0,
    error_category: ErrorCategory = ErrorCategory.NONE,
    error_message: str = "",
    required_step_denied: bool = False,
    envelope_error: str | None = None,
    delay_seconds: float = 0.0,
    duplicate_event: bool = False,
    on_start: Callable[[RunRequest, RunHandle], None] | None = None,
    on_finish: Callable[[RunRequest, RunHandle], None] | None = None,
) -> MockScriptStep:
    run_tag = str(payload.get("review_round", "x")) if isinstance(payload, dict) else "raw"
    commit_tag = str(payload.get("candidate_commit", "none"))[:8] if isinstance(payload, dict) else "none"
    events = [
        AgentEvent(1, "started", {"review_round": run_tag}, dedupe_key=f"rev:{commit_tag}:{run_tag}:start"),
        AgentEvent(
            2,
            "tool_result",
            {"tool": "read_diff"},
            required_step=True,
            denied=required_step_denied,
            dedupe_key=f"rev:{commit_tag}:{run_tag}:read",
        ),
    ]
    if duplicate_event:
        events.append(
            AgentEvent(
                3,
                "tool_result",
                {"tool": "read_diff"},
                required_step=True,
                denied=required_step_denied,
                dedupe_key=f"rev:{commit_tag}:{run_tag}:read",
            )
        )
    if terminal_event:
        events.append(
            AgentEvent(
                len(events) + 1,
                "completed",
                {"terminal": terminal_event},
                dedupe_key=f"rev:{commit_tag}:{run_tag}:done",
            )
        )

    def _build(req: RunRequest, handle: RunHandle) -> AgentResult:
        return AgentResult(
            run_id=req.run_id,
            exit_code=exit_code,
            terminal_event=terminal_event,
            structured_output=payload,
            raw_output=raw_output,
            session_id=handle.session_id,
            error_category=error_category,
            error_message=error_message,
            usage={"input_tokens": 900, "output_tokens": 180},
            required_step_denied=required_step_denied,
            envelope_error=envelope_error,
        )

    return MockScriptStep(
        events=events,
        result_factory=_build,
        delay_seconds=delay_seconds,
        on_start=on_start,
        on_finish=on_finish,
    )
