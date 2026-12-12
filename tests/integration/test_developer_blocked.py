"""A developer that stops blocked: the task needs something it cannot get here.

The developer ends its answer with ``BLOCKED: <what is missing; where it looked>`` (engine/
blocked.py). The attempt fails at stage ``developer`` and, with no steer to supply the input, the
task fails at once (``developer_blocked``): no review, gate, retry or post-mortem, no flow
review (it is not a quality failure), and the tasks after it are blocked. A steer the operator
sent while that developer ran is the missing input: the developer runs once more with it, beyond
``max_retries``. Deterministic: throwaway git repositories and the FakeProvider, no LLM.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fake_provider import BLOCKED_ANSWER, BLOCKED_REASON, NEEDS_INPUT_MARKER, FakeProvider

from conclave.bootstrap import seed_global_defaults
from conclave.config import workflow_templates
from conclave.db import CheckpointStatus, Database, Project, Task, TaskState
from conclave.db import repositories as repo
from conclave.engine import Orchestrator, run_git
from conclave.events import EventBus
from conclave.providers import AgentResult, OnChunk, ResolvedProfile

_REQUEST = f"Copy the finance surcharge rates into the code {NEEDS_INPUT_MARKER}"
_EXECUTION = {"target_branch": "main", "baseline_test_command": "echo ok"}


async def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    await run_git(path, "init", "-b", "main")
    await run_git(path, "config", "user.email", "test@example.com")
    await run_git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("# test repo\n", encoding="utf-8")
    await run_git(path, "add", "-A")
    await run_git(path, "commit", "-m", "initial commit")


async def _project(db: Database, tmp_path: Path, **config: Any) -> Project:
    """A project on a fresh repository with a passing test command and the fast_track flow
    (developer, reviewer, gate, merge and the flow review)."""
    repo_path = tmp_path / "repo"
    await _init_repo(repo_path)
    stored: dict[str, Any] = {
        "execution": _EXECUTION,
        "workflow": workflow_templates()["fast_track"].model_dump(mode="json"),
        **config,
    }
    return await repo.create_project(
        db, name="p", path=str(repo_path), default_branch="main", config=stored
    )


async def _run(
    db: Database, orchestrator: Orchestrator, project: Project, request: str = _REQUEST
) -> Task:
    """Process one approved task of *project* to its end; return it as it ended."""
    task = await repo.create_task(
        db, project_id=project.id, request=request, state=TaskState.approved
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None and claimed.id == task.id
    await orchestrator.process_task(claimed)
    final = await repo.get_task(db, task.id)
    assert final is not None
    return final


def _developer_prompts(provider: FakeProvider) -> list[str]:
    return [p for p in provider.prompts if provider.role_of(p) in ("developer", "fixup")]


def _reviewer_prompts(provider: FakeProvider) -> list[str]:
    return [p for p in provider.prompts if provider.role_of(p).startswith("reviewer:")]


class _ActsDuringTheDeveloper(FakeProvider):
    """Steers (*steer*) or cancels the task while its first developer dispatch runs, as an
    operator does, before that dispatch answers."""

    def __init__(self, *, steer: str | None = None, cancel: bool = False) -> None:
        super().__init__()
        self.orchestrator: Orchestrator | None = None
        self.task_id = ""
        self._steer, self._cancel = steer, cancel
        self._acted = False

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
        if not self._acted and self.role_of(prompt) == "developer":
            self._acted = True
            assert self.orchestrator is not None
            if self._steer is not None:
                assert self.orchestrator.request_steer(self.task_id, self._steer)
            if self._cancel:
                assert self.orchestrator.request_cancel(self.task_id)
        return await super().run_agent(
            profile=profile, prompt=prompt, timeout_seconds=timeout_seconds, cwd=cwd,
            on_chunk=on_chunk, cancel_event=cancel_event,
        )


async def _acted_run(
    db: Database, tmp_path: Path, provider: _ActsDuringTheDeveloper, **config: Any
) -> Task:
    project = await _project(db, tmp_path, **config)
    task = await repo.create_task(
        db, project_id=project.id, request=_REQUEST, state=TaskState.approved
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    provider.orchestrator, provider.task_id = orchestrator, task.id
    cancel_event = asyncio.Event()
    orchestrator._cancel_events[task.id] = cancel_event
    await orchestrator.process_task(claimed, cancel_event=cancel_event)
    final = await repo.get_task(db, task.id)
    assert final is not None
    return final


async def test_a_blocked_developer_fails_the_task_at_once(db: Database, tmp_path: Path) -> None:
    await seed_global_defaults(db)  # the built-in personas, the developer's rule included
    project = await _project(db, tmp_path)
    provider = FakeProvider()
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    task = await _run(db, orchestrator, project)

    # One developer dispatch (max_retries is 3 by default), then nothing: no review, no gate,
    # no post-mortem, no flow review.
    assert task.state is TaskState.failed
    (dev_prompt,) = _developer_prompts(provider)
    assert "BLOCKED: <what is missing; where you looked>" in dev_prompt  # persona and rule
    assert _reviewer_prompts(provider) == []
    assert provider.post_mortem_calls == 0
    assert provider.flow_review_calls == 0
    assert await repo.list_verdicts(db, task.id) == []
    assert await repo.list_flow_reviews(db, project.id) == []

    # The reason is on the task, whole.
    reason = f"developer blocked: {BLOCKED_REASON}"
    assert task.result_summary == f"failed (developer_blocked) after 1 attempt(s); last: {reason}"

    checkpoints = await repo.list_task_checkpoints(db, task.id)
    assert {cp.node_id for cp in checkpoints} == {"baseline", "planner", "developer"}
    (dev_cp,) = [cp for cp in checkpoints if cp.node_id == "developer"]
    assert dev_cp.status is CheckpointStatus.failed
    assert dev_cp.artifact == {"blocked": BLOCKED_REASON}

    events = await repo.list_events(db, task_id=task.id)
    (attempt_failed,) = [e for e in events if e.type == "attempt.failed"]
    assert attempt_failed.payload == {
        "n": 1, "stage": "developer", "blocked": True, "reason": reason,
    }
    (task_failed,) = [e for e in events if e.type == "task.failed"]
    assert task_failed.payload == {
        "reason": "developer_blocked",
        "attempts": 1,
        "stage": "developer",
        "blocked": True,
        "missing": BLOCKED_REASON,
    }
    assert not [e for e in events if e.type == "postmortem.draft"]
    ran = {e.payload.get("node_id") for e in events if e.type.startswith("node.")}
    assert ran.isdisjoint({"reviewer", "gate", "merge", "flow-review"})

    # What it wrote before stopping is discarded: nothing reached a branch.
    code, _ = await run_git(Path(project.path), "show", "main:FEATURE.txt")
    assert code != 0
    _, branches = await run_git(Path(project.path), "branch", "--list", f"*{task.id}*")
    assert branches.strip() == ""


async def test_a_steer_sent_while_it_ran_is_the_missing_input(
    db: Database, tmp_path: Path
) -> None:
    # One developer attempt allowed: the steer's round comes on top of it.
    provider = _ActsDuringTheDeveloper(steer="the rates are 2.5% for EU and 4% elsewhere")
    task = await _acted_run(
        db, tmp_path, provider, agent_overrides={"developer": {"max_retries": 1}}
    )

    assert task.state is TaskState.done
    assert task.result_summary is not None
    assert task.result_summary.startswith("completed in 2 attempt(s)")
    first, second = _developer_prompts(provider)
    assert "OPERATOR STEER" not in first
    assert "OPERATOR STEER" in second
    assert "the rates are 2.5% for EU and 4% elsewhere" in second
    assert f"Your previous attempt stopped with BLOCKED: {BLOCKED_REASON}" in second
    # Only the steered attempt was reviewed.
    assert len(_reviewer_prompts(provider)) == 1
    assert provider.post_mortem_calls == 0

    events = await repo.list_events(db, task_id=task.id)
    failures = [e.payload for e in events if e.type == "attempt.failed"]
    assert failures == [
        {"n": 1, "stage": "developer", "blocked": True,
         "reason": f"developer blocked: {BLOCKED_REASON}"},
    ]
    assert [e.payload.get("message") for e in events if e.type == "operator.steer"] == [
        "the rates are 2.5% for EU and 4% elsewhere"
    ]
    assert not [e for e in events if e.type in ("task.failed", "steer.unapplied")]


async def test_a_steer_the_blocked_attempt_already_had_is_not_taken_again(
    db: Database, tmp_path: Path
) -> None:
    # The steer reached the attempt that still stopped blocked: no further round, no loop.
    blocked = AgentResult(ok=True, text=BLOCKED_ANSWER, model_reported="fake")
    project = await _project(db, tmp_path)
    provider = FakeProvider(replies={"developer": [blocked]})
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")
    task = await repo.create_task(
        db, project_id=project.id, request=_REQUEST, state=TaskState.approved
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None
    cancel_event = asyncio.Event()
    orchestrator._cancel_events[task.id] = cancel_event
    assert orchestrator.request_steer(task.id, "look in /srv/finance-old")

    assert await orchestrator.process_task(claimed, cancel_event=cancel_event) is False

    final = await repo.get_task(db, task.id)
    assert final is not None and final.state is TaskState.failed
    assert final.result_summary is not None
    assert final.result_summary.startswith("failed (developer_blocked) after 1 attempt(s)")
    (dev_prompt,) = _developer_prompts(provider)
    assert "look in /srv/finance-old" in dev_prompt


async def test_a_cancel_while_it_ran_cancels_the_task(db: Database, tmp_path: Path) -> None:
    provider = _ActsDuringTheDeveloper(cancel=True)
    task = await _acted_run(db, tmp_path, provider)

    assert task.state is TaskState.cancelled
    events = await repo.list_events(db, task_id=task.id)
    assert not [e for e in events if e.type in ("attempt.failed", "task.failed")]


async def test_the_tasks_after_it_are_blocked(db: Database, tmp_path: Path) -> None:
    project = await _project(db, tmp_path)
    first = await repo.create_task(
        db, project_id=project.id, request=_REQUEST, state=TaskState.approved
    )
    after = await repo.create_task(
        db, project_id=project.id, request="use the rates in the invoice total",
        state=TaskState.approved, after_task_id=first.id,
    )
    claimed = await repo.claim_next_approved(db, project.id)
    assert claimed is not None and claimed.id == first.id
    orchestrator = Orchestrator(db, EventBus(db), FakeProvider(), tmp_path / "home")

    assert await orchestrator.process_task(claimed) is False

    later = await repo.get_task(db, after.id)
    assert later is not None and later.state is TaskState.blocked
    assert await repo.claim_next_approved(db, project.id) is None


async def test_an_answer_that_merely_mentions_blocked_is_not_blocked(
    db: Database, tmp_path: Path
) -> None:
    answer = (
        "Implemented the change. The task was not blocked: every input was in the repository.\n"
        "Nothing is BLOCKED: the gate is green.\n\n"
        "An example of the line I would have written:\n"
        "```\nBLOCKED: the rate table is missing; looked in /srv/finance\n```\n"
    )
    project = await _project(db, tmp_path)
    provider = FakeProvider(developer_text=answer)
    orchestrator = Orchestrator(db, EventBus(db), provider, tmp_path / "home")

    task = await _run(db, orchestrator, project, "add a feature file")

    assert task.state is TaskState.done
    assert len(_developer_prompts(provider)) == 1
    assert len(_reviewer_prompts(provider)) == 1
    # A finished task gets its flow review, as a blocked one does not.
    assert provider.flow_review_calls == 1
    events = await repo.list_events(db, task_id=task.id)
    assert not [e for e in events if e.type == "attempt.failed"]
