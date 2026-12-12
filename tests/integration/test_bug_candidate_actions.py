"""The operator's actions on a bug candidate: try again, close (repository, REST, MCP)."""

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

from conclave.db import BugCandidate, BugStatus, Database, IllegalBugTransition, Project
from conclave.db import repositories as repo
from conclave.mcp.server import handle_mcp_message
from conclave.runtime import Daemon
from conclave.web import create_app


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
    if result.get("isError"):
        return False, text
    return True, json.loads(text)


async def _project(db: Database, tmp_path: Path) -> Project:
    return await repo.create_project(db, name="p", path=str(tmp_path), default_branch="main")


async def _candidate(
    db: Database, project: Project, status: BugStatus, *, proven: bool = False, fp: str = "fp"
) -> BugCandidate:
    c = await repo.create_bug_candidate(
        db, project_id=project.id, fingerprint=fp, claim="f() is wrong", file="a.py",
        symbol="f", region="src",
    )
    if proven:
        await db.execute(
            "UPDATE bug_candidates SET repro_test_path = ?, repro_test_body = ?, "
            "repro_test_hash = ? WHERE id = ?",
            ("tests/repro/test_f.py", "def test_f():\n    assert False\n", "h", c.id),
        )
    await db.execute(
        "UPDATE bug_candidates SET status = ?, decline_reason = ? WHERE id = ?",
        (status.value, "repro inconclusive (infra), try 3 of 3: given up", c.id),
    )
    got = await repo.get_bug_candidate(db, c.id)
    assert got is not None
    return got


@pytest.mark.parametrize(
    ("status", "proven", "expected"),
    [
        (BugStatus.deferred, True, BugStatus.reproduced),
        (BugStatus.deferred, False, BugStatus.discovered),
        (BugStatus.declined_needs_human, True, BugStatus.reproduced),
        # A dismissed one is proved again, even with a test (its test passed on the code).
        (BugStatus.dismissed_false_positive, True, BugStatus.discovered),
    ],
)
async def test_retry_sends_it_back_to_its_fix_or_to_be_proved(
    db: Database, tmp_path: Path, status: BugStatus, proven: bool, expected: BugStatus
) -> None:
    project = await _project(db, tmp_path)
    c = await _candidate(db, project, status, proven=proven)
    got = await repo.operator_bug_action(db, c.id, "retry", "  the setup is fixed  ")
    assert got is not None and got.status is expected
    # The old inconclusive count is gone: the reason is the operator's.
    assert got.decline_reason == "reopened by the operator: the setup is fixed"


@pytest.mark.parametrize(
    "status", [BugStatus.discovered, BugStatus.reproduced, BugStatus.fixing, BugStatus.fixed]
)
async def test_retry_refuses_an_open_or_finished_candidate(
    db: Database, tmp_path: Path, status: BugStatus
) -> None:
    project = await _project(db, tmp_path)
    c = await _candidate(db, project, status)
    with pytest.raises(IllegalBugTransition):
        await repo.operator_bug_action(db, c.id, "retry")


async def test_close_dismisses_and_refuses_a_running_fix(db: Database, tmp_path: Path) -> None:
    project = await _project(db, tmp_path)
    open_one = await _candidate(db, project, BugStatus.reproduced, fp="a")
    closed = await repo.operator_bug_action(db, open_one.id, "close")
    assert closed is not None and closed.status is BugStatus.dismissed_false_positive
    assert closed.decline_reason == "closed by the operator"
    running = await _candidate(db, project, BugStatus.fixing, fp="b")
    with pytest.raises(IllegalBugTransition):
        await repo.operator_bug_action(db, running.id, "close")
    assert await repo.operator_bug_action(db, "nope", "close") is None


async def test_rest_answers_200_404_409_422(
    db: Database, tmp_path: Path, client: httpx.AsyncClient
) -> None:
    project = await _project(db, tmp_path)
    c = await _candidate(db, project, BugStatus.deferred, proven=True)
    ok = await client.post(f"/api/bug-candidates/{c.id}/retry", json={"note": "go"})
    assert ok.status_code == 200 and ok.json()["status"] == "reproduced"
    assert (await client.post(f"/api/bug-candidates/{c.id}/retry")).status_code == 409
    assert (await client.post("/api/bug-candidates/nope/close")).status_code == 404
    long = await client.post(f"/api/bug-candidates/{c.id}/close", json={"note": "x" * 501})
    assert long.status_code == 422
    closed = await client.post(f"/api/bug-candidates/{c.id}/close")
    assert closed.status_code == 200 and closed.json()["status"] == "dismissed_false_positive"
    logs = [
        e for e in await repo.list_events(db, project_id=project.id)
        if e.type == "log" and e.payload.get("candidate_id") == c.id
    ]
    assert [e.payload["status"] for e in logs] == ["reproduced", "dismissed_false_positive"]


async def test_mcp_matches_rest(db: Database, tmp_path: Path, daemon: Daemon) -> None:
    project = await _project(db, tmp_path)
    c = await _candidate(db, project, BugStatus.declined_needs_human)
    ok, got = await _mcp(daemon, "conclave_retry_bug_candidate", {"candidate_id": c.id})
    assert ok and got["status"] == "discovered"
    ok, err = await _mcp(daemon, "conclave_retry_bug_candidate", {"candidate_id": c.id})
    assert not ok and "cannot be tried again" in err
    ok, err = await _mcp(daemon, "conclave_close_bug_candidate", {"candidate_id": "nope"})
    assert not ok and "not found" in err
    ok, got = await _mcp(daemon, "conclave_close_bug_candidate", {"candidate_id": c.id})
    assert ok and got["status"] == "dismissed_false_positive"
