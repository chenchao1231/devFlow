from __future__ import annotations

import hashlib
import json
import math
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
    resolve_agy_binary,
    terminate_process_tree,
)
from devflow.redaction import redact_text
from devflow.schema import DEV_SCHEMA_VERSION, extract_antigravity_result

DEV_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "stage_id",
        "base_commit",
        "candidate_commit",
        "summary",
        "changed_files",
        "tests_run",
        "status",
    ],
    "properties": {
        "schema_version": {"type": "integer", "enum": [DEV_SCHEMA_VERSION]},
        "stage_id": {"type": "string"},
        "base_commit": {"type": "string"},
        "candidate_commit": {"type": "string"},
        "summary": {"type": "string"},
        "changed_files": {"type": "array", "items": {"type": "string"}},
        "tests_run": {"type": "object"},
        "status": {"type": "string", "enum": ["completed", "blocked", "failed"]},
    },
}


@dataclass
class _AgyRunState:
    request: RunRequest
    proc: subprocess.Popen[str]
    temp_dir: tempfile.TemporaryDirectory[str]
    raw_events: list[dict[str, Any]] = field(default_factory=list)
    session_id: str | None = None
    event_seq: int = 0
    timed_out: bool = False
    cancelled: bool = False
    required_step_denied: bool = False
    stderr_text: str = ""
    stderr_chunks: list[str] = field(default_factory=list)
    stderr_thread: threading.Thread | None = None
    usage: dict[str, Any] | None = None


class AgyAdapter(AgentAdapter):
    """Official Antigravity CLI adapter (P0-verified OAuth + useG1Credits=false)."""

    provider = "antigravity"

    def __init__(
        self,
        binary_path: str | Path | None = None,
        *,
        guard_dirs: list[str | Path] | None = None,
    ) -> None:
        self._binary = Path(binary_path) if binary_path else resolve_agy_binary()
        self._guard_dirs = [str(Path(p)) for p in (guard_dirs or [])]
        self._env = build_sanitized_env()
        self._lock = threading.Lock()
        self._runs: dict[str, _AgyRunState] = {}
        self._cached_version: str | None = None
        self._cached_caps: AdapterCapabilities | None = None
        self._last_fingerprint: str = ""
        self._last_account_ref: str = ""
        self._last_version_for_caps: str = ""
        self._role_sessions: dict[tuple[str, str, str], str] = {}

    def _ensure_binary(self) -> Path:
        if self._binary is None or not self._binary.is_file():
            raise FileNotFoundError("Antigravity agy.exe binary not found")
        return self._binary

    def _run_cli(self, args: list[str], *, timeout: int = 25) -> subprocess.CompletedProcess[str]:
        exe = str(self._ensure_binary())
        return subprocess.run(
            [exe, *args],
            env=self._env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout,
            check=False,
        )

    def check_available(self) -> AvailabilityResult:
        if self._binary is None or not self._binary.is_file():
            return AvailabilityResult(installed="no", version=None, reason="agy.exe not found")
        try:
            proc = self._run_cli(["--version"], timeout=10)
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

    def _parse_models_with_efforts(self, stdout: str) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]]:
        ids: list[str] = []
        per_model: dict[str, tuple[str, ...]] = {}
        known_efforts = ("none", "low", "medium", "high", "xhigh", "max")
        for line in stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("Fetching"):
                continue
            model_id = line.split("\t", 1)[0].strip()
            if model_id and " " not in model_id:
                ids.append(model_id)
                tail = model_id.rsplit("-", 1)[-1]
                if tail in known_efforts:
                    per_model[model_id] = (tail,)
                else:
                    per_model[model_id] = known_efforts
        return tuple(ids), per_model

    def _parse_models(self, stdout: str) -> tuple[str, ...]:
        ids, _ = self._parse_models_with_efforts(stdout)
        return ids

    def get_capabilities(self) -> AdapterCapabilities:
        if self._cached_caps is not None:
            return self._cached_caps
        try:
            proc = self._run_cli(["models"], timeout=25)
            if proc.returncode != 0:
                raise RuntimeError(f"agy models exited {proc.returncode}")
            models, per_model = self._parse_models_with_efforts(proc.stdout)
            self._cached_caps = AdapterCapabilities(
                supported_models=models,
                reasoning_efforts=("none", "low", "medium", "high", "xhigh", "max"),
                structured_output=True,
                terminal_event=True,
                session_resume=True,
                cancel=True,
                readonly_enforcement=False,  # File-level deny rules only; P2 assigns Codex for read-only review
                evidence="agy models",
                model_reasoning_efforts=per_model,
            )
            return self._cached_caps
        except Exception as exc:
            return AdapterCapabilities(
                supported_models=(),
                reasoning_efforts=(),
                structured_output=False,
                terminal_event=False,
                session_resume=False,
                cancel=True,
                readonly_enforcement=False,
                evidence=f"probe_failed:{type(exc).__name__}:{exc}",
            )

    def check_auth(self, role_config: RoleConfig) -> AuthCheckResult:
        try:
            login_proc = self._run_cli(["login", "--status"], timeout=15)
            usage_proc = self._run_cli(["usage", "--json"], timeout=25)
        except Exception as exc:
            return AuthCheckResult(
                auth_status="unknown",
                billing_source="unknown",
                overage_risk=None,
                quota_status="unknown",
                reason=f"agy auth/usage probe failed: {type(exc).__name__}: {exc}",
            )

        if login_proc.returncode != 0:
            return AuthCheckResult(
                auth_status="unauthenticated",
                billing_source="unknown",
                overage_risk=None,
                quota_status="unknown",
                reason="agy login --status returned non-zero",
            )

        login_text = (login_proc.stdout or "").strip()
        acct_hash = hashlib.sha256(login_text.encode("utf-8")).hexdigest()[:12]
        is_oauth = "oauth" in login_text.lower()
        if not is_oauth:
            return AuthCheckResult(
                auth_status="authenticated" if login_text else "unknown",
                billing_source="unknown",
                overage_risk=None,
                quota_status="unknown",
                reason="Login output did not confirm OAuth subscription billing",
                evidence={"account_ref": f"acct-{acct_hash}", "cli_version": self._cached_version},
            )
        if usage_proc.returncode != 0:
            return AuthCheckResult(
                auth_status="authenticated",
                billing_source="subscription",
                overage_risk=False,
                quota_status="unknown",
                reason=f"agy usage --json exited {usage_proc.returncode}",
                evidence={"account_ref": f"acct-{acct_hash}", "cli_version": self._cached_version},
            )

        try:
            usage = json.loads(usage_proc.stdout)
        except json.JSONDecodeError as exc:
            return AuthCheckResult(
                auth_status="authenticated",
                billing_source="subscription",
                overage_risk=False,
                quota_status="unknown",
                reason=f"Invalid usage JSON: {exc}",
            )

        num_turns = usage.get("num_turns")
        if num_turns != 0:
            return AuthCheckResult(
                auth_status="authenticated",
                billing_source="unknown",
                overage_risk=None,
                quota_status="unknown",
                reason=f"Expected num_turns=0 for usage probe, got {num_turns!r}",
            )

        groups = ((usage.get("command") or {}).get("data") or {}).get("groups") or []
        is_gemini = role_config.model.startswith("gemini")
        target_group_key = "gemini" if is_gemini else "claude"
        selected_group = None
        for g in groups:
            name_l = str(g.get("name") or "").lower()
            if target_group_key in name_l:
                selected_group = g
                break

        buckets = (selected_group or {}).get("buckets") or []
        fractions: dict[str, float] = {}
        resets_at: str | None = None
        exhausted = False
        has_unknown_bucket = False
        for b in buckets:
            win = str(b.get("window") or b.get("id") or "")
            frac = b.get("remaining_fraction")
            if (
                isinstance(frac, (int, float))
                and not isinstance(frac, bool)
                and math.isfinite(float(frac))
                and 0.0 <= float(frac) <= 1.0
            ):
                fractions[win] = float(frac)
                if float(frac) <= 0.0:
                    exhausted = True
                    if not resets_at and isinstance(b.get("reset_time"), str):
                        resets_at = b["reset_time"]
            else:
                has_unknown_bucket = True

        # R06: Invalidate cached model capabilities whenever account or CLI version changes
        acct_changed = bool(self._last_account_ref and self._last_account_ref != acct_hash)
        ver_changed = bool(self._last_version_for_caps and self._last_version_for_caps != (self._cached_version or ""))
        if acct_changed or ver_changed:
            self._cached_caps = None
        self._last_account_ref = acct_hash
        self._last_version_for_caps = self._cached_version or ""

        fp = hashlib.sha256(
            json.dumps(
                {
                    "provider": self.provider,
                    "acct": acct_hash,
                    "model": role_config.model,
                    "effort": role_config.reasoning_effort,
                    "version": self._cached_version or "",
                    "useG1Credits": False,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:16]
        fp_changed = bool(self._last_fingerprint and self._last_fingerprint != fp)
        self._last_fingerprint = fp

        ev = {
            "account_ref": f"acct-{acct_hash}",
            "auth_type": "OAuth",
            "cli_version": self._cached_version,
            "num_turns": num_turns,
            "useG1Credits": False,
            "remaining_fractions": fractions,
            "has_unknown_bucket": has_unknown_bucket,
            "config_fingerprint": fp,
            "revalidated_due_to_change": fp_changed,
        }

        if exhausted:
            return AuthCheckResult(
                auth_status="authenticated",
                billing_source="subscription",
                overage_risk=False,
                quota_status="exhausted",
                reason="Antigravity quota bucket exhausted",
                evidence=ev,
                resets_at=resets_at,
            )

        if has_unknown_bucket or not fractions:
            return AuthCheckResult(
                auth_status="authenticated",
                billing_source="subscription",
                overage_risk=False,
                quota_status="unknown",
                reason="One or more Antigravity quota buckets missing valid remaining_fraction",
                evidence=ev,
            )

        return AuthCheckResult(
            auth_status="authenticated",
            billing_source="subscription",
            overage_risk=False,  # Session-only useG1Credits=false always enforced
            quota_status="available",
            reason="OAuth subscription active, useG1Credits=false",
            evidence=ev,
            resets_at=resets_at,
        )

    def _build_session_settings(self, workspace: str) -> dict[str, Any]:
        ws_path = Path(workspace)
        denied = [
            "command(*)",
            "mcp(*)",
            "execute_url(*)",
            "read_url(*)",
            f"write_file({ws_path / '.git'})",
        ]
        for gdir in self._guard_dirs:
            denied.append(f"write_file({gdir})")
        return {
            "useG1Credits": False,
            "permissions": {
                "deny": denied,
            },
        }

    def _launch(self, request: RunRequest, resume_session_id: str | None) -> RunHandle:
        role_key = (request.project_id, request.stage_id, request.role_config.role)
        if resume_session_id:
            for other_key, sid in self._role_sessions.items():
                if sid == resume_session_id and other_key != role_key:
                    raise RuntimeError(f"Cross-role session reuse blocked: {other_key} -> {role_key}")

        exe = str(self._ensure_binary())
        temp_dir = tempfile.TemporaryDirectory(prefix="devflow-agy-")
        td = Path(temp_dir.name)
        schema_path = td / "output_schema.json"
        settings_path = td / "session_settings.json"
        schema_obj = request.metadata.get("json_schema") or DEV_JSON_SCHEMA
        schema_path.write_text(json.dumps(schema_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        settings_path.write_text(
            json.dumps(self._build_session_settings(request.authorized_workspace), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        effective_readonly = request.role_config.readonly or request.role_config.role in READONLY_ROLES
        mode = "plan" if effective_readonly else "accept-edits"
        cmd = [
            exe,
            "-p",
            request.prompt,
            "--no-server",
            "--sandbox",
            "--disable-slash-commands",
            "--mode",
            mode,
            "--model",
            request.role_config.model,
            "--effort",
            request.role_config.reasoning_effort,
            "--output-format",
            "stream-json",
            "--json-schema",
            str(schema_path),
            "--settings",
            str(settings_path),
        ]
        if resume_session_id:
            cmd.extend(["--conversation", resume_session_id])

        proc = subprocess.Popen(
            cmd,
            cwd=request.authorized_workspace,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._env,
            shell=False,
        )
        state = _AgyRunState(request=request, proc=proc, temp_dir=temp_dir, session_id=resume_session_id)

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

        timer = threading.Timer(
            max(1.0, state.request.role_config.timeout_seconds),
            lambda: self._on_timeout(state),
        )
        timer.daemon = True
        timer.start()
        try:
            for line in state.proc.stdout:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                state.raw_events.append(obj)
                state.event_seq += 1
                ev_name = str(obj.get("event") or obj.get("type") or "")

                if ev_name == "init":
                    init_obj = obj.get("init") if isinstance(obj.get("init"), dict) else obj
                    ev = AgentEvent(
                        state.event_seq,
                        "started",
                        {"model": init_obj.get("model"), "cwd_present": bool(init_obj.get("cwd"))},
                        dedupe_key=f"{handle.run_id}:seq:{state.event_seq}",
                    )
                elif ev_name == "step_update":
                    inner = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else obj
                    step_state = str(inner.get("state") or "")
                    tool_info = inner.get("tool_info") if isinstance(inner.get("tool_info"), dict) else {}
                    tool_name = str(tool_info.get("name") or inner.get("tool") or "")
                    err_obj = tool_info.get("error") if isinstance(tool_info.get("error"), dict) else {}
                    err_type = str(err_obj.get("type") or inner.get("error") or "")
                    err_msg = str(err_obj.get("message") or "")
                    denied = step_state == "ERROR" and err_type == "TOOL_ERROR"
                    # Guard-dir denial is tested separately; otherwise ERROR/TOOL_ERROR marks required_step_denied
                    allow_expected_guard = bool(state.request.metadata.get("allow_guard_denial", False))
                    if denied and not allow_expected_guard:
                        state.required_step_denied = True
                    ev = AgentEvent(
                        state.event_seq,
                        "tool_denied" if denied else ("tool_result" if tool_name else "progress"),
                        {
                            "step": inner.get("step_index", inner.get("step")),
                            "state": step_state,
                            "tool": tool_name,
                            "error_type": err_type,
                            "error_message": redact_text(err_msg) if err_msg else "",
                        },
                        required_step=denied and not allow_expected_guard,
                        denied=denied,
                        dedupe_key=f"{handle.run_id}:seq:{state.event_seq}",
                    )
                elif ev_name == "result":
                    nested = obj.get("result") if isinstance(obj.get("result"), dict) else {}
                    cid = nested.get("conversation_id")
                    if isinstance(cid, str) and cid:
                        state.session_id = cid
                        handle.session_id = cid
                        role_key = (state.request.project_id, state.request.stage_id, state.request.role_config.role)
                        self._role_sessions[role_key] = cid
                    if isinstance(nested.get("usage"), dict):
                        state.usage = nested["usage"]
                    ev = AgentEvent(
                        state.event_seq,
                        "completed" if nested.get("status") == "SUCCESS" else "failed",
                        {"status": nested.get("status"), "session_ref": hash_session_ref(state.session_id)},
                        dedupe_key=f"{handle.run_id}:seq:{state.event_seq}",
                    )
                else:
                    ev = AgentEvent(
                        state.event_seq,
                        "progress",
                        {"event": ev_name},
                        dedupe_key=f"{handle.run_id}:seq:{state.event_seq}",
                    )
                yield ev
        finally:
            timer.cancel()

    def _on_timeout(self, state: _AgyRunState) -> None:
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
                error_message="Missing Antigravity run state",
            )
        try:
            exit_code = state.proc.wait(timeout=15)
            if state.stderr_thread is not None:
                state.stderr_thread.join(timeout=2)
            stderr = "".join(state.stderr_chunks) if state.stderr_chunks else (
                state.proc.stderr.read() if state.proc.stderr else ""
            )
            state.stderr_text = redact_text(stderr)

            structured, terminal, env_err = extract_antigravity_result(state.raw_events)
            err_cat = ErrorCategory.NONE
            err_msg = ""
            if state.timed_out:
                err_cat = ErrorCategory.TIMEOUT
                err_msg = f"Antigravity run timed out after {state.request.role_config.timeout_seconds}s"
            elif state.cancelled:
                err_cat = ErrorCategory.PROCESS_CRASH
                err_msg = "Antigravity run cancelled"

            return AgentResult(
                run_id=state.request.run_id,
                exit_code=exit_code,
                terminal_event=terminal,
                structured_output=structured,
                raw_output=json.dumps(structured, ensure_ascii=False) if structured is not None else None,
                session_id=state.session_id,
                error_category=err_cat,
                error_message=err_msg,
                usage=state.usage,
                required_step_denied=state.required_step_denied,
                envelope_error=env_err,
            )
        finally:
            state.temp_dir.cleanup()
