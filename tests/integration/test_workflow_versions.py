"""Workflow versions and flow proposals over REST, MCP and the orchestrator.

Every change to a project's workflow records a version (source, reason, the graph after and
before it) that can be reverted and is never deleted. A flow review only proposes changes, for
the user to approve or reject, and a proposal applies only while the flow is still the one it
was computed from. Deterministic: the FakeProvider, no LLM.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fake_provider import FakeProvider
from httpx import ASGITransport

from conclave.config import (
    WorkflowGraph,
    save_project_config,
    workflow_templates,
)
from conclave.db import Database, Project, TaskState, WorkflowVersionSource
from conclave.db import repositories as repo
from conclave.engine import Orchestrator, run_git
from conclave.engine.flow_changes import describe_workflow_changes, ensure_reviewer_node
from conclave.engine.gate import GateResult
from conclave.events import EventBus
from conclave.mcp.server import handle_mcp_message
from conclave.mcp.tools import MCP_TOOLS
from conclave.runtime import Daemon
from conclave.web import create_app

REASON = "pin the reviewers we trust"


@pytest_asyncio.fixture
async def daemon(db: Database, tmp_path: Path) -> AsyncIterator[Daemon]:
    instance = Daemon(db, tmp_path / "home", FakeProvider(), workers_enabled=False)
    try:
        yield instance
    finally:
        await instance.shutdown()


@pytest_asyncio.fixture
async def client(daemon: Daemon) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(daemon, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _mcp(daemon: Daemon, name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
    """Call an MCP tool; ``(is_error, text)`` on a tool error, else ``(False, payload)``."""
    response = await handle_mcp_message(
        daemon,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response is not None
    result = response["result"]
    text = result["content"][0]["text"]
    return (True, text) if result["isError"] else (False, json.loads(text))


async def _project(db: Database, tmp_path: Path, name: str = "p") -> Project:
    """A project on the derived pipeline (no workflow of its own)."""
    return await repo.create_project(
        db, name=name, path=str(tmp_path / name), default_branch="main"
    )


def _template(template_id: str) -> dict[str, Any]:
    return workflow_templates()[template_id].model_dump(mode="json")


async def _live(client: httpx.AsyncClient, pid: str) -> dict[str, Any]:
    resp = await client.get(f"/api/projects/{pid}/workflow")
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def _versions(client: httpx.AsyncClient, pid: str, **params: Any) -> list[dict[str, Any]]:
    resp = await client.get(f"/api/projects/{pid}/workflow/versions", params=params)
    assert resp.status_code == 200, resp.text
    body: list[dict[str, Any]] = resp.json()
    return body


async def _proposals(
    client: httpx.AsyncClient, pid: str, **params: Any
) -> list[dict[str, Any]]:
    resp = await client.get(f"/api/projects/{pid}/workflow/proposals", params=params)
    assert resp.status_code == 200, resp.text
    body: list[dict[str, Any]] = resp.json()
    return body


def _with_devops_required(graph: dict[str, Any]) -> dict[str, Any]:
    """*graph* with the devops reviewer running on every task (added if it is missing)."""
    base = WorkflowGraph.model_validate(graph)
    nodes, edges = list(base.nodes), list(base.edges)
    assert ensure_reviewer_node(nodes, edges, "devops", optional=False)
    return WorkflowGraph.model_validate(
        {**graph, "nodes": [n.model_dump(mode="json") for n in nodes],
         "edges": [e.model_dump(mode="json") for e in edges]}
    ).model_dump(mode="json")


async def _store_proposal(
    db: Database, client: httpx.AsyncClient, pid: str
) -> tuple[dict[str, Any], bool]:
    """Store what a flow review of main proposes on the project's live graph (the devops
    reviewer made required) as a flow review does; ``(proposal, created)``."""
    base = (await _live(client, pid))["workflow"]
    proposed = _with_devops_required(base)
    proposal, created = await repo.add_workflow_proposal(
        db,
        project_id=pid,
        reason={
            "summary": "review every task for deployment risk",
            "changes": ["Run devops on every task"],
            "graph_changes": describe_workflow_changes(
                WorkflowGraph.model_validate(base), WorkflowGraph.model_validate(proposed)
            ),
        },
        proposed_graph=proposed,
        base_graph=base,
    )
    return proposal.model_dump(mode="json"), created


async def _propose(db: Database, client: httpx.AsyncClient, pid: str) -> dict[str, Any]:
    """A pending proposal of the main flow, computed from its live graph."""
    proposal, created = await _store_proposal(db, client, pid)
    assert created and proposal["state"] == "pending" and proposal["flow"] == "main"
    return proposal


async def _decide(
    surface: str,
    client: httpx.AsyncClient,
    daemon: Daemon,
    pid: str,
    proposal_id: str,
    decision: str,
    reason: str | None = None,
) -> tuple[bool, Any]:
    """Approve or reject over *surface*; ``(refused, payload)`` where refused is 409/isError."""
    if surface == "rest":
        resp = await client.post(
            f"/api/projects/{pid}/workflow/proposals/{proposal_id}/{decision}",
            json={"reason": reason} if reason else None,
        )
        assert resp.status_code in (200, 409), resp.text
        return resp.status_code == 409, resp.json()
    # The full result (graphs included), the payload the REST endpoint returns.
    args: dict[str, Any] = {
        "project_id": pid,
        "proposal_id": proposal_id,
        "decision": decision,
        "include_graphs": True,
    }
    if reason:
        args["reason"] = reason
    return await _mcp(daemon, "conclave_decide_workflow_proposal", args)


# --- every mutation path records a version -------------------------------------

Mutation = Callable[[httpx.AsyncClient, Daemon, str], Awaitable[None]]


def _rest(method: str, path: str, body: dict[str, Any]) -> Mutation:
    async def call(client: httpx.AsyncClient, _daemon: Daemon, pid: str) -> None:
        resp = await client.request(method, f"/api/projects/{pid}{path}", json=body)
        assert resp.status_code == 200, resp.text

    return call


def _tool(name: str, args: dict[str, Any]) -> Mutation:
    async def call(_client: httpx.AsyncClient, daemon: Daemon, pid: str) -> None:
        is_error, payload = await _mcp(daemon, name, {"project_id": pid, **args})
        assert not is_error, payload

    return call


MUTATIONS = [
    pytest.param(
        _rest("PUT", "/workflow", {"workflow": _template("fast_track"), "reason": REASON}),
        "operator",
        id="rest-put-graph",
    ),
    pytest.param(
        _rest("PUT", "/workflow", {"template_id": "tdd_loop", "reason": REASON}),
        "template",
        id="rest-put-template",
    ),
    pytest.param(
        _rest(
            "PATCH", "/config", {"config": {"workflow": _template("deep_audit")}, "reason": REASON}
        ),
        "operator",
        id="rest-patch-config",
    ),
    pytest.param(
        _tool("conclave_set_workflow", {"workflow": _template("fast_track"), "reason": REASON}),
        "operator",
        id="mcp-set-workflow",
    ),
    pytest.param(
        _tool("conclave_apply_workflow_template", {"template_id": "deep_audit", "reason": REASON}),
        "template",
        id="mcp-apply-template",
    ),
    pytest.param(
        _tool(
            "conclave_workflow_upsert_node",
            {"id": "custom-sec", "kind": "reviewer", "agent": "security", "reason": REASON},
        ),
        "operator",
        id="mcp-upsert-node",
    ),
    pytest.param(
        _tool("conclave_workflow_remove_node", {"node_id": "legal", "reason": REASON}),
        "operator",
        id="mcp-remove-node",
    ),
    pytest.param(
        _tool(
            "conclave_workflow_upsert_edge",
            {"source": "planner", "target": "tester", "condition": "always", "reason": REASON},
        ),
        "operator",
        id="mcp-upsert-edge",
    ),
    pytest.param(
        _tool(
            "conclave_workflow_remove_edge",
            {"source": "developer", "target": "legal", "reason": REASON},
        ),
        "operator",
        id="mcp-remove-edge",
    ),
    pytest.param(
        _tool(
            "conclave_patch_config",
            {"config": {"workflow": _template("fast_track")}, "reason": REASON},
        ),
        "operator",
        id="mcp-patch-config",
    ),
]


@pytest.mark.parametrize(("mutate", "source"), MUTATIONS)
async def test_every_workflow_mutation_path_records_one_version(
    db: Database,
    tmp_path: Path,
    daemon: Daemon,
    client: httpx.AsyncClient,
    mutate: Mutation,
    source: str,
) -> None:
    project = await _project(db, tmp_path)
    assert await _versions(client, project.id) == []

    await mutate(client, daemon, project.id)

    versions = await _versions(client, project.id)
    assert len(versions) == 1
    version = versions[0]
    assert (version["source"], version["reason"]) == (source, REASON)
    assert version["project_id"] == project.id and version["created_at"]
    assert version["graph_before"] is None  # it started on the derived pipeline
    live = await _live(client, project.id)
    assert live["is_custom"] is True
    assert version["graph_after"] == live["workflow"]


async def test_writes_that_leave_the_workflow_alone_record_no_version(
    db: Database, tmp_path: Path, daemon: Daemon, client: httpx.AsyncClient
) -> None:
    project = await _project(db, tmp_path)
    for _ in range(2):  # the same graph again is no change
        resp = await client.put(
            f"/api/projects/{project.id}/workflow", json={"workflow": _template("fast_track")}
        )
        assert resp.status_code == 200, resp.text
    resp = await client.patch(
        f"/api/projects/{project.id}/config",
        json={"config": {"execution": {"review_rounds_max": 7}}},
    )
    assert resp.status_code == 200, resp.text
    for name, args in (
        ("conclave_patch_config", {"review_rounds_max": 9}),
        ("conclave_set_workflow", {"workflow": _template("fast_track")}),
    ):
        is_error, payload = await _mcp(daemon, name, {"project_id": project.id, **args})
        assert not is_error, payload

    versions = await _versions(client, project.id)
    assert [(v["source"], v["reason"]) for v in versions] == [("operator", "workflow saved")]


async def test_a_store_install_and_a_global_apply_to_all_are_versioned_too(
    db: Database, tmp_path: Path, daemon: Daemon, client: httpx.AsyncClient
) -> None:
    project = await _project(db, tmp_path)
    resp = await client.post(
        "/api/store",
        json={"kind": "workflow", "name": "team-flow", "payload": _template("tdd_loop")},
    )
    assert resp.status_code == 200, resp.text
    resp = await client.post(
        f"/api/projects/{project.id}/store/install", json={"item_id": resp.json()["id"]}
    )
    assert resp.status_code == 200, resp.text
    resp = await client.patch(
        "/api/config/global",
        json={
            "config": {"workflow": _template("deep_audit")},
            "apply_to_all_projects": True,
            "reason": "one audit pipeline everywhere",
        },
    )
    assert resp.status_code == 200, resp.text

    versions = await _versions(client, project.id)
    assert [(v["source"], v["reason"]) for v in versions] == [
        ("operator", "one audit pipeline everywhere"),
        ("template", "Store workflow installed: team-flow"),
    ]
    assert versions[0]["graph_before"] == versions[1]["graph_after"]
    assert versions[0]["graph_after"] == (await _live(client, project.id))["workflow"]


async def test_a_write_that_repairs_an_invalid_stored_workflow_still_works(
    db: Database, tmp_path: Path
) -> None:
    """The workflow before a write is read from the workflow layers alone, as stored."""
    broken = {"nodes": [{"id": "x"}]}  # a node without a kind does not validate
    await db.execute(
        "INSERT INTO projects(id, name, path, default_branch, mode, config_json, created_at) "
        "VALUES ('legacy', 'legacy', '/tmp/legacy', 'main', 'task_queue', ?, '2026-01-01')",
        (json.dumps({"workflow": broken}),),
    )
    project = await repo.get_project(db, "legacy")
    assert project is not None

    resolved = await save_project_config(db, project, unset=["workflow"])

    assert resolved.workflow is None
    versions = await repo.list_workflow_versions(db, "legacy")
    assert [(v.graph_before, v.graph_after) for v in versions] == [(broken, None)]
    assert versions[0].source is WorkflowVersionSource.operator and versions[0].reason


# --- proposals: approve, reject, conflicts --------------------------------------


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_approving_a_proposal_applies_it_as_a_proposal_version(
    surface: str, db: Database, tmp_path: Path, daemon: Daemon, client: httpx.AsyncClient
) -> None:
    project = await _project(db, tmp_path)
    before = await _live(client, project.id)
    proposal = await _propose(db, client, project.id)
    assert await _live(client, project.id) == before  # proposing never touches the workflow
    assert proposal["base_graph"] == before["workflow"]
    assert proposal["proposed_graph"] != before["workflow"] and proposal["reason"]["changes"]

    refused, result = await _decide(
        surface, client, daemon, project.id, proposal["id"], "approve", REASON
    )

    assert not refused, result
    live = await _live(client, project.id)
    assert live["is_custom"] is True and live["workflow"] == proposal["proposed_graph"]
    assert result["workflow"] == live["workflow"]
    versions = await _versions(client, project.id)
    assert [(v["source"], v["reason"]) for v in versions] == [("proposal", REASON)]
    assert versions[0]["graph_after"] == proposal["proposed_graph"]
    assert versions[0]["graph_before"] is None
    (approved,) = await _proposals(client, project.id, state="approved")
    assert approved["id"] == proposal["id"]
    assert approved["version_id"] == versions[0]["id"] == result["version"]["id"]
    assert approved["decision_reason"] == REASON and approved["decided_at"]

    for decision in ("approve", "reject"):  # a decided proposal stays decided
        refused, message = await _decide(
            surface, client, daemon, project.id, proposal["id"], decision
        )
        assert refused and "already approved" in json.dumps(message)
    assert len(await _versions(client, project.id)) == 1


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_rejecting_a_proposal_records_the_reason_and_leaves_the_workflow(
    surface: str, db: Database, tmp_path: Path, daemon: Daemon, client: httpx.AsyncClient
) -> None:
    project = await _project(db, tmp_path)
    before = await _live(client, project.id)
    proposal = await _propose(db, client, project.id)

    refused, result = await _decide(
        surface, client, daemon, project.id, proposal["id"], "reject", "too many reviewers"
    )

    assert not refused, result
    assert await _live(client, project.id) == before
    assert await _versions(client, project.id) == []
    assert await _proposals(client, project.id, state="pending") == []
    (rejected,) = await _proposals(client, project.id, state="rejected")
    assert rejected["id"] == proposal["id"]
    assert rejected["decision_reason"] == "too many reviewers"
    assert rejected["version_id"] is None
    refused, _ = await _decide(surface, client, daemon, project.id, proposal["id"], "approve")
    assert refused


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_approving_after_the_workflow_changed_is_refused(
    surface: str, db: Database, tmp_path: Path, daemon: Daemon, client: httpx.AsyncClient
) -> None:
    project = await _project(db, tmp_path)
    proposal = await _propose(db, client, project.id)
    resp = await client.put(
        f"/api/projects/{project.id}/workflow", json={"template_id": "fast_track"}
    )
    assert resp.status_code == 200, resp.text
    live = await _live(client, project.id)

    refused, message = await _decide(surface, client, daemon, project.id, proposal["id"], "approve")

    assert refused and "changed since this proposal was made" in json.dumps(message)
    assert await _live(client, project.id) == live
    assert [p["id"] for p in await _proposals(client, project.id, state="pending")] == [
        proposal["id"]
    ]
    assert [v["source"] for v in await _versions(client, project.id)] == ["template"]


# --- revert -------------------------------------------------------------------


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_revert_restores_an_earlier_graph_including_the_derived_pipeline(
    surface: str, db: Database, tmp_path: Path, daemon: Daemon, client: httpx.AsyncClient
) -> None:
    project = await _project(db, tmp_path)
    pid = project.id
    for body in (
        {"workflow": _template("fast_track")},
        {"template_id": "standard"},  # back to the derived pipeline: a version holding null
        {"workflow": _template("deep_audit")},
    ):
        resp = await client.put(f"/api/projects/{pid}/workflow", json=body)
        assert resp.status_code == 200, resp.text
    deep, derived, fast = await _versions(client, pid)  # newest first
    assert derived["graph_after"] is None and fast["graph_after"] == _template("fast_track")

    async def revert(version_id: str, reason: str | None = None) -> dict[str, Any]:
        if surface == "rest":
            resp = await client.post(
                f"/api/projects/{pid}/workflow/versions/{version_id}/revert",
                json={"reason": reason} if reason else None,
            )
            assert resp.status_code == 200, resp.text
            body: dict[str, Any] = resp.json()
            return body
        args = {"project_id": pid, "version_id": version_id}
        if reason:
            args["reason"] = reason
        is_error, payload = await _mcp(daemon, "conclave_revert_workflow", args)
        assert not is_error, payload
        result: dict[str, Any] = payload
        return result

    result = await revert(derived["id"], "back to the policy")
    assert result["changed"] is True and result["is_custom"] is False
    assert (await _live(client, pid))["is_custom"] is False
    versions = await _versions(client, pid)
    assert len(versions) == 4
    assert (versions[0]["source"], versions[0]["reason"]) == ("revert", "back to the policy")
    assert versions[0]["graph_after"] is None
    assert versions[0]["graph_before"] == deep["graph_after"]

    result = await revert(fast["id"])
    assert result["changed"] is True
    assert (await _live(client, pid))["workflow"] == _template("fast_track")
    versions = await _versions(client, pid)
    assert len(versions) == 5
    assert versions[0]["reason"] == f"revert to version {fast['id']}"

    result = await revert(fast["id"])  # it is the current graph already
    assert result["changed"] is False and result["version"] is None
    assert len(await _versions(client, pid)) == 5  # history only grows


# --- listing, bounds and bad input ----------------------------------------------


async def test_lists_are_newest_first_bounded_and_filterable(
    db: Database, tmp_path: Path, daemon: Daemon, client: httpx.AsyncClient
) -> None:
    project = await _project(db, tmp_path)
    pid = project.id
    for template in ("fast_track", "tdd_loop", "deep_audit"):
        resp = await client.put(f"/api/projects/{pid}/workflow", json={"template_id": template})
        assert resp.status_code == 200, resp.text
    versions = await _versions(client, pid)
    assert [v["reason"] for v in versions] == [
        "template applied: deep_audit",
        "template applied: tdd_loop",
        "template applied: fast_track",
    ]
    assert [v["id"] for v in await _versions(client, pid, limit=2)] == [
        v["id"] for v in versions[:2]
    ]
    for bad in (0, 501):
        for path in ("versions", "proposals"):
            resp = await client.get(f"/api/projects/{pid}/workflow/{path}", params={"limit": bad})
            assert resp.status_code == 422, (path, bad)
    is_error, payload = await _mcp(
        daemon, "conclave_list_workflow_versions", {"project_id": pid, "limit": 0}
    )
    assert not is_error and [v["id"] for v in payload] == [versions[0]["id"]]
    is_error, payload = await _mcp(
        daemon, "conclave_list_workflow_versions", {"project_id": pid, "limit": 10_000}
    )
    assert not is_error and [v["id"] for v in payload] == [v["id"] for v in versions]

    other = await _project(db, tmp_path, "other")
    first = await _propose(db, client, other.id)
    refused, _ = await _decide("rest", client, daemon, other.id, first["id"], "reject")
    assert not refused
    # The rejection stands while the flow is the one it was computed from.
    again, created = await _store_proposal(db, client, other.id)
    assert (again["id"], again["state"], created) == (first["id"], "rejected", False)
    resp = await client.put(
        f"/api/projects/{other.id}/workflow", json={"template_id": "fast_track"}
    )
    assert resp.status_code == 200, resp.text
    second = await _propose(db, client, other.id)  # the flow changed, so it is proposed again
    assert second["id"] != first["id"]
    assert [p["id"] for p in await _proposals(client, other.id)] == [second["id"], first["id"]]
    assert [p["id"] for p in await _proposals(client, other.id, state="pending")] == [
        second["id"]
    ]
    assert [p["id"] for p in await _proposals(client, other.id, flow="main")] == [
        second["id"],
        first["id"],
    ]
    assert await _proposals(client, other.id, flow="nightly") == []
    resp = await client.get(
        f"/api/projects/{other.id}/workflow/proposals", params={"flow": "x" * 49}
    )
    assert resp.status_code == 422
    resp = await client.get(f"/api/projects/{other.id}/workflow/proposals", params={"state": "x"})
    assert resp.status_code == 422
    is_error, payload = await _mcp(
        daemon, "conclave_list_workflow_proposals", {"project_id": other.id, "state": "rejected"}
    )
    assert not is_error and [p["id"] for p in payload] == [first["id"]]
    for flow, expected in (("main", [second["id"], first["id"]]), ("nightly", [])):
        is_error, payload = await _mcp(
            daemon, "conclave_list_workflow_proposals", {"project_id": other.id, "flow": flow}
        )
        assert not is_error and [p["id"] for p in payload] == expected
    is_error, message = await _mcp(
        daemon, "conclave_list_workflow_proposals", {"project_id": other.id, "state": "x"}
    )
    assert is_error and "invalid state" in message


async def test_bad_ids_and_bad_input_are_4xx_or_tool_errors(
    db: Database, tmp_path: Path, daemon: Daemon, client: httpx.AsyncClient
) -> None:
    project = await _project(db, tmp_path, "mine")
    other = await _project(db, tmp_path, "other")
    pid = project.id
    resp = await client.put(
        f"/api/projects/{other.id}/workflow", json={"template_id": "fast_track"}
    )
    assert resp.status_code == 200, resp.text
    (foreign_version,) = await _versions(client, other.id)
    foreign_proposal = await _propose(db, client, other.id)
    too_long = "x" * 2001

    for method, url in (
        ("GET", "/api/projects/nope/workflow/versions"),
        ("GET", "/api/projects/nope/workflow/proposals"),
        ("POST", f"/api/projects/nope/workflow/versions/{foreign_version['id']}/revert"),
        ("POST", f"/api/projects/nope/workflow/proposals/{foreign_proposal['id']}/approve"),
        ("POST", f"/api/projects/nope/workflow/proposals/{foreign_proposal['id']}/reject"),
        ("GET", "/api/projects/nope/flow-reviews"),
    ):
        assert (await client.request(method, url)).status_code == 404, url
    for version_id in ("nope", foreign_version["id"]):
        resp = await client.post(f"/api/projects/{pid}/workflow/versions/{version_id}/revert")
        assert resp.status_code == 404
    for proposal_id in ("nope", foreign_proposal["id"]):
        for decision in ("approve", "reject"):
            resp = await client.post(
                f"/api/projects/{pid}/workflow/proposals/{proposal_id}/{decision}"
            )
            assert resp.status_code == 404
    # The removed evolve endpoint is gone.
    resp = await client.post(f"/api/projects/{pid}/workflow/evolve", json={})
    assert resp.status_code in (404, 405)
    for params in ({"flow": "x" * 49}, {"proposal_id": "x" * 65}, {"limit": 0}):
        resp = await client.get(f"/api/projects/{pid}/flow-reviews", params=params)
        assert resp.status_code == 422, params
    for method, url, body in (
        ("PUT", f"/api/projects/{pid}/workflow", {"template_id": "fast_track", "reason": too_long}),
        ("PATCH", f"/api/projects/{pid}/config", {"config": {}, "reason": too_long}),
        (
            "POST",
            f"/api/projects/{other.id}/workflow/proposals/{foreign_proposal['id']}/reject",
            {"reason": too_long},
        ),
        (
            "POST",
            f"/api/projects/{other.id}/workflow/versions/{foreign_version['id']}/revert",
            {"reason": too_long},
        ),
    ):
        resp = await client.request(method, url, json=body)
        assert resp.status_code == 422, url

    for name, args in (
        ("conclave_list_workflow_versions", {"project_id": "nope"}),
        ("conclave_list_workflow_proposals", {"project_id": "nope"}),
        ("conclave_revert_workflow", {"project_id": pid}),
        ("conclave_revert_workflow", {"project_id": pid, "version_id": "nope"}),
        ("conclave_revert_workflow", {"project_id": pid, "version_id": foreign_version["id"]}),
        (
            "conclave_decide_workflow_proposal",
            {"project_id": pid, "proposal_id": "nope", "decision": "approve"},
        ),
        (
            "conclave_decide_workflow_proposal",
            {"project_id": pid, "proposal_id": foreign_proposal["id"], "decision": "reject"},
        ),
        (
            "conclave_decide_workflow_proposal",
            {"project_id": other.id, "proposal_id": foreign_proposal["id"], "decision": "maybe"},
        ),
        ("conclave_list_flow_reviews", {"project_id": "nope"}),
        ("conclave_evolve_workflow", {"project_id": pid}),  # removed: an unknown tool
        (
            "conclave_set_workflow",
            {"project_id": pid, "workflow": _template("fast_track"), "reason": too_long},
        ),
        (
            "conclave_decide_workflow_proposal",
            {
                "project_id": other.id,
                "proposal_id": foreign_proposal["id"],
                "decision": "reject",
                "reason": too_long,
            },
        ),
    ):
        is_error, message = await _mcp(daemon, name, args)
        assert is_error, (name, args)
        assert message.startswith("Error:"), message  # a handled tool error, not a crash

    assert await _versions(client, pid) == []  # no refused call changed anything
    assert [p["state"] for p in await _proposals(client, other.id)] == ["pending"]
    assert len(await _versions(client, other.id)) == 1


# --- the flow review after a task, end to end ----------------------------------


async def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    await run_git(path, "init", "-b", "main")
    await run_git(path, "config", "user.email", "test@example.com")
    await run_git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("# test repo\n", encoding="utf-8")
    await run_git(path, "add", "-A")
    await run_git(path, "commit", "-m", "initial commit")


async def test_an_infra_gate_failure_teaches_the_flow_nothing(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gate that timed out is no quality failure: the flow review (the derived flow's last
    step) does not run, and nothing is proposed."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db,
        name="t",
        path=str(repo_path),
        default_branch="main",
        config={"execution": {"baseline_test_command": "pytest -q"}},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    runs: list[str | None] = []

    async def gate_times_out(
        worktree: Path, command: str | None, **kwargs: object
    ) -> GateResult:
        runs.append(command)
        if len(runs) == 1:  # the baseline snapshot
            return GateResult(passed=True, exit_code=0, output="")
        return GateResult(passed=False, exit_code=124, output="", outcome="timed_out")

    monkeypatch.setattr("conclave.engine.orchestrator.run_tests", gate_times_out)
    provider = FakeProvider()
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None

    assert await orchestrator.process_task(claimed) is False

    final = await repo.get_task(db, task.id)
    assert final is not None and final.state == TaskState.failed
    assert (final.result_summary or "").endswith("; last: infra_timed_out")
    checkpoints = {cp.node_id: cp for cp in await repo.list_task_checkpoints(db, task.id)}
    assert checkpoints["review"].status.value == "completed"
    assert (checkpoints["gate"].status.value, checkpoints["gate"].artifact) == (
        "failed",
        {"cause": "infra"},
    )
    assert provider.flow_review_calls == 0
    assert await repo.list_flow_reviews(db, project.id) == []
    assert await repo.list_workflow_proposals(db, project.id) == []
    events = await repo.list_events(db, project_id=project.id, limit=10_000)
    assert [e.type for e in events if e.type.startswith(("workflow.", "flow_review."))] == []


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_a_rejection_stands_until_the_workflow_changes(
    surface: str, db: Database, tmp_path: Path, daemon: Daemon, client: httpx.AsyncClient
) -> None:
    project = await _project(db, tmp_path)
    pid = project.id
    rejected = await _propose(db, client, pid)
    refused, _ = await _decide(surface, client, daemon, pid, rejected["id"], "reject")
    assert not refused

    # The same change on the same graph is not stored again: the rejection answers for it.
    again, created = await _store_proposal(db, client, pid)
    assert (again["id"], again["state"], created) == (rejected["id"], "rejected", False)
    assert [(p["id"], p["state"]) for p in await _proposals(client, pid)] == [
        (rejected["id"], "rejected")
    ]

    # Any change to the live workflow lifts the rejection: the same change is proposed again.
    resp = await client.put(f"/api/projects/{pid}/workflow", json={"template_id": "fast_track"})
    assert resp.status_code == 200, resp.text
    fresh = await _propose(db, client, pid)
    assert fresh["id"] != rejected["id"]
    assert [p["state"] for p in await _proposals(client, pid)] == ["pending", "rejected"]


# --- the setting and the tool schemas -------------------------------------------


async def test_the_removed_evolution_setting_is_refused(
    db: Database, tmp_path: Path, daemon: Daemon, client: httpx.AsyncClient
) -> None:
    schema = (await client.get("/api/config/schema")).json()
    assert "workflow_evolution" not in schema["$defs"]["ExperimentalSettings"]["properties"]

    project = await _project(db, tmp_path)
    url = f"/api/projects/{project.id}/config"
    assert "workflow_evolution" not in (await client.get(url)).json()["experimental"]
    resp = await client.patch(
        url, json={"config": {"experimental": {"workflow_evolution": "suggest"}}}
    )
    assert resp.status_code == 422
    is_error, _ = await _mcp(
        daemon,
        "conclave_patch_config",
        {"project_id": project.id, "config": {"experimental": {"workflow_evolution": "off"}}},
    )
    assert is_error
    assert (await repo.get_project(db, project.id)) == project


def test_mcp_exposes_the_history_tools_and_their_enums() -> None:
    by_name = {t["name"]: t["inputSchema"] for t in MCP_TOOLS}
    for name in (
        "conclave_list_workflow_versions",
        "conclave_revert_workflow",
        "conclave_list_workflow_proposals",
        "conclave_decide_workflow_proposal",
    ):
        assert name in by_name, name
        assert by_name[name]["required"][0] == "project_id"
    decide = by_name["conclave_decide_workflow_proposal"]
    assert decide["properties"]["decision"]["enum"] == ["approve", "reject"]
    assert decide["required"] == ["project_id", "proposal_id", "decision"]
    assert by_name["conclave_list_workflow_proposals"]["properties"]["state"]["enum"] == [
        "pending",
        "approved",
        "rejected",
    ]
    assert by_name["conclave_revert_workflow"]["required"] == ["project_id", "version_id"]
    assert by_name["conclave_list_workflow_proposals"]["properties"]["flow"]["type"] == "string"
    reviews = by_name["conclave_list_flow_reviews"]
    assert reviews["required"] == ["project_id"]
    assert set(reviews["properties"]) == {"project_id", "flow", "proposal_id", "limit"}
    assert "conclave_evolve_workflow" not in by_name
    assert "workflow_evolution" not in by_name["conclave_patch_config"]["properties"]
    for name in (
        "conclave_patch_config",
        "conclave_set_workflow",
        "conclave_apply_workflow_template",
        "conclave_workflow_upsert_node",
        "conclave_workflow_remove_node",
        "conclave_workflow_upsert_edge",
        "conclave_workflow_remove_edge",
        "conclave_revert_workflow",
        "conclave_decide_workflow_proposal",
    ):
        assert by_name[name]["properties"]["reason"]["type"] == "string", name


async def test_concurrent_mcp_graph_edits_keep_every_change(
    client: httpx.AsyncClient, daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    """Two concurrent node upserts both land. Each graph edit reads the workflow, changes it
    and saves the whole graph, so before the fix the second save, computed from the same read,
    silently dropped the first one's node while both calls succeeded."""
    project = await _project(db, tmp_path)
    results = await asyncio.gather(
        *(
            _mcp(
                daemon,
                "conclave_workflow_upsert_node",
                {"project_id": project.id, "id": node_id, "kind": "reviewer", "agent": "security"},
            )
            for node_id in ("sec-a", "sec-b")
        )
    )
    assert [is_error for is_error, _ in results] == [False, False], results
    nodes = {node["id"] for node in (await _live(client, project.id))["workflow"]["nodes"]}
    assert {"sec-a", "sec-b"} <= nodes


# --- whole-graph writers take the graph edit lock too -------------------------------------


def _without_node(graph: dict[str, Any], node_id: str) -> dict[str, Any]:
    """*graph* without node *node_id* and the edges that touch it."""
    return {
        **graph,
        "nodes": [n for n in graph["nodes"] if n["id"] != node_id],
        "edges": [e for e in graph["edges"] if node_id not in (e["source"], e["target"])],
    }


def _has_node(graph: dict[str, Any], node_id: str) -> bool:
    return any(n["id"] == node_id for n in graph["nodes"])


async def _edit_stopped_after_its_read(
    daemon: Daemon, pid: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[asyncio.Task[tuple[bool, Any]], asyncio.Event]:
    """Start an MCP upsert of node ``sec-x`` that stops right after it read the workflow;
    return the running call and the event that lets it go on to save."""
    from conclave.mcp import tools as tools_module

    real_resolve = tools_module._resolve_active_workflow
    read, release = asyncio.Event(), asyncio.Event()

    async def read_then_wait(daemon: Daemon, project: Project) -> Any:
        graph = await real_resolve(daemon, project)
        read.set()
        await release.wait()
        return graph

    monkeypatch.setattr(tools_module, "_resolve_active_workflow", read_then_wait)
    edit = asyncio.create_task(
        _mcp(
            daemon,
            "conclave_workflow_upsert_node",
            {"project_id": pid, "id": "sec-x", "kind": "reviewer", "agent": "security"},
        )
    )
    await asyncio.wait_for(read.wait(), timeout=10)
    return edit, release


async def test_an_mcp_graph_edit_racing_a_rest_put_ends_in_a_serial_outcome(
    client: httpx.AsyncClient,
    daemon: Daemon,
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backlog 7: REST's whole-graph PUT did not take the graph edit lock, so a PUT that landed
    between an MCP edit's read and its save was silently undone by that save. Now the result is
    one of the two serial outcomes: the edit then the PUT, or the PUT then the edit."""
    project = await _project(db, tmp_path)
    g0 = (await _live(client, project.id))["workflow"]
    assert _has_node(g0, "security")
    edit, release = await _edit_stopped_after_its_read(daemon, project.id, monkeypatch)
    put = asyncio.create_task(
        client.put(
            f"/api/projects/{project.id}/workflow",
            json={"workflow": _without_node(g0, "security")},
        )
    )
    await asyncio.wait({put}, timeout=0.5)  # time enough for a PUT that does not wait to land
    release.set()
    put_resp = await put
    is_error, payload = await edit

    assert put_resp.status_code == 200, put_resp.text
    assert is_error is False, payload
    put_graph = put_resp.json()["workflow"]
    final = (await _live(client, project.id))["workflow"]
    edit_then_put = final == put_graph
    put_then_edit = _has_node(final, "sec-x") and _without_node(final, "sec-x") == put_graph
    assert edit_then_put or put_then_edit, final


async def test_an_mcp_graph_edit_racing_a_proposal_approval_ends_in_a_serial_outcome(
    client: httpx.AsyncClient,
    daemon: Daemon,
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Approving a proposal compares the live flow with the proposal's base and applies it
    under the graph edit lock, so an approval between an MCP edit's read and its save is never
    undone by that save. Whole graphs are compared: the change flips ``optional`` flags and
    edges, not node ids."""
    project = await _project(db, tmp_path)
    g0 = (await _live(client, project.id))["workflow"]
    proposal = await _propose(db, client, project.id)
    edit, release = await _edit_stopped_after_its_read(daemon, project.id, monkeypatch)
    approve = asyncio.create_task(
        client.post(f"/api/projects/{project.id}/workflow/proposals/{proposal['id']}/approve")
    )
    await asyncio.wait({approve}, timeout=0.5)  # time enough for an approval that does not wait
    release.set()
    approve_resp = await approve
    is_error, payload = await edit

    assert is_error is False, payload
    final = (await _live(client, project.id))["workflow"]
    assert _has_node(final, "sec-x")  # the edit lands in either order
    if approve_resp.status_code == 409:  # the edit, then the approval: refused as stale
        assert _without_node(final, "sec-x") == g0
        assert [p["id"] for p in await _proposals(client, project.id, state="pending")] == [
            proposal["id"]
        ]
    else:  # the approval, then the edit
        assert approve_resp.status_code == 200, approve_resp.text
        assert approve_resp.json()["workflow"] == proposal["proposed_graph"]
        assert _without_node(final, "sec-x") == proposal["proposed_graph"]
