"""Engine routing (every model names its engine: Claude Code or opencode) and the Claude CLI's
stream-json parsing."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from conclave.config import ArgMode
from conclave.providers import (
    AgentResult,
    ClaudeCliProvider,
    Engine,
    EngineRouter,
    OnChunk,
    ResolvedProfile,
    resolve_engine,
)
from conclave.providers.claude_cli import _parse_envelope
from conclave.providers.router import resolve_dispatch_effort


def test_the_engines_are_claude_code_and_opencode() -> None:
    assert [engine.value for engine in Engine] == ["claude", "opencode"]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-code/opus", (Engine.claude, "opus")),
        ("claude-code/claude-sonnet-5-5", (Engine.claude, "claude-sonnet-5-5")),
        ("claude-code/default", (Engine.claude, None)),
        # No model at all: the logged-in Claude Code default.
        (None, (Engine.claude, None)),
        # A registry provider's model; a model id may hold a slash of its own.
        ("opencode/qwen/qwen3.8-27b", (Engine.opencode, "qwen/qwen3.8-27b")),
        ("opencode/vllm/Qwen/Qwen3-32B", (Engine.opencode, "vllm/Qwen/Qwen3-32B")),
    ],
)
def test_resolve_engine(model: str | None, expected: tuple[Engine, str | None]) -> None:
    assert resolve_engine(model) == expected


@pytest.mark.parametrize(
    "model",
    [
        "deepseek/deepseek-v4-pro",
        "sonnet",
        "anthropic/claude-sonnet-4-5",
        "claude-code",
        "",
        "opencode/",
        "opencode/qwen",
        "opencode/qwen/",
        "opencode/Qwen/m",
        "opencode/q/m with space",
    ],
)
def test_resolve_engine_refuses_a_model_that_names_no_engine(model: str) -> None:
    with pytest.raises(ValueError, match=r"claude-code/<model>|opencode model"):
        resolve_engine(model)


@pytest.mark.parametrize(
    ("model", "requested", "effort"),
    [
        ("claude-code/opus", None, "xhigh"),
        ("claude-code/opus", "low", "low"),
        # A registry model has no effort levels: auto is none, an explicit level is clamped.
        ("opencode/qwen/m", None, None),
        ("opencode/qwen/m", "high", None),
    ],
)
def test_the_effort_follows_the_engine(
    model: str, requested: str | None, effort: str | None
) -> None:
    assert resolve_dispatch_effort(model, requested).used == effort


class _Recorder:
    def __init__(self, label: str) -> None:
        self.label = label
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
        return AgentResult(ok=True, text=self.label)


def _router() -> tuple[EngineRouter, _Recorder]:
    cc = _Recorder("claude")
    router = EngineRouter(claude=cc, claude_bin="/opt/claude")  # type: ignore[arg-type]
    return router, cc


async def test_router_sends_an_opencode_model_to_opencode_with_its_profile() -> None:
    cc, oc = _Recorder("claude"), _Recorder("opencode")
    router = EngineRouter(claude=cc, opencode=oc)  # type: ignore[arg-type]
    profile = ResolvedProfile(name="opencode", arg_mode=ArgMode.flag, model="opencode/q/m")
    result = await router.run_agent(profile=profile, prompt="p", timeout_seconds=5)
    assert result.text == "opencode" and cc.profiles == []
    assert oc.profiles == [profile]
    assert result.model_reported == "opencode/q/m"


def _profile(model: str | None, effort: str | None = None) -> ResolvedProfile:
    return ResolvedProfile(name="claude-code", arg_mode=ArgMode.flag, model=model, effort=effort)


async def test_router_sends_prefixed_model_to_claude_with_flags() -> None:
    router, cc = _router()
    result = await router.run_agent(
        profile=_profile("claude-code/opus", "high"), prompt="p", timeout_seconds=5
    )
    assert result.text == "claude"
    (sent,) = cc.profiles
    assert (sent.arg_mode, sent.model, sent.effort, sent.cli) == (
        ArgMode.flag,
        "opus",
        "high",
        "/opt/claude",
    )
    # The recorder reported no model, so the router labels the dispatch itself.
    assert result.model_reported == "claude-code/opus"


async def test_router_labels_the_logged_in_default() -> None:
    router, cc = _router()
    result = await router.run_agent(profile=_profile(None), prompt="p", timeout_seconds=5)
    assert cc.profiles[0].model is None
    assert result.model_reported == "claude-code/default"


@pytest.mark.parametrize("isolated", [True, False])
async def test_router_keeps_worker_isolation(isolated: bool) -> None:
    router, cc = _router()
    profile = ResolvedProfile(
        name="claude-code", arg_mode=ArgMode.flag, model="claude-code/opus", isolated=isolated
    )
    await router.run_agent(profile=profile, prompt="p", timeout_seconds=5)
    (claude_profile,) = cc.profiles
    assert (claude_profile.name, claude_profile.model) == ("claude-code", "opus")
    assert claude_profile.isolated is isolated


async def test_router_refuses_a_model_that_names_no_engine() -> None:
    """Nothing is routed to another engine or a default model: such a model is refused."""
    router, cc = _router()
    with pytest.raises(ValueError, match="claude-code/<model>"):
        await router.run_agent(
            profile=_profile("google/gemini-2.5-flash-lite"), prompt="p", timeout_seconds=5
        )
    assert cc.profiles == []


def test_router_default_instances() -> None:
    router = EngineRouter()
    assert isinstance(router._claude, ClaudeCliProvider)
    assert not hasattr(router, "default")


# --- stream-json parsing -------------------------------------------------------------

_STREAM = "\n".join(
    json.dumps(e)
    for e in [
        {"type": "system", "subtype": "init", "session_id": "s-1", "model": "claude-opus-5-5"},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "looking"},
                    {"type": "tool_use", "name": "Read", "input": {}},
                    {"type": "tool_use", "name": "Bash", "input": {}},
                ]
            },
        },
        {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}},
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "VERDICT: pass",
            "session_id": "s-1",
            "num_turns": 4,
            "total_cost_usd": 0.12,
            "usage": {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 5},
            "modelUsage": {"claude-opus-5-5": {}},
        },
    ]
)


def test_parse_stream_json() -> None:
    r = _parse_envelope(_STREAM + "\n", 0)
    assert r.ok and r.error is None
    assert r.text == "VERDICT: pass"
    assert r.session_id == "s-1"
    assert (r.num_turns, r.cost_usd, r.input_tokens, r.output_tokens) == (4, 0.12, 10, 20)
    assert r.cache_read_tokens == 5
    assert r.model_reported == "claude-opus-5-5"
    assert r.tool_breakdown == {"Read": 2, "Bash": 1}
    assert r.tool_calls_count == 3


def test_parse_stream_without_result_keeps_raw() -> None:
    raw = '{"type": "system", "subtype": "init"}\nKilled\n'
    r = _parse_envelope(raw, -9)
    assert not r.ok
    assert r.text == ""  # no result event, no answer: the stream is in the error
    assert r.error == "{\"type\": \"system\", \"subtype\": \"init\"}\nKilled"


def test_parse_is_error_fails_even_with_success_hint() -> None:
    raw = json.dumps(
        {"type": "result", "is_error": True, "result": "I have no credits: please /login"}
    )
    r = _parse_envelope(raw, 1)
    assert not r.ok
    assert r.error is not None and "/login" in r.error


# --- subprocess env -----------------------------------------------------------------

_ENV_CLI = """#!/usr/bin/env python3
import json, os, sys
sys.stdin.read()
print(json.dumps({"type": "result", "is_error": False,
                  "result": ",".join(sorted(k for k in os.environ
                                            if k in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID",
                                                     "CLAUDE_CODE_USE_VERTEX")))}))
"""


async def test_parent_claude_session_env_is_not_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "fake_claude.py"
    script.write_text(_ENV_CLI, encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")  # user config: must survive
    profile = ResolvedProfile(name="c", arg_mode=ArgMode.flag, cli=str(script), cli_flags=())
    result = await ClaudeCliProvider().run_agent(profile=profile, prompt="x", timeout_seconds=30)
    assert result.ok
    assert result.text == "CLAUDE_CODE_USE_VERTEX"


_FAILING_STREAM_CLI = """#!/usr/bin/env python3
import json, sys
sys.stdin.read()
count = __import__("pathlib").Path(sys.argv[0] + ".runs")
count.write_text(str(int(count.read_text()) + 1 if count.exists() else 1))
print(json.dumps({"type": "user", "message": {"content": "pytest: ECONNREFUSED 127.0.0.1"}}))
print(json.dumps({"type": "result", "is_error": True, "result": "tests failed"}))
sys.exit(1)
"""


async def test_transient_pattern_in_tool_output_does_not_retry(tmp_path: Path) -> None:
    script = tmp_path / "fake_claude.py"
    script.write_text(_FAILING_STREAM_CLI, encoding="utf-8")
    script.chmod(0o755)
    profile = ResolvedProfile(name="c", arg_mode=ArgMode.flag, cli=str(script), cli_flags=())
    result = await ClaudeCliProvider().run_agent(profile=profile, prompt="x", timeout_seconds=30)
    assert not result.ok
    assert result.error == "tests failed"
    assert (tmp_path / "fake_claude.py.runs").read_text() == "1"
