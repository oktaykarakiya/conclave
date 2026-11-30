"""A task whose engine exits before it reads the task fails at once, saying why and where.

The real dispatch path (the engine router and the Claude Code provider) runs a fake ``claude``
that prints one line to stderr and exits 1, as a wrong binary or a refused flag does. The task
fails with reason ``engine_not_started`` and the CLI's line in its summary, not "unhandled
exception processing task"; the stage that dispatched it (the planner) is marked failed, not
skipped; no other agent is dispatched and nothing is retried. Deterministic: a fake CLI script,
no real ``claude``.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport

from conclave.db import Database
from conclave.db import repositories as repo
from conclave.engine.gitio import run_git
from conclave.providers import EngineRouter
from conclave.runtime import Daemon
from conclave.web import create_app

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell script")

_EXITS_AT_ONCE = """#!/bin/sh
echo "$0" >> "$(dirname "$0")/runs.log"
echo "error: unknown option '--settings'" >&2
exit 1
"""


@pytest_asyncio.fixture
async def cli(tmp_path: Path) -> Path:
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir()
    script.write_text(_EXITS_AT_ONCE, encoding="utf-8")
    script.chmod(0o755)
    return script


@pytest_asyncio.fixture
async def daemon(db: Database, tmp_path: Path, cli: Path) -> AsyncIterator[Daemon]:
    instance = Daemon(
        db, tmp_path / "home", EngineRouter(claude_bin=str(cli)), workers_enabled=False
    )
    try:
        yield instance
    finally:
        await instance.shutdown()


@pytest_asyncio.fixture
async def client(daemon: Daemon) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(daemon, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_the_task_fails_at_the_planner_with_the_engines_reason(
    client: httpx.AsyncClient, daemon: Daemon, db: Database, tmp_path: Path, cli: Path
) -> None:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    for args in (
        ("init", "-b", "main"),
        ("config", "user.email", "test@example.com"),
        ("config", "user.name", "Test"),
    ):
        assert (await run_git(repo_path, *args))[0] == 0
    (repo_path / "README.md").write_text("# demo\n", encoding="utf-8")
    assert (await run_git(repo_path, "add", "-A"))[0] == 0
    assert (await run_git(repo_path, "commit", "-m", "init"))[0] == 0
    resp = await client.post(
        "/api/projects",
        json={"name": "demo", "path": str(repo_path), "baseline_test_command": "true"},
    )
    assert resp.status_code == 200, resp.text
    pid = resp.json()["id"]
    resp = await client.post(
        f"/api/projects/{pid}/tasks", json={"request": "rename add to plus", "auto_approve": True}
    )
    assert resp.status_code == 200, resp.text
    claimed = await repo.claim_next_approved(db, pid)
    assert claimed is not None

    assert await daemon.orchestrator.process_task(claimed) is False

    task = (await client.get(f"/api/tasks/{claimed.id}")).json()
    assert task["state"] == "failed"
    summary = task["result_summary"]
    assert summary.startswith(
        "Claude Code exited with code 1 before reading the task: error: unknown option "
        "'--settings'. Check that `claude --version` works and that Claude Code is logged in; "
        "CONCLAVE_CLAUDE_BIN chooses the binary"
    )
    assert str(cli) in summary
    assert "unhandled exception" not in summary

    events = (await client.get(f"/api/tasks/{claimed.id}/events")).json()
    (failed,) = [e for e in events if e["type"] == "task.failed"]
    assert failed["payload"] == {"reason": "engine_not_started", "stage": "planner"}
    planner_done = [
        e["payload"]
        for e in events
        if e["type"] == "node.completed" and e["payload"].get("node_id") == "planner"
    ]
    assert planner_done and planner_done[-1]["status"] == "failed"
    dispatched = [e["agent"] for e in events if e["type"] == "agent.dispatched"]
    assert dispatched == ["planner"]  # failed at once: no retry, no developer

    checkpoints = (await client.get(f"/api/tasks/{claimed.id}/checkpoints")).json()
    planner = [c for c in checkpoints if c["node_id"] == "planner"]
    assert planner and {c["status"] for c in planner} == {"failed"}
    assert planner[0]["artifact"]["error"] == summary
    assert not [c for c in checkpoints if c["status"] in ("running", "skipped")]

    # The fake CLI ran once: the provider's own retries are for dropped connections only.
    assert (cli.parent / "runs.log").read_text(encoding="utf-8").count("\n") == 1


async def test_an_opencode_model_the_registry_lacks_fails_the_task_at_once(
    client: httpx.AsyncClient, daemon: Daemon, db: Database, tmp_path: Path, cli: Path
) -> None:
    """No engine is started for a model whose provider is not in the registry: the task fails
    with ``engine_not_started`` naming where to add it, and nothing reaches Claude Code."""
    from conclave.config import save_global_config

    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    for args in (
        ("init", "-b", "main"),
        ("config", "user.email", "test@example.com"),
        ("config", "user.name", "Test"),
    ):
        assert (await run_git(repo_path, *args))[0] == 0
    (repo_path / "README.md").write_text("# demo\n", encoding="utf-8")
    assert (await run_git(repo_path, "add", "-A"))[0] == 0
    assert (await run_git(repo_path, "commit", "-m", "init"))[0] == 0
    await save_global_config(db, {"agent_defaults": {"model": "opencode/nope/some-model"}})
    resp = await client.post(
        "/api/projects",
        json={"name": "demo", "path": str(repo_path), "baseline_test_command": "true"},
    )
    pid = resp.json()["id"]
    resp = await client.post(
        f"/api/projects/{pid}/tasks", json={"request": "rename add to plus", "auto_approve": True}
    )
    claimed = await repo.claim_next_approved(db, pid)
    assert claimed is not None

    assert await daemon.orchestrator.process_task(claimed) is False

    task = (await client.get(f"/api/tasks/{claimed.id}")).json()
    assert task["state"] == "failed"
    assert task["result_summary"].startswith(
        "opencode/nope/some-model: the model provider 'nope' is not in the registry; add it in "
        "Settings → Model providers"
    )
    events = (await client.get(f"/api/tasks/{claimed.id}/events")).json()
    (failed,) = [e for e in events if e["type"] == "task.failed"]
    assert failed["payload"] == {"reason": "engine_not_started", "stage": "planner"}
    assert not (cli.parent / "runs.log").exists()
