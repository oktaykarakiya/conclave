"""Named flows: several workflow graphs per project, one of them its default.

A project always has its **main** flow, the workflow of its config (``config.workflow``, with
its versions, proposals and templates). Named flows are further graphs of the same project
(``project_flows``) and share its agents. The project names its default flow
(``Project.default_flow``; ``None``: main) and a task names the flow it runs (``Task.flow``;
``None``: its project's default when it runs). A task on a flow runs with that flow's graph as
its config's workflow (:func:`with_flow`); nothing else of the config changes.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from .config import ConclaveConfig, WorkflowGraph, resolve_project_config
from .db import Database, Project, ProjectFlow
from .db import repositories as repo
from .engine.graph_executor import resolve_workflow

MAIN_FLOW = "main"
MAX_FLOWS = 30
_NAME = r"^[a-z0-9][a-z0-9_-]{0,47}$"

FlowName = Annotated[str, StringConstraints(strip_whitespace=True, pattern=_NAME)]


class FlowError(ValueError):
    """A flow request that cannot be honoured; ``status`` is its HTTP status."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


class FlowInput(BaseModel):
    """A named flow's settings: its graph, or the flow to copy it from (``main`` or a named
    one) when it is created."""

    model_config = ConfigDict(extra="forbid")

    description: str = Field(default="", max_length=300)
    graph: dict[str, Any] | None = None
    copy_from: FlowName | None = None


class FlowCreate(FlowInput):
    name: FlowName


def flow_name_of(project: Project, task_flow: str | None) -> str:
    """The flow a task with *task_flow* runs in *project*: its own, else the project's
    default, else main."""
    return task_flow or project.default_flow or MAIN_FLOW


async def flow_graph(
    db: Database, project: Project, name: str, config: ConclaveConfig | None = None
) -> WorkflowGraph:
    """The graph of *project*'s flow *name* (main: the config's workflow, derived from the
    agents policy when it sets none). :class:`FlowError` (404) for an unknown flow."""
    if name == MAIN_FLOW:
        return resolve_workflow(config or await resolve_project_config(db, project))
    flow = await repo.get_flow(db, project.id, name)
    if flow is None:
        raise FlowError(f"project {project.name!r} has no flow named {name!r}", status=404)
    return WorkflowGraph.model_validate(flow.graph)


async def with_flow(
    db: Database, project: Project, config: ConclaveConfig, task_flow: str | None
) -> ConclaveConfig:
    """*config* with the graph of the flow a task with *task_flow* runs as its workflow
    (unchanged for main). :class:`FlowError` when that flow no longer exists."""
    name = flow_name_of(project, task_flow)
    if name == MAIN_FLOW:
        return config
    return config.model_copy(update={"workflow": await flow_graph(db, project, name, config)})


def check_graph(config: ConclaveConfig, graph: dict[str, Any]) -> dict[str, Any]:
    """*graph* as the config would store it, validated as the project's workflow would be
    (nodes, edges, models); :class:`FlowError` naming what is wrong."""
    try:
        checked = ConclaveConfig.model_validate(
            {**config.model_dump(mode="json"), "workflow": graph}
        )
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'][1:]) or 'graph'}: {err['msg']}"
            for err in exc.errors()
            if err["loc"] and err["loc"][0] == "workflow"
        )
        raise FlowError(f"the flow's graph is not valid: {problems or exc}") from exc
    assert checked.workflow is not None
    return checked.workflow.model_dump(mode="json")


async def create_flow(db: Database, project: Project, body: FlowCreate) -> ProjectFlow:
    """Add the named flow *body* to *project*: its graph, or a copy of ``copy_from``'s (main
    by default)."""
    if body.name == MAIN_FLOW:
        raise FlowError("main is the project's own workflow: choose another name", status=409)
    if await repo.get_flow(db, project.id, body.name) is not None:
        raise FlowError(f"a flow named {body.name!r} exists", status=409)
    if len(await repo.list_flows(db, project.id)) >= MAX_FLOWS:
        raise FlowError(f"a project holds at most {MAX_FLOWS} flows", status=409)
    config = await resolve_project_config(db, project)
    if body.graph is not None:
        graph = check_graph(config, body.graph)
    else:
        source = await flow_graph(db, project, body.copy_from or MAIN_FLOW, config)
        graph = source.model_dump(mode="json")
    return await repo.save_flow(
        db, project.id, body.name, description=body.description, graph=graph
    )


async def update_flow(
    db: Database, project: Project, name: str, body: FlowInput
) -> ProjectFlow:
    """Replace the named flow's description and, when given, its graph."""
    flow = await repo.get_flow(db, project.id, name)
    if flow is None:
        raise FlowError(f"project {project.name!r} has no flow named {name!r}", status=404)
    if body.copy_from is not None:
        raise FlowError("copy_from is for a new flow; send its graph instead")
    graph = flow.graph
    if body.graph is not None:
        graph = check_graph(await resolve_project_config(db, project), body.graph)
    return await repo.save_flow(db, project.id, name, description=body.description, graph=graph)


async def remove_flow(db: Database, project: Project, name: str) -> None:
    """Delete the named flow: never main, the default, or one an unfinished task runs."""
    if name == MAIN_FLOW:
        raise FlowError("main is the project's own workflow and cannot be deleted", status=409)
    if await repo.get_flow(db, project.id, name) is None:
        raise FlowError(f"project {project.name!r} has no flow named {name!r}", status=404)
    if project.default_flow == name:
        raise FlowError(
            f"{name!r} is the project's default flow: make another flow the default first",
            status=409,
        )
    waiting = await repo.unfinished_tasks_on_flow(db, project.id, name)
    if waiting:
        raise FlowError(
            f"{waiting} unfinished task(s) run the flow {name!r}: let them end or cancel them "
            "first",
            status=409,
        )
    await repo.delete_flow(db, project.id, name)


async def make_default(db: Database, project: Project, name: str) -> None:
    """Make *name* (``main`` or a named flow) the project's default flow."""
    if name != MAIN_FLOW and await repo.get_flow(db, project.id, name) is None:
        raise FlowError(f"project {project.name!r} has no flow named {name!r}", status=404)
    await repo.set_default_flow(db, project.id, None if name == MAIN_FLOW else name)


async def task_flow(db: Database, project: Project, requested: str | None) -> str | None:
    """The flow a new task records: *requested* when it names one (``main`` included), else
    ``None`` (the project's default when it runs). :class:`FlowError` for an unknown flow."""
    if requested is None or not requested.strip():
        return None
    name = requested.strip()
    if name != MAIN_FLOW and await repo.get_flow(db, project.id, name) is None:
        raise FlowError(f"project {project.name!r} has no flow named {name!r}", status=404)
    return name


async def flows_summary(db: Database, project: Project) -> dict[str, Any]:
    """The project's flows for a list: main first, then the named ones, each with its node
    count; ``default`` names the default flow."""
    config = await resolve_project_config(db, project)
    main = resolve_workflow(config)
    flows: list[dict[str, Any]] = [
        {"name": MAIN_FLOW, "description": "The project's own workflow.", "nodes": len(main.nodes)}
    ]
    for flow in await repo.list_flows(db, project.id):
        nodes = flow.graph.get("nodes") if isinstance(flow.graph, dict) else None
        flows.append(
            {
                "name": flow.name,
                "description": flow.description,
                "nodes": len(nodes) if isinstance(nodes, list) else 0,
                "updated_at": flow.updated_at,
            }
        )
    return {"default": project.default_flow or MAIN_FLOW, "flows": flows}
