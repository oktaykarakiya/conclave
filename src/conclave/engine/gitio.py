"""Async git and shell helpers used by the worktree manager and orchestrator."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..procs import stop_process, tagged_env
from ..providers.sandbox import (
    SandboxError,
    SandboxSpec,
    build_command,
    check_available,
    read_all,
    sandbox_env,
    spawn,
)


def _build_win_subprocess_kw() -> dict[str, Any]:
    # sys.platform (not os.name) so mypy skips the Windows-only branch on POSIX.
    if sys.platform != "win32":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
    si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        "startupinfo": si,
    }


_WIN_SUBPROCESS_KW: dict[str, Any] = _build_win_subprocess_kw()

# What run_shell returns for a command stopped by its cancel event: a shell's code for an
# interrupted command (128 + SIGINT), so never a pass (0), a timeout (124) or a missing
# command (127).
CANCELLED_EXIT_CODE = 130
_CANCELLED_OUTPUT = "(command cancelled)"
# How long a stopped command's shell gets to exit after SIGTERM, before every process is killed.
_LEADER_GRACE_S = 2.0
# What run_shell returns when the worker sandbox cannot start (a shell's "cannot execute").
SANDBOX_EXIT_CODE = 126

GIT_ENV = {
    # Deterministic, non-interactive git for unattended operation.
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "Conclave",
    "GIT_AUTHOR_EMAIL": "conclave@localhost",
    "GIT_COMMITTER_NAME": "Conclave",
    "GIT_COMMITTER_EMAIL": "conclave@localhost",
}


def _find_windows_posix_sh() -> tuple[str | None, str | None]:
    """Locate Git for Windows' POSIX ``sh.exe`` and its ``usr/bin`` directory."""
    if os.name != "nt":
        return None, None
    git_bin = shutil.which("git")
    if git_bin:
        git_root = Path(git_bin).resolve().parent.parent
        usr_bin = git_root / "usr" / "bin"
        usr_sh = usr_bin / "sh.exe"
        if usr_sh.is_file():
            return str(usr_sh), str(usr_bin)
        sh_candidate = git_root / "bin" / "sh.exe"
        if sh_candidate.is_file():
            extra_path = str(usr_bin) if usr_bin.is_dir() else str(sh_candidate.parent)
            return str(sh_candidate), extra_path
    sh_bin = shutil.which("sh")
    return (sh_bin, None) if sh_bin else (None, None)


async def run_git(
    cwd: Path, *args: str, env: dict[str, str] | None = None
) -> tuple[int, str]:
    """Run a git command in ``cwd``; return (exit_code, combined_output)."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, **GIT_ENV, **(env or {})},
        **_WIN_SUBPROCESS_KW,
    )
    stdout, _ = await proc.communicate()
    return proc.returncode or 0, stdout.decode("utf-8", errors="replace")


async def run_shell(
    cwd: Path,
    command: str,
    *,
    env: dict[str, str] | None = None,
    timeout_seconds: int | None = None,
    cancel_event: asyncio.Event | None = None,
    sandbox: SandboxSpec | None = None,
) -> tuple[int, str]:
    """Run a shell command (e.g. the project's test command) in ``cwd``.

    With *sandbox* the command runs in the worker sandbox (:mod:`conclave.providers.sandbox`),
    ``cwd`` writable, with the sandbox's own environment (its PATH after ``cwd/.venv/bin``) and
    *env*; a host where the sandbox cannot start returns :data:`SANDBOX_EXIT_CODE` and why.

    On timeout, or once *cancel_event* is set, every process of the command is stopped
    (:func:`_kill_process_group`): the shell's process group (pipelines, subshells, background
    jobs) and every process it started, also one in a session of its own or that daemonized
    itself. A cancelled command returns :data:`CANCELLED_EXIT_CODE`, and none starts once the event
    is set.
    """
    if cancel_event is not None and cancel_event.is_set():
        return CANCELLED_EXIT_CODE, _CANCELLED_OUTPUT
    if sandbox is not None:
        return await _run_sandboxed(cwd, command, env, timeout_seconds, cancel_event, sandbox)
    # start_new_session=True gives the shell its own process group (pgid == pid).
    # When the timeout fires we can killpg the entire group rather than just the
    # shell leader, which prevents orphaned grandchildren from outliving the parent.
    merged_env = {**os.environ, **env} if env else dict(os.environ)
    win_sh, extra_path = _find_windows_posix_sh()
    if win_sh is not None and extra_path:
        merged_env["PATH"] = f"{extra_path}{os.pathsep}{merged_env.get('PATH', '')}"

    venv_dirs: list[str] = []
    for candidate in (
        cwd / ".venv" / "Scripts",
        cwd / ".venv" / "bin",
        Path(sys.executable).parent if sys.executable else None,
    ):
        if candidate is not None and candidate.is_dir():
            cand_str = str(candidate)
            if cand_str not in venv_dirs:
                venv_dirs.append(cand_str)
    if venv_dirs:
        existing_path = merged_env.get("PATH") or merged_env.get("Path") or ""
        if "Path" in merged_env:
            merged_env.pop("Path", None)
        prefix = os.pathsep.join(venv_dirs)
        merged_env["PATH"] = f"{prefix}{os.pathsep}{existing_path}" if existing_path else prefix
    # Last, so nothing in env overrides it: a stop finds every process of the command by it.
    merged_env, token = tagged_env(merged_env)

    if win_sh is not None:
        proc = await asyncio.create_subprocess_exec(
            win_sh,
            "-c",
            command,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=merged_env,
            start_new_session=True,
            **_WIN_SUBPROCESS_KW,
        )
    else:
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=merged_env,
            start_new_session=True,
            **_WIN_SUBPROCESS_KW,
        )
    return await _finish(proc, token, timeout_seconds, cancel_event)


async def _run_sandboxed(
    cwd: Path,
    command: str,
    env: dict[str, str] | None,
    timeout_seconds: int | None,
    cancel_event: asyncio.Event | None,
    sandbox: SandboxSpec,
) -> tuple[int, str]:
    """:func:`run_shell` in the worker sandbox *sandbox*."""
    problem = await asyncio.to_thread(check_available, sandbox.network)
    if problem is None:
        try:
            argv = await asyncio.to_thread(
                build_command, sandbox, cwd, ["/bin/sh", "-c", command], writable=True
            )
        except (OSError, SandboxError) as exc:
            problem = str(exc)
    if problem is not None:
        return SANDBOX_EXIT_CODE, f"(the worker sandbox cannot start: {problem})"
    sandboxed = sandbox_env(sandbox, env, base=os.environ)
    venv_bin = cwd / ".venv" / "bin"
    if venv_bin.is_dir():
        sandboxed["PATH"] = f"{venv_bin}{os.pathsep}{sandboxed['PATH']}"
    run_env, token = tagged_env(sandboxed)
    # Real OS pipes, not the loop's PIPE: see sandbox.spawn.
    spawned = await spawn(argv, env=run_env, stdin=False)
    return await _finish(
        spawned.proc, token, timeout_seconds, cancel_event, output=lambda: read_all(spawned)
    )


async def _finish(
    proc: asyncio.subprocess.Process,
    token: str,
    timeout_seconds: int | None,
    cancel_event: asyncio.Event | None,
    *,
    output: Callable[[], Awaitable[bytes]] | None = None,
) -> tuple[int, str]:
    """Wait for the shell *proc* to end, stopping it at the timeout or once cancelled. *output*
    reads its output to the end (by default ``proc.communicate()``)."""

    async def _communicate() -> bytes:
        if output is not None:
            return await output()
        stdout, _ = await proc.communicate()
        return stdout

    if timeout_seconds is None and cancel_event is None:
        stdout = await _communicate()
        return proc.returncode or 0, stdout.decode("utf-8", errors="replace")
    # Neither a timeout nor a cancel *cancels* communicate(): cancelling it mid-read leaves the
    # subprocess pipe transport dangling, which asyncio later GC-warns about ("Exception ignored
    # in BaseSubprocessTransport.__del__"). asyncio.wait (unlike wait_for) cancels nothing, so it
    # keeps running while the process is killed, and is then awaited so the transport closes.
    comm = asyncio.ensure_future(_communicate())
    stop = asyncio.ensure_future(cancel_event.wait()) if cancel_event is not None else None
    try:
        await asyncio.wait(
            {comm} if stop is None else {comm, stop},
            timeout=timeout_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        if stop is not None:
            stop.cancel()
    if comm.done():
        stdout = comm.result()
        return proc.returncode or 0, stdout.decode("utf-8", errors="replace")
    await _kill_process_group(proc, timeout_seconds or 0, token)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(comm, timeout=1.0)
    if not comm.done():
        comm.cancel()
    if cancel_event is not None and cancel_event.is_set():
        return CANCELLED_EXIT_CODE, _CANCELLED_OUTPUT
    return 124, f"(command timed out after {timeout_seconds}s)"


# --- Internal helpers ---------------------------------------------------------


async def _kill_process_group(
    proc: asyncio.subprocess.Process, timeout_seconds: int, token: str | None = None
) -> None:
    """Stop *proc* and every process it started (:func:`conclave.procs.stop_process`): SIGTERM,
    up to :data:`_LEADER_GRACE_S` for the shell to exit, then SIGKILL, also when the shell has
    exited. That reaches a child that ignores SIGTERM, one in a session of its own, and, by
    *token* (the command's ``CONCLAVE_RUN_TOKEN``), one that daemonized itself. Windows uses
    ``taskkill /F /T``.

    When ``start_new_session=True`` was used the process pgid equals its pid.
    """
    pid = proc.pid
    if pid is None:
        return  # already reaped — nothing to do

    async def shell_exits() -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=_LEADER_GRACE_S)

    await stop_process(pid, token, shell_exits)
    await proc.wait()
