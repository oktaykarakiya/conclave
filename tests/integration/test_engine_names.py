"""Every model names its engine: a model that names none is refused wherever it is saved.

A model string is ``claude-code/<model>`` or ``opencode/<provider>/<model>`` (a provider of the
registry). A REST write of any other answers 422 and an MCP call ``isError``, each naming the
accepted forms, and nothing is stored: agent defaults and overrides (the agent studio saves
overrides through the project config), ``ui.model_choices``, workflow nodes and Store items.
Deterministic: the FakeProvider, no CLI.
"""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fake_provider import FakeProvider
from httpx import ASGITransport

from conclave.config import (
    ArgMode,
    create_project_with_config,
    load_global_overrides,
    resolve_agent,
    resolve_project_config,
    workflow_templates,
)
from conclave.db import Database, Project, StoreItemKind
from conclave.db import repositories as repo
from conclave.mcp.server import handle_mcp_message
from conclave.providers import QuotaExhausted, ResolvedProfile, quota_key
from conclave.runtime import Daemon
from conclave.web import create_app

_FOREIGN = "deepseek/deepseek-flash"
_FORM = "claude-code/<model>"


@pytest_asyncio.fixture
async def daemon(db: Database, tmp_path: Path) -> AsyncIterator[Daemon]:
    instance = Daemon(db, tmp_path / "home", FakeProvider(), workers_enabled=False)
    try:
        yield instance
    finally:
        await instance.shutdown()


@pytest_asyncio.fixture
async def client(daemon: Daemon) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(daemon, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _project(db: Database, tmp_path: Path) -> Project:
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    return await create_project_with_config(
        db, name="p", path=str(tmp_path / "repo"), default_branch="main", patch={}
    )


async def _mcp(daemon: Daemon, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    response = await handle_mcp_message(
        daemon,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response is not None
    result = response["result"]
    return bool(result["isError"]), str(result["content"][0]["text"])


def _graph(model: str) -> dict[str, Any]:
    graph = workflow_templates()["fast_track"].model_dump(mode="json")
    graph["nodes"][0]["model"] = model
    return graph


_BAD_CONFIGS = {
    "agent_defaults": {"agent_defaults": {"model": _FOREIGN}},
    "agent_overrides": {"agent_overrides": {"reviewer": {"model": _FOREIGN}}},
    "model_choices": {"ui": {"model_choices": ["claude-code/opus", _FOREIGN]}},
    "workflow_node": {"workflow": _graph(_FOREIGN)},
}


@pytest.mark.parametrize("config", list(_BAD_CONFIGS.values()), ids=list(_BAD_CONFIGS))
async def test_rest_refuses_a_project_model_that_names_no_engine(
    client: httpx.AsyncClient, db: Database, tmp_path: Path, config: dict[str, Any]
) -> None:
    project = await _project(db, tmp_path)

    resp = await client.patch(f"/api/projects/{project.id}/config", json={"config": config})

    assert resp.status_code == 422, resp.text
    assert _FORM in resp.text and _FOREIGN in resp.text
    stored = await repo.get_project(db, project.id)
    assert stored is not None and stored.config == {}


@pytest.mark.parametrize("config", list(_BAD_CONFIGS.values()), ids=list(_BAD_CONFIGS))
async def test_rest_refuses_a_global_model_that_names_no_engine(
    client: httpx.AsyncClient, db: Database, config: dict[str, Any]
) -> None:
    resp = await client.patch("/api/config/global", json={"config": config})

    assert resp.status_code == 422, resp.text
    assert _FORM in resp.text
    assert await load_global_overrides(db) == {}


async def test_rest_refuses_a_workflow_node_model_that_names_no_engine(
    client: httpx.AsyncClient, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)

    resp = await client.put(
        f"/api/projects/{project.id}/workflow", json={"workflow": _graph(_FOREIGN)}
    )

    assert resp.status_code == 422, resp.text
    assert _FORM in resp.text
    stored = await repo.get_project(db, project.id)
    assert stored is not None and stored.config == {}
    # A node without a model inherits, and a claude-code model is taken.
    ok = await client.put(
        f"/api/projects/{project.id}/workflow", json={"workflow": _graph("claude-code/haiku")}
    )
    assert ok.status_code == 200, ok.text


# Store items whose model names no engine: a config preset is checked as a config write is (its
# agent overrides included), since installed it becomes a project's layer and published as
# global-defaults it is the global layer itself.
_BAD_STORE_ITEMS: dict[str, tuple[str, dict[str, Any]]] = {
    "preset-agent-model": ("config_preset", {"agent_defaults": {"model": _FOREIGN}}),
    "preset-override-model": (
        "config_preset",
        {"agent_overrides": {"reviewer": {"model": _FOREIGN}}},
    ),
    "preset-model-choices": ("config_preset", {"ui": {"model_choices": [_FOREIGN]}}),
    "preset-workflow-node": ("config_preset", {"workflow": _graph(_FOREIGN)}),
    "workflow-node": ("workflow", _graph(_FOREIGN)),
}
_STORE_PUBLISH_TOOLS = ("conclave_store_publish", "conclave_store_upsert_item")


@pytest.mark.parametrize(
    ("kind", "payload"), list(_BAD_STORE_ITEMS.values()), ids=list(_BAD_STORE_ITEMS)
)
@pytest.mark.parametrize("name", ["acme", "global-defaults"])
async def test_rest_refuses_a_store_item_whose_model_names_no_engine(
    client: httpx.AsyncClient, db: Database, kind: str, payload: dict[str, Any], name: str
) -> None:
    for method in ("POST", "PUT"):
        resp = await client.request(
            method, "/api/store", json={"kind": kind, "name": name, "payload": payload}
        )

        assert resp.status_code == 422, (method, resp.text)
        assert _FORM in resp.text and _FOREIGN in resp.text
    assert await repo.get_store_item_by_name(db, StoreItemKind(kind), name) is None
    assert await load_global_overrides(db) == {}


@pytest.mark.parametrize(
    ("kind", "payload"), list(_BAD_STORE_ITEMS.values()), ids=list(_BAD_STORE_ITEMS)
)
@pytest.mark.parametrize("name", ["acme", "global-defaults"])
async def test_mcp_refuses_a_store_item_whose_model_names_no_engine(
    daemon: Daemon, db: Database, kind: str, payload: dict[str, Any], name: str
) -> None:
    for tool in _STORE_PUBLISH_TOOLS:
        is_error, text = await _mcp(
            daemon, tool, {"kind": kind, "name": name, "payload": payload}
        )

        assert is_error, (tool, text)
        assert _FORM in text and _FOREIGN in text, (tool, text)
    assert await repo.get_store_item_by_name(db, StoreItemKind(kind), name) is None
    assert await load_global_overrides(db) == {}


async def test_a_store_preset_with_a_retired_agent_setting_is_refused(
    client: httpx.AsyncClient, daemon: Daemon, db: Database
) -> None:
    payload = {"agent_overrides": {"reviewer": {"cli_agent": "build"}}}

    resp = await client.post(
        "/api/store", json={"kind": "config_preset", "name": "acme", "payload": payload}
    )
    assert resp.status_code == 422, resp.text
    assert "agent_overrides.reviewer.cli_agent" in resp.text
    for tool in _STORE_PUBLISH_TOOLS:
        is_error, text = await _mcp(
            daemon, tool, {"kind": "config_preset", "name": "acme", "payload": payload}
        )
        assert is_error and "agent_overrides.reviewer.cli_agent" in text, (tool, text)
    assert await repo.get_store_item_by_name(db, StoreItemKind.config_preset, "acme") is None


async def test_a_store_preset_naming_claude_code_models_is_stored_and_resolves(
    client: httpx.AsyncClient, daemon: Daemon, db: Database
) -> None:
    payload = {
        "agent_defaults": {"model": "claude-code/claude-sonnet-5-5"},
        "agent_overrides": {"reviewer": {"model": "claude-code/haiku"}},
    }

    resp = await client.put(
        "/api/store",
        json={"kind": "config_preset", "name": "global-defaults", "payload": payload},
    )
    assert resp.status_code == 200, resp.text
    is_error, text = await _mcp(
        daemon,
        "conclave_store_upsert_item",
        {"kind": "config_preset", "name": "acme", "payload": payload},
    )
    assert not is_error, text

    # Published as global-defaults, it is the global layer: every agent of it resolves.
    assert await load_global_overrides(db) == payload
    config = await resolve_project_config(db, None)
    assert resolve_agent(config, "reviewer").model == "claude-code/haiku"
    assert resolve_agent(config, "developer").model == "claude-code/claude-sonnet-5-5"
    stored = await repo.get_store_item_by_name(db, StoreItemKind.config_preset, "acme")
    assert stored is not None and stored.payload == payload


async def test_mcp_refuses_a_model_that_names_no_engine(
    daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    calls: list[tuple[str, dict[str, Any]]] = [
        ("conclave_configure_agent", {"project_id": project.id, "model": _FOREIGN}),
        (
            "conclave_configure_agent",
            {"project_id": project.id, "agent": "reviewer", "model": _FOREIGN},
        ),
        ("conclave_configure_agent", {"model": _FOREIGN}),  # the global defaults
        (
            "conclave_patch_config",
            {"project_id": project.id, "config": {"ui": {"model_choices": [_FOREIGN]}}},
        ),
        ("conclave_patch_config", {"config": {"agent_defaults": {"model": _FOREIGN}}}),
        (
            "conclave_workflow_upsert_node",
            {"project_id": project.id, "id": "security", "kind": "reviewer", "model": _FOREIGN},
        ),
    ]
    for name, arguments in calls:
        is_error, text = await _mcp(daemon, name, arguments)
        assert is_error, (name, arguments, text)
        assert _FORM in text, (name, text)

    stored = await repo.get_project(db, project.id)
    assert stored is not None and stored.config == {}
    assert await load_global_overrides(db) == {}
    assert await repo.list_workflow_versions(db, project.id) == []


async def test_mcp_accepts_claude_code_models_and_the_cli_aliases(
    daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    for model in ("claude-code/claude-sonnet-5-5", "claude-code/haiku", "claude-code/default"):
        is_error, text = await _mcp(
            daemon,
            "conclave_configure_agent",
            {"project_id": project.id, "agent": "reviewer", "model": model},
        )
        assert not is_error, text
        assert json.loads(text)["agent_overrides"]["reviewer"]["model"] == model
    is_error, text = await _mcp(
        daemon,
        "conclave_workflow_upsert_node",
        {
            "project_id": project.id,
            "id": "security",
            "kind": "reviewer",
            "model": "claude-code/opus",
        },
    )
    assert not is_error, text
    workflow = (await resolve_project_config(db, await repo.get_project(db, project.id))).workflow
    assert workflow is not None
    assert {n.id: n.model for n in workflow.nodes}["security"] == "claude-code/opus"


async def test_mcp_accepts_opencode_models_of_any_provider_name(
    daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    """The form is checked when saved; whether the registry has the provider is checked when
    the agent is dispatched (a provider can be added after the settings name it)."""
    project = await _project(db, tmp_path)
    for model in ("opencode/qwen/qwen3.8-27b", "opencode/vllm/Qwen/Qwen3-32B"):
        is_error, text = await _mcp(
            daemon,
            "conclave_configure_agent",
            {"project_id": project.id, "agent": "reviewer", "model": model},
        )
        assert not is_error, text
        assert json.loads(text)["agent_overrides"]["reviewer"]["model"] == model
    for bad in ("opencode/qwen", "opencode/Qwen/m", "opencode//m"):
        is_error, text = await _mcp(
            daemon,
            "conclave_configure_agent",
            {"project_id": project.id, "agent": "reviewer", "model": bad},
        )
        assert is_error and "opencode" in text, (bad, text)


async def test_the_engines_and_models_endpoints_name_both_engines(
    client: httpx.AsyncClient, daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONCLAVE_CLAUDE_BIN", sys.executable)  # "installed" on this host

    models = (await client.get("/api/models")).json()
    assert models["engines"] == {
        "claude_code_prefix": "claude-code/",
        "opencode_prefix": "opencode/",
        "available": {"claude": True, "opencode": False},
    }
    assert models["default_model"] == "claude-code/claude-opus-5-5"
    assert models["models"] == [
        "claude-code/claude-opus-5-5",
        "claude-code/claude-sonnet-5-5",
        "claude-code/claude-haiku-5-5",
    ]
    assert "cli_agents" not in models
    is_error, text = await _mcp(daemon, "conclave_list_models", {})
    assert not is_error and json.loads(text) == models

    assert (await client.get("/api/engines/quota")).json() == {"gates": []}
    profile = ResolvedProfile(
        name="claude-code", arg_mode=ArgMode.flag, model="claude-code/claude-opus-5-5"
    )
    engine, key = quota_key(profile)
    daemon.quota_gate.close(key, engine, QuotaExhausted(kind="billing"), retry_minutes=5)
    gates = (await client.get("/api/engines/quota")).json()["gates"]
    assert [(g["key"], g["engine"], g["closed"]) for g in gates] == [
        ("claude-code", "claude", True)
    ]
    # An opencode model's usage limit is its provider's: one gate per registry provider.
    opencode = ResolvedProfile(name="opencode", arg_mode=ArgMode.flag, model="opencode/q/m")
    assert quota_key(opencode) == ("opencode", "opencode/q")
    is_error, text = await _mcp(daemon, "conclave_get_engine_quota", {})
    assert not is_error and json.loads(text)["gates"] == gates

