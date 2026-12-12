"""End-to-end tests for the Bug-Fixer reproduction gate (``reproduce_bug``).

The gate proves a discovered candidate by running its synthesized test against a clean throwaway
worktree at the unfixed checkpoint and DEMANDING a real assertion failure. These tests exercise
the gate through its real plumbing — a throwaway git repo, the shared :class:`WorktreeManager`,
and :func:`run_tests` driving REAL ``pytest`` over a tiny written test file (the "write a real
failing file" option) — so every classification path is proven against actual behaviour, not a
stubbed gate:

* (a) a test that fails on the unfixed code  → ``reproduced`` (+ pinned path/body/hash).
* (b) a test that passes on the unfixed code → ``dismissed_false_positive``.
* (c) an infra outcome (missing command)     → NEITHER reproduced nor dismissed.
* (d) a path the bf-repro-pathguard rejects   → short-circuits before any worktree or write.

Plus the heightened-scrutiny route (a covered-behaviour change is held for a human) and the
eligibility guard (only a ``discovered`` candidate is acted on). All deterministic and LLM-free.
"""

from __future__ import annotations

import asyncio
import hashlib
import shlex
import sys
from pathlib import Path

import pytest

from conclave.config import ConclaveConfig
from conclave.db import BugCandidate, BugStatus, Database, EventRow, Project
from conclave.db import repositories as repo
from conclave.engine import ReproOutcome, ReproTest, WorktreeManager, reproduce_bug
from conclave.engine import repro_gate as repro_gate_mod
from conclave.engine.gate import GateResult
from conclave.engine.gitio import run_git
from conclave.events import EventBus, EventType
from waits import wait_until, within

_FAILING = "def test_repro_target() -> None:\n    assert 1 == 2\n"
_PASSING = "def test_repro_target() -> None:\n    assert 1 == 1\n"
_REPRO_PATH = "tests/repro/test_target.py"


async def _init_repo(path: Path) -> None:
    """A throwaway git repo on ``main`` with a single commit — the unfixed checkpoint."""
    path.mkdir(parents=True, exist_ok=True)
    await run_git(path, "init", "-b", "main")
    await run_git(path, "config", "user.email", "test@example.com")
    await run_git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("# test repo\n")
    await run_git(path, "add", "-A")
    await run_git(path, "commit", "-m", "initial commit")


async def _make(
    db: Database, tmp_path: Path
) -> tuple[Project, ConclaveConfig, WorktreeManager, BugCandidate]:
    """Stand up a repo + project + a fresh ``discovered`` candidate, and a WorktreeManager."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main"
    )
    config = ConclaveConfig()  # execution.target_branch defaults to "main"
    wm = WorktreeManager(repo_path, tmp_path / "home" / "projects" / project.id / "worktrees")
    candidate = await repo.create_bug_candidate(
        db,
        project_id=project.id,
        fingerprint="fp-1",
        claim="f returns the wrong value for empty input",
        file="src/app.py",
        symbol="f",
        region="src",
    )
    return project, config, wm, candidate


def _pytest_command(repro_path: str) -> str:
    """Run JUST the repro test with the same interpreter running this suite.

    ``sys.executable`` guarantees the subprocess interpreter has pytest installed; the throwaway
    worktree carries no pytest config, so the run is independent of this project's settings.
    """
    return (
        f"{shlex.quote(sys.executable)} -m pytest "
        f"{shlex.quote(repro_path)} -p no:cacheprovider -q"
    )


def _events(rows: list[EventRow], event_type: EventType) -> list[EventRow]:
    return [e for e in rows if e.type == event_type]


# --- (a) fail-on-unfixed → reproduced ---------------------------------------


async def test_failing_test_reproduces_and_pins(db: Database, tmp_path: Path) -> None:
    """A test that genuinely fails on the unfixed code advances the candidate to ``reproduced``.

    REAL pytest over a written ``assert 1 == 2`` file yields a real assertion failure; the gate
    pins the proven path/body and a SHA-256 of the body (bf-integrity-repro-pin) and announces
    exactly one ``bug.reproduced``.
    """
    project, config, wm, candidate = await _make(db, tmp_path)
    bus = EventBus(db)
    repro = ReproTest(path=_REPRO_PATH, body=_FAILING)

    result = await reproduce_bug(
        db, bus, project, config, candidate, repro,
        wm=wm, test_command=_pytest_command(_REPRO_PATH),
    )

    assert result.outcome is ReproOutcome.reproduced
    assert result.candidate.status is BugStatus.reproduced
    # The proven artifact is pinned: vetted path, verbatim body, and a body hash for re-verify.
    assert result.candidate.repro_test_path == _REPRO_PATH
    assert result.candidate.repro_test_body == _FAILING
    assert result.candidate.repro_test_hash == hashlib.sha256(_FAILING.encode("utf-8")).hexdigest()

    # The persisted row matches what the gate returned.
    stored = await repo.get_bug_candidate(db, candidate.id)
    assert stored is not None and stored.status is BugStatus.reproduced
    assert stored.repro_test_hash == result.candidate.repro_test_hash

    # Exactly one bug.reproduced, carrying the path + hash but never the body.
    events = await repo.list_events(db, project_id=project.id)
    reproduced = _events(events, EventType.bug_reproduced)
    assert len(reproduced) == 1
    assert reproduced[0].payload["candidate_id"] == candidate.id
    assert reproduced[0].payload["repro_test_path"] == _REPRO_PATH
    assert reproduced[0].payload["repro_test_hash"] == result.candidate.repro_test_hash
    assert "body" not in reproduced[0].payload

    # The throwaway worktree is cleaned up and the operator's checkout was never touched.
    assert not wm.path_for(f"repro-{candidate.id}").exists()
    assert not (Path(project.path) / _REPRO_PATH).exists()


# --- (b) pass-on-unfixed → dismissed ----------------------------------------


async def test_passing_test_dismisses_as_false_positive(db: Database, tmp_path: Path) -> None:
    """A test that already PASSES on the unfixed code dismisses the claim as a false positive."""
    project, config, wm, candidate = await _make(db, tmp_path)
    bus = EventBus(db)
    repro = ReproTest(path=_REPRO_PATH, body=_PASSING)

    result = await reproduce_bug(
        db, bus, project, config, candidate, repro,
        wm=wm, test_command=_pytest_command(_REPRO_PATH),
    )

    assert result.outcome is ReproOutcome.dismissed
    assert result.candidate.status is BugStatus.dismissed_false_positive
    # No reproduction was proven, so nothing is pinned.
    assert result.candidate.repro_test_path is None
    assert result.candidate.repro_test_hash is None

    events = await repo.list_events(db, project_id=project.id)
    assert len(_events(events, EventType.bug_dismissed)) == 1
    assert _events(events, EventType.bug_reproduced) == []
    assert not wm.path_for(f"repro-{candidate.id}").exists()


# --- (c) infra outcome → neither --------------------------------------------


async def test_infra_outcome_is_neither(db: Database, tmp_path: Path) -> None:
    """A missing test command is infra noise (127), not proof — the candidate is untouched.

    The body WOULD fail (``assert 1 == 2``), proving the gate never mistakes a toolchain failure
    for a reproduction even when the test itself would have failed.
    """
    project, config, wm, candidate = await _make(db, tmp_path)
    bus = EventBus(db)
    repro = ReproTest(path=_REPRO_PATH, body=_FAILING)

    result = await reproduce_bug(
        db, bus, project, config, candidate, repro,
        wm=wm, test_command="conclave-nonexistent-cmd-xyzzy",
    )

    assert result.outcome is ReproOutcome.infra
    # No transition: still discovered, nothing pinned.
    assert result.candidate.status is BugStatus.discovered
    stored = await repo.get_bug_candidate(db, candidate.id)
    assert stored is not None and stored.status is BugStatus.discovered
    assert stored.repro_test_path is None

    events = await repo.list_events(db, project_id=project.id)
    assert _events(events, EventType.bug_reproduced) == []
    assert _events(events, EventType.bug_dismissed) == []
    assert not wm.path_for(f"repro-{candidate.id}").exists()


# --- (d) path-guard rejection short-circuits before any write ---------------


async def test_pathguard_rejection_short_circuits_before_any_write(
    db: Database, tmp_path: Path
) -> None:
    """A traversal path is rejected BEFORE any worktree is created or any file is written."""
    project, config, wm, candidate = await _make(db, tmp_path)
    bus = EventBus(db)
    # Constructed directly (bypassing parse_repro_test) to exercise the gate's defense-in-depth
    # re-validation: a path that escapes the worktree must sink the run before it touches disk.
    repro = ReproTest(path="../../../etc/test_evil.py", body=_FAILING)

    result = await reproduce_bug(
        db, bus, project, config, candidate, repro,
        wm=wm, test_command=_pytest_command(_REPRO_PATH),
    )

    assert result.outcome is ReproOutcome.rejected
    assert result.candidate.status is BugStatus.discovered  # untouched
    # Short-circuited before WorktreeManager.create ran: no worktree, no worktrees root at all.
    assert not wm.path_for(f"repro-{candidate.id}").exists()
    assert not (tmp_path / "home").exists()

    events = await repo.list_events(db, project_id=project.id)
    assert _events(events, EventType.bug_reproduced) == []
    assert _events(events, EventType.bug_dismissed) == []


# --- heightened scrutiny: covered-behaviour change → needs a human ----------


async def test_covered_behavior_change_is_declined_not_auto_reproduced(
    db: Database, tmp_path: Path
) -> None:
    """A genuine failure that asserts a covered-behaviour change routes to a human, not a fix."""
    project, config, wm, candidate = await _make(db, tmp_path)
    bus = EventBus(db)
    repro = ReproTest(path=_REPRO_PATH, body=_FAILING)

    result = await reproduce_bug(
        db, bus, project, config, candidate, repro,
        wm=wm, test_command=_pytest_command(_REPRO_PATH),
        asserts_covered_behavior_change=True,
    )

    assert result.outcome is ReproOutcome.declined
    assert result.candidate.status is BugStatus.declined_needs_human
    assert result.candidate.decline_reason  # a human-handoff note rides along
    # Not auto-reproduced and not pinned — a human confirms it first.
    assert result.candidate.repro_test_path is None

    events = await repo.list_events(db, project_id=project.id)
    assert len(_events(events, EventType.bug_declined)) == 1
    assert _events(events, EventType.bug_reproduced) == []


# --- eligibility guard ------------------------------------------------------


async def test_non_discovered_candidate_is_ineligible(db: Database, tmp_path: Path) -> None:
    """The gate only acts on a ``discovered`` candidate; anything else is a no-op."""
    project, config, wm, candidate = await _make(db, tmp_path)
    # Park the candidate so it is no longer in the actionable `discovered` state.
    deferred = await repo.transition_bug_status(db, candidate.id, BugStatus.deferred)
    assert deferred.status is BugStatus.deferred
    bus = EventBus(db)
    repro = ReproTest(path=_REPRO_PATH, body=_FAILING)

    result = await reproduce_bug(
        db, bus, project, config, deferred, repro,
        wm=wm, test_command=_pytest_command(_REPRO_PATH),
    )

    assert result.outcome is ReproOutcome.ineligible
    stored = await repo.get_bug_candidate(db, candidate.id)
    assert stored is not None and stored.status is BugStatus.deferred  # untouched
    assert not wm.path_for(f"repro-{candidate.id}").exists()
    events = await repo.list_events(db, project_id=project.id)
    assert _events(events, EventType.bug_reproduced) == []


# --- cancellation -------------------------------------------------------------


async def _assert_untouched(db: Database, project: Project, candidate: BugCandidate) -> None:
    """No transition, no pin, and none of the gate's bug events."""
    stored = await repo.get_bug_candidate(db, candidate.id)
    assert stored is not None and stored.status is BugStatus.discovered
    assert stored.repro_test_path is None
    events = await repo.list_events(db, project_id=project.id)
    for event_type in (EventType.bug_reproduced, EventType.bug_dismissed, EventType.bug_declined):
        assert _events(events, event_type) == []


async def test_cancel_stops_the_running_gate_without_a_retry(
    db: Database, tmp_path: Path
) -> None:
    """A cancel during the gate kills its command at once; no retry runs, nothing transitions."""
    project, config, wm, candidate = await _make(db, tmp_path)
    runs = tmp_path / "runs.txt"
    command = f"echo run >> {shlex.quote(runs.as_posix())}; sleep 300"
    cancel = asyncio.Event()
    gate = asyncio.create_task(
        reproduce_bug(
            db, EventBus(db), project, config, candidate,
            ReproTest(path=_REPRO_PATH, body=_FAILING),
            wm=wm, test_command=command, timeout_seconds=600, cancel_event=cancel,
        )
    )
    await wait_until(runs.exists, "the gate command never started")

    cancel.set()
    # Far below the command's 300 s and the gate's 600 s timeout: it was stopped, not waited for.
    result = await within(gate, "the cancelled gate never returned")

    assert result.outcome is ReproOutcome.infra
    assert result.candidate.status is BugStatus.discovered
    assert runs.read_text().splitlines() == ["run"]  # the one run, and no retry
    await _assert_untouched(db, project, candidate)
    assert not wm.path_for(f"repro-{candidate.id}").exists()
    logs = [e.payload for e in await repo.list_events(db, project_id=project.id) if e.type == "log"]
    assert {"stage": "repro/gate", "message": "repro gate cancelled",
            "candidate_id": candidate.id} in logs


async def test_cancelled_before_the_gate_runs_nothing(db: Database, tmp_path: Path) -> None:
    project, config, wm, candidate = await _make(db, tmp_path)
    runs = tmp_path / "runs.txt"
    cancel = asyncio.Event()
    cancel.set()

    result = await reproduce_bug(
        db, EventBus(db), project, config, candidate,
        ReproTest(path=_REPRO_PATH, body=_FAILING),
        wm=wm, test_command=f"echo run >> {shlex.quote(runs.as_posix())}", cancel_event=cancel,
    )

    assert result.outcome is ReproOutcome.infra
    assert not runs.exists()
    assert not (tmp_path / "home").exists()  # no worktree was created
    await _assert_untouched(db, project, candidate)


async def test_no_infra_retry_starts_once_cancelled(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An infra outcome buys a retry, but not once the cycle was cancelled meanwhile."""
    project, config, wm, candidate = await _make(db, tmp_path)
    cancel = asyncio.Event()
    calls: list[str | None] = []

    async def _timed_out_then_cancelled(
        worktree: Path, command: str | None, **kwargs: object
    ) -> GateResult:
        calls.append(command)
        cancel.set()
        return GateResult(passed=False, exit_code=124, output="timed out", outcome="timed_out")

    monkeypatch.setattr(repro_gate_mod, "run_tests", _timed_out_then_cancelled)

    result = await reproduce_bug(
        db, EventBus(db), project, config, candidate,
        ReproTest(path=_REPRO_PATH, body=_FAILING),
        wm=wm, test_command="pytest -q", cancel_event=cancel,
    )

    assert calls == ["pytest -q"]
    assert result.outcome is ReproOutcome.infra
    await _assert_untouched(db, project, candidate)
    assert not wm.path_for(f"repro-{candidate.id}").exists()


async def test_the_setup_command_provisions_the_throwaway_worktree(
    db: Database, tmp_path: Path
) -> None:
    """The project's setup command runs in the repro worktree before its test: a test command
    that runs from what the setup installs (``.venv/bin/python``) reproduces instead of finding
    no command (it was ``missing_command``, so a bug sweep never got past its candidates)."""
    project, config, wm, candidate = await _make(db, tmp_path)
    setup = f"mkdir -p .venv/bin && ln -s {shlex.quote(sys.executable)} .venv/bin/python"
    command = f".venv/bin/python -m pytest -q {shlex.quote(_REPRO_PATH)}"

    without = await reproduce_bug(
        db, EventBus(db), project, config, candidate, ReproTest(path=_REPRO_PATH, body=_FAILING),
        wm=wm, test_command=command,
    )
    assert without.outcome is ReproOutcome.infra

    result = await reproduce_bug(
        db, EventBus(db), project, config, candidate, ReproTest(path=_REPRO_PATH, body=_FAILING),
        wm=wm, test_command=command, setup_command=setup,
    )
    assert result.outcome is ReproOutcome.reproduced
    assert not wm.path_for(f"repro-{candidate.id}").exists()


async def test_a_failed_setup_is_infra_and_says_why(db: Database, tmp_path: Path) -> None:
    project, config, wm, candidate = await _make(db, tmp_path)
    result = await reproduce_bug(
        db, EventBus(db), project, config, candidate, ReproTest(path=_REPRO_PATH, body=_FAILING),
        wm=wm, test_command=_pytest_command(_REPRO_PATH),
        setup_command="echo no index here >&2; exit 3",
    )
    assert result.outcome is ReproOutcome.infra
    stored = await repo.get_bug_candidate(db, candidate.id)
    assert stored is not None and stored.status is BugStatus.discovered
    logs = [e.payload for e in await repo.list_events(db, project_id=project.id)
            if e.type == EventType.log]
    assert any(
        p["stage"] == "repro/setup" and "exit 3" in p["message"] and "no index here" in p["message"]
        for p in logs
    )
    assert not wm.path_for(f"repro-{candidate.id}").exists()


@pytest.mark.parametrize(
    ("layout", "path", "expected"),
    [
        # tests/ is a package: each new folder under it must be one too.
        (["tests/__init__.py"], "tests/repro/test_x.py", ["tests/repro/__init__.py"]),
        (["tests/__init__.py"], "tests/repro/deep/test_x.py",
         ["tests/repro/__init__.py", "tests/repro/deep/__init__.py"]),
        # tests/ is a plain folder (rootdir-style): nothing to add.
        (["tests/test_a.py"], "tests/repro/test_x.py", []),
        # No new folder, or the test's top folder is new: nothing to add.
        (["tests/__init__.py", "tests/repro/x.txt"], "tests/repro/test_x.py", []),
        ([], "tests/repro/test_x.py", []),
        (["tests/__init__.py"], "tests/test_x.py", []),
    ],
)
def test_the_markers_a_new_test_folder_needs(
    tmp_path: Path, layout: list[str], path: str, expected: list[str]
) -> None:
    from conclave.engine.repro_gate import package_markers

    for rel in layout:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    assert package_markers(tmp_path, path) == expected


async def test_a_repro_under_a_package_tests_folder_is_a_package_too(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate's worktree gets the ``__init__.py`` a new folder under a package ``tests/`` needs,
    so the test is collected as the merged fix will be (Run 5: a merged ``tests/repro/`` without
    one broke a plain ``pytest`` of the whole repository)."""
    project, config, wm, candidate = await _make(db, tmp_path)
    worktree_seen: list[bool] = []

    async def _record(worktree: Path, *_a: object, **_k: object) -> GateResult:
        worktree_seen.append((worktree / "tests" / "repro" / "__init__.py").is_file())
        return GateResult(passed=False, exit_code=1, output="AssertionError", outcome="failed")

    repo_path = Path(project.path)
    (repo_path / "tests").mkdir(exist_ok=True)
    (repo_path / "tests" / "__init__.py").write_text("")
    for args in (("add", "-A"), ("commit", "-qm", "tests package")):
        rc, _ = await run_git(repo_path, *args)
        assert rc == 0
    monkeypatch.setattr(repro_gate_mod, "run_tests", _record)
    await reproduce_bug(
        db, EventBus(db), project, config, candidate,
        ReproTest(path="tests/repro/test_target.py", body=_FAILING),
        wm=wm, test_command="pytest",
    )
    assert worktree_seen == [True]
