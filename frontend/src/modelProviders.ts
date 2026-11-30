// The model provider registry's form logic (Settings → Model providers): pure, no React or DOM.
//
// A provider is an OpenAI-compatible chat completions endpoint with the models it serves; agents
// use them as opencode/<provider>/<model>. The checks mirror the server's (model_providers.py), so
// the form names a problem before it is sent; the server still decides.

import type { ModelProvider } from "./types";

export const OPENCODE_PREFIX = "opencode/";
export const PROVIDER_NAME_RE = /^[a-z0-9][a-z0-9-]{0,39}$/;
export const PROVIDER_MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,159}$/;
const MIN_CONTEXT = 1024;
const MAX_TOKENS = 10_000_000;
const MIN_OUTPUT = 256;
const DEFAULT_CONTEXT = 131072;

export interface ProviderModelRow {
  id: string;
  contextWindow: string;
  outputLimit: string;
}

export interface ProviderForm {
  name: string;
  label: string;
  baseUrl: string;
  models: ProviderModelRow[];
  /** A new key to store; empty keeps the stored one. */
  apiKey: string;
  clearKey: boolean;
}

export interface ProviderBody {
  name?: string;
  label: string;
  base_url: string;
  models: { id: string; context_window: number; output_limit?: number }[];
  api_key?: string;
  clear_key?: boolean;
}

export function emptyModelRow(): ProviderModelRow {
  return { id: "", contextWindow: String(DEFAULT_CONTEXT), outputLimit: "" };
}

export function emptyForm(): ProviderForm {
  return { name: "", label: "", baseUrl: "", models: [emptyModelRow()], apiKey: "", clearKey: false };
}

/** The form of a stored provider: its settings, no key (one is never sent back). */
export function formOf(p: ModelProvider): ProviderForm {
  return {
    name: p.name,
    label: p.label,
    baseUrl: p.base_url,
    models: p.models.map((m) => ({
      id: m.id,
      contextWindow: String(m.context_window),
      outputLimit: m.output_limit ? String(m.output_limit) : "",
    })),
    apiKey: "",
    clearKey: false,
  };
}

/** The model string agents use for *model* of *provider*. */
export function modelRef(provider: string, model: string): string {
  return `${OPENCODE_PREFIX}${provider}/${model}`;
}

export function isOpencodeModel(model: string | null | undefined): boolean {
  return Boolean(model && model.startsWith(OPENCODE_PREFIX));
}

/** A token count as people read it: 262144 → "262k", 1048576 → "1M". */
export function fmtContext(tokens: number): string {
  if (tokens >= 1_000_000 && tokens % 1_048_576 === 0) return `${tokens / 1_048_576}M`;
  if (tokens >= 1_000_000) return `${Math.round(tokens / 100_000) / 10}M`;
  if (tokens >= 1000) return `${Math.round(tokens / 1000)}k`;
  return String(tokens);
}

function tokenCount(text: string): number | null {
  const t = text.trim().replace(/[_,\s]/g, "");
  if (!/^\d+$/.test(t)) return null;
  return Number(t);
}

function urlProblem(raw: string): string | null {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return "The base URL must be an http(s) URL with a host, e.g. https://example.com/v1.";
  }
  if ((url.protocol !== "http:" && url.protocol !== "https:") || !url.hostname) {
    return "The base URL must be an http(s) URL with a host, e.g. https://example.com/v1.";
  }
  // The browser's parser normalizes what the server refuses (an empty user, a backslash, an
  // international host, port 0), so the authority is checked as typed, as the server does.
  const authority = /^[a-z][a-z0-9+.-]*:\/\/([^/?#]*)/i.exec(raw)?.[1] ?? "";
  if (url.username || url.password || authority.includes("@")) {
    return "The base URL must not hold credentials: put the key in API key.";
  }
  if (url.search || url.hash || /[\s\u0000-\u001f]/.test(raw)) {
    return "The base URL must have no query, fragment or spaces.";
  }
  if (raw.includes("\\") || /[^a-z0-9._:[\]-]/i.test(authority)) {
    return "The base URL's host must be a plain name or IP address (letters, digits, -, _ and .; an international name in its xn-- form).";
  }
  if (url.port === "0") {
    return "The base URL's port must be a number from 1 to 65535.";
  }
  return null;
}

/** Why a stored key cannot stay when the base URL moves to another host (the server's 422). */
export const KEY_HOST_CHANGED =
  "The base URL now names another host: enter the API key again, or remove the stored key. A stored key is only ever sent to the host it was entered for.";

/** The scheme, host and port of an http(s) URL (as the browser normalizes them), else null. */
export function originOf(raw: string): string | null {
  try {
    const url = new URL(raw.trim());
    return url.protocol === "http:" || url.protocol === "https:" ? url.origin : null;
  } catch {
    return null;
  }
}

/** Whether saving *form* over *stored* would keep its key for another host: the URL's origin
 * changes and the form neither gives a key nor removes the stored one. */
export function keyFollowsNewHost(
  form: ProviderForm,
  stored: Pick<ModelProvider, "base_url" | "has_key"> | undefined,
): boolean {
  if (!stored?.has_key || form.apiKey.trim() || form.clearKey) return false;
  const next = originOf(form.baseUrl);
  return next !== null && next !== originOf(stored.base_url);
}

/** The body that saves *form*, or the first problem it has. *creating* adds the name; *stored*
 * is the provider an edit replaces. */
export function providerBody(
  form: ProviderForm,
  creating: boolean,
  stored?: Pick<ModelProvider, "base_url" | "has_key">,
): { body: ProviderBody } | { error: string } {
  const name = form.name.trim();
  if (creating && !PROVIDER_NAME_RE.test(name)) {
    return {
      error:
        "Name: lowercase letters, digits and -, starting with a letter or digit (at most 40), e.g. qwen.",
    };
  }
  const baseUrl = form.baseUrl.trim().replace(/\/+$/, "");
  const problem = urlProblem(baseUrl);
  if (problem) return { error: problem };
  const rows = form.models.filter((m) => m.id.trim() || m.outputLimit.trim());
  if (rows.length === 0) return { error: "Add at least one model the endpoint serves." };
  if (rows.length > 50) return { error: "A provider lists at most 50 models." };
  const models: ProviderBody["models"] = [];
  const seen = new Set<string>();
  for (const row of rows) {
    const id = row.id.trim();
    if (!PROVIDER_MODEL_RE.test(id)) {
      return { error: `Model id "${id}": letters, digits and . _ : / @ + - only.` };
    }
    if (seen.has(id)) return { error: `Each model is listed once: ${id} repeats.` };
    seen.add(id);
    const context = tokenCount(row.contextWindow);
    if (context === null || context < MIN_CONTEXT || context > MAX_TOKENS) {
      return { error: `${id}: the context window is a token count from 1024 to 10000000.` };
    }
    const entry: ProviderBody["models"][number] = { id, context_window: context };
    if (row.outputLimit.trim()) {
      const output = tokenCount(row.outputLimit);
      if (output === null || output < MIN_OUTPUT || output > MAX_TOKENS) {
        return { error: `${id}: the output limit is a token count from 256, or empty.` };
      }
      if (output > context) {
        return { error: `${id}: the output limit exceeds the context window.` };
      }
      entry.output_limit = output;
    }
    models.push(entry);
  }
  if (!creating && keyFollowsNewHost(form, stored)) return { error: KEY_HOST_CHANGED };
  const body: ProviderBody = { label: form.label.trim(), base_url: baseUrl, models };
  if (creating) body.name = name;
  const key = form.apiKey.trim();
  if (key) {
    if (/\s/.test(key)) return { error: "The API key must have no spaces or line breaks." };
    body.api_key = key;
  } else if (form.clearKey && !creating) {
    body.clear_key = true;
  }
  return { body };
}

/** A server refusal as a sentence: FastAPI's 422 list of problems becomes their messages, and
 * the first letter is a capital. */
export function readableError(message: string): string {
  const text = problemsOf(message);
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function problemsOf(message: string): string {
  try {
    const parsed: unknown = JSON.parse(message);
    if (Array.isArray(parsed)) {
      const msgs = parsed
        .map((item) =>
          item && typeof item === "object" && "msg" in item ? String(item.msg) : "",
        )
        .filter(Boolean)
        .map((m) => m.replace(/^Value error, /, ""));
      if (msgs.length) return msgs.join(" ");
    }
  } catch {
    /* not JSON: the message as it is */
  }
  return message;
}
