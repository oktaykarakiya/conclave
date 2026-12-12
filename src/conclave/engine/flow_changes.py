"""Changes to a project's flows: describing them, applying a proposal the user approved (only
while the flow is still the graph it was computed from), and reverting the main flow to a
recorded version. The flow review step (engine/flow_review.py) makes the proposals; the user
decides them. The facts it reads about a finished task live here too (a red gate, a grounded
catch, a quality failure).
"""

from __future__ import annotations

import logging
import re
from typing import Any

from ..config import (
    ConclaveConfig,
    EdgeCondition,
    NodeKind,
    OutputContract,
    WorkflowEdge,
    WorkflowGraph,
    WorkflowNode,
    build_default_workflow,
    graph_edit_lock,
    resolve_project_config,
    save_project_workflow,
)
from ..config.graph import _agent_label
from ..config.models import _DEFAULT_CONDITIONAL
from ..db import (
    CheckpointStatus,
    Database,
    Project,
    Task,
    TaskCheckpoint,
    TaskState,
    VerdictRow,
    WorkflowConflictError,
    WorkflowProposal,
    WorkflowProposalState,
    WorkflowVersion,
    WorkflowVersionSource,
)
from ..db import repositories as repo
from ..events import EventBus, EventType
from ..flows import MAIN_FLOW, check_graph

logger = logging.getLogger("conclave.engine.flow_changes")

# Longest reason a workflow version or proposal decision accepts from an operator.
REASON_MAX_CHARS = 2000

# How a failed task's summary begins when its attempts ran out (max_retries, or the tighter
# review_rounds_max or an on_fail edge's max_iterations) or its wall-clock budget did (timeout);
# Orchestrator._finish_failure is its only writer (and of "failed (developer_blocked) after",
# which this leaves out).
_ATTEMPTS_RAN_OUT = re.compile(
    r"failed \((?:max_retries|review_rounds_max|max_iterations|timeout)\) after "
)


def red_gate(cp: TaskCheckpoint) -> bool:
    """Whether *cp* is a gate that ran the tests and found them red.

    A failed gate records its ``cause``: ``tests``, ``infra``, ``no_test_command`` or
    ``operator``. One without a cause (written before causes were recorded) reads as red.
    """
    return (
        cp.node_id == "gate"
        and cp.status == CheckpointStatus.failed
        and cp.artifact.get("cause") in (None, "tests")
    )


async def is_quality_failure(db: Database, task: Task) -> bool:
    """Whether *task* failed on quality, which the workflow can learn from: it ended ``failed``
    because its attempts or its time ran out, and an attempt failed at review or at a red test
    gate. A task without a summary is judged by its checkpoints alone. Any other failure (no
    test command, a failed setup, an unhandled exception, a commit or merge failure, attempts
    that failed only on infra gate runs or developer dispatch errors, a developer that stopped
    blocked for input it lacked) is not."""
    if task.state != TaskState.failed:
        return False
    if task.result_summary and _ATTEMPTS_RAN_OUT.match(task.result_summary) is None:
        return False
    return any(
        (cp.node_id == "review" and cp.status == CheckpointStatus.failed) or red_gate(cp)
        for cp in await repo.list_task_checkpoints(db, task.id)
    )


def is_grounded_catch(verdict_row: VerdictRow) -> bool:
    """Return ``True`` when *verdict_row* is a grounded ``fail`` or ``block`` catch."""
    if verdict_row.verdict not in ("fail", "block"):
        return False
    if "DOWNGRADED" in (verdict_row.reason or ""):
        return False
    return verdict_row.grounded_count > 0 or verdict_row.source in (
        "json",
        "string",
        "operator",
    )


def ensure_reviewer_node(
    nodes: list[WorkflowNode],
    edges: list[WorkflowEdge],
    agent_name: str,
    *,
    optional: bool,
    triggers: list[str] | None = None,
    dev_id: str = "developer",
    gate_id: str = "gate",
) -> bool:
    """Ensure reviewer *agent_name* exists in *nodes*/*edges*, enabled, with the requested
    optionality: an optional one runs on *triggers* (else the ones it has, else the built-in
    policy's for that agent, else ``files>3``). Returns ``True`` if the graph was mutated.
    """
    mutated = False
    existing = next(
        (n for n in nodes if n.id == agent_name or n.agent == agent_name),
        None,
    )
    target_id = existing.id if existing is not None else agent_name
    default_triggers = (
        list(triggers)
        if triggers
        else list(_DEFAULT_CONDITIONAL.get(agent_name, ["files>3"]))
    )

    if existing is not None:
        if not existing.enabled:
            existing.enabled = True
            mutated = True
        if existing.optional != optional:
            existing.optional = optional
            mutated = True
        if optional and (triggers and existing.triggers != list(triggers)):
            existing.triggers = list(triggers)
            mutated = True
        elif optional and not existing.triggers:
            existing.triggers = default_triggers
            mutated = True
        if not optional and existing.triggers:
            existing.triggers = []
            mutated = True
    else:
        nodes.append(
            WorkflowNode(
                id=agent_name,
                label=_agent_label(agent_name),
                kind=NodeKind.reviewer,
                agent=agent_name,
                output_contract=OutputContract.verdict,
                optional=optional,
                enabled=True,
                triggers=default_triggers if optional else [],
                position_x=560.0,
                position_y=60.0 + len(nodes) * 85.0,
            )
        )
        mutated = True

    target_cond = EdgeCondition.on_diff_trigger if optional else EdgeCondition.always
    dev_exists = any(n.id == dev_id for n in nodes)
    gate_exists = any(n.id == gate_id for n in nodes)

    if dev_exists:
        dev_edge = next(
            (
                e
                for e in edges
                if e.source == dev_id
                and e.target == target_id
                and e.condition != EdgeCondition.on_fail
            ),
            None,
        )
        if dev_edge is not None:
            if dev_edge.condition != target_cond:
                dev_edge.condition = target_cond
                dev_edge.label = "diff trigger" if optional else ""
                mutated = True
        else:
            edges.append(
                WorkflowEdge(
                    id=f"e-{dev_id}-{target_id}",
                    source=dev_id,
                    target=target_id,
                    condition=target_cond,
                    label="diff trigger" if optional else "",
                )
            )
            mutated = True

        fail_edge = next(
            (
                e
                for e in edges
                if e.source == target_id
                and e.target == dev_id
                and e.condition == EdgeCondition.on_fail
            ),
            None,
        )
        if fail_edge is None:
            edges.append(
                WorkflowEdge(
                    id=f"e-{target_id}-{dev_id}-fail",
                    source=target_id,
                    target=dev_id,
                    condition=EdgeCondition.on_fail,
                    label="retry",
                )
            )
            mutated = True

    if gate_exists:
        gate_edge = next(
            (
                e
                for e in edges
                if e.source == target_id
                and e.target == gate_id
                and e.condition != EdgeCondition.on_fail
            ),
            None,
        )
        if gate_edge is None:
            edges.append(
                WorkflowEdge(
                    id=f"e-{target_id}-{gate_id}",
                    source=target_id,
                    target=gate_id,
                    condition=EdgeCondition.on_pass,
                )
            )
            mutated = True

    return mutated


def _active_graph(config: ConclaveConfig) -> WorkflowGraph:
    """The graph a project runs: its workflow, else the one derived from its agents policy."""
    return config.workflow or build_default_workflow(
        config.agents,
        parallel_reviewers=config.execution.parallel_reviewers,
    )


# Node fields a change summary names when they change (positions are layout, not behaviour).
_DESCRIBED_NODE_FIELDS: tuple[str, ...] = (
    "label",
    "kind",
    "agent",
    "output_contract",
    "prompt_template",
    "triggers",
    "model",
    "effort",
    "skills",
    "compact_before_start",
    "pause_after",
)


def _node_mode(node: WorkflowNode) -> str:
    return "optional, diff-triggered" if node.optional else "mandatory"


def _edge_text(edge: WorkflowEdge) -> str:
    return f"{edge.source} -> {edge.target} ({edge.condition.value})"


def describe_trigger_change(before: list[str], after: list[str]) -> str:
    """What changing a step's triggers from *before* to *after* does, naming every trigger
    added and removed (a step holds at most ``TRIGGERS_MAX``, so nothing is cut) and counting
    the ones kept: ``adds `*.tf`, `k8s/`; removes `Dockerfile`; 3 unchanged``. The same set
    in another order is ``reordered``."""
    added = [t for t in after if t not in before]
    removed = [t for t in before if t not in after]
    if not added and not removed:
        return "reordered"
    parts = [f"{verb} {', '.join(f'`{t}`' for t in names)}"
             for verb, names in (("adds", added), ("removes", removed)) if names]
    kept = len(after) - len(added)
    if kept:
        parts.append(f"{kept} unchanged")
    return "; ".join(parts)


def describe_workflow_changes(before: WorkflowGraph, after: WorkflowGraph) -> list[str]:
    """Readable lines for what turning *before* into *after* changes, in a stable order:
    nodes in graph order (added or changed, then removed), then edges likewise, then
    graph-wide flags. A node's changed triggers are named (:func:`describe_trigger_change`).
    Node positions and the graph version are not reported."""
    changes: list[str] = []
    old_nodes = {n.id: n for n in before.nodes}
    new_ids = {n.id for n in after.nodes}
    for node in after.nodes:
        old_node = old_nodes.get(node.id)
        if old_node is None:
            changes.append(f"add {node.kind.value} node {node.id} ({_node_mode(node)})")
            continue
        if old_node.enabled != node.enabled:
            changes.append(f"{'enable' if node.enabled else 'disable'} node {node.id}")
        if old_node.optional != node.optional:
            changes.append(f"make {node.id} {_node_mode(node)}")
        fields = [
            f"triggers ({describe_trigger_change(old_node.triggers, node.triggers)})"
            if f == "triggers"
            else f
            for f in _DESCRIBED_NODE_FIELDS
            if getattr(old_node, f) != getattr(node, f)
        ]
        if fields:
            changes.append(f"change {node.id}: {', '.join(fields)}")
    changes.extend(f"remove node {n.id}" for n in before.nodes if n.id not in new_ids)

    old_edges = {e.id: e for e in before.edges}
    new_edge_ids = {e.id for e in after.edges}
    for edge in after.edges:
        old_edge = old_edges.get(edge.id)
        if old_edge is None:
            changes.append(f"add edge {_edge_text(edge)}")
            continue
        if (old_edge.source, old_edge.target) != (edge.source, edge.target):
            changes.append(f"reroute edge {_edge_text(old_edge)} to {_edge_text(edge)}")
        elif old_edge.condition != edge.condition:
            changes.append(
                f"edge {edge.source} -> {edge.target}: "
                f"{old_edge.condition.value} -> {edge.condition.value}"
            )
        if old_edge.max_iterations != edge.max_iterations:
            changes.append(
                f"edge {_edge_text(edge)}: max_iterations "
                f"{old_edge.max_iterations} -> {edge.max_iterations}"
            )
        if old_edge.require_human != edge.require_human:
            changes.append(
                f"edge {_edge_text(edge)}: "
                f"{'require' if edge.require_human else 'no longer require'} human approval"
            )
    changes.extend(
        f"remove edge {_edge_text(e)}" for e in before.edges if e.id not in new_edge_ids
    )

    if before.parallel_reviewers != after.parallel_reviewers:
        changes.append(
            f"{'enable' if after.parallel_reviewers else 'disable'} parallel reviewers"
        )
    return changes


def _reason(given: str | None, default: str) -> str:
    """The operator's reason verbatim when given, else *default*."""
    return given if given and given.strip() else default


def _workflow_state(config: ConclaveConfig) -> dict[str, Any]:
    return {
        "workflow": _active_graph(config).model_dump(mode="json"),
        "is_custom": config.workflow is not None,
    }


async def _emit_workflow_changed(
    db: Database, bus: EventBus, project_id: str, state: dict[str, Any]
) -> None:
    await bus.emit(type=EventType.workflow_updated, project_id=project_id, payload=state)
    project = await repo.get_project(db, project_id)
    if project is not None:
        await bus.emit(
            type=EventType.project_updated,
            project_id=project_id,
            payload={"project": project.model_dump(mode="json")},
        )


async def _compare_and_apply(
    db: Database,
    project_id: str,
    graph: dict[str, Any],
    *,
    base: dict[str, Any],
    source: WorkflowVersionSource,
    reason: str,
    approves_proposal: str | None = None,
    decision_reason: str | None = None,
) -> tuple[WorkflowVersion | None, ConclaveConfig]:
    """Apply *graph* to the main flow only while it still equals *base*, the graph the change
    was computed from; otherwise raise :class:`WorkflowConflictError` and change nothing.

    The comparison and the write run under the graph edit lock, so no other workflow write
    lands between them (and none undoes this one from a read taken before it).
    """
    async with graph_edit_lock(db):
        project = await repo.get_project(db, project_id)
        if project is None:
            raise ValueError(f"project not found: {project_id}")
        live = _active_graph(await resolve_project_config(db, project)).model_dump(mode="json")
        if live != base:
            raise WorkflowConflictError(
                "the flow main changed since this proposal was made; reject it, and the next "
                "flow review proposes again on the flow as it is"
            )
        resolved, version = await save_project_workflow(
            db,
            project,
            graph,
            source=source,
            reason=reason,
            approves_proposal=approves_proposal,
            decision_reason=decision_reason,
            graph_locked=True,
        )
    return version, resolved


async def _apply_to_named_flow(
    db: Database, project: Project, proposal: WorkflowProposal, decision_reason: str | None
) -> dict[str, Any]:
    """Apply an approved proposal to its named flow, only while that flow still equals the
    graph the proposal was computed from (checked and written under the graph edit lock)."""
    async with graph_edit_lock(db):
        flow = await repo.get_flow(db, project.id, proposal.flow)
        if flow is None:
            raise WorkflowConflictError(f"the flow {proposal.flow} no longer exists")
        if flow.graph != proposal.base_graph:
            raise WorkflowConflictError(
                f"the flow {proposal.flow} changed since this proposal was made; reject it, and "
                "the next flow review proposes again on the flow as it is"
            )
        config = await resolve_project_config(db, project)
        graph = check_graph(config, proposal.proposed_graph)
        if not await repo.apply_flow_proposal(
            db,
            project.id,
            proposal.flow,
            graph,
            proposal_id=proposal.id,
            decision_reason=decision_reason,
        ):
            raise WorkflowConflictError(f"workflow proposal {proposal.id} is no longer pending")
    return {"workflow": graph, "is_custom": True, "flow": proposal.flow}


async def revert_workflow(
    db: Database,
    bus: EventBus,
    project: Project,
    version: WorkflowVersion,
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    """Restore the graph *version* recorded after its change (``None``: the derived pipeline)
    as a new ``revert`` version; history is never deleted. Restoring the graph the project
    already has records nothing and returns ``changed: false``."""
    resolved, new_version = await save_project_workflow(
        db,
        project,
        version.graph_after,
        source=WorkflowVersionSource.revert,
        reason=_reason(reason, f"revert to version {version.id}"),
    )
    state = _workflow_state(resolved)
    if new_version is not None:
        await _emit_workflow_changed(db, bus, project.id, state)
    return {
        "changed": new_version is not None,
        "reverted_to": version.id,
        "version": new_version.model_dump(mode="json") if new_version is not None else None,
        **state,
    }


async def decide_workflow_proposal(
    db: Database,
    bus: EventBus,
    project: Project,
    proposal: WorkflowProposal,
    *,
    approve: bool,
    reason: str | None = None,
) -> dict[str, Any]:
    """Approve or reject a pending proposal on the user's word; *reason* is recorded as the
    decision reason.

    Approving applies the proposed graph to the proposal's flow and marks the proposal approved
    in the same transaction, only while that flow still equals the graph the proposal was
    computed from: for main as a ``proposal`` version (revertible), for a named flow in place.
    Rejecting leaves the flow as it is (and the same change is not proposed again on it). A
    proposal that is no longer pending, or a flow that changed, raises
    :class:`WorkflowConflictError`.
    """
    if proposal.state != WorkflowProposalState.pending:
        raise WorkflowConflictError(
            f"workflow proposal {proposal.id} is already {proposal.state.value}"
        )
    decision_reason = reason if reason and reason.strip() else None
    if not approve:
        if not await repo.reject_workflow_proposal(
            db, proposal.id, decision_reason=decision_reason
        ):
            raise WorkflowConflictError(f"workflow proposal {proposal.id} is no longer pending")
        rejected = await repo.get_workflow_proposal(db, proposal.id)
        return {
            "decision": "reject",
            "proposal": rejected.model_dump(mode="json") if rejected is not None else None,
            "version": None,
        }

    if proposal.flow != MAIN_FLOW:
        state = await _apply_to_named_flow(db, project, proposal, decision_reason)
        await bus.emit(
            type=EventType.workflow_updated,
            project_id=project.id,
            payload={**state, "proposal_id": proposal.id},
        )
        approved = await repo.get_workflow_proposal(db, proposal.id)
        return {
            "decision": "approve",
            "proposal": approved.model_dump(mode="json") if approved is not None else None,
            "version": None,
            **state,
        }

    summary = str(proposal.reason.get("summary") or "")
    version, resolved = await _compare_and_apply(
        db,
        project.id,
        proposal.proposed_graph,
        base=proposal.base_graph,
        source=WorkflowVersionSource.proposal,
        reason=_reason(reason, f"approved proposal {proposal.id}: {summary}".rstrip(": ")),
        approves_proposal=proposal.id,
        decision_reason=decision_reason,
    )
    state = _workflow_state(resolved)
    await _emit_workflow_changed(db, bus, project.id, state)
    approved = await repo.get_workflow_proposal(db, proposal.id)
    return {
        "decision": "approve",
        "proposal": approved.model_dump(mode="json") if approved is not None else None,
        "version": version.model_dump(mode="json") if version is not None else None,
        **state,
    }


AWAITING_PROPOSALS_MAX = 20  # pending flow proposals a project status lists


async def awaiting_user(db: Database, project_id: str) -> dict[str, Any]:
    """What waits for the user's decision in *project_id*: its pending flow proposals, newest
    first (at most :data:`AWAITING_PROPOSALS_MAX`), each its ``proposal_id``, ``flow`` and
    reason ``summary``. The project status answers it alike over MCP and REST."""
    waiting = await repo.list_workflow_proposals(
        db, project_id, state=WorkflowProposalState.pending, limit=AWAITING_PROPOSALS_MAX
    )
    return {
        "flow_proposals": [
            {"proposal_id": w.id, "flow": w.flow, "summary": w.reason.get("summary")}
            for w in waiting
        ],
    }
