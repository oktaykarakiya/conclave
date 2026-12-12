// Settings → .conclave/ folder: whether Conclave keeps the repository's copy of this project's
// knowledge, flows, project agents and settings, whether it is in step, and restoring from it.

import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { readableError } from "../modelProviders";
import { Badge, Button, Card, Spinner } from "../ui";

type State = { enabled: boolean; in_step: boolean; foreign: boolean };
type Report = {
  knowledge: number;
  flows: number;
  agents: number;
  settings: boolean;
  skipped: string[];
  held_back: string[];
};

function statusOf(state: State): { text: string; color: string } {
  if (!state.enabled) return { text: "Off", color: "bg-zinc-800 text-zinc-300 border border-zinc-700" };
  if (state.in_step)
    return { text: "In step", color: "bg-emerald-950/70 text-emerald-300 border border-emerald-800/70" };
  if (state.foreign)
    return { text: "Folder found", color: "bg-sky-950/70 text-sky-200 border border-sky-800/70" };
  return { text: "Change waiting", color: "bg-amber-950/60 text-amber-200 border border-amber-800/70" };
}

function errorText(e: unknown): string {
  return readableError(e instanceof Error ? e.message : String(e));
}

export function ConclaveDirCard({ projectId }: { projectId: string }) {
  const [state, setState] = useState<State | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [confirmRestore, setConfirmRestore] = useState(false);
  const [report, setReport] = useState<Report | null>(null);

  const load = useCallback(async () => {
    try {
      setState(await api.conclaveDirState(projectId));
    } catch (e) {
      setError(errorText(e));
    }
  }, [projectId]);

  useEffect(() => {
    setReport(null);
    setNotice(null);
    setError(null);
    void load();
  }, [load]);

  async function run(name: string, action: () => Promise<string | null>) {
    setBusy(name);
    setError(null);
    setNotice(null);
    try {
      setNotice(await action());
      await load();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(null);
    }
  }

  return (
    <Card className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800/80 pb-3">
        <div className="min-w-0">
          <h2 className="text-sm font-semibold text-zinc-100">.conclave/ folder</h2>
          <p className="text-xs text-zinc-400">
            The repository's copy of this project's knowledge, named flows, project agents and
            settings: Conclave commits each change to the target branch itself (never pushed),
            so a reinstall restores them. Never secrets, run history, commands, sandbox or
            grants, auto-merge, the gate's rules or notifications.
          </p>
        </div>
        {state && <Badge {...statusOf(state)} />}
      </div>
      {state?.enabled && state.foreign && (
        <p className="rounded-lg border border-sky-900/60 bg-sky-950/20 px-3 py-2 text-xs text-sky-100">
          The target branch already has a .conclave/ folder this project has never written
          (another Conclave's, or one written by hand). Conclave leaves it until you restore
          this project from it, or replace it with this project's.
        </p>
      )}
      {state === null && !error && (
        <div className="flex items-center gap-2 text-xs text-zinc-400">
          <Spinner size={12} /> Loading…
        </div>
      )}
      {state && (
        <div className="flex flex-wrap items-center gap-1.5">
          <Button
            size="sm"
            variant={state.enabled ? "ghost" : "primary"}
            disabled={busy !== null}
            onClick={() =>
              void run("toggle", async () => {
                await api.patchConfig(projectId, {
                  execution: { sync_conclave_dir: !state.enabled },
                });
                if (state.enabled) return "Conclave no longer commits .conclave/ changes.";
                const result = await api.syncConclaveDir(projectId);
                return result.status === "committed"
                  ? "Turned on: .conclave/ is committed to the target branch."
                  : result.status === "error"
                    ? `Turned on, but the first commit failed: ${result.message}`
                    : "Turned on: .conclave/ is in step.";
              })
            }
          >
            {busy === "toggle" && <Spinner size={12} />}
            {state.enabled ? "Turn off" : "Keep .conclave/ in the repository"}
          </Button>
          {state.enabled && !state.in_step && (
            <Button
              size="sm"
              variant={state.foreign ? "ghost" : "default"}
              disabled={busy !== null}
              onClick={() =>
                void run("sync", async () => {
                  const result = await api.syncConclaveDir(projectId);
                  return result.status === "error"
                    ? `The commit failed: ${result.message}`
                    : "Committed .conclave/ to the target branch.";
                })
              }
            >
              {busy === "sync" && <Spinner size={12} />}
              {state.foreign ? "Replace it" : "Commit now"}
            </Button>
          )}
          <Button
            size="sm"
            variant={state.foreign ? "primary" : "ghost"}
            disabled={busy !== null}
            onClick={() => {
              setReport(null);
              setConfirmRestore(true);
            }}
          >
            Restore from .conclave/
          </Button>
        </div>
      )}
      {confirmRestore && (
        <div
          role="alertdialog"
          aria-label="Restore from .conclave/"
          className="space-y-2 rounded-lg border border-amber-800/70 bg-amber-950/30 px-3 py-2"
        >
          <p className="text-xs text-amber-100">
            Read the target branch's .conclave/ folder into this project? Its knowledge, flows,
            project agents and settings replace those of the same name here; nothing else is
            deleted. Commands, sandbox, grants, auto-merge, the gate's rules, the target branch
            and notifications are never read from it: set them here.
          </p>
          <div className="flex gap-1.5">
            <Button
              size="sm"
              variant="primary"
              disabled={busy !== null}
              onClick={() =>
                void run("restore", async () => {
                  const result = await api.importConclaveDir(projectId);
                  setReport(result);
                  setConfirmRestore(false);
                  return null;
                })
              }
            >
              {busy === "restore" && <Spinner size={12} />}
              Restore
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setConfirmRestore(false)}>
              Cancel
            </Button>
          </div>
        </div>
      )}
      {report && (
        <div role="status" className="space-y-1 text-xs text-zinc-300">
          <p>
            Restored {report.knowledge} knowledge item(s), {report.flows} flow(s),{" "}
            {report.agents} agent(s){report.settings ? " and the settings" : ""}.
          </p>
          {report.held_back.length > 0 && (
            <p className="text-amber-200">
              Not read from the folder (set them in Settings if you want them):{" "}
              <span className="font-mono">{report.held_back.join(", ")}</span>
            </p>
          )}
          {report.skipped.length > 0 && (
            <ul className="list-disc pl-5 text-amber-200">
              {report.skipped.map((s) => (
                <li key={s}>Skipped {s}</li>
              ))}
            </ul>
          )}
        </div>
      )}
      <p role="status" aria-live="polite" className="text-xs text-emerald-300 empty:hidden">
        {notice}
      </p>
      {error && (
        <p role="alert" className="text-xs text-rose-300">
          {error}
        </p>
      )}
    </Card>
  );
}
