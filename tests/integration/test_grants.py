"""Agent grants: the credential and MCP server registries (REST), what one dispatch is granted,
and what reaches each engine and the worker sandbox."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fake_provider import FakeProvider
from httpx import ASGITransport
from pydantic import ValidationError

from conclave.config import (
    ConclaveConfig,
    resolve_agent,
    resolve_project_config,
    save_global_config,
)
from conclave.config.models import AgentGrants, AgentSettings
from conclave.db import Database, ProviderModel
from conclave.db import repositories as repo
from conclave.engine.dispatch_profile import DispatchProfileError, resolve_dispatch_profile
from conclave.grants import GrantError, resolve_grants
from conclave.mcp.server import handle_mcp_message
from conclave.providers.opencode_cli import dispatch_env
from conclave.providers.profiles import ArgMode, ResolvedProfile, build_invocation
from conclave.providers.sandbox import SandboxSpec, build_command
from conclave.runtime import Daemon
from conclave.web import create_app

SECRET = "ghp_" + "x" * 36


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


# --- the grants in an agent's settings ----------------------------------------------------


def test_an_agent_starts_with_nothing() -> None:
    assert AgentSettings().grants == AgentGrants()


@pytest.mark.parametrize(
    "grants",
    [
        {"folders": [{"path": "~/.ssh"}]},
        {"folders": [{"path": "/"}]},
        {"folders": [{"path": "relative/dir"}]},
        {"credentials": ["Has Space"]},
        {"mcp_servers": ["-leading-dash"]},
        {"network": "anything"},
        {"credentials": [f"c{i}" for i in range(21)]},
    ],
)
def test_a_grant_that_would_leak_or_is_malformed_is_refused(grants: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        AgentGrants.model_validate(grants)


# --- the registries over REST ---------------------------------------------------------------


async def test_a_credentials_value_goes_in_and_never_comes_out(
    client: httpx.AsyncClient,
) -> None:
    made = await client.post(
        "/api/credentials",
        json={"name": "github", "env_var": "GITHUB_TOKEN", "value": SECRET, "description": "ci"},
    )
    assert made.status_code == 201 and made.json()["has_value"] is True
    listed = await client.get("/api/credentials")
    kept = await client.put("/api/credentials/github", json={"env_var": "GH_TOKEN"})
    assert kept.status_code == 200 and kept.json()["has_value"] is True
    for answer in (made, listed, kept):
        assert SECRET not in answer.text
    # A refused value is not echoed either (422 names the field, never the value).
    bad = await client.post(
        "/api/credentials", json={"name": "x", "env_var": "PATH", "value": SECRET}
    )
    assert bad.status_code == 422 and SECRET not in bad.text
    assert (await client.put("/api/credentials/nope", json={"env_var": "A"})).status_code == 404
    dup = await client.post(
        "/api/credentials", json={"name": "github", "env_var": "A", "value": "v"}
    )
    assert dup.status_code == 409


@pytest.mark.parametrize(
    "env_var", ["PATH", "HOME", "LD_PRELOAD", "CONCLAVE_X", "OPENCODE_CONFIG", "lower", "1ABC"]
)
async def test_a_reserved_or_malformed_variable_is_refused(
    client: httpx.AsyncClient, env_var: str
) -> None:
    answer = await client.post(
        "/api/credentials", json={"name": "c", "env_var": env_var, "value": "v"}
    )
    assert answer.status_code == 422


async def test_an_mcp_server_names_only_its_own_credentials(client: httpx.AsyncClient) -> None:
    await client.post(
        "/api/credentials", json={"name": "github", "env_var": "GITHUB_TOKEN", "value": SECRET}
    )
    remote = {
        "name": "gh",
        "kind": "remote",
        "url": "https://mcp.example.invalid/mcp",
        "headers": {"Authorization": "Bearer {env:GITHUB_TOKEN}"},
        "credentials": ["github"],
    }
    assert (await client.post("/api/mcp-servers", json=remote)).status_code == 201
    stray = {**remote, "name": "gh2", "credentials": []}
    refused = await client.post("/api/mcp-servers", json=stray)
    assert refused.status_code == 422 and "GITHUB_TOKEN" in refused.text
    unknown = {**remote, "name": "gh3", "credentials": ["nope"]}
    assert (await client.post("/api/mcp-servers", json=unknown)).status_code == 422
    local_with_url = {"name": "l", "kind": "local", "command": ["x"], "url": "https://a"}
    assert (await client.post("/api/mcp-servers", json=local_with_url)).status_code == 422
    no_command = {"name": "l", "kind": "local"}
    assert (await client.post("/api/mcp-servers", json=no_command)).status_code == 422
    # The credential an MCP server lists cannot be deleted from under it.
    held = await client.delete("/api/credentials/github")
    assert held.status_code == 409 and "MCP server gh" in held.json()["detail"]


async def test_a_granted_credential_or_server_cannot_be_deleted(
    client: httpx.AsyncClient, db: Database
) -> None:
    await client.post(
        "/api/credentials", json={"name": "npm", "env_var": "NPM_TOKEN", "value": "v"}
    )
    await client.post(
        "/api/mcp-servers", json={"name": "fs", "kind": "local", "command": ["mcp-fs"]}
    )
    await save_global_config(
        db,
        {
            "agent_overrides": {
                "developer": {"grants": {"credentials": ["npm"], "mcp_servers": ["fs"]}}
            }
        },
    )
    for path in ("/api/credentials/npm", "/api/mcp-servers/fs"):
        answer = await client.delete(path)
        assert answer.status_code == 409 and "global settings" in answer.json()["detail"]
    await save_global_config(
        db,
        {"agent_overrides": {"developer": {"grants": {"credentials": [], "mcp_servers": []}}}},
    )
    assert (await client.delete("/api/mcp-servers/fs")).status_code == 200
    assert (await client.delete("/api/credentials/npm")).status_code == 200
    assert (await client.delete("/api/credentials/npm")).status_code == 404


# --- what one dispatch is granted -----------------------------------------------------------


async def _registry(db: Database) -> None:
    await repo.save_credential(
        db, name="github", env_var="GITHUB_TOKEN", description="", value=SECRET
    )
    await repo.save_credential(db, name="npm", env_var="NPM_TOKEN", description="", value="npm-v")
    await repo.save_mcp_server(
        db, name="gh", description="", kind="remote", command=[], url="https://m.invalid/mcp",
        environment={}, headers={"Authorization": "Bearer {env:GITHUB_TOKEN}"},
        credentials=["github"],
    )
    await repo.save_mcp_server(
        db, name="fs", description="", kind="local", command=["mcp-fs", "--root", "."], url="",
        environment={"LOG": "quiet"}, headers={}, credentials=[],
    )


async def test_nothing_granted_gives_nothing(db: Database) -> None:
    granted = await resolve_grants(db, AgentGrants())
    assert not granted.env and not granted.mcp and not granted.folders and granted.network is None


async def test_grants_resolve_to_env_servers_folders_and_network(
    db: Database, tmp_path: Path
) -> None:
    await _registry(db)
    shared = tmp_path / "shared"
    shared.mkdir()
    granted = await resolve_grants(
        db,
        AgentGrants(
            credentials=["npm"],
            mcp_servers=["gh", "fs"],
            folders=[{"path": str(shared), "writable": True}],  # type: ignore[list-item]
            network="host",
        ),
    )
    # The server's own credential comes along with it.
    assert dict(granted.env) == {"NPM_TOKEN": "npm-v", "GITHUB_TOKEN": SECRET}
    assert granted.mcp["gh"] == {
        "type": "remote",
        "url": "https://m.invalid/mcp",
        "oauth": False,
        "codemode": False,
        "headers": {"Authorization": "Bearer {env:GITHUB_TOKEN}"},
    }
    assert granted.mcp["fs"] == {
        "type": "local",
        "command": ["mcp-fs", "--root", "."],
        "codemode": False,
        "environment": {"LOG": "quiet"},
    }
    assert granted.folders == ((str(shared), True),) and granted.network == "host"


@pytest.mark.parametrize(
    "grants",
    [
        {"credentials": ["missing"]},
        {"mcp_servers": ["missing"]},
        {"folders": [{"path": "/nonexistent/conclave-grant"}]},
    ],
)
async def test_a_grant_that_cannot_be_honoured_stops_the_dispatch(
    db: Database, tmp_path: Path, grants: dict[str, object]
) -> None:
    await _registry(db)
    with pytest.raises(GrantError):
        await resolve_grants(db, AgentGrants.model_validate(grants))
    with pytest.raises(DispatchProfileError):
        await resolve_dispatch_profile(
            db, ConclaveConfig(), project_id="p1", model="claude-code/claude-opus-5-5",
            effort=None, cwd=None, home=tmp_path / "home",
            grants=AgentGrants.model_validate(grants),
        )


async def test_a_credential_without_its_value_stops_the_dispatch(db: Database) -> None:
    await repo.save_credential(db, name="empty", env_var="EMPTY_TOKEN", description="")
    with pytest.raises(GrantError, match="empty"):
        await resolve_grants(db, AgentGrants(credentials=["empty"]))


async def test_an_opencode_worker_gets_its_grants_and_nothing_else(
    db: Database, tmp_path: Path
) -> None:
    await _registry(db)
    await repo.save_model_provider(
        db, name="deepseek", label="DeepSeek", base_url="https://api.deepseek.invalid/v1",
        models=[ProviderModel(id="deepseek-flash", context_window=1_048_576)], api_key="sk-k",
    )
    shared = tmp_path / "shared"
    shared.mkdir()
    home = tmp_path / "home"
    granted = await resolve_dispatch_profile(
        db, ConclaveConfig(), project_id="p1", model="opencode/deepseek/deepseek-flash",
        effort=None, cwd=None, home=home,
        grants=AgentGrants.model_validate(
            {"mcp_servers": ["gh"], "folders": [{"path": str(shared)}], "network": "host"}
        ),
    )
    target = granted.opencode
    assert target is not None
    env = dispatch_env(target, {})
    assert env["GITHUB_TOKEN"] == SECRET and "NPM_TOKEN" not in env
    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert set(config["mcp"]) == {"gh"} and SECRET not in env["OPENCODE_CONFIG_CONTENT"]
    assert target.sandbox.network == "host"
    command = build_command(target.sandbox, tmp_path, ["true"], writable=False)
    at = command.index(str(shared))
    assert command[at - 1] == "--ro-bind" and command[at + 1] == str(shared)

    plain = await resolve_dispatch_profile(
        db, ConclaveConfig(), project_id="p1", model="opencode/deepseek/deepseek-flash",
        effort=None, cwd=None, home=home,
    )
    assert plain.opencode is not None
    plain_env = dispatch_env(plain.opencode, {})
    assert "GITHUB_TOKEN" not in plain_env
    assert "mcp" not in json.loads(plain_env["OPENCODE_CONFIG_CONTENT"])
    assert plain.opencode.sandbox.network == "isolated"
    plain_command = build_command(plain.opencode.sandbox, tmp_path, ["true"], writable=False)
    assert str(shared) not in plain_command


def test_a_writable_folder_is_bound_writable(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    spec = SandboxSpec(root=tmp_path / "sb", granted_folders=((str(shared), True),))
    command = build_command(spec, tmp_path, ["true"], writable=False)
    at = command.index(str(shared))
    assert command[at - 1] == "--bind"


async def test_a_claude_code_worker_gets_its_credentials(db: Database, tmp_path: Path) -> None:
    await _registry(db)
    profile = await resolve_dispatch_profile(
        db, ConclaveConfig(), project_id="p1", model="claude-code/claude-opus-5-5",
        effort=None, cwd=None, home=tmp_path / "home",
        grants=AgentGrants(credentials=["npm"]),
    )
    assert build_invocation(profile).env["NPM_TOKEN"] == "npm-v"
    bare = ResolvedProfile(name="claude-code", arg_mode=ArgMode.flag)
    assert "NPM_TOKEN" not in build_invocation(bare).env


# --- the pilot's view (MCP) ---------------------------------------------------------------


async def _mcp(daemon: Daemon, name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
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
    text = result["content"][0]["text"]
    if result.get("isError"):
        return False, text
    return True, json.loads(text)


async def test_a_pilot_lists_the_registries_without_values(db: Database, daemon: Daemon) -> None:
    await _registry(db)
    ok, got = await _mcp(daemon, "conclave_list_grant_registries", {})
    assert ok and SECRET not in json.dumps(got)
    assert {c["name"]: c["has_value"] for c in got["credentials"]} == {"github": True, "npm": True}
    assert {s["name"] for s in got["mcp_servers"]} == {"gh", "fs"}


async def test_a_pilot_grants_an_agent_and_a_key_folder_is_refused(
    db: Database, daemon: Daemon, tmp_path: Path
) -> None:
    project = await repo.create_project(
        db, name="p", path=str(tmp_path), default_branch="main"
    )
    ok, _ = await _mcp(
        daemon,
        "conclave_configure_agent",
        {"project_id": project.id, "agent": "developer", "grants": {"credentials": ["npm"]}},
    )
    assert ok
    effective = await resolve_project_config(db, await repo.get_project(db, project.id))
    assert resolve_agent(effective, "developer").grants.credentials == ["npm"]
    assert resolve_agent(effective, "reviewer").grants == AgentGrants()
    ok, err = await _mcp(
        daemon,
        "conclave_configure_agent",
        {
            "project_id": project.id,
            "agent": "developer",
            "grants": {"folders": [{"path": "~/.ssh"}]},
        },
    )
    assert not ok and ".ssh" in err
