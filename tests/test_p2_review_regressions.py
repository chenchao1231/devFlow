from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devflow import p2_runner as runner
from devflow.agy_adapter import AgyAdapter, _AgyRunState
from devflow.codex_adapter import CodexAdapter
from devflow.config import DevFlowConfig
from devflow.controller import DevFlowController
from devflow.git_workspace import GitWorkspace, GitWorkspaceError
from devflow.mock_adapter import MockAdapter, MockScriptStep
from devflow.models import AgentResult, DispatchKind, RoleConfig, RunHandle, RunRequest
from devflow.schema import validate_dev_result
from tests.test_p2_git_and_adapters import _make_git_repo

DEV = RoleConfig("developer", "antigravity", "gemini-4-neon-high", "high")
REV = RoleConfig("reviewer", "codex", "gpt-6.3-astra", "high")


class TestP2ReviewRegressions(unittest.TestCase):
    def _run_scenario(
        self,
        *,
        edits: dict | None = None,
        dev_changes: dict | None = None,
        mutate_after_test: bool = False,
        quota_exhaust_mid_run: bool = False,
        reviewer_denied: bool = False,
    ) -> tuple[str, dict]:
        agy, codex = MockAdapter("antigravity"), MockAdapter("codex")
        snap: dict = {"codex": codex}
        ctrls: list[DevFlowController] = []

        class Observed(DevFlowController):
            def _finalize_run(ctrl, dispatched, result, **kwargs):
                if dispatched.role == "developer":
                    snap["normalized_dev"] = result
                return super()._finalize_run(dispatched, result, **kwargs)

            def close(ctrl):
                snap["stage"] = ctrl.get_stage("p2-demo", "P2-S1")["status"]
                snap["runs"] = ctrl.db.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
                snap["reviews"] = ctrl.db.conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
                snap["test_records"] = ctrl.db.conn.execute("SELECT COUNT(*) FROM test_records").fetchone()[0]
                snap["evidence_paths"] = [
                    ctrl.evidence.evidence_dir / r[0]
                    for r in ctrl.db.conn.execute("SELECT rel_path FROM evidence_files")
                ]
                super().close()

        def dev_fn(req, handle):
            f = Path(req.authorized_workspace) / "calculator.py"
            orig = f.read_text(encoding="utf-8")
            snap["original"] = orig
            f.write_text(
                orig.replace(
                    "    return a / b",
                    '    if b == 0:\n        raise ValueError("division by zero")\n    return a / b',
                ),
                encoding="utf-8",
            )
            snap["locked_during_dev"] = bool(ctrls[0].get_status_summary()["workspace_locks"])
            if quota_exhaust_mid_run:
                codex.auth = replace(codex.auth, quota_status="exhausted")
            data = {
                "schema_version": 1,
                "stage_id": "P2-S1",
                "summary": "Updated safe_divide",
                "modified_files": ["calculator.py"],
                "status": "completed",
            }
            data.update(dev_changes or {})
            return AgentResult(req.run_id, 0, "result.SUCCESS", data, None, session_id=handle.session_id)

        def rev_fn(req, handle):
            pl = {
                "schema_version": 1,
                "stage_id": "P2-S1",
                "candidate_commit": req.candidate_commit,
                "review_round": 1,
                "acceptance": [{"id": "AC-01", "status": "passed", "evidence": "unit-safe-divide"}],
                "issues": [],
                "verdict": "pass",
            }
            pl.update(edits or {})
            return AgentResult(
                req.run_id,
                0,
                "turn.completed",
                pl,
                None,
                session_id=handle.session_id,
                required_step_denied=reviewer_denied,
            )

        def make_ctrl(*args, **kwargs):
            c = Observed(*args, **kwargs)
            ctrls.append(c)
            return c

        agy.push_script(MockScriptStep(result_factory=dev_fn))
        codex.push_script(MockScriptStep(result_factory=rev_fn))
        orig_tests = GitWorkspace.run_approved_tests

        def wrapped_tests(ws, *args, **kwargs):
            recs = orig_tests(ws, *args, **kwargs)
            if mutate_after_test:
                (ws.path / "calculator.py").write_text(snap["original"] + "# mutated after tests\n", encoding="utf-8")
            return recs

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(runner, "AgyAdapter", return_value=agy),
            patch.object(runner, "CodexAdapter", return_value=codex),
            patch.object(runner, "DevFlowController", side_effect=make_ctrl),
            patch.object(GitWorkspace, "run_approved_tests", wrapped_tests),
        ):
            data = runner.run_p2_e2e(output_evidence_path=Path(tmp) / "report.json")
            snap["artifacts_present"] = sum(p.is_file() for p in snap.get("evidence_paths", []))
            snap["report_text"] = json.dumps(data)
            return data["verdict"], snap

    def test_controller_state_contract_and_persistent_evidence(self) -> None:
        verdict, snap = self._run_scenario()
        self.assertEqual(verdict, "PASS")
        self.assertEqual(snap["stage"], "PASSED")
        self.assertEqual(snap["runs"], 2)
        self.assertEqual(snap["reviews"], 1)
        self.assertEqual(snap["test_records"], 1)
        self.assertTrue(snap["locked_during_dev"])
        self.assertGreaterEqual(snap["artifacts_present"], 2)
        norm_dev = snap["normalized_dev"]
        self.assertEqual(validate_dev_result(norm_dev.structured_output), [])
        self.assertEqual(norm_dev.produced_commit, norm_dev.structured_output["candidate_commit"])
        self.assertEqual(norm_dev.tests_run.get("unit-safe-divide"), "passed")

    def test_quality_gate_and_quota_and_tree_binding(self) -> None:
        self.assertNotEqual(self._run_scenario(edits={"acceptance": []})[0], "PASS")
        s0 = json.loads((ROOT / "fixtures/p1/review_s0_round1.json").read_text(encoding="utf-8"))["issues"][0]
        self.assertNotEqual(self._run_scenario(edits={"issues": [s0]})[0], "PASS")
        self.assertNotEqual(
            self._run_scenario(edits={"stage_id": "OTHER", "review_round": 9})[0], "PASS"
        )
        self.assertNotEqual(self._run_scenario(reviewer_denied=True)[0], "PASS")
        self.assertNotEqual(self._run_scenario(dev_changes={"status": "blocked"})[0], "PASS")
        self.assertNotEqual(self._run_scenario(mutate_after_test=True)[0], "PASS")
        verdict, snap = self._run_scenario(quota_exhaust_mid_run=True)
        self.assertEqual(verdict, "FAIL")
        self.assertEqual(snap["codex"].model_call_count, 0)

    def test_nested_agy_denial_and_auth_windows_and_model_effort(self) -> None:
        # Nested agy denial (S0-05)
        stream = [
            {"event": "init", "init": {"model": DEV.model, "cwd": "sample"}},
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 6,
                    "step_type": "tool",
                    "state": "ERROR",
                    "tool_info": {"name": "edit_file", "error": {"type": "TOOL_ERROR", "message": "Permission denied"}},
                },
            },
            {"event": "result", "result": {"status": "SUCCESS", "structured_output": {"status": "completed"}}},
        ]
        agy = AgyAdapter(binary_path=Path(__file__))
        req = RunRequest("s", "p", 1, "P2-S1", DEV, ".", "t", 1)
        proc = SimpleNamespace(
            stdout=io.StringIO("".join(json.dumps(x) + "\n" for x in stream)),
            stderr=io.StringIO(),
            wait=lambda timeout: 0,
        )
        handle = RunHandle(req.run_id, agy.provider)
        agy._runs[req.run_id] = _AgyRunState(req, proc, SimpleNamespace(cleanup=lambda: None))
        events = list(agy.stream_events(handle))
        result = agy.collect_result(handle)
        self.assertEqual((events[1].denied, result.required_step_denied), (True, True))

        # agy unknown login billing (S0-04)
        usage = {
            "num_turns": 0,
            "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [{"window": "weekly", "remaining_fraction": 0.8}, {"window": "5h", "remaining_fraction": 0.5}]}]}},
        }
        with patch.object(
            agy,
            "_run_cli",
            side_effect=[
                subprocess.CompletedProcess([], 0, "unknown billing", ""),
                subprocess.CompletedProcess([], 0, json.dumps(usage), ""),
            ],
        ):
            self.assertEqual(agy.check_auth(DEV).billing_source, "unknown")

        # Codex secondary window exhausted (S0-04)
        codex = CodexAdapter(binary_path=Path(__file__))
        probe = {
            "account": {"type": "chatgpt"},
            "models": [],
            "limits": {
                "rateLimits": {
                    "credits": {"hasCredits": False, "unlimited": False},
                    "primary": {"usedPercent": 20},
                    "secondary": {"usedPercent": 100},
                }
            },
        }
        with patch.object(codex, "_probe_app_server", return_value=probe):
            self.assertEqual(codex.check_auth(REV).quota_status, "exhausted")

        # Per-model effort validation (S1-01)
        codex._update_capabilities_from_models(
            [
                {"model": "m1", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
                {"model": "m2", "supportedReasoningEfforts": [{"reasoningEffort": "max"}]},
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            c = DevFlowController(DevFlowConfig(db_path=Path(tmp) / "db", evidence_dir=Path(tmp) / "ev"), {"codex": codex})
            try:
                stub = MockAdapter("codex")
                with patch.object(codex, "check_available", return_value=stub.availability), patch.object(codex, "check_auth", return_value=stub.auth):
                    ok, *_ = c._check_dispatch_eligibility(role_config=replace(REV, model="m1", reasoning_effort="max"), dispatch_kind=DispatchKind.START)
                self.assertFalse(ok)
            finally:
                c.close()

    def test_silent_app_server_timeout_and_git_safety(self) -> None:
        # Silent app-server times out promptly (S0-11)
        codex = CodexAdapter(binary_path=Path(sys.executable))
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", "import time; time.sleep(2)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        with child, patch("devflow.codex_adapter.subprocess.Popen", return_value=child):
            t0 = time.monotonic()
            try:
                with self.assertRaises(TimeoutError):
                    codex._probe_app_server(timeout_seconds=0.2)
            finally:
                elapsed = time.monotonic() - t0
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=4)
        self.assertLess(elapsed, 1.5)

        # Dirty branch switch, parent drift, and Chinese filenames (S0-07, S1-02)
        with tempfile.TemporaryDirectory() as tmp:
            ws, sha = _make_git_repo(Path(tmp) / "repo")
            (ws.path / "结果.txt").write_text("ok\n", encoding="utf-8")
            self.assertEqual(ws.dirty_files(), ["结果.txt"])
            with self.assertRaises(GitWorkspaceError):
                ws.create_or_switch_branch("devflow/dirty")
            (ws.path / "结果.txt").unlink()
            ws.create_or_switch_branch("devflow/drift")
            ws._git(["commit", "--allow-empty", "-m", "drift"])
            (ws.path / "app.py").write_text("x = 9\n", encoding="utf-8")
            with self.assertRaises(GitWorkspaceError):
                ws.commit_checkpoint(base_commit=sha, message="should fail", allowed_globs=["app.py"])


if __name__ == "__main__":
    unittest.main()
