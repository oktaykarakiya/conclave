"""Conclave's home folder: ``$CONCLAVE_HOME``, else ``~/.local/share/conclave``."""

from __future__ import annotations

import os
from pathlib import Path


def conclave_home() -> Path:
    """The daemon's home folder (its database, worktrees, sandbox homes and engines)."""
    override = os.environ.get("CONCLAVE_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "share" / "conclave"
