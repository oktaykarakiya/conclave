// A project's flows (main and named ones) as the SPA shows and edits them: pure helpers, no
// React, no DOM.

import type { WorkflowGraph } from "./types";

export const MAIN_FLOW = "main";
const NAME_RE = /^[a-z0-9][a-z0-9_-]{0,47}$/;

export type FlowSummary = {
  name: string;
  description: string;
  nodes: number;
  updated_at?: string;
};

export type FlowList = { default: string; flows: FlowSummary[] };

export type FlowDetail = {
  name: string;
  description: string;
  default: boolean;
  graph: WorkflowGraph;
};

/** Why *name* cannot name a new flow of *list*, or null. */
export function flowNameProblem(name: string, list: FlowList | null): string | null {
  const clean = name.trim();
  if (!clean) return "Give the new flow a name.";
  if (!NAME_RE.test(clean))
    return "A flow name is lowercase letters, digits, - and _, starting with a letter or digit.";
  if (clean === MAIN_FLOW) return "main is the project's own workflow: choose another name.";
  if (list?.flows.some((f) => f.name === clean)) return `A flow named ${clean} exists.`;
  return null;
}

/** The label of *flow* in a picker: its name, marked when it is *list*'s default. */
export function flowLabel(flow: Pick<FlowSummary, "name">, list: FlowList | null): string {
  const isDefault = (list?.default ?? MAIN_FLOW) === flow.name;
  return isDefault ? `${flow.name} (default)` : flow.name;
}

/** Whether a picker is worth showing: only with more than main. */
export function hasNamedFlows(list: FlowList | null): boolean {
  return (list?.flows.length ?? 0) > 1;
}
