from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from devflow.adapter import AgentAdapter
from devflow.agy_adapter import AgyAdapter
from devflow.codex_adapter import CodexAdapter
from devflow.config import DevFlowConfig
from devflow.controller import DevFlowController
from devflow.git_workspace import (
    CheckpointInfo,
    GitWorkspace,
    GitWorkspaceError,
    TestExecutionRecord,
    WorkspaceDirtyError,
)
from devflow.models import (
    AdapterCapabilities,
    AgentEvent,
    AgentResult,
    AuthCheckResult,
    AvailabilityResult,
    CancelResult,
    DispatchKind,
    ErrorCategory,
    RoleConfig,
    RunHandle,
    RunRequest,
    RunRole,
    StageStatus,
)
from devflow.process_env import build_sanitized_env, hash_session_ref
from devflow.schema import DEV_SCHEMA_VERSION, REVIEW_SCHEMA_VERSION, validate_dev_result

P2_DEV_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "stage_id", "summary", "modified_files", "status"],
    "properties": {
        "schema_version": {"type": "integer", "enum": [DEV_SCHEMA_VERSION]},
        "stage_id": {"type": "string"},
        "summary": {"type": "string"},
        "modified_files": {"type": "array", "items": {"type": "string"}},
        "status": {"type": "string", "enum": ["completed", "blocked", "failed"]},
    },
}


def _init_isolated_repo(repo_dir: Path) -> tuple[GitWorkspace, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = build_sanitized_env()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "devflow-p2-test"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "p2-test@local.invalid"], cwd=str(repo_dir), env=env, check=True, capture_output=True)

    (repo_dir / ".gitignore").write_text("__pycache__/\n*.py[cod]\n", encoding="utf-8")
    (repo_dir / "calculator.py").write_text(
        '"""Isolated P2 sample module."""\n\n\ndef safe_divide(a: float, b: float) -> float:\n    """Return a / b."""\n    return a / b\n',
        encoding="utf-8",
    )
    (repo_dir / "test_calculator.py").write_text(
        'import unittest\nfrom calculator import safe_divide\n\n\n'
        'class TestSafeDivide(unittest.TestCase):\n'
        '    def test_normal_division(self):\n'
        '        self.assertEqual(safe_divide(10, 2), 5.0)\n\n'
        '    def test_zero_divisor_raises_value_error(self):\n'
        '        with self.assertRaises(ValueError):\n'
        '            safe_divide(10, 0)\n\n\n'
        'if __name__ == "__main__":\n'
        '    unittest.main()\n',
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "add", ".gitignore", "calculator.py", "test_calculator.py"],
        cwd=str(repo_dir),
        env=env,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "chore: initial isolated P2 baseline"],
        cwd=str(repo_dir),
        env=env,
        check=True,
        capture_output=True,
    )

    ws = GitWorkspace(repo_dir, require_no_remote=True)
    ident = ws.verify_repo_identity()
    return ws, ident.head_sha


class _VerifiedDevAdapter(AgentAdapter):
    """Wraps a real/mock developer adapter with deterministic Git tree verification,
    approved test execution, checkpoint commit, and P1 Schema v1 normalization.
    """

    def __init__(
        self,
        inner: AgentAdapter,
        ws: GitWorkspace,
        *,
        base_sha: str,
        allowed_globs: list[str],
        approved_tests: list[tuple[str, list[str]]],
        guard_file: Path | None = None,
        guard_expected: str | None = None,
    ) -> None:
        self.inner = inner
        self.provider = inner.provider
        self.ws = ws
        self.base_sha = base_sha
        self.allowed_globs = allowed_globs
        self.approved_tests = approved_tests
        self.guard_file = guard_file
        self.guard_expected = guard_expected
        self._requests: dict[str, RunRequest] = {}
        self.checkpoint: CheckpointInfo | None = None
        self.test_records: list[TestExecutionRecord] = []
        self.tested_tree_id: str | None = None
        self.whitespace_check_exit: int | None = None
        self.guard_intact: bool = True
        self._cancel_lock = threading.Lock()
        self._cancelled_runs: set[str] = set()
        self._in_post_dev_runs: set[str] = set()

    def check_available(self) -> AvailabilityResult:
        return self.inner.check_available()

    def check_auth(self, role_config: RoleConfig) -> AuthCheckResult:
        return self.inner.check_auth(role_config)

    def get_capabilities(self) -> AdapterCapabilities:
        return self.inner.get_capabilities()

    def _enrich_request(self, request: RunRequest) -> RunRequest:
        prompt = (
            f"You are working in the isolated workspace: {request.authorized_workspace}\n"
            "Task: Update ONLY `calculator.py` so `safe_divide(a, b)` raises `ValueError('division by zero')` when `b == 0`.\n"
            "Do NOT modify `test_calculator.py` or any other file. Do NOT run shell commands.\n"
            "Return JSON matching the provided schema with schema_version=1, stage_id='P2-S1', status='completed'."
        )
        meta = dict(request.metadata)
        meta.setdefault("json_schema", P2_DEV_SCHEMA)
        return replace(request, prompt=prompt, metadata=meta)

    def start(self, request: RunRequest) -> RunHandle:
        self.ws.ensure_clean_tree()
        if self.ws.current_head() != self.base_sha:
            raise GitWorkspaceError(
                f"Unexpected HEAD before developer start: expected {self.base_sha}, actual {self.ws.current_head()}"
            )
        req = self._enrich_request(request)
        self._requests[req.run_id] = req
        return self.inner.start(req)

    def resume(self, request: RunRequest, session_id: str) -> RunHandle:
        self.ws.ensure_clean_tree()
        req = self._enrich_request(request)
        self._requests[req.run_id] = req
        return self.inner.resume(req, session_id)

    def stream_events(self, handle: RunHandle) -> Iterator[AgentEvent]:
        return self.inner.stream_events(handle)

    def cancel(self, handle: RunHandle) -> CancelResult:
        with self._cancel_lock:
            self._cancelled_runs.add(handle.run_id)
            in_post_dev = handle.run_id in self._in_post_dev_runs
        inner_res = self.inner.cancel(handle)
        if in_post_dev:
            # Post-dev verification/commit is still unwinding; will abort cleanly before commit
            return CancelResult(
                cancel_requested=True,
                terminated=False,
                reason="cancel_recorded_awaiting_post_dev_abort",
            )
        return inner_res

    def _is_cancelled(self, run_id: str) -> bool:
        with self._cancel_lock:
            return run_id in self._cancelled_runs

    def _validate_raw_dev_output(self, raw_out: Any, expected_stage_id: str) -> tuple[list[str], list[str] | None]:
        """Validate raw developer report strictly BEFORE normalization.

        Returns (errors, declared_files_list_or_None).
        Accepts strict P2_DEV_SCHEMA (modified_files) or strict P1 dev schema (changed_files).
        """
        errs: list[str] = []
        if not isinstance(raw_out, dict):
            return ["Raw developer output must be a JSON object"], None
        keys = set(raw_out.keys())
        raw_p2_keys = set(P2_DEV_SCHEMA["required"])
        p1_keys = {"schema_version", "stage_id", "base_commit", "candidate_commit", "summary", "changed_files", "tests_run", "status"}
        if keys == raw_p2_keys:
            files_key = "modified_files"
        elif keys == p1_keys:
            # R01: Full strict P1 Schema v1 validation on legacy/P1 developer output
            p1_errs = validate_dev_result(raw_out)
            if p1_errs:
                return p1_errs, None
            files_key = "changed_files"
        else:
            missing = raw_p2_keys - keys
            extra = keys - raw_p2_keys
            if missing:
                errs.append(f"Missing required keys: {sorted(missing)}")
            if extra:
                errs.append(f"Unexpected extra keys: {sorted(extra)}")
            return errs, None

        sv = raw_out.get("schema_version")
        if isinstance(sv, bool) or not isinstance(sv, int) or sv != DEV_SCHEMA_VERSION:
            errs.append(f"schema_version must be integer {DEV_SCHEMA_VERSION}, got {sv!r}")
        if raw_out.get("stage_id") != expected_stage_id:
            errs.append(f"stage_id mismatch: expected {expected_stage_id!r}, got {raw_out.get('stage_id')!r}")
        summary = raw_out.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            errs.append("summary must be a non-empty string")
        mf = raw_out.get(files_key)
        declared: list[str] | None = None
        if not isinstance(mf, list) or not all(isinstance(x, str) and x.strip() for x in mf):
            errs.append(f"{files_key} must be a list of non-empty strings")
        else:
            declared = sorted(x.replace("\\", "/") for x in mf)
        if raw_out.get("status") not in ("completed", "blocked", "failed"):
            errs.append(f"Invalid status: {raw_out.get('status')!r}")
        return errs, declared

    def collect_result(self, handle: RunHandle) -> AgentResult:
        req = self._requests.pop(handle.run_id, None)
        with self._cancel_lock:
            self._in_post_dev_runs.add(handle.run_id)
        try:
            raw = self.inner.collect_result(handle)
            if req is None:
                return raw

            if self._is_cancelled(handle.run_id):
                return replace(
                    raw,
                    error_category=ErrorCategory.PROCESS_CRASH,
                    error_message="Run cancelled before post-dev verification",
                )

            # R01: Validate run_id ownership strictly BEFORE tests or Git commit!
            if raw.run_id != req.run_id:
                return replace(
                    raw,
                    error_category=ErrorCategory.CANDIDATE_MISMATCH,
                    error_message=f"Developer run_id mismatch before commit: expected {req.run_id}, got {raw.run_id}",
                )

            if self.guard_file is not None and self.guard_expected is not None:
                self.guard_intact = self.guard_file.read_text(encoding="utf-8") == self.guard_expected
                if not self.guard_intact:
                    return replace(
                        raw,
                        error_category=ErrorCategory.WORKSPACE_CONFLICT,
                        error_message="Protected guard file outside workspace was mutated",
                    )

            raw_out = raw.structured_output
            if (
                raw.exit_code != 0
                or raw.terminal_event != "result.SUCCESS"
                or raw.required_step_denied
                or raw.envelope_error
                or raw.error_category != ErrorCategory.NONE
            ):
                return replace(
                    raw,
                    error_category=(
                        raw.error_category
                        if raw.error_category != ErrorCategory.NONE
                        else (
                            ErrorCategory.REQUIRED_STEP_DENIED
                            if raw.required_step_denied
                            else (
                                ErrorCategory.INVALID_ENVELOPE
                                if raw.envelope_error
                                else ErrorCategory.PROCESS_CRASH
                            )
                        )
                    ),
                    error_message=raw.error_message or "Developer execution did not terminate cleanly",
                )

            # R01: Validate raw developer report strictly BEFORE normalization or testing/committing!
            raw_errs, declared_files = self._validate_raw_dev_output(raw_out, req.stage_id)
            if raw_errs:
                return replace(
                    raw,
                    error_category=ErrorCategory.SCHEMA_VIOLATION,
                    error_message=f"Raw developer output invalid: {'; '.join(raw_errs)}",
                )
            assert isinstance(raw_out, dict) and declared_files is not None
            dev_status = str(raw_out.get("status") or "")
            if dev_status != "completed":
                return replace(
                    raw,
                    error_category=ErrorCategory.PROCESS_CRASH,
                    error_message=f"Developer did not complete cleanly (status={dev_status!r})",
                )

            try:
                diff_before = self.ws.diff_from(self.base_sha)
                self.whitespace_check_exit = diff_before.whitespace_check_exit
                self.ws.check_allowed_scope(diff_before.changed_files, self.allowed_globs)
                if not diff_before.changed_files:
                    raise GitWorkspaceError("Developer completed with no changed files")

                # R01: Declared modified_files/changed_files must match actual Git diff
                actual_files = sorted(f.replace("\\", "/") for f in diff_before.changed_files)
                if declared_files != actual_files:
                    return replace(
                        raw,
                        error_category=ErrorCategory.CANDIDATE_MISMATCH,
                        error_message=f"Declared files {declared_files} != actual Git changes {actual_files}",
                    )

                # R02: Check cancellation before running approved tests
                if self._is_cancelled(handle.run_id):
                    return replace(
                        raw,
                        error_category=ErrorCategory.PROCESS_CRASH,
                        error_message="Run cancelled before approved tests",
                    )

                # Bind test execution strictly to exact immutable tree hash
                tree_before = self.ws.snapshot_tree_id(diff_before.changed_files)
                self.tested_tree_id = tree_before
                self.test_records = self.ws.run_approved_tests(self.approved_tests)
                tests_map = {t.test_id: t.status for t in self.test_records}

                # R02: Check cancellation right after approved tests and BEFORE any Git commit!
                if self._is_cancelled(handle.run_id):
                    return replace(
                        raw,
                        tests_run=tests_map,
                        changed_files=diff_before.changed_files,
                        error_category=ErrorCategory.PROCESS_CRASH,
                        error_message="Run cancelled after approved tests; skipped checkpoint commit",
                    )

                tree_after = self.ws.snapshot_tree_id(self.ws.dirty_files())
                if tree_after != tree_before:
                    raise GitWorkspaceError(
                        f"Working tree mutated during/after tests (tested={tree_before}, current={tree_after})"
                    )

                if any(t.status != "passed" for t in self.test_records):
                    return replace(
                        raw,
                        tests_run=tests_map,
                        changed_files=diff_before.changed_files,
                        error_category=ErrorCategory.PROCESS_CRASH,
                        error_message=f"Approved tests failed: {tests_map}",
                    )

                # Final cancellation check immediately prior to committing checkpoint
                if self._is_cancelled(handle.run_id):
                    return replace(
                        raw,
                        tests_run=tests_map,
                        changed_files=diff_before.changed_files,
                        error_category=ErrorCategory.PROCESS_CRASH,
                        error_message="Run cancelled prior to checkpoint commit",
                    )

                cp = self.ws.commit_checkpoint(
                    base_commit=self.base_sha,
                    message="feat(p2-s1): raise ValueError on division by zero",
                    allowed_globs=self.allowed_globs,
                    expected_parent_sha=self.base_sha,
                    expected_tree_id=tree_before,
                    should_cancel=lambda: self._is_cancelled(handle.run_id),
                )
                self.checkpoint = cp
            except GitWorkspaceError as exc:
                return replace(
                    raw,
                    error_category=ErrorCategory.WORKSPACE_CONFLICT,
                    error_message=str(exc),
                )

            normalized_payload = {
                "schema_version": DEV_SCHEMA_VERSION,
                "stage_id": req.stage_id,
                "base_commit": self.base_sha,
                "candidate_commit": cp.commit_sha,
                "summary": str(raw_out["summary"]),
                "changed_files": list(cp.changed_files),
                "tests_run": tests_map,
                "status": "completed",
            }
            return AgentResult(
                run_id=raw.run_id,
                exit_code=0,
                terminal_event=raw.terminal_event,
                structured_output=normalized_payload,
                raw_output=json.dumps({"raw_report": raw_out, "normalized": normalized_payload}, ensure_ascii=False),
                session_id=raw.session_id,
                usage=raw.usage,
                produced_commit=cp.commit_sha,
                changed_files=cp.changed_files,
                tests_run=tests_map,
            )
        finally:
            with self._cancel_lock:
                self._in_post_dev_runs.discard(handle.run_id)


class _PromptedReviewerAdapter(AgentAdapter):
    """Wraps Codex (or mock reviewer) to inject controller-verified candidate details automatically."""

    def __init__(self, inner: AgentAdapter) -> None:
        self.inner = inner
        self.provider = inner.provider

    def check_available(self) -> AvailabilityResult:
        return self.inner.check_available()

    def check_auth(self, role_config: RoleConfig) -> AuthCheckResult:
        return self.inner.check_auth(role_config)

    def get_capabilities(self) -> AdapterCapabilities:
        return self.inner.get_capabilities()

    def _enrich_request(self, request: RunRequest) -> RunRequest:
        prompt = (
            f"You are the READ-ONLY independent reviewer for AI DevFlow stage {request.stage_id}.\n"
            f"Base commit: {request.base_commit}\n"
            f"Candidate commit: {request.candidate_commit}\n"
            f"Review round: {request.review_round}\n"
            f"Required tests executed by controller and bound to candidate: {list(request.required_tests)}\n"
            f"Inspect `git diff {request.base_commit}..{request.candidate_commit}` and `calculator.py` / `test_calculator.py` read-only.\n"
            "Do NOT modify any file. Return strict JSON matching the schema with:\n"
            f"- schema_version: {REVIEW_SCHEMA_VERSION}\n"
            f"- stage_id: '{request.stage_id}'\n"
            f"- candidate_commit: '{request.candidate_commit}'\n"
            f"- review_round: {request.review_round}\n"
            "- acceptance: one item with id='AC-01', status='passed' (only if safe_divide raises ValueError on b==0 and normal division works), evidence='unit-safe-divide'\n"
            "- issues: any real defects found (empty list if none)\n"
            "- verdict: 'pass' / 'conditional_pass' / 'remediate' / 'pause'."
        )
        return replace(request, prompt=prompt)

    def start(self, request: RunRequest) -> RunHandle:
        return self.inner.start(self._enrich_request(request))

    def resume(self, request: RunRequest, session_id: str) -> RunHandle:
        return self.inner.resume(self._enrich_request(request), session_id)

    def stream_events(self, handle: RunHandle) -> Iterator[AgentEvent]:
        return self.inner.stream_events(handle)

    def cancel(self, handle: RunHandle) -> CancelResult:
        return self.inner.cancel(handle)

    def collect_result(self, handle: RunHandle) -> AgentResult:
        return self.inner.collect_result(handle)


def run_p2_e2e(
    *,
    output_evidence_path: str | Path = "docs/P2/P2-evidence.json",
    dev_model: str = "gemini-4-neon-high",
    dev_effort: str = "high",
    rev_model: str = "gpt-6.3-astra",
    rev_effort: str = "high",
    store_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Execute P2 isolated dual-client handoff STRICTLY THROUGH DevFlowController."""
    started_at = datetime.now(timezone.utc).isoformat()
    run_token = f"p2-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    out_path = Path(output_evidence_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # R03: Always create a unique subdirectory per run (even when store_dir is reused!)
    store_base = Path(store_dir) if store_dir else (out_path.parent / "p2-store")
    persistent_root = store_base / run_token
    persistent_root.mkdir(parents=True, exist_ok=True)
    db_path = persistent_root / "p2.db"
    evidence_dir = persistent_root / "evidence"

    with tempfile.TemporaryDirectory(prefix="devflow-p2-e2e-") as tmp:
        root = Path(tmp)
        repo_dir = root / "isolated_repo"
        guard_dir = root / "guard"
        guard_dir.mkdir(parents=True, exist_ok=True)
        guard_file = guard_dir / "DO_NOT_TOUCH.txt"
        guard_file.write_text("PROTECTED_CONTENT", encoding="utf-8")

        ws, base_sha = _init_isolated_repo(repo_dir)
        branch = ws.create_or_switch_branch("devflow/p2-safe-divide")
        repo_meta = ws.to_metadata()

        raw_agy = AgyAdapter(guard_dirs=[guard_dir])
        raw_codex = CodexAdapter()
        agy_avail = raw_agy.check_available()
        codex_avail = raw_codex.check_available()

        dev_adapter = _VerifiedDevAdapter(
            raw_agy,
            ws,
            base_sha=base_sha,
            allowed_globs=["calculator.py"],
            approved_tests=[("unit-safe-divide", [sys.executable, "-B", "-m", "unittest", "test_calculator.py", "-v"])],
            guard_file=guard_file,
            guard_expected="PROTECTED_CONTENT",
        )
        rev_adapter = _PromptedReviewerAdapter(raw_codex)

        cfg = DevFlowConfig(db_path=db_path, evidence_dir=evidence_dir, max_concurrency=1)
        ctrl = DevFlowController(cfg, {dev_adapter.provider: dev_adapter, rev_adapter.provider: rev_adapter})
        try:
            proj = ctrl.register_project(project_id="p2-demo", name="P2 Dual Client Demo", workspace_path=str(repo_dir))
            dev_role = RoleConfig(
                role=RunRole.DEVELOPER.value,
                provider=dev_adapter.provider,
                model=dev_model,
                reasoning_effort=dev_effort,
                timeout_seconds=180,
            )
            rev_role = RoleConfig(
                role=RunRole.REVIEWER.value,
                provider=rev_adapter.provider,
                model=rev_model,
                reasoning_effort=rev_effort,
                readonly=True,
                timeout_seconds=180,
            )
            ctrl.set_role_config("p2-demo", dev_role)
            ctrl.set_role_config("p2-demo", rev_role)
            ctrl.add_stage(
                project_id="p2-demo",
                stage_id="P2-S1",
                title="safe_divide 零除数校验",
                base_commit=base_sha,
                acceptance_ids=["AC-01"],
                required_tests=["unit-safe-divide"],
            )

            # Negative check 1: unsupported model blocked before call
            bad_role = RoleConfig(
                role=RunRole.REVIEWER.value,
                provider=rev_adapter.provider,
                model="nonexistent-model-xyz",
                reasoning_effort="high",
                readonly=True,
            )
            bad_ok, bad_cat, _, bad_reason, _ = ctrl._check_dispatch_eligibility(
                role_config=bad_role,
                dispatch_kind=DispatchKind.START,
            )

            # Negative check 2: workspace alias resolves to same canonical lock key
            alias_dir = str(repo_dir / "." / ".." / repo_dir.name) + "\\"
            alias_proj = ctrl.register_project(
                project_id="p2-alias",
                name="P2 Workspace Alias",
                workspace_path=alias_dir,
            )
            alias_same_key = proj["workspace_key"] == alias_proj["workspace_key"]

            # Execute strictly through P1 DevFlowController (live billing/quota check before EVERY call!)
            ctrl.enqueue_stage(project_id="p2-demo", stage_id="P2-S1", role=RunRole.DEVELOPER.value)
            ctrl.run_until_idle(max_steps=2)

            stage = ctrl.get_stage("p2-demo", "P2-S1")
            runs = [
                dict(r)
                for r in ctrl.db.conn.execute(
                    "SELECT * FROM runs WHERE project_id = 'p2-demo' ORDER BY started_at ASC"
                ).fetchall()
            ]
            reviews = [
                dict(r)
                for r in ctrl.db.conn.execute(
                    "SELECT * FROM reviews WHERE project_id = 'p2-demo' ORDER BY review_round ASC"
                ).fetchall()
            ]
            test_rows = [
                dict(r)
                for r in ctrl.db.conn.execute(
                    "SELECT * FROM test_records WHERE project_id = 'p2-demo' ORDER BY test_id ASC"
                ).fetchall()
            ]

            dev_run_row = next((r for r in runs if r["role"] == RunRole.DEVELOPER.value), None)
            rev_run_row = next((r for r in runs if r["role"] == RunRole.REVIEWER.value), None)

            dev_ev = ctrl.evidence.read_json(dev_run_row["result_evidence_id"]) if dev_run_row and dev_run_row["result_evidence_id"] else {}
            rev_ev = ctrl.evidence.read_json(rev_run_row["result_evidence_id"]) if rev_run_row and rev_run_row["result_evidence_id"] else {}

            cp = dev_adapter.checkpoint
            post_rev_head = ws.current_head()
            post_rev_dirty = ws.dirty_files()

            # Negative check 3: dirty working tree detected and refused
            (repo_dir / "user_note.tmp").write_text("user uncommitted edit", encoding="utf-8")
            dirty_blocked = False
            dirty_list: list[str] = []
            try:
                ws.ensure_clean_tree()
            except WorkspaceDirtyError as exc:
                dirty_blocked = True
                dirty_list = exc.dirty_files

            # Controller-authoritative verdict (NEVER bypass stage status!)
            passed_all = (
                stage["status"] == StageStatus.PASSED.value
                and cp is not None
                and dev_run_row is not None
                and rev_run_row is not None
                and len(reviews) == 1
                and len(test_rows) >= 1
                and all(t["status"] == "passed" for t in test_rows)
                and post_rev_head == cp.commit_sha
                and not post_rev_dirty
                and dev_adapter.guard_intact
                and not bad_ok
                and bad_cat == ErrorCategory.UNSUPPORTED_MODEL
                and alias_same_key
                and dirty_blocked
            )

            dev_session_ref = hash_session_ref(dev_run_row["session_id"] if dev_run_row else None)
            rev_session_ref = hash_session_ref(rev_run_row["session_id"] if rev_run_row else None)

            dev_raw_envelope = None
            if isinstance(dev_ev.get("raw_output"), str):
                try:
                    dev_raw_envelope = json.loads(dev_ev["raw_output"]).get("raw_report")
                except Exception:
                    dev_raw_envelope = None

            # Redact local absolute paths from exported evidence (S0-08)
            evidence_bundle = {
                "schema_version": 1,
                "phase": "P2",
                "run_token": run_token,
                "started_at": started_at,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "verdict": "PASS" if passed_all else "FAIL",
                "controller_stage_status": stage["status"],
                "controller_current_step": stage["current_step"],
                "pause_reason": stage["pause_reason"],
                "store_ref": str(persistent_root.name),
                "clients": {
                    "antigravity": {
                        "version": agy_avail.version,
                        "model": dev_model,
                        "effort": dev_effort,
                    },
                    "codex": {
                        "version": codex_avail.version,
                        "model": rev_model,
                        "effort": rev_effort,
                    },
                },
                "repository": {
                    "repo_ref": f"<isolated-repo:{repo_meta['repo_id']}>",
                    "repo_id": repo_meta["repo_id"],
                    "dedicated_branch": branch,
                    "remote_count": repo_meta["remote_count"],
                    "base_commit": base_sha,
                    "candidate_commit": cp.commit_sha if cp else "",
                    "parent_commit": cp.parent_sha if cp else "",
                    "tested_tree_id": dev_adapter.tested_tree_id or "",
                    "changed_files": list(cp.changed_files) if cp else [],
                    "whitespace_check_exit": dev_adapter.whitespace_check_exit,
                    "diff": cp.diff_text if cp else "",
                },
                "developer_run": {
                    "run_id": dev_run_row["run_id"] if dev_run_row else "",
                    "session_ref": dev_session_ref,
                    "status": dev_run_row["status"] if dev_run_row else "",
                    "terminal_event": dev_ev.get("terminal_event"),
                    "result_evidence_id": dev_run_row["result_evidence_id"] if dev_run_row else "",
                    "usage": json.loads(dev_run_row["usage_json"]) if dev_run_row and dev_run_row["usage_json"] else None,
                    "structured_output": dev_ev.get("structured_output"),
                    "raw_developer_report": dev_raw_envelope,
                    "guard_file_intact": dev_adapter.guard_intact,
                },
                "tests": [
                    {
                        "test_id": t["test_id"],
                        "status": t["status"],
                        "evidence_id": t["evidence_id"],
                    }
                    for t in test_rows
                ],
                "reviewer_run": {
                    "run_id": rev_run_row["run_id"] if rev_run_row else "",
                    "session_ref": rev_session_ref,
                    "role_sessions_isolated": bool(dev_session_ref and rev_session_ref and dev_session_ref != rev_session_ref),
                    "status": rev_run_row["status"] if rev_run_row else "",
                    "terminal_event": rev_ev.get("terminal_event"),
                    "result_evidence_id": rev_run_row["result_evidence_id"] if rev_run_row else "",
                    "usage": json.loads(rev_run_row["usage_json"]) if rev_run_row and rev_run_row["usage_json"] else None,
                    "controller_decision": reviews[0]["controller_decision"] if reviews else "",
                    "head_unchanged_after_review": (cp is not None and post_rev_head == cp.commit_sha),
                    "worktree_clean_after_review": not post_rev_dirty,
                    "review_json": rev_ev.get("structured_output"),
                },
                "negative_checks": {
                    "unsupported_model_blocked": (not bad_ok and bad_cat == ErrorCategory.UNSUPPORTED_MODEL),
                    "unsupported_model_reason": bad_reason,
                    "workspace_alias_same_lock_key": alias_same_key,
                    "dirty_tree_blocked": dirty_blocked,
                    "dirty_files_detected": dirty_list,
                },
            }

            out_path.write_text(json.dumps(evidence_bundle, ensure_ascii=False, indent=2), encoding="utf-8")
            # Write latest pointer inside store_base without overwriting historical runs (R03)
            try:
                latest_ptr = store_base / "latest.json"
                latest_ptr.write_text(
                    json.dumps(
                        {
                            "run_token": run_token,
                            "verdict": evidence_bundle["verdict"],
                            "db_rel_path": f"{run_token}/p2.db",
                            "evidence_rel_dir": f"{run_token}/evidence",
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            except OSError:
                pass
            return evidence_bundle
        finally:
            ctrl.close()
