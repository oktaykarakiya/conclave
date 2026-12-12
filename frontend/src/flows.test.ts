import { describe, expect, it } from "vitest";

import { type FlowList, flowLabel, flowNameProblem, hasNamedFlows } from "./flows";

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
