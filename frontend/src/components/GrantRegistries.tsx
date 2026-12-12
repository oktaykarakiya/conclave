// Settings → Credentials and Settings → MCP servers: the registries agents are granted from
// (Agent Studio → an agent → Grants). Daemon-wide. A credential's value goes in and never comes
// back: the card only says whether one is stored.

import { useCallback, useEffect, useId, useRef, useState } from "react";
import { api } from "../api";
import {
  type Credential,
  type CredentialForm,
  type McpForm,
  type McpServer,
  credentialBody,
  emptyMcpForm,
  mcpBody,
  mcpFormOf,
  toggled,
} from "../grants";
import { readableError } from "../modelProviders";
import { Badge, Button, Card, Spinner, input } from "../ui";

type Editing = { mode: "create" } | { mode: "edit"; name: string } | null;

function errorText(e: unknown): string {
  return readableError(e instanceof Error ? e.message : String(e));
}

function CardHeader({
  title,
  children,
  action,
}: {
  title: string;
  children: React.ReactNode;
  action?: React.ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800/80 pb-3">
      <div className="min-w-0">
        <h2 className="text-sm font-semibold text-zinc-100">{title}</h2>
        <p className="text-xs text-zinc-400">{children}</p>
      </div>
      {action}
    </div>
  );
}

function ConfirmDelete({
  what,
  question,
  error,
  onDelete,
  onKeep,
}: {
  what: string;
  question: string;
  error: string | null;
  onDelete: () => void;
  onKeep: () => void;
}) {
  return (
    <div
      role="alertdialog"
      aria-label={`Delete ${what}`}
      className="space-y-2 rounded-lg border border-rose-900/60 bg-rose-950/20 px-3 py-2"
    >
      <p className="text-xs text-rose-100">{question}</p>
      {error && (
        <p role="alert" className="text-xs text-rose-300">
          {error}
        </p>
      )}
      <div className="flex gap-1.5">
        <Button size="sm" variant="danger" onClick={onDelete}>
          Delete {what}
        </Button>
        <Button size="sm" variant="ghost" onClick={onKeep}>
          Keep it
        </Button>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/* Credentials                                                              */
/* ------------------------------------------------------------------------ */

const EMPTY_CREDENTIAL: CredentialForm = { name: "", envVar: "", description: "", value: "" };

export function Credentials() {
  const uid = useId();
  const [items, setItems] = useState<Credential[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState<Editing>(null);
  const [form, setForm] = useState<CredentialForm>(EMPTY_CREDENTIAL);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      setItems(await api.listCredentials());
    } catch (e) {
      setLoadError(errorText(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (editing) heading.current?.focus();
  }, [editing]);

  function start(next: Editing, values: CredentialForm) {
    setForm(values);
    setFormError(null);
    setNotice(null);
    setEditing(next);
  }

  async function save() {
    if (!editing) return;
    const creating = editing.mode === "create";
    const out = credentialBody(form, creating);
    if ("error" in out) {
      setFormError(out.error);
      return;
    }
    setSaving(true);
    setFormError(null);
    try {
      const saved = creating
        ? await api.createCredential(out.body)
        : await api.updateCredential(editing.name, out.body);
      setEditing(null);
      setForm(EMPTY_CREDENTIAL);
      setNotice(
        `${creating ? "Added" : "Saved"} ${saved.name}. Grant it to an agent in Agent Studio; its worker gets it as ${saved.env_var}.`,
      );
      await load();
    } catch (e) {
      setFormError(errorText(e));
    } finally {
      setSaving(false);
    }
  }

  async function remove(name: string) {
    setDeleteError(null);
    try {
      await api.deleteCredential(name);
      setConfirmDelete(null);
      setNotice(`Deleted ${name}.`);
      await load();
    } catch (e) {
      setDeleteError(errorText(e));
    }
  }

  return (
    <Card className="space-y-3">
      <CardHeader
        title="Credentials (all projects)"
        action={
          !editing && (
            <Button variant="primary" size="sm" onClick={() => start({ mode: "create" }, EMPTY_CREDENTIAL)}>
              Add credential
            </Button>
          )
        }
      >
        Named secrets (a GitHub token, a registry login) you can grant to an agent. Its worker gets
        the value as an environment variable, which its commands can read; agents without the
        grant never see it. Values are never shown again.
      </CardHeader>

      {loadError && (
        <p role="alert" className="text-xs text-rose-300">
          Could not load the credentials: {loadError}
        </p>
      )}
      <p role="status" aria-live="polite" className="text-xs text-emerald-300 empty:hidden">
        {notice}
      </p>
      {items === null && !loadError && (
        <div className="flex items-center gap-2 text-xs text-zinc-400">
          <Spinner size={12} /> Loading credentials…
        </div>
      )}
      {items !== null && items.length === 0 && !editing && (
        <p className="rounded-lg border border-dashed border-zinc-800 px-3 py-4 text-center text-xs text-zinc-400">
          No credentials yet. Every agent starts with none.
        </p>
      )}
      {items !== null && items.length > 0 && (
        <ul className="space-y-2">
          {items.map((c) => (
            <li
              key={c.name}
              className="space-y-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2"
            >
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0 space-y-0.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium text-zinc-100">{c.name}</span>
                    <code className="font-mono text-[11px] text-zinc-400">${c.env_var}</code>
                    <Badge
                      text={c.has_value ? "Value stored" : "No value"}
                      color={
                        c.has_value
                          ? "bg-emerald-950/70 text-emerald-300 border border-emerald-800/70"
                          : "bg-amber-950/60 text-amber-200 border border-amber-800/70"
                      }
                    />
                  </div>
                  {c.description && <div className="text-xs text-zinc-400">{c.description}</div>}
                </div>
                <div className="flex shrink-0 flex-wrap gap-1.5">
                  <Button
                    size="sm"
                    disabled={Boolean(editing)}
                    onClick={() =>
                      start(
                        { mode: "edit", name: c.name },
                        { name: c.name, envVar: c.env_var, description: c.description, value: "" },
                      )
                    }
                  >
                    Edit
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={Boolean(editing)}
                    onClick={() => {
                      setDeleteError(null);
                      setConfirmDelete(c.name);
                    }}
                  >
                    Delete
                  </Button>
                </div>
              </div>
              {confirmDelete === c.name && (
                <ConfirmDelete
                  what="credential"
                  question={`Delete ${c.name} and its stored value? Agents and MCP servers that still use it must drop it first.`}
                  error={deleteError}
                  onDelete={() => void remove(c.name)}
                  onKeep={() => setConfirmDelete(null)}
                />
              )}
            </li>
          ))}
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
          <h3 ref={heading} tabIndex={-1} className="text-xs font-semibold text-zinc-200 outline-none">
            {editing.mode === "create" ? "Add a credential" : `Edit ${editing.name}`}
          </h3>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            {editing.mode === "create" && (
              <label className="block space-y-1">
                <span id={`${uid}-cred-name`} className="text-xs font-medium text-zinc-300">Name</span>
                <input
                  aria-labelledby={`${uid}-cred-name`}
                  aria-describedby={`${uid}-cred-name-hint`}
                  className={`${input} font-mono`}
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                  placeholder="github"
                  autoComplete="off"
                  spellCheck={false}
                  required
                />
                <span id={`${uid}-cred-name-hint`} className="block text-[11px] text-zinc-400">
                  Lowercase letters, digits, - and _.
                </span>
              </label>
            )}
            <label className="block space-y-1">
              <span id={`${uid}-cred-env`} className="text-xs font-medium text-zinc-300">Environment variable</span>
              <input
                aria-labelledby={`${uid}-cred-env`}
                aria-describedby={`${uid}-cred-env-hint`}
                className={`${input} font-mono`}
                value={form.envVar}
                onChange={(e) => setForm({ ...form, envVar: e.target.value })}
                placeholder="GITHUB_TOKEN"
                autoComplete="off"
                spellCheck={false}
                required
              />
              <span className="block text-[11px] text-zinc-400">
                What a granted worker reads it as.
              </span>
            </label>
            <label className="block space-y-1 sm:col-span-2">
              <span className="text-xs font-medium text-zinc-300">
                Value{editing.mode === "edit" ? " (leave empty to keep the stored one)" : ""}
              </span>
              <input
                type="password"
                className={`${input} font-mono`}
                value={form.value}
                onChange={(e) => setForm({ ...form, value: e.target.value })}
                autoComplete="new-password"
                spellCheck={false}
                required={editing.mode === "create"}
              />
            </label>
            <label className="block space-y-1 sm:col-span-2">
              <span className="text-xs font-medium text-zinc-300">Description (optional)</span>
              <input
                className={input}
                value={form.description}
                onChange={(e) => setForm({ ...form, description: e.target.value })}
                placeholder="Read-only token for the company's repositories"
              />
            </label>
          </div>
          {formError && (
            <p role="alert" className="text-xs text-rose-300">
              {formError}
            </p>
          )}
          <div className="flex gap-1.5">
            <Button type="submit" variant="primary" size="sm" disabled={saving}>
              {saving ? "Saving…" : editing.mode === "create" ? "Add credential" : "Save"}
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setEditing(null)}>
              Cancel
            </Button>
          </div>
        </form>
      )}
    </Card>
  );
}

/* ------------------------------------------------------------------------ */
/* MCP servers                                                              */
/* ------------------------------------------------------------------------ */

export function McpServers() {
  const uid = useId();
  const [items, setItems] = useState<McpServer[] | null>(null);
  const [credentials, setCredentials] = useState<Credential[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState<Editing>(null);
  const [form, setForm] = useState<McpForm>(emptyMcpForm);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      const [servers, creds] = await Promise.all([api.listMcpServers(), api.listCredentials()]);
      setItems(servers);
      setCredentials(creds);
    } catch (e) {
      setLoadError(errorText(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (editing) heading.current?.focus();
  }, [editing]);

  function start(next: Editing, values: McpForm) {
    setForm(values);
    setFormError(null);
    setNotice(null);
    setEditing(next);
    // The credential list may have changed in the card above.
    void api.listCredentials().then(setCredentials, () => undefined);
  }

  async function save() {
    if (!editing) return;
    const creating = editing.mode === "create";
    const out = mcpBody(form, creating, credentials);
    if ("error" in out) {
      setFormError(out.error);
      return;
    }
    setSaving(true);
    setFormError(null);
    try {
      const saved = creating
        ? await api.createMcpServer(out.body)
        : await api.updateMcpServer(editing.name, out.body);
      setEditing(null);
      setNotice(`${creating ? "Added" : "Saved"} ${saved.name}. Grant it to an agent in Agent Studio.`);
      await load();
    } catch (e) {
      setFormError(errorText(e));
    } finally {
      setSaving(false);
    }
  }

  async function remove(name: string) {
    setDeleteError(null);
    try {
      await api.deleteMcpServer(name);
      setConfirmDelete(null);
      setNotice(`Deleted ${name}.`);
      await load();
    } catch (e) {
      setDeleteError(errorText(e));
    }
  }

  return (
    <Card className="space-y-3">
      <CardHeader
        title="MCP servers (all projects)"
        action={
          !editing && (
            <Button variant="primary" size="sm" onClick={() => start({ mode: "create" }, emptyMcpForm())}>
              Add MCP server
            </Button>
          )
        }
      >
        Tools you can grant to an agent: a local command its sandbox runs, or a remote URL. A
        server names the credentials it needs as{" "}
        <code className="font-mono text-zinc-300">{"{env:VAR}"}</code>; a granted agent gets those
        too. opencode workers only.
      </CardHeader>

      {loadError && (
        <p role="alert" className="text-xs text-rose-300">
          Could not load the MCP servers: {loadError}
        </p>
      )}
      <p role="status" aria-live="polite" className="text-xs text-emerald-300 empty:hidden">
        {notice}
      </p>
      {items === null && !loadError && (
        <div className="flex items-center gap-2 text-xs text-zinc-400">
          <Spinner size={12} /> Loading MCP servers…
        </div>
      )}
      {items !== null && items.length === 0 && !editing && (
        <p className="rounded-lg border border-dashed border-zinc-800 px-3 py-4 text-center text-xs text-zinc-400">
          No MCP servers yet. Every agent starts with none.
        </p>
      )}
      {items !== null && items.length > 0 && (
        <ul className="space-y-2">
          {items.map((s) => (
            <li
              key={s.name}
              className="space-y-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2"
            >
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0 space-y-0.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium text-zinc-100">{s.name}</span>
                    <Badge
                      text={s.kind}
                      color="bg-zinc-800 text-zinc-300 border border-zinc-700"
                    />
                    {s.credentials.length > 0 && (
                      <span className="text-[11px] text-zinc-400">
                        uses {s.credentials.join(", ")}
                      </span>
                    )}
                  </div>
                  <div className="break-all font-mono text-[11px] text-zinc-400">
                    {s.kind === "local" ? s.command.join(" ") : s.url}
                  </div>
                  {s.description && <div className="text-xs text-zinc-400">{s.description}</div>}
                </div>
                <div className="flex shrink-0 flex-wrap gap-1.5">
                  <Button
                    size="sm"
                    disabled={Boolean(editing)}
                    onClick={() => start({ mode: "edit", name: s.name }, mcpFormOf(s))}
                  >
                    Edit
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={Boolean(editing)}
                    onClick={() => {
                      setDeleteError(null);
                      setConfirmDelete(s.name);
                    }}
                  >
                    Delete
                  </Button>
                </div>
              </div>
              {confirmDelete === s.name && (
                <ConfirmDelete
                  what="MCP server"
                  question={`Delete ${s.name}? Agents granted it must drop it first.`}
                  error={deleteError}
                  onDelete={() => void remove(s.name)}
                  onKeep={() => setConfirmDelete(null)}
                />
              )}
            </li>
          ))}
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
          <h3 ref={heading} tabIndex={-1} className="text-xs font-semibold text-zinc-200 outline-none">
            {editing.mode === "create" ? "Add an MCP server" : `Edit ${editing.name}`}
          </h3>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            {editing.mode === "create" && (
              <label className="block space-y-1">
                <span className="text-xs font-medium text-zinc-300">Name</span>
                <input
                  className={`${input} font-mono`}
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                  placeholder="github"
                  autoComplete="off"
                  spellCheck={false}
                  required
                />
              </label>
            )}
            <fieldset className="block space-y-1">
              <legend className="text-xs font-medium text-zinc-300">Kind</legend>
              <div className="flex gap-1.5">
                {(["local", "remote"] as const).map((kind) => (
                  <button
                    key={kind}
                    type="button"
                    aria-pressed={form.kind === kind}
                    onClick={() => setForm({ ...form, kind })}
                    className={`min-h-[32px] rounded-lg border px-3 text-xs font-medium ${
                      form.kind === kind
                        ? "border-indigo-500/60 bg-indigo-600/20 text-indigo-200"
                        : "border-zinc-700 bg-zinc-900 text-zinc-300 hover:bg-zinc-800"
                    }`}
                  >
                    {kind === "local" ? "Local command" : "Remote URL"}
                  </button>
                ))}
              </div>
            </fieldset>
            {form.kind === "local" ? (
              <>
                <label className="block space-y-1 sm:col-span-2">
                  <span id={`${uid}-mcp-cmd`} className="text-xs font-medium text-zinc-300">Command</span>
                  <textarea
                    aria-labelledby={`${uid}-mcp-cmd`}
                    aria-describedby={`${uid}-mcp-cmd-hint`}
                    rows={3}
                    className={`${input} font-mono text-xs`}
                    value={form.command}
                    onChange={(e) => setForm({ ...form, command: e.target.value })}
                    placeholder={"npx\n-y\n@modelcontextprotocol/server-github"}
                    spellCheck={false}
                  />
                  <span className="block text-[11px] text-zinc-400">
                    One argument per line, the program first. It runs in the agent's sandbox, so
                    its program must be in a tool folder (Settings → execution.sandbox_tool_paths).
                  </span>
                </label>
                <label className="block space-y-1 sm:col-span-2">
                  <span id={`${uid}-mcp-env`} className="text-xs font-medium text-zinc-300">Environment (optional)</span>
                  <textarea
                    aria-labelledby={`${uid}-mcp-env`}
                    aria-describedby={`${uid}-mcp-env-hint`}
                    rows={2}
                    className={`${input} font-mono text-xs`}
                    value={form.environment}
                    onChange={(e) => setForm({ ...form, environment: e.target.value })}
                    placeholder="GITHUB_PERSONAL_ACCESS_TOKEN={env:GITHUB_TOKEN}"
                    spellCheck={false}
                  />
                  <span className="block text-[11px] text-zinc-400">
                    KEY=value per line. Name a secret as {"{env:VAR}"} of a credential ticked below,
                    never the secret itself.
                  </span>
                </label>
              </>
            ) : (
              <>
                <label className="block space-y-1 sm:col-span-2">
                  <span className="text-xs font-medium text-zinc-300">URL</span>
                  <input
                    className={`${input} font-mono`}
                    value={form.url}
                    onChange={(e) => setForm({ ...form, url: e.target.value })}
                    placeholder="https://mcp.example.com/mcp"
                    inputMode="url"
                    autoComplete="off"
                    spellCheck={false}
                  />
                </label>
                <label className="block space-y-1 sm:col-span-2">
                  <span id={`${uid}-mcp-headers`} className="text-xs font-medium text-zinc-300">Headers (optional)</span>
                  <textarea
                    aria-labelledby={`${uid}-mcp-headers`}
                    aria-describedby={`${uid}-mcp-headers-hint`}
                    rows={2}
                    className={`${input} font-mono text-xs`}
                    value={form.headers}
                    onChange={(e) => setForm({ ...form, headers: e.target.value })}
                    placeholder="Authorization: Bearer {env:GITHUB_TOKEN}"
                    spellCheck={false}
                  />
                  <span className="block text-[11px] text-zinc-400">
                    Name: value per line, a secret as {"{env:VAR}"} of a credential ticked below.
                  </span>
                </label>
              </>
            )}
            <fieldset className="block space-y-1 sm:col-span-2">
              <legend className="text-xs font-medium text-zinc-300">Credentials it uses</legend>
              {credentials.length === 0 ? (
                <p className="text-[11px] text-zinc-400">
                  No credentials yet: add them in the Credentials card.
                </p>
              ) : (
                <div className="flex flex-wrap gap-x-4 gap-y-1">
                  {credentials.map((c) => (
                    <label key={c.name} className="inline-flex min-h-[32px] items-center gap-2 text-xs text-zinc-300">
                      <input
                        type="checkbox"
                        checked={form.credentials.includes(c.name)}
                        onChange={() =>
                          setForm({ ...form, credentials: toggled(form.credentials, c.name) })
                        }
                      />
                      {c.name} <code className="font-mono text-[11px] text-zinc-500">${c.env_var}</code>
                    </label>
                  ))}
                </div>
              )}
            </fieldset>
            <label className="block space-y-1 sm:col-span-2">
              <span className="text-xs font-medium text-zinc-300">Description (optional)</span>
              <input
                className={input}
                value={form.description}
                onChange={(e) => setForm({ ...form, description: e.target.value })}
                placeholder="Issues and pull requests of the company's GitHub"
              />
            </label>
          </div>
          {formError && (
            <p role="alert" className="text-xs text-rose-300">
              {formError}
            </p>
          )}
          <div className="flex gap-1.5">
            <Button type="submit" variant="primary" size="sm" disabled={saving}>
              {saving ? "Saving…" : editing.mode === "create" ? "Add MCP server" : "Save"}
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setEditing(null)}>
              Cancel
            </Button>
          </div>
        </form>
      )}
    </Card>
  );
}
