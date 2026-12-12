"""The worker sandbox: bubblewrap with the system read-only, the command's folder, a private home
and nothing else of the host.

Every opencode dispatch runs in it, every Claude Code dispatch of a project with
``execution.sandbox_claude_code`` too, and so do the setup and test commands of their tasks
(:func:`task_sandbox`): code a sandboxed worker wrote runs there, never on the host. What it
shows:

- the system folders, read-only: ``/usr`` (and ``/bin``, ``/sbin``, ``/lib*`` as the host has
  them: a symlink stays a symlink), ``/etc``, ``/opt``, ``/nix`` and ``/sys``, and the DNS
  resolver: on an isolated network a file naming pasta's DNS address where ``/etc/resolv.conf``
  leads, on the host's the resolver's folder under ``/run`` when ``/etc/resolv.conf`` points
  there;
- a private home at the operator's home path, kept between dispatches (opencode's sessions, tool
  caches): ``$CONCLAVE_HOME/projects/<id>/sandbox/home``;
- the command's folder: writable for a task worktree, read-only otherwise (a planning turn reads
  the attached checkout);
- for a git checkout, its git folder read-only with a config of only its ``core`` and
  ``extensions`` settings (no remotes, credentials, hooks path or fsmonitor), and a worktree's
  ``.git`` file read-only: a worker cannot point git at a config of its own, which the daemon's
  git commands in the worktree would then run;
- the folders of ``execution.sandbox_tool_paths`` and the engine's own binary, read-only.

Everything else does not exist in it: the operator's home folder (keys, logins, other
repositories, Conclave's database), the rest of ``/run`` (the session bus and agent sockets) and
the host's ``/tmp``. It has its own PID, IPC and UTS namespaces and ``/proc``, ``/dev`` and
``/tmp``; when its first process ends, the kernel ends every process in it. The environment is
built, not inherited (:func:`sandbox_env`), so no key of the daemon's reaches it; a secret is
passed in the environment, never on the command line, which other processes can read.

Its network (``execution.sandbox_network``): ``isolated`` (built-in) runs it in a network
namespace of its own through passt's ``pasta``: the internet and DNS (the model API, package
registries), nothing of this computer: no address leads to the host's loopback (Conclave's API,
local databases), no port is forwarded either way, the host's abstract sockets are not shared,
and the worker cannot change any of it (its user namespace is nested in pasta's). ``host`` keeps
the host's network, for a project whose tests need a local service.

Not covered: the internet (a worker can reach any host, and its own provider sees what it reads),
a daemon bound to an address other than the loopback (reachable through another address of the
host, as from the LAN), and the attached repository's own git hooks, which still run on the host
when Conclave commits. Linux only; ``CONCLAVE_BWRAP_BIN`` and ``CONCLAVE_PASTA_BIN`` pick the
binaries.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import os
import re
import shutil
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..config import OPENCODE_PREFIX, ConclaveConfig
from ..config.models import refused_tool_path
from ..home import conclave_home

# The bubblewrap binary to use instead of `bwrap` on PATH (read at each call).
BWRAP_BIN_ENV = "CONCLAVE_BWRAP_BIN"
# The PATH of the sandbox's commands, after each tool folder's bin.
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# The fix every report of a sandbox that cannot start names.
INSTALL_FIX = "install bubblewrap (bwrap) and allow unprivileged user namespaces"
# The pasta binary (passt) to use instead of `pasta` on PATH (read at each call).
PASTA_BIN_ENV = "CONCLAVE_PASTA_BIN"
# The fix every report of an isolated network that cannot start names.
NETWORK_FIX = "install passt (pasta), or set execution.sandbox_network to host"

SandboxNetwork = Literal["isolated", "host"]

_NAMESPACES = (
    "--unshare-pid",
    "--unshare-ipc",
    "--unshare-uts",
    "--unshare-cgroup-try",
    "--die-with-parent",
)
# pasta around bubblewrap: a network namespace with the internet through user-mode sockets of the
# host and nothing of the host itself. No address maps to the host's loopback (--no-map-gw), no
# port is forwarded from the host in or from the namespace out (all four "none"), and DNS goes
# to one address pasta forwards to the host's resolver. In the foreground, so the process
# Conclave starts is pasta itself and a stop ends it (bubblewrap dies with its parent).
_DNS_FORWARD = "169.254.1.1"
_PASTA_ARGS = (
    "--config-net",
    "--quiet",
    "--foreground",
    "--no-map-gw",
    "--tcp-ports",
    "none",
    "--udp-ports",
    "none",
    "--tcp-ns",
    "none",
    "--udp-ns",
    "none",
    "--dns-forward",
    _DNS_FORWARD,
)
# The ids a task's sandbox marker may carry (Conclave's own task ids are hex).
_TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Root symlinks or folders that hold the system's binaries and libraries, as the host has them.
# Where a worker is shown its working folder and starts (also at its real path, where its venv's
# scripts lead): a short path it cannot misspell. A model copying a task worktree's path, two
# 32-digit ids deep, into each file it reads and writes gets some of them wrong.
WORKSPACE = Path("/workspace")

_ROOT_LINKS = ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
_SYSTEM_FOLDERS = ("/etc", "/opt", "/nix", "/sys")
_RESOLV_CONF = Path("/etc/resolv.conf")
_PROBE_TIMEOUT_S = 10.0
_STDERR_TAIL_CHARS = 300
# The variables of the daemon's environment a sandboxed command keeps (none holds a secret).
_KEPT_ENV = ("LANG", "LC_ALL", "LC_CTYPE", "TZ")
# The git settings a sandbox's copy of a repository's config keeps, by section, less those that
# run a program, read a file outside the repository or name another folder.
_GIT_SECTIONS = ("core", "extensions")
_GIT_DROPPED = frozenset(
    {
        "core.fsmonitor",
        "core.hookspath",
        "core.sshcommand",
        "core.pager",
        "core.editor",
        "core.askpass",
        "core.gitproxy",
        "core.attributesfile",
        "core.excludesfile",
        "core.worktree",
    }
)


class SandboxError(Exception):
    """Why a sandboxed command cannot start; the message names the cause and the fix."""


@dataclass
class Spawned:
    """A sandboxed command started by :func:`spawn`: the process, its output (stdout and stderr
    in one stream) and, when asked for, its input."""

    proc: asyncio.subprocess.Process
    stdout: asyncio.StreamReader
    stdin: asyncio.StreamWriter | None
    _transports: tuple[asyncio.BaseTransport, ...]

    def close(self) -> None:
        """Close Conclave's ends of the pipes (at once; a finished read has closed its own)."""
        for transport in self._transports:
            if not transport.is_closing():
                transport.close()


async def spawn(
    argv: Sequence[str], *, env: Mapping[str, str], stdin: bool, cwd: Path | None = None
) -> Spawned:
    """Start the sandbox command *argv* in a session of its own with real OS pipes: one for
    stdout and stderr together and, when *stdin*, one for its input (else ``/dev/null``).

    Not the event loop's own ``PIPE``: uvloop (the daemon's loop) gives a child UNIX socket
    pairs, and a program that changes its security domain at exec, as pasta does under SELinux,
    finds them replaced by ``/dev/null``: the prompt never arrives and the output is lost. Raises
    ``OSError`` when the command cannot start."""
    loop = asyncio.get_running_loop()
    out_r, out_w = os.pipe()
    in_r, in_w = os.pipe() if stdin else (None, None)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=in_r if in_r is not None else asyncio.subprocess.DEVNULL,
            stdout=out_w,
            stderr=out_w,
            env=dict(env),
            cwd=str(cwd) if cwd is not None else None,
            start_new_session=True,
        )
    except BaseException:
        for fd in (out_r, in_w):
            if fd is not None:
                os.close(fd)
        raise
    finally:
        for fd in (out_w, in_r):
            if fd is not None:
                os.close(fd)
    reader = asyncio.StreamReader()
    read_transport, _ = await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(out_r, "rb", buffering=0)
    )
    transports: list[asyncio.BaseTransport] = [read_transport]
    writer = None
    if in_w is not None:
        write_transport, protocol = await loop.connect_write_pipe(
            asyncio.streams.FlowControlMixin, os.fdopen(in_w, "wb", buffering=0)
        )
        writer = asyncio.StreamWriter(write_transport, protocol, None, loop)
        transports.append(write_transport)
    return Spawned(proc=proc, stdout=reader, stdin=writer, _transports=tuple(transports))


async def read_all(spawned: Spawned) -> bytes:
    """Everything *spawned* writes until it closes its output, then its exit (its pipes closed
    either way)."""
    try:
        data = await spawned.stdout.read()
        await spawned.proc.wait()
        return data
    finally:
        with contextlib.suppress(Exception):
            spawned.close()


@dataclass(frozen=True)
class SandboxSpec:
    """Where one project's sandbox keeps its files (``$CONCLAVE_HOME/projects/<id>/sandbox``), the
    tool folders it shows (``execution.sandbox_tool_paths``) and its network
    (``execution.sandbox_network``)."""

    root: Path
    tool_paths: tuple[str, ...] = ()
    network: SandboxNetwork = "isolated"
    # Folders an agent was granted (grants.folders): (path, writable), checked when granted.
    granted_folders: tuple[tuple[str, bool], ...] = ()

    @property
    def home(self) -> Path:
        """The host folder shown at the operator's home path."""
        return self.root / "home"

    @property
    def state(self) -> Path:
        """Conclave's own files for the sandbox (the repositories' git config copies)."""
        return self.root / "state"


def sandbox_root(home: Path, project_id: str) -> Path:
    """The sandbox folder of project *project_id* under the daemon's *home*."""
    return home / "projects" / project_id / "sandbox"


def project_sandbox(config: ConclaveConfig, home: Path, project_id: str) -> SandboxSpec:
    """The sandbox of project *project_id* with *config*'s tool folders."""
    return SandboxSpec(
        root=sandbox_root(home, project_id),
        tool_paths=tuple(config.execution.sandbox_tool_paths),
        network=config.execution.sandbox_network,
    )


def configured_models(config: ConclaveConfig) -> list[str]:
    """Every model string *config* dispatches with: agent defaults, overrides, workflow nodes."""
    found: list[str | None] = [config.agent_defaults.model]
    for override in config.agent_overrides.values():
        model = override.get("model")
        found.append(model if isinstance(model, str) else None)
    if config.workflow is not None:
        found.extend(node.model for node in config.workflow.nodes)
    return [m.strip() for m in found if m and m.strip()]


def task_sandbox(
    config: ConclaveConfig, home: Path, project_id: str, *, task_id: str | None
) -> SandboxSpec | None:
    """The sandbox a task's setup and test commands run in: the project's, when *config* runs
    its Claude Code workers in the sandbox (``execution.sandbox_claude_code``) or dispatches any
    opencode model, or task *task_id* has had a sandboxed worker (:func:`mark_task_sandboxed`;
    its code is in the worktree whatever the settings say now), else ``None``."""
    if (
        config.execution.sandbox_claude_code
        or any(model.startswith(OPENCODE_PREFIX) for model in configured_models(config))
        or (task_id is not None and _task_marker(home, project_id, task_id).is_file())
    ):
        return project_sandbox(config, home, project_id)
    return None


def mark_task_sandboxed(home: Path, project_id: str, task_id: str) -> None:
    """Record that a sandboxed worker (opencode, or Claude Code under
    ``execution.sandbox_claude_code``) is dispatched into task *task_id*'s worktree: from then on
    its setup and test commands run in the sandbox (:func:`task_sandbox`). The marker is in the
    sandbox's state folder, which no sandboxed command sees (blocking, small)."""
    marker = _task_marker(home, project_id, task_id)
    marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker.touch()


def _task_marker(home: Path, project_id: str, task_id: str) -> Path:
    if not _TASK_ID.fullmatch(task_id):
        raise ValueError(f"not a task id: {task_id!r}")
    return SandboxSpec(root=sandbox_root(home, project_id)).state / "tasks" / task_id


def bwrap_bin() -> str:
    return os.environ.get(BWRAP_BIN_ENV) or "bwrap"


def pasta_bin() -> str:
    return os.environ.get(PASTA_BIN_ENV) or "pasta"


def tool_folders(spec: SandboxSpec) -> list[Path]:
    """The tool folders of *spec* that exist, ``~`` expanded, in order, less any that is or
    leads (through a symlink) to a folder :func:`refused_tool_path` refuses."""
    home = Path.home().resolve()
    data = conclave_home().resolve()
    found: list[Path] = []
    for raw in spec.tool_paths:
        path = Path(os.path.expanduser(raw))
        if not (path.is_absolute() and path.is_dir()) or path in found:
            continue
        if refused_tool_path(path.resolve(), home=home, conclave_home=data) is None:
            found.append(path)
    return found


def sandbox_env(
    spec: SandboxSpec, extra: Mapping[str, str] | None = None, *, base: Mapping[str, str]
) -> dict[str, str]:
    """The environment of a sandboxed command (pure but for the tool folders' existence):
    ``HOME``, ``USER``, ``LOGNAME``, ``PATH`` (each tool folder's bin, else the folder, then
    :data:`SYSTEM_PATH`), ``SHELL``, ``TMPDIR``, ``TERM``, the locale and time zone of *base* (the
    daemon's environment), then *extra*. Nothing else of *base* is kept."""
    home = str(Path.home())
    user = base.get("USER") or base.get("LOGNAME") or Path.home().name
    bins = []
    for folder in tool_folders(spec):
        bins.append(str(folder / "bin") if (folder / "bin").is_dir() else str(folder))
    env = {
        "HOME": home,
        "USER": user,
        "LOGNAME": user,
        "PATH": os.pathsep.join([*bins, SYSTEM_PATH]),
        "SHELL": "/bin/sh",
        "TMPDIR": "/tmp",
        "TERM": "dumb",
    }
    env.update({name: base[name] for name in _KEPT_ENV if base.get(name)})
    env.setdefault("LANG", "C.UTF-8")
    env.update(extra or {})
    return env


def build_command(
    spec: SandboxSpec,
    cwd: Path,
    argv: Sequence[str],
    *,
    writable: bool,
    read_only: Iterable[Path] = (),
    at: Path | None = None,
) -> list[str]:
    """The command line that runs *argv* in *cwd* inside *spec*'s sandbox: bubblewrap, inside
    pasta for an isolated network.

    *cwd* is writable when *writable*, and is also shown at *at* (e.g. :data:`WORKSPACE`), where
    *argv* then starts; *read_only* adds folders shown read-only (the engine's binary).
    Conclave's own folder is empty and read-only but for those, so a write to a misspelled path
    in it fails instead of landing in the private home. Creates the sandbox's home and state
    folders, the copy of the repository's git config and the isolated network's resolver file
    (blocking: async callers run it in a thread). Raises :class:`SandboxError` when *cwd* does
    not exist.
    """
    # First: the engine's version check runs in the state folder of a sandbox never used yet.
    spec.home.mkdir(parents=True, exist_ok=True, mode=0o700)
    spec.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder = Path(os.path.abspath(cwd))
    if not folder.is_dir():
        raise SandboxError(f"the sandbox's working folder {folder} does not exist")
    isolated = spec.network == "isolated"
    args = [pasta_bin(), *_PASTA_ARGS, "--"] if isolated else []
    args += [bwrap_bin(), *_NAMESPACES, *(_user_namespace() if isolated else ())]
    args += ["--ro-bind", "/usr", "/usr"]
    for name in _ROOT_LINKS:
        path = Path(name)
        if path.is_symlink():
            args += ["--symlink", os.readlink(path), name]
        elif path.is_dir():
            args += ["--ro-bind", name, name]
    for name in _SYSTEM_FOLDERS:
        if Path(name).is_dir():
            args += ["--ro-bind", name, name]
    args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/var/tmp"]
    resolver = _isolated_resolver(spec.state) if isolated else _resolver_mounts()
    args += ["--dir", "/run", *resolver]
    args += ["--bind", str(spec.home), str(Path.home())]
    hidden = _hidden_conclave_home()
    if hidden is not None:
        args += ["--tmpfs", str(hidden)]
    for tool in tool_folders(spec):
        args += ["--ro-bind", str(tool.resolve()), str(tool)]
    for extra in read_only:
        real = Path(extra).resolve()
        args += ["--ro-bind", str(real), str(real)]
    for granted, granted_writable in spec.granted_folders:
        real = Path(granted).resolve()
        if real.is_dir():
            args += ["--bind" if granted_writable else "--ro-bind", str(real), str(granted)]
    bind = "--bind" if writable else "--ro-bind"
    args += [bind, str(folder), str(folder)]
    git = _git_mounts(folder, spec.state)
    args += git
    if at is not None:
        # A second mount of the host folder, without the first one's read-only git mounts: they
        # are made again there, or a worker could rewrite .git through it.
        args += [bind, str(folder), str(at), *_moved(git, folder, at)]
    if hidden is not None:
        args += ["--remount-ro", str(hidden)]
    args += ["--chdir", str(at or folder), "--", *argv]
    return args


def _moved(mounts: Sequence[str], folder: Path, at: Path) -> list[str]:
    """The mounts of *mounts* (``flag source target`` triples) that show something inside
    *folder*, at the same place under *at*."""
    moved: list[str] = []
    for i in range(0, len(mounts), 3):
        flag, source, target = mounts[i : i + 3]
        inside = Path(target)
        if inside.is_relative_to(folder):
            moved += [flag, source, str(at / inside.relative_to(folder))]
    return moved


def _hidden_conclave_home() -> Path | None:
    """Conclave's folder as the sandbox hides it (an empty folder), unless it is a symlink or
    holds the home folder."""
    home = Path(os.path.abspath(conclave_home()))
    if home.is_symlink() or Path.home().is_relative_to(home):
        return None
    return home


def _user_namespace() -> list[str]:
    """bubblewrap's own user namespace with the operator's ids, inside pasta's (where the
    operator is root): a sandboxed process keeps its ids and has no right over the network."""
    return ["--unshare-user", "--uid", str(os.getuid()), "--gid", str(os.getgid())]


def _isolated_resolver(state: Path) -> list[str]:
    """A resolver file naming pasta's DNS address (written under *state*), shown where
    ``/etc/resolv.conf`` leads: the host's resolver (systemd-resolved's stub on the loopback)
    is not reachable from the sandbox's own network. None when the host has no such file."""
    if not (_RESOLV_CONF.exists() or _RESOLV_CONF.is_symlink()):
        return []
    conf = state / "resolv.conf"
    text = f"nameserver {_DNS_FORWARD}\n"
    if not conf.is_file() or conf.read_text(encoding="utf-8") != text:
        tmp = state / ".resolv.conf.tmp"
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(conf)
    return ["--ro-bind", str(conf), str(_RESOLV_CONF.resolve())]


def _resolver_mounts() -> list[str]:
    """The DNS resolver's folder under ``/run`` (systemd-resolved's stub, NetworkManager's
    file), read-only, when ``/etc/resolv.conf`` points into ``/run``."""
    try:
        target = _RESOLV_CONF.resolve()
    except OSError:
        return []
    if target.parts[:2] == ("/", "run") and target.parent.is_dir():
        return ["--ro-bind", str(target.parent), str(target.parent)]
    return []


def _git_mounts(folder: Path, state: Path) -> list[str]:
    """The mounts that show *folder*'s git data read-only, with a safe copy of its config."""
    dotgit = folder / ".git"
    if dotgit.is_file():
        gitdir = _worktree_gitdir(dotgit)
        if gitdir is None:
            return ["--ro-bind", str(dotgit), str(dotgit)]
        common = gitdir
        commondir = gitdir / "commondir"
        if commondir.is_file():
            common = (gitdir / commondir.read_text(encoding="utf-8").strip()).resolve()
        mounts = ["--ro-bind", str(common), str(common)]
        if not gitdir.is_relative_to(common):
            mounts += ["--ro-bind", str(gitdir), str(gitdir)]
        mounts += ["--ro-bind", str(dotgit), str(dotgit)]
    elif dotgit.is_dir():
        common = dotgit
        mounts = ["--ro-bind", str(dotgit), str(dotgit)]
    else:
        return []
    config = common / "config"
    if config.is_file():
        mounts += ["--ro-bind", str(_safe_git_config(config, state)), str(config)]
    return mounts


def _worktree_gitdir(dotgit: Path) -> Path | None:
    """The git folder a worktree's ``.git`` file names (``gitdir: <path>``), else ``None``."""
    try:
        line = dotgit.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    path = Path(line.removeprefix("gitdir:").strip())
    path = path if path.is_absolute() else dotgit.parent / path
    return path.resolve() if path.is_dir() else None


def _safe_git_config(config: Path, state: Path) -> Path:
    """A copy of the git config *config* with only the settings of :data:`_GIT_SECTIONS` less
    :data:`_GIT_DROPPED`, written under *state* (one file per repository)."""
    entries = _git_config_entries(config)
    sections: dict[str, list[tuple[str, str]]] = {}
    for key, value in entries:
        section, _, name = key.partition(".")
        if section in _GIT_SECTIONS and "." not in name and key not in _GIT_DROPPED:
            sections.setdefault(section, []).append((name, value))
    lines = []
    for section in _GIT_SECTIONS:
        if section in sections:
            lines.append(f"[{section}]")
            lines += [f'\t{name} = "{_git_quote(value)}"' for name, value in sections[section]]
    name = "gitconfig-" + hashlib.sha256(str(config).encode()).hexdigest()[:16]
    target = state / name
    text = "\n".join(lines) + "\n"
    if not target.is_file() or target.read_text(encoding="utf-8") != text:
        tmp = state / f".{name}.tmp"
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(target)
    return target


def _git_config_entries(config: Path) -> list[tuple[str, str]]:
    """``(key, value)`` of every setting of the config file *config*, keys lowercased as git
    prints them (``git config --file <config> --list --null``); none when git cannot read it."""
    try:
        out = subprocess.run(
            ["git", "config", "--file", str(config), "--list", "--null"],
            capture_output=True,
            check=True,
            timeout=_PROBE_TIMEOUT_S,
        ).stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return []
    entries = []
    for item in out.split("\0"):
        if item:
            key, _, value = item.partition("\n")
            entries.append((key.lower(), value))
    return entries


def _git_quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")


@functools.lru_cache(maxsize=4)
def _probe(binary: str) -> str | None:
    """Why *binary* cannot run a sandbox on this host (``None`` when it can): the sandbox's
    namespaces and system mounts around ``true``. Cached per binary for the process."""
    path = shutil.which(binary)
    if path is None:
        return f"bubblewrap ({binary}) is not installed: {INSTALL_FIX}"
    argv = [path, *_NAMESPACES, "--ro-bind", "/usr", "/usr"]
    for name in _ROOT_LINKS:
        link = Path(name)
        if link.is_symlink():
            argv += ["--symlink", os.readlink(link), name]
        elif link.is_dir():
            argv += ["--ro-bind", name, name]
    argv += ["--proc", "/proc", "--dev", "/dev", "--", "true"]
    try:
        done = subprocess.run(argv, capture_output=True, timeout=_PROBE_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"bubblewrap ({path}) could not start a sandbox: {exc}; {INSTALL_FIX}"
    if done.returncode != 0:
        said = done.stderr.decode("utf-8", errors="replace").strip()[-_STDERR_TAIL_CHARS:]
        return (
            f"bubblewrap ({path}) could not start a sandbox (exit {done.returncode}"
            f"{': ' + said if said else ''}); {INSTALL_FIX}"
        )
    return None


@functools.lru_cache(maxsize=4)
def _probe_network(pasta: str, bwrap: str) -> str | None:
    """Why *pasta* cannot give a sandbox of *bwrap* its own network (``None`` when it can):
    the isolated network around the sandbox's namespaces and ``true``. Cached per binaries."""
    path = shutil.which(pasta)
    if path is None:
        return f"passt's pasta ({pasta}) is not installed: {NETWORK_FIX}"
    argv = [path, *_PASTA_ARGS, "--", bwrap, *_NAMESPACES, *_user_namespace()]
    argv += ["--ro-bind", "/usr", "/usr"]
    for name in _ROOT_LINKS:
        link = Path(name)
        if link.is_symlink():
            argv += ["--symlink", os.readlink(link), name]
        elif link.is_dir():
            argv += ["--ro-bind", name, name]
    argv += ["--proc", "/proc", "--dev", "/dev", "--", "true"]
    try:
        done = subprocess.run(argv, capture_output=True, timeout=_PROBE_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"pasta ({path}) could not give the sandbox its own network: {exc}; {NETWORK_FIX}"
    if done.returncode != 0:
        said = done.stderr.decode("utf-8", errors="replace").strip()[-_STDERR_TAIL_CHARS:]
        return (
            f"pasta ({path}) could not give the sandbox its own network (exit "
            f"{done.returncode}{': ' + said if said else ''}); {NETWORK_FIX}"
        )
    return None


def check_available(network: SandboxNetwork = "isolated") -> str | None:
    """Why this host cannot run the worker sandbox with *network*, or ``None`` when it can
    (cached)."""
    problem = _probe(bwrap_bin())
    if problem is None and network == "isolated":
        problem = _probe_network(pasta_bin(), shutil.which(bwrap_bin()) or bwrap_bin())
    return problem
