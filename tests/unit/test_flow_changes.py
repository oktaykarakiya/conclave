"""Unit tests for the facts a flow review reads about a finished task (a red gate, a quality
failure, a grounded catch) and for the flow-change helpers of ``conclave.engine.flow_changes``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from conclave.config import (
    EdgeCondition,
    NodeKind,
    WorkflowEdge,
    WorkflowGraph,
    WorkflowNode,
    workflow_templates,
)
from conclave.db import (
    CheckpointStatus,
    Database,
    Task,
    TaskCheckpoint,
    TaskState,
    VerdictRow,
)
from conclave.db import repositories as repo
from conclave.engine.flow_changes import (
    describe_trigger_change,
    describe_workflow_changes,
    ensure_reviewer_node,
    is_grounded_catch,
    is_quality_failure,
    red_gate,
)
from conclave.engine.orchestrator import _NO_TEST_COMMAND_SUMMARY

# A failed task's checkpoints, each (node_id, status, the failed gate's recorded cause).
_Checkpoints = list[tuple[str, CheckpointStatus, str | None]]
_REVIEW_FAILED: _Checkpoints = [("review", CheckpointStatus.failed, None)]
_RED_GATE: _Checkpoints = [
    ("review", CheckpointStatus.completed, None),
    ("gate", CheckpointStatus.failed, "tests"),
]
_INFRA_GATE: _Checkpoints = [
    ("review", CheckpointStatus.completed, None),
    ("gate", CheckpointStatus.failed, "infra"),
]
_GREEN: _Checkpoints = [
    ("review", CheckpointStatus.completed, None),
    ("gate", CheckpointStatus.completed, None),
]


def _checkpoint(
    node_id: str, status: CheckpointStatus, cause: str | None = None
) -> TaskCheckpoint:
    return TaskCheckpoint(
        task_id="t",
        node_id=node_id,
        status=status,
        artifact={"cause": cause} if cause is not None else {},
        updated_at="2026-01-01T00:00:00Z",
    )


@pytest.mark.parametrize(
    ("cause", "red"),
    [
        (None, True),
        ("tests", True),
        ("infra", False),
        ("no_test_command", False),
        ("operator", False),
    ],
)
def test_only_a_failed_gate_that_ran_the_tests_is_red(cause: str | None, red: bool) -> None:
    """A failed gate without a cause is a row written before causes were recorded: red."""
    assert red_gate(_checkpoint("gate", CheckpointStatus.failed, cause)) is red


def test_a_green_gate_and_other_failed_steps_are_not_red() -> None:
    assert red_gate(_checkpoint("gate", CheckpointStatus.completed)) is False
    assert red_gate(_checkpoint("gate", CheckpointStatus.running)) is False
    assert red_gate(_checkpoint("review", CheckpointStatus.failed, "tests")) is False
    assert red_gate(_checkpoint("developer", CheckpointStatus.failed)) is False


async def _project_id(db: Database, tmp_path: Path) -> str:
    project = await repo.create_project(
        db, name="flow-facts", path=str(tmp_path), default_branch="main"
    )
    return project.id


async def _finished_task(
    db: Database,
    project_id: str,
    summary: str | None,
    checkpoints: _Checkpoints,
    *,
    state: TaskState = TaskState.failed,
) -> Task:
    task = await repo.create_task(
        db, project_id=project_id, request="r", state=TaskState.in_progress
    )
    for node_id, status, cause in checkpoints:
        await repo.save_task_checkpoint(
            db,
            task_id=task.id,
            node_id=node_id,
            attempt=1,
            status=status,
            artifact={"cause": cause} if cause is not None else None,
        )
    await repo.finalize_task(db, task.id, state=state, result_summary=summary)
    finished = await repo.get_task(db, task.id)
    assert finished is not None
    return finished


@pytest.mark.parametrize(
    ("summary", "checkpoints", "quality"),
    [
        (
            "failed (max_retries) after 2 attempt(s); last: rejected by REVIEWER (fail): no tests",
            _REVIEW_FAILED,
            True,
        ),
        ("failed (timeout) after 1 attempt(s)", _RED_GATE, True),
        # The attempts ran out on a bound tighter than max_retries: still a quality failure.
        (
            "failed (review_rounds_max) after 1 attempt(s); stopped by "
            "execution.review_rounds_max=1; last: rejected by REVIEWER (fail): no tests",
            _REVIEW_FAILED,
            True,
        ),
        (
            "failed (max_iterations) after 2 attempt(s); stopped by max_iterations=1 of on_fail "
            "edge e-gate-developer-fail (gate -> developer); last: test gate not green (exit 1)",
            _RED_GATE,
            True,
        ),
        # A gate failed before causes were recorded reads as red.
        (
            "failed (max_retries) after 1 attempt(s); last: gate",
            [("review", CheckpointStatus.completed, None), ("gate", CheckpointStatus.failed, None)],
            True,
        ),
        ("failed (max_retries) after 1 attempt(s); last: infra_timed_out", _INFRA_GATE, False),
        (
            "failed (max_retries) after 2 attempt(s); last: developer agent failed",
            [("developer", CheckpointStatus.failed, None)],
            False,
        ),
        (_NO_TEST_COMMAND_SUMMARY, _REVIEW_FAILED, False),
        ("worktree setup failed (exit 1):\nNo module named pip", [], False),
        ("unhandled exception processing task x", _REVIEW_FAILED, False),
        ("merge conflict into main; branch conclave/x preserved", _GREEN, False),
        # Without a summary, the checkpoints alone decide.
        (None, _RED_GATE, True),
        (None, _INFRA_GATE, False),
    ],
)
async def test_only_a_quality_failure_is_one_the_flow_can_learn_from(
    summary: str | None,
    checkpoints: _Checkpoints,
    quality: bool,
    db: Database,
    tmp_path: Path,
) -> None:
    task = await _finished_task(db, await _project_id(db, tmp_path), summary, checkpoints)

    assert await is_quality_failure(db, task) is quality


@pytest.mark.parametrize("state", [TaskState.done, TaskState.cancelled])
async def test_a_task_that_did_not_fail_is_no_quality_failure(
    state: TaskState, db: Database, tmp_path: Path
) -> None:
    task = await _finished_task(
        db,
        await _project_id(db, tmp_path),
        "failed (max_retries) after 1 attempt(s)",
        _RED_GATE,
        state=state,
    )

    assert await is_quality_failure(db, task) is False


def _verdict(
    verdict: str, *, reason: str = "", source: str = "none", grounded: int = 0
) -> VerdictRow:
    return VerdictRow(
        id="v",
        task_id="t",
        attempt=1,
        agent="security",
        verdict=verdict,
        reason=reason,
        source=source,
        grounded_count=grounded,
        created_at="2026-01-01T00:00:00Z",
    )


@pytest.mark.parametrize(
    ("row", "caught"),
    [
        (_verdict("fail", grounded=1), True),
        (_verdict("block", source="json"), True),
        (_verdict("fail", source="string"), True),
        (_verdict("block", source="operator"), True),
        (_verdict("fail"), False),  # no grounded citation, no structured source
        (_verdict("pass", source="json", grounded=2), False),
        (_verdict("unknown", source="json", grounded=1), False),
        (
            _verdict(
                "fail", reason="[DOWNGRADED from fail: ungrounded citation]", source="json",
                grounded=1,
            ),
            False,
        ),
    ],
)
def test_a_grounded_catch_is_a_fail_or_block_that_stands(row: VerdictRow, caught: bool) -> None:
    assert is_grounded_catch(row) is caught


def test_ensure_reviewer_node_adds_an_optional_reviewer_with_the_given_triggers() -> None:
    graph = workflow_templates()["fast_track"]
    nodes, edges = list(graph.nodes), list(graph.edges)
    assert all(n.agent != "devops" for n in nodes)

    assert ensure_reviewer_node(nodes, edges, "devops", optional=True, triggers=["Dockerfile"])

    devops = next(n for n in nodes if n.id == "devops")
    assert (devops.kind, devops.optional, devops.triggers) == (
        NodeKind.reviewer,
        True,
        ["Dockerfile"],
    )
    into = next(e for e in edges if e.source == "developer" and e.target == "devops")
    assert into.condition == EdgeCondition.on_diff_trigger
    assert any(
        e.source == "devops" and e.target == "developer" and e.condition == EdgeCondition.on_fail
        for e in edges
    )
    assert any(e.source == "devops" and e.target == "gate" for e in edges)
    WorkflowGraph.model_validate(
        {**graph.model_dump(mode="json"), "nodes": nodes, "edges": edges}
    )

    # Required again: it runs on every task, without triggers; then nothing is left to change.
    assert ensure_reviewer_node(nodes, edges, "devops", optional=False)
    devops = next(n for n in nodes if n.id == "devops")
    assert (devops.optional, devops.triggers) == (False, [])
    assert next(
        e for e in edges if e.source == "developer" and e.target == "devops"
    ).condition == EdgeCondition.always
    assert ensure_reviewer_node(nodes, edges, "devops", optional=False) is False


def _node(node_id: str, kind: NodeKind = NodeKind.reviewer, **fields: Any) -> WorkflowNode:
    return WorkflowNode(id=node_id, kind=kind, agent=node_id, **fields)


def test_describe_workflow_changes_lists_each_change_in_a_stable_order() -> None:
    before = WorkflowGraph(
        nodes=[
            _node("developer", NodeKind.developer),
            _node("tester"),
            _node("architect", optional=True),
            _node("legal", enabled=False),
            _node("old"),
        ],
        edges=[
            WorkflowEdge(id="d-t", source="developer", target="tester"),
            WorkflowEdge(
                id="t-d", source="tester", target="developer", condition=EdgeCondition.on_fail
            ),
            WorkflowEdge(
                id="d-a",
                source="developer",
                target="architect",
                condition=EdgeCondition.on_diff_trigger,
            ),
            WorkflowEdge(id="d-o", source="developer", target="old"),
        ],
    )
    after = WorkflowGraph(
        parallel_reviewers=True,
        nodes=[
            _node("developer", NodeKind.developer),
            _node("tester", position_x=999.0),  # layout only: not reported
            _node("architect", triggers=["new_files"]),
            _node("legal"),
            _node("security"),
        ],
        edges=[
            WorkflowEdge(id="d-t", source="developer", target="tester"),
            WorkflowEdge(
                id="t-d",
                source="tester",
                target="developer",
                condition=EdgeCondition.on_fail,
                max_iterations=4,
            ),
            WorkflowEdge(id="d-a", source="developer", target="architect"),
            WorkflowEdge(id="d-s", source="developer", target="security"),
        ],
    )

    expected = [
        "make architect mandatory",
        "change architect: triggers (adds `new_files`)",
        "enable node legal",
        "add reviewer node security (mandatory)",
        "remove node old",
        "edge tester -> developer (on_fail): max_iterations 3 -> 4",
        "edge developer -> architect: on_diff_trigger -> always",
        "add edge developer -> security (always)",
        "remove edge developer -> old (always)",
        "enable parallel reviewers",
    ]
    assert describe_workflow_changes(before, after) == expected
    assert describe_workflow_changes(before, after) == expected  # deterministic
    assert describe_workflow_changes(after, after) == []


def test_a_trigger_change_names_every_trigger_added_and_removed() -> None:
    """A step's new triggers are named in full, however many the step has: the user decides
    on each one added or removed, not on the first few."""
    old = [f"services/s{i}/**" for i in range(20)] + ["Dockerfile"]
    new = [*old[:20], "*.tf", "**/k8s/**"]
    said = "adds `*.tf`, `**/k8s/**`; removes `Dockerfile`; 20 unchanged"
    assert describe_trigger_change(old, new) == said
    assert describe_trigger_change([], ["*.sql"]) == "adds `*.sql`"
    assert describe_trigger_change(["*.sql", "*.py"], ["*.py"]) == "removes `*.sql`; 1 unchanged"
    assert describe_trigger_change(["a/**", "b/**"], ["b/**", "a/**"]) == "reordered"
    # More added than a prompt line shows (8): none is cut.
    many = [f"pkg{i}/**" for i in range(30)]
    assert describe_trigger_change([], many) == "adds " + ", ".join(f"`{t}`" for t in many)

    def graph(triggers: list[str], label: str) -> WorkflowGraph:
        return WorkflowGraph(
            nodes=[
                _node("developer", NodeKind.developer),
                _node("devops", optional=True, triggers=triggers, label=label),
            ],
            edges=[
                WorkflowEdge(
                    id="d-o",
                    source="developer",
                    target="devops",
                    condition=EdgeCondition.on_diff_trigger,
                )
            ],
        )

    assert describe_workflow_changes(graph(old, "Ops"), graph(new, "DevOps")) == [
        f"change devops: label, triggers ({said})"
    ]
