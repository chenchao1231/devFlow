from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devflow.db import Database
from devflow.evidence import EvidenceStore


class TestDbAndEvidence(unittest.TestCase):
    def test_migrations_idempotent_and_tables_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "test.db")
            try:
                v1 = db.migrate()
                v2 = db.migrate()
                self.assertEqual(v1, v2)
                tables = {
                    r["name"]
                    for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                for expected in (
                    "projects",
                    "plan_versions",
                    "stages",
                    "role_snapshots",
                    "runs",
                    "queue_items",
                    "workspace_locks",
                    "candidates",
                    "test_records",
                    "reviews",
                    "issues",
                    "issue_history",
                    "events",
                    "evidence_files",
                    "approvals",
                    "reports",
                    "quota_notifications",
                ):
                    self.assertIn(expected, tables)

                # Unique constraint on reviews prevents duplicate round conclusions
                db.conn.execute(
                    """
                    INSERT INTO reviews (
                        project_id, stage_id, candidate_commit, review_round, run_id,
                        verdict_from_model, controller_decision, evidence_id, created_at
                    ) VALUES ('p1', 'S1', ?, 1, 'r1', 'pass', 'PASSED', 'ev1', '2026-12-29T00:00:00Z')
                    """,
                    ("1" * 40,),
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    db.conn.execute(
                        """
                        INSERT INTO reviews (
                            project_id, stage_id, candidate_commit, review_round, run_id,
                            verdict_from_model, controller_decision, evidence_id, created_at
                        ) VALUES ('p1', 'S1', ?, 1, 'r2', 'pass', 'PASSED', 'ev2', '2026-12-29T00:00:01Z')
                        """,
                        ("1" * 40,),
                    )
            finally:
                db.close()

    def test_evidence_redaction_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "ev.db")
            db.migrate()
            store = EvidenceStore(db, Path(tmp) / "evidence")
            try:
                eid = store.put_json(
                    project_id="p1",
                    candidate_commit="2" * 40,
                    kind="test_log",
                    data={"token": "secret123", "api_key": "sk-1234567890abcdef", "ok": True},
                )
                self.assertTrue(store.verify(eid))
                self.assertTrue(store.belongs_to(eid, project_id="p1", candidate_commit="2" * 40))
                self.assertFalse(store.belongs_to(eid, project_id="other"))
                self.assertFalse(store.belongs_to(eid, project_id="p1", candidate_commit="3" * 40))

                loaded = store.read_json(eid)
                self.assertEqual(loaded["api_key"], "[REDACTED]")
                self.assertTrue(loaded["ok"])

                # Tamper file on disk
                rec = store.get_record(eid)
                assert rec is not None
                (Path(tmp) / "evidence" / rec["rel_path"]).write_text('{"tampered": true}', encoding="utf-8")
                self.assertFalse(store.verify(eid))
                with self.assertRaises(ValueError):
                    store.read_json(eid)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
