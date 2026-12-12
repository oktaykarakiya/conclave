// The banner at the top of a finished task's inspector: what ran, where it stopped and why,
// and the one action that moves it on (fix the setting, retry, or merge).

import type React from "react";

import type { MergeResult } from "../api";
import type { SettingsField, StageRun } from "../taskOutcome";
import {
  attemptsTaken,
  changedNothing,
  failureOutcome,
  mergedInto,
  retryLine,
  stagesRun,
} from "../taskOutcome";
import type { EventRow, Task, TaskCheckpoint, WorkflowGraph } from "../types";
import { Button, Spinner } from "../ui";
import type { DiffState } from "./TaskChanges";
import { nothingToMerge } from "./TaskChanges";
import { CheckIcon, CloseIcon, PauseIcon } from "./icons";

const STAGE_MARK: Record<
  StageRun["status"],
  { mark: React.ReactNode; color: string; says: string }
> = {
  completed: { mark: <CheckIcon size={11} />, color: "text-emerald-300", says: "completed" },
  failed: { mark: <CloseIcon size={11} />, color: "text-rose-300", says: "failed" },
  skipped: { mark: "–", color: "text-zinc-500", says: "skipped" },
  running: { mark: "…", color: "text-amber-300", says: "stopped while running" },
  waiting_for_approval: { mark: <PauseIcon size={11} />, color: "text-sky-300", says: "stopped while waiting" },
};

function StagesRow({ stages }: { stages: StageRun[] }) {
  // Nothing ran: the banner's "before any agent ran" / "before any stage ran" already says so.
  if (stages.length === 0) return null;
  // When nothing failed or stopped, one line says so (the pipeline bar below lists them).
  if (stages.every((s) => s.status === "completed" || s.status === "skipped")) {
    const ran = stages.filter((s) => s.status === "completed").length;
    const skipped = stages.length - ran;
    return (
      <p className="mt-1.5 text-[11px] text-zinc-300">
        <CheckIcon size={11} className="mr-1 align-[-1px] text-emerald-300" />
        {ran} stage{ran === 1 ? "" : "s"} ran, all passed
        {skipped > 0 ? ` (${skipped} skipped)` : ""}.
      </p>
    );
  }
  return (
    <ul aria-label="Stages" className="mt-1.5 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[11px]">
      {stages.map((s) => {
        const m = STAGE_MARK[s.status];
        return (
          <li key={s.id} className="flex items-center gap-1 text-zinc-300">
            <span aria-hidden="true" className={`inline-flex font-semibold ${m.color}`}>
              {m.mark}
            </span>
            <span>{s.label}</span>
            <span className="sr-only">: {m.says}</span>
          </li>
        );
      })}
    </ul>
  );
}

function Shell({
  tone,
  bannerRef,
  children,
}: {
  tone: "failed" | "ready" | "merged" | "neutral";
  bannerRef?: React.Ref<HTMLElement>;
  children: React.ReactNode;
}) {
  const colors = {
    failed: "border-rose-800/70 bg-rose-950/40",
    ready: "border-teal-700/60 bg-teal-950/30",
    merged: "border-emerald-800/60 bg-emerald-950/30",
    neutral: "border-zinc-800 bg-zinc-950/50",
  }[tone];
  return (
    <section
      ref={bannerRef}
      tabIndex={-1}
      aria-label="Task outcome"
      className={`mt-2.5 rounded-lg border px-3 py-2.5 text-xs outline-none ${colors}`}
    >
      {children}
    </section>
  );
}

export function TaskOutcome({
  task,
  events,
  checkpoints,
  graph,
  nodeStatuses,
  target,
  diffState,
  lastMerge,
  busy,
  bannerRef,
  onRetry,
  onMerge,
  onViewChanges,
  onFix,
}: {
  task: Task;
  events: EventRow[];
  checkpoints: TaskCheckpoint[];
  graph: WorkflowGraph | null;
  nodeStatuses: Record<string, TaskCheckpoint["status"]>;
  target: string;
  diffState: DiffState;
  /** The merge just made from this view, for its commit; null otherwise. */
  lastMerge: MergeResult | null;
  busy: boolean;
  bannerRef?: React.Ref<HTMLElement>;
  onRetry: () => void;
  onMerge: () => void;
  onViewChanges: () => void;
  onFix: (field: SettingsField) => void;
}) {
  const stages = stagesRun(graph, nodeStatuses);
  const attempts = attemptsTaken(task, events);
  const tries =
    attempts === null ? "" : ` in ${attempts} attempt${attempts === 1 ? "" : "s"}`;

  if (task.state === "failed") {
    const out = failureOutcome(task, events, graph);
    return (
      <Shell tone="failed" bannerRef={bannerRef}>
        <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
              <h3 className="text-[13px] font-semibold text-rose-100">{out.title}</h3>
              <span className="text-rose-300/90">
                {out.stage ? `Stopped at ${out.stageText}` : out.stageText}
              </span>
            </div>
            <p className="mt-1 leading-relaxed text-rose-100/90">{out.explanation}</p>
            {out.detail && (
              <pre className="mt-1.5 max-h-28 overflow-auto whitespace-pre-wrap break-words rounded-md bg-black/30 p-2 font-mono text-[11px] text-rose-100/90">
                {out.detail}
              </pre>
            )}
            <StagesRow stages={stages} />
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            {out.fix && (
              <Button size="sm" variant="primary" onClick={() => out.fix && onFix(out.fix.field)}>
                {out.fix.label}
              </Button>
            )}
            <Button
              size="sm"
              variant={out.fix ? "default" : "primary"}
              disabled={busy}
              onClick={onRetry}
            >
              Retry
            </Button>
          </div>
        </div>
        <p className="mt-2 border-t border-rose-900/50 pt-1.5 text-[11px] text-zinc-400">
          {retryLine(task, checkpoints, out.reason)}
        </p>
      </Shell>
    );
  }

  if (task.state === "done") {
    const merged = task.merged || lastMerge !== null;
    if (merged) {
      const into = lastMerge?.target ?? mergedInto(events, target);
      const sha = lastMerge?.target_sha ?? null;
      const byOperator =
        lastMerge !== null || /by operator$/.test(task.result_summary ?? "");
      return (
        <Shell tone="merged" bannerRef={bannerRef}>
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <h3 className="text-[13px] font-semibold text-emerald-200">
              Merged into <span className="font-mono">{into}</span>
              {sha && (
                <span className="font-mono font-normal text-emerald-300/80"> · {sha.slice(0, 7)}</span>
              )}
            </h3>
          </div>
          <p className="mt-1 text-emerald-100/85">
            Passed its checks{tries} and was merged{" "}
            {byOperator ? "by you" : "automatically (Auto-merge on green)"}.
          </p>
          <StagesRow stages={stages} />
        </Shell>
      );
    }
    if (changedNothing(task)) {
      return (
        <Shell tone="neutral" bannerRef={bannerRef}>
          <h3 className="text-[13px] font-semibold text-zinc-200">Done · no changes</h3>
          <p className="mt-1 text-zinc-400">
            The developer changed nothing, so nothing was committed or merged. If the request
            asked for a change, it was not built: its reviewers' verdicts say why.
          </p>
          <StagesRow stages={stages} />
        </Shell>
      );
    }
    if (!task.ready_to_merge || nothingToMerge(diffState)) {
      return (
        <Shell tone="neutral" bannerRef={bannerRef}>
          <h3 className="text-[13px] font-semibold text-zinc-200">Done · nothing to merge</h3>
          <p className="mt-1 text-zinc-400">
            {diffState.status === "ready"
              ? `Passed its checks${tries}, but its branch adds no change to ${target}.`
              : task.branch
                ? `Passed its checks${tries}. Its branch ${task.branch} holds nothing ${target} lacks: it was merged or deleted outside Conclave.`
                : `Passed its checks${tries}; it left no branch to merge (its workflow commits nothing).`}
          </p>
          <StagesRow stages={stages} />
        </Shell>
      );
    }
    const loading = diffState.status !== "ready";
    return (
      <Shell tone="ready" bannerRef={bannerRef}>
        <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0 flex-1">
            <h3 className="text-[13px] font-semibold text-teal-100">Ready to merge</h3>
            <p className="mt-1 leading-relaxed text-teal-50/85">
              Passed its checks{tries}. Its change waits on its branch: read it in Changes, then
              merge it into <span className="font-mono">{target}</span>.
            </p>
            <StagesRow stages={stages} />
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            <Button size="sm" variant="default" onClick={onViewChanges}>
              View changes
            </Button>
            <Button size="sm" variant="primary" disabled={busy || loading} onClick={onMerge}>
              {loading && diffState.status === "loading" ? <Spinner size={12} /> : null}
              Merge into {target}
            </Button>
          </div>
        </div>
      </Shell>
    );
  }

  if (task.state === "cancelled") {
    const stopped = [...stages].reverse().find((s) => s.status !== "completed");
    return (
      <Shell tone="neutral" bannerRef={bannerRef}>
        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
          <h3 className="text-[13px] font-semibold text-zinc-200">Cancelled</h3>
          <span className="text-zinc-400">
            {stopped ? `Stopped at ${stopped.label}` : "Stopped before any stage ran"}
          </span>
        </div>
        <p className="mt-1 text-zinc-400">The task was cancelled; nothing more runs.</p>
        <StagesRow stages={stages} />
      </Shell>
    );
  }

  return null;
}
