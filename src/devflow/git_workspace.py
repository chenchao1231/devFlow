from __future__ import annotations

import fnmatch
import hashlib
import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devflow.process_env import build_sanitized_env
from devflow.redaction import redact_text
from devflow.workspace import normalize_workspace_key

_PROTECTED_BRANCHES = frozenset({"main", "master"})


class GitWorkspaceError(RuntimeError):
    """Raised when Git workspace validation or safety constraints fail."""


class WorkspaceDirtyError(GitWorkspaceError):
    """Raised when uncommitted user changes exist before a write operation."""

    def __init__(self, dirty_files: list[str]) -> None:
        self.dirty_files = dirty_files
        super().__init__(f"Workspace has uncommitted changes: {dirty_files}")


class ScopeViolationError(GitWorkspaceError):
    """Raised when changes touch paths outside the authorized scope."""

    def __init__(self, disallowed: list[str]) -> None:
        self.disallowed = disallowed
        super().__init__(f"Changes outside allowed scope: {disallowed}")


@dataclass(frozen=True)
class RepoIdentity:
    repo_root: str
    workspace_key: str
    git_common_dir: str
    repo_id: str
    head_sha: str
    branch: str
    remote_count: int


@dataclass(frozen=True)
class DiffReport:
    base_commit: str
    changed_files: tuple[str, ...]
    diff_text: str
    whitespace_check_exit: int
    whitespace_check_note: str


@dataclass(frozen=True)
class TestExecutionRecord:
    test_id: str
    argv: tuple[str, ...]
    exit_code: int
    status: str  # "passed" | "failed"
    duration_seconds: float
    output_excerpt: str


@dataclass(frozen=True)
class CheckpointInfo:
    commit_sha: str
    parent_sha: str
    base_sha: str
    branch: str
    changed_files: tuple[str, ...]
    diff_text: str


class GitWorkspace:
    """Safe, argv-only Git workspace guard and checkpoint manager."""

    def __init__(self, path: str | Path, *, require_no_remote: bool = False) -> None:
        self.path = Path(os.path.abspath(str(path)))
        self.require_no_remote = require_no_remote
        self._env = build_sanitized_env()

    def _git(self, args: list[str], *, check: bool = True, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        cmd = ["git", *args]
        proc = subprocess.run(
            cmd,
            cwd=str(self.path),
            env=self._env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout,
            check=False,
        )
        if check and proc.returncode != 0:
            raise GitWorkspaceError(
                f"git {' '.join(args)} failed (exit={proc.returncode}): {redact_text((proc.stderr or proc.stdout).strip())}"
            )
        return proc

    def verify_repo_identity(self) -> RepoIdentity:
        if not self.path.is_dir():
            raise GitWorkspaceError(f"Workspace directory does not exist: {self.path}")
        root = self._git(["rev-parse", "--show-toplevel"]).stdout.strip()
        common = self._git(["rev-parse", "--git-common-dir"]).stdout.strip()
        common_abs = str(Path(os.path.realpath(os.path.join(root, common))))
        head = self._git(["rev-parse", "HEAD"]).stdout.strip()
        branch = self._git(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
        remotes = [line.strip() for line in self._git(["remote"]).stdout.splitlines() if line.strip()]
        if self.require_no_remote and remotes:
            raise GitWorkspaceError(f"Isolated test repository must have 0 remotes, found: {remotes}")
        ws_key = normalize_workspace_key(root)
        repo_id = hashlib.sha256(normalize_workspace_key(common_abs).encode("utf-8")).hexdigest()[:16]
        return RepoIdentity(
            repo_root=root,
            workspace_key=ws_key,
            git_common_dir=common_abs,
            repo_id=repo_id,
            head_sha=head,
            branch=branch,
            remote_count=len(remotes),
        )

    def _git_bytes(self, args: list[str], *, check: bool = True, timeout: int = 30, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
        cmd = ["git", *args]
        proc = subprocess.run(
            cmd,
            cwd=str(self.path),
            env=env if env is not None else self._env,
            capture_output=True,
            shell=False,
            timeout=timeout,
            check=False,
        )
        if check and proc.returncode != 0:
            err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
            raise GitWorkspaceError(
                f"git {' '.join(args)} failed (exit={proc.returncode}): {redact_text(err)}"
            )
        return proc

    def dirty_files(self) -> list[str]:
        """Return raw UTF-8 paths of modified/untracked files using NUL-delimited Git output."""
        raw = self._git_bytes(["status", "--porcelain=v1", "-z", "-uall"]).stdout
        tokens = raw.split(b"\x00")
        files: list[str] = []
        i = 0
        while i < len(tokens):
            entry = tokens[i]
            i += 1
            if not entry or len(entry) < 4:
                continue
            status_xy = entry[:2].decode("ascii", errors="replace")
            path_part = entry[3:].decode("utf-8", errors="replace").replace("\\", "/")
            if status_xy[0] in ("R", "C") and i < len(tokens):
                # In -z mode, rename/copy has the new path followed by the old path in the next token
                old_part = tokens[i].decode("utf-8", errors="replace").replace("\\", "/")
                i += 1
                files.append(path_part)
                if old_part and old_part not in files:
                    files.append(old_part)
            else:
                files.append(path_part)
        return files

    def ensure_clean_tree(self) -> None:
        dirty = self.dirty_files()
        if dirty:
            raise WorkspaceDirtyError(dirty)

    def create_or_switch_branch(self, branch_name: str, *, allow_dirty: bool = False) -> str:
        clean_name = branch_name.strip()
        if not clean_name or clean_name in _PROTECTED_BRANCHES:
            raise GitWorkspaceError(f"Refusing to operate directly on protected branch: {clean_name!r}")
        if not clean_name.startswith("devflow/"):
            raise GitWorkspaceError(f"Dedicated branch must start with 'devflow/', got: {clean_name!r}")
        if not allow_dirty:
            self.ensure_clean_tree()
        exists = self._git(["rev-parse", "--verify", f"refs/heads/{clean_name}"], check=False).returncode == 0
        if exists:
            self._git(["checkout", clean_name])
        else:
            self._git(["checkout", "-b", clean_name])
        return self._git(["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()

    def current_head(self) -> str:
        return self._git(["rev-parse", "HEAD"]).stdout.strip()

    def commit_tree_id(self, commit_sha: str) -> str:
        return self._git(["rev-parse", f"{commit_sha}^{{tree}}"]).stdout.strip()

    def snapshot_tree_id(self, paths: list[str] | tuple[str, ...] | None = None) -> str:
        """Compute the exact Git tree ID of the current working tree (via temp index, never mutating real index)."""
        import tempfile

        with tempfile.TemporaryDirectory(prefix="devflow-git-idx-") as tmp:
            idx_path = str(Path(tmp) / "index")
            tmp_env = dict(self._env)
            tmp_env["GIT_INDEX_FILE"] = idx_path
            self._git_bytes(["read-tree", "HEAD"], env=tmp_env)
            target_paths = list(paths) if paths is not None else self.dirty_files()
            if target_paths:
                self._git_bytes(["add", "-A", "--", *target_paths], env=tmp_env)
            tree_sha = self._git_bytes(["write-tree"], env=tmp_env).stdout.decode("utf-8").strip()
            return tree_sha

    def diff_from(self, base_commit: str, *, include_untracked: bool = True) -> DiffReport:
        names_raw = self._git_bytes(["diff", "--name-only", "-z", base_commit]).stdout
        changed = [
            n.decode("utf-8", errors="replace").replace("\\", "/")
            for n in names_raw.split(b"\x00")
            if n
        ]
        if include_untracked:
            for f in self.dirty_files():
                if f not in changed:
                    changed.append(f)
        diff_proc = self._git(["diff", base_commit])
        # Use cr-at-eol per P0 CRLF finding without modifying global Git config
        check_proc = self._git(["-c", "core.whitespace=cr-at-eol", "diff", "--check", base_commit], check=False)
        return DiffReport(
            base_commit=base_commit,
            changed_files=tuple(sorted(changed)),
            diff_text=diff_proc.stdout,
            whitespace_check_exit=check_proc.returncode,
            whitespace_check_note=(check_proc.stdout or check_proc.stderr or "").strip(),
        )

    def check_allowed_scope(self, changed_files: list[str] | tuple[str, ...], allowed_globs: list[str] | tuple[str, ...]) -> None:
        if not allowed_globs:
            return
        disallowed: list[str] = []
        norm_globs = [g.replace("\\", "/") for g in allowed_globs]
        for path in changed_files:
            norm = path.replace("\\", "/")
            if not any(fnmatch.fnmatch(norm, pat) for pat in norm_globs):
                disallowed.append(norm)
        if disallowed:
            raise ScopeViolationError(disallowed)

    def run_approved_tests(
        self,
        approved_commands: list[tuple[str, list[str]]],
        *,
        timeout_seconds: int = 120,
    ) -> list[TestExecutionRecord]:
        """Run ONLY pre-approved argv command lists (shell=False). Never accepts shell strings."""
        records: list[TestExecutionRecord] = []
        for test_id, argv in approved_commands:
            if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
                raise GitWorkspaceError(f"Approved test {test_id!r} must be a non-empty list of strings")
            t0 = time.monotonic()
            proc = subprocess.run(
                argv,
                cwd=str(self.path),
                env=self._env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                timeout=timeout_seconds,
                check=False,
            )
            dur = round(time.monotonic() - t0, 3)
            combined = redact_text(((proc.stdout or "") + "\n" + (proc.stderr or "")).strip())
            records.append(
                TestExecutionRecord(
                    test_id=test_id,
                    argv=tuple(argv),
                    exit_code=proc.returncode,
                    status="passed" if proc.returncode == 0 else "failed",
                    duration_seconds=dur,
                    output_excerpt=combined[:4000],
                )
            )
        return records

    def _status_entries(self) -> list[tuple[str, str, str | None]]:
        """Return (status_xy, path, old_path_if_rename) using NUL-delimited Git output."""
        raw = self._git_bytes(["status", "--porcelain=v1", "-z", "-uall"]).stdout
        tokens = raw.split(b"\x00")
        entries: list[tuple[str, str, str | None]] = []
        i = 0
        while i < len(tokens):
            entry = tokens[i]
            i += 1
            if not entry or len(entry) < 4:
                continue
            status_xy = entry[:2].decode("ascii", errors="replace")
            path_part = entry[3:].decode("utf-8", errors="replace").replace("\\", "/")
            old_part: str | None = None
            if status_xy[0] in ("R", "C") and i < len(tokens):
                old_part = tokens[i].decode("utf-8", errors="replace").replace("\\", "/")
                i += 1
            entries.append((status_xy, path_part, old_part))
        return entries

    def commit_checkpoint(
        self,
        *,
        base_commit: str,
        message: str,
        allowed_globs: list[str] | tuple[str, ...] | None = None,
        expected_parent_sha: str | None = None,
        expected_tree_id: str | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> CheckpointInfo:
        ident = self.verify_repo_identity()
        if ident.branch in _PROTECTED_BRANCHES:
            raise GitWorkspaceError(f"Refusing to commit checkpoint on protected branch {ident.branch!r}")
        expected_parent = expected_parent_sha if expected_parent_sha is not None else base_commit
        if ident.head_sha != expected_parent:
            raise GitWorkspaceError(
                f"Unexpected parent HEAD drift: expected {expected_parent}, actual {ident.head_sha}"
            )
        entries = self._status_entries()
        changed = self.dirty_files()
        if not changed:
            raise GitWorkspaceError("No changes to commit for checkpoint")
        if allowed_globs:
            self.check_allowed_scope(changed, allowed_globs)
        if expected_tree_id is not None:
            actual_tree = self.snapshot_tree_id(changed)
            if actual_tree != expected_tree_id:
                raise GitWorkspaceError(
                    f"Working tree changed after tests: expected tree {expected_tree_id}, actual {actual_tree}"
                )
        # Stage only paths that actually have unstaged/untracked worktree changes;
        # leave already-staged renames/deletions cleanly in the index (R07).
        to_stage: list[str] = []
        for status_xy, path_part, _old_part in entries:
            if status_xy == "??" or (len(status_xy) >= 2 and status_xy[1] != " "):
                if path_part not in to_stage:
                    to_stage.append(path_part)
        if to_stage:
            self._git(["add", "-A", "--", *to_stage])
        if expected_tree_id is not None:
            staged_tree = self._git(["write-tree"]).stdout.strip()
            if staged_tree != expected_tree_id:
                raise GitWorkspaceError(
                    f"Staged tree mismatch before commit: expected {expected_tree_id}, actual {staged_tree}"
                )
        # R02: Final cancellation check immediately before `git commit`
        if should_cancel is not None and should_cancel():
            raise GitWorkspaceError("Checkpoint commit aborted due to cancellation")
        parent_sha = ident.head_sha
        self._git(["commit", "-m", message])
        new_sha = self.current_head()
        if expected_tree_id is not None:
            committed_tree = self.commit_tree_id(new_sha)
            if committed_tree != expected_tree_id:
                raise GitWorkspaceError(
                    f"Committed tree mismatch: expected {expected_tree_id}, actual {committed_tree}"
                )
        diff_text = self._git(["diff", base_commit, new_sha]).stdout
        return CheckpointInfo(
            commit_sha=new_sha,
            parent_sha=parent_sha,
            base_sha=base_commit,
            branch=ident.branch,
            changed_files=tuple(sorted(changed)),
            diff_text=diff_text,
        )

    def to_metadata(self) -> dict[str, Any]:
        ident = self.verify_repo_identity()
        return {
            "repo_root": ident.repo_root,
            "workspace_key": ident.workspace_key,
            "repo_id": ident.repo_id,
            "head_sha": ident.head_sha,
            "branch": ident.branch,
            "remote_count": ident.remote_count,
        }
