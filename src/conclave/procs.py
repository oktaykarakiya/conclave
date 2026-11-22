"""Stopping a process completely: every process of a stopped agent CLI or shell command.

Each process Conclave starts and may stop early (an agent CLI run, its retries and resumes, an
opencode discovery or effort probe, a ``run_shell`` command) starts in a session of its own, so it
leads its own process group, with :data:`RUN_TOKEN_ENV` set to a fresh random value, last in its
environment (:func:`tagged_env`). Its descendants inherit both, until one starts a session of its
own (as opencode's bash tool does for every command) or leaves the tree (a server that daemonized
itself). :func:`stop_process` ends them all on POSIX systems:

1. it records the process and its descendants (its children, theirs, and so on), each with its
   start time, from the process table: ``/proc/<pid>/stat`` on Linux (the parent is field 4, the
   start time field 22), ``ps -A -o pid=,ppid=`` elsewhere (no start time: a process counts as the
   same while its pid is present);
2. it sends SIGTERM to the process group and to each recorded descendant;
3. it waits the caller's grace period;
4. it sends SIGKILL to the process group, also when its leader has exited; to each recorded
   process that is still the same (the same start time); to every new descendant of those; and,
   on Linux, to every process of this user whose ``/proc/<pid>/environ`` holds the stopped
   process's token: a command that daemonized itself and left the tree. The environment is read
   to find the token only, and nothing else of it is kept.

No other process is ever signalled: a concurrent command carries another token, and neither the
daemon nor a process Conclave did not start carries a token or descends from the stopped process.
The process table is read in a worker thread, so the event loop never blocks, and an entry that
cannot be read is skipped. Windows has no process groups or these signals: ``taskkill /F /T`` ends
the process tree there.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import signal
import subprocess
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

# The variable every stoppable process carries, set to a fresh random value per process started.
RUN_TOKEN_ENV = "CONCLAVE_RUN_TOKEN"

# Linux's process table.
_PROC = Path("/proc")
# Elsewhere `ps` lists it; one that hangs must not hold the stop.
_PS_TIMEOUT_S = 10.0
# Windows has no SIGKILL, and ends a process tree with taskkill instead (_taskkill).
_SIGKILL: signal.Signals = getattr(signal, "SIGKILL", signal.SIGTERM)


class _Entry(NamedTuple):
    """A process of the process table."""

    ppid: int
    start: int | None  # its start time (Linux: clock ticks after boot); None where unknown


def tagged_env(env: Mapping[str, str]) -> tuple[dict[str, str], str]:
    """*env* with :data:`RUN_TOKEN_ENV` set last, to a fresh random token, and that token: what
    a process Conclave may stop early starts with, so that nothing in *env* (a profile's
    ``extra_env``) overrides it."""
    token = secrets.token_hex(16)
    return {**env, RUN_TOKEN_ENV: token}, token


async def stop_process(
    pid: int, token: str | None, grace: Callable[[], Awaitable[object]]
) -> None:
    """End the process *pid*, which was started in a session of its own (so its process group's
    id is *pid*), and every process it started, as the module docstring describes: SIGTERM, then
    *grace* (awaited), then SIGKILL. *token* is the :data:`RUN_TOKEN_ENV` value it was started
    with (``None``: no process is looked for by its token). The SIGKILL also follows a grace
    period that is cancelled. Never raises for a process that is gone or cannot be signalled."""
    if sys.platform == "win32":
        await _taskkill(pid)
        return
    recorded = await asyncio.to_thread(_terminate, pid)
    try:
        await grace()
    finally:
        await asyncio.to_thread(_kill, pid, recorded, token)


def _terminate(pid: int) -> dict[int, int | None]:
    """Record the process *pid* and its descendants, each with its start time, then send SIGTERM
    to its process group and to each descendant; return what was recorded."""
    table = _process_table()
    recorded = {
        member: table[member].start
        for member in (pid, *_descendants(table, [pid]))
        if member in table
    }
    _signal_group(pid, signal.SIGTERM)
    for member in recorded:
        if member != pid:  # the group's leader has its group's signal
            _signal(member, signal.SIGTERM)
    return recorded


def _kill(pid: int, recorded: Mapping[int, int | None], token: str | None) -> None:
    """Send SIGKILL to the process group *pid*, to each *recorded* process that is still the same,
    to every new descendant of those, and to every process that holds *token*.

    The table is read before the first SIGKILL: a process's children move to another parent as
    soon as it dies, out of the tree. Holders of the token are looked for after the others are
    gone, which can then start no process the search would miss."""
    table = _process_table()
    same = [member for member, start in recorded.items() if _is_same(table, member, start)]
    _signal_group(pid, _SIGKILL)
    for member in {*same, *_descendants(table, same)}:
        _signal(member, _SIGKILL)
    if token is not None:
        for holder in _token_holders(token):
            _signal(holder, _SIGKILL)


def _is_same(table: Mapping[int, _Entry], pid: int, start: int | None) -> bool:
    """Whether the process *pid* of *table* is the one recorded with the start time *start*."""
    entry = table.get(pid)
    return entry is not None and entry.start == start


def _descendants(table: Mapping[int, _Entry], roots: Iterable[int]) -> set[int]:
    """Every process of *table* whose chain of parents leads to one of *roots* (not *roots*
    themselves, unless one descends from another)."""
    children: dict[int, list[int]] = {}
    for pid, entry in table.items():
        children.setdefault(entry.ppid, []).append(pid)
    found: set[int] = set()
    pending = list(roots)
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in found:
                found.add(child)
                pending.append(child)
    return found


def _process_table() -> dict[int, _Entry]:
    """Every process's parent and start time, by pid."""
    return _proc_table() if sys.platform == "linux" else _ps_table()


def _pids() -> list[int]:
    """The pids in Linux's process table."""
    try:
        return [int(name) for name in os.listdir(_PROC) if name.isdigit()]
    except OSError:
        return []


def _proc_table() -> dict[int, _Entry]:
    """The process table from ``/proc/<pid>/stat``."""
    table: dict[int, _Entry] = {}
    for pid in _pids():
        try:
            stat = (_PROC / str(pid) / "stat").read_bytes()
        except OSError:
            continue
        # The command name (field 2) is in parentheses and may hold any byte, ")" included.
        fields = stat[stat.rfind(b")") + 1 :].split()
        try:
            table[pid] = _Entry(ppid=int(fields[1]), start=int(fields[19]))
        except (IndexError, ValueError):
            continue
    return table


def _ps_table() -> dict[int, _Entry]:
    """The process table from ``ps -A -o pid=,ppid=`` (no start times)."""
    try:
        listing = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_PS_TIMEOUT_S,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    table: dict[int, _Entry] = {}
    for line in listing.decode("ascii", errors="replace").splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdigit() and fields[1].isdigit():
            table[int(fields[0])] = _Entry(ppid=int(fields[1]), start=None)
    return table


def _token_holders(token: str) -> list[int]:
    """The processes of this user whose environment holds ``RUN_TOKEN_ENV=<token>`` (Linux only;
    elsewhere none). Each environment is read to find that entry only, and is not kept."""
    if sys.platform != "linux":
        return []
    entry = f"\0{RUN_TOKEN_ENV}={token}\0".encode()
    uid = os.getuid()
    holders: list[int] = []
    for pid in _pids():
        folder = _PROC / str(pid)
        try:
            if folder.stat().st_uid != uid:
                continue
            holds = entry in b"\0" + (folder / "environ").read_bytes() + b"\0"
        except OSError:
            continue
        if holds:
            holders.append(pid)
    return holders


def _signal(pid: int, sig: signal.Signals) -> None:
    """Send *sig* to the process *pid*, if it can still be signalled."""
    if pid > 0:  # 0 and negative pids name groups, never one process
        with contextlib.suppress(OSError):
            os.kill(pid, sig)


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    """Send *sig* to the process group *pgid*, if it can still be signalled (POSIX)."""
    if sys.platform != "win32" and pgid > 0:  # 0 would name the daemon's own group
        with contextlib.suppress(OSError):
            os.killpg(pgid, sig)


async def _taskkill(pid: int) -> None:
    """End the process tree of *pid* on Windows (``taskkill /F /T``), then the process itself."""
    with contextlib.suppress(OSError, SystemError):
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/F",
            "/T",
            "/PID",
            str(pid),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
        await killer.wait()
    with contextlib.suppress(OSError, SystemError):
        os.kill(pid, signal.SIGTERM)
