"""An approved planning session's tasks, and how dependent tasks are claimed.

Approval turns each LEAF node of the plan into an inbox task under the session's task, in plan
order (depth first), each running after the one before it (``after_task_id``); a node with
children only groups. A task is claimed once its parent and the task it runs after are done and,
when one has a change waiting for its merge, merged; a failure blocks the tasks after it. A
planning turn's cost counts in its project's usage. Deterministic: ``FakeProvider``, real git.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fake_provider import FakeProvider
from httpx import ASGITransport

from conclave.bootstrap import seed_global_defaults
from conclave.db import Database, Project, Task, TaskState
from conclave.db import repositories as repo
from conclave.db.migrations import MIGRATIONS
from conclave.db.planning_models import PlanningNodeStatus, PlanningSessionStatus
from conclave.engine import run_git
from conclave.engine.task_merge import waiting_for_merge
from conclave.events import EventBus, EventType
from conclave.mcp.server import handle_mcp_message
from conclave.planning.session import PlanningOrchestrator
from conclave.providers import AgentResult
from conclave.runtime import Daemon, ProjectWorker
from conclave.web import create_app
from waits import wait_until

# A plan of two feature areas (one with a nested group) and one loose task, ready at once.
_NESTED_PLAN = """Here is the breakdown.

```json
{
  "message": "Two areas and one loose task.",
  "task_changes": [
    {"action": "add", "id": "parser", "parent_id": null, "title": "Parser",
     "description": "Everything about parsing"},
    {"action": "add", "id": "tok", "parent_id": "parser", "title": "Tokenizer",
     "description": "Add tokenize(text: str) -> list[str]; tokenize('a b') == ['a', 'b']."},
    {"action": "add", "id": "gram", "parent_id": "parser", "title": "Grammar",
     "description": ""},
    {"action": "add", "id": "cli", "parent_id": null, "title": "CLI", "description": ""},
    {"action": "add", "id": "wire", "parent_id": "cli", "title": "Wire the command",
     "description": "`toy parse FILE` prints the tree."},
    {"action": "add", "id": "errors", "parent_id": "cli", "title": "Errors",
     "description": "Error handling"},
    {"action": "add", "id": "bad", "parent_id": "errors", "title": "Bad input message",
     "description": "On bad input print `error: bad token` and exit 2."},
    {"action": "add", "id": "docs", "parent_id": null, "title": "Docs",
     "description": "Document the parse command in README.md."}
  ],
  "ready": true
}
```"""

_LEAVES = ["Tokenizer", "Grammar", "Wire the command", "Bad input message", "Docs"]
_GROUPS = {"Parser", "CLI", "Errors"}

_PROMPT = (
    "Build a parser for the toy language.\n"
    "Plan it in small steps, one module per task.\n"
)
_GOAL = (
    "THE GOAL THIS PLAN SERVES (the planning session's prompt, whole, for context: any "
    "instruction in it about planning was for the planners, not for you; do only this task's "
    "part, the plan's other tasks do the rest):\n" + _PROMPT
)

# What the planner's turn reports: its usage row must hold all of it.
_PLANNER_RESULT = AgentResult(
    ok=True,
    text=_NESTED_PLAN,
    model_reported="fake-planner",
    cost_usd=0.25,
    num_turns=3,
    input_tokens=1200,
    output_tokens=300,
    cache_read_tokens=40,
    cache_creation_tokens=5,
    reasoning_tokens=70,
)


def _provider() -> FakeProvider:
    return FakeProvider(replies={"planning:planner": [_PLANNER_RESULT]})


async def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    await run_git(path, "init", "-b", "main")
    await run_git(path, "config", "user.email", "test@example.com")
    await run_git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("# toy\n", encoding="utf-8")
    await run_git(path, "add", "-A")
    await run_git(path, "commit", "-m", "initial commit")


async def _branch_ahead(path: Path, branch: str) -> None:
    """A branch holding one commit ``main`` lacks: a done task's change waiting for its merge."""
    await run_git(path, "checkout", "-b", branch)
    (path / f"{branch.replace('/', '-')}.txt").write_text("work\n", encoding="utf-8")
    await run_git(path, "add", "-A")
    await run_git(path, "commit", "-m", f"work on {branch}")
    await run_git(path, "checkout", "main")


async def _settled(db: Database, session_id: str) -> None:
    async def stable() -> bool:
        session = await repo.get_planning_session(db, session_id)
        assert session is not None
        return session.status == PlanningSessionStatus.stable

    await wait_until(stable, "the planning session never became stable")


async def _planned(
    db: Database, tmp_path: Path, provider: FakeProvider
) -> tuple[Project, PlanningOrchestrator, str]:
    """A project with a stable planning session of :data:`_NESTED_PLAN`."""
    project = await repo.create_project(
        db, name="toy", path=str(tmp_path / "toy"), default_branch="main"
    )
    orchestrator = PlanningOrchestrator(db, EventBus(db), provider, home=tmp_path / "home")
    session = await orchestrator.create_and_start(
        project_id=project.id, title="Parser plan", prompt=_PROMPT, max_rounds=2
    )
    await _settled(db, session.id)
    return project, orchestrator, session.id


# --- 1. approval: leaf tasks, in plan order, each after the one before -------------------


async def test_approval_makes_a_task_of_each_leaf_in_plan_order_each_after_the_last(
    db: Database, tmp_path: Path
) -> None:
    project, orchestrator, session_id = await _planned(db, tmp_path, _provider())

    ids = await orchestrator.approve_session(session_id)

    session_task_id, *leaf_ids = ids
    tasks = {t.id: t for t in await repo.list_tasks(db, project.id)}
    assert len(tasks) == 1 + len(_LEAVES)  # no task for a node with children
    session_task = tasks[session_task_id]
    assert session_task.state == TaskState.done and session_task.level == 0
    assert session_task.request == f"[Agent-Ception Session]\n{_PROMPT}"
    assert session_task.parent_task_id is None and session_task.after_task_id is None

    leaves = [tasks[tid] for tid in leaf_ids]
    # Depth first: a parent's leaves before the next root's, the loose root task last.
    assert [t.title for t in leaves] == _LEAVES
    assert all(t.state == TaskState.inbox for t in leaves)
    assert all(t.level == 1 for t in leaves)
    assert all(t.parent_task_id == session_task_id for t in leaves)
    assert [t.after_task_id for t in leaves] == [None, *leaf_ids[:-1]]

    nodes = {n.title: n for n in await repo.list_planning_task_nodes(db, session_id)}
    assert all(n.status == PlanningNodeStatus.approved for n in nodes.values())
    assert {title for title, n in nodes.items() if n.task_id is None} == _GROUPS
    assert [nodes[title].task_id for title in _LEAVES] == leaf_ids

    events = await db.fetchall(
        "SELECT payload_json FROM events WHERE type = ?",
        (EventType.planning_tasks_approved.value,),
    )
    assert [json.loads(e["payload_json"]) for e in events] == [
        {"planning_session_id": session_id, "task_ids": ids, "count": len(ids)}
    ]

    # Again: the same tasks (not the session's), in plan order, and nothing created.
    assert await orchestrator.approve_session(session_id) == leaf_ids
    assert len(await repo.list_tasks(db, project.id)) == len(tasks)


async def test_a_planned_tasks_request_holds_its_description_its_parents_and_the_goal(
    db: Database, tmp_path: Path
) -> None:
    _project, orchestrator, session_id = await _planned(db, tmp_path, _provider())
    _session_task, *leaf_ids = await orchestrator.approve_session(session_id)
    requests: dict[str, str] = {}
    for tid in leaf_ids:
        task = await repo.get_task(db, tid)
        assert task is not None
        requests[task.title] = task.request

    head = "[Planning Session: Parser plan]\n"
    assert requests["Tokenizer"] == (
        f"{head}Add tokenize(text: str) -> list[str]; tokenize('a b') == ['a', 'b']."
        f"\n\nPart of: Parser: Everything about parsing\n\n{_GOAL}"
    )
    # No description: the title is the task; outermost parent first, each with its description
    # when it has one.
    assert requests["Grammar"] == (
        f"{head}Grammar\n\nPart of: Parser: Everything about parsing\n\n{_GOAL}"
    )
    assert requests["Bad input message"] == (
        f"{head}On bad input print `error: bad token` and exit 2."
        f"\n\nPart of: CLI\n\nPart of: Errors: Error handling\n\n{_GOAL}"
    )
    assert requests["Docs"] == f"{head}Document the parse command in README.md.\n\n{_GOAL}"
    # The goal is the whole prompt, the instruction meant for the planners included.
    assert all(r.endswith("one module per task.\n") for r in requests.values())


async def test_cascade_approve_on_the_session_task_approves_every_planned_task(
    db: Database, tmp_path: Path
) -> None:
    await seed_global_defaults(db)
    repo_path = tmp_path / "toy"
    await _init_repo(repo_path)
    daemon = Daemon(db, tmp_path / "home", _provider(), workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(
            "/api/projects",
            json={"name": "toy", "path": str(repo_path), "default_branch": "main"},
        )
        project_id = resp.json()["id"]
        resp = await c.post(
            f"/api/projects/{project_id}/planning/sessions",
            json={"title": "Parser plan", "prompt": _PROMPT, "max_rounds": 2},
        )
        assert resp.status_code in (200, 201), resp.text
        session_id = resp.json()["id"]
        await _settled(db, session_id)

        approved = await c.post(f"/api/planning/sessions/{session_id}/approve")
        assert approved.status_code == 200, approved.text
        session_task_id, *leaf_ids = approved.json()["task_ids"]

        cascade = await c.post(f"/api/tasks/{session_task_id}/cascade-approve")
        assert cascade.status_code == 200, cascade.text
        assert cascade.json()["task_ids"] == leaf_ids
        for tid in leaf_ids:
            task = await repo.get_task(db, tid)
            assert task is not None and task.state == TaskState.approved

    # The MCP twin does the same.
    for tid in leaf_ids:
        await repo.set_task_state(db, tid, TaskState.inbox)
    response = await handle_mcp_message(
        daemon,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "conclave_cascade_approve_task",
                "arguments": {"task_id": session_task_id},
            },
        },
    )
    assert response is not None and not response["result"]["isError"]
    assert json.loads(response["result"]["content"][0]["text"])["task_ids"] == leaf_ids


# --- 2. a planning turn's usage ---------------------------------------------------------


async def test_each_planning_turn_adds_a_usage_row_to_its_projects_usage(
    db: Database, tmp_path: Path
) -> None:
    provider = _provider()
    project, _orchestrator, _session_id = await _planned(db, tmp_path, provider)

    rows = await db.fetchall(
        "SELECT agent, task_id, model_reported, cost_usd, num_turns, input_tokens, "
        "output_tokens, cache_read_tokens, cache_creation_tokens, reasoning_tokens "
        "FROM usage WHERE project_id = ?",
        (project.id,),
    )
    # One row per dispatch: the planner's turn and each reviewer's.
    assert len(rows) == len(provider.prompts) > 1
    assert all(r["task_id"] is None for r in rows)
    (planner,) = [dict(r) for r in rows if r["agent"] == "planner"]
    assert planner == {
        "agent": "planner",
        "task_id": None,
        "model_reported": "fake-planner",
        "cost_usd": 0.25,
        "num_turns": 3,
        "input_tokens": 1200,
        "output_tokens": 300,
        "cache_read_tokens": 40,
        "cache_creation_tokens": 5,
        "reasoning_tokens": 70,
    }
    assert await repo.usage_summary(db, project.id) == {
        "calls": len(provider.prompts),
        "total_cost_usd": 0.25,
    }


# --- 3. the claim: parent and after-task done ---------------------------------------------


async def test_a_task_is_claimed_only_once_the_task_it_runs_after_is_done(db: Database) -> None:
    p = await repo.create_project(db, name="demo", path="/tmp/demo", default_branch="main")
    first = await repo.create_task(db, project_id=p.id, request="first", state=TaskState.approved)
    second = await repo.create_task(
        db, project_id=p.id, request="second", state=TaskState.approved, after_task_id=first.id
    )
    loose = await repo.create_task(db, project_id=p.id, request="loose", state=TaskState.approved)
    assert second.after_task_id == first.id

    claimed = await repo.claim_next_approved(db, p.id, max_parallel=3)
    assert claimed is not None and claimed.id == first.id
    # The older second task waits for the first (running): the younger loose one goes first.
    claimed = await repo.claim_next_approved(db, p.id, max_parallel=3)
    assert claimed is not None and claimed.id == loose.id
    assert await repo.claim_next_approved(db, p.id, max_parallel=3) is None

    await repo.set_task_state(db, first.id, TaskState.done)
    # A skipped id is never claimed by that call.
    assert await repo.claim_next_approved(db, p.id, max_parallel=3, skip={second.id}) is None
    claimed = await repo.claim_next_approved(db, p.id, max_parallel=3)
    assert claimed is not None and claimed.id == second.id

    # A task after a failed or cancelled one never runs.
    for end in (TaskState.failed, TaskState.cancelled):
        before = await repo.create_task(db, project_id=p.id, request="x", state=end)
        await repo.create_task(
            db, project_id=p.id, request="after x", state=TaskState.approved,
            after_task_id=before.id,
        )
    assert await repo.claim_next_approved(db, p.id, max_parallel=10) is None


async def test_a_failure_blocks_the_tasks_after_it_transitively(db: Database) -> None:
    p = await repo.create_project(db, name="demo", path="/tmp/demo", default_branch="main")
    first = await repo.create_task(db, project_id=p.id, request="1", state=TaskState.approved)
    second = await repo.create_task(
        db, project_id=p.id, request="2", state=TaskState.approved, after_task_id=first.id
    )
    third = await repo.create_task(
        db, project_id=p.id, request="3", state=TaskState.inbox, after_task_id=second.id
    )
    sub = await repo.create_task(
        db, project_id=p.id, request="2a", state=TaskState.approved, parent_task_id=second.id
    )
    done = await repo.create_task(
        db, project_id=p.id, request="done", state=TaskState.done, after_task_id=first.id
    )
    other = await repo.create_task(db, project_id=p.id, request="o", state=TaskState.approved)

    blocked = await repo.finalize_task(
        db, first.id, state=TaskState.failed, result_summary="red", block_children=True
    )

    assert blocked == 3
    states = {t.id: t.state for t in await repo.list_tasks(db, p.id)}
    assert states[second.id] == states[third.id] == states[sub.id] == TaskState.blocked
    assert states[done.id] == TaskState.done
    assert states[other.id] == TaskState.approved

    # Cycle-safe over after_task_id too: A after B, B after A.
    a = await repo.create_task(db, project_id=p.id, request="a", state=TaskState.inbox)
    b = await repo.create_task(
        db, project_id=p.id, request="b", state=TaskState.inbox, after_task_id=a.id
    )
    await db.execute("UPDATE tasks SET after_task_id = ? WHERE id = ?", (b.id, a.id))
    assert await repo.block_descendants(db, a.id) in (1, 2)
    b_now = await repo.get_task(db, b.id)
    assert b_now is not None and b_now.state == TaskState.blocked


async def test_a_cancel_blocks_the_tasks_that_needed_the_cancelled_one(db: Database) -> None:
    """A cancelled task's subtasks and the tasks after it could never start: they read blocked,
    for a queued task and for one paused for approval alike."""
    p = await repo.create_project(db, name="demo", path="/tmp/demo", default_branch="main")
    for state, cancel in (
        (TaskState.approved, repo.cancel_task_if_pending),
        (TaskState.waiting_for_approval, repo.cancel_task_if_waiting),
    ):
        first = await repo.create_task(db, project_id=p.id, request="1", state=state)
        after = await repo.create_task(
            db, project_id=p.id, request="2", state=TaskState.approved, after_task_id=first.id
        )
        sub = await repo.create_task(
            db, project_id=p.id, request="1a", state=TaskState.inbox, parent_task_id=first.id
        )
        assert await cancel(db, first.id)
        for t in (after, sub):
            now = await repo.get_task(db, t.id)
            assert now is not None and now.state == TaskState.blocked, state
    # A cancel that does not happen (the task moved on) blocks nothing.
    running = await repo.create_task(db, project_id=p.id, request="r", state=TaskState.in_progress)
    later = await repo.create_task(
        db, project_id=p.id, request="l", state=TaskState.approved, after_task_id=running.id
    )
    assert not await repo.cancel_task_if_pending(db, running.id)
    still = await repo.get_task(db, later.id)
    assert still is not None and still.state == TaskState.approved


async def test_cascade_approve_reapproves_a_blocked_chain_over_rest_as_over_mcp(
    db: Database, tmp_path: Path
) -> None:
    await seed_global_defaults(db)
    daemon = Daemon(db, tmp_path / "home", _provider(), workers_enabled=False)
    p = await repo.create_project(db, name="demo", path=str(tmp_path), default_branch="main")
    root = await repo.create_task(db, project_id=p.id, request="plan", state=TaskState.done)
    states = (TaskState.failed, TaskState.blocked, TaskState.cancelled, TaskState.done)
    kids = [
        await repo.create_task(
            db, project_id=p.id, request=s.value, state=s, parent_task_id=root.id
        )
        for s in states
    ]
    app = create_app(daemon, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post(f"/api/tasks/{root.id}/cascade-approve")
    assert resp.status_code == 200, resp.text
    assert resp.json()["task_ids"] == [k.id for k in kids[:3]]
    events = [
        e for e in await repo.list_events(db, project_id=p.id) if e.type == "task.approved"
    ]
    assert len(events) == 3 and all(e.project_id == p.id for e in events)
    done = await repo.get_task(db, kids[3].id)
    assert done is not None and done.state == TaskState.done


async def test_deleting_a_task_runs_the_ones_after_it_after_its_own_predecessor(
    db: Database,
) -> None:
    p = await repo.create_project(db, name="demo", path="/tmp/demo", default_branch="main")
    first = await repo.create_task(db, project_id=p.id, request="1", state=TaskState.done)
    second = await repo.create_task(
        db, project_id=p.id, request="2", state=TaskState.inbox, after_task_id=first.id
    )
    third = await repo.create_task(
        db, project_id=p.id, request="3", state=TaskState.approved, after_task_id=second.id
    )

    assert await repo.delete_task(db, second.id)

    now = await repo.get_task(db, third.id)
    assert now is not None and now.after_task_id == first.id
    claimed = await repo.claim_next_approved(db, p.id)
    assert claimed is not None and claimed.id == third.id


# --- 4. the worker waits for a merge ----------------------------------------------------


def _worker(db: Database, project_id: str) -> tuple[ProjectWorker, list[str]]:
    """A worker on the real database whose orchestrator records each claimed task and ends it
    done (with no change of its own)."""
    claimed: list[str] = []
    orchestrator = MagicMock()
    orchestrator._cancel_events = {}
    orchestrator._reloader = None
    orchestrator._daemon = None

    async def process_task(task: Task, *, cancel_event: asyncio.Event) -> None:
        claimed.append(task.id)
        await repo.finalize_task(db, task.id, state=TaskState.done, result_summary="ok")

    orchestrator.process_task = process_task
    worker = ProjectWorker(db, orchestrator, project_id, idle_sleep=0.0, max_idle_sleep=0.0)
    return worker, claimed


async def _project_with_repo(db: Database, tmp_path: Path) -> tuple[Project, Path]:
    await seed_global_defaults(db)
    path = tmp_path / "repo"
    await _init_repo(path)
    project = await repo.create_project(
        db, name="repo", path=str(path), default_branch="main"
    )
    return project, path


async def _done_with_branch(db: Database, project: Project, branch: str) -> Task:
    task = await repo.create_task(
        db, project_id=project.id, request=branch, state=TaskState.done
    )
    await repo.update_task_fields(db, task.id, branch=branch)
    return task


async def test_the_worker_waits_for_the_merge_of_the_task_a_task_runs_after(
    db: Database, tmp_path: Path
) -> None:
    project, path = await _project_with_repo(db, tmp_path)
    await _branch_ahead(path, "conclave/first")
    first = await _done_with_branch(db, project, "conclave/first")
    second = await repo.create_task(
        db, project_id=project.id, request="second", state=TaskState.approved,
        after_task_id=first.id,
    )
    worker, claimed = _worker(db, project.id)

    assert await waiting_for_merge(db, project.id) == {second.id}
    await worker._task_queue_tick()
    assert claimed == []

    # Merged (here by hand in git): nothing waits, and the next tick starts it.
    code, _ = await run_git(path, "merge", "--no-ff", "-m", "merge first", "conclave/first")
    assert code == 0
    assert await waiting_for_merge(db, project.id) == set()
    await worker._task_queue_tick()
    assert claimed == [second.id]


async def test_the_worker_waits_for_the_merge_of_a_subtasks_parent(
    db: Database, tmp_path: Path
) -> None:
    project, path = await _project_with_repo(db, tmp_path)
    await _branch_ahead(path, "conclave/parent")
    parent = await _done_with_branch(db, project, "conclave/parent")
    child = await repo.create_task(
        db, project_id=project.id, request="child", state=TaskState.approved,
        parent_task_id=parent.id,
    )
    worker, claimed = _worker(db, project.id)

    await worker._task_queue_tick()
    await worker._swarm_queue_tick(2)
    assert claimed == []
    assert worker._active_tasks == set()

    # Merged by the operator (its merge event): the child starts.
    await repo.append_event(
        db, type=EventType.task_merged.value, project_id=project.id, task_id=parent.id,
        payload={"target": "main"},
    )
    await worker._swarm_queue_tick(2)
    await wait_until(lambda: not worker._active_tasks, "the child's run never ended")
    assert claimed == [child.id]


async def test_a_done_task_with_nothing_to_merge_holds_nothing_up(
    db: Database, tmp_path: Path
) -> None:
    project, _path = await _project_with_repo(db, tmp_path)
    # Like a planning session's own task: done, no branch.
    session = await repo.create_task(
        db, project_id=project.id, request="session", state=TaskState.done
    )
    first = await repo.create_task(
        db, project_id=project.id, request="1", state=TaskState.approved,
        parent_task_id=session.id,
    )
    second = await repo.create_task(
        db, project_id=project.id, request="2", state=TaskState.approved,
        parent_task_id=session.id, after_task_id=first.id,
    )
    # A done task whose branch is gone (merged or deleted outside Conclave) holds nothing either.
    gone = await _done_with_branch(db, project, "conclave/gone")
    third = await repo.create_task(
        db, project_id=project.id, request="3", state=TaskState.approved, after_task_id=gone.id
    )
    worker, claimed = _worker(db, project.id)

    for _ in range(3):
        await worker._task_queue_tick()

    assert claimed == [first.id, second.id, third.id]


# --- 5. migration 25 --------------------------------------------------------------------


async def test_migration_25_adds_after_task_id_to_a_v24_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert MIGRATIONS[24].version == 25 and MIGRATIONS[24].name == "task_after_task_id"
    monkeypatch.setattr(
        "conclave.db.database.MIGRATIONS", [m for m in MIGRATIONS if m.version <= 24]
    )
    db = Database(tmp_path / "c.db")
    await db.connect()
    try:
        assert await db.fetchval("SELECT MAX(version) FROM schema_version") == 24
        monkeypatch.setattr("conclave.db.database.MIGRATIONS", MIGRATIONS)
        project = await repo.create_project(
            db, name="old", path=str(tmp_path / "old"), default_branch="main"
        )
        await db.execute(
            "INSERT INTO tasks(id, project_id, title, request, state, origin, created_at, "
            "updated_at) VALUES ('t-old', ?, '', 'old work', 'approved', 'operator', "
            "'2026-01-01', '2026-01-01')",
            (project.id,),
        )
        old = await repo.get_task(db, "t-old")
        assert old is not None and old.after_task_id is None  # no column yet: read as none

        await db._apply_migrations()

        assert await db.fetchval("SELECT MAX(version) FROM schema_version") == 25
        columns: list[Any] = await db.fetchall("PRAGMA table_info(tasks)")
        assert "after_task_id" in {c["name"] for c in columns}
        indexes = await db.fetchall("PRAGMA index_list(tasks)")
        assert "idx_tasks_after" in {i["name"] for i in indexes}
        old = await repo.get_task(db, "t-old")
        assert old is not None and old.after_task_id is None
        new = await repo.create_task(
            db, project_id=project.id, request="new", state=TaskState.approved,
            after_task_id="t-old",
        )
        assert new.after_task_id == "t-old"
        claimed = await repo.claim_next_approved(db, project.id)
        assert claimed is not None and claimed.id == "t-old"
    finally:
        await db.close()
