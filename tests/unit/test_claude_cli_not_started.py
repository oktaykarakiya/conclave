"""A Claude Code CLI that exits before it reads the task.

A broken or wrong binary, or one refusing an argument, exits at once without reading the prompt
on its stdin. Writing the prompt to that closed pipe must not raise (under uvloop it raised a
``RuntimeError``, which ended the task as "unhandled exception processing task"); the run fails
with ``not_started`` and a reason that quotes the CLI's first line and says what to check. A CLI
that started (it streamed JSON) and then failed is not reported that way. Deterministic: fake CLI
scripts, no real ``claude``.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from conclave.config import ArgMode
from conclave.providers import ClaudeCliProvider, ResolvedProfile
from conclave.providers.claude_cli import _not_started_error, _send_prompt
from waits import wait_until

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell scripts")

_EXITS_AT_ONCE = """#!/bin/sh
echo "error: unknown option '--frobnicate'" >&2
echo "second line" >&2
exit 1
"""

_SILENT_EXIT = """#!/bin/sh
exit 3
"""

# Started (its init event), then failed: a normal failed run, not one that never started.
_STARTED_THEN_FAILED = """#!/bin/sh
cat > /dev/null
echo '{"type": "system", "subtype": "init", "session_id": "s1"}'
echo "boom" >&2
exit 1
"""


def _cli(tmp_path: Path, body: str) -> str:
    script = tmp_path / "claude"
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def _profile(cli: str) -> ResolvedProfile:
    return ResolvedProfile(name="claude-code", arg_mode=ArgMode.flag, cli=cli)


async def test_a_cli_that_exits_at_once_fails_with_a_clear_reason(tmp_path: Path) -> None:
    cli = _cli(tmp_path, _EXITS_AT_ONCE)
    # A prompt far beyond a pipe buffer, so the CLI is gone before it is all written.
    result = await ClaudeCliProvider().run_agent(
        profile=_profile(cli), prompt="x" * 2_000_000, timeout_seconds=30
    )
    assert result.ok is False
    assert result.not_started is True
    assert result.exit_code == 1
    assert result.error == (
        "Claude Code exited with code 1 before reading the task: error: unknown option "
        "'--frobnicate'. Check that `claude --version` works and that Claude Code is logged in; "
        f"CONCLAVE_CLAUDE_BIN chooses the binary (this run used {cli})."
    )


async def test_a_silent_exit_says_it_printed_nothing(tmp_path: Path) -> None:
    result = await ClaudeCliProvider().run_agent(
        profile=_profile(_cli(tmp_path, _SILENT_EXIT)), prompt="hi", timeout_seconds=30
    )
    assert result.not_started is True
    assert (result.error or "").startswith(
        "Claude Code exited with code 3 before reading the task, printing nothing. Check"
    )


async def test_a_cli_that_started_then_failed_is_a_normal_failure(tmp_path: Path) -> None:
    result = await ClaudeCliProvider().run_agent(
        profile=_profile(_cli(tmp_path, _STARTED_THEN_FAILED)), prompt="hi", timeout_seconds=30
    )
    assert result.ok is False
    assert result.not_started is False
    assert "before reading the task" not in (result.error or "")


def test_the_closed_pipe_is_handled_under_uvloop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon runs on uvloop, whose write to a pipe the CLI already closed raised
    ``RuntimeError`` out of the provider. The provider gets the CLI's process only once it has
    exited and its stdin pipe is closed, so the write meets the closed pipe every time."""
    uvloop = pytest.importorskip("uvloop")
    cli = _cli(tmp_path, _EXITS_AT_ONCE)
    spawn = asyncio.create_subprocess_exec

    async def spawn_exited(program: Any, *args: Any, **kwargs: Any) -> Any:
        proc = await spawn(program, *args, **kwargs)
        await proc.wait()
        stdin = proc.stdin
        assert stdin is not None
        await wait_until(stdin.is_closing, "the exited CLI's stdin pipe never closed")
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_exited)

    async def run() -> Any:
        return await ClaudeCliProvider().run_agent(
            profile=_profile(cli), prompt="hello", timeout_seconds=30
        )

    loop = uvloop.new_event_loop()
    try:
        result = loop.run_until_complete(run())
    finally:
        loop.close()
    assert result.ok is False
    assert result.not_started is True
    assert "unknown option" in (result.error or "")


class _ClosedPipe:
    """A stdin whose transport closed between the check and the write (uvloop's error)."""

    def __init__(self, *, closing_first: bool) -> None:
        self._closing = closing_first
        self.writes = 0
        self.closed = False

    def is_closing(self) -> bool:
        return self._closing

    def write(self, data: bytes) -> None:
        self.writes += 1
        self._closing = True
        raise RuntimeError("unable to perform operation on <WriteUnixTransport closed=True>")

    async def drain(self) -> None:
        raise AssertionError("not reached")

    def close(self) -> None:
        self.closed = True


async def test_send_prompt_skips_and_survives_a_closed_pipe() -> None:
    already = _ClosedPipe(closing_first=True)
    await _send_prompt(already, b"task")  # type: ignore[arg-type]
    assert (already.writes, already.closed) == (0, True)

    racing = _ClosedPipe(closing_first=False)
    await _send_prompt(racing, b"task")  # type: ignore[arg-type]
    assert (racing.writes, racing.closed) == (1, True)


async def test_send_prompt_still_raises_a_runtime_error_of_an_open_pipe() -> None:
    class _Broken(_ClosedPipe):
        def write(self, data: bytes) -> None:
            raise RuntimeError("something else")

    with pytest.raises(RuntimeError, match="something else"):
        await _send_prompt(_Broken(closing_first=False), b"task")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "code", "not_started"),
    [
        ("error: bad flag\n", 1, True),
        ("", 127, True),
        ("anything\n", 0, False),  # a clean exit is never "not started"
        ('{"type": "result", "result": "x", "is_error": true}', 1, False),
        ('noise\n{"type": "system", "subtype": "init"}\n', 1, False),
        (json.dumps({"result": "x"}, indent=2), 1, False),  # one pretty-printed envelope
    ],
)
def test_not_started_means_a_failed_exit_without_any_json(
    raw: str, code: int, not_started: bool
) -> None:
    assert (_not_started_error(raw, code, "claude") is not None) is not_started


def test_a_long_first_line_is_cut() -> None:
    reason = _not_started_error("y" * 1000 + "\n", 2, "claude")
    assert reason is not None
    assert "y" * 299 + "…." in reason
    assert "y" * 300 not in reason

