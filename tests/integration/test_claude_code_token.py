"""The Claude Code token of sandboxed workers: its routes, and the dispatches that use it.

Settings → Claude Code login stores the token ``claude setup-token`` makes; no answer ever holds it,
only whether one is stored and when. An API key, or text that is no one-line token, is refused
(422). The check runs one short sandboxed request with it (here a stand-in provider). Under
``execution.sandbox_claude_code`` a Claude Code dispatch gets the project's sandbox, writable for
a task worktree only, and the token; without a stored token it does not start and names the fix;
the runner then marks the task, so its commands stay in the sandbox. Deterministic: the
FakeProvider and a stand-in for the check's CLI run, no LLM.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fake_provider import FakeProvider
from httpx import ASGITransport

from conclave.config import ConclaveConfig
from conclave.db import Database
from conclave.db import repositories as repo
from conclave.engine.dispatch_profile import (
    NO_CLAUDE_CODE_TOKEN,
    DispatchProfileError,
    resolve_dispatch_profile,
)
from conclave.engine.runner import AgentRunner
from conclave.events import EventBus
from conclave.providers import AgentResult, ClaudeCliProvider, ResolvedProfile
from conclave.providers.sandbox import task_sandbox
from conclave.runtime import Daemon
from conclave.web import create_app

_TOKEN = "sk-ant-oat01-" + "a" * 40
_SANDBOXED = ConclaveConfig.model_validate({"execution": {"sandbox_claude_code": True}})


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


# --- the routes -------------------------------------------------------------------------------


async def test_the_token_goes_in_and_never_comes_out(
    client: httpx.AsyncClient, db: Database
) -> None:
    empty = await client.get("/api/engines/claude-code/token")
    assert empty.status_code == 200 and empty.json() == {"has_token": False, "saved_at": None}

    saved = await client.put("/api/engines/claude-code/token", json={"token": f"  {_TOKEN}\n"})
    assert saved.status_code == 200
    body = saved.json()
    assert body["has_token"] is True and isinstance(body["saved_at"], str)
    assert _TOKEN not in saved.text
    status = await client.get("/api/engines/claude-code/token")
    assert status.json() == body and _TOKEN not in status.text
    assert await repo.claude_code_token(db) == _TOKEN  # stored without the spaces

    again = await client.put("/api/engines/claude-code/token", json={"token": _TOKEN + "b"})
    assert again.status_code == 200
    assert await db.fetchval("SELECT COUNT(*) FROM secrets") == 1
    assert await repo.claude_code_token(db) == _TOKEN + "b"

    removed = await client.delete("/api/engines/claude-code/token")
    assert removed.json() == {"has_token": False, "saved_at": None}
    assert await db.fetchval("SELECT COUNT(*) FROM secrets") == 0


@pytest.mark.parametrize(
    ("token", "says"),
    [
        ("sk-ant-api03-" + "k" * 40, "API key, not a Claude Code token"),
        ("short", "one line of 20 to 4096 characters"),
        ("sk-ant-oat01-has a space-" + "x" * 20, "without spaces"),
        ("", "at least 1 character"),
    ],
)
async def test_what_is_no_token_is_refused(
    client: httpx.AsyncClient, db: Database, token: str, says: str
) -> None:
    resp = await client.put("/api/engines/claude-code/token", json={"token": token})
    assert resp.status_code == 422
    assert says in resp.text
    assert token not in resp.text or token == ""
    assert await repo.claude_code_token(db) is None


async def test_the_check_needs_a_token(client: httpx.AsyncClient) -> None:
    resp = await client.post("/api/engines/claude-code/token/check")
    assert resp.status_code == 409


async def test_the_check_runs_one_sandboxed_request_with_the_token(
    client: httpx.AsyncClient, daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    async def run_agent(self: ClaudeCliProvider, **kw: Any) -> AgentResult:
        seen.update(kw)
        return AgentResult(
            ok=True,
            text="conclave-check-token-hidden",
            model_reported="claude-haiku-5-5",
            tool_breakdown={"Bash": 1},
        )

    monkeypatch.setattr(ClaudeCliProvider, "run_agent", run_agent)
    await client.put("/api/engines/claude-code/token", json={"token": _TOKEN})

    resp = await client.post("/api/engines/claude-code/token/check")

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["model"] == "claude-haiku-5-5" and body["detail"] is None
    assert body["ran_command"] is True and body["token_hidden"] is True
    assert isinstance(body["ms"], int)
    # The request asks for one command, which tests the token without printing it; quoting the
    # command does not pass for its output.
    assert "CLAUDE_CODE_OAUTH_TOKEN:-" in seen["prompt"] and "with the Bash tool" in seen["prompt"]
    assert "conclave-check-token-hidden" not in seen["prompt"]
    assert "conclave-check-token-visible" not in seen["prompt"]
    profile: ResolvedProfile = seen["profile"]
    assert profile.model == "haiku" and profile.isolated is True
    assert profile.sandbox is not None and profile.sandbox.token == _TOKEN
    assert profile.sandbox.writable is False
    root = daemon.home / "engines" / "claude-code" / "check-sandbox"
    assert profile.sandbox.spec.root == root and profile.sandbox.spec.network == "isolated"
    assert seen["cwd"] == root / "work" and seen["cwd"].is_dir()
    assert _TOKEN not in resp.text


@pytest.mark.parametrize(
    ("text", "bash", "ran", "hidden"),
    [
        ("conclave-check-token-visible", 1, True, False),
        # Both in one reply: the command's own word counts against it.
        ("conclave-check-token-hidden conclave-check-token-visible", 1, True, False),
        ("I would rather not run commands.", 0, False, None),
        # A reply that names the output without running anything proves nothing.
        ("conclave-check-token-hidden", 0, False, None),
    ],
)
async def test_the_check_says_whether_the_command_ran_and_saw_the_token(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    bash: int,
    ran: bool,
    hidden: bool | None,
) -> None:
    async def run_agent(self: ClaudeCliProvider, **kw: Any) -> AgentResult:
        return AgentResult(ok=True, text=text, tool_breakdown={"Bash": bash} if bash else {})

    monkeypatch.setattr(ClaudeCliProvider, "run_agent", run_agent)
    await client.put("/api/engines/claude-code/token", json={"token": _TOKEN})
    body = (await client.post("/api/engines/claude-code/token/check")).json()
    assert (body["ok"], body["ran_command"], body["token_hidden"]) == (True, ran, hidden)


async def test_a_failed_check_says_why(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run_agent(self: ClaudeCliProvider, **kw: Any) -> AgentResult:
        return AgentResult(ok=False, not_started=True, error="Claude Code refused the token")

    monkeypatch.setattr(ClaudeCliProvider, "run_agent", run_agent)
    await client.put("/api/engines/claude-code/token", json={"token": _TOKEN})
    body = (await client.post("/api/engines/claude-code/token/check")).json()
    assert body["ok"] is False and body["detail"] == "Claude Code refused the token"
    assert body["ran_command"] is False and body["token_hidden"] is None


# --- the dispatches -----------------------------------------------------------------------------


async def test_a_sandboxed_claude_model_needs_the_token(db: Database, tmp_path: Path) -> None:
    with pytest.raises(DispatchProfileError) as raised:
        await resolve_dispatch_profile(
            db, _SANDBOXED, project_id="p1", model="claude-code/opus", effort=None,
            cwd=tmp_path, home=tmp_path,
        )
    assert str(raised.value) == NO_CLAUDE_CODE_TOKEN
    assert "claude setup-token" in NO_CLAUDE_CODE_TOKEN and "Settings → Claude Code login" in (
        NO_CLAUDE_CODE_TOKEN
    )


async def test_a_sandboxed_claude_model_gets_the_sandbox_and_the_token(
    db: Database, tmp_path: Path
) -> None:
    await repo.save_claude_code_token(db, _TOKEN)
    home = tmp_path / "home"
    worktree = home / "projects" / "p1" / "worktrees" / "t1"
    worktree.mkdir(parents=True)
    profile = await resolve_dispatch_profile(
        db, _SANDBOXED, project_id="p1", model="claude-code/opus", effort="high",
        cwd=worktree, home=home,
    )
    assert (profile.name, profile.model, profile.effort, profile.isolated) == (
        "claude-code", "claude-code/opus", "high", True,
    )
    assert profile.sandbox is not None and profile.opencode is None
    assert profile.sandbox.token == _TOKEN and profile.sandbox.writable is True
    assert profile.sandbox.spec.root == home / "projects" / "p1" / "sandbox"
    assert _TOKEN not in repr(profile)

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    planning = await resolve_dispatch_profile(
        db, _SANDBOXED, project_id="p1", model=None, effort=None, cwd=checkout, home=home,
    )
    assert planning.sandbox is not None and planning.sandbox.writable is False

    host = await resolve_dispatch_profile(
        db, ConclaveConfig(), project_id="p1", model="claude-code/opus", effort=None,
        cwd=worktree, home=home,
    )
    assert host.sandbox is None


async def test_the_runner_keeps_a_sandboxed_workers_task_in_the_sandbox(
    db: Database, tmp_path: Path
) -> None:
    await repo.save_claude_code_token(db, _TOKEN)
    home = tmp_path / "home"
    project = await repo.create_project(
        db, name="p", path=str(tmp_path / "repo"), default_branch="main"
    )
    task = await repo.create_task(db, project_id=project.id, request="do it")
    worktree = home / "projects" / project.id / "worktrees" / task.id
    worktree.mkdir(parents=True)
    runner = AgentRunner(db, EventBus(db), FakeProvider(), project.id, _SANDBOXED, home=home)

    result = await runner.run(agent="developer", prompt="do it", task_id=task.id, worktree=worktree)

    assert result.ok is True
    # The setting off now, the task's commands still run in the sandbox: its code is there.
    assert task_sandbox(ConclaveConfig(), home, project.id, task_id=task.id) is not None
    assert task_sandbox(ConclaveConfig(), home, project.id, task_id="other") is None


async def test_without_a_token_the_runner_does_not_start_the_worker(
    db: Database, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    project = await repo.create_project(
        db, name="p", path=str(tmp_path / "repo"), default_branch="main"
    )
    provider = FakeProvider()
    runner = AgentRunner(db, EventBus(db), provider, project.id, _SANDBOXED, home=home)
    worktree = tmp_path / "wt"
    worktree.mkdir()

    result = await runner.run(agent="developer", prompt="do it", worktree=worktree)

    assert result.ok is False and result.not_started is True
    assert result.error is not None and "claude setup-token" in result.error
