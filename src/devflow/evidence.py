from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

from devflow.db import Database
from devflow.models import utc_now_iso
from devflow.redaction import redact_text, redact_value


class EvidenceStore:
    """Stores redacted large artifacts on disk and tracks SHA-256 checksums in SQLite."""

    def __init__(self, db: Database, evidence_dir: str | Path) -> None:
        self.db = db
        self.evidence_dir = Path(evidence_dir)
        self.evidence_dir.mkdir(parents=True, exist_ok=True)

    def put_json(
        self,
        *,
        project_id: str,
        kind: str,
        data: Any,
        stage_id: str = "",
        run_id: str = "",
        candidate_commit: str = "",
        evidence_id: str | None = None,
    ) -> str:
        eid = evidence_id or f"ev-{uuid.uuid4().hex[:12]}"
        sanitized = redact_value(data)
        encoded = json.dumps(sanitized, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        return self._write(
            eid=eid,
            project_id=project_id,
            stage_id=stage_id,
            run_id=run_id,
            candidate_commit=candidate_commit,
            kind=kind,
            ext="json",
            content=encoded,
        )

    def put_text(
        self,
        *,
        project_id: str,
        kind: str,
        text: str,
        stage_id: str = "",
        run_id: str = "",
        candidate_commit: str = "",
        evidence_id: str | None = None,
    ) -> str:
        eid = evidence_id or f"ev-{uuid.uuid4().hex[:12]}"
        sanitized = redact_text(text)
        encoded = sanitized.encode("utf-8")
        return self._write(
            eid=eid,
            project_id=project_id,
            stage_id=stage_id,
            run_id=run_id,
            candidate_commit=candidate_commit,
            kind=kind,
            ext="log",
            content=encoded,
        )

    def _write(
        self,
        *,
        eid: str,
        project_id: str,
        stage_id: str,
        run_id: str,
        candidate_commit: str,
        kind: str,
        ext: str,
        content: bytes,
    ) -> str:
        digest = hashlib.sha256(content).hexdigest()
        subdir = self.evidence_dir / project_id
        subdir.mkdir(parents=True, exist_ok=True)
        rel_path = f"{project_id}/{eid}.{ext}"
        abs_path = self.evidence_dir / rel_path
        abs_path.write_bytes(content)

        self.db.conn.execute(
            """
            INSERT OR REPLACE INTO evidence_files
                (evidence_id, project_id, stage_id, run_id, candidate_commit, kind, rel_path, sha256, size_bytes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                eid,
                project_id,
                stage_id,
                run_id,
                candidate_commit,
                kind,
                rel_path,
                digest,
                len(content),
                utc_now_iso(),
            ),
        )
        return eid

    def get_record(self, evidence_id: str) -> dict[str, Any] | None:
        row = self.db.conn.execute(
            "SELECT * FROM evidence_files WHERE evidence_id = ?", (evidence_id,)
        ).fetchone()
        return dict(row) if row else None

    def verify(self, evidence_id: str) -> bool:
        rec = self.get_record(evidence_id)
        if not rec:
            return False
        abs_path = self.evidence_dir / rec["rel_path"]
        if not abs_path.is_file():
            return False
        actual = hashlib.sha256(abs_path.read_bytes()).hexdigest()
        return actual == rec["sha256"]

    def read_json(self, evidence_id: str) -> Any:
        rec = self.get_record(evidence_id)
        if not rec:
            raise FileNotFoundError(f"Evidence not found: {evidence_id}")
        abs_path = self.evidence_dir / rec["rel_path"]
        raw = abs_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != rec["sha256"]:
            raise ValueError(f"Evidence checksum mismatch: {evidence_id}")
        return json.loads(raw.decode("utf-8"))

    def read_text(self, evidence_id: str) -> str:
        rec = self.get_record(evidence_id)
        if not rec:
            raise FileNotFoundError(f"Evidence not found: {evidence_id}")
        abs_path = self.evidence_dir / rec["rel_path"]
        raw = abs_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != rec["sha256"]:
            raise ValueError(f"Evidence checksum mismatch: {evidence_id}")
        return raw.decode("utf-8")

    def belongs_to(
        self,
        evidence_id: str,
        *,
        project_id: str,
        stage_id: str | None = None,
        candidate_commit: str | None = None,
        require_commit: bool = False,
        allowed_kinds: set[str] | frozenset[str] | None = None,
    ) -> bool:
        rec = self.get_record(evidence_id)
        if not rec:
            return False
        if rec["project_id"] != project_id:
            return False
        if stage_id is not None and rec["stage_id"] != stage_id:
            return False
        if require_commit and not rec["candidate_commit"]:
            return False
        if candidate_commit is not None and rec["candidate_commit"] != candidate_commit:
            return False
        if allowed_kinds is not None and rec["kind"] not in allowed_kinds:
            return False
        return self.verify(evidence_id)
