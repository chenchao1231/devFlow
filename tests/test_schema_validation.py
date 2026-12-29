from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devflow.schema import (
    extract_antigravity_result,
    validate_dev_result,
    validate_review_result,
)

FIXTURES = ROOT / "fixtures" / "p1"


class TestSchemaValidation(unittest.TestCase):
    def test_valid_review_fixtures(self) -> None:
        for name in ("review_s0_round1.json", "review_pass_round2.json", "review_conditional_pass.json"):
            data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
            self.assertEqual(validate_review_result(data), [], f"{name} should be valid")

    def test_missing_field_and_extra_field(self) -> None:
        missing = json.loads((FIXTURES / "review_invalid_missing_field.json").read_text(encoding="utf-8"))
        errs = validate_review_result(missing)
        self.assertTrue(any("Missing required keys" in e for e in errs))

        valid = json.loads((FIXTURES / "review_pass_round2.json").read_text(encoding="utf-8"))
        valid["unexpected"] = 123
        errs2 = validate_review_result(valid)
        self.assertTrue(any("Unexpected extra keys" in e for e in errs2))

    def test_bad_sha_version_and_bool_int(self) -> None:
        valid = json.loads((FIXTURES / "review_pass_round2.json").read_text(encoding="utf-8"))
        valid["schema_version"] = True
        valid["candidate_commit"] = "short"
        valid["review_round"] = 0
        errs = validate_review_result(valid)
        self.assertTrue(any("schema_version" in e for e in errs))
        self.assertTrue(any("candidate_commit" in e for e in errs))
        self.assertTrue(any("review_round" in e for e in errs))

    def test_dev_result_validation(self) -> None:
        ok = {
            "schema_version": 1,
            "stage_id": "S1",
            "base_commit": "0" * 40,
            "candidate_commit": "1" * 40,
            "summary": "Added feature",
            "changed_files": ["src/a.py"],
            "tests_run": {"t1": "passed"},
            "status": "completed",
        }
        self.assertEqual(validate_dev_result(ok), [])
        bad = dict(ok, status="done_magic", tests_run={"t1": "maybe"})
        errs = validate_dev_result(bad)
        self.assertTrue(any("status" in e for e in errs))
        self.assertTrue(any("tests_run" in e for e in errs))

    def test_antigravity_envelope_hierarchy(self) -> None:
        # Correct nested structure from P0
        good_events = [
            {"event": "init", "model": "gemini-4-neon-high"},
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "structured_output": {"schema_version": 1, "observed": 23, "twice": 46},
                },
            },
        ]
        out, term, err = extract_antigravity_result(good_events)
        self.assertIsNone(err)
        self.assertEqual(term, "result.SUCCESS")
        self.assertEqual(out["twice"], 46)

        # Wrong top-level `type` discriminator (exact P0 first-attempt bug)
        wrong_disc = [{"type": "result", "status": "SUCCESS", "structured_output": {"a": 1}}]
        out, term, err = extract_antigravity_result(wrong_disc)
        self.assertIsNone(out)
        self.assertIn("INVALID_ENVELOPE", err or "")

        # Wrong flat fields inside `event=result`
        wrong_flat = [{"event": "result", "status": "SUCCESS", "structured_output": {"a": 1}}]
        out, term, err = extract_antigravity_result(wrong_flat)
        self.assertIsNone(out)
        self.assertIn("INVALID_ENVELOPE", err or "")


if __name__ == "__main__":
    unittest.main()
