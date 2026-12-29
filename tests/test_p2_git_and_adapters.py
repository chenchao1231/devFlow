from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devflow.agy_adapter import AgyAdapter
from devflow.codex_adapter import CodexAdapter
from devflow.config import DevFlowConfig
from devflow.controller import DevFlowController
from devflow.git_workspace import (
    GitWorkspace,
    GitWorkspaceError,
    ScopeViolationError,
    WorkspaceDirtyError,
)
from devflow.models import RoleConfig, RunRole
from devflow.process_env import build_sanitized_env, hash_session_ref


def _make_git_repo(repo_dir: Path) -> tuple[GitWorkspace, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = build_sanitized_env()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "tester@local.invalid"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    (repo_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    ws = GitWorkspace(repo_dir, require_no_remote=True)
    return ws, ws.verify_repo_identity().head_sha


class TestProcessEnvAndGitWorkspace(unittest.TestCase):
    def test_sanitized_env_strips_secrets(self) -> None:
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-should-not-leak",
                "GEMINI_API_KEY": "AIza-should-not-leak",
                "CODEX_INTERNAL": "secret",
            },
            clear=False,
        ):
            env = build_sanitized_env()
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("GEMINI_API_KEY", env)
            self.assertNotIn("CODEX_INTERNAL", env)
            with self.assertRaises(ValueError):
                build_sanitized_env({"OPENAI_API_KEY": "sk-nope"})

    def test_hash_session_ref_is_redacted(self) -> None:
        ref = hash_session_ref("super-real-session-uuid-1234")
        self.assertTrue(ref.startswith("sess-"))
        self.assertNotIn("super-real-session-uuid-1234", ref)
        self.assertEqual(hash_session_ref(None), "")

    def test_git_workspace_branch_scope_dirty_and_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            ws, base_sha = _make_git_repo(repo_dir)
            ident = ws.verify_repo_identity()
            self.assertEqual(ident.remote_count, 0)
            self.assertEqual(ident.branch, "main")

            # Protected branches refused
            with self.assertRaises(GitWorkspaceError):
                ws.create_or_switch_branch("main")
            with self.assertRaises(GitWorkspaceError):
                ws.create_or_switch_branch("feature/no-prefix")

            branch = ws.create_or_switch_branch("devflow/p2-test")
            self.assertEqual(branch, "devflow/p2-test")

            # Dirty tree blocked
            (repo_dir / "app.py").write_text("x = 2\n", encoding="utf-8")
            with self.assertRaises(WorkspaceDirtyError) as ctx:
                ws.ensure_clean_tree()
            self.assertIn("app.py", ctx.exception.dirty_files)

            # Scope violation blocked
            (repo_dir / "extra.py").write_text("y = 3\n", encoding="utf-8")
            with self.assertRaises(ScopeViolationError):
                ws.commit_checkpoint(base_commit=base_sha, message="bad", allowed_globs=["app.py"])
            (repo_dir / "extra.py").unlink()

            # Valid checkpoint on dedicated branch
            cp = ws.commit_checkpoint(base_commit=base_sha, message="update app", allowed_globs=["app.py"])
            self.assertEqual(cp.parent_sha, base_sha)
            self.assertEqual(cp.changed_files, ("app.py",))
            self.assertIn("+x = 2", cp.diff_text)

            # Approved test executes argv only
            recs = ws.run_approved_tests([("ok-test", [sys.executable, "-c", "print('ok')"])])
            self.assertEqual(recs[0].status, "passed")
            with self.assertRaises(GitWorkspaceError):
                ws.run_approved_tests([("bad", "echo hi")])  # type: ignore[list-item]

    def test_remote_rejected_when_isolated_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            ws, _ = _make_git_repo(repo_dir)
            subprocess.run(
                ["git", "remote", "add", "origin", "https://example.invalid/repo.git"],
                cwd=str(repo_dir),
                check=True,
                capture_output=True,
            )
            with self.assertRaises(GitWorkspaceError):
                ws.verify_repo_identity()


class TestAdapterGuardsAndParsing(unittest.TestCase):
    def test_codex_auth_parsing_and_fingerprint_change(self) -> None:
        adapter = CodexAdapter(binary_path=Path(__file__))
        adapter._cached_version = "codex-cli 0.171.0"
        fake_probe = {
            "account": {"type": "chatgpt", "email": "hidden@example.com", "planType": "prolite"},
            "limits": {
                "ordinaryUsageAllowed": True,
                "accountId": "secret-acct-id",
                "rateLimits": {
                    "primary": {"usedPercent": 15, "windowDurationMins": 10080, "resetsAt": 1799112956},
                    "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
                    "spendControlReached": False,
                    "rateLimitReachedType": None,
                },
            },
            "models": [
                {
                    "model": "gpt-6.3-astra",
                    "supportedReasoningEfforts": [{"reasoningEffort": "high"}, {"reasoningEffort": "max"}],
                }
            ],
        }
        with patch.object(adapter, "_probe_app_server", return_value=fake_probe):
            r1 = adapter.check_auth(RoleConfig(role=RunRole.REVIEWER.value, provider="codex", model="gpt-6.3-astra", reasoning_effort="high"))
            self.assertEqual(r1.billing_source, "subscription")
            self.assertIs(r1.overage_risk, False)
            self.assertEqual(r1.quota_status, "available")
            self.assertNotIn("hidden@example.com", json.dumps(r1.evidence))
            self.assertNotIn("secret-acct-id", json.dumps(r1.evidence))
            self.assertFalse(r1.evidence["revalidated_due_to_change"])

            # Changing reasoning effort forces fingerprint change detection
            r2 = adapter.check_auth(RoleConfig(role=RunRole.REVIEWER.value, provider="codex", model="gpt-6.3-astra", reasoning_effort="max"))
            self.assertTrue(r2.evidence["revalidated_due_to_change"])

            # Extra credits present -> overage_risk=True
            fake_overage = json.loads(json.dumps(fake_probe))
            fake_overage["limits"]["rateLimits"]["credits"]["hasCredits"] = True
            with patch.object(adapter, "_probe_app_server", return_value=fake_overage):
                r3 = adapter.check_auth(RoleConfig(role=RunRole.REVIEWER.value, provider="codex", model="gpt-6.3-astra", reasoning_effort="max"))
                self.assertIs(r3.overage_risk, True)

            # Non-chatgpt login -> billing_source=unknown
            fake_api = json.loads(json.dumps(fake_probe))
            fake_api["account"]["type"] = "api_key"
            with patch.object(adapter, "_probe_app_server", return_value=fake_api):
                r4 = adapter.check_auth(RoleConfig(role=RunRole.REVIEWER.value, provider="codex", model="gpt-6.3-astra", reasoning_effort="max"))
                self.assertEqual(r4.billing_source, "unknown")

    def test_agy_models_and_usage_parsing(self) -> None:
        adapter = AgyAdapter(binary_path=Path(__file__))
        parsed = adapter._parse_models(
            "Fetching available models...\n"
            "gemini-4-neon-high\tGemini Neon (High)\n"
            "claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)\n"
        )
        self.assertEqual(parsed, ("gemini-4-neon-high", "claude-sonnet-5-5-high"))

        usage_payload = {
            "num_turns": 0,
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.89, "reset_time": "2026-12-30T00:00:00Z"},
                                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.58, "reset_time": "2026-12-29T07:00:00Z"},
                            ],
                        }
                    ]
                }
            },
        }
        login_ok = subprocess.CompletedProcess([], 0, stdout="Signed in (OAuth)\n", stderr="")
        usage_ok = subprocess.CompletedProcess([], 0, stdout=json.dumps(usage_payload), stderr="")
        with patch.object(adapter, "_run_cli", side_effect=[login_ok, usage_ok]):
            res = adapter.check_auth(RoleConfig(role=RunRole.DEVELOPER.value, provider="antigravity", model="gemini-4-neon-high", reasoning_effort="high"))
            self.assertEqual(res.auth_status, "authenticated")
            self.assertEqual(res.billing_source, "subscription")
            self.assertIs(res.overage_risk, False)
            self.assertEqual(res.quota_status, "available")

        # Exhausted bucket -> exhausted
        usage_payload["command"]["data"]["groups"][0]["buckets"][1]["remaining_fraction"] = 0.0
        usage_ex = subprocess.CompletedProcess([], 0, stdout=json.dumps(usage_payload), stderr="")
        with patch.object(adapter, "_run_cli", side_effect=[login_ok, usage_ex]):
            res2 = adapter.check_auth(RoleConfig(role=RunRole.DEVELOPER.value, provider="antigravity", model="gemini-4-neon-high", reasoning_effort="high"))
            self.assertEqual(res2.quota_status, "exhausted")

    def test_cross_role_session_reuse_blocked(self) -> None:
        codex = CodexAdapter(binary_path=Path(__file__))
        codex._role_sessions[("p1", "S1", "developer")] = "sess-dev-only"
        from devflow.models import RunRequest

        req = RunRequest(
            run_id="r-rev",
            project_id="p1",
            plan_version=1,
            stage_id="S1",
            role_config=RoleConfig(role=RunRole.REVIEWER.value, provider="codex", model="gpt-6.3-astra", readonly=True),
            authorized_workspace=".",
            prompt="review",
            schema_version=1,
        )
        with self.assertRaises(RuntimeError):
            codex.resume(req, "sess-dev-only")

    def test_p2_alias_write_lock_at_concurrency_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "SharedRepo"
            ws, base_sha = _make_git_repo(repo_dir)
            alias = str(repo_dir / "." / "..\\" / "sharedrepo") + "\\"
            cfg = DevFlowConfig(db_path=Path(tmp) / "df.db", evidence_dir=Path(tmp) / "ev", max_concurrency=2)
            ctrl = DevFlowController(cfg)
            try:
                p1 = ctrl.register_project(project_id="a1", name="A1", workspace_path=str(repo_dir))
                p2 = ctrl.register_project(project_id="a2", name="A2", workspace_path=alias)
                self.assertEqual(p1["workspace_key"], p2["workspace_key"])
                self.assertEqual(p1["workspace_key"], ws.verify_repo_identity().workspace_key)
                ctrl.set_role_config("a1", RoleConfig(role="developer", provider="mock", model="m"))
                ctrl.set_role_config("a2", RoleConfig(role="developer", provider="mock", model="m"))
                ctrl.add_stage(project_id="a1", stage_id="S1", title="w1", base_commit=base_sha)
                ctrl.add_stage(project_id="a2", stage_id="S1", title="w2", base_commit=base_sha)
                ctrl.enqueue_stage(project_id="a1", stage_id="S1")
                ctrl.enqueue_stage(project_id="a2", stage_id="S1")
                first = ctrl.try_dispatch_next()
                second = ctrl.try_dispatch_next()
                self.assertIsNotNone(first)
                self.assertIsNone(second)
            finally:
                ctrl.close()


if __name__ == "__main__":
    unittest.main()
