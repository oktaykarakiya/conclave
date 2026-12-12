// A project's knowledge items as the SPA shows and edits them: pure helpers, no React, no DOM.

export type KnowledgeItem = {
  project_id: string;
  name: string;
  title: string;
  body: string;
  agents: string[];
  status: "active" | "proposed";
  source: string;
  task_id: string | null;
  created_at: string;
  updated_at: string;
};

export type KnowledgeForm = { name: string; title: string; body: string; agents: string[] };

export const MAX_BODY_CHARS = 20_000;
const NAME_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;

export function emptyKnowledgeForm(): KnowledgeForm {
  return { name: "", title: "", body: "", agents: ["*"] };
}

export function knowledgeFormOf(item: KnowledgeItem): KnowledgeForm {
  return { name: item.name, title: item.title, body: item.body, agents: [...item.agents] };
}

/** A name for a new item from its title: lowercase, dashes, at most 64 characters. */
export function slugOf(title: string): string {
  return title
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 64)
    .replace(/-+$/g, "");
}

export function knowledgeBody(
  form: KnowledgeForm,
  creating: boolean,
): { body: Record<string, unknown> } | { error: string } {
  const name = form.name.trim();
  if (creating && !NAME_RE.test(name))
    return { error: "The name is lowercase letters, digits, - and _ (at most 64)." };
  if (!form.title.trim()) return { error: "Give the item a title." };
  if (!form.body.trim()) return { error: "Write what the agents should know." };
  if (form.body.length > MAX_BODY_CHARS)
    return { error: `An item holds at most ${MAX_BODY_CHARS} characters; split it.` };
  if (form.agents.length === 0) return { error: "Choose the agents it is for, or every agent." };
  const body: Record<string, unknown> = {
    title: form.title.trim(),
    body: form.body,
    agents: form.agents.includes("*") ? ["*"] : form.agents,
  };
  if (creating) body.name = name;
  return { body };
}

/** Who an item is for, as the list shows it. */
export function agentsLabel(agents: string[]): string {
  if (agents.includes("*")) return "Every agent";
  return agents.join(", ");
}

/** Toggle *agent* in a form's agents: "*" stands alone; ticking an agent leaves "every". */
export function toggleAgent(agents: string[], agent: string): string[] {
  if (agent === "*") return agents.includes("*") ? [] : ["*"];
  const named = agents.filter((a) => a !== "*");
  return named.includes(agent) ? named.filter((a) => a !== agent) : [...named, agent];
}
