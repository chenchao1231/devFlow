from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from devflow.models import QuotaRecoveryPolicy


def _require_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


@dataclass
class DevFlowConfig:
    db_path: Path = field(default_factory=lambda: Path(".devflow") / "devflow.db")
    evidence_dir: Path = field(default_factory=lambda: Path(".devflow") / "evidence")
    max_concurrency: int = 1
    max_remediation_rounds: int = 3
    max_no_progress_rounds: int = 2
    default_quota_recovery_policy: str = QuotaRecoveryPolicy.AUTO.value
    default_timeout_seconds: int = 300

    def __post_init__(self) -> None:
        self.db_path = Path(self.db_path)
        self.evidence_dir = Path(self.evidence_dir)
        self.max_concurrency = _require_positive_int("max_concurrency", self.max_concurrency)
        self.max_remediation_rounds = _require_positive_int(
            "max_remediation_rounds", self.max_remediation_rounds
        )
        self.max_no_progress_rounds = _require_positive_int(
            "max_no_progress_rounds", self.max_no_progress_rounds
        )
        self.default_timeout_seconds = _require_positive_int(
            "default_timeout_seconds", self.default_timeout_seconds
        )
        if self.default_quota_recovery_policy not in {
            QuotaRecoveryPolicy.AUTO.value,
            QuotaRecoveryPolicy.MANUAL.value,
        }:
            raise ValueError(
                f"default_quota_recovery_policy must be 'auto' or 'manual', "
                f"got {self.default_quota_recovery_policy!r}"
            )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DevFlowConfig:
        allowed_keys = {
            "db_path",
            "evidence_dir",
            "max_concurrency",
            "max_remediation_rounds",
            "max_no_progress_rounds",
            "default_quota_recovery_policy",
            "default_timeout_seconds",
        }
        unknown = set(data.keys()) - allowed_keys
        if unknown:
            raise ValueError(f"Unknown config keys: {sorted(unknown)}")
        return cls(**data)

    @classmethod
    def load(cls, path: str | Path) -> DevFlowConfig:
        p = Path(path)
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Config file must contain a JSON object")
        return cls.from_dict(raw)

    def to_dict(self) -> dict[str, Any]:
        return {
            "db_path": str(self.db_path),
            "evidence_dir": str(self.evidence_dir),
            "max_concurrency": self.max_concurrency,
            "max_remediation_rounds": self.max_remediation_rounds,
            "max_no_progress_rounds": self.max_no_progress_rounds,
            "default_quota_recovery_policy": self.default_quota_recovery_policy,
            "default_timeout_seconds": self.default_timeout_seconds,
        }
