from __future__ import annotations

import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from devflow.config import DevFlowConfig
from devflow.controller import DevFlowController
from devflow.mock_adapter import MockAdapter, make_dev_step, make_review_step
from devflow.models import (
    AuthCheckResult,
    DispatchKind,
    RoleConfig,
    RunRole,
)

BASE_SHA = "0" * 40
C1_SHA = "1" * 40
C2_SHA = "2" * 40
C3_SHA = "3" * 40


def _dev_role(provider: str = "mock-agy") -> RoleConfig:
    return RoleConfig(role=RunRole.DEVELOPER.value, provider=provider, model="gemini-4-neon-high", reasoning_effort="high")


def _rev_role(provider: str = "mock-codex") -> RoleConfig:
    return RoleConfig(role=RunRole.REVIEWER.value, provider=provider, model="gpt-6.3-astra", reasoning_effort="max", readonly=True)


def run_s0_remediation_demo(work_dir: Path) -> dict[str, Any]:
    """Demo 1: first dev -> S0 review -> remediation -> second review -> PASSED."""
    cfg = DevFlowConfig(db_path=work_dir / "s0.db", evidence_dir=work_dir / "s0_ev", max_concurrency=1)
    agy = MockAdapter("mock-agy")
    codex = MockAdapter("mock-codex")
    ctrl = DevFlowController(cfg, {"mock-agy": agy, "mock-codex": codex})
    try:
        ctrl.register_project(project_id="demo-s0", name="S0 Remediation Demo", workspace_path=str(work_dir / "ws-s0"))
        ctrl.set_role_config("demo-s0", _dev_role())
        ctrl.set_role_config("demo-s0", _rev_role())
        ctrl.add_stage(
            project_id="demo-s0",
            stage_id="S1",
            title="核心导出功能",
            base_commit=BASE_SHA,
            acceptance_ids=["AC-01"],
            required_tests=["test-unit-1"],
        )

        # Round 1: dev creates C1, review finds S0
        agy.push_script(
            make_dev_step(
                stage_id="S1",
                base_commit=BASE_SHA,
                candidate_commit=C1_SHA,
                changed_files=["src/export.py"],
                tests_run={"test-unit-1": "passed"},
            )
        )
        codex.push_script(
            make_review_step(
                payload={
                    "schema_version": 1,
                    "stage_id": "S1",
                    "candidate_commit": C1_SHA,
                    "review_round": 1,
                    "acceptance": [{"id": "AC-01", "status": "failed", "evidence": "test-unit-1"}],
                    "issues": [
                        {
                            "id": "S1-001",
                            "severity": "S0",
                            "status": "open",
                            "file": "src/export.py",
                            "line": 12,
                            "impact": "空输入导致程序崩溃",
                            "evidence": "case-empty",
                            "fix": "对空列表返回空结果并提示",
                        }
                    ],
                    "verdict": "remediate",
                },
                duplicate_event=True,
            )
        )
        # Round 2: remediation creates C2, review reverifies S0 closed and passes
        agy.push_script(
            make_dev_step(
                stage_id="S1",
                base_commit=BASE_SHA,
                candidate_commit=C2_SHA,
                changed_files=["src/export.py"],
                tests_run={"test-unit-1": "passed"},
                summary="Fix empty input crash",
            )
        )
        codex.push_script(
            make_review_step(
                payload={
                    "schema_version": 1,
                    "stage_id": "S1",
                    "candidate_commit": C2_SHA,
                    "review_round": 2,
                    "acceptance": [{"id": "AC-01", "status": "passed", "evidence": "test-unit-1"}],
                    "issues": [
                        {
                            "id": "S1-001",
                            "severity": "S0",
                            "status": "reverified_closed",
                            "file": "src/export.py",
                            "line": 12,
                            "impact": "空输入导致程序崩溃",
                            "evidence": "test-unit-1",
                            "fix": "已添加空值保护并通过测试",
                        }
                    ],
                    "verdict": "pass",
                }
            )
        )

        ctrl.enqueue_stage(project_id="demo-s0", stage_id="S1", role=RunRole.DEVELOPER.value)
        steps = ctrl.run_until_idle()
        stage = ctrl.get_stage("demo-s0", "S1")
        issues = ctrl.get_issues("demo-s0", "S1")
        return {
            "scenario": "s0_remediation",
            "final_status": stage["status"],
            "remediation_count": stage["remediation_count"],
            "review_round": stage["review_round"],
            "issue_status": issues[0]["status"] if issues else None,
            "steps_executed": len(steps),
            "dev_calls": agy.model_call_count,
            "review_calls": codex.model_call_count,
        }
    finally:
        ctrl.close()


def run_concurrency_demo(work_dir: Path, max_concurrency: int) -> dict[str, Any]:
    """Demo 2: 3 independent projects queued simultaneously under cap=1 or cap=2."""
    cfg = DevFlowConfig(
        db_path=work_dir / f"conc_{max_concurrency}.db",
        evidence_dir=work_dir / f"conc_{max_concurrency}_ev",
        max_concurrency=max_concurrency,
    )
    agy = MockAdapter("mock-agy")
    ctrl = DevFlowController(cfg, {"mock-agy": agy})
    active_lock = threading.Lock()
    active_now = 0
    peak = 0

    def _on_start(req: Any, handle: Any) -> None:
        nonlocal active_now, peak
        with active_lock:
            active_now += 1
            peak = max(peak, active_now)

    def _on_finish(req: Any, handle: Any) -> None:
        nonlocal active_now
        with active_lock:
            active_now -= 1

    try:
        for idx, pid in enumerate(("proj-a", "proj-b", "proj-c"), start=1):
            ctrl.register_project(project_id=pid, name=pid, workspace_path=str(work_dir / f"ws-{pid}"))
            ctrl.set_role_config(pid, _dev_role())
            ctrl.add_stage(
                project_id=pid,
                stage_id="S1",
                title=f"{pid} stage",
                base_commit=BASE_SHA,
                acceptance_ids=["AC-01"],
                required_tests=["t1"],
            )
            csha = str(idx) * 40
            agy.push_keyed_script(
                pid,
                "S1",
                RunRole.DEVELOPER.value,
                make_dev_step(
                    stage_id="S1",
                    base_commit=BASE_SHA,
                    candidate_commit=csha,
                    changed_files=[f"{pid}.py"],
                    tests_run={"t1": "passed"},
                    delay_seconds=0.12,
                    on_start=_on_start,
                    on_finish=_on_finish,
                ),
            )
            ctrl.enqueue_stage(project_id=pid, stage_id="S1", role=RunRole.DEVELOPER.value)

        t0 = time.monotonic()
        ctrl.run_until_idle()
        elapsed = round(time.monotonic() - t0, 3)
        return {
            "scenario": f"concurrency_cap_{max_concurrency}",
            "configured_cap": max_concurrency,
            "observed_peak": peak,
            "projects_completed": agy.model_call_count,
            "elapsed_seconds": elapsed,
        }
    finally:
        ctrl.close()


def run_crash_recovery_demo(work_dir: Path) -> dict[str, Any]:
    """Demo 3: crash after review result persisted, before verdict committed."""
    db_path = work_dir / "recover.db"
    ev_dir = work_dir / "recover_ev"
    cfg = DevFlowConfig(db_path=db_path, evidence_dir=ev_dir, max_concurrency=1)
    agy = MockAdapter("mock-agy")
    codex = MockAdapter("mock-codex")
    ctrl1 = DevFlowController(cfg, {"mock-agy": agy, "mock-codex": codex})
    ctrl1.register_project(project_id="proj-r", name="Recovery Demo", workspace_path=str(work_dir / "ws-r"))
    ctrl1.set_role_config("proj-r", _dev_role())
    ctrl1.set_role_config("proj-r", _rev_role())
    ctrl1.add_stage(
        project_id="proj-r",
        stage_id="S1",
        title="恢复测试阶段",
        base_commit=BASE_SHA,
        acceptance_ids=["AC-01"],
        required_tests=["t1"],
    )
    agy.push_script(
        make_dev_step(
            stage_id="S1",
            base_commit=BASE_SHA,
            candidate_commit=C3_SHA,
            changed_files=["src/app.py"],
            tests_run={"t1": "passed"},
        )
    )
    codex.push_script(
        make_review_step(
            payload={
                "schema_version": 1,
                "stage_id": "S1",
                "candidate_commit": C3_SHA,
                "review_round": 1,
                "acceptance": [{"id": "AC-01", "status": "passed", "evidence": "t1"}],
                "issues": [],
                "verdict": "pass",
            }
        )
    )
    ctrl1.enqueue_stage(project_id="proj-r", stage_id="S1", role=RunRole.DEVELOPER.value)
    d_dev = ctrl1.try_dispatch_next()
    assert d_dev is not None
    ctrl1.execute_dispatched_run(d_dev)
    d_rev = ctrl1.try_dispatch_next()
    assert d_rev is not None
    crash_info = ctrl1.execute_dispatched_run(d_rev, stop_after_persist=True)
    before_status = ctrl1.get_stage("proj-r", "S1")
    ctrl1.close()

    # Restart brand new controller instance against the same SQLite DB
    ctrl2 = DevFlowController(cfg, {"mock-agy": MockAdapter("mock-agy"), "mock-codex": MockAdapter("mock-codex")})
    try:
        recovery_1 = ctrl2.recover()
        recovery_2 = ctrl2.recover()  # idempotent check
        after_status = ctrl2.get_stage("proj-r", "S1")
        verdict_rows = ctrl2.db.conn.execute("SELECT COUNT(*) AS c FROM reviews").fetchone()["c"]
        return {
            "scenario": "crash_recovery",
            "crash_point": crash_info["outcome"],
            "step_before_restart": before_status["current_step"],
            "status_after_recovery": after_status["status"],
            "step_after_recovery": after_status["current_step"],
            "first_recovery_actions": len(recovery_1),
            "second_recovery_actions": len(recovery_2),
            "review_verdict_rows": int(verdict_rows),
        }
    finally:
        ctrl2.close()


def run_billing_quota_demo(work_dir: Path) -> dict[str, Any]:
    """Demo 4: quota exhausted blocks dispatch with 0 model calls; auto vs manual recovery."""
    cfg = DevFlowConfig(db_path=work_dir / "quota.db", evidence_dir=work_dir / "quota_ev", max_concurrency=2)
    agy = MockAdapter(
        "mock-agy",
        auth=AuthCheckResult(
            auth_status="authenticated",
            billing_source="subscription",
            overage_risk=False,
            quota_status="exhausted",
            reason="weekly limit reached",
        ),
    )
    ctrl = DevFlowController(cfg, {"mock-agy": agy})
    try:
        ctrl.register_project(project_id="p-auto", name="Auto Recover", workspace_path=str(work_dir / "ws-auto"), quota_recovery_policy="auto")
        ctrl.register_project(project_id="p-manual", name="Manual Recover", workspace_path=str(work_dir / "ws-manual"), quota_recovery_policy="manual")
        for pid in ("p-auto", "p-manual"):
            ctrl.set_role_config(pid, _dev_role())
            ctrl.add_stage(project_id=pid, stage_id="S1", title="额度演示", base_commit=BASE_SHA)
            ctrl.enqueue_stage(project_id=pid, stage_id="S1", role=RunRole.DEVELOPER.value, dispatch_kind=DispatchKind.START)

        ctrl.run_until_idle()
        calls_while_exhausted = agy.model_call_count
        # Restore quota and send duplicate notifications
        agy.auth = AuthCheckResult(
            auth_status="authenticated",
            billing_source="subscription",
            overage_risk=False,
            quota_status="available",
            reason="quota restored",
        )
        agy.push_script(
            make_dev_step(stage_id="S1", base_commit=BASE_SHA, candidate_commit=C1_SHA, changed_files=["a.py"])
        )
        n1 = ctrl.notify_quota_recovered("mock-agy", "qn-demo-1")
        n2 = ctrl.notify_quota_recovered("mock-agy", "qn-demo-1")
        n3 = ctrl.notify_quota_recovered("mock-agy", "qn-demo-2")
        ctrl.run_until_idle()
        return {
            "scenario": "billing_and_quota",
            "calls_while_exhausted": calls_while_exhausted,
            "notify_1": n1,
            "notify_2_duplicate_key": n2,
            "notify_3_new_key": n3,
            "auto_final_status": ctrl.get_stage("p-auto", "S1")["status"],
            "manual_final_status": ctrl.get_stage("p-manual", "S1")["status"],
            "calls_after_recovery": agy.model_call_count,
        }
    finally:
        ctrl.close()


def run_demo(scenario: str = "all") -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="devflow-p1-demo-") as tmp:
        work_dir = Path(tmp)
        results: dict[str, Any] = {}
        if scenario in ("all", "s0"):
            results["s0_remediation"] = run_s0_remediation_demo(work_dir)
        if scenario in ("all", "concurrency"):
            results["concurrency_cap_1"] = run_concurrency_demo(work_dir, 1)
            results["concurrency_cap_2"] = run_concurrency_demo(work_dir, 2)
        if scenario in ("all", "recovery"):
            results["crash_recovery"] = run_crash_recovery_demo(work_dir)
        if scenario in ("all", "quota"):
            results["billing_and_quota"] = run_billing_quota_demo(work_dir)
        return results
