from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devflow.config import DevFlowConfig
from devflow.controller import DevFlowController
from devflow.mock_adapter import MockAdapter, make_dev_step, make_review_step
from devflow.models import ErrorCategory, RoleConfig, RunRole, StageStatus, StageStep

BASE = "0" * 40
C1 = "1" * 40


class TestRecoveryAndAnomalies(unittest.TestCase):
    def _make(self, tmp: Path):
        cfg = DevFlowConfig(db_path=tmp / "df.db", evidence_dir=tmp / "ev", max_concurrency=1)
        agy = MockAdapter("mock-agy")
        codex = MockAdapter("mock-codex")
        ctrl = DevFlowController(cfg, {"mock-agy": agy, "mock-codex": codex})
        ctrl.register_project(project_id="p1", name="P1", workspace_path=str(tmp / "ws"))
        ctrl.set_role_config("p1", RoleConfig(role=RunRole.DEVELOPER.value, provider="mock-agy", model="gemini-4-neon-high", reasoning_effort="high"))
        ctrl.set_role_config("p1", RoleConfig(role=RunRole.REVIEWER.value, provider="mock-codex", model="gpt-6.3-astra", reasoning_effort="max", readonly=True))
        return cfg, ctrl, agy, codex

    def test_crash_after_review_persisted_recovers_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, ctrl1, agy, codex = self._make(Path(tmp))
            ctrl1.add_stage(project_id="p1", stage_id="S1", title="Stage 1", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["t1"])
            ctrl1.add_stage(project_id="p1", stage_id="S2", title="Stage 2", base_commit=BASE, depends_on=["S1"])

            agy.push_script(make_dev_step(stage_id="S1", base_commit=BASE, candidate_commit=C1, changed_files=["a.py"], tests_run={"t1": "passed"}))
            codex.push_script(
                make_review_step(
                    payload={
                        "schema_version": 1,
                        "stage_id": "S1",
                        "candidate_commit": C1,
                        "review_round": 1,
                        "acceptance": [{"id": "AC-01", "status": "passed", "evidence": "t1"}],
                        "issues": [],
                        "verdict": "pass",
                    }
                )
            )
            ctrl1.enqueue_stage(project_id="p1", stage_id="S1", role=RunRole.DEVELOPER.value)
            d1 = ctrl1.try_dispatch_next()
            assert d1 is not None
            ctrl1.execute_dispatched_run(d1)
            d2 = ctrl1.try_dispatch_next()
            assert d2 is not None
            crash = ctrl1.execute_dispatched_run(d2, stop_after_persist=True)
            self.assertEqual(crash["outcome"], "simulated_crash_after_persist")
            self.assertEqual(ctrl1.get_stage("p1", "S1")["current_step"], StageStep.RESULT_PERSISTED.value)
            ctrl1.close()

            # Restart with fresh controller
            ctrl2 = DevFlowController(cfg, {"mock-agy": MockAdapter("mock-agy"), "mock-codex": MockAdapter("mock-codex")})
            try:
                rec1 = ctrl2.recover()
                rec2 = ctrl2.recover()
                self.assertEqual(len(rec1), 1)
                self.assertEqual(len(rec2), 0)
                self.assertEqual(ctrl2.get_stage("p1", "S1")["status"], StageStatus.PASSED.value)
                self.assertEqual(ctrl2.db.conn.execute("SELECT COUNT(*) AS c FROM reviews").fetchone()["c"], 1)
                # Downstream stage S2 auto-enqueued exactly once
                self.assertEqual(
                    ctrl2.db.conn.execute("SELECT COUNT(*) AS c FROM queue_items WHERE stage_id = 'S2'").fetchone()["c"],
                    1,
                )
            finally:
                ctrl2.close()

    def test_invalid_json_timeout_required_step_denied_and_envelope_error(self) -> None:
        scenarios = [
            (
                "invalid_json",
                make_review_step(payload=None, raw_output="{bad json", terminal_event="turn.completed"),
                ErrorCategory.INVALID_JSON.value,
            ),
            (
                "timeout",
                make_review_step(payload=None, terminal_event=None, exit_code=124, error_category=ErrorCategory.TIMEOUT, error_message="timed out after 300s"),
                ErrorCategory.TIMEOUT.value,
            ),
            (
                "required_step_denied_with_success",
                make_review_step(
                    payload={
                        "schema_version": 1,
                        "stage_id": "S1",
                        "candidate_commit": C1,
                        "review_round": 1,
                        "acceptance": [{"id": "AC-01", "status": "passed", "evidence": "t1"}],
                        "issues": [],
                        "verdict": "pass",
                    },
                    terminal_event="result.SUCCESS",
                    exit_code=0,
                    required_step_denied=True,
                ),
                ErrorCategory.REQUIRED_STEP_DENIED.value,
            ),
            (
                "wrong_envelope_hierarchy",
                make_review_step(
                    payload=None,
                    terminal_event="result.SUCCESS",
                    exit_code=0,
                    envelope_error="INVALID_ENVELOPE: structured_output read at top level",
                ),
                ErrorCategory.INVALID_ENVELOPE.value,
            ),
        ]
        for label, rev_step, expected_cat in scenarios:
            with self.subTest(scenario=label):
                with tempfile.TemporaryDirectory() as tmp:
                    _, ctrl, agy, codex = self._make(Path(tmp))
                    try:
                        ctrl.add_stage(project_id="p1", stage_id="S1", title="Anomaly", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["t1"])
                        agy.push_script(make_dev_step(stage_id="S1", base_commit=BASE, candidate_commit=C1, changed_files=["a.py"], tests_run={"t1": "passed"}))
                        codex.push_script(rev_step)
                        ctrl.enqueue_stage(project_id="p1", stage_id="S1", role=RunRole.DEVELOPER.value)
                        ctrl.run_until_idle()
                        st = ctrl.get_stage("p1", "S1")
                        self.assertEqual(st["status"], StageStatus.PAUSED.value)
                        self.assertEqual(st["last_error_category"], expected_cat)
                    finally:
                        ctrl.close()

    def test_user_stop_records_cancel_and_termination_separately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, ctrl, agy, _ = self._make(Path(tmp))
            try:
                ctrl.add_stage(project_id="p1", stage_id="S1", title="Stop test", base_commit=BASE)
                ctrl.enqueue_stage(project_id="p1", stage_id="S1", role=RunRole.DEVELOPER.value)
                d = ctrl.try_dispatch_next()
                assert d is not None
                res = ctrl.stop_stage("p1", "S1", actor="tester", reason="manual abort")
                self.assertTrue(res["cancel_requested"])
                self.assertTrue(res["termination_confirmed"])
                st = ctrl.get_stage("p1", "S1")
                self.assertEqual(st["status"], StageStatus.PAUSED.value)
                self.assertEqual(st["current_step"], StageStep.USER_STOPPED.value)
                self.assertEqual(st["pause_source"], "user")
                run_row = ctrl.db.conn.execute("SELECT cancel_requested, termination_confirmed FROM runs WHERE run_id = ?", (d.run_id,)).fetchone()
                self.assertEqual(int(run_row["cancel_requested"]), 1)
                self.assertEqual(int(run_row["termination_confirmed"]), 1)

                # Quota recovery notification must NOT restart user-stopped stage
                qn = ctrl.notify_quota_recovered("mock-agy", "qn-after-stop")
                self.assertEqual(qn["auto_enqueued"], [])
                self.assertEqual(ctrl.get_stage("p1", "S1")["status"], StageStatus.PAUSED.value)
            finally:
                ctrl.close()


if __name__ == "__main__":
    unittest.main()
