"""The flow review: a flow's last step, run once after each finished task.

It reads what the flow's recent tasks went through (what changed, which reviewers ran and why,
what they caught, red gates, failures) and judges whether the flow should stay as it is (the
default), grow, shrink, or lacks something. A change it proposes is stored as a proposal of that
flow for the **user** to approve or reject; tasks keep running on the flow as it is meanwhile.
While a proposal of the flow waits, later reviews propose nothing new: each one only says whether
its task supports or contradicts the waiting proposal, which the user sees beside it.

The model never writes a graph. It answers in a small vocabulary of changes (add a reviewer, make
a step required or optional, change when an optional step runs, remove a review step, or name
something missing), and Conclave applies them itself, refusing any change the evidence does not
allow: a step is removed or made optional only after it ran on at least
:data:`MIN_TASKS_TO_REMOVE` of the flow's recent tasks without one grounded catch, the developer,
gate, merge and flow review steps are never touched, and an agent that does not exist is only
named as missing. Every run is recorded (``flow_reviews``) and announced
(``flow_review.completed``).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import (
    FLOW_REVIEWER,
    AgentRole,
    ConclaveConfig,
    EdgeCondition,
    NodeKind,
    WorkflowGraph,
    WorkflowNode,
)
from ..config.triggers import TriggerError, normalize_triggers
from ..db import (
    CheckpointStatus,
    Database,
    FlowReview,
    FlowReviewOutcome,
    Project,
    Task,
    TaskState,
    WorkflowProposal,
    WorkflowProposalState,
)
from ..db import repositories as repo
from ..events import EventBus, EventType
from ..flows import flow_name_of
from .flow_changes import (
    describe_trigger_change,
    describe_workflow_changes,
    ensure_reviewer_node,
    is_grounded_catch,
    is_quality_failure,
    red_gate,
)
from .graph_executor import resolve_workflow
from .project_rules import ProjectRules
from .runner import AgentRunner

logger = logging.getLogger("conclave.engine.flow_review")

EVIDENCE_TASKS = 10  # finished tasks of the flow a review sees, newest first
MIN_TASKS_TO_REMOVE = 5  # tasks a step ran on without a grounded catch before it may go
CHANGES_MAX = 3  # changes one proposal makes at most
REVIEW_PATHS_KEPT = 200  # changed paths a review checkpoint keeps as evidence
_PATHS_SHOWN = 12
_TRIGGERS_SHOWN = 8
_TEXT_MAX = 300
_SUMMARY_MAX = 600
_CORE_KINDS = frozenset({NodeKind.developer, NodeKind.gate, NodeKind.merge, NodeKind.flow_review})
_REVIEW_ROLES = frozenset({AgentRole.mandatory.value, AgentRole.conditional.value})
_BUILT_IN_NON_REVIEWERS = frozenset(
    {"developer", "planner", "pm", "architect-as-planner", "test-architect", "postmortem",
     "repo-analyst", "hunter", "repro", FLOW_REVIEWER}
)


def _clip(text: str, limit: int = _TEXT_MAX) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --- evidence ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRecord:
    """What one finished task of the flow went through, as the review sees it."""

    id: str
    title: str
    outcome: str  # "done" or "failed"
    attempts: int
    paths: tuple[str, ...]
    reviewers: tuple[str, ...]
    triggered_by: dict[str, list[str]]
    catches: dict[str, str]  # reviewer -> its first grounded catch's reason
    red_gate_after_review: bool
    summary: str


@dataclass(frozen=True)
class StepRecord:
    """How a review step of the flow did over the tasks the review sees."""

    node_id: str
    agent: str
    ran: int
    caught: int
    caught_in: tuple[str, ...]


async def task_record(db: Database, task: Task) -> TaskRecord:
    """The :class:`TaskRecord` of *task*, from its checkpoints and verdicts."""
    cps = await repo.list_task_checkpoints(db, task.id)
    attempts = max((cp.attempt for cp in cps), default=0)
    paths: list[str] = []
    reviewers: list[str] = []
    triggered: dict[str, list[str]] = {}
    passed_review: set[int] = set()
    for cp in cps:
        if cp.node_id != "review":
            continue
        if cp.status == CheckpointStatus.completed:
            passed_review.add(cp.attempt)
        art = cp.artifact
        for p in art.get("paths") or []:
            if isinstance(p, str) and p not in paths:
                paths.append(p)
        for r in art.get("pipeline") or []:
            if isinstance(r, str) and r not in reviewers:
                reviewers.append(r)
        tb = art.get("triggered_by")
        if isinstance(tb, dict):
            for agent, hits in tb.items():
                if isinstance(hits, list) and str(agent) not in triggered:
                    triggered[str(agent)] = [str(h) for h in hits][:3]
    red_after_review = any(red_gate(cp) and cp.attempt in passed_review for cp in cps)
    catches: dict[str, str] = {}
    for v in await repo.list_verdicts(db, task.id, limit=200):
        if is_grounded_catch(v) and v.agent not in catches:
            catches[v.agent] = _clip(v.reason or v.verdict, 200)
    return TaskRecord(
        id=task.id,
        title=_clip(task.title or task.request, 120),
        outcome=task.state.value,
        attempts=attempts,
        paths=tuple(paths),
        reviewers=tuple(reviewers),
        triggered_by=triggered,
        catches=catches,
        red_gate_after_review=red_after_review,
        summary=_clip(task.result_summary or "", 200),
    )


async def flow_tasks(
    db: Database, project: Project, flow: str, *, first: Task | None = None
) -> list[Task]:
    """The flow's finished tasks the review sees, newest first, *first* leading: done ones and
    those that failed on quality (their attempts or time ran out at review or a red gate)."""
    out: list[Task] = [first] if first is not None else []
    for t in await repo.list_tasks(db, project.id, limit=EVIDENCE_TASKS * 6):
        if len(out) >= EVIDENCE_TASKS:
            break
        if first is not None and t.id == first.id:
            continue
        if flow_name_of(project, t.flow) != flow:
            continue
        if t.state == TaskState.done or await is_quality_failure(db, t):
            out.append(t)
    return out


def _review_steps(graph: WorkflowGraph) -> list[WorkflowNode]:
    return [
        n for n in graph.nodes if n.kind in (NodeKind.reviewer, NodeKind.custom) and n.enabled
    ]


def step_records(graph: WorkflowGraph, records: list[TaskRecord]) -> dict[str, StepRecord]:
    """For each enabled review step of *graph*: on how many of *records* it ran, and in how
    many it made a grounded catch."""
    out: dict[str, StepRecord] = {}
    for node in _review_steps(graph):
        agent = node.agent or node.id
        ran = [r for r in records if agent in r.reviewers or node.id in r.reviewers]
        caught = [r.id for r in ran if agent in r.catches]
        out[node.id] = StepRecord(node.id, agent, len(ran), len(caught), tuple(caught))
    return out


def _is_optional(graph: WorkflowGraph, node: WorkflowNode) -> bool:
    return node.optional or any(
        e.target == node.id and e.condition == EdgeCondition.on_diff_trigger for e in graph.edges
    )


# --- the prompt -------------------------------------------------------------------------------


def _step_line(graph: WorkflowGraph, node: WorkflowNode) -> str:
    who = f"{node.kind.value}" + (f", agent {node.agent}" if node.agent else "")
    off = "" if node.enabled else " — DISABLED"
    if node.kind in (NodeKind.reviewer, NodeKind.custom, NodeKind.planner):
        if _is_optional(graph, node):
            shown = node.triggers[:_TRIGGERS_SHOWN]
            more = len(node.triggers) - len(shown)
            when = ", ".join(shown) + (f" (+{more} more)" if more > 0 else "")
            runs = f"optional, runs when the change matches: {when or '(no triggers: never)'}"
        else:
            runs = "runs on every task"
        return f"- {node.id} [{who}] {runs}{off}"
    return f"- {node.id} [{who}]{off}"


def _task_line(n: int, r: TaskRecord) -> str:
    shown = list(r.paths[:_PATHS_SHOWN])
    more = len(r.paths) - len(shown)
    changed = ", ".join(shown) + (f" (+{more} more)" if more > 0 else "") or "(no files)"
    reviewers = ", ".join(
        f"{a} ({'; '.join(r.triggered_by[a])})" if a in r.triggered_by else a
        for a in r.reviewers
    ) or "(none)"
    caught = (
        "; ".join(f'{a}: "{why}"' for a, why in r.catches.items()) if r.catches else "nothing"
    )
    attempts = f"{r.attempts} attempt{'s' if r.attempts != 1 else ''}"
    line = (
        f"{n}. task {r.id} \"{r.title}\" — {r.outcome} after {attempts}.\n"
        f"   Changed: {changed}\n   Reviewers: {reviewers}\n   Caught: {caught}\n"
        f"   Tests red after a passing review: {'yes' if r.red_gate_after_review else 'no'}"
    )
    if r.outcome == TaskState.failed.value and r.summary:
        line += f"\n   Failure: {r.summary}"
    return line


_CHANGE_FORMS = """Each change is one of:
{"op": "add_reviewer", "agent": "<agent name>", "triggers": [], "reason": "..."}
   (triggers empty: it reviews every task; else it runs only when one matches)
{"op": "make_required", "node": "<step id>", "reason": "..."}
{"op": "make_optional", "node": "<step id>", "triggers": ["..."], "reason": "..."}
{"op": "set_triggers", "node": "<step id>", "triggers": ["..."], "reason": "..."}
{"op": "remove_step", "node": "<step id>", "reason": "..."}
{"op": "missing", "what": "<what the team lacks that no agent here does>", "reason": "..."}
A trigger is a path pattern the change touches (without "/" a file name in any folder: "*.sql",
"Dockerfile"; with "/" from the repository root: "frontend/**"; "**" spans folders) or a size
rule: "new_files", "files>N", "lines>N"."""


def build_prompt(
    *,
    flow: str,
    graph: WorkflowGraph,
    task: TaskRecord,
    records: list[TaskRecord],
    steps: dict[str, StepRecord],
    candidates: list[tuple[str, str]],
    decided: list[WorkflowProposal],
    pending: WorkflowProposal | None,
) -> str:
    """The flow review's prompt: the flow, the evidence, the rules and the answer's form."""
    parts = [
        f'FLOW REVIEW of the flow "{flow}", after task {task.id} ({task.outcome}).',
        "THE FLOW, as drawn:\n" + "\n".join(_step_line(graph, n) for n in graph.nodes),
    ]
    if steps:
        lines = []
        for s in steps.values():
            where = f" (tasks {', '.join(s.caught_in)})" if s.caught_in else ""
            lines.append(
                f"- {s.node_id}: ran on {s.ran} of {len(records)}, made a grounded catch in "
                f"{s.caught}{where}"
            )
        parts.append(
            f"WHAT EACH REVIEW STEP DID over the last {len(records)} finished tasks of this "
            "flow:\n" + "\n".join(lines)
        )
    parts.append(
        "THE TASKS, newest first (the first is the one that just finished):\n"
        + "\n".join(_task_line(i + 1, r) for i, r in enumerate(records))
    )
    if candidates:
        parts.append(
            "AGENTS THAT COULD REVIEW BUT ARE NOT IN THIS FLOW:\n"
            + "\n".join(f"- {name}: {what}" for name, what in candidates)
        )
    if decided:
        lines = []
        for p in decided:
            said = p.decision_reason
            why = f' — the user said: "{_clip(said, 200)}"' if said else ""
            lines.append(
                f'- {p.state.value}: "{_clip(str(p.reason.get("summary") or ""), 200)}"{why}'
            )
        parts.append("DECISIONS THE USER MADE ON THIS FLOW, newest first:\n" + "\n".join(lines))
    if pending is not None:
        changes = pending.reason.get("changes") or []
        parts.append(
            "A PROPOSAL FOR THIS FLOW WAITS FOR THE USER'S DECISION: "
            f'"{_clip(str(pending.reason.get("summary") or ""), 300)}"\n'
            + "Its changes:\n"
            + "\n".join(f"- {_clip(str(c), 200)}" for c in changes)
            + "\n\nPropose nothing new while it waits. Say only whether the task that just "
            "finished supports it, contradicts it, or says nothing about it. Answer with one "
            "JSON object in a ```json block:\n"
            '{"decision": "assess", "assessment": "supports" or "contradicts" or "neutral", '
            '"summary": "one sentence: why, naming the task"}'
        )
        return "\n\n".join(parts)
    parts.append(
        "RULES\n"
        "1. Keep is the right answer almost always: a flow that works stays as it is.\n"
        "2. Propose a change only with evidence from the tasks above, naming them, and only "
        "when it matters: a defect that reached the tests or failed a task, a step that runs "
        "on changes it cannot judge, or an area that changes often with no step that can "
        "judge it.\n"
        f"3. Removing a step or making it optional needs at least {MIN_TASKS_TO_REMOVE} tasks "
        "above where it ran and caught nothing; Conclave refuses it otherwise.\n"
        "4. Never change the developer, gate, merge or flow review steps.\n"
        "5. Never propose again what the user rejected on this flow.\n"
        f"6. At most {CHANGES_MAX} changes."
    )
    parts.append(
        "ANSWER with one JSON object in a ```json block, nothing else:\n"
        '{"decision": "keep" or "change", "summary": "one or two sentences for the user", '
        '"evidence": ["task <id>: what happened", ...], "changes": [...]}\n'
        "With keep, changes is empty.\n" + _CHANGE_FORMS
    )
    return "\n\n".join(parts)


# --- the answer -------------------------------------------------------------------------------


@dataclass
class FlowAnswer:
    decision: str
    summary: str
    evidence: list[str]
    changes: list[dict[str, Any]]
    assessment: str | None


_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def parse_answer(text: str) -> FlowAnswer | None:
    """The review's JSON answer, or ``None`` when *text* holds none."""
    candidates = [m.group(1) for m in _FENCE.finditer(text)]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for raw in reversed(candidates):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        decision = str(data.get("decision") or "keep").strip().lower()
        changes = data.get("changes")
        evidence = data.get("evidence")
        assessment = data.get("assessment")
        return FlowAnswer(
            decision=decision,
            summary=_clip(str(data.get("summary") or ""), _SUMMARY_MAX),
            evidence=[_clip(str(e)) for e in evidence][:10] if isinstance(evidence, list) else [],
            changes=[c for c in changes if isinstance(c, dict)][:10]
            if isinstance(changes, list)
            else [],
            assessment=str(assessment).strip().lower() if assessment else None,
        )
    return None


# --- applying the changes ---------------------------------------------------------------------


@dataclass
class AppliedChanges:
    graph: WorkflowGraph
    applied: list[dict[str, Any]] = field(default_factory=list)
    dropped: list[dict[str, Any]] = field(default_factory=list)
    missing: list[dict[str, str]] = field(default_factory=list)


def _when(triggers: list[str]) -> str:
    """Every trigger of a step a proposal makes optional: the user decides on all of them (a
    step holds at most ``TRIGGERS_MAX``)."""
    return ", ".join(triggers)


def _find(nodes: list[WorkflowNode], ref: str) -> WorkflowNode | None:
    return next((n for n in nodes if n.id == ref), None) or next(
        (n for n in nodes if n.agent == ref), None
    )


def apply_changes(
    graph: WorkflowGraph,
    changes: list[dict[str, Any]],
    steps: dict[str, StepRecord],
    reviewers: set[str],
) -> AppliedChanges:
    """*graph* with the review's *changes* applied, each refused one in ``dropped`` with why.
    *reviewers* are the agents that may review; *steps* say what each review step did."""
    work = graph.model_copy(deep=True)
    nodes, edges = list(work.nodes), list(work.edges)
    dev_id = next((n.id for n in nodes if n.kind == NodeKind.developer), "developer")
    gate_id = next((n.id for n in nodes if n.kind == NodeKind.gate), "gate")
    out = AppliedChanges(graph=graph)

    def drop(change: dict[str, Any], why: str) -> None:
        out.dropped.append({"change": {k: change.get(k) for k in ("op", "node", "agent")},
                            "why": why})

    def may_go(node: WorkflowNode) -> str | None:
        rec = steps.get(node.id)
        if rec is None or node.kind not in (NodeKind.reviewer, NodeKind.custom):
            return "only a review step can be removed or made optional by a proposal"
        if rec.caught:
            return f"{node.id} made a grounded catch in {rec.caught} of the tasks seen"
        if rec.ran < MIN_TASKS_TO_REMOVE:
            return (
                f"{node.id} ran on {rec.ran} of the tasks seen; it may go only after "
                f"{MIN_TASKS_TO_REMOVE} without a catch"
            )
        return None

    for change in changes:
        if len(out.applied) >= CHANGES_MAX:
            drop(change, f"at most {CHANGES_MAX} changes per proposal")
            continue
        op = str(change.get("op") or "").strip()
        reason = _clip(str(change.get("reason") or ""))
        try:
            triggers = normalize_triggers(
                [str(t) for t in change.get("triggers") or [] if isinstance(t, str)]
            )
        except TriggerError as exc:
            drop(change, f"its triggers are not valid: {exc}")
            continue
        if op == "missing":
            what = _clip(str(change.get("what") or ""), 200)
            if what:
                out.missing.append({"what": what, "reason": reason})
            continue
        if op == "add_reviewer":
            agent = str(change.get("agent") or "").strip()
            if agent not in reviewers:
                if agent:
                    out.missing.append(
                        {"what": f"a reviewer {agent!r} (no such agent: create it first)",
                         "reason": reason}
                    )
                else:
                    drop(change, "it names no agent")
                continue
            existing = _find(nodes, agent)
            if existing is not None and existing.enabled and (
                _is_optional(work, existing) == bool(triggers)
            ) and (not triggers or existing.triggers == triggers):
                drop(change, f"{agent} is in the flow already")
                continue
            ensure_reviewer_node(
                nodes, edges, agent, optional=bool(triggers), triggers=triggers or None,
                dev_id=dev_id, gate_id=gate_id,
            )
            runs = f"only when the change matches {_when(triggers)}" if triggers else (
                "on every task"
            )
            text = (
                f"Run the reviewer {agent} {runs}"
                if existing is not None
                else f"Add the reviewer {agent}, running {runs}"
            )
            out.applied.append(
                {"op": op, "agent": agent, "triggers": triggers, "reason": reason, "text": text}
            )
            continue
        ref = str(change.get("node") or change.get("agent") or "").strip()
        node = _find(nodes, ref)
        if node is None:
            drop(change, f"the flow has no step {ref!r}")
            continue
        if node.kind in _CORE_KINDS:
            drop(change, f"{node.id} is a {node.kind.value} step, which a proposal never changes")
            continue
        agent = node.agent or node.id
        # What the step was, as ensure_reviewer_node changes the node itself.
        triggers_before, enabled_before = list(node.triggers), node.enabled
        if op == "make_required":
            if not _is_optional(work, node) and node.enabled:
                drop(change, f"{node.id} runs on every task already")
                continue
            ensure_reviewer_node(nodes, edges, agent, optional=False, dev_id=dev_id,
                                 gate_id=gate_id)
        elif op in ("make_optional", "set_triggers"):
            if not triggers:
                drop(change, "an optional step needs triggers")
                continue
            if op == "make_optional":
                if _is_optional(work, node):
                    drop(change, f"{node.id} is optional already")
                    continue
                why = may_go(node)
                if why:
                    drop(change, why)
                    continue
            elif not _is_optional(work, node):
                drop(change, f"{node.id} runs on every task: make it optional instead")
                continue
            elif enabled_before and set(triggers) == set(triggers_before):
                drop(change, f"{node.id} runs on these triggers already")
                continue
            ensure_reviewer_node(nodes, edges, agent, optional=True, triggers=triggers,
                                 dev_id=dev_id, gate_id=gate_id)
        elif op == "remove_step":
            why = may_go(node)
            if why:
                drop(change, why)
                continue
            nodes = [n for n in nodes if n.id != node.id]
            edges = [e for e in edges if node.id not in (e.source, e.target)]
        else:
            drop(change, f"unknown change {op!r}")
            continue
        text = {
            "make_required": f"Run {node.id} on every task",
            "make_optional": f"Run {node.id} only when the change matches {_when(triggers)}",
            "set_triggers": (
                f"Run {node.id} only when the change matches: "
                + describe_trigger_change(triggers_before, triggers)
                if enabled_before
                else f"Run {node.id} again, only when the change matches {_when(triggers)}"
            ),
            "remove_step": f"Remove the step {node.id}",
        }[op]
        out.applied.append(
            {"op": op, "node": node.id, "triggers": triggers, "reason": reason, "text": text}
        )
        work = work.model_copy(update={"nodes": nodes, "edges": edges})

    if out.applied:
        out.graph = WorkflowGraph.model_validate(
            {
                **graph.model_dump(mode="json"),
                "version": graph.version + 1,
                "nodes": [n.model_dump(mode="json") for n in nodes],
                "edges": [e.model_dump(mode="json") for e in edges],
            }
        )
    return out


# --- running it -------------------------------------------------------------------------------


async def _reviewer_agents(db: Database, project_id: str) -> tuple[set[str], dict[str, str]]:
    """The agents that may review (built-in reviewers, and the project's own agents), and a
    one-line description of each."""
    names: set[str] = set()
    about: dict[str, str] = {}
    for a in await repo.list_agents(db, project_id):
        if a.name in _BUILT_IN_NON_REVIEWERS:
            continue
        if a.role in _REVIEW_ROLES or a.project_id is not None:
            names.add(a.name)
            first = next((ln.lstrip("# ").strip() for ln in a.persona_md.splitlines()
                          if ln.strip()), a.name)
            about[a.name] = _clip(first, 100)
    return names, about


async def run_flow_review(
    db: Database,
    bus: EventBus,
    runner: AgentRunner,
    *,
    project: Project,
    config: ConclaveConfig,
    flow: str,
    task: Task,
    node: WorkflowNode,
    cwd: Path,
    rules: ProjectRules | None = None,
) -> FlowReview:
    """Run the flow review step *node* of *flow* after *task* finished, record it, and store a
    proposal when it makes one. *config* is the project's config with *flow* applied."""
    graph = resolve_workflow(config)
    tasks = await flow_tasks(db, project, flow, first=task)
    records = [await task_record(db, t) for t in tasks]
    steps = step_records(graph, records)
    reviewers, about = await _reviewer_agents(db, project.id)
    in_flow = {n.agent for n in graph.nodes if n.agent} | {n.id for n in graph.nodes}
    candidates = sorted((name, about[name]) for name in reviewers - in_flow)
    pending = await repo.pending_workflow_proposal(db, project.id, flow)
    decided = [
        p
        for p in await repo.list_workflow_proposals(db, project.id, flow=flow, limit=10)
        if p.state != WorkflowProposalState.pending
    ][:5]
    prompt = build_prompt(
        flow=flow, graph=graph, task=records[0], records=records, steps=steps,
        candidates=candidates, decided=decided, pending=pending,
    )
    result = await runner.run(
        agent=node.agent or FLOW_REVIEWER,
        prompt=prompt,
        task_id=task.id,
        worktree=cwd,
        node_id=node.id,
        model_override=node.model,
        effort_override=node.effort,
        project_rules=rules,
    )

    detail: dict[str, Any] = {"tasks_seen": len(records)}
    outcome: FlowReviewOutcome
    summary = ""
    proposal_id: str | None = None
    answer = parse_answer(result.text) if result.ok else None
    if not result.ok:
        outcome, summary = FlowReviewOutcome.failed, _clip(result.error or "the dispatch failed")
    elif answer is None:
        outcome = FlowReviewOutcome.unreadable
        summary = "The answer held no JSON object; the flow stays as it is."
        detail["answer"] = _clip(result.text, 1000)
    elif pending is not None:
        outcome, summary, proposal_id = FlowReviewOutcome.noted, answer.summary, pending.id
        assessment = answer.assessment if answer.assessment in (
            "supports", "contradicts", "neutral"
        ) else "neutral"
        detail["assessment"] = assessment
    else:
        detail["evidence"] = answer.evidence
        summary = answer.summary
        applied = (
            apply_changes(graph, answer.changes, steps, reviewers)
            if answer.decision == "change"
            else AppliedChanges(graph=graph)
        )
        detail.update(dropped=applied.dropped, missing=applied.missing)
        if not applied.applied:
            outcome = FlowReviewOutcome.keep
        else:
            described = [str(a["text"]) for a in applied.applied]
            reason = {
                "summary": summary,
                "evidence": answer.evidence,
                "changes": described,
                "graph_changes": describe_workflow_changes(graph, applied.graph),
                "ops": applied.applied,
                "missing": applied.missing,
                "dropped": applied.dropped,
                "task_id": task.id,
                "tasks_seen": len(records),
            }
            proposal, created = await repo.add_workflow_proposal(
                db,
                project_id=project.id,
                flow=flow,
                reason=reason,
                proposed_graph=applied.graph.model_dump(mode="json"),
                base_graph=graph.model_dump(mode="json"),
            )
            detail["changes"] = described
            proposal_id = proposal.id
            if created:
                outcome = FlowReviewOutcome.proposed
                await bus.emit(
                    type=EventType.workflow_evolution_proposed,
                    project_id=project.id,
                    task_id=task.id,
                    payload={
                        "proposal_id": proposal.id,
                        "flow": flow,
                        "summary": summary,
                        "changes": described,
                        "needs": "the user's decision",
                    },
                )
            elif proposal.state == WorkflowProposalState.rejected:
                outcome = FlowReviewOutcome.suppressed
            else:
                # Another review of this flow stored a proposal meanwhile: this one waits too.
                outcome = FlowReviewOutcome.noted
                detail["assessment"] = "supports" if proposal.proposed_graph == (
                    applied.graph.model_dump(mode="json")
                ) else "neutral"

    review = await repo.add_flow_review(
        db,
        project_id=project.id,
        flow=flow,
        task_id=task.id,
        outcome=outcome,
        summary=summary,
        detail=detail,
        proposal_id=proposal_id,
    )
    await bus.emit(
        type=EventType.flow_review_completed,
        project_id=project.id,
        task_id=task.id,
        agent=node.agent or FLOW_REVIEWER,
        payload={
            "review_id": review.id,
            "flow": flow,
            "outcome": outcome.value,
            "summary": summary,
            "proposal_id": proposal_id,
            "missing": detail.get("missing", []),
        },
    )
    return review
