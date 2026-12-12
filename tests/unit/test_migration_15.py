"""Migration 15: every stored config is cleaned of the settings only the removed engine read.

A database at version 14 holds what the live daemons had: models that name no engine (in agent
defaults and overrides, workflow nodes and ``ui.model_choices``), ``cli_agent``, ``thinking`` and
``pure`` on agent settings and workflow nodes, ``execution.worker_sandbox``, and the seeded
``gemini-flash-lite-swarm`` preset. After the migration every changed row loads under the new
models (``extra="forbid"``), what it left empty is gone, history is untouched, and a second run
changes nothing. Deterministic: a temporary SQLite database.
"""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from conclave.config import (
    GLOBAL_DEFAULTS_PRESET,
    WorkflowGraph,
    load_project_config,
    resolve_agent,
    resolve_project_config,
    workflow_templates,
)
from conclave.db import Database
from conclave.db import repositories as repo
from conclave.db.migrations import MIGRATIONS

_NOW = "2026-11-22T10:00:00+00:00"
_FOREIGN = "deepseek/deepseek-flash"


def _old_graph(*, model: str | None = _FOREIGN) -> dict[str, Any]:
    """A workflow graph as the old models dumped it: every node carries cli_agent and thinking,
    and the first one a model that names no engine."""
    graph = workflow_templates()["fast_track"].model_dump(mode="json")
    for node in graph["nodes"]:
        node["cli_agent"] = None
        node["thinking"] = None
    graph["nodes"][0]["model"] = model
    graph["nodes"][0]["cli_agent"] = "build"
    graph["nodes"][0]["thinking"] = True
    _merge_node(graph)["pure"] = False
    return graph


def _merge_node(graph: dict[str, Any]) -> dict[str, Any]:
    merge: dict[str, Any] = next(n for n in graph["nodes"] if n["id"] == "merge")
    return merge


def _new_graph() -> dict[str, Any]:
    """:func:`_old_graph` as the migration leaves it: the node keys gone, the model inherited."""
    graph = workflow_templates()["fast_track"].model_dump(mode="json")
    graph["nodes"][0]["model"] = None
    return graph


_PROJECT_OLD: dict[str, Any] = {
    "agent_defaults": {
        "model": _FOREIGN,
        "effort": "high",
        "cli_agent": "build",
        "thinking": True,
        "pure": False,
    },
    "agent_overrides": {
        "reviewer": {"model": "google/gemini-2.5-pro"},  # left empty: dropped
        "tester": {"model": "claude-code/opus", "thinking": True},
        "developer": {"cli_agent": "build", "timeout_minutes": 30},
    },
    "execution": {"worker_sandbox": "required"},  # left empty: dropped
    "ui": {"model_choices": [_FOREIGN, "claude-code/sonnet"]},
    "workflow": _old_graph(),
}
_PROJECT_NEW: dict[str, Any] = {
    "agent_defaults": {"effort": "high"},
    "agent_overrides": {
        "tester": {"model": "claude-code/opus"},
        "developer": {"timeout_minutes": 30},
    },
    "ui": {"model_choices": ["claude-code/sonnet"]},
    "workflow": _new_graph(),
}
# The live daemon's case: only the default model names the removed engine.
_INHERITED_OLD: dict[str, Any] = {"agent_defaults": {"model": _FOREIGN}}
_CLEAN: dict[str, Any] = {
    "agent_defaults": {"model": "claude-code/claude-sonnet-5-5"},
    "agent_overrides": {"reviewer": {"model": "claude-code/claude-opus-5-5", "effort": "max"}},
    "execution": {"baseline_test_command": "pytest -q"},
}
_GLOBAL_OLD: dict[str, Any] = {
    "agent_defaults": {"model": _FOREIGN, "pure": True},
    "execution": {"worker_sandbox": "auto", "auto_merge": True},
    "ui": {"model_choices": [_FOREIGN, "google/gemini-2.5-flash"]},
}
_GLOBAL_NEW: dict[str, Any] = {"execution": {"auto_merge": True}}
_PRESET_OLD: dict[str, Any] = {
    "agent_overrides": {"planner": {"model": "anthropic/claude-sonnet-4-5", "thinking": True}},
    "workflow": _old_graph(model="claude-code/haiku"),
}
_PRESET_NEW: dict[str, Any] = {
    "workflow": workflow_templates()["fast_track"].model_dump(mode="json")
}
_PRESET_NEW["workflow"]["nodes"][0]["model"] = "claude-code/haiku"


async def _database_at_v14(path: Path, monkeypatch: pytest.MonkeyPatch) -> Database:
    before_15 = [m for m in MIGRATIONS if m.version <= 14]
    monkeypatch.setattr("conclave.db.database.MIGRATIONS", before_15)
    database = Database(path)
    await database.connect()
    assert await database.fetchval("SELECT MAX(version) FROM schema_version") == 14
    # Up to this migration: later ones (16 changes the built-in presets) have tests of their own.
    up_to_15 = [m for m in MIGRATIONS if m.version <= 15]
    monkeypatch.setattr("conclave.db.database.MIGRATIONS", up_to_15)
    return database


async def _store(db: Database) -> None:
    """The rows of a version-14 database, written as the old daemon wrote them."""
    async with db.transaction() as conn:
        for pid, config in (
            ("p-old", _PROJECT_OLD),
            ("p-inherited", _INHERITED_OLD),
            ("p-clean", _CLEAN),
            ("p-empty", {}),
        ):
            await conn.execute(
                "INSERT INTO projects(id, name, path, default_branch, config_json, created_at) "
                "VALUES (?, ?, ?, 'main', ?, ?)",
                (pid, pid, f"/repos/{pid}", json.dumps(config), _NOW),
            )
        for sid, kind, name, payload in (
            ("s-global", "config_preset", GLOBAL_DEFAULTS_PRESET, _GLOBAL_OLD),
            ("s-preset", "config_preset", "acme", _PRESET_OLD),
            ("s-clean", "config_preset", "default-balanced", {"execution": {"auto_merge": True}}),
            (
                "s-gemini",
                "config_preset",
                "gemini-flash-lite-swarm",
                {"agent_defaults": {"model": "google/gemini-2.5-flash-lite"}},
            ),
            ("s-workflow", "workflow", "fast_track", _old_graph(model=None)),
            ("s-agent", "agent", "developer", {"name": "developer", "persona_md": "# Dev"}),
        ):
            await conn.execute(
                "INSERT INTO store_items(id, kind, name, payload_json, built_in, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, 1, ?, ?)",
                (sid, kind, name, json.dumps(payload), _NOW, _NOW),
            )
        await conn.execute(
            "INSERT INTO workflow_versions(id, project_id, created_at, source, reason, "
            "graph_after_json, graph_before_json) VALUES "
            "('v-old', 'p-old', ?, 'operator', 'r', ?, NULL), "
            "('v-clean', 'p-clean', ?, 'operator', 'r', ?, ?)",
            (
                _NOW,
                json.dumps(_old_graph(), sort_keys=True),
                _NOW,
                json.dumps(_new_graph(), sort_keys=True),
                json.dumps(_new_graph(), sort_keys=True),
            ),
        )
        await conn.execute(
            "INSERT INTO workflow_proposals(id, project_id, created_at, state, reason_json, "
            "proposed_graph_json, base_graph_json) VALUES ('w-old', 'p-old', ?, 'rejected', "
            "'{}', ?, ?)",
            (
                _NOW,
                json.dumps(_old_graph(model="claude-code/opus"), sort_keys=True),
                json.dumps(_old_graph(), sort_keys=True),
            ),
        )
        # History, which names the removed engine and stays as it was.
        await conn.execute(
            "INSERT INTO tasks(id, project_id, request, created_at, updated_at) "
            "VALUES ('t-1', 'p-old', 'r', ?, ?)",
            (_NOW, _NOW),
        )
        await conn.execute(
            "INSERT INTO events(project_id, task_id, type, payload_json, ts) VALUES "
            "('p-old', 't-1', 'agent.dispatched', ?, ?)",
            (json.dumps({"profile": "opencode", "model": _FOREIGN}), _NOW),
        )
        await conn.execute(
            "INSERT INTO usage(id, project_id, task_id, agent, model_reported, ts) VALUES "
            "('u-1', 'p-old', 't-1', 'developer', 'opencode/default', ?)",
            (_NOW,),
        )
        await conn.execute(
            "INSERT INTO verdicts(id, task_id, attempt, agent, verdict, reason, created_at) "
            "VALUES ('d-1', 't-1', 1, 'tester', 'pass', ?, ?)",
            (f"ran on {_FOREIGN}", _NOW),
        )
        await conn.execute(
            "INSERT INTO interaction_logs(session_id, model, agent) "
            "VALUES ('ses-1', ?, 'developer')",
            (_FOREIGN,),
        )


async def _rows(db: Database) -> dict[str, list[dict[str, Any]]]:
    tables = (
        "projects", "store_items", "workflow_versions", "workflow_proposals",
        "tasks", "events", "usage", "verdicts", "interaction_logs",
    )
    return {
        table: [dict(r) for r in await db.fetchall(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in tables
    }


async def _config(db: Database, pid: str) -> dict[str, Any]:
    raw = await db.fetchval("SELECT config_json FROM projects WHERE id = ?", (pid,))
    return dict(json.loads(raw))


async def _payload(db: Database, name: str) -> dict[str, Any] | None:
    raw = await db.fetchval("SELECT payload_json FROM store_items WHERE name = ?", (name,))
    return None if raw is None else dict(json.loads(raw))


@pytest_asyncio.fixture
async def migrated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[tuple[Database, dict[str, list[dict[str, Any]]]]]:
    """A version-14 database with :func:`_store`'s rows, then migrated to 15; and its rows
    before the migration."""
    database = await _database_at_v14(tmp_path / "conclave.db", monkeypatch)
    try:
        await _store(database)
        before = await _rows(database)
        caplog.set_level(logging.INFO, logger="conclave.db.migrations")
        await database._apply_migrations()
        yield database, before
    finally:
        await database.close()


async def test_projects_lose_every_removed_key_and_value(
    migrated: tuple[Database, dict[str, Any]],
) -> None:
    db, _ = migrated
    assert await db.fetchval("SELECT MAX(version) FROM schema_version") == 15
    assert await _config(db, "p-old") == _PROJECT_NEW
    # A delta the clean-up leaves empty inherits whole: the built-in default model.
    assert await _config(db, "p-inherited") == {}
    assert await _config(db, "p-clean") == _CLEAN
    assert await _config(db, "p-empty") == {}


async def test_presets_and_store_workflows_are_cleaned_and_the_seeded_preset_deleted(
    migrated: tuple[Database, dict[str, Any]],
) -> None:
    db, _ = migrated
    assert await _payload(db, GLOBAL_DEFAULTS_PRESET) == _GLOBAL_NEW
    assert await _payload(db, "acme") == _PRESET_NEW
    assert await _payload(db, "default-balanced") == {"execution": {"auto_merge": True}}
    assert await _payload(db, "gemini-flash-lite-swarm") is None
    assert await _payload(db, "fast_track") == workflow_templates()["fast_track"].model_dump(
        mode="json"
    )
    assert await _payload(db, "developer") == {"name": "developer", "persona_md": "# Dev"}


async def test_workflow_versions_and_proposals_are_cleaned_in_canonical_form(
    migrated: tuple[Database, dict[str, Any]],
) -> None:
    db, before = migrated
    canonical = json.dumps(_new_graph(), sort_keys=True)
    version = await db.fetchone("SELECT * FROM workflow_versions WHERE id = 'v-old'")
    assert version is not None
    assert (version["graph_after_json"], version["graph_before_json"]) == (canonical, None)
    proposal = await db.fetchone("SELECT * FROM workflow_proposals WHERE id = 'w-old'")
    assert proposal is not None
    proposed = _new_graph()
    proposed["nodes"][0]["model"] = "claude-code/opus"
    assert proposal["proposed_graph_json"] == json.dumps(proposed, sort_keys=True)
    assert proposal["base_graph_json"] == canonical
    # A row with nothing to remove is not rewritten.
    clean = [r for r in before["workflow_versions"] if r["id"] == "v-clean"]
    assert [dict(r) for r in await db.fetchall(
        "SELECT * FROM workflow_versions WHERE id = 'v-clean'"
    )] == clean


async def test_every_changed_row_loads_under_the_new_models(
    migrated: tuple[Database, dict[str, Any]],
) -> None:
    db, _ = migrated
    global_cfg = await resolve_project_config(db, None)
    assert global_cfg.agent_defaults.model == "claude-code/claude-opus-5-5"  # the built-in
    assert global_cfg.ui.model_choices == []
    for pid in ("p-old", "p-inherited", "p-clean", "p-empty"):
        project = await repo.get_project(db, pid)
        assert project is not None
        cfg = await resolve_project_config(db, project)
        for agent in ("developer", "reviewer", "tester", "planner"):
            resolve_agent(cfg, agent)
    inherited = await resolve_project_config(db, await repo.get_project(db, "p-inherited"))
    assert inherited.agent_defaults.model == "claude-code/claude-opus-5-5"
    for name in (GLOBAL_DEFAULTS_PRESET, "acme", "default-balanced"):
        payload = await _payload(db, name)
        assert payload is not None
        cfg = load_project_config(payload)
        resolve_agent(cfg, "planner")
    workflow = await _payload(db, "fast_track")
    assert workflow is not None
    WorkflowGraph.model_validate(workflow)
    for row in await db.fetchall("SELECT graph_after_json FROM workflow_versions"):
        WorkflowGraph.model_validate(json.loads(row["graph_after_json"]))
    for row in await db.fetchall(
        "SELECT proposed_graph_json, base_graph_json FROM workflow_proposals"
    ):
        WorkflowGraph.model_validate(json.loads(row["proposed_graph_json"]))
        WorkflowGraph.model_validate(json.loads(row["base_graph_json"]))


async def test_history_is_untouched(migrated: tuple[Database, dict[str, Any]]) -> None:
    db, before = migrated
    after = await _rows(db)
    for table in ("tasks", "events", "usage", "verdicts", "interaction_logs"):
        assert after[table] == before[table], table


async def test_a_second_run_changes_nothing(
    migrated: tuple[Database, dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    db, _ = migrated
    once = await _rows(db)
    (step,) = [m for m in MIGRATIONS if m.version == 15]
    assert step.run is not None
    caplog.clear()

    async with db.transaction() as tx:
        await step.run(tx)

    assert await _rows(db) == once
    messages = [r.getMessage() for r in caplog.records if r.name == "conclave.db.migrations"]
    assert messages == [
        "cleaned stored configs for the Claude Code engine: 0 row(s) changed"
    ]


async def test_each_changed_row_is_logged_with_the_keys_removed_and_no_other_values(
    migrated: tuple[Database, dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    # The fixture migrated the database, so its records are the setup phase's.
    setup = caplog.get_records("setup")
    records = [r for r in setup if r.name == "conclave.db.migrations"]
    assert all(r.levelno == logging.INFO for r in records)
    messages = [r.getMessage() for r in records]
    by_row = {m.split(": removed ")[0]: m for m in messages if ": removed " in m}
    assert set(by_row) == {
        "project p-old",
        "project p-inherited",
        f"config preset {GLOBAL_DEFAULTS_PRESET}",
        "config preset acme",
        "store workflow fast_track",
        "workflow version v-old of project p-old",
        "workflow proposal w-old of project p-old",
    }
    old = by_row["project p-old"]
    for key in (
        f"agent_defaults.model ({_FOREIGN!r})",
        "agent_defaults.cli_agent",
        "agent_defaults.thinking",
        "agent_defaults.pure",
        "agent_overrides.reviewer.model ('google/gemini-2.5-pro')",
        "agent_overrides.reviewer (left empty)",
        "agent_overrides.tester.thinking",
        "agent_overrides.developer.cli_agent",
        "execution.worker_sandbox",
        "execution (left empty)",
        f"ui.model_choices[] ({_FOREIGN!r})",
        "workflow.nodes[developer].cli_agent",
        "workflow.nodes[developer].thinking",
        f"workflow.nodes[developer].model ({_FOREIGN!r})",
        "workflow.nodes[merge].pure",
    ):
        assert key in old, (key, old)
    assert "deleted config preset gemini-flash-lite-swarm" in messages
    # Model strings are the only values named: no cli_agent value, flag or sandbox mode.
    logged = "\n".join(messages)
    for value in ("build", "required", "True", "False", "'auto'"):
        assert value not in logged, value


def test_the_old_graph_fixture_holds_what_the_old_models_dumped() -> None:
    graph = _old_graph()
    first, merge = graph["nodes"][0], _merge_node(graph)
    assert first["id"] == "developer"
    assert {"cli_agent", "thinking"} <= first.keys() and "pure" in merge
    # Unmigrated, it does not load: the reason every stored graph must be cleaned.
    with pytest.raises(ValueError):
        WorkflowGraph.model_validate(copy.deepcopy(graph))
