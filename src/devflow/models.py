from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class StageStatus(str, Enum):
    PENDING = "PENDING"
    DEVELOPING = "DEVELOPING"
    REVIEWING = "REVIEWING"
    REMEDIATING = "REMEDIATING"
    PASSED = "PASSED"
    CONDITIONAL_PASSED = "CONDITIONAL_PASSED"
    FINAL_REVIEW = "FINAL_REVIEW"
    READY_FOR_RELEASE = "READY_FOR_RELEASE"
    PAUSED = "PAUSED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"


class StageStep(str, Enum):
    WAITING_DEPENDENCY = "WAITING_DEPENDENCY"
    QUEUED = "QUEUED"
    DISPATCH_INTENT = "DISPATCH_INTENT"
    DISPATCHED = "DISPATCHED"
    CANDIDATE_CREATED = "CANDIDATE_CREATED"
    REVIEW_DISPATCHED = "REVIEW_DISPATCHED"
    RESULT_PERSISTED = "RESULT_PERSISTED"
    VERDICT_COMMITTED = "VERDICT_COMMITTED"
    REMEDIATION_QUEUED = "REMEDIATION_QUEUED"
    REMEDIATION_EXHAUSTED = "REMEDIATION_EXHAUSTED"
    EVIDENCE_GAP = "EVIDENCE_GAP"
    WAITING_QUOTA = "WAITING_QUOTA"
    ANOMALY_PAUSED = "ANOMALY_PAUSED"
    USER_PAUSED = "USER_PAUSED"
    USER_STOPPED = "USER_STOPPED"
    AWAITING_FINAL_REVIEW = "AWAITING_FINAL_REVIEW"
    READY_FOR_RELEASE = "READY_FOR_RELEASE"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"


class RunStatus(str, Enum):
    STARTING = "starting"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    BLOCKED_BEFORE_CALL = "blocked_before_call"
    UNKNOWN = "unknown"


ACTIVE_RUN_STATUSES = (RunStatus.STARTING.value, RunStatus.RUNNING.value, RunStatus.UNKNOWN.value)
VALID_TERMINAL_EVENTS = frozenset({"turn.completed", "result.SUCCESS"})


class RunRole(str, Enum):
    PLANNER = "planner"
    DEVELOPER = "developer"
    REVIEWER = "reviewer"
    SECRETARY = "secretary"


READONLY_ROLES = frozenset({RunRole.REVIEWER.value, RunRole.SECRETARY.value})


class DispatchKind(str, Enum):
    START = "start"
    RETRY = "retry"
    RESUME = "resume"


class QuotaRecoveryPolicy(str, Enum):
    AUTO = "auto"
    MANUAL = "manual"


class PauseSource(str, Enum):
    NONE = ""
    QUOTA = "quota"
    BILLING = "billing"
    USER = "user"
    ANOMALY = "anomaly"
    REMEDIATION_LIMIT = "remediation_limit"
    EVIDENCE_GAP = "evidence_gap"
    AUTH = "auth"


class ErrorCategory(str, Enum):
    NONE = ""
    BILLING_SOURCE_UNKNOWN = "BILLING_SOURCE_UNKNOWN"
    OVERAGE_PAYMENT_REQUIRED = "OVERAGE_PAYMENT_REQUIRED"
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    QUOTA_UNKNOWN = "QUOTA_UNKNOWN"
    AUTH_FAILED = "AUTH_FAILED"
    UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
    UNSUPPORTED_MODEL = "UNSUPPORTED_MODEL"
    INVALID_JSON = "INVALID_JSON"
    SCHEMA_VIOLATION = "SCHEMA_VIOLATION"
    INVALID_ENVELOPE = "INVALID_ENVELOPE"
    MISSING_TERMINAL_EVENT = "MISSING_TERMINAL_EVENT"
    REQUIRED_STEP_DENIED = "REQUIRED_STEP_DENIED"
    CANDIDATE_MISMATCH = "CANDIDATE_MISMATCH"
    TIMEOUT = "timeout"
    WORKSPACE_CONFLICT = "WORKSPACE_CONFLICT"
    CANCEL_FAILED = "CANCEL_FAILED"
    PROCESS_CRASH = "PROCESS_CRASH"


class IssueSeverity(str, Enum):
    S0 = "S0"
    S1 = "S1"
    S2 = "S2"


class IssueStatus(str, Enum):
    OPEN = "open"
    REVERIFIED_CLOSED = "reverified_closed"
    REOPENED = "reopened"
    ACCEPTED_RISK = "accepted_risk"


@dataclass(frozen=True)
class RoleConfig:
    role: str
    provider: str
    model: str
    reasoning_effort: str = "medium"
    readonly: bool = False
    timeout_seconds: int = 300
    max_retries: int = 1
    enabled: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.role in READONLY_ROLES and not self.readonly:
            object.__setattr__(self, "readonly", True)

    def to_snapshot_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "provider": self.provider,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "readonly": self.readonly,
            "timeout_seconds": self.timeout_seconds,
            "max_retries": self.max_retries,
            "enabled": self.enabled,
            "extra": dict(self.extra),
        }


@dataclass(frozen=True)
class AvailabilityResult:
    installed: str  # "yes" | "no" | "unknown"
    version: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class AuthCheckResult:
    auth_status: str  # "authenticated" | "unauthenticated" | "unknown"
    billing_source: str  # "subscription" | "api_key" | "overage" | "unknown"
    overage_risk: bool | None  # False means confirmed zero extra cost
    quota_status: str  # "available" | "exhausted" | "unknown"
    reason: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    resets_at: str | None = None


@dataclass(frozen=True)
class AdapterCapabilities:
    supported_models: tuple[str, ...]
    reasoning_efforts: tuple[str, ...]
    structured_output: bool
    terminal_event: bool
    session_resume: bool
    cancel: bool
    readonly_enforcement: bool
    evidence: str = ""
    model_reasoning_efforts: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class RunRequest:
    run_id: str
    project_id: str
    plan_version: int
    stage_id: str
    role_config: RoleConfig
    authorized_workspace: str
    prompt: str
    schema_version: int
    dispatch_kind: DispatchKind = DispatchKind.START
    candidate_commit: str | None = None
    base_commit: str | None = None
    review_round: int = 1
    required_tests: tuple[str, ...] = ()
    locked_acceptance_ids: tuple[str, ...] = ()
    resume_session_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunHandle:
    run_id: str
    provider: str
    session_id: str | None = None
    pid: int | None = None
    started_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class AgentEvent:
    event_seq: int
    event_type: str  # started | progress | tool_result | tool_denied | completed | failed | cancelled
    payload: dict[str, Any]
    required_step: bool = False
    denied: bool = False
    dedupe_key: str | None = None
    timestamp: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class CancelResult:
    cancel_requested: bool
    terminated: bool
    reason: str = ""


@dataclass(frozen=True)
class AgentResult:
    run_id: str
    exit_code: int
    terminal_event: str | None  # "turn.completed" | "result.SUCCESS" | None
    structured_output: dict[str, Any] | None
    raw_output: str | None
    session_id: str | None
    error_category: ErrorCategory = ErrorCategory.NONE
    error_message: str = ""
    usage: dict[str, Any] | None = None
    produced_commit: str | None = None
    changed_files: tuple[str, ...] = ()
    tests_run: dict[str, str] = field(default_factory=dict)
    required_step_denied: bool = False
    envelope_error: str | None = None
