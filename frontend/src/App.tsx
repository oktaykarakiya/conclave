import type React from "react";
import { useCallback, useEffect, useRef, useState } from "react";

import { api } from "./api";
import { GLOBAL_PRESET, attachGateError, attachGateFields, presetEffects } from "./attachForm";
import { HistoryView } from "./pages/HistoryView";
import { AgentStudioView as AgentStudioViewBase } from "./pages/AgentStudioView";
import { SettingsView } from "./pages/SettingsView";
import { WorkspaceView } from "./pages/WorkspaceView";
import { Button, Spinner, input } from "./ui";
import type {
  EngineQuotaGate,
  EventRow,
  Project,
  ProjectMode,
  StoreItem,
  TaskCheckpoint,
} from "./types";
import type { SettingsField } from "./taskOutcome";
import { errorText, useFeedback } from "./components/feedback";
import { CloseIcon, LogoIcon } from "./components/icons";
import { modeQuestion } from "./components/projectMode";
import { unsavedLabels } from "./unsaved";
import { useModal } from "./useModal";
import type { StreamSubscribe } from "./useStream";
import { useStream, useStreamListener } from "./useStream";

export type MainView = "workspace" | "studio" | "history" | "settings";

const MAIN_VIEWS: { id: MainView; label: string }[] = [
  { id: "workspace", label: "Workspace" },
  { id: "studio", label: "Agent Studio" },
  { id: "history", label: "History & Logs" },
  { id: "settings", label: "Settings" },
];

// How often the usage-limit banner re-reads the gates (quota.* events refresh it at once).
const QUOTA_POLL_MS = 30_000;

const AgentStudioView = AgentStudioViewBase as React.ComponentType<{
  projectId?: string | null;
  project?: Project | null;
  subscribe?: StreamSubscribe;
  liveNodeStatuses?: Record<string, TaskCheckpoint["status"]>;
  nodeStatuses?: Record<string, TaskCheckpoint["status"]>;
}>;

/** The node a node.* or hitl.* event is about, and the status it reports. */
function liveNodeStatus(
  event: EventRow,
): [nodeId: string, status: TaskCheckpoint["status"]] | null {
  const nodeId =
    typeof event.payload?.workflow_node_id === "string"
      ? event.payload.workflow_node_id
      : typeof event.payload?.node_id === "string"
        ? event.payload.node_id
        : null;
  if (!nodeId) return null;
  switch (event.type) {
    case "node.started":
      return [nodeId, "running"];
    case "node.waiting_for_approval":
    case "hitl.waiting":
      return [nodeId, "waiting_for_approval"];
    case "node.completed":
    case "hitl.resolved": {
      const rs = event.payload?.status;
      return [
        nodeId,
        rs === "failed" || rs === "skipped" || rs === "running" || rs === "waiting_for_approval"
          ? rs
          : "completed",
      ];
    }
    default:
      return null;
  }
}

export default function App() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [mainView, setMainView] = useState<MainView>("workspace");
  // A Settings field to focus when Settings opens (a failed task's "Set a test command").
  const [settingsFocus, setSettingsFocus] = useState<SettingsField | null>(null);
  const clearSettingsFocus = useCallback(() => setSettingsFocus(null), []);
  const [globalStudioOpen, setGlobalStudioOpen] = useState(false);
  const [paused, setPaused] = useState(false);
  const [showAttach, setShowAttach] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [lastMcpCall, setLastMcpCall] = useState<{ tool: string; ts: number } | null>(
    null,
  );
  const [liveNodeStatuses, setLiveNodeStatuses] = useState<
    Record<string, TaskCheckpoint["status"]>
  >({});

  const { confirm, toast } = useFeedback();

  const [quotaGates, setQuotaGates] = useState<EngineQuotaGate[]>([]);

  const stream = useStream(selectedId);

  const refreshQuota = useCallback(async () => {
    try {
      setQuotaGates((await api.engineQuota()).gates);
    } catch {
      /* ignore background refresh errors */
    }
  }, []);

  useEffect(() => {
    void refreshQuota();
    const timer = setInterval(() => void refreshQuota(), QUOTA_POLL_MS);
    return () => clearInterval(timer);
  }, [refreshQuota]);

  const refreshProjects = useCallback(async () => {
    try {
      const ps = await api.listProjects();
      setProjects(ps);
      setSelectedId((cur) => {
        if (cur && ps.some((p) => p.id === cur)) return cur;
        return ps[0]?.id ?? null;
      });
    } catch {
      /* ignore background refresh errors */
    }
  }, []);

  const reload = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const ps = await api.listProjects();
      setProjects(ps);
      setSelectedId((cur) => {
        if (cur && ps.some((p) => p.id === cur)) return cur;
        return ps[0]?.id ?? null;
      });
    } catch (e) {
      setError(String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void reload();
  }, [reload]);

  useEffect(() => {
    setLiveNodeStatuses({});
  }, [selectedId]);

  // Each event once, in arrival order (several can arrive before React renders).
  useStreamListener(stream.subscribe, {
    onEvent: (event) => {
      if (event.type === "quota.waiting" || event.type === "quota.resumed") {
        void refreshQuota();
      } else if (event.type === "project.created" && event.payload?.project) {
        const newProject = event.payload.project as unknown as Project;
        if (newProject && typeof newProject.id === "string") {
          setProjects((prev) => {
            const exists = prev.some((p) => p.id === newProject.id);
            return exists
              ? prev.map((p) => (p.id === newProject.id ? newProject : p))
              : [...prev, newProject];
          });
          setSelectedId((cur) => (cur === null ? newProject.id : cur));
        }
      } else if (
        event.type === "project.deleted" &&
        typeof event.payload?.project_id === "string"
      ) {
        const deletedId = event.payload.project_id;
        setProjects((prev) => {
          const next = prev.filter((p) => p.id !== deletedId);
          setSelectedId((cur) =>
            cur === deletedId ? (next[0]?.id ?? null) : cur,
          );
          return next;
        });
      } else if (event.type === "project.paused") {
        if (event.project_id === selectedId && typeof event.payload?.paused === "boolean") {
          setPaused(event.payload.paused);
        }
      } else if (event.type === "project.updated" || event.type === "workflow.evolved") {
        if (event.payload?.project) {
          const updated = event.payload.project as unknown as Project;
          if (updated && typeof updated.id === "string") {
            setProjects((prev) =>
              prev.map((p) => (p.id === updated.id ? updated : p)),
            );
          }
        }
        void refreshProjects();
      } else if (event.type === "system.reloaded") {
        if (event.payload?.frontend_rebuilt === true) {
          window.location.reload();
          return;
        }
        void refreshProjects();
      } else if (event.type === "mcp.tool_called") {
        const toolName =
          typeof event.payload?.tool === "string"
            ? event.payload.tool
            : "tool";
        setLastMcpCall({ tool: toolName, ts: Date.now() });
      } else {
        const update = liveNodeStatus(event);
        if (update) {
          const [nodeId, status] = update;
          setLiveNodeStatuses((prev) => ({ ...prev, [nodeId]: status }));
        }
      }
    },
    onResync: () => {
      // Events were missed: drop the live node statuses (the views fall back to the
      // checkpoints they refetch) and refetch the projects and usage-limit gates.
      setLiveNodeStatuses({});
      void refreshProjects();
      void refreshQuota();
    },
  });

  useEffect(() => {
    if (!lastMcpCall) return;
    const timer = setTimeout(() => {
      setLastMcpCall(null);
    }, 5000);
    return () => clearTimeout(timer);
  }, [lastMcpCall]);

  useEffect(() => {
    if (!selectedId) return;
    let active = true;
    api
      .projectStatus(selectedId)
      .then((s) => {
        if (active) setPaused(s.paused);
      })
      .catch(() => {
        /* ignore */
      });
    return () => {
      active = false;
    };
  }, [selectedId]);

  // Below md the sidebar is a drawer: out of the tab order while closed, focus inside while
  // open and back on the menu button when it closes.
  const [narrow, setNarrow] = useState(() => window.matchMedia("(max-width: 767px)").matches);
  useEffect(() => {
    const query = window.matchMedia("(max-width: 767px)");
    const onChange = () => setNarrow(query.matches);
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  }, []);
  const menuButton = useRef<HTMLButtonElement | null>(null);
  const closeButton = useRef<HTMLButtonElement | null>(null);
  const drawerWasOpen = useRef(false);
  useEffect(() => {
    if (!narrow) return;
    if (drawerOpen) closeButton.current?.focus();
    else if (drawerWasOpen.current) menuButton.current?.focus();
    drawerWasOpen.current = drawerOpen;
  }, [drawerOpen, narrow]);

  useEffect(() => {
    if (!drawerOpen) return;
    function onKey(e: KeyboardEvent) {
      // While a dialog is open (Attach, opened from the drawer), Escape closes the dialog only.
      if (e.key === "Escape" && !document.querySelector('[role="dialog"][aria-modal="true"]')) {
        setDrawerOpen(false);
      }
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [drawerOpen]);

  const selectedProject = projects.find((p) => p.id === selectedId) ?? null;
  const selected = selectedProject;

  useEffect(() => {
    document.title = selectedProject ? `${selectedProject.name} · Conclave` : "Conclave";
  }, [selectedProject]);

  /** Whether the operator lets unsaved edits go (asked only when there are some). */
  async function mayLeave(): Promise<boolean> {
    const labels = unsavedLabels();
    if (labels.length === 0) return true;
    return confirm({
      title: "Leave without saving?",
      body: <p>Your unsaved changes to {labels.join(" and ")} are lost.</p>,
      confirmLabel: "Leave without saving",
      cancelLabel: "Stay",
      tone: "danger",
    });
  }

  async function togglePause() {
    if (!selectedProject) return;
    try {
      if (paused) {
        await api.resume(selectedProject.id);
        setPaused(false);
      } else {
        await api.pause(selectedProject.id);
        setPaused(true);
      }
    } catch (e) {
      toast("error", `Could not ${paused ? "resume" : "pause"} ${selectedProject.name}: ${errorText(e)}`);
    }
  }

  async function toggleMode() {
    if (!selectedProject) return;
    const nextMode: ProjectMode =
      selectedProject.mode === "autonomous_bug_fixer"
        ? "task_queue"
        : "autonomous_bug_fixer";
    if (!(await confirm(modeQuestion(nextMode)))) return;
    try {
      const updated = await api.setMode(selectedProject.id, nextMode);
      setProjects((prev) => prev.map((p) => (p.id === updated.id ? updated : p)));
    } catch (e) {
      toast("error", `Could not switch ${selectedProject.name}'s mode: ${errorText(e)}`);
    }
  }

  function renderView() {
    if (!selectedProject) return null;
    switch (mainView) {
      case "workspace":
        return (
          <WorkspaceView
            project={selectedProject}
            stream={stream}
            liveNodeStatuses={liveNodeStatuses}
            onOpenView={async (view, focus) => {
              if (!(await mayLeave())) return;
              setSettingsFocus(view === "settings" ? (focus ?? null) : null);
              setMainView(view);
            }}
          />
        );
      case "studio":
        return (
          <AgentStudioView
            projectId={selectedProject.id}
            project={selectedProject}
            subscribe={stream.subscribe}
            liveNodeStatuses={liveNodeStatuses}
            nodeStatuses={liveNodeStatuses}
          />
        );
      case "history":
        return <HistoryView project={selectedProject} subscribe={stream.subscribe} />;
      case "settings":
        return (
          <SettingsView
            projectId={selectedProject.id}
            onProjectDeleted={reload}
            focusField={settingsFocus}
            onFocusHandled={clearSettingsFocus}
          />
        );
    }
  }

  return (
    <div className="flex h-dvh flex-col overflow-hidden bg-zinc-950 text-zinc-100 md:flex-row">
      {/* Mobile top bar */}
      <div className="flex items-center justify-between border-b border-zinc-800/80 bg-zinc-900/90 px-4 py-2.5 md:hidden">
        <button
          ref={menuButton}
          type="button"
          onClick={() => setDrawerOpen(true)}
          aria-label="Open project menu"
          aria-expanded={drawerOpen}
          className="flex h-8 w-8 items-center justify-center rounded-lg text-zinc-300 hover:bg-zinc-800"
        >
          <svg viewBox="0 0 20 20" fill="currentColor" className="h-5 w-5" aria-hidden="true">
            <path
              fillRule="evenodd"
              d="M2 4.75A.75.75 0 0 1 2.75 4h14.5a.75.75 0 0 1 0 1.5H2.75A.75.75 0 0 1 2 4.75Zm0 5A.75.75 0 0 1 2.75 9h14.5a.75.75 0 0 1 0 1.5H2.75A.75.75 0 0 1 2 9.75Zm0 5A.75.75 0 0 1 2.75 14h14.5a.75.75 0 0 1 0 1.5H2.75A.75.75 0 0 1 2 14.75Z"
              clipRule="evenodd"
            />
          </svg>
        </button>
        <div className="truncate text-sm font-semibold tracking-tight">Conclave</div>
        <div className="w-8" />
      </div>

      {drawerOpen && (
        <div
          className="fixed inset-0 z-40 bg-black/60 md:hidden"
          onClick={() => setDrawerOpen(false)}
          aria-hidden="true"
        />
      )}

      {/* Minimalist Left Sidebar */}
      <aside
        inert={narrow && !drawerOpen}
        aria-label="Projects"
        className={`fixed inset-y-0 left-0 z-50 flex w-56 flex-col border-r border-zinc-800/80 bg-zinc-950 transition-transform duration-200 md:static md:z-auto md:translate-x-0 ${
          drawerOpen ? "translate-x-0" : "-translate-x-full"
        }`}
      >
        <div className="flex items-center justify-between border-b border-zinc-800/80 px-4 py-3.5">
          <div className="flex items-center gap-2.5">
            <span className="flex h-6 w-6 items-center justify-center rounded-md bg-indigo-600/20 text-indigo-300 ring-1 ring-indigo-500/40">
              <LogoIcon size={14} />
            </span>
            <div>
              <div className="text-sm font-semibold tracking-tight text-zinc-100">Conclave</div>
              <div className="text-[11px] tracking-wide text-zinc-500 uppercase">Agent Studio</div>
            </div>
          </div>
          <button
            ref={closeButton}
            type="button"
            onClick={() => setDrawerOpen(false)}
            aria-label="Close menu"
            className="flex h-7 w-7 items-center justify-center rounded-lg text-zinc-400 hover:bg-zinc-800 md:hidden"
          >
            <CloseIcon size={14} />
          </button>
        </div>

        <div className="flex-1 space-y-1 overflow-y-auto p-2">
          <div className="px-2 py-1 text-[11px] font-semibold tracking-wider text-zinc-500 uppercase">
            Repositories
          </div>
          {loading && (
            <div className="space-y-1.5 p-1">
              {[0, 1].map((i) => (
                <div key={i} className="h-10 animate-pulse rounded-lg bg-zinc-900" />
              ))}
            </div>
          )}

          {!loading && error && (
            <div className="m-1 rounded-lg border border-rose-900/60 bg-rose-950/30 p-2.5 text-xs text-rose-300">
              <div className="mb-2">Failed to load repositories.</div>
              <Button variant="ghost" size="sm" onClick={reload}>
                Retry
              </Button>
            </div>
          )}

          {!loading &&
            !error &&
            projects.map((p) => {
              const active = selectedId === p.id;
              return (
                <button
                  key={p.id}
                  type="button"
                  title={p.path}
                  aria-current={active ? "page" : undefined}
                  onClick={async () => {
                    if (p.id !== selectedId && !(await mayLeave())) return;
                    setSelectedId(p.id);
                    setDrawerOpen(false);
                  }}
                  className={`group flex w-full flex-col rounded-lg px-2.5 py-2 text-left transition-colors ${
                    active
                      ? "bg-zinc-800/90 text-white ring-1 ring-zinc-700"
                      : "text-zinc-400 hover:bg-zinc-900 hover:text-zinc-200"
                  }`}
                >
                  <div className="flex items-center justify-between gap-1.5">
                    <span className="truncate text-xs font-medium">{p.name}</span>
                    {p.mode === "autonomous_bug_fixer" && (
                      <span className="rounded bg-amber-950/80 px-1.5 py-0.5 text-[11px] font-medium text-amber-300">
                        Sweep
                      </span>
                    )}
                  </div>
                  <div className="truncate text-[11px] text-zinc-500">{p.path}</div>
                </button>
              );
            })}

          {!loading && !error && projects.length === 0 && (
            <div className="px-2.5 py-4 text-xs text-zinc-500">No repositories attached.</div>
          )}
        </div>

        <div className="space-y-1.5 border-t border-zinc-800/80 p-2.5">
          {!selected && (
            <Button
              variant={globalStudioOpen ? "primary" : "ghost"}
              className="w-full"
              onClick={async () => {
                if (!(await mayLeave())) return;
                setGlobalStudioOpen((o) => !o);
                setDrawerOpen(false);
              }}
            >
              {globalStudioOpen ? (
                "Close the Global Store"
              ) : (
                <>
                  <LogoIcon size={12} />
                  Global Store
                </>
              )}
            </Button>
          )}
          <Button
            variant="default"
            className="w-full"
            onClick={() => setShowAttach(true)}
          >
            + Attach Repository
          </Button>
        </div>
      </aside>

      {/* Main Content Area */}
      <main className="flex min-w-0 flex-1 flex-col overflow-hidden">
        <QuotaBanner gates={quotaGates} />
        {loading && !selected ? (
          <div className="flex flex-1 items-center justify-center gap-2.5 text-xs text-zinc-500">
            <Spinner size={16} />
            Loading workspace…
          </div>
        ) : selected ? (
          <>
            {/* Unified Minimalist Top Bar: Project Context + 3 View Switcher + Worker Controls */}
            <header className="flex shrink-0 flex-wrap items-center justify-between gap-3 border-b border-zinc-800/80 bg-zinc-950/90 px-4 py-2.5">
              <div className="flex min-w-0 items-center gap-3">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="truncate text-sm font-semibold text-zinc-100">
                      {selected.name}
                    </span>
                    <span className="rounded bg-zinc-900 px-1.5 py-0.5 font-mono text-[11px] text-zinc-400 ring-1 ring-zinc-800">
                      {selected.config?.execution?.target_branch ?? selected.default_branch}
                    </span>
                  </div>
                  <div className="truncate text-[11px] text-zinc-500">{selected.path}</div>
                </div>
              </div>

              {/* Center 4-View Segmented Navigation */}
              <nav className="flex items-center rounded-lg border border-zinc-800/90 bg-zinc-900/70 p-0.5">
                {MAIN_VIEWS.map((v) => {
                  const active = mainView === v.id;
                  return (
                    <button
                      key={v.id}
                      type="button"
                      onClick={async () => {
                        if (v.id === mainView || !(await mayLeave())) return;
                        setMainView(v.id);
                      }}
                      className={`rounded-md px-3 py-1 text-xs font-medium transition-colors ${
                        active
                          ? "bg-indigo-600 text-white shadow-xs"
                          : "text-zinc-400 hover:text-zinc-200"
                      }`}
                    >
                      {v.label}
                    </button>
                  );
                })}
              </nav>

              {/* Right Worker & Mode Status Pills */}
              <div className="flex items-center gap-2">
                {lastMcpCall && (
                  <span
                    role="status"
                    className="inline-flex items-center gap-1.5 rounded-full border border-emerald-500/50 bg-indigo-950/80 px-2.5 py-1 font-mono text-xs font-medium text-emerald-300 shadow-xs"
                  >
                    <span className="h-1.5 w-1.5 rounded-full bg-emerald-400 animate-ping" />
                    MCP: {lastMcpCall.tool}
                  </span>
                )}

                <button
                  type="button"
                  onClick={() => void toggleMode()}
                  title={
                    selected.mode === "autonomous_bug_fixer"
                      ? "Bug Sweep: Conclave hunts and fixes bugs on its own. Click to go back to the task queue."
                      : "Task queue: Conclave runs the tasks you approve. Click to switch to Bug Sweep."
                  }
                  className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium transition ${
                    selected.mode === "autonomous_bug_fixer"
                      ? "border-amber-800/70 bg-amber-950/60 text-amber-300 hover:bg-amber-950"
                      : "border-zinc-800 bg-zinc-900 text-zinc-300 hover:border-zinc-700"
                  }`}
                >
                  <span
                    className={`h-1.5 w-1.5 rounded-full ${
                      selected.mode === "autonomous_bug_fixer" ? "bg-amber-400" : "bg-indigo-400"
                    }`}
                  />
                  {selected.mode === "autonomous_bug_fixer" ? "Mode: Bug Sweep" : "Mode: Task Queue"}
                </button>

                <div
                  className={`inline-flex items-center gap-1 rounded-lg border py-0.5 pr-0.5 pl-2.5 text-xs font-medium ${
                    paused
                      ? "border-amber-800/70 bg-amber-950/50 text-amber-200"
                      : "border-emerald-800/70 bg-emerald-950/40 text-emerald-200"
                  }`}
                >
                  <span role="status" className="inline-flex items-center gap-1.5">
                    <span
                      aria-hidden="true"
                      className={`h-2 w-2 rounded-full ${
                        paused ? "bg-amber-400" : "bg-emerald-400 animate-pulse"
                      }`}
                    />
                    {paused ? "Paused" : "Running"}
                  </span>
                  <button
                    type="button"
                    onClick={() => void togglePause()}
                    title={
                      paused
                        ? "Resume: the worker takes the next approved task again"
                        : "Pause: the worker takes no new task (one already running finishes)"
                    }
                    className="ml-1 rounded-md border border-zinc-700/80 bg-zinc-900 px-2 py-0.5 text-zinc-200 transition hover:bg-zinc-800"
                  >
                    {paused ? "Resume" : "Pause"}
                  </button>
                </div>
              </div>
            </header>

            {/* Below lg the Workspace stacks its panes, so the view scrolls as a page there. */}
            <section
              className={`min-h-0 flex-1 p-3 sm:p-4 ${
                mainView === "workspace" ? "overflow-y-auto lg:overflow-hidden" : "overflow-hidden"
              }`}
            >
              {renderView()}
            </section>
          </>
        ) : globalStudioOpen ? (
          <>
            <header className="flex shrink-0 items-center justify-between gap-3 border-b border-zinc-800/80 bg-zinc-950/90 px-4 py-2.5">
              <div>
                <div className="text-sm font-semibold text-zinc-100">
                  Global Agent & Flow Store
                </div>
                <div className="text-[11px] text-zinc-500">
                  Design reusable flows, agents and settings presets for any repository or MCP client.
                </div>
              </div>
              <div className="flex items-center gap-2">
                {lastMcpCall && (
                  <span
                    role="status"
                    className="inline-flex items-center gap-1.5 rounded-full border border-emerald-500/50 bg-indigo-950/80 px-2.5 py-1 font-mono text-xs font-medium text-emerald-300 shadow-xs"
                  >
                    <span className="h-1.5 w-1.5 rounded-full bg-emerald-400 animate-ping" />
                    MCP: {lastMcpCall.tool}
                  </span>
                )}
                <Button variant="primary" onClick={() => setShowAttach(true)}>
                  + Attach Repository
                </Button>
              </div>
            </header>
            <section className="min-h-0 flex-1 overflow-hidden p-3 sm:p-4">
              <AgentStudioView
                projectId={null}
                project={null}
                subscribe={stream.subscribe}
                liveNodeStatuses={liveNodeStatuses}
                nodeStatuses={liveNodeStatuses}
              />
            </section>
          </>
        ) : (
          <div className="flex flex-1 flex-col items-center justify-center px-6 text-center">
            <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-2xl border border-zinc-800 bg-zinc-900 text-indigo-300">
              <LogoIcon size={22} />
            </div>
            <div className="text-sm font-semibold text-zinc-200">No repository attached</div>
            <div className="mt-1 max-w-xs text-xs text-zinc-500">
              Attach a local git repository to let Conclave's agents plan, build, review and test
              changes on it, each task in its own worktree. Or open the Global Store to prepare
              agents and flows first.
            </div>
            <div className="mt-4 flex items-center gap-2">
              <Button variant="default" onClick={() => setGlobalStudioOpen(true)}>
                Open Global Agent & Flow Store
              </Button>
              <Button variant="primary" onClick={() => setShowAttach(true)}>
                + Attach Repository
              </Button>
            </div>
          </div>
        )}
      </main>

      {showAttach && (
        <AttachModal
          onClose={() => setShowAttach(false)}
          onDone={async (id) => {
            setShowAttach(false);
            await reload();
            setSelectedId(id);
          }}
        />
      )}
    </div>
  );
}

type ClosedGate = EngineQuotaGate & { resumes_at: string };

/** "Claude Code" for the Claude Code account, else the gate's key. */
function engineLabel(key: string): string {
  return key === "claude-code" ? "Claude Code" : key;
}

/** A local time, with the day when it is not today (a weekly limit resets days later). */
function fmtResume(iso: string): string {
  const at = new Date(iso);
  const time: Intl.DateTimeFormatOptions = { hour: "2-digit", minute: "2-digit" };
  return at.toDateString() === new Date().toDateString()
    ? at.toLocaleTimeString([], time)
    : at.toLocaleString([], { weekday: "short", month: "short", day: "numeric", ...time });
}

/** Shown while an engine account's usage-limit gate is closed: its dispatches wait, then resume. */
function QuotaBanner({ gates }: { gates: EngineQuotaGate[] }) {
  const now = Date.now();
  const closed = gates.filter(
    (g): g is ClosedGate =>
      g.closed && g.resumes_at !== null && Date.parse(g.resumes_at) > now,
  );
  if (closed.length === 0) return null;
  return (
    <div
      role="status"
      className="shrink-0 space-y-0.5 border-b border-amber-800/60 bg-amber-950/40 px-4 py-1.5 text-xs text-amber-200"
    >
      {closed.map((g) => (
        <div key={g.key} title={g.message ?? undefined}>
          {engineLabel(g.key)} limit reached — resuming at {fmtResume(g.resumes_at)}
        </div>
      ))}
    </div>
  );
}

function AttachModal({ onClose, onDone }: { onClose: () => void; onDone: (id: string) => void }) {
  const [name, setName] = useState("");
  const [path, setPath] = useState("");
  const [branch, setBranch] = useState("main");
  const [workflowTemplate, setWorkflowTemplate] = useState("standard");
  const [configPreset, setConfigPreset] = useState("default-balanced");
  // The green gate: a test command, or running without one on purpose.
  const [testCommand, setTestCommand] = useState("");
  const [setupCommand, setSetupCommand] = useState("");
  const [allowNoTests, setAllowNoTests] = useState(false);
  const [storeItems, setStoreItems] = useState<StoreItem[]>([]);
  const [error, setError] = useState("");
  const [gateError, setGateError] = useState("");
  const [busy, setBusy] = useState(false);
  const dialogRef = useRef<HTMLFormElement | null>(null);
  useModal(dialogRef, onClose);
  // Typed input is never lost to a stray click beside the dialog (Cancel and Escape still close).
  const pristine =
    !name && !path && branch === "main" && !testCommand && !setupCommand && !allowNoTests;

  useEffect(() => {
    api
      .listStore()
      .then(setStoreItems)
      .catch(() => {
        /* ignore */
      });
  }, []);

  const workflowChoices = storeItems.filter((i) => i.kind === "workflow");
  const presetChoices = storeItems.filter(
    (i) => i.kind === "config_preset" && i.name !== GLOBAL_PRESET,
  );
  const chosenFlow = workflowChoices.find((w) => w.name === workflowTemplate);
  const chosenPreset = presetChoices.find((c) => c.name === configPreset);

  const gate = { testCommand, setupCommand, allowNoTestCommand: allowNoTests };

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim() || !path.trim()) return;
    const why = attachGateError(gate);
    setGateError(why ?? "");
    if (why) {
      document.getElementById("attach-test-command")?.focus();
      return;
    }
    setBusy(true);
    setError("");
    try {
      const project = await api.createProject(
        {
          name: name.trim(),
          path: path.trim(),
          default_branch: branch.trim() || "main",
          workflow_template: workflowTemplate || undefined,
          config_preset: configPreset || undefined,
          ...attachGateFields(gate),
        },
        `proj-${name.trim()}-${Date.now()}`,
      );
      onDone(project.id);
    } catch (err) {
      setError(errorText(err));
      setBusy(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs"
      onClick={() => {
        if (pristine) onClose();
      }}
    >
      <form
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="attach-modal-title"
        onSubmit={submit}
        noValidate
        className="max-h-full w-full max-w-sm overflow-y-auto rounded-xl border border-zinc-800 bg-zinc-900 p-5 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id="attach-modal-title" className="mb-3 text-sm font-semibold text-zinc-100">
          Attach Git Repository
        </h2>
        <div className="space-y-3">
          <label className="block">
            <span className="mb-1 block text-xs text-zinc-400">Name</span>
            <input
              data-autofocus
              className={input}
              placeholder="my-service"
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </label>
          <label className="block">
            <span className="mb-1 block text-xs text-zinc-400">Local Repository Path</span>
            <input
              className={input}
              placeholder="/path/to/repo"
              value={path}
              onChange={(e) => setPath(e.target.value)}
            />
          </label>
          <label className="block">
            <span className="mb-1 block text-xs text-zinc-400">Target Branch</span>
            <input
              className={input}
              placeholder="main"
              value={branch}
              onChange={(e) => setBranch(e.target.value)}
            />
          </label>
          <div className="space-y-3">
            <label className="block">
              <span className="mb-1 block text-xs text-zinc-400">Flow</span>
              <select
                className={input}
                value={workflowTemplate}
                aria-describedby="attach-flow-help"
                onChange={(e) => setWorkflowTemplate(e.target.value)}
              >
                {workflowChoices.length > 0 ? (
                  workflowChoices.map((w) => (
                    <option key={w.id} value={w.name}>
                      {w.name}
                    </option>
                  ))
                ) : (
                  <option value="standard">standard</option>
                )}
              </select>
              <span id="attach-flow-help" className="mt-1 block text-[11px] text-zinc-400">
                {chosenFlow?.description ||
                  "The steps each task goes through; change it later in Agent Studio."}
              </span>
            </label>
            <label className="block">
              <span className="mb-1 block text-xs text-zinc-400">Settings preset</span>
              <select
                className={input}
                value={configPreset}
                aria-describedby="attach-preset-help"
                onChange={(e) => setConfigPreset(e.target.value)}
              >
                {presetChoices.length > 0 ? (
                  presetChoices.map((c) => (
                    <option key={c.id} value={c.name}>
                      {c.name}
                    </option>
                  ))
                ) : (
                  <option value="default-balanced">default-balanced</option>
                )}
              </select>
              <span id="attach-preset-help" className="mt-1 block space-y-0.5 text-[11px] text-zinc-400">
                {chosenPreset?.description && (
                  <span className="block">{chosenPreset.description}</span>
                )}
                {chosenPreset && (
                  <span className="block text-zinc-300">
                    Sets {presetEffects(chosenPreset.payload).join(" · ")}. Everything else keeps
                    the global settings.
                  </span>
                )}
              </span>
            </label>
          </div>
          <fieldset className="space-y-2.5 rounded-lg border border-zinc-800 p-3">
            <legend className="px-1 text-xs font-medium text-zinc-300">Green gate</legend>
            <label className="block">
              <span className="mb-1 block text-xs text-zinc-400">Test command</span>
              <input
                id="attach-test-command"
                className={`${input} font-mono`}
                placeholder="e.g. pytest -q or npm test"
                value={testCommand}
                aria-invalid={gateError ? true : undefined}
                aria-describedby={gateError ? "attach-gate-error" : "attach-test-help"}
                onChange={(e) => {
                  setTestCommand(e.target.value);
                  setGateError("");
                }}
              />
              <span id="attach-test-help" className="mt-1 block text-[11px] text-zinc-500">
                Every task must pass it before its change can land.
              </span>
            </label>
            <label className="block">
              <span className="mb-1 block text-xs text-zinc-400">
                Setup command <span className="text-zinc-500">(optional)</span>
              </span>
              <input
                className={`${input} font-mono`}
                placeholder="e.g. uv sync or npm ci"
                value={setupCommand}
                onChange={(e) => setSetupCommand(e.target.value)}
              />
              <span className="mt-1 block text-[11px] text-zinc-500">
                Runs once in each new worktree, before the tests.
              </span>
            </label>
            <label className="flex cursor-pointer items-start gap-2">
              <input
                type="checkbox"
                checked={allowNoTests}
                onChange={(e) => {
                  setAllowNoTests(e.target.checked);
                  setGateError("");
                }}
                className="mt-0.5 rounded border-zinc-700 bg-zinc-900 text-indigo-600 focus:ring-indigo-500"
              />
              <span className="space-y-0.5">
                <span className="block text-xs text-zinc-300">Run without a test command</span>
                <span className="block text-[11px] text-zinc-500">
                  Tasks then run with no tests checking their changes.
                </span>
              </span>
            </label>
            {gateError && (
              <p id="attach-gate-error" role="alert" className="text-xs text-rose-300">
                {gateError}
              </p>
            )}
          </fieldset>
        </div>
        {error && (
          <div className="mt-3 rounded-lg border border-rose-800/60 bg-rose-950/40 p-2 text-xs text-rose-300">
            {error}
          </div>
        )}
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" variant="primary" disabled={busy || !name.trim() || !path.trim()}>
            {busy ? "Attaching…" : "Attach"}
          </Button>
        </div>
      </form>
    </div>
  );
}
