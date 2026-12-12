"""An opencode dispatch end to end: the provider runs a fake opencode in a fake bubblewrap.

The fake bubblewrap (``CONCLAVE_BWRAP_BIN``) runs the command after ``--`` in ``--chdir``, so
the test runs on any host; ``test_sandbox.py`` covers the real one. The fake opencode records
what it was given and answers as opencode 2 does (``--format json`` events). Also the dispatch
profile: the registry provider, its key and the sandbox for each folder. Deterministic: no
network, no real CLI.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

import pytest

from conclave.config import ArgMode, ConclaveConfig
from conclave.db import Database, OffPeak, ProviderModel
from conclave.db import repositories as repo
from conclave.engine import dispatch_profile as dispatch_profile_module
from conclave.engine.dispatch_profile import (
    DispatchProfileError,
    dispatch_effort,
    price_factor,
    resolve_dispatch_profile,
)
from conclave.engine.project_rules import (
    SANDBOX_NOTE,
    ProjectRules,
    read_project_rules,
    rules_for_dispatch,
)
from conclave.providers import (
    OpencodeCliProvider,
    OpencodeTarget,
    ResolvedProfile,
    opencode_cli,
    sandbox,
)
from conclave.providers.opencode_cli import opencode_config
from conclave.providers.sandbox import SandboxSpec

_FAKE_BWRAP = f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
cwd = args[args.index("--chdir") + 1] if "--chdir" in args else os.getcwd()
# A folder shown at another path (the worker's /workspace) is its source here.
shown = {{args[i + 2]: args[i + 1] for i, a in enumerate(args) if a in ("--bind", "--ro-bind")}}
argv = args[args.index("--") + 1:]
os.chdir(shown.get(cwd, cwd))
os.execvp(argv[0], argv)
"""

# pasta runs what follows its "--" (the network namespace is the real one's job).
_FAKE_PASTA = f"""#!{sys.executable}
import os, sys
args = sys.argv[1:]
argv = args[args.index("--") + 1:]
os.execvp(argv[0], argv)
"""

# MODE: ok | flaky (a dropped connection, then ok) | auth | rate | sleep | old | silent-fail
_FAKE_OPENCODE = f"""#!{sys.executable}
import json, os, sys, time
args = sys.argv[1:]
mode = os.environ.get("FAKE_MODE", "ok")
if args == ["--version"]:
    print("1.9.0" if mode == "old" else "2.4.3")
    sys.exit(0)
record = os.environ["FAKE_RECORD"]
runs = []
if os.path.exists(record):
    with open(record) as fh:
        runs = json.load(fh)
prompt = sys.stdin.read()
runs.append({{
    "args": args,
    "cwd": os.getcwd(),
    "prompt": prompt,
    "env": sorted(os.environ),
    "key": os.environ.get("CONCLAVE_PROVIDER_API_KEY"),
    "config": json.loads(os.environ.get("OPENCODE_CONFIG_CONTENT", "{{}}")),
}})
with open(record, "w") as fh:
    json.dump(runs, fh)

def ev(kind, **fields):
    print(json.dumps({{"type": kind, "timestamp": 1, "sessionID": "ses_fake", **fields}}),
          flush=True)

def step(n):
    ev("step_finish", part={{"cost": 0, "tokens": {{"input": n, "output": 1, "reasoning": 0,
                                                    "cache": {{"read": 0, "write": 0}}}}}})

if mode == "silent-fail":
    print("Error: something broke before the session", flush=True)
    sys.exit(1)
ev("step_start", part={{}})
if mode == "sleep":
    time.sleep(30)
if mode == "flaky" and len(runs) == 1:
    step(5)
    ev("error", error={{"type": "provider.transport", "message": "socket hang up"}})
    sys.exit(1)
if mode == "auth":
    ev("error", error={{"type": "provider.auth", "message": "Invalid API key", "status": 401}})
    sys.exit(1)
if mode == "rate":
    ev("error", error={{"type": "provider.rate-limit", "message": "slow down", "status": 429,
                       "retryAfterMs": 60000}})
    sys.exit(1)
ev("tool_use", part={{"tool": "read"}})
step(10)
ev("text", part={{"text": "done: " + prompt}})
step(2)
"""


def _script(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o755)
    return path


@pytest.fixture
def fakes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Path]]:
    bins = tmp_path / "bins"
    bins.mkdir()
    bwrap = _script(bins / "bwrap", _FAKE_BWRAP)
    pasta = _script(bins / "pasta", _FAKE_PASTA)
    engine = tmp_path / "engine"
    engine.mkdir()
    opencode = _script(engine / "opencode", _FAKE_OPENCODE)
    monkeypatch.setenv("CONCLAVE_BWRAP_BIN", str(bwrap))
    monkeypatch.setenv("CONCLAVE_PASTA_BIN", str(pasta))
    monkeypatch.setenv("CONCLAVE_OPENCODE_BIN", str(opencode))
    monkeypatch.setattr(opencode_cli, "_RETRY_DELAY_S", 0.0)
    sandbox._probe.cache_clear()
    sandbox._probe_network.cache_clear()
    opencode_cli._CHECKS.clear()
    worktree = tmp_path / "home" / "projects" / "p1" / "worktrees" / "task-1"
    worktree.mkdir(parents=True)
    yield {"worktree": worktree, "record": tmp_path / "record.json", "opencode": opencode}
    sandbox._probe.cache_clear()
    sandbox._probe_network.cache_clear()
    opencode_cli._CHECKS.clear()


def _profile(
    tmp_path: Path, fakes: dict[str, Path], mode: str = "ok", **over: Any
) -> ResolvedProfile:
    target = OpencodeTarget(
        provider="qwen",
        model="qwen3.8-27b",
        base_url="https://example.invalid/v1",
        sandbox=SandboxSpec(root=tmp_path / "sbx"),
        api_key="sk-dispatch",
        context_window=262144,
    )
    return ResolvedProfile(
        name="opencode",
        arg_mode=ArgMode.flag,
        model="opencode/qwen/qwen3.8-27b",
        extra_env={"FAKE_MODE": mode, "FAKE_RECORD": str(fakes["record"])},
        opencode=target,
        **over,
    )


def _runs(fakes: dict[str, Path]) -> list[dict[str, Any]]:
    if not fakes["record"].exists():
        return []
    runs: list[dict[str, Any]] = json.loads(fakes["record"].read_text())
    return runs


async def _run(
    tmp_path: Path, fakes: dict[str, Path], mode: str = "ok", limit_s: int = 30, **kw: Any
) -> Any:
    return await OpencodeCliProvider().run_agent(
        profile=_profile(tmp_path, fakes, mode),
        prompt="Fix the bug in calc.py",
        timeout_seconds=limit_s,
        cwd=fakes["worktree"],
        **kw,
    )


async def test_a_run_sends_the_prompt_on_stdin_with_the_built_config_and_key(
    tmp_path: Path, fakes: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "daemon-secret")
    chunks: list[str] = []

    async def on_chunk(text: str) -> None:
        chunks.append(text)

    result = await _run(tmp_path, fakes, on_chunk=on_chunk)
    assert result.ok, result.error
    assert result.text == "done: Fix the bug in calc.py"
    assert (result.input_tokens, result.num_turns, result.session_id) == (12, 2, "ses_fake")
    assert result.tool_breakdown == {"read": 1} and "".join(chunks).count("step_finish") == 2
    (run,) = _runs(fakes)
    assert run["prompt"] == "Fix the bug in calc.py" and run["cwd"] == str(fakes["worktree"])
    assert run["args"][:2] == ["run", "--standalone"]
    assert run["args"][-2:] == ["--model", "conclave-qwen/qwen3.8-27b"]
    assert "Fix the bug" not in " ".join(run["args"])  # the prompt is never on the command line
    assert run["key"] == "sk-dispatch" and "ANTHROPIC_API_KEY" not in run["env"]
    assert "CONCLAVE_RUN_TOKEN" in run["env"]
    assert run["config"]["enabled_providers"] == ["conclave-qwen"]
    assert "sk-dispatch" not in json.dumps(run["config"])


async def test_a_dropped_connection_resumes_the_session_and_sums_the_usage(
    tmp_path: Path, fakes: dict[str, Path]
) -> None:
    result = await _run(tmp_path, fakes, "flaky")
    assert result.ok, result.error
    first, second = _runs(fakes)
    assert "--session" not in first["args"]
    assert second["args"][-2:] == ["--session", "ses_fake"]
    assert result.input_tokens == 5 + 12 and result.num_turns == 3


async def test_a_refused_key_does_not_start_and_is_not_retried(
    tmp_path: Path, fakes: dict[str, Path]
) -> None:
    result = await _run(tmp_path, fakes, "auth")
    assert result.not_started and not result.ok
    assert "Settings → Model providers" in result.error
    assert len(_runs(fakes)) == 1


async def test_a_rate_limit_is_a_quota_for_the_gate(
    tmp_path: Path, fakes: dict[str, Path]
) -> None:
    result = await _run(tmp_path, fakes, "rate")
    assert result.quota is not None and result.quota.kind == "rate_limit"
    assert result.quota.resets_at is not None and len(_runs(fakes)) == 1


async def test_an_exit_before_any_event_did_not_start(
    tmp_path: Path, fakes: dict[str, Path]
) -> None:
    result = await _run(tmp_path, fakes, "silent-fail")
    assert result.not_started and "something broke" in result.error


async def test_a_timeout_and_a_cancel_stop_the_run(
    tmp_path: Path, fakes: dict[str, Path]
) -> None:
    timed_out = await _run(tmp_path, fakes, "sleep", limit_s=1)
    assert not timed_out.ok and "timed out after 1s" in timed_out.error

    cancel = asyncio.Event()
    run = asyncio.create_task(_run(tmp_path, fakes, "sleep", cancel_event=cancel))
    await asyncio.sleep(0.5)
    cancel.set()
    result = await asyncio.wait_for(run, 10)
    assert result.cancelled and not result.ok


async def test_an_old_or_missing_opencode_or_sandbox_does_not_start(
    tmp_path: Path, fakes: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    old = await _run(tmp_path, fakes, "old")
    # The version check runs without the dispatch's env: the fake answers 2.4.3 there.
    assert old.ok
    old_bin = _script(tmp_path / "engine" / "opencode-old", _FAKE_OPENCODE.replace(
        'print("1.9.0" if mode == "old" else "2.4.3")', 'print("opencode 1.9.0")'))
    monkeypatch.setenv("CONCLAVE_OPENCODE_BIN", str(old_bin))
    too_old = await _run(tmp_path, fakes)
    assert too_old.not_started and "too old" in too_old.error

    monkeypatch.setenv("CONCLAVE_OPENCODE_BIN", str(tmp_path / "missing" / "opencode"))
    missing = await _run(tmp_path, fakes)
    assert missing.not_started and "opencode was not found" in missing.error

    monkeypatch.setenv("CONCLAVE_OPENCODE_BIN", str(fakes["opencode"]))
    monkeypatch.setenv("CONCLAVE_BWRAP_BIN", str(tmp_path / "missing" / "bwrap"))
    opencode_cli._CHECKS.clear()
    no_sandbox = await _run(tmp_path, fakes)
    assert no_sandbox.not_started and "the worker sandbox cannot start" in no_sandbox.error


async def test_an_isolated_network_without_pasta_does_not_start_and_names_the_fix(
    tmp_path: Path, fakes: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    monkeypatch.setenv("CONCLAVE_PASTA_BIN", str(tmp_path / "missing" / "pasta"))
    refused = await _run(tmp_path, fakes)
    assert refused.not_started and "passt" in (refused.error or "")
    assert "execution.sandbox_network to host" in (refused.error or "")
    # On the host's network the sandbox needs no pasta.
    profile = _profile(tmp_path, fakes)
    assert profile.opencode is not None
    host = replace(
        profile,
        opencode=replace(
            profile.opencode, sandbox=SandboxSpec(root=tmp_path / "sbx", network="host")
        ),
    )
    done = await OpencodeCliProvider().run_agent(
        profile=host, prompt="hi", timeout_seconds=30, cwd=fakes["worktree"]
    )
    assert done.ok, done.error


async def test_a_dispatch_without_its_target_or_folder_does_not_start(tmp_path: Path) -> None:
    profile = ResolvedProfile(name="opencode", arg_mode=ArgMode.flag, model="opencode/q/m")
    result = await OpencodeCliProvider().run_agent(
        profile=profile, prompt="p", timeout_seconds=5, cwd=tmp_path
    )
    assert result.not_started


# --- the dispatch profile -------------------------------------------------------------------


async def _registry(db: Database) -> None:
    await repo.save_model_provider(
        db,
        name="qwen",
        label="Qwen",
        base_url="https://example.invalid/v1",
        models=[ProviderModel(id="qwen3.8-27b", context_window=262144, output_limit=8192)],
        api_key="sk-profile",
    )


async def test_an_opencode_model_gets_its_provider_key_and_sandbox(
    db: Database, tmp_path: Path
) -> None:
    await _registry(db)
    home = tmp_path / "home"
    config = ConclaveConfig.model_validate(
        {"execution": {"sandbox_tool_paths": ["~/.local/node"]}}
    )
    worktree = home / "projects" / "p1" / "worktrees" / "t1"
    worktree.mkdir(parents=True)
    profile = await resolve_dispatch_profile(
        db, config, project_id="p1", model="opencode/qwen/qwen3.8-27b", effort="high",
        cwd=worktree, home=home,
    )
    target = profile.opencode
    assert target is not None and profile.name == "opencode" and profile.effort is None
    assert (target.provider, target.model, target.api_key) == ("qwen", "qwen3.8-27b", "sk-profile")
    assert (target.context_window, target.output_limit, target.writable) == (262144, 8192, True)
    assert target.sandbox.root == home / "projects" / "p1" / "sandbox"
    assert target.sandbox.tool_paths == ("~/.local/node",)
    assert "sk-profile" not in repr(profile)

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    planning = await resolve_dispatch_profile(
        db, config, project_id="p1", model="opencode/qwen/qwen3.8-27b", effort=None,
        cwd=checkout, home=home,
    )
    assert planning.opencode is not None and planning.opencode.writable is False
    # Another project's worktree is not this one's.
    other = home / "projects" / "p2" / "worktrees" / "t1"
    other.mkdir(parents=True)
    foreign = await resolve_dispatch_profile(
        db, config, project_id="p1", model="opencode/qwen/qwen3.8-27b", effort=None,
        cwd=other, home=home,
    )
    assert foreign.opencode is not None and foreign.opencode.writable is False


async def test_a_claude_model_gets_the_claude_code_profile(db: Database, tmp_path: Path) -> None:
    config = ConclaveConfig.model_validate({"execution": {"worker_isolation": False}})
    profile = await resolve_dispatch_profile(
        db, config, project_id="p1", model="claude-code/opus", effort="high", cwd=tmp_path,
        home=tmp_path,
    )
    assert (profile.name, profile.model, profile.effort, profile.isolated) == (
        "claude-code", "claude-code/opus", "high", False,
    )
    assert profile.opencode is None


@pytest.mark.parametrize(
    ("model", "says"),
    [("opencode/nope/m", "not in the registry"), ("opencode/qwen/other", "has no model")],
)
async def test_a_model_the_registry_lacks_names_the_fix(
    db: Database, tmp_path: Path, model: str, says: str
) -> None:
    await _registry(db)
    with pytest.raises(DispatchProfileError, match=says) as raised:
        await resolve_dispatch_profile(
            db, ConclaveConfig(), project_id="p1", model=model, effort=None, cwd=tmp_path,
            home=tmp_path,
        )
    assert "Settings → Model providers" in str(raised.value)


def test_an_opencode_worker_gets_every_rule_file_and_the_sandbox_note(tmp_path: Path) -> None:
    """opencode loads no rule file itself (OPENCODE_DISABLE_PROJECT_CONFIG and
    OPENCODE_DISABLE_CLAUDE_CODE), so Conclave sends AGENTS.md and CLAUDE.md, then the note."""
    root = tmp_path / "wt"
    root.mkdir()
    (root / "AGENTS.md").write_text("agents rule\n")
    (root / "CLAUDE.md").write_text("claude rule\n")
    rules = read_project_rules(root)
    text = rules_for_dispatch(rules, _profile(tmp_path, {"record": tmp_path / "r"}))
    assert "agents rule" in text and "claude rule" in text
    assert text.endswith(SANDBOX_NOTE)
    assert rules_for_dispatch(ProjectRules(), _profile(tmp_path, {"record": tmp_path / "r"})) == (
        SANDBOX_NOTE
    )


async def _priced_registry(db: Database) -> None:
    await repo.save_model_provider(
        db,
        name="deepseek",
        label="DeepSeek",
        base_url="https://example.invalid/v1",
        models=[
            ProviderModel(
                id="deepseek-flash",
                context_window=1048576,
                price_input=0.3,
                price_cached_input=0.006,
                price_output=1.2,
                efforts=["low", "high", "max"],
            ),
            ProviderModel(id="plain", context_window=131072),
        ],
        api_key="sk-profile",
    )


@pytest.mark.parametrize(
    ("model", "requested", "used", "clamped"),
    [
        ("opencode/deepseek/deepseek-flash", None, None, False),  # auto: the endpoint's default
        ("opencode/deepseek/deepseek-flash", "max", "max", False),
        ("opencode/deepseek/deepseek-flash", "xhigh", "high", True),  # nearest, lower on a tie
        ("opencode/deepseek/deepseek-flash", "medium", "low", True),
        ("opencode/deepseek/plain", "max", None, True),  # lists no levels
        ("opencode/deepseek/missing", "max", None, True),
        ("opencode/other/x", "high", None, True),
        ("claude-code/claude-opus-5-5", None, "xhigh", False),
    ],
)
async def test_an_opencode_seat_gets_the_effort_its_registry_model_accepts(
    db: Database, model: str, requested: str | None, used: str | None, clamped: bool
) -> None:
    await _priced_registry(db)
    choice = await dispatch_effort(db, model, requested)
    assert (choice.used, choice.clamped) == (used, clamped)


async def test_a_priced_model_gives_its_dispatch_the_price_and_effort(
    db: Database, tmp_path: Path
) -> None:
    await _priced_registry(db)
    home = tmp_path / "home"
    profile = await resolve_dispatch_profile(
        db, ConclaveConfig(), project_id="p1", model="opencode/deepseek/deepseek-flash",
        effort="max", cwd=None, home=home,
    )
    target = profile.opencode
    assert target is not None and profile.effort == "max" == target.effort
    assert (target.price_input, target.price_cached_input, target.price_output) == (
        0.3, 0.006, 1.2,
    )
    # A level the model does not list never reaches the endpoint.
    odd = await resolve_dispatch_profile(
        db, ConclaveConfig(), project_id="p1", model="opencode/deepseek/deepseek-flash",
        effort="xhigh", cwd=None, home=home,
    )
    assert odd.opencode is not None and odd.opencode.effort is None and odd.effort is None


@pytest.mark.parametrize(
    ("hour", "minute", "factor"),
    [(16, 29, 1.0), (16, 30, 0.5), (23, 59, 0.5), (0, 29, 0.5), (0, 30, 1.0), (9, 0, 1.0)],
)
def test_an_offpeak_window_across_midnight_prices_by_the_minute(
    hour: int, minute: int, factor: float
) -> None:
    window = OffPeak(start="16:30", end="00:30", factor=0.5)
    assert price_factor(window, datetime(2026, 12, 12, hour, minute, tzinfo=UTC)) == factor
    assert price_factor(None, datetime(2026, 12, 12, hour, minute, tzinfo=UTC)) == 1.0


def test_an_offpeak_window_within_a_day_and_another_time_zone() -> None:
    window = OffPeak(start="01:00", end="03:00", factor=0.25)
    # 03:30 in UTC+2 is 01:30 UTC: inside.
    plus2 = timezone(timedelta(hours=2))
    assert price_factor(window, datetime(2026, 12, 12, 3, 30, tzinfo=plus2)) == 0.25
    assert price_factor(window, datetime(2026, 12, 12, 3, 0, tzinfo=UTC)) == 1.0


async def test_a_dispatch_in_the_offpeak_window_is_priced_lower(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _priced_registry(db)
    provider = await repo.get_model_provider(db, "deepseek")
    assert provider is not None
    await repo.save_model_provider(
        db, name="deepseek", label=provider.label, base_url=provider.base_url,
        models=provider.models, offpeak=OffPeak(start="16:30", end="00:30", factor=0.5),
    )

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> _Clock:
            return cls(2026, 12, 12, 18, 0, tzinfo=UTC)

    monkeypatch.setattr(dispatch_profile_module, "datetime", _Clock)
    profile = await resolve_dispatch_profile(
        db, ConclaveConfig(), project_id="p1", model="opencode/deepseek/deepseek-flash",
        effort=None, cwd=None, home=tmp_path / "home",
    )
    target = profile.opencode
    assert target is not None
    assert (target.price_input, target.price_cached_input, target.price_output) == (
        0.15, 0.003, 0.6,
    )
    # The opencode config carries the lower price, so each step reports its real cost.
    cost = opencode_config(target)["provider"]["conclave-deepseek"]["models"]["deepseek-flash"]
    assert cost["cost"] == {"input": 0.15, "cache_read": 0.003, "output": 0.6}
