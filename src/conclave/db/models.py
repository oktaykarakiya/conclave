"""Domain row models for the persistence layer.

These are distinct from :mod:`conclave.config` models — they represent stored
records (projects, tasks, events, …). JSON columns are parsed on load via
``from_row``.
"""

from __future__ import annotations

import json
import logging
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# A single corrupt row must never 500 a list endpoint or stall the worker's claim loop,
# so from_row decoding degrades gracefully and records the corruption here instead of
# raising it up the stack.
logger = logging.getLogger("conclave.db.models")


class ProjectMode(StrEnum):
    task_queue = "task_queue"
    autonomous_bug_fixer = "autonomous_bug_fixer"


class TaskState(StrEnum):
    inbox = "inbox"  # created, awaiting approval
    approved = "approved"  # ready to run
    in_progress = "in_progress"  # claimed by a worker
    waiting_for_approval = "waiting_for_approval"  # paused at node/connector awaiting human
    done = "done"
    failed = "failed"
    cancelled = "cancelled"
    blocked = "blocked"  # parent task failed, cannot proceed


class TaskOrigin(StrEnum):
    operator = "operator"
    bug_fixer = "bug_fixer"


class CheckpointStatus(StrEnum):
    running = "running"
    waiting_for_approval = "waiting_for_approval"
    completed = "completed"
    failed = "failed"
    skipped = "skipped"


class BugStatus(StrEnum):
    """The 7-state machine the Bug-Fixer controller drives over a candidate.

    The happy path is ``discovered → reproduced → fixing → fixed``; a candidate can
    instead branch off to one of three sinks. ``discovered`` and ``reproduced`` are the
    *actionable* states the controller auto-picks (to reproduce, then to fix); the rest are
    in-progress or terminal. ``declined_needs_human`` is the safe, non-actionable sink a
    corrupt row degrades to in :meth:`BugCandidate.from_row` — it is never auto-picked and
    explicitly routes to a human, mirroring ``TaskState.inbox`` for tasks.
    """

    discovered = "discovered"  # found, awaiting reproduction
    reproduced = "reproduced"  # repro test captured, eligible for an auto-fix attempt
    fixing = "fixing"  # an auto-fix attempt is in flight
    fixed = "fixed"  # terminal: repaired and merged
    dismissed_false_positive = "dismissed_false_positive"  # terminal: not a real bug
    declined_needs_human = "declined_needs_human"  # handed off to a human, never auto-picked
    deferred = "deferred"  # parked for now


class IllegalBugTransition(ValueError):
    """Raised when a bug-candidate status change violates :data:`BUG_STATUS_TRANSITIONS`.

    A ``ValueError`` subclass, so a caller can catch it narrowly or fall back to the broad
    ``ValueError`` net. The Bug-Fixer controller is the sole writer of ``bug_candidates.status``
    and must drive it strictly along the pinned table; an illegal edge is a controller bug, not
    a recoverable runtime condition, so the guard raises rather than silently no-opping the write.
    """


# The pinned 7-state transition table the Bug-Fixer controller drives a candidate along: each
# source state maps to the set of states it may legally advance to, and an empty frozenset marks
# a terminal sink. ``repositories.transition_bug_status`` guards every status write against this
# table, so no caller can shortcut an edge. Reconstructed from the bf-data epic's machine:
#
#   discovered → reproduced → fixing → fixed  (the happy path)
#   fixing → reproduced  (a failed fix attempt falls back to retry)
#   reproduced → declined_needs_human  (fix attempts exhausted → handed to a human)
#   discovered, reproduced → dismissed_false_positive | declined_needs_human | deferred  (sinks)
#   deferred → discovered | reproduced  (un-park back into the actionable pipeline)
#
# fixed, dismissed_false_positive and declined_needs_human are terminal for the controller; a
# human re-opening a declined candidate is a separate operator path, not an automatic edge.
BUG_STATUS_TRANSITIONS: dict[BugStatus, frozenset[BugStatus]] = {
    BugStatus.discovered: frozenset(
        {
            BugStatus.reproduced,
            BugStatus.dismissed_false_positive,
            BugStatus.declined_needs_human,
            BugStatus.deferred,
        }
    ),
    BugStatus.reproduced: frozenset(
        {
            BugStatus.fixing,
            BugStatus.dismissed_false_positive,
            BugStatus.declined_needs_human,
            BugStatus.deferred,
        }
    ),
    BugStatus.fixing: frozenset({BugStatus.fixed, BugStatus.reproduced}),
    BugStatus.fixed: frozenset(),
    BugStatus.dismissed_false_positive: frozenset(),
    BugStatus.declined_needs_human: frozenset(),
    BugStatus.deferred: frozenset({BugStatus.discovered, BugStatus.reproduced}),
}


def _unquote_key(k: str) -> str:
    cleaned = k.strip()
    while len(cleaned) >= 2:
        if (cleaned.startswith('"') and cleaned.endswith('"')) or (
            cleaned.startswith("'") and cleaned.endswith("'")
        ):
            cleaned = cleaned[1:-1].strip()
        elif (cleaned.startswith('\\"') and cleaned.endswith('\\"') and len(cleaned) >= 4) or (
            cleaned.startswith("\\'") and cleaned.endswith("\\'") and len(cleaned) >= 4
        ):
            cleaned = cleaned[2:-2].strip()
        else:
            break
    return cleaned or k


def normalize_dict_keys(value: Any) -> Any:
    """Recursively strip accidental surrounding quotes from dictionary keys."""
    if isinstance(value, dict):
        return {
            (_unquote_key(k) if isinstance(k, str) else k): normalize_dict_keys(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [normalize_dict_keys(item) for item in value]
    return value


def _loads(value: Any, fallback: Any) -> Any:
    """Decode a JSON column, tolerating corruption.

    A malformed ``*_json`` cell falls back to its caller-supplied default (and is logged)
    rather than raising JSONDecodeError out of ``from_row`` — one bad row must not take
    down the whole task/project list endpoint or crash the worker.
    """
    if value is None:
        return fallback
    try:
        return normalize_dict_keys(json.loads(value))
    except (json.JSONDecodeError, TypeError):
        logger.warning("corrupt JSON column, falling back to %r (raw=%r)", fallback, value)
        return fallback


def _enum[E: StrEnum](enum_cls: type[E], value: Any, default: E) -> E:
    """Parse an enum column, tolerating unknown values.

    The mirror of :func:`_loads` for enum columns: an unrecognised stored string (newer
    schema, or genuine corruption) falls back to ``default`` instead of raising ValueError.
    ``default`` is each field's already-declared safe value — notably ``TaskState.inbox``,
    a non-claimable state, so a corrupt task can never be picked up and run.
    """
    try:
        return enum_cls(value)
    except ValueError:
        logger.warning(
            "unknown %s value %r, falling back to %s", enum_cls.__name__, value, default.value
        )
        return default


class Project(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    path: str
    default_branch: str
    mode: ProjectMode = ProjectMode.task_queue
    config: dict[str, Any] = Field(default_factory=dict)
    # The flow a task runs when it names none (a row of project_flows); None: the main flow.
    default_flow: str | None = None
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> Project:
        return cls(
            id=row["id"],
            name=row["name"],
            path=row["path"],
            default_branch=row["default_branch"],
            mode=_enum(ProjectMode, row["mode"], ProjectMode.task_queue),
            config=_loads(row["config_json"], {}),
            default_flow=row["default_flow"] if "default_flow" in row.keys() else None,
            created_at=row["created_at"],
        )


class KnowledgeItem(BaseModel):
    """What a project's agents know: a titled Markdown note for every agent (``agents``
    ``["*"]``) or those named. ``proposed`` items (e.g. a post-mortem's lessons) reach no agent
    until a person approves them."""

    model_config = ConfigDict(extra="forbid")

    project_id: str
    name: str
    title: str
    body: str
    agents: list[str] = Field(default_factory=lambda: ["*"])
    status: Literal["active", "proposed"] = "active"
    source: str = "operator"
    task_id: str | None = None
    created_at: str
    updated_at: str

    def applies_to(self, agent: str) -> bool:
        return "*" in self.agents or agent in self.agents

    @classmethod
    def from_row(cls, row: Any) -> KnowledgeItem:
        agents = _loads(row["agents_json"], ["*"])
        return cls(
            project_id=row["project_id"],
            name=row["name"],
            title=row["title"],
            body=row["body"],
            agents=[a for a in agents if isinstance(a, str)] if isinstance(agents, list) else ["*"],
            status="proposed" if row["status"] == "proposed" else "active",
            source=row["source"],
            task_id=row["task_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class ProjectFlow(BaseModel):
    """A named flow of a project beside its main workflow: a workflow graph a task can run
    (``Task.flow``). The agents are the project's, shared by all its flows."""

    model_config = ConfigDict(extra="forbid")

    project_id: str
    name: str
    description: str = ""
    graph: dict[str, Any]
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> ProjectFlow:
        return cls(
            project_id=row["project_id"],
            name=row["name"],
            description=row["description"],
            graph=_loads(row["graph_json"], {}),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class Task(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    title: str = ""
    request: str
    level: int | None = None
    state: TaskState = TaskState.inbox
    use_planner: bool | None = None
    plan: dict[str, Any] | None = None
    branch: str | None = None
    source_branch: str | None = None
    result_summary: str | None = None
    origin: TaskOrigin = TaskOrigin.operator
    parent_task_id: str | None = None
    # The task it runs after: claimed only once that one is done (and, when it has a change to
    # merge, merged), and blocked when that one fails. An approved planning session chains its
    # tasks so, in plan order.
    after_task_id: str | None = None
    swarm_id: str | None = None
    # The named flow it runs; None: its project's default flow when it runs.
    flow: str | None = None
    created_at: str
    updated_at: str
    # Whether the task's change was merged into its target branch. No column holds it: the
    # task API sets it from the task's events (repositories.with_merged); a row alone reads
    # False.
    merged: bool = False
    # Whether the task waits for a merge: done, not merged, its branch still holding a commit the
    # target lacks. Computed like merged (engine.task_merge.with_merge_state); a row reads False.
    ready_to_merge: bool = False

    @classmethod
    def from_row(cls, row: Any) -> Task:
        up = row["use_planner"]
        keys = row.keys()
        ptid = row["parent_task_id"] if "parent_task_id" in keys else None
        after = row["after_task_id"] if "after_task_id" in keys else None
        sid = row["swarm_id"] if "swarm_id" in keys else None
        sbranch = row["source_branch"] if "source_branch" in keys else None
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            title=row["title"],
            request=row["request"],
            level=row["level"],
            state=_enum(TaskState, row["state"], TaskState.inbox),
            use_planner=None if up is None else bool(up),
            plan=_loads(row["plan_json"], None),
            branch=row["branch"],
            source_branch=sbranch,
            result_summary=row["result_summary"],
            origin=_enum(TaskOrigin, row["origin"], TaskOrigin.operator),
            parent_task_id=ptid,
            after_task_id=after,
            swarm_id=sid,
            flow=row["flow"] if "flow" in keys else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class EventRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    project_id: str | None = None
    task_id: str | None = None
    planning_session_id: str | None = None
    agent: str | None = None
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    ts: str

    @classmethod
    def from_row(cls, row: Any) -> EventRow:
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            task_id=row["task_id"],
            planning_session_id=(
                row["planning_session_id"] if "planning_session_id" in row.keys() else None
            ),
            agent=row["agent"],
            type=row["type"],
            payload=_loads(row["payload_json"], {}),
            ts=row["ts"],
        )


class VerdictRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    task_id: str
    attempt: int
    agent: str
    verdict: str
    reason: str = ""
    source: str = "none"
    grounded_count: int = 0
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> VerdictRow:
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            attempt=row["attempt"],
            agent=row["agent"],
            verdict=row["verdict"],
            reason=row["reason"],
            source=row["source"],
            grounded_count=row["grounded_count"],
            evidence=_loads(row["evidence_json"], []),
            created_at=row["created_at"],
        )


class UsageRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str | None = None
    task_id: str | None = None
    agent: str
    model_reported: str | None = None
    cost_usd: float | None = None
    num_turns: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    ts: str

    @classmethod
    def from_row(cls, row: Any) -> UsageRow:
        keys = row.keys()
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            task_id=row["task_id"],
            agent=row["agent"],
            model_reported=row["model_reported"],
            cost_usd=row["cost_usd"],
            num_turns=row["num_turns"],
            input_tokens=row["input_tokens"] if "input_tokens" in keys else None,
            output_tokens=row["output_tokens"] if "output_tokens" in keys else None,
            cache_read_tokens=row["cache_read_tokens"] if "cache_read_tokens" in keys else None,
            cache_creation_tokens=(
                row["cache_creation_tokens"] if "cache_creation_tokens" in keys else None
            ),
            ts=row["ts"],
        )


class AgentPersona(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str | None = None
    name: str
    role: str
    persona_md: str
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> AgentPersona:
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            name=row["name"],
            role=row["role"],
            persona_md=row["persona_md"],
            created_at=row["created_at"],
        )


class Baseline(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    sha: str
    output: str
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> Baseline:
        return cls(
            project_id=row["project_id"],
            sha=row["sha"],
            output=row["output"],
            created_at=row["created_at"],
        )


class QuarantineEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    pattern: str
    reason: str
    until: str  # YYYY-MM-DD
    created_by: str = "operator"
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> QuarantineEntry:
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            pattern=row["pattern"],
            reason=row["reason"],
            until=row["until"],
            created_by=row["created_by"],
            created_at=row["created_at"],
        )


class BugCandidate(BaseModel):
    """A row in the Bug-Fixer ledger — one suspected bug tracked through :class:`BugStatus`.

    The reproduction artifact (``region`` + ``repro_test_*``), the auto-fix retry count
    (``attempts``), the human-handoff note (``decline_reason``) and the serialized reviewer
    ``consensus`` ride alongside the state so the controller can resume a candidate without
    re-deriving its context.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    fingerprint: str
    file: str | None = None
    symbol: str | None = None
    region: str | None = None
    claim: str
    severity: str | None = None
    status: BugStatus = BugStatus.discovered
    repro_test_path: str | None = None
    repro_test_body: str | None = None
    repro_test_hash: str | None = None
    attempts: int = 0
    decline_reason: str | None = None
    consensus: dict[str, Any] = Field(default_factory=dict)
    task_id: str | None = None
    notes: str | None = None
    discovered_at: str
    last_examined_at: str
    fixed_at: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> BugCandidate:
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            fingerprint=row["fingerprint"],
            file=row["file"],
            symbol=row["symbol"],
            region=row["region"],
            claim=row["claim"],
            severity=row["severity"],
            # A corrupt/unknown status degrades to declined_needs_human, NOT the 'discovered'
            # field default: 'discovered' is auto-picked for reproduction (and onward to a fix),
            # so a corrupt candidate that fell back there would be silently fixed. The safe sink
            # is the non-actionable, human-routed state — the BugStatus mirror of TaskState.inbox.
            status=_enum(BugStatus, row["status"], BugStatus.declined_needs_human),
            repro_test_path=row["repro_test_path"],
            repro_test_body=row["repro_test_body"],
            repro_test_hash=row["repro_test_hash"],
            attempts=row["attempts"],
            decline_reason=row["decline_reason"],
            consensus=_loads(row["consensus_json"], {}),
            task_id=row["task_id"],
            notes=row["notes"],
            discovered_at=row["discovered_at"],
            last_examined_at=row["last_examined_at"],
            fixed_at=row["fixed_at"],
        )


class CoverageRegion(BaseModel):
    """A region of the repo the Bug-Fixer has swept, with the scheduler's ranking fields.

    ``priority`` ranks which region to examine next and ``examined_count`` ages out regions
    already swept many times, so the scheduler can balance breadth against revisiting hot spots.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    region: str
    last_examined_at: str | None = None
    priority: int = 0
    examined_count: int = 0

    @classmethod
    def from_row(cls, row: Any) -> CoverageRegion:
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            region=row["region"],
            last_examined_at=row["last_examined_at"],
            priority=row["priority"],
            examined_count=row["examined_count"],
        )


class TaskCheckpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    node_id: str
    attempt: int = 1
    status: CheckpointStatus = CheckpointStatus.completed
    git_tree_sha: str | None = None
    artifact: dict[str, Any] = Field(default_factory=dict)
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> TaskCheckpoint:
        return cls(
            task_id=row["task_id"],
            node_id=row["node_id"],
            attempt=row["attempt"],
            status=_enum(CheckpointStatus, row["status"], CheckpointStatus.completed),
            git_tree_sha=row["git_tree_sha"],
            artifact=_loads(row["artifact_json"], {}),
            updated_at=row["updated_at"],
        )


class IdempotencyRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    method: str
    path: str
    status_code: int
    response: Any = None
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> IdempotencyRecord:
        return cls(
            key=row["key"],
            method=row["method"],
            path=row["path"],
            status_code=row["status_code"],
            response=_loads(row["response_json"], {}),
            created_at=row["created_at"],
        )


class StoreItemKind(StrEnum):
    """Kinds of reusable items stored in the Global Store."""

    workflow = "workflow"
    agent = "agent"
    config_preset = "config_preset"


class StoreItem(BaseModel):
    """A reusable workflow diagram, agent persona, or config preset in the Global Store."""

    model_config = ConfigDict(extra="forbid")

    id: str
    kind: StoreItemKind
    name: str
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    payload: dict[str, Any] = Field(default_factory=dict)
    built_in: bool = False
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> StoreItem:
        raw_tags = _loads(row["tags_json"], [])
        tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
        raw_payload = _loads(row["payload_json"], {})
        payload = raw_payload if isinstance(raw_payload, dict) else {}
        return cls(
            id=row["id"],
            kind=_enum(StoreItemKind, row["kind"], StoreItemKind.workflow),
            name=row["name"],
            description=row["description"],
            tags=tags,
            payload=payload,
            built_in=bool(row["built_in"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class ProviderModel(BaseModel):
    """One model a registry provider serves: its id there, its limits, its price (USD per
    million tokens: input on a cache miss, input read from the cache, output; ``None``
    unknown) and the reasoning effort levels the endpoint accepts (empty: none)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    context_window: int = 131072
    output_limit: int | None = None
    price_input: float | None = None
    price_cached_input: float | None = None
    price_output: float | None = None
    efforts: list[str] = Field(default_factory=list)


_HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"


class OffPeak(BaseModel):
    """A provider's daily off-peak window, UTC: from ``start`` to ``end`` (``end`` before
    ``start`` crosses midnight) its models' prices are multiplied by ``factor``."""

    model_config = ConfigDict(extra="forbid")

    start: str = Field(pattern=_HHMM)
    end: str = Field(pattern=_HHMM)
    factor: float = Field(gt=0, lt=1)

    def model_post_init(self, _context: Any) -> None:
        if self.start == self.end:
            raise ValueError("the off-peak window's start and end must differ")

    def factor_at(self, minute_of_day: int) -> float:
        """The price factor at *minute_of_day* (UTC, 0-1439): ``factor`` inside the window
        (its start included, its end not), else 1."""
        start = int(self.start[:2]) * 60 + int(self.start[3:])
        end = int(self.end[:2]) * 60 + int(self.end[3:])
        inside = start <= minute_of_day < end if start < end else (
            minute_of_day >= start or minute_of_day < end
        )
        return self.factor if inside else 1.0


class Credential(BaseModel):
    """A credential of the registry (Settings → Credentials): a named secret an agent granted it
    (``grants.credentials``) gets as the environment variable ``env_var``. Its value is a row of
    ``secrets`` and never part of this one: ``has_value`` says whether it has one."""

    model_config = ConfigDict(extra="forbid")

    name: str
    env_var: str
    description: str = ""
    has_value: bool = False
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> Credential:
        return cls(
            name=row["name"],
            env_var=row["env_var"],
            description=row["description"] or "",
            has_value=row["secret_id"] is not None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class McpServer(BaseModel):
    """An MCP server of the registry (Settings → MCP servers) that agents may be granted
    (``grants.mcp_servers``): ``local`` (a command the worker's sandbox runs) or ``remote`` (a
    URL). Its environment and header values name its credentials as ``{env:VAR}``; they hold no
    secret themselves."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    kind: Literal["local", "remote"]
    command: list[str] = Field(default_factory=list)
    url: str = ""
    environment: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    credentials: list[str] = Field(default_factory=list)
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> McpServer:
        def strings(raw: Any) -> list[str]:
            return [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []

        def mapping(raw: Any) -> dict[str, str]:
            if not isinstance(raw, dict):
                return {}
            return {str(k): v for k, v in raw.items() if isinstance(v, str)}

        return cls(
            name=row["name"],
            description=row["description"] or "",
            kind="remote" if row["kind"] == "remote" else "local",
            command=strings(_loads(row["command_json"], [])),
            url=row["url"] or "",
            environment=mapping(_loads(row["environment_json"], {})),
            headers=mapping(_loads(row["headers_json"], {})),
            credentials=strings(_loads(row["credentials_json"], [])),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class ModelProvider(BaseModel):
    """A model provider of the registry (Settings → Model providers): an OpenAI-compatible chat
    completions endpoint that opencode workers use as ``opencode/<name>/<model>``. Its key is a
    row of ``secrets`` and never part of this one: ``has_key`` says whether it has one."""

    model_config = ConfigDict(extra="forbid")

    name: str
    label: str = ""
    protocol: str = "openai-chat"
    base_url: str
    models: list[ProviderModel] = Field(default_factory=list)
    has_key: bool = False
    # Its models' prices are lower in this window (e.g. DeepSeek's off-peak); None: never.
    offpeak: OffPeak | None = None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> ModelProvider:
        raw = _loads(row["models_json"], [])
        models = []
        for item in raw if isinstance(raw, list) else []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                try:
                    models.append(ProviderModel.model_validate(item))
                except ValueError:
                    logger.warning("model provider %s: skipped a stored model", row["name"])
        return cls(
            name=row["name"],
            label=row["label"],
            protocol=row["protocol"],
            base_url=row["base_url"],
            models=models,
            has_key=row["secret_id"] is not None,
            offpeak=_offpeak(row),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


def _offpeak(row: Any) -> OffPeak | None:
    raw = _loads(row["offpeak_json"], None) if "offpeak_json" in row.keys() else None
    if not isinstance(raw, dict):
        return None
    try:
        return OffPeak.model_validate(raw)
    except ValueError:
        logger.warning("model provider %s: skipped a stored off-peak window", row["name"])
        return None


class WorkflowVersionSource(StrEnum):
    """What made a recorded change to a project's workflow."""

    evolver = "evolver"  # the workflow evolver in auto mode
    operator = "operator"  # a person or pilot editing the graph or the config
    template = "template"  # a built-in template or a Store workflow
    revert = "revert"  # a revert to an earlier version
    proposal = "proposal"  # an approved evolver proposal


class WorkflowProposalState(StrEnum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class WorkflowConflictError(ValueError):
    """A workflow change computed from a state that is gone: the live workflow changed since,
    or the proposal was already decided. A ``ValueError``, so an MCP call reports it as a tool
    error; REST answers 409."""


def _graph(value: Any) -> dict[str, Any] | None:
    """Decode a workflow graph column; ``None`` (SQL NULL) is the derived pipeline."""
    graph = _loads(value, None)
    return graph if isinstance(graph, dict) else None


class WorkflowVersion(BaseModel):
    """One recorded change to a project's workflow: the graph before and after it.

    A ``None`` graph is the pipeline derived from the agents policy (no custom workflow).
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    created_at: str
    source: WorkflowVersionSource
    reason: str = ""
    graph_after: dict[str, Any] | None = None
    graph_before: dict[str, Any] | None = None

    @classmethod
    def from_row(cls, row: Any) -> WorkflowVersion:
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            created_at=row["created_at"],
            source=_enum(WorkflowVersionSource, row["source"], WorkflowVersionSource.operator),
            reason=row["reason"],
            graph_after=_graph(row["graph_after_json"]),
            graph_before=_graph(row["graph_before_json"]),
        )


class WorkflowProposal(BaseModel):
    """A change to one flow that its flow review proposes, waiting for the user to approve or
    reject it (never a pilot on its own).

    ``base_graph`` is the flow's graph the change was computed from; approving applies
    ``proposed_graph`` only while the live graph still equals it.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    flow: str = "main"
    created_at: str
    state: WorkflowProposalState = WorkflowProposalState.pending
    reason: dict[str, Any] = Field(default_factory=dict)
    proposed_graph: dict[str, Any]
    base_graph: dict[str, Any]
    decided_at: str | None = None
    decision_reason: str | None = None
    version_id: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> WorkflowProposal:
        raw_reason = _loads(row["reason_json"], {})
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            flow=row["flow"],
            created_at=row["created_at"],
            # An unknown state must never read as pending, or it could be approved.
            state=_enum(WorkflowProposalState, row["state"], WorkflowProposalState.rejected),
            reason=raw_reason if isinstance(raw_reason, dict) else {},
            proposed_graph=_graph(row["proposed_graph_json"]) or {},
            base_graph=_graph(row["base_graph_json"]) or {},
            decided_at=row["decided_at"],
            decision_reason=row["decision_reason"],
            version_id=row["version_id"],
        )


class FlowReviewOutcome(StrEnum):
    """What one run of a flow review concluded."""

    keep = "keep"  # the flow stays as it is
    proposed = "proposed"  # it stored a proposal for the user
    noted = "noted"  # a proposal of this flow waits: it assessed that one, proposed nothing
    suppressed = "suppressed"  # its change is one the user rejected on this graph
    unreadable = "unreadable"  # its answer was not the JSON asked for
    failed = "failed"  # the dispatch failed


class FlowReview(BaseModel):
    """One run of a flow's review step after a finished task. ``detail`` holds what it saw and
    said: ``evidence``, ``changes`` (applied to the proposal), ``dropped`` (refused, with why),
    ``missing`` and, while a proposal waits, ``assessment`` of it."""

    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    flow: str
    task_id: str | None = None
    created_at: str
    outcome: FlowReviewOutcome
    summary: str = ""
    detail: dict[str, Any] = Field(default_factory=dict)
    proposal_id: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> FlowReview:
        detail = _loads(row["detail_json"], {})
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            flow=row["flow"],
            task_id=row["task_id"],
            created_at=row["created_at"],
            outcome=_enum(FlowReviewOutcome, row["outcome"], FlowReviewOutcome.failed),
            summary=row["summary"],
            detail=detail if isinstance(detail, dict) else {},
            proposal_id=row["proposal_id"],
        )


class InteractionLog(BaseModel):
    """A recorded agent/CLI interaction session in the interaction_logs ledger."""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    title: str = ""
    directory: str = ""
    path: str = ""
    slug: str = ""
    model: str = ""
    agent: str = ""
    cost: float = 0.0
    tokens_input: int = 0
    tokens_output: int = 0
    tokens_reasoning: int = 0
    tokens_cache_read: int = 0
    tokens_cache_write: int = 0
    time_created: int = 0
    time_updated: int = 0
    created_at_str: str = ""
    updated_at_str: str = ""
    duration: float = 0.0
    tool_calls_count: int = 0
    message_count: int = 0
    user_prompt: str = ""
    tool_breakdown: dict[str, int] = Field(default_factory=dict)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    project_id: str | None = None
    task_id: str | None = None
    node_id: str | None = None
    source: str = "conclave"

    @classmethod
    def from_row(cls, row: Any) -> InteractionLog:
        raw_breakdown = _loads(row["tool_breakdown"], {})
        tool_breakdown: dict[str, int] = {}
        if isinstance(raw_breakdown, dict):
            for k, v in raw_breakdown.items():
                try:
                    tool_breakdown[str(k)] = int(v)
                except (TypeError, ValueError):
                    tool_breakdown[str(k)] = 0
        raw_messages = _loads(row["messages"], [])
        messages: list[dict[str, Any]] = (
            [m for m in raw_messages if isinstance(m, dict)]
            if isinstance(raw_messages, list)
            else []
        )
        return cls(
            session_id=row["session_id"],
            title=row["title"] or "",
            directory=row["directory"] or "",
            path=row["path"] or "",
            slug=row["slug"] or "",
            model=row["model"] or "",
            agent=row["agent"] or "",
            cost=float(row["cost"] or 0.0),
            tokens_input=int(row["tokens_input"] or 0),
            tokens_output=int(row["tokens_output"] or 0),
            tokens_reasoning=int(row["tokens_reasoning"] or 0),
            tokens_cache_read=int(row["tokens_cache_read"] or 0),
            tokens_cache_write=int(row["tokens_cache_write"] or 0),
            time_created=int(row["time_created"] or 0),
            time_updated=int(row["time_updated"] or 0),
            created_at_str=row["created_at_str"] or "",
            updated_at_str=row["updated_at_str"] or "",
            duration=float(row["duration"] or 0.0),
            tool_calls_count=int(row["tool_calls_count"] or 0),
            message_count=int(row["message_count"] or 0),
            user_prompt=row["user_prompt"] or "",
            tool_breakdown=tool_breakdown,
            messages=messages,
            project_id=row["project_id"],
            task_id=row["task_id"],
            node_id=row["node_id"],
            source=row["source"] or "conclave",
        )

