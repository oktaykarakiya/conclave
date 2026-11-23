"""Effort per dispatch: auto, clamping and the dispatch wiring, on Claude Code.

Deterministic: the engine is a recording stub, never the real CLI.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from conclave.config import load_project_config
from conclave.db import Database, EventRow
from conclave.db import repositories as repo
from conclave.engine import AgentRunner
from conclave.events import EventBus, EventType
from conclave.planning.session import PlanningOrchestrator
from conclave.providers import (
    AgentResult,
    EffortChoice,
    EngineRouter,
    OnChunk,
    ResolvedProfile,
    resolve_dispatch_effort,
)
from conclave.providers.effort import (
    CLAUDE_CODE_AUTO_EFFORT,
    CLAUDE_CODE_EFFORTS,
    choose_effort,
)

# A model's supported levels, for the pure rule.
_SOME_LEVELS = frozenset({"low", "high", "max"})


# --- the pure rule ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("requested", "supported", "auto", "used", "clamped"),
    [
        # auto (None): the engine's fixed choice, else the highest configurable level
        (None, CLAUDE_CODE_EFFORTS, CLAUDE_CODE_AUTO_EFFORT, "xhigh", False),
        (None, _SOME_LEVELS, None, "max", False),
        (None, None, None, None, False),
        (None, frozenset(), None, None, False),
        (None, frozenset({"none", "minimal", "high"}), None, "high", False),
        (None, frozenset({"none", "minimal"}), None, None, False),
        # explicit and supported, unknown support, or a custom variant: unchanged
        ("high", _SOME_LEVELS, None, "high", False),
        ("high", None, None, "high", False),
        ("turbo", _SOME_LEVELS, None, "turbo", False),
        # explicit and unsupported: the nearest supported level, the lower one on a tie
        ("xhigh", _SOME_LEVELS, None, "high", True),
        ("medium", _SOME_LEVELS, None, "low", True),
        ("low", frozenset({"high", "max"}), None, "high", True),
        ("medium", frozenset({"minimal", "high"}), None, "high", True),
        ("minimal", CLAUDE_CODE_EFFORTS, CLAUDE_CODE_AUTO_EFFORT, "low", True),
        ("high", frozenset(), None, None, True),
    ],
)
def test_choose_effort(
    requested: str | None,
    supported: frozenset[str] | None,
    auto: str | None,
    used: str | None,
    clamped: bool,
) -> None:
    choice = choose_effort(requested, supported, auto=auto)
    assert choice == EffortChoice(requested=requested, used=used)
    assert choice.clamped is clamped


def test_claude_code_auto_is_xhigh_never_max() -> None:
    assert CLAUDE_CODE_AUTO_EFFORT == "xhigh"
    assert CLAUDE_CODE_EFFORTS == {"low", "medium", "high", "xhigh", "max"}


# --- resolution per engine ------------------------------------------------------


class _Recorder:
    """A sub-provider that records the profile it was dispatched with."""

    def __init__(self) -> None:
        self.profiles: list[ResolvedProfile] = []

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
        self.profiles.append(profile)
        return AgentResult(ok=True, text="done")


def _router() -> tuple[EngineRouter, _Recorder]:
    cc = _Recorder()
    return EngineRouter(claude=cc), cc  # type: ignore[arg-type]


@pytest.mark.parametrize("model", ["claude-code/opus", "claude-code/claude-opus-5-5", None])
def test_claude_code_auto_resolves_to_xhigh(model: str | None) -> None:
    assert resolve_dispatch_effort(model, None) == EffortChoice(None, "xhigh")
    assert resolve_dispatch_effort(model, "max") == EffortChoice("max", "max")


def test_a_level_claude_code_lacks_is_clamped() -> None:
    choice = resolve_dispatch_effort("claude-code/sonnet", "minimal")
    assert choice == EffortChoice("minimal", "low") and choice.clamped


def test_a_model_that_names_no_engine_is_refused() -> None:
    with pytest.raises(ValueError, match="claude-code/<model>"):
        resolve_dispatch_effort("deepseek/deepseek-flash", None)


# --- the dispatch wiring --------------------------------------------------------------


async def _run_developer(
    db: Database,
    tmp_path: Path,
    router: EngineRouter,
    config: dict[str, Any] | None = None,
    **run: Any,
) -> tuple[AgentResult, list[EventRow]]:
    project = await repo.create_project(
        db, name="p", path=str(tmp_path), default_branch="main", config=config or {}
    )
    runner = AgentRunner(
        db, EventBus(db), router, project.id, load_project_config(project.config)
    )
    result = await runner.run(agent="developer", prompt="add a feature", worktree=tmp_path, **run)
    return result, await repo.list_events(db, project_id=project.id)


def _payloads(events: list[EventRow], type_: str) -> list[dict[str, Any]]:
    return [e.payload for e in events if e.type == type_]


def _clamps(events: list[EventRow]) -> list[dict[str, Any]]:
    return [p for p in _payloads(events, EventType.log) if p.get("stage") == "effort_clamped"]


async def test_runner_clamps_an_unsupported_effort_with_one_event(
    db: Database, tmp_path: Path
) -> None:
    router, cc = _router()
    # A workflow node's effort is free text, so it may name a level Claude Code lacks.
    result, events = await _run_developer(db, tmp_path, router, effort_override="minimal")

    assert result.ok is True
    assert [p.effort for p in cc.profiles] == ["low"]
    (clamp,) = _clamps(events)
    assert {k: clamp[k] for k in ("requested", "used", "model", "agent", "node_id")} == {
        "requested": "minimal",
        "used": "low",
        "model": "claude-code/claude-opus-5-5",
        "agent": "developer",
        "node_id": "developer",
    }
    assert "minimal" in clamp["message"] and "low" in clamp["message"]
    assert _payloads(events, EventType.agent_dispatched)[0]["effort"] == "low"


async def test_runner_dispatches_claude_code_auto_as_xhigh(
    db: Database, tmp_path: Path
) -> None:
    router, cc = _router()
    config = {"agent_defaults": {"model": "claude-code/opus"}}
    result, events = await _run_developer(db, tmp_path, router, config)

    assert result.ok is True
    assert [(p.model, p.effort) for p in cc.profiles] == [("opus", "xhigh")]
    assert _payloads(events, EventType.agent_dispatched)[0]["effort"] == "xhigh"
    assert _clamps(events) == []


async def test_planning_turn_dispatches_claude_code_auto_as_xhigh(
    db: Database, tmp_path: Path
) -> None:
    provider = _Recorder()
    project = await repo.create_project(
        db,
        name="p",
        path=str(tmp_path),
        default_branch="main",
        config={"agent_defaults": {"model": "claude-code/opus"}},
    )
    session = await repo.create_planning_session(
        db, project_id=project.id, title="T", prompt="Plan X"
    )
    orchestrator = PlanningOrchestrator(db, EventBus(db), provider)

    text, _ = await orchestrator._agent_turn(session.id, "tester", "SYSTEM", "Review the plan")

    assert text == "done"
    assert [(p.model, p.effort) for p in provider.profiles] == [("claude-code/opus", "xhigh")]
