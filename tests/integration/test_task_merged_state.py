"""A task's ``merged`` flag: whether its change reached the target branch.

There is no column for it. A task is merged when it has a ``task.merged`` event, or a
``task.done`` event whose payload says ``"merged": true``; a done task's result summary as a merge
writes it stands in once event retention pruned those events. REST (one task, a list, a swarm)
and the MCP task tools answer the same, and a list reads the events in one query, not one per
task. Deterministic: the FakeProvider, no LLM, a temporary git repository.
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

from conclave.db import Database, TaskState
from conclave.db import repositories as repo
from conclave.engine.gitio import run_git
from conclave.engine.worktree import WorktreeManager
from conclave.events import EventType
from conclave.runtime import Daemon
from conclave.web import create_app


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


async def _git(cwd: Path, *args: str) -> str:
    code, out = await run_git(cwd, *args)
    assert code == 0, (args, out)
    return out.strip()


async def _project(client: httpx.AsyncClient, tmp_path: Path) -> tuple[Path, str]:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    await _git(repo_path, "init", "-b", "main")
    await _git(repo_path, "config", "user.email", "test@example.com")
    await _git(repo_path, "config", "user.name", "Test")
    (repo_path / "app.txt").write_text("base\n", encoding="utf-8")
    await _git(repo_path, "add", "-A")
    await _git(repo_path, "commit", "-m", "init")
    resp = await client.post("/api/projects", json={"name": "merged", "path": str(repo_path)})
    assert resp.status_code == 200, resp.text
    return repo_path, resp.json()["id"]


async def _new_task(client: httpx.AsyncClient, pid: str, title: str) -> str:
    resp = await client.post(
        f"/api/projects/{pid}/tasks", json={"request": title, "title": title, "auto_approve": False}
    )
    assert resp.status_code == 200, resp.text
    tid: str = resp.json()["id"]
    return tid


async def _tool(client: httpx.AsyncClient, name: str, arguments: dict[str, Any]) -> Any:
    resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


async def _merged_by_id(client: httpx.AsyncClient, pid: str) -> dict[str, bool]:
    """``{task id: merged}`` from REST's list, after checking MCP's list says the same."""
    resp = await client.get(f"/api/projects/{pid}/tasks")
    assert resp.status_code == 200, resp.text
    rest = resp.json()
    assert await _tool(client, "conclave_list_tasks", {"project_id": pid}) == rest
    return {t["id"]: t["merged"] for t in rest}


async def _merged_one(client: httpx.AsyncClient, tid: str) -> bool:
    """One task's ``merged`` from REST, after checking MCP's conclave_get_task says the same."""
    resp = await client.get(f"/api/tasks/{tid}")
    assert resp.status_code == 200, resp.text
    rest = resp.json()
    assert (await _tool(client, "conclave_get_task", {"task_id": tid}))["task"] == rest
    merged: bool = rest["merged"]
    return merged


async def test_a_done_task_is_unmerged_until_the_operator_merges_it(
    client: httpx.AsyncClient, db: Database, tmp_path: Path
) -> None:
    repo_path, pid = await _project(client, tmp_path)
    tid = await _new_task(client, pid, "change")
    wm = WorktreeManager(repo_path, tmp_path / "home" / "projects" / pid / "worktrees")
    worktree = await wm.create(tid, "main", f"conclave/{tid}")
    (worktree / "task.txt").write_text("task change\n", encoding="utf-8")
    await _git(worktree, "add", "-A")
    await _git(worktree, "commit", "-m", "task work")
    await wm.cleanup(tid)  # the branch stays, as a green task's does with auto_merge off
    await repo.finalize_task(
        db, tid, state=TaskState.done, result_summary="completed in 1 attempt(s); merged=False"
    )
    await db.execute(
        "INSERT INTO events(project_id, task_id, type, payload_json, ts) "
        "VALUES (?, ?, 'task.done', ?, '2026-11-23T00:00:00+00:00')",
        (pid, tid, json.dumps({"attempts": 1, "merged": False})),
    )

    assert await _merged_one(client, tid) is False
    assert await _merged_by_id(client, pid) == {tid: False}

    resp = await client.post(f"/api/tasks/{tid}/merge")
    assert resp.status_code == 200, resp.text

    assert await _merged_one(client, tid) is True
    assert await _merged_by_id(client, pid) == {tid: True}


async def test_merge_events_decide_and_a_merge_summary_outlives_pruned_events(
    client: httpx.AsyncClient, daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    _, pid = await _project(client, tmp_path)
    auto = await _new_task(client, pid, "auto-merged")  # task.done says merged
    by_hand = await _new_task(client, pid, "merged by hand")  # task.merged
    waiting = await _new_task(client, pid, "waits on its branch")  # task.done, not merged
    pruned = await _new_task(client, pid, "events pruned")  # only its summary is left
    pruned_by_hand = await _new_task(client, pid, "operator merge, events pruned")
    queued = await _new_task(client, pid, "still queued")
    for tid, summary in (
        (auto, "completed in 2 attempt(s); merged=True"),
        (by_hand, "completed in 1 attempt(s); merged=False"),
        (waiting, "completed in 1 attempt(s); merged=False; not auto-merged: review it"),
        (pruned, "completed in 3 attempt(s); merged=True"),
        (pruned_by_hand, "merged into main by operator"),
    ):
        await repo.finalize_task(db, tid, state=TaskState.done, result_summary=summary)
    await daemon.bus.emit(
        type=EventType.task_done, project_id=pid, task_id=auto, payload={"merged": True}
    )
    await daemon.bus.emit(
        type=EventType.task_done, project_id=pid, task_id=by_hand, payload={"merged": False}
    )
    await daemon.bus.emit(
        type=EventType.task_merged, project_id=pid, task_id=by_hand, payload={"target": "main"}
    )
    await daemon.bus.emit(
        type=EventType.task_done, project_id=pid, task_id=waiting, payload={"merged": False}
    )

    assert await _merged_by_id(client, pid) == {
        auto: True,
        by_hand: True,
        waiting: False,
        pruned: True,
        pruned_by_hand: True,
        queued: False,
    }
    for tid, merged in ((auto, True), (by_hand, True), (waiting, False), (queued, False)):
        assert await _merged_one(client, tid) is merged

    # A swarm's status lists its tasks with the same flag.
    swarm = await client.post(
        f"/api/projects/{pid}/swarms",
        json={"units": [{"request": "one"}, {"request": "two"}], "auto_approve": False},
    )
    assert swarm.status_code == 200, swarm.text
    sid = swarm.json()["swarm_id"]
    status = await client.get(f"/api/projects/{pid}/swarms/{sid}")
    assert status.status_code == 200, status.text
    assert [t["merged"] for t in status.json()["tasks"]] == [False, False]
    mcp = await _tool(client, "conclave_get_swarm_status", {"project_id": pid, "swarm_id": sid})
    assert mcp["tasks"] == status.json()["tasks"]


async def test_a_list_reads_the_merge_state_in_one_query(
    client: httpx.AsyncClient, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, pid = await _project(client, tmp_path)
    for idx in range(12):
        tid = await _new_task(client, pid, f"task {idx}")
        await repo.finalize_task(db, tid, state=TaskState.done, result_summary="done")
    event_reads: list[str] = []
    fetchall = db.fetchall

    async def counting(sql: str, params: Any = ()) -> Any:
        if "FROM events" in sql:
            event_reads.append(sql)
        return await fetchall(sql, params)

    monkeypatch.setattr(db, "fetchall", counting)
    resp = await client.get(f"/api/projects/{pid}/tasks", params={"limit": 500})
    assert resp.status_code == 200, resp.text
    assert len(resp.json()) == 12
    assert len(event_reads) == 1


async def _done_on_branch(
    db: Database, wm: WorktreeManager, client: httpx.AsyncClient, pid: str, title: str
) -> str:
    """A done, unmerged task whose branch ``conclave/<id>`` adds one commit to main."""
    tid = await _new_task(client, pid, title)
    worktree = await wm.create(tid, "main", f"conclave/{tid}")
    (worktree / f"{title}.txt").write_text(f"{title}\n", encoding="utf-8")
    await _git(worktree, "add", "-A")
    await _git(worktree, "commit", "-m", title)
    await wm.cleanup(tid)
    await repo.finalize_task(
        db, tid, state=TaskState.done, result_summary="completed in 1 attempt(s); merged=False"
    )
    await db.execute("UPDATE tasks SET branch = ? WHERE id = ?", (f"conclave/{tid}", tid))
    return tid


async def test_ready_to_merge_needs_a_branch_with_a_change_the_target_lacks(
    client: httpx.AsyncClient, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_path, pid = await _project(client, tmp_path)
    wm = WorktreeManager(repo_path, tmp_path / "home" / "projects" / pid / "worktrees")
    waiting = await _done_on_branch(db, wm, client, pid, "waiting")
    by_git = await _done_on_branch(db, wm, client, pid, "merged-in-git")
    deleted = await _done_on_branch(db, wm, client, pid, "branch-deleted")
    via_conclave = await _done_on_branch(db, wm, client, pid, "merged-by-conclave")
    queued = await _new_task(client, pid, "queued")
    # Merged by hand in git (the branch is kept), and a branch deleted outside Conclave.
    await _git(repo_path, "merge", "--no-ff", "-m", "by hand", f"conclave/{by_git}")
    await _git(repo_path, "branch", "-D", f"conclave/{deleted}")
    resp = await client.post(f"/api/tasks/{via_conclave}/merge")
    assert resp.status_code == 200, resp.text

    git_calls: list[tuple[str, ...]] = []
    from conclave.engine import task_merge

    real_run_git = task_merge.run_git

    async def counting(cwd: Path, *args: str, **kw: Any) -> Any:
        git_calls.append(args)
        return await real_run_git(cwd, *args, **kw)

    monkeypatch.setattr(task_merge, "run_git", counting)
    resp = await client.get(f"/api/projects/{pid}/tasks")
    assert resp.status_code == 200, resp.text
    rest = {t["id"]: (t["merged"], t["ready_to_merge"]) for t in resp.json()}
    assert rest == {
        waiting: (False, True),
        by_git: (False, False),
        deleted: (False, False),
        via_conclave: (True, False),
        queued: (False, False),
    }
    # One git call for the whole list.
    assert [c[0] for c in git_calls] == ["for-each-ref"]
    # MCP answers the same, for the list and for one task.
    mcp = await _tool(client, "conclave_list_tasks", {"project_id": pid})
    assert {t["id"]: (t["merged"], t["ready_to_merge"]) for t in mcp} == rest
    for tid, (merged, ready) in rest.items():
        one = (await client.get(f"/api/tasks/{tid}")).json()
        assert (one["merged"], one["ready_to_merge"]) == (merged, ready)
        task = (await _tool(client, "conclave_get_task", {"task_id": tid}))["task"]
        assert (task["merged"], task["ready_to_merge"]) == (merged, ready)


async def test_ready_to_merge_falls_back_to_the_branch_when_git_cannot_tell(
    client: httpx.AsyncClient, db: Database, tmp_path: Path
) -> None:
    repo_path, pid = await _project(client, tmp_path)
    wm = WorktreeManager(repo_path, tmp_path / "home" / "projects" / pid / "worktrees")
    tid = await _done_on_branch(db, wm, client, pid, "no-target")
    # The target branch is gone (renamed), so git cannot compare: a branch counts as ready.
    await _git(repo_path, "branch", "-m", "main", "trunk")
    one = (await client.get(f"/api/tasks/{tid}")).json()
    assert (one["merged"], one["ready_to_merge"]) == (False, True)


async def test_unknown_task_or_project_is_404_and_tool_error(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/tasks/nope")).status_code == 404
    assert (await client.get("/api/projects/nope/tasks")).status_code == 404
    resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "conclave_get_task", "arguments": {"task_id": "nope"}},
        },
    )
    assert resp.json()["result"]["isError"] is True
