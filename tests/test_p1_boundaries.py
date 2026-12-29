"""P1: interrupted handoffs, contradictory evidence and stop/continue ordering."""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from tests.test_controller_flow import BASE, C1, C2, _setup_controller
from tests.test_review_regressions import _dev, _rev, _s0, _valid_review
from devflow.mock_adapter import make_review_step


class TestP1Boundaries(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctrl, self.dev, self.review = _setup_controller(self.root)
        self.addCleanup(self.ctrl.close)
        self.ctrl.add_stage(project_id="p1", stage_id="P2", title="sample", base_commit=BASE,
                            acceptance_ids=["AC-01"], required_tests=["test-17"])
        self.ctrl.enqueue_stage(project_id="p1", stage_id="P2")

    def stage(self):
        return self.ctrl.get_stage("p1", "P2")

    def run_conflicting_dev(self, **fields):
        step = _dev()
        build = step.result_factory
        step.result_factory = lambda req, handle: replace(build(req, handle), **fields)
        self.dev.push_script(step)
        self.review.push_script(_rev())
        self.ctrl.run_until_idle()
        self.assertEqual(self.stage()["status"], "PAUSED")
        self.assertIsNone(self.stage()["active_candidate_commit"])
        self.assertEqual(self.review.model_call_count, 0)

    def test_no_fallback_to_self_reported_tests(self):
        self.run_conflicting_dev(tests_run={})

    def test_no_fallback_to_self_reported_commit(self):
        self.run_conflicting_dev(produced_commit=None)

    def test_changed_files_must_match_execution(self):
        self.run_conflicting_dev(changed_files=("another.py",))

    def test_test_record_cannot_point_to_an_unrelated_note(self):
        self.dev.push_script(_dev())
        self.review.push_script(_rev())
        self.ctrl.run_until_idle(max_steps=1)
        note = self.ctrl.evidence.put_text(project_id="p1", stage_id="P2", candidate_commit=C1,
                                           kind="note", text="not a test run")
        self.ctrl.db.conn.execute("UPDATE test_records SET evidence_id = ?", (note,))
        self.ctrl.run_until_idle()
        self.assertEqual(self.stage()["current_step"], "EVIDENCE_GAP")

    def test_new_s0_cannot_arrive_already_accepted(self):
        self.dev.push_script(_dev())
        payload = _valid_review()
        payload["issues"] = [dict(_s0()["issues"][0], status="accepted_risk")]
        self.review.push_script(make_review_step(payload=payload))
        self.ctrl.run_until_idle(max_steps=2)
        self.assertEqual(self.stage()["status"], "PAUSED")
        self.assertEqual(self.ctrl.get_issues("p1")[0]["status"], "open")

    def test_combined_downgrade_and_close_keeps_s0_open(self):
        self.dev.push_script(_dev())
        self.review.push_script(make_review_step(payload=_s0()))
        self.dev.push_script(_dev(C2))
        payload = _valid_review(C2, 2)
        payload["issues"] = [dict(_s0()["issues"][0], severity="S1",
                                  status="reverified_closed", evidence="test-17")]
        self.review.push_script(make_review_step(payload=payload))
        self.ctrl.run_until_idle(max_steps=4)
        self.assertEqual(self.stage()["status"], "PAUSED")
        self.assertEqual(self.ctrl.get_issues("p1")[0]["status"], "open")

    def test_stop_during_preflight_keeps_user_decision(self):
        def stop_then_timeout(_):
            self.ctrl.stop_stage("p1", "P2")
            raise TimeoutError("auth interrupted")

        with patch.object(self.dev, "check_auth", side_effect=stop_then_timeout):
            self.ctrl.run_until_idle()
        self.assertEqual(self.stage()["current_step"], "USER_STOPPED")
        self.assertEqual(self.dev.model_call_count, 0)

    def test_stop_after_result_persisted_before_verdict(self):
        self.dev.push_script(_dev())
        self.review.push_script(_rev())
        commit = self.ctrl._commit_review_verdict

        def stop_then_commit(**kwargs):
            self.ctrl.stop_stage("p1", "P2")
            return commit(**kwargs)

        with patch.object(self.ctrl, "_commit_review_verdict", side_effect=stop_then_commit):
            self.ctrl.run_until_idle()
        self.assertEqual(self.stage()["current_step"], "USER_STOPPED")
        self.assertEqual(self.ctrl.db.conn.execute("SELECT count(*) FROM reviews").fetchone()[0], 0)

    def test_stop_after_result_persisted_before_candidate(self):
        self.dev.push_script(_dev())
        commit = self.ctrl._commit_dev_result

        def stop_then_commit(**kwargs):
            self.ctrl.stop_stage("p1", "P2")
            return commit(**kwargs)

        with patch.object(self.ctrl, "_commit_dev_result", side_effect=stop_then_commit):
            self.ctrl.run_until_idle(max_steps=1)
        self.assertEqual(self.stage()["current_step"], "USER_STOPPED")
        self.assertEqual(self.ctrl.get_status_summary()["queued_items"], 0)

    def test_reserved_task_cannot_switch_workspace_after_preflight(self):
        self.dev.push_script(_dev())
        dispatch = self.ctrl.try_dispatch_next()
        self.ctrl.register_project(project_id="p1", name="new", workspace_path=str(self.root / "new"))
        self.ctrl.execute_dispatched_run(dispatch)
        self.assertEqual(self.dev.model_call_count, 0)
        self.assertEqual(self.ctrl.get_status_summary()["active_runs"], 0)
        self.assertEqual(self.stage()["status"], "PAUSED")

    def test_same_reservation_is_not_executed_twice(self):
        self.dev.push_script(_dev())
        self.dev.push_script(_dev(C2))
        dispatch = self.ctrl.try_dispatch_next()
        self.ctrl.execute_dispatched_run(dispatch)
        self.ctrl.execute_dispatched_run(dispatch)
        self.assertEqual(self.dev.model_call_count, 1)
        self.assertEqual(self.stage()["active_candidate_commit"], C1)

    def test_unresolved_s0_survives_location_and_issue_list_changes(self):
        for n in range(1, 4):
            sha = str(n) * 40
            self.dev.push_script(_dev(sha))
            review = _s0()
            review.update(candidate_commit=sha, review_round=n)
            issue = review["issues"][0]
            issue.update(line=42 + n, evidence=f"case-{n}")
            if n == 2:
                review["issues"].append(dict(issue, id="P2-002"))
            self.review.push_script(make_review_step(payload=review))
        self.ctrl.run_until_idle(max_steps=6)
        self.assertEqual(self.stage()["current_step"], "REMEDIATION_EXHAUSTED")
        self.assertEqual(self.stage()["remediation_count"], 2)
        self.assertEqual(self.stage()["review_round"], 3)

    def test_multiple_continue_requests_schedule_once(self):
        self.ctrl.pause_stage("p1", "P2")
        self.ctrl.continue_stage("p1", "P2")
        self.ctrl.continue_stage("p1", "P2")
        self.assertEqual(self.ctrl.get_status_summary()["queued_items"], 1)

    def test_invalid_raw_enum_pauses_instead_of_raising(self):
        self.dev.push_script(_dev())
        self.review.push_script(make_review_step(payload=None, raw_output=json.dumps(
            dict(_valid_review(), verdict=["pass"]))))
        self.ctrl.run_until_idle()
        self.assertEqual(self.stage()["status"], "PAUSED")
        self.assertEqual(self.stage()["last_error_category"], "SCHEMA_VIOLATION")

    def test_same_review_cannot_both_open_and_close_s0(self):
        self.dev.push_script(_dev())
        payload = _valid_review()
        issue = _s0()["issues"][0]
        payload["issues"] = [issue, dict(issue, status="reverified_closed", evidence="test-17")]
        self.review.push_script(make_review_step(payload=payload))
        self.ctrl.run_until_idle(max_steps=2)
        self.assertEqual(self.stage()["status"], "PAUSED")

    def test_recovery_handles_missing_persisted_result(self):
        self.dev.push_script(_dev())
        run = self.ctrl.try_dispatch_next()
        result = self.ctrl.execute_dispatched_run(run, stop_after_persist=True)
        rec = self.ctrl.evidence.get_record(result["evidence_id"])
        (self.root / "ev" / rec["rel_path"]).unlink()
        self.ctrl.recover()
        self.assertEqual(self.stage()["current_step"], "EVIDENCE_GAP")
        self.assertEqual(self.ctrl.recover(), [])
        self.assertEqual(self.review.model_call_count, 0)

    def test_stop_during_start_is_forwarded_once_handle_arrives(self):
        step = _dev()
        step.on_start = lambda req, handle: self.ctrl.stop_stage("p1", "P2")
        self.dev.push_script(step)
        run = self.ctrl.try_dispatch_next()
        self.ctrl.execute_dispatched_run(run)
        self.assertEqual(self.dev.cancelled_run_ids, [run.run_id])
        self.assertEqual(self.stage()["current_step"], "USER_STOPPED")
        self.assertEqual(self.ctrl.get_status_summary()["queued_items"], 0)

    def test_manual_and_auto_continue_share_one_queue_entry(self):
        self.dev.auth = replace(self.dev.auth, quota_status="exhausted")
        self.ctrl.run_until_idle()
        self.dev.auth = replace(self.dev.auth, quota_status="available")
        self.ctrl.notify_quota_recovered(self.dev.provider, "recovered")
        self.ctrl.continue_stage("p1", "P2")
        self.assertEqual(self.ctrl.get_status_summary()["queued_items"], 1)

    def test_dispatch_failure_with_unknown_outcome_preserves_lock(self):
        with patch.object(self.dev, "start", side_effect=TimeoutError("start unconfirmed")):
            self.ctrl.run_until_idle()
        self.assertEqual(self.stage()["status"], "PAUSED")
        summary = self.ctrl.get_status_summary()
        self.assertEqual((summary["active_runs"], len(summary["workspace_locks"])), (1, 1))
        self.assertIsNone(self.ctrl.continue_stage("p1", "P2"))
        self.assertFalse(self.ctrl.stop_stage("p1", "P2")["termination_confirmed"])
        self.assertEqual(self.ctrl.recover(), [])
        self.assertEqual(self.stage()["current_step"], "USER_STOPPED")

    def test_interrupted_event_stream_can_still_be_stopped(self):
        self.dev.push_script(_dev())
        with patch.object(self.dev, "stream_events", side_effect=TimeoutError("stream interrupted")):
            self.ctrl.run_until_idle()
        self.assertEqual(self.stage()["status"], "PAUSED")
        self.assertEqual(self.ctrl.get_status_summary()["active_runs"], 1)
        self.assertTrue(self.ctrl.stop_stage("p1", "P2")["termination_confirmed"])
        self.assertEqual(self.dev.cancelled_run_ids, [self.dev.calls[0]["run_id"]])
        self.assertEqual(self.ctrl.get_status_summary()["workspace_locks"], [])
