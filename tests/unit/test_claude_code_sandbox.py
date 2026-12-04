"""Claude Code workers in the worker sandbox (``execution.sandbox_claude_code``).

A sandboxed profile adds the stored Claude Code token and the sandbox's switches to the
environment, never to the command line. The provider runs the CLI in the sandbox, shown its folder
at ``/workspace``, with the sandbox's built environment: a fake ``claude`` there reports what it
sees (its folder, a private home without the operator's keys, the token, no variable of the
daemon). A binary that is missing, sits in a folder the sandbox must not show, or a dispatch
without a folder does not start. A run whose login is missing or refused is ``not_started`` with
the fix for where it ran, and is not run again. The task's commands run in the sandbox under the
setting. Deterministic: fake CLI scripts, no real ``claude``; the runs in the real sandbox are
skipped on a host without one.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from conclave.config import ArgMode, ConclaveConfig
from conclave.providers import ClaudeCliProvider, ResolvedProfile, build_invocation
from conclave.providers.claude_cli import _login_refusal, check_sandboxed_cli
from conclave.providers.profiles import TOKEN_ENV, ClaudeSandbox
from conclave.providers.sandbox import (
    SandboxSpec,
    check_available,
    mark_task_sandboxed,
    project_sandbox,
    task_sandbox,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell scripts")

_SKIP = check_available()
needs_bwrap = pytest.mark.skipif(_SKIP is not None, reason=f"no worker sandbox here: {_SKIP}")

_TOKEN = "sk-ant-oat01-test-token-value"

_VERSION = 'if [ "$1" = "--version" ]; then echo "2.1.336 (Claude Code)"; exit 0; fi'

# A fake claude: its version, else what it sees, as the result of a run (the prompt included).
_SEES = f"""#!/bin/sh
{_VERSION}
prompt=$(cat)
if [ -e "$HOME/.ssh" ]; then ssh=yes; else ssh=no; fi
seen="cwd=$(pwd) home=$HOME ssh=$ssh token=${{CLAUDE_CODE_OAUTH_TOKEN:-none}}"
seen="$seen scrub=${{CLAUDE_CODE_SUBPROCESS_ENV_SCRUB:-none}}"
seen="$seen daemon=${{CONCLAVE_TEST_DAEMON_VAR:-none}} prompt=$prompt"
echo '{{"type": "system", "subtype": "init", "session_id": "s1"}}'
head='{{"type": "result", "subtype": "success", "is_error": false,'
tail='"session_id": "s1", "num_turns": 1}}'
printf '%s "result": "%s", %s\\n' "$head" "$seen" "$tail"
"""

_INIT: dict[str, object] = {"type": "system", "subtype": "init", "session_id": "s1"}
_BAD_TOKEN = "Failed to authenticate. API Error: 401 OAuth access token is invalid."
# A login refused, as Claude Code 2.1.336 reports a bad token, and none at all.
_REFUSED_EVENTS: list[dict[str, object]] = [
    _INIT,
    {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": _BAD_TOKEN}]},
        "error": "authentication_failed",
        "session_id": "s1",
    },
    {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "api_error_status": 401,
        "result": _BAD_TOKEN,
        "session_id": "s1",
    },
]
_NO_LOGIN_EVENTS: list[dict[str, object]] = [
    _INIT,
    {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "api_error": "no_credential",
        "result": "Not logged in \u00b7 Please run /login",
        "session_id": "s1",
    },
]


def _failing(events: list[dict[str, object]]) -> str:
    """A fake claude that streams *events* and exits 1; each run leaves a line in its folder."""
    lines = ["#!/bin/sh", _VERSION, "cat > /dev/null", "echo run >> ./runs"]
    lines += [f"echo '{json.dumps(event)}'" for event in events]
    return "\n".join([*lines, "exit 1", ""])


_REFUSED = _failing(_REFUSED_EVENTS)
_NO_LOGIN = _failing(_NO_LOGIN_EVENTS)


def _cli(folder: Path, body: str) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "claude"
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def _sandboxed(cli: str, root: Path, *, writable: bool = True, **extra: str) -> ResolvedProfile:
    return ResolvedProfile(
        name="claude-code",
        arg_mode=ArgMode.flag,
        cli=cli,
        extra_env=extra,
        sandbox=ClaudeSandbox(spec=SandboxSpec(root=root), writable=writable, token=_TOKEN),
    )


def _workdir(tmp_path: Path) -> Path:
    folder = tmp_path / "wt"
    folder.mkdir(exist_ok=True)
    return folder


# --- the invocation -------------------------------------------------------------------------


def test_the_token_and_switches_are_environment_only(tmp_path: Path) -> None:
    profile = _sandboxed("claude", tmp_path / "sbx")
    invocation = build_invocation(profile)
    assert invocation.env[TOKEN_ENV] == _TOKEN
    assert invocation.env["DISABLE_AUTOUPDATER"] == "1"
    assert invocation.env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
    assert not any(_TOKEN in arg for arg in invocation.args)
    assert _TOKEN not in repr(profile)
    # The profile's extra_env still wins, and a profile without the sandbox adds nothing.
    mine = build_invocation(_sandboxed("claude", tmp_path / "sbx", DISABLE_AUTOUPDATER="0"))
    assert mine.env["DISABLE_AUTOUPDATER"] == "0"
    host = build_invocation(ResolvedProfile(name="claude-code", arg_mode=ArgMode.flag))
    assert TOKEN_ENV not in host.env and "DISABLE_AUTOUPDATER" not in host.env


# --- the setting and the task's commands ------------------------------------------------------


def test_the_built_in_setting_is_on() -> None:
    field = ConclaveConfig.model_json_schema()["$defs"]["ExecutionSettings"]["properties"]
    assert field["sandbox_claude_code"]["default"] is True
    # The suite runs Claude Code on the host (tests/conftest.py); a fresh interpreter has the
    # built-in as it ships.
    shipped = subprocess.run(
        [
            sys.executable,
            "-c",
            "from conclave.config import ConclaveConfig; "
            "print(ConclaveConfig().execution.sandbox_claude_code)",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert shipped.stdout.strip() == "True"


def test_the_tasks_commands_run_in_the_sandbox_under_the_setting(tmp_path: Path) -> None:
    on = ConclaveConfig.model_validate({"execution": {"sandbox_claude_code": True}})
    off = ConclaveConfig.model_validate({"execution": {"sandbox_claude_code": False}})
    assert task_sandbox(on, tmp_path, "p1", task_id=None) == project_sandbox(on, tmp_path, "p1")
    assert task_sandbox(off, tmp_path, "p1", task_id=None) is None
    # A task that had a sandboxed worker stays sandboxed once the setting is off.
    mark_task_sandboxed(tmp_path, "p1", "t1")
    assert task_sandbox(off, tmp_path, "p1", task_id="t1") is not None


# --- the binary -------------------------------------------------------------------------------


def test_a_missing_binary_does_not_start(tmp_path: Path) -> None:
    check = check_sandboxed_cli(str(tmp_path / "nowhere" / "claude"), SandboxSpec(tmp_path))
    assert check.problem is not None and "Claude Code was not found" in check.problem


def test_a_binary_in_the_home_folder_is_never_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    check = check_sandboxed_cli(_cli(home, _SEES), SandboxSpec(tmp_path / "sbx"))
    assert check.problem is not None
    assert "must not show (your home folder)" in check.problem


async def test_a_sandboxed_dispatch_without_a_folder_does_not_start(tmp_path: Path) -> None:
    profile = _sandboxed(_cli(tmp_path / "bin", _SEES), tmp_path / "sbx")
    result = await ClaudeCliProvider().run_agent(profile=profile, prompt="hi", timeout_seconds=30)
    assert result.not_started is True and result.error is not None
    assert "needs a folder" in result.error


# --- a run in the real sandbox ----------------------------------------------------------------


@needs_bwrap
async def test_the_cli_runs_in_the_sandbox_with_the_token_and_nothing_of_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONCLAVE_TEST_DAEMON_VAR", "leaked")
    cli = _cli(tmp_path / "bin", _SEES)
    check = check_sandboxed_cli(cli, SandboxSpec(tmp_path / "sbx"))
    assert check.problem is None and check.version == "2.1.336"

    result = await ClaudeCliProvider().run_agent(
        profile=_sandboxed(cli, tmp_path / "sbx"),
        prompt="hello",
        timeout_seconds=60,
        cwd=_workdir(tmp_path),
    )

    assert result.ok is True, result.error
    assert result.text == (
        f"cwd=/workspace home={Path.home()} ssh=no token={_TOKEN} scrub=1 daemon=none "
        "prompt=hello"
    )
    # The private home is the project's sandbox's, kept on the host.
    assert (tmp_path / "sbx" / "home").is_dir()


@needs_bwrap
@pytest.mark.parametrize("body", [_REFUSED, _NO_LOGIN], ids=["refused", "no-login"])
async def test_a_refused_token_does_not_start_and_names_the_fix(tmp_path: Path, body: str) -> None:
    folder = _workdir(tmp_path)
    result = await ClaudeCliProvider().run_agent(
        profile=_sandboxed(_cli(tmp_path / "bin", body), tmp_path / "sbx"),
        prompt="hi",
        timeout_seconds=60,
        cwd=folder,
    )
    assert result.ok is False and result.not_started is True
    assert result.error is not None
    assert result.error.startswith("Claude Code refused the stored Claude Code token (")
    assert "replace the token in Settings → Claude Code login" in result.error
    assert (folder / "runs").read_text(encoding="utf-8") == "run\n"  # never run again


@pytest.mark.parametrize("body", [_REFUSED, _NO_LOGIN], ids=["refused", "no-login"])
async def test_a_host_run_without_a_login_does_not_start_and_names_the_fix(
    tmp_path: Path, body: str
) -> None:
    folder = _workdir(tmp_path)
    profile = ResolvedProfile(
        name="claude-code", arg_mode=ArgMode.flag, cli=_cli(tmp_path / "bin", body)
    )
    result = await ClaudeCliProvider().run_agent(
        profile=profile, prompt="hi", timeout_seconds=30, cwd=folder
    )
    assert result.ok is False and result.not_started is True
    assert result.error is not None
    assert result.error.startswith("Claude Code is not logged in, or its login was refused (")
    assert "log in by running `claude`" in result.error
    assert (folder / "runs").read_text(encoding="utf-8") == "run\n"


def test_the_refused_runs_words_are_quoted() -> None:
    assert _login_refusal("\n".join(json.dumps(e) for e in _REFUSED_EVENTS)) == _BAD_TOKEN
    no_login = "\n".join(json.dumps(e) for e in _NO_LOGIN_EVENTS)
    assert _login_refusal(no_login) == "Not logged in \u00b7 Please run /login"
    # An api_error that is no string is no login refusal (and does not break the scan).
    assert _login_refusal('{"type": "result", "result": "fine", "api_error": {"x": 1}}') is None
