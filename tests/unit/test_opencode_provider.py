"""The opencode provider's pure parts: opencode 2's JSON events, its config, command line and
environment. Deterministic: no CLI, no sandbox, no network."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from conclave.engine.blocked import find_blocked
from conclave.providers import OpencodeTarget
from conclave.providers.opencode_cli import (
    API_KEY_ENV,
    _is_transient,
    build_args,
    dispatch_env,
    opencode_config,
    parse_events,
    provider_id,
)
from conclave.providers.sandbox import SandboxSpec

_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def _ev(kind: str, **fields: object) -> str:
    return json.dumps({"type": kind, "timestamp": 1, "sessionID": "ses_1", **fields})


def _target(tmp_path: Path, **over: object) -> OpencodeTarget:
    fields: dict[str, object] = {
        "provider": "qwen",
        "model": "qwen3.8-27b",
        "base_url": "https://example.invalid/v1",
        "sandbox": SandboxSpec(root=tmp_path / "sandbox"),
        "label": "Qwen",
        "api_key": "sk-test",
        "context_window": 262144,
        "output_limit": 32768,
    }
    fields.update(over)
    return OpencodeTarget(**fields)  # type: ignore[arg-type]


def test_a_run_gives_its_text_usage_tools_and_session() -> None:
    raw = "\n".join(
        [
            _ev("step_start", part={"type": "step-start"}),
            _ev("tool_use", part={"type": "tool", "tool": "read"}),
            _ev("tool_use", part={"type": "tool", "tool": "shell"}),
            _ev(
                "step_finish",
                part={
                    "reason": "tool-calls",
                    "cost": 0,
                    "tokens": {"input": 100, "output": 20, "reasoning": 5,
                               "cache": {"read": 50, "write": 0}},
                },
            ),
            _ev("text", part={"type": "text", "text": "\n\nFixed calc.py."}),
            _ev(
                "step_finish",
                part={
                    "reason": "stop",
                    "cost": 0,
                    "tokens": {"input": 10, "output": 4, "reasoning": 1,
                               "cache": {"read": 70, "write": 2}},
                },
            ),
        ]
    )
    result = parse_events(raw, 0, now=_NOW)
    assert result.ok and result.text == "Fixed calc.py."
    assert (result.input_tokens, result.output_tokens, result.reasoning_tokens) == (110, 24, 6)
    assert (result.cache_read_tokens, result.cache_creation_tokens) == (120, 2)
    assert result.num_turns == 2 and result.session_id == "ses_1"
    assert result.tool_breakdown == {"read": 1, "shell": 1} and result.tool_calls_count == 2
    # Every cost is 0: the registry has no prices, so the cost is unknown, not free.
    assert result.cost_usd is None and result.error is None and not result.not_started


def test_each_text_part_starts_a_line() -> None:
    """A model's text parts often end without a newline (as deepseek's do): glued together, a
    last part such as a developer's BLOCKED line would not start a line."""
    raw = "\n".join(
        _ev("text", part={"type": "text", "text": text})
        for text in (
            "I'll look for the rate table.",
            "It is not at the stated path.",
            "BLOCKED: the rate table is not readable here; looked in /srv/finance",
        )
    )
    result = parse_events(raw, 0, now=_NOW)
    assert result.text == (
        "I'll look for the rate table.\nIt is not at the stated path.\n"
        "BLOCKED: the rate table is not readable here; looked in /srv/finance"
    )
    assert find_blocked(result.text) == (
        "the rate table is not readable here; looked in /srv/finance"
    )


def test_a_priced_run_sums_its_cost() -> None:
    raw = "\n".join(
        _ev("step_finish", part={"cost": c, "tokens": {"input": 1, "output": 1}})
        for c in (0.25, 0.5)
    )
    assert parse_events(raw, 0, now=_NOW).cost_usd == pytest.approx(0.75)


def test_a_refused_key_cannot_start_and_names_the_fix() -> None:
    raw = _ev("error", error={"type": "provider.auth", "message": "Invalid API key", "status": 401})
    result = parse_events(raw, 1, now=_NOW)
    assert not result.ok and result.not_started and result.quota is None
    assert "Invalid API key" in (result.error or "")
    assert "Settings → Model providers" in (result.error or "")


def test_an_unknown_model_cannot_start() -> None:
    error = {"type": "provider.error", "message": "model not found", "status": 404}
    raw = _ev("error", error=error)
    result = parse_events(raw, 1, now=_NOW)
    assert result.not_started and "does not serve this model" in (result.error or "")


def test_a_rate_limit_with_a_retry_delay_is_a_quota_with_its_reset() -> None:
    raw = _ev(
        "error",
        error={"type": "provider.rate-limit", "message": "slow down", "status": 429,
               "retryAfterMs": 90_000},
    )
    result = parse_events(raw, 1, now=_NOW)
    assert result.quota is not None and result.quota.kind == "rate_limit"
    assert result.quota.resets_at == _NOW + timedelta(seconds=90)
    assert not result.ok and not result.not_started


def test_a_rate_limit_reads_the_retry_after_header() -> None:
    raw = _ev(
        "error",
        error={"message": "Too Many Requests", "status": 429,
               "response": {"headers": {"Retry-After": "30"}}},
    )
    quota = parse_events(raw, 1, now=_NOW).quota
    assert quota is not None and quota.resets_at == _NOW + timedelta(seconds=30)


@pytest.mark.parametrize(
    "error",
    [
        {"type": "provider.quota", "message": "quota exceeded"},
        {"type": "provider.error", "message": "Insufficient balance", "status": 400},
        {"message": "payment required", "status": 402},
    ],
)
def test_a_spent_balance_is_a_billing_quota(error: dict[str, object]) -> None:
    quota = parse_events(_ev("error", error=error), 1, now=_NOW).quota
    assert quota is not None and quota.kind == "billing" and quota.resets_at is None


@pytest.mark.parametrize(
    "error",
    [
        {"type": "provider.transport", "message": "socket closed"},
        {"type": "provider.timeout", "message": "headers timed out"},
        {"type": "provider.internal", "message": "boom", "status": 500},
        {"message": "upstream: 503 Service Unavailable"},
    ],
)
def test_a_dropped_connection_runs_again(error: dict[str, object]) -> None:
    result = parse_events(_ev("error", error=error), 1, now=_NOW)
    assert not result.ok and not result.not_started and result.quota is None
    assert _is_transient(result)


def test_another_error_fails_without_a_rerun() -> None:
    result = parse_events(_ev("error", error={"type": "provider.error", "message": "bad"}), 1)
    assert not result.ok and not _is_transient(result) and not result.not_started


def test_an_exit_before_any_event_did_not_start_and_quotes_the_cli() -> None:
    result = parse_events("bwrap: setting up uid map: Permission denied\n", 1, now=_NOW)
    assert result.not_started and not result.ok
    assert "bwrap: setting up uid map: Permission denied" in (result.error or "")


def test_a_failed_run_with_events_but_no_error_event_says_why() -> None:
    raw = _ev("step_start", part={}) + "\nsomething went wrong\n"
    result = parse_events(raw, 2, now=_NOW)
    assert not result.ok and not result.not_started
    assert result.error == "something went wrong"


def test_garbled_lines_never_break_the_parse() -> None:
    raw = "{not json\n[1, 2]\n" + _ev("text", part={"text": "ok"}) + "\n"
    result = parse_events(raw, 0, now=_NOW)
    assert result.ok and result.text == "ok"


def test_the_config_holds_one_prefixed_provider_with_the_model(tmp_path: Path) -> None:
    config = opencode_config(_target(tmp_path))
    pid = provider_id("qwen")
    assert pid == "conclave-qwen"
    ref = f"{pid}/qwen3.8-27b"
    assert config["model"] == ref and config["small_model"] == ref
    assert config["enabled_providers"] == [pid]
    assert config["autoupdate"] is False and config["share"] == "disabled"
    # Web search would ask which service to use, which ends a headless run as failed.
    assert config["permission"] == {"websearch": "deny"}
    block = config["provider"][pid]
    assert block["npm"] == "@ai-sdk/openai-compatible" and block["name"] == "Qwen"
    # The key is a reference to the environment, never the value.
    assert block["options"] == {
        "baseURL": "https://example.invalid/v1",
        "apiKey": "{env:" + API_KEY_ENV + "}",
    }
    assert block["models"] == {
        "qwen3.8-27b": {"name": "qwen3.8-27b", "limit": {"context": 262144, "output": 32768}}
    }
    assert "sk-test" not in json.dumps(config)


def test_a_keyless_provider_has_no_key_option(tmp_path: Path) -> None:
    config = opencode_config(_target(tmp_path, api_key=None, output_limit=None))
    block = config["provider"]["conclave-qwen"]
    assert "apiKey" not in block["options"]
    assert block["models"]["qwen3.8-27b"]["limit"] == {"context": 262144}


def test_the_command_line_is_headless_and_resumes_on_request(tmp_path: Path) -> None:
    target = _target(tmp_path)
    args = build_args("/opt/opencode", target, None)
    assert args == [
        "/opt/opencode", "run", "--standalone", "--format", "json", "--auto", "--archived",
        "--model", "conclave-qwen/qwen3.8-27b",
    ]
    assert build_args("/opt/opencode", target, "ses_9")[-2:] == ["--session", "ses_9"]
    assert "sk-test" not in " ".join(args)


def test_the_environment_is_built_not_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "daemon-secret")
    monkeypatch.setenv("OPENCODE_CONFIG", "/home/someone/opencode.json")
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    env = dispatch_env(_target(tmp_path), {"EXTRA": "1", "OPENCODE_DISABLE_FILEWATCHER": "0"})
    assert "ANTHROPIC_API_KEY" not in env and "OPENCODE_CONFIG" not in env
    assert env[API_KEY_ENV] == "sk-test" and env["LANG"] == "de_DE.UTF-8"
    assert env["HOME"] == str(Path.home()) and env["TMPDIR"] == "/tmp"
    for flag in (
        "OPENCODE_DISABLE_PROJECT_CONFIG",
        "OPENCODE_DISABLE_CLAUDE_CODE",
        "OPENCODE_DISABLE_AUTOUPDATE",
        "OPENCODE_DISABLE_MODELS_FETCH",
        "OPENCODE_DISABLE_FREE_MODELS",
    ):
        assert env[flag] == "1"
    # The profile's extra_env wins, as on Claude Code.
    assert env["EXTRA"] == "1" and env["OPENCODE_DISABLE_FILEWATCHER"] == "0"
    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert config["model"] == "conclave-qwen/qwen3.8-27b"


def test_a_priced_model_with_effort_gives_opencode_its_cost_and_reasoning_effort(
    tmp_path: Path,
) -> None:
    config = opencode_config(
        _target(tmp_path, price_input=0.3, price_cached_input=0.006, price_output=1.2,
                effort="max")
    )
    model = config["provider"]["conclave-qwen"]["models"]["qwen3.8-27b"]
    assert model["cost"] == {"input": 0.3, "output": 1.2, "cache_read": 0.006}
    assert model["options"] == {"reasoningEffort": "max"}
    # Without a cached-input price, a cache read costs what any input does.
    plain = opencode_config(_target(tmp_path, price_input=0.3, price_output=1.2))
    plain_model = plain["provider"]["conclave-qwen"]["models"]["qwen3.8-27b"]
    assert plain_model["cost"]["cache_read"] == 0.3 and "options" not in plain_model
    # No price and no effort: neither key, as before.
    bare = opencode_config(_target(tmp_path))["provider"]["conclave-qwen"]["models"]["qwen3.8-27b"]
    assert "cost" not in bare and "options" not in bare
