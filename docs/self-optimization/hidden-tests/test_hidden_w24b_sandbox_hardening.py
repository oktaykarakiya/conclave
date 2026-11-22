"""Hidden acceptance tests for W24b, written by the pilot from the spec alone.

W24b hardens W24's worker sandbox and ends every process of a stopped worker or gate command:
- a sandboxed worker's commands cannot read Conclave's copies of other providers' credentials
  (``$CONCLAVE_HOME/opencode-homes``) nor see the host's processes (a PID namespace, fresh /proc);
- the daemon's ``OPENCODE_CONFIG_CONTENT`` does not reach a sandboxed worker (only the MCP-disable
  object does), while the operator-config discovery still reads it;
- the bubblewrap probe checks the namespace options a dispatch uses;
- a cancel or timeout ends the commands a CLI or a gate command started in their own session
  (opencode's bash tool does), sandboxed or not, for both CLI providers and ``run_shell``; the
  gate's kill no longer stops at SIGTERM when the shell leader exits.

Reuses W24's hidden fixture (``owner``) and fake opencode, extended. Run against a W24b snapshot
with ``PYTHONPATH=<snap>/src:<snap>/tests/integration``. Sandbox tests need a working bubblewrap.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from conclave.config import ArgMode
from conclave.engine.gitio import run_shell
from conclave.providers import AgentResult
from conclave.providers.claude_cli import ClaudeCliProvider
from conclave.providers.opencode_cli import OpenCodeCliProvider
from conclave.providers.profiles import ResolvedProfile

_W24_PATH = Path(__file__).with_name("test_hidden_w24_opencode_home.py")
_spec = importlib.util.spec_from_file_location("hidden_w24_for_w24b", _W24_PATH)
assert _spec is not None and _spec.loader is not None
w24 = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = w24
_spec.loader.exec_module(w24)

owner = w24.owner  # the W24 fixture, used by name below
needs_sandbox = w24.needs_sandbox

_DAEMON_RULE = "w24b_daemon_content_rule"
_PROFILE_RULE = "w24b_profile_content_rule"

# The fake's command (W24's probe) also reads the paths in $W24B_READ and looks for $W24B_PID.
_PROBE_EXTRA = (
    "reads = {}\n"
    "for p in json.loads(os.environ.get('W24B_READ', '[]')):\n"
    "    try:\n"
    "        reads[p] = open(p).read()\n"
    "    except OSError as e:\n"
    "        reads[p] = 'ERR:' + type(e).__name__\n"
    "out['reads'] = reads\n"
    "pid = os.environ.get('W24B_PID')\n"
    "if pid:\n"
    "    out['pid_visible'] = os.path.exists('/proc/' + pid)\n"
    "    try:\n"
    "        out['pid_cmdline'] = open('/proc/' + pid + '/cmdline', 'rb').read().decode()\n"
    "    except OSError as e:\n"
    "        out['pid_cmdline'] = 'ERR:' + type(e).__name__\n"
    "print(json.dumps(out))\n"
)
_DETACHED = (
    "    detached_pid_file = os.environ.get('W24B_DETACHED_PID_FILE')\n"
    "    if detached_pid_file:\n"
    "        # Like opencode's bash tool: the command runs in a session of its own.\n"
    "        child = subprocess.Popen(['sleep', '300'], start_new_session=True)\n"
    "        pathlib.Path(detached_pid_file).write_text(str(child.pid))\n"
    "        time.sleep(300)\n"
)
_ANCHOR = '    child_pid_file = os.environ.get("W24_CHILD_PID_FILE")\n'
assert '"print(json.dumps(out))\\n"\n' in w24._FAKE and _ANCHOR in w24._FAKE
_FAKE_B = w24._FAKE.replace(
    '"print(json.dumps(out))\\n"\n', json.dumps(_PROBE_EXTRA) + "\n"
).replace(_ANCHOR, _DETACHED + _ANCHOR)


@pytest.fixture
def ownerb(owner: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """W24's owner setup with the extended fake opencode installed."""
    for var in ("W24B_READ", "W24B_PID", "W24B_DETACHED_PID_FILE"):
        monkeypatch.delenv(var, raising=False)
    owner["script"].write_text(_FAKE_B)
    return owner


def _homes(owner: dict[str, Path]) -> Path:
    return owner["conclave_home"] / "opencode-homes"


# --- the sandbox hides other providers' copies and the host's processes -----------------------


@needs_sandbox
async def test_a_worker_cannot_read_another_providers_credential_copy(
    ownerb: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await w24._dispatch(tmp_path, "deepseek/deepseek-chat")
    assert first.ok, first.error
    copy = _homes(ownerb) / "deepseek" / "data" / "auth.json"
    assert w24._DEEPSEEK_KEY in copy.read_text()  # Conclave keeps the copy on the host
    targets = [str(copy), str(_homes(ownerb) / "deepseek" / "config" / "opencode.json")]
    monkeypatch.setenv("W24B_READ", json.dumps(targets))

    second = await w24._dispatch(tmp_path, "anthropic/claude-x")
    assert second.ok, second.error
    report = w24._reports(ownerb)[-1]
    assert set(report["credentials"]) == {"anthropic"}  # its own credential still works
    reads = report["command"]["reads"]
    for target in targets:
        assert reads[target].startswith("ERR:"), f"the worker's command read {target}"
    assert w24._DEEPSEEK_KEY not in json.dumps(report)


@needs_sandbox
async def test_a_workers_commands_see_no_host_process(
    ownerb: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("W24B_PID", str(os.getpid()))  # the daemon's own process
    result = await w24._dispatch(tmp_path, "deepseek/deepseek-chat")
    assert result.ok, result.error
    command = w24._reports(ownerb)[-1]["command"]
    assert command["pid_visible"] is False
    assert command["pid_cmdline"].startswith("ERR:")


async def test_the_probe_checks_the_namespaces_a_dispatch_uses(
    ownerb: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bubblewrap that cannot make a PID namespace is no sandbox: auto runs without it, and
    required fails naming the cause."""
    real = "/usr/bin/bwrap" if os.path.exists("/usr/bin/bwrap") else "/nonexistent/bwrap"
    fake = tmp_path / "bwrap-no-pidns"
    fake.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do if [ "$a" = "--unshare-pid" ]; then\n'
        '  echo "bwrap: Creating new namespace failed: Operation not permitted" >&2; exit 1\n'
        "fi; done\n"
        f'exec {real} "$@"\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("CONCLAVE_BWRAP_BIN", str(fake))

    result = await w24._dispatch(tmp_path, "deepseek/deepseek-chat", sandbox="auto")
    assert result.ok, result.error
    [report] = w24._reports(ownerb)
    assert report["config"].get("model") == w24._OWNER_MODEL  # ran without the sandbox (W10)

    required = await w24._dispatch(tmp_path, "deepseek/deepseek-chat", sandbox="required")
    assert not required.ok
    error = required.error or ""
    assert "worker_sandbox" in error and ("unshare-pid" in error or "namespace" in error)
    assert len(w24._reports(ownerb)) == 1  # nothing started


# --- the daemon's OPENCODE_CONFIG_CONTENT -------------------------------------------------------


@needs_sandbox
async def test_the_daemons_config_content_does_not_reach_a_sandboxed_worker(
    ownerb: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = {
        "permission": {_DAEMON_RULE: "allow"},
        "provider": {"deepseek": {"options": {"w24b_from_content": 1}}},
    }
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps(content))
    result = await w24._dispatch(tmp_path, "deepseek/deepseek-chat")
    assert result.ok, result.error
    [report] = w24._reports(ownerb)
    assert _DAEMON_RULE not in json.dumps(report["config"])
    assert _DAEMON_RULE not in json.dumps(report["env"])
    passed = report["env"].get("OPENCODE_CONFIG_CONTENT")
    if passed is not None:  # only the MCP-disable object
        value = json.loads(passed)
        assert set(value) <= {"mcp"}
        assert all(server == {"enabled": False} for server in value.get("mcp", {}).values())
    # The operator-config discovery still read the daemon's value: its provider block is kept.
    options = report["config"]["provider"]["deepseek"]["options"]
    assert options.get("w24b_from_content") == 1 and options.get("timeout") == 600000


@needs_sandbox
async def test_a_profiles_config_content_still_reaches_a_sandboxed_worker(
    ownerb: dict[str, Path], tmp_path: Path
) -> None:
    mine = json.dumps({"permission": {_PROFILE_RULE: "allow"}})
    result = await w24._dispatch(
        tmp_path, "deepseek/deepseek-chat", extra_env={"OPENCODE_CONFIG_CONTENT": mine}
    )
    assert result.ok, result.error
    [report] = w24._reports(ownerb)
    assert report["env"]["OPENCODE_CONFIG_CONTENT"] == mine


async def test_an_unsandboxed_worker_keeps_the_daemons_config_content(
    ownerb: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"permission": {_DAEMON_RULE: "x"}}))
    result = await w24._dispatch(tmp_path, "deepseek/deepseek-chat", sandbox="off")
    assert result.ok, result.error
    [report] = w24._reports(ownerb)
    assert report["config"]["permission"][_DAEMON_RULE] == "x"  # W10: merged, unchanged
    assert report["config"]["mcp"]["owner-browser"].get("enabled") is False


# --- a stopped worker or gate command leaves no process behind ----------------------------------


async def _wait_for_pid(
    pid_file: Path, running: asyncio.Task[Any], env_key: str | None = None
) -> int:
    """The pid the started command wrote, as the host sees it. An agent worker's fake writes the
    pid it sees itself, which in a sandbox is the sandbox's number: with `env_key` (the variable
    holding `pid_file`, inherited by the child) the host pid is looked up."""
    deadline = time.monotonic() + 60
    while not pid_file.exists() or not pid_file.read_text().strip():
        assert time.monotonic() < deadline, "the detached command never started"
        if running.done():
            raise AssertionError(f"finished before its command started: {running.result()}")
        await asyncio.sleep(0.05)
    pid = int(pid_file.read_text())
    return w24._host_pid(pid, f"{env_key}={pid_file}") if env_key else pid


async def _assert_gone(pid: int) -> None:
    deadline = time.monotonic() + 15
    while w24._alive(pid):
        if time.monotonic() > deadline:
            os.kill(pid, 9)
            raise AssertionError(f"process {pid} survived")
        await asyncio.sleep(0.05)


async def _cancel_opencode(tmp_path: Path, sandbox: str, monkeypatch: pytest.MonkeyPatch) -> None:
    pid_file = tmp_path / f"detached-{sandbox}.pid"
    monkeypatch.setenv("W24B_DETACHED_PID_FILE", str(pid_file))
    cancel = asyncio.Event()
    running = asyncio.create_task(
        w24._dispatch(tmp_path, "deepseek/deepseek-chat", sandbox=sandbox, cancel_event=cancel)
    )
    detached = await _wait_for_pid(pid_file, running, "W24B_DETACHED_PID_FILE")
    cancel.set()
    result: AgentResult = await asyncio.wait_for(running, timeout=60)
    assert not result.ok
    await _assert_gone(detached)


@needs_sandbox
async def test_cancel_ends_a_detached_command_of_a_sandboxed_worker(
    ownerb: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _cancel_opencode(tmp_path, "auto", monkeypatch)


async def test_cancel_ends_a_detached_command_of_an_unsandboxed_worker(
    ownerb: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _cancel_opencode(tmp_path, "off", monkeypatch)


async def test_timeout_ends_a_detached_command_of_an_opencode_worker(
    ownerb: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "detached-timeout.pid"
    monkeypatch.setenv("W24B_DETACHED_PID_FILE", str(pid_file))
    cwd = tmp_path / "worktree"
    cwd.mkdir(exist_ok=True)
    profile = ResolvedProfile(
        name="opencode",
        arg_mode=ArgMode.inherit,
        isolated=True,
        model="deepseek/deepseek-chat",
        sandbox=w24._mode("off"),  # type: ignore[call-arg]
    )
    running = asyncio.create_task(
        OpenCodeCliProvider().run_agent(profile=profile, prompt="hi", timeout_seconds=4, cwd=cwd)
    )
    detached = await _wait_for_pid(pid_file, running, "W24B_DETACHED_PID_FILE")
    result = await asyncio.wait_for(running, timeout=90)
    assert not result.ok
    await _assert_gone(detached)


_FAKE_CLAUDE = """#!/usr/bin/env python3
import os, pathlib, subprocess, time
child = subprocess.Popen(["sleep", "300"], start_new_session=True)
pathlib.Path(os.environ["W24B_DETACHED_PID_FILE"]).write_text(str(child.pid))
time.sleep(300)
"""


async def test_cancel_ends_a_detached_command_of_a_claude_code_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "claude"
    script.write_text(_FAKE_CLAUDE)
    script.chmod(0o755)
    pid_file = tmp_path / "detached-claude.pid"
    monkeypatch.setenv("W24B_DETACHED_PID_FILE", str(pid_file))
    profile = ResolvedProfile(
        name="claude-code", arg_mode=ArgMode.flag, cli=str(script), isolated=True
    )
    cancel = asyncio.Event()
    running = asyncio.create_task(
        ClaudeCliProvider().run_agent(
            profile=profile, prompt="hi", timeout_seconds=120, cwd=tmp_path, cancel_event=cancel
        )
    )
    detached = await _wait_for_pid(pid_file, running, "W24B_DETACHED_PID_FILE")
    cancel.set()
    result = await asyncio.wait_for(running, timeout=60)
    assert not result.ok
    await _assert_gone(detached)


# A test runner that started a server in a session of its own and is still running.
_DETACHED_CMD = (
    f"{sys.executable} -c \"import subprocess, sys; "
    "p = subprocess.Popen(['sleep', '300'], start_new_session=True); "
    "open(sys.argv[1], 'w').write(str(p.pid)); p.wait()\" {pid_file}"
)
# A script that daemonized a server and exited: the server is no longer below the shell.
_DAEMONIZED_CMD = (
    f"{sys.executable} -c \"import subprocess, sys; "
    "p = subprocess.Popen(['sleep', '300'], start_new_session=True); "
    "open(sys.argv[1], 'w').write(str(p.pid))\" {pid_file}; sleep 300"
)
# A child that ignores SIGTERM while the shell leader exits on it.
_IGNORE_TERM_CMD = (
    f"{sys.executable} -c \"import os, signal, sys, time; "
    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(300)\" {pid_file} & sleep 300"
)
_GATE_CASES = [_DETACHED_CMD, _DAEMONIZED_CMD, _IGNORE_TERM_CMD]
_GATE_IDS = ["detached", "daemonized", "ignores-sigterm"]


@pytest.mark.parametrize("command", _GATE_CASES, ids=_GATE_IDS)
async def test_a_timed_out_gate_command_leaves_no_process_behind(
    tmp_path: Path, command: str
) -> None:
    pid_file = tmp_path / "gate-child.pid"
    running = asyncio.create_task(
        run_shell(tmp_path, command.format(pid_file=pid_file), timeout_seconds=3)
    )
    child = await _wait_for_pid(pid_file, running)
    code, _output = await asyncio.wait_for(running, timeout=60)
    assert code == 124
    await _assert_gone(child)


@pytest.mark.parametrize("command", _GATE_CASES, ids=_GATE_IDS)
async def test_a_cancelled_gate_command_leaves_no_process_behind(
    tmp_path: Path, command: str
) -> None:
    pid_file = tmp_path / "gate-child.pid"
    cancel = asyncio.Event()
    running = asyncio.create_task(
        run_shell(
            tmp_path, command.format(pid_file=pid_file), timeout_seconds=120, cancel_event=cancel
        )
    )
    child = await _wait_for_pid(pid_file, running)
    cancel.set()
    await asyncio.wait_for(running, timeout=60)
    await _assert_gone(child)


async def test_stopping_one_command_never_touches_another_or_an_unrelated_process(
    tmp_path: Path,
) -> None:
    """Only the stopped command's own processes end: not a concurrent command's (a parallel
    reviewer's, say), nor a process Conclave never started."""
    unrelated = await asyncio.create_subprocess_exec("sleep", "300", start_new_session=True)
    other_file = tmp_path / "other.pid"
    other_cancel = asyncio.Event()
    other = asyncio.create_task(
        run_shell(
            tmp_path,
            _DAEMONIZED_CMD.format(pid_file=other_file),
            timeout_seconds=120,
            cancel_event=other_cancel,
        )
    )
    other_child = await _wait_for_pid(other_file, other)
    try:
        pid_file = tmp_path / "stopped.pid"
        stopped = asyncio.create_task(
            run_shell(tmp_path, _DAEMONIZED_CMD.format(pid_file=pid_file), timeout_seconds=3)
        )
        child = await _wait_for_pid(pid_file, stopped)
        assert (await asyncio.wait_for(stopped, timeout=60))[0] == 124
        await _assert_gone(child)
        await asyncio.sleep(1)
        assert w24._alive(other_child), "a concurrent command's process was ended"
        assert unrelated.returncode is None and w24._alive(unrelated.pid)
        assert not other.done()
    finally:
        other_cancel.set()
        await asyncio.wait_for(other, timeout=60)
        unrelated.kill()
        await unrelated.wait()
    await _assert_gone(other_child)
