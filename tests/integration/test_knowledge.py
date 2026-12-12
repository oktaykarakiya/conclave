"""Knowledge per project and agent (and step), the post-mortem's proposed lessons, and the
repository's .conclave/ copy: sync and restore."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fake_provider import FakeProvider
from httpx import ASGITransport
from pydantic import ValidationError

from conclave.bootstrap import seed_global_defaults
from conclave.conclave_dir import export_files, import_project, sync_project
from conclave.config import ConclaveConfig, save_project_config
from conclave.db import Database, KnowledgeItem, Project, TaskState
from conclave.db import repositories as repo
from conclave.db.migrations import _conclave_dir_off_for_existing
from conclave.engine.gitio import run_git
from conclave.engine.graph_executor import resolve_workflow
from conclave.knowledge import KnowledgeInput, knowledge_text, lessons_of, propose_lessons
from conclave.mcp.server import handle_mcp_message
from conclave.runtime import Daemon
from conclave.web import create_app


@pytest_asyncio.fixture
async def provider() -> FakeProvider:
    return FakeProvider()


@pytest_asyncio.fixture
async def daemon(db: Database, tmp_path: Path, provider: FakeProvider) -> AsyncIterator[Daemon]:
    await seed_global_defaults(db)
    instance = Daemon(db, tmp_path / "home", provider, workers_enabled=False)
    try:
        yield instance
    finally:
        await instance.shutdown()


@pytest_asyncio.fixture
async def client(daemon: Daemon) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(daemon, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _git(path: Path, *args: str) -> str:
    rc, out = await run_git(path, *args)
    assert rc == 0, out
    return out.strip()


async def _project(db: Database, tmp_path: Path, name: str = "repo", **execution: Any) -> Project:
    path = tmp_path / name
    path.mkdir()
    await _git(path, "init", "-b", "main")
    await _git(path, "config", "user.email", "dev@example.com")
    await _git(path, "config", "user.name", "Dev")
    (path / "README.md").write_text("# demo\n")
    await _git(path, "add", "-A")
    await _git(path, "commit", "-m", "initial")
    return await repo.create_project(
        db,
        name=name,
        path=str(path),
        default_branch="main",
        config={"execution": {"baseline_test_command": "true", **execution}},
    )


def _item(name: str, agents: list[str], status: str = "active") -> KnowledgeItem:
    return KnowledgeItem(
        project_id="p",
        name=name,
        title=name.title(),
        body=f"{name} body",
        agents=agents,
        status=status,  # type: ignore[arg-type]
        created_at="",
        updated_at="",
    )


# --- what a dispatch gets -------------------------------------------------------------------


def test_an_agent_gets_its_items_and_its_steps_and_never_a_proposal() -> None:
    items = [
        _item("all", ["*"]),
        _item("dev", ["developer"]),
        _item("rev", ["reviewer"]),
        _item("release", ["nobody"]),
        _item("lesson", ["*"], status="proposed"),
    ]
    text = knowledge_text(items, "developer")
    assert "### All\nall body" in text and "Dev body" not in text
    assert "dev body" in text and "rev body" not in text and "lesson" not in text
    assert "release body" in knowledge_text(items, "developer", ["release", "lesson"])
    assert "lesson body" not in knowledge_text(items, "developer", ["lesson"])


@pytest.mark.parametrize(
    "body",
    [
        {"title": "", "body": "x"},
        {"title": "t", "body": ""},
        {"title": "t", "body": "x" * 20_001},
        {"title": "t", "body": "x", "agents": []},
        {"title": "t", "body": "x", "agents": ["bad agent"]},
    ],
)
def test_an_item_that_does_not_fit_is_refused(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        KnowledgeInput.model_validate(body)


def test_every_agent_wins_over_a_list() -> None:
    assert KnowledgeInput(title="t", body="x", agents=["dev", "*"]).agents == ["*"]


def test_the_lessons_of_a_post_mortem() -> None:
    assert lessons_of("analysis\n\nLESSONS FOR THE TEAM:\n- run make venv first\n") == (
        "- run make venv first"
    )
    assert lessons_of("## Lessons for the team\n\n1. x") == "1. x"
    assert lessons_of("LESSONS FOR THE TEAM:\nnone") is None
    assert lessons_of("no section here") is None


async def test_a_task_dispatch_carries_its_agents_knowledge(
    daemon: Daemon, provider: FakeProvider, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    await repo.save_knowledge(
        db, project.id, "conventions", title="Conventions", body="ALWAYS-USE-TABS", agents=["*"]
    )
    await repo.save_knowledge(
        db,
        project.id,
        "review-only",
        title="Review",
        body="REVIEWER-SECRET-SAUCE",
        agents=["reviewer"],
    )
    await repo.save_knowledge(
        db, project.id, "dev-step", title="Step", body="DEVELOPER-STEP-NOTE", agents=["nobody"]
    )
    graph = resolve_workflow(ConclaveConfig()).model_dump(mode="json")
    for node in graph["nodes"]:
        if node["kind"] == "developer":
            node["knowledge"] = ["dev-step"]
    await save_project_config(db, project, {"workflow": graph})
    task = await repo.create_task(
        db, project_id=project.id, request="Add a line to README.md", state=TaskState.approved
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None and claimed.id == task.id
    await daemon.orchestrator.process_task(claimed)
    developer = [p for p in provider.prompts if FakeProvider.role_of(p) == "developer"]
    reviewer = [p for p in provider.prompts if FakeProvider.role_of(p) == "reviewer"]
    assert developer and "ALWAYS-USE-TABS" in developer[0]
    assert "DEVELOPER-STEP-NOTE" in developer[0] and "REVIEWER-SECRET-SAUCE" not in developer[0]
    assert "REPO KNOWLEDGE:" in developer[0]
    if reviewer:
        assert "REVIEWER-SECRET-SAUCE" in reviewer[0] and "DEVELOPER-STEP-NOTE" not in reviewer[0]


async def test_a_post_mortems_lessons_are_proposed_not_given(db: Database, tmp_path: Path) -> None:
    project = await _project(db, tmp_path)
    proposed = await propose_lessons(
        db,
        project.id,
        "t" * 32,
        "Fix the parser",
        "Why it failed...\n\nLESSONS FOR THE TEAM:\n- the parser tests need LANG=C\n",
    )
    assert proposed is not None and proposed.status == "proposed"
    assert proposed.title == "Lessons from: Fix the parser"
    assert (
        await propose_lessons(db, project.id, "u" * 32, "x", "LESSONS FOR THE TEAM:\nnone") is None
    )
    items = await repo.list_knowledge(db, project.id, "active")
    assert items == []


# --- REST and MCP ---------------------------------------------------------------------------


async def test_knowledge_over_rest(client: httpx.AsyncClient, db: Database, tmp_path: Path) -> None:
    project = await _project(db, tmp_path)
    base = f"/api/projects/{project.id}/knowledge"
    made = await client.post(
        base, json={"name": "conv", "title": "Conventions", "body": "Use tabs.", "agents": ["*"]}
    )
    assert made.status_code == 201 and made.json()["status"] == "active"
    assert (
        await client.post(base, json={"name": "conv", "title": "t", "body": "b"})
    ).status_code == 409
    assert (
        await client.post(base, json={"name": "Bad", "title": "t", "body": "b"})
    ).status_code == 422
    changed = await client.put(f"{base}/conv", json={"title": "Conventions", "body": "Use spaces."})
    assert changed.json()["body"] == "Use spaces."
    assert (await client.put(f"{base}/nope", json={"title": "t", "body": "b"})).status_code == 404
    assert (await client.post(f"{base}/conv/approve")).status_code == 409
    await propose_lessons(db, project.id, "t" * 32, "x", "LESSONS FOR THE TEAM:\n- a lesson")
    proposed = (await client.get(base, params={"status": "proposed"})).json()
    assert [i["name"] for i in proposed] == ["lesson-tttttttttttt"]
    approved = await client.post(f"{base}/lesson-tttttttttttt/approve")
    assert approved.json()["status"] == "active"
    assert (await client.get(base, params={"status": "other"})).status_code == 422
    assert (await client.delete(f"{base}/conv")).status_code == 200
    assert (await client.delete(f"{base}/conv")).status_code == 404
    assert (await client.get("/api/projects/nope/knowledge")).status_code == 404


async def _mcp(daemon: Daemon, name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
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
    return (False, text) if result.get("isError") else (True, json.loads(text))


async def test_knowledge_over_mcp(daemon: Daemon, db: Database, tmp_path: Path) -> None:
    project = await _project(db, tmp_path)
    args = {"project_id": project.id, "name": "conv", "title": "Conventions", "body": "Tabs."}
    ok, saved = await _mcp(daemon, "conclave_save_knowledge", args)
    assert ok and saved["agents"] == ["*"]
    ok, saved = await _mcp(
        daemon, "conclave_save_knowledge", {**args, "body": "Spaces.", "agents": ["developer"]}
    )
    assert ok and saved["body"] == "Spaces." and saved["agents"] == ["developer"]
    ok, listed = await _mcp(daemon, "conclave_list_knowledge", {"project_id": project.id})
    assert ok and [i["name"] for i in listed["items"]] == ["conv"]
    ok, err = await _mcp(
        daemon, "conclave_approve_knowledge", {"project_id": project.id, "name": "conv"}
    )
    assert not ok and "not a proposal" in err
    ok, err = await _mcp(daemon, "conclave_save_knowledge", {**args, "name": "x", "title": ""})
    assert not ok
    ok, state = await _mcp(
        daemon, "conclave_conclave_dir", {"project_id": project.id, "action": "status"}
    )
    assert ok and state["enabled"] is True
    ok, _ = await _mcp(
        daemon, "conclave_delete_knowledge", {"project_id": project.id, "name": "conv"}
    )
    assert ok


# --- the repository's .conclave/ --------------------------------------------------------------


async def _tree(path: Path, ref: str = "main") -> list[str]:
    return (await _git(path, "ls-tree", "-r", "--name-only", ref, ".conclave")).split()


async def test_a_change_is_committed_to_the_target_branch(
    daemon: Daemon, client: httpx.AsyncClient, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    path = Path(project.path)
    head_before = await _git(path, "rev-parse", "HEAD")
    made = await client.post(
        f"/api/projects/{project.id}/knowledge",
        json={"name": "conv", "title": "Conventions", "body": "Use tabs.", "agents": ["dev"]},
    )
    assert made.status_code == 201
    assert ".conclave/knowledge/conv.md" in await _tree(path)
    assert await _git(path, "log", "-1", "--format=%an %s") == (
        "Conclave conclave: add knowledge conv (README.md, knowledge/conv.md, settings.json)"
    )
    # The checkout moved with the branch: clean, and the file is there.
    assert await _git(path, "status", "--porcelain") == ""
    assert "Use tabs." in (path / ".conclave/knowledge/conv.md").read_text()
    assert await _git(path, "rev-parse", "HEAD~1") == head_before
    # Nothing changed: no commit.
    sha = await _git(path, "rev-parse", "HEAD")
    assert (await sync_project(db, daemon.orchestrator, project)).status == "unchanged"
    assert await _git(path, "rev-parse", "HEAD") == sha
    # A deleted item leaves the folder.
    await client.delete(f"/api/projects/{project.id}/knowledge/conv")
    assert ".conclave/knowledge/conv.md" not in await _tree(path)


async def test_a_target_that_is_not_checked_out_moves_by_ref(
    daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    path = Path(project.path)
    await _git(path, "checkout", "-q", "-b", "elsewhere")
    await repo.save_flow(db, project.id, "light", description="d", graph={"nodes": [], "edges": []})
    result = await sync_project(db, daemon.orchestrator, project, "save flow light")
    assert result.status == "committed"
    assert ".conclave/flows/light.json" in await _tree(path)
    assert ".conclave" not in (await _git(path, "ls-tree", "--name-only", "elsewhere")).split()


async def test_a_local_change_in_the_way_fails_the_sync_without_harm(
    daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    path = Path(project.path)
    (path / ".conclave").mkdir()
    (path / ".conclave/README.md").write_text("my own notes\n")
    before = await _git(path, "rev-parse", "main")
    result = await sync_project(db, daemon.orchestrator, project)
    assert result.status == "error"
    assert await _git(path, "rev-parse", "main") == before
    assert (path / ".conclave/README.md").read_text() == "my own notes\n"


async def test_a_project_that_keeps_no_folder_is_left_alone(
    daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path, sync_conclave_dir=False)
    await repo.save_knowledge(db, project.id, "x", title="X", body="y", agents=["*"])
    assert (await sync_project(db, daemon.orchestrator, project)).status == "off"
    assert await _tree(Path(project.path)) == []


async def test_existing_projects_keep_their_repository_untouched_after_the_upgrade(
    db: Database, tmp_path: Path
) -> None:
    project = await repo.create_project(db, name="old", path=str(tmp_path), default_branch="main")
    async with db.transaction() as conn:
        await _conclave_dir_off_for_existing(conn)
    stored = await repo.get_project(db, project.id)
    assert stored is not None and stored.config["execution"]["sync_conclave_dir"] is False


async def test_a_reinstall_restores_the_project_from_its_folder(
    daemon: Daemon, db: Database, tmp_path: Path
) -> None:
    project = await _project(db, tmp_path)
    await repo.save_knowledge(
        db, project.id, "conv", title="Conventions", body="Use tabs.", agents=["developer"]
    )
    graph = resolve_workflow(ConclaveConfig()).model_dump(mode="json")
    await repo.save_flow(db, project.id, "light", description="docs", graph=graph)
    await repo.set_default_flow(db, project.id, "light")
    await repo.upsert_agent(
        db,
        name="sap-expert",
        role="conditional",
        persona_md="You know SAP.",
        project_id=project.id,
    )
    await save_project_config(db, project, {"execution": {"wall_clock_budget_minutes": 300}})
    project = await repo.get_project(db, project.id)
    assert project is not None
    assert (await sync_project(db, daemon.orchestrator, project)).status == "committed"
    exported = await export_files(db, project)

    # Another Conclave: a fresh project on the same repository.
    await repo.delete_project(db, project.id)
    fresh = await repo.create_project(
        db,
        name="again",
        path=project.path,
        default_branch="main",
    )
    report = await import_project(db, fresh)
    assert (report.knowledge, report.flows, report.agents, report.settings) == (1, 1, 1, True)
    assert report.skipped == ()
    restored = await repo.get_project(db, fresh.id)
    assert restored is not None and restored.default_flow == "light"
    assert restored.config["execution"]["wall_clock_budget_minutes"] == 300
    items = await repo.list_knowledge(db, fresh.id)
    assert [(i.name, i.agents, i.body) for i in items] == [("conv", ["developer"], "Use tabs.")]
    assert await export_files(db, restored) == exported
    # Restored and in step: the next sync commits nothing.
    head = await _git(Path(project.path), "rev-parse", "HEAD")
    assert (await sync_project(db, daemon.orchestrator, restored)).status == "unchanged"
    assert await _git(Path(project.path), "rev-parse", "HEAD") == head
