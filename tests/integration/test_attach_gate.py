"""Attaching a project with its green gate: test command, setup command, or none on purpose.

``POST /api/projects`` and ``conclave_attach_project`` take the same optional
``baseline_test_command``, ``setup_command`` and ``allow_no_test_command``, validate them the same
way (a bad value is a 422 / ``isError`` and nothing is attached) and store them as the project's
``execution`` settings through the config writers, so only what differs from what it inherits is
stored. A project attached with a test command runs its first task instead of failing it with
``no_test_command``; attaching with the dialog's default preset leaves auto-merge off.
Deterministic: the FakeProvider, no LLM, temporary git repositories.
"""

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

from conclave.bootstrap import seed_global_defaults
from conclave.config import ATTACH_COMMAND_MAX_CHARS
from conclave.db import Database, TaskState
from conclave.db import repositories as repo
from conclave.engine.gitio import run_git
from conclave.runtime import Daemon
from conclave.web import create_app


@pytest_asyncio.fixture
async def daemon(db: Database, tmp_path: Path) -> AsyncIterator[Daemon]:
    await seed_global_defaults(db)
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


async def _repo(path: Path) -> str:
    path.mkdir(parents=True)
    for args in (
        ("init", "-b", "main"),
        ("config", "user.email", "test@example.com"),
        ("config", "user.name", "Test"),
    ):
        assert (await run_git(path, *args))[0] == 0
    (path / "README.md").write_text("# gate\n", encoding="utf-8")
    assert (await run_git(path, "add", "-A"))[0] == 0
    assert (await run_git(path, "commit", "-m", "init"))[0] == 0
    return str(path)


async def _mcp(client: httpx.AsyncClient, arguments: dict[str, Any]) -> tuple[bool, str]:
    resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "conclave_attach_project", "arguments": arguments},
        },
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    return bool(result["isError"]), str(result["content"][0]["text"])


async def _layers(client: httpx.AsyncClient, pid: str) -> dict[str, Any]:
    resp = await client.get(f"/api/projects/{pid}/config", params={"layers": True})
    assert resp.status_code == 200, resp.text
    layers: dict[str, Any] = resp.json()
    return layers


async def test_rest_and_mcp_store_the_same_gate_settings(
    client: httpx.AsyncClient, tmp_path: Path
) -> None:
    gate = {
        "baseline_test_command": "  pytest -q  ",
        "setup_command": "uv sync",
        "allow_no_test_command": False,
    }
    resp = await client.post(
        "/api/projects",
        json={"name": "rest", "path": await _repo(tmp_path / "rest"), **gate},
    )
    assert resp.status_code == 200, resp.text
    rest_layers = await _layers(client, resp.json()["id"])

    is_error, text = await _mcp(
        client, {"name": "mcp", "path": await _repo(tmp_path / "mcp"), **gate}
    )
    assert is_error is False, text
    mcp_layers = await _layers(client, json.loads(text)["id"])

    # Stored stripped, and only what differs from what the project inherits (allow is the
    # built-in false already, so it is not stored).
    expected = {"baseline_test_command": "pytest -q", "setup_command": "uv sync"}
    assert rest_layers["project"] == {"execution": expected}
    assert mcp_layers["project"] == rest_layers["project"]
    effective = rest_layers["effective"]["execution"]
    assert {k: effective[k] for k in gate} == {**expected, "allow_no_test_command": False}


@pytest.mark.parametrize(
    ("gate", "stored"),
    [
        pytest.param({"allow_no_test_command": True}, {"allow_no_test_command": True}, id="none"),
        pytest.param({"baseline_test_command": "   ", "setup_command": ""}, None, id="blank"),
        pytest.param({}, None, id="omitted"),
    ],
)
async def test_running_without_tests_is_a_choice_and_blank_commands_are_not_stored(
    client: httpx.AsyncClient, tmp_path: Path, gate: dict[str, Any], stored: Any
) -> None:
    resp = await client.post(
        "/api/projects", json={"name": "p", "path": await _repo(tmp_path / "p"), **gate}
    )
    assert resp.status_code == 200, resp.text
    project = (await _layers(client, resp.json()["id"]))["project"]
    assert project.get("execution") == stored


@pytest.mark.parametrize(
    ("bad", "says"),
    [
        ({"baseline_test_command": 5}, "baseline_test_command"),
        ({"setup_command": ["uv", "sync"]}, "setup_command"),
        ({"allow_no_test_command": "yes"}, "allow_no_test_command"),
        ({"baseline_test_command": "x" * (ATTACH_COMMAND_MAX_CHARS + 1)}, "at most"),
    ],
)
async def test_a_bad_gate_value_attaches_nothing_on_either_surface(
    client: httpx.AsyncClient, tmp_path: Path, bad: dict[str, Any], says: str
) -> None:
    path = await _repo(tmp_path / "p")
    resp = await client.post("/api/projects", json={"name": "p", "path": path, **bad})
    assert resp.status_code == 422, resp.text
    assert says in resp.text
    is_error, text = await _mcp(client, {"name": "p", "path": path, **bad})
    assert is_error is True
    assert says.split("_")[0] in text
    assert (await client.get("/api/projects")).json() == []


async def test_the_first_task_runs_when_attached_with_a_test_command(
    client: httpx.AsyncClient, daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    """The dialog's default preset and a test command: the first task runs its gate and ends
    done on its branch, waiting to be merged (auto-merge off), instead of no_test_command."""
    resp = await client.post(
        "/api/projects",
        json={
            "name": "first",
            "path": await _repo(tmp_path / "first"),
            "config_preset": "default-balanced",
            "workflow_template": "standard",
            "baseline_test_command": "echo ok",
        },
    )
    assert resp.status_code == 200, resp.text
    pid = resp.json()["id"]
    assert (await _layers(client, pid))["effective"]["execution"]["auto_merge"] is False

    resp = await client.post(
        f"/api/projects/{pid}/tasks", json={"request": "add a feature file", "auto_approve": True}
    )
    assert resp.status_code == 200, resp.text
    claimed = await repo.claim_next_approved(db, pid)
    assert claimed is not None
    await daemon.orchestrator.process_task(claimed)

    task = (await client.get(f"/api/tasks/{claimed.id}")).json()
    assert task["state"] == TaskState.done
    assert "no test command" not in (task["result_summary"] or "")
    assert task["merged"] is False
