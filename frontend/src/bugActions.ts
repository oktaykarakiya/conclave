import type { BugStatus } from "./types";

/** What the operator can do with a bug candidate (mirrors repositories.OPERATOR_*_FROM). */
export type BugAction = "retry" | "close";

const RETRY_FROM: ReadonlySet<BugStatus> = new Set<BugStatus>([
  "deferred",
  "declined_needs_human",
  "dismissed_false_positive",
]);
const CLOSE_FROM: ReadonlySet<BugStatus> = new Set<BugStatus>([
  "discovered",
  "reproduced",
  "deferred",
  "declined_needs_human",
]);

/** The actions a candidate in *status* offers, in display order. */
export function bugActions(status: BugStatus): BugAction[] {
  const out: BugAction[] = [];
  if (RETRY_FROM.has(status)) out.push("retry");
  if (CLOSE_FROM.has(status)) out.push("close");
  return out;
}

export const BUG_ACTION_LABEL: Record<BugAction, string> = {
  retry: "Try again",
  close: "Close",
};

/** What each action does, for its tooltip and accessible description. */
export const BUG_ACTION_HINT: Record<BugAction, string> = {
  retry:
    "Send it back to the bug fixer: it is fixed again when it has a proven test, else proved again.",
  close: "Close it as not worth fixing; you can try it again later.",
};
