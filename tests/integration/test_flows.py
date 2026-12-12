"""Several flows per project: main (the config's workflow) and named flows, one the default,
each task running the flow it names."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest_asyncio
from fake_provider import FakeProvider
from httpx import ASGITransport

from conclave.bootstrap import seed_global_defaults
from conclave.config import ConclaveConfig
from conclave.db import Database, Project, TaskState
from conclave.db import repositories as repo
from conclave.engine.gitio import run_git
from conclave.engine.graph_executor import resolve_workflow
from conclave.flows import FlowError, with_flow
from conclave.mcp.server import handle_mcp_message
from conclave.runtime import Daemon
from conclave.web import create_app

HAIKU = "claude-code/claude-haiku-5-5"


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


async def _git(path: Path, *args: str) -> None:
    rc, out = await run_git(path, *args)
    assert rc == 0, out


async def _project(db: Database, tmp_path: Path) -> Project:
    path = tmp_path / "repo"
    path.mkdir()
    await _git(path, "init", "-b", "main")
    await _git(path, "config", "user.email", "dev@example.com")
    await _git(path, "config", "user.name", "Dev")
    (path / "README.md").write_text("# demo\n")
    await _git(path, "add", "-A")
    await _git(path, "commit", "-m", "initial")
    return await repo.create_project(
        db, name="p", path=str(path), default_branch="main",
        config={"execution": {"baseline_test_command": "true"}},
    )


def _haiku_developer() -> dict[str, Any]:
    graph = resolve_workflow(ConclaveConfig()).model_dump(mode="json")
    for node in graph["nodes"]:
        if node["kind"] == "developer":
            node["model"] = HAIKU
    return graph


async def test_a_project_lists_main_and_adds_named_flows(
    client: httpx.AsyncClient, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    base = f"/api/projects/{project.id}"
    listed = (await client.get(f"{base}/flows")).json()
    assert listed["default"] == "main" and [f["name"] for f in listed["flows"]] == ["main"]

    copy = await client.post(f"{base}/flows", json={"name": "copy", "description": "same"})
    assert copy.status_code == 201
    main_graph = (await client.get(f"{base}/flows/main")).json()["graph"]
    assert (await client.get(f"{base}/flows/copy")).json()["graph"] == main_graph
    light = await client.post(f"{base}/flows", json={"name": "light", "graph": _haiku_developer()})
    assert light.status_code == 201

    names = [f["name"] for f in (await client.get(f"{base}/flows")).json()["flows"]]
    assert names == ["main", "copy", "light"]
    for refused, status in (
        ({"name": "main"}, 409),
        ({"name": "copy"}, 409),
        ({"name": "Bad Name"}, 422),
        ({"name": "x", "copy_from": "nope"}, 404),
        ({"name": "x", "graph": {"nodes": "not a list"}}, 422),
    ):
        answer = await client.post(f"{base}/flows", json=refused)
        assert answer.status_code == status, (refused, answer.text)
    bad_model = _haiku_developer()
    bad_model["nodes"][1]["model"] = "gpt-unknown"
    answer = await client.post(f"{base}/flows", json={"name": "x", "graph": bad_model})
    assert answer.status_code == 422 and "model" in answer.text

    changed = await client.put(f"{base}/flows/copy", json={"description": "renamed"})
    assert changed.json()["description"] == "renamed" and changed.json()["graph"] == main_graph
    assert (await client.put(f"{base}/flows/main", json={})).status_code == 409
    assert (await client.put(f"{base}/flows/nope", json={})).status_code == 404
    assert (await client.get("/api/projects/nope/flows")).status_code == 404


async def test_the_default_and_a_running_flow_cannot_be_deleted(
    client: httpx.AsyncClient, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    base = f"/api/projects/{project.id}"
    await client.post(f"{base}/flows", json={"name": "light", "graph": _haiku_developer()})
    assert (await client.put(f"{base}/default-flow", json={"name": "light"})).status_code == 200
    assert (await client.get(f"{base}/flows")).json()["default"] == "light"
    held = await client.delete(f"{base}/flows/light")
    assert held.status_code == 409 and "default" in held.json()["detail"]
    assert (await client.put(f"{base}/default-flow", json={"name": "nope"})).status_code == 404
    assert (await client.put(f"{base}/default-flow", json={"name": "main"})).status_code == 200

    made = await client.post(
        f"{base}/tasks", json={"request": "do it", "flow": "light"}
    )
    assert made.status_code == 200 and made.json()["flow"] == "light"
    held = await client.delete(f"{base}/flows/light")
    assert held.status_code == 409 and "unfinished" in held.json()["detail"]
    await repo.set_task_state(db, made.json()["id"], TaskState.cancelled)
    assert (await client.delete(f"{base}/flows/light")).status_code == 200
    assert (await client.delete(f"{base}/flows/main")).status_code == 409
    unknown = await client.post(f"{base}/tasks", json={"request": "x", "flow": "light"})
    assert unknown.status_code == 404


async def test_a_task_runs_the_flow_it_names_else_the_default(
    daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    await repo.save_flow(db, project.id, "light", description="", graph=_haiku_developer())

    async def developer_model(flow: str | None) -> tuple[Any, Any]:
        task = await repo.create_task(
            db, project_id=project.id, request="Add a line to README.md",
            state=TaskState.approved, flow=flow,
        )
        claimed = await repo.claim_next_approved(db, project.id)
        assert claimed is not None and claimed.id == task.id
        await daemon.orchestrator.process_task(claimed)
        events = await repo.list_events(db, task_id=task.id, limit=500)
        started = next(e for e in events if e.type == "task.started")
        dispatched = [
            e.payload for e in events
            if e.type == "agent.dispatched" and e.agent == "developer"
        ]
        return started.payload["flow"], dispatched[0]["model"]

    assert await developer_model("light") == ("light", HAIKU)
    flow, model = await developer_model(None)
    assert flow == "main" and model != HAIKU
    await repo.set_default_flow(db, project.id, "light")
    assert await developer_model(None) == ("light", HAIKU)
    assert (await developer_model("main"))[1] != HAIKU


async def test_a_deleted_flow_fails_its_task_before_any_dispatch(
    daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    await repo.save_flow(db, project.id, "gone", description="", graph=_haiku_developer())
    task = await repo.create_task(
        db, project_id=project.id, request="x", state=TaskState.approved, flow="gone"
    )
    await repo.delete_flow(db, project.id, "gone")
    project = await repo.get_project(db, project.id)
    assert project is not None
    try:
        await with_flow(db, project, ConclaveConfig(), "gone")
    except FlowError as exc:
        assert exc.status == 404
    else:  # pragma: no cover
        raise AssertionError("a missing flow must be refused")
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await daemon.orchestrator.process_task(claimed) is False
    ended = await repo.get_task(db, task.id)
    assert ended is not None and ended.state == TaskState.failed
    events = await repo.list_events(db, task_id=task.id, limit=200)
    assert not [e for e in events if e.type == "agent.dispatched"]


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


async def test_a_pilot_manages_flows_and_picks_one_per_task(
    daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    ok, saved = await _mcp(
        daemon, "conclave_save_flow",
        {"project_id": project.id, "name": "light", "graph": _haiku_developer()},
    )
    assert ok and saved["name"] == "light"
    ok, saved = await _mcp(
        daemon, "conclave_save_flow",
        {"project_id": project.id, "name": "light", "description": "docs only"},
    )
    assert ok and saved["description"] == "docs only"
    ok, listed = await _mcp(
        daemon, "conclave_list_flows", {"project_id": project.id, "include_graphs": True}
    )
    assert ok and [f["name"] for f in listed["flows"]] == ["main", "light"]
    assert listed["flows"][1]["graph"]["nodes"]
    target = {"project_id": project.id, "name": "light"}
    ok, _ = await _mcp(daemon, "conclave_set_default_flow", target)
    assert ok
    ok, err = await _mcp(daemon, "conclave_delete_flow", target)
    assert not ok and "default" in err
    ok, task = await _mcp(
        daemon, "conclave_create_task",
        {"project_id": project.id, "request": "x", "flow": "main", "auto_approve": False},
    )
    assert ok and task["flow"] == "main"
    ok, err = await _mcp(
        daemon, "conclave_create_task", {"project_id": project.id, "request": "x", "flow": "nope"}
    )
    assert not ok and "nope" in err
    ok, err = await _mcp(daemon, "conclave_list_flows", {"project_id": "nope"})
    assert not ok
