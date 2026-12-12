"""Migration 18: projects attached before the Claude Code sandbox keep Claude Code on the host.

``execution.sandbox_claude_code`` is built-in on. A database at version 17 holds projects whose
Claude Code workers, setup and test commands ran on the host and may need its tools and services:
the migration stores ``false`` in each one's config, keeps a value a project stores already, and
leaves a config that is no JSON object (or whose ``execution`` is none) as it is. A second run
changes nothing; a project attached afterwards inherits the built-in. Deterministic: a temporary
SQLite database.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conclave.config import models, resolve_project_config
from conclave.db import Database
from conclave.db import repositories as repo
from conclave.db.migrations import MIGRATIONS, _claude_code_on_the_host


async def _database_at_v17(path: Path, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(
        "conclave.db.database.MIGRATIONS", [m for m in MIGRATIONS if m.version <= 17]
    )
    database = Database(path)
    await database.connect()
    assert await database.fetchval("SELECT MAX(version) FROM schema_version") == 17
    monkeypatch.setattr("conclave.db.database.MIGRATIONS", MIGRATIONS)
    return database


async def _stored(db: Database, project_id: str) -> object:
    raw = await db.fetchval("SELECT config_json FROM projects WHERE id = ?", (project_id,))
    return json.loads(str(raw))


async def test_existing_projects_keep_claude_code_on_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(models, "SANDBOX_CLAUDE_CODE_BUILTIN", True)  # as it ships
    db = await _database_at_v17(tmp_path / "c.db", monkeypatch)
    try:
        bare = await repo.create_project(
            db, name="bare", path=str(tmp_path / "a"), default_branch="main"
        )
        tested = await repo.create_project(
            db,
            name="tested",
            path=str(tmp_path / "b"),
            default_branch="main",
            config={"execution": {"baseline_test_command": "pytest -q"}},
        )
        chosen = await repo.create_project(
            db,
            name="chosen",
            path=str(tmp_path / "c"),
            default_branch="main",
            config={"execution": {"sandbox_claude_code": True}},
        )
        odd = await repo.create_project(
            db, name="odd", path=str(tmp_path / "d"), default_branch="main"
        )
        await db.execute(
            "UPDATE projects SET config_json = ? WHERE id = ?",
            (json.dumps({"execution": ["not", "an", "object"]}), odd.id),
        )
        corrupt = await repo.create_project(
            db, name="corrupt", path=str(tmp_path / "e"), default_branch="main"
        )
        await db.execute("UPDATE projects SET config_json = '[1, 2]' WHERE id = ?", (corrupt.id,))

        await db._apply_migrations()
        latest = MIGRATIONS[-1].version
        assert await db.fetchval("SELECT MAX(version) FROM schema_version") == latest
        assert await db.fetchval("SELECT COUNT(*) FROM pending_data_migrations") == 0

        # Migration 22 also keeps each one's repository without a .conclave/ folder.
        off = {"sync_conclave_dir": False}
        assert await _stored(db, bare.id) == {"execution": {"sandbox_claude_code": False, **off}}
        assert await _stored(db, tested.id) == {
            "execution": {
                "baseline_test_command": "pytest -q", "sandbox_claude_code": False, **off
            }
        }
        assert await _stored(db, chosen.id) == {"execution": {"sandbox_claude_code": True, **off}}
        assert await _stored(db, odd.id) == {"execution": ["not", "an", "object"]}
        assert await _stored(db, corrupt.id) == [1, 2]
        for project, sandboxed in ((bare, False), (tested, False), (chosen, True)):
            stored = await repo.get_project(db, project.id)
            effective = await resolve_project_config(db, stored)
            assert effective.execution.sandbox_claude_code is sandboxed, project.name

        # A second run changes nothing; a project attached now inherits the built-in.
        before = await db.fetchall("SELECT id, config_json FROM projects ORDER BY id")
        async with db.transaction() as conn:
            await _claude_code_on_the_host(conn)
        after = await db.fetchall("SELECT id, config_json FROM projects ORDER BY id")
        assert [dict(r) for r in after] == [dict(r) for r in before]
        new = await repo.create_project(
            db, name="new", path=str(tmp_path / "f"), default_branch="main"
        )
        effective = await resolve_project_config(db, await repo.get_project(db, new.id))
        assert effective.execution.sandbox_claude_code is True
    finally:
        await db.close()


async def test_a_fresh_database_has_nothing_to_change(db: Database) -> None:
    assert await db.fetchval("SELECT MAX(version) FROM schema_version") == MIGRATIONS[-1].version
    assert await db.fetchval("SELECT COUNT(*) FROM projects") == 0
