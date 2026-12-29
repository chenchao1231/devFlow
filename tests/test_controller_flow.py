from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devflow.config import DevFlowConfig
from devflow.controller import DevFlowController
from devflow.mock_adapter import MockAdapter, make_dev_step, make_review_step
from devflow.models import RoleConfig, RunRole, StageStatus, StageStep

BASE = "0" * 40
C1 = "1" * 40
C2 = "2" * 40
C3 = "3" * 40
C4 = "4" * 40
FIXTURES = ROOT / "fixtures" / "p1"


def _setup_controller(tmp: Path, *, max_remediation_rounds: int = 3, max_no_progress_rounds: int = 2):
    cfg = DevFlowConfig(
        db_path=tmp / "df.db",
        evidence_dir=tmp / "ev",
        max_concurrency=1,
        max_remediation_rounds=max_remediation_rounds,
        max_no_progress_rounds=max_no_progress_rounds,
    )
    agy = MockAdapter("mock-agy")
    codex = MockAdapter("mock-codex")
    ctrl = DevFlowController(cfg, {"mock-agy": agy, "mock-codex": codex})
    ctrl.register_project(project_id="p1", name="P1 Test", workspace_path=str(tmp / "ws"))
    ctrl.set_role_config("p1", RoleConfig(role=RunRole.DEVELOPER.value, provider="mock-agy", model="gemini-4-neon-high", reasoning_effort="high"))
    ctrl.set_role_config("p1", RoleConfig(role=RunRole.REVIEWER.value, provider="mock-codex", model="gpt-6.3-astra", reasoning_effort="max", readonly=True))
    return ctrl, agy, codex


class TestControllerFlow(unittest.TestCase):
    def test_s0_remediation_then_pass_and_duplicate_events_deduped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, agy, codex = _setup_controller(Path(tmp))
            try:
                ctrl.add_stage(
                    project_id="p1",
                    stage_id="P2",
                    title="导出模块",
                    base_commit=BASE,
                    acceptance_ids=["AC-01"],
                    required_tests=["test-17"],
                )
                r1 = json.loads((FIXTURES / "review_s0_round1.json").read_text(encoding="utf-8"))
                r2 = json.loads((FIXTURES / "review_pass_round2.json").read_text(encoding="utf-8"))

                agy.push_script(make_dev_step(stage_id="P2", base_commit=BASE, candidate_commit=C1, changed_files=["src/export.py"], tests_run={"test-17": "passed"}, duplicate_event=True))
                codex.push_script(make_review_step(payload=r1, duplicate_event=True))
                agy.push_script(make_dev_step(stage_id="P2", base_commit=BASE, candidate_commit=C2, changed_files=["src/export.py"], tests_run={"test-17": "passed"}))
                codex.push_script(make_review_step(payload=r2))

                ctrl.enqueue_stage(project_id="p1", stage_id="P2", role=RunRole.DEVELOPER.value)
                ctrl.run_until_idle()

                st = ctrl.get_stage("p1", "P2")
                self.assertEqual(st["status"], StageStatus.PASSED.value)
                self.assertEqual(st["remediation_count"], 1)
                self.assertEqual(st["review_round"], 2)

                issues = ctrl.get_issues("p1", "P2")
                self.assertEqual(len(issues), 1)
                self.assertEqual(issues[0]["status"], "reverified_closed")
                self.assertEqual(issues[0]["first_seen_round"], 1)
                self.assertEqual(issues[0]["last_seen_round"], 2)

                hist_count = ctrl.db.conn.execute("SELECT COUNT(*) AS c FROM issue_history").fetchone()["c"]
                self.assertEqual(hist_count, 2)

                # Verify duplicate tool_result event was deduplicated
                dup_count = ctrl.db.conn.execute(
                    "SELECT COUNT(*) AS c FROM events WHERE dedupe_key = ?",
                    (f"P2:{C1}:edit",),
                ).fetchone()["c"]
                self.assertEqual(dup_count, 1)
            finally:
                ctrl.close()

    def test_conditional_pass_and_duplicate_s1_preserves_first_seen_round(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, agy, codex = _setup_controller(Path(tmp))
            try:
                ctrl.add_stage(
                    project_id="p1",
                    stage_id="P2",
                    title="导出模块",
                    base_commit=BASE,
                    acceptance_ids=["AC-01"],
                    required_tests=["test-17"],
                )
                s1_issue = {
                    "id": "P2-002",
                    "severity": "S1",
                    "status": "open",
                    "file": "src/export.py",
                    "line": 58,
                    "impact": "提示语缺格式说明",
                    "evidence": "case-09",
                    "fix": "补充格式名称",
                }
                agy.push_script(make_dev_step(stage_id="P2", base_commit=BASE, candidate_commit=C1, changed_files=["src/export.py"], tests_run={"test-17": "passed"}))
                # Round 1 reports S1 twice in the same list
                codex.push_script(
                    make_review_step(
                        payload={
                            "schema_version": 1,
                            "stage_id": "P2",
                            "candidate_commit": C1,
                            "review_round": 1,
                            "acceptance": [{"id": "AC-01", "status": "passed", "evidence": "test-17"}],
                            "issues": [s1_issue, dict(s1_issue)],
                            "verdict": "conditional_pass",
                        }
                    )
                )
                ctrl.enqueue_stage(project_id="p1", stage_id="P2", role=RunRole.DEVELOPER.value)
                ctrl.run_until_idle()

                st = ctrl.get_stage("p1", "P2")
                self.assertEqual(st["status"], StageStatus.CONDITIONAL_PASSED.value)
                issues = ctrl.get_issues("p1", "P2")
                self.assertEqual(len(issues), 1)
                self.assertEqual(issues[0]["first_seen_round"], 1)
            finally:
                ctrl.close()

    def test_omitting_open_s0_cannot_auto_close_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, agy, codex = _setup_controller(Path(tmp))
            try:
                ctrl.add_stage(project_id="p1", stage_id="P2", title="S0持久化", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["test-17"])
                r1 = json.loads((FIXTURES / "review_s0_round1.json").read_text(encoding="utf-8"))
                agy.push_script(make_dev_step(stage_id="P2", base_commit=BASE, candidate_commit=C1, changed_files=["src/export.py"], tests_run={"test-17": "passed"}))
                codex.push_script(make_review_step(payload=r1))
                agy.push_script(make_dev_step(stage_id="P2", base_commit=BASE, candidate_commit=C2, changed_files=["src/export.py"], tests_run={"test-17": "passed"}))
                # Round 2 omits P2-001 and claims "pass"
                codex.push_script(
                    make_review_step(
                        payload={
                            "schema_version": 1,
                            "stage_id": "P2",
                            "candidate_commit": C2,
                            "review_round": 2,
                            "acceptance": [{"id": "AC-01", "status": "passed", "evidence": "test-17"}],
                            "issues": [],
                            "verdict": "pass",
                        }
                    )
                )
                # No third script needed because it should NOT pass; pause or stop cleanly
                agy.push_script(make_dev_step(stage_id="P2", base_commit=BASE, candidate_commit=C3, changed_files=["src/export.py"], tests_run={"test-17": "passed"}))
                ctrl.enqueue_stage(project_id="p1", stage_id="P2", role=RunRole.DEVELOPER.value)
                # Step through first 4 runs only (dev1, rev1, dev2, rev2)
                for _ in range(4):
                    d = ctrl.try_dispatch_next()
                    assert d is not None
                    ctrl.execute_dispatched_run(d)
                st = ctrl.get_stage("p1", "P2")
                self.assertEqual(st["status"], StageStatus.REMEDIATING.value)
                self.assertEqual(st["remediation_count"], 2)
                issues = ctrl.get_issues("p1", "P2")
                self.assertEqual(issues[0]["status"], "open")
            finally:
                ctrl.close()

    def test_no_progress_twice_pauses_early(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, agy, codex = _setup_controller(Path(tmp), max_remediation_rounds=5, max_no_progress_rounds=2)
            try:
                ctrl.add_stage(project_id="p1", stage_id="P2", title="无进展暂停", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["test-17"])
                base_issue = {
                    "id": "P2-001",
                    "severity": "S0",
                    "status": "open",
                    "file": "src/export.py",
                    "line": 42,
                    "impact": "崩溃",
                    "evidence": "case-08",
                    "fix": "修复崩溃",
                }
                for rnd, csha in enumerate((C1, C2, C3), start=1):
                    agy.push_script(make_dev_step(stage_id="P2", base_commit=BASE, candidate_commit=csha, changed_files=["src/export.py"], tests_run={"test-17": "passed"}))
                    codex.push_script(
                        make_review_step(
                            payload={
                                "schema_version": 1,
                                "stage_id": "P2",
                                "candidate_commit": csha,
                                "review_round": rnd,
                                "acceptance": [{"id": "AC-01", "status": "failed", "evidence": "test-17"}],
                                "issues": [base_issue],
                                "verdict": "remediate",
                            }
                        )
                    )
                ctrl.enqueue_stage(project_id="p1", stage_id="P2", role=RunRole.DEVELOPER.value)
                ctrl.run_until_idle()
                st = ctrl.get_stage("p1", "P2")
                self.assertEqual(st["status"], StageStatus.PAUSED.value)
                self.assertEqual(st["current_step"], StageStep.REMEDIATION_EXHAUSTED.value)
                self.assertEqual(st["no_progress_streak"], 2)
                self.assertIn("no substantive progress", st["pause_reason"])
            finally:
                ctrl.close()

    def test_fake_done_stale_commit_and_missing_required_test_blocked(self) -> None:
        # 1. Fake done (empty acceptance with verdict=pass)
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, agy, codex = _setup_controller(Path(tmp))
            try:
                ctrl.add_stage(project_id="p1", stage_id="P2", title="伪完成", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["test-17"])
                fake = json.loads((FIXTURES / "review_invalid_fake_done.json").read_text(encoding="utf-8"))
                agy.push_script(make_dev_step(stage_id="P2", base_commit=BASE, candidate_commit=C2, changed_files=["a.py"], tests_run={"test-17": "passed"}))
                codex.push_script(make_review_step(payload=fake))
                ctrl.enqueue_stage(project_id="p1", stage_id="P2", role=RunRole.DEVELOPER.value)
                ctrl.run_until_idle()
                st = ctrl.get_stage("p1", "P2")
                self.assertEqual(st["status"], StageStatus.PAUSED.value)
                self.assertEqual(st["current_step"], StageStep.EVIDENCE_GAP.value)
            finally:
                ctrl.close()

        # 2. Stale commit
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, agy, codex = _setup_controller(Path(tmp))
            try:
                ctrl.add_stage(project_id="p1", stage_id="P2", title="旧提交", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["test-17"])
                stale = json.loads((FIXTURES / "review_stale_commit.json").read_text(encoding="utf-8"))
                agy.push_script(make_dev_step(stage_id="P2", base_commit=BASE, candidate_commit=C2, changed_files=["a.py"], tests_run={"test-17": "passed"}))
                codex.push_script(make_review_step(payload=stale))
                ctrl.enqueue_stage(project_id="p1", stage_id="P2", role=RunRole.DEVELOPER.value)
                ctrl.run_until_idle()
                st = ctrl.get_stage("p1", "P2")
                self.assertEqual(st["status"], StageStatus.PAUSED.value)
                self.assertEqual(st["last_error_category"], "CANDIDATE_MISMATCH")
            finally:
                ctrl.close()

        # 3. Required test not run
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, agy, codex = _setup_controller(Path(tmp))
            try:
                ctrl.add_stage(project_id="p1", stage_id="P2", title="缺必测", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["test-17", "test-99"])
                agy.push_script(make_dev_step(stage_id="P2", base_commit=BASE, candidate_commit=C2, changed_files=["a.py"], tests_run={"test-17": "passed"}))
                codex.push_script(
                    make_review_step(
                        payload={
                            "schema_version": 1,
                            "stage_id": "P2",
                            "candidate_commit": C2,
                            "review_round": 1,
                            "acceptance": [{"id": "AC-01", "status": "passed", "evidence": "test-17"}],
                            "issues": [],
                            "verdict": "pass",
                        }
                    )
                )
                ctrl.enqueue_stage(project_id="p1", stage_id="P2", role=RunRole.DEVELOPER.value)
                ctrl.run_until_idle()
                st = ctrl.get_stage("p1", "P2")
                self.assertEqual(st["status"], StageStatus.PAUSED.value)
                self.assertEqual(st["current_step"], StageStep.EVIDENCE_GAP.value)
                self.assertIn("test-99", st["pause_reason"])
            finally:
                ctrl.close()


if __name__ == "__main__":
    unittest.main()
