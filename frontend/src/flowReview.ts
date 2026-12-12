// A flow's review step as Agent Studio shows it: pure helpers, no React, no DOM.

import type {
  FlowReview,
  FlowReviewOutcome,
  WorkflowEdge,
  WorkflowGraph,
  WorkflowNode,
} from "./types";

export const FLOW_REVIEWER = "flow-reviewer";

/** Whether *graph* ends in an enabled flow review step. */
export function hasFlowReview(graph: WorkflowGraph | null): boolean {
  return Boolean(graph?.nodes.some((n) => n.kind === "flow_review" && n.enabled));
}

/** *graph* ending in a flow review step after its merge step (else its gate), as the built-in
 * flows end; unchanged when it has one. */
export function withFlowReviewStep(graph: WorkflowGraph): WorkflowGraph {
  if (graph.nodes.some((n) => n.kind === "flow_review")) return graph;
  const last =
    graph.nodes.find((n) => n.kind === "merge") ?? graph.nodes.find((n) => n.kind === "gate");
  const ids = new Set(graph.nodes.map((n) => n.id));
  let id = "flow-review";
  for (let i = 2; ids.has(id); i += 1) id = `flow-review-${i}`;
  const node: WorkflowNode = {
    id,
    label: "Flow Review",
    kind: "flow_review",
    agent: FLOW_REVIEWER,
    output_contract: "text",
    prompt_template: null,
    triggers: [],
    optional: false,
    enabled: true,
    position_x: last ? last.position_x + 240 : 1320,
    position_y: last ? last.position_y : 220,
  };
  const edges: WorkflowEdge[] = last
    ? [
        ...graph.edges,
        {
          id: `e-${last.id}-${id}`,
          source: last.id,
          target: id,
          condition: "always",
          max_iterations: 3,
          label: "after the task",
        },
      ]
    : graph.edges;
  return { ...graph, nodes: [...graph.nodes, node], edges };
}

/** What a flow review run concluded, in a few words. */
export const OUTCOME_LABELS: Record<FlowReviewOutcome, string> = {
  keep: "Kept the flow",
  proposed: "Proposed a change",
  noted: "Weighed a waiting proposal",
  suppressed: "Repeated a rejected change",
  unreadable: "Answer not readable",
  failed: "Did not run",
};

export type Assessments = {
  supports: number;
  contradicts: number;
  neutral: number;
};

/** How the reviews after *proposalId* was made judged it, from *reviews* (any order). */
export function assessmentsOf(reviews: FlowReview[], proposalId: string): Assessments {
  const out: Assessments = { supports: 0, contradicts: 0, neutral: 0 };
  for (const r of reviews) {
    if (r.proposal_id !== proposalId || r.outcome !== "noted") continue;
    const a = r.detail.assessment ?? "neutral";
    out[a] += 1;
  }
  return out;
}

/** The assessments as one sentence for the user. */
export function assessmentText(a: Assessments): string {
  const total = a.supports + a.contradicts + a.neutral;
  if (total === 0) return "No task has finished since it was proposed.";
  const parts = [
    a.supports ? `${a.supports} support${a.supports === 1 ? "s" : ""} it` : "",
    a.contradicts ? `${a.contradicts} contradict${a.contradicts === 1 ? "s" : ""} it` : "",
    a.neutral ? `${a.neutral} say${a.neutral === 1 ? "s" : ""} nothing about it` : "",
  ].filter(Boolean);
  const tasks = `${total} task${total === 1 ? "" : "s"} finished since it was proposed`;
  return `${tasks}: ${parts.join(", ")}.`;
}
