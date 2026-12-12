"""The ``opencode`` CLI provider: opencode 2 headless, in the worker sandbox, on one model provider
of the registry (Settings → Model providers).

A dispatch runs ``opencode run --standalone --format json --auto --archived --model <ref>`` with
the prompt on stdin, inside the worker sandbox (:mod:`.sandbox`) in the dispatch's folder. Its
opencode config is built per dispatch and passed inline (``OPENCODE_CONFIG_CONTENT``): one
provider, the registry's (an OpenAI-compatible chat completions endpoint), with the dispatch's
model as its only model and default (session titles included), and ``enabled_providers`` limited
to it. The provider's key reaches opencode as :data:`API_KEY_ENV` in its environment, never on the
command line; the worker's commands see it too, as they see all of opencode's environment.

opencode loads nothing of the repository or the operator by itself: no project config (the
repository's ``opencode.json``, ``.opencode/`` and ``AGENTS.md``), no Claude Code files
(``CLAUDE.md``, skills) and no global config or credentials (the sandbox's home is its own);
Conclave sends the rule files (:mod:`conclave.engine.project_rules`). No update check, model
catalogue fetch or free models, and no web search (``permission.websearch: deny``, which also
takes the tool off the model's list): opencode's search first asks which search service to send
the query to, a question a headless run cannot answer, so a search ended the whole run failed.

The JSON events: ``step_start``, ``tool_use`` (``part.tool``), ``step_finish`` (``part.tokens``,
``part.cost``), ``text`` (``part.text``) and ``error`` (``error.type``, ``message``, ``status``,
``retryAfterMs``); each names the ``sessionID``. A request refused for a rate limit or the balance
is ``AgentResult.quota``. A dropped connection runs again, resuming the session (``--session``),
up to :data:`_MAX_ATTEMPTS` runs. A run that can never succeed as it is (opencode or the sandbox
could not start, the provider refused its key or does not serve the model) is ``not_started``.

The binary: ``CONCLAVE_OPENCODE_BIN``, else Conclave's own copy at
``$CONCLAVE_HOME/engines/opencode/current/opencode``, else ``opencode`` on PATH; opencode 2 or
later (:func:`check_engine`).
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import email.utils
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..home import conclave_home
from ..procs import tagged_env
from .base import AgentResult, OnChunk, QuotaExhausted
from .claude_cli import _cancel_tasks, _kill_process_group, _send_prompt, _wait_cancel
from .profiles import OpencodeTarget, ResolvedProfile
from .sandbox import (
    WORKSPACE,
    SandboxError,
    SandboxSpec,
    build_command,
    check_available,
    sandbox_env,
    spawn,
)

OPENCODE_BIN_ENV = "CONCLAVE_OPENCODE_BIN"
# The variable that holds the provider's key in opencode's environment.
API_KEY_ENV = "CONCLAVE_PROVIDER_API_KEY"
# opencode's npm package for an OpenAI-compatible chat completions endpoint.
_COMPATIBLE_NPM = "@ai-sdk/openai-compatible"
_MIN_MAJOR = 2
_VERSION_RE = re.compile(r"\bv?(\d+)\.(\d+)\.(\d+)")
_VERSION_TIMEOUT_S = 60.0
# A registry provider's id in opencode's config: prefixed, so a registry name never merges with
# one of opencode's own providers (openai, anthropic, opencode, …).
_PROVIDER_ID_PREFIX = "conclave-"

# What opencode leaves out of every dispatch (see the module docstring).
_ISOLATION_ENV: dict[str, str] = {
    "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE": "1",
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
    "OPENCODE_DISABLE_MODELS_FETCH": "1",
    "OPENCODE_DISABLE_FREE_MODELS": "1",
    "OPENCODE_DISABLE_FILEWATCHER": "1",
}
_CONFIG_ENV = "OPENCODE_CONFIG_CONTENT"

_MAX_ATTEMPTS = 3
_RETRY_DELAY_S = 1.0
# The error types of a dropped connection or an engine-side failure worth running again.
_TRANSIENT_TYPES = frozenset({"provider.transport", "provider.timeout", "provider.internal"})
_TRANSIENT_STATUS = frozenset({500, 502, 503, 504, 529})
_TRANSIENT_RE = re.compile(
    r"(?i)(cannot connect to api|unable to connect|econnreset|econnrefused|"
    r"etimedout|socket hang up|fetch failed|connection reset by peer|"
    r"502 bad gateway|503 service unavailable|504 gateway timeout)"
)
# The error types of a request refused for a usage limit or the balance.
_RATE_LIMIT_TYPES = frozenset({"provider.rate-limit"})
_QUOTA_TYPES = frozenset(
    {
        "provider.quota",
        "provider.free-limit",
        "provider.chatgpt-limit",
        "provider.chatgpt-workspace-limit",
    }
)
_BALANCE_RE = re.compile(
    r"(?i)(insufficient[ _]balance|insufficient[ _](?:credits?|funds|quota)|quota[ _]exceeded|"
    r"exceeded your (?:current )?quota|credit balance is too low|payment required)"
)
_RATE_LIMIT_RE = re.compile(r"(?i)(rate[ _-]limit|too many requests|usage limit)")
_ERROR_TAIL_CHARS = 500
# The start of the error of a run that failed for a transient reason (parse_events).
_TRANSIENT_MARK = "transient: "
_NOT_STARTED_LINE_CHARS = 300


def opencode_bin() -> str:
    """The opencode binary dispatches run (read at each call; see the module docstring)."""
    override = os.environ.get(OPENCODE_BIN_ENV)
    if override:
        return override
    managed = conclave_home() / "engines" / "opencode" / "current" / "opencode"
    return str(managed) if managed.is_file() else "opencode"


def provider_id(name: str) -> str:
    """The opencode config id of the registry provider *name*."""
    return f"{_PROVIDER_ID_PREFIX}{name}"


def opencode_config(target: OpencodeTarget) -> dict[str, Any]:
    """The opencode config of a dispatch on *target* (pure; see the module docstring)."""
    pid = provider_id(target.provider)
    ref = f"{pid}/{target.model}"
    limit: dict[str, int] = {"context": target.context_window}
    if target.output_limit:
        limit["output"] = target.output_limit
    options: dict[str, Any] = {"baseURL": target.base_url}
    if target.api_key:
        options["apiKey"] = "{env:" + API_KEY_ENV + "}"
    model: dict[str, Any] = {"name": target.model, "limit": limit}
    if target.price_input is not None and target.price_output is not None:
        # opencode prices each step from these (USD per million tokens).
        cost = {"input": target.price_input, "output": target.price_output}
        cost["cache_read"] = (
            target.price_cached_input
            if target.price_cached_input is not None
            else target.price_input
        )
        model["cost"] = cost
    if target.effort:
        # Sent as the request's reasoning_effort (every request of the run).
        model["options"] = {"reasoningEffort": target.effort}
    config: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        "autoupdate": False,
        "share": "disabled",
        "model": ref,
        "small_model": ref,
        "enabled_providers": [pid],
        "permission": {"websearch": "deny"},
        "provider": {
            pid: {
                "npm": _COMPATIBLE_NPM,
                "name": target.label or target.provider,
                "options": options,
                "models": {target.model: model},
            }
        },
    }
    if target.grants.mcp:
        # The agent's granted MCP servers; their {env:VAR} values come from its credentials.
        config["mcp"] = {name: dict(block) for name, block in target.grants.mcp.items()}
    return config


def build_args(binary: str, target: OpencodeTarget, session_id: str | None) -> list[str]:
    """opencode's command line for one run (pure): headless, JSON events, every permission not
    explicitly denied granted, the session archived, on *target*'s model, resuming *session_id*
    when given."""
    args = [
        binary,
        "run",
        "--standalone",
        "--format",
        "json",
        "--auto",
        "--archived",
        "--model",
        f"{provider_id(target.provider)}/{target.model}",
    ]
    if session_id:
        args += ["--session", session_id]
    return args


def dispatch_env(target: OpencodeTarget, extra_env: dict[str, str]) -> dict[str, str]:
    """opencode's environment in the sandbox: the sandbox's own (:func:`sandbox_env`), the
    isolation switches, the config, the key, then the profile's ``extra_env``."""
    env = dict(_ISOLATION_ENV)
    env[_CONFIG_ENV] = json.dumps(opencode_config(target), separators=(",", ":"))
    if target.api_key:
        env[API_KEY_ENV] = target.api_key
    env.update(target.grants.env)
    env.update(extra_env)
    return sandbox_env(target.sandbox, env, base=os.environ)


@dataclass(frozen=True)
class EngineCheck:
    """What :func:`check_engine` found: the binary's real path and version, or why it cannot
    run a dispatch."""

    binary: str
    version: str | None = None
    problem: str | None = None


_CHECKS: dict[tuple[str, float, str], EngineCheck] = {}


def check_engine(binary: str, spec: SandboxSpec) -> EngineCheck:
    """Whether *binary* is opencode 2 or later and runs in the sandbox *spec* (blocking: callers
    run it in a thread; cached per binary, modification time and network). The version is read
    inside the sandbox, so the check also proves the sandbox starts."""
    path = shutil.which(binary) if not os.path.isabs(binary) else binary
    if path is None or not os.path.isfile(path):
        return EngineCheck(
            binary=binary,
            problem=(
                f"opencode was not found ({binary}): install opencode 2 into "
                f"{conclave_home() / 'engines' / 'opencode' / 'current'}, or set "
                f"{OPENCODE_BIN_ENV}"
            ),
        )
    real = os.path.realpath(path)
    key = (real, os.path.getmtime(real), spec.network)
    if key in _CHECKS:
        return _CHECKS[key]
    sandbox_problem = check_available(spec.network)
    if sandbox_problem is not None:
        return EngineCheck(
            binary=real, problem=f"the worker sandbox cannot start: {sandbox_problem}"
        )
    try:
        command = build_command(
            spec, spec.state, [real, "--version"], writable=False, read_only=[Path(real).parent]
        )
        done = subprocess.run(
            command,
            env=sandbox_env(spec, dict(_ISOLATION_ENV), base=os.environ),
            capture_output=True,
            timeout=_VERSION_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, SandboxError) as exc:
        return EngineCheck(binary=real, problem=f"opencode could not start in the sandbox: {exc}")
    said = (done.stdout + done.stderr).decode("utf-8", errors="replace").strip()
    match = _VERSION_RE.search(said)
    if done.returncode != 0 or match is None:
        first = next((ln.strip() for ln in said.splitlines() if ln.strip()), "")
        check = EngineCheck(
            binary=real,
            problem=(
                f"`{real} --version` failed in the sandbox (exit {done.returncode}"
                f"{': ' + first[:_NOT_STARTED_LINE_CHARS] if first else ''})"
            ),
        )
    elif int(match.group(1)) < _MIN_MAJOR:
        check = EngineCheck(
            binary=real,
            version=match.group(0).lstrip("v"),
            problem=(
                f"opencode {match.group(0).lstrip('v')} ({real}) is too old: Conclave needs "
                f"opencode {_MIN_MAJOR} or later"
            ),
        )
    else:
        check = EngineCheck(binary=real, version=match.group(0).lstrip("v"))
    _CHECKS[key] = check
    return check


class OpencodeCliProvider:
    """Runs agents with the ``opencode`` CLI in the worker sandbox (see the module docstring)."""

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
        target = profile.opencode
        if target is None or cwd is None:
            return AgentResult(
                ok=False,
                not_started=True,
                error="an opencode dispatch needs its model provider and a working folder",
            )
        check = await asyncio.to_thread(check_engine, opencode_bin(), target.sandbox)
        if check.problem is not None:
            return AgentResult(ok=False, not_started=True, error=check.problem)
        env = dispatch_env(target, profile.extra_env)
        session = profile.resume_session_id
        earlier: AgentResult | None = None
        result = AgentResult(ok=False, error="opencode did not run")
        for attempt in range(_MAX_ATTEMPTS):
            if attempt > 0:
                await asyncio.sleep(_RETRY_DELAY_S)
            if cancel_event is not None and cancel_event.is_set():
                return AgentResult(ok=False, error="cancelled", cancelled=True)
            try:
                command = await asyncio.to_thread(
                    build_command,
                    target.sandbox,
                    cwd,
                    build_args(check.binary, target, session),
                    writable=target.writable,
                    read_only=[Path(check.binary).parent],
                    at=WORKSPACE,
                )
            except (OSError, SandboxError) as exc:
                return AgentResult(
                    ok=False, not_started=True, error=f"the worker sandbox cannot start: {exc}"
                )
            run_env, token = tagged_env(env)
            result = _plus_usage(
                await self._run_once(
                    command, run_env, token, prompt, timeout_seconds, on_chunk, cancel_event
                ),
                earlier,
            )
            if result.ok or result.cancelled or result.quota is not None or result.not_started:
                return result
            if not _is_transient(result):
                return result
            earlier = result
            session = result.session_id or session
        return result

    async def _run_once(
        self,
        command: list[str],
        env: dict[str, str],
        token: str,
        prompt: str,
        timeout_seconds: int,
        on_chunk: OnChunk | None,
        cancel_event: asyncio.Event | None,
    ) -> AgentResult:
        try:
            # Real OS pipes, not the loop's PIPE: see sandbox.spawn.
            spawned = await spawn(command, env=env, stdin=True)
        except OSError as exc:
            return AgentResult(
                ok=False,
                not_started=True,
                error=f"the worker sandbox could not be started ({command[0]}): {exc}",
            )
        proc = spawned.proc
        output: list[str] = []

        async def drive() -> None:
            assert spawned.stdin is not None
            stdout = spawned.stdout
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

            async def read() -> None:
                while True:
                    chunk = await stdout.read(4096)
                    text = decoder.decode(chunk, final=not chunk)
                    if text:
                        output.append(text)
                        if on_chunk is not None:
                            await on_chunk(text)
                    if not chunk:
                        break

            try:
                await asyncio.gather(_send_prompt(spawned.stdin, prompt.encode("utf-8")), read())
                await proc.wait()
            finally:
                spawned.close()

        drive_task = asyncio.create_task(drive())
        cancel_task: asyncio.Task[None] | None = None
        waiting: list[asyncio.Task[Any]] = [drive_task]
        if cancel_event is not None:
            cancel_task = asyncio.create_task(_wait_cancel(cancel_event))
            waiting.append(cancel_task)
        try:
            done, _ = await asyncio.wait(
                waiting, timeout=timeout_seconds, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            await _kill_process_group(proc.pid, token)
            with contextlib.suppress(ProcessLookupError):
                await proc.wait()
            await _cancel_tasks(drive_task, cancel_task)
            raise
        if drive_task in done:
            await _cancel_tasks(cancel_task)
            drive_task.result()
            return parse_events("".join(output), proc.returncode)
        await _kill_process_group(proc.pid, token)
        with contextlib.suppress(ProcessLookupError):
            await proc.wait()
        await _cancel_tasks(drive_task, cancel_task)
        if cancel_task is not None and cancel_task in done:
            return AgentResult(ok=False, error="cancelled", cancelled=True)
        stopped = parse_events("".join(output), proc.returncode)
        if stopped.quota is not None:
            return stopped
        return stopped.model_copy(
            update={"ok": False, "error": f"timed out after {timeout_seconds}s"}
        )


def _is_transient(result: AgentResult) -> bool:
    """A failed run worth running again: a dropped connection or an engine-side failure."""
    error = result.error or ""
    return error.startswith(_TRANSIENT_MARK) or bool(_TRANSIENT_RE.search(error))


def _add(acc: int | None, value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return acc
    return value if acc is None else acc + value


def _plus_usage(result: AgentResult, earlier: AgentResult | None) -> AgentResult:
    """*result* with the usage of the *earlier* runs of its dispatch added: opencode reports each
    run's own usage, so a dispatch that ran again used the sum."""
    if earlier is None:
        return result
    costs = [cost for cost in (earlier.cost_usd, result.cost_usd) if cost is not None]
    tools = dict(earlier.tool_breakdown)
    for name, count in result.tool_breakdown.items():
        tools[name] = tools.get(name, 0) + count
    return result.model_copy(
        update={
            "cost_usd": sum(costs) if costs else None,
            "num_turns": _add(earlier.num_turns, result.num_turns),
            "input_tokens": _add(earlier.input_tokens, result.input_tokens),
            "output_tokens": _add(earlier.output_tokens, result.output_tokens),
            "reasoning_tokens": _add(earlier.reasoning_tokens, result.reasoning_tokens),
            "cache_read_tokens": _add(earlier.cache_read_tokens, result.cache_read_tokens),
            "cache_creation_tokens": _add(
                earlier.cache_creation_tokens, result.cache_creation_tokens
            ),
            "tool_calls_count": earlier.tool_calls_count + result.tool_calls_count,
            "tool_breakdown": tools,
        }
    )


def _as_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        with contextlib.suppress(ValueError):
            return float(value.strip())
    return None


def _retry_after(headers: object, now: datetime) -> datetime | None:
    """When a 429's ``retry-after-ms`` or ``retry-after`` (seconds, or an HTTP date) response
    header says to retry, else ``None``. Header names are case-insensitive."""
    if not isinstance(headers, dict):
        return None
    lowered = {str(name).lower(): value for name, value in headers.items()}
    millis = _as_float(lowered.get("retry-after-ms"))
    if millis is not None and millis >= 0:
        with contextlib.suppress(OverflowError, ValueError):
            return now + timedelta(milliseconds=millis)
    raw = lowered.get("retry-after")
    seconds = _as_float(raw)
    if seconds is not None and seconds >= 0:
        with contextlib.suppress(OverflowError, ValueError):
            return now + timedelta(seconds=seconds)
    if isinstance(raw, str):
        with contextlib.suppress(TypeError, ValueError, IndexError, OverflowError):
            when = email.utils.parsedate_to_datetime(raw)
            return (when if when.tzinfo is not None else when.replace(tzinfo=UTC)).astimezone(UTC)
    return None


@dataclass(frozen=True)
class _Failure:
    """What one ``error`` event says."""

    message: str
    quota: QuotaExhausted | None = None
    transient: bool = False
    final: bool = False  # running again cannot help (the key, the model)


def _failure(err: dict[str, Any], now: datetime) -> _Failure:
    """The meaning of one ``error`` event's ``error`` object (opencode 2)."""
    kind = str(err.get("type") or "")
    message = str(err.get("message") or kind or json.dumps(err)[:_ERROR_TAIL_CHARS])
    raw_status = err.get("status")
    status = None if isinstance(raw_status, bool) or not isinstance(raw_status, int) else raw_status
    retry_ms = _as_float(err.get("retryAfterMs"))
    response = err.get("response")
    headers = response.get("headers") if isinstance(response, dict) else None
    resets_at: datetime | None = None
    if retry_ms is not None and retry_ms >= 0:
        with contextlib.suppress(OverflowError, ValueError):
            resets_at = now + timedelta(milliseconds=retry_ms)
    resets_at = resets_at or _retry_after(headers, now)
    said = f"{message} ({kind}{', ' + str(status) if status is not None else ''})"
    if kind in _QUOTA_TYPES or status == 402 or _BALANCE_RE.search(message):
        if resets_at is not None:
            return _Failure(said, QuotaExhausted("rate_limit", resets_at, message=message))
        return _Failure(said, QuotaExhausted("billing", message=message))
    if kind in _RATE_LIMIT_TYPES or status == 429 or _RATE_LIMIT_RE.search(message):
        return _Failure(said, QuotaExhausted("rate_limit", resets_at, message=message))
    if kind == "provider.auth" or status in (401, 403):
        return _Failure(
            f"the model provider refused its API key: {said}. Check the key in Settings → "
            "Model providers",
            final=True,
        )
    if status == 404:
        return _Failure(
            f"the model provider does not serve this model: {said}. Check the model's id in "
            "Settings → Model providers",
            final=True,
        )
    if kind in _TRANSIENT_TYPES or status in _TRANSIENT_STATUS or _TRANSIENT_RE.search(message):
        return _Failure(said, transient=True)
    return _Failure(said)


def parse_events(raw: str, exit_code: int | None, now: datetime | None = None) -> AgentResult:
    """Parse opencode 2's JSON events (one per line) into an :class:`AgentResult` (pure).

    The text is every ``text`` part's, each starting a line (a model's parts often end without a
    newline, and a line such as a developer's ``BLOCKED:`` must start one), the usage the sum of
    the ``step_finish`` parts' tokens and cost (``None`` when every cost is 0: the registry has no
    prices). Lines that are no JSON are the CLI's own messages: a failed run that streamed no
    event quotes them as ``not_started``. A run is ok when it exited 0 without an ``error`` event.
    """
    now = now if now is not None else datetime.now(UTC)
    texts: list[str] = []
    failures: list[_Failure] = []
    plain: list[str] = []
    events = 0
    cost = 0.0
    tokens_in: int | None = None
    tokens_out: int | None = None
    reasoning: int | None = None
    cache_read: int | None = None
    cache_write: int | None = None
    steps = 0
    session_id: str | None = None
    tool_breakdown: dict[str, int] = {}
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            plain.append(line)
            continue
        if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
            plain.append(line)
            continue
        events += 1
        sid = obj.get("sessionID")
        if isinstance(sid, str) and sid:
            session_id = sid
        kind = obj["type"]
        part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
        assert isinstance(part, dict)
        if kind == "text":
            text = part.get("text")
            if isinstance(text, str):
                texts.append(text)
        elif kind == "tool_use":
            name = str(part.get("tool") or "tool")
            tool_breakdown[name] = tool_breakdown.get(name, 0) + 1
        elif kind == "step_finish":
            steps += 1
            value = _as_float(part.get("cost"))
            cost += value or 0.0
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
            assert isinstance(tokens, dict)
            tokens_in = _add(tokens_in, tokens.get("input"))
            tokens_out = _add(tokens_out, tokens.get("output"))
            reasoning = _add(reasoning, tokens.get("reasoning"))
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
            assert isinstance(cache, dict)
            cache_read = _add(cache_read, cache.get("read"))
            cache_write = _add(cache_write, cache.get("write"))
        elif kind == "error":
            err = obj.get("error")
            if isinstance(err, dict):
                failures.append(_failure(err, now))
            elif err is not None:
                failures.append(_failure({"message": str(err)}, now))
    text = "\n".join(texts).strip()
    quota = next((f.quota for f in failures if f.quota is not None), None)
    ok = exit_code == 0 and not failures
    error: str | None = None
    not_started = False
    if not ok:
        if failures:
            error = "; ".join(f.message for f in failures)
            if any(f.transient for f in failures) and quota is None:
                error = _TRANSIENT_MARK + error
            not_started = any(f.final for f in failures)
        elif events == 0 and exit_code not in (0, None):
            first = next((ln for ln in plain), "")[:_NOT_STARTED_LINE_CHARS]
            said = f": {first}" if first else ", printing nothing"
            error = (
                f"opencode exited with code {exit_code} before reading the task{said}. Check "
                "the model provider in Settings → Model providers and that the worker sandbox "
                "starts (bubblewrap)"
            )
            not_started = True
        else:
            tail = "\n".join(plain)[-_ERROR_TAIL_CHARS:]
            error = tail or f"opencode exited with code {exit_code}"
    messages: list[dict[str, object]] = []
    if text or tool_breakdown:
        messages.append(
            {
                "role": "assistant",
                "text": text,
                "tools": [{"name": k, "count": v} for k, v in tool_breakdown.items()],
            }
        )
    return AgentResult(
        ok=ok,
        text=text,
        cost_usd=cost if cost > 0 else None,
        num_turns=steps or None,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_write,
        exit_code=exit_code,
        error=error,
        session_id=session_id,
        reasoning_tokens=reasoning,
        tool_calls_count=sum(tool_breakdown.values()),
        tool_breakdown=tool_breakdown,
        messages=messages,
        quota=quota,
        not_started=not_started,
    )
