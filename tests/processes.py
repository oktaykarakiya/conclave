"""How a test finds the processes it started on this host, also inside a sandbox (Linux only).

A process in the worker sandbox has a pid of the sandbox's own PID namespace, which names another
process on the host (``kthreadd``, say). So a test marks the processes it follows with
:data:`MARK_ENV` in their environment, which their children inherit, and finds them by it in the
host's ``/proc``, each as its pid and start time, so a pid used again never counts.

(``tests/`` is on ``sys.path`` through its ``conftest.py``, as for ``waits``.)
"""

from __future__ import annotations

import contextlib
import os
import signal
from pathlib import Path

MARK_ENV = "CONCLAVE_TEST_MARK"

# A process's identity: its pid and its start time (clock ticks after boot).
Process = tuple[int, int]


def marked(value: str) -> list[Process]:
    """The processes of this user whose environment holds ``MARK_ENV=<value>``."""
    entry = f"\0{MARK_ENV}={value}\0".encode()
    found: list[Process] = []
    for folder in Path("/proc").iterdir():
        if not folder.name.isdigit():
            continue
        try:
            if folder.stat().st_uid != os.getuid():
                continue
            holds = entry in b"\0" + (folder / "environ").read_bytes() + b"\0"
            started = _start_time(int(folder.name))
        except OSError:
            continue
        if holds and started is not None:
            found.append((int(folder.name), started))
    return found


def alive(process: Process) -> bool:
    """Whether *process* still runs: its pid is there, with its start time, and is no zombie."""
    pid, started = process
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return False
    fields = stat[stat.rfind(b")") + 1 :].split()
    return fields[0] != b"Z" and int(fields[19]) == started


def ignores_sigterm(process: Process) -> bool:
    """Whether *process* runs and ignores SIGTERM (``SigIgn`` of its ``/proc/<pid>/status``)."""
    try:
        status = Path(f"/proc/{process[0]}/status").read_text()
    except OSError:
        return False
    ignored = next(line for line in status.splitlines() if line.startswith("SigIgn:"))
    return alive(process) and bool(int(ignored.split()[1], 16) & 1 << (signal.SIGTERM - 1))


def kill_marked(prefix: str) -> None:
    """SIGKILL every process of this user whose mark starts with *prefix* (a test's clean-up)."""
    needle = f"\0{MARK_ENV}={prefix}".encode()
    for folder in Path("/proc").iterdir():
        if folder.name.isdigit():
            with contextlib.suppress(OSError):
                if needle in b"\0" + (folder / "environ").read_bytes():
                    os.kill(int(folder.name), signal.SIGKILL)


def _start_time(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    return int(stat[stat.rfind(b")") + 1 :].split()[19])
