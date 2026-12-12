"""The repository's ``.conclave/`` folder: the durable copy of a project's knowledge, named
flows, project agents and settings, so that a reinstalled Conclave restores them.

Conclave's database is the source; the folder is its copy. :func:`sync_project` writes the
export (:func:`export_files`) as one commit on the project's target branch, built with git's
plumbing on top of the branch's tip (nothing in any checkout is touched to build it) and landed
under the target's merge lock: fast-forwarded in the checkout that has the branch, else a guarded
``update-ref``. It commits only when the export changed since the last sync
(``projects.conclave_dir_hash``), so an edit made to the folder in the repository stands until the
project's settings change again. Never secrets (they live in the ``secrets`` table, never in a
project's settings) and never run history. :func:`import_project` restores a project from the
folder at its target branch.
"""

from __future__ import annotations

import hashlib
import json
import logging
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
each change itself. A reinstalled Conclave restores the project from it (Settings → Restore
from .conclave/). It never holds secrets or run history.
"""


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
    settings = {"default_flow": project.default_flow, "config": project.config}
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


def export_hash(files: dict[str, str]) -> str:
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.encode() + b"\0" + files[path].encode() + b"\0")
    return digest.hexdigest()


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
        listed = await _git(repo_path, "ls-files", "--", FOLDER, env=env)
        stale = [p for p in listed.splitlines() if p and p not in files]
        if stale:
            await _git(repo_path, "update-index", "--force-remove", "--", *stale, env=env)
        paths = sorted(files)
        blobs = []
        for i, path in enumerate(paths):
            blob = Path(tmp) / f"blob-{i}"
            blob.write_text(files[path], encoding="utf-8")
            blobs.append(str(blob))
        shas = (await _git(repo_path, "hash-object", "-w", "--", *blobs)).split()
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
    db: Database, orchestrator: Orchestrator, project: Project, message: str = "update"
) -> SyncResult:
    """Commit *project*'s export to ``.conclave/`` on its target branch when it changed since
    the last sync. Never raises for a git failure (``error``, retried at the next change)."""
    from .engine.orchestrator import _checked_out_at, _resolve_target_branch

    config = await resolve_project_config(db, project)
    if not config.execution.sync_conclave_dir:
        return SyncResult("off")
    files = await export_files(db, project)
    digest = export_hash(files)
    stored = await db.fetchval("SELECT conclave_dir_hash FROM projects WHERE id = ?", (project.id,))
    if stored == digest:
        return SyncResult("unchanged")
    repo_path = Path(project.path)
    target = _resolve_target_branch(project, config)
    try:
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
    await db.execute(
        "UPDATE projects SET conclave_dir_hash = ? WHERE id = ?", (digest, project.id)
    )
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


async def read_folder(repo_path: Path, target: str) -> dict[str, str]:
    """``.conclave/``'s files at *target*'s tip, path → text (empty when it has none)."""
    code, listed = await run_git(
        repo_path, "ls-tree", "-r", "--name-only", f"refs/heads/{target}", "--", FOLDER
    )
    if code != 0:
        return {}
    files: dict[str, str] = {}
    for path in listed.split():
        code, text = await run_git(repo_path, "show", f"refs/heads/{target}:{path}")
        if code == 0:
            files[path] = text
    return files


async def import_project(db: Database, project: Project) -> ImportReport:
    """Restore *project*'s knowledge, named flows, project agents and settings from the
    ``.conclave/`` folder of its target branch. What does not validate is skipped (named in
    the report), the rest is stored; nothing is deleted."""
    from .engine.orchestrator import _resolve_target_branch
    from .flows import FlowError, check_graph
    from .knowledge import KnowledgeCreate

    config = await resolve_project_config(db, project)
    files = await read_folder(Path(project.path), _resolve_target_branch(project, config))
    skipped: list[str] = []
    counts = {"knowledge": 0, "flows": 0, "agents": 0}
    settings_done = False
    raw = files.get(f"{FOLDER}/settings.json")
    if raw is not None:
        try:
            settings = json.loads(raw)
            delta = settings.get("config") if isinstance(settings, dict) else None
            if isinstance(delta, dict):
                await save_project_config(db, project, delta)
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
                graph = check_graph(config, data["graph"])
                await repo.save_flow(
                    db, project.id, stem, description=str(data.get("description", ""))[:300],
                    graph=graph,
                )
                counts["flows"] += 1
            elif folder == "agents" and filename.endswith(".md"):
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
    # What was just read is in step: no commit until the project changes again.
    refreshed = await repo.get_project(db, project.id)
    if refreshed is not None:
        digest = export_hash(await export_files(db, refreshed))
        await db.execute(
            "UPDATE projects SET conclave_dir_hash = ? WHERE id = ?", (digest, project.id)
        )
    return ImportReport(
        knowledge=counts["knowledge"], flows=counts["flows"], agents=counts["agents"],
        settings=settings_done, skipped=tuple(skipped),
    )
