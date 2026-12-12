"""End-to-end orchestrator tests against a throwaway git repo + fake provider."""

from __future__ import annotations

import asyncio
import shlex
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fake_provider import FakeProvider
from httpx import ASGITransport

from conclave.bootstrap import seed_global_defaults
from conclave.config import load_project_config, resolve_project_config
from conclave.db import CheckpointStatus, Database, Task, TaskState
from conclave.db import repositories as repo
from conclave.engine import Orchestrator, run_git
from conclave.engine.gate import GateResult
from conclave.engine.orchestrator import (
    _SHARED_WORKTREE_RULE,
    _VERDICT_REMINDER,
    _check_budget,
)
from conclave.engine.project_rules import ProjectRules
from conclave.engine.runner import AgentRunner
from conclave.events import EventBus
from conclave.mcp.tools import call_mcp_tool
from conclave.providers import AgentResult, OnChunk, ResolvedProfile
from conclave.runtime import Daemon, ProjectWorker
from conclave.web import create_app
from waits import wait_until, within

# Execution settings for tests about stages other than the green gate: their throwaway repos have
# no test suite, so they run without a test command deliberately (else no_test_command fails them).
_UNGATED_EXECUTION = {"target_branch": "main", "allow_no_test_command": True}
# For tests that exercise the merge itself: auto_merge is off by default.
_MERGING_EXECUTION = {**_UNGATED_EXECUTION, "auto_merge": True}

async def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    await run_git(path, "init", "-b", "main")
    await run_git(path, "config", "user.email", "test@example.com")
    await run_git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("# test repo\n")
    await run_git(path, "add", "-A")
    await run_git(path, "commit", "-m", "initial commit")


async def _attach_ungated(client: httpx.AsyncClient, repo_path: Path) -> str:
    """Attach *repo_path* over REST with :data:`_UNGATED_EXECUTION`; return the project id."""
    created = await client.post(
        "/api/projects", json={"name": "t", "path": str(repo_path), "default_branch": "main"}
    )
    assert created.status_code == 200
    project_id = str(created.json()["id"])
    patched = await client.patch(
        f"/api/projects/{project_id}/config", json={"config": {"execution": _UNGATED_EXECUTION}}
    )
    assert patched.status_code == 200
    return project_id


async def _task_state_in(client: httpx.AsyncClient, task_id: str, *states: str) -> str:
    """Wait until the task's state, as REST reports it, is one of *states*; return it."""

    async def current() -> str | None:
        state: str = (await client.get(f"/api/tasks/{task_id}")).json()["state"]
        return state if state in states else None

    return await wait_until(current, f"task {task_id} never reached {' or '.join(states)}")


async def _worktree_paths(repo_path: Path) -> set[Path]:
    """Return the resolved worktree paths git reports for *repo_path*."""
    code, out = await run_git(repo_path, "worktree", "list", "--porcelain")
    assert code == 0, out
    return {
        Path(line.removeprefix("worktree ")).resolve()
        for line in out.splitlines()
        if line.startswith("worktree ")
    }


def _install_pre_commit_hook(repo_path: Path, script: str) -> None:
    hook = repo_path / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(script)
    hook.chmod(0o755)


class _EmptyReviewerProvider:
    """Provider whose every dispatch comes back empty (simulated backend outage).

    Used to drive ``_review`` directly so each reviewer falls back to a non-blocking
    'unknown' (ENG-4) while the all-'unknown' round still fails the attempt (ENG-3).
    """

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
        return AgentResult(ok=False, text="", error="backend unavailable")


async def test_happy_path_commits_and_merges(db: Database, tmp_path: Path) -> None:
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _MERGING_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    done = await repo.get_task(db, task.id)
    assert done is not None and done.state is TaskState.done

    code, out = await run_git(repo_path, "show", "main:FEATURE.txt")
    assert code == 0 and "done" in out

    verdicts = await repo.list_verdicts(db, task.id)
    assert {v.agent for v in verdicts} >= {"tester", "security", "reviewer"}
    assert all(v.verdict == "pass" for v in verdicts)

    types = {e.type for e in await repo.list_events(db, task_id=task.id)}
    assert {"task.started", "task.committed", "task.merged", "task.done"} <= types


async def test_default_settings_plan_every_task_and_leave_the_merge_to_a_human(
    db: Database, tmp_path: Path
) -> None:
    """Quality-first built-ins: even a short request is planned, and a green task ends done on
    its committed branch for a human to merge (auto_merge is off)."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": {"baseline_test_command": "echo ok"}},
    )
    request = "add a file"
    assert len(request) == 10
    task = await repo.create_task(
        db, project_id=project.id, request=request, state=TaskState.approved
    )
    provider = FakeProvider()
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    done = await repo.get_task(db, task.id)
    assert done is not None and done.state is TaskState.done
    assert done.result_summary == "completed in 1 attempt(s); merged=False"
    assert any("Produce a structured plan" in p for p in provider.prompts)
    assert done.plan == {"approach": "create the file", "files_to_touch": ["FEATURE.txt"]}
    types = {e.type for e in await repo.list_events(db, task_id=task.id)}
    assert {"plan.artifact", "task.committed", "task.done"} <= types
    assert "task.merged" not in types

    code, _ = await run_git(repo_path, "show", "main:FEATURE.txt")
    assert code != 0  # the target branch is untouched
    code, out = await run_git(repo_path, "show", f"conclave/{task.id}:FEATURE.txt")
    assert code == 0 and "done" in out


async def test_commit_rejected_by_pre_commit_hook_fails_task_and_preserves_work(
    db: Database, tmp_path: Path,
) -> None:
    """A pre-commit hook rejecting the commit must fail the task, not silently
    'merge' an empty branch and destroy the reviewed work."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    _install_pre_commit_hook(
        repo_path,
        "#!/bin/sh\n"
        f"echo '{'x' * 2000}' >&2\n"
        "echo 'pre-commit: lint rejected FEATURE.txt' >&2\n"
        "exit 1\n",
    )
    _, base = await run_git(repo_path, "rev-parse", "main")
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    child = await repo.create_task(
        db, project_id=project.id, request="child work", state=TaskState.approved,
        parent_task_id=task.id,
    )

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is False

    final = await repo.get_task(db, task.id)
    assert final is not None and final.state is TaskState.failed
    summary = final.result_summary or ""
    worktree_path = tmp_path / "home" / "projects" / project.id / "worktrees" / task.id
    assert summary.startswith("commit failed")
    assert "pre-commit: lint rejected FEATURE.txt" in summary
    assert str(worktree_path) in summary
    assert len(summary.split("\n", 1)[1]) <= 500

    events = await repo.list_events(db, task_id=task.id)
    fail_events = [e for e in events if e.type == "task.failed"]
    assert len(fail_events) == 1
    assert fail_events[0].payload.get("reason") == "commit_failed"
    event_types = {e.type for e in events}
    assert "task.committed" not in event_types
    assert "task.merged" not in event_types
    assert "task.done" not in event_types

    # No merge was attempted: main still points at the base commit without the file.
    _, main_now = await run_git(repo_path, "rev-parse", "main")
    assert main_now == base
    rc, _ = await run_git(repo_path, "show", "main:FEATURE.txt")
    assert rc != 0

    # The worktree and branch survive with the staged, uncommitted change intact.
    assert worktree_path.is_dir()
    assert worktree_path.resolve() in await _worktree_paths(repo_path)
    assert "done" in (worktree_path / "FEATURE.txt").read_text()
    _, porcelain = await run_git(worktree_path, "status", "--porcelain")
    assert "A  FEATURE.txt" in porcelain
    rc, branch_now = await run_git(repo_path, "rev-parse", f"conclave/{task.id}")
    assert rc == 0
    assert branch_now.strip() == base.strip()

    child_row = await repo.get_task(db, child.id)
    assert child_row is not None and child_row.state is TaskState.blocked


async def test_passing_pre_commit_hook_runs_and_commit_merges(
    db: Database, tmp_path: Path,
) -> None:
    """The success path still commits/merges, and hooks are executed (not bypassed)."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    marker = tmp_path / "hook_ran"
    _install_pre_commit_hook(
        repo_path,
        f"#!/bin/sh\necho ran >> '{marker}'\nexit 0\n",
    )
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _MERGING_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    done = await repo.get_task(db, task.id)
    assert done is not None and done.state is TaskState.done
    assert done.result_summary == "completed in 1 attempt(s); merged=True"
    code, out = await run_git(repo_path, "show", "main:FEATURE.txt")
    assert code == 0 and "done" in out
    assert marker.exists()

    event_types = {e.type for e in await repo.list_events(db, task_id=task.id)}
    assert {"task.committed", "task.merged"} <= event_types

    _, branches = await run_git(repo_path, "branch", "--list", f"conclave/{task.id}")
    assert f"conclave/{task.id}" not in branches
    worktree_path = tmp_path / "home" / "projects" / project.id / "worktrees" / task.id
    assert worktree_path.resolve() not in await _worktree_paths(repo_path)


async def test_nothing_to_commit_skips_commit_even_with_failing_hook(
    db: Database, tmp_path: Path,
) -> None:
    """The empty-status path never invokes commit, so a failing hook is irrelevant. A developer
    that changed nothing built nothing: the task is done with no changes, and nothing is merged
    (an empty merge would read as merged work), though auto-merge is on."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    _install_pre_commit_hook(repo_path, "#!/bin/sh\nexit 1\n")
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _MERGING_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="no-op change", state=TaskState.approved
    )
    orchestrator = Orchestrator(
        db, EventBus(db), FakeProvider(developer_writes=False), tmp_path / "home"
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    done = await repo.get_task(db, task.id)
    assert done is not None and done.state is TaskState.done
    assert done.result_summary == (
        "completed in 1 attempt(s); merged=False; no changes: the developer changed nothing, so "
        "nothing was committed or merged (read its verdicts for why)"
    )
    events = await repo.list_events(db, task_id=task.id)
    assert "task.merged" not in {e.type for e in events}
    (done_event,) = [e for e in events if e.type == "task.done"]
    assert done_event.payload == {"attempts": 1, "merged": False, "no_changes": True}


async def test_dispatch_emits_live_agent_output_events(db: Database, tmp_path: Path) -> None:
    """An agent dispatch whose provider streams via ``on_chunk`` emits at least one
    ``agent.output_chunk`` event on the bus, carrying the task_id, agent, and a text delta.

    This proves the runner wires a bounded ``on_chunk`` callback through to the provider and
    re-publishes the deltas as live events for the Live tab (not just coarse dispatch/result).
    """
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    config = load_project_config(project.config)
    runner = AgentRunner(db, EventBus(db), FakeProvider(), project.id, config)

    result = await runner.run(
        agent="developer",
        prompt="add a feature",
        task_id="task-stream-1",
        worktree=repo_path,
    )
    assert result.ok

    events = await repo.list_events(db, task_id="task-stream-1")
    output_events = [e for e in events if e.type == "agent.output_chunk"]
    assert output_events, "expected at least one agent.output_chunk live event"
    assert all(e.agent == "developer" for e in output_events)
    assert all(e.task_id == "task-stream-1" for e in output_events)
    # The streamed deltas reassemble the developer's output (newline-buffered + trailing flush).
    streamed = "".join(e.payload["text"] for e in output_events)
    assert "Implemented the change." in streamed
    assert "VERDICT: PASS" in streamed


async def test_green_gate_passes_after_developer_change(db: Database, tmp_path: Path) -> None:
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {"target_branch": "main", "baseline_test_command": "test -f FEATURE.txt"}
        },
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add feature", state=TaskState.approved
    )
    orchestrator = Orchestrator(
        db, EventBus(db), FakeProvider(developer_writes=True), tmp_path / "home"
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True
    done = await repo.get_task(db, task.id)
    assert done is not None and done.state is TaskState.done


async def test_failure_when_gate_never_green(db: Database, tmp_path: Path) -> None:
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {"target_branch": "main", "baseline_test_command": "test -f FEATURE.txt"},
            "agent_overrides": {"developer": {"max_retries": 2}},
        },
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add feature", state=TaskState.approved
    )
    # developer never writes the file => gate stays red => fail after retries
    orchestrator = Orchestrator(
        db, EventBus(db), FakeProvider(developer_writes=False), tmp_path / "home"
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is False

    failed = await repo.get_task(db, task.id)
    assert failed is not None and failed.state is TaskState.failed
    # the failed task branch was cleaned up
    _, branches = await run_git(repo_path, "branch", "--list", f"conclave/{task.id}")
    assert branches.strip() == ""


async def test_reviewer_edits_are_not_committed(db: Database, tmp_path: Path) -> None:
    # ENG-2: reviewers run with --dangerously-skip-permissions and *can* write to the
    # worktree, but only the reviewed tree may be gated/committed. With a tampering
    # reviewer, neither the stray file nor the clobbered content may survive into the
    # committed/merged tree, while the developer's change must.
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _MERGING_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    orchestrator = Orchestrator(
        db, EventBus(db), FakeProvider(reviewer_tampers=True), tmp_path / "home"
    )

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    done = await repo.get_task(db, task.id)
    assert done is not None and done.state is TaskState.done

    # The developer's content survives; the reviewer's clobber does not.
    code, out = await run_git(repo_path, "show", "main:FEATURE.txt")
    assert code == 0 and "done" in out and "tampered" not in out

    # The reviewer's stray file never entered the committed/merged tree.
    code, _ = await run_git(repo_path, "show", "main:STRAY_REVIEWER.txt")
    assert code != 0


async def test_a_reviewer_that_changes_the_shared_worktree_is_reported(
    db: Database, tmp_path: Path
) -> None:
    # Each reviewer clobbers the developer's tracked FEATURE.txt and creates STRAY_REVIEWER.txt
    # in the worktree it shares with the other reviewers and the gate: the attempt reports both
    # paths once, and the commit is still exactly the tree that was reviewed.
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _MERGING_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    orchestrator = Orchestrator(
        db, EventBus(db), FakeProvider(reviewer_tampers=True), tmp_path / "home"
    )

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    events = await repo.list_events(db, task_id=task.id)
    (modified,) = [e for e in events if e.type == "review.worktree_modified"]
    assert modified.payload == {
        "attempt": 1, "paths": ["FEATURE.txt", "STRAY_REVIEWER.txt"], "count": 2
    }
    checkpoints = await repo.list_task_checkpoints(db, task.id)
    (reviewed,) = [cp.git_tree_sha for cp in checkpoints if cp.node_id == "developer"]
    _, committed = await run_git(repo_path, "rev-parse", "main^{tree}")
    assert committed.strip() == reviewed


async def test_a_reviewer_change_never_reaches_the_next_attempts_previous_diff(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The check stages the worktree to compare it, then puts the reviewed tree back in the index,
    # which the next attempt reads its previous diff from.
    monkeypatch.setattr("conclave.engine.orchestrator._REVIEWER_RETRY_BACKOFF_S", 0.0)
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    fails = AgentResult(
        ok=True,
        text='```json\n{"verdict": "fail", "reason": "not yet", "evidence": []}\n```',
        model_reported="fake",
    )
    passes = AgentResult(
        ok=True,
        text='```json\n{"verdict": "pass", "reason": "ok", "evidence": []}\n```',
        model_reported="fake",
    )
    # The tester (first in turn) tampers, then security rejects attempt 1 and passes attempt 2.
    provider = FakeProvider(
        reviewer_tampers=True, replies={"reviewer:security": [fails, passes]}
    )
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    events = await repo.list_events(db, task_id=task.id)
    modified = [e.payload["attempt"] for e in events if e.type == "review.worktree_modified"]
    assert modified == [1, 2]
    retry = [p for p in provider.prompts if FakeProvider.role_of(p) == "developer"][1]
    prior = retry.split("YOUR IMMEDIATELY PRIOR DIFF:\n```diff\n", 1)[1]
    assert "+done" in prior
    assert "tampered" not in prior and "STRAY_REVIEWER" not in prior


@pytest.mark.parametrize("parallel", [False, True], ids=["sequential", "parallel"])
async def test_every_reviewer_prompt_keeps_the_shared_worktree_unchanged(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parallel: bool
) -> None:
    # The rule is Conclave's own text in every reviewer prompt, a mandatory reviewer's re-run
    # (its first reply had no verdict) included; reviewers that change nothing raise no event.
    monkeypatch.setattr("conclave.engine.orchestrator._REVIEWER_RETRY_BACKOFF_S", 0.0)
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": {**_UNGATED_EXECUTION, "parallel_reviewers": parallel}},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    prose = AgentResult(ok=True, text="It looks fine to me.", model_reported="fake")
    passes = AgentResult(
        ok=True,
        text='```json\n{"verdict": "pass", "reason": "ok", "evidence": []}\n```',
        model_reported="fake",
    )
    provider = FakeProvider(replies={"reviewer:security": [prose, passes]})
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    reviews = [p for p in provider.prompts if FakeProvider.role_of(p).startswith("reviewer:")]
    # The mandatory three, security twice, and the architect a new file brings in.
    assert sorted(FakeProvider.role_of(p) for p in reviews) == [
        "reviewer:architect",
        "reviewer:reviewer",
        "reviewer:security",
        "reviewer:security",
        "reviewer:tester",
    ]
    assert all(_SHARED_WORKTREE_RULE in p for p in reviews)
    (rerun,) = [p for p in reviews if _VERDICT_REMINDER in p]
    assert FakeProvider.role_of(rerun) == "reviewer:security"
    events = await repo.list_events(db, task_id=task.id)
    assert not [e for e in events if e.type == "review.worktree_modified"]


async def test_review_all_empty_reviewers_record_unknown_and_block(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ENG-4 + ENG-3: when every reviewer dispatch comes back empty (a backend outage),
    # _dispatch_reviewer exhausts its retries and each reviewer is recorded as a
    # NON-BLOCKING 'unknown' (source 'none'). The round as a whole still fails the attempt
    # (no usable PASS) so unvetted code is never merged — the all-'unknown' guard holds.
    monkeypatch.setattr("conclave.engine.orchestrator._REVIEWER_RETRY_BACKOFF_S", 0.0)
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    config = load_project_config(project.config)
    runner = AgentRunner(db, EventBus(db), _EmptyReviewerProvider(), project.id, config)
    orchestrator = Orchestrator(db, EventBus(db), _EmptyReviewerProvider(), tmp_path / "home")

    failed, feedback, review_timed_out = await orchestrator._review(
        runner, task, project.id, repo_path, "diff --git a/x.py b/x.py\n", 1, config, "",
        ProjectRules(), started=time.monotonic(), budget=0.0, diff_cmd="git diff --cached HEAD",
    )

    assert review_timed_out is False
    assert failed is True
    assert "REVIEW INCONCLUSIVE" in feedback

    verdicts = await repo.list_verdicts(db, task.id)
    assert {v.agent for v in verdicts} == {"tester", "security", "reviewer"}
    assert all(v.verdict == "unknown" and v.source == "none" for v in verdicts)


async def test_exception_mid_process_task_fails_task_and_cleans_worktree(
    db: Database, tmp_path: Path,
) -> None:
    """An unexpected exception after worktree creation must fail the task and
    remove the worktree — never strand a task in_progress or leak a worktree."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    orchestrator = Orchestrator(
        db, EventBus(db), FakeProvider(), tmp_path / "home"
    )

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None

    # Inject an exception mid-processing — simulates an unexpected runtime error
    # after the worktree has been created and the task is in_progress.
    async def _explode(*args: object, **kwargs: object) -> str:
        raise RuntimeError("injected failure")

    orchestrator._baseline = _explode  # type: ignore[method-assign]

    result = await orchestrator.process_task(claimed)
    assert result is False

    # Task must be failed, NOT stranded in_progress.
    final = await repo.get_task(db, task.id)
    assert final is not None
    assert final.state is TaskState.failed

    # Worktree must be cleaned up — the task's worktree path must not appear in
    # ``git worktree list`` output. The path is rooted at the orchestrator home.
    worktree_path = tmp_path / "home" / "projects" / project.id / "worktrees" / task.id
    assert worktree_path.resolve() not in await _worktree_paths(repo_path)


async def test_crash_recovery_returns_in_progress_to_approved(db: Database, tmp_path: Path) -> None:
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    await repo.create_task(db, project_id=project.id, request="x", state=TaskState.approved)
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None and claimed.state is TaskState.in_progress

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    recovered, reblocked = await orchestrator.recover(project.id)
    assert recovered == 1
    assert reblocked == 0
    again = await repo.get_task(db, claimed.id)
    assert again is not None and again.state is TaskState.approved


async def test_crash_recovery_reblocks_descendants(db: Database, tmp_path: Path) -> None:
    """Orchestrator-level recovery must re-block children of failed/blocked parents.

    After a simulated crash where a parent is ``failed`` and its child is ``approved``,
    calling ``orchestrator.recover()`` leaves the child ``blocked``, while a child of a
    ``done`` parent remains ``approved`` and is claimable.
    """
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )

    # A failed parent with an approved child — the vulnerable state.
    parent = await repo.create_task(
        db, project_id=project.id, request="parent", state=TaskState.approved,
    )
    await repo.set_task_state(db, parent.id, TaskState.failed)
    child = await repo.create_task(
        db, project_id=project.id, request="child", state=TaskState.approved,
        parent_task_id=parent.id,
    )

    # A done parent with an approved child — should stay claimable.
    done_parent = await repo.create_task(
        db, project_id=project.id, request="done-parent", state=TaskState.approved,
    )
    await repo.set_task_state(db, done_parent.id, TaskState.done)
    healthy = await repo.create_task(
        db, project_id=project.id, request="healthy", state=TaskState.approved,
        parent_task_id=done_parent.id,
    )

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    recovered, reblocked = await orchestrator.recover(project.id)

    # No in_progress tasks to recover.
    assert recovered == 0
    # The failed parent's approved child was blocked.
    assert reblocked == 1

    c = await repo.get_task(db, child.id)
    assert c is not None and c.state is TaskState.blocked

    # The healthy task with a done parent is unaffected.
    h = await repo.get_task(db, healthy.id)
    assert h is not None and h.state is TaskState.approved

    # Only the healthy task is claimable — the blocked child is skipped.
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert claimed.id == healthy.id
    assert await repo.claim_next_approved(db, project.id) is None


# --- Terminal-task notifications ----------------------------------------------


class _RecordingSink:
    """A NotificationSink test double that records every payload it receives."""

    def __init__(self) -> None:
        self.payloads: list[dict[str, object]] = []

    async def notify(self, payload: dict[str, object]) -> None:
        self.payloads.append(payload)


async def test_notification_fires_on_task_done(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful task fires the configured notification sink with a done payload."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": _UNGATED_EXECUTION,
            "notifications": {"webhook_url": "http://example.test/hook"},
        },
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )

    sink = _RecordingSink()
    from conclave.engine import orchestrator as orch_mod

    monkeypatch.setattr(orch_mod, "build_notification_sink", lambda _cfg: sink)

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    assert len(sink.payloads) == 1
    payload = sink.payloads[0]
    assert payload["event"] == "task.done"
    assert payload["state"] == "done"
    assert payload["task_id"] == task.id
    assert payload["project_id"] == project.id


async def test_notification_fires_on_task_failed(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed task fires the notification sink with a failed payload + summary."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {"target_branch": "main", "baseline_test_command": "test -f FEATURE.txt"},
            "agent_overrides": {"developer": {"max_retries": 1}},
            "notifications": {"webhook_url": "http://example.test/hook"},
        },
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add feature", state=TaskState.approved,
    )

    sink = _RecordingSink()
    from conclave.engine import orchestrator as orch_mod

    monkeypatch.setattr(orch_mod, "build_notification_sink", lambda _cfg: sink)

    # Developer never writes the file => gate stays red => fail.
    orchestrator = Orchestrator(
        db, EventBus(db), FakeProvider(developer_writes=False), tmp_path / "home"
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is False

    assert len(sink.payloads) == 1
    payload = sink.payloads[0]
    assert payload["event"] == "task.failed"
    assert payload["state"] == "failed"
    assert payload["task_id"] == task.id
    assert "failed" in str(payload["result_summary"])


async def test_no_notification_when_unconfigured(
    db: Database, tmp_path: Path,
) -> None:
    """With no webhook_url, no sink is built and a completed task fires nothing.

    Uses the REAL build_notification_sink (not a fake), so this proves the default-off
    behaviour end-to-end: build_notification_sink returns None and _notify_terminal is a
    no-op. A successful run with no notifications config must not raise.
    """
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    # Real sink factory returns None for this config — the run completes cleanly.
    assert await orchestrator.process_task(claimed) is True


async def test_notification_failure_does_not_affect_task(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sink that raises must not change the task outcome — notifications are best-effort."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": _UNGATED_EXECUTION,
            "notifications": {"webhook_url": "http://example.test/hook"},
        },
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )

    class _ExplodingSink:
        async def notify(self, payload: dict[str, object]) -> None:
            raise RuntimeError("webhook delivery exploded")

    from conclave.engine import orchestrator as orch_mod

    monkeypatch.setattr(orch_mod, "build_notification_sink", lambda _cfg: _ExplodingSink())

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    # The exploding sink is swallowed — the task still completes successfully.
    assert await orchestrator.process_task(claimed) is True

    done = await repo.get_task(db, task.id)
    assert done is not None and done.state is TaskState.done


# --- Post-mortem on failure ---------------------------------------------------


async def test_post_mortem_dispatched_on_failure_when_enabled(
    db: Database, tmp_path: Path,
) -> None:
    """A task that exhausts retries dispatches the postmortem persona (when enabled)
    and records its analysis as a postmortem.draft event."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    await seed_global_defaults(db)  # seed the real postmortem persona
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {"target_branch": "main", "baseline_test_command": "test -f FEATURE.txt"},
            "agent_overrides": {"developer": {"max_retries": 2}},
            "experimental": {"post_mortem_enabled": True},
        },
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add feature", state=TaskState.approved,
    )
    # Developer never writes the file => gate stays red => fail after retries.
    provider = FakeProvider(developer_writes=False)
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is False

    failed = await repo.get_task(db, task.id)
    assert failed is not None and failed.state is TaskState.failed

    # The post-mortem persona was dispatched exactly once.
    assert provider.post_mortem_calls == 1

    # Its analysis was recorded as a postmortem.draft event on the task.
    events = await repo.list_events(db, task_id=task.id)
    pm_events = [e for e in events if e.type == "postmortem.draft"]
    assert len(pm_events) == 1
    assert pm_events[0].payload.get("analysis")
    assert pm_events[0].agent == "postmortem"


async def test_the_fake_reads_the_post_mortem_without_seeded_personas(
    db: Database, tmp_path: Path,
) -> None:
    """Without seeded personas the post-mortem prompt carries the runner's own context ("You are
    the postmortem agent of ..."), not the persona's heading: the test double must still read it
    as the post-mortem, never as one more developer prompt."""
    assert FakeProvider.role_of(
        "SYSTEM CONTEXT:\nYou are the postmortem agent of an autonomous software engineering "
        "team.\n\nTASK:\nThis task FAILED after exhausting its retries."
    ) == "postmortem"
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {"target_branch": "main", "baseline_test_command": "test -f FEATURE.txt"},
            "agent_overrides": {"developer": {"max_retries": 2}},
            "experimental": {"post_mortem_enabled": True},
        },
    )
    await repo.create_task(
        db, project_id=project.id, request="add feature", state=TaskState.approved,
    )
    provider = FakeProvider(developer_writes=False)
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is False

    assert provider.post_mortem_calls == 1
    roles = [FakeProvider.role_of(p) for p in provider.prompts]
    # The flow's last step reviews it after the task failed on quality (a red gate).
    assert roles[-2:] == ["postmortem", "flow_review"]
    assert "You are the postmortem agent of" in provider.prompts[-2]
    # Two developer attempts (the second one a fix-up of the red gate), and nothing else.
    assert [r for r in roles if r in ("developer", "fixup")] == ["developer", "fixup"]


async def test_post_mortem_skipped_when_disabled(db: Database, tmp_path: Path) -> None:
    """With post_mortem_enabled=False, a failed task never dispatches the postmortem
    persona and emits no postmortem.draft event."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    await seed_global_defaults(db)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {"target_branch": "main", "baseline_test_command": "test -f FEATURE.txt"},
            "agent_overrides": {"developer": {"max_retries": 2}},
            "experimental": {"post_mortem_enabled": False},
        },
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add feature", state=TaskState.approved,
    )
    provider = FakeProvider(developer_writes=False)
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is False

    failed = await repo.get_task(db, task.id)
    assert failed is not None and failed.state is TaskState.failed

    # No post-mortem dispatch, no postmortem.draft event.
    assert provider.post_mortem_calls == 0
    events = await repo.list_events(db, task_id=task.id)
    assert not [e for e in events if e.type == "postmortem.draft"]


async def test_post_mortem_failure_does_not_crash_worker(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crashing post-mortem dispatch must be swallowed — the task still finalises as
    failed and process_task returns normally (best-effort contract)."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    await seed_global_defaults(db)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {"target_branch": "main", "baseline_test_command": "test -f FEATURE.txt"},
            "agent_overrides": {"developer": {"max_retries": 1}},
            "experimental": {"post_mortem_enabled": True},
        },
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add feature", state=TaskState.approved,
    )
    provider = FakeProvider(developer_writes=False)
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    # Make the post-mortem's verdict lookup explode mid-dispatch.
    from conclave.engine import orchestrator as orch_mod

    async def _boom(*_a: object, **_k: object) -> list[object]:
        raise RuntimeError("post-mortem context lookup blew up")

    monkeypatch.setattr(orch_mod.repo, "list_verdicts", _boom)

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    # Must NOT raise — the post-mortem failure is swallowed.
    assert await orchestrator.process_task(claimed) is False

    failed = await repo.get_task(db, task.id)
    assert failed is not None and failed.state is TaskState.failed
    # No draft event, since the post-mortem crashed before emitting.
    events = await repo.list_events(db, task_id=task.id)
    assert not [e for e in events if e.type == "postmortem.draft"]


# --- Unconditional GC sweep ---------------------------------------------------


async def test_gc_runs_without_baseline(db: Database, tmp_path: Path) -> None:
    """The events/baselines GC sweep runs on every processed task, even when the
    project has NO test command (so no baseline snapshot ever runs).

    Regression: GC used to live inside ``_baseline``, which returns early without a
    test command — so test-command-less projects pruned nothing and their events grew
    unbounded. The sweep now runs unconditionally in ``process_task``'s ``finally``.
    """
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    # retention_events_max floor is 100; seed well beyond it so the cap visibly bites.
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {**_UNGATED_EXECUTION, "retention_events_max": 100},
        },
    )
    # No baseline_test_command => _baseline returns "" without running tests or a snapshot.
    await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )

    # Pre-seed 150 events for this project so the table is over the 100 cap.
    for i in range(150):
        await repo.append_event(db, type="seed.event", project_id=project.id, payload={"n": i})
    before = await repo.list_events(db, project_id=project.id, limit=1000)
    assert len(before) == 150

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    # No baseline ran (no test command), proving GC is independent of the baseline path.
    types = {e.type for e in await repo.list_events(db, project_id=project.id, limit=1000)}
    assert "baseline.snapshot" not in types

    # The GC swept the project down to exactly the retention cap. process_task emits its
    # own lifecycle events too, but the sweep runs LAST (in finally), so the final count
    # is pinned at the cap rather than 150 + lifecycle.
    after = await repo.list_events(db, project_id=project.id, limit=1000)
    assert len(after) == 100


# --- ENG-5: merge hardening ---------------------------------------------------


async def test_merge_conflict_detected_by_merge(db: Database, tmp_path: Path) -> None:
    """``_merge`` returns ``MergeResult.conflict`` for a real merge conflict.

    Two branches that both modified the same file differently produce a conflict
    that must be surfaced — never silently swallowed as success."""
    from conclave.engine.orchestrator import MergeResult

    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    _project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )

    # Create a feature branch with a commit modifying FEATURE.txt.
    await run_git(repo_path, "checkout", "-b", "feature")
    (repo_path / "FEATURE.txt").write_text("feature content\n")
    await run_git(repo_path, "add", "-A")
    await run_git(repo_path, "commit", "-m", "feature work")

    # Switch to main and make a conflicting change to the same file.
    await run_git(repo_path, "checkout", "main")
    (repo_path / "FEATURE.txt").write_text("conflicting main content\n")
    await run_git(repo_path, "add", "-A")
    await run_git(repo_path, "commit", "-m", "conflicting main change")

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    result = await orchestrator._merge(repo_path, "main", "feature", "task-1")
    assert result is MergeResult.conflict


async def test_merge_conflict_marks_task_failed_and_preserves_branch(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``_merge`` reports a conflict, the orchestrator must fail the task
    (not mark it done) and preserve the task branch so the operator can resolve it."""
    from conclave.engine.orchestrator import MergeResult

    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _MERGING_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    # A task that runs after it: the conflicted work is not on the target, so it is blocked.
    after = await repo.create_task(
        db, project_id=project.id, request="the next step", state=TaskState.approved,
        after_task_id=task.id,
    )

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")

    # Inject a _merge that always returns conflict — simulates the merge failing
    # while keeping the rest of the pipeline (developer → review → gate) intact.
    # (No ``self`` param: monkeypatch.setattr stores the function in the instance
    # __dict__, so Python does NOT auto-bind it as a bound method.)
    async def _fake_merge(
        _repo_path: Path, _target_branch: str, _task_branch: str, _task_id: str,
    ) -> MergeResult:
        return MergeResult.conflict

    monkeypatch.setattr(orchestrator, "_merge", _fake_merge)

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    result = await orchestrator.process_task(claimed)

    # Must signal failure — no silent success on a conflicted merge.
    assert result is False

    final = await repo.get_task(db, task.id)
    assert final is not None
    assert final.state is TaskState.failed
    assert "merge conflict" in (final.result_summary or "")
    assert "main" in (final.result_summary or "")

    # The task branch must survive — work is preserved, not discarded.
    code, branches = await run_git(repo_path, "branch", "--list", f"conclave/{task.id}")
    assert code == 0
    assert f"conclave/{task.id}" in branches

    # Verify the failure event was emitted with a merge-conflict reason.
    events = await repo.list_events(db, task_id=task.id)
    fail_events = [e for e in events if e.type == "task.failed"]
    assert len(fail_events) == 1
    assert fail_events[0].payload.get("reason") == "merge_conflict"
    blocked = await repo.get_task(db, after.id)
    assert blocked is not None and blocked.state is TaskState.blocked


async def test_merge_locks_pruned_after_merge(db: Database, tmp_path: Path) -> None:
    """``_merge`` must not leak a permanent lock per target branch.

    The per-target lock is reference-counted: after the last merge into a target
    releases, both the lock and its ref-count entry are evicted so the dicts stay
    bounded on a long-running daemon that merges into many ephemeral targets.
    """
    from conclave.engine.orchestrator import MergeResult

    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    _project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )

    # A feature branch that fast-forwards main (main is not the checked-out branch, so
    # _merge takes the guarded update-ref fast-forward path and succeeds).
    await run_git(repo_path, "checkout", "-b", "feature")
    (repo_path / "FEATURE.txt").write_text("feature content\n")
    await run_git(repo_path, "add", "-A")
    await run_git(repo_path, "commit", "-m", "feature work")

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    result = await orchestrator._merge(repo_path, "main", "feature", "task-1")
    assert result is MergeResult.success

    # The lock entry for "main" was evicted once the only merge finished.
    assert orchestrator._merge_locks == {}
    assert orchestrator._merge_lock_refs == {}


async def test_concurrent_merges_share_lock_then_prune(db: Database, tmp_path: Path) -> None:
    """Two concurrent merges into the same target serialize on ONE shared lock, and
    the lock is evicted only after BOTH finish — never mid-flight.

    Guards the reference-counted eviction: a naive ``pop`` after the first merge would
    drop the lock while the second still referenced it, breaking serialization. We stub
    the inner critical section so the first merge holds the lock until both calls have
    entered ``_merge`` (ref count == 2), then assert they shared one lock object and that
    it was pruned only once both completed.
    """
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    _project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")

    release_gate = asyncio.Event()
    seen_locks: list[int] = []

    async def _fake_locked(*_args: object, **_kwargs: object) -> str:
        # Record the identity of the live "main" lock while holding it, then wait on a gate
        # the test opens only after both calls have referenced the lock.
        seen_locks.append(id(orchestrator._merge_locks["main"]))
        await release_gate.wait()
        return "success"  # stand-in MergeResult — the test only checks lock bookkeeping

    # _merge still runs its real ref-count bookkeeping around this stubbed body.
    orchestrator._merge_locked = _fake_locked  # type: ignore[method-assign,assignment]

    async def _open_gate_once_both_referenced() -> None:
        # Both _merge calls bump the ref count for "main" BEFORE acquiring the lock, so a
        # count of 2 proves the second is queued on the SAME lock the first holds.
        await wait_until(
            lambda: orchestrator._merge_lock_refs.get("main", 0) >= 2,
            "second merge never queued on the shared lock",
        )
        release_gate.set()

    gate_opener = asyncio.create_task(_open_gate_once_both_referenced())
    results = await asyncio.gather(
        orchestrator._merge(repo_path, "main", "feature-1", "task-1"),
        orchestrator._merge(repo_path, "main", "feature-2", "task-2"),
    )
    await gate_opener

    assert results == ["success", "success"]
    # Both merges referenced the SAME lock object — serialization preserved.
    assert len(seen_locks) == 2
    assert seen_locks[0] == seen_locks[1]
    # The lock was pruned only after BOTH finished — dicts are clean.
    assert orchestrator._merge_locks == {}
    assert orchestrator._merge_lock_refs == {}


def test_merge_worktree_path_unique_per_task() -> None:
    """``wm_merge_path`` must produce distinct paths for different task ids so
    concurrent merges into the same target never share a worktree directory."""
    from conclave.engine.orchestrator import wm_merge_path

    p1 = wm_merge_path(Path("/repo"), "main", "task-abc-123")
    p2 = wm_merge_path(Path("/repo"), "main", "task-xyz-456")
    assert p1 != p2
    assert "task-abc-123" in str(p1)
    assert "task-xyz-456" in str(p2)

    # Same task id, different targets → different paths.
    p3 = wm_merge_path(Path("/repo"), "develop", "task-1")
    p4 = wm_merge_path(Path("/repo"), "main", "task-1")
    assert p3 != p4


# --- ENG-6: venv guidance + setup timeout -----------------------------------


async def test_setup_command_creates_venv_guidance_in_developer_prompt(
    db: Database, tmp_path: Path,
) -> None:
    """When setup_command provisions .venv/, the developer agent sees venv guidance
    that reflects the configured test command — not hard-coded pytest/mypy/ruff."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {
                "target_branch": "main",
                "setup_command": "mkdir -p .venv && echo ok",
                # Use a test command that actually passes so the green-gate
                # succeeds.  The command is crafted to look like a real test
                # runner (pytest) but just echoes success.
                "baseline_test_command": "echo '0 passed'",
            },
        },
    )
    await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )

    provider = FakeProvider()
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    # The developer agent's prompt should contain the derived venv guidance
    # with the ACTUAL test command — not hard-coded pytest/mypy/ruff.
    dev_prompts = [
        p for p in provider.prompts
        if "Review the changes made for this task" not in p
        and "Produce a structured plan" not in p
        and "Repository Analysis" not in p
    ]
    assert len(dev_prompts) >= 1
    full_prompt = "\n".join(dev_prompts)
    assert "Worktree environment (MANDATORY)" in full_prompt
    # The actual gate command; echo is not a venv tool, so it is not pointed into the venv.
    assert "`echo '0 passed'`" in full_prompt
    assert ".venv/bin/echo" not in full_prompt
    # Must NOT contain the old hard-coded lines.
    assert "`.venv/bin/pytest -q`" not in full_prompt
    assert "`.venv/bin/mypy`" not in full_prompt
    assert "Do NOT use system-wide `pytest`/`mypy`/`ruff`" not in full_prompt


async def test_setup_timeout_seconds_from_config_is_passed_to_run_shell(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``setup_timeout_seconds`` config field is read and passed to ``run_shell``."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {
                **_UNGATED_EXECUTION,
                "setup_command": "mkdir -p .venv && echo ok",
                "setup_timeout_seconds": 42,
            },
        },
    )
    await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )

    captured_timeouts: list[int] = []

    # run_shell is imported directly into orchestrator.py (from .gitio import
    # run_shell), so the reference lives on the orchestrator module — monkeypatch
    # there, not on gitio.
    from conclave.engine import orchestrator as orch_mod

    _original = orch_mod.run_shell

    async def _spy(
        cwd: Path, command: str, *, env=None, timeout_seconds=None, cancel_event=None, sandbox=None
    ):
        captured_timeouts.append(timeout_seconds)
        return await _original(
            cwd,
            command,
            env=env,
            timeout_seconds=timeout_seconds,
            cancel_event=cancel_event,
            sandbox=sandbox,
        )

    monkeypatch.setattr(orch_mod, "run_shell", _spy)

    provider = FakeProvider()
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    # At least one call to run_shell for the setup step.
    assert len(captured_timeouts) >= 1
    # The captured timeout should match the configured value (42), not the old 900.
    assert any(t == 42 for t in captured_timeouts), (
        f"Expected 42 in captured timeouts, got {captured_timeouts}"
    )


async def test_no_venv_guidance_when_setup_does_not_create_venv(
    db: Database, tmp_path: Path,
) -> None:
    """When setup_command runs but does NOT create .venv/, no venv guidance is injected."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {
                **_UNGATED_EXECUTION,
                # This setup_command succeeds but does not create a .venv directory.
                "setup_command": "echo 'provisioning done'",
            },
        },
    )
    await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )

    provider = FakeProvider()
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    # No prompt should contain venv guidance.
    for p in provider.prompts:
        assert "Worktree environment (MANDATORY)" not in p


# --- Mid-attempt timeout ------------------------------------------------------


async def test_mid_attempt_timeout(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wall-clock hard cap must abort the task mid-attempt — not just at the
    top of the attempt loop. We use a monkeypatched ``_check_budget`` that returns
    True after the developer dispatch to simulate a budget being exhausted during
    an agent call, avoiding timing-sensitive sleeps."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": {
                **_UNGATED_EXECUTION,
                # Any positive budget enables the check; the monkeypatch overrides it.
                "wall_clock_budget_minutes": 1,
            },
            "agent_overrides": {"developer": {"max_retries": 1}},
        },
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )

    # Let _check_budget return True only after the developer has run — but return
    # False for the top-of-loop and pre-developer checks so the developer actually
    # executes. We want to catch the mid-attempt check inside _review().
    original = _check_budget
    call_count = [0]

    def _timeout_after_developer(started: float, budget_minutes: float) -> bool:
        call_count[0] += 1
        # First few calls (top-of-loop, pre-developer): return False so the
        # developer gets dispatched. After that, return True to simulate the
        # budget being exhausted during the developer's long run.
        if call_count[0] <= 2:
            return False
        return True

    monkeypatch.setattr(
        "conclave.engine.orchestrator._check_budget", _timeout_after_developer
    )

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")

    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    result = await orchestrator.process_task(claimed)

    # The task must be failed, not completed — the timeout prevented completion.
    assert result is False

    final = await repo.get_task(db, task.id)
    assert final is not None
    assert final.state is TaskState.failed
    assert "timeout" in (final.result_summary or "")

    # The task_failed event must carry reason='timeout'.
    events = await repo.list_events(db, task_id=task.id)
    fail_events = [e for e in events if e.type == "task.failed"]
    assert len(fail_events) >= 1
    assert any(e.payload.get("reason") == "timeout" for e in fail_events)

    # The reviewers should not have been dispatched because _review returned
    # timed_out=True before entering the reviewer loop.
    verdicts = await repo.list_verdicts(db, task.id)
    assert len(verdicts) == 0, (
        "No reviewer should have been dispatched after the timeout fired"
    )

    # Restore original so other tests aren't affected.
    monkeypatch.setattr(
        "conclave.engine.orchestrator._check_budget", original
    )


# --- Operator steer ------------------------------------------------------------


async def test_steer_injected_into_next_dispatch_then_cleared(
    db: Database, tmp_path: Path,
) -> None:
    """A steer queued for an in-flight task is appended to the NEXT developer dispatch
    prompt (clearly labelled), emitted as an operator.steer event, then cleared."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None

    provider = FakeProvider()
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    # A task is steerable exactly while it is being processed (it has a live cancel event,
    # the same in-flight signal the worker registers). Mirror that registration here.
    cancel_event = asyncio.Event()
    orchestrator._cancel_events[task.id] = cancel_event
    assert orchestrator.request_steer(task.id, "focus on edge cases") is True

    assert await orchestrator.process_task(claimed, cancel_event=cancel_event) is True

    # The steer was appended (labelled) to the developer dispatch — not to the planner or
    # reviewer prompts.
    dev_prompts = [
        p for p in provider.prompts
        if "Review the changes made for this task" not in p
        and "Produce a structured plan" not in p
    ]
    assert any("OPERATOR STEER" in p and "focus on edge cases" in p for p in dev_prompts)

    # It was consumed exactly once — the pending-steer slot is now empty.
    assert task.id not in orchestrator._pending_steers
    assert orchestrator._consume_steer(task.id) is None

    # An operator.steer event was emitted carrying the message.
    events = await repo.list_events(db, task_id=task.id)
    steer_events = [e for e in events if e.type == "operator.steer"]
    assert len(steer_events) == 1
    assert steer_events[0].payload.get("message") == "focus on edge cases"


class _SteersDuringARun(FakeProvider):
    """Queues *message* on its orchestrator while the first dispatch of *role* runs, as an
    operator steering a running step does."""

    def __init__(self, role: str, message: str, node_id: str | None = None) -> None:
        super().__init__()
        self.orchestrator: Orchestrator | None = None
        self.task_id = ""
        self._role, self._message, self._node_id = role, message, node_id
        self._sent = False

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
        if not self._sent and self.role_of(prompt) == self._role:
            self._sent = True
            assert self.orchestrator is not None
            assert self.orchestrator.request_steer(
                self.task_id, self._message, node_id=self._node_id
            )
        return await super().run_agent(
            profile=profile, prompt=prompt, timeout_seconds=timeout_seconds, cwd=cwd,
            on_chunk=on_chunk, cancel_event=cancel_event,
        )


async def _steered_run(
    db: Database, tmp_path: Path, provider: _SteersDuringARun, **config: Any
) -> Task:
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION, **config},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    provider.orchestrator = orchestrator
    provider.task_id = task.id
    cancel_event = asyncio.Event()
    orchestrator._cancel_events[task.id] = cancel_event
    assert await orchestrator.process_task(claimed, cancel_event=cancel_event) is True
    done = await repo.get_task(db, task.id)
    assert done is not None
    return done


async def test_a_steer_sent_while_the_last_attempt_runs_gets_its_own_round(
    db: Database, tmp_path: Path,
) -> None:
    # One developer attempt allowed: the steer still reaches a developer, in one more round.
    provider = _SteersDuringARun("developer", "also log every change")
    done = await _steered_run(
        db, tmp_path, provider, agent_overrides={"developer": {"max_retries": 1}}
    )

    assert done.state is TaskState.done
    assert done.result_summary is not None and "2 attempt(s)" in done.result_summary
    developer_prompts = [
        p for p in provider.prompts if provider.role_of(p) in ("developer", "fixup")
    ]
    assert len(developer_prompts) == 2
    assert "also log every change" not in developer_prompts[0]
    assert "OPERATOR STEER" in developer_prompts[1]
    assert "also log every change" in developer_prompts[1]
    assert "arrived after you had started it" in developer_prompts[1]
    events = await repo.list_events(db, task_id=done.id)
    assert [e.payload.get("message") for e in events if e.type == "operator.steer"] == [
        "also log every change"
    ]
    assert not [e for e in events if e.type == "steer.unapplied"]


async def test_a_steer_for_a_step_that_already_ran_is_reported_not_dropped(
    db: Database, tmp_path: Path,
) -> None:
    # A steer for the reviewer, sent while the reviewer's only run is under way: no dispatch
    # takes it, so the task's end reports it.
    provider = _SteersDuringARun("reviewer:reviewer", "check the error paths", "reviewer")
    done = await _steered_run(db, tmp_path, provider)

    assert done.state is TaskState.done
    events = await repo.list_events(db, task_id=done.id)
    assert [e.payload["steers"] for e in events if e.type == "steer.unapplied"] == [
        [{"node_id": "reviewer", "message": "check the error paths"}]
    ]


def test_request_steer_returns_false_when_task_not_in_flight(
    db: Database, tmp_path: Path,
) -> None:
    """request_steer must report False (and queue nothing) when no dispatch is in-flight."""
    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    # No cancel event registered for this id => the task is not being processed.
    assert orchestrator.request_steer("ghost-task", "do the thing") is False
    assert orchestrator._consume_steer("ghost-task") is None


# --- Cooperative cancellation --------------------------------------------------


async def test_cancel_in_progress_task_sets_cancelled_and_cleans_worktree(
    db: Database, tmp_path: Path,
) -> None:
    """Cancelling an in_progress task before it dispatches any agent must transition
    it to cancelled, clean its worktree, and return False (worker stays alive)."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None

    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    # Pre-set the cancel event so the orchestrator detects it at the first check point
    # (after worktree setup, before baseline).
    cancel_event = asyncio.Event()
    cancel_event.set()

    result = await orchestrator.process_task(claimed, cancel_event=cancel_event)
    assert result is False

    final = await repo.get_task(db, task.id)
    assert final is not None
    assert final.state is TaskState.cancelled

    # Worktree must be cleaned — the path must not appear in ``git worktree list``.
    worktree_path = tmp_path / "home" / "projects" / project.id / "worktrees" / task.id
    assert worktree_path.resolve() not in await _worktree_paths(repo_path)

    # Verify the cancellation event was emitted.
    events = await repo.list_events(db, task_id=task.id)
    cancel_events = [e for e in events if e.type == "task.cancelled"]
    assert len(cancel_events) == 1


async def test_cancel_event_checked_between_stages(
    db: Database, tmp_path: Path,
) -> None:
    """A blocking developer dispatch interrupted by cancellation must be detected
    at the post-developer check point (before review). The task must transition
    to cancelled and the worktree must be cleaned."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None

    # A provider whose developer dispatch blocks until the cancel event is set,
    # while planner and reviewer dispatch pass through instantly.
    class _BlockingDeveloper:
        def __init__(self) -> None:
            self.developer_started = asyncio.Event()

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
            if "Produce a structured plan" in prompt:
                return AgentResult(ok=True, text="```json\n{}\n```", model_reported="fake")
            if "Review the changes" in prompt:
                return AgentResult(
                    ok=True,
                    text='```json\n{"verdict": "pass", "reason": "ok", "evidence": []}\n```',
                    model_reported="fake",
                )
            # Developer: block until cancel_event is set, then return success.
            self.developer_started.set()
            if cancel_event is not None:
                await cancel_event.wait()
            return AgentResult(ok=True, text="done", model_reported="fake")

    provider = _BlockingDeveloper()
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    cancel_event = asyncio.Event()

    # Run process_task in the background so we can signal cancellation mid-flight.
    async def _run() -> bool:
        return await orchestrator.process_task(claimed, cancel_event=cancel_event)

    proc_task = asyncio.create_task(_run())

    # Wait until the orchestrator has dispatched the developer, which now blocks.
    await within(provider.developer_started.wait(), "the developer was never dispatched")

    # Signal cancellation — the blocking developer will return, then the orchestrator
    # checks at the post-developer check point and calls _finish_cancelled.
    cancel_event.set()

    result = await within(proc_task, "the cancelled task never ended")
    assert result is False

    final = await repo.get_task(db, task.id)
    assert final is not None
    assert final.state is TaskState.cancelled

    # Worktree cleaned.
    worktree_path = tmp_path / "home" / "projects" / project.id / "worktrees" / task.id
    assert worktree_path.resolve() not in await _worktree_paths(repo_path)


async def test_cancel_on_final_attempt_lands_in_cancelled_not_failed(
    db: Database, tmp_path: Path,
) -> None:
    """Cancelling during the FINAL review attempt must land the task in ``cancelled``,
    never ``failed``.

    With ``max_retries=1`` the develop→review loop runs exactly once. A developer that
    sets the cancel event after writing its change forces ``_review``'s per-stage check to
    fire: it returns ``failed=True`` and the loop exits at the bottom. The orchestrator
    must recognise the pending cancellation there and finish as cancelled.
    """
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={
            "execution": _UNGATED_EXECUTION,
            "agent_overrides": {"developer": {"max_retries": 1}},
        },
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None

    cancel_event = asyncio.Event()

    class _CancelDuringReview:
        """Developer writes its change then trips the cancel event; review then sees it."""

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
            if "Produce a structured plan" in prompt:
                return AgentResult(ok=True, text="```json\n{}\n```", model_reported="fake")
            if "Review the changes" in prompt:
                # Should never be reached: the cancel check inside _review fires first.
                return AgentResult(
                    ok=True,
                    text='```json\n{"verdict": "pass", "reason": "ok", "evidence": []}\n```',
                    model_reported="fake",
                )
            # Developer: write the change, then signal cancellation so the post-developer
            # and in-review checks observe it on this final attempt.
            if cwd is not None:
                (Path(cwd) / "FEATURE.txt").write_text("done\n", encoding="utf-8")
            cancel_event.set()
            return AgentResult(ok=True, text="done", model_reported="fake")

    orchestrator = Orchestrator(db, EventBus(db), _CancelDuringReview(), tmp_path / "home")

    result = await orchestrator.process_task(claimed, cancel_event=cancel_event)
    assert result is False

    final = await repo.get_task(db, task.id)
    assert final is not None
    assert final.state is TaskState.cancelled, (
        f"expected cancelled, got {final.state} (summary: {final.result_summary!r})"
    )

    # The terminal event must be a cancellation, not a failure.
    events = await repo.list_events(db, task_id=task.id)
    types = {e.type for e in events}
    assert "task.cancelled" in types
    assert "task.failed" not in types


async def _cancel_mid_dispatch(db: Database, tmp_path: Path, provider: FakeProvider) -> None:
    """Cancel a task as the operator does while *provider*'s ``cancel_during`` dispatch runs,
    then check the task stopped there: nothing was dispatched, attempted or retried after the
    cancel, and it ended ``cancelled`` with its worktree removed."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    cancel_event = asyncio.Event()
    orchestrator._cancel_events[task.id] = cancel_event  # in flight, as the worker registers it
    running = asyncio.create_task(orchestrator.process_task(claimed, cancel_event=cancel_event))

    await asyncio.wait_for(provider.dispatch_blocked.wait(), timeout=30)
    cut = int(await db.fetchval("SELECT MAX(id) FROM events"))
    assert orchestrator.request_cancel(task.id) is True
    assert await asyncio.wait_for(running, timeout=30) is False

    after_cancel = [e.type for e in await repo.list_events(db, task_id=task.id, after_id=cut)]
    for event_type in ("agent.dispatched", "attempt.started", "attempt.failed", "node.started"):
        assert event_type not in after_cancel, after_cancel
    assert after_cancel.count("task.cancelled") == 1
    every = [e.type for e in await repo.list_events(db, task_id=task.id, limit=10_000)]
    assert every.count("attempt.started") == 1
    assert "task.failed" not in every
    final = await repo.get_task(db, task.id)
    assert final is not None
    assert final.state is TaskState.cancelled
    worktree_path = tmp_path / "home" / "projects" / project.id / "worktrees" / task.id
    assert worktree_path.resolve() not in await _worktree_paths(repo_path)


async def test_cancel_during_reviewer_dispatch_is_not_retried(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without the backoff a regression (a retried reviewer) fails fast instead of slowly.
    monkeypatch.setattr("conclave.engine.orchestrator._REVIEWER_RETRY_BACKOFF_S", 0.0)
    provider = FakeProvider(cancel_during="reviewer")

    await _cancel_mid_dispatch(db, tmp_path, provider)

    assert sum("Review the changes made for this task" in p for p in provider.prompts) == 1


async def test_cancel_during_developer_dispatch_starts_no_new_attempt(
    db: Database, tmp_path: Path
) -> None:
    provider = FakeProvider(cancel_during="developer")

    await _cancel_mid_dispatch(db, tmp_path, provider)

    assert sum("You are the developer agent of" in p for p in provider.prompts) == 1
    assert not any("Review the changes made for this task" in p for p in provider.prompts)


async def test_cancel_during_the_gate_stops_before_its_infra_rerun(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": {"target_branch": "main", "baseline_test_command": "pytest -q"}},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    cancel_event = asyncio.Event()
    test_runs: list[str | None] = []

    async def gate_times_out_as_the_cancel_lands(
        worktree: Path, command: str | None, **kwargs: object
    ) -> GateResult:
        test_runs.append(command)
        if len(test_runs) == 1:  # the baseline snapshot
            return GateResult(passed=True, exit_code=0, output="")
        cancel_event.set()  # the operator stops the task while the gate runs
        return GateResult(passed=False, exit_code=124, output="", outcome="timed_out")

    monkeypatch.setattr(
        "conclave.engine.orchestrator.run_tests", gate_times_out_as_the_cancel_lands
    )
    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")

    assert await orchestrator.process_task(claimed, cancel_event=cancel_event) is False

    assert len(test_runs) == 2  # the baseline and one gate run: an infra outcome is not re-run
    events = [e.type for e in await repo.list_events(db, task_id=task.id, limit=10_000)]
    assert "attempt.failed" not in events
    assert events.count("task.cancelled") == 1
    final = await repo.get_task(db, task.id)
    assert final is not None
    assert final.state is TaskState.cancelled


async def test_cancel_during_a_reviewer_approval_wait_records_no_operator_pass(
    db: Database, tmp_path: Path
) -> None:
    fail = '```json\n{"verdict": "fail", "reason": "missing tests", "evidence": []}\n```'

    class _FailingReviews(FakeProvider):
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
            if "Review the changes made for this task" in prompt:
                return AgentResult(ok=True, text=fail, model_reported="fake")
            return await super().run_agent(
                profile=profile, prompt=prompt, timeout_seconds=timeout_seconds, cwd=cwd,
                on_chunk=on_chunk, cancel_event=cancel_event,
            )

    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION, "agents": {"mandatory": ["reviewer"]}},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    bus = EventBus(db)
    orchestrator = Orchestrator(db, bus, _FailingReviews(), tmp_path / "home")
    cancel_event = asyncio.Event()
    orchestrator._cancel_events[task.id] = cancel_event
    orchestrator.set_hitl_checkpoint(task.id, "reviewer", True)
    with bus.subscribe(task_id=task.id, types=["hitl.waiting"]) as waiting:
        running = asyncio.create_task(
            orchestrator.process_task(claimed, cancel_event=cancel_event)
        )
        hitl = await asyncio.wait_for(anext(waiting), timeout=30)
    assert hitl.payload["node_id"] == "reviewer"
    assert orchestrator.request_cancel(task.id) is True
    assert await asyncio.wait_for(running, timeout=30) is False

    # The cancel ended the wait: it is not an operator override of the reviewer's verdict.
    assert [(v.verdict, v.source) for v in await repo.list_verdicts(db, task.id)] == [
        ("fail", "json")
    ]
    final = await repo.get_task(db, task.id)
    assert final is not None
    assert final.state is TaskState.cancelled


async def test_a_node_reached_after_a_cancel_does_not_wait_for_approval(
    db: Database, tmp_path: Path
) -> None:
    class _CancelAsTheDeveloperFinishes(FakeProvider):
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
            result = await super().run_agent(
                profile=profile, prompt=prompt, timeout_seconds=timeout_seconds, cwd=cwd,
                on_chunk=on_chunk, cancel_event=cancel_event,
            )
            if "You are the developer agent of" in prompt and cancel_event is not None:
                cancel_event.set()
            return result

    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved,
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    orchestrator = Orchestrator(
        db, EventBus(db), _CancelAsTheDeveloperFinishes(), tmp_path / "home"
    )
    orchestrator.set_hitl_checkpoint(task.id, "developer", True)
    cancel_event = asyncio.Event()

    assert await orchestrator.process_task(claimed, cancel_event=cancel_event) is False

    types = [e.type for e in await repo.list_events(db, task_id=task.id, limit=10_000)]
    assert "hitl.waiting" not in types
    assert "node.waiting_for_approval" not in types
    assert types.count("task.cancelled") == 1
    final = await repo.get_task(db, task.id)
    assert final is not None
    assert final.state is TaskState.cancelled


# --- operator node completions apply to the attempt they were posted for -----------------

_SECURITY_REJECTS = AgentResult(
    ok=True,
    text='```json\n{"verdict": "fail", "reason": "leaks a token", "evidence": []}\n```',
    model_reported="fake",
)


class _ActsAsTheRetryStarts(FakeProvider):
    """Runs ``act`` (what the operator does meanwhile) once, as the developer's second dispatch
    (the retry) starts."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.act: Callable[[], Awaitable[None]] | None = None
        self.developer_runs = 0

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
        if self.role_of(prompt) == "developer":
            self.developer_runs += 1
            if self.developer_runs == 2 and self.act is not None:
                await self.act()
        return await super().run_agent(
            profile=profile, prompt=prompt, timeout_seconds=timeout_seconds, cwd=cwd,
            on_chunk=on_chunk, cancel_event=cancel_event,
        )


async def _dropped_resolutions(db: Database, task_id: str) -> list[dict[str, Any]]:
    events = await repo.list_events(db, task_id=task_id, limit=10_000)
    return [
        e.payload for e in events
        if e.type == "log" and e.payload.get("stage") == "operator_resolution_dropped"
    ]


async def test_an_override_posted_for_one_attempt_never_decides_the_next(
    db: Database, tmp_path: Path
) -> None:
    """Backlog 3: completing a node that is not paused stored the resolution without its
    attempt, and the node's next pass consumed it. The operator accepts attempt 1's rejected
    security review while the retry runs: attempt 2's own rejection must stand."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    provider = _ActsAsTheRetryStarts(replies={"reviewer:security": [_SECURITY_REJECTS]})
    daemon = Daemon(db, tmp_path / "home", provider, workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)
    answers: list[dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project = await repo.create_project(
                db, name="t", path=str(repo_path), default_branch="main",
                config={
                    "execution": _UNGATED_EXECUTION,
                    "agent_overrides": {"developer": {"max_retries": 2}},
                },
            )
            task = await repo.create_task(
                db, project_id=project.id, request="add a feature file",
                state=TaskState.approved,
            )

            async def accept_attempt_1() -> None:
                resp = await client.post(
                    f"/api/tasks/{task.id}/nodes/security/complete",
                    json={"status": "completed", "message": "acceptable for this attempt"},
                )
                assert resp.status_code == 200, resp.text
                answers.append(resp.json())

            provider.act = accept_attempt_1
            claimed = await repo.claim_next_approved(db, project.id)
            assert claimed is not None
            ok = await daemon.orchestrator.process_task(claimed)
    finally:
        await daemon.shutdown()

    assert provider.developer_runs == 2
    assert [(a["signaled"], a["checkpoint"]["attempt"]) for a in answers] == [(False, 1)]
    assert ok is False
    final = await repo.get_task(db, task.id)
    assert final is not None and final.state is TaskState.failed
    security = [
        (v.attempt, v.verdict, v.source)
        for v in await repo.list_verdicts(db, task.id)
        if v.agent == "security"
    ]
    assert security == [(1, "fail", "json"), (2, "fail", "json")]
    dropped = await _dropped_resolutions(db, task.id)
    assert [(d["node_id"], d["posted_attempt"], d["attempt"], d["status"]) for d in dropped] == [
        ("security", 1, 2, "completed")
    ]


async def _reviewer_waits_setup(
    db: Database, tmp_path: Path
) -> tuple[Daemon, httpx.AsyncClient, Any, Any]:
    """A daemon, its REST client, an in_progress task whose reviewer finished attempt 1, and
    the project's config (no pause armed anywhere)."""
    daemon = Daemon(db, tmp_path / "home", FakeProvider(), workers_enabled=False)
    client = httpx.AsyncClient(
        transport=ASGITransport(app=create_app(daemon, manage_lifecycle=False)),
        base_url="http://test",
    )
    project = await repo.create_project(
        db, name="t", path=str(tmp_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="r", state=TaskState.in_progress
    )
    await repo.save_task_checkpoint(
        db, task_id=task.id, node_id="reviewer", attempt=1, status=CheckpointStatus.completed,
        artifact={"agent": "reviewer", "verdict": "fail", "reason": "missing tests"},
    )
    return daemon, client, task, await resolve_project_config(db, project)


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_a_node_completion_posted_for_an_earlier_attempt_is_dropped(
    db: Database, tmp_path: Path, surface: str
) -> None:
    daemon, client, task, config = await _reviewer_waits_setup(db, tmp_path)
    try:
        if surface == "rest":
            resp = await client.post(
                f"/api/tasks/{task.id}/nodes/reviewer/complete",
                json={"status": "failed", "message": "not good enough"},
            )
            assert resp.status_code == 200, resp.text
            signaled = resp.json()["signaled"]
        else:
            answer = await call_mcp_tool(
                daemon, "conclave_complete_node",
                {"task_id": task.id, "node_id": "reviewer", "status": "failed",
                 "message": "not good enough"},
            )
            signaled = answer["signaled"]
        assert signaled is False  # the reviewer is not paused: the resolution is stored

        orchestrator = daemon.orchestrator
        assert await orchestrator._await_human_approval(task, "reviewer", 2, config) is None
        assert await orchestrator._await_human_approval(task, "reviewer", 2, config) is None
    finally:
        await client.aclose()
        await daemon.shutdown()

    dropped = await _dropped_resolutions(db, task.id)
    assert len(dropped) == 1
    assert {k: dropped[0][k] for k in ("node_id", "posted_attempt", "attempt", "status")} == {
        "node_id": "reviewer", "posted_attempt": 1, "attempt": 2, "status": "failed"
    }
    assert "attempt 1" in dropped[0]["message"]


async def test_a_node_completion_applies_only_to_the_attempt_it_was_posted_for(
    db: Database, tmp_path: Path
) -> None:
    daemon, client, task, config = await _reviewer_waits_setup(db, tmp_path)
    orchestrator = daemon.orchestrator
    try:
        for attempt, message in ((2, "fine for 2"), (3, "fine for 3")):
            resp = await client.post(
                f"/api/tasks/{task.id}/nodes/reviewer/complete",
                json={"status": "completed", "message": message, "attempt": attempt},
            )
            assert resp.status_code == 200, resp.text
            if attempt == 2:
                taken = await orchestrator._await_human_approval(task, "reviewer", 2, config)
                assert taken is not None and taken["message"] == "fine for 2"

        # Posted for attempt 3: attempt 2's pass leaves it stored for its own attempt.
        assert await orchestrator._await_human_approval(task, "reviewer", 2, config) is None
        taken = await orchestrator._await_human_approval(task, "reviewer", 3, config)
        assert taken is not None and taken["message"] == "fine for 3"
    finally:
        await client.aclose()
        await daemon.shutdown()

    assert await _dropped_resolutions(db, task.id) == []


async def test_an_approve_while_the_wait_is_announced_reaches_the_run_and_leaves_nothing_to_claim(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backlog 5: the task was set waiting_for_approval and its waiter registered only after two
    events. An approve in between found no waiter, so it stored ``approved``, and a swarm tick
    (max_parallel_tasks > 1) could claim the still-running task and run it a second time."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    provider = FakeProvider()
    daemon = Daemon(db, tmp_path / "home", provider, workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)
    window: list[tuple[int, TaskState | None, object]] = []
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project = await repo.create_project(
                db, name="t", path=str(repo_path), default_branch="main",
                config={"execution": {**_UNGATED_EXECUTION, "max_parallel_tasks": 2}},
            )
            task = await repo.create_task(
                db, project_id=project.id, request="add a feature file",
                state=TaskState.approved,
            )
            real_emit = daemon.bus.emit

            async def emit(**kwargs: Any) -> Any:
                row = await real_emit(**kwargs)
                if str(kwargs.get("type")) == "node.waiting_for_approval" and not window:
                    # The operator approves as the wait is announced; a swarm tick follows.
                    resp = await client.post(f"/api/tasks/{task.id}/approve")
                    now = await repo.get_task(db, task.id)
                    second = await repo.claim_next_approved(db, project.id, max_parallel=2)
                    window.append((resp.status_code, now.state if now else None, second))
                return row

            monkeypatch.setattr(daemon.bus, "emit", emit)
            daemon.set_hitl_checkpoint(task.id, "developer", True)
            claimed = await repo.claim_next_approved(db, project.id, max_parallel=2)
            assert claimed is not None
            ok = await asyncio.wait_for(daemon.orchestrator.process_task(claimed), timeout=60)
    finally:
        await daemon.shutdown()

    assert window == [(200, TaskState.waiting_for_approval, None)]
    assert ok is True
    final = await repo.get_task(db, task.id)
    assert final is not None and final.state is TaskState.done
    assert len([p for p in provider.prompts if "You are the developer agent of" in p]) == 1


# --- an operator approval never stores approved for a run that is still live --------------

_OPERATOR_ACTIONS = [
    ("rest", "approve"), ("rest", "complete"), ("mcp", "approve"), ("mcp", "complete")
]


async def _operator_call(
    client: httpx.AsyncClient,
    daemon: Daemon,
    task_id: str,
    surface: str,
    action: str,
    node_id: str = "developer",
) -> tuple[int, dict[str, Any]]:
    """The operator's ``approve`` of *task_id*, or ``complete`` of its *node_id*, over *surface*
    (``rest`` or ``mcp``): the HTTP status (200 for a tool that answered) and the answer."""
    if surface == "rest":
        if action == "approve":
            resp = await client.post(f"/api/tasks/{task_id}/approve")
        else:
            resp = await client.post(
                f"/api/tasks/{task_id}/nodes/{node_id}/complete", json={"status": "completed"}
            )
        return resp.status_code, resp.json()
    if action == "approve":
        answer = await call_mcp_tool(daemon, "conclave_approve_task", {"task_id": task_id})
    else:
        answer = await call_mcp_tool(
            daemon,
            "conclave_complete_node",
            {"task_id": task_id, "node_id": node_id, "status": "completed"},
        )
    return 200, answer


async def _what_a_swarm_tick_finds(db: Database, task: Task) -> tuple[TaskState | None, Any]:
    """*task*'s stored state now, and what a ``max_parallel_tasks: 2`` worker tick claims."""
    now = await repo.get_task(db, task.id)
    claimed = await repo.claim_next_approved(db, task.project_id, max_parallel=2)
    return (now.state if now is not None else None), claimed


_Act = Callable[[httpx.AsyncClient, Daemon, Task], Awaitable[None]]


async def _run_live_paused_at_the_developer(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    as_it_waits: _Act,
    as_it_resumes: _Act | None = None,
) -> tuple[str, FakeProvider]:
    """Run a task as the daemon's worker does (``ProjectWorker._run_claimed_task``, so its cancel
    event is registered and the run is live) in a project with ``max_parallel_tasks: 2`` and a
    pause armed on the developer. *as_it_waits* runs as the run announces the wait
    (``hitl.waiting``, its waiter registered); *as_it_resumes* once the released wait has removed
    its waiters, before the run writes ``in_progress``. Returns the task id and the provider."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    provider = FakeProvider()
    daemon = Daemon(db, tmp_path / "home", provider, workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project = await repo.create_project(
                db, name="t", path=str(repo_path), default_branch="main",
                config={"execution": {**_UNGATED_EXECUTION, "max_parallel_tasks": 2}},
            )
            task = await repo.create_task(
                db, project_id=project.id, request="add a feature file",
                state=TaskState.approved,
            )
            real_emit = daemon.bus.emit
            real_set_task_state = repo.set_task_state
            reached: set[str] = set()

            async def emit(**kwargs: Any) -> Any:
                row = await real_emit(**kwargs)
                if str(kwargs.get("type")) == "hitl.waiting" and "wait" not in reached:
                    reached.add("wait")
                    await as_it_waits(client, daemon, task)
                return row

            async def set_task_state(db_: Database, task_id: str, state: TaskState) -> None:
                # The run's first in_progress write after the wait ends it: its waiters are gone.
                if "wait" in reached and "resume" not in reached and state == TaskState.in_progress:
                    reached.add("resume")
                    if as_it_resumes is not None:
                        await as_it_resumes(client, daemon, task)
                await real_set_task_state(db_, task_id, state)

            monkeypatch.setattr(daemon.bus, "emit", emit)
            monkeypatch.setattr(repo, "set_task_state", set_task_state)
            daemon.set_hitl_checkpoint(task.id, "developer", True)
            claimed = await repo.claim_next_approved(db, project.id, max_parallel=2)
            assert claimed is not None
            worker = ProjectWorker(db, daemon.orchestrator, project.id)
            await within(worker._run_claimed_task(claimed), "the task's run never ended")
    finally:
        await daemon.shutdown()
    assert reached == {"wait", "resume"}
    return task.id, provider


async def _assert_ran_once_to_done(db: Database, task_id: str, provider: FakeProvider) -> None:
    """The task ended ``done`` in one run: each agent dispatched once, one ``task.started`` and
    one ``task.done``."""
    final = await repo.get_task(db, task_id)
    assert final is not None and final.state is TaskState.done
    roles = [FakeProvider.role_of(prompt) for prompt in provider.prompts]
    assert "developer" in roles and len(roles) == len(set(roles)), roles
    types = [e.type for e in await repo.list_events(db, task_id=task_id, limit=10_000)]
    assert (types.count("task.started"), types.count("task.done")) == (1, 1)


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_completing_another_node_releases_a_live_run_and_leaves_nothing_to_claim(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    """Backlog (open 4): completing a node other than the one a running task waits at signals no
    waiter, and the fallback stored ``approved``. The task read approved until its wait polled,
    and a swarm tick (max_parallel_tasks > 1) could claim it and run it a second time beside the
    run. The run waits at the developer; the operator completes the gate."""
    seen: list[tuple[int, object, TaskState | None, Any]] = []

    async def complete_the_gate(client: httpx.AsyncClient, daemon: Daemon, task: Task) -> None:
        status, answer = await _operator_call(client, daemon, task.id, surface, "complete", "gate")
        state, claimed = await _what_a_swarm_tick_finds(db, task)
        seen.append((status, answer.get("signaled"), state, claimed))

    task_id, provider = await _run_live_paused_at_the_developer(
        db, tmp_path, monkeypatch, as_it_waits=complete_the_gate
    )

    assert seen == [(200, False, TaskState.waiting_for_approval, None)]
    await _assert_ran_once_to_done(db, task_id, provider)


@pytest.mark.parametrize("surface", ["rest", "mcp"])
async def test_a_live_wait_released_by_another_nodes_completion_takes_its_own_resolution(
    db: Database, tmp_path: Path, surface: str
) -> None:
    """The release stores no resolution for the waiting node: it takes the one posted for its
    pass before it paused, as it did when the stored ``approved`` released it."""
    daemon, client, task, config = await _reviewer_waits_setup(db, tmp_path)
    orchestrator = daemon.orchestrator
    orchestrator._cancel_events[task.id] = asyncio.Event()  # live, as the worker registers it
    try:
        posted = await client.post(
            f"/api/tasks/{task.id}/nodes/reviewer/complete",
            json={"status": "failed", "message": "not good enough", "attempt": 2},
        )
        assert posted.status_code == 200, posted.text
        daemon.set_hitl_checkpoint(task.id, "reviewer", True)
        waiting = asyncio.create_task(
            orchestrator._await_human_approval(task, "reviewer", 2, config)
        )

        async def paused() -> bool:
            current = await repo.get_task(db, task.id)
            return current is not None and current.state is TaskState.waiting_for_approval

        await wait_until(paused, "the reviewer never paused for approval")
        status, answer = await _operator_call(client, daemon, task.id, surface, "complete", "gate")
        after = await repo.get_task(db, task.id)
        resolution = await within(waiting, "the reviewer's wait was never released")
    finally:
        await client.aclose()
        await daemon.shutdown()

    assert (status, answer["signaled"]) == (200, False)
    assert after is not None and after.state is not TaskState.approved
    assert resolution is not None
    assert (resolution["status"], resolution["message"]) == ("failed", "not good enough")


@pytest.mark.parametrize(("surface", "action"), _OPERATOR_ACTIONS)
async def test_an_approval_after_a_live_wait_removed_its_waiters_leaves_nothing_to_claim(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str, action: str
) -> None:
    """An approve or node completion that lands after an approval released the run's wait (its
    waiters removed) and before the run writes in_progress finds no waiter. The fallback stored
    ``approved`` there, claimable beside the run; it writes and signals nothing now, and the run
    goes on."""
    released: list[int] = []
    seen: list[tuple[int, object, TaskState | None, Any]] = []

    async def approve(client: httpx.AsyncClient, daemon: Daemon, task: Task) -> None:
        status, _ = await _operator_call(client, daemon, task.id, "rest", "approve")
        released.append(status)

    async def act_again(client: httpx.AsyncClient, daemon: Daemon, task: Task) -> None:
        status, answer = await _operator_call(client, daemon, task.id, surface, action)
        state, claimed = await _what_a_swarm_tick_finds(db, task)
        seen.append((status, answer.get("signaled"), state, claimed))

    task_id, provider = await _run_live_paused_at_the_developer(
        db, tmp_path, monkeypatch, as_it_waits=approve, as_it_resumes=act_again
    )

    assert released == [200]
    signaled = None if action == "approve" else False  # an approve's answer has no "signaled"
    assert seen == [(200, signaled, TaskState.waiting_for_approval, None)]
    await _assert_ran_once_to_done(db, task_id, provider)


@pytest.mark.parametrize(("surface", "action"), _OPERATOR_ACTIONS)
async def test_an_approval_resumes_a_waiting_task_whose_run_is_gone(
    db: Database, tmp_path: Path, surface: str, action: str
) -> None:
    """A task stored waiting_for_approval that no run of this daemon waits for (the daemon
    restarted while it waited): an approve or a node completion still stores ``approved``, so a
    worker claims it and resumes it from its checkpoints."""
    daemon = Daemon(db, tmp_path / "home", FakeProvider(), workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)
    project = await repo.create_project(
        db, name="t", path=str(tmp_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="r", state=TaskState.waiting_for_approval
    )
    await repo.save_task_checkpoint(
        db, task_id=task.id, node_id="developer", attempt=1,
        status=CheckpointStatus.waiting_for_approval,
    )
    try:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            status, answer = await _operator_call(client, daemon, task.id, surface, action)
    finally:
        await daemon.shutdown()

    assert status == 200, answer
    if action == "approve":
        assert answer == {"approved": task.id}
    else:
        assert (answer["ok"], answer["signaled"]) == (True, False)
    after = await repo.get_task(db, task.id)
    assert after is not None and after.state is TaskState.approved
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None and claimed.id == task.id


async def test_runner_starts_no_dispatch_once_cancelled(db: Database, tmp_path: Path) -> None:
    project = await repo.create_project(
        db, name="t", path=str(tmp_path), default_branch="main", config={}
    )
    provider = FakeProvider()
    runner = AgentRunner(db, EventBus(db), provider, project.id, load_project_config({}))
    cancel_event = asyncio.Event()
    cancel_event.set()

    result = await runner.run(
        agent="developer", prompt="add a feature file", worktree=tmp_path,
        cancel_event=cancel_event,
    )

    assert result.cancelled is True
    assert result.ok is False
    assert provider.prompts == []
    assert await repo.list_events(db, project_id=project.id) == []


async def test_cancel_non_in_progress_task_via_api(
    db: Database, tmp_path: Path,
) -> None:
    """Cancelling inbox/approved transitions to cancelled; cancelling terminal
    states returns 409."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    await seed_global_defaults(db)

    daemon = Daemon(db, tmp_path / "home", FakeProvider(), workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)
    transport = ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            created = await client.post(
                "/api/projects",
                json={"name": "t", "path": str(repo_path), "default_branch": "main"},
            )
            assert created.status_code == 200
            project_id = created.json()["id"]

            # Cancel an inbox task → 200, state→cancelled.
            t1 = await client.post(
                f"/api/projects/{project_id}/tasks",
                json={"request": "x", "auto_approve": False},
            )
            t1_id = t1.json()["id"]
            r1 = await client.post(f"/api/tasks/{t1_id}/cancel")
            assert r1.status_code == 200
            assert r1.json()["cancelled"] is True
            state1 = (await client.get(f"/api/tasks/{t1_id}")).json()["state"]
            assert state1 == "cancelled"

            # Cancel an approved task → 200, state→cancelled.
            t2 = await client.post(
                f"/api/projects/{project_id}/tasks",
                json={"request": "y", "auto_approve": True},
            )
            t2_id = t2.json()["id"]
            r2 = await client.post(f"/api/tasks/{t2_id}/cancel")
            assert r2.status_code == 200
            assert r2.json()["cancelled"] is True
            state2 = (await client.get(f"/api/tasks/{t2_id}")).json()["state"]
            assert state2 == "cancelled"

            # Manually set a task to done, then try to cancel → 409.
            t3 = await client.post(
                f"/api/projects/{project_id}/tasks",
                json={"request": "z", "auto_approve": True},
            )
            t3_id = t3.json()["id"]
            await repo.set_task_state(db, t3_id, TaskState.done)
            r3 = await client.post(f"/api/tasks/{t3_id}/cancel")
            assert r3.status_code == 409

            # Already cancelled → 409.
            r4 = await client.post(f"/api/tasks/{t1_id}/cancel")
            assert r4.status_code == 409
        finally:
            await daemon.shutdown()


async def test_cancel_via_api_endpoint(
    db: Database, tmp_path: Path,
) -> None:
    """POST /api/tasks/{id}/cancel on an in_progress task triggers daemon.request_cancel
    and returns cancelled=true."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    await seed_global_defaults(db)

    # A provider whose developer dispatch blocks until explicitly released.
    # Planner and reviewer prompts pass through instantly; AI enrichment is
    # handled so onboarding doesn't block.
    _PASS = (
        '```json\n{"verdict": "pass", "reason": "looks correct", "evidence": []}\n```'
    )
    _AI = (
        '```json\n'
        '{"languages": [], "frameworks": [], '
        '"commands": {}, '
        '"architecture_summary": "A minimal git repository with a README.", '
        '"conventions": [], "protected_globs": [], '
        '"layout": {"dirs": []}}\n'
        '```'
    )

    class _BlockingProvider:
        def __init__(self) -> None:
            self._release = asyncio.Event()
            self.developer_started = asyncio.Event()

        def release(self) -> None:
            self._release.set()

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
            if "Produce a structured plan" in prompt:
                return AgentResult(ok=True, text="```json\n{}\n```", model_reported="fake")
            if "Review the changes" in prompt:
                return AgentResult(ok=True, text=_PASS, model_reported="fake")
            if "Repository Analysis" in prompt and "AI Enrichment" in prompt:
                return AgentResult(ok=True, text=_AI, model_reported="fake")
            # Developer dispatch — block until released so the cancel request
            # can race against the running task.
            self.developer_started.set()
            await self._release.wait()
            if cwd is not None:
                (Path(cwd) / "FEATURE.txt").write_text("done\n", encoding="utf-8")
            return AgentResult(
                ok=True, text="Implemented the change.", model_reported="fake",
            )

    blocking = _BlockingProvider()
    daemon = Daemon(db, tmp_path / "home", blocking, workers_enabled=True)
    app = create_app(daemon, manage_lifecycle=False)
    transport = ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            project_id = await _attach_ungated(client, repo_path)

            task = await client.post(
                f"/api/projects/{project_id}/tasks",
                json={"request": "add a feature file", "auto_approve": True},
            )
            task_id = task.json()["id"]

            # Wait for the worker to claim the task (in_progress) and dispatch
            # the developer (which will block on _release).
            state = await _task_state_in(client, task_id, "in_progress")
            assert state == "in_progress", f"expected in_progress, got {state!r}"

            # Wait until the orchestrator has reached the developer dispatch
            # and entered the blocking wait.
            await within(
                blocking.developer_started.wait(), "the developer dispatch never started"
            )

            # Cancel via the endpoint — this sets the cancel_event on the
            # orchestrator. The developer is still blocked, so the cancel
            # signal will be detected at CHECKPOINT 4 after the developer
            # returns.
            cancel_resp = await client.post(f"/api/tasks/{task_id}/cancel")
            assert cancel_resp.status_code == 200
            assert cancel_resp.json()["cancelled"] is True

            # Release the developer so the orchestrator can proceed to the
            # post-developer check point and detect the cancellation.
            blocking.release()

            # Wait for the worker to process the cancellation.
            state = await _task_state_in(client, task_id, "cancelled", "done", "failed")
            assert state == "cancelled", f"expected cancelled, got {state!r}"

            # Verify the task_cancelled event was emitted.
            events_resp = await client.get(f"/api/tasks/{task_id}/events")
            events = events_resp.json()
            assert any(e["type"] == "task.cancelled" for e in events)
        finally:
            await daemon.shutdown()


async def test_steer_endpoint_validation(db: Database, tmp_path: Path) -> None:
    """POST /api/tasks/{id}/steer: 404 unknown task, 409 when not in-flight, 422 empty msg."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    await seed_global_defaults(db)

    daemon = Daemon(db, tmp_path / "home", FakeProvider(), workers_enabled=False)
    app = create_app(daemon, manage_lifecycle=False)
    transport = ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            created = await client.post(
                "/api/projects",
                json={"name": "t", "path": str(repo_path), "default_branch": "main"},
            )
            assert created.status_code == 200
            project_id = created.json()["id"]

            # Unknown task → 404.
            r404 = await client.post(
                "/api/tasks/ghost/steer", json={"message": "do it"}
            )
            assert r404.status_code == 404

            # An approved (not yet in-progress) task → 409, it is not in-flight.
            t = await client.post(
                f"/api/projects/{project_id}/tasks",
                json={"request": "x", "auto_approve": True},
            )
            t_id = t.json()["id"]
            r409 = await client.post(
                f"/api/tasks/{t_id}/steer", json={"message": "focus here"}
            )
            assert r409.status_code == 409
            assert "in-flight" in r409.json()["detail"]

            # Empty message → 422 (schema rejects it before reaching the handler).
            r422 = await client.post(f"/api/tasks/{t_id}/steer", json={"message": ""})
            assert r422.status_code == 422
        finally:
            await daemon.shutdown()


async def test_steer_via_api_endpoint_injects_into_in_flight_task(
    db: Database, tmp_path: Path,
) -> None:
    """POST /api/tasks/{id}/steer on an in_progress task queues the guidance, which is
    injected into the developer dispatch and surfaced as an operator.steer event."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    await seed_global_defaults(db)

    _PASS = (
        '```json\n{"verdict": "pass", "reason": "looks correct", "evidence": []}\n```'
    )

    class _BlockingProvider:
        """Developer dispatch blocks until released so the steer can be queued mid-flight."""

        def __init__(self) -> None:
            self._release = asyncio.Event()
            self.dev_prompts: list[str] = []

        def release(self) -> None:
            self._release.set()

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
            if "Produce a structured plan" in prompt:
                return AgentResult(ok=True, text="```json\n{}\n```", model_reported="fake")
            if "Review the changes" in prompt:
                return AgentResult(ok=True, text=_PASS, model_reported="fake")
            # Developer dispatch — block until released so the steer is queued first.
            self.dev_prompts.append(prompt)
            await self._release.wait()
            if cwd is not None:
                (Path(cwd) / "FEATURE.txt").write_text("done\n", encoding="utf-8")
            return AgentResult(ok=True, text="Implemented the change.", model_reported="fake")

    blocking = _BlockingProvider()
    daemon = Daemon(db, tmp_path / "home", blocking, workers_enabled=True)
    app = create_app(daemon, manage_lifecycle=False)
    transport = ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            project_id = await _attach_ungated(client, repo_path)

            task = await client.post(
                f"/api/projects/{project_id}/tasks",
                json={"request": "add a feature file", "auto_approve": True},
            )
            task_id = task.json()["id"]

            # Wait for the worker to claim the task and reach the blocking developer dispatch.
            state = await _task_state_in(client, task_id, "in_progress")
            assert state == "in_progress", f"expected in_progress, got {state!r}"
            # Wait until the orchestrator has actually entered the developer dispatch.
            await wait_until(lambda: blocking.dev_prompts, "developer dispatch never started")

            # Steer the in-flight task: the endpoint must accept it (200) and the daemon
            # must queue the guidance on the orchestrator, pending the next dispatch. (The
            # consume-into-dispatch + clear behaviour is proven deterministically by
            # test_steer_injected_into_next_dispatch_then_cleared.)
            steer_resp = await client.post(
                f"/api/tasks/{task_id}/steer", json={"message": "handle the empty case"}
            )
            assert steer_resp.status_code == 200
            assert steer_resp.json()["steered"] is True
            assert daemon.orchestrator._pending_steers.get(task_id) == "handle the empty case"

            # Release the developer so the task completes cleanly.
            blocking.release()
            state = await _task_state_in(client, task_id, "done", "failed", "cancelled")
            assert state == "done", f"expected done, got {state!r}"
        finally:
            await daemon.shutdown()


# --- Engine audit: every exit path ends cleanly ------------------------------


class _SecurityRaisesWhileTesterRuns(FakeProvider):
    """Parallel reviewers: the tester's dispatch runs until it is cancelled, and the security
    dispatch raises once the tester has started (a provider bug escaping ``run_agent``)."""

    def __init__(self) -> None:
        super().__init__()
        self.tester_started = asyncio.Event()
        self.tester_outcome = "not started"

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
        role = self.role_of(prompt)
        if role == "reviewer:tester":
            self.tester_outcome = "running"
            self.tester_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.tester_outcome = "cancelled"
                raise
        if role == "reviewer:security":
            await self.tester_started.wait()
            raise RuntimeError("security dispatch blew up")
        return await super().run_agent(
            profile=profile, prompt=prompt, timeout_seconds=timeout_seconds, cwd=cwd,
            on_chunk=on_chunk, cancel_event=cancel_event,
        )


async def test_a_raising_parallel_reviewer_cancels_its_siblings(
    db: Database, tmp_path: Path
) -> None:
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": {**_UNGATED_EXECUTION, "parallel_reviewers": True}},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    provider = _SecurityRaisesWhileTesterRuns()
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    async with asyncio.timeout(60):
        assert await orchestrator.process_task(claimed) is False

    # The sibling was stopped (and awaited) before the task ended, not left running.
    assert provider.tester_outcome == "cancelled"
    final = await repo.get_task(db, task.id)
    assert final is not None and final.state is TaskState.failed
    assert final.result_summary == f"unhandled exception processing task {task.id}"
    worktree_path = tmp_path / "home" / "projects" / project.id / "worktrees" / task.id
    assert worktree_path.resolve() not in await _worktree_paths(repo_path)


class _OperatorActsDuringDeveloper(FakeProvider):
    """Runs *act* (what the operator does in their repo meanwhile) once, while the developer of
    the task works."""

    def __init__(self, act: Callable[[], Awaitable[None]]) -> None:
        super().__init__()
        self._act: Callable[[], Awaitable[None]] | None = act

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
        if self.role_of(prompt) == "developer" and self._act is not None:
            act, self._act = self._act, None
            await act()
        return await super().run_agent(
            profile=profile, prompt=prompt, timeout_seconds=timeout_seconds, cwd=cwd,
            on_chunk=on_chunk, cancel_event=cancel_event,
        )


async def _git_ok(cwd: Path, *args: str) -> str:
    code, out = await run_git(cwd, *args)
    assert code == 0, (args, out)
    return out.strip()


async def _merging_task(
    db: Database, tmp_path: Path, provider: FakeProvider, *, target: str = "main"
) -> tuple[Path, str, bool]:
    """Process one auto-merging task into *target* of ``tmp_path/repo``; return the repo, the
    task id and the result. The repo must exist."""
    repo_path = tmp_path / "repo"
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch=target,
        config={"execution": {**_MERGING_EXECUTION, "target_branch": target}},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    async with asyncio.timeout(120):
        result = await orchestrator.process_task(claimed)
    return repo_path, task.id, result


async def _failure_reasons(db: Database, task_id: str) -> list[object]:
    events = await repo.list_events(db, task_id=task_id, limit=10_000)
    return [e.payload.get("reason") for e in events if e.type == "task.failed"]


async def test_merge_into_a_target_checked_out_elsewhere_keeps_the_work(
    db: Database, tmp_path: Path
) -> None:
    """main is checked out in a linked worktree, where the operator commits while the task runs:
    the task is merged there, never failed with its committed branch deleted."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    await _git_ok(repo_path, "checkout", "-b", "side")
    linked = tmp_path / "linked"
    await _git_ok(repo_path, "worktree", "add", str(linked), "main")

    async def operator_commits_on_main() -> None:
        (linked / "OPERATOR.txt").write_text("operator work\n", encoding="utf-8")
        await _git_ok(linked, "add", "-A")
        await _git_ok(linked, "commit", "-m", "operator work")

    provider = _OperatorActsDuringDeveloper(operator_commits_on_main)
    repo_path, task_id, result = await _merging_task(db, tmp_path, provider)

    final = await repo.get_task(db, task_id)
    assert final is not None
    assert (result, final.state, final.result_summary) == (
        True, TaskState.done, "completed in 1 attempt(s); merged=True"
    )
    assert await _git_ok(repo_path, "show", "main:FEATURE.txt") == "done"
    assert await _git_ok(repo_path, "show", "main:OPERATOR.txt") == "operator work"
    assert await _git_ok(linked, "status", "--porcelain") == ""
    assert (linked / "FEATURE.txt").read_text(encoding="utf-8") == "done\n"


async def test_merge_into_a_target_deleted_during_the_task_preserves_the_branch(
    db: Database, tmp_path: Path
) -> None:
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    await _git_ok(repo_path, "branch", "release")

    async def operator_deletes_the_target() -> None:
        await _git_ok(repo_path, "branch", "-D", "release")

    provider = _OperatorActsDuringDeveloper(operator_deletes_the_target)
    repo_path, task_id, result = await _merging_task(db, tmp_path, provider, target="release")

    branch = f"conclave/{task_id}"
    final = await repo.get_task(db, task_id)
    assert final is not None
    assert (result, final.state) == (False, TaskState.failed)
    assert final.result_summary == f"merge error into release; branch {branch} preserved"
    assert await _failure_reasons(db, task_id) == ["merge_error"]
    assert await _git_ok(repo_path, "show", f"{branch}:FEATURE.txt") == "done"
    checkpoints = {cp.node_id: cp for cp in await repo.list_task_checkpoints(db, task_id)}
    assert checkpoints["merge"].status.value == "failed"


async def test_a_dirty_checkout_fails_the_merge_as_an_error_and_keeps_the_operators_file(
    db: Database, tmp_path: Path
) -> None:
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)

    async def operator_drafts_the_same_file() -> None:
        (repo_path / "FEATURE.txt").write_text("operator's draft\n", encoding="utf-8")

    provider = _OperatorActsDuringDeveloper(operator_drafts_the_same_file)
    repo_path, task_id, result = await _merging_task(db, tmp_path, provider)

    branch = f"conclave/{task_id}"
    final = await repo.get_task(db, task_id)
    assert final is not None
    assert (result, final.state) == (False, TaskState.failed)
    assert final.result_summary == f"merge error into main; branch {branch} preserved"
    assert await _failure_reasons(db, task_id) == ["merge_error"]
    assert (repo_path / "FEATURE.txt").read_text(encoding="utf-8") == "operator's draft\n"
    assert await _git_ok(repo_path, "show", f"{branch}:FEATURE.txt") == "done"


async def test_a_workflow_without_a_merge_node_commits_and_keeps_the_branch(
    db: Database, tmp_path: Path
) -> None:
    """The developer's reviewed work is committed on the kept task branch, never discarded."""
    from conclave.config import build_default_workflow

    workflow = build_default_workflow()
    for node in workflow.nodes:
        if node.kind.value == "merge":
            node.enabled = False
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _MERGING_EXECUTION, "workflow": workflow.model_dump(mode="json")},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")

    assert await orchestrator.process_task(claimed) is True

    final = await repo.get_task(db, task.id)
    assert final is not None and final.state is TaskState.done
    assert final.result_summary == "completed in 1 attempt(s); merged=False"
    branch = f"conclave/{task.id}"
    assert final.branch == branch
    assert await _git_ok(repo_path, "show", f"{branch}:FEATURE.txt") == "done"
    code, _ = await run_git(repo_path, "show", "main:FEATURE.txt")
    assert code != 0  # no merge node: the target is untouched
    done = [e.payload for e in await repo.list_events(db, task_id=task.id) if e.type == "task.done"]
    assert done == [{"attempts": 1, "merged": False}]


async def _cancel_once_started(
    db: Database, tmp_path: Path, execution: dict[str, object], started: Path
) -> tuple[str, str, float]:
    """Run an approved task with *execution*; cancel it once the *started* marker exists (a
    command of the task began). Return its project id, its id and the seconds the task took
    after the cancel."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": {"target_branch": "main", **execution}},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    cancel_event = asyncio.Event()
    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")
    orchestrator._cancel_events[task.id] = cancel_event  # in flight, as the worker registers it
    async with asyncio.timeout(120):
        running = asyncio.create_task(orchestrator.process_task(claimed, cancel_event=cancel_event))
        await wait_until(
            lambda: started.exists() or running.done(), "the task's command never started"
        )
        assert started.exists(), "the task ended before its command started"
        assert orchestrator.request_cancel(task.id) is True
        cancelled_at = time.monotonic()
        assert await running is False
    took = time.monotonic() - cancelled_at

    final = await repo.get_task(db, task.id)
    assert final is not None
    assert (final.state, final.result_summary) == (TaskState.cancelled, "cancelled by operator")
    types = [e.type for e in await repo.list_events(db, task_id=task.id, limit=10_000)]
    assert "attempt.failed" not in types and "task.failed" not in types
    assert types.count("task.cancelled") == 1
    return project.id, task.id, took


def _sleeper(marker: Path) -> str:
    """A command that marks it started, then runs until it is stopped."""
    return f"touch {shlex.quote(str(marker))} && sleep 30"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sleep and process groups")
async def test_cancel_stops_a_running_setup_command(db: Database, tmp_path: Path) -> None:
    started = tmp_path / "setup-started"
    _, _, took = await _cancel_once_started(
        db, tmp_path, {"setup_command": _sleeper(started), "allow_no_test_command": True}, started
    )
    assert took < 10


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sleep and process groups")
async def test_cancel_stops_a_running_baseline_and_caches_nothing(
    db: Database, tmp_path: Path
) -> None:
    started = tmp_path / "baseline-started"
    project_id, task_id, took = await _cancel_once_started(
        db, tmp_path, {"baseline_test_command": _sleeper(started)}, started
    )
    assert took < 10
    _, head = await run_git(tmp_path / "repo", "rev-parse", "main")
    assert await repo.get_baseline(db, project_id, head.strip()) is None
    baseline = await repo.get_task_checkpoint(db, task_id, "baseline", attempt=0)
    assert baseline is not None and baseline.status.value != "completed"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sleep and process groups")
async def test_cancel_stops_a_running_gate_command(db: Database, tmp_path: Path) -> None:
    baseline_ran = shlex.quote(str(tmp_path / "baseline-ran"))
    started = tmp_path / "gate-started"
    # The first run (the baseline) passes at once; the next one (the gate) runs until stopped.
    command = f"if [ -e {baseline_ran} ]; then {_sleeper(started)}; else touch {baseline_ran}; fi"
    _, _, took = await _cancel_once_started(
        db, tmp_path, {"baseline_test_command": command}, started
    )
    assert took < 10


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell loop")
async def test_concurrent_tasks_of_two_projects_get_their_own_venv_guidance(
    db: Database, tmp_path: Path
) -> None:
    """Project B (with a provisioned .venv) runs while project A's task is in its setup: A's
    prompts carry no venv guidance, which only B's repo would give."""
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    await _init_repo(repo_a)
    await _init_repo(repo_b)
    (repo_b / ".venv" / "bin").mkdir(parents=True)
    a_waiting, release_a = tmp_path / "a-waiting", tmp_path / "release-a"
    wait = (
        f"touch {shlex.quote(str(a_waiting))}; "
        f"while [ ! -e {shlex.quote(str(release_a))} ]; do sleep 0.05; done"
    )
    project_a = await repo.create_project(
        db, name="a", path=str(repo_a), default_branch="main",
        config={"execution": {**_UNGATED_EXECUTION, "setup_command": wait}},
    )
    project_b = await repo.create_project(
        db, name="b", path=str(repo_b), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    await repo.create_task(
        db, project_id=project_a.id, request="task A: add a feature file",
        state=TaskState.approved,
    )
    await repo.create_task(
        db, project_id=project_b.id, request="task B: add a feature file",
        state=TaskState.approved,
    )
    provider = FakeProvider()
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    claimed_a = await repo.claim_next_approved(db, project_a.id)
    claimed_b = await repo.claim_next_approved(db, project_b.id)
    assert claimed_a is not None and claimed_b is not None

    async with asyncio.timeout(120):
        running_a = asyncio.create_task(orchestrator.process_task(claimed_a))
        await wait_until(
            lambda: a_waiting.exists() or running_a.done(), "task A's setup never started"
        )
        assert a_waiting.exists(), "task A ended before its setup started"
        assert await orchestrator.process_task(claimed_b) is True
        release_a.touch()
        assert await running_a is True

    # The worktree dispatches (the flow review after each task runs in the project's checkout).
    in_worktree = [p for p in provider.prompts if FakeProvider.role_of(p) != "flow_review"]
    prompts_a = [p for p in in_worktree if "task A:" in p]
    prompts_b = [p for p in in_worktree if "task B:" in p]
    assert prompts_a and prompts_b
    assert all("Worktree environment (MANDATORY)" in p for p in prompts_b)
    assert not any("Worktree environment (MANDATORY)" in p for p in prompts_a)


class _DeveloperRaises(FakeProvider):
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
        if self.role_of(prompt) == "developer":
            raise RuntimeError("developer dispatch blew up")
        return await super().run_agent(
            profile=profile, prompt=prompt, timeout_seconds=timeout_seconds, cwd=cwd,
            on_chunk=on_chunk, cancel_event=cancel_event,
        )


@pytest.mark.parametrize("how", ["cancel_in_review", "developer_raises", "cancel_in_hitl_pause"])
async def test_terminal_tasks_leave_no_running_or_waiting_checkpoint(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """A node the task's end interrupted reads skipped (with interrupted) once the task is
    over, never running or waiting for an approval nobody can give any more."""
    monkeypatch.setattr("conclave.engine.orchestrator._REVIEWER_RETRY_BACKOFF_S", 0.0)
    provider: FakeProvider = {
        "cancel_in_review": lambda: FakeProvider(cancel_during="reviewer"),
        "developer_raises": _DeveloperRaises,
        "cancel_in_hitl_pause": FakeProvider,
    }[how]()
    interrupted = {
        "cancel_in_review": {"review", "tester"},
        "developer_raises": {"developer"},
        "cancel_in_hitl_pause": {"developer"},
    }[how]
    final_state = TaskState.failed if how == "developer_raises" else TaskState.cancelled
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main",
        config={"execution": _UNGATED_EXECUTION},
    )
    task = await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    cancel_event = asyncio.Event()
    orchestrator._cancel_events[task.id] = cancel_event
    if how == "cancel_in_hitl_pause":
        orchestrator.set_hitl_checkpoint(task.id, "developer", True)

    async with asyncio.timeout(60):
        running = asyncio.create_task(orchestrator.process_task(claimed, cancel_event=cancel_event))
        if how == "cancel_in_review":
            await provider.dispatch_blocked.wait()
        elif how == "cancel_in_hitl_pause":

            async def paused() -> bool:
                current = await repo.get_task(db, task.id)
                return current is not None and current.state is TaskState.waiting_for_approval

            await wait_until(paused, "the task never paused for the developer's approval")
        if how != "developer_raises":
            assert orchestrator.request_cancel(task.id) is True
        assert await running is False

    final = await repo.get_task(db, task.id)
    assert final is not None and final.state is final_state
    checkpoints = await repo.list_task_checkpoints(db, task.id)
    unfinished = [
        (cp.node_id, cp.status.value)
        for cp in checkpoints
        if cp.status.value in ("running", "waiting_for_approval")
    ]
    assert unfinished == []
    marked = {cp.node_id: cp for cp in checkpoints if cp.artifact.get("interrupted")}
    assert set(marked) == interrupted
    assert all(cp.status.value == "skipped" for cp in marked.values())


@pytest.mark.parametrize("opencode_seat", [True, False])
async def test_setup_and_gate_run_in_the_sandbox_when_an_opencode_agent_takes_part(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opencode_seat: bool
) -> None:
    """Code an opencode worker wrote runs only in the worker sandbox: a task whose agents
    include an opencode one runs its setup, baseline and gate commands there; a Claude-only
    task runs them on the host as before."""
    from conclave.db import ProviderModel
    from conclave.engine import orchestrator as orch_mod
    from conclave.providers.sandbox import SandboxSpec

    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    config: dict[str, object] = {
        "execution": {
            "target_branch": "main",
            "baseline_test_command": "echo ok",
            "setup_command": "echo setup",
        },
    }
    if opencode_seat:
        config["agent_overrides"] = {"reviewer": {"model": "opencode/qwen/qwen3.8-27b"}}
        await repo.save_model_provider(
            db, name="qwen", label="", base_url="https://example.invalid/v1",
            models=[ProviderModel(id="qwen3.8-27b")],
        )
    project = await repo.create_project(
        db, name="t", path=str(repo_path), default_branch="main", config=config
    )
    await repo.create_task(
        db, project_id=project.id, request="add a feature file", state=TaskState.approved
    )
    seen: list[tuple[str, SandboxSpec | None]] = []
    shell, tests = orch_mod.run_shell, orch_mod.run_tests

    async def _shell(cwd: Path, command: str, **kw: object) -> tuple[int, str]:
        seen.append(("setup", kw.pop("sandbox", None)))  # type: ignore[arg-type]
        return await shell(cwd, command, **kw)  # type: ignore[arg-type]

    async def _tests(worktree: Path, command: str | None, **kw: object) -> object:
        seen.append(("gate", kw.pop("sandbox", None)))  # type: ignore[arg-type]
        return await tests(worktree, command, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(orch_mod, "run_shell", _shell)
    monkeypatch.setattr(orch_mod, "run_tests", _tests)
    home = tmp_path / "home"
    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), home)
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    assert await orchestrator.process_task(claimed) is True

    assert {stage for stage, _ in seen} == {"setup", "gate"}
    sandboxes = {spec for _, spec in seen}
    if opencode_seat:
        assert sandboxes == {SandboxSpec(root=home / "projects" / project.id / "sandbox")}
    else:
        assert sandboxes == {None}
    # The task keeps its sandbox when its opencode seat goes: that worker's code stays in it.
    from conclave.config import ConclaveConfig
    from conclave.providers.sandbox import task_sandbox

    claude_only = ConclaveConfig.model_validate({"execution": {"target_branch": "main"}})
    kept = task_sandbox(claude_only, home, project.id, task_id=claimed.id)
    assert (kept is not None) is opencode_seat
