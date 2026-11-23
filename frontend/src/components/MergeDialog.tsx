// Confirms merging a done task's branch into its target branch. The server's refusal (a
// conflict, a branch already merged or gone) is shown here, never swallowed.

import { useRef } from "react";

import { Button, Spinner } from "../ui";
import { useModal } from "../useModal";

export function MergeDialog({
  taskTitle,
  branch,
  target,
  busy,
  error,
  onConfirm,
  onClose,
}: {
  taskTitle: string;
  branch: string;
  target: string;
  busy: boolean;
  error: string | null;
  onConfirm: () => void;
  onClose: () => void;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  useModal(ref, onClose, busy);

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs"
      onClick={() => {
        if (!busy) onClose();
      }}
    >
      <div
        ref={ref}
        role="dialog"
        aria-modal="true"
        aria-labelledby="merge-dialog-title"
        aria-describedby="merge-dialog-body"
        className="w-full max-w-md rounded-xl border border-zinc-800 bg-zinc-900 p-5 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id="merge-dialog-title" className="text-sm font-semibold text-zinc-100">
          Merge into {target}?
        </h2>
        <div id="merge-dialog-body" className="mt-2 space-y-2 text-xs text-zinc-400">
          <p className="break-words text-zinc-300">{taskTitle}</p>
          <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1">
            <dt className="text-zinc-500">From</dt>
            <dd className="truncate font-mono text-zinc-200" title={branch}>
              {branch}
            </dd>
            <dt className="text-zinc-500">Into</dt>
            <dd className="truncate font-mono text-zinc-200" title={target}>
              {target}
            </dd>
          </dl>
          <p>
            Conclave merges the task's branch into {target} and then deletes the branch. Read the
            change in the Changes tab first.
          </p>
        </div>
        {error && (
          <div
            role="alert"
            className="mt-3 break-words rounded-lg border border-rose-800/60 bg-rose-950/40 p-2 text-xs text-rose-200"
          >
            The merge did not happen: {error}
          </div>
        )}
        <div className="mt-4 flex flex-wrap justify-end gap-2">
          <Button variant="ghost" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button variant="primary" onClick={onConfirm} disabled={busy}>
            {busy ? (
              <>
                <Spinner size={12} /> Merging…
              </>
            ) : (
              `Merge into ${target}`
            )}
          </Button>
        </div>
      </div>
    </div>
  );
}
