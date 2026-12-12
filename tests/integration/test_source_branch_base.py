"""A reviewed branch (``source_branch``) is compared against the LOCAL target first."""

from __future__ import annotations

from pathlib import Path

from fake_provider import FakeProvider

from conclave.bootstrap import seed_global_defaults
from conclave.db import Database, TaskState
from conclave.db import repositories as repo
from conclave.engine.gitio import run_git
from conclave.runtime import Daemon


def test_the_local_target_comes_first() -> None:
    from conclave.engine.orchestrator import _target_refs

    assert _target_refs("main") == ("main", "origin/main")
    assert _target_refs("origin/main") == ("origin/main",)


async def _git(path: Path, *args: str) -> str:
    rc, out = await run_git(path, *args)
    assert rc == 0, out
    return out.strip()


async def test_a_reviewed_branch_shows_only_its_own_change_when_the_target_is_ahead_of_origin(
    db: Database, tmp_path: Path
) -> None:
    """Conclave merges locally, so the local target runs ahead of ``origin/``. A branch cut from
    the local target was compared against ``origin/<target>`` first, and its review showed the
    earlier merged work as its own change (Run 5b, the architect's point on R1)."""
    path = tmp_path / "repo"
    path.mkdir()
    await _git(path, "init", "-b", "main")
    await _git(path, "config", "user.email", "dev@example.com")
    await _git(path, "config", "user.name", "Dev")
    (path / "README.md").write_text("# demo\n")
    await _git(path, "add", "-A")
    await _git(path, "commit", "-m", "initial")
    # origin/main stays at the first commit; the local main moves on (an earlier merged task).
    await _git(path, "update-ref", "refs/remotes/origin/main", "HEAD")
    (path / "earlier_merged.py").write_text("x = 1\n")
    await _git(path, "add", "-A")
    await _git(path, "commit", "-m", "an earlier merged task")
    await _git(path, "checkout", "-q", "-b", "feature")
    (path / "pr_feature.py").write_text("def calc():\n    return 42\n")
    await _git(path, "add", "-A")
    await _git(path, "commit", "-m", "feat: add pr_feature")
    await _git(path, "checkout", "-q", "main")

    await seed_global_defaults(db)
    daemon = Daemon(db, tmp_path / "home", FakeProvider(), workers_enabled=False)
    project = await repo.create_project(
        db, name="p", path=str(path), default_branch="main",
        config={"execution": {"allow_no_test_command": True}},
    )
    task = await repo.create_task(
        db, project_id=project.id, title="Review feature", request="Review pr_feature.py",
        state=TaskState.approved, source_branch="feature",
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None and claimed.id == task.id
    await daemon.orchestrator.process_task(claimed)

    rows = await db.fetchall(
        "SELECT diff_stat FROM attempts WHERE task_id = ? ORDER BY started_at", (task.id,)
    )
    # Only pr_feature.py (2 lines), not earlier_merged.py as well.
    assert rows[0]["diff_stat"] == "1 file(s), +2/-0"


async def _repo_with_feature(path: Path, feature: dict[str, str | None]) -> None:
    """A repository whose main has ``tests/test_calc.py`` and whose branch ``feature`` changes
    *feature* (path -> new text, or None to delete) on top of it."""
    path.mkdir()
    await _git(path, "init", "-b", "main")
    await _git(path, "config", "user.email", "dev@example.com")
    await _git(path, "config", "user.name", "Dev")
    (path / "tests").mkdir()
    (path / "tests" / "test_calc.py").write_text(
        "def test_adds():\n    assert 1 + 1 == 2\n\n\n"
        "def test_subtracts():\n    assert 2 - 1 == 1\n"
    )
    await _git(path, "add", "-A")
    await _git(path, "commit", "-m", "initial")
    await _git(path, "checkout", "-q", "-b", "feature")
    for name, text in feature.items():
        if text is None:
            (path / name).unlink()
        else:
            (path / name).write_text(text)
    await _git(path, "add", "-A")
    await _git(path, "commit", "-m", "the reviewed change")
    await _git(path, "checkout", "-q", "main")


async def _review(db: Database, tmp_path: Path, provider: FakeProvider, **config: object) -> str:
    await seed_global_defaults(db)
    daemon = Daemon(db, tmp_path / "home", provider, workers_enabled=False)
    project = await repo.create_project(
        db, name="p", path=str(tmp_path / "repo"), default_branch="main", config=dict(config),
    )
    task = await repo.create_task(
        db, project_id=project.id, title="Review feature", request="Review the feature branch",
        state=TaskState.approved, source_branch="feature", use_planner=False,
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None and claimed.id == task.id
    await daemon.orchestrator.process_task(claimed)
    return task.id


async def test_a_reviewed_branchs_own_failures_are_never_shown_as_pre_existing(
    db: Database, tmp_path: Path
) -> None:
    """The baseline runs at the commit the reviewed change is measured against, not on the
    change: a failure the branch brings is the branch's, never "pre-existing"."""
    await _repo_with_feature(tmp_path / "repo", {"broken.flag": "the change breaks the tests\n"})
    provider = FakeProvider()
    task_id = await _review(
        db, tmp_path, provider,
        execution={
            "baseline_test_command": (
                "if [ -e broken.flag ]; then echo 'FAILED test_flag: broken.flag'; exit 1; fi"
            )
        },
        agent_overrides={"developer": {"max_retries": 1}},
    )

    reviews = [p for p in provider.prompts if "Review the changes made for this task" in p]
    assert reviews, "no reviewer ran"
    assert not any("PRE-EXISTING TEST FAILURES" in p for p in reviews)
    # The reviewers read the change itself: the worktree went back to it after the baseline.
    assert all("broken.flag" in p for p in reviews)
    rows = await db.fetchall("SELECT output FROM baselines")
    assert [row["output"] for row in rows] == [""]
    task = await repo.get_task(db, task_id)
    assert task is not None and task.state is not TaskState.in_progress


async def test_a_review_only_flow_flags_a_reviewed_branch_that_deletes_tests(
    db: Database, tmp_path: Path
) -> None:
    """No developer, a source branch: the change under review is the branch's, so the
    test-integrity check runs on it and its findings reach the reviewers."""
    from conclave.config import workflow_templates

    full = workflow_templates()["fast_track"].model_dump(mode="json")
    kept = {"reviewer", "gate"}
    review_only = {
        **full,
        "nodes": [n for n in full["nodes"] if n["id"] in kept],
        "edges": [e for e in full["edges"] if e["source"] in kept and e["target"] in kept],
    }
    await _repo_with_feature(tmp_path / "repo", {"tests/test_calc.py": None})
    provider = FakeProvider()
    task_id = await _review(
        db, tmp_path, provider, workflow=review_only,
        execution={"baseline_test_command": "echo ok"},
    )

    events = await repo.list_events(db, task_id=task_id)
    flagged = [e for e in events if e.type == "test_integrity.flagged"]
    assert len(flagged) == 1, [e.type for e in events]
    assert "tests/test_calc.py" in str(flagged[0].payload["findings"])
    dispatched = [e.payload.get("node_id") for e in events if e.type == "agent.dispatched"]
    assert "developer" not in dispatched
    reviews = [p for p in provider.prompts if "Review the changes made for this task" in p]
    assert reviews and all("TEST INTEGRITY" in p for p in reviews)
