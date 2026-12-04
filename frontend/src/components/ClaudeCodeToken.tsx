// Settings → Claude Code login: the token Claude Code workers in the worker sandbox log in
// with (execution.sandbox_claude_code). Daemon-wide. It goes in and never comes back: the card
// only says whether one is stored and when it was saved.

import { Fragment, useCallback, useEffect, useId, useRef, useState } from "react";
import { api } from "../api";
import {
  checkOutcome,
  codeSpans,
  savedText,
  tokenProblem,
  type CheckTone,
} from "../claudeCodeToken";
import { readableError } from "../modelProviders";
import type { ClaudeCodeTokenCheck, ClaudeCodeTokenStatus } from "../types";
import { Badge, Button, Card, Spinner, input } from "../ui";

function message(e: unknown): string {
  return readableError(e instanceof Error ? e.message : String(e));
}

export function ClaudeCodeToken() {
  const [status, setStatus] = useState<ClaudeCodeTokenStatus | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [token, setToken] = useState("");
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [check, setCheck] = useState<ClaudeCodeTokenCheck | "running" | string | null>(null);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const [removeError, setRemoveError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const field = useRef<HTMLInputElement>(null);
  const uid = useId();

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      setStatus(await api.claudeCodeToken());
    } catch (e) {
      setLoadError(message(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (editing) field.current?.focus();
  }, [editing]);

  function startEditing() {
    setToken("");
    setFormError(null);
    setNotice(null);
    setConfirmRemove(false);
    setEditing(true);
  }

  async function save() {
    const problem = tokenProblem(token);
    if (problem) {
      setFormError(problem);
      field.current?.focus();
      return;
    }
    setSaving(true);
    setFormError(null);
    try {
      setStatus(await api.saveClaudeCodeToken(token.trim()));
      setToken("");
      setEditing(false);
      setCheck(null);
      setNotice("Token saved. Check it to see that Claude Code accepts it.");
    } catch (e) {
      setFormError(message(e));
    } finally {
      setSaving(false);
    }
  }

  async function runCheck() {
    setCheck("running");
    setNotice(null);
    try {
      setCheck(await api.checkClaudeCodeToken());
    } catch (e) {
      setCheck(message(e));
    }
  }

  async function remove() {
    setRemoveError(null);
    try {
      setStatus(await api.deleteClaudeCodeToken());
      setConfirmRemove(false);
      setCheck(null);
      setNotice("Token removed.");
    } catch (e) {
      setRemoveError(message(e));
    }
  }

  const stored = status?.has_token === true;
  const saved = savedText(status?.saved_at ?? null);
  const hint = `${uid}-hint`;
  const errorId = `${uid}-error`;

  return (
    <Card className="space-y-3">
      <div className="border-b border-zinc-800/80 pb-3">
        <h2 className="text-sm font-semibold text-zinc-100">Claude Code login (all projects)</h2>
        <p className="text-xs text-zinc-400">
          Claude Code workers in the worker sandbox never see your own Claude login. They log in
          with a token of their own, used by every project that sandboxes them.
        </p>
      </div>

      {loadError && (
        <p role="alert" className="text-xs text-rose-300">
          Could not load the token's status: <Prose text={loadError} />
        </p>
      )}
      {status === null && !loadError && (
        <div className="flex items-center gap-2 text-xs text-zinc-400">
          <Spinner size={12} /> Loading…
        </div>
      )}

      {status !== null && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-zinc-800/80 bg-zinc-950/60 px-3 py-2">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <span className="text-sm font-medium text-zinc-100">Sandbox token</span>
            <Badge
              text={stored ? "Token stored" : "No token"}
              color={
                stored
                  ? "bg-emerald-950/70 text-emerald-300 border border-emerald-800/70"
                  : "bg-amber-950/60 text-amber-200 border border-amber-800/70"
              }
            />
            {stored && saved && <span className="text-[11px] text-zinc-400">{saved}</span>}
          </div>
          {!editing && (
            <div className="flex shrink-0 flex-wrap gap-1.5">
              {stored && (
                <Button size="sm" onClick={() => void runCheck()} disabled={check === "running"}>
                  {check === "running" ? "Checking…" : "Check token"}
                </Button>
              )}
              <Button size="sm" variant={stored ? "default" : "primary"} onClick={startEditing}>
                {stored ? "Replace" : "Add token"}
              </Button>
              {stored && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    setRemoveError(null);
                    setConfirmRemove(true);
                  }}
                >
                  Remove
                </Button>
              )}
            </div>
          )}
        </div>
      )}

      {status !== null && !stored && !editing && (
        <p className="text-xs text-amber-200">
          Projects that run Claude Code workers in the sandbox cannot start them until a token is
          stored.
        </p>
      )}

      <p role="status" aria-live="polite" className="text-xs text-emerald-300 empty:hidden">
        {notice}
      </p>

      {check === "running" && (
        <p className="flex items-center gap-2 text-xs text-zinc-400">
          <Spinner size={12} /> Asking Claude Code to run one command in a sandbox…
        </p>
      )}
      {check !== null && check !== "running" && <CheckLine check={check} />}

      {confirmRemove && (
        <div
          role="alertdialog"
          aria-label="Remove the Claude Code token"
          className="space-y-2 rounded-lg border border-rose-900/60 bg-rose-950/20 px-3 py-2"
        >
          <p className="text-xs text-rose-100">
            Remove the token? Claude Code workers in the sandbox do not start without one.
          </p>
          {removeError && (
            <p role="alert" className="text-xs text-rose-300">
              <Prose text={removeError} />
            </p>
          )}
          <div className="flex gap-1.5">
            <Button size="sm" variant="danger" onClick={() => void remove()}>
              Remove token
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setConfirmRemove(false)}>
              Keep it
            </Button>
          </div>
        </div>
      )}

      {editing && (
        <form
          className="space-y-3 rounded-lg border border-indigo-900/60 bg-zinc-950/70 p-3"
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <ol id={hint} className="list-decimal space-y-1 pl-4 text-xs text-zinc-300">
            <li>
              In a terminal, run{" "}
              <code className="rounded bg-zinc-900 px-1 font-mono text-zinc-100">
                claude setup-token
              </code>
              . It opens your browser to log in with your Claude subscription.
            </li>
            <li>Paste the token it prints below. It is valid for one year.</li>
          </ol>
          <label className="block space-y-1">
            <span className="text-xs font-medium text-zinc-300">Token</span>
            <input
              ref={field}
              type="password"
              className={`${input} font-mono`}
              value={token}
              onChange={(e) => {
                setToken(e.target.value);
                setFormError(null);
              }}
              placeholder="sk-ant-oat01-…"
              autoComplete="new-password"
              spellCheck={false}
              aria-describedby={formError ? `${hint} ${errorId}` : hint}
              aria-invalid={formError ? true : undefined}
            />
          </label>
          {formError && (
            <p id={errorId} role="alert" className="text-xs text-rose-300">
              <Prose text={formError} />
            </p>
          )}
          <div className="flex flex-wrap gap-1.5">
            <Button type="submit" size="sm" variant="primary" disabled={saving}>
              {saving ? "Saving…" : "Save token"}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => {
                setEditing(false);
                setToken("");
                setFormError(null);
              }}
            >
              Cancel
            </Button>
          </div>
        </form>
      )}
    </Card>
  );
}

const TONE_CLASS: Record<CheckTone, string> = {
  ok: "text-emerald-300",
  warn: "text-amber-200",
  error: "text-rose-300",
};

function CheckLine({ check }: { check: ClaudeCodeTokenCheck | string }) {
  const { tone, text } =
    typeof check === "string"
      ? { tone: "error" as const, text: `Could not check: ${check}` }
      : checkOutcome(check);
  return (
    <p role={tone === "ok" ? "status" : "alert"} className={`break-words text-xs ${TONE_CLASS[tone]}`}>
      <Prose text={text} />
    </p>
  );
}

/** *text* with each piece between backticks shown as inline code. */
function Prose({ text }: { text: string }) {
  return (
    <>
      {codeSpans(text).map((piece, i) =>
        piece.code ? (
          <code key={i} className="rounded bg-zinc-900 px-1 font-mono text-zinc-100">
            {piece.text}
          </code>
        ) : (
          <Fragment key={i}>{piece.text}</Fragment>
        ),
      )}
    </>
  );
}
