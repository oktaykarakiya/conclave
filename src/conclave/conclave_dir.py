"""The repository's ``.conclave/`` folder: the durable copy of a project's knowledge, named
flows, project agents and settings, so that a reinstalled Conclave restores them.

Conclave's database is the source; the folder is its copy. :func:`sync_project` writes the
export (:func:`export_files`) as one commit on the project's target branch, built with git's
plumbing on top of the branch's tip (nothing in any checkout is touched to build it) and landed
under the target's merge lock: fast-forwarded in the checkout that has the branch, else a guarded
``update-ref``. It commits whenever the branch's folder differs from the export (compared by git's
tree id, computed here), so an edit made to the folder in the repository is replaced at the next
sync. A folder the project has never synced or restored (``projects.conclave_dir_hash`` NULL:
attached to a repository that already has one) is never replaced by an automatic sync, only on
the operator's word (``replace``), so it can be restored first.

The folder is the repository's: anyone who commits there, a task's agent too, can change it. So it
holds, and a restore takes from it, only the settings of how the team works
(:func:`shared_settings`): never what widens what an agent can reach, run or send (commands,
sandbox, isolation, grants, engine profiles), what lands work with less review (auto-merge, the
gate's rules), the target branch, notifications (a webhook URL is often a secret), protected
paths, nor local paths. Never secrets (they live in the ``secrets`` table) and never run history.
:func:`import_project` restores a project from the folder at its target branch.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import resolve_project_config, save_project_config
from .db import Database, Project
from .db import repositories as repo
from .engine.gitio import run_git
from .home import conclave_home

if TYPE_CHECKING:
    from .engine.orchestrator import Orchestrator

logger = logging.getLogger("conclave.conclave_dir")

FOLDER = ".conclave"
_AUTHOR = {
    "GIT_AUTHOR_NAME": "Conclave",
    "GIT_AUTHOR_EMAIL": "conclave@localhost",
    "GIT_COMMITTER_NAME": "Conclave",
    "GIT_COMMITTER_EMAIL": "conclave@localhost",
}
_README = """# .conclave/

Conclave keeps this folder in step with the project's settings: its knowledge (`knowledge/`),
named flows (`flows/`), project agents (`agents/`) and settings (`settings.json`). It commits
each change itself, and replaces an edit made here: change them in Conclave. A reinstalled
Conclave restores the project from it (Settings → Restore from .conclave/).

It never holds secrets, run history, commands, sandbox or isolation settings, grants, auto-merge
or the gate's rules, the target branch or notifications: set those in Conclave after a restore.
"""

# The settings the folder holds and a restore takes back, and those it never does (see the module
# docstring). Every field of the config is in one list or the other (a test checks), so a new
# field is a choice.
SHARED_SECTIONS = frozenset(
    {"experimental", "context", "planning", "agents", "bug_fixer", "ui", "workflow"}
)
PRIVATE_SECTIONS = frozenset({"notifications", "protected", "system"})
SHARED_EXECUTION = frozenset({
    "branch_prefix", "wall_clock_budget_minutes", "quota_retry_minutes", "review_rounds_max",
    "parallel_reviewers", "max_parallel_tasks", "stop_on_failure", "setup_timeout_seconds",
    "retention_events_max",
})
PRIVATE_EXECUTION = frozenset({
    "target_branch", "auto_merge", "worker_isolation", "sandbox_claude_code", "sync_conclave_dir",
    "sandbox_tool_paths", "sandbox_network", "setup_command", "baseline_test_command",
    "require_full_green", "allow_no_test_command", "test_integrity",
})
SHARED_AGENT = frozenset(
    {"model", "effort", "skills", "compact_before_start", "timeout_minutes", "max_retries"}
)
PRIVATE_AGENT = frozenset({"engine_profile", "grants"})
_AGENT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _split(value: dict[str, Any], shared: frozenset[str], prefix: str) -> tuple[
    dict[str, Any], list[str]
]:
    kept = {k: v for k, v in value.items() if k in shared}
    return kept, [f"{prefix}.{k}" for k in value if k not in shared]


def shared_settings(delta: Any) -> tuple[dict[str, Any], list[str]]:
    """The part of a settings *delta* the folder holds and a restore takes, and the dotted keys
    left out."""
    if not isinstance(delta, dict):
        return {}, [] if delta is None else ["config"]
    kept: dict[str, Any] = {}
    left: list[str] = []
    for section, value in delta.items():
        part: dict[str, Any] | None = None
        if section in SHARED_SECTIONS:
            kept[section] = value
            continue
        if section == "execution" and isinstance(value, dict):
            part, out = _split(value, SHARED_EXECUTION, section)
        elif section == "agent_defaults" and isinstance(value, dict):
            part, out = _split(value, SHARED_AGENT, section)
        elif section == "agent_overrides" and isinstance(value, dict):
            part, out = {}, []
            for agent, settings in value.items():
                if not isinstance(settings, dict):
                    out.append(f"{section}.{agent}")
                    continue
                mine, theirs = _split(settings, SHARED_AGENT, f"{section}.{agent}")
                out += theirs
                if mine:
                    part[agent] = mine
        else:
            out = [section]
        left += out
        if part:
            kept[section] = part
    return kept, left


@dataclass(frozen=True)
class SyncResult:
    status: str  # off | unchanged | committed | error
    message: str = ""
    sha: str | None = None


def _front_matter(fields: dict[str, Any], body: str) -> str:
    head = "\n".join(f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in fields.items())
    return f"---\n{head}\n---\n\n{body.strip()}\n"


def _parse_front_matter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    fields: dict[str, Any] = {}
    for line in text[4:end].splitlines():
        key, sep, value = line.partition(":")
        if not sep:
            continue
        try:
            fields[key.strip()] = json.loads(value.strip())
        except ValueError:
            fields[key.strip()] = value.strip()
    return fields, text[end + 5 :].strip()


async def export_files(db: Database, project: Project) -> dict[str, str]:
    """What ``.conclave/`` holds for *project*, path → text (deterministic)."""
    files: dict[str, str] = {f"{FOLDER}/README.md": _README}
    settings = {"default_flow": project.default_flow, "config": shared_settings(project.config)[0]}
    files[f"{FOLDER}/settings.json"] = json.dumps(settings, indent=2, sort_keys=True) + "\n"
    for flow in await repo.list_flows(db, project.id):
        files[f"{FOLDER}/flows/{flow.name}.json"] = (
            json.dumps({"description": flow.description, "graph": flow.graph}, indent=2,
                       sort_keys=True) + "\n"
        )
    for agent in await repo.list_agents(db, project.id):
        if agent.project_id == project.id:
            files[f"{FOLDER}/agents/{agent.name}.md"] = _front_matter(
                {"role": agent.role}, agent.persona_md
            )
    for item in await repo.list_knowledge(db, project.id, "active"):
        files[f"{FOLDER}/knowledge/{item.name}.md"] = _front_matter(
            {"title": item.title, "agents": item.agents}, item.body
        )
    return files


def tree_id(files: dict[str, str], algorithm: str = "sha1") -> str:
    """The id git gives the ``.conclave`` tree holding *files* (paths under it, text files of
    mode 100644), for a repository of *algorithm* (``sha1`` or ``sha256``)."""

    def object_id(kind: bytes, data: bytes) -> bytes:
        return hashlib.new(algorithm, kind + b" %d\0" % len(data) + data).digest()

    root: dict[str, Any] = {}
    for path, text in files.items():
        *folders, name = path.removeprefix(f"{FOLDER}/").split("/")
        node = root
        for folder in folders:
            node = node.setdefault(folder, {})
        node[name] = text.encode()

    def tree(node: dict[str, Any]) -> bytes:
        entries: list[tuple[bytes, bytes]] = []
        for name, value in node.items():
            raw = name.encode()
            if isinstance(value, dict):  # git sorts a tree as if its name ended in "/"
                entries.append((raw + b"/", b"40000 " + raw + b"\0" + tree(value)))
            else:
                entries.append((raw, b"100644 " + raw + b"\0" + object_id(b"blob", value)))
        return object_id(b"tree", b"".join(entry for _, entry in sorted(entries)))

    return tree(root).hex()


async def _object_format(repo_path: Path) -> str:
    code, out = await run_git(repo_path, "rev-parse", "--show-object-format")
    return out.strip() if code == 0 and out.strip() in ("sha1", "sha256") else "sha1"


async def folder_tree(repo_path: Path, target: str) -> str | None:
    """The id of ``.conclave``'s tree at *target*'s tip (``None`` when the branch has none)."""
    code, out = await run_git(
        repo_path, "rev-parse", "--verify", "--quiet", f"refs/heads/{target}:{FOLDER}"
    )
    return out.strip() if code == 0 and out.strip() else None


async def _stored(db: Database, project_id: str) -> str | None:
    value = await db.fetchval("SELECT conclave_dir_hash FROM projects WHERE id = ?", (project_id,))
    return None if value is None else str(value)


async def _remember(db: Database, project_id: str, tree: str) -> None:
    await db.execute("UPDATE projects SET conclave_dir_hash = ? WHERE id = ?", (tree, project_id))


async def folder_state(db: Database, project: Project) -> dict[str, bool]:
    """Whether *project* keeps ``.conclave/`` (``enabled``), whether its target branch's folder
    is its export (``in_step``), and whether that branch holds a folder this project has never
    synced or restored (``foreign``: an automatic sync leaves it until it is restored or
    replaced)."""
    from .engine.orchestrator import _resolve_target_branch

    config = await resolve_project_config(db, project)
    repo_path = Path(project.path)
    want = tree_id(await export_files(db, project), await _object_format(repo_path))
    have = await folder_tree(repo_path, _resolve_target_branch(project, config))
    return {
        "enabled": config.execution.sync_conclave_dir,
        "in_step": have == want,
        "foreign": have is not None and have != want and await _stored(db, project.id) is None,
    }


async def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    code, out = await run_git(cwd, *args, env=env)
    if code != 0:
        raise RuntimeError(f"git {args[0]} failed: {out.strip()[-300:]}")
    return out.strip()


async def _commit_on(
    repo_path: Path, tip: str, files: dict[str, str], message: str
) -> tuple[str | None, list[str]]:
    """A commit on top of *tip* whose ``.conclave/`` is *files* (``None`` when the tip already
    holds exactly that), and the paths it changes."""
    scratch = conclave_home() / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index"), **_AUTHOR}
        await _git(repo_path, "read-tree", tip, env=env)
        listed = await _git(repo_path, "ls-files", "-z", "--", FOLDER, env=env)
        stale = [p for p in listed.split("\0") if p and p not in files]
        if stale:
            await _git(repo_path, "update-index", "--force-remove", "--", *stale, env=env)
        paths = sorted(files)
        blobs = []
        for i, path in enumerate(paths):
            blob = Path(tmp) / f"blob-{i}"
            blob.write_bytes(files[path].encode())
            blobs.append(str(blob))
        shas = (await _git(repo_path, "hash-object", "-w", "--no-filters", "--", *blobs)).split()
        cache: list[str] = []
        for sha, path in zip(shas, paths, strict=True):
            cache += ["--cacheinfo", f"100644,{sha},{path}"]
        await _git(repo_path, "update-index", "--add", *cache, env=env)
        tree = await _git(repo_path, "write-tree", env=env)
        changed = (
            await _git(repo_path, "diff-tree", "-r", "--name-only", f"{tip}^{{tree}}", tree)
        ).splitlines()
        if not changed:
            return None, []
        shown = ", ".join(p.removeprefix(f"{FOLDER}/") for p in changed[:5])
        more = f" and {len(changed) - 5} more" if len(changed) > 5 else ""
        body = f"conclave: {message} ({shown}{more})"
        sha = await _git(repo_path, "commit-tree", tree, "-p", tip, "-m", body, env=env)
        return sha, changed


async def sync_project(
    db: Database,
    orchestrator: Orchestrator,
    project: Project,
    message: str = "update",
    *,
    replace: bool = False,
) -> SyncResult:
    """Commit *project*'s export to ``.conclave/`` on its target branch when the branch's folder
    differs from it. A folder the project has never synced or restored is left (``foreign``)
    unless *replace* (the operator's explicit sync). Never raises for a git failure (``error``,
    retried at the next sync)."""
    from .engine.orchestrator import _checked_out_at, _resolve_target_branch

    config = await resolve_project_config(db, project)
    if not config.execution.sync_conclave_dir:
        return SyncResult("off")
    files = await export_files(db, project)
    repo_path = Path(project.path)
    target = _resolve_target_branch(project, config)
    stored = await _stored(db, project.id)
    try:
        want = tree_id(files, await _object_format(repo_path))
        have = await folder_tree(repo_path, target)
        if have == want:
            if stored != want:
                await _remember(db, project.id, want)
            return SyncResult("unchanged")
        if have is not None and stored is None and not replace:
            return SyncResult(
                "foreign",
                f"{target} already has a .conclave/ folder: restore the project from it, or "
                "replace it",
            )
        if have is not None and have != stored and message == "update":
            message = "replace an edit made outside Conclave"
        async with orchestrator.merge_lock(target):
            tip = await _git(repo_path, "rev-parse", "--verify", f"refs/heads/{target}^{{commit}}")
            sha, _ = await _commit_on(repo_path, tip, files, message)
            if sha is not None:
                checkout = await _checked_out_at(repo_path, target)
                if checkout is not None:
                    await _git(checkout, "merge", "--ff-only", "--quiet", sha)
                else:
                    await _git(repo_path, "update-ref", f"refs/heads/{target}", sha, tip)
    except (RuntimeError, OSError) as exc:
        logger.warning("project %s: .conclave/ sync failed: %s", project.id, exc)
        return SyncResult("error", str(exc))
    await _remember(db, project.id, want)
    if sha is None:
        return SyncResult("unchanged")
    return SyncResult("committed", f"committed .conclave/ to {target}", sha)


@dataclass(frozen=True)
class ImportReport:
    knowledge: int = 0
    flows: int = 0
    agents: int = 0
    settings: bool = False
    skipped: tuple[str, ...] = ()
    held_back: tuple[str, ...] = ()


async def read_folder(repo_path: Path, target: str) -> dict[str, str]:
    """``.conclave/``'s files at *target*'s tip, path → text (empty when it has none)."""
    code, listed = await run_git(
        repo_path, "ls-tree", "-r", "-z", "--name-only", f"refs/heads/{target}", "--", FOLDER
    )
    if code != 0:
        return {}
    files: dict[str, str] = {}
    for path in filter(None, listed.split("\0")):
        code, text = await run_git(repo_path, "show", f"refs/heads/{target}:{path}")
        if code == 0:
            files[path] = text
    return files


async def import_project(db: Database, project: Project) -> ImportReport:
    """Restore *project*'s knowledge, named flows, project agents and settings from the
    ``.conclave/`` folder of its target branch. Only the shared settings are taken
    (:func:`shared_settings`; the others are named in ``held_back``); what does not validate is
    skipped (named in the report), the rest is stored; nothing is deleted."""
    from .engine.orchestrator import _resolve_target_branch
    from .flows import FlowCreate, FlowError, check_graph
    from .knowledge import KnowledgeCreate

    config = await resolve_project_config(db, project)
    repo_path = Path(project.path)
    target = _resolve_target_branch(project, config)
    files = await read_folder(repo_path, target)
    skipped: list[str] = []
    held_back: list[str] = []
    counts = {"knowledge": 0, "flows": 0, "agents": 0}
    settings_done = False
    raw = files.get(f"{FOLDER}/settings.json")
    if raw is not None:
        try:
            settings = json.loads(raw)
            delta = settings.get("config") if isinstance(settings, dict) else None
            kept, held_back = shared_settings(delta)
            if kept:
                await save_project_config(db, project, kept)
                settings_done = True
            refreshed = await repo.get_project(db, project.id)
            if refreshed is not None:
                project = refreshed
        except (ValueError, TypeError) as exc:
            skipped.append(f"settings.json: {exc}")
    config = await resolve_project_config(db, project)
    for path, text in sorted(files.items()):
        rel = path.removeprefix(f"{FOLDER}/")
        folder, _, filename = rel.partition("/")
        stem = filename.rsplit(".", 1)[0]
        try:
            if folder == "knowledge" and filename.endswith(".md"):
                fields, body = _parse_front_matter(text)
                item = KnowledgeCreate.model_validate(
                    {"name": stem, "title": fields.get("title") or stem, "body": body,
                     "agents": fields.get("agents") or ["*"]}
                )
                await repo.save_knowledge(
                    db, project.id, item.name, title=item.title, body=item.body,
                    agents=item.agents, source="import",
                )
                counts["knowledge"] += 1
            elif folder == "flows" and filename.endswith(".json"):
                data = json.loads(text)
                flow = FlowCreate.model_validate(
                    {"name": stem, "description": str(data.get("description", ""))[:300],
                     "graph": data["graph"]}
                )
                if flow.graph is None:
                    raise ValueError("a flow needs its graph")
                graph = check_graph(config, flow.graph)
                await repo.save_flow(
                    db, project.id, flow.name, description=flow.description, graph=graph
                )
                counts["flows"] += 1
            elif folder == "agents" and filename.endswith(".md"):
                if not _AGENT_NAME.match(stem):
                    raise ValueError("an agent's name is letters, digits, '.', '_' and '-'")
                fields, body = _parse_front_matter(text)
                await repo.upsert_agent(
                    db, name=stem, role=str(fields.get("role") or "conditional"),
                    persona_md=body, project_id=project.id,
                )
                counts["agents"] += 1
        except (ValueError, KeyError, TypeError, FlowError) as exc:
            skipped.append(f"{rel}: {str(exc)[:200]}")
    raw = files.get(f"{FOLDER}/settings.json")
    if raw is not None:
        try:
            wanted = json.loads(raw).get("default_flow")
            if wanted is None or await repo.get_flow(db, project.id, wanted) is not None:
                await repo.set_default_flow(db, project.id, wanted)
        except (ValueError, AttributeError):
            pass
    # The folder is this project's now: from here on a sync keeps it in step with the project.
    have = await folder_tree(repo_path, target)
    if have is not None:
        await _remember(db, project.id, have)
    return ImportReport(
        knowledge=counts["knowledge"], flows=counts["flows"], agents=counts["agents"],
        settings=settings_done, skipped=tuple(skipped), held_back=tuple(held_back),
    )
