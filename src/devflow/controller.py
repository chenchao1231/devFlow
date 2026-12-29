from __future__ import annotations

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from devflow.adapter import AgentAdapter
from devflow.config import DevFlowConfig
from devflow.db import Database
from devflow.evidence import EvidenceStore
from devflow.models import (
    ACTIVE_RUN_STATUSES,
    READONLY_ROLES,
    VALID_TERMINAL_EVENTS,
    AgentResult,
    DispatchKind,
    ErrorCategory,
    IssueSeverity,
    IssueStatus,
    PauseSource,
    QuotaRecoveryPolicy,
    RoleConfig,
    RunHandle,
    RunRequest,
    RunRole,
    RunStatus,
    StageStatus,
    StageStep,
    utc_now_iso,
)
from devflow.redaction import redact_text, redact_value
from devflow.schema import (
    DEV_SCHEMA_VERSION,
    REVIEW_SCHEMA_VERSION,
    validate_dev_result,
    validate_review_result,
)
from devflow.workspace import normalize_workspace_key


@dataclass
class DispatchedRun:
    run_id: str
    queue_id: int
    project_id: str
    plan_version: int
    stage_id: str
    role: str
    dispatch_kind: DispatchKind
    role_config: RoleConfig
    workspace_raw: str
    workspace_key: str
    candidate_commit: str | None
    base_commit: str
    review_round: int
    resume_session_id: str | None
    required_tests: tuple[str, ...]
    locked_acceptance_ids: tuple[str, ...]


class DevFlowController:
    """Deterministic P1 scheduler kernel & quality-gate controller."""

    def __init__(
        self,
        config: DevFlowConfig,
        adapters: dict[str, AgentAdapter] | None = None,
        *,
        db: Database | None = None,
        evidence: EvidenceStore | None = None,
    ) -> None:
        self.config = config
        self.db = db or Database(config.db_path)
        self.db.migrate()
        self._init_default_settings()
        self.evidence = evidence or EvidenceStore(self.db, config.evidence_dir)
        self.adapters: dict[str, AgentAdapter] = dict(adapters or {})
        self._role_configs: dict[tuple[str, str], RoleConfig] = {}
        self._active_handles: dict[str, tuple[str, RunHandle]] = {}
        self._lock = threading.RLock()

    def _init_default_settings(self) -> None:
        if self.db.get_setting("max_concurrency") is None:
            self.db.set_setting("max_concurrency", str(self.config.max_concurrency))
        if self.db.get_setting("max_remediation_rounds") is None:
            self.db.set_setting("max_remediation_rounds", str(self.config.max_remediation_rounds))
        if self.db.get_setting("max_no_progress_rounds") is None:
            self.db.set_setting("max_no_progress_rounds", str(self.config.max_no_progress_rounds))

    def close(self) -> None:
        self.db.close()

    def register_adapter(self, adapter: AgentAdapter) -> None:
        self.adapters[adapter.provider] = adapter

    def set_role_config(self, project_id: str, role_config: RoleConfig) -> None:
        self._role_configs[(project_id, role_config.role)] = role_config
        proj_exists = self.db.conn.execute(
            "SELECT 1 FROM projects WHERE project_id = ?", (project_id,)
        ).fetchone()
        if proj_exists:
            with self._lock:
                self.db.conn.execute(
                    """
                    INSERT INTO role_configs (project_id, role, config_json, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(project_id, role) DO UPDATE SET
                        config_json = excluded.config_json,
                        updated_at = excluded.updated_at
                    """,
                    (project_id, role_config.role, json.dumps(role_config.to_snapshot_dict()), utc_now_iso()),
                )

    def _has_role_config(self, project_id: str, role: str) -> bool:
        if (project_id, role) in self._role_configs:
            return True
        row = self.db.conn.execute(
            "SELECT 1 FROM role_configs WHERE project_id = ? AND role = ? LIMIT 1",
            (project_id, role),
        ).fetchone()
        if row is not None:
            return True
        row = self.db.conn.execute(
            "SELECT 1 FROM role_snapshots WHERE project_id = ? AND role = ? LIMIT 1",
            (project_id, role),
        ).fetchone()
        return row is not None

    def get_role_config(self, project_id: str, role: str) -> RoleConfig:
        cfg = self._role_configs.get((project_id, role))
        if cfg is not None:
            return cfg
        row = self.db.conn.execute(
            "SELECT config_json FROM role_configs WHERE project_id = ? AND role = ?",
            (project_id, role),
        ).fetchone()
        if row:
            data = json.loads(row["config_json"])
            return RoleConfig(**data)
        # Fallback: load latest role snapshot from DB if restarted
        row = self.db.conn.execute(
            """
            SELECT config_json FROM role_snapshots
            WHERE project_id = ? AND role = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (project_id, role),
        ).fetchone()
        if row:
            data = json.loads(row["config_json"])
            return RoleConfig(**data)
        raise KeyError(f"No RoleConfig registered for project={project_id}, role={role}")

    def set_max_concurrency(self, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"max_concurrency must be a positive integer, got {value!r}")
        with self._lock:
            self.db.set_setting("max_concurrency", str(value))

    def get_max_concurrency(self) -> int:
        return int(self.db.get_setting("max_concurrency", str(self.config.max_concurrency)) or 1)

    def get_max_remediation_rounds(self) -> int:
        return int(
            self.db.get_setting("max_remediation_rounds", str(self.config.max_remediation_rounds)) or 3
        )

    def get_max_no_progress_rounds(self) -> int:
        return int(
            self.db.get_setting("max_no_progress_rounds", str(self.config.max_no_progress_rounds)) or 2
        )

    # ------------------------------------------------------------------
    # Project / Plan / Stage Registration
    # ------------------------------------------------------------------

    def register_project(
        self,
        *,
        project_id: str,
        name: str,
        workspace_path: str,
        quota_recovery_policy: str | None = None,
    ) -> dict[str, Any]:
        policy = quota_recovery_policy or self.config.default_quota_recovery_policy
        if policy not in {QuotaRecoveryPolicy.AUTO.value, QuotaRecoveryPolicy.MANUAL.value}:
            raise ValueError(f"Invalid quota_recovery_policy: {policy!r}")
        ws_key = normalize_workspace_key(workspace_path)
        now = utc_now_iso()
        with self._lock, self.db.transaction() as conn:
            prev = conn.execute(
                "SELECT workspace_key FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            conn.execute(
                """
                INSERT INTO projects (project_id, name, workspace_raw, workspace_key, quota_recovery_policy, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    name = excluded.name,
                    workspace_raw = excluded.workspace_raw,
                    workspace_key = excluded.workspace_key,
                    quota_recovery_policy = excluded.quota_recovery_policy
                """,
                (project_id, name, workspace_path, ws_key, policy, now),
            )
            if prev is not None and str(prev["workspace_key"]) != ws_key:
                # Invalidate stale queued items bound to the previous workspace path
                conn.execute(
                    """
                    UPDATE queue_items
                    SET status = 'cancelled', updated_at = ?
                    WHERE project_id = ? AND status = 'queued' AND workspace_key != ?
                    """,
                    (now, project_id, ws_key),
                )
        return {
            "project_id": project_id,
            "name": name,
            "workspace_raw": workspace_path,
            "workspace_key": ws_key,
            "quota_recovery_policy": policy,
        }

    def add_stage(
        self,
        *,
        project_id: str,
        stage_id: str,
        title: str,
        base_commit: str,
        depends_on: list[str] | None = None,
        acceptance_ids: list[str] | None = None,
        required_tests: list[str] | None = None,
        plan_version: int = 1,
        source_text: str = "",
    ) -> None:
        now = utc_now_iso()
        with self._lock, self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO plan_versions (project_id, version, source_text, locked, created_at)
                VALUES (?, ?, ?, 1, ?)
                """,
                (project_id, plan_version, source_text or f"Plan v{plan_version}", now),
            )
            conn.execute(
                """
                INSERT INTO stages (
                    project_id, plan_version, stage_id, title,
                    depends_on_json, acceptance_ids_json, required_tests_json,
                    status, current_step, base_commit, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    plan_version,
                    stage_id,
                    title,
                    json.dumps(depends_on or []),
                    json.dumps(acceptance_ids or []),
                    json.dumps(required_tests or []),
                    StageStatus.PENDING.value,
                    StageStep.WAITING_DEPENDENCY.value if depends_on else StageStep.QUEUED.value,
                    base_commit,
                    now,
                ),
            )

    # ------------------------------------------------------------------
    # Event Recording (deduplicated)
    # ------------------------------------------------------------------

    def _record_event(
        self,
        *,
        project_id: str,
        event_type: str,
        payload: dict[str, Any],
        dedupe_key: str,
        stage_id: str = "",
        role: str = "",
        run_id: str = "",
        event_seq: int = 0,
        verification_status: str = "recorded",
        evidence_id: str | None = None,
    ) -> bool:
        """Insert event if dedupe_key not yet seen. Returns True if newly inserted."""
        sanitized = redact_value(payload)
        cur = self.db.conn.execute(
            """
            INSERT OR IGNORE INTO events (
                project_id, stage_id, role, run_id, event_seq,
                event_type, verification_status, payload_json, evidence_id, dedupe_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project_id,
                stage_id,
                role,
                run_id,
                event_seq,
                event_type,
                verification_status,
                json.dumps(sanitized, ensure_ascii=False, sort_keys=True),
                evidence_id,
                dedupe_key,
                utc_now_iso(),
            ),
        )
        return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Unified Queue Entry (start / retry / resume all go through here)
    # ------------------------------------------------------------------

    def enqueue_stage(
        self,
        *,
        project_id: str,
        stage_id: str,
        role: str = RunRole.DEVELOPER.value,
        dispatch_kind: DispatchKind = DispatchKind.START,
        plan_version: int = 1,
        dedupe_key: str | None = None,
        resume_session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int | None:
        """Enqueue a task using the single unified scheduler entry point.

        Returns queue_id if newly enqueued, or None if suppressed by dedupe_key.
        """
        with self._lock, self.db.transaction() as conn:
            proj = conn.execute(
                "SELECT workspace_key FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
            if not proj:
                raise KeyError(f"Unknown project: {project_id}")
            stage = conn.execute(
                """
                SELECT * FROM stages
                WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                """,
                (project_id, plan_version, stage_id),
            ).fetchone()
            if not stage:
                raise KeyError(f"Unknown stage: {project_id}/{stage_id}")

            # Manual continue, quota notifications and recovery may race with
            # different dedupe keys but refer to the same pending work.
            if conn.execute(
                """SELECT 1 FROM queue_items
                   WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                     AND role = ? AND status = 'queued'""",
                (project_id, plan_version, stage_id, role),
            ).fetchone():
                return None

            key = dedupe_key or f"{project_id}:{plan_version}:{stage_id}:{role}:{dispatch_kind.value}:{stage['review_round']}:{stage['remediation_count']}:{uuid.uuid4().hex[:6]}"
            now = utc_now_iso()
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO queue_items (
                    dedupe_key, project_id, plan_version, stage_id, role,
                    dispatch_kind, workspace_key, status, resume_session_id,
                    metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)
                """,
                (
                    key,
                    project_id,
                    plan_version,
                    stage_id,
                    role,
                    dispatch_kind.value,
                    proj["workspace_key"],
                    resume_session_id,
                    json.dumps(metadata or {}),
                    now,
                    now,
                ),
            )
            if cur.rowcount == 0:
                return None
            queue_id = int(cur.lastrowid)
            if stage["status"] == StageStatus.PENDING.value:
                conn.execute(
                    """
                    UPDATE stages SET current_step = ?, updated_at = ?
                    WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                    """,
                    (StageStep.QUEUED.value, now, project_id, plan_version, stage_id),
                )
            self._record_event(
                project_id=project_id,
                stage_id=stage_id,
                role=role,
                event_type="task.enqueued",
                payload={"queue_id": queue_id, "dispatch_kind": dispatch_kind.value},
                dedupe_key=f"enqueued:{key}",
            )
            return queue_id

    # ------------------------------------------------------------------
    # Pre-dispatch Eligibility Guard (billing, quota, auth, capabilities)
    # ------------------------------------------------------------------

    def _check_dispatch_eligibility(
        self,
        *,
        role_config: RoleConfig,
        dispatch_kind: DispatchKind,
    ) -> tuple[bool, ErrorCategory, PauseSource, str, dict[str, Any]]:
        if not role_config.enabled:
            return (
                False,
                ErrorCategory.UNSUPPORTED_CAPABILITY,
                PauseSource.ANOMALY,
                f"Role {role_config.role} is disabled",
                {},
            )

        adapter = self.adapters.get(role_config.provider)
        if adapter is None:
            return (
                False,
                ErrorCategory.UNSUPPORTED_CAPABILITY,
                PauseSource.ANOMALY,
                f"No adapter registered for provider {role_config.provider!r}",
                {},
            )

        avail = adapter.check_available()
        if avail.installed != "yes":
            return (
                False,
                ErrorCategory.UNSUPPORTED_CAPABILITY,
                PauseSource.AUTH,
                f"Client unavailable (installed={avail.installed}): {avail.reason}",
                {"installed": avail.installed, "version": avail.version},
            )

        # R06: Probe auth/account FIRST so any account-scoped capability refresh applies to THIS check.
        auth = adapter.check_auth(role_config)
        evidence = redact_value(
            {
                "auth_status": auth.auth_status,
                "billing_source": auth.billing_source,
                "overage_risk": auth.overage_risk,
                "quota_status": auth.quota_status,
                "reason": auth.reason,
                "resets_at": auth.resets_at,
                "details": auth.evidence,
            }
        )
        if auth.auth_status != "authenticated":
            return (
                False,
                ErrorCategory.AUTH_FAILED,
                PauseSource.AUTH,
                f"Authentication check failed ({auth.auth_status}): {auth.reason}",
                evidence,
            )
        if auth.billing_source != "subscription":
            return (
                False,
                ErrorCategory.BILLING_SOURCE_UNKNOWN,
                PauseSource.BILLING,
                f"Billing source must be confirmed 'subscription', got {auth.billing_source!r}: {auth.reason}",
                evidence,
            )
        if auth.overage_risk is not False:
            return (
                False,
                ErrorCategory.OVERAGE_PAYMENT_REQUIRED,
                PauseSource.BILLING,
                f"Zero extra fee not confirmed (overage_risk={auth.overage_risk!r}): {auth.reason}",
                evidence,
            )
        if auth.quota_status == "exhausted":
            return (
                False,
                ErrorCategory.QUOTA_EXHAUSTED,
                PauseSource.QUOTA,
                f"Subscription quota exhausted: {auth.reason}",
                evidence,
            )
        if auth.quota_status != "available":
            return (
                False,
                ErrorCategory.QUOTA_UNKNOWN,
                PauseSource.QUOTA,
                f"Subscription quota status unknown ({auth.quota_status!r}): {auth.reason}",
                evidence,
            )

        caps = adapter.get_capabilities()
        if role_config.model not in caps.supported_models:
            return (
                False,
                ErrorCategory.UNSUPPORTED_MODEL,
                PauseSource.ANOMALY,
                f"Unsupported model {role_config.model!r} for provider {role_config.provider}",
                {"supported_models": list(caps.supported_models)},
            )
        allowed_for_model = caps.model_reasoning_efforts.get(role_config.model) if caps.model_reasoning_efforts else None
        if allowed_for_model is not None:
            if role_config.reasoning_effort not in allowed_for_model:
                return (
                    False,
                    ErrorCategory.UNSUPPORTED_CAPABILITY,
                    PauseSource.ANOMALY,
                    f"Unsupported reasoning effort {role_config.reasoning_effort!r} for model {role_config.model!r}",
                    {"model": role_config.model, "supported_efforts": list(allowed_for_model)},
                )
        elif role_config.reasoning_effort not in caps.reasoning_efforts:
            return (
                False,
                ErrorCategory.UNSUPPORTED_CAPABILITY,
                PauseSource.ANOMALY,
                f"Unsupported reasoning effort {role_config.reasoning_effort!r}",
                {"supported_efforts": list(caps.reasoning_efforts)},
            )
        if not caps.structured_output or not caps.terminal_event:
            return (
                False,
                ErrorCategory.UNSUPPORTED_CAPABILITY,
                PauseSource.ANOMALY,
                "Adapter lacks required structured_output or terminal_event capability",
                {},
            )
        effective_readonly = role_config.readonly or role_config.role in READONLY_ROLES
        if effective_readonly and not caps.readonly_enforcement:
            return (
                False,
                ErrorCategory.UNSUPPORTED_CAPABILITY,
                PauseSource.ANOMALY,
                "Read-only role requires adapter readonly_enforcement capability",
                {},
            )
        if dispatch_kind == DispatchKind.RESUME and not caps.session_resume:
            return (
                False,
                ErrorCategory.UNSUPPORTED_CAPABILITY,
                PauseSource.ANOMALY,
                f"Provider {role_config.provider} does not support session_resume",
                {},
            )
        return True, ErrorCategory.NONE, PauseSource.NONE, "ok", evidence

    # ------------------------------------------------------------------
    # Transactional Slot Allocation & Workspace Lock
    # ------------------------------------------------------------------

    def _dependencies_satisfied(self, conn: Any, project_id: str, plan_version: int, depends_on: list[str]) -> bool:
        if not depends_on:
            return True
        placeholders = ",".join("?" for _ in depends_on)
        rows = conn.execute(
            f"""
            SELECT stage_id, status FROM stages
            WHERE project_id = ? AND plan_version = ? AND stage_id IN ({placeholders})
            """,
            (project_id, plan_version, *depends_on),
        ).fetchall()
        status_map = {r["stage_id"]: r["status"] for r in rows}
        return all(
            status_map.get(dep) in {StageStatus.PASSED.value, StageStatus.CONDITIONAL_PASSED.value}
            for dep in depends_on
        )

    def try_dispatch_next(self) -> DispatchedRun | None:
        """Atomically reserve global slot, project serial lock, and workspace write lock.

        Queued tasks do NOT consume slots.
        """
        with self._lock, self.db.transaction() as conn:
            max_conc = int(
                (conn.execute("SELECT value FROM settings WHERE key = 'max_concurrency'").fetchone() or {"value": str(self.config.max_concurrency)})["value"]
            )
            placeholders = ",".join("?" for _ in ACTIVE_RUN_STATUSES)
            active_count = int(
                conn.execute(
                    f"SELECT COUNT(*) AS c FROM runs WHERE status IN ({placeholders})",
                    ACTIVE_RUN_STATUSES,
                ).fetchone()["c"]
            )
            if active_count >= max_conc:
                return None

            candidates = conn.execute(
                """
                SELECT q.*, p.workspace_raw AS current_workspace_raw, p.workspace_key AS current_workspace_key
                FROM queue_items q
                JOIN projects p ON p.project_id = q.project_id
                WHERE q.status = 'queued'
                ORDER BY q.queue_id ASC
                """
            ).fetchall()

            for item in candidates:
                project_id = str(item["project_id"])
                stage_id = str(item["stage_id"])
                plan_version = int(item["plan_version"])
                current_ws_raw = str(item["current_workspace_raw"])
                ws_key = normalize_workspace_key(current_ws_raw)
                if str(item["workspace_key"]) != ws_key or str(item["current_workspace_key"]) != ws_key:
                    conn.execute(
                        "UPDATE queue_items SET status = 'cancelled', updated_at = ? WHERE queue_id = ?",
                        (utc_now_iso(), item["queue_id"]),
                    )
                    self._record_event(
                        project_id=project_id,
                        stage_id=stage_id,
                        role=str(item["role"]),
                        event_type="workspace.stale_queue_cancelled",
                        payload={"queue_id": item["queue_id"], "queued_ws": item["workspace_key"], "current_ws": ws_key},
                        dedupe_key=f"stale-ws:{item['queue_id']}",
                    )
                    continue
                role = str(item["role"])

                # Per-project serial guarantee
                proj_busy = conn.execute(
                    f"SELECT 1 FROM runs WHERE project_id = ? AND status IN ({placeholders}) LIMIT 1",
                    (project_id, *ACTIVE_RUN_STATUSES),
                ).fetchone()
                if proj_busy:
                    continue

                # Workspace write-lock guarantee (prevents concurrent write across aliases)
                ws_locked = conn.execute(
                    "SELECT run_id, project_id FROM workspace_locks WHERE workspace_key = ?",
                    (ws_key,),
                ).fetchone()
                if ws_locked:
                    continue

                stage = conn.execute(
                    """
                    SELECT * FROM stages
                    WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                    """,
                    (project_id, plan_version, stage_id),
                ).fetchone()
                if not stage:
                    continue

                if stage["pause_source"] == PauseSource.USER.value or stage["current_step"] in (
                    StageStep.USER_PAUSED.value,
                    StageStep.USER_STOPPED.value,
                ):
                    conn.execute(
                        "UPDATE queue_items SET status = 'cancelled', updated_at = ? WHERE queue_id = ?",
                        (utc_now_iso(), item["queue_id"]),
                    )
                    continue

                deps = json.loads(stage["depends_on_json"])
                if not self._dependencies_satisfied(conn, project_id, plan_version, deps):
                    continue

                role_cfg = self.get_role_config(project_id, role)
                dispatch_kind = DispatchKind(item["dispatch_kind"])
                now = utc_now_iso()
                run_id = f"run-{uuid.uuid4().hex[:12]}"
                snapshot_id = f"snap-{uuid.uuid4().hex[:12]}"
                idem_key = f"idem:{item['queue_id']}:{run_id}"

                conn.execute(
                    """
                    INSERT INTO role_snapshots (snapshot_id, project_id, stage_id, role, config_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (snapshot_id, project_id, stage_id, role, json.dumps(role_cfg.to_snapshot_dict()), now),
                )

                next_review_round = int(stage["review_round"]) + (1 if role == RunRole.REVIEWER.value else 0)
                if next_review_round < 1:
                    next_review_round = 1

                conn.execute(
                    """
                    INSERT INTO runs (
                        run_id, idempotency_key, project_id, plan_version, stage_id,
                        role, dispatch_kind, provider, model, role_snapshot_id,
                        workspace_key, status, candidate_commit, review_round, started_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        idem_key,
                        project_id,
                        plan_version,
                        stage_id,
                        role,
                        dispatch_kind.value,
                        role_cfg.provider,
                        role_cfg.model,
                        snapshot_id,
                        ws_key,
                        RunStatus.STARTING.value,
                        stage["active_candidate_commit"],
                        next_review_round,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO workspace_locks (workspace_key, project_id, stage_id, run_id, held_reason, acquired_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (ws_key, project_id, stage_id, run_id, f"active_{role}", now),
                )
                conn.execute(
                    "UPDATE queue_items SET status = 'dispatched', updated_at = ? WHERE queue_id = ?",
                    (now, item["queue_id"]),
                )

                new_status = (
                    StageStatus.REVIEWING.value
                    if role == RunRole.REVIEWER.value
                    else (
                        StageStatus.REMEDIATING.value
                        if int(stage["remediation_count"]) > 0
                        else StageStatus.DEVELOPING.value
                    )
                )
                conn.execute(
                    """
                    UPDATE stages
                    SET status = ?, current_step = ?, active_run_id = ?,
                        pause_source = '', pause_reason = '', restricted_role = '', updated_at = ?
                    WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                    """,
                    (new_status, StageStep.DISPATCH_INTENT.value, run_id, now, project_id, plan_version, stage_id),
                )
                self._record_event(
                    project_id=project_id,
                    stage_id=stage_id,
                    role=role,
                    run_id=run_id,
                    event_type="dispatch.intent",
                    payload={
                        "queue_id": item["queue_id"],
                        "dispatch_kind": dispatch_kind.value,
                        "provider": role_cfg.provider,
                        "model": role_cfg.model,
                    },
                    dedupe_key=f"dispatch-intent:{run_id}",
                )

                return DispatchedRun(
                    run_id=run_id,
                    queue_id=int(item["queue_id"]),
                    project_id=project_id,
                    plan_version=plan_version,
                    stage_id=stage_id,
                    role=role,
                    dispatch_kind=dispatch_kind,
                    role_config=role_cfg,
                    workspace_raw=current_ws_raw,
                    workspace_key=ws_key,
                    candidate_commit=stage["active_candidate_commit"],
                    base_commit=str(stage["base_commit"]),
                    review_round=next_review_round,
                    resume_session_id=item["resume_session_id"],
                    required_tests=tuple(json.loads(stage["required_tests_json"])),
                    locked_acceptance_ids=tuple(json.loads(stage["acceptance_ids_json"])),
                )
        return None

    # ------------------------------------------------------------------
    # Execute a Dispatched Run
    # ------------------------------------------------------------------

    def _check_reservation_in_tx(self, conn: Any, dispatched: DispatchedRun) -> dict[str, Any] | None:
        """Consume only the current STARTING reservation, never a replay or another run's lock."""
        row = conn.execute(
            """
            SELECT s.active_run_id, p.workspace_key, p.workspace_raw, r.cancel_requested
            FROM runs r
            JOIN stages s USING (project_id, plan_version, stage_id)
            JOIN projects p ON p.project_id = r.project_id
            WHERE r.run_id = ? AND r.status = ?
            """,
            (dispatched.run_id, RunStatus.STARTING.value),
        ).fetchone()
        ignored = {"run_id": dispatched.run_id, "stage_id": dispatched.stage_id,
                   "outcome": "cancelled_before_call"}
        if row is None:
            return ignored

        now = utc_now_iso()
        if row["active_run_id"] == dispatched.run_id and not row["cancel_requested"]:
            if (row["workspace_key"] == dispatched.workspace_key
                    and normalize_workspace_key(row["workspace_raw"]) == dispatched.workspace_key
                    and normalize_workspace_key(dispatched.workspace_raw) == dispatched.workspace_key):
                return None
            self._pause_stage_in_tx(
                conn, project_id=dispatched.project_id, plan_version=dispatched.plan_version,
                stage_id=dispatched.stage_id, step=StageStep.ANOMALY_PAUSED,
                pause_source=PauseSource.ANOMALY, reason="Workspace changed after reservation",
                error_category=ErrorCategory.WORKSPACE_CONFLICT, restricted_role=dispatched.role,
            )
        conn.execute(
            """UPDATE runs SET status = ?, cancel_requested = 1, termination_confirmed = 1,
               ended_at = ? WHERE run_id = ?""",
            (RunStatus.CANCELLED.value, now, dispatched.run_id),
        )
        conn.execute(
            "UPDATE queue_items SET status = 'cancelled', updated_at = ? WHERE queue_id = ?",
            (now, dispatched.queue_id),
        )
        conn.execute("DELETE FROM workspace_locks WHERE run_id = ?", (dispatched.run_id,))
        return ignored

    def execute_dispatched_run(
        self,
        dispatched: DispatchedRun,
        *,
        stop_after_persist: bool = False,
    ) -> dict[str, Any]:
        with self._lock, self.db.transaction() as conn:
            aborted = self._check_reservation_in_tx(conn, dispatched)
            if aborted is not None:
                return aborted

        try:
            ok, err_cat, pause_src, reason, evidence = self._check_dispatch_eligibility(
                role_config=dispatched.role_config,
                dispatch_kind=dispatched.dispatch_kind,
            )
        except Exception as exc:
            err_cat = ErrorCategory.TIMEOUT if isinstance(exc, TimeoutError) else ErrorCategory.AUTH_FAILED
            return self._block_before_call(
                dispatched,
                err_cat,
                PauseSource.AUTH,
                f"Pre-dispatch eligibility check failed ({type(exc).__name__}): {exc}",
                {"exception_type": type(exc).__name__},
            )
        if not ok:
            return self._block_before_call(dispatched, err_cat, pause_src, reason, evidence)

        adapter = self.adapters[dispatched.role_config.provider]
        req = RunRequest(
            run_id=dispatched.run_id,
            project_id=dispatched.project_id,
            plan_version=dispatched.plan_version,
            stage_id=dispatched.stage_id,
            role_config=dispatched.role_config,
            authorized_workspace=dispatched.workspace_raw,
            prompt=f"{dispatched.role} task for {dispatched.stage_id}",
            schema_version=REVIEW_SCHEMA_VERSION if dispatched.role == RunRole.REVIEWER.value else DEV_SCHEMA_VERSION,
            dispatch_kind=dispatched.dispatch_kind,
            candidate_commit=dispatched.candidate_commit,
            base_commit=dispatched.base_commit,
            review_round=dispatched.review_round,
            required_tests=dispatched.required_tests,
            locked_acceptance_ids=dispatched.locked_acceptance_ids,
            resume_session_id=dispatched.resume_session_id,
        )

        # Recheck ownership and claim the run in the same transaction after preflight.
        with self._lock, self.db.transaction() as conn:
            aborted = self._check_reservation_in_tx(conn, dispatched)
            if aborted is not None:
                return aborted
            conn.execute(
                "UPDATE runs SET status = ? WHERE run_id = ?",
                (RunStatus.RUNNING.value, dispatched.run_id),
            )
            step = (
                StageStep.REVIEW_DISPATCHED.value
                if dispatched.role == RunRole.REVIEWER.value
                else StageStep.DISPATCHED.value
            )
            conn.execute(
                """
                UPDATE stages SET current_step = ?, updated_at = ?
                WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                """,
                (step, utc_now_iso(), dispatched.project_id, dispatched.plan_version, dispatched.stage_id),
            )

        try:
            result, denied = self._run_adapter(dispatched, adapter, req)
        except Exception as exc:
            # Once start/resume has been attempted, an exception does not prove
            # that the child process stopped. Keep its reservation until verified.
            return self._mark_unconfirmed(dispatched, exc)

        return self._finalize_run(
            dispatched,
            result,
            saw_required_denied=denied or result.required_step_denied,
            stop_after_persist=stop_after_persist,
        )

    def _mark_unconfirmed(self, dispatched: DispatchedRun, exc: Exception) -> dict[str, Any]:
        category = ErrorCategory.TIMEOUT if isinstance(exc, TimeoutError) else ErrorCategory.PROCESS_CRASH
        reason = f"Adapter outcome unknown ({type(exc).__name__}); verify process and workspace"
        with self._lock, self.db.transaction() as conn:
            conn.execute(
                """UPDATE runs SET status = ?, error_category = ?, error_message = ?
                   WHERE run_id = ? AND termination_confirmed = 0""",
                (RunStatus.UNKNOWN.value, category.value, reason, dispatched.run_id),
            )
            if conn.execute("SELECT 1 FROM stages WHERE active_run_id = ?", (dispatched.run_id,)).fetchone():
                self._pause_stage_in_tx(
                    conn, project_id=dispatched.project_id, plan_version=dispatched.plan_version,
                    stage_id=dispatched.stage_id, step=StageStep.ANOMALY_PAUSED,
                    pause_source=PauseSource.ANOMALY, reason=reason,
                    error_category=category, restricted_role=dispatched.role,
                )
            self._record_event(
                project_id=dispatched.project_id, stage_id=dispatched.stage_id, role=dispatched.role,
                run_id=dispatched.run_id, event_type="dispatch.unconfirmed", payload={"reason": reason},
                dedupe_key=f"unconfirmed:{dispatched.run_id}",
            )
        return {"run_id": dispatched.run_id, "stage_id": dispatched.stage_id,
                "outcome": "paused", "error_category": category.value, "reason": reason}

    def _run_adapter(
        self, dispatched: DispatchedRun, adapter: AgentAdapter, req: RunRequest
    ) -> tuple[AgentResult, bool]:
        if dispatched.dispatch_kind == DispatchKind.RESUME and dispatched.resume_session_id:
            handle = adapter.resume(req, dispatched.resume_session_id)
        else:
            handle = adapter.start(req)

        with self._lock:
            self._active_handles[dispatched.run_id] = (adapter.provider, handle)
            self.db.conn.execute(
                "UPDATE runs SET session_id = ?, pid = ? WHERE run_id = ?",
                (handle.session_id, handle.pid, dispatched.run_id),
            )

            # A stop may have arrived while start() was waiting for a handle.
            row = self.db.conn.execute(
                "SELECT cancel_requested FROM runs WHERE run_id = ?", (dispatched.run_id,)
            ).fetchone()
            if row["cancel_requested"]:
                adapter.cancel(handle)

        saw_required_denied = False
        for ev in adapter.stream_events(handle):
            if ev.required_step and ev.denied:
                saw_required_denied = True
            dkey = ev.dedupe_key or f"{dispatched.run_id}:seq:{ev.event_seq}"
            with self._lock:
                self._record_event(
                    project_id=dispatched.project_id,
                    stage_id=dispatched.stage_id,
                    role=dispatched.role,
                    run_id=dispatched.run_id,
                    event_seq=ev.event_seq,
                    event_type=ev.event_type,
                    payload=ev.payload,
                    dedupe_key=dkey,
                )

        result = adapter.collect_result(handle)
        with self._lock:
            self._active_handles.pop(dispatched.run_id, None)

        return result, saw_required_denied

    def _block_before_call(
        self,
        dispatched: DispatchedRun,
        err_cat: ErrorCategory,
        pause_src: PauseSource,
        reason: str,
        evidence: dict[str, Any],
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock, self.db.transaction() as conn:
            aborted = self._check_reservation_in_tx(conn, dispatched)
            if aborted is not None:
                return aborted
            reason = redact_text(reason)
            ev_id = self.evidence.put_json(
                project_id=dispatched.project_id,
                stage_id=dispatched.stage_id,
                run_id=dispatched.run_id,
                kind="pre_dispatch_block",
                data={"error_category": err_cat.value, "reason": reason, "evidence": evidence},
            )
            conn.execute(
                """
                UPDATE runs
                SET status = ?, error_category = ?, error_message = ?,
                    result_evidence_id = ?, ended_at = ?, termination_confirmed = 1
                WHERE run_id = ?
                """,
                (RunStatus.BLOCKED_BEFORE_CALL.value, err_cat.value, reason, ev_id, now, dispatched.run_id),
            )
            conn.execute(
                "UPDATE queue_items SET status = 'completed', updated_at = ? WHERE queue_id = ?",
                (now, dispatched.queue_id),
            )
            conn.execute(
                "DELETE FROM workspace_locks WHERE workspace_key = ? AND run_id = ?",
                (dispatched.workspace_key, dispatched.run_id),
            )
            step = (
                StageStep.WAITING_QUOTA
                if pause_src == PauseSource.QUOTA
                else StageStep.ANOMALY_PAUSED
            )
            self._pause_stage_in_tx(
                conn,
                project_id=dispatched.project_id,
                plan_version=dispatched.plan_version,
                stage_id=dispatched.stage_id,
                step=step,
                pause_source=pause_src,
                reason=reason,
                error_category=err_cat,
                restricted_role=dispatched.role,
            )
            self._record_event(
                project_id=dispatched.project_id,
                stage_id=dispatched.stage_id,
                role=dispatched.role,
                run_id=dispatched.run_id,
                event_type="dispatch.blocked",
                payload={"error_category": err_cat.value, "pause_source": pause_src.value, "reason": reason},
                evidence_id=ev_id,
                dedupe_key=f"blocked:{dispatched.run_id}",
            )
        return {
            "run_id": dispatched.run_id,
            "stage_id": dispatched.stage_id,
            "outcome": "blocked_before_call",
            "error_category": err_cat.value,
            "pause_source": pause_src.value,
            "reason": reason,
        }

    def _finalize_run(
        self,
        dispatched: DispatchedRun,
        result: AgentResult,
        *,
        saw_required_denied: bool,
        stop_after_persist: bool,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        # Persist redacted result envelope first (crash-recovery anchor)
        persisted_payload = {
            "run_id": dispatched.run_id,
            "reported_run_id": result.run_id,
            "project_id": dispatched.project_id,
            "stage_id": dispatched.stage_id,
            "role": dispatched.role,
            "candidate_commit": dispatched.candidate_commit,
            "review_round": dispatched.review_round,
            "exit_code": result.exit_code,
            "terminal_event": result.terminal_event,
            "error_category": result.error_category.value,
            "error_message": result.error_message,
            "envelope_error": result.envelope_error,
            "required_step_denied": saw_required_denied,
            "structured_output": result.structured_output,
            "raw_output": result.raw_output,
            "changed_files": list(result.changed_files),
            "tests_run": dict(result.tests_run),
            "produced_commit": result.produced_commit,
            "usage": result.usage,
        }
        with self._lock, self.db.transaction() as conn:
            ev_id = self.evidence.put_json(
                project_id=dispatched.project_id,
                stage_id=dispatched.stage_id,
                run_id=dispatched.run_id,
                candidate_commit=result.produced_commit or dispatched.candidate_commit or "",
                kind="run_result",
                data=persisted_payload,
            )
            run_row = conn.execute(
                "SELECT status, cancel_requested FROM runs WHERE run_id = ?", (dispatched.run_id,)
            ).fetchone()
            st_row = conn.execute(
                "SELECT active_run_id FROM stages WHERE project_id = ? AND plan_version = ? AND stage_id = ?",
                (dispatched.project_id, dispatched.plan_version, dispatched.stage_id),
            ).fetchone()
            late_cancelled = (
                run_row is None or run_row["status"] != RunStatus.RUNNING.value
                or run_row["cancel_requested"] or st_row is None
                or st_row["active_run_id"] != dispatched.run_id
            )
            run_status = (
                RunStatus.CANCELLED.value
                if late_cancelled
                else (
                    RunStatus.TIMED_OUT.value
                    if result.error_category == ErrorCategory.TIMEOUT
                    else (RunStatus.SUCCEEDED.value if result.exit_code == 0 else RunStatus.FAILED.value)
                )
            )
            conn.execute(
                """
                UPDATE runs
                SET status = ?, session_id = COALESCE(?, session_id),
                    error_category = ?, error_message = ?, result_evidence_id = ?,
                    usage_json = ?, ended_at = ?, termination_confirmed = 1
                WHERE run_id = ?
                """,
                (
                    run_status,
                    result.session_id,
                    result.error_category.value,
                    redact_text(result.error_message),
                    ev_id,
                    json.dumps(result.usage) if result.usage is not None else None,
                    now,
                    dispatched.run_id,
                ),
            )
            conn.execute(
                "UPDATE queue_items SET status = 'completed', updated_at = ? WHERE queue_id = ?",
                (now, dispatched.queue_id),
            )
            conn.execute(
                "DELETE FROM workspace_locks WHERE workspace_key = ? AND run_id = ?",
                (dispatched.workspace_key, dispatched.run_id),
            )
            if late_cancelled:
                self._record_event(
                    project_id=dispatched.project_id,
                    stage_id=dispatched.stage_id,
                    role=dispatched.role,
                    run_id=dispatched.run_id,
                    event_type="result.late_ignored",
                    payload={"evidence_id": ev_id, "exit_code": result.exit_code},
                    evidence_id=ev_id,
                    dedupe_key=f"result-late:{dispatched.run_id}",
                )
            else:
                conn.execute(
                    """
                    UPDATE stages SET current_step = ?, active_run_id = ?, updated_at = ?
                    WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                    """,
                    (
                        StageStep.RESULT_PERSISTED.value,
                        dispatched.run_id,
                        now,
                        dispatched.project_id,
                        dispatched.plan_version,
                        dispatched.stage_id,
                    ),
                )
                self._record_event(
                    project_id=dispatched.project_id,
                    stage_id=dispatched.stage_id,
                    role=dispatched.role,
                    run_id=dispatched.run_id,
                    event_type="result.persisted",
                    payload={"evidence_id": ev_id, "exit_code": result.exit_code},
                    evidence_id=ev_id,
                    dedupe_key=f"result-persisted:{dispatched.run_id}",
                )

        if late_cancelled:
            return {
                "run_id": dispatched.run_id,
                "stage_id": dispatched.stage_id,
                "outcome": "late_result_ignored",
                "evidence_id": ev_id,
            }

        if stop_after_persist:
            # Simulated crash after disk/DB persistence, before verdict commit
            return {
                "run_id": dispatched.run_id,
                "stage_id": dispatched.stage_id,
                "outcome": "simulated_crash_after_persist",
                "evidence_id": ev_id,
            }

        if dispatched.role == RunRole.REVIEWER.value:
            return self._commit_review_verdict(
                project_id=dispatched.project_id,
                plan_version=dispatched.plan_version,
                stage_id=dispatched.stage_id,
                run_id=dispatched.run_id,
                evidence_id=ev_id,
            )
        return self._commit_dev_result(
            project_id=dispatched.project_id,
            plan_version=dispatched.plan_version,
            stage_id=dispatched.stage_id,
            run_id=dispatched.run_id,
            evidence_id=ev_id,
        )

    # ------------------------------------------------------------------
    # Developer Result Handling
    # ------------------------------------------------------------------

    def _pause_stage_in_tx(
        self,
        conn: Any,
        *,
        project_id: str,
        plan_version: int,
        stage_id: str,
        step: StageStep,
        pause_source: PauseSource,
        reason: str,
        error_category: ErrorCategory = ErrorCategory.NONE,
        restricted_role: str = "",
    ) -> None:
        now = utc_now_iso()
        conn.execute(
            """
            UPDATE stages
            SET status = ?, current_step = ?, pause_source = ?, pause_reason = ?,
                last_error_category = ?, restricted_role = ?, active_run_id = NULL,
                pause_epoch = pause_epoch + 1, updated_at = ?
            WHERE project_id = ? AND plan_version = ? AND stage_id = ?
            """,
            (
                StageStatus.PAUSED.value,
                step.value,
                pause_source.value,
                redact_text(reason),
                error_category.value,
                restricted_role,
                now,
                project_id,
                plan_version,
                stage_id,
            ),
        )

    def _read_result(
        self, project_id: str, plan_version: int, stage_id: str, run_id: str, evidence_id: str
    ) -> dict[str, Any] | None:
        try:
            payload = self.evidence.read_json(evidence_id)
            if (isinstance(payload, dict) and payload.get("run_id") == run_id
                    and payload.get("project_id") == project_id and payload.get("stage_id") == stage_id):
                return payload
        except (OSError, ValueError):
            pass
        with self._lock, self.db.transaction() as conn:
            if conn.execute(
                "SELECT 1 FROM stages WHERE active_run_id = ? AND current_step = ?",
                (run_id, StageStep.RESULT_PERSISTED.value),
            ).fetchone():
                self._pause_stage_in_tx(
                    conn, project_id=project_id, plan_version=plan_version, stage_id=stage_id,
                    step=StageStep.EVIDENCE_GAP, pause_source=PauseSource.EVIDENCE_GAP,
                    reason=f"Cannot verify stored result {evidence_id} for {run_id}",
                )
        return None

    def _commit_dev_result(
        self,
        *,
        project_id: str,
        plan_version: int,
        stage_id: str,
        run_id: str,
        evidence_id: str,
    ) -> dict[str, Any]:
        persisted = self._read_result(project_id, plan_version, stage_id, run_id, evidence_id)
        if persisted is None:
            return {"run_id": run_id, "stage_id": stage_id, "outcome": "paused", "reason": "evidence_gap"}
        err_cat_str = str(persisted.get("error_category", ""))
        err_cat = ErrorCategory(err_cat_str) if err_cat_str in {e.value for e in ErrorCategory} else ErrorCategory.NONE

        with self._lock, self.db.transaction() as conn:
            stage = conn.execute(
                "SELECT * FROM stages WHERE project_id = ? AND plan_version = ? AND stage_id = ?",
                (project_id, plan_version, stage_id),
            ).fetchone()
            if stage["active_run_id"] != run_id or stage["current_step"] != StageStep.RESULT_PERSISTED.value:
                return {"run_id": run_id, "stage_id": stage_id, "outcome": "late_result_ignored"}
            # Anomaly gate
            anomaly_reason = ""
            anomaly_cat = ErrorCategory.NONE
            reported_run_id = persisted.get("reported_run_id", run_id)
            if err_cat != ErrorCategory.NONE:
                anomaly_cat = err_cat
                anomaly_reason = str(persisted.get("error_message") or err_cat.value)
            elif reported_run_id != run_id:
                anomaly_cat = ErrorCategory.CANDIDATE_MISMATCH
                anomaly_reason = f"run_id mismatch: expected {run_id}, got {reported_run_id}"
            elif persisted.get("envelope_error"):
                anomaly_cat = ErrorCategory.INVALID_ENVELOPE
                anomaly_reason = str(persisted["envelope_error"])
            elif persisted.get("required_step_denied"):
                anomaly_cat = ErrorCategory.REQUIRED_STEP_DENIED
                anomaly_reason = "Required developer tool step was denied despite exit/status"
            elif persisted.get("exit_code") != 0:
                anomaly_cat = ErrorCategory.PROCESS_CRASH
                anomaly_reason = f"Non-zero exit code: {persisted.get('exit_code')}"
            elif persisted.get("terminal_event") not in VALID_TERMINAL_EVENTS:
                anomaly_cat = ErrorCategory.MISSING_TERMINAL_EVENT
                anomaly_reason = f"Invalid or missing normal terminal event: {persisted.get('terminal_event')!r}"
            else:
                structured = persisted.get("structured_output")
                if structured is None:
                    anomaly_cat = ErrorCategory.INVALID_JSON
                    anomaly_reason = "Developer result did not contain valid JSON object"
                else:
                    schema_errors = validate_dev_result(structured)
                    if schema_errors:
                        anomaly_cat = ErrorCategory.SCHEMA_VIOLATION
                        anomaly_reason = "; ".join(schema_errors)
                    elif structured["stage_id"] != stage_id:
                        anomaly_cat = ErrorCategory.CANDIDATE_MISMATCH
                        anomaly_reason = f"stage_id mismatch: expected {stage_id}, got {structured['stage_id']}"
                    elif structured["status"] != "completed":
                        anomaly_cat = ErrorCategory.PROCESS_CRASH
                        anomaly_reason = f"Developer reported non-completed status: {structured['status']!r}"
                    elif structured["base_commit"] != str(stage["base_commit"]):
                        anomaly_cat = ErrorCategory.CANDIDATE_MISMATCH
                        anomaly_reason = (
                            f"base_commit mismatch: expected {stage['base_commit']}, got {structured['base_commit']}"
                        )
                    elif persisted.get("produced_commit") != structured["candidate_commit"]:
                        anomaly_cat = ErrorCategory.CANDIDATE_MISMATCH
                        anomaly_reason = (
                            f"produced_commit conflict: adapter reported {persisted['produced_commit']}, "
                            f"JSON claimed {structured['candidate_commit']}"
                        )
                    elif sorted(persisted["changed_files"]) != sorted(structured["changed_files"]):
                        anomaly_cat = ErrorCategory.CANDIDATE_MISMATCH
                        anomaly_reason = "Execution and developer JSON disagree on changed files"
                    else:
                        exec_tests = persisted["tests_run"]
                        json_tests = structured["tests_run"]
                        if exec_tests != json_tests:
                            anomaly_cat = ErrorCategory.CANDIDATE_MISMATCH
                            anomaly_reason = (
                                f"tests_run conflict between execution ({exec_tests}) and JSON ({json_tests})"
                            )
                        else:
                            req_tests = json.loads(stage["required_tests_json"])
                            failed_req = [
                                t for t in req_tests
                                if t in exec_tests and exec_tests[t] != "passed"
                            ]
                            if failed_req:
                                anomaly_cat = ErrorCategory.PROCESS_CRASH
                                anomaly_reason = f"Required test(s) did not pass: {failed_req}"

            if anomaly_reason:
                self._pause_stage_in_tx(
                    conn,
                    project_id=project_id,
                    plan_version=plan_version,
                    stage_id=stage_id,
                    step=StageStep.ANOMALY_PAUSED,
                    pause_source=PauseSource.ANOMALY,
                    reason=anomaly_reason,
                    error_category=anomaly_cat,
                    restricted_role=RunRole.DEVELOPER.value,
                )
                return {
                    "run_id": run_id,
                    "stage_id": stage_id,
                    "outcome": "paused",
                    "error_category": anomaly_cat.value,
                    "reason": anomaly_reason,
                }

            structured = persisted["structured_output"]
            candidate_commit = persisted["produced_commit"]
            parent_sha = stage["active_candidate_commit"] or str(structured["base_commit"])
            now = utc_now_iso()

            conn.execute(
                """
                INSERT OR IGNORE INTO candidates (
                    project_id, stage_id, commit_sha, parent_sha, base_sha,
                    run_id, changed_files_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    stage_id,
                    candidate_commit,
                    parent_sha,
                    str(stage["base_commit"]),
                    run_id,
                    json.dumps(persisted["changed_files"]),
                    now,
                ),
            )
            for test_id, status in persisted["tests_run"].items():
                conn.execute(
                    """
                    INSERT OR REPLACE INTO test_records (
                        project_id, candidate_commit, test_id, status, evidence_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (project_id, candidate_commit, test_id, status, evidence_id, now),
                )
            conn.execute(
                """
                UPDATE stages
                SET status = ?, current_step = ?, active_candidate_commit = ?,
                    active_run_id = NULL, updated_at = ?
                WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                """,
                (
                    StageStatus.REVIEWING.value,
                    StageStep.CANDIDATE_CREATED.value,
                    candidate_commit,
                    now,
                    project_id,
                    plan_version,
                    stage_id,
                ),
            )
            self._record_event(
                project_id=project_id,
                stage_id=stage_id,
                role=RunRole.DEVELOPER.value,
                run_id=run_id,
                event_type="candidate.created",
                payload={"candidate_commit": candidate_commit, "parent_sha": parent_sha},
                evidence_id=evidence_id,
                dedupe_key=f"candidate:{project_id}:{stage_id}:{candidate_commit}",
            )

        # Automatically enqueue review for the new candidate (if reviewer configured)
        if self._has_role_config(project_id, RunRole.REVIEWER.value):
            self.enqueue_stage(
                project_id=project_id,
                stage_id=stage_id,
                role=RunRole.REVIEWER.value,
                dispatch_kind=DispatchKind.START,
                plan_version=plan_version,
                dedupe_key=f"auto-review:{project_id}:{stage_id}:{candidate_commit}",
            )

        return {
            "run_id": run_id,
            "stage_id": stage_id,
            "outcome": "candidate_created",
            "candidate_commit": candidate_commit,
        }

    # ------------------------------------------------------------------
    # Review Result Handling & Quality Gate Order (Requirements §4)
    # ------------------------------------------------------------------

    def _commit_review_verdict(
        self,
        *,
        project_id: str,
        plan_version: int,
        stage_id: str,
        run_id: str,
        evidence_id: str,
    ) -> dict[str, Any]:
        persisted = self._read_result(project_id, plan_version, stage_id, run_id, evidence_id)
        if persisted is None:
            return {"run_id": run_id, "stage_id": stage_id, "outcome": "paused", "reason": "evidence_gap"}
        err_cat_str = str(persisted.get("error_category", ""))
        err_cat = ErrorCategory(err_cat_str) if err_cat_str in {e.value for e in ErrorCategory} else ErrorCategory.NONE

        with self._lock, self.db.transaction() as conn:
            stage = conn.execute(
                "SELECT * FROM stages WHERE project_id = ? AND plan_version = ? AND stage_id = ?",
                (project_id, plan_version, stage_id),
            ).fetchone()
            if stage["active_run_id"] != run_id or stage["current_step"] != StageStep.RESULT_PERSISTED.value:
                return {"run_id": run_id, "stage_id": stage_id, "outcome": "late_result_ignored"}
            expected_commit = str(stage["active_candidate_commit"] or "")
            expected_round = int(persisted.get("review_round") or 1)

            # Idempotency guard: check same run_id in review_attempts, OR committed verdict for candidate+round
            existing_attempt = conn.execute(
                "SELECT * FROM review_attempts WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if existing_attempt:
                return {
                    "run_id": run_id,
                    "stage_id": stage_id,
                    "outcome": "already_committed",
                    "decision": existing_attempt["outcome"],
                }
            existing = conn.execute(
                """
                SELECT * FROM reviews
                WHERE project_id = ? AND stage_id = ? AND candidate_commit = ? AND review_round = ?
                """,
                (project_id, stage_id, expected_commit, expected_round),
            ).fetchone()
            if existing:
                return {
                    "run_id": run_id,
                    "stage_id": stage_id,
                    "outcome": "already_committed",
                    "decision": existing["controller_decision"],
                }

            # 1. Anomaly Gate
            anomaly_reason = ""
            anomaly_cat = ErrorCategory.NONE
            parsed_structured: dict[str, Any] | None = None
            reported_run_id = persisted.get("reported_run_id", run_id)
            if err_cat != ErrorCategory.NONE:
                anomaly_cat = err_cat
                anomaly_reason = str(persisted.get("error_message") or err_cat.value)
            elif reported_run_id != run_id:
                anomaly_cat = ErrorCategory.CANDIDATE_MISMATCH
                anomaly_reason = f"run_id mismatch: expected {run_id}, got {reported_run_id}"
            elif persisted.get("envelope_error"):
                anomaly_cat = ErrorCategory.INVALID_ENVELOPE
                anomaly_reason = str(persisted["envelope_error"])
            elif persisted.get("required_step_denied"):
                anomaly_cat = ErrorCategory.REQUIRED_STEP_DENIED
                anomaly_reason = "Required review step was denied despite exit/status"
            elif persisted.get("exit_code") != 0:
                anomaly_cat = ErrorCategory.PROCESS_CRASH
                anomaly_reason = f"Non-zero exit code: {persisted.get('exit_code')}"
            elif persisted.get("terminal_event") not in VALID_TERMINAL_EVENTS:
                anomaly_cat = ErrorCategory.MISSING_TERMINAL_EVENT
                anomaly_reason = f"Invalid or missing normal terminal event: {persisted.get('terminal_event')!r}"
            else:
                candidate_obj = persisted.get("structured_output")
                if candidate_obj is None:
                    raw = persisted.get("raw_output")
                    if isinstance(raw, str):
                        try:
                            candidate_obj = json.loads(raw)
                        except json.JSONDecodeError as exc:
                            anomaly_cat = ErrorCategory.INVALID_JSON
                            anomaly_reason = f"Invalid JSON output: {exc}"
                    else:
                        anomaly_cat = ErrorCategory.INVALID_JSON
                        anomaly_reason = "Missing structured JSON output"
                if not anomaly_reason:
                    schema_errors = validate_review_result(candidate_obj)
                    if schema_errors:
                        anomaly_cat = ErrorCategory.SCHEMA_VIOLATION
                        anomaly_reason = "; ".join(schema_errors)
                    elif candidate_obj["stage_id"] != stage_id:
                        anomaly_cat = ErrorCategory.CANDIDATE_MISMATCH
                        anomaly_reason = f"Review stage_id mismatch: expected {stage_id}, got {candidate_obj['stage_id']}"
                    elif candidate_obj["candidate_commit"] != expected_commit:
                        anomaly_cat = ErrorCategory.CANDIDATE_MISMATCH
                        anomaly_reason = (
                            f"Review candidate_commit mismatch: expected {expected_commit}, "
                            f"got {candidate_obj['candidate_commit']}"
                        )
                    elif candidate_obj["review_round"] != expected_round:
                        anomaly_cat = ErrorCategory.CANDIDATE_MISMATCH
                        anomaly_reason = (
                            f"Review round mismatch: expected {expected_round}, got {candidate_obj['review_round']}"
                        )
                    else:
                        issues_by_id = {}
                        for issue in candidate_obj["issues"]:
                            if issues_by_id.setdefault(issue["id"], issue) != issue:
                                anomaly_cat = ErrorCategory.SCHEMA_VIOLATION
                                anomaly_reason = f"Conflicting reports for issue {issue['id']}"
                                break
                        else:
                            parsed_structured = dict(candidate_obj, issues=list(issues_by_id.values()))

            if anomaly_reason or parsed_structured is None:
                self._pause_stage_in_tx(
                    conn,
                    project_id=project_id,
                    plan_version=plan_version,
                    stage_id=stage_id,
                    step=StageStep.ANOMALY_PAUSED,
                    pause_source=PauseSource.ANOMALY,
                    reason=anomaly_reason,
                    error_category=anomaly_cat,
                    restricted_role=RunRole.REVIEWER.value,
                )
                # Record anomalous attempt separately so it does NOT occupy the unique verdict slot for retry (S0-07)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO review_attempts (
                        run_id, project_id, stage_id, candidate_commit, review_round,
                        outcome, error_category, reason, evidence_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        project_id,
                        stage_id,
                        expected_commit,
                        expected_round,
                        f"PAUSED:{anomaly_cat.value}",
                        anomaly_cat.value,
                        redact_text(anomaly_reason),
                        evidence_id,
                        utc_now_iso(),
                    ),
                )
                return {
                    "run_id": run_id,
                    "stage_id": stage_id,
                    "outcome": "paused",
                    "error_category": anomaly_cat.value,
                    "reason": anomaly_reason,
                }

            structured = parsed_structured
            now = utc_now_iso()

            # Upsert issues preserving first_seen_round and preventing unilateral S0 downgrade/accept/unverified close (S0-03)
            reported_issues = structured["issues"]
            s0_override_conflicts: list[str] = []
            for iss in reported_issues:
                existing_iss = conn.execute(
                    "SELECT * FROM issues WHERE project_id = ? AND stage_id = ? AND issue_id = ?",
                    (project_id, stage_id, iss["id"]),
                ).fetchone()
                was_open_s0 = (
                    existing_iss is not None
                    and existing_iss["severity"] == IssueSeverity.S0.value
                    and existing_iss["status"] in (IssueStatus.OPEN.value, IssueStatus.REOPENED.value)
                )
                if (not was_open_s0 and iss["severity"] == IssueSeverity.S0.value
                        and iss["status"] in (IssueStatus.ACCEPTED_RISK.value, IssueStatus.REVERIFIED_CLOSED.value)
                        and not (existing_iss and existing_iss["severity"] == IssueSeverity.S0.value
                                 and existing_iss["status"] == iss["status"])):
                    s0_override_conflicts.append(f"{iss['id']}: newly reported S0 must be open")
                    iss = dict(iss, status=IssueStatus.OPEN.value)
                if existing_iss:
                    effective_severity = str(iss["severity"])
                    effective_status = str(iss["status"])
                    history_note = str(iss["impact"])
                    if was_open_s0:
                        if effective_severity != IssueSeverity.S0.value:
                            msg = (
                                f"{iss['id']}: rejected model severity downgrade "
                                f"{existing_iss['severity']}->{effective_severity}"
                            )
                            s0_override_conflicts.append(msg)
                            history_note = f"Controller {msg}; kept S0 ({iss['impact']})"
                            effective_severity = IssueSeverity.S0.value
                            effective_status = existing_iss["status"]
                        elif effective_status == IssueStatus.ACCEPTED_RISK.value:
                            approved = conn.execute(
                                """
                                SELECT 1 FROM approvals
                                WHERE project_id = ? AND stage_id = ? AND action = 'accept_s0_risk'
                                    AND target_ref = ? AND decision = 'approved'
                                LIMIT 1
                                """,
                                (project_id, stage_id, iss["id"]),
                            ).fetchone()
                            if not approved:
                                msg = f"{iss['id']}: rejected unapproved S0 accepted_risk"
                                s0_override_conflicts.append(msg)
                                history_note = f"Controller {msg}; kept {existing_iss['status']} ({iss['impact']})"
                                effective_status = str(existing_iss["status"])
                        elif effective_status == IssueStatus.REVERIFIED_CLOSED.value:
                            ev_ref = str(iss["evidence"])
                            ev_valid = self._is_verifiable_evidence(
                                conn,
                                project_id=project_id,
                                stage_id=stage_id,
                                candidate_commit=expected_commit,
                                ev_ref=ev_ref,
                            )
                            if not ev_valid:
                                s0_override_conflicts.append(f"{iss['id']}: missing verification evidence")
                                history_note = (
                                    f"Controller rejected unverified S0 close with evidence={ev_ref!r}; "
                                    f"kept {existing_iss['status']} ({iss['impact']})"
                                )
                                effective_status = str(existing_iss["status"])
                        elif effective_status != existing_iss["status"]:
                            # Only allow staying open/reopened unless validly closed or approved
                            if effective_status not in (IssueStatus.OPEN.value, IssueStatus.REOPENED.value):
                                effective_status = str(existing_iss["status"])
                    conn.execute(
                        """
                        UPDATE issues
                        SET severity = ?, status = ?, last_seen_round = ?,
                            file_path = ?, line_no = ?, impact = ?,
                            evidence_ref = ?, fix_suggestion = ?, updated_at = ?
                        WHERE project_id = ? AND stage_id = ? AND issue_id = ?
                        """,
                        (
                            effective_severity,
                            effective_status,
                            expected_round,
                            iss["file"],
                            iss["line"],
                            iss["impact"],
                            iss["evidence"],
                            iss["fix"],
                            now,
                            project_id,
                            stage_id,
                            iss["id"],
                        ),
                    )
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO issue_history (
                            project_id, stage_id, issue_id, review_round, candidate_commit,
                            status, evidence_ref, note, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            project_id,
                            stage_id,
                            iss["id"],
                            expected_round,
                            expected_commit,
                            effective_status,
                            iss["evidence"],
                            history_note,
                            now,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO issues (
                            project_id, stage_id, issue_id, severity, status,
                            first_seen_round, last_seen_round, file_path, line_no,
                            impact, evidence_ref, fix_suggestion, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            project_id,
                            stage_id,
                            iss["id"],
                            iss["severity"],
                            iss["status"],
                            expected_round,
                            expected_round,
                            iss["file"],
                            iss["line"],
                            iss["impact"],
                            iss["evidence"],
                            iss["fix"],
                            now,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO issue_history (
                            project_id, stage_id, issue_id, review_round, candidate_commit,
                            status, evidence_ref, note, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            project_id,
                            stage_id,
                            iss["id"],
                            expected_round,
                            expected_commit,
                            iss["status"],
                            iss["evidence"],
                            iss["impact"],
                            now,
                        ),
                    )

            # Query authoritative open issues from DB (so omitted old S0 remains open!)
            open_s0 = conn.execute(
                """
                SELECT issue_id, first_seen_round FROM issues
                WHERE project_id = ? AND stage_id = ? AND severity = ? AND status IN (?, ?)
                ORDER BY issue_id ASC
                """,
                (project_id, stage_id, IssueSeverity.S0.value, IssueStatus.OPEN.value, IssueStatus.REOPENED.value),
            ).fetchall()

            open_s1_s2 = conn.execute(
                """
                SELECT issue_id FROM issues
                WHERE project_id = ? AND stage_id = ? AND severity IN (?, ?) AND status IN (?, ?)
                """,
                (
                    project_id,
                    stage_id,
                    IssueSeverity.S1.value,
                    IssueSeverity.S2.value,
                    IssueStatus.OPEN.value,
                    IssueStatus.REOPENED.value,
                ),
            ).fetchall()

            max_rem = self.get_max_remediation_rounds()
            max_no_prog = self.get_max_no_progress_rounds()
            remediation_count = int(stage["remediation_count"])

            decision = ""
            enqueue_remediation = False
            unlock_downstream = False

            # Each unresolved issue tracks completed remediation attempts independently.
            if s0_override_conflicts:
                decision = "PAUSED:UNAPPROVED_S0_CHANGE"
                conn.execute(
                    """
                    UPDATE stages SET review_round = ?
                    WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                    """,
                    (expected_round, project_id, plan_version, stage_id),
                )
                self._pause_stage_in_tx(
                    conn,
                    project_id=project_id,
                    plan_version=plan_version,
                    stage_id=stage_id,
                    step=StageStep.ANOMALY_PAUSED,
                    pause_source=PauseSource.ANOMALY,
                    reason="; ".join(s0_override_conflicts),
                    error_category=ErrorCategory.CANDIDATE_MISMATCH,
                    restricted_role=RunRole.REVIEWER.value,
                )
            elif open_s0:
                # The v2 column formerly stored one hash over the whole issue list.
                # A map of ID -> first unresolved remediation count survives line
                # changes, omitted issues, restarts and unrelated S0 additions.
                previous = stage["last_s0_fingerprint"] or ""
                starts = json.loads(previous) if previous.startswith("{") else {}
                if previous and not starts:
                    # Carry forward consecutive rounds for existing v2 databases.
                    starts = {
                        row["issue_id"]: max(0, remediation_count - int(stage["no_progress_streak"]) - 1)
                        for row in open_s0 if row["first_seen_round"] < expected_round
                    }
                starts = {r["issue_id"]: starts.get(r["issue_id"], remediation_count) for r in open_s0}
                s0_fp = json.dumps(starts, sort_keys=True)
                streak = remediation_count - min(starts.values())

                if remediation_count >= max_rem:
                    decision = "PAUSED:REMEDIATION_LIMIT"
                    self._pause_stage_in_tx(
                        conn,
                        project_id=project_id,
                        plan_version=plan_version,
                        stage_id=stage_id,
                        step=StageStep.REMEDIATION_EXHAUSTED,
                        pause_source=PauseSource.REMEDIATION_LIMIT,
                        reason=f"Open S0 reached max remediation rounds ({remediation_count}/{max_rem})",
                    )
                elif streak >= max_no_prog:
                    decision = "PAUSED:NO_PROGRESS"
                    conn.execute(
                        """
                        UPDATE stages SET no_progress_streak = ?, last_s0_fingerprint = ?
                        WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                        """,
                        (streak, s0_fp, project_id, plan_version, stage_id),
                    )
                    self._pause_stage_in_tx(
                        conn,
                        project_id=project_id,
                        plan_version=plan_version,
                        stage_id=stage_id,
                        step=StageStep.REMEDIATION_EXHAUSTED,
                        pause_source=PauseSource.REMEDIATION_LIMIT,
                        reason=f"Same S0 showed no substantive progress for {streak} consecutive rounds",
                    )
                else:
                    remediation_count += 1
                    decision = "REMEDIATING"
                    conn.execute(
                        """
                        UPDATE stages
                        SET status = ?, current_step = ?, review_round = ?,
                            remediation_count = ?, no_progress_streak = ?, last_s0_fingerprint = ?,
                            active_run_id = NULL, updated_at = ?
                        WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                        """,
                        (
                            StageStatus.REMEDIATING.value,
                            StageStep.REMEDIATION_QUEUED.value,
                            expected_round,
                            remediation_count,
                            streak,
                            s0_fp,
                            now,
                            project_id,
                            plan_version,
                            stage_id,
                        ),
                    )
                    enqueue_remediation = True
            else:
                # 4. Evidence & Required Tests Gate
                gaps = self._check_evidence_and_tests(
                    conn,
                    project_id=project_id,
                    stage_id=stage_id,
                    candidate_commit=expected_commit,
                    locked_acceptance_ids=json.loads(stage["acceptance_ids_json"]),
                    required_tests=json.loads(stage["required_tests_json"]),
                    reported_acceptance=structured["acceptance"],
                )
                if gaps:
                    decision = "PAUSED:EVIDENCE_GAP"
                    conn.execute(
                        """
                        UPDATE stages SET review_round = ?
                        WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                        """,
                        (expected_round, project_id, plan_version, stage_id),
                    )
                    self._pause_stage_in_tx(
                        conn,
                        project_id=project_id,
                        plan_version=plan_version,
                        stage_id=stage_id,
                        step=StageStep.EVIDENCE_GAP,
                        pause_source=PauseSource.EVIDENCE_GAP,
                        reason="; ".join(gaps),
                    )
                elif open_s1_s2:
                    # 5. Conditional Pass
                    decision = StageStatus.CONDITIONAL_PASSED.value
                    conn.execute(
                        """
                        UPDATE stages
                        SET status = ?, current_step = ?, review_round = ?,
                            no_progress_streak = 0, last_s0_fingerprint = '',
                            active_run_id = NULL, updated_at = ?
                        WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                        """,
                        (
                            StageStatus.CONDITIONAL_PASSED.value,
                            StageStep.VERDICT_COMMITTED.value,
                            expected_round,
                            now,
                            project_id,
                            plan_version,
                            stage_id,
                        ),
                    )
                    unlock_downstream = True
                else:
                    # 6. Full Pass
                    decision = StageStatus.PASSED.value
                    conn.execute(
                        """
                        UPDATE stages
                        SET status = ?, current_step = ?, review_round = ?,
                            no_progress_streak = 0, last_s0_fingerprint = '',
                            active_run_id = NULL, updated_at = ?
                        WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                        """,
                        (
                            StageStatus.PASSED.value,
                            StageStep.VERDICT_COMMITTED.value,
                            expected_round,
                            now,
                            project_id,
                            plan_version,
                            stage_id,
                        ),
                    )
                    unlock_downstream = True

            # A formal decision consumes its round even when the remediation limit pauses the stage.
            if decision in {"PAUSED:NO_PROGRESS", "PAUSED:REMEDIATION_LIMIT"}:
                conn.execute(
                    "UPDATE stages SET review_round = ? WHERE id = ?", (expected_round, stage["id"])
                )
            conn.execute(
                """
                INSERT INTO reviews (
                    project_id, stage_id, candidate_commit, review_round, run_id,
                    verdict_from_model, controller_decision, evidence_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    stage_id,
                    expected_commit,
                    expected_round,
                    run_id,
                    structured["verdict"],
                    decision,
                    evidence_id,
                    now,
                ),
            )
            self._record_event(
                project_id=project_id,
                stage_id=stage_id,
                role=RunRole.REVIEWER.value,
                run_id=run_id,
                event_type="review.verdict_committed",
                payload={"decision": decision, "review_round": expected_round, "candidate_commit": expected_commit},
                evidence_id=evidence_id,
                dedupe_key=f"verdict:{project_id}:{stage_id}:{expected_commit}:{expected_round}",
            )

        if enqueue_remediation and self._has_role_config(project_id, RunRole.DEVELOPER.value):
            self.enqueue_stage(
                project_id=project_id,
                stage_id=stage_id,
                role=RunRole.DEVELOPER.value,
                dispatch_kind=DispatchKind.START,
                plan_version=plan_version,
                dedupe_key=f"remediate:{project_id}:{stage_id}:{remediation_count}",
            )

        if unlock_downstream:
            self._enqueue_unlocked_downstream(project_id, plan_version)

        return {
            "run_id": run_id,
            "stage_id": stage_id,
            "outcome": "verdict_committed",
            "decision": decision,
            "remediation_count": remediation_count,
            "review_round": expected_round,
        }

    def _verified_test(
        self, conn: Any, project_id: str, stage_id: str, candidate_commit: str, test_id: str
    ) -> bool:
        # A matching file alone is insufficient: the developer who produced
        # this candidate must also own the passed test's execution record.
        row = conn.execute(
            """
            SELECT t.evidence_id FROM test_records t
            JOIN candidates c ON c.project_id = t.project_id AND c.commit_sha = t.candidate_commit
            JOIN runs r ON r.run_id = c.run_id AND r.result_evidence_id = t.evidence_id
            JOIN evidence_files e ON e.evidence_id = t.evidence_id AND e.run_id = r.run_id
            WHERE t.project_id = ? AND c.stage_id = ? AND t.candidate_commit = ?
              AND t.test_id = ? AND t.status = 'passed' AND r.role = 'developer'
              AND r.project_id = c.project_id AND r.stage_id = c.stage_id AND r.status = 'succeeded'
            """,
            (project_id, stage_id, candidate_commit, test_id),
        ).fetchone()
        return row is not None and self.evidence.belongs_to(
            row["evidence_id"], project_id=project_id, stage_id=stage_id,
            candidate_commit=candidate_commit, require_commit=True, allowed_kinds={"run_result"},
        )

    def _is_verifiable_evidence(
        self,
        conn: Any,
        *,
        project_id: str,
        stage_id: str,
        candidate_commit: str,
        ev_ref: str,
    ) -> bool:
        if self._verified_test(conn, project_id, stage_id, candidate_commit, ev_ref):
            return True
        return self.evidence.belongs_to(
            ev_ref, project_id=project_id, stage_id=stage_id, candidate_commit=candidate_commit,
            require_commit=True, allowed_kinds={"test_log", "review_evidence"},
        )

    def _check_evidence_and_tests(
        self,
        conn: Any,
        *,
        project_id: str,
        stage_id: str,
        candidate_commit: str,
        locked_acceptance_ids: list[str],
        required_tests: list[str],
        reported_acceptance: list[dict[str, Any]],
    ) -> list[str]:
        gaps: list[str] = []
        acc_by_id = {item["id"]: item for item in reported_acceptance}

        for req_id in locked_acceptance_ids:
            item = acc_by_id.get(req_id)
            if item is None:
                gaps.append(f"Missing locked acceptance item: {req_id}")
                continue
            if item["status"] != "passed":
                gaps.append(f"Acceptance {req_id} not passed (status={item['status']})")
                continue
            ev_ref = str(item["evidence"])
            if not self._is_verifiable_evidence(
                conn,
                project_id=project_id,
                stage_id=stage_id,
                candidate_commit=candidate_commit,
                ev_ref=ev_ref,
            ):
                gaps.append(
                    f"Acceptance {req_id} references unverifiable/mismatched evidence {ev_ref!r} for {stage_id}@{candidate_commit[:8]}"
                )

        for test_id in required_tests:
            test_row = conn.execute(
                """
                SELECT status, evidence_id FROM test_records
                WHERE project_id = ? AND candidate_commit = ? AND test_id = ?
                """,
                (project_id, candidate_commit, test_id),
            ).fetchone()
            if test_row is None:
                gaps.append(f"Required test not run for candidate {candidate_commit[:8]}: {test_id}")
            elif test_row["status"] != "passed":
                gaps.append(f"Required test did not pass: {test_id} (status={test_row['status']})")
            elif not self._verified_test(conn, project_id, stage_id, candidate_commit, test_id):
                gaps.append(
                    f"Required test {test_id} evidence file is missing, tampered, or unbound for {stage_id}@{candidate_commit[:8]}"
                )
        return gaps

    def _enqueue_unlocked_downstream(self, project_id: str, plan_version: int) -> None:
        with self._lock:
            rows = self.db.conn.execute(
                """
                SELECT * FROM stages
                WHERE project_id = ? AND plan_version = ? AND status = ?
                """,
                (project_id, plan_version, StageStatus.PENDING.value),
            ).fetchall()
            to_enqueue: list[str] = []
            for r in rows:
                deps = json.loads(r["depends_on_json"])
                if self._dependencies_satisfied(self.db.conn, project_id, plan_version, deps):
                    to_enqueue.append(str(r["stage_id"]))
        for sid in to_enqueue:
            if self._has_role_config(project_id, RunRole.DEVELOPER.value):
                self.enqueue_stage(
                    project_id=project_id,
                    stage_id=sid,
                    role=RunRole.DEVELOPER.value,
                    dispatch_kind=DispatchKind.START,
                    plan_version=plan_version,
                    dedupe_key=f"auto-start:{project_id}:{plan_version}:{sid}",
                )

    # ------------------------------------------------------------------
    # Scheduler Run Loops (Single-step & Concurrent Pool)
    # ------------------------------------------------------------------

    def run_until_idle(self, *, max_steps: int = 50) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        max_conc = self.get_max_concurrency()
        if max_conc <= 1:
            for _ in range(max_steps):
                dispatched = self.try_dispatch_next()
                if dispatched is None:
                    break
                results.append(self.execute_dispatched_run(dispatched))
            return results

        with ThreadPoolExecutor(max_workers=max_conc) as pool:
            pending: list[Any] = []
            steps = 0
            while steps < max_steps:
                while steps < max_steps:
                    dispatched = self.try_dispatch_next()
                    if dispatched is None:
                        break
                    steps += 1
                    pending.append(pool.submit(self.execute_dispatched_run, dispatched))
                if not pending:
                    break
                # Wait for at least one completed future so newly freed slots/unlocked stages run
                done = [f for f in pending if f.done()]
                if not done:
                    pending[0].result()
                    done = [f for f in pending if f.done()]
                for f in done:
                    pending.remove(f)
                    results.append(f.result())
            for f in pending:
                results.append(f.result())
        return results

    # ------------------------------------------------------------------
    # Recovery after Process Restart (§2.3)
    # ------------------------------------------------------------------

    def recover(self) -> list[dict[str, Any]]:
        actions: list[dict[str, Any]] = []
        with self._lock:
            # 1. Ambiguous in-flight dispatch intents (unknown launch outcome) -> stay PAUSED
            stuck_runs = self.db.conn.execute(
                "SELECT * FROM runs WHERE status IN ('starting', 'running')"
            ).fetchall()
            for r in stuck_runs:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE runs SET status = ? WHERE run_id = ?",
                        (RunStatus.UNKNOWN.value, r["run_id"]),
                    )
                    if not conn.execute(
                        "SELECT 1 FROM stages WHERE active_run_id = ?", (r["run_id"],)
                    ).fetchone():
                        continue  # Preserve a user pause/stop even when the process is uncertain.
                    self._pause_stage_in_tx(
                        conn,
                        project_id=r["project_id"],
                        plan_version=r["plan_version"],
                        stage_id=r["stage_id"],
                        step=StageStep.ANOMALY_PAUSED,
                        pause_source=PauseSource.ANOMALY,
                        reason="Process restarted while run outcome was unknown; keeping workspace lock",
                        error_category=ErrorCategory.PROCESS_CRASH,
                        restricted_role=r["role"],
                    )
                actions.append({"action": "paused_unknown_run", "run_id": r["run_id"], "stage_id": r["stage_id"]})

            # 2. Results already persisted on disk before verdict committed -> commit idempotently
            persisted_stages = self.db.conn.execute(
                """
                SELECT s.*, r.role, r.result_evidence_id
                FROM stages s
                JOIN runs r ON r.run_id = s.active_run_id
                WHERE s.current_step = ? AND r.result_evidence_id IS NOT NULL
                """,
                (StageStep.RESULT_PERSISTED.value,),
            ).fetchall()

            # 3. Candidates registered without review dispatched -> reuse candidate & enqueue review
            candidate_stages = self.db.conn.execute(
                """
                SELECT * FROM stages
                WHERE status = ? AND current_step = ? AND active_candidate_commit IS NOT NULL
                """,
                (StageStatus.REVIEWING.value, StageStep.CANDIDATE_CREATED.value),
            ).fetchall()

            # 4. S0 verdict committed REMEDIATING / REMEDIATION_QUEUED without queued remediation task
            remediation_stages = self.db.conn.execute(
                """
                SELECT * FROM stages
                WHERE status = ? AND current_step = ? AND active_run_id IS NULL
                """,
                (StageStatus.REMEDIATING.value, StageStep.REMEDIATION_QUEUED.value),
            ).fetchall()

            # 5. Passed stages whose unlocked downstream stages were not yet enqueued
            pending_downstream = self.db.conn.execute(
                """
                SELECT * FROM stages
                WHERE status = ? AND pause_source = ''
                """,
                (StageStatus.PENDING.value,),
            ).fetchall()

        for st in persisted_stages:
            if st["role"] == RunRole.REVIEWER.value:
                res = self._commit_review_verdict(
                    project_id=st["project_id"],
                    plan_version=st["plan_version"],
                    stage_id=st["stage_id"],
                    run_id=st["active_run_id"],
                    evidence_id=st["result_evidence_id"],
                )
            else:
                res = self._commit_dev_result(
                    project_id=st["project_id"],
                    plan_version=st["plan_version"],
                    stage_id=st["stage_id"],
                    run_id=st["active_run_id"],
                    evidence_id=st["result_evidence_id"],
                )
            actions.append({"action": "recovered_persisted_result", **res})

        for st in candidate_stages:
            if self._has_role_config(st["project_id"], RunRole.REVIEWER.value):
                qid = self.enqueue_stage(
                    project_id=st["project_id"],
                    stage_id=st["stage_id"],
                    role=RunRole.REVIEWER.value,
                    dispatch_kind=DispatchKind.START,
                    plan_version=st["plan_version"],
                    dedupe_key=f"auto-review:{st['project_id']}:{st['stage_id']}:{st['active_candidate_commit']}",
                )
                if qid is not None:
                    actions.append(
                        {
                            "action": "reused_candidate_enqueued_review",
                            "project_id": st["project_id"],
                            "stage_id": st["stage_id"],
                            "candidate_commit": st["active_candidate_commit"],
                            "queue_id": qid,
                        }
                    )

        for st in remediation_stages:
            if self._has_role_config(st["project_id"], RunRole.DEVELOPER.value):
                qid = self.enqueue_stage(
                    project_id=st["project_id"],
                    stage_id=st["stage_id"],
                    role=RunRole.DEVELOPER.value,
                    dispatch_kind=DispatchKind.START,
                    plan_version=st["plan_version"],
                    dedupe_key=f"remediate:{st['project_id']}:{st['stage_id']}:{st['remediation_count']}",
                )
                if qid is not None:
                    actions.append(
                        {
                            "action": "backfilled_remediation_queue",
                            "project_id": st["project_id"],
                            "stage_id": st["stage_id"],
                            "remediation_count": st["remediation_count"],
                            "queue_id": qid,
                        }
                    )

        for st in pending_downstream:
            deps = json.loads(st["depends_on_json"])
            if not deps:
                continue
            if self._dependencies_satisfied(self.db.conn, st["project_id"], st["plan_version"], deps):
                if self._has_role_config(st["project_id"], RunRole.DEVELOPER.value):
                    qid = self.enqueue_stage(
                        project_id=st["project_id"],
                        stage_id=st["stage_id"],
                        role=RunRole.DEVELOPER.value,
                        dispatch_kind=DispatchKind.START,
                        plan_version=st["plan_version"],
                        dedupe_key=f"auto-start:{st['project_id']}:{st['plan_version']}:{st['stage_id']}",
                    )
                    if qid is not None:
                        actions.append(
                            {
                                "action": "backfilled_downstream_queue",
                                "project_id": st["project_id"],
                                "stage_id": st["stage_id"],
                                "queue_id": qid,
                            }
                        )
        return actions

    # ------------------------------------------------------------------
    # User Control: Pause / Stop / Continue & Quota Recovery Notification
    # ------------------------------------------------------------------

    def pause_stage(self, project_id: str, stage_id: str, *, actor: str = "user", reason: str = "user requested pause", plan_version: int = 1) -> None:
        with self._lock, self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE queue_items SET status = 'cancelled', updated_at = ?
                WHERE project_id = ? AND plan_version = ? AND stage_id = ? AND status = 'queued'
                """,
                (utc_now_iso(), project_id, plan_version, stage_id),
            )
            self._pause_stage_in_tx(
                conn,
                project_id=project_id,
                plan_version=plan_version,
                stage_id=stage_id,
                step=StageStep.USER_PAUSED,
                pause_source=PauseSource.USER,
                reason=reason,
            )
            self._record_event(
                project_id=project_id,
                stage_id=stage_id,
                event_type="user.paused",
                payload={"actor": actor, "reason": reason},
                dedupe_key=f"user-pause:{project_id}:{stage_id}:{uuid.uuid4().hex[:8]}",
            )

    def stop_stage(self, project_id: str, stage_id: str, *, actor: str = "user", reason: str = "user requested stop", plan_version: int = 1) -> dict[str, Any]:
        cancel_requested = True
        terminated = True
        active_run_id: str | None = None
        with self._lock:
            # A pause may have cleared the stage pointer while its process
            # was still running. Resolve the actual outstanding run as well.
            row = self.db.conn.execute(
                """SELECT run_id FROM runs
                   WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                     AND status IN ('starting', 'running', 'unknown')""",
                (project_id, plan_version, stage_id),
            ).fetchone()
            if row:
                active_run_id = str(row["run_id"])
                run_row = self.db.conn.execute(
                    "SELECT status FROM runs WHERE run_id = ?", (active_run_id,)
                ).fetchone()
                handle_pair = self._active_handles.get(active_run_id)
                if handle_pair:
                    provider, handle = handle_pair
                    adapter = self.adapters[provider]
                    c_res = adapter.cancel(handle)
                    cancel_requested = c_res.cancel_requested
                    terminated = c_res.terminated
                elif run_row and run_row["status"] == RunStatus.RUNNING.value:
                    # Running without a live handle: cannot honestly confirm termination
                    cancel_requested = True
                    terminated = False
                elif run_row and run_row["status"] == RunStatus.UNKNOWN.value:
                    cancel_requested = True
                    terminated = False

            with self.db.transaction() as conn:
                now = utc_now_iso()
                conn.execute(
                    """
                    UPDATE queue_items SET status = 'cancelled', updated_at = ?
                    WHERE project_id = ? AND plan_version = ? AND stage_id = ? AND status = 'queued'
                    """,
                    (now, project_id, plan_version, stage_id),
                )
                if active_run_id:
                    conn.execute(
                        """
                        UPDATE runs
                        SET cancel_requested = ?, termination_confirmed = ?,
                            status = ?, ended_at = ?
                        WHERE run_id = ?
                        """,
                        (
                            1 if cancel_requested else 0,
                            1 if terminated else 0,
                            RunStatus.CANCELLED.value if terminated else RunStatus.UNKNOWN.value,
                            now if terminated else None,
                            active_run_id,
                        ),
                    )
                    if terminated:
                        conn.execute(
                            "DELETE FROM workspace_locks WHERE run_id = ?",
                            (active_run_id,),
                        )
                        self._active_handles.pop(active_run_id, None)
                self._pause_stage_in_tx(
                    conn,
                    project_id=project_id,
                    plan_version=plan_version,
                    stage_id=stage_id,
                    step=StageStep.USER_STOPPED,
                    pause_source=PauseSource.USER,
                    reason=reason,
                )
                self._record_event(
                    project_id=project_id,
                    stage_id=stage_id,
                    run_id=active_run_id or "",
                    event_type="user.stopped",
                    payload={
                        "actor": actor,
                        "reason": reason,
                        "cancel_requested": cancel_requested,
                        "termination_confirmed": terminated,
                    },
                    dedupe_key=f"user-stop:{project_id}:{stage_id}:{uuid.uuid4().hex[:8]}",
                )
        return {
            "stage_id": stage_id,
            "cancel_requested": cancel_requested,
            "termination_confirmed": terminated,
        }

    def continue_stage(
        self,
        project_id: str,
        stage_id: str,
        *,
        role: str | None = None,
        dispatch_kind: DispatchKind = DispatchKind.RETRY,
        actor: str = "user",
        plan_version: int = 1,
    ) -> int | None:
        with self._lock, self.db.transaction() as conn:
            st = conn.execute(
                "SELECT * FROM stages WHERE project_id = ? AND plan_version = ? AND stage_id = ?",
                (project_id, plan_version, stage_id),
            ).fetchone()
            if not st:
                raise KeyError(f"Unknown stage {project_id}/{stage_id}")
            if st["status"] != StageStatus.PAUSED.value or st["current_step"] == StageStep.QUEUED.value:
                return None
            if conn.execute(
                """SELECT 1 FROM runs WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                   AND status IN ('starting', 'running', 'unknown')""",
                (project_id, plan_version, stage_id),
            ).fetchone():
                return None
            target_role = role or str(st["restricted_role"] or (RunRole.REVIEWER.value if st["active_candidate_commit"] else RunRole.DEVELOPER.value))
            conn.execute(
                """
                UPDATE stages
                SET pause_source = '', pause_reason = '', current_step = ?, updated_at = ?
                WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                """,
                (StageStep.QUEUED.value, utc_now_iso(), project_id, plan_version, stage_id),
            )
            self._record_event(
                project_id=project_id,
                stage_id=stage_id,
                role=target_role,
                event_type="user.continued",
                payload={"actor": actor, "dispatch_kind": dispatch_kind.value},
                dedupe_key=f"user-continue:{project_id}:{stage_id}:{uuid.uuid4().hex[:8]}",
            )
        return self.enqueue_stage(
            project_id=project_id,
            stage_id=stage_id,
            role=target_role,
            dispatch_kind=dispatch_kind,
            plan_version=plan_version,
            dedupe_key=f"manual-continue:{project_id}:{plan_version}:{stage_id}:{st['pause_epoch']}",
        )

    def notify_quota_recovered(self, provider: str, notification_key: str) -> dict[str, Any]:
        """Handle shared quota recovery notification idempotently.

        - Only affects stages paused with pause_source == 'quota'.
        - NEVER restarts user-paused/stopped stages or billing/anomaly pauses.
        - Auto-recovery projects enqueue at most ONCE even on duplicate notifications.
        - Manual-recovery projects stay paused awaiting user 'continue_stage'.
        """
        auto_targets: list[tuple[str, int, str, str, str]] = []
        manual_waiting: list[str] = []
        with self._lock, self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO quota_notifications (
                    notification_id, provider, dedupe_key, status, created_at
                ) VALUES (?, ?, ?, 'processing', ?)
                """,
                (f"qn-{uuid.uuid4().hex[:10]}", provider, notification_key, utc_now_iso()),
            )
            if cur.rowcount == 0:
                return {"duplicate": True, "auto_enqueued": [], "manual_waiting": []}

            paused = conn.execute(
                """
                SELECT s.*, p.quota_recovery_policy
                FROM stages s
                JOIN projects p ON p.project_id = s.project_id
                WHERE s.status = ? AND s.pause_source = ?
                """,
                (StageStatus.PAUSED.value, PauseSource.QUOTA.value),
            ).fetchall()

            for st in paused:
                pid = str(st["project_id"])
                sid = str(st["stage_id"])
                pver = int(st["plan_version"])
                role = str(st["restricted_role"] or RunRole.DEVELOPER.value)
                try:
                    rcfg = self.get_role_config(pid, role)
                except KeyError:
                    continue
                if rcfg.provider != provider:
                    continue
                if st["quota_recovery_policy"] == QuotaRecoveryPolicy.AUTO.value:
                    dkey = f"quota-auto:{pid}:{pver}:{sid}:{role}:{st['pause_epoch']}"
                    auto_targets.append((pid, pver, sid, role, dkey))
                else:
                    conn.execute(
                        """
                        UPDATE stages SET pause_reason = ?, updated_at = ?
                        WHERE project_id = ? AND plan_version = ? AND stage_id = ?
                        """,
                        (
                            f"Quota recovered for {provider}; awaiting manual confirmation to continue",
                            utc_now_iso(),
                            pid,
                            pver,
                            sid,
                        ),
                    )
                    manual_waiting.append(f"{pid}/{sid}")

            conn.execute(
                """
                UPDATE quota_notifications SET status = 'done', affected_projects_json = ?
                WHERE dedupe_key = ?
                """,
                (json.dumps([t[0] for t in auto_targets] + manual_waiting), notification_key),
            )

        enqueued_ids: list[str] = []
        for pid, pver, sid, role, dkey in auto_targets:
            qid = self.enqueue_stage(
                project_id=pid,
                stage_id=sid,
                role=role,
                dispatch_kind=DispatchKind.RETRY,
                plan_version=pver,
                dedupe_key=dkey,
            )
            if qid is not None:
                enqueued_ids.append(f"{pid}/{sid}")

        return {
            "duplicate": False,
            "auto_enqueued": enqueued_ids,
            "manual_waiting": manual_waiting,
        }

    # ------------------------------------------------------------------
    # Query / Status Snapshots
    # ------------------------------------------------------------------

    def get_stage(self, project_id: str, stage_id: str, plan_version: int = 1) -> dict[str, Any]:
        row = self.db.conn.execute(
            "SELECT * FROM stages WHERE project_id = ? AND plan_version = ? AND stage_id = ?",
            (project_id, plan_version, stage_id),
        ).fetchone()
        if not row:
            raise KeyError(f"Unknown stage {project_id}/{stage_id}")
        return dict(row)

    def get_issues(self, project_id: str, stage_id: str | None = None) -> list[dict[str, Any]]:
        if stage_id:
            rows = self.db.conn.execute(
                "SELECT * FROM issues WHERE project_id = ? AND stage_id = ? ORDER BY first_seen_round, issue_id",
                (project_id, stage_id),
            ).fetchall()
        else:
            rows = self.db.conn.execute(
                "SELECT * FROM issues WHERE project_id = ? ORDER BY stage_id, first_seen_round, issue_id",
                (project_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_status_summary(self) -> dict[str, Any]:
        placeholders = ",".join("?" for _ in ACTIVE_RUN_STATUSES)
        active = self.db.conn.execute(
            f"SELECT COUNT(*) AS c FROM runs WHERE status IN ({placeholders})",
            ACTIVE_RUN_STATUSES,
        ).fetchone()["c"]
        queued = self.db.conn.execute(
            "SELECT COUNT(*) AS c FROM queue_items WHERE status = 'queued'"
        ).fetchone()["c"]
        stages = [
            dict(r)
            for r in self.db.conn.execute(
                "SELECT project_id, stage_id, status, current_step, remediation_count, review_round, pause_source, pause_reason FROM stages ORDER BY project_id, stage_id"
            ).fetchall()
        ]
        locks = [dict(r) for r in self.db.conn.execute("SELECT * FROM workspace_locks").fetchall()]
        return {
            "max_concurrency": self.get_max_concurrency(),
            "active_runs": int(active),
            "queued_items": int(queued),
            "workspace_locks": locks,
            "stages": stages,
        }
