/** The two project execution modes (mirrors the backend `ProjectMode` enum). */
export type ProjectMode = "task_queue" | "autonomous_bug_fixer";

export interface Project {
  id: string;
  name: string;
  path: string;
  default_branch: string;
  mode: string;
  /** The flow a task runs when it names none; null: main. */
  default_flow?: string | null;
  created_at: string;
  config?: { execution?: { target_branch?: string } };
}

export interface ProjectStatus {
  project_id: string;
  paused: boolean;
  mode: ProjectMode;
  /** What waits for the user's decision: the pending flow proposals, newest first. */
  awaiting_user: {
    flow_proposals: { proposal_id: string; flow: string; summary: string | null }[];
  };
}

/**
 * A row in the Bug-Fixer ledger — one suspected bug tracked through the 7-state
 * `BugStatus` machine (mirrors the backend `BugCandidate` model).
 */
export type BugStatus =
  | "discovered"
  | "reproduced"
  | "fixing"
  | "fixed"
  | "dismissed_false_positive"
  | "declined_needs_human"
  | "deferred";

export interface BugCandidate {
  id: string;
  project_id: string;
  fingerprint: string;
  file: string | null;
  symbol: string | null;
  region: string | null;
  claim: string;
  severity: string | null;
  status: BugStatus;
  attempts: number;
  decline_reason: string | null;
  task_id: string | null;
  notes: string | null;
  discovered_at: string;
  last_examined_at: string;
  fixed_at: string | null;
}

export interface Task {
  id: string;
  project_id: string;
  title: string;
  request: string;
  state: string;
  level: number | null;
  branch: string | null;
  source_branch?: string | null;
  result_summary: string | null;
  parent_task_id: string | null;
  /** The task it runs after: it starts once that one is done (and merged, when it has a change
   * to merge). A planning session's tasks run so, in plan order. */
  after_task_id?: string | null;
  swarm_id?: string | null;
  /** The flow it runs; null: its project's default. */
  flow?: string | null;
  plan?: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
  /** Whether the task's change reached its target branch (from its merge events). */
  merged: boolean;
  /** Done, not merged, and its branch still holds a change the target lacks (from git). */
  ready_to_merge: boolean;
}

export interface EventRow {
  id: number;
  project_id: string | null;
  task_id: string | null;
  planning_session_id: string | null;
  agent: string | null;
  type: string;
  payload: Record<string, unknown>;
  ts: string;
}

export interface Verdict {
  id: string;
  task_id: string;
  attempt: number;
  agent: string;
  verdict: string;
  reason: string;
  grounded_count: number;
}

export interface Quarantine {
  id: string;
  pattern: string;
  reason: string;
  until: string;
}

export interface Integrity {
  total: number;
  active: number;
  expired: number;
  expired_patterns: string[];
  healthy: boolean;
}

export interface PlanningSession {
  id: string;
  project_id: string;
  title: string;
  prompt: string;
  status: "active" | "stable" | "completed" | "cancelled";
  turn_number: number;
  max_rounds: number;
  created_at: string;
  completed_at: string | null;
}

export interface PlanningMessage {
  id: string;
  session_id: string;
  agent: string;
  role: "agent" | "human";
  content: string;
  turn_number: number;
  parent_id: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface PlanningTaskNode {
  id: string;
  session_id: string;
  parent_id: string | null;
  title: string;
  description: string;
  status: "proposed" | "refined" | "approved";
  level: number;
  sort_order: number;
  task_id: string | null;
  created_at: string;
  updated_at: string;
}

// --- Dynamic Workflow Graph & Agent Studio types ----------------------------

export type NodeKind =
  | "planner"
  | "developer"
  | "reviewer"
  | "gate"
  | "merge"
  | "custom"
  | "flow_review";

export type EdgeCondition =
  | "always"
  | "on_pass"
  | "on_fail"
  | "on_diff_trigger";

export type OutputContract = "text" | "json" | "verdict" | "plan" | "diff";

export interface WorkflowNode {
  id: string;
  label: string;
  kind: NodeKind;
  agent: string | null;
  output_contract: OutputContract;
  prompt_template: string | null;
  triggers: string[];
  optional: boolean;
  enabled: boolean;
  position_x: number;
  position_y: number;
  model?: string | null;
  effort?: string | null;
  skills?: string[];
  /** Knowledge items (by name) this step adds for its own dispatch. */
  knowledge?: string[];
  compact_before_start?: boolean | null;
  pause_after?: boolean;
  await_human_approval?: boolean;
}

export interface WorkflowEdge {
  id: string;
  source: string;
  target: string;
  condition: EdgeCondition;
  max_iterations: number;
  label: string;
  require_human?: boolean;
}

export interface WorkflowGraph {
  version: number;
  name: string;
  description: string;
  template_id: string | null;
  parallel_reviewers: boolean;
  nodes: WorkflowNode[];
  edges: WorkflowEdge[];
}

export interface WorkflowEnvelope {
  workflow: WorkflowGraph;
  is_custom: boolean;
  templates: Record<string, WorkflowGraph>;
}

/** What made a recorded workflow change (mirrors the backend `WorkflowVersionSource`). */
export type WorkflowVersionSource = "evolver" | "operator" | "template" | "revert" | "proposal";

/** One recorded change to a project's workflow; a null graph is the derived pipeline. */
export interface WorkflowVersion {
  id: string;
  project_id: string;
  created_at: string;
  source: WorkflowVersionSource;
  reason: string;
  graph_after: WorkflowGraph | null;
  graph_before: WorkflowGraph | null;
}

export type WorkflowProposalState = "pending" | "approved" | "rejected";

/** Something a flow review says the team lacks, which no agent of the project does. */
export interface FlowMissing {
  what: string;
  reason: string;
}

/** A change a flow review asked for that Conclave refused, and why. */
export interface FlowDropped {
  change: Record<string, unknown>;
  why: string;
}

/** Why a flow review proposes a change, with its evidence. (Proposals of the removed evolver
 * carry action, promoted/demoted agents and the like instead.) */
export interface WorkflowProposalReason {
  evidence?: string[];
  missing?: FlowMissing[];
  dropped?: FlowDropped[];
  tasks_seen?: number;
  action?: string;
  summary?: string;
  changes?: string[];
  promoted_agents?: string[];
  demoted_agents?: string[];
  task_id?: string | null;
  catching_reviewers?: string[];
  task_failed?: boolean;
  gate_failed_after_review?: boolean;
  clean_streak?: number;
  note?: string;
}

/** A change to one flow that its flow review proposes, computed from `base_graph`: the user's
 * decision. */
export interface WorkflowProposal {
  id: string;
  project_id: string;
  /** The flow it changes: "main" or a named flow. */
  flow: string;
  created_at: string;
  state: WorkflowProposalState;
  reason: WorkflowProposalReason;
  proposed_graph: WorkflowGraph;
  base_graph: WorkflowGraph;
  decided_at: string | null;
  decision_reason: string | null;
  version_id: string | null;
}

/** Result of approving a proposal or reverting to a version. */
export interface WorkflowChangeResult {
  version: WorkflowVersion | null;
  workflow?: WorkflowGraph;
  is_custom?: boolean;
}

export interface AgentPersona {
  id: string;
  project_id: string | null;
  name: string;
  role: string;
  persona_md: string;
  created_at: string;
}

export interface TaskCheckpoint {
  task_id: string;
  node_id: string;
  attempt: number;
  status: "running" | "waiting_for_approval" | "completed" | "failed" | "skipped";
  git_tree_sha: string | null;
  artifact: Record<string, unknown>;
  updated_at: string;
}

export type StoreItemKind = "workflow" | "agent" | "config_preset";

export interface StoreItem {
  id: string;
  kind: StoreItemKind;
  name: string;
  description: string;
  tags: string[];
  payload: Record<string, unknown>;
  built_in: boolean;
  created_at: string;
  updated_at: string;
}

export interface SwarmBatchResponse {
  swarm_id: string;
  project_id: string;
  concurrency: number;
  count: number;
  tasks: Task[];
}

/** One engine account's usage-limit gate (GET /api/engines/quota). While it is closed, every
 * dispatch on that account waits until `resumes_at`, then resumes. */
export interface EngineQuotaGate {
  /** "claude-code": every dispatch draws on the host's Claude Code login. */
  key: string;
  engine: string;
  closed: boolean;
  resumes_at: string | null;
  kind: "rate_limit" | "billing" | null;
  window: string | null;
  resets_at: string | null;
  message: string | null;
  /** The latest rate_limit_info Claude Code reported (status, windows, reset times). */
  rate_limit: Record<string, unknown> | null;
}

export interface ModelCatalog {
  /** agent_defaults.model of the resolved settings; null = the engine's own default. */
  default_model: string | null;
  /** The model strings the pickers offer, each naming its engine. */
  models: string[];
  /** Each offered model's engine: "claude" or "opencode". */
  model_engines: Record<string, string>;
  /** The provider registry, without keys. */
  providers: Omit<ModelProvider, "protocol" | "created_at" | "updated_at">[];
  efforts: string[];
  skill_templates: string[];
  engines: { available: Record<string, boolean> };
}

/** One model a registry provider serves. */
export interface ProviderModel {
  id: string;
  context_window: number;
  output_limit?: number | null;
  /** USD per million tokens: input on a cache miss, input read from the cache, output. */
  price_input?: number | null;
  price_cached_input?: number | null;
  price_output?: number | null;
  /** The reasoning effort levels the endpoint accepts, lowest first. */
  efforts?: string[];
}

/** A model provider of the registry (Settings → Model providers); its key never comes back. */
export interface ModelProvider {
  name: string;
  label: string;
  protocol: string;
  base_url: string;
  models: ProviderModel[];
  has_key: boolean;
  /** Its models' prices are lower in this daily UTC window (factor < 1); null: never. */
  offpeak?: { start: string; end: string; factor: number } | null;
  created_at: string;
  updated_at: string;
}

/** What a provider's connection check found. */
export interface ProviderCheck {
  ok: boolean;
  status: number | null;
  latency_ms: number;
  served: string[];
  missing: string[];
  has_key: boolean;
  error: string | null;
}

/** Settings → Claude Code login: whether the sandbox's token is stored (never the token itself). */
export interface ClaudeCodeTokenStatus {
  has_token: boolean;
  saved_at: string | null;
}

/** One short sandboxed Claude Code request with the stored token, which runs one command. */
export interface ClaudeCodeTokenCheck {
  ok: boolean;
  ms: number;
  model: string | null;
  detail: string | null;
  /** It ran the check's shell command in the sandbox. */
  ran_command: boolean;
  /** Whether that command could not read the token (null when it did not run). */
  token_hidden: boolean | null;
}

export interface InteractionMessage {
  role: string;
  time?: string;
  model?: string;
  tokens?: string;
  text: string;
  tools?: { name: string; count?: number; input?: string }[];
}

export interface InteractionLog {
  session_id: string;
  title: string;
  directory: string;
  path: string;
  slug: string;
  model: string;
  agent: string;
  cost: number;
  tokens_input: number;
  tokens_output: number;
  tokens_reasoning: number;
  tokens_cache_read: number;
  tokens_cache_write: number;
  time_created: number;
  time_updated: number;
  created_at_str: string;
  updated_at_str: string;
  duration: number;
  tool_calls_count: number;
  message_count: number;
  user_prompt: string;
  tool_breakdown: Record<string, number>;
  messages: InteractionMessage[];
  project_id: string | null;
  task_id: string | null;
  node_id: string | null;
  source: string;
}

export interface ObservabilityStats {
  total_sessions: number;
  total_cost: number;
  total_input_tokens: number;
  total_output_tokens: number;
  total_reasoning_tokens: number;
  total_cache_read_tokens: number;
  total_cache_write_tokens: number;
  total_tool_calls: number;
  total_messages: number;
  avg_duration: number;
  models: { model: string; count: number; cost: number; tokens_input?: number; tokens_output?: number }[];
  agents: { agent: string; count: number; cost: number; tool_calls?: number }[];
}

export interface SqlQueryResult {
  columns: string[];
  rows: Record<string, unknown>[];
  row_count: number;
}

/** What one run of a flow review concluded. */
export type FlowReviewOutcome =
  | "keep"
  | "proposed"
  | "noted"
  | "suppressed"
  | "unreadable"
  | "failed";

/** One run of a flow's review step after a finished task. */
export interface FlowReview {
  id: string;
  project_id: string;
  flow: string;
  task_id: string | null;
  created_at: string;
  outcome: FlowReviewOutcome;
  summary: string;
  detail: {
    tasks_seen?: number;
    evidence?: string[];
    changes?: string[];
    dropped?: FlowDropped[];
    missing?: FlowMissing[];
    /** While a proposal waits: whether this run's task supports it. */
    assessment?: "supports" | "contradicts" | "neutral";
    answer?: string;
  };
  /** The proposal it made, or the waiting one it assessed. */
  proposal_id: string | null;
}
