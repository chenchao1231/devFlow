from __future__ import annotations

import os
from pathlib import Path


def normalize_workspace_key(workspace_path: str | Path) -> str:
    """Return a canonical workspace key preventing alias-based concurrent writes.

    Resolves relative segments, symlinks/junctions (when present), trailing
    separators, and Windows case differences.
    """
    raw = str(workspace_path).strip()
    if not raw:
        raise ValueError("workspace path must not be empty")
    resolved = os.path.realpath(os.path.abspath(raw))
    normalized = os.path.normcase(os.path.normpath(resolved))
    # Strip trailing separator except for root paths like 'c:\\' or '/'
    stripped = normalized.rstrip("\\/")
    if len(stripped) <= 2 and normalized.endswith(("\\", "/")) and ":" in stripped:
        return stripped + os.sep
    return stripped or normalized
