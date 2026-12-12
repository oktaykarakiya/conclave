// Settings → Model providers: the registry of OpenAI-compatible endpoints opencode workers use
// (opencode/<provider>/<model>). Daemon-wide. A key goes in and never comes back: the card only
// says whether one is stored.

import { useCallback, useEffect, useId, useRef, useState } from "react";
import { api } from "../api";
import {
  EFFORT_LEVELS,
  KEY_HOST_CHANGED,
  emptyForm,
  emptyModelRow,
  fmtContext,
  fmtOffpeak,
  fmtPrice,
  formOf,
  keyFollowsNewHost,
  modelRef,
  providerBody,
  readableError,
  type ProviderForm,
} from "../modelProviders";
import type { ModelProvider, ProviderCheck } from "../types";
import { Badge, Button, Card, Spinner, input } from "../ui";

type Editing = { mode: "create" } | { mode: "edit"; name: string } | null;

// The shared field style without its full width, for fields inside a sentence.
const inlineInput = input.replace("w-full", "").trim();

export function ModelProviders() {
  const [providers, setProviders] = useState<ModelProvider[] | null>(null);
  const [opencodeFound, setOpencodeFound] = useState<boolean | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState<Editing>(null);
  const [form, setForm] = useState<ProviderForm>(emptyForm);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [checks, setChecks] = useState<Record<string, ProviderCheck | "running" | string>>({});
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const formHeading = useRef<HTMLHeadingElement>(null);
  const uid = useId();

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      const [list, catalog] = await Promise.all([
        api.listModelProviders(),
        api.listModels().catch(() => null),
      ]);
      setProviders(list);
      setOpencodeFound(catalog ? Boolean(catalog.engines?.available?.opencode) : null);
    } catch (e) {
      setLoadError(readableError(e instanceof Error ? e.message : String(e)));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (editing) formHeading.current?.focus();
  }, [editing]);

  function startCreate() {
    setForm(emptyForm());
    setFormError(null);
    setNotice(null);
    setEditing({ mode: "create" });
  }

  function startEdit(p: ModelProvider) {
    setForm(formOf(p));
    setFormError(null);
    setNotice(null);
    setEditing({ mode: "edit", name: p.name });
  }

  function toggleEffort(i: number, level: string) {
    setForm((f) => ({
      ...f,
      models: f.models.map((m, j) => {
        if (j !== i) return m;
        const has = (m.efforts ?? []).includes(level);
        return {
          ...m,
          efforts: has ? (m.efforts ?? []).filter((l) => l !== level) : [...(m.efforts ?? []), level],
        };
      }),
    }));
  }

  function setRow(
    i: number,
    field: "id" | "contextWindow" | "outputLimit" | "priceInput" | "priceCachedInput" | "priceOutput",
    value: string,
  ) {
    setForm((f) => ({
      ...f,
      models: f.models.map((m, j) => (j === i ? { ...m, [field]: value } : m)),
    }));
  }

  async function save() {
    if (!editing) return;
    const creating = editing.mode === "create";
    const out = providerBody(form, creating, creating ? undefined : stored);
    if ("error" in out) {
      setFormError(out.error);
      return;
    }
    setSaving(true);
    setFormError(null);
    try {
      const saved = creating
        ? await api.createModelProvider(out.body)
        : await api.updateModelProvider(editing.name, out.body);
      setEditing(null);
      setNotice(
        `${creating ? "Added" : "Saved"} ${saved.label || saved.name}. Agents can use ${modelRef(
          saved.name,
          saved.models[0]?.id ?? "<model>",
        )}.`,
      );
      setChecks((c) => {
        const next = { ...c };
        delete next[saved.name];
        return next;
      });
      await load();
    } catch (e) {
      setFormError(readableError(e instanceof Error ? e.message : String(e)));
    } finally {
      setSaving(false);
    }
  }

  async function runCheck(name: string) {
    setChecks((c) => ({ ...c, [name]: "running" }));
    try {
      const result = await api.checkModelProvider(name);
      setChecks((c) => ({ ...c, [name]: result }));
    } catch (e) {
      setChecks((c) => ({ ...c, [name]: readableError(e instanceof Error ? e.message : String(e)) }));
    }
  }

  async function remove(name: string) {
    setDeleteError(null);
    try {
      await api.deleteModelProvider(name);
      setConfirmDelete(null);
      setNotice(`Deleted ${name}.`);
      await load();
    } catch (e) {
      setDeleteError(readableError(e instanceof Error ? e.message : String(e)));
    }
  }

  const editingName = editing?.mode === "edit" ? editing.name : null;
  const stored = editingName ? providers?.find((p) => p.name === editingName) : undefined;

  return (
    <Card className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800/80 pb-3">
        <div className="min-w-0">
          <h2 className="text-sm font-semibold text-zinc-100">Model providers (all projects)</h2>
          <p className="text-xs text-zinc-400">
            OpenAI-compatible endpoints for opencode workers. Agents use a provider's model as{" "}
            <code className="font-mono text-zinc-300">opencode/&lt;provider&gt;/&lt;model&gt;</code>
            ; those workers always run in the worker sandbox.
          </p>
        </div>
        {!editing && (
          <Button variant="primary" size="sm" onClick={startCreate}>
            Add provider
          </Button>
        )}
      </div>

      {opencodeFound === false && (
        <p role="alert" className="rounded-lg border border-amber-800/70 bg-amber-950/40 px-3 py-2 text-xs text-amber-200">
          opencode was not found on this host, so these models are not offered yet. Install
          opencode 2 or later and set CONCLAVE_OPENCODE_BIN to it (or place it at
          engines/opencode/current/opencode in Conclave's home), then restart Conclave.
        </p>
      )}
      {loadError && (
        <p role="alert" className="text-xs text-rose-300">
          Could not load the providers: {loadError}
        </p>
      )}
      <p role="status" aria-live="polite" className="text-xs text-emerald-300 empty:hidden">
        {notice}
      </p>

      {providers === null && !loadError && (
        <div className="flex items-center gap-2 text-xs text-zinc-400">
          <Spinner size={12} /> Loading providers…
        </div>
      )}

      {providers !== null && providers.length === 0 && !editing && (
        <p className="rounded-lg border border-dashed border-zinc-800 px-3 py-4 text-center text-xs text-zinc-400">
          No providers yet. Add an OpenAI-compatible endpoint (vLLM, llama.cpp, a hosted API) to
          run agents with opencode.
        </p>
      )}

      {providers !== null && providers.length > 0 && (
        <ul className="space-y-2">
          {providers.map((p) => {
            const check = checks[p.name];
            return (
              <li
                key={p.name}
                className="space-y-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2"
              >
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0 space-y-0.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-medium text-zinc-100">{p.label || p.name}</span>
                      <code className="font-mono text-[11px] text-zinc-400">{p.name}</code>
                      <Badge
                        text={p.has_key ? "Key stored" : "No key"}
                        color={
                          p.has_key
                            ? "bg-emerald-950/70 text-emerald-300 border border-emerald-800/70"
                            : "bg-zinc-800 text-zinc-300 border border-zinc-700"
                        }
                      />
                    </div>
                    <div className="break-all font-mono text-[11px] text-zinc-400">{p.base_url}</div>
                  </div>
                  <div className="flex shrink-0 flex-wrap gap-1.5">
                    <Button
                      size="sm"
                      onClick={() => void runCheck(p.name)}
                      disabled={check === "running"}
                    >
                      {check === "running" ? "Checking…" : "Check connection"}
                    </Button>
                    <Button size="sm" onClick={() => startEdit(p)} disabled={Boolean(editing)}>
                      Edit
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => {
                        setDeleteError(null);
                        setConfirmDelete(p.name);
                      }}
                      disabled={Boolean(editing)}
                    >
                      Delete
                    </Button>
                  </div>
                </div>
                {fmtOffpeak(p) && (
                  <p className="text-[11px] text-zinc-400">Off-peak: {fmtOffpeak(p)}</p>
                )}
                <ul className="flex flex-wrap gap-1.5" aria-label={`Models of ${p.name}`}>
                  {p.models.map((m) => (
                    <li
                      key={m.id}
                      className="rounded-md border border-zinc-800 bg-zinc-900 px-2 py-0.5 font-mono text-[11px] text-zinc-300"
                    >
                      {m.id}
                      <span className="text-zinc-500"> · {fmtContext(m.context_window)}</span>
                      {fmtPrice(m) && <span className="text-zinc-500"> · {fmtPrice(m)}</span>}
                      {(m.efforts ?? []).length > 0 && (
                        <span className="text-zinc-500"> · effort {(m.efforts ?? []).join("/")}</span>
                      )}
                    </li>
                  ))}
                </ul>
                <CheckResult check={check} />
                {confirmDelete === p.name && (
                  <div
                    role="alertdialog"
                    aria-label={`Delete ${p.name}`}
                    className="space-y-2 rounded-lg border border-rose-900/60 bg-rose-950/20 px-3 py-2"
                  >
                    <p className="text-xs text-rose-100">
                      Delete {p.label || p.name} and its stored key? Settings that still use
                      its models must change first.
                    </p>
                    {deleteError && (
                      <p role="alert" className="text-xs text-rose-300">
                        {deleteError}
                      </p>
                    )}
                    <div className="flex gap-1.5">
                      <Button size="sm" variant="danger" onClick={() => void remove(p.name)}>
                        Delete provider
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => setConfirmDelete(null)}>
                        Keep it
                      </Button>
                    </div>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}

      {editing && (
        <form
          className="space-y-3 rounded-lg border border-indigo-900/60 bg-zinc-950/70 p-3"
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <h3 ref={formHeading} tabIndex={-1} className="text-xs font-semibold text-zinc-200 outline-none">
            {editing.mode === "create" ? "Add a model provider" : `Edit ${stored?.label || editingName}`}
          </h3>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            {editing.mode === "create" && (
              <label className="block space-y-1">
                <span className="text-xs font-medium text-zinc-300">Name</span>
                <input
                  className={`${input} font-mono`}
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                  placeholder="qwen"
                  autoComplete="off"
                  spellCheck={false}
                  required
                />
                <span className="block text-[11px] text-zinc-400">
                  Lowercase letters, digits and dashes. Agents name its models
                  opencode/{form.name.trim() || "<name>"}/&lt;model&gt;.
                </span>
              </label>
            )}
            <label
              className={`block space-y-1 ${editing.mode === "edit" ? "sm:col-span-2" : ""}`}
            >
              <span className="text-xs font-medium text-zinc-300">Label (optional)</span>
              <input
                className={input}
                value={form.label}
                onChange={(e) => setForm({ ...form, label: e.target.value })}
                placeholder="Qwen on my GPU server"
              />
            </label>
            <label className="block space-y-1 sm:col-span-2">
              <span className="text-xs font-medium text-zinc-300">Base URL</span>
              <input
                className={`${input} font-mono`}
                value={form.baseUrl}
                onChange={(e) => setForm({ ...form, baseUrl: e.target.value })}
                placeholder="https://example.com/v1"
                inputMode="url"
                autoComplete="off"
                spellCheck={false}
                required
              />
              <span className="block text-[11px] text-zinc-400">
                An OpenAI-compatible chat completions endpoint, up to /v1.
              </span>
            </label>
          </div>

          <fieldset className="space-y-2">
            <legend className="text-xs font-medium text-zinc-300">Models</legend>
            <div className="hidden grid-cols-[minmax(0,1fr)_8rem_8rem_auto] gap-2 text-[11px] text-zinc-400 sm:grid">
              <span id={`${uid}-id`}>Model id at the provider</span>
              <span id={`${uid}-ctx`}>Context window</span>
              <span id={`${uid}-out`}>Output limit</span>
              <span className="w-16" />
            </div>
            {form.models.map((m, i) => (
              <div
                key={i}
                className="grid grid-cols-2 items-end gap-2 sm:items-center rounded-lg border border-zinc-800/70 p-2 sm:grid-cols-[minmax(0,1fr)_8rem_8rem_auto] sm:border-0 sm:p-0"
              >
                <label className="col-span-2 block space-y-1 sm:col-span-1">
                  <span className="block text-[11px] text-zinc-400 sm:hidden">Model id</span>
                  <input
                    className={`${input} font-mono`}
                    value={m.id}
                    onChange={(e) => setRow(i, "id", e.target.value)}
                    placeholder="qwen3.8-27b"
                    aria-label={`Model ${i + 1} id`}
                    autoComplete="off"
                    spellCheck={false}
                  />
                </label>
                <label className="block space-y-1">
                  <span className="block text-[11px] text-zinc-400 sm:hidden">Context window</span>
                  <input
                    className={input}
                    value={m.contextWindow}
                    onChange={(e) => setRow(i, "contextWindow", e.target.value)}
                    inputMode="numeric"
                    aria-label={`Model ${i + 1} context window (tokens)`}
                    placeholder="131072"
                  />
                </label>
                <label className="block space-y-1">
                  <span className="block text-[11px] text-zinc-400 sm:hidden">Output limit</span>
                  <input
                    className={input}
                    value={m.outputLimit}
                    onChange={(e) => setRow(i, "outputLimit", e.target.value)}
                    inputMode="numeric"
                    aria-label={`Model ${i + 1} output limit (tokens, optional)`}
                    placeholder="optional"
                  />
                </label>
                <div className="col-span-2 grid grid-cols-3 gap-2 sm:order-last sm:col-span-4 sm:grid-cols-[repeat(3,8rem)_minmax(0,1fr)] sm:items-end">
                  {(
                    [
                      ["priceInput", "Input $/1M", "price per million input tokens on a cache miss", "0.30"],
                      ["priceCachedInput", "Cached $/1M", "price per million input tokens read from the cache", "0.006"],
                      ["priceOutput", "Output $/1M", "price per million output tokens", "1.20"],
                    ] as const
                  ).map(([field, label, aria, ph]) => (
                    <label key={field} className="block space-y-1">
                      <span className="block text-[11px] text-zinc-400">{label}</span>
                      <input
                        className={input}
                        value={m[field] ?? ""}
                        onChange={(e) => setRow(i, field, e.target.value)}
                        inputMode="decimal"
                        aria-label={`Model ${i + 1} ${aria} (US dollars, optional)`}
                        placeholder={ph}
                      />
                    </label>
                  ))}
                  <fieldset className="col-span-3 space-y-1 sm:col-span-1">
                    <legend className="text-[11px] text-zinc-400">
                      Effort levels it accepts
                    </legend>
                    <div className="flex flex-wrap gap-1">
                      {EFFORT_LEVELS.map((level) => {
                        const on = (m.efforts ?? []).includes(level);
                        return (
                          <button
                            key={level}
                            type="button"
                            aria-pressed={on}
                            aria-label={`Model ${i + 1} accepts effort ${level}`}
                            onClick={() => toggleEffort(i, level)}
                            className={`rounded-md border px-2 py-1 text-[11px] focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500 ${
                              on
                                ? "border-indigo-500/70 bg-indigo-500/15 text-indigo-200"
                                : "border-zinc-700 text-zinc-400 hover:text-zinc-200"
                            }`}
                          >
                            {level}
                          </button>
                        );
                      })}
                    </div>
                  </fieldset>
                </div>
                <Button
                  size="sm"
                  variant="ghost"
                  className="col-span-2 sm:col-span-1 sm:w-16"
                  onClick={() =>
                    setForm((f) => ({ ...f, models: f.models.filter((_, j) => j !== i) }))
                  }
                  disabled={form.models.length === 1}
                  title="Remove this model"
                >
                  Remove
                </Button>
              </div>
            ))}
            <Button
              size="sm"
              onClick={() => setForm((f) => ({ ...f, models: [...f.models, emptyModelRow()] }))}
              disabled={form.models.length >= 50}
            >
              Add model
            </Button>
            <p className="text-[11px] text-zinc-400">
              Token counts; the output limit is optional. With a price, usage shows what each
              run cost (from the provider's price list; give input and output together). An
              agent's effort reaches the model only as a level it accepts (sent as
              reasoning_effort); others move to the nearest one it accepts, and none selected
              keeps the model's own default.
            </p>
          </fieldset>

          <fieldset className="space-y-2" aria-describedby={`${uid}-offpeak-hint`}>
            <legend className="text-xs font-medium text-zinc-300">Off-peak pricing (optional)</legend>
            <div className="flex flex-wrap items-center gap-2 text-xs text-zinc-300">
              <input
                className={`${inlineInput} w-16`}
                value={form.offpeakPercent}
                onChange={(e) => setForm({ ...form, offpeakPercent: e.target.value })}
                inputMode="decimal"
                placeholder="50"
                aria-label="Off-peak discount in percent"
              />
              <span>% off from</span>
              <input
                className={`${inlineInput} w-20 font-mono`}
                value={form.offpeakStart}
                onChange={(e) => setForm({ ...form, offpeakStart: e.target.value })}
                placeholder="16:30"
                aria-label="Off-peak window start, UTC (HH:MM)"
                spellCheck={false}
              />
              <span>to</span>
              <input
                className={`${inlineInput} w-20 font-mono`}
                value={form.offpeakEnd}
                onChange={(e) => setForm({ ...form, offpeakEnd: e.target.value })}
                placeholder="00:30"
                aria-label="Off-peak window end, UTC (HH:MM)"
                spellCheck={false}
              />
              <span>UTC, every day</span>
            </div>
            <p id={`${uid}-offpeak-hint`} className="text-[11px] text-zinc-400">
              For providers that charge less at some hours. A run that starts in the window is
              priced with the discount for its whole length. Leave the discount empty for none.
            </p>
          </fieldset>

          <div className="space-y-1">
            <label className="block space-y-1">
              <span className="text-xs font-medium text-zinc-300">API key</span>
              <input
                type="password"
                className={`${input} font-mono`}
                value={form.apiKey}
                onChange={(e) => setForm({ ...form, apiKey: e.target.value, clearKey: false })}
                placeholder={stored?.has_key ? "•••••••• (stored; type to replace)" : "optional"}
                autoComplete="new-password"
                spellCheck={false}
              />
            </label>
            <span className="block text-[11px] text-zinc-400">
              Kept in Conclave's database and never shown again. An opencode worker's commands can
              read it, as they reach the provider with it.
            </span>
            {editing.mode === "edit" &&
              formError !== KEY_HOST_CHANGED &&
              keyFollowsNewHost(form, stored) && (
                <span className="block text-[11px] text-amber-300">{KEY_HOST_CHANGED}</span>
              )}
            {stored?.has_key && (
              <label className="flex items-center gap-2 text-xs text-zinc-300">
                <input
                  type="checkbox"
                  checked={form.clearKey}
                  onChange={(e) => setForm({ ...form, clearKey: e.target.checked, apiKey: "" })}
                  className="rounded border-zinc-700 bg-zinc-900 text-indigo-600 focus:ring-indigo-500"
                />
                Remove the stored key
              </label>
            )}
          </div>

          {formError && (
            <p role="alert" className="text-xs text-rose-300">
              {formError}
            </p>
          )}
          <div className="flex flex-wrap gap-1.5">
            <Button type="submit" variant="primary" size="sm" disabled={saving}>
              {saving ? "Saving…" : editing.mode === "create" ? "Add provider" : "Save provider"}
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setEditing(null)} disabled={saving}>
              Cancel
            </Button>
          </div>
        </form>
      )}
    </Card>
  );
}

function CheckResult({ check }: { check: ProviderCheck | "running" | string | undefined }) {
  if (check === undefined || check === "running") return null;
  if (typeof check === "string") {
    return (
      <p role="alert" className="text-xs text-rose-300">
        Check failed: {check}
      </p>
    );
  }
  if (check.error) {
    return (
      <p role="alert" className="text-xs text-rose-300">
        {check.error}
        {check.status !== null ? ` (HTTP ${check.status}, ${check.latency_ms} ms)` : ""}
      </p>
    );
  }
  return (
    <p role="status" className={`text-xs ${check.ok ? "text-emerald-300" : "text-amber-200"}`}>
      Reached in {check.latency_ms} ms{check.has_key ? " with the stored key" : " without a key"}.
      {check.missing.length > 0
        ? ` Not listed by the endpoint: ${check.missing.join(", ")}.`
        : " Every model is listed."}
    </p>
  );
}
