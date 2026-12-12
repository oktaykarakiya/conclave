// The operator's actions on one bug candidate (try it again, close it), wherever candidates are
// listed. None while its fix runs or once it is fixed (bugActions).

import { useState } from "react";
import { api } from "../api";
import { BUG_ACTION_HINT, BUG_ACTION_LABEL, type BugAction, bugActions } from "../bugActions";
import { readableError } from "../modelProviders";
import type { BugCandidate } from "../types";
import { Button, Spinner } from "../ui";

export function BugCandidateActions({
  c,
  label,
  onDone,
  className = "mt-2",
}: {
  c: BugCandidate;
  /** What the candidate is called in the group's name ("Actions for <label>"). */
  label: string;
  onDone: () => void;
  className?: string;
}) {
  const actions = bugActions(c.status);
  const [busy, setBusy] = useState<BugAction | null>(null);
  const [error, setError] = useState("");
  if (actions.length === 0) return null;

  async function run(action: BugAction) {
    setBusy(action);
    setError("");
    try {
      await api.bugCandidateAction(c.id, action);
      onDone();
    } catch (e) {
      setError(readableError(e instanceof Error ? e.message : String(e)));
    } finally {
      setBusy(null);
    }
  }

  return (
    <div
      role="group"
      aria-label={`Actions for ${label}`}
      className={`flex flex-wrap items-center gap-2 ${className}`}
    >
      {actions.map((action) => (
        <Button
          key={action}
          size="sm"
          variant={action === "retry" ? "default" : "ghost"}
          disabled={busy !== null}
          title={BUG_ACTION_HINT[action]}
          className="min-h-[32px]"
          onClick={(e) => {
            e.stopPropagation();
            void run(action);
          }}
        >
          {busy === action && <Spinner size={12} />}
          {BUG_ACTION_LABEL[action]}
        </Button>
      ))}
      {error && (
        <span role="alert" className="text-xs text-rose-300">
          {error}
        </span>
      )}
    </div>
  );
}
