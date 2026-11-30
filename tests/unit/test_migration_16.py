"""Migration 16: the built-in config presets no longer turn auto-merge on.

A database at version 15 holds the presets as an older daemon seeded them, each with
``execution.auto_merge: true``. Seeding only inserts what is missing, so the migration fixes those
rows: each built-in preset loses the key (its seeded description no longer names auto-merge),
while a preset an operator published, ``global-defaults`` and every project's stored settings keep
theirs. A second run changes nothing, and a fresh daemon seeds presets without the key.
Deterministic: a temporary SQLite database.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conclave.bootstrap import seed_global_defaults
from conclave.config import GLOBAL_DEFAULTS_PRESET, resolve_project_config
from conclave.db import Database, StoreItemKind
from conclave.db import repositories as repo
from conclave.db.migrations import MIGRATIONS

_NOW = "2026-11-22T10:00:00+00:00"
_OLD_BALANCED = "Balanced single-flight execution with auto-merge and full green-gate enforcement."

# The rows as the v15 daemon seeded them: name -> (description, payload).
_SEEDED: dict[str, tuple[str, dict[str, Any]]] = {
    "default-balanced": (
        _OLD_BALANCED,
        {
            "execution": {
                "max_parallel_tasks": 1,
                "parallel_reviewers": False,
                "auto_merge": True,
                "require_full_green": True,
            }
        },
    ),
    "high-throughput-swarm": (
        "Parallel worktree swarm execution (4 concurrent sessions + parallel reviewers).",
        {
            "execution": {
                "max_parallel_tasks": 4,
                "parallel_reviewers": True,
                "auto_merge": True,
                "require_full_green": True,
            }
        },
    ),
    # An execution section left empty by the removal goes too.
    "strict-tdd-audit": (
        "Strict TDD & grounded security review with parallel reviewer swarm.",
        {"execution": {"auto_merge": True}, "experimental": {"planner_enabled": True}},
    ),
}


async def _insert_preset(
    db: Database, name: str, description: str, payload: dict[str, Any], *, built_in: bool
) -> None:
    await db.execute(
        "INSERT INTO store_items(id, kind, name, description, tags_json, payload_json, built_in, "
        "created_at, updated_at) VALUES (?, 'config_preset', ?, ?, '[]', ?, ?, ?, ?)",
        (f"id-{name}", name, description, json.dumps(payload), int(built_in), _NOW, _NOW),
    )


async def _database_at_v15(path: Path, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(
        "conclave.db.database.MIGRATIONS", [m for m in MIGRATIONS if m.version <= 15]
    )
    database = Database(path)
    await database.connect()
    assert await database.fetchval("SELECT MAX(version) FROM schema_version") == 15
    monkeypatch.setattr("conclave.db.database.MIGRATIONS", MIGRATIONS)
    return database


async def _preset(db: Database, name: str) -> tuple[str, dict[str, Any], int]:
    row = await db.fetchone(
        "SELECT description, payload_json, built_in FROM store_items "
        "WHERE kind = 'config_preset' AND name = ?",
        (name,),
    )
    assert row is not None, name
    return str(row["description"]), json.loads(row["payload_json"]), int(row["built_in"])


async def test_builtin_presets_lose_auto_merge_and_nothing_else_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = await _database_at_v15(tmp_path / "c.db", monkeypatch)
    try:
        for name, (description, payload) in _SEEDED.items():
            await _insert_preset(db, name, description, payload, built_in=True)
        # Not built-in: an operator's preset, and the global layer.
        own = {"execution": {"auto_merge": True, "max_parallel_tasks": 2}}
        await _insert_preset(db, "my-team", "merges itself", own, built_in=False)
        global_layer = {"execution": {"auto_merge": True}}
        await _insert_preset(db, GLOBAL_DEFAULTS_PRESET, "", global_layer, built_in=False)
        project = await repo.create_project(
            db,
            name="p",
            path=str(tmp_path / "repo"),
            default_branch="main",
            config={"execution": {"auto_merge": True, "baseline_test_command": "pytest -q"}},
        )

        await db._apply_migrations()
        head = MIGRATIONS[-1].version
        assert await db.fetchval("SELECT MAX(version) FROM schema_version") == head
        assert await db.fetchval("SELECT COUNT(*) FROM pending_data_migrations") == 0

        assert await _preset(db, "default-balanced") == (
            "Balanced single-flight execution with full green-gate enforcement.",
            {
                "execution": {
                    "max_parallel_tasks": 1,
                    "parallel_reviewers": False,
                    "require_full_green": True,
                }
            },
            1,
        )
        swarm = await _preset(db, "high-throughput-swarm")
        assert swarm[0] == _SEEDED["high-throughput-swarm"][0]
        assert "auto_merge" not in swarm[1]["execution"]
        assert await _preset(db, "strict-tdd-audit") == (
            _SEEDED["strict-tdd-audit"][0],
            {"experimental": {"planner_enabled": True}},
            1,
        )
        assert (await _preset(db, "my-team"))[1] == own
        assert (await _preset(db, GLOBAL_DEFAULTS_PRESET))[1] == global_layer
        stored = await repo.get_project(db, project.id)
        assert stored is not None
        assert stored.config["execution"]["auto_merge"] is True  # the project's own setting

        # Idempotent: the step finds nothing more to change.
        before = await db.fetchall("SELECT * FROM store_items ORDER BY id")
        (step,) = [m for m in MIGRATIONS if m.version == 16]
        assert step.run is not None
        async with db.transaction() as tx:
            await step.run(tx)
        after = await db.fetchall("SELECT * FROM store_items ORDER BY id")
        assert [dict(r) for r in after] == [dict(r) for r in before]
    finally:
        await db.close()


async def test_a_fresh_install_attaches_with_a_builtin_preset_without_auto_merge(
    db: Database, tmp_path: Path
) -> None:
    await seed_global_defaults(db)
    payloads: dict[str, dict[str, Any]] = {}
    for name in _SEEDED:
        item = await repo.get_store_item_by_name(db, StoreItemKind.config_preset, name)
        assert item is not None and item.built_in
        assert "auto_merge" not in item.payload.get("execution", {}), name
        payloads[name] = item.payload
    for name, payload in payloads.items():
        project = await repo.create_project(
            db, name=name, path=str(tmp_path / name), default_branch="main", config=payload
        )
        assert (await resolve_project_config(db, project)).execution.auto_merge is False, name
