import type {
  AgentPersona,
  BugCandidate,
  ClaudeCodeTokenCheck,
  ClaudeCodeTokenStatus,
  EngineQuotaGate,
  EventRow,
  Integrity,
  InteractionLog,
  ModelCatalog,
  ModelProvider,
  ObservabilityStats,
  PlanningMessage,
  PlanningSession,
  PlanningTaskNode,
  Project,
  ProjectMode,
  ProjectStatus,
  ProviderCheck,
  Quarantine,
  SqlQueryResult,
  StoreItem,
  StoreItemKind,
  SwarmBatchResponse,
  Task,
  TaskCheckpoint,
  Verdict,
  WorkflowChangeResult,
  WorkflowEnvelope,
  WorkflowGraph,
  FlowReview,
  WorkflowProposal,
  WorkflowProposalState,
  WorkflowVersion,
} from "./types";
import type { FlowDetail, FlowList } from "./flows";
import type { KnowledgeItem } from "./knowledge";
import type { Credential, McpServer } from "./grants";
import type { ProviderBody } from "./modelProviders";
import type { TaskDiff } from "./taskDiff";

/** A non-2xx answer: the server's `detail` as the message (shown as before), and the status. */
export class ApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }

  /** The server's words alone: `String(error)` must not prefix them with "Error:". */
  override toString(): string {
    return this.message;
  }
}

async function req<T>(
  method: string,
  url: string,
  body?: unknown,
  idempotencyKey?: string,
): Promise<T> {
  const headers: Record<string, string> = {};
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (idempotencyKey) {
    headers["Idempotency-Key"] = idempotencyKey;
  }
  const res = await fetch(url, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    let detail: unknown = res.statusText;
    try {
      detail = (await res.json()).detail;
    } catch {
      /* ignore */
    }
    throw new ApiError(
      typeof detail === "string" ? detail : JSON.stringify(detail),
      res.status,
    );
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export interface NewProject {
  name: string;
  path: string;
  default_branch: string;
  workflow_template?: string | null;
  config_preset?: string | null;
  max_parallel_tasks?: number | null;
  /** The green gate's test command (`execution.baseline_test_command`). */
  baseline_test_command?: string;
  /** Runs once in each new worktree before the tests (`execution.setup_command`). */
  setup_command?: string;
  /** Run tasks without a test command on purpose (`execution.allow_no_test_command`). */
  allow_no_test_command?: boolean;
}

/** POST /api/tasks/{id}/merge: the task's branch merged into its target. */
export interface MergeResult {
  task_id: string;
  merged: boolean;
  target: string;
  branch: string;
  target_sha: string | null;
}

export interface NewTask {
  request: string;
  title: string;
  use_planner: boolean | null;
  auto_approve: boolean;
  source_branch?: string | null;
  /** The project's flow it runs; omitted: the default. */
  flow?: string | null;
}

export interface NewPlanningSession {
  title: string;
  prompt: string;
  max_rounds?: number;
}

export interface ListTasksOptions {
  state?: string;
  limit?: number;
  offset?: number;
}

/** Build a `?a=1&b=2` query string, skipping undefined/empty values. */
function qs(params: Record<string, string | number | undefined>): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== "") sp.append(k, String(v));
  }
  const s = sp.toString();
  return s ? `?${s}` : "";
}

export const api = {
  listProjects: () => req<Project[]>("GET", "/api/projects"),
  createProject: (b: NewProject, idempotencyKey?: string) =>
    req<Project>("POST", "/api/projects", b, idempotencyKey),
  detachProject: (id: string) => req<unknown>("DELETE", `/api/projects/${id}`),
  pause: (id: string) => req<{ paused: boolean }>("POST", `/api/projects/${id}/pause`),
  resume: (id: string) => req<{ running: boolean }>("POST", `/api/projects/${id}/resume`),
  projectStatus: (id: string) =>
    req<ProjectStatus>("GET", `/api/projects/${id}/status`),
  getConfig: (id: string) => req<Record<string, unknown>>("GET", `/api/projects/${id}/config`),
  /** Merge `config` into the project's settings; `unset` paths are removed so they inherit. */
  patchConfig: (id: string, config: unknown, idempotencyKey?: string, unset?: string[]) =>
    req<unknown>("PATCH", `/api/projects/${id}/config`, { config, unset }, idempotencyKey),
  configSchema: () => req<Record<string, unknown>>("GET", "/api/config/schema"),
  /** The resolved global settings (built-in defaults plus the global layer). */
  getGlobalConfig: () => req<Record<string, unknown>>("GET", "/api/config/global"),
  /** Merge `config` into the global layer; `unset` paths are removed from it first. */
  patchGlobalConfig: (config: unknown, unset?: string[]) =>
    req<{ ok: boolean; global_config: Record<string, unknown>; updated_projects: string[] }>(
      "PATCH",
      "/api/config/global",
      { config, unset },
    ),
  mcpInfo: () =>
    req<{
      mcp_url: string;
      tool_count: number;
      tools: string[];
      claude_code_http_cli: string;
      claude_code_stdio_cli: string;
      claude_mcp_json: Record<string, unknown>;
    }>("GET", "/api/mcp/info"),
  setMode: (id: string, mode: ProjectMode) =>
    req<Project>("POST", `/api/projects/${id}/mode`, { mode }),

  // Workflow Graph & Agent Studio
  getWorkflow: (id: string) =>
    req<WorkflowEnvelope>("GET", `/api/projects/${id}/workflow`),
  putWorkflow: (
    id: string,
    payload: { workflow?: WorkflowGraph | null; template_id?: string | null },
    idempotencyKey?: string,
  ) =>
    req<WorkflowEnvelope>(
      "PUT",
      `/api/projects/${id}/workflow`,
      payload,
      idempotencyKey,
    ),
  /** Recorded workflow changes, newest first. */
  listWorkflowVersions: (id: string, limit = 50) =>
    req<WorkflowVersion[]>("GET", `/api/projects/${id}/workflow/versions${qs({ limit })}`),
  /** Restore a version's graph as a new `revert` version. */
  revertWorkflowVersion: (id: string, versionId: string, reason?: string) =>
    req<WorkflowChangeResult & { changed: boolean }>(
      "POST",
      `/api/projects/${id}/workflow/versions/${encodeURIComponent(versionId)}/revert`,
      { reason },
    ),
  listWorkflowProposals: (id: string, state?: WorkflowProposalState, flow?: string) =>
    req<WorkflowProposal[]>(
      "GET",
      `/api/projects/${id}/workflow/proposals${qs({ state, flow, limit: 50 })}`,
    ),
  /** The runs of a flow's review step, newest first. */
  listFlowReviews: (id: string, flow?: string) =>
    req<FlowReview[]>("GET", `/api/projects/${id}/flow-reviews${qs({ flow, limit: 20 })}`),
  /** Approve (apply) or reject a pending proposal; approving answers 409 when it is stale. */
  decideWorkflowProposal: (
    id: string,
    proposalId: string,
    decision: "approve" | "reject",
    reason?: string,
  ) =>
    req<WorkflowChangeResult & { decision: string; proposal: WorkflowProposal | null }>(
      "POST",
      `/api/projects/${id}/workflow/proposals/${encodeURIComponent(proposalId)}/${decision}`,
      { reason },
    ),
  listAgents: (projectId?: string) =>
    req<AgentPersona[]>(
      "GET",
      `/api/agents${qs({ project_id: projectId, limit: 200 })}`,
    ),
  upsertAgent: (
    name: string,
    b: { role: string; persona_md: string; project_id?: string | null },
    idempotencyKey?: string,
  ) =>
    req<AgentPersona>(
      "PUT",
      `/api/agents/${encodeURIComponent(name)}`,
      b,
      idempotencyKey,
    ),
  deleteAgent: (name: string, projectId?: string) =>
    req<{ deleted?: string; reset_to_default?: string }>(
      "DELETE",
      `/api/agents/${encodeURIComponent(name)}${qs({ project_id: projectId })}`,
    ),

  // Bug-Fixer ledger
  bugCandidates: (id: string) =>
    req<BugCandidate[]>("GET", `/api/projects/${id}/bug-candidates`),
  needsHuman: (id: string) => req<BugCandidate[]>("GET", `/api/projects/${id}/needs-human`),
  bugCandidateAction: (candidateId: string, action: "retry" | "close", note?: string) =>
    req<BugCandidate>(
      "POST",
      `/api/bug-candidates/${encodeURIComponent(candidateId)}/${action}`,
      note ? { note } : undefined,
    ),

  listTasks: (id: string, opts?: string | ListTasksOptions) => {
    const o: ListTasksOptions = typeof opts === "string" ? { state: opts } : opts ?? {};
    return req<Task[]>(
      "GET",
      `/api/projects/${id}/tasks${qs({ state: o.state, limit: o.limit, offset: o.offset })}`,
    );
  },
  createTask: (id: string, b: NewTask, idempotencyKey?: string) =>
    req<Task>("POST", `/api/projects/${id}/tasks`, b, idempotencyKey),
  approve: (tid: string, idempotencyKey?: string) =>
    req<unknown>("POST", `/api/tasks/${tid}/approve`, undefined, idempotencyKey),
  cancel: (tid: string) => req<unknown>("POST", `/api/tasks/${tid}/cancel`),
  steer: (
    tid: string,
    message: string,
    opts?: { node_id?: string | null; edge_id?: string | null },
  ) =>
    req<{ steered: boolean; node_id?: string | null; edge_id?: string | null }>(
      "POST",
      `/api/tasks/${tid}/steer`,
      {
        message,
        node_id: opts?.node_id ?? undefined,
        edge_id: opts?.edge_id ?? undefined,
      },
    ),
  completeNode: (
    tid: string,
    nodeId: string,
    b: {
      status?: "completed" | "failed" | "skipped";
      message?: string;
      verdict?: string;
      output?: string;
      edge_id?: string | null;
      attempt?: number;
    },
  ) =>
    req<{
      ok: boolean;
      signaled: boolean;
      checkpoint: TaskCheckpoint;
      hitl: { armed: string[]; waiting: string[] };
    }>(
      "POST",
      `/api/tasks/${encodeURIComponent(tid)}/nodes/${encodeURIComponent(nodeId)}/complete`,
      b,
    ),
  getTaskHitl: (tid: string) =>
    req<{ task_id: string; armed: string[]; waiting: string[] }>(
      "GET",
      `/api/tasks/${encodeURIComponent(tid)}/hitl`,
    ),
  toggleTaskHitl: (tid: string, targetId: string, enabled: boolean) =>
    req<{ task_id: string; armed: string[]; waiting: string[] }>(
      "POST",
      `/api/tasks/${encodeURIComponent(tid)}/hitl`,
      { target_id: targetId, enabled },
    ),
  deleteTask: (tid: string) => req<{ deleted: string }>("DELETE", `/api/tasks/${tid}`),
  cascadeApprove: (tid: string) =>
    req<{ approved: boolean; cascade: boolean; task_ids: string[]; count: number }>(
      "POST",
      `/api/tasks/${tid}/cascade-approve`,
    ),
  taskEvents: (tid: string) => req<EventRow[]>("GET", `/api/tasks/${tid}/events`),
  recentEvents: (pid: string, limit = 200) =>
    req<EventRow[]>("GET", `/api/projects/${pid}/events/recent?limit=${limit}`),
  /** The task's change against its target (live worktree, else its branch); 404 when gone. */
  taskDiff: (tid: string, opts: { statOnly?: boolean } = {}) =>
    req<TaskDiff>(
      "GET",
      `/api/tasks/${encodeURIComponent(tid)}/diff${opts.statOnly ? "?stat_only=true" : ""}`,
    ),
  /** Merge a done task's branch into the project's target branch. */
  mergeTask: (tid: string) =>
    req<MergeResult>("POST", `/api/tasks/${encodeURIComponent(tid)}/merge`),
  taskVerdicts: (tid: string) => req<Verdict[]>("GET", `/api/tasks/${tid}/verdicts`),
  taskCheckpoints: (tid: string) =>
    req<TaskCheckpoint[]>("GET", `/api/tasks/${tid}/checkpoints`),
  taskUsage: (tid: string) =>
    req<{
      task_id: string;
      entries?: {
        agent: string;
        model_reported: string | null;
        num_turns: number | null;
        input_tokens: number | null;
        output_tokens: number | null;
        cache_read_tokens: number | null;
        cache_creation_tokens: number | null;
        ts: string;
      }[];
      total_turns: number;
      input_tokens: number;
      output_tokens: number;
      cache_read_tokens: number;
      cache_creation_tokens: number;
      agent_count: number;
    }>("GET", `/api/tasks/${tid}/usage`),

  listQuarantine: (id: string) => req<Quarantine[]>("GET", `/api/projects/${id}/quarantine`),
  quarantineIntegrity: (id: string) =>
    req<Integrity>("GET", `/api/projects/${id}/quarantine/integrity`),
  addQuarantine: (id: string, b: { pattern: string; reason: string; until: string }) =>
    req<Quarantine>("POST", `/api/projects/${id}/quarantine`, b),
  delQuarantine: (qid: string) => req<unknown>("DELETE", `/api/quarantine/${qid}`),

  // Agent-ception planning sessions
  listPlanningSessions: (pid: string) =>
    req<PlanningSession[]>("GET", `/api/projects/${pid}/planning/sessions`),
  createPlanningSession: (pid: string, b: NewPlanningSession, idempotencyKey?: string) =>
    req<PlanningSession>(
      "POST",
      `/api/projects/${pid}/planning/sessions`,
      b,
      idempotencyKey,
    ),
  getPlanningSession: (sid: string) =>
    req<PlanningSession>("GET", `/api/planning/sessions/${sid}`),
  listPlanningMessages: (sid: string) =>
    req<PlanningMessage[]>("GET", `/api/planning/sessions/${sid}/messages`),
  addPlanningMessage: (sid: string, content: string) =>
    req<PlanningMessage>("POST", `/api/planning/sessions/${sid}/messages`, { content }),
  listPlanningTaskNodes: (sid: string) =>
    req<PlanningTaskNode[]>("GET", `/api/planning/sessions/${sid}/tasks`),
  approvePlanningSession: (sid: string) =>
    req<{ approved: boolean; task_ids: string[]; count: number }>(
      "POST",
      `/api/planning/sessions/${sid}/approve`,
    ),
  cancelPlanningSession: (sid: string) =>
    req<{ cancelled: boolean }>("POST", `/api/planning/sessions/${sid}/cancel`),

  // Global Store (Workflows, Agents, Config Presets)
  listStore: (kind?: StoreItemKind) =>
    req<StoreItem[]>("GET", `/api/store${qs({ kind, limit: 200 })}`),
  publishStoreItem: (
    b: {
      kind: StoreItemKind;
      name: string;
      description?: string;
      tags?: string[];
      payload: Record<string, unknown>;
    },
    idempotencyKey?: string,
  ) => req<StoreItem>("POST", "/api/store", b, idempotencyKey),
  deleteStoreItem: (itemId: string) =>
    req<{ deleted: string }>("DELETE", `/api/store/${encodeURIComponent(itemId)}`),
  installStoreItem: (
    projectId: string,
    b: { item_id?: string; kind?: StoreItemKind; name?: string },
  ) =>
    req<{ installed: string; kind: string }>(
      "POST",
      `/api/projects/${projectId}/store/install`,
      b,
    ),

  // Parallel Swarms
  createSwarm: (
    projectId: string,
    b: {
      units?: { title?: string; request: string; use_planner?: boolean }[];
      prompt?: string;
      concurrency?: number;
      auto_approve?: boolean;
    },
    idempotencyKey?: string,
  ) =>
    req<SwarmBatchResponse>(
      "POST",
      `/api/projects/${projectId}/swarms`,
      b,
      idempotencyKey,
    ),
  swarmStatus: (projectId: string, swarmId: string) =>
    req<{
      swarm_id: string;
      project_id: string;
      total: number;
      counts: Record<string, number>;
      tasks: Task[];
    }>("GET", `/api/projects/${projectId}/swarms/${encodeURIComponent(swarmId)}`),

  // Model & Skill Catalog
  /** The model pickers' catalog, from the project's settings (global when omitted). */
  listModels: (projectId?: string) =>
    req<ModelCatalog>("GET", `/api/models${qs({ project_id: projectId })}`),
  listModelProviders: () => req<ModelProvider[]>("GET", "/api/model-providers"),
  createModelProvider: (body: ProviderBody) =>
    req<ModelProvider>("POST", "/api/model-providers", body),
  updateModelProvider: (name: string, body: ProviderBody) =>
    req<ModelProvider>("PUT", `/api/model-providers/${encodeURIComponent(name)}`, body),
  deleteModelProvider: (name: string) =>
    req<{ deleted: string }>("DELETE", `/api/model-providers/${encodeURIComponent(name)}`),
  checkModelProvider: (name: string) =>
    req<ProviderCheck>("POST", `/api/model-providers/${encodeURIComponent(name)}/check`),
  listKnowledge: (pid: string, status?: "active" | "proposed") =>
    req<KnowledgeItem[]>(
      "GET",
      `/api/projects/${pid}/knowledge${status ? `?status=${status}` : ""}`,
    ),
  createKnowledge: (pid: string, body: Record<string, unknown>) =>
    req<KnowledgeItem>("POST", `/api/projects/${pid}/knowledge`, body),
  updateKnowledge: (pid: string, name: string, body: Record<string, unknown>) =>
    req<KnowledgeItem>("PUT", `/api/projects/${pid}/knowledge/${encodeURIComponent(name)}`, body),
  approveKnowledge: (pid: string, name: string) =>
    req<KnowledgeItem>(
      "POST",
      `/api/projects/${pid}/knowledge/${encodeURIComponent(name)}/approve`,
    ),
  deleteKnowledge: (pid: string, name: string) =>
    req<{ deleted: string }>(
      "DELETE",
      `/api/projects/${pid}/knowledge/${encodeURIComponent(name)}`,
    ),
  conclaveDirState: (pid: string) =>
    req<{ enabled: boolean; in_step: boolean; foreign: boolean }>(
      "GET",
      `/api/projects/${pid}/conclave-dir`,
    ),
  syncConclaveDir: (pid: string) =>
    req<{ status: string; message: string; sha: string | null }>(
      "POST",
      `/api/projects/${pid}/conclave-dir/sync`,
    ),
  importConclaveDir: (pid: string) =>
    req<{
      knowledge: number;
      flows: number;
      agents: number;
      settings: boolean;
      skipped: string[];
      held_back: string[];
    }>(
      "POST",
      `/api/projects/${pid}/conclave-dir/import`,
    ),
  listFlows: (pid: string) => req<FlowList>("GET", `/api/projects/${pid}/flows`),
  getFlow: (pid: string, name: string) =>
    req<FlowDetail>("GET", `/api/projects/${pid}/flows/${encodeURIComponent(name)}`),
  createFlow: (
    pid: string,
    body: { name: string; description?: string; copy_from?: string; graph?: WorkflowGraph },
  ) => req<{ name: string }>("POST", `/api/projects/${pid}/flows`, body),
  updateFlow: (pid: string, name: string, body: { description: string; graph?: WorkflowGraph }) =>
    req<{ name: string; graph: WorkflowGraph }>(
      "PUT",
      `/api/projects/${pid}/flows/${encodeURIComponent(name)}`,
      body,
    ),
  deleteFlow: (pid: string, name: string) =>
    req<{ deleted: string }>("DELETE", `/api/projects/${pid}/flows/${encodeURIComponent(name)}`),
  setDefaultFlow: (pid: string, name: string) =>
    req<{ default: string }>("PUT", `/api/projects/${pid}/default-flow`, { name }),
  listCredentials: () => req<Credential[]>("GET", "/api/credentials"),
  createCredential: (body: Record<string, unknown>) =>
    req<Credential>("POST", "/api/credentials", body),
  updateCredential: (name: string, body: Record<string, unknown>) =>
    req<Credential>("PUT", `/api/credentials/${encodeURIComponent(name)}`, body),
  deleteCredential: (name: string) =>
    req<{ deleted: string }>("DELETE", `/api/credentials/${encodeURIComponent(name)}`),
  listMcpServers: () => req<McpServer[]>("GET", "/api/mcp-servers"),
  createMcpServer: (body: Record<string, unknown>) =>
    req<McpServer>("POST", "/api/mcp-servers", body),
  updateMcpServer: (name: string, body: Record<string, unknown>) =>
    req<McpServer>("PUT", `/api/mcp-servers/${encodeURIComponent(name)}`, body),
  deleteMcpServer: (name: string) =>
    req<{ deleted: string }>("DELETE", `/api/mcp-servers/${encodeURIComponent(name)}`),
  claudeCodeToken: () => req<ClaudeCodeTokenStatus>("GET", "/api/engines/claude-code/token"),
  saveClaudeCodeToken: (token: string) =>
    req<ClaudeCodeTokenStatus>("PUT", "/api/engines/claude-code/token", { token }),
  deleteClaudeCodeToken: () =>
    req<ClaudeCodeTokenStatus>("DELETE", "/api/engines/claude-code/token"),
  checkClaudeCodeToken: () =>
    req<ClaudeCodeTokenCheck>("POST", "/api/engines/claude-code/token/check"),

  // Context Compaction
  compactTask: (taskId: string) =>
    req<{
      task_id: string;
      chars_before: number;
      chars_after: number;
      tokens_saved_est: number;
      compacted: boolean;
    }>("POST", `/api/tasks/${encodeURIComponent(taskId)}/compact`),
  compactPlanningSession: (sessionId: string) =>
    req<{
      session_id: string;
      messages_before: number;
      chars_before: number;
      chars_after: number;
      tokens_saved_est: number;
    }>("POST", `/api/planning/sessions/${encodeURIComponent(sessionId)}/compact`),

  // Observability & Interaction Logs (SQLite; archive file written on request)
  observabilityStats: (projectId?: string) =>
    req<ObservabilityStats>(
      "GET",
      `/api/observability/stats${qs({ project_id: projectId })}`,
    ),
  observabilitySessions: (opts?: {
    project_id?: string;
    task_id?: string;
    agent?: string;
    model?: string;
    search?: string;
    limit?: number;
    offset?: number;
  }) =>
    req<InteractionLog[]>(
      "GET",
      `/api/observability/sessions${qs(opts ?? {})}`,
    ),
  observabilitySession: (sessionId: string) =>
    req<InteractionLog>(
      "GET",
      `/api/observability/sessions/${encodeURIComponent(sessionId)}`,
    ),
  observabilityQuery: (sql: string, limit = 200) =>
    req<SqlQueryResult>("POST", "/api/observability/query", { sql, limit }),
  /** Write every interaction log to INTERACTION_LOGS.parquet, or .jsonl without pyarrow. */
  exportParquet: () =>
    req<{
      ok: boolean;
      path: string;
      rows: number;
      format: "parquet" | "jsonl";
      size_bytes: number;
    }>("POST", "/api/observability/export-parquet"),
  /** Usage-limit gates per engine account: a closed gate's dispatches wait until resumes_at. */
  engineQuota: () => req<{ gates: EngineQuotaGate[] }>("GET", "/api/engines/quota"),
  reloadStatus: () =>
    req<{
      reload_count: number;
      reload_pending: boolean;
      quiescent: boolean;
      changed_files: string[];
      frontend_stale: boolean;
      discoverable_modules: number;
      version: string;
      watcher_enabled: boolean;
    }>("GET", "/api/system/reload-status"),
  reloadSystem: (force = false) =>
    req<{
      reloaded: boolean;
      deferred: boolean;
      reload_pending: boolean;
      quiescent: boolean;
      reload_count: number;
      modules_reloaded: number;
      frontend_rebuilt: boolean;
      version: string;
    }>("POST", "/api/system/reload", { force }),
};
