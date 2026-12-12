"""Request/response models for the web API."""

from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, Field, field_validator

from ..config import WorkflowGraph
from ..db import ProjectMode, StoreItemKind
from ..db.database import SQLITE_INT_MAX
from ..db.planning_models import MAX_PLANNING_ROUNDS
from ..engine.workflow_evolver import REASON_MAX_CHARS


class ProjectCreate(BaseModel):
    name: str
    path: str
    default_branch: str = "main"
    workflow_template: str | None = None
    config_preset: str | None = None
    max_parallel_tasks: int | None = Field(default=None, ge=1, le=16)
    # The green gate, stored as the project's execution settings (config.attach_gate_settings
    # validates them, the same for conclave_attach_project); None inherits.
    baseline_test_command: str | None = Field(
        default=None,
        strict=True,
        description="The gate's test command (execution.baseline_test_command).",
    )
    setup_command: str | None = Field(
        default=None,
        strict=True,
        description="Run once per worktree before any agent (execution.setup_command).",
    )
    allow_no_test_command: bool | None = Field(
        default=None,
        strict=True,
        description="Run tasks without a test gate (execution.allow_no_test_command).",
    )


class ProjectModeUpdate(BaseModel):
    mode: ProjectMode


class ConfigPatch(BaseModel):
    config: dict[str, Any] = Field(default_factory=dict)
    unset: list[str] = Field(
        default_factory=list,
        max_length=100,
        description=(
            "Dotted paths (e.g. 'agent_overrides.reviewer.model') removed from the target layer "
            "before config is applied, so they inherit again."
        ),
    )
    default_branch: str | None = None
    name: str | None = None
    apply_to_all_projects: bool = Field(
        default=False,
        description=(
            "Global patches only: also remove the patched and unset keys from every project's "
            "stored delta, so every project inherits the new global value."
        ),
    )
    reason: str | None = Field(
        default=None,
        max_length=REASON_MAX_CHARS,
        description="Recorded on the workflow version when this write changes a workflow.",
    )


class WorkflowUpdate(BaseModel):
    workflow: WorkflowGraph | None = None
    template_id: str | None = None
    reason: str | None = Field(
        default=None,
        max_length=REASON_MAX_CHARS,
        description="Recorded on the workflow version this change creates.",
    )


class WorkflowEvolveInput(BaseModel):
    task_id: str | None = None
    gate_failed_after_review: bool = False
    task_failed: bool = False
    apply: bool = Field(
        default=False,
        description="Apply the change now as a workflow version instead of following the mode.",
    )
    reason: str | None = Field(
        default=None,
        max_length=REASON_MAX_CHARS,
        description="Recorded on the version when applied, else kept as the proposal's note.",
    )


class WorkflowDecisionInput(BaseModel):
    """Optional body of a workflow revert or a proposal approve/reject."""

    reason: str | None = Field(default=None, max_length=REASON_MAX_CHARS)


class TaskCreate(BaseModel):
    request: str
    title: str = ""
    use_planner: bool | None = None
    auto_approve: bool = False
    source_branch: str | None = None
    # The project's flow it runs (main or a named one); None: the project's default.
    flow: str | None = Field(default=None, max_length=48)


class SteerInput(BaseModel):
    """Operator guidance injected into an in-progress task's next dispatch."""

    message: str = Field(min_length=1, description="Guidance to inject into the next dispatch")
    node_id: str | None = None
    edge_id: str | None = None


class NodeCompleteInput(BaseModel):
    """Complete, approve, or override a workflow node or HITL connector."""

    status: str = Field(default="completed")
    message: str | None = None
    verdict: str | None = None
    output: str | None = None
    edge_id: str | None = None
    attempt: int | None = Field(default=None, ge=0, le=SQLITE_INT_MAX)


class HitlToggleInput(BaseModel):
    """Arm or disarm a Human-in-the-Loop pause on a node or edge for a task."""

    target_id: str = Field(min_length=1)
    enabled: bool = True


class QuarantineInput(BaseModel):
    pattern: str
    reason: str
    until: str  # YYYY-MM-DD

    @field_validator("until")
    @classmethod
    def _validate_until_date(cls, v: str) -> str:
        """Reject non-ISO dates so the stored string always parses as YYYY-MM-DD."""
        try:
            date.fromisoformat(v)
        except ValueError as exc:
            raise ValueError(
                f"until must be a valid YYYY-MM-DD date, got: {v!r}"
            ) from exc
        return v


class AgentUpsert(BaseModel):
    role: str = "conditional"
    persona_md: str
    project_id: str | None = None


class PlanningSessionCreate(BaseModel):
    title: str = ""
    prompt: str
    max_rounds: int = Field(default=5, ge=1, le=MAX_PLANNING_ROUNDS)


class PlanningMessageInput(BaseModel):
    content: str


class StoreItemUpsert(BaseModel):
    kind: StoreItemKind
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    payload: dict[str, Any]


class StoreInstallInput(BaseModel):
    item_id: str | None = None
    kind: StoreItemKind | None = None
    name: str | None = None


class SwarmUnitInput(BaseModel):
    title: str = ""
    request: str = Field(min_length=1)
    use_planner: bool | None = False


class SwarmCreateInput(BaseModel):
    units: list[SwarmUnitInput] = Field(default_factory=list)
    prompt: str | None = None
    concurrency: int = Field(default=4, ge=1, le=16)
    auto_approve: bool = True


class PaginationParams(BaseModel):
    """Shared pagination model for list endpoints (DoS hardening — WEB-1).

    Every unbounded list endpoint accepts these query params; the repo layer
    translates them into ``LIMIT ? OFFSET ?`` clauses. When omitted, the
    defaults cap the response so a single request can never balloon memory.
    """

    limit: int = Field(50, ge=1, le=500, description="Max items per page")
    offset: int = Field(0, ge=0, le=SQLITE_INT_MAX, description="Items to skip")
