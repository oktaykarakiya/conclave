// Settings → Claude Code login: the token sandboxed Claude Code workers log in with. Pure helpers
// of the card (components/ClaudeCodeToken.tsx), tested in claudeCodeToken.test.ts.

import type { ClaudeCodeTokenCheck } from "./types";

const TOKEN_RE = /^[\x21-\x7e]{20,4096}$/;
const API_KEY_PREFIX = "sk-ant-api";

/** Why the pasted text is no Claude Code token (as the server refuses it), or null. */
export function tokenProblem(raw: string): string | null {
  const token = raw.trim();
  if (!token) return "Paste the token `claude setup-token` printed.";
  if (token.startsWith(API_KEY_PREFIX)) {
    return "This is an Anthropic API key, not a Claude Code token: run `claude setup-token` and paste the token it prints.";
  }
  if (!TOKEN_RE.test(token)) {
    return "A Claude Code token is one line of 20 to 4096 characters without spaces: paste the token `claude setup-token` printed.";
  }
  return null;
}

export type CheckTone = "ok" | "warn" | "error";

/** What a check found, in one or two sentences, and how it reads: ok, a warning, an error. */
export function checkOutcome(check: ClaudeCodeTokenCheck): { tone: CheckTone; text: string } {
  const seconds = (check.ms / 1000).toFixed(1);
  if (!check.ok) {
    const detail = (check.detail ?? "").trim() || "no answer";
    return { tone: "error", text: `Did not work after ${seconds} s: ${detail}` };
  }
  const model = check.model ? ` (${check.model})` : "";
  if (!check.ran_command) {
    return {
      tone: "warn",
      text: `Claude Code logged in and answered in ${seconds} s${model}, but did not run the check's command, so commands in the sandbox are untested. Check again.`,
    };
  }
  if (check.token_hidden === false) {
    return {
      tone: "warn",
      text: `Claude Code logged in and ran a command in the sandbox in ${seconds} s${model}, but the commands it runs can read the token.`,
    };
  }
  return {
    tone: "ok",
    text: `Works: Claude Code logged in and ran a command in the sandbox in ${seconds} s${model}. The commands it runs cannot read the token.`,
  };
}

/** When the token was saved, for the card ("saved 4 Dec 2026, 16:05"), or "" without one. */
export function savedText(savedAt: string | null, locale?: string): string {
  if (!savedAt) return "";
  const when = new Date(savedAt);
  if (Number.isNaN(when.getTime())) return "";
  return `saved ${when.toLocaleString(locale, { dateStyle: "medium", timeStyle: "short" })}`;
}

/** *text* cut into plain and inline-code pieces: a piece between backticks is code. */
export function codeSpans(text: string): { code: boolean; text: string }[] {
  return text
    .split(/`([^`\n]+)`/)
    .map((piece, i) => ({ code: i % 2 === 1, text: piece }))
    .filter((piece) => piece.text !== "");
}
