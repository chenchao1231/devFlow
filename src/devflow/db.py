from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from devflow.models import utc_now_iso

LATEST_SCHEMA_VERSION = 2

MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS projects (
            project_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            workspace_raw TEXT NOT NULL,
            workspace_key TEXT NOT NULL,
            quota_recovery_policy TEXT NOT NULL DEFAULT 'auto'
                CHECK (quota_recovery_policy IN ('auto', 'manual')),
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS plan_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            version INTEGER NOT NULL,
            source_text TEXT NOT NULL,
            locked INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            UNIQUE (project_id, version)
        );

        CREATE TABLE IF NOT EXISTS stages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            plan_version INTEGER NOT NULL,
            stage_id TEXT NOT NULL,
            title TEXT NOT NULL,
            depends_on_json TEXT NOT NULL DEFAULT '[]',
            acceptance_ids_json TEXT NOT NULL DEFAULT '[]',
            required_tests_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'PENDING',
            current_step TEXT NOT NULL DEFAULT 'QUEUED',
            remediation_count INTEGER NOT NULL DEFAULT 0,
            review_round INTEGER NOT NULL DEFAULT 0,
            base_commit TEXT NOT NULL DEFAULT '',
            active_candidate_commit TEXT,
            active_run_id TEXT,
            pause_source TEXT NOT NULL DEFAULT '',
            pause_reason TEXT NOT NULL DEFAULT '',
            restricted_role TEXT NOT NULL DEFAULT '',
            last_error_category TEXT NOT NULL DEFAULT '',
            no_progress_streak INTEGER NOT NULL DEFAULT 0,
            last_s0_fingerprint TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            UNIQUE (project_id, plan_version, stage_id)
        );

        CREATE TABLE IF NOT EXISTS role_snapshots (
            snapshot_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            stage_id TEXT NOT NULL,
            role TEXT NOT NULL,
            config_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY,
            idempotency_key TEXT NOT NULL UNIQUE,
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            plan_version INTEGER NOT NULL,
            stage_id TEXT NOT NULL,
            role TEXT NOT NULL,
            dispatch_kind TEXT NOT NULL,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            role_snapshot_id TEXT NOT NULL REFERENCES role_snapshots(snapshot_id),
            workspace_key TEXT NOT NULL,
            status TEXT NOT NULL,
            session_id TEXT,
            pid INTEGER,
            candidate_commit TEXT,
            review_round INTEGER NOT NULL DEFAULT 1,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            termination_confirmed INTEGER NOT NULL DEFAULT 0,
            error_category TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            result_evidence_id TEXT,
            usage_json TEXT,
            started_at TEXT NOT NULL,
            ended_at TEXT
        );

        CREATE TABLE IF NOT EXISTS queue_items (
            queue_id INTEGER PRIMARY KEY AUTOINCREMENT,
            dedupe_key TEXT NOT NULL UNIQUE,
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            plan_version INTEGER NOT NULL,
            stage_id TEXT NOT NULL,
            role TEXT NOT NULL,
            dispatch_kind TEXT NOT NULL,
            workspace_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued', 'dispatched', 'cancelled', 'completed')),
            resume_session_id TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS workspace_locks (
            workspace_key TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            stage_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            held_reason TEXT NOT NULL,
            acquired_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            stage_id TEXT NOT NULL,
            commit_sha TEXT NOT NULL,
            parent_sha TEXT NOT NULL,
            base_sha TEXT NOT NULL,
            run_id TEXT NOT NULL REFERENCES runs(run_id),
            changed_files_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            UNIQUE (project_id, stage_id, commit_sha)
        );

        CREATE TABLE IF NOT EXISTS test_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            candidate_commit TEXT NOT NULL,
            test_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('passed', 'failed', 'not_run')),
            evidence_id TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (project_id, candidate_commit, test_id)
        );

        CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            stage_id TEXT NOT NULL,
            candidate_commit TEXT NOT NULL,
            review_round INTEGER NOT NULL,
            run_id TEXT NOT NULL,
            verdict_from_model TEXT NOT NULL,
            controller_decision TEXT NOT NULL,
            evidence_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (project_id, stage_id, candidate_commit, review_round)
        );

        CREATE TABLE IF NOT EXISTS issues (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            stage_id TEXT NOT NULL,
            issue_id TEXT NOT NULL,
            severity TEXT NOT NULL CHECK (severity IN ('S0', 'S1', 'S2')),
            status TEXT NOT NULL,
            first_seen_round INTEGER NOT NULL,
            last_seen_round INTEGER NOT NULL,
            file_path TEXT NOT NULL,
            line_no INTEGER NOT NULL,
            impact TEXT NOT NULL,
            evidence_ref TEXT NOT NULL,
            fix_suggestion TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (project_id, stage_id, issue_id)
        );

        CREATE TABLE IF NOT EXISTS issue_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            stage_id TEXT NOT NULL,
            issue_id TEXT NOT NULL,
            review_round INTEGER NOT NULL,
            candidate_commit TEXT NOT NULL,
            status TEXT NOT NULL,
            evidence_ref TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE (project_id, stage_id, issue_id, review_round, candidate_commit)
        );

        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            stage_id TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL DEFAULT '',
            run_id TEXT NOT NULL DEFAULT '',
            event_seq INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            verification_status TEXT NOT NULL DEFAULT 'recorded',
            payload_json TEXT NOT NULL,
            evidence_id TEXT,
            dedupe_key TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (project_id, dedupe_key)
        );

        CREATE TABLE IF NOT EXISTS evidence_files (
            evidence_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            stage_id TEXT NOT NULL DEFAULT '',
            run_id TEXT NOT NULL DEFAULT '',
            candidate_commit TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS approvals (
            approval_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            stage_id TEXT NOT NULL,
            action TEXT NOT NULL,
            target_ref TEXT NOT NULL,
            decision TEXT NOT NULL CHECK (decision IN ('approved', 'rejected', 'pending')),
            decided_by TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS reports (
            report_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            stage_id TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL,
            evidence_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS quota_notifications (
            notification_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            dedupe_key TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL,
            affected_projects_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL
        );
        """,
    ),
    (
        2,
        """
        ALTER TABLE stages ADD COLUMN pause_epoch INTEGER NOT NULL DEFAULT 0;

        CREATE TABLE IF NOT EXISTS role_configs (
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            role TEXT NOT NULL,
            config_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (project_id, role)
        );

        CREATE TABLE IF NOT EXISTS review_attempts (
            run_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            stage_id TEXT NOT NULL,
            candidate_commit TEXT NOT NULL,
            review_round INTEGER NOT NULL,
            outcome TEXT NOT NULL,
            error_category TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            evidence_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """,
    ),
]


class Database:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(
            str(self.db_path),
            isolation_level=None,  # explicit transaction control
            check_same_thread=False,
            timeout=10.0,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA busy_timeout = 5000;")

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            yield self.conn
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise
        else:
            self.conn.execute("COMMIT;")

    def migrate(self) -> int:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            );
            """
        )
        row = self.conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
        current = int(row["v"]) if row and row["v"] is not None else 0
        for version, sql in MIGRATIONS:
            if version > current:
                self.conn.executescript(sql)
                self.conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, utc_now_iso()),
                )
                current = version
        return current

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        return str(row["value"])

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            """
            INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, utc_now_iso()),
        )
