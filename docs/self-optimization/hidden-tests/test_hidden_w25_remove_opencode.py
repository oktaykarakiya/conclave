"""Hidden acceptance tests for W25: the opencode engine is removed, Claude Code is the default.

Run against a snapshot of the task's branch (the pilot loop in this folder's README), with
``PYTHONPATH=<snap>/src:<snap>/tests/integration``. They use public behaviour only:

- the migration runner: a data step whose version is listed in ``pending_data_migrations`` runs
  again on the next start, so the test plants opencode-era configs in a migrated database, lists
  migration 15 as pending and reconnects;
- the REST API and the MCP endpoint of an in-process daemon;
- the effective config;
- the source tree (no opencode left in the code, the SPA or the launcher).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fake_provider import FakeProvider
from httpx import ASGITransport

import conclave
from conclave.bootstrap import seed_global_defaults
from conclave.config import workflow_templates
from conclave.config.resolver import resolve_project_config
from conclave.db import Database
from conclave.db import repositories as repo
from conclave.engine.gitio import run_git
from conclave.runtime import Daemon
from conclave.web import create_app

_SNAP = Path(conclave.__file__).resolve().parents[2]
_DEFAULT = "claude-code/claude-opus-5-5"
_REMOVED_KEYS = {"cli_agent", "thinking", "pure", "worker_sandbox"}
_FLASH = "deepseek/deepseek-flash"

# --- migration 15 ----------------------------------------------------------------------------

_OLD_PROJECT: dict[str, Any] = {
    "agent_defaults": {
        "model": "deepseek/deepseek-flash",
        "cli_agent": "build",
        "thinking": True,
        "pure": True,
    },
    "agent_overrides": {
        "planner": {"model": _DEFAULT, "thinking": True},
        "reviewer": {"model": "google/gemini-2.5-pro"},
        "tester": {"cli_agent": "plan"},
    },
    "execution": {"worker_sandbox": "required", "baseline_test_command": "echo ok"},
    "ui": {"model_choices": ["deepseek/deepseek-chat", "claude-code/claude-sonnet-5-5"]},
}

_OLD_GLOBAL: dict[str, Any] = {
    "agent_defaults": {"model": "deepseek/deepseek-flash", "pure": False},
    "agent_overrides": {"security": {"model": _DEFAULT}},
    "execution": {"worker_sandbox": "auto"},
}


def _old_graph(model: str) -> dict[str, Any]:
    """The standard workflow as an opencode-era graph: every node carries ``cli_agent`` and
    ``thinking`` (as every graph on the live daemon does), the first node an opencode model."""
    graph: dict[str, Any] = workflow_templates()["standard"].model_dump(mode="json")
    for node in graph["nodes"]:
        node["cli_agent"] = "build"
        node["thinking"] = True
    graph["nodes"][0]["model"] = model
    graph["nodes"][1]["model"] = _DEFAULT
    return graph


def _graph(model: str) -> str:
    return json.dumps(_old_graph(model))


_NODE_IDS = [node.id for node in workflow_templates()["standard"].nodes]


def _walk(value: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield f"{path}.{key}" if path else str(key), item
            yield from _walk(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield f"{path}[{index}]", item
            yield from _walk(item, f"{path}[{index}]")


def _assert_clean(document: Any, where: str) -> None:
    """No opencode-only key, and every model a Claude Code one, anywhere in *document*."""
    for path, value in _walk(document):
        last = path.rsplit(".", 1)[-1]
        assert last not in _REMOVED_KEYS, f"{where}: {path} is still stored"
        if last == "model" and value is not None:
            assert str(value).startswith("claude-code/"), f"{where}: {path} = {value}"
        if path.endswith("model_choices") and isinstance(value, list):
            assert all(str(v).startswith("claude-code/") for v in value), f"{where}: {value}"


async def _stored(db: Database) -> dict[str, Any]:
    project = await db.fetchval("SELECT config_json FROM projects WHERE id = 'w25p'")
    preset = await db.fetchval("SELECT payload_json FROM store_items WHERE id = 'w25-global'")
    version = await db.fetchone(
        "SELECT graph_after_json, graph_before_json FROM workflow_versions WHERE id = 'w25v'"
    )
    proposal = await db.fetchone(
        "SELECT proposed_graph_json, base_graph_json FROM workflow_proposals WHERE id = 'w25w'"
    )
    swarm = await db.fetchval("SELECT COUNT(*) FROM store_items WHERE id = 'w25-swarm'")
    return {
        "project": json.loads(project),
        "preset": json.loads(preset),
        "version": [json.loads(version[0]), json.loads(version[1])],
        "proposal": [json.loads(proposal[0]), json.loads(proposal[1])],
        "swarm": swarm,
    }


async def _replay_migration_15(path: Path, db: Database) -> Database:
    await db.execute("INSERT OR IGNORE INTO pending_data_migrations(version) VALUES (15)")
    await db.close()
    again = Database(path)
    await again.connect()
    return again


async def test_migration_15_cleans_every_stored_opencode_setting(tmp_path: Path) -> None:
    path = tmp_path / "conclave.db"
    db = Database(path)
    await db.connect()
    try:
        assert await db.fetchval("SELECT MAX(version) FROM schema_version") >= 15
        now = "2026-11-23T00:00:00+00:00"
        await db.execute(
            "INSERT INTO projects(id, name, path, default_branch, mode, config_json, created_at)"
            " VALUES ('w25p', 'w25', ?, 'main', 'task_queue', ?, ?)",
            (str(tmp_path), json.dumps({**_OLD_PROJECT, "workflow": _old_graph(_FLASH)}), now),
        )
        await db.execute(
            "DELETE FROM store_items WHERE kind = 'config_preset' AND name = 'global-defaults'"
        )
        for item_id, name, payload, built_in in (
            ("w25-global", "global-defaults", _OLD_GLOBAL, 0),
            (
                "w25-swarm",
                "gemini-flash-lite-swarm",
                {"agent_defaults": {"model": "google/gemini-2.5-flash-lite"}},
                1,
            ),
        ):
            await db.execute(
                "INSERT INTO store_items(id, kind, name, payload_json, built_in, created_at,"
                " updated_at) VALUES (?, 'config_preset', ?, ?, ?, ?, ?)",
                (item_id, name, json.dumps(payload), built_in, now, now),
            )
        await db.execute(
            "INSERT INTO workflow_versions(id, project_id, created_at, source, graph_after_json,"
            " graph_before_json) VALUES ('w25v', 'w25p', ?, 'operator', ?, ?)",
            (now, _graph("deepseek/deepseek-flash"), _graph("google/gemini-2.5-pro")),
        )
        await db.execute(
            "INSERT INTO workflow_proposals(id, project_id, created_at, proposed_graph_json,"
            " base_graph_json) VALUES ('w25w', 'w25p', ?, ?, ?)",
            (now, _graph("deepseek/deepseek-reasoner"), _graph("anthropic/claude-sonnet-4-5")),
        )

        db = await _replay_migration_15(path, db)
        stored = await _stored(db)

        for where in ("project", "preset"):
            _assert_clean(stored[where], where)
        for where in ("version", "proposal"):
            for graph in stored[where]:
                _assert_clean(graph, where)
                assert [n["id"] for n in graph["nodes"]] == _NODE_IDS
                assert graph["nodes"][0].get("model") is None
                assert graph["nodes"][1]["model"] == _DEFAULT
        assert stored["swarm"] == 0, "the seeded gemini-flash-lite-swarm preset is still there"
        project = stored["project"]
        assert [n["id"] for n in project["workflow"]["nodes"]] == _NODE_IDS
        assert project["workflow"]["nodes"][0].get("model") is None
        assert project["workflow"]["nodes"][1]["model"] == _DEFAULT
        assert project["agent_overrides"]["planner"] == {"model": _DEFAULT}
        assert not project["agent_overrides"].get("tester"), "an emptied override is kept"
        assert project["execution"]["baseline_test_command"] == "echo ok"
        assert project["ui"]["model_choices"] == ["claude-code/claude-sonnet-5-5"]
        assert stored["preset"]["agent_overrides"]["security"] == {"model": _DEFAULT}

        # Every cleaned row loads under the new models, and the default is Claude Code's.
        loaded = await repo.get_project(db, "w25p")
        effective = await resolve_project_config(db, loaded)
        assert effective.agent_defaults.model == _DEFAULT
        assert not hasattr(effective.execution, "worker_sandbox")
        assert (await resolve_project_config(db, None)).agent_defaults.model == _DEFAULT

        # Idempotent: a second run changes nothing.
        db = await _replay_migration_15(path, db)
        assert await _stored(db) == stored
    finally:
        await db.close()


# --- the API refuses a model that names no engine ----------------------------------------------


@pytest_asyncio.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    db = Database(tmp_path / "conclave.db")
    await db.connect()
    await seed_global_defaults(db)
    daemon = Daemon(db, tmp_path / "home", FakeProvider(), workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)
    try:
        async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        await daemon.shutdown()
        await db.close()


async def _project(client: httpx.AsyncClient, tmp_path: Path) -> str:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    await run_git(repo_path, "init", "-b", "main")
    await run_git(repo_path, "config", "user.email", "t@t")
    await run_git(repo_path, "config", "user.name", "T")
    (repo_path / "README.md").write_text("w25\n")
    await run_git(repo_path, "add", "-A")
    await run_git(repo_path, "commit", "-m", "init")
    resp = await client.post(
        "/api/projects", json={"name": "w25", "path": str(repo_path), "default_branch": "main"}
    )
    assert resp.status_code in (200, 201), resp.text
    return str(resp.json()["id"])


_REFUSED = [
    {"agent_defaults": {"model": "deepseek/deepseek-flash"}},
    {"agent_overrides": {"reviewer": {"model": "google/gemini-2.5-pro"}}},
    {"agent_defaults": {"model": "opus"}},
    {"execution": {"worker_sandbox": "auto"}},
    {"agent_defaults": {"thinking": True}},
]


@pytest.mark.parametrize("patch", _REFUSED, ids=lambda p: json.dumps(p)[:60])
async def test_rest_refuses_a_non_claude_model_or_a_removed_setting(
    client: httpx.AsyncClient, tmp_path: Path, patch: dict[str, Any]
) -> None:
    project_id = await _project(client, tmp_path)
    before = (await client.get(f"/api/projects/{project_id}/config")).json()
    for url in (f"/api/projects/{project_id}/config", "/api/config/global"):
        resp = await client.patch(url, json={"config": patch})
        assert 400 <= resp.status_code < 500, (url, resp.status_code, resp.text)
    assert (await client.get(f"/api/projects/{project_id}/config")).json() == before


async def test_rest_accepts_a_claude_code_model(client: httpx.AsyncClient, tmp_path: Path) -> None:
    project_id = await _project(client, tmp_path)
    resp = await client.patch(
        f"/api/projects/{project_id}/config",
        json={"config": {"agent_defaults": {"model": "claude-code/claude-sonnet-5-5"}}},
    )
    assert resp.status_code == 200, resp.text
    config = (await client.get(f"/api/projects/{project_id}/config")).json()
    effective = config.get("effective", config)
    assert effective["agent_defaults"]["model"] == "claude-code/claude-sonnet-5-5"


async def test_mcp_refuses_a_non_claude_model(client: httpx.AsyncClient, tmp_path: Path) -> None:
    project_id = await _project(client, tmp_path)
    resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "conclave_patch_config",
                "arguments": {
                    "project_id": project_id,
                    "config": {"agent_defaults": {"model": "deepseek/deepseek-flash"}},
                },
            },
        },
    )
    body = resp.json()
    refused = "error" in body or bool(body.get("result", {}).get("isError"))
    assert refused, body
    config = (await client.get(f"/api/projects/{project_id}/config")).json()
    assert config.get("effective", config)["agent_defaults"]["model"] == _DEFAULT


async def test_the_default_and_the_offered_models_are_claude_codes(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Claude Code CLI on this host, so the catalog offers its built-in models.
    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\necho '2.9.0 (Claude Code)'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("CONCLAVE_CLAUDE_BIN", str(fake))
    project_id = await _project(client, tmp_path)

    catalog = (await client.get("/api/models", params={"project_id": project_id})).json()

    assert catalog["default_model"] == _DEFAULT
    names = [m if isinstance(m, str) else m.get("model") or m.get("id") for m in catalog["models"]]
    assert names and all(str(n).startswith("claude-code/") for n in names), names
    for model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"):
        assert f"claude-code/{model}" in names
    assert "opencode" not in json.dumps(catalog).lower()


# --- nothing of opencode is left -------------------------------------------------------------


def _source_files() -> Iterator[Path]:
    for root in (_SNAP / "src" / "conclave", _SNAP / "frontend" / "src"):
        for path in root.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                yield path
    yield _SNAP / "conclave"  # the launcher


def test_no_opencode_left_in_the_code_the_spa_or_the_launcher() -> None:
    """Only migration 15 (it cleans opencode-era configs) and the start-up clean-up (the code
    that deletes ``$CONCLAVE_HOME/opencode-homes``: a file naming that folder) may name it."""
    leftovers: list[str] = []
    for path in _source_files():
        if "migrations" in path.relative_to(_SNAP).parts:
            continue
        text = path.read_bytes().decode("utf-8", errors="replace")
        if "opencode-homes" in text:
            continue  # the start-up clean-up
        for number, line in enumerate(text.splitlines()):
            if "opencode" in line.lower():
                leftovers.append(f"{path.relative_to(_SNAP)}:{number + 1}: {line.strip()[:100]}")
    assert not leftovers, "\n".join(leftovers[:40])


def test_the_opencode_modules_are_gone() -> None:
    providers = _SNAP / "src" / "conclave" / "providers"
    assert not (providers / "opencode_cli.py").exists()
    assert not (providers / "sandbox.py").exists()
    assert (_SNAP / "src" / "conclave" / "procs.py").exists(), "procs.py must stay"
