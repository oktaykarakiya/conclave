"""Unit tests for 100% quiescent in-process hot-reload (hot_reload.py)."""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport

import conclave
from conclave.config import ArgMode, save_global_config
from conclave.db import Database, TaskState
from conclave.db import repositories as repo
from conclave.events import EventType
from conclave.hot_reload import (
    HotReloader,
    discover_conclave_modules,
    is_quiescent,
    py_file_to_module_name,
)
from conclave.mcp.tools import call_mcp_tool
from conclave.providers import (
    AgentResult,
    OnChunk,
    Provider,
    ResolvedProfile,
    dispatch_with_quota,
)
from conclave.providers import router as router_module
from conclave.providers.router import current_router
from conclave.runtime import Daemon, ProjectWorker, reload_status_report
from conclave.web import create_app


class _StubProvider(Provider):
    name = "stub"

    async def run_agent(
        self,
        *,
        profile: ResolvedProfile,
        prompt: str,
        timeout_seconds: int,
        cwd: Path | None = None,
        on_chunk: OnChunk | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AgentResult:
        return AgentResult(ok=True, text='```json\n{"verdict": "pass", "reason": "ok"}\n```')


def test_discover_conclave_modules_covers_100_percent_in_topological_order() -> None:
    """Every single .py file under src/conclave/ must be discovered in topological order."""
    pkg_dir = Path(conclave.__file__).resolve().parent
    all_py_files = [
        p for p in pkg_dir.rglob("*.py") if "__pycache__" not in p.parts
    ]
    expected_modules = {py_file_to_module_name(p, pkg_dir) for p in all_py_files}

    discovered = discover_conclave_modules(pkg_dir)
    assert len(discovered) == len(expected_modules)
    assert set(discovered) == expected_modules, (
        f"Missing modules from hot-reload discovery: {expected_modules - set(discovered)}"
    )

    # Verify strict bottom-up dependency ordering
    idx = {name: i for i, name in enumerate(discovered)}
    assert idx["conclave.util"] < idx["conclave.events.types"]
    assert idx["conclave.procs"] < idx["conclave.providers.claude_cli"]
    assert idx["conclave.procs"] < idx["conclave.engine.gitio"]
    assert idx["conclave.events.types"] < idx["conclave.events.bus"]
    assert idx["conclave.events"] < idx["conclave.config.graph"]
    assert idx["conclave.config.graph"] < idx["conclave.config.models"]
    assert idx["conclave.config"] < idx["conclave.agents.personas"]
    assert idx["conclave.agents"] < idx["conclave.db.migrations"]
    assert idx["conclave.db.migrations"] < idx["conclave.db.models"]
    assert idx["conclave.db.models"] < idx["conclave.db.planning_models"]
    assert idx["conclave.db.planning_models"] < idx["conclave.db.database"]
    assert idx["conclave.db.database"] < idx["conclave.db.repositories"]
    assert idx["conclave.db"] < idx["conclave.verification.quarantine"]
    assert idx["conclave.verification"] < idx["conclave.observability.parquet_sync"]
    assert idx["conclave.observability"] < idx["conclave.providers.base"]
    assert idx["conclave.providers.claude_cli"] < idx["conclave.providers.router"]
    assert idx["conclave.providers.effort"] < idx["conclave.providers.router"]
    assert idx["conclave.providers"] < idx["conclave.bootstrap"]
    assert idx["conclave.bootstrap"] < idx["conclave.engine.orchestrator"]
    assert idx["conclave.engine.graph_executor"] < idx["conclave.engine.orchestrator"]
    assert idx["conclave.engine.flow_changes"] < idx["conclave.engine.flow_review"]
    assert idx["conclave.engine.runner"] < idx["conclave.engine.flow_review"]
    assert idx["conclave.engine.flow_review"] < idx["conclave.engine.orchestrator"]
    assert idx["conclave.engine.project_rules"] < idx["conclave.engine.runner"]
    assert idx["conclave.engine.orchestrator"] < idx["conclave.engine.task_diff"]
    assert idx["conclave.engine.task_diff"] < idx["conclave.engine.task_merge"]
    assert idx["conclave.engine.task_merge"] < idx["conclave.engine"]
    assert idx["conclave.engine"] < idx["conclave.planning.session"]
    assert idx["conclave.planning"] < idx["conclave.hot_reload"]
    assert idx["conclave.hot_reload"] < idx["conclave.runtime"]
    assert idx["conclave.runtime"] < idx["conclave.mcp.tools"]
    assert idx["conclave.mcp"] < idx["conclave.web.api"]
    assert idx["conclave.web.api"] < idx["conclave.web.app"]
    assert idx["conclave.web"] < idx["conclave.main"]


async def test_hot_reloader_swaps_runtime_preserves_subscribers_and_emits_event(
    db: Database, tmp_path: Path
) -> None:
    """reload_now() reloads modules, re-runs migrations/seeds, swaps orchestrator & workers,
    preserves live EventBus subscribers, and emits system.reloaded."""
    daemon = Daemon(db, tmp_path / "home", _StubProvider(), workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)

    project = await repo.create_project(
        db, name="demo", path=str(tmp_path), default_branch="main"
    )
    old_worker = ProjectWorker(db, daemon.orchestrator, project.id)
    old_worker.paused = True
    daemon._workers[project.id] = old_worker

    old_orch = daemon.orchestrator
    old_planning = daemon.planning_orchestrator
    old_bus = daemon.bus

    # Subscribe to live EventBus before reload
    sub = daemon.bus.subscribe()
    with sub:
        res = await daemon.reload_now()
        assert res["reloaded"] is True
        assert res["deferred"] is False
        assert res["reload_count"] == 1
        assert res["modules_reloaded"] >= 30
        assert res["routes_refreshed"] > 0

        # DB and EventBus instances are preserved with active subscriber intact
        assert daemon.db is db
        assert daemon.bus is old_bus
        assert daemon.bus.subscriber_count() == 1

        # Orchestrator, PlanningOrchestrator, and ProjectWorker were hot-swapped
        assert daemon.orchestrator is not old_orch
        assert daemon.planning_orchestrator is not old_planning
        new_worker = daemon.worker(project.id)
        assert new_worker is not None
        assert new_worker is not old_worker
        assert new_worker.paused is True
        assert new_worker._orchestrator is daemon.orchestrator

        # Subscriber received system.reloaded event
        received: list[Any] = []
        while not sub.queue.empty():
            received.append(await sub.__anext__())
        reloaded_events = [
            e for e in received if e.type == EventType.system_reloaded
        ]
        assert len(reloaded_events) == 1
        assert reloaded_events[0].payload["reload_count"] == 1
        assert app.state.daemon is daemon


async def test_quiescent_deferral_and_auto_reload_on_task_completion(
    db: Database, tmp_path: Path
) -> None:
    """When a task is active in orchestrator._cancel_events, reload requests defer with
    reload_pending=True and execute automatically as soon as the task finishes."""
    daemon = Daemon(db, tmp_path / "home", _StubProvider(), workers_enabled=False)
    create_app(daemon, manage_lifecycle=False)

    project = await repo.create_project(
        db, name="self-host", path=str(tmp_path), default_branch="main"
    )
    task = await repo.create_task(
        db,
        project_id=project.id,
        title="Hot reload test",
        request="Test quiescent deferral",
        state=TaskState.in_progress,
    )

    # Simulate an in-flight task in orchestrator._cancel_events
    daemon.orchestrator._cancel_events[task.id] = asyncio.Event()
    assert is_quiescent(daemon) is False

    # Calling reload_now(force=False) while busy defers the reload
    deferred = await daemon.reload_now(force=False)
    assert deferred["reloaded"] is False
    assert deferred["deferred"] is True
    assert deferred["reload_pending"] is True
    assert daemon.reloader.reload_pending is True
    assert daemon.reloader.reload_count == 0

    # Simulate task completion inside ProjectWorker._run_claimed_task
    daemon.orchestrator._cancel_events.pop(task.id, None)

    async def _noop_process_task(*_a: Any, **_kw: Any) -> bool:
        # While task is running inside _run_claimed_task, it is not quiescent
        assert is_quiescent(daemon) is False
        await repo.finalize_task(
            db, task.id, state=TaskState.done, result_summary="completed"
        )
        return True

    daemon.orchestrator.process_task = _noop_process_task  # type: ignore[method-assign]
    worker = ProjectWorker(db, daemon.orchestrator, project.id)
    daemon._workers[project.id] = worker

    await worker._run_claimed_task(task)

    # Once _run_claimed_task finishes its finally block, _cancel_events is empty
    # and the deferred reload has executed automatically!
    assert is_quiescent(daemon) is True
    assert daemon.reloader.reload_pending is False
    assert daemon.reloader.reload_count == 1


async def test_api_and_mcp_reload_endpoints_and_spa_no_cache(
    db: Database, tmp_path: Path
) -> None:
    """Verify GET /api/system/reload-status, POST /api/system/reload, conclave_reload_system,
    and SPA index.html Cache-Control: no-cache."""
    daemon = Daemon(db, tmp_path / "home", _StubProvider(), workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)
    transport = ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        status_res = await client.get("/api/system/reload-status")
        assert status_res.status_code == 200
        status_data = status_res.json()
        assert status_data["quiescent"] is True
        assert status_data["reload_pending"] is False
        assert status_data["watcher_enabled"] is False  # manual reloads work with it off
        assert status_data["discoverable_modules"] >= 35

        reload_res = await client.post("/api/system/reload", json={"force": False})
        assert reload_res.status_code == 200
        reload_data = reload_res.json()
        assert reload_data["reloaded"] is True
        assert reload_data["reload_count"] >= 1

        # Also test MCP tool conclave_reload_system
        mcp_res = await call_mcp_tool(daemon, "conclave_reload_system", {"force": False})
        assert mcp_res["reloaded"] is True
        assert mcp_res["reload_count"] == reload_data["reload_count"] + 1

        # Verify SPA root response sets Cache-Control: no-cache
        spa_res = await client.get("/")
        assert spa_res.status_code == 200
        assert "no-cache" in spa_res.headers.get("cache-control", "").lower()


def test_reloader_file_snapshot_detects_modifications(tmp_path: Path) -> None:
    """HotReloader.changed_files() detects modified and newly added files."""
    pkg = tmp_path / "src" / "conclave"
    pkg.mkdir(parents=True)
    mod_file = pkg / "sample.py"
    mod_file.write_text("X = 1\n", encoding="utf-8")

    reloader = HotReloader(repo_root=tmp_path)
    assert reloader.changed_files() == []

    mod_file.write_text("X = 222\n", encoding="utf-8")
    changed = reloader.changed_files()
    assert "src/conclave/sample.py" in changed


# --- the file watcher: off by default, a live global setting --------------------------


def _record_reloads(daemon: Daemon, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Replace the daemon's reload with a recorder (and pretend a source file changed)."""
    reloads: list[bool] = []

    async def _reload_now(*, force: bool = False) -> dict[str, Any]:
        reloads.append(force)
        daemon.reloader.reload_pending = False
        return {"reloaded": True}

    monkeypatch.setattr(daemon, "reload_now", _reload_now)
    monkeypatch.setattr(daemon.reloader, "changed_files", lambda: ["src/conclave/runtime.py"])
    return reloads


async def test_watcher_reloads_on_changes_only_while_the_global_setting_is_on(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = Daemon(db, tmp_path / "home", _StubProvider(), workers_enabled=False)
    reloads = _record_reloads(daemon, monkeypatch)

    await daemon._watch_reload_tick()  # off by default: a changed file does nothing
    assert reloads == [] and daemon.reloader.reload_pending is False

    # Daemon-wide: a project-level value is stored but ignored.
    await repo.create_project(
        db,
        name="p",
        path=str(tmp_path),
        default_branch="main",
        config={"system": {"hot_reload_watch": True}},
    )
    await daemon._watch_reload_tick()
    assert reloads == [] and daemon.reloader.reload_pending is False

    # Turned on in the global settings at runtime: the next tick reloads, no restart needed.
    await save_global_config(db, {"system": {"hot_reload_watch": True}})
    await daemon._watch_reload_tick()
    assert reloads == [False]

    # While a task runs it defers instead of reloading under it.
    daemon.orchestrator._cancel_events["busy"] = asyncio.Event()
    await daemon._watch_reload_tick()
    assert reloads == [False] and daemon.reloader.reload_pending is True

    # Turned off again: changes are ignored once more.
    daemon.orchestrator._cancel_events.clear()
    daemon.reloader.reload_pending = False
    await save_global_config(db, {"system": {"hot_reload_watch": False}})
    await daemon._watch_reload_tick()
    assert reloads == [False]


async def test_a_pending_manual_reload_runs_with_the_watcher_off(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = Daemon(db, tmp_path / "home", _StubProvider(), workers_enabled=False)
    reloads = _record_reloads(daemon, monkeypatch)

    daemon.request_reload(reason="manual")
    await daemon._watch_reload_tick()

    assert reloads == [False]
    assert daemon.reloader.reload_pending is False


async def test_reload_status_reports_whether_the_watcher_is_enabled(
    db: Database, tmp_path: Path
) -> None:
    daemon = Daemon(db, tmp_path / "home", _StubProvider(), workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)

    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        for enabled in (False, True):
            if enabled:
                res = await c.patch(
                    "/api/config/global", json={"config": {"system": {"hot_reload_watch": True}}}
                )
                assert res.status_code == 200, res.text
                assert res.json()["updated_projects"] == []  # global layer only
                glob = (await c.get("/api/config/global")).json()
                assert glob["system"]["hot_reload_watch"] is True
            assert (await reload_status_report(daemon))["watcher_enabled"] is enabled
            rest = await c.get("/api/system/reload-status")
            assert rest.status_code == 200 and rest.json()["watcher_enabled"] is enabled
            mcp = await call_mcp_tool(daemon, "conclave_get_reload_status", {})
            assert mcp["watcher_enabled"] is enabled
            assert mcp["reload_count"] == 0  # reading the status never reloads


# --- the daemon's router, kept across a reload ------------------------------------------------

# The daemon's router as the code with two engines (before Claude Code became the only one)
# defined it, reduced to what a dispatch runs. It is defined in the router module's namespace, as
# an earlier load of the module defined it, so its methods look up the names of the module's
# latest load, as they do after an in-place reload.
_ROUTER_OF_TWO_ENGINES = """
class EngineRouter:
    def __init__(self, default):
        self.default = default

    async def run_agent(
        self, *, profile, prompt, timeout_seconds, cwd=None, on_chunk=None, cancel_event=None
    ):
        engine, model = resolve_engine(profile.model, self.default)
        if engine == Engine.opencode:
            raise AssertionError("dispatched to the removed engine")
        raise AssertionError("dispatched on the router of an earlier load")
"""


def _router_of_an_earlier_load() -> Provider:
    """The router a daemon started before Claude Code became the only engine still holds after
    the reload that brought that change in: every reload keeps ``Daemon.provider``."""
    namespace: dict[str, Any] = {}
    exec(_ROUTER_OF_TWO_ENGINES, vars(router_module), namespace)
    router: Provider = namespace["EngineRouter"]("opencode")
    return router


def _claude_code_profile() -> ResolvedProfile:
    return ResolvedProfile(
        name="claude-code", arg_mode=ArgMode.flag, model="claude-code/claude-opus-5-5"
    )


async def test_a_router_an_earlier_load_built_is_replaced_by_one_of_the_latest_load() -> None:
    kept = _router_of_an_earlier_load()
    # Its own methods run the old routing against the module's new names: every dispatch fails.
    with pytest.raises(TypeError, match="resolve_engine"):
        await kept.run_agent(profile=_claude_code_profile(), prompt="p", timeout_seconds=5)

    successor = current_router(kept)

    assert type(successor) is router_module.EngineRouter
    assert current_router(successor) is successor
    stub = _StubProvider()
    assert current_router(stub) is stub


async def test_dispatches_after_a_hot_reload_run_on_a_router_of_the_reloaded_code(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reload after a self-merge keeps ``Daemon.provider``, which the code before it built,
    and builds the new orchestrators with it: their dispatches and the daemon's own still run, on
    a router of the reloaded code."""
    kept = _router_of_an_earlier_load()
    daemon = Daemon(db, tmp_path / "home", kept, workers_enabled=False)
    create_app(daemon, manage_lifecycle=False)
    # Its Claude Code workers run on the host (faked below): the reload restores the shipped
    # built-in of execution.sandbox_claude_code, which the suite turns off.
    project = await repo.create_project(
        db,
        name="demo",
        path=str(tmp_path),
        default_branch="main",
        config={"execution": {"sandbox_claude_code": False}},
    )

    assert (await daemon.reload_now())["reloaded"] is True
    assert daemon.provider is kept
    assert daemon.orchestrator._provider is kept
    assert daemon.planning_orchestrator._provider is kept

    # The reloaded Claude Code provider, faked: no CLI runs.
    claude_cli = importlib.import_module("conclave.providers.claude_cli")
    models: list[str | None] = []
    units = {"units": [{"title": t, "request": f"do {t}"} for t in ("one", "two")]}

    async def run_agent(
        self: Any,
        *,
        profile: ResolvedProfile,
        prompt: str,
        timeout_seconds: int,
        cwd: Path | None = None,
        on_chunk: OnChunk | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AgentResult:
        models.append(profile.model)
        return AgentResult(ok=True, text=f"```json\n{json.dumps(units)}\n```")

    monkeypatch.setattr(claude_cli.ClaudeCliProvider, "run_agent", run_agent)

    # The orchestrators' dispatches (a task's agents, a planning turn) ...
    for provider in (daemon.orchestrator._provider, daemon.planning_orchestrator._provider):
        result = await dispatch_with_quota(
            provider,
            daemon.quota_gate,
            profile=_claude_code_profile(),
            prompt="p",
            timeout_seconds=5,
            retry_minutes=1,
        )
        assert result.ok, result.error
    # ... and the daemon's own (a swarm's planner, through an AgentRunner of daemon.provider).
    swarm = await daemon.launch_swarm(project.id, prompt="split this")

    assert swarm["count"] == 2
    assert models == ["claude-opus-5-5"] * 3
