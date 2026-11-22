"""Unit tests for git/shell helpers (engine/gitio.py)."""

from __future__ import annotations

import asyncio
import os
import re
import signal
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from conclave.engine.gitio import (
    CANCELLED_EXIT_CODE,
    _kill_process_group,
    run_shell,
)
from conclave.procs import RUN_TOKEN_ENV, _signal_group
from waits import wait_until

# ---------------------------------------------------------------------------
# run_shell — process-group kill on timeout
# ---------------------------------------------------------------------------


async def test_run_shell_kills_process_group_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shell that spawns children must leave no orphans after timeout.

    The shell starts a background ``sleep`` child, records its pid to a file
    so we can verify it post-timeout, then waits forever.  With
    ``start_new_session=True`` + ``os.killpg`` the entire group is reaped.
    """
    pid_file = tmp_path / "child.pid"
    # Write the background child's pid to a file so we can check it after
    # the timeout (stdout is lost when communicate() is interrupted).
    script = f"sleep 300 & echo $! > {pid_file.as_posix()}; wait"
    _start_the_timeout_once(monkeypatch, lambda: _pid_in(pid_file), "the shell never wrote a pid")
    exit_code, output = await run_shell(tmp_path, script, timeout_seconds=1)
    assert exit_code == 124, f"expected exit 124, got {exit_code}; output={output!r}"
    assert "timed out" in output

    # Read the child pid from the file.
    child_pid_str = pid_file.read_text().strip()
    assert child_pid_str, f"child pid file is empty; output={output!r}"
    child_pid = int(child_pid_str)
    await _wait_for_process_gone(child_pid)


async def test_run_shell_no_timeout_does_not_use_session(tmp_path: Path) -> None:
    """Normal path (no timeout) must still work and return clean output."""
    exit_code, output = await run_shell(tmp_path, "echo ok && exit 0")
    assert exit_code == 0
    assert "ok" in output


async def test_run_shell_timeout_graceful_exit(tmp_path: Path) -> None:
    """Command that finishes before timeout — no kill needed."""
    exit_code, output = await run_shell(tmp_path, "echo done", timeout_seconds=5)
    assert exit_code == 0
    assert "done" in output


# ---------------------------------------------------------------------------
# run_shell — process-group kill on cancel
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("timeout_seconds", [60, None])
async def test_run_shell_kills_process_group_on_cancel(
    tmp_path: Path, timeout_seconds: int | None
) -> None:
    """Setting the cancel event stops the command at once, children included."""
    pid_file = tmp_path / "child.pid"
    script = f"sleep 300 & echo $! > {pid_file.as_posix()}; wait"
    cancel = asyncio.Event()
    run = asyncio.create_task(
        run_shell(tmp_path, script, timeout_seconds=timeout_seconds, cancel_event=cancel)
    )
    child_pid = await _wait_for_pid(pid_file)

    cancel.set()
    exit_code, output = await asyncio.wait_for(run, timeout=5)

    assert exit_code == CANCELLED_EXIT_CODE
    assert output == "(command cancelled)"
    await _wait_for_process_gone(child_pid)


async def test_each_command_runs_with_a_run_token_of_its_own(tmp_path: Path) -> None:
    # A stop finds every process of the command by it, so the caller's env cannot replace it.
    runs = [
        await run_shell(tmp_path, f'echo "${RUN_TOKEN_ENV}"', env={RUN_TOKEN_ENV: "the-callers"})
        for _ in range(2)
    ]

    tokens = [output.strip() for _code, output in runs]
    assert all(re.fullmatch("[0-9a-f]{32}", token) for token in tokens)
    assert tokens[0] != tokens[1]


async def test_run_shell_starts_nothing_once_cancelled(tmp_path: Path) -> None:
    cancel = asyncio.Event()
    cancel.set()
    exit_code, output = await run_shell(
        tmp_path, "touch ran", timeout_seconds=60, cancel_event=cancel
    )
    assert (exit_code, output) == (CANCELLED_EXIT_CODE, "(command cancelled)")
    assert not (tmp_path / "ran").exists()


async def test_run_shell_with_an_unset_cancel_event_returns_the_result(tmp_path: Path) -> None:
    exit_code, output = await run_shell(
        tmp_path, "echo done; exit 3", cancel_event=asyncio.Event()
    )
    assert (exit_code, output.strip()) == (3, "done")


# ---------------------------------------------------------------------------
# _signal_group — platform guards and error handling
# ---------------------------------------------------------------------------


def test_signal_group_process_lookup_error_does_not_raise() -> None:
    """When the process group has already exited, ProcessLookupError is caught."""
    nonexistent_pid = 99999999
    # Must not raise.
    _signal_group(nonexistent_pid, signal.SIGTERM)


async def test_kill_process_group_handles_none_pid() -> None:
    """When proc.pid is None (already reaped), _kill_process_group is a no-op."""

    class _FakeProc:
        pid = None

        async def wait(self) -> None:
            pass  # pragma: no cover — not reached

    await _kill_process_group(_FakeProc(), 10)  # type: ignore[arg-type]


async def test_kill_process_group_sigterm_then_sigkill() -> None:
    """Verify SIGTERM is tried first, then SIGKILL if the process lingers."""
    hang = asyncio.Event()
    signals_sent: list[int] = []

    # Build a fake process whose wait() hangs the first time (forcing the
    # 2 s grace period to expire and trigger SIGKILL escalation), then
    # returns immediately the second time.
    class _StubbornProc:
        pid = 12345
        _wait_count = 0

        async def wait(self) -> None:
            self._wait_count += 1
            if self._wait_count == 1:
                await hang.wait()

    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)

    # Patch os.killpg and os.kill so we can record which signals are sent
    # without actually killing anything.
    def _fake_killpg(pgid: int, sig: int) -> None:
        signals_sent.append(sig)
        if sig == sigkill and len(signals_sent) >= 2:
            hang.set()

    def _fake_kill(pid: int, sig: int) -> None:
        signals_sent.append(sig)
        if sig == sigkill and len(signals_sent) >= 2:
            hang.set()

    with (
        patch.object(os, "killpg", _fake_killpg, create=True),
        patch.object(os, "kill", _fake_kill),
    ):
        await _kill_process_group(_StubbornProc(), 10)  # type: ignore[arg-type]

    assert signal.SIGTERM in signals_sent, "SIGTERM must be sent first"
    assert sigkill in signals_sent, "SIGKILL must follow if process survives SIGTERM"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pid_in(pid_file: Path) -> str:
    """What *pid_file* holds so far ("" until the shell wrote it)."""
    return pid_file.read_text().strip() if pid_file.exists() else ""


def _start_the_timeout_once(
    monkeypatch: pytest.MonkeyPatch, ready: Callable[[], object], failure: str
) -> None:
    """Hand run_shell the shell it starts only once *ready* holds. Its timeout starts when it has
    the process, so the timeout then covers what the command does next, never how long the host
    takes to start it."""
    spawn = asyncio.create_subprocess_shell

    async def spawn_when_ready(cmd: str, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await spawn(cmd, **kwargs)
        await wait_until(ready, failure)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_shell", spawn_when_ready)


async def _wait_for_pid(pid_file: Path) -> int:
    """Wait until *pid_file* holds a pid (the shell wrote it) and return it."""
    return int(await wait_until(lambda: _pid_in(pid_file), f"{pid_file} never got a pid"))


async def _wait_for_process_gone(pid: int) -> None:
    """Wait until *pid* no longer exists."""

    def gone() -> bool:
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError, OSError, SystemError):
            return True
        return False

    await wait_until(gone, f"pid {pid} never exited")
