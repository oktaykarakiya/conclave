"""Typed configuration models for Conclave.

These Pydantic models are the single source of truth for both built-in defaults
(instantiate with no args) and the resolved, validated shape the engine reads.
Overrides are stored sparsely (per-project, per-agent) and deep-merged onto these
defaults by :mod:`conclave.config.resolver`. The models' JSON Schema drives the
web UI's config forms, so the UI is the sole editor — no hand-edited YAML.
"""

from __future__ import annotations

import os
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

from ..home import conclave_home
from .graph import WorkflowGraph, check_model
from .triggers import normalize_triggers


class Effort(StrEnum):
    """Reasoning-effort tiers, ordered low < medium < high < xhigh < max."""

    low = "low"
    medium = "medium"
    high = "high"
    xhigh = "xhigh"
    max = "max"


class AgentRole(StrEnum):
    """How an agent participates in the pipeline."""

    planning = "planning"  # runs before the developer (planner, pm, architect-as-planner)
    developer = "developer"  # implements changes
    mandatory = "mandatory"  # always reviews (tester, security, reviewer)
    conditional = "conditional"  # reviews only when diff triggers fire
    analyst = "analyst"  # repo intelligence
    hunter = "hunter"  # bug discovery (Phase 2)
    repro = "repro"  # reproduction gate: prove a candidate with a failing test (Phase 2)
    postmortem = "postmortem"  # failure analysis


class ArgMode(StrEnum):
    """How an Engine Profile expresses model/effort to the ``claude`` CLI.

    - ``inherit``: pass nothing → use the host's logged-in default (the unset case).
    - ``flag``: append ``--model``/``--effort`` (native Claude / Anthropic-direct).
    - ``env``: route via ``ANTHROPIC_*`` / ``CLAUDE_CODE_*`` env vars (e.g. DeepSeek).
    """

    inherit = "inherit"
    flag = "flag"
    env = "env"


class Verdict(StrEnum):
    """Possible review outcomes.

    ``decline`` (abstain — "do not auto-fix, edge-case risk") powers the bug-fixer's
    consensus mechanism; ``unknown`` is the post-grounding downgrade target.
    """

    pass_ = "pass"
    fail = "fail"
    block = "block"
    decline = "decline"
    unknown = "unknown"


class DeclineConsensus(StrEnum):
    """Threshold required for the team to refuse (decline) a bug fix."""

    all_mandatory = "all_mandatory"  # every mandatory agent must concur (default)
    majority = "majority"  # a simple majority of voting agents
    any_two = "any_two"  # at least two agents concur


class AgentSettings(BaseModel):
    """Per-agent execution settings (the layer resolved per dispatch)."""

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    model: str | None = Field(
        default="claude-code/claude-opus-5-5",
        description=(
            "Model identifier, naming its engine: claude-code/<model> runs on the Claude Code "
            "CLI (e.g. claude-code/claude-sonnet-5-5, or the CLI's aliases claude-code/opus, "
            "sonnet, haiku; claude-code/default, or None, is the logged-in Claude Code default), "
            "opencode/<provider>/<model> on opencode in the worker sandbox, with a model of a "
            "provider in Settings → Model providers (e.g. opencode/qwen/qwen3.8-27b). Defaults "
            "to claude-code/claude-opus-5-5."
        ),
    )
    effort: Effort | None = Field(
        default=None,
        description=(
            "Reasoning effort tier. None = auto: xhigh on Claude Code. A level the model does "
            "not support is clamped to the nearest one it does (the lower one on a tie)."
        ),
    )
    skills: list[str] = Field(
        default_factory=list,
        description="Skills or capability instructions injected into the agent system prompt.",
    )
    compact_before_start: bool | None = Field(
        default=None,
        description=(
            "True fits this agent's recoverable bulk (diffs, gate/test and setup output) to "
            "context.compaction_max_chars per block; False keeps context.bulk_max_chars; None "
            "inherits (agent_overrides, then agent_defaults, then context.compaction_enabled). "
            "The task request, plan, feedback and steer are never cut."
        ),
    )
    timeout_minutes: int = Field(default=120, ge=1, le=600)
    max_retries: int = Field(default=3, ge=1, le=50)
    engine_profile: str = Field(
        default="system-default",
        description="Name of the Engine Profile to dispatch under.",
    )
    grants: AgentGrants = Field(
        default_factory=lambda: AgentGrants(),
        description=(
            "What the agent may use beyond its worktree and its model: credentials, MCP "
            "servers, folders, network. Nothing by default."
        ),
    )

    @field_validator("model")
    @classmethod
    def _check_model(cls, value: str | None) -> str | None:
        return None if value is None else check_model(value)


# Folders of the operator's home that hold logins and keys: no tool folder is one of them, inside
# one or holds one (``execution.sandbox_tool_paths``).
SECRET_HOME_FOLDERS = (
    ".ssh",
    ".gnupg",
    ".pki",
    ".config",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".password-store",
    ".mozilla",
    ".claude",
    ".local/share/keyrings",
    ".local/share/opencode",
)


def refused_tool_path(path: Path, *, home: Path, conclave_home: Path) -> str | None:
    """Why the worker sandbox must not show the folder *path* (absolute, normalized), or
    ``None``: the whole system, the operator's home folder or one of its parents, Conclave's own
    folder (its database holds the provider keys) or a folder of logins and keys
    (:data:`SECRET_HOME_FOLDERS`), or a folder that holds one of them (pure)."""
    if path == Path(path.anchor):
        return "the whole file system"
    if home.is_relative_to(path):
        return "your home folder"
    if conclave_home.is_relative_to(path) or path.is_relative_to(conclave_home):
        return "Conclave's own folder, whose database holds the provider keys"
    for name in SECRET_HOME_FOLDERS:
        secret = home / name
        if secret.is_relative_to(path) or path.is_relative_to(secret):
            return f"~/{name}, which holds logins or keys"
    return None


def _check_tool_path(value: str) -> str:
    if not value.startswith(("/", "~")):
        raise ValueError(f"sandbox tool path {value!r} must be absolute (start with / or ~)")
    path = Path(os.path.normpath(os.path.expanduser(value)))
    shown = refused_tool_path(path, home=Path.home(), conclave_home=conclave_home())
    if shown is not None:
        raise ValueError(
            f"sandbox tool path {value!r} is refused: it would show every sandboxed worker "
            f"{shown}. Name the tool's own folder (e.g. "
            "~/.local/share/fnm/node-versions/v24.21.0/installation)"
        )
    return value


# One folder the worker sandbox shows read-only (``execution.sandbox_tool_paths``).
SandboxToolPath = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=500),
    AfterValidator(_check_tool_path),
]


# A name in the credential or MCP server registry (Settings → Credentials, MCP servers).
GrantName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$"),
]
MAX_GRANTS = 20


def _check_granted_folder(value: str) -> str:
    if not value.startswith(("/", "~")):
        raise ValueError(f"granted folder {value!r} must be absolute (start with / or ~)")
    path = Path(os.path.normpath(os.path.expanduser(value)))
    shown = refused_tool_path(path, home=Path.home(), conclave_home=conclave_home())
    if shown is not None:
        raise ValueError(
            f"granted folder {value!r} is refused: it would show the agent {shown}. Name the "
            "folder the agent needs itself"
        )
    return value


class FolderGrant(BaseModel):
    """A folder of this computer an agent's sandbox shows (``grants.folders``)."""

    model_config = ConfigDict(extra="forbid")

    path: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=500),
        AfterValidator(_check_granted_folder),
    ]
    writable: bool = Field(default=False, description="Writable; else read-only.")


class AgentGrants(BaseModel):
    """What one agent may use beyond its worktree and its model (each agent starts with nothing):
    credentials and MCP servers of their registries, folders of this computer, and its network.
    """

    model_config = ConfigDict(extra="forbid")

    credentials: list[GrantName] = Field(
        default_factory=list,
        max_length=MAX_GRANTS,
        description=(
            "Credentials (Settings → Credentials) given to the agent's worker as their "
            "environment variables. The worker's commands can read them."
        ),
    )
    mcp_servers: list[GrantName] = Field(
        default_factory=list,
        max_length=MAX_GRANTS,
        description=(
            "MCP servers (Settings → MCP servers) the agent may use, with the credentials they "
            "name. opencode workers only; a Claude Code worker gets none."
        ),
    )
    folders: list[FolderGrant] = Field(
        default_factory=list,
        max_length=MAX_GRANTS,
        description=(
            "Folders of this computer the agent's sandbox shows, read-only unless writable. A "
            "worker outside the sandbox (Claude Code with execution.sandbox_claude_code off) "
            "reaches every folder anyway."
        ),
    )
    network: Literal["isolated", "host"] | None = Field(
        default=None,
        description=(
            "The agent's sandbox network, over execution.sandbox_network: isolated (the "
            "internet, nothing of this computer) or host (this computer's network too). None "
            "keeps the project's."
        ),
    )

    @field_validator("credentials", "mcp_servers")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))


# The built-in value of ``execution.sandbox_claude_code``: Claude Code workers in the worker
# sandbox. Read at each validation (the test suite runs Claude Code on the host unless a test
# turns the sandbox on).
SANDBOX_CLAUDE_CODE_BUILTIN = True


class ExecutionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_branch: str = Field(default="main", description="Integration branch tasks merge into.")
    branch_prefix: str = Field(default="conclave/", description="Per-task branch name prefix.")
    wall_clock_budget_minutes: int = Field(
        default=720, ge=0, description="Hard cap on a single task's retry loop. 0 disables."
    )
    quota_retry_minutes: int = Field(
        default=15,
        ge=1,
        le=1440,
        description=(
            "How long a dispatch waits before trying again when an engine refuses it for a usage "
            "limit or balance without saying when the limit resets. With a reset time it waits "
            "until then (plus a minute)."
        ),
    )
    review_rounds_max: int = Field(default=20, ge=1, le=50)
    parallel_reviewers: bool = Field(default=False)
    max_parallel_tasks: int = Field(
        default=1,
        ge=1,
        le=16,
        description=(
            "Maximum number of concurrent tasks (isolated worktree sessions) a project worker "
            "may execute in parallel. 1 enforces single-flight execution; >1 enables Swarm "
            "parallelism across dedicated worktrees."
        ),
    )
    stop_on_failure: bool = Field(default=False)
    auto_merge: bool = Field(
        default=False,
        description=(
            "Merge a green task into the target branch automatically. Off: the task ends done "
            "on its committed branch, and a human or pilot merges it (conclave_merge_task)."
        ),
    )
    worker_isolation: bool = Field(
        default=True,
        description=(
            "Run Claude Code workers without the host's own agent setup: no MCP servers, no "
            "user-level settings (nor the plugins and hooks they enable), no skills or slash "
            "commands, no auto-memory. Only the built-in tools a coding task needs (none that "
            "message other sessions, schedule agents, send notifications, start workflows or "
            "leave the worktree) and no background tasks: long commands run in the foreground, "
            "up to the agent's timeout. The repository's project and local settings still apply. "
            "Outside the worker sandbox (sandbox_claude_code off) the worker's commands run as "
            "the operator and can read the operator's other files."
        ),
    )
    sandbox_claude_code: bool = Field(
        default_factory=lambda: SANDBOX_CLAUDE_CODE_BUILTIN,
        json_schema_extra={"default": True},
        description=(
            "Run Claude Code workers in the worker sandbox, as every opencode worker runs, and "
            "with them the task's setup and test commands: the system folders, the task's "
            "worktree, the sandbox tool folders and a private home of the project; the "
            "operator's home folder (keys, logins, other repositories) and Conclave's own folder "
            "are hidden. They log in with the Claude Code token of Settings → Claude Code login "
            "(made by `claude setup-token`), never with the operator's own login; without one "
            "a dispatch does not start. Off: Claude Code workers and their tasks' commands run "
            "on the host as the operator. Projects attached before this setting existed keep it "
            "off until it is switched on."
        ),
    )
    sync_conclave_dir: bool = Field(
        default=True,
        description=(
            "Keep the repository's .conclave/ folder in step with the project's knowledge, "
            "named flows, project agents and settings: Conclave commits each change to the "
            "target branch itself (one small commit, never pushed), so a reinstall restores "
            "them from the repository. Never secrets or run history."
        ),
    )
    sandbox_tool_paths: list[SandboxToolPath] = Field(
        default_factory=list,
        max_length=20,
        description=(
            "Folders the worker sandbox shows read-only, for tools installed outside the system "
            "folders (/usr, /etc, /opt), e.g. ~/.local/share/fnm/node-versions/v24.21.0/"
            "installation for node. Each folder's bin (or the folder itself, when it has none) "
            "goes on the sandbox's PATH. The sandbox runs every opencode worker, every Claude "
            "Code worker under sandbox_claude_code, and the setup and test commands of their "
            "tasks: the home folder and everything else outside the system folders, the task's "
            "worktree and these folders is hidden. Refused: /, the home folder or a parent of "
            "it, Conclave's own folder and folders of logins and keys (~/.ssh, ~/.config, ...)."
        ),
    )
    sandbox_network: Literal["isolated", "host"] = Field(
        default="isolated",
        description=(
            "The worker sandbox's network. isolated (built-in): its own network, through passt's "
            "pasta: the internet (the model API, package registries) and DNS, nothing of this "
            "computer (Conclave's API, local databases, any service on its loopback). host: this "
            "computer's network, its local services and Conclave's API included, for a "
            "project whose tests need a local service. A daemon bound to another address than "
            "the loopback (CONCLAVE_HOST) may still be reached through it, as from the LAN."
        ),
    )
    setup_command: str | None = Field(
        default=None,
        description=(
            "Provisioning command run ONCE per worktree before any agent, e.g. to build a "
            "virtualenv and install deps. Agents and the green-gate then share this environment, "
            "so reviewer checks match the gate. None => no provisioning."
        ),
    )
    baseline_test_command: str | None = Field(
        default=None,
        description="Test command for the baseline snapshot. None => use learned repo command.",
    )
    require_full_green: bool = Field(
        default=True, description="Require zero failing suites (minus governed Quarantine)."
    )
    allow_no_test_command: bool = Field(
        default=False,
        description=(
            "Run tasks without a test gate when no test command resolves. When false (and "
            "require_full_green is on) such a task fails before any agent runs."
        ),
    )
    test_integrity: Literal["block", "warn", "off"] = Field(
        default="block",
        description=(
            "Flag pre-existing tests a change deletes, removes or skips to the reviewers. block: "
            "a flagged change is never auto-merged; warn: flag only; off: no check."
        ),
    )
    setup_timeout_seconds: int = Field(
        default=900,
        ge=1,
        description="Timeout in seconds for the setup_command provisioning step.",
    )
    retention_events_max: int = Field(
        default=10_000,
        ge=100,
        description=(
            "Maximum number of recent events to retain per project before GC prunes older rows. "
            "A DELETE subquery keeps the highest-id rows; when the count is below this cap the "
            "DELETE is cheap (no rows match)."
        ),
    )


class ExperimentalSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    structured_verdicts: bool = True
    grounding_checks: bool = True
    cross_attempt_memory: bool = True
    cross_attempt_memory_entries: int = Field(default=5, ge=0, le=50)
    persistent_baseline_cache: bool = True
    planner_enabled: bool = True
    auto_planner_char_threshold: int = Field(
        default=0,
        ge=0,
        description=(
            "Minimum request length (chars) that runs the optional planner node. 0 plans every "
            "task; a task's use_planner wins either way."
        ),
    )
    post_mortem_enabled: bool = True
    workflow_evolution: Literal["off", "suggest", "auto"] = Field(
        default="suggest",
        description=(
            "What the evolver does after each task. suggest: store a proposal for a person to "
            "approve; a rejected proposal is not proposed again until the workflow changes. "
            "auto: apply the change (recorded as a workflow version); off: nothing."
        ),
    )


class ContextSettings(BaseModel):
    """Limits on the recoverable bulk placed in agent prompts.

    Irreplaceable content (the task request, the plan, reviewer feedback, operator steer) is
    never cut. Only recoverable bulk is fitted: the current and previous diffs, and gate/test
    and setup output. A fitted block keeps its head and tail and says what was omitted and how
    to get the rest.
    """

    model_config = ConfigDict(extra="forbid")

    compaction_enabled: bool = Field(
        default=False,
        description=(
            "Fit every agent's recoverable bulk to compaction_max_chars (opt-in for "
            "small-context models). An explicit compact_before_start overrides this per agent."
        ),
    )
    compaction_max_chars: int = Field(
        default=60_000,
        ge=1_000,
        le=2_000_000,
        description="Per-block budget for recoverable bulk when compaction is on for an agent.",
    )
    bulk_max_chars: int = Field(
        default=200_000,
        ge=1_000,
        le=2_000_000,
        description="Per-block safety ceiling for recoverable bulk when compaction is off.",
    )


_DEFAULT_IGNORE_PATTERNS = [
    "node_modules",
    "vendor",
    "dist",
    "build",
    "*.min.js",
    "*.lock",
    ".git",
    ".venv",
]


class LevelConditions(BaseModel):
    """Heuristic thresholds that classify a task into a planning level (0-4)."""

    model_config = ConfigDict(extra="forbid")

    min_chars: int = Field(default=0, ge=0, description="Minimum request length in characters.")
    max_chars: int | None = Field(
        default=None, description="Maximum request length (None = unbounded)."
    )
    required_keywords: list[str] = Field(
        default_factory=list, description="Keywords that must appear in the request."
    )
    file_count_estimate: int | None = Field(
        default=None, description="Estimated files touched (None = not used for classification)."
    )


class L2Settings(BaseModel):
    """Enhanced one-shot planning: acceptance criteria + risk assessment."""

    model_config = ConfigDict(extra="forbid")

    require_acceptance_criteria: bool = Field(default=True)
    require_risk_assessment: bool = Field(default=True)


class L3Settings(BaseModel):
    """Multi-stage planning: PRD-lite → architecture note → stories."""

    model_config = ConfigDict(extra="forbid")

    produce_prd: bool = Field(default=True)
    produce_arch_note: bool = Field(default=True)
    decompose_into_stories: bool = Field(default=True)


class L4Settings(BaseModel):
    """Epic-level planning: decompose into child tasks re-queued in the task system."""

    model_config = ConfigDict(extra="forbid")

    auto_create_children: bool = Field(default=True)
    max_child_tasks: int = Field(default=20, ge=1, le=100)


class PlanningSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    priorities: list[str] = Field(
        default_factory=lambda: [
            "security",
            "bugs",
            "reliability",
            "performance",
            "maintainability",
            "test_coverage",
        ]
    )
    ignore_patterns: list[str] = Field(default_factory=lambda: list(_DEFAULT_IGNORE_PATTERNS))
    min_level: int = Field(default=0, ge=0, le=4, description="Floor on scale-adaptive planning.")
    max_level: int = Field(default=4, ge=0, le=4, description="Cap on scale-adaptive planning.")
    level_thresholds: dict[int, LevelConditions] = Field(
        default_factory=lambda: {
            0: LevelConditions(min_chars=0, max_chars=50),
            1: LevelConditions(min_chars=0, max_chars=400),
            2: LevelConditions(min_chars=200, required_keywords=["implement", "feature"]),
            3: LevelConditions(min_chars=500, file_count_estimate=5),
            4: LevelConditions(min_chars=1000, file_count_estimate=10),
        },
        description="Heuristic thresholds mapping level → classification conditions.",
    )
    l2_settings: L2Settings = Field(default_factory=L2Settings)
    l3_settings: L3Settings = Field(default_factory=L3Settings)
    l4_settings: L4Settings = Field(default_factory=L4Settings)


class ConditionalAgent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Path patterns or size rules (config/triggers.py); old word triggers are converted.
    triggers: list[str] = Field(default_factory=list)

    @field_validator("triggers", mode="before")
    @classmethod
    def _triggers(cls, value: object) -> object:
        return normalize_triggers(value)


# When each conditional reviewer runs on the built-in policy: the paths a change touches or
# its visible size, never words in the diff. Written as the old word triggers, converted to
# path patterns by the one table that converts stored flows too (config/triggers.py).
_DEFAULT_CONDITIONAL: dict[str, list[str]] = {
    name: normalize_triggers(words)
    for name, words in {
        "architect": [
            "new_files", "api_change", "db_schema", "new_dependency", "complexity_medium_plus",
        ],
        "legal": ["new_dependency", "user_data_change", "auth_change", "third_party_api"],
        "risk": [
            "complexity_medium_plus", "db_change", "auth_change", "payment_change",
            "infra_change", "files_gt_5",
        ],
        "performance": ["db_change", "api_change", "loop_operation", "frontend_bundle"],
        "devops": ["dockerfile", "env_var", "new_service", "deploy_config", "migration"],
    }.items()
}


class AgentsPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mandatory: list[str] = Field(default_factory=lambda: ["tester", "security", "reviewer"])
    conditional: dict[str, ConditionalAgent] = Field(
        default_factory=lambda: {
            name: ConditionalAgent(triggers=list(triggers))
            for name, triggers in _DEFAULT_CONDITIONAL.items()
        }
    )
    max_invocations_per_task: int = Field(default=20, ge=1, le=100)
    decline_consensus: DeclineConsensus = Field(
        default=DeclineConsensus.all_mandatory,
        description="Threshold for the team to refuse (decline) a bug fix.",
    )


class BugFixerPolicy(BaseModel):
    """Default session limits for an autonomous Bug-Fixer run.

    This is the single config source the bf-api start endpoint and the bf-controller's
    run-controls both read, so an operator's per-session override and the controller's
    loop bounds resolve from one place rather than drifting apart. Region priorities are
    deliberately NOT here: they stay on :attr:`PlanningSettings.priorities` so the sweep
    scheduler and the planner keep sharing one ranking.

    ``wall_clock_budget_minutes`` defaults to ``None`` and *reuses*
    ``execution.wall_clock_budget_minutes`` (the per-task retry-loop cap) at resolution
    time, so a session inherits the same hard wall as ordinary tasks unless an operator
    narrows it for that run.
    """

    model_config = ConfigDict(extra="forbid")

    max_candidates: int = Field(
        default=10,
        ge=1,
        le=1000,
        description="Cap on bug candidates the controller pursues before the session ends.",
    )
    max_attempts: int = Field(
        default=3,
        ge=1,
        le=50,
        description="Auto-fix attempts per candidate before it declines to a human.",
    )
    require_decline_consensus: bool = Field(
        default=True,
        description=(
            "Before auto-fixing a reproduced candidate, poll the mandatory reviewers and route it "
            "to a human when the team's decline threshold (agents.decline_consensus) is met. "
            "Safety-first default; disable to skip the extra reviewer dispatches and fix directly."
        ),
    )
    wall_clock_budget_minutes: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Hard wall-clock cap on one session. None reuses "
            "execution.wall_clock_budget_minutes so a session shares the per-task cap."
        ),
    )


class BugFixerSessionOverride(BaseModel):
    """Per-session overrides carried on a Bug-Fixer start request.

    Every field is optional: a value present here wins over the project's
    :class:`BugFixerPolicy` default; an omitted (``None``) field falls back to it. This
    is the start-request payload bf-api validates before handing the controller a
    resolved :class:`BugFixerSessionConfig`. Bounds mirror the policy so an override can
    never widen a limit past what the policy itself permits.
    """

    model_config = ConfigDict(extra="forbid")

    max_candidates: int | None = Field(default=None, ge=1, le=1000)
    max_attempts: int | None = Field(default=None, ge=1, le=50)
    wall_clock_budget_minutes: int | None = Field(default=None, ge=0)


class BugFixerSessionConfig(BaseModel):
    """The fully-resolved limits a single Bug-Fixer session runs under.

    Produced by :func:`conclave.config.resolver.resolve_bug_fixer_session` from the
    project policy, the execution wall-clock default, and an optional per-session
    override. Every field is concrete — the wall-clock fallback is already applied — so
    the controller reads it without re-deriving precedence on each loop tick.
    """

    model_config = ConfigDict(extra="forbid")

    max_candidates: int = Field(ge=1, le=1000)
    max_attempts: int = Field(ge=1, le=50)
    wall_clock_budget_minutes: int = Field(ge=0)


class NotificationSettings(BaseModel):
    """Outbound notifications for terminal task events (done/failed).

    Inert by default: with no ``webhook_url`` set, no sink is built and nothing fires.
    When a URL is configured, a small JSON payload is POSTed best-effort on each terminal
    task — a delivery failure never affects task processing.
    """

    model_config = ConfigDict(extra="forbid")

    webhook_url: str | None = Field(
        default=None,
        description=(
            "If set, POST a small JSON payload to this URL when a task reaches a terminal "
            "state (done/failed). None disables notifications entirely."
        ),
    )
    timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        le=120,
        description="Per-request timeout for the webhook POST.",
    )


class SystemSettings(BaseModel):
    """Daemon-wide settings. Only the global layer counts: a project value is stored but
    ignored, because there is one daemon for every project."""

    model_config = ConfigDict(extra="forbid")

    hot_reload_watch: bool = Field(
        default=False,
        description=(
            "Daemon-wide (global settings only): reload Conclave in place when its own source "
            "files change, once no task runs. Read live, no restart needed. Manual reloads "
            "work either way."
        ),
    )
    # Strict: a lax int would turn true into 1, which deletes almost every row.
    interaction_log_retention_days: int = Field(
        default=90,
        ge=0,
        le=3650,
        strict=True,
        description=(
            "Daemon-wide (global settings only): days an interaction log (an agent's prompt and "
            "reply, shown in History) is kept after its last update. Older ones are deleted at "
            "daemon start and then hourly. 0 keeps them forever. Usage and cost records are "
            "never deleted."
        ),
    )


# One offered model string (e.g. "claude-code/claude-sonnet-5-5"); it names its engine.
ModelChoice = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
    AfterValidator(check_model),
]


class UiSettings(BaseModel):
    """What the web UI offers; it changes no dispatch."""

    model_config = ConfigDict(extra="forbid")

    model_choices: list[ModelChoice] = Field(
        default_factory=list,
        max_length=200,
        description=(
            "Models the model pickers offer, each claude-code/<model>. Empty: the built-in list "
            "when Claude Code is available on this host. Models set in agent settings or workflow "
            "nodes are always offered."
        ),
    )


class ProtectedSettings(BaseModel):
    """Paths agents must never modify. ``.env*`` and ``.git`` are an enforced floor
    (see :func:`conclave.config.resolver.effective_protected`); users may add, not remove."""

    model_config = ConfigDict(extra="forbid")

    files: list[str] = Field(
        default_factory=lambda: [
            "*.env",
            "*.env.*",
            "docker-compose.yml",
            "docker-compose.*.yml",
            "*.lock",
        ]
    )
    directories: list[str] = Field(default_factory=lambda: [".git"])


class ConclaveConfig(BaseModel):
    """The fully-resolved project configuration shape.

    ``ConclaveConfig()`` (no args) is the built-in default layer. Per-project overrides
    are deep-merged onto it; ``agent_overrides[name]`` are deep-merged onto ``agent_defaults``.
    """

    model_config = ConfigDict(extra="forbid")

    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)
    experimental: ExperimentalSettings = Field(default_factory=ExperimentalSettings)
    context: ContextSettings = Field(default_factory=ContextSettings)
    planning: PlanningSettings = Field(default_factory=PlanningSettings)
    agents: AgentsPolicy = Field(default_factory=AgentsPolicy)
    bug_fixer: BugFixerPolicy = Field(default_factory=BugFixerPolicy)
    notifications: NotificationSettings = Field(default_factory=NotificationSettings)
    protected: ProtectedSettings = Field(default_factory=ProtectedSettings)
    system: SystemSettings = Field(default_factory=SystemSettings)
    ui: UiSettings = Field(default_factory=UiSettings)
    agent_defaults: AgentSettings = Field(default_factory=AgentSettings)
    agent_overrides: dict[str, dict[str, object]] = Field(default_factory=dict)
    workflow: WorkflowGraph | None = Field(
        default=None,
        description="Custom node-edge workflow graph. None derives the graph from agents policy.",
    )

    @field_validator("agent_overrides", mode="before")
    @classmethod
    def _clean_override_keys(cls, v: Any) -> Any:
        if not isinstance(v, dict):
            return v
        cleaned: dict[str, Any] = {}
        for raw_k, raw_val in v.items():
            k = str(raw_k).strip()
            while len(k) >= 2:
                if (k.startswith('"') and k.endswith('"')) or (
                    k.startswith("'") and k.endswith("'")
                ):
                    k = k[1:-1].strip()
                elif (k.startswith('\\"') and k.endswith('\\"') and len(k) >= 4) or (
                    k.startswith("\\'") and k.endswith("\\'") and len(k) >= 4
                ):
                    k = k[2:-2].strip()
                else:
                    break
            cleaned[k or str(raw_k)] = raw_val
        return cleaned
