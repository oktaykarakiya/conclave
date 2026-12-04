# Conclave

A portable, web-driven **autonomous AI coding team** you can attach to any git repository.

Conclave drives the **Claude Code** CLI, and optionally **opencode** with the models of your own
OpenAI-compatible endpoints, headless through a proven loop —
**plan → develop → multi-agent review → grounded verdict → green-gate → commit & merge** —
autonomously, controlled entirely from a web UI (you never edit files in the repo, not even
config). Out of the box it favours correctness over speed and cost: every task is planned, agents
reason at the highest level their model supports, and a green task waits on its branch until you
merge it (turn on **auto-merge** in Settings to let it merge itself).

> **Two engines.** Every model names its engine: `claude-code/<model>` (e.g.
> `claude-code/claude-sonnet-5-5`) runs on the **Claude Code** CLI, by default inside a sandbox
> with a token of its own (**Settings → Claude Code login**); `opencode/<provider>/<model>` (e.g.
> `opencode/qwen/qwen3.8-27b`) runs on **opencode** against a provider you add in **Settings →
> Model providers**, always inside a sandbox. Any other model string is refused.

## Highlights

- **Attach to any repo** — runs as a host daemon and operates via isolated git *worktrees*, so your
  working tree is never touched and the repo is never polluted.
- **Agent-ception planning** — a dedicated page where AI agents discuss and decompose a big goal into
  a reviewed, collapsible task tree; you can interject, and on approval the tasks land in the queue.
- **Web UI is the only control surface** — projects, tasks, live logs, and quarantine, all in the
  browser. Config lives in SQLite, not YAML files. Single-page-per-tab, responsive (works from your
  phone). Agents always get the whole task request and plan; only diffs and test/setup output are
  capped (the `context` settings), and every cut is marked in the prompt and shown in the Live tab.
- **A model per agent, on two engines** — each agent's `model` is `claude-code/<model>`
  (`claude-code/default` = Claude Code's own default model), or `opencode/<provider>/<model>`, so
  a Haiku tester or a self-hosted Qwen reviewer can sit beside an Opus planner. Claude Code
  workers run isolated by default: no MCP servers, user settings, skills or auto-memory, only the
  tools a coding task needs.
- **Sandboxed workers** — Claude Code workers (by default; `execution.sandbox_claude_code`) and
  opencode workers (always), and the setup and test commands of their tasks, run in a bubblewrap
  sandbox: system folders read-only, the task's worktree writable (the worker sees it at
  `/workspace`), a private home folder, git read-only, a network of its own (the internet, none of
  your machine's services), and nothing else of your machine: not your SSH keys, logins or other
  repositories. Sandboxed Claude Code logs in with a token of its own (`claude setup-token`,
  pasted into **Settings → Claude Code login**), never with yours. Projects attached before the
  sandbox existed keep Claude Code on the host until you switch it on.
- **Your own models** — **Settings → Model providers** keeps OpenAI-compatible endpoints (vLLM,
  llama.cpp, a hosted API) with their models and keys; a key or token is stored in Conclave's
  database and never shown again.
- **Repo intelligence** — repo context comes from the project's `AGENTS.md`, `CONCLAVE.md` or
  `CLAUDE.md`, sent to each agent once — no separate onboarding/analysis step.
- **Grounded verification + green-gate** — reviewer/security/tester verdicts must cite evidence that
  exists in the actual diff (hallucinated findings are downgraded), and `ruff + mypy + pytest` must be
  green before anything merges. Per-worktree venv provisioning so reviewers and the gate share the
  toolchain. A task with no test command fails instead of passing an empty gate, and a change that
  deletes, removes or skips pre-existing tests is flagged to the reviewers and, by default, never
  auto-merged.
- **Hardened engine** — atomic SQLite transactions, dependency-ordered task claims, crash-safe task
  lifecycle, reviewer-retry with a "no merge without a real review" guard, and bounded resource use.

## Prerequisites

- **Claude Code** installed (its native installer puts it in `~/.local/share/claude`). The
  launcher finds it on `PATH` or in its default install dirs (`~/.local/bin`, `~/.claude/local`);
  override with `CONCLAVE_CLAUDE_BIN`.
- **Python ≥ 3.12** and **git**. (Node ≥ 18 is only needed for frontend development.)
- For the worker sandbox (Linux): **bubblewrap** (`bwrap`, with unprivileged user namespaces) and
  **passt** (`pasta`, for the sandbox's own network; or set `execution.sandbox_network` to
  `host`). Without them, turn `execution.sandbox_claude_code` off to run Claude Code workers on
  the host (opencode workers need the sandbox).
- Optional, for `opencode/` models: **opencode 2** or later (set `CONCLAVE_OPENCODE_BIN`, or put
  it at `$CONCLAVE_HOME/engines/opencode/current/opencode`; else `opencode` on `PATH`).

## Quick start

First, make the token sandboxed Claude Code workers log in with (one time):

```bash
claude setup-token              # opens your browser to log in, then prints a one-year token
```

Paste it into **Settings → Claude Code login** once Conclave runs (**Check token** tries it).
Workers never use your own Claude Code login, and do not start without the token. (With
`execution.sandbox_claude_code` off, they run on the host with your login: run `claude` once to
log in.)

Then start Conclave:

```bash
./conclave                            # bootstraps a venv on first run, then starts the daemon
# open http://127.0.0.1:8700  (or http://<your-LAN-ip>:8700 from another device)
```

Every agent defaults to **Claude Opus 5.5** (`claude-code/claude-opus-5-5`), so the token is all
you need. Change models in the UI (**Config → agent defaults**, or per agent): e.g.
`claude-code/claude-haiku-5-5` for a tester, or `opencode/<provider>/<model>` once you add a
provider in **Settings → Model providers** (its tools outside the system folders, such as node,
go in **Sandbox tool folders**). Any other value is refused. Reasoning effort is automatic unless
you set one: `xhigh` on Claude Code, none on opencode models; a level the model lacks is clamped
to the nearest one it has. The planner runs before every task
(raise **Planner threshold** in Settings to plan only longer requests).

Then, entirely in the web UI:

1. **Attach project** — give it a name and the absolute path to a git repo. Repo context is supplied
   by its rule files (`AGENTS.md`, `CONCLAVE.md` or `CLAUDE.md`), which Conclave sends to each agent
   once.
2. **Plan or create a task** — use *Agent-ception* to decompose a big goal, or create a task directly;
   approve it (or auto-approve) and watch the team on the **Live** tab: plan → develop → grounded
   review → green-gate → commit to the task's branch.
3. **Review and merge** — read the task's diff and merge it into your target branch, or turn on
   auto-merge so green tasks merge themselves.

Conclave never touches your working tree: each task runs in an isolated git *worktree* under
`~/.local/share/conclave/` (override with `CONCLAVE_HOME`). Host/port via `CONCLAVE_HOST` /
`CONCLAVE_PORT`.

The **History** tab keeps every agent's prompt and reply for 90 days by default (**Settings →
Global settings**; `0` keeps them forever). Its **Export interaction logs** button writes them
all to `$CONCLAVE_HOME/INTERACTION_LOGS.jsonl` (JSON Lines), or to `INTERACTION_LOGS.parquet`
(ZSTD Parquet) once the optional `observability` extra is installed:

```bash
.venv/bin/pip install -e ".[observability]"   # adds pyarrow to the launcher's venv
```

## Security model

Conclave is a **single-user, personal tool** and is **intentionally unauthenticated** — it can
configure and run shell commands on the host (that's the point). It defaults to binding `0.0.0.0`
so you can reach the UI from your phone on your home network. **Run it only on a trusted network.**
Set `CONCLAVE_HOST=127.0.0.1` to restrict it to loopback. Multi-user auth/RBAC is out of scope.

## Status

The autonomous task-queue engine, Agent-ception planning, web UI, and quarantine are complete and
hardened (`ruff` + `mypy --strict` clean). Agents run on Claude Code, with cost/token usage read
from its own `stream-json` result, or on opencode in the worker sandbox, with token usage from its
JSON events; per-agent MCP grants and scoped access for Claude Code workers are separate tasks. On the roadmap
(see `TODO.md`): the continuous **Autonomous Bug-Fixer** mode, BMad-style scale-adaptive planning,
post-mortem agent, notifications, and true token streaming.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q                    # deterministic; a fake provider stands in for the engine — no LLM cost
ruff check src tests && mypy # lint + strict types

cd frontend && npm install && npm run build   # rebuild the SPA into the daemon's static dir
npx tsc --noEmit                              # strict TS
```

## License

Conclave is an independent personal project, written and owned by Oktay Karakiya. It is not owned
by, or affiliated with, any employer or other organization. It is source-available under the
[Business Source License 1.1](./LICENSE):

- Free, with no license needed: production use in any organization with up to 3 people using
  Conclave and up to 3 repositories it works on; personal projects of individuals; non-profit and
  educational use; and any non-production use (evaluation, testing, development).
- Commercial license required: use beyond those limits, or offering Conclave to third parties as a
  hosted, managed or embedded service. Contact the Licensor through this repository.
- Each version converts to the Apache License 2.0 four years after it is published.

Versions published before this license was introduced (up to and including commit `a7352d3`) were
released under the MIT License and remain available under it.
