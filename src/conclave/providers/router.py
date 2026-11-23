"""Per-dispatch engine routing: every model names the engine that runs it.

Claude Code is the one engine for now. ``claude-code/<model>`` runs on the ``claude`` CLI with
``--model <model>``; ``claude-code/default`` (or no model at all) passes none, i.e. the logged-in
Claude Code default. The settings refuse a model that names no engine
(:func:`~conclave.config.check_model`), so none reaches a dispatch.

An in-place hot reload re-runs this module but keeps the daemon's router; every dispatch runs on
the router :func:`current_router` gives for it, one of the code loaded last.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from dataclasses import replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..config import CLAUDE_CODE_PREFIX, ArgMode, check_model
from .base import AgentResult, OnChunk, Provider
from .claude_cli import ClaudeCliProvider
from .effort import CLAUDE_CODE_AUTO_EFFORT, CLAUDE_CODE_EFFORTS, EffortChoice, choose_effort
from .profiles import ResolvedProfile

# The claude binary; overridable for non-PATH installs.
_CLAUDE_BIN = os.environ.get("CONCLAVE_CLAUDE_BIN", "claude")


class Engine(StrEnum):
    claude = "claude"


def engine_status() -> dict[str, Any]:
    """Which engines this daemon can dispatch to (binary found on PATH / via override)."""
    bins = {Engine.claude: os.environ.get("CONCLAVE_CLAUDE_BIN", "claude")}
    return {
        "claude_code_prefix": CLAUDE_CODE_PREFIX,
        "available": {str(e): shutil.which(b) is not None for e, b in bins.items()},
    }


def resolve_engine(model: str | None) -> tuple[Engine, str | None]:
    """Return ``(engine, model_for_that_engine)`` for an agent's configured model (pure).

    ``None`` and ``claude-code/default`` give no model: the engine's own default. A model that
    names no engine raises ``ValueError`` naming the accepted form.
    """
    if model is None:
        return Engine.claude, None
    name = check_model(model).removeprefix(CLAUDE_CODE_PREFIX).strip()
    return Engine.claude, (name if name and name != "default" else None)


def resolve_dispatch_effort(model: str | None, requested: str | None) -> EffortChoice:
    """The effort one dispatch of *model* runs with (see :mod:`.effort`) on its engine
    (:func:`resolve_engine`), Claude Code: auto is xhigh and every configurable level is
    supported, so only a level off that list is clamped."""
    resolve_engine(model)  # the model's engine; a model that names none raises here
    wanted = str(requested) if requested else None
    return choose_effort(wanted, CLAUDE_CODE_EFFORTS, auto=CLAUDE_CODE_AUTO_EFFORT)


class EngineRouter:
    """A :class:`~conclave.providers.base.Provider` that runs each dispatch on the engine its
    model names (:func:`resolve_engine`): the Claude Code provider."""

    def __init__(
        self,
        *,
        claude: ClaudeCliProvider | None = None,
        claude_bin: str | None = None,
    ) -> None:
        self._claude = claude or ClaudeCliProvider()
        self._claude_bin = claude_bin or _CLAUDE_BIN

    async def run_agent(
        self,
        *,
        profile: ResolvedProfile,
        prompt: str,
        timeout_seconds: int,
        cwd: Path | None = None,
        on_chunk: OnChunk | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AgentResult:
        _, model = resolve_engine(profile.model)
        # Claude Code takes model/effort as flags and authenticates via its own login.
        claude_profile = replace(
            profile,
            name="claude-code",
            arg_mode=ArgMode.flag,
            model=model,
            cli=self._claude_bin,
        )
        result = await self._claude.run_agent(
            profile=claude_profile,
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            cwd=cwd,
            on_chunk=on_chunk,
            cancel_event=cancel_event,
        )
        if result.model_reported is None:
            result.model_reported = f"{CLAUDE_CODE_PREFIX}{model or 'default'}"
        return result


def current_router(provider: Provider) -> Provider:
    """*provider*, unless it is an :class:`EngineRouter` an earlier load of this module built:
    then a new router of this load in its place (a router holds no state of its own).

    An in-place hot reload (``hot_reload.py``) re-runs this module but keeps the daemon's router
    (``Daemon.provider``, which the reloaded orchestrators are built with). The methods of its
    class run their old code against this module's new names, which need not fit: the router of
    the code with two engines calls ``resolve_engine`` with an argument it no longer takes, so
    every dispatch on it would fail. :func:`~conclave.providers.quota.dispatch_with_quota`, which
    every dispatch goes through, runs each on the router this returns. Any other provider (a test
    double) is returned as it is.
    """
    cls = type(provider)
    if cls is EngineRouter or (cls.__module__, cls.__qualname__) != (
        EngineRouter.__module__,
        EngineRouter.__qualname__,
    ):
        return provider
    return EngineRouter()
