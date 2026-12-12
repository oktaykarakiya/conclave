import { describe, expect, it } from "vitest";

import {
  agentsLabel,
  emptyKnowledgeForm,
  knowledgeBody,
  slugOf,
  toggleAgent,
} from "./knowledge";

describe("knowledge", () => {
  it("names an item from its title", () => {
    expect(slugOf("How to run the SAP tests!")).toBe("how-to-run-the-sap-tests");
    expect(slugOf("  Ünïcode  ")).toBe("unicode");
  });
  it("builds a body and refuses what does not fit", () => {
    const form = { ...emptyKnowledgeForm(), name: "conv", title: " Conventions ", body: "Tabs." };
    expect(knowledgeBody(form, true)).toEqual({
      body: { name: "conv", title: "Conventions", body: "Tabs.", agents: ["*"] },
    });
    expect(knowledgeBody({ ...form, name: "Bad" }, true)).toHaveProperty("error");
    expect(knowledgeBody({ ...form, title: "" }, true)).toHaveProperty("error");
    expect(knowledgeBody({ ...form, body: " " }, true)).toHaveProperty("error");
    expect(knowledgeBody({ ...form, agents: [] }, true)).toHaveProperty("error");
    expect(knowledgeBody({ ...form, body: "x".repeat(20_001) }, true)).toHaveProperty("error");
    expect(knowledgeBody({ ...form, name: "Bad" }, false)).toEqual({
      body: { title: "Conventions", body: "Tabs.", agents: ["*"] },
    });
  });
  it("toggles every agent and named ones", () => {
    expect(toggleAgent(["*"], "developer")).toEqual(["developer"]);
    expect(toggleAgent(["developer"], "reviewer")).toEqual(["developer", "reviewer"]);
    expect(toggleAgent(["developer"], "developer")).toEqual([]);
    expect(toggleAgent(["developer"], "*")).toEqual(["*"]);
    expect(agentsLabel(["*"])).toBe("Every agent");
    expect(agentsLabel(["developer", "tester"])).toBe("developer, tester");
  });
});
