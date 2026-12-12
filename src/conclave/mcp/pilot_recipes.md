# Conclave Pilot Recipes

One `## Recipe: <job>` section per job; `conclave_get_pilot_guide(section="recipes")` lists them
and `section="recipe: <job>"` returns one. Each is also an MCP prompt (`recipes.py`), which
fills in its inputs. A value in angle brackets is one to fill in.

## Recipe: start

Orientation at the start of a session. Change nothing here: look and report.

1. `conclave_list_projects()`. None: use `recipe: attach a repository`.
2. For each project (or the one the user names; its `id` is `<project_id>`):
   `conclave_get_project_status(project_id=<project_id>)`.
   - `paused: true`: its worker starts no task. Tell the user.
   - `awaiting_user.flow_proposals` not empty: flow changes wait for the user's decision.
3. `conclave_list_tasks(project_id=<project_id>)` (the 50 newest). Note:
   - `ready_to_merge: true`: done, waits for review and merge.
   - `failed` or `blocked`: needs investigation.
   - `waiting_for_approval`: paused at a checkpoint for a person.
   - `inbox`: waits for approval.
   - `approved`, `in_progress`: queued or running. Nothing to do.
4. Tell the user in a few lines what waits in each project. Ask what to do.
5. Then fetch the recipe for the job: waiting merges `recipe: review and merge`, a failure
   `recipe: investigate a failure`, proposals `recipe: flow proposals`, new work
   `recipe: run a task` (one change) or `recipe: plan a goal` (many changes).

Never: merge, approve, cancel or decide anything in this recipe.
Details: `conclave_get_pilot_guide(section="1")`.

## Recipe: attach a repository

Inputs: `<path>`, the repository's top folder. The user's test command: <test_command>

1. `conclave_list_projects()`. A project has this `path`: stop, use it.
2. With a shell: `git -C <path> rev-parse --show-toplevel` must print `<path>`, and
   `git -C <path> branch --show-current` is `<branch>`, where tasks merge. No shell: ask the
   user for `<branch>`.
3. `<test>`: the user's test command; none given: find it (README, `package.json`,
   `pyproject.toml`, `Makefile`, CI files) and ask the user to confirm.
4. A task's fresh worktree has nothing installed: tests that need dependencies need
   `<setup>` (`uv sync`, `npm ci`).
5. With a shell, run `<setup>` and `<test>` on `<branch>`. The tests must pass (exit 0), or
   every task fails. Red: stop and tell the user.
6. `conclave_attach_project(name=<folder_name>, path=<path>, default_branch=<branch>,
   baseline_test_command=<test>, setup_command=<setup>)`. No `<setup>`: leave it out.
   Its `id` is `<project_id>`.
7. `conclave_get_config(project_id=<project_id>)`: check `execution.target_branch` and
   `execution.baseline_test_command`. Tell the user the `id`.
8. Propose a small first task (`recipe: run a task`). `engine_not_started`: the operator
   fixes the engine (the summary says how). A command not found: add the tool's folder to
   `execution.sandbox_tool_paths`.

Never: set `allow_no_test_command` unless the user wants no tests.
Details: `conclave_get_pilot_guide(section="3")`.

## Recipe: run a task

Inputs: project `<project>`. The user's request:
<request>

1. `conclave_list_projects()`: the project whose `id` or `name` is `<project>`. Its `id` is
   `<project_id>`. None: ask the user.
2. Write `<spec>`: the problem in 1-2 sentences; exact names (files, functions, fields,
   errors); numbered rules and edge cases; what must not change; the tests to add. Unclear
   or cut off: ask first.
3. `conclave_create_task(project_id=<project_id>, title=<title>, request=<spec>)`. Its `id`
   is `<task_id>`.
4. Each minute: `conclave_get_task(task_id=<task_id>)`. `task.state` `approved`
   or `in_progress`: wait. `waiting_for_approval`: tell the user. `failed` or `blocked`: use
   `recipe: investigate a failure`. `done`: go on.
5. Read `task.result_summary` and the `verdicts`.
6. `conclave_get_task_events(task_id=<task_id>, types=["agent.dispatched", "agent.result"])`
   (max 500: repeat with `after_id` = the last `id`): each `agent.result` `model_reported`
   must name the `model` of its `agent.dispatched`. Else stop; tell the user.
7. `conclave_get_task_diff(task_id=<task_id>)`: does it do what `<spec>` says, with tests?
   No deleted or skipped tests, nothing unrelated?
8. Good and `ready_to_merge: true`: `conclave_merge_task(task_id=<task_id>)`, check
   `merged: true`. Not good: do not merge; tell the user why, propose a follow-up task.

Never: start a task on the same files before this one is merged.
Details: `conclave_get_pilot_guide(section="6")`.

## Recipe: review and merge

Inputs: project `<project>`.

1. `conclave_list_projects()`: the project whose `id` or `name` is `<project>`. Its `id` is
   `<project_id>`.
2. `conclave_list_tasks(project_id=<project_id>, state="done")`. Keep those with
   `ready_to_merge: true`. Take them one at a time, oldest first (the list is newest first);
   its `id` is `<task_id>`.
3. `conclave_get_task(task_id=<task_id>)`: read `task.request`, `task.result_summary` and
   the `verdicts`. A `test integrity` note: tests were removed or skipped.
4. `conclave_get_task_diff(task_id=<task_id>, stat_only=true)`, then
   `conclave_get_task_diff(task_id=<task_id>, max_bytes=50000)` (`truncated: true`: there is
   more). Review it as a pull request: does it do what the request says, with tests?
5. `conclave_get_task_events(task_id=<task_id>, types=["agent.dispatched", "agent.result"])`
   (max 500: repeat with `after_id` = the last `id`): each `agent.result` `model_reported`
   names the `model` of its `agent.dispatched`.
6. All good: `conclave_merge_task(task_id=<task_id>)`, check `merged: true`, then the next
   task. Not good: skip it; tell the user why, propose a follow-up task.
7. Removed or skipped tests: merge only if the request asked for it.
8. Merge conflict: stop, tell the user. Error with `retry`: local changes block the
   checkout; ask the user to clear them, then retry.

Never: merge without reading the diff; merge two tasks at once.
Details: `conclave_get_pilot_guide(section="8")`.

## Recipe: plan a goal

Inputs: project `<project>`. The user's goal:
<goal>

1. `conclave_list_projects()`: the project whose `id` or `name` is `<project>`. Its `id` is
   `<project_id>`.
2. Write `<prompt>`: the goal, its constraints and when it is done. Unclear: ask first.
3. `conclave_create_planning_session(project_id=<project_id>, prompt=<prompt>)`. Its `id`
   is `<session_id>`.
4. Each minute: `conclave_get_planning_session(session_id=<session_id>)`. `session.status`
   `active`: wait; to add guidance, `conclave_interject_planning_message(session_id=<session_id>,
   content=<guidance>)`. `stable`: go on.
5. Read `tasks`. Leaves (nodes with no children) become tasks. Their developers see nothing
   of the discussion: each leaf's `description` must hold every name, rule and test.
   Show the user the leaves in order. Not good: with the user's ok,
   `conclave_cancel_planning_session(session_id=<session_id>)` and plan again.
6. The user agrees: `conclave_approve_planning_session(session_id=<session_id>)`. The first
   of `task_ids` (the session's task) is `<root_id>`.
7. `conclave_cascade_approve_task(task_id=<root_id>)`. They run one at a time, in order.
8. Each must be merged before the next starts: `recipe: review and merge`.
9. A failure blocks the tasks after it. Use `recipe: investigate a failure`; once fixed,
   `conclave_cascade_approve_task(task_id=<root_id>)` again.

Never: approve a plan the user has not seen.
Details: `conclave_get_pilot_guide(section="9")`.

## Recipe: flow proposals

Inputs: project `<project>`.

A proposal changes how a flow runs. Only the user decides it.

1. `conclave_list_projects()`: the project whose `id` or `name` is `<project>`. Its `id` is
   `<project_id>`.
2. `conclave_list_workflow_proposals(project_id=<project_id>, state="pending")`. None: tell
   the user and stop.
3. For each proposal (`id` is `<proposal_id>`):
   `conclave_list_flow_reviews(project_id=<project_id>, proposal_id=<proposal_id>)`. Count
   the runs with `outcome` `noted` by `detail.assessment`: `supports`, `contradicts`,
   `neutral`.
4. Tell the user, per proposal: the `flow`; what changes (`reason.changes`); why
   (`reason.summary`, `reason.evidence`); what the team lacks (`reason.missing`); what
   Conclave refused (`reason.dropped`); the counts from step 3.
5. Wait for the user's answer: approve or reject, and why. Asked for your view: give it, then
   still wait.
6. Only then: `conclave_decide_workflow_proposal(project_id=<project_id>,
   proposal_id=<proposal_id>, decision="approve", reason=<the user's words>)`, or
   `decision="reject"`. Check `state`.
7. Approval refused because the flow changed: tell the user. Rejecting it lets the next review
   propose again.

Never: approve or reject on your own; change the flow yourself to apply a proposal.
Details: `conclave_get_pilot_guide(section="8")`.

## Recipe: investigate a failure

Inputs: task `<task_id>`.

1. `conclave_get_task(task_id=<task_id>)`. `task.result_summary` ends with why the last
   attempt failed. `blocked`: investigate the failed task before it
   (`task.after_task_id` or `task.parent_task_id`).
2. `conclave_get_task_events(task_id=<task_id>, types=["attempt.failed", "task.failed",
   "agent.", "postmortem.draft"])` (max 500: repeat with `after_id` = the last `id`). Read
   their `stage`, `reason`, `error` (an `agent.result` with `ok: false`) and `analysis` (the
   `postmortem.draft`: cause and a rewritten spec).
3. The `verdicts` of step 1: each reviewer's `verdict` and `reason`.
4. Find the cause:
   - `no_test_command` or `worktree setup failed`: fix the project's commands, not the code.
   - Every attempt failed at `stage` `gate`: run the tests on the target branch; red there
     too: fix the branch or the command.
   - `engine_not_started`: the operator must fix the engine.
   - Reviewers rejected: the spec missed what they asked for.
   - `model_reported` is not the configured model: stop.
5. Tell the user what failed, with the evidence, in a few lines. Propose one next step: a new
   task with a rewritten spec (`conclave_create_task`), a steer while it runs
   (`conclave_steer_task`), or a fix, then `conclave_approve_task(task_id=<task_id>)`.
6. Act only after the user agrees.

Never: approve a failed task again unchanged; it fails the same way.
Details: `conclave_get_pilot_guide(section="11")`.
