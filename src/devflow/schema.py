from __future__ import annotations

import re
from typing import Any

REVIEW_SCHEMA_VERSION = 1
DEV_SCHEMA_VERSION = 1

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_VALID_ACCEPTANCE_STATUS = {"passed", "failed", "blocked", "not_run"}
_VALID_SEVERITIES = {"S0", "S1", "S2"}
_VALID_ISSUE_STATUS = {"open", "reverified_closed", "reopened", "accepted_risk"}
_VALID_VERDICTS = {"pass", "conditional_pass", "remediate", "pause"}


class SchemaValidationError(ValueError):
    """Raised when a structured payload fails versioned schema validation."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and len(value.strip()) > 0


def _valid_enum(value: Any, choices: set[str]) -> bool:
    # Raw JSON values can be arrays or objects, which are unhashable.
    return isinstance(value, str) and value in choices


def validate_review_result(data: Any) -> list[str]:
    """Validate a review result against Schema Version 1.

    Returns a list of error strings (empty if valid).
    """
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["Review result must be a JSON object"]

    required_keys = {
        "schema_version",
        "stage_id",
        "candidate_commit",
        "review_round",
        "acceptance",
        "issues",
        "verdict",
    }
    missing = required_keys - set(data.keys())
    extra = set(data.keys()) - required_keys
    if missing:
        errors.append(f"Missing required keys: {sorted(missing)}")
    if extra:
        errors.append(f"Unexpected extra keys: {sorted(extra)}")

    if "schema_version" in data:
        if not _is_strict_int(data["schema_version"]) or data["schema_version"] != REVIEW_SCHEMA_VERSION:
            errors.append(f"schema_version must be integer {REVIEW_SCHEMA_VERSION}")

    if "stage_id" in data and not _is_nonempty_str(data["stage_id"]):
        errors.append("stage_id must be a non-empty string")

    if "candidate_commit" in data:
        commit = data["candidate_commit"]
        if not isinstance(commit, str) or not _SHA_RE.match(commit):
            errors.append("candidate_commit must be a full 40-char lowercase hex commit SHA")

    if "review_round" in data:
        rr = data["review_round"]
        if not _is_strict_int(rr) or rr < 1:
            errors.append("review_round must be a positive integer")

    if "verdict" in data and not _valid_enum(data["verdict"], _VALID_VERDICTS):
        errors.append(f"verdict must be one of {sorted(_VALID_VERDICTS)}")

    if "acceptance" in data:
        acc = data["acceptance"]
        if not isinstance(acc, list):
            errors.append("acceptance must be a list")
        else:
            seen_ids: set[str] = set()
            for idx, item in enumerate(acc):
                if not isinstance(item, dict):
                    errors.append(f"acceptance[{idx}] must be an object")
                    continue
                req = {"id", "status", "evidence"}
                m = req - set(item.keys())
                e = set(item.keys()) - req
                if m:
                    errors.append(f"acceptance[{idx}] missing keys: {sorted(m)}")
                if e:
                    errors.append(f"acceptance[{idx}] extra keys: {sorted(e)}")
                if "id" in item:
                    if not _is_nonempty_str(item["id"]):
                        errors.append(f"acceptance[{idx}].id must be a non-empty string")
                    elif item["id"] in seen_ids:
                        errors.append(f"Duplicate acceptance id: {item['id']}")
                    else:
                        seen_ids.add(item["id"])
                if "status" in item and not _valid_enum(item["status"], _VALID_ACCEPTANCE_STATUS):
                    errors.append(
                        f"acceptance[{idx}].status must be one of {sorted(_VALID_ACCEPTANCE_STATUS)}"
                    )
                if "evidence" in item and not _is_nonempty_str(item["evidence"]):
                    errors.append(f"acceptance[{idx}].evidence must be a non-empty string")

    if "issues" in data:
        issues = data["issues"]
        if not isinstance(issues, list):
            errors.append("issues must be a list")
        else:
            req = {"id", "severity", "status", "file", "line", "impact", "evidence", "fix"}
            for idx, item in enumerate(issues):
                if not isinstance(item, dict):
                    errors.append(f"issues[{idx}] must be an object")
                    continue
                m = req - set(item.keys())
                e = set(item.keys()) - req
                if m:
                    errors.append(f"issues[{idx}] missing keys: {sorted(m)}")
                if e:
                    errors.append(f"issues[{idx}] extra keys: {sorted(e)}")
                for field_name in ("id", "file", "impact", "evidence", "fix"):
                    if field_name in item and not _is_nonempty_str(item[field_name]):
                        errors.append(f"issues[{idx}].{field_name} must be a non-empty string")
                if "line" in item and (not _is_strict_int(item["line"]) or item["line"] < 1):
                    errors.append(f"issues[{idx}].line must be a positive integer")
                if "severity" in item and not _valid_enum(item["severity"], _VALID_SEVERITIES):
                    errors.append(f"issues[{idx}].severity must be one of {sorted(_VALID_SEVERITIES)}")
                if "status" in item and not _valid_enum(item["status"], _VALID_ISSUE_STATUS):
                    errors.append(f"issues[{idx}].status must be one of {sorted(_VALID_ISSUE_STATUS)}")

    return errors


def validate_dev_result(data: Any) -> list[str]:
    """Validate a developer result against Schema Version 1."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["Dev result must be a JSON object"]

    required_keys = {
        "schema_version",
        "stage_id",
        "base_commit",
        "candidate_commit",
        "summary",
        "changed_files",
        "tests_run",
        "status",
    }
    missing = required_keys - set(data.keys())
    extra = set(data.keys()) - required_keys
    if missing:
        errors.append(f"Missing required keys: {sorted(missing)}")
    if extra:
        errors.append(f"Unexpected extra keys: {sorted(extra)}")

    if "schema_version" in data:
        if not _is_strict_int(data["schema_version"]) or data["schema_version"] != DEV_SCHEMA_VERSION:
            errors.append(f"schema_version must be integer {DEV_SCHEMA_VERSION}")
    if "stage_id" in data and not _is_nonempty_str(data["stage_id"]):
        errors.append("stage_id must be a non-empty string")
    for sha_key in ("base_commit", "candidate_commit"):
        if sha_key in data:
            val = data[sha_key]
            if not isinstance(val, str) or not _SHA_RE.match(val):
                errors.append(f"{sha_key} must be a full 40-char lowercase hex commit SHA")
    if "summary" in data and not _is_nonempty_str(data["summary"]):
        errors.append("summary must be a non-empty string")
    if "changed_files" in data:
        cf = data["changed_files"]
        if not isinstance(cf, list) or not all(_is_nonempty_str(x) for x in cf):
            errors.append("changed_files must be a list of non-empty strings")
    if "tests_run" in data:
        tr = data["tests_run"]
        if not isinstance(tr, dict):
            errors.append("tests_run must be an object mapping test_id to status")
        else:
            for k, v in tr.items():
                if not _is_nonempty_str(k) or not _valid_enum(v, {"passed", "failed", "not_run"}):
                    errors.append(f"tests_run[{k!r}] must map non-empty id to passed|failed|not_run")
    if "status" in data and not _valid_enum(data["status"], {"completed", "blocked", "failed"}):
        errors.append("status must be one of ['blocked', 'completed', 'failed']")
    return errors


def extract_antigravity_result(events: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Extract (structured_output, terminal_event, error) from agy stream events.

    Enforces the exact field hierarchy learned in P0:
    - Event discriminator is `event` (NOT top-level `type`).
    - Terminal event is `event == "result"`.
    - Status is `result.status` (must be `"SUCCESS"`).
    - Structured payload is `result.structured_output`.
    """
    result_events = [e for e in events if isinstance(e, dict) and e.get("event") == "result"]
    if not result_events:
        if any(isinstance(e, dict) and e.get("type") == "result" for e in events):
            return None, None, "INVALID_ENVELOPE: found top-level 'type=result' instead of 'event=result'"
        return None, None, "MISSING_TERMINAL_EVENT: no 'event=result' record found"

    last = result_events[-1]
    nested = last.get("result")
    if not isinstance(nested, dict):
        if "structured_output" in last or "status" in last:
            return (
                None,
                None,
                "INVALID_ENVELOPE: status/structured_output read at top level instead of nested 'result' object",
            )
        return None, None, "INVALID_ENVELOPE: missing nested 'result' object"

    status = nested.get("status")
    terminal = f"result.{status}" if isinstance(status, str) else None
    if status != "SUCCESS":
        return None, terminal, f"NON_SUCCESS_RESULT: result.status={status!r}"

    structured = nested.get("structured_output")
    if not isinstance(structured, dict):
        return None, terminal, "INVALID_ENVELOPE: missing 'result.structured_output' object"

    return structured, terminal, None
