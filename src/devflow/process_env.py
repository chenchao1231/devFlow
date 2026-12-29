from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

_ALLOWED_ENV_KEYS = (
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "PATH",
    "USERPROFILE",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "TEMP",
    "TMP",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "USERNAME",
    "USERDOMAIN",
    "PROCESSOR_ARCHITECTURE",
    "OS",
    "NUMBER_OF_PROCESSORS",
    "SYSTEMDRIVE",
    "GIT_EXEC_PATH",
    "LANG",
    "LC_ALL",
)

_FORBIDDEN_SUBSTRINGS = (
    "API_KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "GOOGLE_",
    "AZURE_",
    "CODEX_",
    "AGY_",
    "ANTIGRAVITY_",
)


def build_sanitized_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a minimal environment whitelist excluding API credentials and parent session vars."""
    env: dict[str, str] = {}
    upper_map = {k.upper(): (k, v) for k, v in os.environ.items()}
    for key in _ALLOWED_ENV_KEYS:
        if key in upper_map:
            orig_k, val = upper_map[key]
            env[orig_k] = val
    # Enforce UTF-8 Python stdio without leaking parent secrets
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        for k, v in extra.items():
            ku = k.upper()
            if any(bad in ku for bad in _FORBIDDEN_SUBSTRINGS):
                raise ValueError(f"Refusing to inject forbidden env variable: {k}")
            env[k] = v
    return env


def resolve_codex_binary() -> Path | None:
    """Locate the native codex.exe binary, preferring Volta's native package over cmd shims."""
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        volta_pkg = Path(local_app) / "Volta" / "tools" / "image" / "packages" / "@openai" / "codex"
        if volta_pkg.is_dir():
            matches = sorted(volta_pkg.rglob("codex.exe"))
            if matches:
                return matches[0]
    found = shutil.which("codex")
    if found:
        p = Path(found)
        if p.suffix.lower() == ".exe":
            return p
        return p
    return None


def resolve_agy_binary() -> Path | None:
    """Locate the official agy.exe binary."""
    found = shutil.which("agy")
    if found:
        return Path(found)
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidate = Path(local_app) / "agy" / "bin" / "agy.exe"
        if candidate.is_file():
            return candidate
    return None


def hash_session_ref(session_id: str | None) -> str:
    """Return a non-reversible redacted reference for a client session ID."""
    if not session_id:
        return ""
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]
    return f"sess-{digest}"


def terminate_process_tree(pid: int | None) -> tuple[bool, str]:
    """Terminate a process tree safely via argv list (shell=False)."""
    if pid is None or pid <= 0:
        return True, "no_pid"
    if os.name == "nt":
        proc = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            shell=False,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0:
            return True, "taskkill_ok"
        stderr = (proc.stderr or proc.stdout or "").strip()
        if "not found" in stderr.lower() or "没有找到" in stderr:
            return True, "already_exited"
        return False, f"taskkill_failed:{proc.returncode}:{stderr[:120]}"
    import signal

    try:
        os.kill(pid, signal.SIGTERM)
        return True, "sigterm_sent"
    except ProcessLookupError:
        return True, "already_exited"
    except OSError as exc:
        return False, f"kill_failed:{exc}"
