"""REST routes of a project's knowledge (Agent Studio → Knowledge) and its ``.conclave/``
folder (Settings → .conclave/ folder).

Each change syncs the folder at once when the project keeps it (``execution.sync_conclave_dir``).
A proposed item (a post-mortem's lessons) reaches no agent until it is approved; rejecting one
deletes it.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from ..conclave_dir import export_files, export_hash, import_project
from ..config import resolve_project_config
from ..db import KnowledgeItem, Project
from ..db import repositories as repo
from ..knowledge import (
    KnowledgeCreate,
    KnowledgeError,
    KnowledgeInput,
    approve_item,
    create_item,
    update_item,
)
from ..runtime import Daemon
from .deps import get_daemon

router = APIRouter(prefix="/api/projects/{project_id}", tags=["knowledge"])


async def _project(daemon: Daemon, project_id: str) -> Project:
    project = await repo.get_project(daemon.db, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    return project


def _refused(exc: KnowledgeError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


@router.get("/knowledge")
async def list_knowledge(
    project_id: str, status: str | None = None, daemon: Daemon = Depends(get_daemon)
) -> list[KnowledgeItem]:
    if status not in (None, "active", "proposed"):
        raise HTTPException(status_code=422, detail="status is active or proposed")
    await _project(daemon, project_id)
    return await repo.list_knowledge(daemon.db, project_id, status)


@router.post("/knowledge", status_code=201)
async def add_knowledge(
    project_id: str, body: KnowledgeCreate, daemon: Daemon = Depends(get_daemon)
) -> KnowledgeItem:
    await _project(daemon, project_id)
    try:
        item = await create_item(daemon.db, project_id, body)
    except KnowledgeError as exc:
        raise _refused(exc) from exc
    await daemon.sync_conclave_dir(project_id, f"add knowledge {item.name}")
    return item


@router.put("/knowledge/{name}")
async def change_knowledge(
    project_id: str, name: str, body: KnowledgeInput, daemon: Daemon = Depends(get_daemon)
) -> KnowledgeItem:
    await _project(daemon, project_id)
    try:
        item = await update_item(daemon.db, project_id, name, body)
    except KnowledgeError as exc:
        raise _refused(exc) from exc
    await daemon.sync_conclave_dir(project_id, f"update knowledge {name}")
    return item


@router.post("/knowledge/{name}/approve")
async def approve_knowledge(
    project_id: str, name: str, daemon: Daemon = Depends(get_daemon)
) -> KnowledgeItem:
    await _project(daemon, project_id)
    try:
        item = await approve_item(daemon.db, project_id, name)
    except KnowledgeError as exc:
        raise _refused(exc) from exc
    await daemon.sync_conclave_dir(project_id, f"approve knowledge {name}")
    return item


@router.delete("/knowledge/{name}")
async def delete_knowledge(
    project_id: str, name: str, daemon: Daemon = Depends(get_daemon)
) -> dict[str, str]:
    await _project(daemon, project_id)
    if not await repo.delete_knowledge(daemon.db, project_id, name):
        raise HTTPException(status_code=404, detail=f"no knowledge item named {name!r}")
    await daemon.sync_conclave_dir(project_id, f"remove knowledge {name}")
    return {"deleted": name}


@router.get("/conclave-dir")
async def conclave_dir_state(
    project_id: str, daemon: Daemon = Depends(get_daemon)
) -> dict[str, Any]:
    """Whether the project keeps ``.conclave/`` and whether it is in step with its settings."""
    project = await _project(daemon, project_id)
    config = await resolve_project_config(daemon.db, project)
    stored = await daemon.db.fetchval(
        "SELECT conclave_dir_hash FROM projects WHERE id = ?", (project_id,)
    )
    digest = export_hash(await export_files(daemon.db, project))
    return {"enabled": config.execution.sync_conclave_dir, "in_step": stored == digest}


@router.post("/conclave-dir/sync")
async def sync_conclave_dir(project_id: str, daemon: Daemon = Depends(get_daemon)) -> Any:
    await _project(daemon, project_id)
    return asdict(await daemon.sync_conclave_dir(project_id, "sync"))


@router.post("/conclave-dir/import")
async def restore_conclave_dir(project_id: str, daemon: Daemon = Depends(get_daemon)) -> Any:
    """Restore knowledge, named flows, project agents and settings from ``.conclave/``."""
    project = await _project(daemon, project_id)
    return asdict(await import_project(daemon.db, project))
