"""The flow review: a flow's last step, run after each finished task.

A flow that ends in a ``flow_review`` node dispatches the flow reviewer after a task ends
``done`` (or ``failed`` on quality), never after a cancel or a failure no flow could prevent.
Its JSON answer keeps the flow (the default) or proposes a change, which Conclave applies under
its own guards and stores as a proposal of that flow for the user; while one waits, later
reviews only assess it, and a change the user rejected is not proposed again on the same graph.
Every run is recorded (``flow_reviews``) and announced (``flow_review.completed``).
Deterministic: throwaway git repositories and the FakeProvider, no LLM.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fake_provider import FLOW_REVIEW_KEEP, FakeProvider
from httpx import ASGITransport

from conclave.bootstrap import seed_global_defaults
from conclave.config import (
    EdgeCondition,
    NodeKind,
    WorkflowGraph,
    build_default_workflow,
    resolve_project_config,
    workflow_templates,
)
from conclave.db import (
    Database,
    FlowReview,
    FlowReviewOutcome,
    Project,
    StoreItemKind,
    Task,
    TaskState,
    WorkflowProposal,
)
from conclave.db import repositories as repo
from conclave.db.migrations import MIGRATIONS, _without_evolver
from conclave.engine import Orchestrator, run_git
from conclave.engine.flow_changes import describe_workflow_changes
from conclave.engine.flow_review import (
    CHANGES_MAX,
    MIN_TASKS_TO_REMOVE,
    StepRecord,
    apply_changes,
    parse_answer,
)
from conclave.events import EventBus
from conclave.mcp.server import handle_mcp_message
from conclave.providers import AgentResult
from conclave.runtime import Daemon
from conclave.web import create_app

_EXECUTION = {"baseline_test_command": "echo ok"}


def _answer(data: dict[str, Any]) -> str:
    return "```json\n" + json.dumps(data) + "\n```"


_DEVOPS_SUMMARY = "Docker changes reach the gate unreviewed."
_ADD_DEVOPS = _answer(
    {
        "decision": "change",
        "summary": _DEVOPS_SUMMARY,
        "evidence": ["task t1: changed the Dockerfile, nobody judged it"],
        "changes": [
            {
                "op": "add_reviewer",
                "agent": "devops",
                "triggers": ["Dockerfile"],
                "reason": "the Dockerfile changes often",
            }
        ],
    }
)
_SUPPORTS = _answer(
    {"decision": "assess", "assessment": "supports", "summary": "this task touched Docker too"}
)


# --- fixtures and helpers -------------------------------------------------------


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


@pytest_asyncio.fixture
async def daemon(db: Database, tmp_path: Path, provider: FakeProvider) -> AsyncIterator[Daemon]:
    await seed_global_defaults(db)  # the built-in reviewers a review may add
    instance = Daemon(db, tmp_path / "home", provider, workers_enabled=False)
    try:
        yield instance
    finally:
        await instance.shutdown()


@pytest_asyncio.fixture
async def client(daemon: Daemon) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(daemon, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _mcp(daemon: Daemon, name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
    """Call an MCP tool; ``(is_error, text)`` on a tool error, else ``(False, payload)``."""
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
    return (True, text) if result["isError"] else (False, json.loads(text))


async def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    await run_git(path, "init", "-b", "main")
    await run_git(path, "config", "user.email", "test@example.com")
    await run_git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("# test repo\n", encoding="utf-8")
    await run_git(path, "add", "-A")
    await run_git(path, "commit", "-m", "initial commit")


def _fast_track() -> dict[str, Any]:
    """The fast_track flow: developer, reviewer, gate, merge and the flow review."""
    return workflow_templates()["fast_track"].model_dump(mode="json")


def _without_flow_review(graph: dict[str, Any]) -> dict[str, Any]:
    return {
        **graph,
        "nodes": [n for n in graph["nodes"] if n["kind"] != "flow_review"],
        "edges": [e for e in graph["edges"] if "flow-review" not in (e["source"], e["target"])],
    }


async def _project(
    db: Database,
    tmp_path: Path,
    *,
    workflow: dict[str, Any] | None = None,
    execution: dict[str, Any] | None = None,
    **config: Any,
) -> Project:
    """A project on a fresh repository, with a test command and (by default) fast_track as its
    main flow."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    stored: dict[str, Any] = {
        "execution": _EXECUTION if execution is None else execution,
        "workflow": _fast_track() if workflow is None else workflow,
        **config,
    }
    return await repo.create_project(
        db, name="p", path=str(repo_path), default_branch="main", config=stored
    )


async def _run(
    db: Database,
    orchestrator: Orchestrator,
    project: Project,
    *,
    request: str = "add a feature file",
    flow: str | None = None,
) -> Task:
    """Process one approved task of *project* to its end; return it as it ended."""
    task = await repo.create_task(
        db, project_id=project.id, request=request, state=TaskState.approved, flow=flow
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None and claimed.id == task.id
    await orchestrator.process_task(claimed)
    final = await repo.get_task(db, task.id)
    assert final is not None
    return final


def _flow_review_prompts(provider: FakeProvider) -> list[str]:
    return [p for p in provider.prompts if FakeProvider.role_of(p) == "flow_review"]


async def _event_types(db: Database, project_id: str, *prefixes: str) -> list[str]:
    events = await repo.list_events(db, project_id=project_id, limit=10_000)
    return [e.type for e in events if e.type.startswith(prefixes)]


async def _proposed(
    daemon: Daemon, provider: FakeProvider, project: Project, *, flow: str | None = None
) -> tuple[Task, WorkflowProposal, FlowReview]:
    """Run a task whose flow review proposes the devops reviewer; return the task, the stored
    proposal and the review that made it."""
    provider.flow_review_answer = _ADD_DEVOPS
    task = await _run(daemon.db, daemon.orchestrator, project, flow=flow)
    assert task.state == TaskState.done
    review = (await repo.list_flow_reviews(daemon.db, project.id, limit=1))[0]
    assert review.task_id == task.id and review.outcome == FlowReviewOutcome.proposed
    assert review.proposal_id is not None
    proposal = await repo.get_workflow_proposal(daemon.db, review.proposal_id)
    assert proposal is not None
    return task, proposal, review


# --- 1. a finished task, reviewed -----------------------------------------------


async def test_a_done_task_is_reviewed_once_and_the_flow_kept(
    db: Database, tmp_path: Path, daemon: Daemon, provider: FakeProvider,
    client: httpx.AsyncClient,
) -> None:
    project = await _project(db, tmp_path)

    task = await _run(db, daemon.orchestrator, project)

    assert task.state == TaskState.done
    assert provider.flow_review_calls == 1
    (prompt,) = _flow_review_prompts(provider)
    assert f'FLOW REVIEW of the flow "main", after task {task.id} (done).' in prompt
    assert "- flow-review [flow_review, agent flow-reviewer]" in prompt
    assert "Changed: FEATURE.txt" in prompt and "Reviewers: reviewer" in prompt
    assert "AGENTS THAT COULD REVIEW BUT ARE NOT IN THIS FLOW" in prompt  # devops, security, ...
    assert "ANSWER with one JSON object" in prompt
    dispatched = [
        e for e in await repo.list_events(db, task_id=task.id, limit=10_000)
        if e.type == "agent.dispatched" and e.agent == "flow-reviewer"
    ]
    assert len(dispatched) == 1

    (review,) = await repo.list_flow_reviews(db, project.id)
    assert (review.flow, review.task_id) == ("main", task.id)
    assert review.outcome == FlowReviewOutcome.keep
    assert review.summary == "the flow fits" and review.proposal_id is None
    assert review.detail == {"tasks_seen": 1, "evidence": [], "dropped": [], "missing": []}
    assert await repo.list_workflow_proposals(db, project.id) == []
    events = await repo.list_events(db, project_id=project.id, limit=10_000)
    completed = [e for e in events if e.type == "flow_review.completed"]
    assert len(completed) == 1 and completed[0].task_id == task.id
    assert completed[0].agent == "flow-reviewer"
    assert completed[0].payload == {
        "review_id": review.id,
        "flow": "main",
        "outcome": "keep",
        "summary": "the flow fits",
        "proposal_id": None,
        "missing": [],
    }
    assert "workflow.evolution_proposed" not in [e.type for e in events]

    # The review checkpoint keeps what the review saw: the reviewers, why and the paths.
    review_cp = next(
        cp for cp in await repo.list_task_checkpoints(db, task.id) if cp.node_id == "review"
    )
    assert review_cp.artifact["pipeline"] == ["reviewer"]
    assert review_cp.artifact["triggered_by"] == {}
    assert review_cp.artifact["paths"] == ["FEATURE.txt"]

    # REST and MCP list the run alike.
    rest = await client.get(f"/api/projects/{project.id}/flow-reviews")
    assert rest.status_code == 200 and rest.json() == [review.model_dump(mode="json")]
    is_error, listed = await _mcp(
        daemon, "conclave_list_flow_reviews", {"project_id": project.id, "flow": "main"}
    )
    assert not is_error and listed == rest.json()


async def test_a_quality_failure_is_reviewed_too(
    db: Database, tmp_path: Path, daemon: Daemon, provider: FakeProvider
) -> None:
    """The developer never writes the file the tests want: the gate is red after a passing
    review until the attempts run out, a failure the flow can learn from."""
    provider.developer_writes = False
    project = await _project(
        db,
        tmp_path,
        execution={"baseline_test_command": "test -f FEATURE.txt"},
        agent_overrides={"developer": {"max_retries": 1}},
    )

    task = await _run(db, daemon.orchestrator, project)

    assert task.state == TaskState.failed
    (prompt,) = _flow_review_prompts(provider)
    assert f"after task {task.id} (failed)" in prompt
    assert "Tests red after a passing review: yes" in prompt
    (review,) = await repo.list_flow_reviews(db, project.id)
    assert (review.task_id, review.outcome) == (task.id, FlowReviewOutcome.keep)


# --- 2. no review: a cancel, a failure no flow prevents, a flow without the step ---


async def test_a_cancelled_task_is_not_reviewed(db: Database, tmp_path: Path) -> None:
    project = await _project(db, tmp_path)
    provider = FakeProvider(cancel_during="developer")
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    cancel_event = asyncio.Event()
    orchestrator._cancel_events[task.id] = cancel_event  # in flight, as the worker registers it
    running = asyncio.create_task(orchestrator.process_task(claimed, cancel_event=cancel_event))
    await asyncio.wait_for(provider.dispatch_blocked.wait(), timeout=30)
    assert orchestrator.request_cancel(task.id) is True
    assert await asyncio.wait_for(running, timeout=30) is False

    final = await repo.get_task(db, task.id)
    assert final is not None and final.state == TaskState.cancelled
    assert provider.flow_review_calls == 0
    assert await repo.list_flow_reviews(db, project.id) == []
    assert await _event_types(db, project.id, "flow_review.") == []


async def test_a_task_without_a_test_command_is_not_reviewed(
    db: Database, tmp_path: Path, daemon: Daemon, provider: FakeProvider
) -> None:
    project = await _project(db, tmp_path, execution={})

    task = await _run(db, daemon.orchestrator, project)

    assert task.state == TaskState.failed
    assert provider.prompts == []  # it failed before any dispatch, the flow review's included
    assert await repo.list_flow_reviews(db, project.id) == []
    assert await _event_types(db, project.id, "flow_review.") == []


async def test_a_flow_without_a_flow_review_step_runs_none(
    db: Database, tmp_path: Path, daemon: Daemon, provider: FakeProvider
) -> None:
    project = await _project(db, tmp_path, workflow=_without_flow_review(_fast_track()))

    task = await _run(db, daemon.orchestrator, project)

    assert task.state == TaskState.done
    assert provider.flow_review_calls == 0
    assert await repo.list_flow_reviews(db, project.id) == []
    assert await _event_types(db, project.id, "flow_review.") == []


def test_every_built_in_flow_ends_in_one_flow_review() -> None:
    graphs = [build_default_workflow(None), *workflow_templates().values()]
    for graph in graphs:
        reviews = [n for n in graph.nodes if n.kind == NodeKind.flow_review]
        assert [(n.id, n.agent, n.optional, n.triggers) for n in reviews] == [
            ("flow-review", "flow-reviewer", False, [])
        ], graph.template_id
        into = [e for e in graph.edges if e.target == "flow-review"]
        assert [(e.source, e.condition) for e in into] == [("merge", EdgeCondition.always)]
        assert not [e for e in graph.edges if e.source == "flow-review"]


# --- 3. a change is proposed, for the user ------------------------------------------


async def test_a_change_is_stored_as_one_pending_proposal_and_the_flow_runs_unchanged(
    db: Database, tmp_path: Path, daemon: Daemon, provider: FakeProvider,
    client: httpx.AsyncClient,
) -> None:
    project = await _project(db, tmp_path)
    before = (await client.get(f"/api/projects/{project.id}/workflow")).json()

    task, proposal, review = await _proposed(daemon, provider, project)

    assert (proposal.flow, proposal.state.value) == ("main", "pending")
    assert proposal.base_graph == before["workflow"] == _fast_track()
    proposed = WorkflowGraph.model_validate(proposal.proposed_graph)
    devops = next(n for n in proposed.nodes if n.id == "devops")
    assert (devops.kind, devops.agent, devops.optional, devops.triggers) == (
        NodeKind.reviewer,
        "devops",
        True,
        ["Dockerfile"],
    )
    into = next(e for e in proposed.edges if e.source == "developer" and e.target == "devops")
    assert into.condition == EdgeCondition.on_diff_trigger
    assert proposed.version == before["workflow"]["version"] + 1
    assert proposal.reason["summary"] == _DEVOPS_SUMMARY
    assert proposal.reason["changes"] == [
        "Add the reviewer devops, running only when the change matches Dockerfile"
    ]
    assert "add reviewer node devops (optional, diff-triggered)" in (
        proposal.reason["graph_changes"]
    )
    assert [op["op"] for op in proposal.reason["ops"]] == ["add_reviewer"]
    assert proposal.reason["task_id"] == task.id
    assert proposal.reason["evidence"] == ["task t1: changed the Dockerfile, nobody judged it"]
    assert review.detail["changes"] == proposal.reason["changes"]
    events = await repo.list_events(db, project_id=project.id, limit=10_000)
    (announced,) = [e for e in events if e.type == "workflow.evolution_proposed"]
    assert announced.payload["proposal_id"] == proposal.id
    assert announced.payload["flow"] == "main"
    assert announced.payload["needs"] == "the user's decision"

    # The user sees it, over REST and as the pilot's status.
    rest = await client.get(
        f"/api/projects/{project.id}/workflow/proposals", params={"state": "pending"}
    )
    assert [p["id"] for p in rest.json()] == [proposal.id]
    is_error, status = await _mcp(
        daemon, "conclave_get_project_status", {"project_id": project.id}
    )
    assert not is_error
    assert status["awaiting_user"] == {
        "flow_proposals": [
            {"proposal_id": proposal.id, "flow": "main", "summary": _DEVOPS_SUMMARY}
        ]
    }

    # Nothing changed meanwhile: the next task runs the flow as it is.
    provider.flow_review_answer = FLOW_REVIEW_KEEP
    after = await _run(db, daemon.orchestrator, project, request="add another feature file")
    assert after.state == TaskState.done
    assert (await client.get(f"/api/projects/{project.id}/workflow")).json() == before
    assert await repo.list_workflow_versions(db, project.id) == []
    review_cp = next(
        cp for cp in await repo.list_task_checkpoints(db, after.id) if cp.node_id == "review"
    )
    assert review_cp.artifact["pipeline"] == ["reviewer"]
    assert len(await repo.list_workflow_proposals(db, project.id)) == 1


# --- 4. while it waits, reviews only assess it ------------------------------------


async def test_while_a_proposal_waits_a_review_only_assesses_it(
    db: Database, tmp_path: Path, daemon: Daemon, provider: FakeProvider,
    client: httpx.AsyncClient,
) -> None:
    project = await _project(db, tmp_path)
    _, proposal, made = await _proposed(daemon, provider, project)

    provider.flow_review_answer = _SUPPORTS
    second = await _run(db, daemon.orchestrator, project, request="change the Dockerfile")

    prompt = _flow_review_prompts(provider)[-1]
    assert "A PROPOSAL FOR THIS FLOW WAITS FOR THE USER'S DECISION" in prompt
    assert _DEVOPS_SUMMARY in prompt and "Propose nothing new while it waits" in prompt
    noted = (await repo.list_flow_reviews(db, project.id, limit=1))[0]
    assert (noted.task_id, noted.outcome, noted.proposal_id) == (
        second.id,
        FlowReviewOutcome.noted,
        proposal.id,
    )
    assert noted.detail["assessment"] == "supports"
    assert noted.summary == "this task touched Docker too"

    # A review that answers with a change anyway proposes nothing: a neutral note.
    provider.flow_review_answer = _ADD_DEVOPS
    third = await _run(db, daemon.orchestrator, project, request="one more file")
    neutral = (await repo.list_flow_reviews(db, project.id, limit=1))[0]
    assert (neutral.task_id, neutral.outcome, neutral.proposal_id) == (
        third.id,
        FlowReviewOutcome.noted,
        proposal.id,
    )
    assert neutral.detail["assessment"] == "neutral"

    assert [p.id for p in await repo.list_workflow_proposals(db, project.id)] == [proposal.id]
    assert await _event_types(db, project.id, "workflow.") == ["workflow.evolution_proposed"]
    # The runs about the proposal: the one that made it and those that assessed it.
    about = await client.get(
        f"/api/projects/{project.id}/flow-reviews", params={"proposal_id": proposal.id}
    )
    assert [r["id"] for r in about.json()] == [neutral.id, noted.id, made.id]


# --- 5. a rejected change is not proposed again ------------------------------------


async def test_a_rejected_change_is_suppressed_on_the_same_flow(
    db: Database, tmp_path: Path, daemon: Daemon, provider: FakeProvider,
    client: httpx.AsyncClient,
) -> None:
    project = await _project(db, tmp_path)
    _, proposal, _ = await _proposed(daemon, provider, project)
    resp = await client.post(
        f"/api/projects/{project.id}/workflow/proposals/{proposal.id}/reject",
        json={"reason": "Docker is not ours"},
    )
    assert resp.status_code == 200, resp.text

    task = await _run(db, daemon.orchestrator, project, request="another feature file")

    prompt = _flow_review_prompts(provider)[-1]
    assert "DECISIONS THE USER MADE ON THIS FLOW" in prompt
    assert 'the user said: "Docker is not ours"' in prompt
    review = (await repo.list_flow_reviews(db, project.id, limit=1))[0]
    assert (review.task_id, review.outcome, review.proposal_id) == (
        task.id,
        FlowReviewOutcome.suppressed,
        proposal.id,
    )
    proposals = await repo.list_workflow_proposals(db, project.id)
    assert [(p.id, p.state.value) for p in proposals] == [(proposal.id, "rejected")]
    assert await _event_types(db, project.id, "workflow.") == ["workflow.evolution_proposed"]
    is_error, status = await _mcp(
        daemon, "conclave_get_project_status", {"project_id": project.id}
    )
    assert not is_error and status["awaiting_user"] == {"flow_proposals": []}


# --- 6. the guards on the changes -------------------------------------------------


def _deep_audit() -> WorkflowGraph:
    return workflow_templates()["deep_audit"]


def _steps(graph: WorkflowGraph, ran: int, caught: int = 0) -> dict[str, StepRecord]:
    """Every review step of *graph* ran on *ran* tasks and caught something in *caught*."""
    return {
        n.id: StepRecord(n.id, n.agent or n.id, ran, caught, tuple(f"t{i}" for i in range(caught)))
        for n in graph.nodes
        if n.kind in (NodeKind.reviewer, NodeKind.custom)
    }


_REVIEWERS = {"devops", "security", "architect", "performance", "risk", "tester", "reviewer"}


@pytest.mark.parametrize(
    "change",
    [
        {"op": "remove_step", "node": "performance"},
        {"op": "make_optional", "node": "performance", "triggers": ["*.sql"]},
    ],
)
@pytest.mark.parametrize(
    ("ran", "caught", "allowed"),
    [
        (MIN_TASKS_TO_REMOVE - 1, 0, False),  # too few tasks seen
        (MIN_TASKS_TO_REMOVE, 1, False),  # it caught something
        (MIN_TASKS_TO_REMOVE + 3, 2, False),
        (MIN_TASKS_TO_REMOVE, 0, True),  # five clean runs
    ],
)
def test_a_step_goes_or_turns_optional_only_after_five_clean_runs(
    change: dict[str, Any], ran: int, caught: int, allowed: bool
) -> None:
    graph = _deep_audit()

    out = apply_changes(graph, [change], _steps(graph, ran, caught), _REVIEWERS)

    if not allowed:
        assert out.applied == [] and out.graph == graph
        (dropped,) = out.dropped
        assert dropped["change"]["node"] == "performance"
        assert ("grounded catch" if caught else f"only after {MIN_TASKS_TO_REMOVE}") in (
            dropped["why"]
        )
        return
    assert out.dropped == [] and [a["node"] for a in out.applied] == ["performance"]
    assert out.graph.version == graph.version + 1
    if change["op"] == "remove_step":
        assert out.applied[0]["text"] == "Remove the step performance"
        assert "performance" not in {n.id for n in out.graph.nodes}
        assert not [e for e in out.graph.edges if "performance" in (e.source, e.target)]
    else:
        assert out.applied[0]["text"] == "Run performance only when the change matches *.sql"
        node = next(n for n in out.graph.nodes if n.id == "performance")
        assert (node.optional, node.triggers) == (True, ["*.sql"])
        into = next(
            e for e in out.graph.edges if e.source == "developer" and e.target == "performance"
        )
        assert into.condition == EdgeCondition.on_diff_trigger
    assert graph.model_dump(mode="json") == workflow_templates()["deep_audit"].model_dump(
        mode="json"
    )  # the graph given is never changed


@pytest.mark.parametrize("node", ["developer", "gate", "merge", "flow-review", "flow-reviewer"])
@pytest.mark.parametrize(
    "op", ["remove_step", "make_optional", "make_required", "set_triggers"]
)
def test_core_steps_are_never_changed(node: str, op: str) -> None:
    graph = _deep_audit()

    out = apply_changes(
        graph, [{"op": op, "node": node, "triggers": ["*.py"]}], _steps(graph, 9), _REVIEWERS
    )

    assert out.applied == [] and out.graph == graph
    (dropped,) = out.dropped
    assert "which a proposal never changes" in dropped["why"]


def test_an_unknown_agent_or_step_is_missing_or_refused_never_invented() -> None:
    graph = _deep_audit()
    changes = [
        {"op": "add_reviewer", "agent": "dba", "triggers": ["*.sql"], "reason": "schemas"},
        {"op": "add_reviewer", "agent": "", "reason": "?"},
        {"op": "remove_step", "node": "nope"},
        {"op": "missing", "what": "someone who knows the payment provider", "reason": "x"},
        {"op": "missing", "what": "", "reason": "nothing named"},
        {"op": "teleport", "node": "reviewer"},
    ]

    out = apply_changes(graph, changes, _steps(graph, 9), _REVIEWERS)

    assert out.applied == [] and out.graph == graph
    assert out.missing == [
        {"what": "a reviewer 'dba' (no such agent: create it first)", "reason": "schemas"},
        {"what": "someone who knows the payment provider", "reason": "x"},
    ]
    assert [d["why"] for d in out.dropped] == [
        "it names no agent",
        "the flow has no step 'nope'",
        "unknown change 'teleport'",
    ]


@pytest.mark.parametrize("triggers", [["../secrets/*"], [""], ["src\\app.py"]])
def test_invalid_triggers_are_refused(triggers: list[str]) -> None:
    graph = _deep_audit()

    out = apply_changes(
        graph,
        [{"op": "add_reviewer", "agent": "devops", "triggers": triggers}],
        _steps(graph, 0),
        _REVIEWERS,
    )

    assert out.applied == [] and out.graph == graph
    (dropped,) = out.dropped
    assert dropped["why"].startswith("its triggers are not valid")


def test_changes_that_change_nothing_are_refused() -> None:
    graph = workflow_templates()["standard"]  # devops optional on Dockerfile, tester required
    changes = [
        {"op": "add_reviewer", "agent": "tester"},  # required already
        {"op": "make_required", "node": "tester"},
        {"op": "make_optional", "node": "devops", "triggers": ["Dockerfile"]},
        {"op": "set_triggers", "node": "tester", "triggers": ["*.py"]},
        {"op": "make_optional", "node": "tester"},  # no triggers
    ]

    out = apply_changes(graph, changes, _steps(graph, 9), _REVIEWERS)

    assert out.applied == [] and out.graph == graph
    assert [d["why"] for d in out.dropped] == [
        "tester is in the flow already",
        "tester runs on every task already",
        "devops is optional already",
        "tester runs on every task: make it optional instead",
        "an optional step needs triggers",
    ]


def test_a_proposal_makes_at_most_three_changes() -> None:
    graph = _deep_audit()
    changes = [
        {"op": "add_reviewer", "agent": "devops", "triggers": ["Dockerfile"]},
        {"op": "set_triggers", "node": "devops", "triggers": ["Dockerfile", "*.yml"]},
        {"op": "make_required", "node": "devops"},
        {"op": "remove_step", "node": "risk"},
    ]

    out = apply_changes(graph, changes, _steps(graph, 9), _REVIEWERS)

    assert len(out.applied) == CHANGES_MAX == 3
    assert [a["text"] for a in out.applied] == [
        "Add the reviewer devops, running only when the change matches Dockerfile",
        "Run devops only when the change matches: adds `*.yml`; 1 unchanged",
        "Run devops on every task",
    ]
    assert out.dropped == [
        {
            "change": {"op": "remove_step", "node": "risk", "agent": None},
            "why": f"at most {CHANGES_MAX} changes per proposal",
        }
    ]
    devops = next(n for n in out.graph.nodes if n.id == "devops")
    assert (devops.optional, devops.triggers) == (False, [])
    assert "risk" in {n.id for n in out.graph.nodes}



def test_set_triggers_names_every_trigger_it_adds_and_removes() -> None:
    """The user sees each trigger a proposal adds to or removes from a step, however many the
    step has, in the change and in graph_changes alike; a change to the same triggers is no
    change, and a disabled step's triggers are named in full, as it runs on all of them."""
    graph = workflow_templates()["standard"]  # devops: optional, on 18 triggers
    before = next(n for n in graph.nodes if n.id == "devops").triggers
    assert len(before) == 18 and {"Jenkinsfile", "Procfile"} <= set(before)
    added = ["*.tf", "**/terraform/**", "**/k8s/**", "**/helm/**", "**/charts/**", "*.nomad"]
    new = [t for t in before if t not in ("Jenkinsfile", "Procfile")] + added

    out = apply_changes(
        graph, [{"op": "set_triggers", "node": "devops", "triggers": new}], _steps(graph, 9),
        _REVIEWERS,
    )

    said = (
        "adds `*.tf`, `**/terraform/**`, `**/k8s/**`, `**/helm/**`, `**/charts/**`, "
        "`*.nomad`; removes `Jenkinsfile`, `Procfile`; 16 unchanged"
    )
    assert [a["text"] for a in out.applied] == [
        f"Run devops only when the change matches: {said}"
    ]
    assert out.applied[0]["triggers"] == new
    assert describe_workflow_changes(graph, out.graph) == [f"change devops: triggers ({said})"]
    assert next(n for n in out.graph.nodes if n.id == "devops").triggers == new

    same = apply_changes(
        graph,
        [{"op": "set_triggers", "node": "devops", "triggers": list(reversed(before))}],
        _steps(graph, 9),
        _REVIEWERS,
    )
    assert same.applied == [] and same.graph == graph
    assert [d["why"] for d in same.dropped] == ["devops runs on these triggers already"]

    off = WorkflowGraph.model_validate(
        {
            **graph.model_dump(mode="json"),
            "nodes": [
                {**n.model_dump(mode="json"), "enabled": n.id != "devops"} for n in graph.nodes
            ],
        }
    )
    again = apply_changes(
        off, [{"op": "set_triggers", "node": "devops", "triggers": before}], _steps(off, 9),
        _REVIEWERS,
    )
    assert [a["text"] for a in again.applied] == [
        "Run devops again, only when the change matches " + ", ".join(before)
    ]
    assert next(n for n in again.graph.nodes if n.id == "devops").enabled is True

# --- 7. reading the answer --------------------------------------------------------


def test_parse_answer_reads_a_fenced_or_a_bare_object_and_nothing_else() -> None:
    fenced = parse_answer(
        "Here is my judgement.\n```json\n"
        '{"decision": "Change", "summary": "grow it", "evidence": ["task a: x"], '
        '"changes": [{"op": "missing", "what": "a DBA"}, "not an object"]}\n```\nThanks.'
    )
    assert fenced is not None
    assert (fenced.decision, fenced.summary) == ("change", "grow it")
    assert fenced.evidence == ["task a: x"]
    assert fenced.changes == [{"op": "missing", "what": "a DBA"}]
    assert fenced.assessment is None

    bare = parse_answer(
        'I looked at the tasks. {"decision": "assess", "assessment": "Contradicts", '
        '"summary": "the task touched no Docker file"} That is all.'
    )
    assert bare is not None
    assert (bare.decision, bare.assessment) == ("assess", "contradicts")
    assert (bare.evidence, bare.changes) == ([], [])

    defaulted = parse_answer('```\n{"summary": "fine"}\n```')
    assert defaulted is not None and defaulted.decision == "keep"

    for garbage in ("", "the flow is fine", "```json\n[1, 2]\n```", "{not json}", "{'a': 1}"):
        assert parse_answer(garbage) is None, garbage


async def test_an_unreadable_answer_keeps_the_flow(
    db: Database, tmp_path: Path, daemon: Daemon, provider: FakeProvider
) -> None:
    provider.flow_review_answer = "I think the flow is fine as it is."
    project = await _project(db, tmp_path)

    task = await _run(db, daemon.orchestrator, project)

    assert task.state == TaskState.done
    (review,) = await repo.list_flow_reviews(db, project.id)
    assert review.outcome == FlowReviewOutcome.unreadable
    assert review.detail["answer"] == "I think the flow is fine as it is."
    assert await repo.list_workflow_proposals(db, project.id) == []


async def test_a_failed_dispatch_is_recorded_and_changes_nothing(
    db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    provider = FakeProvider(
        replies={"flow_review": [AgentResult(ok=False, error="backend unavailable")]}
    )
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    task = await _run(db, orchestrator, project)

    assert task.state == TaskState.done  # the review never changes the task's outcome
    (review,) = await repo.list_flow_reviews(db, project.id)
    assert review.outcome == FlowReviewOutcome.failed
    assert "backend unavailable" in review.summary
    assert await repo.list_workflow_proposals(db, project.id) == []


# --- 8. a named flow's proposal ---------------------------------------------------


async def test_a_named_flows_proposal_is_approved_in_place_and_refused_once_it_changed(
    db: Database, tmp_path: Path, daemon: Daemon, provider: FakeProvider,
    client: httpx.AsyncClient,
) -> None:
    project = await _project(db, tmp_path, workflow=build_default_workflow(None).model_dump(
        mode="json"
    ))
    light = await repo.save_flow(db, project.id, "light", description="", graph=_fast_track())
    main_before = (await client.get(f"/api/projects/{project.id}/workflow")).json()

    _, proposal, _ = await _proposed(daemon, provider, project, flow="light")

    assert proposal.flow == "light" and proposal.base_graph == light.graph
    assert await repo.list_flow_reviews(db, project.id, flow="main") == []
    is_error, status = await _mcp(
        daemon, "conclave_get_project_status", {"project_id": project.id}
    )
    assert not is_error
    assert [(w["proposal_id"], w["flow"]) for w in status["awaiting_user"]["flow_proposals"]] == [
        (proposal.id, "light")
    ]
    rest = await client.get(
        f"/api/projects/{project.id}/workflow/proposals", params={"flow": "light"}
    )
    assert [p["id"] for p in rest.json()] == [proposal.id]
    assert (
        await client.get(f"/api/projects/{project.id}/workflow/proposals", params={"flow": "main"})
    ).json() == []

    resp = await client.post(
        f"/api/projects/{project.id}/workflow/proposals/{proposal.id}/approve",
        json={"reason": "we ship containers now"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["decision"], body["version"], body["flow"]) == ("approve", None, "light")
    assert body["workflow"] == proposal.proposed_graph
    assert body["proposal"]["state"] == "approved"
    assert body["proposal"]["decision_reason"] == "we ship containers now"
    stored = await repo.get_flow(db, project.id, "light")
    assert stored is not None and stored.graph == proposal.proposed_graph
    assert (await client.get(f"/api/projects/{project.id}/workflow")).json() == main_before
    assert await repo.list_workflow_versions(db, project.id) == []

    # The next proposal of the flow is computed on the approved graph; once the flow changed
    # under it, approving it is refused and changes nothing.
    provider.flow_review_answer = _answer(
        {
            "decision": "change",
            "summary": "security reviews every task",
            "changes": [{"op": "add_reviewer", "agent": "security", "triggers": []}],
        }
    )
    task = await _run(db, daemon.orchestrator, project, request="another file", flow="light")
    assert task.state == TaskState.done
    review = (await repo.list_flow_reviews(db, project.id, flow="light", limit=1))[0]
    assert review.outcome == FlowReviewOutcome.proposed and review.proposal_id is not None
    second = await repo.get_workflow_proposal(db, review.proposal_id)
    assert second is not None and second.base_graph == proposal.proposed_graph
    await repo.save_flow(db, project.id, "light", description="", graph=_fast_track())

    resp = await client.post(
        f"/api/projects/{project.id}/workflow/proposals/{second.id}/approve"
    )
    assert resp.status_code == 409
    assert "changed since this proposal was made" in resp.json()["detail"]
    is_error, message = await _mcp(
        daemon,
        "conclave_decide_workflow_proposal",
        {"project_id": project.id, "proposal_id": second.id, "decision": "approve"},
    )
    assert is_error and "changed since this proposal was made" in message
    stored = await repo.get_flow(db, project.id, "light")
    assert stored is not None and stored.graph == _fast_track()
    pending = await repo.get_workflow_proposal(db, second.id)
    assert pending is not None and pending.state.value == "pending"
    assert await repo.list_workflow_versions(db, project.id) == []


# --- 9. migration 23 removes the evolver's setting --------------------------------


async def _database_at_v22(path: Path, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(
        "conclave.db.database.MIGRATIONS", [m for m in MIGRATIONS if m.version <= 22]
    )
    database = Database(path)
    await database.connect()
    assert await database.fetchval("SELECT MAX(version) FROM schema_version") == 22
    monkeypatch.setattr("conclave.db.database.MIGRATIONS", MIGRATIONS)
    return database


async def test_migration_23_removes_the_evolvers_setting_from_every_stored_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert MIGRATIONS[22].version == 23 and MIGRATIONS[22].name == "flow_review"
    db = await _database_at_v22(tmp_path / "c.db", monkeypatch)
    try:
        alone = await repo.create_project(
            db, name="alone", path=str(tmp_path / "a"), default_branch="main",
            config={"experimental": {"workflow_evolution": "auto"}},
        )
        beside = await repo.create_project(
            db, name="beside", path=str(tmp_path / "b"), default_branch="main",
            config={
                "experimental": {"workflow_evolution": "off", "post_mortem_enabled": False},
                "execution": {"baseline_test_command": "pytest -q"},
            },
        )
        untouched = await repo.create_project(
            db, name="untouched", path=str(tmp_path / "c"), default_branch="main",
            config={"execution": {"baseline_test_command": "pytest -q"}},
        )
        preset = await repo.upsert_store_item(
            db, kind=StoreItemKind.config_preset, name="team",
            payload={
                "experimental": {"workflow_evolution": "suggest", "post_mortem_enabled": True}
            },
        )
        bare_preset = await repo.upsert_store_item(
            db, kind=StoreItemKind.config_preset, name="lean",
            payload={"experimental": {"workflow_evolution": "off"}},
        )
        await db.execute(
            "INSERT INTO workflow_proposals(id, project_id, created_at, state, reason_json, "
            "proposed_graph_json, base_graph_json) VALUES ('w-old', ?, '2026-01-01', 'pending', "
            "'{}', '{}', '{}')",
            (alone.id,),
        )

        await db._apply_migrations()

        head = MIGRATIONS[-1].version
        assert await db.fetchval("SELECT MAX(version) FROM schema_version") == head
        assert await db.fetchval("SELECT COUNT(*) FROM pending_data_migrations") == 0

        async def stored(project_id: str) -> Any:
            raw = await db.fetchval("SELECT config_json FROM projects WHERE id = ?", (project_id,))
            return json.loads(str(raw))

        async def payload(item_id: str) -> Any:
            raw = await db.fetchval("SELECT payload_json FROM store_items WHERE id = ?", (item_id,))
            return json.loads(str(raw))

        assert "experimental" not in await stored(alone.id)
        assert (await stored(beside.id))["experimental"] == {"post_mortem_enabled": False}
        assert (await stored(untouched.id))["execution"] == {"baseline_test_command": "pytest -q"}
        assert await payload(preset.id) == {"experimental": {"post_mortem_enabled": True}}
        assert await payload(bare_preset.id) == {}
        # The configs load again (the setting is unknown now), and the old proposal is main's.
        for project in (alone, beside, untouched):
            loaded = await repo.get_project(db, project.id)
            assert loaded is not None
            await resolve_project_config(db, loaded)
        (old,) = await repo.list_workflow_proposals(db, alone.id)
        assert old.flow == "main"
        assert await repo.list_flow_reviews(db, alone.id) == []

        # A second run changes nothing.
        before = await db.fetchall("SELECT id, config_json FROM projects ORDER BY id")
        presets = await db.fetchall("SELECT id, payload_json FROM store_items ORDER BY id")
        async with db.transaction() as conn:
            await _without_evolver(conn)
        assert [dict(r) for r in await db.fetchall(
            "SELECT id, config_json FROM projects ORDER BY id"
        )] == [dict(r) for r in before]
        assert [dict(r) for r in await db.fetchall(
            "SELECT id, payload_json FROM store_items ORDER BY id"
        )] == [dict(r) for r in presets]
    finally:
        await db.close()


# --- the gate runs as drawn ---------------------------------------------------------------------


def _without_gate(graph: dict[str, Any]) -> dict[str, Any]:
    """*graph* without its gate step (and the edges to and from it): developer -> merge."""
    gates = {n["id"] for n in graph["nodes"] if n["kind"] == "gate"}
    nodes = [n for n in graph["nodes"] if n["id"] not in gates]
    edges = [e for e in graph["edges"] if e["source"] not in gates and e["target"] not in gates]
    edges.append(
        {"id": "e-developer-merge", "source": "developer", "target": "merge",
         "condition": "always"}
    )
    return {**graph, "nodes": nodes, "edges": edges}


async def test_a_flow_without_a_gate_step_runs_no_tests(
    db: Database, tmp_path: Path, provider: FakeProvider
) -> None:
    # A test command that fails whenever it runs: the task ends done only if it never runs.
    graph = _without_flow_review(_without_gate(_fast_track()))
    project = await _project(
        db, tmp_path, workflow=graph, execution={"baseline_test_command": "false"}
    )
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    done = await _run(db, orchestrator, project)
    assert done.state is TaskState.done, done.result_summary


async def test_a_drawn_gate_step_still_runs_the_tests(
    db: Database, tmp_path: Path, provider: FakeProvider
) -> None:
    project = await _project(
        db, tmp_path, workflow=_without_flow_review(_fast_track()),
        execution={"baseline_test_command": "false"},
    )
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    failed = await _run(db, orchestrator, project)
    assert failed.state is TaskState.failed
