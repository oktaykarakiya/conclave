"""REST routes of a project's named flows (Agent Studio → Flow).

``main`` is the project's own workflow and is edited as before (the config's ``workflow``, the
workflow routes); these routes list it beside the named flows, read any flow's graph, and add,
change, delete and choose the default among the named ones.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from ..db import Project, ProjectFlow
from ..db import repositories as repo
from ..events import EventType
from ..flows import (
    MAIN_FLOW,
    FlowCreate,
    FlowError,
    FlowInput,
    FlowName,
    create_flow,
    flow_graph,
    flows_summary,
    make_default,
    remove_flow,
    update_flow,
)
from ..runtime import Daemon
from .deps import get_daemon

router = APIRouter(prefix="/api/projects/{project_id}", tags=["flows"])


class DefaultFlowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: FlowName


async def _project(daemon: Daemon, project_id: str) -> Project:
    project = await repo.get_project(daemon.db, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    return project


def _refused(exc: FlowError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


async def _changed(daemon: Daemon, project: Project, message: str) -> None:
    await daemon.bus.emit(
        type=EventType.log,
        project_id=project.id,
        payload={"stage": "flows", "message": message},
    )
    await daemon.sync_conclave_dir(project.id, message)


@router.get("/flows")
async def list_flows(project_id: str, daemon: Daemon = Depends(get_daemon)) -> dict[str, Any]:
    """The project's flows: main first, then the named ones; ``default`` names the default."""
    return await flows_summary(daemon.db, await _project(daemon, project_id))


@router.get("/flows/{name}")
async def get_flow(
    project_id: str, name: str, daemon: Daemon = Depends(get_daemon)
) -> dict[str, Any]:
    project = await _project(daemon, project_id)
    try:
        graph = await flow_graph(daemon.db, project, name)
    except FlowError as exc:
        raise _refused(exc) from exc
    flow = None if name == MAIN_FLOW else await repo.get_flow(daemon.db, project.id, name)
    return {
        "name": name,
        "description": flow.description if flow else "The project's own workflow.",
        "default": (project.default_flow or MAIN_FLOW) == name,
        "graph": graph.model_dump(mode="json"),
    }


@router.post("/flows", status_code=201)
async def add_flow(
    project_id: str, body: FlowCreate, daemon: Daemon = Depends(get_daemon)
) -> ProjectFlow:
    project = await _project(daemon, project_id)
    try:
        flow = await create_flow(daemon.db, project, body)
    except FlowError as exc:
        raise _refused(exc) from exc
    await _changed(daemon, project, f"flow {flow.name} added")
    return flow


@router.put("/flows/{name}")
async def change_flow(
    project_id: str, name: str, body: FlowInput, daemon: Daemon = Depends(get_daemon)
) -> ProjectFlow:
    project = await _project(daemon, project_id)
    if name == MAIN_FLOW:
        raise HTTPException(
            status_code=409,
            detail="main is the project's own workflow: save it as the project's workflow",
        )
    try:
        flow = await update_flow(daemon.db, project, name, body)
    except FlowError as exc:
        raise _refused(exc) from exc
    await _changed(daemon, project, f"flow {name} saved")
    return flow


@router.delete("/flows/{name}")
async def delete_flow(
    project_id: str, name: str, daemon: Daemon = Depends(get_daemon)
) -> dict[str, str]:
    project = await _project(daemon, project_id)
    try:
        await remove_flow(daemon.db, project, name)
    except FlowError as exc:
        raise _refused(exc) from exc
    await _changed(daemon, project, f"flow {name} deleted")
    return {"deleted": name}


@router.put("/default-flow")
async def set_default_flow(
    project_id: str, body: DefaultFlowInput, daemon: Daemon = Depends(get_daemon)
) -> dict[str, str]:
    project = await _project(daemon, project_id)
    try:
        await make_default(daemon.db, project, body.name)
    except FlowError as exc:
        raise _refused(exc) from exc
    await _changed(daemon, project, f"flow {body.name} is the default")
    return {"default": body.name}
