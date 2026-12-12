"""The dispatch profile of one agent run: the engine its model names, with what that engine needs.

A Claude Code model gets the fixed ``claude-code`` profile: its model and effort as flags and the
project's ``execution.worker_isolation`` (no stored Engine Profile is looked up). Under
``execution.sandbox_claude_code`` it also gets the project's worker sandbox and Conclave's stored
Claude Code token (Settings → Claude Code login), which it logs in with; without that setting it
runs on the host with the operator's own login. An opencode model (``opencode/<provider>/<model>``)
gets the provider of the registry (Settings → Model providers) with its stored key, the
model's limits, its price and the effort (:func:`dispatch_effort`, from the levels the registry
lists for the model), and the project's worker sandbox. A sandboxed dispatch's folder is
writable when it is one of the project's task worktrees, read-only otherwise (a planning turn in
the attached checkout). The AgentRunner and the planning turn, the two dispatch paths, both
resolve their profile here.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from ..config import ArgMode, ConclaveConfig, split_opencode_model
from ..config.models import AgentGrants
from ..db import Database, OffPeak
from ..db import repositories as repo
from ..grants import GrantError, resolve_grants
from ..providers import (
    Engine,
    OpencodeTarget,
    ResolvedProfile,
    resolve_dispatch_effort,
    resolve_engine,
)
from ..providers.effort import EffortChoice, choose_effort
from ..providers.profiles import ClaudeSandbox, DispatchGrants
from ..providers.sandbox import SandboxSpec, project_sandbox

# Why a sandboxed Claude Code dispatch cannot start without the stored token, and the fix.
NO_CLAUDE_CODE_TOKEN = (
    "Claude Code workers of this project run in the worker sandbox "
    "(execution.sandbox_claude_code), where they log in with the Claude Code token of "
    "Settings → Claude Code login, and none is stored: run `claude setup-token` in a terminal "
    "and paste the token there, or turn execution.sandbox_claude_code off for this project"
)


class DispatchProfileError(Exception):
    """Why a dispatch of a model cannot run as configured; the message names the fix."""


def is_task_worktree(folder: Path, home: Path, project_id: str) -> bool:
    """Whether *folder* is inside one of project *project_id*'s task worktrees under *home*."""
    root = (home / "projects" / project_id / "worktrees").resolve()
    try:
        return folder.resolve().is_relative_to(root) and folder.resolve() != root
    except OSError:
        return False


async def resolve_dispatch_profile(
    db: Database,
    config: ConclaveConfig,
    *,
    project_id: str,
    model: str | None,
    effort: str | None,
    cwd: Path | None,
    home: Path,
    grants: AgentGrants | None = None,
) -> ResolvedProfile:
    """The profile one dispatch of *model* runs with (see the module docstring). Raises
    :class:`DispatchProfileError` when its opencode provider or model is not in the registry, or
    when a sandboxed Claude Code dispatch has no stored token to log in with."""
    engine, _ = resolve_engine(model)
    writable = cwd is not None and is_task_worktree(cwd, home, project_id)
    try:
        granted = await resolve_grants(db, grants) if grants is not None else DispatchGrants()
    except GrantError as exc:
        raise DispatchProfileError(str(exc)) from exc
    spec = _granted_sandbox(project_sandbox(config, home, project_id), granted)
    if engine != Engine.opencode or model is None:
        sandbox: ClaudeSandbox | None = None
        if config.execution.sandbox_claude_code:
            token = await repo.claude_code_token(db)
            if not token:
                raise DispatchProfileError(NO_CLAUDE_CODE_TOKEN)
            sandbox = ClaudeSandbox(spec=spec, writable=writable, token=token)
        return ResolvedProfile(
            name="claude-code",
            arg_mode=ArgMode.flag,
            model=model,
            effort=effort,
            isolated=config.execution.worker_isolation,
            sandbox=sandbox,
            grants=granted,
        )
    provider_name, model_id = split_opencode_model(model)
    provider = await repo.get_model_provider(db, provider_name)
    if provider is None:
        raise DispatchProfileError(
            f"{model}: the model provider {provider_name!r} is not in the registry; add it in "
            "Settings → Model providers, or choose another model"
        )
    entry = next((m for m in provider.models if m.id == model_id), None)
    if entry is None:
        raise DispatchProfileError(
            f"{model}: the model provider {provider_name!r} has no model {model_id!r}; add it "
            "in Settings → Model providers, or choose another model"
        )
    # Priced at the dispatch's start: a run across the window's edge keeps that price.
    factor = price_factor(provider.offpeak, datetime.now(UTC))
    target = OpencodeTarget(
        provider=provider_name,
        model=model_id,
        base_url=provider.base_url,
        label=provider.label,
        api_key=await repo.model_provider_key(db, provider_name),
        context_window=entry.context_window,
        output_limit=entry.output_limit,
        sandbox=spec,
        writable=writable,
        price_input=_scaled(entry.price_input, factor),
        price_cached_input=_scaled(entry.price_cached_input, factor),
        price_output=_scaled(entry.price_output, factor),
        effort=effort if effort in entry.efforts else None,
        grants=granted,
    )
    return ResolvedProfile(
        name="opencode",
        arg_mode=ArgMode.flag,
        model=model,
        effort=target.effort,
        isolated=True,
        opencode=target,
        grants=granted,
    )


def price_factor(offpeak: OffPeak | None, now: datetime) -> float:
    """The factor of a provider's prices at *now* (its off-peak window's, else 1)."""
    if offpeak is None:
        return 1.0
    utc = now.astimezone(UTC)
    return offpeak.factor_at(utc.hour * 60 + utc.minute)


def _scaled(price: float | None, factor: float) -> float | None:
    return None if price is None else round(price * factor, 6)


def _granted_sandbox(spec: SandboxSpec, granted: DispatchGrants) -> SandboxSpec:
    """*spec* with the agent's granted folders and, when it sets one, its network."""
    network = granted.network if granted.network in ("isolated", "host") else spec.network
    if not granted.folders and network == spec.network:
        return spec
    return replace(
        spec,
        granted_folders=granted.folders,
        network="host" if network == "host" else "isolated",
    )


async def dispatch_effort(db: Database, model: str | None, requested: str | None) -> EffortChoice:
    """The effort one dispatch of *model* runs with. Claude Code: :func:`resolve_dispatch_effort`.
    An opencode model of the registry: the levels it lists in Settings → Model providers; no
    effort (auto) keeps the endpoint's own default, an explicit level it does not list is
    clamped to the nearest it does (to none when it lists none). A model missing from the
    registry is left to :func:`resolve_dispatch_profile`, which refuses it."""
    engine, _ = resolve_engine(model)
    if engine != Engine.opencode or model is None:
        return resolve_dispatch_effort(model, requested)
    wanted = str(requested) if requested else None
    if wanted is None:
        return EffortChoice(None, None)
    provider_name, model_id = split_opencode_model(model)
    provider = await repo.get_model_provider(db, provider_name)
    entry = next((m for m in provider.models if m.id == model_id), None) if provider else None
    return choose_effort(wanted, frozenset(entry.efforts) if entry else frozenset())
