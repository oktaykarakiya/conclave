"""The worker sandbox (providers/sandbox.py): its command line (bubblewrap, inside pasta for an
isolated network), environment, tool folders, task markers and the safe copy of a repository's
git config. The command-line tests need neither binary; the last ones run the real sandbox and
are skipped on a host that cannot start it."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from conclave.config import ConclaveConfig
from conclave.engine.gitio import SANDBOX_EXIT_CODE, run_shell
from conclave.providers import sandbox
from conclave.providers.sandbox import (
    BWRAP_BIN_ENV,
    PASTA_BIN_ENV,
    SYSTEM_PATH,
    WORKSPACE,
    SandboxError,
    SandboxSpec,
    build_command,
    check_available,
    configured_models,
    mark_task_sandboxed,
    project_sandbox,
    sandbox_env,
    task_sandbox,
    tool_folders,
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


def _spec(tmp_path: Path, *tools: str, network: str = "isolated") -> SandboxSpec:
    return SandboxSpec(root=tmp_path / "sbx", tool_paths=tools, network=network)  # type: ignore[arg-type]


def _bwrap_part(args: list[str]) -> list[str]:
    """The bubblewrap command of *args*: all of it, or what follows pasta's ``--``."""
    return args[args.index("--") + 1 :] if args[0] == "pasta" else args


def test_the_command_shows_the_system_a_private_home_and_the_folder(tmp_path: Path) -> None:
    folder = tmp_path / "work"
    folder.mkdir()
    spec = _spec(tmp_path)
    args = _bwrap_part(build_command(spec, folder, ["echo", "hi"], writable=True))
    assert args[0] == "bwrap" and args[-3:] == ["--", "echo", "hi"]
    for flag in ("--unshare-pid", "--unshare-ipc", "--unshare-uts", "--die-with-parent"):
        assert flag in args
    # pasta gives the network namespace; bubblewrap never cuts the model API off.
    assert "--unshare-net" not in args and "--unshare-all" not in args
    assert ("/usr", "/usr") in _pairs(args, "--ro-bind")
    assert (str(spec.home), str(Path.home())) in _pairs(args, "--bind")
    assert (str(folder), str(folder)) in _pairs(args, "--bind")
    assert args[args.index("--chdir") + 1] == str(folder)
    assert spec.home.is_dir() and spec.state.is_dir()
    # Nothing of the operator's home is shown but the private one.
    shown = [dst for _, dst in _pairs(args, "--ro-bind") + _pairs(args, "--bind")]
    assert not [p for p in shown if p.startswith(str(Path.home()) + "/") and p != str(folder)]


def test_an_isolated_network_runs_the_sandbox_in_pasta_with_nothing_of_the_host(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "work"
    folder.mkdir()
    spec = _spec(tmp_path)
    args = build_command(spec, folder, ["true"], writable=True)
    pasta = args[: args.index("--")]
    assert pasta[0] == "pasta" and {"--config-net", "--foreground", "--no-map-gw"} <= set(pasta)
    # No port is forwarded either way: nothing on the host's loopback is reachable.
    for flag in ("--tcp-ports", "--udp-ports", "--tcp-ns", "--udp-ns"):
        assert pasta[pasta.index(flag) + 1] == "none"
    assert pasta[pasta.index("--dns-forward") + 1] == "169.254.1.1"
    bwrap = _bwrap_part(args)
    uid = bwrap.index("--unshare-user")
    assert bwrap[uid + 1 : uid + 5] == ["--uid", str(os.getuid()), "--gid", str(os.getgid())]
    # DNS through pasta's address, where /etc/resolv.conf leads; not the host's resolver folder.
    resolv = Path("/etc/resolv.conf")
    if resolv.exists() or resolv.is_symlink():
        conf = spec.state / "resolv.conf"
        assert (str(conf), str(resolv.resolve())) in _pairs(bwrap, "--ro-bind")
        assert conf.read_text() == "nameserver 169.254.1.1\n"
        shown = {dst for _, dst in _pairs(bwrap, "--ro-bind")}
        assert str(resolv.resolve().parent) not in shown or resolv.resolve().parent == Path("/etc")


def test_the_host_network_is_bubblewrap_alone_with_the_hosts_resolver(tmp_path: Path) -> None:
    folder = tmp_path / "work"
    folder.mkdir()
    args = build_command(_spec(tmp_path, network="host"), folder, ["true"], writable=True)
    assert args[0] == "bwrap" and "pasta" not in args and "--unshare-user" not in args
    assert not (tmp_path / "sbx" / "state" / "resolv.conf").exists()


def test_the_binaries_can_be_overridden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BWRAP_BIN_ENV, "/opt/bwrap")
    monkeypatch.setenv(PASTA_BIN_ENV, "/opt/pasta")
    folder = tmp_path / "w"
    folder.mkdir()
    args = build_command(_spec(tmp_path), folder, ["true"], writable=True)
    assert args[0] == "/opt/pasta" and _bwrap_part(["pasta", *args[1:]])[0] == "/opt/bwrap"
    host = build_command(_spec(tmp_path, network="host"), folder, ["true"], writable=True)
    assert host[0] == "/opt/bwrap"


def test_a_worker_is_shown_its_folder_at_the_workspace_and_conclaves_folder_is_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "ch"
    monkeypatch.setenv("CONCLAVE_HOME", str(home))
    folder = home / "projects" / "p" / "worktrees" / "t"
    folder.mkdir(parents=True)
    args = _bwrap_part(build_command(_spec(tmp_path), folder, ["x"], writable=True, at=WORKSPACE))
    assert (str(folder), str(folder)) in _pairs(args, "--bind")
    assert (str(folder), str(WORKSPACE)) in _pairs(args, "--bind")
    assert args[args.index("--chdir") + 1] == str(WORKSPACE)
    # Empty and read-only: its tmpfs comes before the worktree's mount, its remount after.
    assert args.index("--tmpfs", args.index("/tmp") + 1) < args.index(str(folder))
    assert args[args.index("--tmpfs", args.index("/tmp") + 1) + 1] == str(home)
    assert args[args.index("--remount-ro") + 1] == str(home)
    assert args.index("--remount-ro") > max(i for i, a in enumerate(args) if a == str(folder))
    # A command run where it is (the gate) starts in its folder; a home holding the home
    # folder is not hidden.
    plain = _bwrap_part(build_command(_spec(tmp_path), folder, ["x"], writable=True))
    assert plain[plain.index("--chdir") + 1] == str(folder)
    monkeypatch.setenv("CONCLAVE_HOME", str(Path.home().parent))
    assert "--remount-ro" not in build_command(_spec(tmp_path), folder, ["x"], writable=True)


def test_the_workspace_shows_git_read_only_as_the_real_path_does(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "task", str(worktree))
    for folder, inside in ((worktree, [".git"]), (repo, [".git", ".git/config"])):
        args = _bwrap_part(
            build_command(_spec(tmp_path), folder, ["x"], writable=True, at=WORKSPACE)
        )
        ro = _pairs(args, "--ro-bind")
        for name in inside:
            real = next(src for src, dest in ro if dest == str(folder / name))
            assert (real, str(WORKSPACE / name)) in ro, name
            # Each after the folder's own mount at /workspace, so it covers it.
            assert args.index(str(WORKSPACE / name)) > args.index(str(WORKSPACE))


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


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        ("/", "whole file system"),
        ("~", "home folder"),
        (str(Path.home().parent), "home folder"),
        ("~/.ssh", "~/.ssh"),
        ("~/.config/gh", "~/.config"),
        ("~/.local/share", "~/.local/share/keyrings"),
        ("~/.local/share/../../.gnupg", "~/.gnupg"),
    ],
)
def test_a_tool_path_that_shows_the_home_or_keys_is_refused(
    path: str, shown: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONCLAVE_HOME", str(tmp_path / "data"))
    with pytest.raises(ValidationError, match="is refused: it would show") as refused:
        ConclaveConfig.model_validate({"execution": {"sandbox_tool_paths": [path]}})
    assert shown in str(refused.value)


def test_a_tool_path_in_or_around_conclaves_folder_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONCLAVE_HOME", str(tmp_path / "data"))
    for path in (tmp_path, tmp_path / "data", tmp_path / "data" / "engines"):
        with pytest.raises(ValidationError, match="Conclave's own folder"):
            ConclaveConfig.model_validate({"execution": {"sandbox_tool_paths": [str(path)]}})
    fine = ["~/.local/share/fnm/node-versions/v24.21.0/installation", "/opt/node", "~/.cargo"]
    config = ConclaveConfig.model_validate({"execution": {"sandbox_tool_paths": fine}})
    assert config.execution.sandbox_tool_paths == fine


def test_a_tool_folder_that_leads_to_the_home_or_conclave_is_not_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("CONCLAVE_HOME", str(data))
    node = tmp_path / "node"
    node.mkdir()
    (tmp_path / "to-home").symlink_to(Path.home())
    (tmp_path / "to-data").symlink_to(data)
    spec = _spec(tmp_path, str(tmp_path / "to-home"), str(node), str(tmp_path / "to-data"))
    assert tool_folders(spec) == [node]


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
    assert task_sandbox(claude, tmp_path, "p1", task_id=None) is None
    mixed = _config({"default": "claude-code/claude-opus-5-5", "reviewer": "opencode/q/m"})
    assert configured_models(mixed) == ["claude-code/claude-opus-5-5", "opencode/q/m"]
    spec = task_sandbox(mixed, tmp_path, "p1", task_id=None)
    assert spec == project_sandbox(mixed, tmp_path, "p1")
    assert spec is not None and spec.root == tmp_path / "projects" / "p1" / "sandbox"
    assert spec.network == "isolated"
    host = ConclaveConfig.model_validate(
        {**mixed.model_dump(), "execution": {"sandbox_network": "host"}}
    )
    assert project_sandbox(host, tmp_path, "p1").network == "host"


def test_a_task_that_had_an_opencode_worker_stays_sandboxed(tmp_path: Path) -> None:
    claude = _config({"default": "claude-code/claude-opus-5-5"})
    mark_task_sandboxed(tmp_path, "p1", "t1")
    marker = tmp_path / "projects" / "p1" / "sandbox" / "state" / "tasks" / "t1"
    assert marker.is_file()
    assert task_sandbox(claude, tmp_path, "p1", task_id="t1") == project_sandbox(
        claude, tmp_path, "p1"
    )
    assert task_sandbox(claude, tmp_path, "p1", task_id="t2") is None
    with pytest.raises(ValueError, match="not a task id"):
        mark_task_sandboxed(tmp_path, "p1", "../escape")


# --- the real sandbox ---------------------------------------------------------------------

_SKIP = check_available()
needs_bwrap = pytest.mark.skipif(_SKIP is not None, reason=f"no worker sandbox here: {_SKIP}")
_SKIP_HOST = check_available("host")
needs_host_bwrap = pytest.mark.skipif(
    _SKIP_HOST is not None, reason=f"no worker sandbox here: {_SKIP_HOST}"
)

_CONNECT = (
    "python3 -c \"import socket; s = socket.socket(); s.settimeout(3); "
    "print('REACHED' if s.connect_ex(('127.0.0.1', {port})) == 0 else 'UNREACHED')\""
)


async def _listener() -> tuple[asyncio.Server, int]:
    async def answer(_r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


@needs_bwrap
async def test_an_isolated_sandbox_reaches_nothing_on_the_hosts_loopback(tmp_path: Path) -> None:
    folder = tmp_path / "w"
    folder.mkdir()
    server, port = await _listener()
    try:
        script = f"{_CONNECT.format(port=port)}; cat /etc/resolv.conf; id -u"
        code, out = await run_shell(folder, script, sandbox=_spec(tmp_path), timeout_seconds=60)
    finally:
        server.close()
    assert code == 0, out
    assert "UNREACHED" in out and "REACHED\n" not in out.replace("UNREACHED", "")
    assert "nameserver 169.254.1.1" in out
    # The operator's own ids, not root: the worker has no right over its network.
    assert out.strip().splitlines()[-1] == str(os.getuid())


_FAKE_OPENCODE_SH = """#!/bin/sh
if [ "$1" = "--version" ]; then echo 2.4.3; exit 0; fi
prompt=$(cat)
printf '{"type":"step_start","sessionID":"ses_1","part":{}}\\n'
printf '{"type":"text","sessionID":"ses_1","part":{"text":"got %s"}}\\n' "$prompt"
printf '{"type":"step_finish","sessionID":"ses_1","part":{"tokens":{"input":1,"output":1}}}\\n'
"""


@needs_bwrap
def test_the_sandboxes_stdio_survives_the_daemons_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon runs on uvloop, whose PIPE is a UNIX socket pair that pasta finds replaced
    by /dev/null: a sandboxed command's output and an opencode prompt must still go through."""
    uvloop = pytest.importorskip("uvloop")
    from conclave.providers import opencode_cli
    from conclave.providers.opencode_cli import OpencodeCliProvider
    from conclave.providers.profiles import ArgMode, OpencodeTarget, ResolvedProfile

    engine = tmp_path / "engine"
    engine.mkdir()
    fake = engine / "opencode"
    fake.write_text(_FAKE_OPENCODE_SH)
    fake.chmod(0o755)
    monkeypatch.setenv("CONCLAVE_OPENCODE_BIN", str(fake))
    opencode_cli._CHECKS.clear()
    folder = tmp_path / "w"
    folder.mkdir()
    spec = _spec(tmp_path)
    profile = ResolvedProfile(
        name="opencode",
        arg_mode=ArgMode.flag,
        model="opencode/q/m",
        opencode=OpencodeTarget(
            provider="q", model="m", base_url="https://example.invalid/v1", sandbox=spec,
            context_window=4096, writable=True,
        ),
    )

    async def both() -> tuple[tuple[int, str], object]:
        shell = await run_shell(folder, "echo out-line; echo err-line >&2", sandbox=spec,
                                timeout_seconds=60)
        agent = await OpencodeCliProvider().run_agent(
            profile=profile, prompt="the-prompt", timeout_seconds=60, cwd=folder
        )
        return shell, agent

    try:
        (code, out), agent = uvloop.run(both())
    finally:
        opencode_cli._CHECKS.clear()
    assert code == 0 and "out-line" in out and "err-line" in out, out
    assert getattr(agent, "ok", False), getattr(agent, "error", agent)
    assert "got the-prompt" in (getattr(agent, "text", "") or "")


@needs_host_bwrap
async def test_a_host_network_sandbox_reaches_the_hosts_loopback(tmp_path: Path) -> None:
    folder = tmp_path / "w"
    folder.mkdir()
    server, port = await _listener()
    try:
        code, out = await run_shell(
            folder, _CONNECT.format(port=port), sandbox=_spec(tmp_path, network="host"),
            timeout_seconds=60,
        )
    finally:
        server.close()
    assert code == 0 and out.strip() == "REACHED", out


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
def test_a_worker_starts_at_the_workspace_and_a_misspelled_path_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model that copies the worktree's long path gets it wrong at times (one id's digits
    repeated): the worker works in /workspace, and a write to a path in Conclave's folder that
    is not its worktree fails instead of landing in the private home."""
    home = tmp_path / "ch"
    monkeypatch.setenv("CONCLAVE_HOME", str(home))
    repo = _repo(tmp_path)
    worktree = home / "projects" / "p1" / "worktrees" / "t1"
    _git(repo, "worktree", "add", "-q", "-b", "task", str(worktree))
    engine = home / "engines" / "oc"
    engine.mkdir(parents=True)
    (engine / "tool").write_text("#!/bin/sh\necho ENGINE-RAN\n")
    (engine / "tool").chmod(0o755)
    (home / "conclave.db").write_text("secret rows")
    spec = SandboxSpec(root=home / "projects" / "p1" / "sandbox")
    wrong = home / "projects" / "p1x" / "worktrees" / "t1"
    script = (
        'echo "AT=$(pwd)"; git status --short --branch | head -1; '
        f"echo one > /workspace/a.py && cat {worktree}/a.py; "
        "echo x >> /workspace/.git 2>/dev/null && echo WROTE-WORKSPACE-DOTGIT; "
        f"echo x >> {worktree}/.git 2>/dev/null && echo WROTE-REAL-DOTGIT; "
        f"mkdir -p {wrong} 2>/dev/null || echo MISSPELLED-REFUSED; "
        f"cat {home}/conclave.db 2>/dev/null || echo DB-HIDDEN; {engine}/tool"
    )
    command = build_command(
        spec, worktree, ["/bin/sh", "-c", script], writable=True, read_only=[engine],
        at=WORKSPACE,
    )
    done = subprocess.run(
        command, env=sandbox_env(spec, {}, base=os.environ), capture_output=True, text=True,
        check=False,
    )
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert "AT=/workspace" in out and "## task" in out
    assert "one" in out and (worktree / "a.py").read_text() == "one\n"
    assert "MISSPELLED-REFUSED" in out and "DB-HIDDEN" in out and "ENGINE-RAN" in out
    assert "WROTE-WORKSPACE-DOTGIT" not in out and "WROTE-REAL-DOTGIT" not in out
    assert (worktree / ".git").read_text().startswith("gitdir:")
    assert not list(spec.home.rglob("t1")), "nothing lands in the private home"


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


@needs_host_bwrap
async def test_a_host_without_pasta_refuses_an_isolated_command_and_names_the_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PASTA_BIN_ENV, str(tmp_path / "no-pasta"))
    sandbox._probe_network.cache_clear()
    try:
        code, out = await run_shell(tmp_path, "echo hi", sandbox=_spec(tmp_path))
        host_code, host_out = await run_shell(
            tmp_path, "echo hi", sandbox=_spec(tmp_path, network="host")
        )
    finally:
        sandbox._probe_network.cache_clear()
    assert code == SANDBOX_EXIT_CODE and "passt" in out
    assert "execution.sandbox_network to host" in out
    assert host_code == 0 and host_out.strip() == "hi"
