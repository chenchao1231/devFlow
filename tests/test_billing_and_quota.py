from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devflow.config import DevFlowConfig
from devflow.controller import DevFlowController
from devflow.mock_adapter import MockAdapter, make_dev_step
from devflow.models import (
    AuthCheckResult,
    DispatchKind,
    ErrorCategory,
    PauseSource,
    RoleConfig,
    RunRole,
    StageStatus,
)

BASE = "0" * 40
C1 = "1" * 40


class TestBillingAndQuota(unittest.TestCase):
    def test_zero_model_calls_across_start_retry_resume(self) -> None:
        cases = [
            (
                "billing_unknown",
                AuthCheckResult(auth_status="authenticated", billing_source="unknown", overage_risk=False, quota_status="available", reason="unknown billing"),
                ErrorCategory.BILLING_SOURCE_UNKNOWN.value,
                PauseSource.BILLING.value,
            ),
            (
                "overage_paid",
                AuthCheckResult(auth_status="authenticated", billing_source="subscription", overage_risk=True, quota_status="available", reason="overage may incur charge"),
                ErrorCategory.OVERAGE_PAYMENT_REQUIRED.value,
                PauseSource.BILLING.value,
            ),
            (
                "quota_exhausted",
                AuthCheckResult(auth_status="authenticated", billing_source="subscription", overage_risk=False, quota_status="exhausted", reason="weekly window 100%"),
                ErrorCategory.QUOTA_EXHAUSTED.value,
                PauseSource.QUOTA.value,
            ),
            (
                "quota_unknown",
                AuthCheckResult(auth_status="authenticated", billing_source="subscription", overage_risk=False, quota_status="unknown", reason="usage API unreachable"),
                ErrorCategory.QUOTA_UNKNOWN.value,
                PauseSource.QUOTA.value,
            ),
        ]
        for label, auth, expected_err, expected_pause in cases:
            for dispatch_kind in (DispatchKind.START, DispatchKind.RETRY, DispatchKind.RESUME):
                with self.subTest(case=label, kind=dispatch_kind.value):
                    with tempfile.TemporaryDirectory() as tmp:
                        cfg = DevFlowConfig(db_path=Path(tmp) / "df.db", evidence_dir=Path(tmp) / "ev")
                        agy = MockAdapter("mock-agy", auth=auth)
                        ctrl = DevFlowController(cfg, {"mock-agy": agy})
                        try:
                            ctrl.register_project(project_id="p1", name="P1", workspace_path=str(Path(tmp) / "ws"))
                            ctrl.set_role_config("p1", RoleConfig(role=RunRole.DEVELOPER.value, provider="mock-agy", model="gemini-4-neon-high", reasoning_effort="high"))
                            ctrl.add_stage(project_id="p1", stage_id="S1", title="Test", base_commit=BASE)
                            ctrl.enqueue_stage(
                                project_id="p1",
                                stage_id="S1",
                                role=RunRole.DEVELOPER.value,
                                dispatch_kind=dispatch_kind,
                                resume_session_id="sess-prev" if dispatch_kind == DispatchKind.RESUME else None,
                            )
                            res = ctrl.run_until_idle()
                            self.assertEqual(agy.model_call_count, 0, "Model call count MUST be 0!")
                            self.assertEqual(res[0]["outcome"], "blocked_before_call")
                            st = ctrl.get_stage("p1", "S1")
                            self.assertEqual(st["status"], StageStatus.PAUSED.value)
                            self.assertEqual(st["last_error_category"], expected_err)
                            self.assertEqual(st["pause_source"], expected_pause)
                            self.assertEqual(st["restricted_role"], RunRole.DEVELOPER.value)
                            self.assertTrue(len(st["pause_reason"]) > 0)
                        finally:
                            ctrl.close()

    def test_quota_recovery_auto_once_manual_waits_user_pause_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = DevFlowConfig(db_path=Path(tmp) / "df.db", evidence_dir=Path(tmp) / "ev", max_concurrency=2)
            agy = MockAdapter(
                "mock-agy",
                auth=AuthCheckResult(
                    auth_status="authenticated",
                    billing_source="subscription",
                    overage_risk=False,
                    quota_status="exhausted",
                    reason="quota exhausted",
                ),
            )
            ctrl = DevFlowController(cfg, {"mock-agy": agy})
            try:
                ctrl.register_project(project_id="p-auto", name="Auto", workspace_path=str(Path(tmp) / "ws-a"), quota_recovery_policy="auto")
                ctrl.register_project(project_id="p-manual", name="Manual", workspace_path=str(Path(tmp) / "ws-m"), quota_recovery_policy="manual")
                ctrl.register_project(project_id="p-user", name="UserPaused", workspace_path=str(Path(tmp) / "ws-u"), quota_recovery_policy="auto")

                for pid in ("p-auto", "p-manual", "p-user"):
                    ctrl.set_role_config(pid, RoleConfig(role=RunRole.DEVELOPER.value, provider="mock-agy", model="gemini-4-neon-high", reasoning_effort="high"))
                    ctrl.add_stage(project_id=pid, stage_id="S1", title="Stage 1", base_commit=BASE)

                ctrl.enqueue_stage(project_id="p-auto", stage_id="S1", role=RunRole.DEVELOPER.value)
                ctrl.enqueue_stage(project_id="p-manual", stage_id="S1", role=RunRole.DEVELOPER.value)
                ctrl.run_until_idle()
                ctrl.pause_stage("p-user", "S1", reason="user took a break")

                self.assertEqual(agy.model_call_count, 0)

                # Restore quota and fire duplicate notifications (same key and new key)
                agy.auth = AuthCheckResult(
                    auth_status="authenticated",
                    billing_source="subscription",
                    overage_risk=False,
                    quota_status="available",
                    reason="quota restored",
                )
                agy.push_script(make_dev_step(stage_id="S1", base_commit=BASE, candidate_commit=C1, changed_files=["a.py"]))

                n1 = ctrl.notify_quota_recovered("mock-agy", "qn-1")
                n2 = ctrl.notify_quota_recovered("mock-agy", "qn-1")
                n3 = ctrl.notify_quota_recovered("mock-agy", "qn-2")

                self.assertEqual(n1["auto_enqueued"], ["p-auto/S1"])
                self.assertEqual(n1["manual_waiting"], ["p-manual/S1"])
                self.assertTrue(n2["duplicate"])
                self.assertEqual(n3["auto_enqueued"], [])  # deduped even with different notification key!

                ctrl.run_until_idle()
                # Only p-auto executed once
                self.assertEqual(agy.model_call_count, 1)
                self.assertEqual(ctrl.get_stage("p-auto", "S1")["status"], StageStatus.REVIEWING.value)
                self.assertEqual(ctrl.get_stage("p-manual", "S1")["status"], StageStatus.PAUSED.value)
                self.assertEqual(ctrl.get_stage("p-user", "S1")["status"], StageStatus.PAUSED.value)
                self.assertEqual(ctrl.get_stage("p-user", "S1")["pause_source"], PauseSource.USER.value)

                # When user explicitly continues manual project, it executes
                agy.push_script(make_dev_step(stage_id="S1", base_commit=BASE, candidate_commit="2" * 40, changed_files=["m.py"]))
                ctrl.continue_stage("p-manual", "S1")
                ctrl.run_until_idle()
                self.assertEqual(agy.model_call_count, 2)
            finally:
                ctrl.close()


if __name__ == "__main__":
    unittest.main()
