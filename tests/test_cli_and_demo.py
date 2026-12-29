from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devflow.demo import run_demo


class TestCliAndDemo(unittest.TestCase):
    def test_demo_all_scenarios(self) -> None:
        out = run_demo("all")
        self.assertEqual(out["s0_remediation"]["final_status"], "PASSED")
        self.assertEqual(out["s0_remediation"]["remediation_count"], 1)
        self.assertEqual(out["concurrency_cap_1"]["observed_peak"], 1)
        self.assertEqual(out["concurrency_cap_2"]["observed_peak"], 2)
        self.assertEqual(out["crash_recovery"]["status_after_recovery"], "PASSED")
        self.assertEqual(out["crash_recovery"]["review_verdict_rows"], 1)
        self.assertEqual(out["billing_and_quota"]["calls_while_exhausted"], 0)
        self.assertEqual(out["billing_and_quota"]["calls_after_recovery"], 1)

    def test_cli_init_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cli.db"
            env = {"PYTHONPATH": str(ROOT / "src")}
            p1 = subprocess.run(
                [sys.executable, "-m", "devflow", "--db", str(db), "init", "--max-concurrency", "2"],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            init_data = json.loads(p1.stdout)
            self.assertEqual(init_data["max_concurrency"], 2)

            p2 = subprocess.run(
                [sys.executable, "-m", "devflow", "--db", str(db), "status"],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            status_data = json.loads(p2.stdout)
            self.assertEqual(status_data["max_concurrency"], 2)
            self.assertEqual(status_data["active_runs"], 0)


if __name__ == "__main__":
    unittest.main()
