"""The worker sandbox: bubblewrap with the system read-only, the command's folder, a private home
and nothing else of the host.

Every opencode dispatch runs in it, and so do the setup and test commands of a task whose agents
include an opencode one (:func:`task_sandbox`): code an opencode worker wrote runs there, never
on the host. What it shows:

- the system folders, read-only: ``/usr`` (and ``/bin``, ``/sbin``, ``/lib*`` as the host has
  them: a symlink stays a symlink), ``/etc``, ``/opt``, ``/nix`` and ``/sys``, and the DNS
  resolver's folder under ``/run`` when ``/etc/resolv.conf`` points there;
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
``/tmp``; when its first process ends, the kernel ends every process in it. The network is the
host's: the model API is called from inside. The environment is built, not inherited
(:func:`sandbox_env`), so no key of the daemon's reaches it; a secret is passed in the
environment, never on the command line, which other processes can read.

Not covered: the network (a worker can reach any host, and its own provider sees what it reads),
and the attached repository's own git hooks, which still run on the host when Conclave commits.
Linux only; ``CONCLAVE_BWRAP_BIN`` picks the binary.
"""

from __future__ import annotations

import functools
import hashlib
import os
import shutil
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..config import OPENCODE_PREFIX, ConclaveConfig

# The bubblewrap binary to use instead of `bwrap` on PATH (read at each call).
BWRAP_BIN_ENV = "CONCLAVE_BWRAP_BIN"
# The PATH of the sandbox's commands, after each tool folder's bin.
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# The fix every report of a sandbox that cannot start names.
INSTALL_FIX = "install bubblewrap (bwrap) and allow unprivileged user namespaces"

_NAMESPACES = (
    "--unshare-pid",
    "--unshare-ipc",
    "--unshare-uts",
    "--unshare-cgroup-try",
    "--die-with-parent",
)
# Root symlinks or folders that hold the system's binaries and libraries, as the host has them.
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


@dataclass(frozen=True)
class SandboxSpec:
    """Where one project's sandbox keeps its files (``$CONCLAVE_HOME/projects/<id>/sandbox``) and
    the tool folders it shows (``execution.sandbox_tool_paths``)."""

    root: Path
    tool_paths: tuple[str, ...] = ()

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


def task_sandbox(config: ConclaveConfig, home: Path, project_id: str) -> SandboxSpec | None:
    """The sandbox a task's setup and test commands run in: the project's, when *config*
    dispatches any opencode model (that worker's code runs in them), else ``None``."""
    if any(model.startswith(OPENCODE_PREFIX) for model in configured_models(config)):
        return project_sandbox(config, home, project_id)
    return None


def bwrap_bin() -> str:
    return os.environ.get(BWRAP_BIN_ENV) or "bwrap"


def tool_folders(spec: SandboxSpec) -> list[Path]:
    """The tool folders of *spec* that exist, ``~`` expanded, in order."""
    found: list[Path] = []
    for raw in spec.tool_paths:
        path = Path(os.path.expanduser(raw))
        if path.is_absolute() and path.is_dir() and path not in found:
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
) -> list[str]:
    """The bubblewrap command line that runs *argv* in *cwd* inside *spec*'s sandbox.

    *cwd* is writable when *writable*; *read_only* adds folders shown read-only (the engine's
    binary). Creates the sandbox's home and state folders and the copy of the repository's git
    config (blocking: async callers run it in a thread). Raises :class:`SandboxError` when *cwd*
    does not exist.
    """
    # First: the engine's version check runs in the state folder of a sandbox never used yet.
    spec.home.mkdir(parents=True, exist_ok=True, mode=0o700)
    spec.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder = Path(os.path.abspath(cwd))
    if not folder.is_dir():
        raise SandboxError(f"the sandbox's working folder {folder} does not exist")
    args = [bwrap_bin(), *_NAMESPACES, "--ro-bind", "/usr", "/usr"]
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
    args += ["--dir", "/run", *_resolver_mounts()]
    args += ["--bind", str(spec.home), str(Path.home())]
    for tool in tool_folders(spec):
        args += ["--ro-bind", str(tool.resolve()), str(tool)]
    for extra in read_only:
        real = Path(extra).resolve()
        args += ["--ro-bind", str(real), str(real)]
    args += ["--bind" if writable else "--ro-bind", str(folder), str(folder)]
    args += _git_mounts(folder, spec.state)
    args += ["--chdir", str(folder), "--", *argv]
    return args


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


def check_available() -> str | None:
    """Why this host cannot run the worker sandbox, or ``None`` when it can (cached)."""
    return _probe(bwrap_bin())
