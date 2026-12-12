// How a task's state and outcome read in the workspace: its status label ("Ready to merge",
// "Merged"), why a failed task stopped and where, what a retry reuses, and the model the
// developer runs. Pure: no React, no DOM, so `taskOutcome.test.ts` covers it in node.

import type { EventRow, Task, TaskCheckpoint, WorkflowGraph } from "./types";

/** The labels the Settings view gives the settings an outcome may point at. */
export const SETTING_LABELS = {
  baseline_test_command: "Authoritative Green-Gate Test Command",
  setup_command: "Worktree Setup Command",
  allow_no_test_command: "Run without a test command",
  auto_merge: "Auto-merge on green",
} as const;

/** A Settings field the UI can open and focus. */
export type SettingsField = "baseline_test_command" | "setup_command";

const TERMINAL = new Set(["done", "failed", "cancelled"]);

/** Whether a task in *state* has finished: nothing runs, so nothing can be steered. */
export function isTerminal(state: string): boolean {
  return TERMINAL.has(state);
}

export interface TaskStatus {
  label: string;
  /** A STATE_COLORS key, or "ready" / "merged" / "nochange" for a done task. */
  tone: string;
}

/** How each task state reads on a badge (an unknown state shows as it is). */
export const STATE_LABELS: Record<string, string> = {
  inbox: "Inbox",
  approved: "Queued",
  in_progress: "Running",
  waiting_for_approval: "Needs approval",
  done: "Done",
  failed: "Failed",
  blocked: "Blocked",
  cancelled: "Cancelled",
};

/**
 * Whether *task* is done though its developer changed nothing (no commit beyond the target): its
 * summary carries the server's note (`_NO_CHANGES_NOTE` in engine/orchestrator.py). Reviewers may
 * pass an empty change, so such a task built nothing the request may have asked for.
 */
export function changedNothing(task: Partial<Pick<Task, "state" | "result_summary">>): boolean {
  return task.state === "done" && (task.result_summary ?? "").includes("; no changes: ");
}

/**
 * The status a task shows. A done task is "Merged" once its change reached the target branch,
 * "Ready to merge" while it waits on its branch (the server's `ready_to_merge`), and plain "Done"
 * when it has nothing to merge (no branch, a branch merged or deleted outside Conclave, or
 * *nothingToMerge*: its diff turned out empty or gone); "No changes" when its developer changed
 * nothing (`changedNothing`).
 */
export function taskStatus(
  task: Pick<Task, "state" | "merged" | "ready_to_merge"> & Partial<Pick<Task, "result_summary">>,
  opts: { nothingToMerge?: boolean } = {},
): TaskStatus {
  if (task.state === "done") {
    if (task.merged) return { label: "Merged", tone: "merged" };
    if (changedNothing(task)) return { label: "No changes", tone: "nochange" };
    if (task.ready_to_merge && !opts.nothingToMerge) {
      return { label: "Ready to merge", tone: "ready" };
    }
  }
  return { label: STATE_LABELS[task.state] ?? task.state, tone: task.state };
}

/**
 * The task *task* runs after (`after_task_id`), or null when it runs after none. `title` is that
 * task's title (its request when untitled) when it is among *tasks*, the loaded list, so the view
 * can select it; null when it is not loaded, and the view shows the id as plain text.
 */
export function runsAfter(
  task: Pick<Task, "after_task_id">,
  tasks: readonly Pick<Task, "id" | "title" | "request">[],
): { id: string; title: string | null } | null {
  const id = task.after_task_id;
  if (!id) return null;
  const found = tasks.find((t) => t.id === id);
  return { id, title: found ? found.title || found.request : null };
}

/**
 * Whether the task may still have a change to read (GET /api/tasks/{id}/diff): a running task's
 * worktree, a done task's branch waiting for its merge, or what a failed commit or merge kept. A
 * merged task's branch is deleted, and a task that stopped otherwise had its worktree and branch
 * removed.
 */
export function mayHaveChange(
  task: Pick<Task, "state" | "ready_to_merge" | "branch" | "result_summary">,
): boolean {
  switch (task.state) {
    case "in_progress":
    case "waiting_for_approval":
      return true;
    case "done":
      return task.ready_to_merge;
    case "failed":
      return Boolean(task.branch) || (task.result_summary ?? "").startsWith("commit failed");
    default:
      return false;
  }
}

const STAGE_LABELS: Record<string, string> = {
  baseline: "Baseline tests",
  setup: "Worktree setup",
  planner: "Planner",
  developer: "Developer",
  review: "Review",
  gate: "Green gate",
  merge: "Merge",
};

/** A stage's name: its workflow node's label when the graph has it, else a built-in name. */
export function stageLabel(stage: string, graph: WorkflowGraph | null): string {
  const node = graph?.nodes.find((n) => n.id === stage);
  if (node?.label) return node.label;
  return STAGE_LABELS[stage] ?? stage;
}

export type OutcomeFix =
  | { kind: "settings"; field: SettingsField; label: string }
  | null;

export interface FailureOutcome {
  /** The reason code (`no_test_command`, `max_retries`, …; `internal`, `setup_failed`). */
  reason: string;
  title: string;
  /** What happened, in plain language (settings by their labels, never their keys). */
  explanation: string;
  /** The stage it stopped at (a workflow node id), or null when it stopped before any ran. */
  stage: string | null;
  stageText: string;
  /** The engine's or the last attempt's own words, when they add something. */
  detail: string | null;
  fix: OutcomeFix;
}

function lastEvent(events: EventRow[], type: string): EventRow | null {
  for (let i = events.length - 1; i >= 0; i--) if (events[i].type === type) return events[i];
  return null;
}

function str(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}

/** The reason code of a failure from its `task.failed` reason or, without one, its summary. */
function reasonCode(eventReason: string | null, summary: string): string {
  const raw = eventReason ?? "";
  if (/^[a-z_]+$/.test(raw)) return raw;
  const text = raw || summary;
  if (text.startsWith("worktree setup failed")) return "setup_failed";
  if (text.startsWith("no test command")) return "no_test_command";
  if (text.startsWith("Claude Code exited with code")) return "engine_not_started";
  if (/^unhandled exception|^worker backstop/.test(text)) return "internal";
  const counted = summary.match(/^failed \(([a-z_]+)\) after/);
  if (counted) return counted[1];
  if (summary.startsWith("merge conflict into")) return "merge_conflict";
  if (summary.startsWith("merge error into")) return "merge_error";
  if (summary.startsWith("commit failed")) return "commit_failed";
  return raw ? "other" : "unknown";
}

/** Why a failed task stopped, where, and what fixes it, from its events and summary. */
export function failureOutcome(
  task: Pick<Task, "result_summary">,
  events: EventRow[],
  graph: WorkflowGraph | null,
): FailureOutcome {
  const failed = lastEvent(events, "task.failed");
  const lastAttempt = lastEvent(events, "attempt.failed");
  const summary = task.result_summary ?? "";
  const eventReason = str(failed?.payload?.reason);
  const reason = reasonCode(eventReason, summary);
  const attempts =
    typeof failed?.payload?.attempts === "number"
      ? failed.payload.attempts
      : Number(summary.match(/after (\d+) attempt/)?.[1] ?? NaN);
  const attemptStage = str(lastAttempt?.payload?.stage);
  const attemptWhy = str(lastAttempt?.payload?.reason) ?? str(lastAttempt?.payload?.error);
  const target = str(failed?.payload?.target);
  const into = target ? `into ${target}` : "into the target branch";

  let stage: string | null = str(failed?.payload?.stage) ?? attemptStage;
  let title = "Failed";
  let explanation = eventReason ?? (summary || "The task failed.");
  let detail: string | null = null;
  let fix: OutcomeFix = null;

  switch (reason) {
    case "no_test_command":
      stage = null;
      title = "No test command";
      explanation =
        `This project has no ${SETTING_LABELS.baseline_test_command}, so no gate could ` +
        "check the change. The task stopped before any agent ran. Set one, or turn on " +
        `"${SETTING_LABELS.allow_no_test_command}" in Settings to run without tests.`;
      fix = { kind: "settings", field: "baseline_test_command", label: "Set a test command" };
      break;
    case "engine_not_started":
      title = "Claude Code did not start";
      explanation = "Claude Code exited before it read the task, so no agent did any work.";
      // The engine's first line and what to check (`claude --version`, the login, the binary).
      detail = summary || null;
      break;
    case "setup_failed":
      stage = "setup";
      title = "Setup command failed";
      explanation =
        `The ${SETTING_LABELS.setup_command} exited with an error while the worktree was ` +
        "prepared, so no agent ran.";
      detail = summary.replace(/^worktree setup failed[^\n]*\n?/, "").trim() || null;
      fix = { kind: "settings", field: "setup_command", label: "Edit the setup command" };
      break;
    case "max_retries": {
      title = "Out of attempts";
      const all = Number.isFinite(attempts)
        ? `all ${attempts} attempt${attempts === 1 ? "" : "s"}`
        : "all its attempts";
      explanation =
        stage === "developer"
          ? `The developer's run failed on ${all}.`
          : `The developer used ${all} without passing ` +
            `${stage ? stageLabel(stage, graph) : "the gate"}.`;
      detail = attemptWhy;
      break;
    }
    case "developer_blocked":
      // The developer's own BLOCKED line: what is missing and where it looked.
      stage = stage ?? "developer";
      title = "Developer blocked";
      explanation =
        "The developer stopped instead of guessing: the task needs something it cannot get " +
        "here (a file or folder, a credential, a service, or a value only you have). Grant " +
        "the developer agent access to it, or put the data in a new request.";
      detail =
        str(failed?.payload?.missing) ??
        summary.match(/; last: developer blocked: (.*)$/)?.[1] ??
        attemptWhy;
      break;
    case "timeout":
      title = "Timed out";
      explanation = `The task ran past its time budget${
        stage ? ` during ${stageLabel(stage, graph)}` : ""
      }.`;
      detail = attemptWhy;
      break;
    case "review_rounds_max":
      title = "Review limit reached";
      explanation = "The reviewers still rejected the change after the most review rounds allowed.";
      detail = attemptWhy;
      break;
    case "max_iterations":
      title = "Workflow loop limit reached";
      explanation = "The workflow went round its retry loop the most times allowed.";
      detail = attemptWhy;
      break;
    case "commit_failed":
      stage = "merge";
      title = "Commit failed";
      explanation =
        "The change passed its checks but could not be committed (a commit hook may have " +
        "refused it). The work is kept in its worktree.";
      break;
    case "merge_conflict":
      stage = "merge";
      title = "Merge conflict";
      explanation = `The change passed but conflicts ${into}. Its branch is kept to resolve by hand.`;
      break;
    case "merge_error":
      stage = "merge";
      title = "Merge failed";
      explanation = `The change passed but git could not merge it ${into}. Its branch is kept.`;
      break;
    case "internal":
      title = "Internal error";
      explanation =
        "Conclave hit an unexpected error while running the task; the daemon log has the details.";
      break;
    default:
      detail = attemptWhy;
  }

  return {
    reason,
    title,
    explanation,
    stage,
    stageText: stage ? stageLabel(stage, graph) : "Before any agent ran",
    detail,
    fix,
  };
}

export interface StageRun {
  id: string;
  label: string;
  status: TaskCheckpoint["status"];
}

/** The workflow's stages that ran (or were skipped), in the graph's order, with their status. */
export function stagesRun(
  graph: WorkflowGraph | null,
  statuses: Record<string, TaskCheckpoint["status"]>,
): StageRun[] {
  const order = graph?.nodes.map((n) => n.id) ?? Object.keys(statuses);
  const seen = new Set(order);
  // Stages outside the graph: setup and the baseline run before it, any other after it.
  const before = ["setup", "baseline"].filter((id) => !seen.has(id));
  const after = Object.keys(statuses).filter((id) => !seen.has(id) && !before.includes(id));
  return [...before, ...order, ...after]
    .filter((id) => statuses[id] !== undefined)
    .map((id) => ({ id, label: stageLabel(id, graph), status: statuses[id] }));
}

/** The attempts a done task took, from its `task.done` event or its summary. */
export function attemptsTaken(task: Pick<Task, "result_summary">, events: EventRow[]): number | null {
  const done = lastEvent(events, "task.done");
  if (typeof done?.payload?.attempts === "number") return done.payload.attempts;
  const m = (task.result_summary ?? "").match(/completed in (\d+) attempt/);
  return m ? Number(m[1]) : null;
}

/** The branch a merged task went into: its `task.merged` event's target, else *fallback*. */
export function mergedInto(events: EventRow[], fallback: string): string {
  return str(lastEvent(events, "task.merged")?.payload?.target) ?? fallback;
}

/** Whether a retry reuses the plan: the planner finished it (a completed first-run planner
 * checkpoint holding the plan) or the task carries one from a planning session. */
export function planReused(
  task: Pick<Task, "plan">,
  checkpoints: TaskCheckpoint[],
): boolean {
  if (task.plan && Object.keys(task.plan).length > 0) return true;
  return checkpoints.some(
    (cp) =>
      cp.node_id === "planner" &&
      cp.attempt === 0 &&
      cp.status === "completed" &&
      typeof cp.artifact?.plan_preamble === "string",
  );
}

/** The one line under "Retry" saying what a rerun of a failed task starts from. */
export function retryLine(
  task: Pick<Task, "plan">,
  checkpoints: TaskCheckpoint[],
  reason: string,
): string {
  const reuse = planReused(task, checkpoints)
    ? "the same request and the plan its planner already made"
    : "the same request (the planner runs again)";
  const kept =
    reason === "merge_conflict" || reason === "merge_error" || reason === "commit_failed"
      ? " The branch kept from this run is replaced."
      : "";
  return `Retry runs the task again from the start on a fresh branch, with ${reuse}.${kept}`;
}

const ENGINE_PREFIX = "claude-code/";

/** The model the developer runs: the workflow's developer node's model, else the developer's
 * agent settings, else the agent defaults (what the orchestrator dispatches), without the
 * engine prefix. Null when none is set (the engine's default). */
export function developerModel(
  config: Record<string, unknown> | null,
  graph: WorkflowGraph | null,
): string | null {
  const devNode = graph?.nodes.find((n) => n.kind === "developer" && n.enabled !== false);
  const agent = devNode?.agent || "developer";
  const record = (v: unknown): Record<string, unknown> =>
    typeof v === "object" && v !== null && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
  const overrides = record(config?.agent_overrides);
  const model =
    str(devNode?.model) ??
    str(record(overrides[agent]).model) ??
    str(record(config?.agent_defaults).model);
  if (!model) return null;
  return model.startsWith(ENGINE_PREFIX) ? model.slice(ENGINE_PREFIX.length) : model;
}

/** The branch a task merges into: the effective `execution.target_branch`, else *fallback*. */
export function mergeTarget(config: Record<string, unknown> | null, fallback: string): string {
  const exec = config?.execution;
  const target =
    typeof exec === "object" && exec !== null
      ? (exec as Record<string, unknown>).target_branch
      : undefined;
  return str(target) ?? fallback;
}

/** What to do after a refused merge, from the server's reason; null when the reason says it. */
export function mergeErrorHint(error: string, branch: string, target: string): string | null {
  if (/merge conflict/i.test(error)) {
    return (
      `The branch ${branch} is kept. Merge it into ${target} by hand in git, or run the ` +
      `request again as a new task, which starts from the current ${target}.`
    );
  }
  if (/already merged/i.test(error)) return `Nothing is left to merge: ${target} has the change.`;
  return null;
}
