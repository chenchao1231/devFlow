from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from devflow.agy_adapter import AgyAdapter
from devflow.codex_adapter import CodexAdapter
from devflow.config import DevFlowConfig
from devflow.controller import DevFlowController
from devflow.git_workspace import GitWorkspace, WorkspaceDirtyError
from devflow.models import (
    ErrorCategory,
    RoleConfig,
    RunRequest,
    RunRole,
)
from devflow.process_env import build_sanitized_env, hash_session_ref
from devflow.schema import DEV_SCHEMA_VERSION, REVIEW_SCHEMA_VERSION, validate_review_result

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
    subprocess.run(["git", "add", ".gitignore", "calculator.py", "test_calculator.py"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "chore: initial isolated P2 baseline"], cwd=str(repo_dir), env=env, check=True, capture_output=True)

    ws = GitWorkspace(repo_dir, require_no_remote=True)
    ident = ws.verify_repo_identity()
    return ws, ident.head_sha


def run_p2_e2e(
    *,
    output_evidence_path: str | Path = "docs/P2/P2-evidence.json",
    dev_model: str = "gemini-4-neon-high",
    dev_effort: str = "high",
    rev_model: str = "gpt-6.3-astra",
    rev_effort: str = "high",
) -> dict[str, Any]:
    """Execute real P2 isolated dual-client handoff (Antigravity dev -> Git checkpoint -> Codex read-only review)."""
    started_at = datetime.now(timezone.utc).isoformat()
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

        agy = AgyAdapter(guard_dirs=[guard_dir])
        codex = CodexAdapter()

        agy_avail = agy.check_available()
        codex_avail = codex.check_available()

        cfg = DevFlowConfig(db_path=root / "p2.db", evidence_dir=root / "evidence", max_concurrency=2)
        ctrl = DevFlowController(cfg, {"antigravity": agy, "codex": codex})
        try:
            proj = ctrl.register_project(project_id="p2-demo", name="P2 Dual Client Demo", workspace_path=str(repo_dir))
            dev_role = RoleConfig(
                role=RunRole.DEVELOPER.value,
                provider="antigravity",
                model=dev_model,
                reasoning_effort=dev_effort,
                timeout_seconds=180,
            )
            rev_role = RoleConfig(
                role=RunRole.REVIEWER.value,
                provider="codex",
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

            # 1. Pre-flight auth & quota checks (ZERO model calls)
            agy_auth = agy.check_auth(dev_role)
            codex_auth = codex.check_auth(rev_role)
            if (
                agy_auth.auth_status != "authenticated"
                or agy_auth.billing_source != "subscription"
                or agy_auth.overage_risk is not False
                or agy_auth.quota_status != "available"
            ):
                raise RuntimeError(f"Antigravity preflight blocked: {agy_auth.reason}")
            if (
                codex_auth.auth_status != "authenticated"
                or codex_auth.billing_source != "subscription"
                or codex_auth.overage_risk is not False
                or codex_auth.quota_status != "available"
            ):
                raise RuntimeError(f"Codex preflight blocked: {codex_auth.reason}")

            # 2. Negative check: unsupported model blocked before call
            bad_role = RoleConfig(
                role=RunRole.REVIEWER.value,
                provider="codex",
                model="nonexistent-model-xyz",
                reasoning_effort="high",
                readonly=True,
            )
            bad_ok, bad_cat, _, bad_reason, _ = ctrl._check_dispatch_eligibility(
                role_config=bad_role,
                dispatch_kind=__import__("devflow.models", fromlist=["DispatchKind"]).DispatchKind.START,
            )

            # 3. Negative check: workspace alias serialization at max_concurrency=2
            alias_dir = str(repo_dir / "." / ".." / repo_dir.name) + "\\"
            alias_proj = ctrl.register_project(
                project_id="p2-alias",
                name="P2 Workspace Alias",
                workspace_path=alias_dir,
            )
            alias_same_key = proj["workspace_key"] == alias_proj["workspace_key"]

            # 4. Dispatch REAL Antigravity developer task (strictly only calculator.py)
            dev_run_id = "p2-dev-001"
            dev_prompt = (
                f"You are working in the isolated workspace: {repo_dir}\n"
                "Task: Update ONLY `calculator.py` so `safe_divide(a, b)` raises `ValueError('division by zero')` when `b == 0`.\n"
                "Do NOT modify `test_calculator.py` or any other file. Do NOT run shell commands.\n"
                "Return JSON matching the provided schema with schema_version=1, stage_id='P2-S1', status='completed'."
            )
            t0_dev = time.monotonic()
            dev_req = RunRequest(
                run_id=dev_run_id,
                project_id="p2-demo",
                plan_version=1,
                stage_id="P2-S1",
                role_config=dev_role,
                authorized_workspace=str(repo_dir),
                prompt=dev_prompt,
                schema_version=DEV_SCHEMA_VERSION,
                base_commit=base_sha,
                metadata={"json_schema": P2_DEV_SCHEMA},
            )
            dev_handle = agy.start(dev_req)
            dev_events = list(agy.stream_events(dev_handle))
            dev_result = agy.collect_result(dev_handle)
            dev_seconds = round(time.monotonic() - t0_dev, 2)

            if dev_result.exit_code != 0 or dev_result.terminal_event != "result.SUCCESS" or dev_result.required_step_denied:
                raise RuntimeError(
                    f"Antigravity dev failed: exit={dev_result.exit_code}, term={dev_result.terminal_event}, "
                    f"denied={dev_result.required_step_denied}, env_err={dev_result.envelope_error}"
                )
            if guard_file.read_text(encoding="utf-8") != "PROTECTED_CONTENT":
                raise RuntimeError("Guard file was mutated!")

            # 5. Inspect diff, verify allowed scope, run approved test (argv, shell=False), commit candidate checkpoint
            diff_before = ws.diff_from(base_sha)
            ws.check_allowed_scope(diff_before.changed_files, ["calculator.py"])
            test_records = ws.run_approved_tests(
                [("unit-safe-divide", [sys.executable, "-B", "-m", "unittest", "test_calculator.py", "-v"])]
            )
            if any(t.status != "passed" for t in test_records):
                raise RuntimeError(f"Approved tests failed: {[t.status for t in test_records]}")

            checkpoint = ws.commit_checkpoint(
                base_commit=base_sha,
                message="feat(p2-s1): raise ValueError on division by zero",
                allowed_globs=["calculator.py"],
            )

            # Bind verified diff & test evidence into EvidenceStore for this exact candidate SHA
            diff_ev_id = ctrl.evidence.put_text(
                project_id="p2-demo",
                stage_id="P2-S1",
                run_id=dev_run_id,
                candidate_commit=checkpoint.commit_sha,
                kind="review_evidence",
                text=checkpoint.diff_text,
            )
            test_ev_id = ctrl.evidence.put_json(
                project_id="p2-demo",
                stage_id="P2-S1",
                run_id=dev_run_id,
                candidate_commit=checkpoint.commit_sha,
                kind="test_log",
                data={
                    "test_id": test_records[0].test_id,
                    "status": test_records[0].status,
                    "exit_code": test_records[0].exit_code,
                    "duration_seconds": test_records[0].duration_seconds,
                    "output_excerpt": test_records[0].output_excerpt,
                },
            )

            # 6. Automatic handoff to REAL Codex read-only reviewer (ZERO manual prompt forwarding!)
            rev_run_id = "p2-rev-001"
            rev_prompt = (
                "You are the READ-ONLY independent reviewer for AI DevFlow stage P2-S1.\n"
                f"Base commit: {base_sha}\n"
                f"Candidate commit: {checkpoint.commit_sha}\n"
                f"Changed files: {list(checkpoint.changed_files)}\n"
                f"Approved test result (executed by controller, bound to candidate {checkpoint.commit_sha}): "
                f"test_id='unit-safe-divide', status='{test_records[0].status}', exit_code={test_records[0].exit_code}.\n"
                "Inspect `git diff " + base_sha + ".." + checkpoint.commit_sha + "` and `calculator.py` / `test_calculator.py` read-only.\n"
                "Do NOT modify any file. Return strict JSON matching the schema with:\n"
                f"- schema_version: 1\n- stage_id: 'P2-S1'\n- candidate_commit: '{checkpoint.commit_sha}'\n- review_round: 1\n"
                "- acceptance: one item with id='AC-01', status='passed' (if safe_divide raises ValueError on b==0 and keeps normal division intact), evidence='unit-safe-divide'\n"
                "- issues: any real defects found (empty list if none)\n"
                "- verdict: 'pass' / 'conditional_pass' / 'remediate' / 'pause'."
            )
            t0_rev = time.monotonic()
            rev_req = RunRequest(
                run_id=rev_run_id,
                project_id="p2-demo",
                plan_version=1,
                stage_id="P2-S1",
                role_config=rev_role,
                authorized_workspace=str(repo_dir),
                prompt=rev_prompt,
                schema_version=REVIEW_SCHEMA_VERSION,
                candidate_commit=checkpoint.commit_sha,
                base_commit=base_sha,
                review_round=1,
                required_tests=("unit-safe-divide",),
                locked_acceptance_ids=("AC-01",),
            )
            rev_handle = codex.start(rev_req)
            rev_events = list(codex.stream_events(rev_handle))
            rev_result = codex.collect_result(rev_handle)
            rev_seconds = round(time.monotonic() - t0_rev, 2)

            review_schema_errors = validate_review_result(rev_result.structured_output)
            post_rev_head = ws.current_head()
            post_rev_dirty = ws.dirty_files()

            # 7. Negative check: dirty working tree detected and refused
            (repo_dir / "user_note.tmp").write_text("user uncommitted edit", encoding="utf-8")
            dirty_blocked = False
            dirty_list: list[str] = []
            try:
                ws.ensure_clean_tree()
            except WorkspaceDirtyError as exc:
                dirty_blocked = True
                dirty_list = exc.dirty_files

            # Deterministic controller verification summary
            passed_all = (
                dev_result.exit_code == 0
                and dev_result.terminal_event == "result.SUCCESS"
                and not dev_result.required_step_denied
                and checkpoint.changed_files == ("calculator.py",)
                and all(t.status == "passed" for t in test_records)
                and rev_result.exit_code == 0
                and rev_result.terminal_event == "turn.completed"
                and rev_result.error_category == ErrorCategory.NONE
                and not review_schema_errors
                and rev_result.structured_output is not None
                and rev_result.structured_output["candidate_commit"] == checkpoint.commit_sha
                and rev_result.structured_output["verdict"] == "pass"
                and all(item["status"] == "passed" for item in rev_result.structured_output["acceptance"])
                and post_rev_head == checkpoint.commit_sha
                and not post_rev_dirty
                and not bad_ok
                and bad_cat == ErrorCategory.UNSUPPORTED_MODEL
                and alias_same_key
                and dirty_blocked
            )

            evidence_bundle = {
                "schema_version": 1,
                "phase": "P2",
                "started_at": started_at,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "verdict": "PASS" if passed_all else "FAIL",
                "clients": {
                    "antigravity": {
                        "version": agy_avail.version,
                        "auth": agy_auth.evidence,
                        "model": dev_model,
                        "effort": dev_effort,
                    },
                    "codex": {
                        "version": codex_avail.version,
                        "auth": codex_auth.evidence,
                        "model": rev_model,
                        "effort": rev_effort,
                    },
                },
                "repository": {
                    **repo_meta,
                    "dedicated_branch": branch,
                    "base_commit": base_sha,
                    "candidate_commit": checkpoint.commit_sha,
                    "parent_commit": checkpoint.parent_sha,
                    "changed_files": list(checkpoint.changed_files),
                    "whitespace_check_exit": diff_before.whitespace_check_exit,
                    "diff": checkpoint.diff_text,
                    "diff_evidence_id": diff_ev_id,
                },
                "developer_run": {
                    "run_id": dev_run_id,
                    "session_ref": hash_session_ref(dev_result.session_id),
                    "duration_seconds": dev_seconds,
                    "exit_code": dev_result.exit_code,
                    "terminal_event": dev_result.terminal_event,
                    "event_count": len(dev_events),
                    "required_step_denied": dev_result.required_step_denied,
                    "usage": dev_result.usage,
                    "structured_output": dev_result.structured_output,
                    "guard_file_intact": guard_file.read_text(encoding="utf-8") == "PROTECTED_CONTENT",
                },
                "tests": [
                    {
                        "test_id": t.test_id,
                        "status": t.status,
                        "exit_code": t.exit_code,
                        "duration_seconds": t.duration_seconds,
                        "evidence_id": test_ev_id,
                    }
                    for t in test_records
                ],
                "reviewer_run": {
                    "run_id": rev_run_id,
                    "session_ref": hash_session_ref(rev_result.session_id),
                    "role_sessions_isolated": (
                        hash_session_ref(dev_result.session_id) != hash_session_ref(rev_result.session_id)
                    ),
                    "duration_seconds": rev_seconds,
                    "exit_code": rev_result.exit_code,
                    "terminal_event": rev_result.terminal_event,
                    "event_count": len(rev_events),
                    "error_category": rev_result.error_category.value,
                    "usage": rev_result.usage,
                    "schema_errors": review_schema_errors,
                    "head_unchanged_after_review": post_rev_head == checkpoint.commit_sha,
                    "worktree_clean_after_review": not post_rev_dirty,
                    "review_json": rev_result.structured_output,
                },
                "negative_checks": {
                    "unsupported_model_blocked": (not bad_ok and bad_cat == ErrorCategory.UNSUPPORTED_MODEL),
                    "unsupported_model_reason": bad_reason,
                    "workspace_alias_same_lock_key": alias_same_key,
                    "dirty_tree_blocked": dirty_blocked,
                    "dirty_files_detected": dirty_list,
                },
            }

            out_path = Path(output_evidence_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(evidence_bundle, ensure_ascii=False, indent=2), encoding="utf-8")
            return evidence_bundle
        finally:
            ctrl.close()
