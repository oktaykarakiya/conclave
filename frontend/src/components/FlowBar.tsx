// Agent Studio → the flow being edited: pick one of the project's flows (main and named ones),
// add one as a copy of the current flow, make one the default, delete a named one.

import { useEffect, useId, useState } from "react";
import { api } from "../api";
import { type FlowList, MAIN_FLOW, flowLabel, flowNameProblem } from "../flows";
import { readableError } from "../modelProviders";
import type { WorkflowGraph } from "../types";
import { Badge, Button, input } from "../ui";

type Mode = "idle" | "creating" | "confirm-delete";

export function FlowBar({
  projectId,
  flows,
  current,
  dirty,
  graph,
  onSwitch,
  onChanged,
}: {
  projectId: string;
  flows: FlowList | null;
  current: string;
  dirty: boolean;
  /** The graph on the canvas: a new flow made while it has unsaved changes starts from it. */
  graph: WorkflowGraph | null;
  /** Show *name* (the caller reloads its graph). */
  onSwitch: (name: string) => void;
  /** The list changed; show *name* when given. */
  onChanged: (name?: string) => Promise<void>;
}) {
  const uid = useId();
  const [mode, setMode] = useState<Mode>("idle");
  const [pending, setPending] = useState<string | null>(null);
  const [newName, setNewName] = useState("");
  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setMode("idle");
    setPending(null);
    setError(null);
  }, [current]);

  const isDefault = (flows?.default ?? MAIN_FLOW) === current;
  const entry = flows?.flows.find((f) => f.name === current);

  function choose(name: string) {
    if (name === current) return;
    if (dirty) {
      setPending(name);
      return;
    }
    onSwitch(name);
  }

  async function run(action: () => Promise<string | undefined>) {
    setBusy(true);
    setError(null);
    try {
      const next = await action();
      setMode("idle");
      await onChanged(next);
    } catch (e) {
      setError(readableError(e instanceof Error ? e.message : String(e)));
    } finally {
      setBusy(false);
    }
  }

  const nameProblem = mode === "creating" && newName ? flowNameProblem(newName, flows) : null;

  return (
    <div className="space-y-2 rounded-xl border border-zinc-800/90 bg-zinc-900/80 px-3 py-2">
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor={`${uid}-flow`} className="text-xs font-medium text-zinc-300">
          Flow
        </label>
        <select
          id={`${uid}-flow`}
          className={`${input.replace("w-full", "").trim()} w-auto min-w-[10rem] py-1 text-xs`}
          value={current}
          onChange={(e) => choose(e.target.value)}
          disabled={busy}
        >
          {(flows?.flows ?? [{ name: MAIN_FLOW, description: "", nodes: 0 }]).map((f) => (
            <option key={f.name} value={f.name}>
              {flowLabel(f, flows)}
            </option>
          ))}
        </select>
        {isDefault ? (
          <Badge
            text="Default"
            color="bg-emerald-950/70 text-emerald-300 border border-emerald-800/70"
          />
        ) : (
          <Button
            size="sm"
            variant="ghost"
            disabled={busy || dirty}
            title={dirty ? "Save your changes first" : "Tasks that name no flow run this one"}
            onClick={() =>
              void run(async () => {
                await api.setDefaultFlow(projectId, current);
                return current;
              })
            }
          >
            Make default
          </Button>
        )}
        <Button
          size="sm"
          disabled={busy || mode === "creating"}
          onClick={() => {
            setNewName("");
            setDescription("");
            setError(null);
            setMode("creating");
          }}
        >
          New flow
        </Button>
        {current !== MAIN_FLOW && !isDefault && (
          <Button
            size="sm"
            variant="ghost"
            disabled={busy}
            onClick={() => {
              setError(null);
              setMode("confirm-delete");
            }}
          >
            Delete flow
          </Button>
        )}
        <span className="min-w-0 truncate text-[11px] text-zinc-400">
          {current === MAIN_FLOW
            ? "The project's own workflow, with its history and proposals."
            : entry?.description || "A named flow sharing the project's agents."}
        </span>
      </div>

      {pending && (
        <div
          role="alert"
          className="flex flex-wrap items-center gap-2 rounded-lg border border-amber-800/70 bg-amber-950/40 px-2.5 py-1.5 text-xs text-amber-200"
        >
          <span>
            {current} has unsaved changes. Save them first, or leave them to open {pending}.
          </span>
          <Button
            size="sm"
            variant="ghost"
            onClick={() => {
              const next = pending;
              setPending(null);
              onSwitch(next);
            }}
          >
            Discard and open {pending}
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setPending(null)}>
            Stay
          </Button>
        </div>
      )}

      {mode === "creating" && (
        <form
          className="flex flex-wrap items-end gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            const problem = flowNameProblem(newName, flows);
            if (problem) {
              setError(problem);
              return;
            }
            const name = newName.trim();
            void run(async () => {
              await api.createFlow(
                projectId,
                dirty && graph
                  ? { name, description: description.trim(), graph }
                  : { name, description: description.trim(), copy_from: current },
              );
              return name;
            });
          }}
        >
          <label className="block space-y-1">
            <span className="block text-[11px] text-zinc-400">Name</span>
            <input
              className={`${input} w-44 font-mono text-xs`}
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              placeholder="docs-only"
              autoComplete="off"
              spellCheck={false}
              aria-invalid={nameProblem ? true : undefined}
            />
          </label>
          <label className="block min-w-[12rem] flex-1 space-y-1">
            <span className="block text-[11px] text-zinc-400">What it is for (optional)</span>
            <input
              className={`${input} text-xs`}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Light review for documentation changes"
            />
          </label>
          <Button type="submit" size="sm" variant="primary" disabled={busy}>
            {dirty ? "Create from the unsaved changes" : `Create as a copy of ${current}`}
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setMode("idle")}>
            Cancel
          </Button>
        </form>
      )}

      {mode === "confirm-delete" && (
        <div
          role="alertdialog"
          aria-label={`Delete the flow ${current}`}
          className="flex flex-wrap items-center gap-2 rounded-lg border border-rose-900/60 bg-rose-950/20 px-2.5 py-1.5 text-xs text-rose-100"
        >
          <span>Delete the flow {current}? Tasks that still run it must end first.</span>
          <Button
            size="sm"
            variant="danger"
            disabled={busy}
            onClick={() =>
              void run(async () => {
                await api.deleteFlow(projectId, current);
                return MAIN_FLOW;
              })
            }
          >
            Delete {current}
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setMode("idle")}>
            Keep it
          </Button>
        </div>
      )}

      {(error || nameProblem) && (
        <p role="alert" className="text-xs text-rose-300">
          {error ?? nameProblem}
        </p>
      )}
    </div>
  );
}
