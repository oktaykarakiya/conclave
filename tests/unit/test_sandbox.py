"""The worker sandbox (providers/sandbox.py): its bubblewrap command line, environment and the
safe copy of a repository's git config. The command-line tests need no bubblewrap; the last ones
run the real sandbox and are skipped on a host that cannot start it."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from conclave.config import ConclaveConfig
from conclave.engine.gitio import SANDBOX_EXIT_CODE, run_shell
from conclave.providers import sandbox
from conclave.providers.sandbox import (
    BWRAP_BIN_ENV,
    SYSTEM_PATH,
    SandboxError,
    SandboxSpec,
    build_command,
    check_available,
    configured_models,
    project_sandbox,
    sandbox_env,
    task_sandbox,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "remote.origin.url", "https://user:sekrit-token@example.invalid/r.git")
    _git(repo, "config", "core.hooksPath", "/somewhere/hooks")
    _git(repo, "config", "core.fsmonitor", "/somewhere/monitor")
    _git(repo, "config", "credential.helper", "store")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "a")
    return repo


def _pairs(args: list[str], flag: str) -> list[tuple[str, str]]:
    return [(args[i + 1], args[i + 2]) for i, a in enumerate(args) if a == flag]


def _spec(tmp_path: Path, *tools: str) -> SandboxSpec:
    return SandboxSpec(root=tmp_path / "sbx", tool_paths=tools)


def test_the_command_shows_the_system_a_private_home_and_the_folder(tmp_path: Path) -> None:
    folder = tmp_path / "work"
    folder.mkdir()
    spec = _spec(tmp_path)
    args = build_command(spec, folder, ["echo", "hi"], writable=True)
    assert args[0] == "bwrap" and args[-3:] == ["--", "echo", "hi"]
    for flag in ("--unshare-pid", "--unshare-ipc", "--unshare-uts", "--die-with-parent"):
        assert flag in args
    # The network and the user stay the host's: the model API is called from inside.
    assert "--unshare-net" not in args and "--unshare-all" not in args
    assert ("/usr", "/usr") in _pairs(args, "--ro-bind")
    assert (str(spec.home), str(Path.home())) in _pairs(args, "--bind")
    assert (str(folder), str(folder)) in _pairs(args, "--bind")
    assert args[args.index("--chdir") + 1] == str(folder)
    assert spec.home.is_dir() and spec.state.is_dir()
    # Nothing of the operator's home is shown but the private one.
    shown = [dst for _, dst in _pairs(args, "--ro-bind") + _pairs(args, "--bind")]
    assert not [p for p in shown if p.startswith(str(Path.home()) + "/") and p != str(folder)]


def test_a_folder_that_is_no_worktree_is_read_only(tmp_path: Path) -> None:
    folder = tmp_path / "checkout"
    folder.mkdir()
    args = build_command(_spec(tmp_path), folder, ["true"], writable=False)
    assert (str(folder), str(folder)) in _pairs(args, "--ro-bind")
    assert (str(folder), str(folder)) not in _pairs(args, "--bind")


def test_a_missing_folder_refuses(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="does not exist"):
        build_command(_spec(tmp_path), tmp_path / "gone", ["true"], writable=True)


def test_tool_folders_are_read_only_and_their_bins_on_path(tmp_path: Path) -> None:
    node = tmp_path / "node"
    (node / "bin").mkdir(parents=True)
    bare = tmp_path / "bare"
    bare.mkdir()
    folder = tmp_path / "work"
    folder.mkdir()
    spec = _spec(tmp_path, str(node), str(bare), str(tmp_path / "missing"), "relative/path")
    args = build_command(spec, folder, ["true"], writable=True)
    assert (str(node), str(node)) in _pairs(args, "--ro-bind")
    assert (str(bare), str(bare)) in _pairs(args, "--ro-bind")
    env = sandbox_env(spec, base={})
    assert env["PATH"] == os.pathsep.join([str(node / "bin"), str(bare), SYSTEM_PATH])


def test_the_binary_can_be_overridden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BWRAP_BIN_ENV, "/opt/bwrap")
    folder = tmp_path / "w"
    folder.mkdir()
    assert build_command(_spec(tmp_path), folder, ["true"], writable=True)[0] == "/opt/bwrap"


def test_the_environment_keeps_only_the_locale(tmp_path: Path) -> None:
    base = {
        "ANTHROPIC_API_KEY": "secret",
        "SSH_AUTH_SOCK": "/run/user/1000/ssh",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "LANG": "de_DE.UTF-8",
        "TZ": "Europe/Rome",
        "USER": "someone",
    }
    env = sandbox_env(_spec(tmp_path), {"EXTRA": "1"}, base=base)
    assert set(env) == {
        "HOME", "USER", "LOGNAME", "PATH", "SHELL", "TMPDIR", "TERM", "LANG", "TZ", "EXTRA",
    }
    assert env["USER"] == "someone" and env["LANG"] == "de_DE.UTF-8" and env["TMPDIR"] == "/tmp"
    assert sandbox_env(_spec(tmp_path), base={})["LANG"] == "C.UTF-8"


def test_a_worktree_shows_git_read_only_with_a_safe_config(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "task", str(worktree))
    spec = _spec(tmp_path)
    args = build_command(spec, worktree, ["true"], writable=True)
    ro = _pairs(args, "--ro-bind")
    common = (repo / ".git").resolve()
    assert (str(common), str(common)) in ro
    assert (str(worktree / ".git"), str(worktree / ".git")) in ro
    copies = [src for src, dst in ro if dst == str(common / "config")]
    assert len(copies) == 1
    copy = Path(copies[0])
    assert copy.parent == spec.state
    text = copy.read_text()
    assert "sekrit-token" not in text and "origin" not in text and "credential" not in text
    assert "hookspath" not in text.lower() and "fsmonitor" not in text.lower()
    assert "[core]" in text and "bare" in text
    # git reads the copy as a valid config.
    assert _git(tmp_path, "config", "--file", str(copy), "core.bare") == "false"
    # The copy is rewritten only when it changes: same path, same text on a second build.
    build_command(spec, worktree, ["true"], writable=True)
    assert copy.read_text() == text


def test_a_plain_checkout_shows_its_git_folder_read_only(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    args = build_command(_spec(tmp_path), repo, ["true"], writable=False)
    ro = _pairs(args, "--ro-bind")
    assert (str(repo / ".git"), str(repo / ".git")) in ro
    assert any(dst == str(repo / ".git" / "config") for _, dst in ro)


def _config(models: dict[str, str | None]) -> ConclaveConfig:
    data: dict[str, object] = {"agent_defaults": {"model": models.get("default")}}
    if "reviewer" in models:
        data["agent_overrides"] = {"reviewer": {"model": models["reviewer"]}}
    return ConclaveConfig.model_validate(data)


def test_a_task_sandboxes_its_commands_only_with_an_opencode_seat(tmp_path: Path) -> None:
    claude = _config({"default": "claude-code/claude-opus-5-5"})
    assert task_sandbox(claude, tmp_path, "p1") is None
    mixed = _config({"default": "claude-code/claude-opus-5-5", "reviewer": "opencode/q/m"})
    assert configured_models(mixed) == ["claude-code/claude-opus-5-5", "opencode/q/m"]
    spec = task_sandbox(mixed, tmp_path, "p1")
    assert spec == project_sandbox(mixed, tmp_path, "p1")
    assert spec is not None and spec.root == tmp_path / "projects" / "p1" / "sandbox"


# --- the real sandbox ---------------------------------------------------------------------

_SKIP = check_available()
needs_bwrap = pytest.mark.skipif(_SKIP is not None, reason=f"no worker sandbox here: {_SKIP}")


@needs_bwrap
async def test_a_sandboxed_command_sees_its_worktree_and_not_the_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "task", str(worktree))
    spec = _spec(tmp_path)
    spec.home.mkdir(parents=True)
    (spec.home / "private-marker").write_text("x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-pass")
    script = (
        'echo "HOME-HOLDS=$(ls -A "$HOME" | tr "\\n" " ")"; '
        "echo made > made.txt && echo WROTE; "
        "touch .git 2>/dev/null && echo TOUCHED-DOTGIT; "
        "git config --get remote.origin.url; echo REMOTE=$?; "
        'echo "KEYS=$(env | grep -c ANTHROPIC_API_KEY)"'
    )
    code, out = await run_shell(worktree, script, sandbox=spec, timeout_seconds=60)
    assert code == 0, out
    # The private home, with the mount points bubblewrap made for a worktree under the home.
    held = out.split("HOME-HOLDS=", 1)[1].split("\n", 1)[0].split()
    assert "private-marker" in held and set(held) <= {"private-marker", ".cache", ".local"}
    assert "WROTE" in out and (worktree / "made.txt").read_text() == "made\n"
    assert "TOUCHED-DOTGIT" not in out and "sekrit-token" not in out
    assert "REMOTE=1" in out and "KEYS=0" in out


@needs_bwrap
async def test_a_stopped_sandboxed_command_ends(tmp_path: Path) -> None:
    folder = tmp_path / "w"
    folder.mkdir()
    cancel = asyncio.Event()
    run = asyncio.create_task(run_shell(folder, "sleep 30", sandbox=_spec(tmp_path),
                                        cancel_event=cancel))
    await asyncio.sleep(0.5)
    cancel.set()
    code, _ = await asyncio.wait_for(run, 10)
    assert code != 0


async def test_a_host_without_the_sandbox_refuses_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(BWRAP_BIN_ENV, str(tmp_path / "no-bwrap"))
    sandbox._probe.cache_clear()
    try:
        code, out = await run_shell(tmp_path, "echo hi", sandbox=_spec(tmp_path))
    finally:
        sandbox._probe.cache_clear()
    assert code == SANDBOX_EXIT_CODE
    assert "the worker sandbox cannot start" in out and "bubblewrap" in out
