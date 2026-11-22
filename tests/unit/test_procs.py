"""Stopping a process completely (``conclave.procs``), on a stubbed process table.

Each test builds a fake ``/proc`` (``<pid>/stat`` and ``<pid>/environ``) and records the signals
``os.kill`` and ``os.killpg`` would send instead of sending them: no real process is signalled.
A stop records the stopped process's descendants before its first signal, sends SIGTERM to its
group and to them, waits its grace period, then sends SIGKILL to its group, to each recorded
process that is still the same (the same start time), to their new descendants, and to every
process of this user that holds its run token; never to another process.
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import subprocess
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

import pytest

from conclave import procs
from conclave.procs import RUN_TOKEN_ENV, stop_process, tagged_env

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="reads Linux's /proc")

TERM, KILL = signal.SIGTERM, signal.SIGKILL
# A signal sent: to a "group" or a "pid", its id, the signal.
Sent = tuple[str, int, int]


class _FakeProc:
    """A fake ``/proc``: what a stop reads instead of the host's process table."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def add(
        self,
        pid: int,
        ppid: int,
        start: int = 1000,
        *,
        env: Mapping[str, str] | None = None,
        comm: str = "cmd",
    ) -> None:
        """A process, its parent and start time (fields 4 and 22 of its stat) and environment."""
        folder = self.root / str(pid)
        folder.mkdir(exist_ok=True)
        fields = ["S", str(ppid), *["0"] * 17, str(start), "0", "0"]
        (folder / "stat").write_text(f"{pid} ({comm}) {' '.join(fields)}\n")
        (folder / "environ").write_bytes(
            b"".join(f"{key}={value}\0".encode() for key, value in (env or {}).items())
        )

    def remove(self, pid: int) -> None:
        for entry in (self.root / str(pid)).iterdir():
            entry.unlink()
        (self.root / str(pid)).rmdir()


@pytest.fixture
def proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakeProc:
    root = tmp_path / "proc"
    root.mkdir()
    (root / "self").mkdir()  # not a process: skipped
    monkeypatch.setattr(procs, "_PROC", root)
    return _FakeProc(root)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Sent]:
    """The signals a stop sends, recorded instead of sent."""
    signals: list[Sent] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append(("pid", pid, sig)))
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append(("group", pgid, sig)))
    return signals


def _tree(proc: _FakeProc) -> None:
    """The stopped process 100 (group 100) with its descendants, and processes of others."""
    proc.add(50, 1)  # the daemon, whose child the stopped process is
    proc.add(100, 50)  # the stopped process
    proc.add(101, 100)  # its child, which started a session of its own
    proc.add(102, 101)  # a grandchild
    proc.add(103, 100)
    proc.add(200, 1)  # a process Conclave did not start, with a child
    proc.add(201, 200)


def _grace(action: Callable[[], None] = lambda: None) -> Callable[[], Awaitable[None]]:
    """A grace period that runs *action* (the process table changing meanwhile)."""

    async def grace() -> None:
        action()

    return grace


def _to(sent: list[Sent], sig: int) -> set[tuple[str, int]]:
    return {(kind, target) for kind, target, signum in sent if signum == sig}


# --- the run token ---------------------------------------------------------------------------


def test_a_fresh_token_is_set_last() -> None:
    env, token = tagged_env({"PATH": "/bin", RUN_TOKEN_ENV: "set-by-a-profile"})

    assert env == {"PATH": "/bin", RUN_TOKEN_ENV: token}
    assert re.fullmatch("[0-9a-f]{32}", token)
    assert tagged_env(env)[1] != token  # every process started gets its own


# --- reading the process table ---------------------------------------------------------------


def test_the_process_table_is_read_from_proc() -> None:
    table = procs._proc_table()  # the host's own

    assert table[os.getpid()].ppid == os.getppid()
    assert table[os.getpid()].start == procs._proc_table()[os.getpid()].start


def test_a_command_name_holding_parentheses_and_spaces_is_read_right(proc: _FakeProc) -> None:
    proc.add(300, 42, 7, comm="evil) S 1 (name")

    assert procs._proc_table()[300] == (42, 7)


def test_entries_that_cannot_be_read_are_skipped(proc: _FakeProc) -> None:
    proc.add(300, 1)
    (proc.root / "301").mkdir()  # gone before its stat was read
    (proc.root / "302").mkdir()
    (proc.root / "302" / "stat").write_text("302 (short) S\n")

    assert procs._proc_table() == {300: (1, 1000)}


def test_elsewhere_ps_lists_the_process_table(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = b"    1     0\n   42     1\nnot a process\n   43    42\n"
    runs: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        runs.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=listing)

    monkeypatch.setattr(subprocess, "run", run)

    assert procs._ps_table() == {1: (0, None), 42: (1, None), 43: (42, None)}
    assert runs == [["ps", "-A", "-o", "pid=,ppid="]]


def test_descendants_are_found_through_every_generation(proc: _FakeProc) -> None:
    _tree(proc)

    table = procs._proc_table()

    assert procs._descendants(table, [100]) == {101, 102, 103}
    assert procs._descendants(table, [101, 200]) == {102, 201}
    assert procs._descendants(table, [999]) == set()


# --- a stop ----------------------------------------------------------------------------------


async def test_a_stop_ends_the_group_and_every_descendant_and_nothing_else(
    proc: _FakeProc, sent: list[Sent]
) -> None:
    _tree(proc)

    await stop_process(100, None, _grace())

    terms = [entry for entry in sent if entry[2] == TERM]
    assert terms[0] == ("group", 100, TERM)  # the group's leader is signalled with its group
    assert _to(sent, TERM) == {("group", 100), ("pid", 101), ("pid", 102), ("pid", 103)}
    assert _to(sent, KILL) == {
        ("group", 100), ("pid", 100), ("pid", 101), ("pid", 102), ("pid", 103),
    }
    assert sent.index(("group", 100, KILL)) > max(sent.index(term) for term in terms)


async def test_the_tree_is_recorded_before_the_first_signal(
    proc: _FakeProc, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tree(proc)
    signals: list[Sent] = []

    def killpg(pgid: int, sig: int) -> None:
        signals.append(("group", pgid, sig))
        if sig == TERM:  # the stopped process dies at once: its child moves to another parent
            proc.remove(100)
            proc.add(101, 1)

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append(("pid", pid, sig)))

    await stop_process(100, None, _grace())

    assert {("pid", 101), ("pid", 102)} <= _to(signals, TERM)
    assert {("pid", 101), ("pid", 102)} <= _to(signals, KILL)  # still the same processes
    assert ("pid", 100) not in _to(signals, KILL)  # gone, and never another process


async def test_a_recorded_pid_whose_start_time_changed_is_not_signalled(
    proc: _FakeProc, sent: list[Sent]
) -> None:
    _tree(proc)

    def reused() -> None:  # 102 ended, and another process got its pid, with a child
        proc.add(102, 1, start=5000)
        proc.add(104, 102, start=5001)

    await stop_process(100, None, _grace(reused))

    kills = _to(sent, KILL)
    assert {("pid", 101), ("pid", 103)} <= kills
    assert ("pid", 102) not in kills and ("pid", 104) not in kills


async def test_new_descendants_of_recorded_processes_are_killed(
    proc: _FakeProc, sent: list[Sent]
) -> None:
    _tree(proc)

    def forked() -> None:  # started during the grace period, the second in a session of its own
        proc.add(105, 103)
        proc.add(106, 105)

    await stop_process(100, None, _grace(forked))

    assert {("pid", 105), ("pid", 106)} <= _to(sent, KILL)
    assert not {("pid", 105), ("pid", 106)} & _to(sent, TERM)


async def test_processes_holding_the_token_are_killed_and_no_other(
    proc: _FakeProc, sent: list[Sent]
) -> None:
    _tree(proc)
    token = "a" * 32
    proc.add(300, 1, env={"HOME": "/h", RUN_TOKEN_ENV: token})  # daemonized: out of the tree
    proc.add(301, 1, env={RUN_TOKEN_ENV: "b" * 32})  # a concurrent command's
    proc.add(302, 1, env={"HOME": "/h"})  # a process Conclave did not start
    proc.add(303, 1, env={RUN_TOKEN_ENV: token + "0"})
    proc.add(304, 1, env={"X" + RUN_TOKEN_ENV: token, "NOTE": f"{RUN_TOKEN_ENV}={token}"})

    await stop_process(100, token, _grace())

    kills = _to(sent, KILL)
    assert ("pid", 300) in kills and ("pid", 300) not in _to(sent, TERM)
    assert not {("pid", pid) for pid in (50, 200, 201, 301, 302, 303, 304)} & kills


async def test_a_token_held_by_another_users_process_is_ignored(
    proc: _FakeProc, sent: list[Sent], monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "a" * 32
    proc.add(300, 1, env={RUN_TOKEN_ENV: token})  # owned by this test's user
    monkeypatch.setattr(os, "getuid", lambda: os.geteuid() + 1)  # the daemon runs as another

    await stop_process(100, token, _grace())

    assert ("pid", 300) not in _to(sent, KILL)


async def test_the_kill_follows_a_cancelled_grace_period(
    proc: _FakeProc, sent: list[Sent]
) -> None:
    _tree(proc)

    async def cancelled() -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await stop_process(100, None, cancelled)

    assert ("group", 100) in _to(sent, KILL) and ("pid", 102) in _to(sent, KILL)


async def test_without_start_times_a_recorded_process_counts_as_the_same_while_present(
    sent: list[Sent], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Where ps lists the process table there are no start times.
    recorded = {100: (50, None), 101: (100, None), 102: (100, None)}
    later = {101: (1, None)}  # the leader and 102 ended
    tables = iter(
        [{pid: procs._Entry(*entry) for pid, entry in table.items()} for table in (recorded, later)]
    )
    monkeypatch.setattr(procs, "_process_table", lambda: next(tables))

    await stop_process(100, None, _grace())

    assert _to(sent, KILL) == {("group", 100), ("pid", 101)}


def test_pid_zero_and_negative_ids_are_never_signalled(sent: list[Sent]) -> None:
    # 0 and -1 name the daemon's own group and every process it may signal.
    for pid in (0, -1):
        procs._signal(pid, KILL)
        procs._signal_group(pid, KILL)

    assert sent == []


def test_signalling_a_process_that_is_gone_does_not_raise() -> None:
    procs._signal(99999999, TERM)
    procs._signal_group(99999999, TERM)
