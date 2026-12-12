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

/** Where a refused graph's problem is, in the words of the editor: a node is the step of that
 * label, an edge the link between its two steps; any other place stays as the server named it. */
function placeOf(loc: (string | number)[], graph: WorkflowGraph | null): string {
  const [kind, index, ...rest] = loc;
  const field = rest.join(".");
  if (kind === "nodes" && typeof index === "number") {
    const node = graph?.nodes[index];
    const step = node ? `Step “${node.label || node.id}”` : `Step ${index + 1}`;
    return field ? `${step}, ${field}` : step;
  }
  if (kind === "edges" && typeof index === "number") {
    const edge = graph?.edges[index];
    const link = edge ? `Link ${edge.source} → ${edge.target}` : `Link ${index + 1}`;
    return field ? `${link}, ${field}` : link;
  }
  return loc.join(".");
}

function sentence(msg: string): string {
  const text = msg.replace(/^Value error, /, "").trim();
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** A refused flow save as sentences naming the steps: the main flow's 422 list
 * (`loc` ["body", "workflow", "nodes", 0, "triggers"]) and a named flow's
 * "the flow's graph is not valid: nodes.0.triggers: …; …" both become
 * "Not saved. Step “Architect”, triggers: …". Any other message stays as it is. Pure. */
export function flowErrorText(message: string, graph: WorkflowGraph | null): string {
  const lines: string[] = [];
  try {
    const parsed: unknown = JSON.parse(message);
    if (Array.isArray(parsed)) {
      for (const item of parsed) {
        if (!item || typeof item !== "object" || !("msg" in item)) continue;
        const raw = "loc" in item && Array.isArray(item.loc) ? (item.loc as unknown[]) : [];
        const loc = raw
          .filter((p): p is string | number => typeof p === "string" || typeof p === "number")
          .filter((p) => p !== "body" && p !== "workflow");
        const where = loc.length ? placeOf(loc, graph) : "";
        const text = sentence(String(item.msg));
        lines.push(where ? `${where}: ${text}` : text);
      }
    }
  } catch {
    const prefix = "the flow's graph is not valid: ";
    if (message.startsWith(prefix)) {
      for (const part of message.slice(prefix.length).split("; ")) {
        const m = /^((?:nodes|edges)\.\d+(?:\.[\w]+)*): (.*)$/s.exec(part);
        if (!m) {
          lines.push(sentence(part));
          continue;
        }
        const loc = m[1].split(".").map((p) => (/^\d+$/.test(p) ? Number(p) : p));
        lines.push(`${placeOf(loc, graph)}: ${sentence(m[2])}`);
      }
    }
  }
  if (!lines.length) return message;
  return `Not saved. ${lines.map((l) => (/[.!?)]$/.test(l) ? l : `${l}.`)).join(" ")}`;
}
