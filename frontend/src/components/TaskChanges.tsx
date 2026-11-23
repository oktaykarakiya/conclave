// The task inspector's Changes tab: the files a task changed, each with its +/- counts and a
// collapsible unified diff. Each diff scrolls inside its own block, so a long line never widens
// the page.

import { useMemo, useState } from "react";

import type { DiffFile, DiffLine, TaskDiff } from "../taskDiff";
import { filesNotShown, parseUnifiedDiff, statSummary } from "../taskDiff";
import { Button, FOCUS_RING, Spinner } from "../ui";

export type DiffState =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "ready"; data: TaskDiff }
  | { status: "missing"; message: string }
  | { status: "error"; message: string };

/** Whether a loaded diff has nothing to merge: no branch, or a branch that adds no change. */
export function nothingToMerge(state: DiffState): boolean {
  if (state.status === "missing") return true;
  return state.status === "ready" && !state.data.diff.trim() && !state.data.stat.trim();
}

// Diffs this many lines long or shorter open expanded.
const EXPAND_ALL_MAX_LINES = 400;

const STATUS_BADGE: Record<DiffFile["status"], { letter: string; title: string; color: string }> = {
  added: { letter: "A", title: "Added", color: "bg-emerald-950/80 text-emerald-300" },
  deleted: { letter: "D", title: "Deleted", color: "bg-rose-950/80 text-rose-300" },
  modified: { letter: "M", title: "Modified", color: "bg-zinc-800 text-zinc-300" },
  renamed: { letter: "R", title: "Renamed", color: "bg-sky-950/80 text-sky-300" },
};

const LINE_STYLE: Record<DiffLine["kind"], string> = {
  add: "bg-emerald-950/45 text-emerald-100",
  del: "bg-rose-950/45 text-rose-100",
  ctx: "text-zinc-300",
  hunk: "bg-indigo-950/40 text-indigo-300",
  note: "text-zinc-500 italic",
};

const LINE_MARK: Record<DiffLine["kind"], string> = {
  add: "+",
  del: "-",
  ctx: " ",
  hunk: "",
  note: "",
};

function FileDiff({
  file,
  open,
  onToggle,
}: {
  file: DiffFile;
  open: boolean;
  onToggle: () => void;
}) {
  const badge = STATUS_BADGE[file.status];
  const bodyId = `diff-${file.path.replace(/[^A-Za-z0-9_-]/g, "_")}`;
  return (
    <div className="min-w-0 overflow-hidden rounded-lg border border-zinc-800 bg-zinc-950/60">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={bodyId}
        onClick={onToggle}
        className={`flex w-full min-w-0 items-center gap-2 px-2.5 py-1.5 text-left text-xs hover:bg-zinc-900/80 ${FOCUS_RING}`}
      >
        <span aria-hidden="true" className="w-3 shrink-0 text-zinc-500">
          {open ? "▾" : "▸"}
        </span>
        <span
          title={badge.title}
          className={`shrink-0 rounded px-1 font-mono text-[10px] font-semibold ${badge.color}`}
        >
          {badge.letter}
        </span>
        <span className="min-w-0 flex-1 truncate font-mono text-zinc-200" title={file.path}>
          {file.oldPath ? `${file.oldPath} → ${file.path}` : file.path}
        </span>
        {file.binary ? (
          <span className="shrink-0 text-[11px] text-zinc-500">binary</span>
        ) : (
          <span className="shrink-0 font-mono text-[11px] tabular-nums">
            <span className="text-emerald-400">+{file.additions}</span>{" "}
            <span className="text-rose-400">−{file.deletions}</span>
          </span>
        )}
      </button>
      {open && (
        <div
          id={bodyId}
          role="region"
          aria-label={`Changes in ${file.path}`}
          tabIndex={0}
          className={`max-h-[28rem] overflow-auto border-t border-zinc-800 ${FOCUS_RING}`}
        >
          {file.lines.length === 0 ? (
            <div className="px-3 py-2 text-[11px] text-zinc-500">
              {file.binary ? "Binary file: no text diff." : "No line changes (mode or name only)."}
            </div>
          ) : (
            <div className="w-max min-w-full py-1 font-mono text-[11.5px] leading-5">
              {file.lines.map((line, idx) => (
                <div key={idx} className={`flex ${LINE_STYLE[line.kind]}`}>
                  <span className="w-10 shrink-0 select-none pr-1 text-right text-zinc-600 tabular-nums">
                    {line.oldNo ?? ""}
                  </span>
                  <span className="w-10 shrink-0 select-none pr-2 text-right text-zinc-600 tabular-nums">
                    {line.newNo ?? ""}
                  </span>
                  <span aria-hidden="true" className="w-3 shrink-0 select-none">
                    {LINE_MARK[line.kind]}
                  </span>
                  <span className="whitespace-pre pr-4">{line.text || " "}</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function TaskChanges({
  state,
  taskState,
  merged,
  branch,
  target,
  onRefresh,
}: {
  state: DiffState;
  taskState: string;
  merged: boolean;
  /** The task's recorded branch, if it had one. */
  branch: string | null;
  target: string;
  onRefresh: () => void;
}) {
  const files = useMemo(
    () => (state.status === "ready" ? parseUnifiedDiff(state.data.diff) : []),
    [state],
  );
  const totalLines = useMemo(() => files.reduce((n, f) => n + f.lines.length, 0), [files]);
  // Per-file open state; unset files follow the default for the diff's size.
  const [openFiles, setOpenFiles] = useState<Record<string, boolean>>({});
  const defaultOpen = totalLines <= EXPAND_ALL_MAX_LINES;

  if (state.status === "idle" || state.status === "loading") {
    return (
      <div className="flex items-center justify-center gap-2 py-10 text-xs text-zinc-500">
        <Spinner size={14} /> Loading the change…
      </div>
    );
  }

  if (state.status === "error") {
    return (
      <div
        role="alert"
        className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-rose-800/60 bg-rose-950/40 px-3 py-2 text-xs text-rose-200"
      >
        <span className="min-w-0 break-words">Could not load the change: {state.message}</span>
        <Button size="sm" onClick={onRefresh}>
          Try again
        </Button>
      </div>
    );
  }

  if (state.status === "missing") {
    const why = merged
      ? `This task's change was merged into ${target} and its branch removed, so the change is now part of ${target}.`
      : taskState === "inbox" || taskState === "approved"
        ? "Nothing yet: the task has not started."
        : taskState === "failed" || taskState === "cancelled"
          ? "No change to show: the task's branch was removed when it stopped."
          : taskState === "done" && branch
            ? `Nothing left to merge: the branch ${branch} was merged or deleted outside Conclave.`
            : "No change to show: the task has no worktree or branch.";
    return (
      <div className="rounded-lg border border-zinc-800 bg-zinc-950/50 px-3 py-6 text-center text-xs text-zinc-400">
        {why}
      </div>
    );
  }

  const data = state.data;
  const summary = statSummary(data.stat);
  const additions = files.reduce((n, f) => n + f.additions, 0);
  const deletions = files.reduce((n, f) => n + f.deletions, 0);
  const notShown = data.truncated ? filesNotShown(data.stat, files) : [];
  const isOpen = (f: DiffFile) => openFiles[f.path] ?? defaultOpen;
  const setAll = (open: boolean) =>
    setOpenFiles(Object.fromEntries(files.map((f) => [f.path, open])));

  if (files.length === 0 && !summary) {
    return (
      <div className="rounded-lg border border-zinc-800 bg-zinc-950/50 px-3 py-6 text-center text-xs text-zinc-400">
        {data.source === "worktree"
          ? "No change in the worktree yet."
          : `The task's branch adds no change to ${target}.`}
      </div>
    );
  }

  return (
    <div className="min-w-0 space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-zinc-300">
          <span className="font-medium">
            {summary?.files ?? files.length} file{(summary?.files ?? files.length) === 1 ? "" : "s"}{" "}
            changed
          </span>
          <span className="font-mono tabular-nums">
            <span className="text-emerald-400">+{summary?.insertions ?? additions}</span>{" "}
            <span className="text-rose-400">−{summary?.deletions ?? deletions}</span>
          </span>
          <span className="text-zinc-500">
            {data.source === "worktree"
              ? "live worktree (still running)"
              : `branch vs ${target}${data.head ? ` · ${data.head.slice(0, 7)}` : ""}`}
          </span>
        </div>
        <div className="flex items-center gap-1">
          <Button size="sm" variant="ghost" onClick={() => setAll(true)}>
            Expand all
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setAll(false)}>
            Collapse all
          </Button>
          <Button size="sm" variant="ghost" onClick={onRefresh} title="Reload the change">
            Refresh
          </Button>
        </div>
      </div>

      {data.truncated && (
        <div
          role="note"
          className="rounded-lg border border-amber-700/60 bg-amber-950/40 px-3 py-2 text-xs text-amber-200"
        >
          The diff is too large to show in full, so it is cut short
          {notShown.length > 0
            ? `: ${notShown.length} more file${notShown.length === 1 ? "" : "s"} changed (${notShown.join(", ")}).`
            : "; the last file shown may be incomplete."}{" "}
          The file list and counts above cover the whole change.
        </div>
      )}

      {files.map((f) => (
        <FileDiff
          key={f.path}
          file={f}
          open={isOpen(f)}
          onToggle={() => setOpenFiles((cur) => ({ ...cur, [f.path]: !isOpen(f) }))}
        />
      ))}
    </div>
  );
}
