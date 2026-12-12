// Agent grants (credentials, MCP servers, folders, network) and the two registries they come
// from: pure helpers shared by the Settings cards and Agent Studio (no React, no DOM).

export type Credential = {
  name: string;
  env_var: string;
  description: string;
  has_value: boolean;
  created_at: string;
  updated_at: string;
};

export type McpServer = {
  name: string;
  description: string;
  kind: "local" | "remote";
  command: string[];
  url: string;
  environment: Record<string, string>;
  headers: Record<string, string>;
  credentials: string[];
  created_at: string;
  updated_at: string;
};

export type FolderGrant = { path: string; writable: boolean };
export type Network = "" | "isolated" | "host";

/** The grants of one agent, as Agent Studio edits them ("" network: the project's). */
export type AgentGrantsValue = {
  credentials: string[];
  mcp_servers: string[];
  folders: FolderGrant[];
  network: Network;
};

export const NO_GRANTS: AgentGrantsValue = {
  credentials: [],
  mcp_servers: [],
  folders: [],
  network: "",
};

const NAME_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const ENV_RE = /^[A-Z_][A-Z0-9_]{0,63}$/;
const HEADER_RE = /^[A-Za-z0-9-]{1,100}$/;

function strings(raw: unknown): string[] {
  return Array.isArray(raw) ? raw.filter((x): x is string => typeof x === "string") : [];
}

/** The grants stored in one agent's override entry (anything malformed is left out). */
export function grantsOf(entry: unknown): AgentGrantsValue {
  const raw =
    entry && typeof entry === "object" && "grants" in entry
      ? (entry as { grants: unknown }).grants
      : null;
  if (!raw || typeof raw !== "object") return { ...NO_GRANTS };
  const g = raw as Record<string, unknown>;
  const folders = Array.isArray(g.folders)
    ? g.folders
        .filter(
          (f): f is { path: string; writable?: unknown } =>
            !!f && typeof f === "object" && typeof (f as { path?: unknown }).path === "string",
        )
        .map((f) => ({ path: f.path, writable: f.writable === true }))
    : [];
  const network = g.network === "isolated" || g.network === "host" ? g.network : "";
  return {
    credentials: strings(g.credentials),
    mcp_servers: strings(g.mcp_servers),
    folders,
    network,
  };
}

/** Why *value* cannot be saved, or null (the daemon checks again, folders included). */
export function grantsProblem(value: AgentGrantsValue): string | null {
  for (const f of value.folders) {
    const path = f.path.trim();
    if (!path) return "Each granted folder needs its path, or remove the row.";
    if (!path.startsWith("/") && !path.startsWith("~"))
      return `The folder ${path} must be absolute (start with / or ~).`;
  }
  return null;
}

/** *value* as stored in the agent's override entry, or undefined when it grants nothing. */
export function grantsEntry(value: AgentGrantsValue): Record<string, unknown> | undefined {
  const out: Record<string, unknown> = {};
  if (value.credentials.length) out.credentials = [...value.credentials];
  if (value.mcp_servers.length) out.mcp_servers = [...value.mcp_servers];
  const folders = value.folders
    .map((f) => ({ path: f.path.trim(), writable: f.writable }))
    .filter((f) => f.path);
  if (folders.length) out.folders = folders;
  if (value.network) out.network = value.network;
  return Object.keys(out).length ? out : undefined;
}

/** A one-line summary of *value*, for a collapsed view ("Nothing granted" when empty). */
export function grantsSummary(value: AgentGrantsValue): string {
  const parts: string[] = [];
  if (value.credentials.length)
    parts.push(`${value.credentials.length} credential${value.credentials.length === 1 ? "" : "s"}`);
  if (value.mcp_servers.length)
    parts.push(`${value.mcp_servers.length} MCP server${value.mcp_servers.length === 1 ? "" : "s"}`);
  if (value.folders.length)
    parts.push(`${value.folders.length} folder${value.folders.length === 1 ? "" : "s"}`);
  if (value.network) parts.push(`${value.network} network`);
  return parts.length ? parts.join(" · ") : "Nothing granted";
}

/** A refused config save as the operator reads it: a granted folder's path named by its row,
 * without pydantic's "Value error, " prefix. */
export function configErrorText(message: string): string {
  const text = message
    .replace(/[\w.-]*\.grants\.folders\.(\d+)\.path: /g, (_m, i: string) => `Folder ${Number(i) + 1}: `)
    .replace(/Value error, /g, "");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function toggled(list: string[], name: string): string[] {
  return list.includes(name) ? list.filter((n) => n !== name) : [...list, name];
}

// --- the credential form -------------------------------------------------------------------

export type CredentialForm = { name: string; envVar: string; description: string; value: string };

export function credentialBody(
  form: CredentialForm,
  creating: boolean,
): { body: Record<string, unknown> } | { error: string } {
  const name = form.name.trim();
  const envVar = form.envVar.trim();
  if (creating && !NAME_RE.test(name))
    return { error: "The name is lowercase letters, digits, - and _ (at most 64)." };
  if (!ENV_RE.test(envVar))
    return {
      error:
        "The environment variable is upper-case letters, digits and _, not starting with a digit (e.g. GITHUB_TOKEN).",
    };
  if (creating && !form.value) return { error: "A new credential needs its value." };
  const body: Record<string, unknown> = { env_var: envVar, description: form.description.trim() };
  if (creating) body.name = name;
  if (form.value) body.value = form.value;
  return { body };
}

// --- the MCP server form -------------------------------------------------------------------

export type McpForm = {
  name: string;
  description: string;
  kind: "local" | "remote";
  command: string; // one argument per line: the program first
  url: string;
  environment: string; // KEY=value per line
  headers: string; // Header: value per line
  credentials: string[];
};

export function emptyMcpForm(): McpForm {
  return {
    name: "",
    description: "",
    kind: "local",
    command: "",
    url: "",
    environment: "",
    headers: "",
    credentials: [],
  };
}

export function mcpFormOf(s: McpServer): McpForm {
  return {
    name: s.name,
    description: s.description,
    kind: s.kind,
    command: s.command.join("\n"),
    url: s.url,
    environment: Object.entries(s.environment)
      .map(([k, v]) => `${k}=${v}`)
      .join("\n"),
    headers: Object.entries(s.headers)
      .map(([k, v]) => `${k}: ${v}`)
      .join("\n"),
    credentials: [...s.credentials],
  };
}

function lines(text: string): string[] {
  return text
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean);
}

function pairs(
  text: string,
  sep: string,
  keyRe: RegExp,
  what: string,
): Record<string, string> | string {
  const out: Record<string, string> = {};
  for (const line of lines(text)) {
    const at = line.indexOf(sep);
    if (at <= 0) return `Each ${what} line is ${what === "header" ? "Name: value" : "KEY=value"}.`;
    const key = line.slice(0, at).trim();
    if (!keyRe.test(key)) return `${key} is not a valid ${what} name.`;
    out[key] = line.slice(at + sep.length).trim();
  }
  return out;
}

/** The ``{env:VAR}`` references of *values*. */
export function envRefs(values: string[]): string[] {
  const found: string[] = [];
  for (const v of values) for (const m of v.matchAll(/\{env:([^}]*)\}/g)) found.push(m[1]);
  return found;
}

export function mcpBody(
  form: McpForm,
  creating: boolean,
  credentials: Credential[],
): { body: Record<string, unknown> } | { error: string } {
  const name = form.name.trim();
  if (creating && !NAME_RE.test(name))
    return { error: "The name is lowercase letters, digits, - and _ (at most 64)." };
  const body: Record<string, unknown> = {
    kind: form.kind,
    description: form.description.trim(),
    credentials: [...form.credentials],
  };
  if (creating) body.name = name;
  let values: string[] = [];
  if (form.kind === "local") {
    const command = lines(form.command);
    if (!command.length) return { error: "A local server needs its command: the program first." };
    const env = pairs(form.environment, "=", ENV_RE, "environment");
    if (typeof env === "string") return { error: env };
    body.command = command;
    body.environment = env;
    values = Object.values(env);
  } else {
    const url = form.url.trim();
    if (!/^https?:\/\/[^\s/]+/.test(url)) return { error: "A remote server needs its http(s) URL." };
    const headers = pairs(form.headers, ":", HEADER_RE, "header");
    if (typeof headers === "string") return { error: headers };
    body.url = url;
    body.headers = headers;
    values = Object.values(headers);
  }
  const allowed = new Set(
    credentials.filter((c) => form.credentials.includes(c.name)).map((c) => c.env_var),
  );
  const stray = envRefs(values).find((v) => !allowed.has(v));
  if (stray !== undefined)
    return {
      error: `{env:${stray}} is not the variable of a credential this server lists: tick that credential below.`,
    };
  return { body };
}
