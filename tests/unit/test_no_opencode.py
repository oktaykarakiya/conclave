"""No source of Conclave names the removed opencode engine, the built SPA bundle included.

Claude Code is the only engine. The two exceptions clean up after the removed one: migration
15's data step (the stored settings) and the daemon's start-up clean-up (its folders and
environment variables, ``conclave/startup_cleanup.py``).
"""

from __future__ import annotations

import inspect
from pathlib import Path

from conclave.db import migrations

_ROOT = Path(__file__).resolve().parents[2]
_TREES = (_ROOT / "src" / "conclave", _ROOT / "frontend" / "src")
_MIGRATIONS = _ROOT / "src" / "conclave" / "db" / "migrations" / "__init__.py"
_STARTUP_CLEANUP = _ROOT / "src" / "conclave" / "startup_cleanup.py"


def _files() -> list[Path]:
    return sorted(
        path
        for tree in _TREES
        for path in tree.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    )


def test_no_file_names_the_removed_engine_but_its_two_clean_ups() -> None:
    migration_15 = inspect.getsource(migrations._claude_code_only_configs)
    offenders: list[str] = []
    for path in _files():
        if path == _STARTUP_CLEANUP:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if path == _MIGRATIONS:
            assert migration_15 in text
            text = text.replace(migration_15, "")
        if "opencode" in text.lower() or "opencode" in path.name.lower():
            offenders.append(str(path.relative_to(_ROOT)))
    assert offenders == []


def test_the_guard_reads_the_sources_and_the_built_bundle() -> None:
    files = _files()
    assert _MIGRATIONS in files and _STARTUP_CLEANUP in files
    assert any(p.parent.name == "assets" and p.suffix == ".js" for p in files)  # the SPA bundle
    assert any(p.suffix == ".tsx" for p in files)  # the SPA sources
