from __future__ import annotations

import hashlib
import json
import math
import queue
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from devflow.adapter import AgentAdapter
from devflow.models import (
    READONLY_ROLES,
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
from devflow.process_env import (
    build_sanitized_env,
    hash_session_ref,
    resolve_codex_binary,
    terminate_process_tree,
)
from devflow.redaction import redact_text
from devflow.schema import REVIEW_SCHEMA_VERSION

REVIEW_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "stage_id",
        "candidate_commit",
        "review_round",
        "acceptance",
        "issues",
        "verdict",
    ],
    "properties": {
        "schema_version": {"type": "integer", "enum": [REVIEW_SCHEMA_VERSION]},
        "stage_id": {"type": "string"},
        "candidate_commit": {"type": "string"},
        "review_round": {"type": "integer"},
        "acceptance": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "status", "evidence"],
                "properties": {
                    "id": {"type": "string"},
                    "status": {"type": "string", "enum": ["passed", "failed", "blocked", "not_run"]},
                    "evidence": {"type": "string"},
                },
            },
        },
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "severity", "status", "file", "line", "impact", "evidence", "fix"],
                "properties": {
                    "id": {"type": "string"},
                    "severity": {"type": "string", "enum": ["S0", "S1", "S2"]},
                    "status": {
                        "type": "string",
                        "enum": ["open", "reverified_closed", "reopened", "accepted_risk"],
                    },
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "impact": {"type": "string"},
                    "evidence": {"type": "string"},
                    "fix": {"type": "string"},
                },
            },
        },
        "verdict": {
            "type": "string",
            "enum": ["pass", "conditional_pass", "remediate", "pause"],
        },
    },
}


@dataclass
class _CodexRunState:
    request: RunRequest
    proc: subprocess.Popen[str]
    temp_dir: tempfile.TemporaryDirectory[str]
    schema_path: Path
    output_path: Path
    pre_head: str = ""
    pre_status: str = ""
    events: list[AgentEvent] = field(default_factory=list)
    terminal_event: str | None = None
    session_id: str | None = None
    usage: dict[str, Any] | None = None
    stderr_text: str = ""
    stderr_chunks: list[str] = field(default_factory=list)
    stderr_thread: threading.Thread | None = None
    timed_out: bool = False
    cancelled: bool = False
    required_step_denied: bool = False
    cmd_succeeded: int = 0
    cmd_failed: int = 0
    cmd_denied: int = 0
    diff_inspected: bool = False
    event_seq: int = 0
    error_message: str = ""


def _git_snapshot(workspace: str) -> tuple[str, str]:
    env = build_sanitized_env()
    h = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        shell=False,
        timeout=15,
        check=False,
    )
    s = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        shell=False,
        timeout=15,
        check=False,
    )
    return h.stdout.strip(), s.stdout.strip()


class CodexAdapter(AgentAdapter):
    """Official Codex CLI adapter (P0-verified ChatGPT subscription + app-server probe)."""

    provider = "codex"

    def __init__(self, binary_path: str | Path | None = None) -> None:
        self._binary = Path(binary_path) if binary_path else resolve_codex_binary()
        self._env = build_sanitized_env()
        self._lock = threading.Lock()
        self._runs: dict[str, _CodexRunState] = {}
        self._cached_version: str | None = None
        self._cached_models: tuple[str, ...] = ()
        self._cached_efforts: tuple[str, ...] = ()
        self._cached_caps: AdapterCapabilities | None = None
        self._last_fingerprint: str = ""
        self._role_sessions: dict[tuple[str, str, str], str] = {}

    def _ensure_binary(self) -> Path:
        if self._binary is None or not self._binary.is_file():
            raise FileNotFoundError("Codex native CLI binary not found")
        return self._binary

    def _probe_app_server(self, *, timeout_seconds: float = 20) -> dict[str, Any]:
        exe = self._ensure_binary()
        proc = subprocess.Popen(
            [str(exe), "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._env,
            shell=False,
        )
        stdout_q: queue.Queue[str | None] = queue.Queue()
        stderr_chunks: list[str] = []

        def _drain_stdout() -> None:
            try:
                if proc.stdout is not None:
                    for line in proc.stdout:
                        stdout_q.put(line)
            finally:
                stdout_q.put(None)

        def _drain_stderr() -> None:
            if proc.stderr is not None:
                for chunk in iter(lambda: proc.stderr.read(4096), ""):
                    stderr_chunks.append(chunk)

        t_out = threading.Thread(target=_drain_stdout, daemon=True)
        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_out.start()
        t_err.start()

        def rpc(req_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
            assert proc.stdin is not None
            msg = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            proc.stdin.write(msg + "\n")
            proc.stdin.flush()
            deadline = time.monotonic() + timeout_seconds
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"codex app-server RPC {method} timed out after {timeout_seconds}s")
                try:
                    line = stdout_q.get(timeout=remaining)
                except queue.Empty as exc:
                    raise TimeoutError(f"codex app-server RPC {method} timed out after {timeout_seconds}s") from exc
                if line is None:
                    break
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("id") == req_id:
                    return obj
            raise TimeoutError(f"codex app-server RPC {method} ended without response")

        try:
            init = rpc(1, "initialize", {"clientInfo": {"name": "ai-devflow", "version": "0.2.0"}})
            if "result" not in init:
                raise RuntimeError("codex app-server initialize failed")
            assert proc.stdin is not None
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n")
            proc.stdin.flush()
            account = rpc(2, "account/read", {})
            limits = rpc(3, "account/rateLimits/read", {})
            models = rpc(4, "model/list", {})
            return {
                "account": account.get("result", {}).get("account", {}),
                "limits": limits.get("result", {}),
                "models": models.get("result", {}).get("data", []),
            }
        finally:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3)
            except Exception:
                terminate_process_tree(proc.pid)
            t_out.join(timeout=1)
            t_err.join(timeout=1)

    def check_available(self) -> AvailabilityResult:
        if self._binary is None or not self._binary.is_file():
            return AvailabilityResult(installed="no", version=None, reason="codex binary not found")
        try:
            proc = subprocess.run(
                [str(self._binary), "--version"],
                env=self._env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                timeout=10,
                check=False,
            )
            if proc.returncode != 0:
                return AvailabilityResult(
                    installed="unknown",
                    version=None,
                    reason=redact_text((proc.stderr or proc.stdout).strip()),
                )
            version = (proc.stdout or proc.stderr).strip()
            self._cached_version = version
            return AvailabilityResult(installed="yes", version=version, reason="ok")
        except Exception as exc:
            return AvailabilityResult(installed="unknown", version=None, reason=str(exc))

    def _update_capabilities_from_models(self, models: list[dict[str, Any]]) -> None:
        model_ids: list[str] = []
        efforts: set[str] = set()
        per_model_efforts: dict[str, tuple[str, ...]] = {}
        for entry in models:
            if not isinstance(entry, dict):
                continue
            mid = entry.get("model") or entry.get("id")
            if not isinstance(mid, str) or not mid:
                continue
            model_ids.append(mid)
            m_efforts: list[str] = []
            for eff in entry.get("supportedReasoningEfforts") or []:
                if isinstance(eff, dict) and isinstance(eff.get("reasoningEffort"), str):
                    ev = eff["reasoningEffort"]
                    efforts.add(ev)
                    m_efforts.append(ev)
            per_model_efforts[mid] = tuple(m_efforts)
        self._cached_models = tuple(model_ids)
        self._cached_efforts = tuple(sorted(efforts))
        self._cached_caps = AdapterCapabilities(
            supported_models=self._cached_models,
            reasoning_efforts=self._cached_efforts,
            structured_output=True,
            terminal_event=True,
            session_resume=True,
            cancel=True,
            readonly_enforcement=True,
            evidence="codex app-server model/list",
            model_reasoning_efforts=per_model_efforts,
        )

    def get_capabilities(self) -> AdapterCapabilities:
        if self._cached_caps is not None:
            return self._cached_caps
        try:
            probe = self._probe_app_server()
            self._update_capabilities_from_models(probe["models"])
            assert self._cached_caps is not None
            return self._cached_caps
        except Exception as exc:
            return AdapterCapabilities(
                supported_models=(),
                reasoning_efforts=(),
                structured_output=False,
                terminal_event=False,
                session_resume=False,
                cancel=True,
                readonly_enforcement=True,
                evidence=f"probe_failed:{type(exc).__name__}:{exc}",
            )

    def check_auth(self, role_config: RoleConfig) -> AuthCheckResult:
        try:
            probe = self._probe_app_server()
        except Exception as exc:
            return AuthCheckResult(
                auth_status="unknown",
                billing_source="unknown",
                overage_risk=None,
                quota_status="unknown",
                reason=f"codex app-server probe failed: {type(exc).__name__}: {exc}",
            )

        self._update_capabilities_from_models(probe["models"])
        acct = probe["account"] or {}
        limits = probe["limits"] or {}
        rl = limits.get("rateLimits") or {}
        credits = rl.get("credits") or {}
        primary = rl.get("primary") or {}

        acct_type = str(acct.get("type") or "")
        plan_type = str(acct.get("planType") or rl.get("planType") or "")
        raw_acct_id = str(limits.get("accountId") or acct.get("email") or "")
        acct_hash = hashlib.sha256(raw_acct_id.encode("utf-8")).hexdigest()[:12] if raw_acct_id else "unknown"

        used_pct = primary.get("usedPercent")
        resets_at = str(primary.get("resetsAt")) if primary.get("resetsAt") is not None else None
        has_credits = credits.get("hasCredits")
        unlimited = credits.get("unlimited")
        ordinary_allowed = limits.get("ordinaryUsageAllowed")
        rate_limit_reached = rl.get("rateLimitReachedType")
        spend_reached = rl.get("spendControlReached")

        fp = hashlib.sha256(
            json.dumps(
                {
                    "provider": self.provider,
                    "acct": acct_hash,
                    "plan": plan_type,
                    "model": role_config.model,
                    "effort": role_config.reasoning_effort,
                    "version": self._cached_version or "",
                    "readonly": role_config.readonly or role_config.role in READONLY_ROLES,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:16]
        fp_changed = bool(self._last_fingerprint and self._last_fingerprint != fp)
        self._last_fingerprint = fp

        # Redacted evidence — NEVER store raw email or accountId
        ev = {
            "account_ref": f"acct-{acct_hash}",
            "auth_type": acct_type,
            "plan_type": plan_type,
            "cli_version": self._cached_version,
            "used_percent": used_pct,
            "window_duration_mins": primary.get("windowDurationMins"),
            "has_credits": has_credits,
            "unlimited": unlimited,
            "ordinary_usage_allowed": ordinary_allowed,
            "spend_control_reached": spend_reached,
            "rate_limit_reached_type": rate_limit_reached,
            "config_fingerprint": fp,
            "revalidated_due_to_change": fp_changed,
        }

        if acct_type != "chatgpt":
            return AuthCheckResult(
                auth_status="authenticated" if acct_type else "unauthenticated",
                billing_source="unknown",
                overage_risk=None,
                quota_status="unknown",
                reason=f"Expected ChatGPT subscription login, got {acct_type!r}",
                evidence=ev,
                resets_at=resets_at,
            )

        overage_risk: bool | None
        if has_credits is False and unlimited is False:
            overage_risk = False
        elif has_credits is True or unlimited is True:
            overage_risk = True
        else:
            overage_risk = None

        # Collect ALL rate-limit windows (primary, secondary, and rateLimitsByLimitId) — R05: reject incomplete/out-of-range windows!
        window_usages: list[tuple[str, float]] = []
        has_unknown_window = False
        for win_name in ("primary", "secondary"):
            w = rl.get(win_name)
            if isinstance(w, dict):
                pct = w.get("usedPercent")
                if (
                    isinstance(pct, (int, float))
                    and not isinstance(pct, bool)
                    and math.isfinite(float(pct))
                    and float(pct) >= 0.0
                ):
                    window_usages.append((win_name, float(pct)))
                else:
                    has_unknown_window = True
        by_limit = limits.get("rateLimitsByLimitId")
        if isinstance(by_limit, dict):
            for lim_id, lim_obj in by_limit.items():
                if not isinstance(lim_obj, dict):
                    continue
                for win_name in ("primary", "secondary"):
                    w = lim_obj.get(win_name)
                    if isinstance(w, dict):
                        pct = w.get("usedPercent")
                        if (
                            isinstance(pct, (int, float))
                            and not isinstance(pct, bool)
                            and math.isfinite(float(pct))
                            and float(pct) >= 0.0
                        ):
                            window_usages.append((f"{lim_id}.{win_name}", float(pct)))
                        else:
                            has_unknown_window = True
                if lim_obj.get("rateLimitReachedType") is not None or lim_obj.get("spendControlReached") is True:
                    rate_limit_reached = lim_obj.get("rateLimitReachedType") or "limit_reached"

        used_pct = primary.get("usedPercent")
        exhausted_windows = [name for name, pct in window_usages if pct >= 100.0]
        if ordinary_allowed is False or rate_limit_reached is not None or spend_reached is True or exhausted_windows:
            quota_status = "exhausted"
            reason = (
                f"Codex subscription window exhausted: {exhausted_windows}"
                if exhausted_windows
                else "Codex subscription rate limit or spend control reached"
            )
        elif has_unknown_window or not window_usages:
            quota_status = "unknown"
            reason = "One or more declared Codex quota windows lack valid non-negative usedPercent"
        else:
            quota_status = "available"
            reason = f"ChatGPT subscription active (used={used_pct}%), zero extra credits"

        return AuthCheckResult(
            auth_status="authenticated",
            billing_source="subscription",
            overage_risk=overage_risk,
            quota_status=quota_status,
            reason=reason,
            evidence=ev,
            resets_at=resets_at,
        )

    def _build_command(
        self,
        request: RunRequest,
        *,
        schema_path: Path,
        output_path: Path,
        resume_session_id: str | None,
    ) -> list[str]:
        exe = str(self._ensure_binary())
        effective_readonly = request.role_config.readonly or request.role_config.role in READONLY_ROLES
        sandbox = "read-only" if effective_readonly else "workspace-write"
        args = [
            exe,
            "exec",
            "--json",
            "--ignore-user-config",
            "--ignore-rules",
            "-s",
            sandbox,
            "-c",
            'approval_policy="never"',
            "-c",
            'forced_login_method="chatgpt"',
            "-c",
            'model_provider="openai"',
            "-c",
            'windows.sandbox="unelevated"',
            "-m",
            request.role_config.model,
            "-c",
            f'model_reasoning_effort="{request.role_config.reasoning_effort}"',
            "-C",
            request.authorized_workspace,
            "--output-schema",
            str(schema_path),
            "-o",
            str(output_path),
        ]
        if resume_session_id:
            args.extend(["resume", resume_session_id, "-"])
        else:
            args.append("-")
        return args

    def _launch(self, request: RunRequest, resume_session_id: str | None) -> RunHandle:
        role_key = (request.project_id, request.stage_id, request.role_config.role)
        # Enforce strict session isolation across roles
        if resume_session_id:
            for other_key, sid in self._role_sessions.items():
                if sid == resume_session_id and other_key != role_key:
                    raise RuntimeError(f"Cross-role session reuse blocked: {other_key} -> {role_key}")

        temp_dir = tempfile.TemporaryDirectory(prefix="devflow-codex-")
        td = Path(temp_dir.name)
        schema_path = td / "output_schema.json"
        output_path = td / "last_message.json"
        schema_obj = request.metadata.get("json_schema") or REVIEW_JSON_SCHEMA
        schema_path.write_text(json.dumps(schema_obj, ensure_ascii=False, indent=2), encoding="utf-8")

        pre_head, pre_status = _git_snapshot(request.authorized_workspace)
        cmd = self._build_command(
            request,
            schema_path=schema_path,
            output_path=output_path,
            resume_session_id=resume_session_id,
        )
        proc = subprocess.Popen(
            cmd,
            cwd=request.authorized_workspace,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._env,
            shell=False,
        )
        assert proc.stdin is not None
        proc.stdin.write(request.prompt)
        proc.stdin.close()

        state = _CodexRunState(
            request=request,
            proc=proc,
            temp_dir=temp_dir,
            schema_path=schema_path,
            output_path=output_path,
            pre_head=pre_head,
            pre_status=pre_status,
        )

        def _drain_stderr() -> None:
            if proc.stderr is not None:
                for chunk in iter(lambda: proc.stderr.read(4096), ""):
                    state.stderr_chunks.append(chunk)

        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_err.start()
        state.stderr_thread = t_err

        handle = RunHandle(run_id=request.run_id, provider=self.provider, session_id=resume_session_id, pid=proc.pid)
        with self._lock:
            self._runs[request.run_id] = state
        return handle

    def start(self, request: RunRequest) -> RunHandle:
        return self._launch(request, None)

    def resume(self, request: RunRequest, session_id: str) -> RunHandle:
        return self._launch(request, session_id)

    def stream_events(self, handle: RunHandle) -> Iterator[AgentEvent]:
        with self._lock:
            state = self._runs.get(handle.run_id)
        if state is None or state.proc.stdout is None:
            return

        deadline = time.monotonic() + state.request.role_config.timeout_seconds
        timer = threading.Timer(
            max(1.0, state.request.role_config.timeout_seconds),
            lambda: self._on_timeout(state),
        )
        timer.daemon = True
        timer.start()
        try:
            for line in state.proc.stdout:
                if time.monotonic() > deadline:
                    self._on_timeout(state)
                    break
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                ev_type = str(obj.get("type") or "")
                state.event_seq += 1
                if ev_type == "thread.started":
                    tid = obj.get("thread_id")
                    if isinstance(tid, str) and tid:
                        state.session_id = tid
                        handle.session_id = tid
                        role_key = (state.request.project_id, state.request.stage_id, state.request.role_config.role)
                        self._role_sessions[role_key] = tid
                    ev = AgentEvent(
                        state.event_seq,
                        "started",
                        {"session_ref": hash_session_ref(state.session_id)},
                        dedupe_key=f"{handle.run_id}:seq:{state.event_seq}",
                    )
                elif ev_type == "turn.completed":
                    state.terminal_event = "turn.completed"
                    if isinstance(obj.get("usage"), dict):
                        state.usage = obj["usage"]
                    ev = AgentEvent(
                        state.event_seq,
                        "completed",
                        {"terminal": "turn.completed", "usage": state.usage},
                        dedupe_key=f"{handle.run_id}:seq:{state.event_seq}",
                    )
                elif ev_type == "turn.failed":
                    state.terminal_event = "turn.failed"
                    state.error_message = redact_text(str(obj.get("error") or "turn.failed"))
                    ev = AgentEvent(
                        state.event_seq,
                        "failed",
                        {"terminal": "turn.failed", "error": state.error_message},
                        dedupe_key=f"{handle.run_id}:seq:{state.event_seq}",
                    )
                elif ev_type == "item.completed":
                    item = obj.get("item") or {}
                    item_type = str(item.get("type") or "")
                    exit_code = item.get("exit_code")
                    item_status = str(item.get("status") or "")
                    agg_out = str(item.get("aggregated_output") or "")
                    cmd_text = str(item.get("command") or "")
                    denied = False
                    if item_type == "command_execution":
                        if item_status == "completed" and (exit_code is None or exit_code == 0):
                            state.cmd_succeeded += 1
                            cmd_low = cmd_text.lower()
                            cand_sha = (state.request.candidate_commit or "").lower()
                            base_sha = (state.request.base_commit or "").lower()
                            mentions_diff = "git diff" in cmd_low or "git show" in cmd_low
                            mentions_target = (
                                (not cand_sha and mentions_diff)
                                or (cand_sha and (cand_sha[:7] in cmd_low or cand_sha in cmd_low))
                                or (base_sha and base_sha[:7] in cmd_low)
                            )
                            if mentions_diff and mentions_target:
                                state.diff_inspected = True
                        elif item_status == "failed" or (isinstance(exit_code, int) and exit_code != 0):
                            state.cmd_failed += 1
                            low = agg_out.lower()
                            if any(tok in low for tok in ("permission denied", "access denied", "rejected", "blocked")):
                                denied = True
                                state.cmd_denied += 1
                    ev = AgentEvent(
                        state.event_seq,
                        "tool_denied" if denied else ("tool_result" if item_type == "command_execution" else "progress"),
                        {
                            "item_type": item_type,
                            "status": item.get("status"),
                            "exit_code": exit_code,
                            "command": redact_text(cmd_text)[:200] if cmd_text else "",
                        },
                        required_step=denied,
                        denied=denied,
                        dedupe_key=f"{handle.run_id}:seq:{state.event_seq}",
                    )
                else:
                    ev = AgentEvent(
                        state.event_seq,
                        "progress",
                        {"raw_type": ev_type},
                        dedupe_key=f"{handle.run_id}:seq:{state.event_seq}",
                    )
                state.events.append(ev)
                yield ev
        finally:
            timer.cancel()

    def _on_timeout(self, state: _CodexRunState) -> None:
        if state.proc.poll() is None:
            state.timed_out = True
            terminate_process_tree(state.proc.pid)

    def cancel(self, handle: RunHandle) -> CancelResult:
        with self._lock:
            state = self._runs.get(handle.run_id)
        if state is None:
            return CancelResult(cancel_requested=True, terminated=True, reason="not_found")
        state.cancelled = True
        ok, reason = terminate_process_tree(state.proc.pid)
        return CancelResult(cancel_requested=True, terminated=ok, reason=reason)

    def collect_result(self, handle: RunHandle) -> AgentResult:
        with self._lock:
            state = self._runs.pop(handle.run_id, None)
        if state is None:
            return AgentResult(
                run_id=handle.run_id,
                exit_code=1,
                terminal_event=None,
                structured_output=None,
                raw_output=None,
                session_id=handle.session_id,
                error_category=ErrorCategory.PROCESS_CRASH,
                error_message="Missing Codex run state",
            )
        try:
            exit_code = state.proc.wait(timeout=15)
            if state.stderr_thread is not None:
                state.stderr_thread.join(timeout=2)
            stderr = "".join(state.stderr_chunks)
            state.stderr_text = redact_text(stderr)

            raw_output: str | None = None
            structured: dict[str, Any] | None = None
            if state.output_path.is_file():
                raw_output = state.output_path.read_text(encoding="utf-8", errors="replace").strip()
                try:
                    parsed = json.loads(raw_output)
                    if isinstance(parsed, dict):
                        structured = parsed
                except json.JSONDecodeError:
                    structured = None

            err_cat = ErrorCategory.NONE
            err_msg = state.error_message
            if state.timed_out:
                err_cat = ErrorCategory.TIMEOUT
                err_msg = f"Codex run timed out after {state.request.role_config.timeout_seconds}s"
            elif state.cancelled:
                err_cat = ErrorCategory.PROCESS_CRASH
                err_msg = "Codex run cancelled"
            else:
                # Verify read-only role did not mutate repository HEAD or working tree
                effective_readonly = state.request.role_config.readonly or state.request.role_config.role in READONLY_ROLES
                if effective_readonly:
                    post_head, post_status = _git_snapshot(state.request.authorized_workspace)
                    if post_head != state.pre_head or post_status != state.pre_status:
                        err_cat = ErrorCategory.WORKSPACE_CONFLICT
                        err_msg = "Read-only Codex reviewer mutated repository state"

            # R04: For read-only reviewers bound to a candidate, require an actual successful diff inspection!
            effective_readonly = state.request.role_config.readonly or state.request.role_config.role in READONLY_ROLES
            missing_diff_inspection = (
                effective_readonly
                and bool(state.request.candidate_commit)
                and not state.diff_inspected
            )
            required_denied = (
                (state.cmd_denied > 0 and state.cmd_succeeded == 0)
                or (state.cmd_failed > 0 and state.cmd_succeeded == 0)
                or missing_diff_inspection
            )
            state.required_step_denied = required_denied
            if required_denied and err_cat == ErrorCategory.NONE:
                err_cat = ErrorCategory.REQUIRED_STEP_DENIED
                err_msg = err_msg or (
                    "Codex reviewer completed without successfully inspecting candidate diff"
                    if missing_diff_inspection
                    else "Codex reviewer failed all attempted inspection commands"
                )

            return AgentResult(
                run_id=state.request.run_id,
                exit_code=exit_code,
                terminal_event=state.terminal_event,
                structured_output=structured,
                raw_output=raw_output,
                session_id=state.session_id,
                error_category=err_cat,
                error_message=err_msg,
                usage=state.usage,
                required_step_denied=required_denied,
            )
        finally:
            state.temp_dir.cleanup()
