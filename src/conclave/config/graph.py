"""Declarative node-edge workflow graph models and built-in workflow templates."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import TYPE_CHECKING, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .triggers import normalize_triggers

if TYPE_CHECKING:
    from .models import AgentsPolicy

# Every model names its engine: ``claude-code/<model>`` runs on the Claude Code CLI and
# ``opencode/<provider>/<model>`` on opencode with a model provider of the registry (Settings →
# Model providers). Defined here, the config module the others import, so the agent settings, the
# model choices and the workflow nodes share one rule (:func:`check_model`).
CLAUDE_CODE_PREFIX = "claude-code/"
OPENCODE_PREFIX = "opencode/"
# A model provider's registry name: the <provider> of ``opencode/<provider>/<model>``.
PROVIDER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
# A model's id at its provider (vLLM serves ids such as ``Qwen/Qwen3-27B``, so ``/`` is allowed).
PROVIDER_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,159}$")

_MODEL_FORMS = (
    "use claude-code/<model> (e.g. claude-code/claude-opus-5-5) or opencode/<provider>/<model> "
    "(a model of a provider in Settings → Model providers, e.g. opencode/qwen/qwen3.8-27b)"
)


def split_opencode_model(model: str) -> tuple[str, str]:
    """``(provider, model)`` of ``opencode/<provider>/<model>``, else ``ValueError`` naming the
    accepted form. The provider is a registry name (:data:`PROVIDER_NAME_RE`), the model its id at
    that provider (:data:`PROVIDER_MODEL_RE`)."""
    provider, _, name = model.removeprefix(OPENCODE_PREFIX).partition("/")
    if (
        not model.startswith(OPENCODE_PREFIX)
        or not PROVIDER_NAME_RE.match(provider)
        or not PROVIDER_MODEL_RE.match(name)
    ):
        raise ValueError(
            f"model {model!r} is no opencode model: use opencode/<provider>/<model>, where "
            "<provider> is a name of Settings → Model providers (lowercase letters, digits and "
            "-) and <model> one of its models"
        )
    return provider, name


def check_model(model: str) -> str:
    """*model* when it names its engine (``claude-code/<model>`` or
    ``opencode/<provider>/<model>``), else ``ValueError`` naming the accepted forms.
    ``claude-code/default`` is the logged-in Claude Code default. Whether the provider is in the
    registry is checked when a dispatch runs, which fails with ``engine_not_started`` if not."""
    if model.startswith(CLAUDE_CODE_PREFIX):
        return model
    if model.startswith(OPENCODE_PREFIX):
        split_opencode_model(model)
        return model
    raise ValueError(f"model {model!r} names no engine: {_MODEL_FORMS}")


class NodeKind(StrEnum):
    """Execution role of a node in the workflow graph."""

    planner = "planner"
    developer = "developer"
    reviewer = "reviewer"
    gate = "gate"
    merge = "merge"
    custom = "custom"
    # The flow's last step: after each finished task it reasons whether the flow should stay as
    # it is, grow, shrink or is missing something, and proposes a change for the user to decide
    # (engine/flow_review.py). At most one per flow; never optional, no triggers.
    flow_review = "flow_review"


class EdgeCondition(StrEnum):
    """Activation condition for traversing a directed edge."""

    always = "always"
    on_pass = "on_pass"
    on_fail = "on_fail"
    on_diff_trigger = "on_diff_trigger"


class OutputContract(StrEnum):
    """Expected output format from a node execution."""

    text = "text"
    json = "json"
    verdict = "verdict"
    plan = "plan"
    diff = "diff"


class WorkflowNode(BaseModel):
    """A single stage or agent invocation in a workflow graph."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=120)
    kind: NodeKind
    agent: str | None = Field(
        default=None,
        description="Agent persona name from DB (for planner/developer/reviewer/custom).",
    )
    output_contract: OutputContract = OutputContract.text
    prompt_template: str | None = Field(
        default=None,
        description="Optional custom prompt instructions injected into node dispatch.",
    )
    triggers: list[str] = Field(
        default_factory=list,
        description=(
            "When this optional step runs: path patterns the change touches ('frontend/**', "
            "'*.sql', 'Dockerfile') or size rules ('new_files', 'files>5', 'lines>200'); see "
            "config/triggers.py."
        ),
    )
    optional: bool = Field(
        default=False,
        description="If True, the step runs only when one of its triggers matches the change.",
    )
    enabled: bool = Field(default=True)
    position_x: float = Field(default=0.0)
    position_y: float = Field(default=0.0)
    model: str | None = Field(
        default=None,
        description=(
            "Optional per-node model override (claude-code/<model> or "
            "opencode/<provider>/<model>); None inherits."
        ),
    )
    effort: str | None = Field(
        default=None,
        description="Optional per-node reasoning effort/variant override.",
    )
    skills: list[str] = Field(
        default_factory=list,
        description="Per-node skills injected into dispatch.",
    )
    knowledge: list[str] = Field(
        default_factory=list,
        max_length=20,
        description=(
            "Knowledge items (by name) this step adds for its own dispatch, beside those its "
            "agent has: e.g. a release checklist for a release step only."
        ),
    )
    compact_before_start: bool | None = Field(
        default=None,
        description=(
            "Optional per-node compaction of recoverable bulk (diffs, gate/test output). "
            "True or False overrides the agent setting; None inherits it."
        ),
    )
    pause_after: bool = Field(
        default=False,
        description=(
            "If True, pause the task at waiting_for_approval after this node finishes "
            "and wait for operator/MCP approval before advancing."
        ),
    )
    await_human_approval: bool = Field(
        default=False,
        description="Alias for pause_after: wait for human approval after this node finishes.",
    )

    @field_validator("triggers", mode="before")
    @classmethod
    def _triggers(cls, value: object) -> object:
        return normalize_triggers(value)

    @model_validator(mode="after")
    def _flow_review_runs_always(self) -> Self:
        if self.kind == NodeKind.flow_review and (self.optional or self.triggers):
            raise ValueError(
                "a flow review runs after every finished task: it is never optional and has "
                "no triggers"
            )
        return self

    @field_validator("model")
    @classmethod
    def _check_model(cls, value: str | None) -> str | None:
        return None if value is None else check_model(value)

    @model_validator(mode="after")
    def _sync_pause_flags(self) -> Self:
        if self.pause_after or self.await_human_approval:
            self.pause_after = True
            self.await_human_approval = True
        return self


class WorkflowEdge(BaseModel):
    """A directed transition between two workflow nodes."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    source: str = Field(min_length=1, max_length=64)
    target: str = Field(min_length=1, max_length=64)
    condition: EdgeCondition = EdgeCondition.always
    max_iterations: int = Field(
        default=3,
        ge=1,
        le=50,
        description="Bound on retry loopback edges (on_fail).",
    )
    label: str = Field(default="", max_length=80)
    require_human: bool = Field(
        default=False,
        description=(
            "If True, pause on this connector for Human-in-the-Loop approval "
            "before advancing to the target node."
        ),
    )


class WorkflowGraph(BaseModel):
    """Declarative DAG of workflow nodes with bounded retry loopback edges."""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(default=1, ge=1)
    name: str = Field(default="Standard Conclave", max_length=120)
    description: str = Field(
        default="Plan -> Develop -> Grounded Multi-Agent Review -> Green Gate -> Merge",
        max_length=500,
    )
    template_id: str | None = Field(default="standard")
    parallel_reviewers: bool = Field(default=False)
    nodes: list[WorkflowNode] = Field(default_factory=list)
    edges: list[WorkflowEdge] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_topology(self) -> Self:
        node_ids: set[str] = set()
        for node in self.nodes:
            if node.id in node_ids:
                raise ValueError(f"duplicate node id: {node.id!r}")
            node_ids.add(node.id)
        if sum(1 for n in self.nodes if n.kind == NodeKind.flow_review) > 1:
            raise ValueError("a flow has at most one flow review step")

        adj: dict[str, list[str]] = {nid: [] for nid in node_ids}
        for edge in self.edges:
            if edge.source not in node_ids:
                raise ValueError(f"edge {edge.id!r} references unknown source node {edge.source!r}")
            if edge.target not in node_ids:
                raise ValueError(f"edge {edge.id!r} references unknown target node {edge.target!r}")
            if edge.source == edge.target:
                raise ValueError(f"edge {edge.id!r} is a self-loop on node {edge.source!r}")
            if edge.condition != EdgeCondition.on_fail:
                adj[edge.source].append(edge.target)

        # 3-color DFS cycle detection (0=unvisited, 1=visiting, 2=visited) on forward edges
        color: dict[str, int] = dict.fromkeys(node_ids, 0)

        def _visit(nid: str) -> None:
            color[nid] = 1
            for nxt in adj[nid]:
                if color[nxt] == 1:
                    raise ValueError("workflow graph contains a forward cycle")
                if color[nxt] == 0:
                    _visit(nxt)
            color[nid] = 2

        for nid in node_ids:
            if color[nid] == 0:
                _visit(nid)

        return self


_AGENT_LABELS: dict[str, str] = {
    "planner": "Planner",
    "developer": "Developer",
    "tester": "Tester",
    "security": "Security Auditor",
    "reviewer": "Senior Reviewer",
    "architect": "Architect",
    "legal": "Legal & Compliance",
    "risk": "Risk Analyst",
    "performance": "Performance Engineer",
    "devops": "DevOps Engineer",
    "test-architect": "Test Architect",
    "pm": "Product Manager",
    "architect-as-planner": "Architect (Planner)",
    "flow-reviewer": "Flow Review",
}

FLOW_REVIEWER = "flow-reviewer"


def with_flow_review(graph: WorkflowGraph) -> WorkflowGraph:
    """*graph* ending in a flow review step (after its merge step, else its gate), unless it
    has one: how the built-in flows end."""
    if any(n.kind == NodeKind.flow_review for n in graph.nodes):
        return graph
    last = next((n for n in graph.nodes if n.kind == NodeKind.merge), None) or next(
        (n for n in graph.nodes if n.kind == NodeKind.gate), None
    )
    node = WorkflowNode(
        id="flow-review",
        label="Flow Review",
        kind=NodeKind.flow_review,
        agent=FLOW_REVIEWER,
        position_x=(last.position_x + 240.0) if last else 1320.0,
        position_y=last.position_y if last else 220.0,
    )
    edges = list(graph.edges)
    if last is not None:
        edges.append(
            WorkflowEdge(
                id=f"e-{last.id}-flow-review",
                source=last.id,
                target=node.id,
                condition=EdgeCondition.always,
                label="after the task",
            )
        )
    return graph.model_copy(update={"nodes": [*graph.nodes, node], "edges": edges})


def _agent_label(name: str) -> str:
    return _AGENT_LABELS.get(name, name.replace("-", " ").replace("_", " ").title())


def build_default_workflow(
    policy: AgentsPolicy | None = None,
    *,
    parallel_reviewers: bool = False,
) -> WorkflowGraph:
    """Construct the canonical Conclave workflow graph from an :class:`AgentsPolicy`."""
    if policy is None:
        from .models import AgentsPolicy as _AgentsPolicy

        policy = _AgentsPolicy()

    nodes: list[WorkflowNode] = [
        WorkflowNode(
            id="planner",
            label="Planner",
            kind=NodeKind.planner,
            agent="planner",
            output_contract=OutputContract.plan,
            optional=True,
            position_x=80.0,
            position_y=220.0,
        ),
        WorkflowNode(
            id="developer",
            label="Developer",
            kind=NodeKind.developer,
            agent="developer",
            output_contract=OutputContract.diff,
            position_x=300.0,
            position_y=220.0,
        ),
    ]

    edges: list[WorkflowEdge] = [
        WorkflowEdge(
            id="e-planner-developer",
            source="planner",
            target="developer",
            condition=EdgeCondition.always,
        ),
    ]

    seen_reviewers: set[str] = {"planner", "developer", "gate", "merge"}
    reviewer_idx = 0

    for name in policy.mandatory:
        if name in seen_reviewers:
            continue
        seen_reviewers.add(name)
        y_pos = 60.0 + reviewer_idx * 90.0
        reviewer_idx += 1
        nodes.append(
            WorkflowNode(
                id=name,
                label=_agent_label(name),
                kind=NodeKind.reviewer,
                agent=name,
                output_contract=OutputContract.verdict,
                optional=False,
                position_x=560.0,
                position_y=y_pos,
            )
        )
        edges.extend(
            [
                WorkflowEdge(
                    id=f"e-developer-{name}",
                    source="developer",
                    target=name,
                    condition=EdgeCondition.always,
                ),
                WorkflowEdge(
                    id=f"e-{name}-gate",
                    source=name,
                    target="gate",
                    condition=EdgeCondition.on_pass,
                ),
                WorkflowEdge(
                    id=f"e-{name}-developer-fail",
                    source=name,
                    target="developer",
                    condition=EdgeCondition.on_fail,
                    label="retry",
                ),
            ]
        )

    for name, cond in policy.conditional.items():
        if name in seen_reviewers:
            continue
        seen_reviewers.add(name)
        y_pos = 60.0 + reviewer_idx * 90.0
        reviewer_idx += 1
        nodes.append(
            WorkflowNode(
                id=name,
                label=_agent_label(name),
                kind=NodeKind.reviewer,
                agent=name,
                output_contract=OutputContract.verdict,
                optional=True,
                triggers=list(cond.triggers),
                position_x=560.0,
                position_y=y_pos,
            )
        )
        edges.extend(
            [
                WorkflowEdge(
                    id=f"e-developer-{name}",
                    source="developer",
                    target=name,
                    condition=EdgeCondition.on_diff_trigger,
                    label="diff trigger",
                ),
                WorkflowEdge(
                    id=f"e-{name}-gate",
                    source=name,
                    target="gate",
                    condition=EdgeCondition.on_pass,
                ),
                WorkflowEdge(
                    id=f"e-{name}-developer-fail",
                    source=name,
                    target="developer",
                    condition=EdgeCondition.on_fail,
                    label="retry",
                ),
            ]
        )

    nodes.extend(
        [
            WorkflowNode(
                id="gate",
                label="Green Gate",
                kind=NodeKind.gate,
                position_x=840.0,
                position_y=220.0,
            ),
            WorkflowNode(
                id="merge",
                label="Commit & Merge",
                kind=NodeKind.merge,
                position_x=1080.0,
                position_y=220.0,
            ),
        ]
    )

    edges.extend(
        [
            WorkflowEdge(
                id="e-gate-merge",
                source="gate",
                target="merge",
                condition=EdgeCondition.on_pass,
            ),
            WorkflowEdge(
                id="e-gate-developer-fail",
                source="gate",
                target="developer",
                condition=EdgeCondition.on_fail,
                label="fix tests",
            ),
        ]
    )

    return with_flow_review(
        WorkflowGraph(
            name="Standard Conclave",
            description=(
                "Plan -> Develop -> Grounded Multi-Agent Review -> Green Gate -> Merge -> "
                "Flow Review"
            ),
            template_id="standard",
            parallel_reviewers=parallel_reviewers,
            nodes=nodes,
            edges=edges,
        )
    )


def _build_fast_track() -> WorkflowGraph:
    nodes = [
        WorkflowNode(
            id="developer",
            label="Developer",
            kind=NodeKind.developer,
            agent="developer",
            output_contract=OutputContract.diff,
            position_x=160.0,
            position_y=220.0,
        ),
        WorkflowNode(
            id="reviewer",
            label="Senior Reviewer",
            kind=NodeKind.reviewer,
            agent="reviewer",
            output_contract=OutputContract.verdict,
            position_x=440.0,
            position_y=220.0,
        ),
        WorkflowNode(
            id="gate",
            label="Green Gate",
            kind=NodeKind.gate,
            position_x=720.0,
            position_y=220.0,
        ),
        WorkflowNode(
            id="merge",
            label="Commit & Merge",
            kind=NodeKind.merge,
            position_x=980.0,
            position_y=220.0,
        ),
    ]
    edges = [
        WorkflowEdge(
            id="e-developer-reviewer",
            source="developer",
            target="reviewer",
            condition=EdgeCondition.always,
        ),
        WorkflowEdge(
            id="e-reviewer-gate",
            source="reviewer",
            target="gate",
            condition=EdgeCondition.on_pass,
        ),
        WorkflowEdge(
            id="e-reviewer-developer-fail",
            source="reviewer",
            target="developer",
            condition=EdgeCondition.on_fail,
            label="retry",
        ),
        WorkflowEdge(
            id="e-gate-merge",
            source="gate",
            target="merge",
            condition=EdgeCondition.on_pass,
        ),
        WorkflowEdge(
            id="e-gate-developer-fail",
            source="gate",
            target="developer",
            condition=EdgeCondition.on_fail,
            label="fix tests",
        ),
    ]
    return WorkflowGraph(
        name="Fast Track",
        description="Developer -> Senior Reviewer -> Green Gate -> Merge (minimal latency)",
        template_id="fast_track",
        parallel_reviewers=False,
        nodes=nodes,
        edges=edges,
    )


def _build_tdd_loop() -> WorkflowGraph:
    nodes = [
        WorkflowNode(
            id="test-architect",
            label="Test Architect",
            kind=NodeKind.planner,
            agent="test-architect",
            output_contract=OutputContract.plan,
            optional=False,
            position_x=80.0,
            position_y=220.0,
        ),
        WorkflowNode(
            id="developer",
            label="Developer",
            kind=NodeKind.developer,
            agent="developer",
            output_contract=OutputContract.diff,
            position_x=320.0,
            position_y=220.0,
        ),
        WorkflowNode(
            id="tester",
            label="Tester",
            kind=NodeKind.reviewer,
            agent="tester",
            output_contract=OutputContract.verdict,
            position_x=560.0,
            position_y=160.0,
        ),
        WorkflowNode(
            id="reviewer",
            label="Senior Reviewer",
            kind=NodeKind.reviewer,
            agent="reviewer",
            output_contract=OutputContract.verdict,
            position_x=560.0,
            position_y=280.0,
        ),
        WorkflowNode(
            id="gate",
            label="Green Gate",
            kind=NodeKind.gate,
            position_x=840.0,
            position_y=220.0,
        ),
        WorkflowNode(
            id="merge",
            label="Commit & Merge",
            kind=NodeKind.merge,
            position_x=1080.0,
            position_y=220.0,
        ),
    ]
    edges = [
        WorkflowEdge(
            id="e-test-architect-developer",
            source="test-architect",
            target="developer",
            condition=EdgeCondition.always,
        ),
        WorkflowEdge(
            id="e-developer-tester",
            source="developer",
            target="tester",
            condition=EdgeCondition.always,
        ),
        WorkflowEdge(
            id="e-developer-reviewer",
            source="developer",
            target="reviewer",
            condition=EdgeCondition.always,
        ),
        WorkflowEdge(
            id="e-tester-gate",
            source="tester",
            target="gate",
            condition=EdgeCondition.on_pass,
        ),
        WorkflowEdge(
            id="e-tester-developer-fail",
            source="tester",
            target="developer",
            condition=EdgeCondition.on_fail,
            label="retry",
        ),
        WorkflowEdge(
            id="e-reviewer-gate",
            source="reviewer",
            target="gate",
            condition=EdgeCondition.on_pass,
        ),
        WorkflowEdge(
            id="e-reviewer-developer-fail",
            source="reviewer",
            target="developer",
            condition=EdgeCondition.on_fail,
            label="retry",
        ),
        WorkflowEdge(
            id="e-gate-merge",
            source="gate",
            target="merge",
            condition=EdgeCondition.on_pass,
        ),
        WorkflowEdge(
            id="e-gate-developer-fail",
            source="gate",
            target="developer",
            condition=EdgeCondition.on_fail,
            label="fix tests",
        ),
    ]
    return WorkflowGraph(
        name="TDD Loop",
        description=(
            "Test Architect -> Developer -> Tester + Reviewer (parallel) -> Green Gate -> Merge"
        ),
        template_id="tdd_loop",
        parallel_reviewers=True,
        nodes=nodes,
        edges=edges,
    )


def _build_deep_audit() -> WorkflowGraph:
    swarm = ["tester", "security", "reviewer", "architect", "performance", "risk"]
    nodes: list[WorkflowNode] = [
        WorkflowNode(
            id="planner",
            label="Planner",
            kind=NodeKind.planner,
            agent="planner",
            output_contract=OutputContract.plan,
            optional=False,
            position_x=80.0,
            position_y=260.0,
        ),
        WorkflowNode(
            id="developer",
            label="Developer",
            kind=NodeKind.developer,
            agent="developer",
            output_contract=OutputContract.diff,
            position_x=300.0,
            position_y=260.0,
        ),
    ]
    edges: list[WorkflowEdge] = [
        WorkflowEdge(
            id="e-planner-developer",
            source="planner",
            target="developer",
            condition=EdgeCondition.always,
        ),
    ]
    for idx, name in enumerate(swarm):
        nodes.append(
            WorkflowNode(
                id=name,
                label=_agent_label(name),
                kind=NodeKind.reviewer,
                agent=name,
                output_contract=OutputContract.verdict,
                optional=False,
                position_x=560.0,
                position_y=60.0 + idx * 85.0,
            )
        )
        edges.extend(
            [
                WorkflowEdge(
                    id=f"e-developer-{name}",
                    source="developer",
                    target=name,
                    condition=EdgeCondition.always,
                ),
                WorkflowEdge(
                    id=f"e-{name}-gate",
                    source=name,
                    target="gate",
                    condition=EdgeCondition.on_pass,
                ),
                WorkflowEdge(
                    id=f"e-{name}-developer-fail",
                    source=name,
                    target="developer",
                    condition=EdgeCondition.on_fail,
                    label="retry",
                ),
            ]
        )
    nodes.extend(
        [
            WorkflowNode(
                id="gate",
                label="Green Gate",
                kind=NodeKind.gate,
                position_x=840.0,
                position_y=260.0,
            ),
            WorkflowNode(
                id="merge",
                label="Commit & Merge",
                kind=NodeKind.merge,
                position_x=1080.0,
                position_y=260.0,
            ),
        ]
    )
    edges.extend(
        [
            WorkflowEdge(
                id="e-gate-merge",
                source="gate",
                target="merge",
                condition=EdgeCondition.on_pass,
            ),
            WorkflowEdge(
                id="e-gate-developer-fail",
                source="gate",
                target="developer",
                condition=EdgeCondition.on_fail,
                label="fix tests",
            ),
        ]
    )
    return WorkflowGraph(
        name="Deep Audit",
        description=(
            "Planner -> Developer -> Parallel Swarm "
            "[Tester, Security, Reviewer, Architect, Performance, Risk] -> Green Gate -> Merge"
        ),
        template_id="deep_audit",
        parallel_reviewers=True,
        nodes=nodes,
        edges=edges,
    )


def workflow_templates(policy: AgentsPolicy | None = None) -> dict[str, WorkflowGraph]:
    """Return the built-in workflow presets keyed by ``template_id``."""
    return {
        "standard": build_default_workflow(policy),
        "fast_track": with_flow_review(_build_fast_track()),
        "tdd_loop": with_flow_review(_build_tdd_loop()),
        "deep_audit": with_flow_review(_build_deep_audit()),
    }
