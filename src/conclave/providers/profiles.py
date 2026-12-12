"""Engine Profiles: how an agent dispatch is parameterized.

A profile keeps Conclave on the ``claude`` CLI but lets each agent target the system
default, Anthropic-direct, or an Anthropic-compatible endpoint such as DeepSeek. The
profile composes the exact CLI args + environment for a dispatch:

- ``inherit`` — pass nothing → the host's logged-in ``claude`` default (the unset case);
- ``flag``    — ``--model``/``--effort`` flags (native Claude / Anthropic-direct);
- ``env``     — ``ANTHROPIC_*`` / ``CLAUDE_CODE_*`` env routing (DeepSeek et al.).

An ``isolated`` profile (the default; ``execution.worker_isolation``) also keeps the operator's
own Claude Code setup out of the dispatch, limits it to the built-in tools a coding task needs
and turns off background tasks and native rule-file loading (see ``_ISOLATION_ARGS``,
``ISOLATED_WORKER_TOOLS`` and ``_ISOLATION_ENV``), in a way no settings file can undo
(``_isolation_settings``). A ``sandbox`` profile (``execution.sandbox_claude_code``) runs in the
worker sandbox and logs in with Conclave's stored Claude Code token (``_SANDBOX_ENV``,
:class:`ClaudeSandbox`).

``build_invocation`` is pure and the most heavily tested function here.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field

from ..config import ArgMode
from .sandbox import SandboxSpec

# Always-on CLI args: headless print mode + NDJSON event stream (live output for the UI; the
# final ``result`` event carries the result/usage/cost fields). stream-json needs --verbose.
_BASE_ARGS: tuple[str, ...] = ("--print", "--output-format", "stream-json", "--verbose")
_DEFAULT_CLI_FLAGS: tuple[str, ...] = ("--dangerously-skip-permissions",)

# The built-in tools an isolated worker gets (``--tools``, names as of Claude Code 2.1.326; every
# built-in left out is removed). The nine a coding task needs: Task (the CLI's alias of the Agent
# tool, for subagents), Bash, Read, Edit, Write, NotebookEdit, WebFetch, WebSearch, ToolSearch.
# Then the CLI's read/search and todo tools, which on Linux and macOS are only there when named:
# Glob, Grep, LSP (inactive unless the repository's own settings enable a code-intelligence
# plugin), TaskCreate, TaskGet, TaskList, TaskUpdate, TodoWrite; and PowerShell, Bash's
# counterpart on Windows (absent elsewhere), which ``--tools`` would remove there. Left out:
# - CronCreate, CronDelete, CronList, ScheduleWakeup: schedule prompts that wake the session
#   after its final answer;
# - ListAgents, SendMessage: reach other Claude sessions on the machine, the operator's own
#   included;
# - RemoteTrigger: creates and runs scheduled cloud agents on the account;
# - PushNotification: notifies the account's owner;
# - DesignSync: reads and writes the account's Claude Design projects;
# - Workflow: starts background multi-agent workflows;
# - Monitor: a background watcher, which CLAUDE_CODE_DISABLE_BACKGROUND_TASKS leaves on;
# - TaskStop: stops background tasks, which an isolated worker cannot start;
# - EnterWorktree, ExitWorktree: leave the task's worktree;
# - ReportFindings: hands findings to a host UI instead of the final text Conclave reads;
# - every other built-in: needs a person at the terminal, an MCP server, skills or a claude.ai
#   feature.
ISOLATED_WORKER_TOOLS: tuple[str, ...] = (
    "Task",
    "Bash",
    "Read",
    "Edit",
    "Write",
    "NotebookEdit",
    "WebFetch",
    "WebSearch",
    "ToolSearch",
    "Glob",
    "Grep",
    "LSP",
    "TaskCreate",
    "TaskGet",
    "TaskList",
    "TaskUpdate",
    "TodoWrite",
    "PowerShell",
)

# Worker isolation (Claude Code 2.1.101+). No MCP server starts: --strict-mcp-config ignores
# every configured server and no --mcp-config is passed. Only the repository's project/local
# settings load, so user settings and the plugins and hooks they enable stay out. No skills or
# slash commands. Per-machine sections (cwd, env info, git status) move from the system prompt
# into the first user message, so the system prompt is the same in every worktree and caches
# across dispatches. Only the ISOLATED_WORKER_TOOLS built-ins are available.
_ISOLATION_ARGS: tuple[str, ...] = (
    "--strict-mcp-config",
    "--setting-sources",
    "project,local",
    "--disable-slash-commands",
    "--exclude-dynamic-system-prompt-sections",
    "--tools",
    ",".join(ISOLATED_WORKER_TOOLS),
)
# Auto-memory off. No background tasks or cron jobs: a ``--print`` run waits for them and wakes
# the session for another turn after its final answer (the provider sets the Bash timeouts so
# long commands still run in the foreground). No CLAUDE.md or AGENTS.md loading: Conclave sends
# the project's rule files in the prompt instead, each once (``engine/project_rules.py``).
_ISOLATION_ENV: dict[str, str] = {
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
    "CLAUDE_CODE_DISABLE_CRON": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
}


# A worker in the sandbox (``execution.sandbox_claude_code``): its login is Conclave's stored
# token (``CLAUDE_CODE_OAUTH_TOKEN``, set from ``ClaudeSandbox.token``), and its binary is the
# host's, shown read-only, so it never updates itself (a download into the private home would
# change nothing Conclave runs). Its shell commands, hooks and MCP servers get the environment
# without credentials (Claude Code's subprocess scrub, which on Linux also gives each command a
# PID namespace of its own, so none reads the CLI's environment through /proc).
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
_SANDBOX_ENV: dict[str, str] = {
    "DISABLE_AUTOUPDATER": "1",
    "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1",
}


def _isolation_settings(extra_env: Mapping[str, str]) -> str:
    """The isolation variables as inline ``--settings`` JSON (``{"env": {...}}``, no file).

    Claude Code applies the ``env`` of its settings files over the environment it inherits, and
    in a git worktree reads ``.claude/settings.local.json`` from the main checkout's root, so the
    repository's settings, or a file a worker writes there during the task, could turn these
    switches back off for the next dispatch. Command-line settings outrank the project and local
    files, which otherwise still apply (their permissions and hooks). A variable the operator
    sets in ``extra_env`` keeps the operator's value here too, as in the process environment."""
    env = {var: extra_env.get(var, value) for var, value in _ISOLATION_ENV.items()}
    return json.dumps({"env": env}, separators=(",", ":"))


@dataclass(frozen=True)
class DispatchGrants:
    """What one dispatch was granted beyond its worktree and model (:mod:`conclave.grants`):
    credentials as environment variables, MCP servers as opencode config entries, folders shown
    in its sandbox ``(path, writable)`` and its sandbox network (None: the project's)."""

    env: Mapping[str, str] = field(default_factory=dict, repr=False)  # sensitive: values
    mcp: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    folders: tuple[tuple[str, bool], ...] = ()
    network: str | None = None


@dataclass(frozen=True)
class OpencodeTarget:
    """Where an opencode dispatch runs: its model provider of the registry (an OpenAI-compatible
    chat completions endpoint), the model's id there, and the worker sandbox."""

    provider: str  # the registry name: the <provider> of opencode/<provider>/<model>
    model: str  # the model's id at the provider
    base_url: str
    sandbox: SandboxSpec
    label: str = ""
    api_key: str | None = field(default=None, repr=False)  # sensitive: the stored key
    context_window: int = 131072
    output_limit: int | None = None
    # The dispatch's folder is a task worktree (writable in the sandbox); else read-only.
    writable: bool = True
    # USD per million tokens (input on a cache miss, input read from the cache, output), so
    # opencode reports each step's cost; None: unknown.
    price_input: float | None = None
    price_cached_input: float | None = None
    price_output: float | None = None
    # The reasoning effort sent to the endpoint (its reasoning_effort); None: its own default.
    effort: str | None = None
    # The agent's grants: credentials in its environment, MCP servers in its config.
    grants: DispatchGrants = field(default_factory=DispatchGrants)


@dataclass(frozen=True)
class ClaudeSandbox:
    """Where a sandboxed Claude Code dispatch runs (``execution.sandbox_claude_code``): the
    project's worker sandbox, whether the dispatch's folder is writable (a task worktree) and
    the stored Claude Code token it logs in with."""

    spec: SandboxSpec
    writable: bool = True
    token: str | None = field(default=None, repr=False)  # sensitive: the stored token


@dataclass(frozen=True)
class ResolvedProfile:
    """A fully-resolved dispatch spec (profile defaults overlaid with agent overrides
    and the resolved secret value)."""

    name: str
    arg_mode: ArgMode
    base_url: str | None = None
    auth_token: str | None = field(default=None, repr=False)  # sensitive: resolved secret
    model: str | None = None
    subagent_model: str | None = None
    effort: str | None = None
    extra_env: dict[str, str] = field(default_factory=dict)
    cli: str = "claude"
    cli_flags: tuple[str, ...] = _DEFAULT_CLI_FLAGS
    isolated: bool = True  # worker isolation; secure by default
    # Continue this engine session instead of starting a new one (after a usage-limit wait).
    resume_session_id: str | None = None
    # Set for a model on opencode (opencode/<provider>/<model>): its provider and sandbox.
    opencode: OpencodeTarget | None = None
    # Set for a Claude Code model in the worker sandbox (execution.sandbox_claude_code).
    sandbox: ClaudeSandbox | None = None
    # The agent's grants (credentials reach a Claude Code worker's environment too).
    grants: DispatchGrants = field(default_factory=DispatchGrants)


@dataclass(frozen=True)
class Invocation:
    args: list[str]
    env: dict[str, str]


def build_invocation(profile: ResolvedProfile) -> Invocation:
    """Compose the CLI args and environment overrides for a dispatch (pure).

    Args come in this order: ``cli_flags``, the base args, the isolation flags and their
    ``--settings`` (when ``profile.isolated``), ``--resume <id>`` (when
    ``profile.resume_session_id`` is set), then ``--model``/``--effort`` (flag mode). Without
    isolation or a session to resume nothing is added, so the args and environment are exactly
    those of a profile that predates them. A sandboxed profile adds no argument: its login and
    switches (``_SANDBOX_ENV``) are environment only, a secret never on the command line.
    """
    args: list[str] = [*profile.cli_flags, *_BASE_ARGS]
    env: dict[str, str] = {}

    if profile.isolated:
        args += [*_ISOLATION_ARGS, "--settings", _isolation_settings(profile.extra_env)]
        env.update(_ISOLATION_ENV)
    if profile.sandbox is not None:
        env.update(_SANDBOX_ENV)
        if profile.sandbox.token:
            env[TOKEN_ENV] = profile.sandbox.token
    if profile.resume_session_id:
        args += ["--resume", profile.resume_session_id]

    if profile.arg_mode == ArgMode.flag:
        if profile.model:
            args += ["--model", profile.model]
        if profile.effort:
            args += ["--effort", profile.effort]
    elif profile.arg_mode == ArgMode.env:
        if profile.base_url:
            env["ANTHROPIC_BASE_URL"] = profile.base_url
        if profile.auth_token:
            env["ANTHROPIC_AUTH_TOKEN"] = profile.auth_token
        if profile.model:
            env["ANTHROPIC_MODEL"] = profile.model
            env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = profile.model
            env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = profile.model
            env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = profile.subagent_model or profile.model
        if profile.subagent_model:
            env["CLAUDE_CODE_SUBAGENT_MODEL"] = profile.subagent_model
        if profile.effort:
            env["CLAUDE_CODE_EFFORT_LEVEL"] = profile.effort
    # arg_mode is inherit: add nothing beyond the base args.

    # The agent's granted credentials (their names never clash with the switches above).
    env.update(profile.grants.env)
    # Advanced escape hatch always applies last (and can override the above).
    env.update(profile.extra_env)
    return Invocation(args=args, env=env)
