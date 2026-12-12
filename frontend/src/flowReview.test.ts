import { describe, expect, it } from "vitest";

import { assessmentText, assessmentsOf, hasFlowReview, withFlowReviewStep } from "./flowReview";
import type { FlowReview, WorkflowGraph } from "./types";

const node = (id: string, kind: string, x = 0) => ({
  id,
  label: id,
  kind,
  agent: null,
  output_contract: "text",
  prompt_template: null,
  triggers: [],
  optional: false,
  enabled: true,
  position_x: x,
  position_y: 220,
});

const graph = {
  version: 1,
  name: "f",
  description: "",
  template_id: null,
  parallel_reviewers: false,
  nodes: [node("developer", "developer", 300), node("gate", "gate", 840), node("merge", "merge", 1080)],
  edges: [],
} as unknown as WorkflowGraph;

describe("withFlowReviewStep", () => {
  it("ends the flow in a review step after merge", () => {
    const g = withFlowReviewStep(graph);
    const added = g.nodes.at(-1);
    expect(added?.kind).toBe("flow_review");
    expect(added?.agent).toBe("flow-reviewer");
    expect(added?.position_x).toBe(1320);
    expect(g.edges).toEqual([expect.objectContaining({ source: "merge", target: "flow-review" })]);
    expect(hasFlowReview(g)).toBe(true);
    expect(hasFlowReview(graph)).toBe(false);
  });

  it("leaves a flow that has one as it is", () => {
    const g = withFlowReviewStep(graph);
    expect(withFlowReviewStep(g)).toBe(g);
  });
});

describe("assessments", () => {
  const review = (proposal_id: string, assessment?: "supports" | "contradicts" | "neutral") =>
    ({ proposal_id, outcome: "noted", detail: { assessment } }) as unknown as FlowReview;

  it("counts the reviews that assessed one proposal", () => {
    const rs = [review("p1", "supports"), review("p1", "supports"), review("p1", "contradicts"), review("p2", "supports")];
    const a = assessmentsOf(rs, "p1");
    expect(a).toEqual({ supports: 2, contradicts: 1, neutral: 0 });
    expect(assessmentText(a)).toBe("3 tasks finished since it was proposed: 2 support it, 1 contradicts it.");
  });

  it("says when none has", () => {
    expect(assessmentText(assessmentsOf([], "p1"))).toBe("No task has finished since it was proposed.");
  });
});
