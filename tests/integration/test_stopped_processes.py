"""A stopped agent CLI or shell command leaves no process behind, and stops nothing else.

A cancel or a timeout of an opencode dispatch (in the worker sandbox and without it), of a Claude
Code dispatch and of a ``run_shell`` command ends every process the stopped command started:

- a child in a session of its own, while its parent lives on (as opencode's bash tool starts a
  command);
- a daemonized child, whose parent has exited;
- a child that ignores SIGTERM.

A concurrent command's processes (another run token) and a process Conclave did not start live
on. A fake ``opencode``, a fake ``claude`` and a shell command each start those three children,
and every process carries a mark (``processes.MARK_ENV``) by which the test finds it on the
host, also inside the sandbox's own PID namespace. The real CLIs never start. Linux only.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import sys
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from conclave.config import ArgMode, WorkerSandbox
from conclave.engine.gitio import CANCELLED_EXIT_CODE, run_shell
from conclave.providers import AgentResult, opencode_cli
from conclave.providers.claude_cli import ClaudeCliProvider
from conclave.providers.opencode_cli import OpenCodeCliProvider
from conclave.providers.profiles import ResolvedProfile
from conclave.providers.sandbox import sandbox_status
from processes import MARK_ENV, Process, alive, ignores_sigterm, kill_marked, marked
from waits import wait_until

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="finds processes in /proc")

_SANDBOX = sandbox_status() if sys.platform == "linux" else None
needs_bwrap = pytest.mark.skipif(
    _SANDBOX is None or not _SANDBOX.available,
    reason=f"the worker sandbox is unavailable here: {_SANDBOX.reason if _SANDBOX else ''}",
)

_SLEEP = "import time; time.sleep(300)"
# Starts the three children, each marked "<the command's mark>:<kind>"; its process lives on.
_CHILDREN = f'''
import os, subprocess, sys, time

MARK = os.environ[{MARK_ENV!r}]


def start(kind, code, **options):
    env = {{**os.environ, {MARK_ENV!r}: MARK + ":" + kind}}
    return subprocess.Popen([sys.executable, "-c", code], env=env, **options)


# In a session of its own, as opencode's bash tool starts a command; this process lives on.
start("session", {_SLEEP!r}, start_new_session=True)
# Daemonized: the launcher starts it in a session of its own and exits.
daemon = {{**os.environ, {MARK_ENV!r}: MARK + ":daemon"}}
start(
    "launcher",
    "import subprocess, sys; "
    f"subprocess.Popen([sys.executable, '-c', {_SLEEP!r}], env={{daemon!r}}, "
    "start_new_session=True)",
).wait()
# Ignores SIGTERM.
start("stubborn", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
      "time.sleep(300)")
'''
_CHILD_KINDS = ("session", "daemon", "stubborn")


@dataclass(frozen=True)
class _Host:
    root: Path
    worktree: Path
    opencode: Path  # the fake CLIs
    claude: Path
    children: Path  # the shell command's script
    # Unique to this test, also across test sessions running at once on this host.
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def mark(self, name: str) -> str:
        return f"{self.run_id}-{name}"


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Host]:
    # Temporary operator folders: a sandboxed dispatch mounts Conclave's own over them.
    for var in [name for name in os.environ if name.startswith("OPENCODE_")]:
        monkeypatch.delenv(var)
    monkeypatch.delenv("CONCLAVE_BWRAP_BIN", raising=False)
    for var, folder in (
        ("HOME", "home"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_STATE_HOME", "state"),
        ("CONCLAVE_HOME", "conclave"),
    ):
        (tmp_path / folder).mkdir()
        monkeypatch.setenv(var, str(tmp_path / folder))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    header = f"#!{sys.executable}\nimport json, sys, time\n"
    run = f"{_CHILDREN}\nsys.stdin.read()\ntime.sleep(300)\n"
    host = _Host(
        root=tmp_path,
        worktree=tmp_path / "worktree",
        opencode=bin_dir / "opencode",
        claude=bin_dir / "claude",
        children=bin_dir / "children.py",
    )
    host.worktree.mkdir()
    debug = "if sys.argv[1:3] == ['debug', 'config']:\n    print('{}')\n    sys.exit(0)\n"
    host.opencode.write_text(header + debug + run, encoding="utf-8")
    host.claude.write_text(header + run, encoding="utf-8")
    host.children.write_text(_CHILDREN + "\ntime.sleep(300)\n", encoding="utf-8")
    for script in (host.opencode, host.claude):
        script.chmod(0o755)
    monkeypatch.setattr(opencode_cli, "_OPENCODE_BIN", str(host.opencode))
    yield host
    kill_marked(host.mark(""))  # whatever a failed test left behind


# A stoppable command: started with a mark, a cancel event and a timeout, it returns its result.
_Command = Callable[[_Host, str, asyncio.Event, int], Awaitable[Any]]


def _agent(profile: ResolvedProfile, provider: Any) -> _Command:
    async def run(
        host: _Host, mark: str, cancel: asyncio.Event, timeout_seconds: int
    ) -> AgentResult:
        result: AgentResult = await provider().run_agent(
            # The mark reaches the CLI as a profile's extra_env does; cli is Claude Code's only.
            profile=replace(profile, extra_env={MARK_ENV: mark}, cli=str(host.claude)),
            prompt="hi",
            timeout_seconds=timeout_seconds,
            cwd=host.worktree,
            cancel_event=cancel,
        )
        return result

    return run


def _opencode(sandbox: WorkerSandbox) -> _Command:
    profile = ResolvedProfile(
        name="opencode",
        arg_mode=ArgMode.inherit,
        model="deepseek/deepseek-chat",
        isolated=True,
        sandbox=sandbox,
    )
    return _agent(profile, OpenCodeCliProvider)


async def _shell(
    host: _Host, mark: str, cancel: asyncio.Event, timeout_seconds: int
) -> tuple[int, str]:
    return await run_shell(
        host.worktree,
        shlex.join([sys.executable, str(host.children)]),
        env={MARK_ENV: mark},
        timeout_seconds=timeout_seconds,
        cancel_event=cancel,
    )


_CLAUDE = _agent(
    ResolvedProfile(name="claude-code", arg_mode=ArgMode.flag, model="opus"), ClaudeCliProvider
)
_COMMANDS = [
    pytest.param(_opencode(WorkerSandbox.required), id="opencode-sandboxed", marks=needs_bwrap),
    pytest.param(_opencode(WorkerSandbox.off), id="opencode"),
    pytest.param(_CLAUDE, id="claude-code"),
    pytest.param(_shell, id="run_shell"),
]


def _ready(mark: str) -> dict[str, Process] | None:
    """The command's three children once they all run (the launcher gone, SIGTERM ignored)."""
    found = {kind: marked(f"{mark}:{kind}") for kind in _CHILD_KINDS}
    if any(len(processes) != 1 for processes in found.values()):
        return None
    children = {kind: processes[0] for kind, processes in found.items()}
    if any(alive(process) for process in marked(f"{mark}:launcher")):
        return None
    return children if ignores_sigterm(children["stubborn"]) else None


def _start_the_timeout_once_ready(
    monkeypatch: pytest.MonkeyPatch, mark: str
) -> dict[str, list[Process]]:
    """Hand the process of the command marked *mark* over only once its children run: its
    timeout then covers what it does next, never how long the host takes to start them. Returns
    where its processes are kept then: ``"all"``, the CLI or shell and its children."""
    seen: dict[str, list[Process]] = {}
    spawn_exec, spawn_shell = asyncio.create_subprocess_exec, asyncio.create_subprocess_shell

    async def when_ready(kwargs: dict[str, Any]) -> None:
        if (kwargs.get("env") or {}).get(MARK_ENV) == mark:
            children = await wait_until(
                lambda: _ready(mark), "the command never started its children"
            )
            seen["all"] = marked(mark) + list(children.values())

    async def exec_(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await spawn_exec(*args, **kwargs)
        if "debug" not in args:  # not an opencode discovery
            await when_ready(kwargs)
        return process

    async def shell(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await spawn_shell(*args, **kwargs)
        await when_ready(kwargs)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", shell)
    return seen


def _stopped(result: Any, how: str) -> bool:
    if isinstance(result, tuple):  # run_shell's (exit code, output)
        return result[0] == (CANCELLED_EXIT_CODE if how == "cancel" else 124)
    if how == "cancel":
        return result.cancelled is True
    return result.ok is False and "timed out" in (result.error or "")


@pytest.mark.parametrize("how", ["cancel", "timeout"])
@pytest.mark.parametrize("command", _COMMANDS)
async def test_a_stop_ends_every_process_of_the_command_and_no_other(
    host: _Host, monkeypatch: pytest.MonkeyPatch, command: _Command, how: str
) -> None:
    mark, other = host.mark("stopped"), host.mark("concurrent")
    seen = _start_the_timeout_once_ready(monkeypatch, mark)
    # A concurrent command of the same kind, with a run token of its own.
    other_cancel = asyncio.Event()
    concurrent = asyncio.create_task(command(host, other, other_cancel, 120))
    other_children = await wait_until(lambda: _ready(other), "the concurrent command never ran")
    # A process Conclave did not start.
    foreign = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _SLEEP,
        env={**os.environ, MARK_ENV: host.mark("foreign")},
        start_new_session=True,
    )
    try:
        cancel = asyncio.Event()
        stopped = asyncio.create_task(command(host, mark, cancel, 1 if how == "timeout" else 120))
        # The CLI or shell (and bubblewrap) with its children, once they all run.
        processes = await wait_until(lambda: seen.get("all"), "the command never ran")
        if how == "cancel":
            cancel.set()

        result = await stopped

        assert _stopped(result, how), result
        await wait_until(
            lambda: not [process for process in processes if alive(process)],
            f"a process of the stopped command survived its {how}",
        )
        survivors = marked(other) + list(other_children.values()) + marked(host.mark("foreign"))
        assert len(survivors) >= 5 and all(alive(process) for process in survivors)
        assert foreign.returncode is None
    finally:
        other_cancel.set()
        await concurrent
        foreign.kill()
        await foreign.wait()
    # The concurrent command's own stop ends its processes in turn.
    await wait_until(
        lambda: not [process for process in other_children.values() if alive(process)],
        "a process of the concurrent command survived its cancel",
    )
