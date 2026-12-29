from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devflow.config import DevFlowConfig
from devflow.controller import DevFlowController
from devflow.mock_adapter import MockAdapter, make_dev_step
from devflow.models import RoleConfig, RunRole

BASE = "0" * 40


class TestConcurrencyAndLock(unittest.TestCase):
    def _run_three_projects(self, cap: int) -> tuple[int, int]:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = DevFlowConfig(db_path=Path(tmp) / "df.db", evidence_dir=Path(tmp) / "ev", max_concurrency=cap)
            agy = MockAdapter("mock-agy")
            ctrl = DevFlowController(cfg, {"mock-agy": agy})
            lock = threading.Lock()
            active = 0
            peak = 0

            def on_start(req, handle):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)

            def on_finish(req, handle):
                nonlocal active
                with lock:
                    active -= 1

            try:
                for idx, pid in enumerate(("p1", "p2", "p3"), start=1):
                    ctrl.register_project(project_id=pid, name=pid, workspace_path=str(Path(tmp) / f"ws-{pid}"))
                    ctrl.set_role_config(pid, RoleConfig(role=RunRole.DEVELOPER.value, provider="mock-agy", model="gemini-4-neon-high", reasoning_effort="high"))
                    ctrl.add_stage(project_id=pid, stage_id="S1", title="Stage 1", base_commit=BASE)
                    agy.push_keyed_script(
                        pid,
                        "S1",
                        RunRole.DEVELOPER.value,
                        make_dev_step(
                            stage_id="S1",
                            base_commit=BASE,
                            candidate_commit=str(idx) * 40,
                            changed_files=[f"{pid}.py"],
                            delay_seconds=0.12,
                            on_start=on_start,
                            on_finish=on_finish,
                        ),
                    )
                    ctrl.enqueue_stage(project_id=pid, stage_id="S1", role=RunRole.DEVELOPER.value)

                ctrl.run_until_idle()
                return peak, agy.model_call_count
            finally:
                ctrl.close()

    def test_three_projects_cap_1_and_cap_2(self) -> None:
        peak1, count1 = self._run_three_projects(1)
        self.assertEqual(peak1, 1)
        self.assertEqual(count1, 3)

        peak2, count2 = self._run_three_projects(2)
        self.assertEqual(peak2, 2)
        self.assertEqual(count2, 3)

    def test_workspace_alias_cannot_bypass_write_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real_ws = Path(tmp) / "SharedRepo"
            real_ws.mkdir()
            alias1 = str(real_ws)
            alias2 = str(real_ws / "." / "..\\" / "sharedrepo") + "\\"

            cfg = DevFlowConfig(db_path=Path(tmp) / "df.db", evidence_dir=Path(tmp) / "ev", max_concurrency=2)
            agy = MockAdapter("mock-agy")
            ctrl = DevFlowController(cfg, {"mock-agy": agy})
            lock = threading.Lock()
            active = 0
            peak = 0

            def on_start(req, handle):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)

            def on_finish(req, handle):
                nonlocal active
                with lock:
                    active -= 1

            try:
                p1 = ctrl.register_project(project_id="alias-a", name="Alias A", workspace_path=alias1)
                p2 = ctrl.register_project(project_id="alias-b", name="Alias B", workspace_path=alias2)
                self.assertEqual(p1["workspace_key"], p2["workspace_key"])

                for idx, pid in enumerate(("alias-a", "alias-b"), start=1):
                    ctrl.set_role_config(pid, RoleConfig(role=RunRole.DEVELOPER.value, provider="mock-agy", model="gemini-4-neon-high", reasoning_effort="high"))
                    ctrl.add_stage(project_id=pid, stage_id="S1", title="Write", base_commit=BASE)
                    agy.push_keyed_script(
                        pid,
                        "S1",
                        RunRole.DEVELOPER.value,
                        make_dev_step(
                            stage_id="S1",
                            base_commit=BASE,
                            candidate_commit=str(idx) * 40,
                            changed_files=["shared.py"],
                            delay_seconds=0.1,
                            on_start=on_start,
                            on_finish=on_finish,
                        ),
                    )
                    ctrl.enqueue_stage(project_id=pid, stage_id="S1", role=RunRole.DEVELOPER.value)

                ctrl.run_until_idle()
                self.assertEqual(peak, 1, "Workspace alias MUST serialize writes even when max_concurrency=2")
                self.assertEqual(agy.model_call_count, 2)
            finally:
                ctrl.close()


if __name__ == "__main__":
    unittest.main()
