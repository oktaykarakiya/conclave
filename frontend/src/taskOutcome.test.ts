import { describe, expect, it } from "vitest";

import {
  changedNothing,
  SETTING_LABELS,
  attemptsTaken,
  developerModel,
  failureOutcome,
  isTerminal,
  mayHaveChange,
  mergeErrorHint,
  mergeTarget,
  mergedInto,
  planReused,
  retryLine,
  runsAfter,
  stageLabel,
  stagesRun,
  taskStatus,
} from "./taskOutcome";
import type { EventRow, TaskCheckpoint, WorkflowGraph, WorkflowNode } from "./types";

let nextId = 1;
function ev(type: string, payload: Record<string, unknown>): EventRow {
  return {
    id: nextId++,
    project_id: "p",
    task_id: "t",
    planning_session_id: null,
    agent: null,
    type,
    payload,
    ts: "2026-11-23T10:00:00+00:00",
  };
}

function node(id: string, kind: WorkflowNode["kind"], over: Partial<WorkflowNode> = {}) {
  return {
    id,
    label: "",
    kind,
    agent: kind === "developer" ? "developer" : null,
    output_contract: "text",
    prompt_template: null,
    triggers: [],
    optional: false,
    enabled: true,
    position_x: 0,
    position_y: 0,
    ...over,
  } as WorkflowNode;
}

const GRAPH = {
  name: "standard",
  nodes: [
    node("planner", "planner"),
    node("developer", "developer"),
    node("review", "reviewer", { label: "Code Review" }),
    node("gate", "gate"),
    node("merge", "merge"),
  ],
  edges: [],
} as unknown as WorkflowGraph;

function cp(over: Partial<TaskCheckpoint>): TaskCheckpoint {
  return {
    id: "c",
    task_id: "t",
    node_id: "planner",
    attempt: 0,
    status: "completed",
    git_tree_sha: null,
    artifact: {},
    created_at: "",
    updated_at: "",
    ...over,
  } as TaskCheckpoint;
}

describe("taskStatus", () => {
  it("names a done task by whether its change was merged", () => {
    expect(taskStatus({ state: "done", merged: true, ready_to_merge: false })).toEqual({
      label: "Merged",
      tone: "merged",
    });
    expect(taskStatus({ state: "done", merged: false, ready_to_merge: true })).toEqual({
      label: "Ready to merge",
      tone: "ready",
    });
  });

  it("is plain Done when there is nothing to merge", () => {
    expect(taskStatus({ state: "done", merged: false, ready_to_merge: false })).toEqual({
      label: "Done",
      tone: "done",
    });
    expect(
      taskStatus({ state: "done", merged: false, ready_to_merge: true }, { nothingToMerge: true })
        .label,
    ).toBe("Done");
  });

  it("names every other state in words, keeping its tone", () => {
    const words: Record<string, string> = {
      inbox: "Inbox",
      approved: "Queued",
      in_progress: "Running",
      waiting_for_approval: "Needs approval",
      failed: "Failed",
      blocked: "Blocked",
      cancelled: "Cancelled",
    };
    for (const [state, label] of Object.entries(words)) {
      expect(taskStatus({ state, merged: false, ready_to_merge: false })).toEqual({
        label,
        tone: state,
      });
    }
    expect(taskStatus({ state: "new_state", merged: false, ready_to_merge: false }).label).toBe(
      "new_state",
    );
  });
});

describe("isTerminal", () => {
  it("is true only for finished tasks", () => {
    expect(["done", "failed", "cancelled"].every(isTerminal)).toBe(true);
    expect(["inbox", "approved", "in_progress", "waiting_for_approval"].some(isTerminal)).toBe(
      false,
    );
  });
});

describe("mayHaveChange", () => {
  const task = (state: string, over: Record<string, unknown> = {}) => ({
    state,
    ready_to_merge: false,
    branch: null as string | null,
    result_summary: null as string | null,
    ...over,
  });

  it("reads a running task's worktree and a done task's branch waiting for its merge", () => {
    expect(mayHaveChange(task("in_progress"))).toBe(true);
    expect(mayHaveChange(task("waiting_for_approval"))).toBe(true);
    expect(mayHaveChange(task("done", { branch: "conclave/t", ready_to_merge: true }))).toBe(true);
  });

  it("skips what is gone: a merged branch, a stopped task's worktree, a task not started", () => {
    // Merged (by Conclave or by hand) or deleted: the server says it is not ready to merge.
    expect(mayHaveChange(task("done", { branch: "conclave/t" }))).toBe(false);
    expect(mayHaveChange(task("done"))).toBe(false);
    expect(mayHaveChange(task("failed"))).toBe(false);
    expect(mayHaveChange(task("cancelled"))).toBe(false);
    expect(mayHaveChange(task("inbox"))).toBe(false);
    expect(mayHaveChange(task("approved"))).toBe(false);
  });

  it("reads what a failed merge or commit kept", () => {
    expect(mayHaveChange(task("failed", { branch: "conclave/t" }))).toBe(true);
    expect(
      mayHaveChange(task("failed", { result_summary: "commit failed (exit 1); work preserved" })),
    ).toBe(true);
  });
});

describe("failureOutcome", () => {
  it("explains a missing test command by the settings' labels, never their keys", () => {
    const out = failureOutcome(
      {
        result_summary:
          "no test command: the green gate would run no tests, so the task stopped without " +
          "running it. Set execution.baseline_test_command (and execution.setup_command …",
      },
      [ev("task.failed", { reason: "no_test_command" })],
      GRAPH,
    );
    expect(out.reason).toBe("no_test_command");
    expect(out.stage).toBeNull();
    expect(out.stageText).toBe("Before any agent ran");
    expect(out.explanation).toContain(SETTING_LABELS.baseline_test_command);
    expect(out.explanation).toContain(SETTING_LABELS.allow_no_test_command);
    expect(`${out.title} ${out.explanation} ${out.detail ?? ""}`).not.toMatch(/execution\./);
    expect(out.fix).toEqual({
      kind: "settings",
      field: "baseline_test_command",
      label: "Set a test command",
    });
  });

  it("shows the engine's own message and the stage it stopped at", () => {
    const message =
      "Claude Code exited with code 1 before reading the task: error: unknown option. Check " +
      "that `claude --version` works and that Claude Code is logged in; CONCLAVE_CLAUDE_BIN …";
    const out = failureOutcome(
      { result_summary: message },
      [ev("task.failed", { reason: "engine_not_started", stage: "planner" })],
      GRAPH,
    );
    expect(out.title).toBe("Claude Code did not start");
    expect(out.stage).toBe("planner");
    expect(out.stageText).toBe("Planner");
    expect(out.detail).toBe(message);
    expect(out.fix).toBeNull();
  });

  it("names the stage the last attempt failed at when attempts ran out", () => {
    const out = failureOutcome(
      { result_summary: "failed (max_retries) after 3 attempt(s); last: pytest gate not green" },
      [
        ev("attempt.failed", { n: 2, stage: "review", reason: "security rejected" }),
        ev("attempt.failed", { n: 3, stage: "gate", reason: "pytest gate not green (exit 1)" }),
        ev("task.failed", { reason: "max_retries", attempts: 3 }),
      ],
      GRAPH,
    );
    expect(out.title).toBe("Out of attempts");
    expect(out.stageText).toBe("Green gate");
    expect(out.explanation).toBe(
      "The developer used all 3 attempts without passing Green gate.",
    );
    expect(out.detail).toBe("pytest gate not green (exit 1)");
  });

  it("says the developer's own run failed when that is where attempts ran out", () => {
    const out = failureOutcome(
      { result_summary: "failed (max_retries) after 3 attempt(s); last: developer run failed" },
      [
        ev("attempt.failed", { n: 3, stage: "developer", reason: "developer run failed" }),
        ev("task.failed", { reason: "max_retries", attempts: 3 }),
      ],
      GRAPH,
    );
    expect(out.stageText).toBe("Developer");
    expect(out.explanation).toBe("The developer's run failed on all 3 attempts.");
  });

  it("says what a blocked developer lacked, from its event or its summary", () => {
    const missing = "the rates file /srv/finance/rates.csv is not readable; looked in /srv";
    const summary = `failed (developer_blocked) after 1 attempt(s); last: developer blocked: ${missing}`;
    const out = failureOutcome(
      { result_summary: summary },
      [
        ev("attempt.failed", {
          n: 1,
          stage: "developer",
          blocked: true,
          reason: `developer blocked: ${missing}`,
        }),
        ev("task.failed", {
          reason: "developer_blocked",
          attempts: 1,
          stage: "developer",
          blocked: true,
          missing,
        }),
      ],
      GRAPH,
    );
    expect(out).toMatchObject({
      reason: "developer_blocked",
      title: "Developer blocked",
      stage: "developer",
      stageText: "Developer",
      detail: missing,
      fix: null,
    });
    expect(out.explanation).toContain("instead of guessing");
    expect(failureOutcome({ result_summary: summary }, [], GRAPH)).toMatchObject({
      reason: "developer_blocked",
      stageText: "Developer",
      detail: missing,
    });
  });

  it("reads the reason from the summary once the events are gone", () => {
    expect(failureOutcome({ result_summary: "failed (timeout) after 2 attempt(s)" }, [], GRAPH).reason).toBe("timeout");
    expect(
      failureOutcome(
        { result_summary: "merge conflict into main; branch conclave/t preserved" },
        [],
        GRAPH,
      ),
    ).toMatchObject({ reason: "merge_conflict", stage: "merge", stageText: "Merge" });
    expect(
      failureOutcome({ result_summary: "worktree setup failed (exit 2):\nnpm ERR! x" }, [], GRAPH),
    ).toMatchObject({
      reason: "setup_failed",
      detail: "npm ERR! x",
      fix: { kind: "settings", field: "setup_command", label: "Edit the setup command" },
    });
    expect(
      failureOutcome({ result_summary: "unhandled exception processing task t" }, [], GRAPH)
        .title,
    ).toBe("Internal error");
  });

  it("uses a workflow node's own label for its stage", () => {
    const out = failureOutcome(
      { result_summary: "failed (review_rounds_max) after 2 attempt(s)" },
      [ev("attempt.failed", { stage: "review", reason: "rejected" })],
      GRAPH,
    );
    expect(out.stageText).toBe("Code Review");
    expect(out.title).toBe("Review limit reached");
  });
});

describe("stages", () => {
  it("labels stages from the graph, else by a built-in name", () => {
    expect(stageLabel("review", GRAPH)).toBe("Code Review");
    expect(stageLabel("gate", GRAPH)).toBe("Green gate");
    expect(stageLabel("baseline", null)).toBe("Baseline tests");
    expect(stageLabel("custom_step", null)).toBe("custom_step");
  });

  it("lists the stages that ran in the graph's order, the baseline first", () => {
    expect(
      stagesRun(GRAPH, {
        gate: "failed",
        developer: "completed",
        planner: "completed",
        baseline: "completed",
      }),
    ).toEqual([
      { id: "baseline", label: "Baseline tests", status: "completed" },
      { id: "planner", label: "Planner", status: "completed" },
      { id: "developer", label: "Developer", status: "completed" },
      { id: "gate", label: "Green gate", status: "failed" },
    ]);
  });
});

describe("a done task", () => {
  it("counts its attempts from its event, else its summary", () => {
    expect(attemptsTaken({ result_summary: "" }, [ev("task.done", { attempts: 2 })])).toBe(2);
    expect(attemptsTaken({ result_summary: "completed in 4 attempt(s); merged=False" }, [])).toBe(4);
    expect(attemptsTaken({ result_summary: null }, [])).toBeNull();
  });

  it("names the branch it was merged into", () => {
    expect(mergedInto([ev("task.merged", { target: "release" })], "main")).toBe("release");
    expect(mergedInto([], "main")).toBe("main");
  });
});

describe("retry", () => {
  it("reuses the plan only when the planner finished it", () => {
    const planned = cp({ artifact: { plan_preamble: "=== PLAN ===" } });
    expect(planReused({ plan: null }, [planned])).toBe(true);
    expect(planReused({ plan: { steps: [] } }, [])).toBe(true);
    expect(planReused({ plan: null }, [cp({ status: "failed" })])).toBe(false);
    expect(planReused({ plan: null }, [cp({ attempt: 1, artifact: { plan_preamble: "x" } })])).toBe(
      false,
    );
  });

  it("says in one line what a rerun starts from", () => {
    expect(retryLine({ plan: null }, [], "max_retries")).toBe(
      "Retry runs the task again from the start on a fresh branch, with the same request " +
        "(the planner runs again).",
    );
    expect(
      retryLine({ plan: { a: 1 } }, [], "merge_conflict"),
    ).toBe(
      "Retry runs the task again from the start on a fresh branch, with the same request and " +
        "the plan its planner already made. The branch kept from this run is replaced.",
    );
  });
});

describe("developerModel", () => {
  const config = {
    agent_defaults: { model: "claude-code/claude-opus-5-5" },
    agent_overrides: { developer: { model: "claude-code/sonnet" }, coder: { model: "x/y" } },
  };

  it("follows the dispatch order: node, the developer's settings, the defaults", () => {
    expect(developerModel(config, GRAPH)).toBe("sonnet");
    expect(developerModel({ agent_defaults: config.agent_defaults }, GRAPH)).toBe(
      "claude-opus-5-5",
    );
    const pinned = {
      ...GRAPH,
      nodes: GRAPH.nodes.map((n) =>
        n.kind === "developer" ? { ...n, model: "claude-code/haiku" } : n,
      ),
    } as WorkflowGraph;
    expect(developerModel(config, pinned)).toBe("haiku");
  });

  it("reads the overrides of the agent the developer node names", () => {
    const coder = {
      ...GRAPH,
      nodes: GRAPH.nodes.map((n) => (n.kind === "developer" ? { ...n, agent: "coder" } : n)),
    } as WorkflowGraph;
    expect(developerModel(config, coder)).toBe("x/y");
  });

  it("is null when nothing names a model", () => {
    expect(developerModel({}, null)).toBeNull();
    expect(developerModel(null, null)).toBeNull();
  });
});

describe("mergeTarget", () => {
  it("is the effective target branch, else the project's branch", () => {
    expect(mergeTarget({ execution: { target_branch: "release" } }, "main")).toBe("release");
    expect(mergeTarget({ execution: {} }, "main")).toBe("main");
    expect(mergeTarget(null, "trunk")).toBe("trunk");
  });
});

describe("mergeErrorHint", () => {
  it("says what to do after a conflict", () => {
    const hint = mergeErrorHint(
      "merge conflict merging conclave/t into main; branch preserved",
      "conclave/t",
      "main",
    );
    expect(hint).toContain("conclave/t is kept");
    expect(hint).toContain("new task");
  });

  it("explains a branch that is already merged, and stays quiet otherwise", () => {
    expect(mergeErrorHint("task branch b is already merged into main", "b", "main")).toBe(
      "Nothing is left to merge: main has the change.",
    );
    expect(mergeErrorHint("task branch not found", "b", "main")).toBeNull();
  });
});

describe("runsAfter", () => {
  const loaded = [
    { id: "a", title: "Add the parser", request: "parse it" },
    { id: "b", title: "", request: "Wire the parser into the CLI" },
  ];

  it("is null for a task that runs after none", () => {
    expect(runsAfter({ after_task_id: null }, loaded)).toBeNull();
    expect(runsAfter({}, loaded)).toBeNull();
  });

  it("names a loaded task by its title, else its request", () => {
    expect(runsAfter({ after_task_id: "a" }, loaded)).toEqual({ id: "a", title: "Add the parser" });
    expect(runsAfter({ after_task_id: "b" }, loaded)).toEqual({
      id: "b",
      title: "Wire the parser into the CLI",
    });
  });

  it("gives no title for a task not in the list", () => {
    expect(runsAfter({ after_task_id: "gone" }, loaded)).toEqual({ id: "gone", title: null });
  });
});

describe("a done task whose developer changed nothing", () => {
  const note =
    "completed in 1 attempt(s); merged=False; no changes: the developer changed nothing, so " +
    "nothing was committed or merged (read its verdicts for why)";

  it("reads as No changes, never as Done or Ready to merge", () => {
    const task = { state: "done", merged: false, ready_to_merge: true, result_summary: note };
    expect(changedNothing(task)).toBe(true);
    expect(taskStatus(task)).toEqual({ label: "No changes", tone: "nochange" });
  });

  it("leaves a built, merged or unfinished task as it was", () => {
    const built = "completed in 1 attempt(s); merged=False";
    expect(changedNothing({ state: "done", result_summary: built })).toBe(false);
    expect(changedNothing({ state: "failed", result_summary: note })).toBe(false);
    expect(changedNothing({ state: "done", result_summary: null })).toBe(false);
    expect(
      taskStatus({ state: "done", merged: true, ready_to_merge: false, result_summary: note }),
    ).toEqual({ label: "Merged", tone: "merged" });
    expect(taskStatus({ state: "done", merged: false, ready_to_merge: true })).toEqual({
      label: "Ready to merge",
      tone: "ready",
    });
  });
});
