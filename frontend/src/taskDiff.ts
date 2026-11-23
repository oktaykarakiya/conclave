// A task's change as the Changes tab shows it: the unified diff of GET /api/tasks/{id}/diff
// split into files, each with its +/- counts and lines. Pure: no React, no DOM.

export type DiffLineKind = "add" | "del" | "ctx" | "hunk" | "note";

export interface DiffLine {
  kind: DiffLineKind;
  text: string;
  /** The line's number on the old side (removed and context lines), else null. */
  oldNo: number | null;
  /** The line's number on the new side (added and context lines), else null. */
  newNo: number | null;
}

export type DiffFileStatus = "added" | "deleted" | "modified" | "renamed";

export interface DiffFile {
  /** The file's path after the change (before it, for a deleted file). */
  path: string;
  /** The path before a rename, else null. */
  oldPath: string | null;
  status: DiffFileStatus;
  binary: boolean;
  additions: number;
  deletions: number;
  lines: DiffLine[];
}

export interface TaskDiff {
  task_id: string;
  source: "worktree" | "branch";
  base: string;
  head: string | null;
  stat: string;
  diff: string;
  truncated: boolean;
}

const HUNK = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/;

/** A path of a diff header line, without its `a/` or `b/` side and any C-style quoting. */
function headerPath(raw: string): string | null {
  let text = raw.trim();
  if (text === "/dev/null") return null;
  if (text.startsWith('"') && text.endsWith('"') && text.length >= 2) {
    text = text
      .slice(1, -1)
      .replace(/\\(["\\])/g, "$1")
      .replace(/\\t/g, "\t")
      .replace(/\\n/g, "\n");
  }
  if (text.startsWith("a/") || text.startsWith("b/")) text = text.slice(2);
  return text;
}

/** The `b/` path of a `diff --git a/x b/x` line (used only when no ---/+++ line names it). */
function gitHeaderPath(line: string): string {
  const rest = line.slice("diff --git ".length);
  const quoted = rest.match(/"b\/((?:[^"\\]|\\.)*)"$/);
  if (quoted) return headerPath(`"b/${quoted[1]}"`) ?? rest;
  const plain = rest.lastIndexOf(" b/");
  return plain >= 0 ? rest.slice(plain + 3) : rest;
}

function newFile(header: string): DiffFile {
  return {
    path: gitHeaderPath(header),
    oldPath: null,
    status: "modified",
    binary: false,
    additions: 0,
    deletions: 0,
    lines: [],
  };
}

/**
 * Split a `git diff` into files. Each file counts its added and removed lines from its hunks,
 * and its lines keep their order (hunk headers included). A diff cut short (the endpoint's
 * `truncated`) yields the files up to the cut, the last one as far as it got.
 */
export function parseUnifiedDiff(diff: string): DiffFile[] {
  const files: DiffFile[] = [];
  let file: DiffFile | null = null;
  // Lines still expected in the current hunk, old side and new side.
  let oldLeft = 0;
  let newLeft = 0;
  // The numbers the next old-side and new-side lines have.
  let oldNo = 0;
  let newNo = 0;
  const lines = diff.split("\n");
  if (lines.length > 0 && lines[lines.length - 1] === "") lines.pop();

  for (const line of lines) {
    const inHunk = oldLeft > 0 || newLeft > 0;
    if (inHunk && file) {
      const mark = line[0];
      if (mark === "+") {
        file.additions++;
        newLeft--;
        file.lines.push({ kind: "add", text: line.slice(1), oldNo: null, newNo: newNo++ });
        continue;
      }
      if (mark === "-") {
        file.deletions++;
        oldLeft--;
        file.lines.push({ kind: "del", text: line.slice(1), oldNo: oldNo++, newNo: null });
        continue;
      }
      if (mark === " " || line === "") {
        oldLeft--;
        newLeft--;
        file.lines.push({ kind: "ctx", text: line.slice(1), oldNo: oldNo++, newNo: newNo++ });
        continue;
      }
      if (mark === "\\") {
        file.lines.push({ kind: "note", text: line, oldNo: null, newNo: null });
        continue;
      }
      // Anything else ends the hunk early (a malformed or cut diff); read it as a header.
      oldLeft = 0;
      newLeft = 0;
    }

    if (line.startsWith("diff --git ")) {
      file = newFile(line);
      files.push(file);
      continue;
    }
    if (!file) continue;
    if (line.startsWith("\\")) {
      file.lines.push({ kind: "note", text: line, oldNo: null, newNo: null });
      continue;
    }
    const hunk = HUNK.exec(line);
    if (hunk) {
      oldNo = Number(hunk[1]);
      newNo = Number(hunk[3]);
      oldLeft = hunk[2] === undefined ? 1 : Number(hunk[2]);
      newLeft = hunk[4] === undefined ? 1 : Number(hunk[4]);
      file.lines.push({ kind: "hunk", text: line, oldNo: null, newNo: null });
      continue;
    }
    if (line.startsWith("new file mode")) file.status = "added";
    else if (line.startsWith("deleted file mode")) file.status = "deleted";
    else if (line.startsWith("rename from ")) {
      file.status = "renamed";
      file.oldPath = line.slice("rename from ".length);
    } else if (line.startsWith("rename to ")) {
      file.status = "renamed";
      file.path = line.slice("rename to ".length);
    } else if (line.startsWith("Binary files ") || line === "GIT binary patch") {
      file.binary = true;
    } else if (line.startsWith("--- ")) {
      const old = headerPath(line.slice(4));
      if (old === null) file.status = "added";
      else if (file.status === "deleted") file.path = old;
    } else if (line.startsWith("+++ ")) {
      const next = headerPath(line.slice(4));
      if (next === null) file.status = "deleted";
      else file.path = next;
    }
  }
  return files;
}

export interface StatSummary {
  files: number;
  insertions: number;
  deletions: number;
}

/** The totals line of `git diff --stat` ("3 files changed, 10 insertions(+), 2 deletions(-)"). */
export function statSummary(stat: string): StatSummary | null {
  const last = stat
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean)
    .pop();
  if (!last) return null;
  const files = last.match(/(\d+) files? changed/);
  if (!files) return null;
  const ins = last.match(/(\d+) insertions?\(\+\)/);
  const del = last.match(/(\d+) deletions?\(-\)/);
  return {
    files: Number(files[1]),
    insertions: ins ? Number(ins[1]) : 0,
    deletions: del ? Number(del[1]) : 0,
  };
}

/** The file names `git diff --stat` lists (as it prints them: a long one may start with `...`). */
export function statPaths(stat: string): string[] {
  const paths: string[] = [];
  for (const line of stat.split("\n")) {
    const bar = line.lastIndexOf(" | ");
    if (bar < 0) continue;
    const path = line.slice(0, bar).trim();
    if (path) paths.push(path);
  }
  return paths;
}

/** Whether *shown* (a parsed file) is the file a `--stat` entry names. */
function sameFile(statPath: string, shown: DiffFile): boolean {
  const names = [shown.path, shown.oldPath].filter((p): p is string => Boolean(p));
  // A rename prints as "old => new" or "dir/{old => new}": match on the new name's tail.
  const arrow = statPath.split(" => ");
  const tail = arrow[arrow.length - 1].replace(/[{}]/g, "");
  const bare = tail.startsWith("...") ? tail.slice(3) : tail;
  return names.some((n) => n === bare || n.endsWith(bare) || n.endsWith(`/${bare}`));
}

/** The changed files of *stat* missing from the parsed (cut short) diff. */
export function filesNotShown(stat: string, shown: DiffFile[]): string[] {
  return statPaths(stat).filter((p) => !shown.some((f) => sameFile(p, f)));
}
