from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator

from devflow.models import (
    AdapterCapabilities,
    AgentEvent,
    AgentResult,
    AuthCheckResult,
    AvailabilityResult,
    CancelResult,
    RoleConfig,
    RunHandle,
    RunRequest,
)


class AgentAdapter(ABC):
    """Unified adapter contract matching DevFlow V1.0 Plan Section 2.1."""

    provider: str

    @abstractmethod
    def check_available(self) -> AvailabilityResult:
        """Return installation state, version, and reason ('unknown' if uncertain)."""

    @abstractmethod
    def check_auth(self, role_config: RoleConfig) -> AuthCheckResult:
        """Return auth, billing source, overage risk, and quota status without reading credentials."""

    @abstractmethod
    def get_capabilities(self) -> AdapterCapabilities:
        """Declare supported models, efforts, structured output, resume, cancel, and permissions."""

    @abstractmethod
    def start(self, request: RunRequest) -> RunHandle:
        """Start a new task bound to run_id, role snapshot, workspace, and contract."""

    @abstractmethod
    def resume(self, request: RunRequest, session_id: str) -> RunHandle:
        """Resume an existing session after re-checking role, auth, billing, and permissions."""

    @abstractmethod
    def stream_events(self, handle: RunHandle) -> Iterator[AgentEvent]:
        """Yield normalized ordered events."""

    @abstractmethod
    def cancel(self, handle: RunHandle) -> CancelResult:
        """Request process-tree termination and return confirmation status."""

    @abstractmethod
    def collect_result(self, handle: RunHandle) -> AgentResult:
        """Collect exit status, terminal signal, structured output, session ID, and usage."""
