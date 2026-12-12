import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { api } from "../api";
import { type ConfirmOptions, errorText, useFeedback } from "../components/feedback";
import { setUnsaved } from "../unsaved";
import { CloseIcon } from "../components/icons";
import { AgentGrantsEditor } from "../components/AgentGrantsEditor";
import { FlowBar } from "../components/FlowBar";
import { KnowledgePanel, StepKnowledge } from "../components/KnowledgePanel";
import { WorkflowCanvas, autoLayoutWorkflow } from "../components/WorkflowCanvas";
import { diffConfig } from "../configDiff";
import type {
  AgentPersona,
  EdgeCondition,
  FlowReview,
  NodeKind,
  OutputContract,
  StoreItem,
  WorkflowEdge,
  WorkflowGraph,
  WorkflowChangeResult,
  WorkflowNode,
  WorkflowProposal,
  WorkflowVersion,
  WorkflowVersionSource,
} from "../types";
import {
  type AgentGrantsValue,
  NO_GRANTS,
  configErrorText,
  grantsEntry,
  grantsOf,
  grantsProblem,
} from "../grants";
import { type FlowList, flowErrorText, MAIN_FLOW } from "../flows";
import { triggerProblem } from "../triggers";
import {
  FLOW_REVIEWER,
  OUTCOME_LABELS,
  assessmentText,
  assessmentsOf,
  hasFlowReview,
  withFlowReviewStep,
} from "../flowReview";
import { isOpencodeModel } from "../modelProviders";
import { Badge, Button, NODE_KIND_COLORS, Spinner, fmtRelative, input } from "../ui";
import type { StreamSubscribe } from "../useStream";
import { useCoalesced, useStreamListener } from "../useStream";

const BUILTIN_TEMPLATES: { id: string; label: string; hint: string }[] = [
  { id: "standard", label: "Standard", hint: "Plan → Develop → Review → Gate → Merge" },
  { id: "fast_track", label: "Fast Track", hint: "Develop → Reviewer → Gate → Merge" },
  { id: "tdd_loop", label: "TDD Loop", hint: "Plan → Test-First → Develop → Gate → Merge" },
  { id: "deep_audit", label: "Deep Audit", hint: "Full specialist audit + retry loops" },
];

const NODE_KINDS: NodeKind[] = [
  "planner",
  "developer",
  "reviewer",
  "gate",
  "merge",
  "custom",
  "flow_review",
];

const OUTPUT_CONTRACTS: OutputContract[] = [
  "text",
  "json",
  "verdict",
  "plan",
  "diff",
];

const EDGE_CONDITIONS: EdgeCondition[] = [
  "always",
  "on_pass",
  "on_fail",
  "on_diff_trigger",
];

/** Triggers offered with one click: size rules first, then common path patterns. */
const COMMON_TRIGGERS: string[] = [
  "new_files",
  "files>5",
  "lines>200",
  "frontend/**",
  "**/migrations/**",
  "*.sql",
  "**/api/**",
  "package.json",
  "Dockerfile",
  ".github/workflows/**",
];

const EFFORT_TIERS = ["low", "medium", "high", "xhigh", "max"] as const;

/** Events after which the History tab reloads its proposals and versions (never the canvas). */
const HISTORY_EVENTS = new Set([
  "workflow.updated",
  "workflow.evolved",
  "workflow.evolution_proposed",
  "flow_review.completed",
]);

/** The badge of a flow review's outcome. */
const OUTCOME_COLORS: Record<FlowReview["outcome"], string> = {
  keep: "bg-zinc-800 text-zinc-300 border border-zinc-700",
  proposed: "bg-amber-950/80 text-amber-300 border border-amber-800/70",
  noted: "bg-sky-950/80 text-sky-300 border border-sky-800/70",
  suppressed: "bg-zinc-800 text-zinc-400 border border-zinc-700",
  unreadable: "bg-rose-950/80 text-rose-300 border border-rose-800/70",
  failed: "bg-rose-950/80 text-rose-300 border border-rose-800/70",
};

const VERSION_SOURCE_COLORS: Record<WorkflowVersionSource, string> = {
  evolver: "bg-amber-950/80 text-amber-300 border border-amber-800/70",
  operator: "bg-zinc-800 text-zinc-300 border border-zinc-700",
  template: "bg-indigo-950/80 text-indigo-300 border border-indigo-800/70",
  revert: "bg-sky-950/80 text-sky-300 border border-sky-800/70",
  proposal: "bg-emerald-950/80 text-emerald-300 border border-emerald-800/70",
};

const AGENT_ROLES = [
  "planning",
  "developer",
  "mandatory",
  "conditional",
  "analyst",
  "hunter",
  "repro",
  "postmortem",
] as const;

/** Check whether adding a forward edge `source -> target` would create a cycle in `graph`. */
function wouldCreateForwardCycle(
  graph: WorkflowGraph,
  source: string,
  target: string,
): boolean {
  if (source === target) return true;
  const adj = new Map<string, string[]>();
  for (const n of graph.nodes) adj.set(n.id, []);
  for (const e of graph.edges) {
    if (e.condition === "on_fail") continue;
    adj.get(e.source)?.push(e.target);
  }
  // Check if `source` is reachable from `target` via existing forward edges
  const visited = new Set<string>();
  const stack = [target];
  while (stack.length > 0) {
    const cur = stack.pop()!;
    if (cur === source) return true;
    if (visited.has(cur)) continue;
    visited.add(cur);
    for (const nxt of adj.get(cur) ?? []) {
      stack.push(nxt);
    }
  }
  return false;
}

function inferKindAndContract(role: string): {
  kind: NodeKind;
  contract: OutputContract;
} {
  switch (role) {
    case "planning":
      return { kind: "planner", contract: "plan" };
    case "developer":
      return { kind: "developer", contract: "diff" };
    case "mandatory":
    case "conditional":
      return { kind: "reviewer", contract: "verdict" };
    case "flow_review":
      return { kind: "flow_review", contract: "text" };
    default:
      return { kind: "custom", contract: "text" };
  }
}

/** The confirmation before a store item is applied to the project (what it replaces). */
function installQuestion(item: StoreItem): ConfirmOptions {
  const replaces =
    item.kind === "workflow"
      ? "It replaces this project's main flow (its previous version stays in History)."
      : item.kind === "config_preset"
        ? "Its settings replace this project's settings of the same name."
        : "It replaces this project's agent of the same name.";
  return {
    title: `Apply "${item.name}" to this project?`,
    body: <p>{replaces}</p>,
    confirmLabel: "Apply",
    tone: "primary",
  };
}

export function AgentStudioView({
  projectId,
  subscribe,
}: {
  projectId?: string | null;
  subscribe?: StreamSubscribe;
}) {
  const { confirm, toast } = useFeedback();
  const [graph, setGraph] = useState<WorkflowGraph | null>(null);
  // The flow on the canvas (main: the project's workflow) and the project's flows.
  const [flowName, setFlowName] = useState<string>(MAIN_FLOW);
  const [flowList, setFlowList] = useState<FlowList | null>(null);
  const [flowDescription, setFlowDescription] = useState<string>("");
  const [isCustom, setIsCustom] = useState<boolean>(false);
  const [templates, setTemplates] = useState<Record<string, WorkflowGraph>>({});
  const [agents, setAgents] = useState<AgentPersona[]>([]);
  const [storeItems, setStoreItems] = useState<StoreItem[]>([]);
  const [config, setConfig] = useState<Record<string, unknown>>({});

  const [loading, setLoading] = useState<boolean>(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [selectedEdgeId, setSelectedEdgeId] = useState<string | null>(null);
  const [connectingFromId, setConnectingFromId] = useState<string | null>(null);

  // Beside the canvas from md up; on a phone it would leave the canvas no room, so there it
  // starts closed and opens over the canvas.
  const [drawerOpen, setDrawerOpen] = useState<boolean>(
    () => !window.matchMedia("(max-width: 767px)").matches,
  );
  const [inspectorTab, setInspectorTab] = useState<
    "inspector" | "personas" | "store" | "knowledge" | "history"
  >("inspector");

  // Flow history (project only): the selected flow's pending proposals (the user's decision),
  // its recent flow reviews and decided proposals, and the main flow's recorded versions
  const [proposals, setProposals] = useState<WorkflowProposal[]>([]);
  const [flowReviews, setFlowReviews] = useState<FlowReview[]>([]);
  const [decidedProposals, setDecidedProposals] = useState<WorkflowProposal[]>([]);
  const [decisionReasons, setDecisionReasons] = useState<Record<string, string>>({});
  const [versions, setVersions] = useState<WorkflowVersion[]>([]);
  const [historyBusyId, setHistoryBusyId] = useState<string | null>(null);
  const historyRequest = useRef(0);

  // Status banners for workflow save, persona save, and agent override save
  const [dirty, setDirty] = useState<boolean>(false);
  const [saveStatus, setSaveStatus] = useState<
    "idle" | "saving" | "saved" | "error"
  >("idle");
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  // Custom trigger input in Node Inspector
  const [customTriggerInput, setCustomTriggerInput] = useState<string>("");
  const [triggerError, setTriggerError] = useState<string | null>(null);

  // Inline create persona inside Node Inspector
  const [showInlineNewPersona, setShowInlineNewPersona] =
    useState<boolean>(false);
  const [inlinePersonaName, setInlinePersonaName] = useState<string>("");
  const [inlinePersonaRole, setInlinePersonaRole] =
    useState<string>("conditional");
  const [inlinePersonaMd, setInlinePersonaMd] = useState<string>("");

  // Selected Node's Agent Persona markdown editor state
  const [nodePersonaRole, setNodePersonaRole] = useState<string>("conditional");
  const [nodePersonaMd, setNodePersonaMd] = useState<string>("");
  const [personaSaveState, setPersonaSaveState] = useState<
    "idle" | "saving" | "saved" | "error"
  >("idle");

  // Selected Node's Per-Agent Model & Effort Overrides state
  const [overrideModel, setOverrideModel] = useState<string>("");
  // The models the pickers offer (Claude Code and the provider registry's), as suggestions.
  const [catalogModels, setCatalogModels] = useState<string[]>([]);
  const [overrideEffort, setOverrideEffort] = useState<string>("");
  const [overrideTimeout, setOverrideTimeout] = useState<string>("");
  const [overrideRetries, setOverrideRetries] = useState<string>("");
  const [overrideGrants, setOverrideGrants] = useState<AgentGrantsValue>(NO_GRANTS);
  const [overrideSaveState, setOverrideSaveState] = useState<
    "idle" | "saving" | "saved" | "error"
  >("idle");

  // Personas Library sub-tab state
  const [editingPersonaName, setEditingPersonaName] = useState<string | null>(
    null,
  );
  const [showNewPersonaForm, setShowNewPersonaForm] = useState<boolean>(false);
  const [libPersonaName, setLibPersonaName] = useState<string>("");
  const [libPersonaRole, setLibPersonaRole] = useState<string>("conditional");
  const [libPersonaMd, setLibPersonaMd] = useState<string>("");
  const [libBusy, setLibBusy] = useState<boolean>(false);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      if (projectId) {
        const [wfEnv, agentList, cfg, storeList, flows] = await Promise.all([
          api.getWorkflow(projectId),
          api.listAgents(projectId),
          api.getConfig(projectId),
          api.listStore().catch(() => [] as StoreItem[]),
          api.listFlows(projectId).catch(() => null),
        ]);
        setFlowList(flows);
        const named =
          flowName !== MAIN_FLOW && flows?.flows.some((f) => f.name === flowName)
            ? await api.getFlow(projectId, flowName)
            : null;
        if (flowName !== MAIN_FLOW && !named) setFlowName(MAIN_FLOW);
        setGraph(named ? named.graph : wfEnv.workflow);
        setFlowDescription(named?.description ?? "");
        setIsCustom(named ? true : wfEnv.is_custom);
        setTemplates(wfEnv.templates ?? {});
        setAgents(agentList);
        setConfig(cfg);
        setStoreItems(storeList);
        setDirty(false);
      } else {
        const [storeList, agentList] = await Promise.all([
          api.listStore(),
          api.listAgents(),
        ]);
        setStoreItems(storeList);
        setAgents(agentList);
        const wfMap: Record<string, WorkflowGraph> = {};
        for (const item of storeList) {
          if (item.kind === "workflow") {
            wfMap[item.name] = item.payload as unknown as WorkflowGraph;
          }
        }
        setTemplates(wfMap);
        const initialWf =
          wfMap.standard ?? Object.values(wfMap)[0] ?? null;
        setGraph(initialWf);
        setIsCustom(false);
        setDirty(false);
      }
    } catch (e) {
      setLoadError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, [projectId, flowName]);

  // Another project opens on its main flow.
  useEffect(() => {
    setFlowName(MAIN_FLOW);
  }, [projectId]);

  async function reloadFlows(show?: string) {
    if (!projectId) return;
    setFlowList(await api.listFlows(projectId));
    if (show && show !== flowName) {
      setFlowName(show);
    } else {
      await loadAll();
    }
  }

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  useEffect(() => {
    let live = true;
    api
      .listModels(projectId ?? undefined)
      .then((catalog) => {
        if (live) setCatalogModels(catalog.models);
      })
      .catch(() => {
        /* suggestions only: the field still takes any model */
      });
    return () => {
      live = false;
    };
  }, [projectId]);

  const loadHistory = useCallback(async () => {
    // Only the latest request may set state, so a slow reply never overwrites a newer one.
    const request = ++historyRequest.current;
    if (!projectId) {
      setProposals([]);
      setFlowReviews([]);
      setDecidedProposals([]);
      setVersions([]);
      return;
    }
    try {
      const [pending, recorded, reviews, all] = await Promise.all([
        api.listWorkflowProposals(projectId, "pending", flowName),
        flowName === MAIN_FLOW
          ? api.listWorkflowVersions(projectId)
          : Promise.resolve<WorkflowVersion[]>([]),
        api.listFlowReviews(projectId, flowName),
        api.listWorkflowProposals(projectId, undefined, flowName),
      ]);
      if (request !== historyRequest.current) return;
      setProposals(pending);
      setVersions(recorded);
      setFlowReviews(reviews);
      setDecidedProposals(all.filter((p) => p.state !== "pending").slice(0, 5));
    } catch (e) {
      if (request === historyRequest.current) {
        setStatusMessage(e instanceof Error ? e.message : String(e));
      }
    }
  }, [projectId, flowName]);

  useEffect(() => {
    void loadHistory();
  }, [loadHistory]);

  const refreshHistory = useCoalesced(loadHistory);
  useStreamListener(subscribe, {
    onEvent: (event) => {
      if (!projectId || !HISTORY_EVENTS.has(event.type)) return;
      if (event.project_id && event.project_id !== projectId) return;
      refreshHistory();
    },
    onResync: refreshHistory,
  });

  const selectedNode = useMemo<WorkflowNode | null>(() => {
    if (!graph || !selectedNodeId) return null;
    return graph.nodes.find((n) => n.id === selectedNodeId) ?? null;
  }, [graph, selectedNodeId]);

  const selectedEdge = useMemo<WorkflowEdge | null>(() => {
    if (!graph || !selectedEdgeId) return null;
    return graph.edges.find((e) => e.id === selectedEdgeId) ?? null;
  }, [graph, selectedEdgeId]);

  // Synchronize node persona & per-agent override inputs when the selected node's agent changes
  const activeAgentName = selectedNode?.agent ?? null;

  // A save's own reload of the config must not clear its "Saved" mark: only a new agent does.
  useEffect(() => {
    setPersonaSaveState("idle");
    setOverrideSaveState("idle");
  }, [activeAgentName]);

  useEffect(() => {
    if (!activeAgentName) {
      setNodePersonaRole("conditional");
      setNodePersonaMd("");
      setOverrideModel("");
      setOverrideEffort("");
      setOverrideTimeout("");
      setOverrideRetries("");
      setOverrideGrants(NO_GRANTS);
      return;
    }

    const matchedPersona = agents.find((a) => a.name === activeAgentName);
    setNodePersonaRole(matchedPersona?.role ?? "conditional");
    setNodePersonaMd(matchedPersona?.persona_md ?? "");

    const overridesMap =
      config.agent_overrides &&
      typeof config.agent_overrides === "object" &&
      !Array.isArray(config.agent_overrides)
        ? (config.agent_overrides as Record<string, Record<string, unknown>>)
        : {};
    const agentOv = overridesMap[activeAgentName] ?? {};

    setOverrideModel(
      typeof agentOv.model === "string" ? agentOv.model : "",
    );
    setOverrideEffort(
      typeof agentOv.effort === "string" ? agentOv.effort : "",
    );
    setOverrideTimeout(
      typeof agentOv.timeout_minutes === "number"
        ? String(agentOv.timeout_minutes)
        : "",
    );
    setOverrideRetries(
      typeof agentOv.max_retries === "number"
        ? String(agentOv.max_retries)
        : "",
    );
    setOverrideGrants(grantsOf(agentOv));
  }, [activeAgentName, agents, config.agent_overrides]);

  function updateGraph(updater: (prev: WorkflowGraph) => WorkflowGraph) {
    setGraph((prev) => {
      if (!prev) return prev;
      return updater(prev);
    });
    setDirty(true);
    if (saveStatus !== "idle") setSaveStatus("idle");
    setStatusMessage(null);
  }

  function updateNode(nodeId: string, patch: Partial<WorkflowNode>) {
    updateGraph((prev) => ({
      ...prev,
      nodes: prev.nodes.map((n) => (n.id === nodeId ? { ...n, ...patch } : n)),
    }));
  }

  function updateEdge(edgeId: string, patch: Partial<WorkflowEdge>) {
    updateGraph((prev) => ({
      ...prev,
      edges: prev.edges.map((e) => (e.id === edgeId ? { ...e, ...patch } : e)),
    }));
  }

  const handleMoveNode = useCallback(
    (nodeId: string, x: number, y: number) => {
      setGraph((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          nodes: prev.nodes.map((n) =>
            n.id === nodeId ? { ...n, position_x: x, position_y: y } : n,
          ),
        };
      });
      setDirty(true);
    },
    [],
  );

  const handleSelectNode = useCallback((nodeId: string | null) => {
    setSelectedNodeId(nodeId);
    if (nodeId) {
      setSelectedEdgeId(null);
      setDrawerOpen(true);
      setInspectorTab("inspector");
    }
  }, []);

  const handleSelectEdge = useCallback((edgeId: string | null) => {
    setSelectedEdgeId(edgeId);
    if (edgeId) {
      setSelectedNodeId(null);
      setDrawerOpen(true);
      setInspectorTab("inspector");
    }
  }, []);

  const handleCompleteConnect = useCallback(
    (sourceId: string, targetId: string) => {
      if (!graph || sourceId === targetId) {
        setConnectingFromId(null);
        return;
      }

      const sourceNode = graph.nodes.find((n) => n.id === sourceId);
      const targetNode = graph.nodes.find((n) => n.id === targetId);
      if (!sourceNode || !targetNode) {
        setConnectingFromId(null);
        return;
      }

      const createsCycle = wouldCreateForwardCycle(graph, sourceId, targetId);
      let defaultCondition: EdgeCondition = "always";
      if (createsCycle) {
        defaultCondition = "on_fail";
      } else if (targetNode.triggers.length > 0) {
        defaultCondition = "on_diff_trigger";
      } else if (
        sourceNode.kind === "reviewer" ||
        sourceNode.kind === "gate"
      ) {
        defaultCondition = "on_pass";
      }

      const edgeId = `e_${sourceId}_${targetId}_${Date.now().toString(36).slice(-4)}`.slice(
        0,
        64,
      );
      const newEdge: WorkflowEdge = {
        id: edgeId,
        source: sourceId,
        target: targetId,
        condition: defaultCondition,
        max_iterations: 3,
        label: defaultCondition === "on_fail" ? "retry" : "",
      };

      setGraph((prev) =>
        prev ? { ...prev, edges: [...prev.edges, newEdge] } : prev,
      );
      setDirty(true);
      setConnectingFromId(null);
      setSelectedNodeId(null);
      setSelectedEdgeId(newEdge.id);
      setDrawerOpen(true);
      setInspectorTab("inspector");
    },
    [graph],
  );

  function handleAddNode(presetPersona?: AgentPersona) {
    if (!graph) return;
    const existingIds = new Set(graph.nodes.map((n) => n.id));
    const baseId = presetPersona
      ? presetPersona.name.replace(/[^a-zA-Z0-9_-]/g, "_")
      : "node";
    let candidateId = baseId;
    let idx = 1;
    while (existingIds.has(candidateId)) {
      candidateId = `${baseId}_${idx}`;
      idx += 1;
    }

    const inferred = presetPersona
      ? inferKindAndContract(presetPersona.role)
      : { kind: "reviewer" as NodeKind, contract: "verdict" as OutputContract };

    const maxX = graph.nodes.reduce(
      (acc, n) => Math.max(acc, n.position_x),
      120,
    );
    const newNode: WorkflowNode = {
      id: candidateId.slice(0, 64),
      label: presetPersona
        ? presetPersona.name
            .replace(/[-_]/g, " ")
            .replace(/\b\w/g, (c) => c.toUpperCase())
        : `Stage ${graph.nodes.length + 1}`,
      kind: inferred.kind,
      agent: presetPersona?.name ?? agents[0]?.name ?? "reviewer",
      output_contract: inferred.contract,
      prompt_template: null,
      triggers: [],
      optional: false,
      enabled: true,
      position_x: Math.min(maxX + 60, 780),
      position_y: 140 + ((graph.nodes.length * 48) % 240),
    };

    updateGraph((prev) => ({
      ...prev,
      nodes: [...prev.nodes, newNode],
    }));
    setSelectedNodeId(newNode.id);
    setSelectedEdgeId(null);
    setDrawerOpen(true);
    setInspectorTab("inspector");
  }

  function handleDeleteSelectedNode() {
    if (!selectedNodeId) return;
    const targetId = selectedNodeId;
    updateGraph((prev) => ({
      ...prev,
      nodes: prev.nodes.filter((n) => n.id !== targetId),
      edges: prev.edges.filter(
        (e) => e.source !== targetId && e.target !== targetId,
      ),
    }));
    setSelectedNodeId(null);
  }

  function handleDeleteSelectedEdge() {
    if (!selectedEdgeId) return;
    const targetEdgeId = selectedEdgeId;
    updateGraph((prev) => ({
      ...prev,
      edges: prev.edges.filter((e) => e.id !== targetEdgeId),
    }));
    setSelectedEdgeId(null);
  }

  function handleAutoLayout() {
    updateGraph((prev) => autoLayoutWorkflow(prev));
  }

  useEffect(() => {
    const key = `studio-canvas-${projectId ?? "global"}`;
    setUnsaved(key, dirty ? "the flow on the canvas" : null);
    return () => setUnsaved(key, null);
  }, [dirty, projectId]);

  /** Put *next* on the canvas as an unsaved draft, asking first when the canvas has unsaved
   * changes (they are lost). */
  async function replaceCanvas(next: WorkflowGraph, what: string): Promise<boolean> {
    if (dirty) {
      const ok = await confirm({
        title: "Replace the canvas?",
        body: <p>The flow on the canvas has unsaved changes. Loading {what} discards them.</p>,
        confirmLabel: "Discard and load",
        cancelLabel: "Keep editing",
        tone: "danger",
      });
      if (!ok) return false;
    }
    setGraph(next);
    setSelectedNodeId(null);
    setSelectedEdgeId(null);
    setConnectingFromId(null);
    setDirty(true);
    setSaveStatus("idle");
    setStatusMessage(`Loaded ${what} on the canvas: Save applies it, nothing changed yet.`);
    return true;
  }

  async function handleSelectTemplate(templateId: string) {
    const preset = templates[templateId];
    if (!preset) return;
    if (projectId) {
      // Every flow, main too, takes a template on the canvas as a draft: Save stores it.
      await replaceCanvas(preset, `the ${templateId} template`);
      return;
    }
    setGraph(preset);
    setSelectedNodeId(null);
    setSelectedEdgeId(null);
    setConnectingFromId(null);
    setDirty(false);
    setSaveStatus("saved");
  }

  /** Add the typed trigger to *node* (making the step optional), or say why it cannot be. */
  function addTrigger(node: WorkflowNode) {
    const t = customTriggerInput.trim();
    const problem = triggerProblem(t);
    if (problem) {
      setTriggerError(problem);
      return;
    }
    if (!node.triggers.includes(t)) {
      updateNode(node.id, { triggers: [...node.triggers, t], optional: true });
    }
    setCustomTriggerInput("");
    setTriggerError(null);
  }

  async function handleSaveWorkflow() {
    if (!graph) return;
    setSaveStatus("saving");
    setStatusMessage(null);
    try {
      if (projectId && flowName !== MAIN_FLOW) {
        const saved = await api.updateFlow(projectId, flowName, {
          description: flowDescription,
          graph,
        });
        setGraph(saved.graph);
        setDirty(false);
        setSaveStatus("saved");
        setFlowList(await api.listFlows(projectId));
      } else if (projectId) {
        const env = await api.putWorkflow(projectId, { workflow: graph });
        setGraph(env.workflow);
        setIsCustom(env.is_custom);
        setTemplates(env.templates ?? templates);
        setDirty(false);
        setSaveStatus("saved");
        const freshCfg = await api.getConfig(projectId);
        setConfig(freshCfg);
      } else {
        await handlePublishWorkflowToStore();
      }
    } catch (e) {
      setSaveStatus("error");
      setStatusMessage(flowErrorText(e instanceof Error ? e.message : String(e), graph));
    }
  }

  /**
   * Run a History action (approve, reject, revert). A workflow it applies replaces the canvas
   * graph, as switching templates does; the lists reload either way.
   */
  async function runHistoryAction(
    busyId: string,
    action: (pid: string) => Promise<WorkflowChangeResult>,
  ) {
    if (!projectId) return;
    setHistoryBusyId(busyId);
    setStatusMessage(null);
    try {
      const res = await action(projectId);
      if (res.workflow) {
        setGraph(res.workflow);
        setIsCustom(Boolean(res.is_custom));
        setSelectedNodeId(null);
        setSelectedEdgeId(null);
        setConnectingFromId(null);
        setDirty(false);
        setConfig(await api.getConfig(projectId));
      }
    } catch (e) {
      setStatusMessage(e instanceof Error ? e.message : String(e));
    } finally {
      setHistoryBusyId(null);
      await loadHistory();
    }
  }

  async function handlePublishWorkflowToStore() {
    if (!graph) return;
    setSaveStatus("saving");
    setStatusMessage(null);
    try {
      const slug =
        graph.name
          .trim()
          .toLowerCase()
          .replace(/[^a-z0-9-_]+/g, "-")
          .replace(/^-+|-+$/g, "") || "custom-workflow";
      await api.publishStoreItem({
        kind: "workflow",
        name: slug,
        description: graph.description || `Reusable workflow (${graph.nodes.length} nodes)`,
        tags: ["workflow", "custom"],
        payload: { ...graph, template_id: slug } as unknown as Record<string, unknown>,
      });
      const updatedStore = await api.listStore();
      setStoreItems(updatedStore);
      setDirty(false);
      setSaveStatus("saved");
    } catch (e) {
      setSaveStatus("error");
      setStatusMessage(e instanceof Error ? e.message : String(e));
    }
  }

  async function handleSaveNodePersona() {
    if (!activeAgentName) return;
    setPersonaSaveState("saving");
    setStatusMessage(null);
    try {
      const saved = await api.upsertAgent(activeAgentName, {
        role: nodePersonaRole,
        persona_md: nodePersonaMd,
        project_id: projectId ?? null,
      });
      setAgents((prev) => {
        const idx = prev.findIndex((a) => a.name === saved.name);
        if (idx >= 0) {
          const copy = [...prev];
          copy[idx] = saved;
          return copy;
        }
        return [...prev, saved];
      });
      setPersonaSaveState("saved");
    } catch (e) {
      setPersonaSaveState("error");
      setStatusMessage(e instanceof Error ? e.message : String(e));
    }
  }

  async function handleCreateInlinePersona() {
    const cleanName = inlinePersonaName.trim().toLowerCase().replace(/\s+/g, "-");
    if (!cleanName || !selectedNode) return;
    setPersonaSaveState("saving");
    try {
      const created = await api.upsertAgent(cleanName, {
        role: inlinePersonaRole,
        persona_md:
          inlinePersonaMd.trim() ||
          `# ${cleanName}\n\nYou are the ${cleanName} agent.`,
        project_id: projectId ?? null,
      });
      setAgents((prev) => [
        ...prev.filter((a) => a.name !== created.name),
        created,
      ]);
      updateNode(selectedNode.id, { agent: created.name });
      setShowInlineNewPersona(false);
      setInlinePersonaName("");
      setInlinePersonaMd("");
      setPersonaSaveState("saved");
    } catch (e) {
      setPersonaSaveState("error");
      setStatusMessage(e instanceof Error ? e.message : String(e));
    }
  }

  async function handleSaveAgentOverrides() {
    if (!activeAgentName || !projectId) return;
    const grantsRefusal = grantsProblem(overrideGrants);
    if (grantsRefusal) {
      setOverrideSaveState("error");
      setStatusMessage(grantsRefusal);
      return;
    }
    setOverrideSaveState("saving");
    setStatusMessage(null);
    try {
      const prevOverrides =
        config.agent_overrides &&
        typeof config.agent_overrides === "object" &&
        !Array.isArray(config.agent_overrides)
          ? (config.agent_overrides as Record<string, Record<string, unknown>>)
          : {};

      const prevEntry = prevOverrides[activeAgentName] ?? {};
      const nextEntry: Record<string, unknown> = { ...prevEntry };

      if (overrideModel.trim()) {
        nextEntry.model = overrideModel.trim();
      } else {
        delete nextEntry.model;
      }

      if (overrideEffort) {
        nextEntry.effort = overrideEffort;
      } else {
        delete nextEntry.effort;
      }

      const parsedTimeout = Number(overrideTimeout);
      if (overrideTimeout.trim() !== "" && Number.isFinite(parsedTimeout) && parsedTimeout >= 1) {
        nextEntry.timeout_minutes = Math.round(parsedTimeout);
      } else {
        delete nextEntry.timeout_minutes;
      }

      const parsedRetries = Number(overrideRetries);
      if (overrideRetries.trim() !== "" && Number.isFinite(parsedRetries) && parsedRetries >= 1) {
        nextEntry.max_retries = Math.round(parsedRetries);
      } else {
        delete nextEntry.max_retries;
      }

      const grants = grantsEntry(overrideGrants);
      if (grants) {
        nextEntry.grants = grants;
      } else {
        delete nextEntry.grants;
      }

      const nextOverrides = { ...prevOverrides };
      if (Object.keys(nextEntry).length > 0) {
        nextOverrides[activeAgentName] = nextEntry;
      } else {
        delete nextOverrides[activeAgentName];
      }

      const nextConfig: Record<string, unknown> = {
        ...config,
        agent_overrides: nextOverrides,
      };
      // Send only the change: a cleared field becomes an unset path, so it inherits again.
      const { patch, unset } = diffConfig(config, nextConfig);
      await api.patchConfig(projectId, patch, undefined, unset);
      setConfig(await api.getConfig(projectId));
      setOverrideSaveState("saved");
    } catch (e) {
      setOverrideSaveState("error");
      setStatusMessage(e instanceof Error ? e.message : String(e));
    }
  }

  async function handleUpsertLibraryPersona() {
    const cleanName = (editingPersonaName ?? libPersonaName)
      .trim()
      .toLowerCase()
      .replace(/\s+/g, "-");
    if (!cleanName || !libPersonaMd.trim()) return;
    setLibBusy(true);
    setStatusMessage(null);
    try {
      const saved = await api.upsertAgent(cleanName, {
        role: libPersonaRole,
        persona_md: libPersonaMd,
        project_id: projectId ?? null,
      });
      const updatedStore = await api.listStore().catch(() => storeItems);
      setStoreItems(updatedStore);
      setAgents((prev) => {
        const idx = prev.findIndex((a) => a.name === saved.name);
        if (idx >= 0) {
          const copy = [...prev];
          copy[idx] = saved;
          return copy;
        }
        return [...prev, saved];
      });
      setEditingPersonaName(null);
      setShowNewPersonaForm(false);
      setLibPersonaName("");
      setLibPersonaMd("");
    } catch (e) {
      setStatusMessage(e instanceof Error ? e.message : String(e));
    } finally {
      setLibBusy(false);
    }
  }

  async function handleDeleteLibraryPersona(persona: AgentPersona) {
    const scoped = Boolean(persona.project_id && projectId);
    const ok = await confirm({
      title: `Delete the agent "${persona.name}"?`,
      body: (
        <p>
          {scoped
            ? "This project's own version of the agent is deleted; a global agent of the same name, if any, takes its place."
            : "The agent is deleted for every project that uses it."}{" "}
          This cannot be undone.
        </p>
      ),
      confirmLabel: "Delete agent",
      cancelLabel: "Keep it",
      tone: "danger",
    });
    if (!ok) return;
    setLibBusy(true);
    setStatusMessage(null);
    try {
      await api.deleteAgent(
        persona.name,
        persona.project_id && projectId ? projectId : undefined,
      );
      const refreshed = await api.listAgents(projectId ?? undefined);
      setAgents(refreshed);
      if (editingPersonaName === persona.name) {
        setEditingPersonaName(null);
      }
    } catch (e) {
      setStatusMessage(e instanceof Error ? e.message : String(e));
    } finally {
      setLibBusy(false);
    }
  }

  if (loading) {
    return (
      <div className="flex h-full items-center justify-center gap-2.5 text-sm text-zinc-400">
        <Spinner size={18} />
        Loading the flow…
      </div>
    );
  }

  if (loadError || !graph) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-3 rounded-xl border border-rose-900/60 bg-rose-950/30 p-6 text-center">
        <div className="text-sm font-semibold text-rose-300">
          Could not load Agent Studio
        </div>
        <div className="max-w-md font-mono text-xs text-rose-200/80">
          {loadError ?? "No flow to show"}
        </div>
        <Button variant="default" onClick={() => void loadAll()}>
          Retry
        </Button>
      </div>
    );
  }

  const activeTemplateId = graph.template_id ?? (isCustom ? "custom" : "standard");

  return (
    <div className="flex h-full min-h-0 flex-col gap-2.5">
      {projectId && (
        <FlowBar
          projectId={projectId}
          flows={flowList}
          current={flowName}
          dirty={dirty}
          graph={graph}
          onSwitch={(name) => {
            setSelectedNodeId(null);
            setSelectedEdgeId(null);
            setConnectingFromId(null);
            setFlowName(name);
          }}
          onChanged={reloadFlows}
        />
      )}
      {/* Top Toolbar (Minimalist, single row) */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-xl border border-zinc-800/90 bg-zinc-900/80 px-3 py-2">
        {/* Left: Workflow Name & Custom/Default Badge + Preset Templates */}
        <div className="flex flex-wrap items-center gap-2">
          <input
            type="text"
            value={graph.name}
            onChange={(e) =>
              updateGraph((prev) => ({ ...prev, name: e.target.value }))
            }
            aria-label="Flow name"
            className="w-40 rounded-md border border-transparent bg-transparent px-1.5 py-0.5 text-sm font-semibold text-zinc-100 transition-colors hover:border-zinc-800 focus:border-indigo-500 focus:bg-zinc-950 focus:outline-none"
          />
          <Badge
            text={isCustom ? "Customised" : "Built-in"}
            color={
              isCustom
                ? "bg-indigo-950/80 text-indigo-300 border border-indigo-800/70"
                : "bg-zinc-800 text-zinc-300 border border-zinc-700"
            }
          />
          {dirty && (
            <Badge
              text="Unsaved"
              color="bg-amber-950/80 text-amber-300 border border-amber-800/70"
            />
          )}

          <span className="hidden h-4 w-px bg-zinc-800 lg:inline-block" />

          {/* Preset Templates Selector Pills */}
          <div className="flex items-center gap-1 rounded-lg border border-zinc-800 bg-zinc-950/80 p-0.5">
            {BUILTIN_TEMPLATES.map((tpl) => {
              const active = activeTemplateId === tpl.id;
              return (
                <button
                  key={tpl.id}
                  type="button"
                  title={tpl.hint}
                  onClick={() => void handleSelectTemplate(tpl.id)}
                  className={`rounded-md px-2 py-1 text-[11px] font-medium transition-colors ${
                    active
                      ? "bg-indigo-600 text-white"
                      : "text-zinc-400 hover:bg-zinc-800/80 hover:text-zinc-200"
                  }`}
                >
                  {tpl.label}
                </button>
              );
            })}
          </div>
        </div>

        {/* Right: Parallel Reviewers toggle + Actions */}
        <div className="flex flex-wrap items-center gap-1.5">
          <label
            title="This flow's reviewers run at the same time (Settings → Parallel reviewers turns it on for every flow)"
            className="flex cursor-pointer items-center gap-1.5 rounded-lg border border-zinc-800 bg-zinc-950/70 px-2.5 py-1 text-xs text-zinc-300 transition-colors hover:border-zinc-700"
          >
            <input
              type="checkbox"
              checked={graph.parallel_reviewers}
              onChange={(e) =>
                updateGraph((prev) => ({
                  ...prev,
                  parallel_reviewers: e.target.checked,
                }))
              }
              className="h-3.5 w-3.5 accent-indigo-500"
            />
            <span>Parallel reviewers (this flow)</span>
          </label>

          <Button size="sm" onClick={() => handleAddNode()}>
            + Add Node
          </Button>

          <Button
            size="sm"
            variant={connectingFromId ? "primary" : "default"}
            onClick={() => {
              if (connectingFromId) {
                setConnectingFromId(null);
              } else {
                const startId = selectedNodeId ?? graph.nodes[0]?.id ?? null;
                setConnectingFromId(startId);
              }
            }}
            title={
              connectingFromId
                ? "Cancel connection mode"
                : "Connect selected node to another node"
            }
          >
            {connectingFromId ? "Cancel Connect" : "Connect Nodes"}
          </Button>

          <Button size="sm" variant="ghost" onClick={handleAutoLayout}>
            Auto-Layout
          </Button>

          <Button
            size="sm"
            variant="default"
            disabled={saveStatus === "saving"}
            onClick={() => void handlePublishWorkflowToStore()}
            title="Publish this flow to the Global Store so any repository can use it"
          >
            Publish to Store
          </Button>

          {projectId && (
            <Button
              size="sm"
              variant="primary"
              disabled={saveStatus === "saving"}
              onClick={() => void handleSaveWorkflow()}
            >
              {saveStatus === "saving"
                ? "Saving…"
                : saveStatus === "saved" && !dirty
                  ? "Saved"
                  : "Save flow"}
            </Button>
          )}

          <Button
            size="sm"
            variant="ghost"
            onClick={() => setDrawerOpen((o) => !o)}
            title={drawerOpen ? "Hide Inspector" : "Show Inspector"}
          >
            {drawerOpen ? "Hide Panel" : `Inspector (${agents.length})`}
          </Button>
        </div>
      </div>

      {/* Error / Status Notification Banner */}
      {statusMessage && (
        <div
          role="alert"
          className="flex shrink-0 items-start justify-between gap-3 rounded-lg border border-rose-800/70 bg-rose-950/50 px-3 py-1.5 text-xs text-rose-200"
        >
          <span className="min-w-0 break-words">{statusMessage}</span>
          <button
            type="button"
            onClick={() => setStatusMessage(null)}
            className="text-rose-400 hover:text-rose-200"
          >
            Dismiss
          </button>
        </div>
      )}

      {/* Main Split Area: Center Canvas + Right Inspector Drawer */}
      <div className="flex min-h-0 flex-1 gap-3 overflow-hidden">
        <WorkflowCanvas
          graph={graph}
          selectedNodeId={selectedNodeId}
          selectedEdgeId={selectedEdgeId}
          connectingFromId={connectingFromId}
          onSelectNode={handleSelectNode}
          onSelectEdge={handleSelectEdge}
          onMoveNode={handleMoveNode}
          onCompleteConnect={handleCompleteConnect}
          onAutoLayout={handleAutoLayout}
          fitAll
        />

        {drawerOpen && (
          <aside
            aria-label="Inspector"
            onKeyDown={(e) => {
              // On a phone the inspector is a sheet over the page: Escape closes it.
              if (e.key === "Escape" && window.matchMedia("(max-width: 767px)").matches) {
                setDrawerOpen(false);
              }
            }}
            className="fixed inset-0 z-40 flex flex-col overflow-hidden bg-zinc-900 md:static md:inset-auto md:z-auto md:h-full md:w-80 md:shrink-0 md:rounded-xl md:border md:border-zinc-800/90 md:bg-zinc-900/90 lg:w-96"
          >
            {/* On a phone: the sheet's title and its Close, always in view */}
            <div className="flex shrink-0 items-center justify-between border-b border-zinc-800 px-3 py-2.5 md:hidden">
              <h2 className="text-sm font-semibold text-zinc-100">Inspector</h2>
              <button
                type="button"
                onClick={() => setDrawerOpen(false)}
                aria-label="Close the inspector"
                className="flex h-8 w-8 items-center justify-center rounded-lg text-zinc-300 hover:bg-zinc-800"
              >
                <CloseIcon size={16} />
              </button>
            </div>
            {/* Inspector Sub-Tabs Header */}
            <div className="flex shrink-0 items-center gap-0.5 overflow-x-auto border-b border-zinc-800 px-2 pt-1.5">
              <button
                type="button"
                onClick={() => setInspectorTab("inspector")}
                className={`flex-1 whitespace-nowrap border-b-2 px-1.5 py-2 text-xs font-semibold transition-colors ${
                  inspectorTab === "inspector"
                    ? "border-indigo-500 text-white"
                    : "border-transparent text-zinc-400 hover:text-zinc-200"
                }`}
              >
                Inspector
              </button>
              <button
                type="button"
                onClick={() => setInspectorTab("personas")}
                className={`flex-1 whitespace-nowrap border-b-2 px-1.5 py-2 text-xs font-semibold transition-colors ${
                  inspectorTab === "personas"
                    ? "border-indigo-500 text-white"
                    : "border-transparent text-zinc-400 hover:text-zinc-200"
                }`}
              >
                Agents ({agents.length})
              </button>
              <button
                type="button"
                onClick={() => setInspectorTab("store")}
                className={`flex-1 whitespace-nowrap border-b-2 px-1.5 py-2 text-xs font-semibold transition-colors ${
                  inspectorTab === "store"
                    ? "border-indigo-500 text-white"
                    : "border-transparent text-zinc-400 hover:text-zinc-200"
                }`}
              >
                Store ({storeItems.length})
              </button>
              {projectId && (
                <button
                  type="button"
                  onClick={() => setInspectorTab("knowledge")}
                  title="What the project's agents know"
                  className={`flex-1 whitespace-nowrap border-b-2 px-1.5 py-2 text-xs font-semibold transition-colors ${
                    inspectorTab === "knowledge"
                      ? "border-indigo-500 text-white"
                      : "border-transparent text-zinc-400 hover:text-zinc-200"
                  }`}
                >
                  Knowledge
                </button>
              )}
              {projectId && (
                <button
                  type="button"
                  onClick={() => setInspectorTab("history")}
                  title="Flow reviews, proposals waiting for your decision, and versions"
                  className={`flex-1 whitespace-nowrap border-b-2 px-1.5 py-2 text-xs font-semibold transition-colors ${
                    inspectorTab === "history"
                      ? "border-indigo-500 text-white"
                      : "border-transparent text-zinc-400 hover:text-zinc-200"
                  }`}
                >
                  History{proposals.length > 0 ? ` (${proposals.length} waiting)` : ""}
                </button>
              )}
            </div>

            {/* Drawer Body */}
            <div className="min-h-0 flex-1 overflow-y-auto p-3.5">
              {inspectorTab === "inspector" ? (
                selectedNode ? (
                  <div className="space-y-4">
                    {/* Selected Node Header + Quick Actions */}
                    <div className="flex items-center justify-between gap-2 border-b border-zinc-800/80 pb-2.5">
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5">
                          <span
                            className={`inline-block h-2 w-2 rounded-full ${
                              (
                                NODE_KIND_COLORS[selectedNode.kind] ??
                                NODE_KIND_COLORS.custom
                              ).dot
                            }`}
                          />
                          <span className="truncate font-mono text-xs font-semibold text-zinc-200">
                            {selectedNode.id}
                          </span>
                        </div>
                        <div className="text-[11px] text-zinc-500">
                          Position ({selectedNode.position_x},{" "}
                          {selectedNode.position_y})
                        </div>
                      </div>
                      <div className="flex items-center gap-1.5">
                        <Button
                          size="sm"
                          variant={
                            connectingFromId === selectedNode.id
                              ? "primary"
                              : "default"
                          }
                          onClick={() =>
                            setConnectingFromId(
                              connectingFromId === selectedNode.id
                                ? null
                                : selectedNode.id,
                            )
                          }
                        >
                          {connectingFromId === selectedNode.id
                            ? "Connecting…"
                            : "Connect to..."}
                        </Button>
                        <Button
                          size="sm"
                          variant="danger"
                          onClick={handleDeleteSelectedNode}
                        >
                          Delete Node
                        </Button>
                      </div>
                    </div>

                    {/* Core Node Fields */}
                    <div className="space-y-2.5">
                      <label className="block">
                        <span className="mb-1 block text-xs font-medium text-zinc-400">
                          Label
                        </span>
                        <input
                          type="text"
                          className={input}
                          value={selectedNode.label}
                          onChange={(e) =>
                            updateNode(selectedNode.id, {
                              label: e.target.value,
                            })
                          }
                        />
                      </label>

                      <div className="grid grid-cols-2 gap-2">
                        <label className="block">
                          <span className="mb-1 block text-xs font-medium text-zinc-400">
                            Node Kind
                          </span>
                          <select
                            className={input}
                            value={selectedNode.kind}
                            onChange={(e) => {
                              const kind = e.target.value as NodeKind;
                              // A flow review runs after every task: never optional, no triggers.
                              updateNode(
                                selectedNode.id,
                                kind === "flow_review"
                                  ? { kind, optional: false, triggers: [], agent: FLOW_REVIEWER }
                                  : { kind },
                              );
                            }}
                          >
                            {NODE_KINDS.map((k) => (
                              <option key={k} value={k}>
                                {k}
                              </option>
                            ))}
                          </select>
                        </label>

                        <label className="block">
                          <span className="mb-1 block text-xs font-medium text-zinc-400">
                            Output Contract
                          </span>
                          <select
                            className={input}
                            value={selectedNode.output_contract}
                            onChange={(e) =>
                              updateNode(selectedNode.id, {
                                output_contract: e.target
                                  .value as OutputContract,
                              })
                            }
                          >
                            {OUTPUT_CONTRACTS.map((c) => (
                              <option key={c} value={c}>
                                {c}
                              </option>
                            ))}
                          </select>
                        </label>
                      </div>

                      {/* Agent Persona Selector + Inline Create */}
                      <div>
                        <div className="mb-1 flex items-center justify-between">
                          <span
                            id="node-agent-label"
                            className="text-xs font-medium text-zinc-400"
                          >
                            Agent
                          </span>
                          <button
                            type="button"
                            onClick={() =>
                              setShowInlineNewPersona((v) => !v)
                            }
                            className="text-[11px] font-medium text-indigo-400 hover:text-indigo-300"
                          >
                            {showInlineNewPersona
                              ? "Cancel"
                              : "+ New agent"}
                          </button>
                        </div>
                        <select
                          aria-labelledby="node-agent-label"
                          className={input}
                          value={selectedNode.agent ?? ""}
                          onChange={(e) =>
                            updateNode(selectedNode.id, {
                              agent: e.target.value || null,
                            })
                          }
                        >
                          <option value="">(None — built-in stage)</option>
                          {agents.map((a) => (
                            <option key={a.name} value={a.name}>
                              @{a.name} ({a.role})
                            </option>
                          ))}
                        </select>

                        {showInlineNewPersona && (
                          <div className="mt-2 space-y-2 rounded-lg border border-indigo-800/50 bg-indigo-950/20 p-2.5">
                            <div className="text-[11px] font-semibold text-indigo-300">
                              Create and assign a new agent
                            </div>
                            <div className="grid grid-cols-2 gap-2">
                              <input
                                aria-label="New agent's name"
                                type="text"
                                placeholder="agent-name"
                                className={input}
                                value={inlinePersonaName}
                                onChange={(e) =>
                                  setInlinePersonaName(e.target.value)
                                }
                              />
                              <select
                                aria-label="New agent's role"
                                className={input}
                                value={inlinePersonaRole}
                                onChange={(e) =>
                                  setInlinePersonaRole(e.target.value)
                                }
                              >
                                {AGENT_ROLES.map((r) => (
                                  <option key={r} value={r}>
                                    {r}
                                  </option>
                                ))}
                              </select>
                            </div>
                            <textarea
                              aria-label="New agent's instructions (Markdown)"
                              rows={3}
                              placeholder="System instructions (Markdown)…"
                              className={`${input} font-mono text-xs`}
                              value={inlinePersonaMd}
                              onChange={(e) =>
                                setInlinePersonaMd(e.target.value)
                              }
                            />
                            <Button
                              size="sm"
                              variant="primary"
                              disabled={!inlinePersonaName.trim()}
                              onClick={() => void handleCreateInlinePersona()}
                            >
                              Create & Assign
                            </Button>
                          </div>
                        )}
                      </div>

                      {/* Enabled, Optional & Human-in-the-Loop Toggles */}
                      <div className="flex flex-wrap items-center gap-4 pt-1">
                        <label className="flex cursor-pointer items-center gap-2 text-xs text-zinc-200">
                          <input
                            type="checkbox"
                            className="h-3.5 w-3.5 accent-indigo-500"
                            checked={selectedNode.enabled}
                            onChange={(e) =>
                              updateNode(selectedNode.id, {
                                enabled: e.target.checked,
                              })
                            }
                          />
                          <span>Enabled</span>
                        </label>
                        {selectedNode.kind !== "flow_review" && (
                          <label className="flex cursor-pointer items-center gap-2 text-xs text-zinc-200">
                            <input
                              type="checkbox"
                              className="h-3.5 w-3.5 accent-indigo-500"
                              checked={selectedNode.optional}
                              onChange={(e) =>
                                updateNode(selectedNode.id, {
                                  optional: e.target.checked,
                                })
                              }
                            />
                            <span>Optional (conditional)</span>
                          </label>
                        )}
                        <label
                          title="Pause background worker at waiting_for_approval after this node finishes"
                          className="flex cursor-pointer items-center gap-2 text-xs text-sky-300"
                        >
                          <input
                            type="checkbox"
                            className="h-3.5 w-3.5 accent-sky-500"
                            checked={Boolean(
                              selectedNode.pause_after ||
                                selectedNode.await_human_approval,
                            )}
                            onChange={(e) =>
                              updateNode(selectedNode.id, {
                                pause_after: e.target.checked,
                                await_human_approval: e.target.checked,
                              })
                            }
                          />
                          <span>Pause after node (HITL approval)</span>
                        </label>
                      </div>
                    </div>

                    {selectedNode.kind === "flow_review" && (
                      <p className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-2.5 text-[11px] leading-relaxed text-zinc-400">
                        Runs once after every finished task (done, or failed after its
                        attempts; never after a cancel). It judges whether this flow still fits
                        the work and may propose a change, which waits in History for your
                        decision. Nothing changes until you approve it.
                      </p>
                    )}

                    {/* Diff Triggers (shown for reviewer/custom or nodes with triggers) */}
                    {selectedNode.kind !== "flow_review" &&
                      (selectedNode.kind === "reviewer" ||
                      selectedNode.kind === "custom" ||
                      selectedNode.triggers.length > 0) && (
                      <div className="space-y-2 rounded-lg border border-zinc-800 bg-zinc-950/60 p-2.5">
                        <div className="flex items-center justify-between">
                          <span
                            id="node-triggers-label"
                            className="text-xs font-semibold text-zinc-300"
                          >
                            Runs only when the change…
                          </span>
                          <span className="text-[11px] text-zinc-500">
                            {selectedNode.triggers.length} active
                          </span>
                        </div>
                        <p className="text-[11px] leading-relaxed text-zinc-500">
                          …touches a matching path, or is big enough. A pattern without{" "}
                          <code className="font-mono text-zinc-400">/</code> matches a file name
                          in any folder (<code className="font-mono text-zinc-400">*.sql</code>
                          ); with <code className="font-mono text-zinc-400">/</code> it starts at
                          the repository root, and{" "}
                          <code className="font-mono text-zinc-400">**</code> spans folders.{" "}
                          <code className="font-mono text-zinc-400">new_files</code>,{" "}
                          <code className="font-mono text-zinc-400">files&gt;N</code> and{" "}
                          <code className="font-mono text-zinc-400">lines&gt;N</code> are size
                          rules. Words in the diff never add a step.
                        </p>
                        {!selectedNode.optional && selectedNode.triggers.length > 0 && (
                          <p className="text-[11px] text-amber-300">
                            This step is not optional, so it runs on every change and these
                            are not used.{" "}
                            <button
                              type="button"
                              onClick={() => updateNode(selectedNode.id, { optional: true })}
                              className="underline decoration-dotted underline-offset-2 hover:text-amber-200"
                            >
                              Make it optional
                            </button>
                          </p>
                        )}
                        <div className="flex flex-wrap gap-1">
                          {COMMON_TRIGGERS.map((trig) => {
                            const active =
                              selectedNode.triggers.includes(trig);
                            return (
                              <button
                                key={trig}
                                type="button"
                                onClick={() => {
                                  const next = active
                                    ? selectedNode.triggers.filter(
                                        (t) => t !== trig,
                                      )
                                    : [...selectedNode.triggers, trig];
                                  updateNode(selectedNode.id, {
                                    triggers: next,
                                    optional:
                                      next.length > 0
                                        ? true
                                        : selectedNode.optional,
                                  });
                                }}
                                className={`rounded-md border px-2 py-0.5 font-mono text-[11px] transition-colors ${
                                  active
                                    ? "border-amber-600/80 bg-amber-950/80 text-amber-200"
                                    : "border-zinc-800 bg-zinc-900 text-zinc-400 hover:border-zinc-700"
                                }`}
                              >
                                {trig}
                              </button>
                            );
                          })}
                        </div>
                        {/* Custom triggers not in COMMON_TRIGGERS */}
                        {selectedNode.triggers.filter(
                          (t) => !COMMON_TRIGGERS.includes(t),
                        ).length > 0 && (
                          <div className="flex flex-wrap gap-1 pt-1">
                            {selectedNode.triggers
                              .filter((t) => !COMMON_TRIGGERS.includes(t))
                              .map((trig) => (
                                <button
                                  key={trig}
                                  type="button"
                                  onClick={() =>
                                    updateNode(selectedNode.id, {
                                      triggers: selectedNode.triggers.filter(
                                        (t) => t !== trig,
                                      ),
                                    })
                                  }
                                  aria-label={`Remove trigger ${trig}`}
                                  title="Remove"
                                  className="rounded-md border border-indigo-700/70 bg-indigo-950/70 px-2 py-0.5 font-mono text-[11px] text-indigo-200"
                                >
                                  {trig} ×
                                </button>
                              ))}
                          </div>
                        )}
                        <div className="flex gap-1.5 pt-1">
                          <input
                            aria-label="Add a path pattern or size rule"
                            aria-invalid={triggerError ? true : undefined}
                            aria-describedby={triggerError ? "node-trigger-error" : undefined}
                            type="text"
                            placeholder="e.g. src/api/**, *.sql, files>5"
                            className={`${input} text-xs`}
                            value={customTriggerInput}
                            onChange={(e) => {
                              setCustomTriggerInput(e.target.value);
                              setTriggerError(null);
                            }}
                            onKeyDown={(e) => {
                              if (e.key === "Enter") {
                                e.preventDefault();
                                addTrigger(selectedNode);
                              }
                            }}
                          />
                          <Button size="sm" onClick={() => addTrigger(selectedNode)}>
                            Add
                          </Button>
                        </div>
                        {triggerError && (
                          <p id="node-trigger-error" role="alert" className="text-[11px] text-rose-300">
                            {triggerError}
                          </p>
                        )}
                      </div>
                    )}

                    {projectId && selectedNode.agent && (
                      <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-2.5">
                        <StepKnowledge
                          projectId={projectId}
                          value={selectedNode.knowledge ?? []}
                          onChange={(next) => updateNode(selectedNode.id, { knowledge: next })}
                        />
                      </div>
                    )}

                    {/* Per-Agent Model & Effort Overrides */}
                    {selectedNode.agent && (
                      <div className="space-y-2.5 rounded-lg border border-zinc-800 bg-zinc-950/60 p-2.5">
                        <div className="flex items-center justify-between">
                          <span className="text-xs font-semibold text-zinc-300">
                            Model, Effort & Grants (@{selectedNode.agent})
                          </span>
                          {overrideSaveState === "saved" && (
                            <span className="text-[11px] font-medium text-emerald-400">
                              Saved
                            </span>
                          )}
                        </div>
                        <label className="block">
                          <span className="mb-1 block text-[11px] text-zinc-400">
                            Model Override
                          </span>
                          <input
                            type="text"
                            list="agent-model-choices"
                            placeholder="e.g. claude-code/claude-sonnet-5-5 (blank = default)"
                            className={`${input} font-mono text-xs`}
                            value={overrideModel}
                            onChange={(e) => setOverrideModel(e.target.value)}
                          />
                          <datalist id="agent-model-choices">
                            {catalogModels.map((m) => (
                              <option key={m} value={m} />
                            ))}
                          </datalist>
                          {isOpencodeModel(overrideModel) && (
                            <span className="mt-1 block text-[11px] text-zinc-400">
                              Runs on opencode in the worker sandbox. Its effort reaches the
                              model only as a level the model accepts in Settings → Model
                              providers; others move to the nearest accepted one.
                            </span>
                          )}
                        </label>
                        <div className="grid grid-cols-3 gap-2">
                          <label className="block">
                            <span className="mb-1 block text-[11px] text-zinc-400">
                              Effort
                            </span>
                            <select
                              className={`${input} text-xs`}
                              value={overrideEffort}
                              onChange={(e) =>
                                setOverrideEffort(e.target.value)
                              }
                            >
                              <option value="">Default</option>
                              {EFFORT_TIERS.map((ef) => (
                                <option key={ef} value={ef}>
                                  {ef}
                                </option>
                              ))}
                            </select>
                          </label>
                          <label className="block">
                            <span className="mb-1 block text-[11px] text-zinc-400">
                              Timeout (m)
                            </span>
                            <input
                              type="number"
                              min={1}
                              max={600}
                              placeholder="120"
                              className={`${input} text-xs`}
                              value={overrideTimeout}
                              onChange={(e) =>
                                setOverrideTimeout(e.target.value)
                              }
                            />
                          </label>
                          <label className="block">
                            <span className="mb-1 block text-[11px] text-zinc-400">
                              Max Retries
                            </span>
                            <input
                              type="number"
                              min={1}
                              max={50}
                              placeholder="3"
                              className={`${input} text-xs`}
                              value={overrideRetries}
                              onChange={(e) =>
                                setOverrideRetries(e.target.value)
                              }
                            />
                          </label>
                        </div>
                        <AgentGrantsEditor
                          agent={selectedNode.agent}
                          value={overrideGrants}
                          onChange={(next) => {
                            setOverrideGrants(next);
                            setOverrideSaveState("idle");
                          }}
                        />
                        <Button
                          size="sm"
                          onClick={() => void handleSaveAgentOverrides()}
                          disabled={overrideSaveState === "saving"}
                        >
                          {overrideSaveState === "saving"
                            ? "Saving Overrides…"
                            : "Save Agent Overrides"}
                        </Button>
                        {overrideSaveState === "error" && statusMessage && (
                          <p role="alert" className="text-[11px] text-rose-300">
                            {configErrorText(statusMessage)}
                          </p>
                        )}
                      </div>
                    )}

                    {/* Agent System Prompt (persona_md) & Node Prompt Template */}
                    <div className="space-y-2.5 rounded-lg border border-zinc-800 bg-zinc-950/60 p-2.5">
                      {selectedNode.agent && (
                        <>
                          <div className="flex items-center justify-between">
                            <span className="text-xs font-semibold text-zinc-300">
                              Agent System Prompt (@{selectedNode.agent})
                            </span>
                            {personaSaveState === "saved" && (
                              <span className="text-[11px] font-medium text-emerald-400">
                                Saved
                              </span>
                            )}
                          </div>
                          <textarea
                            aria-label="Agent instructions (Markdown)"
                            rows={6}
                            className={`${input} font-mono text-xs leading-relaxed`}
                            placeholder="Markdown system instructions for this agent…"
                            value={nodePersonaMd}
                            onChange={(e) => setNodePersonaMd(e.target.value)}
                          />
                          <Button
                            size="sm"
                            variant="primary"
                            disabled={personaSaveState === "saving"}
                            onClick={() => void handleSaveNodePersona()}
                          >
                            {personaSaveState === "saving"
                              ? "Saving Persona…"
                              : "Save Persona"}
                          </Button>
                        </>
                      )}

                      <label className="block pt-1">
                        <span className="mb-1 block text-[11px] font-medium text-zinc-400">
                          Node Prompt Template (Optional per-node instructions)
                        </span>
                        <textarea
                          rows={3}
                          className={`${input} font-mono text-xs`}
                          placeholder="Extra instructions injected specifically for this node stage…"
                          value={selectedNode.prompt_template ?? ""}
                          onChange={(e) =>
                            updateNode(selectedNode.id, {
                              prompt_template: e.target.value || null,
                            })
                          }
                        />
                      </label>
                    </div>
                  </div>
                ) : selectedEdge ? (
                  <div className="space-y-4">
                    {/* Edge Inspector */}
                    <div className="flex items-center justify-between border-b border-zinc-800/80 pb-2.5">
                      <div>
                        <div className="font-mono text-xs font-semibold text-zinc-200">
                          {selectedEdge.source} → {selectedEdge.target}
                        </div>
                        <div className="text-[11px] text-zinc-500">
                          Transition Edge ({selectedEdge.id})
                        </div>
                      </div>
                      <Button
                        size="sm"
                        variant="danger"
                        onClick={handleDeleteSelectedEdge}
                      >
                        Delete Edge
                      </Button>
                    </div>

                    <label className="block">
                      <span className="mb-1 block text-xs font-medium text-zinc-400">
                        Condition
                      </span>
                      <select
                        className={input}
                        value={selectedEdge.condition}
                        onChange={(e) =>
                          updateEdge(selectedEdge.id, {
                            condition: e.target.value as EdgeCondition,
                          })
                        }
                      >
                        {EDGE_CONDITIONS.map((c) => (
                          <option key={c} value={c}>
                            {c}
                          </option>
                        ))}
                      </select>
                    </label>

                    {selectedEdge.condition === "on_fail" && (
                      <label className="block">
                        <span className="mb-1 block text-xs font-medium text-zinc-400">
                          Max Retry Iterations (1–50)
                        </span>
                        <input
                          type="number"
                          min={1}
                          max={50}
                          className={input}
                          value={selectedEdge.max_iterations}
                          onChange={(e) =>
                            updateEdge(selectedEdge.id, {
                              max_iterations: Math.max(
                                1,
                                Math.min(50, Number(e.target.value) || 1),
                              ),
                            })
                          }
                        />
                      </label>
                    )}

                    <label className="block">
                      <span className="mb-1 block text-xs font-medium text-zinc-400">
                        Edge Label
                      </span>
                      <input
                        type="text"
                        placeholder="Optional label on diagram…"
                        className={input}
                        value={selectedEdge.label}
                        onChange={(e) =>
                          updateEdge(selectedEdge.id, {
                            label: e.target.value,
                          })
                        }
                      />
                    </label>

                    <label
                      title="Pause execution on this connector until approved by a human operator or MCP tool"
                      className="flex cursor-pointer items-center gap-2.5 rounded-lg border border-sky-800/50 bg-sky-950/30 p-2.5 text-xs text-sky-200"
                    >
                      <input
                        type="checkbox"
                        className="h-4 w-4 accent-sky-500"
                        checked={Boolean(selectedEdge.require_human)}
                        onChange={(e) =>
                          updateEdge(selectedEdge.id, {
                            require_human: e.target.checked,
                          })
                        }
                      />
                      <div>
                        <div className="font-semibold">
                          Human-in-the-Loop Connector
                        </div>
                        <div className="text-[11px] text-sky-300/80">
                          Pause at waiting_for_approval before advancing to{" "}
                          <span className="font-mono">{selectedEdge.target}</span>
                        </div>
                      </div>
                    </label>
                  </div>
                ) : (
                  <div className="flex h-full flex-col items-center justify-center py-12 text-center">
                    <div aria-hidden="true" className="mb-2 text-2xl text-zinc-500">
                      ◇
                    </div>
                    <div className="text-xs font-semibold text-zinc-300">
                      Nothing selected
                    </div>
                    <p className="mt-1 max-w-[220px] text-xs text-zinc-500">
                      Select a step or a connector on the canvas to set its agent, model,
                      diff triggers or retry conditions.
                    </p>
                  </div>
                )
              ) : inspectorTab === "personas" ? (
                /* Personas Library Sub-Tab */
                <div className="space-y-3">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-zinc-300">
                      Agents
                    </span>
                    <Button
                      size="sm"
                      variant={showNewPersonaForm ? "ghost" : "primary"}
                      onClick={() => {
                        setEditingPersonaName(null);
                        setShowNewPersonaForm((v) => !v);
                        setLibPersonaName("");
                        setLibPersonaRole("conditional");
                        setLibPersonaMd("");
                      }}
                    >
                      {showNewPersonaForm
                        ? "Cancel"
                        : "+ New agent"}
                    </Button>
                  </div>

                  {(showNewPersonaForm || editingPersonaName) && (
                    <div className="space-y-2.5 rounded-lg border border-indigo-800/60 bg-indigo-950/20 p-3">
                      <div className="text-xs font-semibold text-indigo-300">
                        {editingPersonaName
                          ? `Edit @${editingPersonaName}`
                          : "New agent"}
                      </div>
                      {!editingPersonaName && (
                        <label className="block">
                          <span className="mb-1 block text-[11px] text-zinc-400">
                            Name
                          </span>
                          <input
                            type="text"
                            placeholder="e.g. data-privacy-auditor"
                            className={input}
                            value={libPersonaName}
                            onChange={(e) =>
                              setLibPersonaName(e.target.value)
                            }
                          />
                        </label>
                      )}
                      <label className="block">
                        <span className="mb-1 block text-[11px] text-zinc-400">
                          Role
                        </span>
                        <select
                          className={input}
                          value={libPersonaRole}
                          onChange={(e) => setLibPersonaRole(e.target.value)}
                        >
                          {AGENT_ROLES.map((r) => (
                            <option key={r} value={r}>
                              {r}
                            </option>
                          ))}
                        </select>
                      </label>
                      <label className="block">
                        <span className="mb-1 block text-[11px] text-zinc-400">
                          System Prompt (persona_md)
                        </span>
                        <textarea
                          rows={6}
                          placeholder="# Agent Persona&#10;Describe responsibilities and review rules…"
                          className={`${input} font-mono text-xs`}
                          value={libPersonaMd}
                          onChange={(e) => setLibPersonaMd(e.target.value)}
                        />
                      </label>
                      <div className="flex justify-end gap-1.5">
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => {
                            setEditingPersonaName(null);
                            setShowNewPersonaForm(false);
                          }}
                        >
                          Cancel
                        </Button>
                        <Button
                          size="sm"
                          variant="primary"
                          disabled={
                            libBusy ||
                            (!editingPersonaName && !libPersonaName.trim()) ||
                            !libPersonaMd.trim()
                          }
                          onClick={() => void handleUpsertLibraryPersona()}
                        >
                          {libBusy ? "Saving…" : "Save Persona"}
                        </Button>
                      </div>
                    </div>
                  )}

                  <div className="space-y-2">
                    {agents.map((persona) => (
                      <div
                        key={`${persona.project_id ?? "global"}:${persona.name}`}
                        className="rounded-lg border border-zinc-800/90 bg-zinc-950/70 p-2.5"
                      >
                        <div className="flex items-start justify-between gap-2">
                          <div className="min-w-0">
                            <div className="flex items-center gap-1.5">
                              <span className="truncate font-mono text-xs font-semibold text-zinc-100">
                                @{persona.name}
                              </span>
                              <Badge text={persona.role} />
                              {persona.project_id && (
                                <Badge
                                  text="project"
                                  color="bg-indigo-950/80 text-indigo-300 border border-indigo-800/60"
                                />
                              )}
                            </div>
                            <p className="mt-1 line-clamp-2 font-mono text-[11px] text-zinc-400">
                              {persona.persona_md}
                            </p>
                          </div>
                        </div>

                        <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
                          <Button
                            size="sm"
                            variant="primary"
                            onClick={() => handleAddNode(persona)}
                          >
                            Place on Canvas
                          </Button>
                          <Button
                            size="sm"
                            onClick={() => {
                              setShowNewPersonaForm(false);
                              setEditingPersonaName(persona.name);
                              setLibPersonaRole(persona.role);
                              setLibPersonaMd(persona.persona_md);
                            }}
                          >
                            Edit
                          </Button>
                          <Button
                            size="sm"
                            variant="danger"
                            disabled={libBusy}
                            onClick={() =>
                              void handleDeleteLibraryPersona(persona)
                            }
                          >
                            {persona.project_id ? "Delete" : "Reset"}
                          </Button>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              ) : inspectorTab === "knowledge" && projectId ? (
                <KnowledgePanel projectId={projectId} agentNames={agents.map((a) => a.name)} />
              ) : inspectorTab === "history" && projectId ? (
                <div className="space-y-4">
                  {!hasFlowReview(graph) ? (
                    <div className="space-y-2 rounded-lg border border-amber-800/60 bg-amber-950/30 p-2.5 text-[11px] text-amber-200">
                      <p>
                        This flow has no Flow Review step, so nothing ever proposes a change to
                        it. With one, after each finished task it judges whether the flow still
                        fits and proposes a change for you to decide.
                      </p>
                      <Button
                        size="sm"
                        onClick={() => {
                          updateGraph((prev) => withFlowReviewStep(prev));
                          setInspectorTab("inspector");
                        }}
                      >
                        Add a Flow Review step
                      </Button>
                    </div>
                  ) : (
                    <p className="text-[11px] leading-relaxed text-zinc-500">
                      After each finished task, this flow's Flow Review step judges whether the
                      flow still fits. It keeps the flow unless the tasks show a change matters;
                      a change it proposes waits here for your decision.
                    </p>
                  )}

                  <div className="space-y-2">
                    <span className="text-xs font-semibold text-zinc-300">
                      Waiting for your decision
                    </span>
                    {dirty && proposals.length > 0 && (
                      <p className="text-[11px] text-amber-300/90">
                        Approving replaces the unsaved changes on the canvas.
                      </p>
                    )}
                    {proposals.length === 0 ? (
                      <p className="text-[11px] text-zinc-500">
                        Nothing is waiting. Tasks run on the flow exactly as drawn.
                      </p>
                    ) : (
                      proposals.map((proposal) => {
                        const why = proposal.reason;
                        const since = assessmentsOf(flowReviews, proposal.id);
                        const reasonId = `decision-reason-${proposal.id}`;
                        return (
                          <div
                            key={proposal.id}
                            className="space-y-2 rounded-lg border border-amber-800/60 bg-zinc-950/70 p-2.5"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <Badge
                                text="Proposed change"
                                color="bg-amber-950/80 text-amber-300 border border-amber-800/70"
                              />
                              <span
                                className="text-[11px] text-zinc-500"
                                title={proposal.created_at}
                              >
                                {fmtRelative(proposal.created_at)}
                                {why.task_id ? ` · after task ${why.task_id.slice(0, 8)}` : ""}
                              </span>
                            </div>
                            {why.summary && (
                              <p className="text-xs leading-relaxed text-zinc-200">{why.summary}</p>
                            )}
                            {(why.changes ?? []).length > 0 && (
                              <div>
                                <p className="text-[11px] font-medium text-zinc-400">
                                  What changes
                                </p>
                                <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-zinc-300">
                                  {(why.changes ?? []).map((change, idx) => (
                                    <li key={idx}>{change}</li>
                                  ))}
                                </ul>
                              </div>
                            )}
                            {(why.evidence ?? []).length > 0 && (
                              <div>
                                <p className="text-[11px] font-medium text-zinc-400">
                                  Evidence
                                  {why.tasks_seen ? ` (from the last ${why.tasks_seen} tasks)` : ""}
                                </p>
                                <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-zinc-400">
                                  {(why.evidence ?? []).map((item, idx) => (
                                    <li key={idx}>{item}</li>
                                  ))}
                                </ul>
                              </div>
                            )}
                            {(why.missing ?? []).length > 0 && (
                              <div>
                                <p className="text-[11px] font-medium text-zinc-400">
                                  It also says the team lacks
                                </p>
                                <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-zinc-400">
                                  {(why.missing ?? []).map((m, idx) => (
                                    <li key={idx}>
                                      {m.what}
                                      {m.reason ? ` — ${m.reason}` : ""}
                                    </li>
                                  ))}
                                </ul>
                              </div>
                            )}
                            <p className="text-[11px] text-sky-300/90">{assessmentText(since)}</p>
                            <label htmlFor={reasonId} className="block">
                              <span className="mb-1 block text-[11px] text-zinc-400">
                                Your reason (optional, kept with the decision)
                              </span>
                              <textarea
                                id={reasonId}
                                rows={2}
                                maxLength={2000}
                                className={`${input} text-xs`}
                                value={decisionReasons[proposal.id] ?? ""}
                                onChange={(e) =>
                                  setDecisionReasons((prev) => ({
                                    ...prev,
                                    [proposal.id]: e.target.value,
                                  }))
                                }
                              />
                            </label>
                            <p className="text-[11px] text-zinc-500">
                              {proposal.flow === MAIN_FLOW
                                ? "Approving records a version of this flow you can revert. "
                                : "Approving changes this named flow in place. "}
                              A rejected change is not proposed again on the flow as it is.
                            </p>
                            <div className="flex flex-wrap items-center gap-1.5">
                              <Button
                                size="sm"
                                variant="primary"
                                disabled={historyBusyId !== null}
                                onClick={() =>
                                  void runHistoryAction(proposal.id, (pid) =>
                                    api.decideWorkflowProposal(
                                      pid,
                                      proposal.id,
                                      "approve",
                                      decisionReasons[proposal.id]?.trim() || undefined,
                                    ),
                                  )
                                }
                              >
                                {historyBusyId === proposal.id ? "Working…" : "Approve and apply"}
                              </Button>
                              <Button
                                size="sm"
                                variant="danger"
                                disabled={historyBusyId !== null}
                                onClick={() =>
                                  void runHistoryAction(proposal.id, (pid) =>
                                    api.decideWorkflowProposal(
                                      pid,
                                      proposal.id,
                                      "reject",
                                      decisionReasons[proposal.id]?.trim() || undefined,
                                    ),
                                  )
                                }
                              >
                                Reject
                              </Button>
                            </div>
                          </div>
                        );
                      })
                    )}
                  </div>

                  <div className="space-y-2">
                    <span className="text-xs font-semibold text-zinc-300">Recent flow reviews</span>
                    {flowReviews.length === 0 ? (
                      <p className="text-[11px] text-zinc-500">
                        None yet: one appears after each finished task.
                      </p>
                    ) : (
                      <ul className="space-y-1.5">
                        {flowReviews.slice(0, 10).map((review) => (
                          <li
                            key={review.id}
                            className="space-y-1 rounded-lg border border-zinc-800/90 bg-zinc-950/70 p-2"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <Badge
                                text={OUTCOME_LABELS[review.outcome]}
                                color={OUTCOME_COLORS[review.outcome]}
                              />
                              <span
                                className="text-[11px] text-zinc-500"
                                title={review.created_at}
                              >
                                {fmtRelative(review.created_at)}
                                {review.task_id ? ` · task ${review.task_id.slice(0, 8)}` : ""}
                              </span>
                            </div>
                            {review.summary && (
                              <p className="text-[11px] leading-relaxed text-zinc-300">
                                {review.summary}
                              </p>
                            )}
                            {review.outcome === "noted" && review.detail.assessment && (
                              <p className="text-[11px] text-sky-300/90">
                                On the proposal waiting then: this task{" "}
                                {review.detail.assessment === "neutral"
                                  ? "says nothing about it"
                                  : review.detail.assessment === "supports"
                                    ? "supports it"
                                    : "contradicts it"}
                                .
                              </p>
                            )}
                            {(review.detail.missing ?? []).length > 0 && (
                              <p className="text-[11px] text-zinc-400">
                                Says the team lacks:{" "}
                                {(review.detail.missing ?? []).map((m) => m.what).join("; ")}
                              </p>
                            )}
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>

                  {decidedProposals.length > 0 && (
                    <div className="space-y-2">
                      <span className="text-xs font-semibold text-zinc-300">Your decisions</span>
                      <ul className="space-y-1.5">
                        {decidedProposals.map((p) => (
                          <li
                            key={p.id}
                            className="space-y-1 rounded-lg border border-zinc-800/90 bg-zinc-950/70 p-2"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <Badge
                                text={p.state === "approved" ? "Approved" : "Rejected"}
                                color={
                                  p.state === "approved"
                                    ? "bg-emerald-950/80 text-emerald-300 border border-emerald-800/70"
                                    : "bg-zinc-800 text-zinc-300 border border-zinc-700"
                                }
                              />
                              <span
                                className="text-[11px] text-zinc-500"
                                title={p.decided_at ?? p.created_at}
                              >
                                {fmtRelative(p.decided_at ?? p.created_at)}
                              </span>
                            </div>
                            {p.reason.summary && (
                              <p className="text-[11px] text-zinc-300">{p.reason.summary}</p>
                            )}
                            {p.decision_reason && (
                              <p className="text-[11px] text-zinc-400">
                                Your reason: {p.decision_reason}
                              </p>
                            )}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}

                  <div className="space-y-2">
                    <span className="text-xs font-semibold text-zinc-300">Version history</span>
                    {flowName !== MAIN_FLOW ? (
                      <p className="text-[11px] text-zinc-500">
                        Only the main flow keeps versions; a named flow is changed in place.
                      </p>
                    ) : versions.length === 0 ? (
                      <p className="text-[11px] text-zinc-500">
                        No recorded changes yet. Every change to this flow is recorded here
                        and can be reverted.
                      </p>
                    ) : (
                      versions.map((version) => (
                        <div
                          key={version.id}
                          className="space-y-1.5 rounded-lg border border-zinc-800/90 bg-zinc-950/70 p-2.5"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <Badge
                              text={version.source}
                              color={VERSION_SOURCE_COLORS[version.source]}
                            />
                            <span
                              className="text-[11px] text-zinc-500"
                              title={version.created_at}
                            >
                              {fmtRelative(version.created_at)}
                            </span>
                          </div>
                          <p className="text-[11px] text-zinc-300">{version.reason || "—"}</p>
                          <div className="flex items-center justify-between gap-2">
                            <span className="truncate text-[11px] text-zinc-500">
                              {version.graph_after
                                ? `${version.graph_after.name} · ${version.graph_after.nodes.length} nodes`
                                : "Derived pipeline (agents policy)"}
                            </span>
                            <Button
                              size="sm"
                              disabled={historyBusyId !== null}
                              onClick={() =>
                                void runHistoryAction(version.id, (pid) =>
                                  api.revertWorkflowVersion(pid, version.id),
                                )
                              }
                              title="Restore the graph this version recorded, as a new version"
                            >
                              {historyBusyId === version.id ? "Working…" : "Revert"}
                            </Button>
                          </div>
                        </div>
                      ))
                    )}
                  </div>
                </div>
              ) : (
                <div className="space-y-3">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-zinc-300">
                      Global Store (Reusable across all repos)
                    </span>
                    <Button
                      size="sm"
                      variant="default"
                      onClick={() => void handlePublishWorkflowToStore()}
                    >
                      + Save Current Graph
                    </Button>
                  </div>

                  {storeItems.map((item) => (
                    <div
                      key={item.id}
                      className="space-y-2 rounded-lg border border-zinc-800/90 bg-zinc-950/70 p-2.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5 truncate">
                          <span className="truncate font-mono text-xs font-semibold text-zinc-100">
                            {item.name}
                          </span>
                          <Badge
                            text={item.kind}
                            color={
                              item.kind === "workflow"
                                ? "bg-indigo-950/80 text-indigo-300 border border-indigo-800/70"
                                : item.kind === "config_preset"
                                  ? "bg-emerald-950/80 text-emerald-300 border border-emerald-800/70"
                                  : "bg-zinc-800 text-zinc-300 border border-zinc-700"
                            }
                          />
                        </div>
                        {item.built_in && <Badge text="built-in" />}
                      </div>
                      <p className="text-[11px] text-zinc-400">{item.description}</p>
                      <div className="flex flex-wrap items-center gap-1.5 pt-1">
                        {item.kind === "workflow" && (
                          <Button
                            size="sm"
                            onClick={() =>
                              void replaceCanvas(
                                item.payload as unknown as WorkflowGraph,
                                `"${item.name}"`,
                              )
                            }
                          >
                            Load on Canvas
                          </Button>
                        )}
                        {projectId && (
                          <Button
                            size="sm"
                            variant="primary"
                            onClick={async () => {
                              if (!(await confirm(installQuestion(item)))) return;
                              try {
                                await api.installStoreItem(projectId, {
                                  item_id: item.id,
                                });
                                await loadAll();
                                toast("success", `Applied "${item.name}" to this project.`);
                              } catch (e) {
                                toast("error", `Could not apply "${item.name}": ${errorText(e)}`);
                              }
                            }}
                          >
                            Apply to Repo
                          </Button>
                        )}
                        {!item.built_in && (
                          <Button
                            size="sm"
                            variant="danger"
                            onClick={async () => {
                              const ok = await confirm({
                                title: `Delete "${item.name}" from the store?`,
                                body: (
                                  <p>
                                    Projects that applied it keep what they took. This cannot be
                                    undone.
                                  </p>
                                ),
                                confirmLabel: "Delete",
                                cancelLabel: "Keep it",
                                tone: "danger",
                              });
                              if (!ok) return;
                              try {
                                await api.deleteStoreItem(item.id);
                                setStoreItems((prev) =>
                                  prev.filter((x) => x.id !== item.id),
                                );
                              } catch (e) {
                                toast("error", `Could not delete "${item.name}": ${errorText(e)}`);
                              }
                            }}
                          >
                            Delete
                          </Button>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </aside>
        )}
      </div>
    </div>
  );
}
