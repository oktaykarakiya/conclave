import { useCallback, useEffect, useMemo, useState } from "react";

import { ApiError, api } from "../api";
import { useFeedback } from "../components/feedback";
import { NumberField } from "../components/NumberField";
import { setUnsaved } from "../unsaved";
import { diffConfig, isEmptyDiff, isPlainObject, settingsErrorText } from "../configDiff";
import type { Integrity, Quarantine } from "../types";
import { ClaudeCodeToken } from "../components/ClaudeCodeToken";
import { ModelProviders } from "../components/ModelProviders";
import { ConclaveDirCard } from "../components/ConclaveDirCard";
import { Credentials, McpServers } from "../components/GrantRegistries";
import { Badge, Button, Card, Spinner, input } from "../ui";

function asRecord(v: unknown): Record<string, unknown> {
  if (typeof v === "object" && v !== null && !Array.isArray(v)) {
    return v as Record<string, unknown>;
  }
  return {};
}

/** ui.model_choices as the textarea shows it: one model per line. */
function modelChoicesText(cfg: Record<string, unknown>): string {
  const choices = asRecord(cfg.ui).model_choices;
  return Array.isArray(choices) ? choices.map(String).join("\n") : "";
}

function toolPathsText(cfg: Record<string, unknown>): string {
  const paths = asRecord(cfg.execution).sandbox_tool_paths;
  return Array.isArray(paths) ? paths.map(String).join("\n") : "";
}

/** system.interaction_log_retention_days of a resolved config, or null when it is absent. */
function retentionDaysOf(cfg: Record<string, unknown> | null): number | null {
  const days = asRecord(cfg?.system).interaction_log_retention_days;
  return typeof days === "number" ? days : null;
}

type ReloadStatus = Awaited<ReturnType<typeof api.reloadStatus>>;

/** The id of the input of a Settings field another view can open focused. */
export function settingsFieldId(field: "baseline_test_command" | "setup_command"): string {
  return `settings-${field.replace(/_/g, "-")}`;
}

export function SettingsView({
  projectId,
  onProjectDeleted,
  focusField,
  onFocusHandled,
}: {
  projectId: string;
  onProjectDeleted?: () => void;
  /** A field to focus once the settings load (from a failed task's "Set a test command"). */
  focusField?: "baseline_test_command" | "setup_command" | null;
  onFocusHandled?: () => void;
}) {
  const { confirm, toast } = useFeedback();
  // `loaded` is the effective config as fetched; saves send only the diff against it.
  const [loaded, setLoaded] = useState<Record<string, unknown>>({});
  const [config, setConfig] = useState<Record<string, unknown>>({});
  const [rawJson, setRawJson] = useState("");
  // Raw textarea text, so typing a newline is not normalised away before the next model.
  const [modelChoices, setModelChoices] = useState("");
  const [toolPaths, setToolPaths] = useState("");
  const [quarantine, setQuarantine] = useState<Quarantine[]>([]);
  const [integrity, setIntegrity] = useState<Integrity | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  // A save's refusal stays beside the Save button until the next change.
  const [saveError, setSaveError] = useState<string | null>(null);
  const [rawError, setRawError] = useState<string | null>(null);
  function setNotice(notice: { kind: "ok" | "err"; text: string } | null) {
    if (notice) toast(notice.kind === "ok" ? "success" : "error", notice.text);
  }

  // Quarantine form state
  const [qPattern, setQPattern] = useState("");
  const [qReason, setQReason] = useState("");
  const [qUntil, setQUntil] = useState(() => {
    const d = new Date(Date.now() + 7 * 86400 * 1000);
    return d.toISOString().slice(0, 10);
  });
  const [addingQ, setAddingQ] = useState(false);

  // Raw JSON, MCP & Danger zone state
  const [showRawJson, setShowRawJson] = useState(false);
  const [confirmDetach, setConfirmDetach] = useState(false);
  const [detaching, setDetaching] = useState(false);
  const [mcpInfo, setMcpInfo] = useState<{
    mcp_url: string;
    tool_count: number;
    claude_code_http_cli: string;
    claude_code_stdio_cli: string;
  } | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  // Global (daemon-wide) settings: the hot-reload watcher, a manual reload, log retention
  const [reloadInfo, setReloadInfo] = useState<ReloadStatus | null>(null);
  const [globalBusy, setGlobalBusy] = useState(false);
  // The stored retention, and the input's text: it deletes data, so only Save writes it.
  const [retentionDays, setRetentionDays] = useState<number | null>(null);
  const [retentionInput, setRetentionInput] = useState("");

  const loadAll = useCallback(async () => {
    setLoading(true);
    setNotice(null);
    try {
      const [cfg, qList, qHealth, mcp, reload, globalCfg] = await Promise.all([
        api.getConfig(projectId),
        api.listQuarantine(projectId),
        api.quarantineIntegrity(projectId),
        api.mcpInfo().catch(() => null),
        api.reloadStatus().catch(() => null),
        api.getGlobalConfig().catch(() => null),
      ]);
      setLoaded(cfg);
      setConfig(cfg);
      setRawJson(JSON.stringify(cfg, null, 2));
      setModelChoices(modelChoicesText(cfg));
      setToolPaths(toolPathsText(cfg));
      setQuarantine(qList);
      setIntegrity(qHealth);
      setMcpInfo(mcp);
      setReloadInfo(reload);
      const days = retentionDaysOf(globalCfg);
      setRetentionDays(days);
      setRetentionInput(days === null ? "" : String(days));
    } catch (e) {
      setNotice({ kind: "err", text: String(e) });
    } finally {
      setLoading(false);
    }
  }, [projectId]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  // Focus the field another view asked for, once the form is on the page.
  useEffect(() => {
    if (loading || !focusField) return;
    const el = document.getElementById(settingsFieldId(focusField));
    if (el instanceof HTMLInputElement) {
      el.scrollIntoView({ block: "center" });
      el.focus();
    }
    onFocusHandled?.();
  }, [loading, focusField, onFocusHandled]);

  const changedKeys = useMemo(() => {
    const diff = diffConfig(loaded, config);
    const keys: string[] = [];
    const walk = (value: unknown, path: string) => {
      if (isPlainObject(value) && Object.keys(value).length > 0) {
        for (const [k, v] of Object.entries(value)) walk(v, path ? `${path}.${k}` : k);
      } else if (path) {
        keys.push(path.replace(/^[a-z_]+\./, ""));
      }
    };
    walk(diff.patch, "");
    for (const key of diff.unset) keys.push(key.replace(/^[a-z_]+\./, ""));
    return keys;
  }, [loaded, config]);
  useEffect(() => {
    setUnsaved(`settings-${projectId}`, changedKeys.length > 0 ? "the settings" : null);
    return () => setUnsaved(`settings-${projectId}`, null);
  }, [changedKeys.length, projectId]);
  useEffect(() => setSaveError(null), [config]);

  const execution = asRecord(config.execution);
  const experimental = asRecord(config.experimental);
  const context = asRecord(config.context);
  const notifications = asRecord(config.notifications);
  const agentDefaults = asRecord(config.agent_defaults);

  function updateSection(section: string, key: string, value: unknown) {
    setConfig((prev) => {
      const curSec = asRecord(prev[section]);
      const next = {
        ...prev,
        [section]: {
          ...curSec,
          [key]: value,
        },
      };
      setRawJson(JSON.stringify(next, null, 2));
      return next;
    });
  }

  /** Save only what `edited` changes against the loaded config, then show the fresh result. */
  async function saveChanges(edited: Record<string, unknown>, keyPrefix: string, okText: string) {
    const diff = diffConfig(loaded, edited);
    if (isEmptyDiff(diff)) {
      setNotice({ kind: "ok", text: "No changes to save." });
      return;
    }
    await api.patchConfig(
      projectId,
      diff.patch,
      `${keyPrefix}-${projectId}-${Date.now()}`,
      diff.unset,
    );
    const fresh = await api.getConfig(projectId);
    setLoaded(fresh);
    setConfig(fresh);
    setRawJson(JSON.stringify(fresh, null, 2));
    setModelChoices(modelChoicesText(fresh));
    setNotice({ kind: "ok", text: okText });
  }

  async function saveStructured() {
    setSaving(true);
    setSaveError(null);
    try {
      await saveChanges(config, "cfg", "Settings saved.");
    } catch (e) {
      setSaveError(settingsErrorText(e instanceof Error ? e.message : String(e)));
    } finally {
      setSaving(false);
    }
  }

  function discardChanges() {
    setConfig(loaded);
    setRawJson(JSON.stringify(loaded, null, 2));
    setModelChoices(modelChoicesText(loaded));
    setToolPaths(toolPathsText(loaded));
    setSaveError(null);
  }

  async function saveRaw() {
    setSaving(true);
    setRawError(null);
    try {
      const parsed: unknown = JSON.parse(rawJson);
      if (!isPlainObject(parsed)) {
        throw new Error("The configuration must be a JSON object.");
      }
      await saveChanges(parsed, "rawcfg", "Raw configuration applied.");
    } catch (e) {
      setRawError(settingsErrorText(e instanceof Error ? e.message : String(e)));
    } finally {
      setSaving(false);
    }
  }

  /** Toggle the daemon-wide watcher in the global layer (never written into projects). */
  async function setHotReloadWatch(enabled: boolean) {
    setGlobalBusy(true);
    setNotice(null);
    try {
      await api.patchGlobalConfig({ system: { hot_reload_watch: enabled } });
      setReloadInfo(await api.reloadStatus());
      setNotice({
        kind: "ok",
        text: `Hot-reload watcher ${enabled ? "on" : "off"} for the whole daemon.`,
      });
    } catch (e) {
      setNotice({ kind: "err", text: String(e) });
    } finally {
      setGlobalBusy(false);
    }
  }

  /** Save the daemon-wide interaction log retention in the global layer (never in projects). */
  async function saveRetention() {
    const days = Number(retentionInput);
    if (retentionInput.trim() === "" || !Number.isInteger(days) || days < 0 || days > 3650) {
      setNotice({ kind: "err", text: "Retention is a whole number of days from 0 to 3650." });
      return;
    }
    setGlobalBusy(true);
    setNotice(null);
    try {
      const res = await api.patchGlobalConfig({
        system: { interaction_log_retention_days: days },
      });
      const saved = retentionDaysOf(res.global_config) ?? days;
      setRetentionDays(saved);
      setRetentionInput(String(saved));
      setNotice({
        kind: "ok",
        text:
          saved === 0
            ? "Interaction logs are now kept forever."
            : `Interaction logs are now kept for ${saved} days.`,
      });
    } catch (e) {
      setNotice({ kind: "err", text: String(e) });
    } finally {
      setGlobalBusy(false);
    }
  }

  async function reloadNow() {
    setGlobalBusy(true);
    setNotice(null);
    try {
      const res = await api.reloadSystem(false);
      setReloadInfo(await api.reloadStatus());
      setNotice({
        kind: "ok",
        text: res.reloaded
          ? `Reloaded ${res.modules_reloaded} modules (reload #${res.reload_count}).`
          : "Reload deferred: it runs as soon as no task is in flight.",
      });
    } catch (e) {
      setNotice({ kind: "err", text: String(e) });
    } finally {
      setGlobalBusy(false);
    }
  }

  async function handleAddQuarantine(e: React.FormEvent) {
    e.preventDefault();
    if (!qPattern.trim() || !qReason.trim() || !qUntil.trim()) return;
    setAddingQ(true);
    setNotice(null);
    try {
      await api.addQuarantine(projectId, {
        pattern: qPattern.trim(),
        reason: qReason.trim(),
        until: qUntil.trim(),
      });
      setQPattern("");
      setQReason("");
      const [qList, qHealth] = await Promise.all([
        api.listQuarantine(projectId),
        api.quarantineIntegrity(projectId),
      ]);
      setQuarantine(qList);
      setIntegrity(qHealth);
    } catch (err) {
      setNotice({ kind: "err", text: String(err) });
    } finally {
      setAddingQ(false);
    }
  }

  async function handleRemoveQuarantine(qid: string, pattern: string) {
    const ok = await confirm({
      title: "Stop skipping these tests?",
      body: (
        <p>
          <span className="font-mono text-zinc-200">{pattern}</span> runs in the gate again from
          the next task: if it still fails, tasks fail with it.
        </p>
      ),
      confirmLabel: "Remove from quarantine",
      tone: "primary",
    });
    if (!ok) return;
    try {
      await api.delQuarantine(qid);
      const [qList, qHealth] = await Promise.all([
        api.listQuarantine(projectId),
        api.quarantineIntegrity(projectId),
      ]);
      setQuarantine(qList);
      setIntegrity(qHealth);
    } catch (err) {
      setNotice({ kind: "err", text: String(err) });
    }
  }

  async function handleDetachProject() {
    setDetaching(true);
    try {
      await api.detachProject(projectId);
      toast("success", "Detached. The repository and its branches are untouched.");
      onProjectDeleted?.();
    } catch (err) {
      // Already detached elsewhere (another tab, MCP) while this page was open: done too.
      if (err instanceof ApiError && err.status === 404) {
        onProjectDeleted?.();
        return;
      }
      setNotice({ kind: "err", text: String(err) });
      setDetaching(false);
    }
  }

  if (loading) {
    return (
      <div className="flex h-full items-center justify-center gap-2 text-xs text-zinc-500">
        <Spinner size={16} /> Loading project settings…
      </div>
    );
  }

  return (
    <div className="mx-auto h-full max-w-4xl space-y-6 overflow-y-auto pr-1 pb-10">
      {/* Section 1: Execution & Green-Gate */}
      <Card className="space-y-4">
        <div className="flex items-center justify-between border-b border-zinc-800/80 pb-3">
          <div>
            <h2 className="text-sm font-semibold text-zinc-100">Execution & Green-Gate</h2>
            <p className="text-xs text-zinc-500">
              Worktree provisioning, authoritative test gate commands, and retry bounds.
            </p>
          </div>
        </div>

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">Target Branch</span>
            <input
              className={input}
              value={String(execution.target_branch ?? "main")}
              onChange={(e) => updateSection("execution", "target_branch", e.target.value)}
              placeholder="main"
            />
          </label>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">Task Branch Prefix</span>
            <input
              className={input}
              value={String(execution.branch_prefix ?? "conclave/")}
              onChange={(e) => updateSection("execution", "branch_prefix", e.target.value)}
              placeholder="conclave/"
            />
          </label>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">
              Worktree Setup Command (runs once per worktree)
            </span>
            <input
              id={settingsFieldId("setup_command")}
              className={input}
              value={String(execution.setup_command ?? "")}
              onChange={(e) =>
                updateSection(
                  "execution",
                  "setup_command",
                  e.target.value.trim() ? e.target.value : null,
                )
              }
              placeholder="e.g. uv sync or npm ci"
            />
          </label>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">
              Authoritative Green-Gate Test Command
            </span>
            <input
              id={settingsFieldId("baseline_test_command")}
              className={input}
              value={String(execution.baseline_test_command ?? "")}
              onChange={(e) =>
                updateSection(
                  "execution",
                  "baseline_test_command",
                  e.target.value.trim() ? e.target.value : null,
                )
              }
              placeholder="e.g. pytest -q"
            />
          </label>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">Test Integrity Guard</span>
            <select
              className={input}
              value={String(execution.test_integrity ?? "block")}
              onChange={(e) => updateSection("execution", "test_integrity", e.target.value)}
            >
              <option value="block">block: flag to reviewers, never auto-merge</option>
              <option value="warn">warn: flag to reviewers only</option>
              <option value="off">off</option>
            </select>
            <span className="block text-[11px] text-zinc-500">
              Flags pre-existing tests a change deletes, removes or skips.
            </span>
          </label>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">Flow evolution</span>
            <select
              className={input}
              value={String(experimental.workflow_evolution ?? "suggest")}
              onChange={(e) =>
                updateSection("experimental", "workflow_evolution", e.target.value)
              }
            >
              <option value="suggest">suggest: propose changes for you to approve</option>
              <option value="auto">auto: apply changes (each one versioned)</option>
              <option value="off">off</option>
            </select>
            <span className="block text-[11px] text-zinc-500">
              What the evolver does with the workflow after each task; review in Agent Studio
              → History.
            </span>
          </label>

          <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2 hover:border-zinc-700">
            <input
              type="checkbox"
              checked={Boolean(execution.allow_no_test_command ?? false)}
              onChange={(e) =>
                updateSection("execution", "allow_no_test_command", e.target.checked)
              }
              className="mt-0.5 rounded border-zinc-700 bg-zinc-900 text-indigo-600 focus:ring-indigo-500"
            />
            <span className="space-y-0.5">
              <span className="block text-xs text-zinc-300">Run without a test command</span>
              <span className="block text-[11px] text-zinc-500">
                Off: a task with no test command fails before any agent runs.
              </span>
            </span>
          </label>

          <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2 hover:border-zinc-700">
            <input
              type="checkbox"
              checked={Boolean(execution.auto_merge ?? false)}
              onChange={(e) => updateSection("execution", "auto_merge", e.target.checked)}
              className="mt-0.5 rounded border-zinc-700 bg-zinc-900 text-indigo-600 focus:ring-indigo-500"
            />
            <span className="space-y-0.5">
              <span className="block text-xs text-zinc-300">Auto-merge on green</span>
              <span className="block text-[11px] text-zinc-500">
                On: a task that passes its gate is merged into the target branch at once. Off: it
                ends ready to merge on its branch, and you read the change and merge it. The
                built-in default is Off.
              </span>
            </span>
          </label>

          <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2 hover:border-zinc-700">
            <input
              type="checkbox"
              checked={Boolean(execution.worker_isolation ?? true)}
              onChange={(e) => updateSection("execution", "worker_isolation", e.target.checked)}
              className="mt-0.5 rounded border-zinc-700 bg-zinc-900 text-indigo-600 focus:ring-indigo-500"
            />
            <span className="space-y-0.5">
              <span className="block text-xs text-zinc-300">Isolate workers</span>
              <span className="block text-[11px] text-zinc-500">
                On (default): Claude Code workers run without MCP servers, user settings and the
                plugins they enable, skills and auto-memory, with only the tools a coding task
                needs. Outside the sandbox their commands still run as you and can read your
                other files.
              </span>
            </span>
          </label>

          <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2 hover:border-zinc-700">
            <input
              type="checkbox"
              checked={Boolean(execution.sandbox_claude_code ?? true)}
              onChange={(e) => updateSection("execution", "sandbox_claude_code", e.target.checked)}
              className="mt-0.5 rounded border-zinc-700 bg-zinc-900 text-indigo-600 focus:ring-indigo-500"
            />
            <span className="space-y-0.5">
              <span className="block text-xs text-zinc-300">Sandbox Claude Code workers</span>
              <span className="block text-[11px] text-zinc-500">
                On (default for new projects): Claude Code workers and the task's setup and test
                commands run in the worker sandbox, as opencode workers do, with your home folder
                (keys, logins, other repositories) hidden. They log in with the token of the
                Claude Code login card below. Off: they run on this computer as you.
              </span>
            </span>
          </label>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">Sandbox network</span>
            <select
              className={input}
              value={String(execution.sandbox_network ?? "isolated")}
              onChange={(e) => updateSection("execution", "sandbox_network", e.target.value)}
            >
              <option value="isolated">isolated: the internet, nothing of this computer</option>
              <option value="host">host: this computer's network and services too</option>
            </select>
            <span className="block text-[11px] text-zinc-500">
              Isolated (default) needs passt (pasta) installed. Choose host only when the tests
              need a local service such as a database: sandboxed workers can then reach
              Conclave's own API too.
            </span>
          </label>

          <label className="block space-y-1 sm:col-span-2">
            <span className="text-xs font-medium text-zinc-400">
              Sandbox tool folders (one per line)
            </span>
            <textarea
              rows={2}
              className={`${input} font-mono`}
              value={toolPaths}
              onChange={(e) => {
                setToolPaths(e.target.value);
                updateSection(
                  "execution",
                  "sandbox_tool_paths",
                  e.target.value
                    .split("\n")
                    .map((line) => line.trim())
                    .filter(Boolean),
                );
              }}
              placeholder={"~/.local/node\n~/.local/share/uv"}
            />
            <span className="block text-[11px] text-zinc-500">
              opencode workers run in a sandbox, Claude Code workers too when sandboxed, and so
              do their tasks' setup and test commands. It shows the system folders (/usr, /etc,
              /opt) and these folders read-only and the task's worktree writable; your home folder
              is hidden. List where tools live outside the system folders (node, uv): each one's
              bin goes on PATH.
              Refused: /, your home folder, Conclave's own folder and folders of logins and keys
              (~/.ssh, ~/.config).
            </span>
          </label>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">
              Planner threshold (request chars)
            </span>
            <NumberField
              min={0}
              value={Number(experimental.auto_planner_char_threshold ?? 0)}
              onChange={(n) => updateSection("experimental", "auto_planner_char_threshold", n)}
            />
            <span className="block text-[11px] text-zinc-500">
              0 (default) plans every task; a task's own planner choice wins.
            </span>
          </label>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">
              Parallel Swarm Sessions (1 = single-flight, up to 16)
            </span>
            <NumberField
              min={1}
              max={16}
              value={Number(execution.max_parallel_tasks ?? 1)}
              onChange={(n) => updateSection("execution", "max_parallel_tasks", n)}
            />
          </label>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">
              Wall-Clock Budget (minutes, 0 = unlimited)
            </span>
            <NumberField
              min={0}
              value={Number(execution.wall_clock_budget_minutes ?? 720)}
              onChange={(n) => updateSection("execution", "wall_clock_budget_minutes", n)}
            />
          </label>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">
              Usage-Limit Retry (minutes, 1 to 1440)
            </span>
            <NumberField
              min={1}
              max={1440}
              value={Number(execution.quota_retry_minutes ?? 15)}
              onChange={(n) => updateSection("execution", "quota_retry_minutes", n)}
            />
            <span className="block text-[11px] text-zinc-500">
              A dispatch refused for a usage limit or balance waits for the reset, then resumes;
              this is how long it waits when the engine gives no reset time.
            </span>
          </label>

          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-400">Webhook Notification URL</span>
            <input
              className={input}
              value={String(notifications.webhook_url ?? "")}
              onChange={(e) =>
                updateSection(
                  "notifications",
                  "webhook_url",
                  e.target.value.trim() ? e.target.value : null,
                )
              }
              placeholder="https://example.com/webhook (optional)"
            />
          </label>
        </div>

        <div className="grid grid-cols-1 gap-2.5 border-t border-zinc-800/70 pt-3 sm:grid-cols-2 lg:grid-cols-3">
          {[
            {
              section: "execution",
              key: "require_full_green",
              label: "Require green gate",
              hint: "A task lands only when the whole test suite passes.",
              val: Boolean(execution.require_full_green ?? true),
            },
            {
              section: "execution",
              key: "parallel_reviewers",
              label: "Parallel reviewers",
              hint: "Every flow's reviewers run at the same time (a flow can also turn it on for itself in Agent Studio).",
              val: Boolean(execution.parallel_reviewers ?? false),
            },
            {
              section: "experimental",
              key: "grounding_checks",
              label: "Evidence grounding",
              hint: "A reviewer's evidence must point at lines that exist in the change.",
              val: Boolean(experimental.grounding_checks ?? true),
            },
            {
              section: "experimental",
              key: "planner_enabled",
              label: "Auto planner",
              hint: "Tasks over the threshold get a plan before the developer starts.",
              val: Boolean(experimental.planner_enabled ?? true),
            },
            {
              section: "experimental",
              key: "cross_attempt_memory",
              label: "Attempt memory",
              hint: "A retry is told what the last attempt tried and why it failed.",
              val: Boolean(experimental.cross_attempt_memory ?? true),
            },
            {
              section: "experimental",
              key: "post_mortem_enabled",
              label: "Failure post-mortem",
              hint: "A failed task gets an analysis and proposed lessons.",
              val: Boolean(experimental.post_mortem_enabled ?? true),
            },
          ].map((item) => (
            <label
              key={`${item.section}.${item.key}`}
              className="flex cursor-pointer items-start gap-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2 text-xs text-zinc-300 hover:border-zinc-700"
            >
              <input
                type="checkbox"
                checked={item.val}
                onChange={(e) => updateSection(item.section, item.key, e.target.checked)}
                className="mt-0.5 rounded border-zinc-700 bg-zinc-900 text-indigo-600 focus:ring-indigo-500"
              />
              <span className="space-y-0.5">
                <span className="block text-zinc-200">{item.label}</span>
                <span className="block text-[11px] text-zinc-400">{item.hint}</span>
              </span>
            </label>
          ))}
        </div>

        <div className="space-y-3 border-t border-zinc-800/70 pt-3">
          <div>
            <h3 className="text-xs font-semibold text-zinc-300">Agents & models</h3>
            <p className="text-[11px] text-zinc-500">
              Defaults for every agent of this project; Agent Studio overrides them per agent.
            </p>
          </div>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <label className="block space-y-1">
              <span className="text-xs font-medium text-zinc-400">Reasoning effort</span>
              <select
                className={input}
                value={typeof agentDefaults.effort === "string" ? agentDefaults.effort : ""}
                onChange={(e) =>
                  updateSection("agent_defaults", "effort", e.target.value || null)
                }
              >
                <option value="">Auto (xhigh on Claude Code)</option>
                {["low", "medium", "high", "xhigh", "max"].map((level) => (
                  <option key={level} value={level}>
                    {level}
                  </option>
                ))}
              </select>
              <span className="block text-[11px] text-zinc-500">
                Auto: xhigh on Claude Code; opencode models have no levels. A level the model
                lacks is clamped.
              </span>
            </label>

            <label className="block space-y-1">
              <span className="text-xs font-medium text-zinc-400">
                Model picker choices (one per line)
              </span>
              <textarea
                rows={4}
                className={`${input} font-mono`}
                value={modelChoices}
                onChange={(e) => {
                  setModelChoices(e.target.value);
                  updateSection(
                    "ui",
                    "model_choices",
                    e.target.value
                      .split("\n")
                      .map((line) => line.trim())
                      .filter(Boolean),
                  );
                }}
                placeholder={"claude-code/claude-opus-5-5\nclaude-code/claude-sonnet-5-5"}
              />
              <span className="block text-[11px] text-zinc-500">
                Each {"claude-code/<model>"} or {"opencode/<provider>/<model>"}. Empty: the built-in
                list and every model of Model providers. Models in use are always offered.
              </span>
            </label>
          </div>
        </div>

        <div className="space-y-3 border-t border-zinc-800/70 pt-3">
          <div>
            <h3 className="text-xs font-semibold text-zinc-300">Prompt context</h3>
            <p className="text-[11px] text-zinc-500">
              Requests, plans and feedback always reach agents whole. These limits apply only to
              diffs and gate/setup output; every cut is marked in the prompt and logged in Live.
            </p>
          </div>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2 hover:border-zinc-700">
              <input
                type="checkbox"
                checked={Boolean(context.compaction_enabled ?? false)}
                onChange={(e) => updateSection("context", "compaction_enabled", e.target.checked)}
                className="mt-0.5 rounded border-zinc-700 bg-zinc-900 text-indigo-600 focus:ring-indigo-500"
              />
              <span className="space-y-0.5">
                <span className="block text-xs text-zinc-300">Compact for all agents</span>
                <span className="block text-[11px] text-zinc-500">
                  Opt-in for small-context models; an agent's compact_before_start overrides it.
                </span>
              </span>
            </label>

            <label className="block space-y-1">
              <span className="text-xs font-medium text-zinc-400">Compaction budget (chars)</span>
              <NumberField
                min={1000}
                max={2000000}
                value={Number(context.compaction_max_chars ?? 60000)}
                onChange={(n) => updateSection("context", "compaction_max_chars", n)}
              />
              <span className="block text-[11px] text-zinc-500">
                Per diff or output block, for agents with compaction on.
              </span>
            </label>

            <label className="block space-y-1">
              <span className="text-xs font-medium text-zinc-400">Bulk ceiling (chars)</span>
              <NumberField
                min={1000}
                max={2000000}
                value={Number(context.bulk_max_chars ?? 200000)}
                onChange={(n) => updateSection("context", "bulk_max_chars", n)}
              />
              <span className="block text-[11px] text-zinc-500">
                Per diff or output block when compaction is off (safety limit).
              </span>
            </label>
          </div>
        </div>
      </Card>

      {/* Section 2: Test Quarantine */}
      <Card className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800/80 pb-3">
          <div>
            <h2 className="text-sm font-semibold text-zinc-100">Test Quarantine</h2>
            <p className="text-xs text-zinc-500">
              Time-bounded test exclusions injected into pytest/jest during baseline and gate runs.
            </p>
          </div>
          {integrity && (
            <Badge
              text={
                integrity.healthy
                  ? `Gate Healthy · ${integrity.active} active`
                  : `${integrity.expired} expired · ${integrity.active} active`
              }
              color={
                integrity.healthy
                  ? "bg-emerald-950/80 text-emerald-300 border border-emerald-800/70"
                  : "bg-amber-950/80 text-amber-300 border border-amber-800/70"
              }
            />
          )}
        </div>

        <form
          onSubmit={handleAddQuarantine}
          className="grid grid-cols-1 gap-2.5 sm:grid-cols-12"
        >
          <input
            aria-label="Test to quarantine (pytest node id or pattern)"
            className={`${input} sm:col-span-4`}
            placeholder="tests/test_flaky.py::test_race"
            value={qPattern}
            onChange={(e) => setQPattern(e.target.value)}
          />
          <input
            aria-label="Reason for the quarantine"
            className={`${input} sm:col-span-4`}
            placeholder="Reason for quarantine"
            value={qReason}
            onChange={(e) => setQReason(e.target.value)}
          />
          <input
            aria-label="Quarantined until"
            type="date"
            className={`${input} sm:col-span-2`}
            value={qUntil}
            onChange={(e) => setQUntil(e.target.value)}
          />
          <Button
            type="submit"
            variant="default"
            disabled={addingQ || !qPattern.trim() || !qReason.trim()}
            className="sm:col-span-2"
          >
            {addingQ ? "Adding…" : "+ Quarantine"}
          </Button>
        </form>

        {quarantine.length === 0 ? (
          <div className="rounded-lg border border-dashed border-zinc-800/80 py-4 text-center text-xs text-zinc-500">
            No quarantined test patterns. Full test suite is enforced.
          </div>
        ) : (
          <div className="divide-y divide-zinc-800/60 rounded-lg border border-zinc-800/80 bg-zinc-950/40">
            {quarantine.map((q) => (
              <div
                key={q.id}
                className="flex items-center justify-between gap-3 px-3 py-2 text-xs"
              >
                <div className="min-w-0 flex-1">
                  <div className="truncate font-mono text-zinc-200">{q.pattern}</div>
                  <div className="truncate text-[11px] text-zinc-500">
                    {q.reason} · until {q.until}
                  </div>
                </div>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => void handleRemoveQuarantine(q.id, q.pattern)}
                >
                  Remove
                </Button>
              </div>
            ))}
          </div>
        )}
      </Card>

      {/* Section 3: MCP Connect (Claude Code) */}
      {mcpInfo && (
        <Card className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800/80 pb-3">
            <div>
              <h2 className="text-sm font-semibold text-zinc-100">
                MCP Server · Connect Claude Code
              </h2>
              <p className="text-xs text-zinc-500">
                Control projects, tasks, live steer, flows and agents directly from your CLI LLM.
              </p>
            </div>
            <Badge
              text={`${mcpInfo.tool_count} MCP Tools · ${mcpInfo.mcp_url}`}
              color="bg-indigo-950/80 text-indigo-300 border border-indigo-800/70"
            />
          </div>

          <div className="grid grid-cols-1 gap-3">
            <div className="space-y-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 p-3">
              <div className="flex items-center justify-between">
                <span className="text-xs font-medium text-zinc-300">
                  Claude Code CLI (HTTP & Stdio)
                </span>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    navigator.clipboard?.writeText(mcpInfo.claude_code_http_cli);
                    setCopiedKey("claude_http");
                    setTimeout(() => setCopiedKey(null), 1800);
                  }}
                >
                  {copiedKey === "claude_http" ? "Copied" : "Copy HTTP CLI"}
                </Button>
              </div>
              <pre className="overflow-x-auto rounded bg-zinc-900/90 p-2 font-mono text-[11px] text-indigo-300">
                {mcpInfo.claude_code_http_cli}
              </pre>
              <div className="flex items-center justify-between pt-1">
                <span className="text-[11px] text-zinc-500">Or via stdio bridge:</span>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    navigator.clipboard?.writeText(mcpInfo.claude_code_stdio_cli);
                    setCopiedKey("claude_stdio");
                    setTimeout(() => setCopiedKey(null), 1800);
                  }}
                >
                  {copiedKey === "claude_stdio" ? "Copied" : "Copy Stdio CLI"}
                </Button>
              </div>
              <pre className="overflow-x-auto rounded bg-zinc-900/90 p-2 font-mono text-[11px] text-zinc-400">
                {mcpInfo.claude_code_stdio_cli}
              </pre>
            </div>
          </div>
        </Card>
      )}

      {/* Section 4: Global (daemon-wide) settings */}
      <Card className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800/80 pb-3">
          <div>
            <h2 className="text-sm font-semibold text-zinc-100">Global settings (all projects)</h2>
            <p className="text-xs text-zinc-500">
              Daemon-wide: stored in the global settings and applied to every project at once.
            </p>
          </div>
          <Button variant="default" size="sm" onClick={reloadNow} disabled={globalBusy}>
            {globalBusy ? "Working…" : "Reload now"}
          </Button>
        </div>

        <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2 hover:border-zinc-700">
          <input
            type="checkbox"
            checked={Boolean(reloadInfo?.watcher_enabled)}
            disabled={globalBusy || reloadInfo === null}
            onChange={(e) => void setHotReloadWatch(e.target.checked)}
            className="mt-0.5 rounded border-zinc-700 bg-zinc-900 text-indigo-600 focus:ring-indigo-500"
          />
          <span className="space-y-0.5">
            <span className="block text-xs text-zinc-300">Hot-reload watcher</span>
            <span className="block text-[11px] text-zinc-500">
              Off (default): Conclave reloads its own code only when you press Reload now.
            </span>
          </span>
        </label>

        <div className="space-y-1 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2">
          <label htmlFor="interaction-log-retention" className="block text-xs text-zinc-300">
            Interaction log retention (days)
          </label>
          <div className="flex items-center gap-2">
            <div className="w-28">
              <input
                id="interaction-log-retention"
                type="number"
                min={0}
                max={3650}
                step={1}
                className={input}
                value={retentionInput}
                disabled={globalBusy || retentionDays === null}
                onChange={(e) => setRetentionInput(e.target.value)}
              />
            </div>
            <Button
              size="sm"
              onClick={() => void saveRetention()}
              disabled={
                globalBusy || retentionDays === null || retentionInput === String(retentionDays)
              }
            >
              Save
            </Button>
          </div>
          <span className="block text-[11px] text-zinc-500">
            History's prompts and replies older than this are deleted at daemon start and then
            hourly; usage and cost records stay. 0 keeps them forever (default 90).
          </span>
        </div>

        {reloadInfo && (
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-zinc-500">
            <span>Watcher: {reloadInfo.watcher_enabled ? "on" : "off"}</span>
            <span>Reload pending: {reloadInfo.reload_pending ? "yes" : "no"}</span>
            <span>Changed files since last reload: {reloadInfo.changed_files.length}</span>
            <span>Reloads: {reloadInfo.reload_count}</span>
          </div>
        )}
      </Card>

      <ConclaveDirCard projectId={projectId} />

      <ClaudeCodeToken />

      <ModelProviders />

      <Credentials />

      <McpServers />

      {/* Section 5: Advanced Raw JSON & Danger Zone */}
      <Card className="space-y-3">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-sm font-semibold text-zinc-100">Advanced Configuration JSON</h2>
            <p className="text-xs text-zinc-500">
              Inspect or edit the effective configuration. Only what you change is stored for
              this project; delete a key to inherit it from the global settings again.
            </p>
          </div>
          <Button variant="ghost" size="sm" onClick={() => setShowRawJson((v) => !v)}>
            {showRawJson ? "Hide JSON" : "Edit Raw JSON"}
          </Button>
        </div>

        {showRawJson && (
          <div className="space-y-2 pt-2">
            <textarea
              rows={14}
              value={rawJson}
              aria-label="Effective configuration (JSON)"
              aria-invalid={rawError ? true : undefined}
              spellCheck={false}
              onChange={(e) => {
                setRawJson(e.target.value);
                setRawError(null);
              }}
              className="w-full rounded-lg border border-zinc-800 bg-zinc-950 p-3 font-mono text-xs text-zinc-200 outline-none focus:border-indigo-500"
            />
            {rawError && (
              <p role="alert" className="text-xs text-rose-300">
                {rawError}
              </p>
            )}
            <div className="flex justify-end gap-2">
              <Button
                variant="ghost"
                size="sm"
                onClick={() => {
                  try {
                    setRawJson(JSON.stringify(JSON.parse(rawJson), null, 2));
                  } catch (e) {
                    setRawError(
                      `Not valid JSON: ${e instanceof Error ? e.message : String(e)}`,
                    );
                  }
                }}
              >
                Format JSON
              </Button>
              <Button variant="primary" size="sm" onClick={saveRaw} disabled={saving}>
                Apply Raw JSON
              </Button>
            </div>
          </div>
        )}
      </Card>

      <Card className="flex flex-wrap items-center justify-between gap-3 border-rose-900/40 bg-rose-950/10">
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-semibold text-rose-200">Detach Repository</h2>
          <p className="text-xs text-zinc-500">
            Stops the project's worker, removes its running worktrees, and deletes the project from
            Conclave with its tasks, history, flows and knowledge. The repository and its branches
            stay as they are.
          </p>
        </div>
        {!confirmDetach ? (
          <Button variant="danger" size="sm" onClick={() => setConfirmDetach(true)}>
            Detach Project
          </Button>
        ) : (
          <div className="flex items-center gap-2">
            <Button variant="ghost" size="sm" onClick={() => setConfirmDetach(false)}>
              Cancel
            </Button>
            <Button
              variant="danger"
              size="sm"
              onClick={handleDetachProject}
              disabled={detaching}
            >
              {detaching ? "Detaching…" : "Confirm Detach"}
            </Button>
          </div>
        )}
      </Card>
      {(changedKeys.length > 0 || saveError) && (
        <div
          role="region"
          aria-label="Unsaved settings"
          className="sticky bottom-0 z-20 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-indigo-800/70 bg-zinc-900/95 px-4 py-2.5 shadow-2xl backdrop-blur-sm"
        >
          <div className="min-w-0 flex-1 text-xs">
            {saveError ? (
              <p role="alert" className="text-rose-300">
                Not saved: {saveError}
              </p>
            ) : (
              <p className="text-zinc-200">
                {changedKeys.length === 1 ? "1 unsaved change" : `${changedKeys.length} unsaved changes`}
                <span className="ml-1.5 text-zinc-400" title={changedKeys.join(", ")}>
                  ({changedKeys.slice(0, 3).join(", ")}
                  {changedKeys.length > 3 ? ", …" : ""})
                </span>
              </p>
            )}
          </div>
          <div className="flex gap-2">
            <Button variant="ghost" size="sm" onClick={discardChanges} disabled={saving}>
              Discard
            </Button>
            <Button variant="primary" size="sm" onClick={saveStructured} disabled={saving}>
              {saving ? "Saving…" : "Save changes"}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}
