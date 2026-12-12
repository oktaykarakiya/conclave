"""Operator-triggered merge of a finished task, shared by the REST API and the MCP server.

When ``execution.auto_merge`` is off a done task keeps its committed branch. This
helper merges that branch into the project's target branch through the orchestrator's
own :meth:`Orchestrator._merge` (guarded fast-forward / merge commit, conflict abort),
then finishes exactly like the auto-merge path: ``task.merged`` event and branch deletion.
Its checks, the merge, the read of the merged target and the cleanup all run under the
per-target :meth:`Orchestrator.merge_lock`, so no concurrent merge into the same target can
slip between them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import resolve_project_config
from ..db import Database, Project, Task, TaskState
from ..db import repositories as repo
from ..events import EventBus, EventType
from .gitio import run_git
from .orchestrator import MergeResult, Orchestrator, _resolve_target_branch
from .task_diff import _find_task_branch
from .worktree import WorktreeManager


class TaskMergeError(RuntimeError):
    """A task could not be merged (``status_code`` drives the REST reply)."""

    def __init__(self, detail: str, status_code: int) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


async def _branch_sha(repo_path: Path, branch: str) -> str | None:
    code, out = await run_git(
        repo_path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"
    )
    return out.strip() if code == 0 and out.strip() else None


async def _branches_ahead_of(repo_path: Path, target: str) -> set[str] | None:
    """The local branches holding a commit *target* lacks (``origin/<target>`` when there is no
    local *target*), from one ``git for-each-ref``; ``None`` when git cannot tell."""
    if not repo_path.is_dir():
        return None
    for base in (target, f"origin/{target}"):
        code, out = await run_git(
            repo_path, "for-each-ref", f"--no-merged={base}", "--format=%(refname)", "refs/heads/"
        )
        if code == 0:
            return {
                line.removeprefix("refs/heads/") for line in out.splitlines() if line.strip()
            }
    return None


async def with_merge_state(db: Database, tasks: list[Task]) -> list[Task]:
    """*tasks* with ``merged`` (:func:`repositories.with_merged`) and ``ready_to_merge``.

    A task is ready to merge when it is done, not merged, and its branch still holds a commit its
    project's target branch lacks: a branch merged or deleted outside Conclave (by hand in git)
    leaves nothing to merge. One ``git for-each-ref`` per project in the list; when git cannot
    tell (no repository, no target branch), a done unmerged task with a branch counts as ready.
    """
    tasks = await repo.with_merged(db, tasks)
    waiting = [t for t in tasks if t.state == TaskState.done and not t.merged and t.branch]
    if not waiting:
        return tasks
    ahead: dict[str, set[str] | None] = {}
    for project_id in dict.fromkeys(t.project_id for t in waiting):
        project = await repo.get_project(db, project_id)
        if project is None:
            ahead[project_id] = None
            continue
        config = await resolve_project_config(db, project)
        ahead[project_id] = await _branches_ahead_of(
            Path(project.path), _resolve_target_branch(project, config)
        )
    ready: set[str] = set()
    for t in waiting:
        branches = ahead[t.project_id]
        if branches is None or t.branch in branches:
            ready.add(t.id)
    return [t.model_copy(update={"ready_to_merge": True}) if t.id in ready else t for t in tasks]


async def waiting_for_merge(db: Database, project_id: str) -> set[str]:
    """The ids of *project_id*'s ``approved`` tasks that must not start yet for a merge.

    A task waits while its parent or the task it runs after (``after_task_id``) is done but still
    ready to merge (:func:`with_merge_state`): started now, it would build on a target branch
    without that work. It starts once that work is merged, by the operator or by auto-merge. A
    done task with nothing to merge (no branch, its branch merged or deleted) holds nothing up.

    A dependency not yet done counts as waiting too: the claim would skip its dependents anyway,
    but a swarm's running task can finish, unmerged, between this read and the claim, which this
    read could no longer see. The worker passes the result to
    :func:`~conclave.db.repositories.claim_next_approved` as ``skip``. One git call for the
    project, and none when no approved task has a done dependency with a branch to merge.
    """
    approved = await repo.list_tasks(db, project_id, TaskState.approved)
    needs = {
        t.id: [dep for dep in (t.parent_task_id, t.after_task_id) if dep] for t in approved
    }
    dep_ids = {dep for deps in needs.values() for dep in deps}
    if not dep_ids:
        return set()
    deps = await with_merge_state(db, await repo.get_tasks(db, dep_ids))
    settled = {t.id for t in deps if t.state == TaskState.done and not t.ready_to_merge}
    return {tid for tid, deps_of in needs.items() if any(d not in settled for d in deps_of)}


# The states cascade approval moves to approved: a task waiting for its first approval, one that
# failed, one blocked by a task before it, one cancelled.
CASCADE_APPROVABLE = (TaskState.inbox, TaskState.failed, TaskState.blocked, TaskState.cancelled)
_CASCADE_MAX = 1000


async def cascade_approve(db: Database, bus: EventBus, root: Task) -> list[str]:
    """Approve *root* and every task below it (its subtasks, breadth first), the ones in
    :data:`CASCADE_APPROVABLE`; the REST and MCP cascade approval. Cycle-safe, at most 1000
    tasks. Returns the ids approved, in order; emits ``task.approved`` for each."""
    approved: list[str] = []
    visited: set[str] = {root.id}
    queue = [root]
    while queue and len(visited) <= _CASCADE_MAX:
        current = queue.pop(0)
        if current.state in CASCADE_APPROVABLE:
            await repo.set_task_state(db, current.id, TaskState.approved)
            await bus.emit(
                type=EventType.task_approved,
                project_id=current.project_id,
                task_id=current.id,
                payload={"cascade": True, "root": root.id},
            )
            approved.append(current.id)
        for child in await repo.get_child_tasks(db, current.id):
            if child.id not in visited:
                visited.add(child.id)
                queue.append(child)
    return approved


async def merge_task(
    orchestrator: Orchestrator, project: Project, task: Task
) -> dict[str, Any]:
    """Merge a done task's branch into the project's target branch."""
    if task.state != TaskState.done:
        raise TaskMergeError(f"task is {task.state}, not done", 409)

    config = await resolve_project_config(orchestrator._db, project)
    target = _resolve_target_branch(project, config)
    repo_path = Path(project.path)

    # The branch (and commit) this request is for, looked up before waiting on the lock: a
    # concurrent merge of the same task may merge and delete the branch meanwhile, and its
    # commit then still shows this request was already served.
    requested = await _find_task_branch(repo_path, config, task) if repo_path.is_dir() else None
    if requested is None:
        raise TaskMergeError("task branch not found", 404)

    async with orchestrator.merge_lock(target):
        # _merge assumes the target exists; without it git runs in a missing merge worktree.
        target_sha = await _branch_sha(repo_path, target)
        if target_sha is None:
            raise TaskMergeError(f"target branch not found: {target}", 404)
        found = await _find_task_branch(repo_path, config, task)
        branch, branch_sha = found if found is not None else requested
        code, _ = await run_git(repo_path, "merge-base", "--is-ancestor", branch_sha, target_sha)
        if code == 0:
            raise TaskMergeError(f"task branch {branch} is already merged into {target}", 409)
        if found is None:
            raise TaskMergeError("task branch not found", 404)

        result = await orchestrator._merge(repo_path, target, branch, task.id)
        if result == MergeResult.conflict:
            raise TaskMergeError(
                f"merge conflict merging {branch} into {target}; branch preserved", 409
            )
        if result != MergeResult.success:
            raise TaskMergeError(f"transient merge error into {target}; retry", 503)
        merged_sha = await _branch_sha(repo_path, target)

        await repo.update_task_fields(
            orchestrator._db, task.id, result_summary=f"merged into {target} by operator"
        )
        await orchestrator._bus.emit(
            type=EventType.task_merged, project_id=task.project_id, task_id=task.id,
            payload={"target": target},
        )
        wm = WorktreeManager(
            repo_path, orchestrator._home / "projects" / project.id / "worktrees"
        )
        await wm.cleanup(task.id, branch)
    return {
        "task_id": task.id,
        "merged": True,
        "target": target,
        "branch": branch,
        "target_sha": merged_sha,
    }
