// Agent Studio → Knowledge: what the project's agents know (each item for every agent or those
// named), and the post-mortem's proposed lessons waiting for the operator's decision.

import { useCallback, useEffect, useId, useRef, useState } from "react";
import { api } from "../api";
import {
  type KnowledgeForm,
  type KnowledgeItem,
  MAX_BODY_CHARS,
  agentsLabel,
  emptyKnowledgeForm,
  knowledgeBody,
  knowledgeFormOf,
  slugOf,
  toggleAgent,
} from "../knowledge";
import { readableError } from "../modelProviders";
import { Badge, Button, Spinner, input } from "../ui";

type Editing = { mode: "create" } | { mode: "edit"; name: string } | null;

function errorText(e: unknown): string {
  return readableError(e instanceof Error ? e.message : String(e));
}

export function KnowledgePanel({
  projectId,
  agentNames,
}: {
  projectId: string;
  agentNames: string[];
}) {
  const uid = useId();
  const [items, setItems] = useState<KnowledgeItem[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState<Editing>(null);
  const [form, setForm] = useState<KnowledgeForm>(emptyKnowledgeForm);
  const [nameTouched, setNameTouched] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [rowError, setRowError] = useState<{ name: string; text: string } | null>(null);
  const [confirm, setConfirm] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      setItems(await api.listKnowledge(projectId));
    } catch (e) {
      setLoadError(errorText(e));
    }
  }, [projectId]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (editing) heading.current?.focus();
  }, [editing]);

  function start(next: Editing, values: KnowledgeForm) {
    setForm(values);
    setNameTouched(next?.mode === "edit");
    setFormError(null);
    setNotice(null);
    setEditing(next);
  }

  async function save() {
    if (!editing) return;
    const creating = editing.mode === "create";
    const out = knowledgeBody(form, creating);
    if ("error" in out) {
      setFormError(out.error);
      return;
    }
    setBusy("form");
    setFormError(null);
    try {
      const saved = creating
        ? await api.createKnowledge(projectId, out.body)
        : await api.updateKnowledge(projectId, editing.name, out.body);
      setEditing(null);
      setNotice(
        `${creating ? "Added" : "Saved"} ${saved.title}, for ${agentsLabel(saved.agents).toLowerCase()}, from the next step on.`,
      );
      await load();
    } catch (e) {
      setFormError(errorText(e));
    } finally {
      setBusy(null);
    }
  }

  async function act(name: string, action: () => Promise<unknown>, done: string) {
    setBusy(name);
    setRowError(null);
    try {
      await action();
      setConfirm(null);
      setNotice(done);
      await load();
    } catch (e) {
      setRowError({ name, text: errorText(e) });
    } finally {
      setBusy(null);
    }
  }

  const proposed = (items ?? []).filter((i) => i.status === "proposed");
  const active = (items ?? []).filter((i) => i.status === "active");
  const choices = ["*", ...agentNames.filter((a) => a !== "*")];

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <p className="min-w-0 flex-1 text-[11px] text-zinc-400">
          What the project's agents should know: each item reaches every step of its agents, in
          full. A step can add more for itself (select it, then Step knowledge).
        </p>
        {!editing && (
          <Button size="sm" variant="primary" onClick={() => start({ mode: "create" }, emptyKnowledgeForm())}>
            Add knowledge
          </Button>
        )}
      </div>
      {loadError && (
        <p role="alert" className="text-xs text-rose-300">
          Could not load the knowledge: {loadError}
        </p>
      )}
      <p role="status" aria-live="polite" className="text-xs text-emerald-300 empty:hidden">
        {notice}
      </p>
      {items === null && !loadError && (
        <div className="flex items-center gap-2 text-xs text-zinc-400">
          <Spinner size={12} /> Loading knowledge…
        </div>
      )}

      {editing && (
        <form
          className="space-y-2.5 rounded-lg border border-indigo-900/60 bg-zinc-950/70 p-2.5"
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <h3 ref={heading} tabIndex={-1} className="text-xs font-semibold text-zinc-200 outline-none">
            {editing.mode === "create" ? "Add knowledge" : `Edit ${form.title || editing.name}`}
          </h3>
          <label className="block space-y-1">
            <span className="block text-[11px] text-zinc-400">Title</span>
            <input
              className={`${input} text-xs`}
              value={form.title}
              onChange={(e) =>
                setForm({
                  ...form,
                  title: e.target.value,
                  name: nameTouched ? form.name : slugOf(e.target.value),
                })
              }
              placeholder="How to run the tests"
            />
          </label>
          {editing.mode === "create" && (
            <label className="block space-y-1">
              <span className="block text-[11px] text-zinc-400">Name (its file in .conclave/knowledge/)</span>
              <input
                className={`${input} font-mono text-xs`}
                value={form.name}
                onChange={(e) => {
                  setNameTouched(true);
                  setForm({ ...form, name: e.target.value });
                }}
                autoComplete="off"
                spellCheck={false}
              />
            </label>
          )}
          <label className="block space-y-1">
            <span className="flex justify-between text-[11px] text-zinc-400">
              <span>What the agents should know (Markdown)</span>
              <span className={form.body.length > MAX_BODY_CHARS ? "text-rose-300" : ""}>
                {form.body.length}/{MAX_BODY_CHARS}
              </span>
            </span>
            <textarea
              rows={8}
              className={`${input} font-mono text-xs leading-relaxed`}
              value={form.body}
              onChange={(e) => setForm({ ...form, body: e.target.value })}
              placeholder={"Run the tests with `make test`; they need LANG=C."}
            />
          </label>
          <fieldset className="space-y-1">
            <legend className="text-[11px] text-zinc-400">For</legend>
            <div className="flex flex-wrap gap-x-3 gap-y-0.5">
              {choices.map((agent) => (
                <label
                  key={agent}
                  className="inline-flex min-h-[28px] items-center gap-1.5 text-xs text-zinc-300"
                >
                  <input
                    type="checkbox"
                    checked={agent === "*" ? form.agents.includes("*") : form.agents.includes(agent)}
                    onChange={() => setForm({ ...form, agents: toggleAgent(form.agents, agent) })}
                  />
                  {agent === "*" ? "Every agent" : agent}
                </label>
              ))}
            </div>
          </fieldset>
          {formError && (
            <p role="alert" className="text-xs text-rose-300">
              {formError}
            </p>
          )}
          <div className="flex gap-1.5">
            <Button type="submit" size="sm" variant="primary" disabled={busy === "form"}>
              {busy === "form" ? "Saving…" : editing.mode === "create" ? "Add knowledge" : "Save"}
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setEditing(null)}>
              Cancel
            </Button>
          </div>
        </form>
      )}

      {proposed.length > 0 && (
        <section aria-labelledby={`${uid}-proposed`} className="space-y-2">
          <h3 id={`${uid}-proposed`} className="text-xs font-semibold text-amber-200">
            Proposed ({proposed.length}): no agent gets these until you approve them
          </h3>
          <ul className="space-y-2">
            {proposed.map((item) => (
              <li
                key={item.name}
                className="space-y-1.5 rounded-lg border border-amber-800/60 bg-amber-950/20 px-2.5 py-2"
              >
                <div className="text-xs font-medium text-zinc-100">{item.title}</div>
                <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px] text-zinc-300">
                  {item.body}
                </pre>
                <div className="flex flex-wrap items-center gap-1.5">
                  <Button
                    size="sm"
                    variant="primary"
                    disabled={busy !== null}
                    onClick={() =>
                      void act(
                        item.name,
                        () => api.approveKnowledge(projectId, item.name),
                        `Approved ${item.title}.`,
                      )
                    }
                  >
                    Approve
                  </Button>
                  <Button
                    size="sm"
                    disabled={busy !== null}
                    onClick={() => start({ mode: "edit", name: item.name }, knowledgeFormOf(item))}
                  >
                    Edit first
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={busy !== null}
                    onClick={() =>
                      void act(
                        item.name,
                        () => api.deleteKnowledge(projectId, item.name),
                        `Rejected ${item.title}.`,
                      )
                    }
                  >
                    Reject
                  </Button>
                  {rowError?.name === item.name && (
                    <span role="alert" className="text-xs text-rose-300">
                      {rowError.text}
                    </span>
                  )}
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}

      {items !== null && active.length === 0 && !editing && (
        <p className="rounded-lg border border-dashed border-zinc-800 px-3 py-4 text-center text-xs text-zinc-400">
          No knowledge yet. The agents know the repository's rule files (AGENTS.md, CLAUDE.md)
          and what each task tells them.
        </p>
      )}
      {active.length > 0 && (
        <ul className="space-y-2" aria-label="Knowledge">
          {active.map((item) => (
            <li
              key={item.name}
              className="space-y-1.5 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-2.5 py-2"
            >
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0 space-y-0.5">
                  <div className="text-xs font-medium text-zinc-100">{item.title}</div>
                  <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-zinc-400">
                    <Badge
                      text={agentsLabel(item.agents)}
                      color="bg-zinc-800 text-zinc-300 border border-zinc-700"
                    />
                    <span>{item.body.length} characters</span>
                    {item.source === "postmortem" && <span>from a post-mortem</span>}
                  </div>
                </div>
                <div className="flex shrink-0 gap-1.5">
                  <Button
                    size="sm"
                    disabled={Boolean(editing) || busy !== null}
                    onClick={() => start({ mode: "edit", name: item.name }, knowledgeFormOf(item))}
                  >
                    Edit
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={Boolean(editing) || busy !== null}
                    onClick={() => setConfirm(item.name)}
                  >
                    Delete
                  </Button>
                </div>
              </div>
              <p className="line-clamp-2 whitespace-pre-wrap break-words text-[11px] text-zinc-400">
                {item.body}
              </p>
              {confirm === item.name && (
                <div
                  role="alertdialog"
                  aria-label={`Delete ${item.title}`}
                  className="flex flex-wrap items-center gap-1.5 rounded-lg border border-rose-900/60 bg-rose-950/20 px-2.5 py-1.5 text-xs text-rose-100"
                >
                  <span>Delete {item.title}? Its agents stop getting it.</span>
                  <Button
                    size="sm"
                    variant="danger"
                    onClick={() =>
                      void act(
                        item.name,
                        () => api.deleteKnowledge(projectId, item.name),
                        `Deleted ${item.title}.`,
                      )
                    }
                  >
                    Delete
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => setConfirm(null)}>
                    Keep it
                  </Button>
                </div>
              )}
              {rowError?.name === item.name && (
                <p role="alert" className="text-xs text-rose-300">
                  {rowError.text}
                </p>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** The node inspector's "Step knowledge": items this step adds for its own dispatch. */
export function StepKnowledge({
  projectId,
  value,
  onChange,
}: {
  projectId: string;
  value: string[];
  onChange: (next: string[]) => void;
}) {
  const uid = useId();
  const [items, setItems] = useState<KnowledgeItem[] | null>(null);

  useEffect(() => {
    let live = true;
    api.listKnowledge(projectId, "active").then(
      (list) => live && setItems(list),
      () => live && setItems([]),
    );
    return () => {
      live = false;
    };
  }, [projectId]);

  const known = new Set((items ?? []).map((i) => i.name));
  const missing = value.filter((n) => items !== null && !known.has(n));

  return (
    <div role="group" aria-labelledby={`${uid}-step`} className="space-y-1">
      <span id={`${uid}-step`} className="block text-[11px] font-medium text-zinc-400">
        Step knowledge (added for this step only)
      </span>
      {items !== null && items.length === 0 ? (
        <p className="text-[11px] text-zinc-500">No knowledge yet: add some in the Knowledge tab.</p>
      ) : (
        <div className="flex flex-wrap gap-x-3 gap-y-0.5">
          {(items ?? []).map((item) => (
            <label key={item.name} className="inline-flex min-h-[28px] items-center gap-1.5 text-xs text-zinc-300">
              <input
                type="checkbox"
                checked={value.includes(item.name)}
                onChange={() =>
                  onChange(
                    value.includes(item.name)
                      ? value.filter((n) => n !== item.name)
                      : [...value, item.name],
                  )
                }
              />
              {item.title}
            </label>
          ))}
          {missing.map((name) => (
            <label key={name} className="inline-flex min-h-[28px] items-center gap-1.5 text-xs text-amber-300">
              <input
                type="checkbox"
                checked
                onChange={() => onChange(value.filter((n) => n !== name))}
              />
              {name} (deleted)
            </label>
          ))}
        </div>
      )}
    </div>
  );
}
