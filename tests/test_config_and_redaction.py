from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devflow.config import DevFlowConfig
from devflow.redaction import REDACTED, redact_text, redact_value


class TestConfigAndRedaction(unittest.TestCase):
    def test_defaults_and_validation(self) -> None:
        cfg = DevFlowConfig()
        self.assertEqual(cfg.max_concurrency, 1)
        self.assertEqual(cfg.max_remediation_rounds, 3)
        self.assertEqual(cfg.max_no_progress_rounds, 2)
        self.assertEqual(cfg.default_quota_recovery_policy, "auto")

        for bad in (0, -1, True, False, 1.5, "2"):
            with self.assertRaises(ValueError):
                DevFlowConfig(max_concurrency=bad)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            DevFlowConfig(default_quota_recovery_policy="always")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cfg.json"
            p.write_text(json.dumps({"max_concurrency": 2, "max_remediation_rounds": 4}), encoding="utf-8")
            loaded = DevFlowConfig.load(p)
            self.assertEqual(loaded.max_concurrency, 2)
            self.assertEqual(loaded.max_remediation_rounds, 4)

    def test_redaction_text_and_nested(self) -> None:
        sample = (
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def\n"
            "key=sk-1234567890abcdefghij\n"
            "password=super_secret_pw\n"
        )
        out = redact_text(sample)
        self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", out)
        self.assertNotIn("1234567890abcdefghij", out)
        self.assertNotIn("super_secret_pw", out)
        self.assertIn(REDACTED, out)

        nested = {
            "api_key": "abc-xyz-secret",
            "nested": {"access_token": "tok-999", "normal": "ok"},
            "items": ["Bearer mysecretbearer123"],
        }
        cleaned = redact_value(nested)
        self.assertEqual(cleaned["api_key"], REDACTED)
        self.assertEqual(cleaned["nested"]["access_token"], REDACTED)
        self.assertEqual(cleaned["nested"]["normal"], "ok")
        self.assertNotIn("mysecretbearer123", cleaned["items"][0])


if __name__ == "__main__":
    unittest.main()
