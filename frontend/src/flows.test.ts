import { describe, expect, it } from "vitest";

import {
  type FlowList,
  flowErrorText,
  flowLabel,
  flowNameProblem,
  hasNamedFlows,
} from "./flows";
import type { WorkflowGraph } from "./types";

const list: FlowList = {
  default: "light",
  flows: [
    { name: "main", description: "", nodes: 12 },
    { name: "light", description: "docs", nodes: 4 },
  ],
};

describe("flows", () => {
  it("checks a new flow's name", () => {
    expect(flowNameProblem("", list)).toMatch(/name/);
    expect(flowNameProblem("Bad Name", list)).toMatch(/lowercase/);
    expect(flowNameProblem("main", list)).toMatch(/own workflow/);
    expect(flowNameProblem("light", list)).toMatch(/exists/);
    expect(flowNameProblem(" docs-only ", list)).toBeNull();
  });
  it("marks the default flow", () => {
    expect(flowLabel({ name: "light" }, list)).toBe("light (default)");
    expect(flowLabel({ name: "main" }, list)).toBe("main");
    expect(flowLabel({ name: "main" }, null)).toBe("main (default)");
  });
  it("shows a picker only with named flows", () => {
    expect(hasNamedFlows(list)).toBe(true);
    expect(hasNamedFlows({ default: "main", flows: [list.flows[0]] })).toBe(false);
    expect(hasNamedFlows(null)).toBe(false);
  });
});

describe("flowErrorText", () => {
  const graph = {
    name: "f",
    nodes: [
      { id: "developer", label: "Developer", kind: "developer" },
      { id: "architect", label: "Architect", kind: "reviewer" },
    ],
    edges: [{ id: "e1", source: "developer", target: "architect", condition: "always" }],
  } as unknown as WorkflowGraph;

  it("names the step of a refused main-flow save", () => {
    const detail = JSON.stringify([
      {
        loc: ["body", "workflow", "nodes", 1, "triggers"],
        msg: "Value error, '../x': a pattern stays inside the repository ('..' is refused)",
        type: "value_error",
      },
    ]);
    expect(flowErrorText(detail, graph)).toBe(
      "Not saved. Step “Architect”, triggers: '../x': a pattern stays inside the repository ('..' is refused)",
    );
  });

  it("names the step and link of a refused named-flow save", () => {
    const detail =
      "the flow's graph is not valid: nodes.1.triggers: Value error, bad one; edges.0: Value error, no such step";
    expect(flowErrorText(detail, graph)).toBe(
      "Not saved. Step “Architect”, triggers: Bad one. Link developer → architect: No such step.",
    );
  });

  it("leaves any other message as it is", () => {
    expect(flowErrorText("project not found", graph)).toBe("project not found");
    expect(flowErrorText("[1, 2]", null)).toBe("[1, 2]");
  });
});
