from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devflow.config import DevFlowConfig
from devflow.controller import DevFlowController
from devflow.mock_adapter import MockAdapter, make_dev_step, make_review_step
from devflow.models import RoleConfig, RunRole, StageStatus, StageStep
from tests.test_controller_flow import BASE, C1, C2, FIXTURES, _setup_controller


def _dev(sha: str = C1):
    return make_dev_step(
        stage_id="P2",
        base_commit=BASE,
        candidate_commit=sha,
        changed_files=["src/export.py"],
        tests_run={"test-17": "passed"},
    )


def _valid_review(sha: str = C1, rr: int = 1) -> dict:
    return {
        "schema_version": 1,
        "stage_id": "P2",
        "candidate_commit": sha,
        "review_round": rr,
        "acceptance": [{"id": "AC-01", "status": "passed", "evidence": "test-17"}],
        "issues": [],
        "verdict": "pass",
    }


def _rev(**kw):
    return make_review_step(payload=_valid_review(), **kw)


def _s0() -> dict:
    return json.loads((FIXTURES / "review_s0_round1.json").read_text(encoding="utf-8"))


class TestP1ReviewRegressions(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = Path(tmp.name)
        self.c, self.a, self.b = _setup_controller(self.p)
        self.addCleanup(lambda: self.c.close())
        self.c.add_stage(
            project_id="p1",
            stage_id="P2",
            title="sample",
            base_commit=BASE,
            acceptance_ids=["AC-01"],
            required_tests=["test-17"],
        )
        self.c.enqueue_stage(project_id="p1", stage_id="P2")

    def state(self) -> dict:
        return self.c.get_stage("p1", "P2")

    def restart(self) -> None:
        cfg = self.c.config
        self.c.close()
        self.a = MockAdapter("mock-agy")
        self.b = MockAdapter("mock-codex")
        self.c = DevFlowController(cfg, {"mock-agy": self.a, "mock-codex": self.b})
        self.c.recover()

    def assert_not_released(self) -> None:
        self.assertNotIn(self.state()["status"], ("PASSED", "CONDITIONAL_PASSED"))

    # --- S0-01 ---
    def _conflicting_dev(self, **changes) -> None:
        step = _dev()
        original = step.result_factory
        assert original is not None

        def result(req, handle):
            obj = original(req, handle)
            if "status" in changes:
                return dataclasses.replace(obj, structured_output=dict(obj.structured_output, status=changes["status"]))
            return dataclasses.replace(obj, **changes)

        step.result_factory = result
        self.a.push_script(step)
        self.b.push_script(_rev())
        self.c.run_until_idle()
        self.assert_not_released()

    def test_s0_01_failed_blocked_and_conflicts_rejected(self) -> None:
        for label, kw in (
            ("failed", {"status": "failed"}),
            ("blocked", {"status": "blocked"}),
            ("test_conflict", {"tests_run": {"test-17": "failed"}}),
            ("commit_conflict", {"produced_commit": C2}),
            ("wrong_run_id", {"run_id": "previous-run"}),
        ):
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp_sub:
                    c_sub, a_sub, b_sub = _setup_controller(Path(tmp_sub))
                    try:
                        c_sub.add_stage(
                            project_id="p1",
                            stage_id="P2",
                            title="sample",
                            base_commit=BASE,
                            acceptance_ids=["AC-01"],
                            required_tests=["test-17"],
                        )
                        c_sub.enqueue_stage(project_id="p1", stage_id="P2")
                        step = _dev()
                        original = step.result_factory
                        assert original is not None

                        def result(req, handle, _changes=kw, _orig=original):
                            obj = _orig(req, handle)
                            if "status" in _changes:
                                return dataclasses.replace(obj, structured_output=dict(obj.structured_output, status=_changes["status"]))
                            return dataclasses.replace(obj, **_changes)

                        step.result_factory = result
                        a_sub.push_script(step)
                        b_sub.push_script(_rev())
                        c_sub.run_until_idle()
                        self.assertNotIn(c_sub.get_stage("p1", "P2")["status"], ("PASSED", "CONDITIONAL_PASSED"))
                    finally:
                        c_sub.close()

    def test_s0_01_review_non_success_terminal_rejected(self) -> None:
        self.a.push_script(_dev())
        self.b.push_script(_rev(terminal_event="turn.failed"))
        self.c.run_until_idle()
        self.assert_not_released()

    # --- S0-02 ---
    def test_s0_02_missing_test_file_and_unbound_note_rejected(self) -> None:
        self.a.push_script(_dev())
        self.b.push_script(_rev())
        self.c.run_until_idle(max_steps=1)
        eid = self.c.db.conn.execute("SELECT evidence_id FROM test_records").fetchone()[0]
        rec = self.c.evidence.get_record(eid)
        assert rec is not None
        (self.p / "ev" / rec["rel_path"]).unlink()
        self.c.run_until_idle()
        self.assert_not_released()

        with tempfile.TemporaryDirectory() as tmp2:
            c2, a2, b2 = _setup_controller(Path(tmp2))
            try:
                c2.add_stage(project_id="p1", stage_id="P2", title="note", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["test-17"])
                c2.enqueue_stage(project_id="p1", stage_id="P2")
                a2.push_script(_dev())
                pl = _valid_review()
                pl["acceptance"][0]["evidence"] = c2.evidence.put_text(project_id="p1", kind="note", text="unrelated", stage_id="OTHER")
                b2.push_script(make_review_step(payload=pl))
                c2.run_until_idle()
                self.assertNotIn(c2.get_stage("p1", "P2")["status"], ("PASSED", "CONDITIONAL_PASSED"))
            finally:
                c2.close()

    # --- S0-03 ---
    def test_s0_03_s0_cannot_be_accepted_or_downgraded_by_model(self) -> None:
        for label, changes in (
            ("accepted_risk", {"status": "accepted_risk"}),
            ("downgraded_to_s1", {"severity": "S1"}),
        ):
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp2:
                    c2, a2, b2 = _setup_controller(Path(tmp2))
                    try:
                        c2.add_stage(project_id="p1", stage_id="P2", title="s0", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["test-17"])
                        c2.enqueue_stage(project_id="p1", stage_id="P2")
                        a2.push_script(_dev())
                        b2.push_script(make_review_step(payload=_s0()))
                        a2.push_script(_dev(C2))
                        pl = _valid_review(C2, 2)
                        pl["issues"] = [dict(_s0()["issues"][0], evidence="unverified-ref", **changes)]
                        b2.push_script(make_review_step(payload=pl))
                        c2.run_until_idle()
                        st = c2.get_stage("p1", "P2")
                        self.assertEqual(st["status"], StageStatus.PAUSED.value)
                        iss = c2.get_issues("p1", "P2")[0]
                        self.assertEqual(iss["severity"], "S0")
                        self.assertEqual(iss["status"], "open")
                    finally:
                        c2.close()

    # --- S0-04 ---
    def test_s0_04_pause_and_stop_block_queued_reserved_and_late_results(self) -> None:
        # Queued stop
        self.a.push_script(_dev())
        self.b.push_script(_rev())
        self.c.stop_stage("p1", "P2")
        self.c.run_until_idle()
        self.assertEqual((self.a.model_call_count, self.state()["status"]), (0, "PAUSED"))

        # Queued pause
        with tempfile.TemporaryDirectory() as tmp2:
            c2, a2, _ = _setup_controller(Path(tmp2))
            try:
                c2.add_stage(project_id="p1", stage_id="P2", title="pause", base_commit=BASE)
                c2.enqueue_stage(project_id="p1", stage_id="P2")
                a2.push_script(_dev())
                c2.pause_stage("p1", "P2")
                c2.run_until_idle()
                self.assertEqual((a2.model_call_count, c2.get_stage("p1", "P2")["status"]), (0, "PAUSED"))
            finally:
                c2.close()

        # Reserved stop
        with tempfile.TemporaryDirectory() as tmp3:
            c3, a3, _ = _setup_controller(Path(tmp3))
            try:
                c3.add_stage(project_id="p1", stage_id="P2", title="res", base_commit=BASE)
                c3.enqueue_stage(project_id="p1", stage_id="P2")
                a3.push_script(_dev())
                d = c3.try_dispatch_next()
                assert d is not None
                c3.stop_stage("p1", "P2")
                c3.execute_dispatched_run(d)
                self.assertEqual(a3.model_call_count, 0)
            finally:
                c3.close()

        # Late result ignored
        with tempfile.TemporaryDirectory() as tmp4:
            c4, a4, b4 = _setup_controller(Path(tmp4))
            try:
                c4.add_stage(project_id="p1", stage_id="P2", title="late", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["test-17"])
                c4.enqueue_stage(project_id="p1", stage_id="P2")
                step = _dev()
                step.on_finish = lambda req, h: c4.stop_stage("p1", "P2")
                a4.push_script(step)
                b4.push_script(_rev())
                c4.run_until_idle()
                self.assertEqual(b4.model_call_count, 0)
                self.assertEqual(c4.get_stage("p1", "P2")["current_step"], StageStep.USER_STOPPED.value)
            finally:
                c4.close()

    # --- S0-05 ---
    def test_s0_05_workspace_change_invalidates_stale_queue_and_locks_current(self) -> None:
        self.c.set_max_concurrency(2)
        for pid in ("p1", "p2"):
            self.c.register_project(project_id=pid, name=pid, workspace_path=str(self.p / "new"))
        self.c.set_role_config("p2", self.c.get_role_config("p1", "developer"))
        self.c.add_stage(project_id="p2", stage_id="P2", title="step", base_commit=BASE)
        self.c.enqueue_stage(project_id="p2", stage_id="P2")
        first, second = self.c.try_dispatch_next(), self.c.try_dispatch_next()
        self.assertFalse(first and second and first.workspace_raw == second.workspace_raw)

    # --- S0-06 ---
    def test_s0_06_three_handoff_restart_windows(self) -> None:
        # 1. First dev persisted -> restart before candidate created (reviewer never ran before)
        self.a.push_script(_dev())
        d = self.c.try_dispatch_next()
        assert d is not None
        self.c.execute_dispatched_run(d, stop_after_persist=True)
        self.restart()
        self.b.push_script(_rev())
        self.c.run_until_idle()
        self.assertEqual((self.a.model_call_count, self.b.model_call_count, self.state()["status"]), (0, 1, "PASSED"))

        # 2. S0 verdict committed -> restart before remediation enqueue
        with tempfile.TemporaryDirectory() as tmp2:
            c2, a2, b2 = _setup_controller(Path(tmp2))
            try:
                c2.add_stage(project_id="p1", stage_id="P2", title="s0", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["test-17"])
                c2.enqueue_stage(project_id="p1", stage_id="P2")
                a2.push_script(_dev())
                b2.push_script(make_review_step(payload=_s0()))
                c2.run_until_idle(max_steps=1)
                with patch.object(c2, "enqueue_stage", side_effect=InterruptedError("handoff")):
                    try:
                        c2.run_until_idle()
                    except InterruptedError:
                        pass
                cfg = c2.config
                c2.close()
                c2 = DevFlowController(cfg, {"mock-agy": MockAdapter("mock-agy"), "mock-codex": MockAdapter("mock-codex")})
                c2.recover()
                self.assertEqual(c2.get_status_summary()["queued_items"], 1)
            finally:
                c2.close()

        # 3. Passed verdict committed -> restart before downstream enqueue
        with tempfile.TemporaryDirectory() as tmp3:
            c3, a3, b3 = _setup_controller(Path(tmp3))
            try:
                c3.add_stage(project_id="p1", stage_id="P2", title="p2", base_commit=BASE, acceptance_ids=["AC-01"], required_tests=["test-17"])
                c3.add_stage(project_id="p1", stage_id="P3", title="p3", base_commit=BASE, depends_on=["P2"])
                c3.enqueue_stage(project_id="p1", stage_id="P2")
                a3.push_script(_dev())
                b3.push_script(_rev())
                c3.run_until_idle(max_steps=1)
                with patch.object(c3, "_enqueue_unlocked_downstream", side_effect=InterruptedError("handoff")):
                    try:
                        c3.run_until_idle()
                    except InterruptedError:
                        pass
                cfg = c3.config
                c3.close()
                c3 = DevFlowController(cfg, {"mock-agy": MockAdapter("mock-agy"), "mock-codex": MockAdapter("mock-codex")})
                c3.recover()
                self.assertEqual(c3.get_status_summary()["queued_items"], 1)
            finally:
                c3.close()

    # --- S0-07 ---
    def test_s0_07_retry_after_invalid_json_succeeds(self) -> None:
        self.a.push_script(_dev())
        self.b.push_script(make_review_step(payload=None, raw_output="{bad"))
        self.c.run_until_idle()
        self.assertEqual(self.state()["status"], "PAUSED")
        self.c.continue_stage("p1", "P2")
        self.b.push_script(make_review_step(payload=_valid_review(C1, self.state()["review_round"] + 1)))
        self.c.run_until_idle()
        self.assertEqual(self.state()["status"], "PASSED")

    # --- S0-08 ---
    def test_s0_08_premature_quota_notification_does_not_block_real_recovery(self) -> None:
        self.a.auth = dataclasses.replace(self.a.auth, quota_status="exhausted")
        self.c.run_until_idle()
        self.c.notify_quota_recovered(self.a.provider, "early")
        self.c.run_until_idle()
        self.a.auth = dataclasses.replace(self.a.auth, quota_status="available")
        self.c.notify_quota_recovered(self.a.provider, "confirmed")
        self.assertEqual(self.c.get_status_summary()["queued_items"], 1)

    # --- S0-09 ---
    def test_s0_09_auth_exception_releases_slot_and_allows_other_project(self) -> None:
        with patch.object(self.a, "check_auth", side_effect=TimeoutError("metadata unavailable")):
            self.c.run_until_idle()
        summary = self.c.get_status_summary()
        self.assertEqual((self.state()["status"], summary["active_runs"], len(summary["workspace_locks"])), ("PAUSED", 0, 0))

        # Another project can now acquire the single slot
        self.c.register_project(project_id="p2", name="Other", workspace_path=str(self.p / "ws2"))
        self.c.set_role_config("p2", self.c.get_role_config("p1", "developer"))
        self.c.add_stage(project_id="p2", stage_id="S1", title="Other", base_commit=BASE)
        self.c.enqueue_stage(project_id="p2", stage_id="S1")
        self.a.push_script(make_dev_step(stage_id="S1", base_commit=BASE, candidate_commit=C2, changed_files=["b.py"]))
        self.c.run_until_idle()
        self.assertEqual(self.a.model_call_count, 1)

    # --- S0-10 ---
    def test_s0_10_reviewer_forced_readonly_and_blocked_without_capability(self) -> None:
        self.b.capabilities = dataclasses.replace(self.b.capabilities, readonly_enforcement=False)
        rcfg = RoleConfig(role="reviewer", provider=self.b.provider, model="mock-review")
        self.assertTrue(rcfg.readonly)
        self.c.set_role_config("p1", rcfg)
        self.a.push_script(_dev())
        self.b.push_script(_rev())
        self.c.run_until_idle()
        self.assertEqual(self.b.model_call_count, 0)

    # --- S1-01 ---
    def test_s1_01_valid_raw_json_only_does_not_crash(self) -> None:
        self.a.push_script(_dev())
        self.b.push_script(make_review_step(payload=None, raw_output=json.dumps(_valid_review())))
        self.c.run_until_idle()
        self.assertEqual(self.state()["status"], "PASSED")

    # --- S1-02 ---
    def test_s1_02_changing_evidence_label_cannot_reset_no_progress(self) -> None:
        for n in (1, 2, 3):
            sha = str(n) * 40
            self.a.push_script(_dev(sha))
            pl = _s0()
            pl.update(candidate_commit=sha, review_round=n)
            pl["issues"][0]["evidence"] = f"test-round-{n}"
            self.b.push_script(make_review_step(payload=pl))
        self.c.run_until_idle(max_steps=6)
        self.assertEqual(self.state()["status"], "PAUSED")


if __name__ == "__main__":
    unittest.main()
