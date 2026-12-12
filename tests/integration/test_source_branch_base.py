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
