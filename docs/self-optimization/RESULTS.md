# Run 1 (2026-10-31) — developer bake-off: Opus 5.5 (xhigh, Claude Code) vs DeepSeek V4.1 Flash (max, opencode)
Held constant: planner Opus 5.5 xhigh + research persona; reviewer Opus 5.5 high; tester/security/conditional = V4.1 Flash; same base commit; same gate.

## R1 conclave_get_task_diff — winner: FLASH (merged as 16d9dd9)
| | Opus | Flash |
|---|---|---|
| hidden tests | 8/8 | 8/8 |
| gate | green 507 | green 506 |
| attempts / reviewers | 1 / 8 pass | 1 / 8 pass |
| dev time / cost | 8.2 min / $1.59 | 5.8 min / $0.036 |
| review notes | typed pydantic model; git failure -> RuntimeError -> 500; `git add -A` writes blobs | intent-to-add (no object writes); all git failures -> 4xx; hot-reload rank + test; dict payload |
(R1 first run invalidated: router hot-reload bug sent Flash dispatches to Claude; fixed in 062367a.)

## R2 conclave_merge_task — winner: OPUS (merged as fast-forward)
| | Opus | Flash |
|---|---|---|
| hidden tests | 6/6 | 6/6 |
| gate | green 518 | green 516 |
| attempts / reviewers | 1 / all pass | 1 / all pass |
| dev cost | $1.40 | $0.022 |
| review notes | separate 88-line engine/task_merge.py (orchestrator untouched); enum value comparisons (hot-reload safe); reuses _find_task_branch | +113 lines in 2.8k-line orchestrator.py; moved _find_task_branch into orchestrator; `is` enum checks |
Both: target_sha read after the merge lock is released (minor race) — follow-up.

## R3 commit failure — winner: FLASH (narrow; cherry-picked as 99e3e2e)
| | Opus | Flash |
|---|---|---|
| hidden tests | 2/2 | 2/2 |
| gate | green 509 | green 509 |
| attempts / reviewers | 1 / all pass | 1 / all pass |
| dev cost | $0.58 | $0.011 |
| review notes | equivalent logic; logs blocked-descendant count | equivalent logic + failed merge checkpoint (UI), named constant, exit_code in event |
Combined self-optimize (R1+R2+R3): ruff/mypy clean, 521 passed, tsc ok.

## Overall
Correctness: tied 3/3 (every hidden test passed by both, every task passed all reviewers on attempt 1).
Quality edge: R1 Flash (spec strictness), R2 Opus (architecture), R3 Flash (thoroughness, marginal).
Developer cost: Opus $3.57 vs Flash $0.069 total (~52x). Developer time: Flash faster each round.
Caveat: tasks were small-to-medium; large cross-cutting changes not yet measured.

# Run 2 (2026-11-01/02) — downstream feedback queue (W1–W7)

Source: feedback from a Windows install tracking `master` (prompt truncation, settings layering,
Windows test defects), verified against the code before any task was written. One task at a time on
`self-optimize`; the pilot read every diff before `conclave_merge_task`.

Setup: planner Opus 5.5 (W1 xhigh, W2–W7 max); developer V4.1 Flash max for W1, Opus 5.5 max for
W2–W7 (owner decision 2026-11-01); reviewer + security Opus 5.5 high; tester and conditional
reviewers V4.1 Flash max. Costs are as the engines report them: Claude Code reports a notional
cost against the subscription, not money.

| Task | Attempts | Caught on attempt 1 (by) | Tests after | Reported cost (planner / developer / reviewers) |
|---|---|---|---|---|
| W1 Windows tests + CI | 1 | — (planner also found 6 more fixed-count waits) | 533 | 1.29 / 0.02 / 0.65 |
| W2 no silent prompt caps | 2 | baseline test output still cut to 200 lines (architect, Flash) | 577 | 11.26 / 25.66 / 3.27 |
| W3 gate integrity | 2 | `.js` tests and multi-line `it(` slipped through the guard (risk, Flash) | 661 | 9.11 / 30.86 / 3.10 |
| W4 settings layering | 2 | delta storage could move a project's merge branch (reviewer, Opus) | 727 | 8.17 / 20.65 / 3.27 |
| W5 quality-first defaults | 1 | — | 785 | 10.39 / 14.03 / 1.68 |
| W6 workflow evolution | 1 | — | 822 | 8.94 / 14.90 / 1.64 |
| W7 cancel + attach | 1 | — | 836 | 11.00 / 10.17 / 1.22 |

Observations:
- Every second attempt was triggered by a grounded reviewer finding that the gate alone would not
  have caught; two of the three came from the cheap Flash seats, one from the Opus reviewer. Keeping
  a full, mixed-model panel paid for itself.
- Opus planners at max effort cited official docs and repository lines in every plan and found work
  the specs missed (W1: six more flaky waits; W2: `run_tests` trimmed all output at the source).
- No test was weakened: the few removed tests covered deleted code and were replaced, and every new
  skip marker in the tests is test data for the integrity parser.

# Run 3 (2026-11-17/18) — worker isolation, usage limits, review completeness, backlog (W8–W18)

Owner decisions: Claude only (every seat `claude-code/claude-opus-5-5`, project-scoped: planners
and developer `max`, reviewers `xhigh`); fix every flaw found, including new ones, with complete
tests; a usage limit must pause the work and continue seamlessly after the reset; push when done.

Method: the pilot wrote each spec from measurements on this host, then a hidden acceptance test
(`hidden-tests/`) from the spec alone, and checked that it fails on master for the right reason.
After the developer finished, the pilot snapshotted the worktree, ran every hidden test so far and
the full suite on the snapshot, read the diff, checked the committed branch was byte-identical to
the snapshot, and only then called `conclave_merge_task`. Each wave was deployed (SQLite backup,
stop, fast-forward `master`, start) before the next one began, so later waves ran on the fixes of
earlier ones. Costs are the engine's notional subscription cost, as reported.

| Task | Attempts | Caught on attempt 1 (by) | Tests after | Reported cost (planner / developer / reviewers) |
|---|---|---|---|---|
| W8 Claude Code worker isolation | 1 | — | 859 | 4.44 / 6.18 / 11.46 |
| W9 usage-limit wait and resume | 2 | a `rate_limit_event` with `status: rejected` but `isUsingOverage: true` (paid extra usage, request served) was read as a refusal: the paid result thrown away and the gate closed for 4 h (tester) | 942 | 8.88 / 24.53 / 24.55 |
| W17 Claude Code worker tool scope | 1 | — | 966 | 8.49¹ / 5.35 / 6.94 |
| W10 opencode worker isolation | 1 | — | 992 | 5.26 / 4.03 / 9.11 |
| W11 rule files once per engine | 1 | — | 1103 | 5.88 / 7.37 / 7.64 |
| W12 review and plan completeness | 1 | — | 1120 | 12.11 / 9.38 / 9.30 |
| W13 engine backlog fixes | 1 | — | 1243 | 12.49 / 16.10 / 10.86 |
| W14 MCP stdio safety, enum identity | 1 | — | 1252 | 4.98 / 5.92 / 5.92 |
| W15 MCP parity, compact answers | 1 | — | 1259 | 5.80 / 7.45 / 6.73 |
| W16 interaction-log retention, honest export | 1 | — | 1275 (+1 skipped without pyarrow) | 5.30 / 7.87 / 5.76 |
| W18 evolver respects rejections, follow-ups | 1 | — | 1307 (+1 skipped) | 6.57 / 8.72 / 6.77 |

¹ Recorded as 13.01: the double count of a resumed Claude Code session that W13 fixed.

Usage limits, live (Claude Code 2.1.326/2.1.327, the five-hour window): each hit closed the
engine's gate, the dispatch waited for the reset and resumed the same session
(`quota.waiting` → `quota.resumed`, `resumed_session: true`); no attempt was consumed, nothing
failed, and no reviewer was skipped:
- W17's planner, 2026-11-17 12:56 UTC: waited 4,492 s.
- W12's planner, 18:28 UTC: waited 2,558 s.
- W12's `risk` reviewer, 20:05 UTC: waited 14,728 s overnight, verdict at 00:11, commit at 00:15.
- The laptop was rebooted at 00:35: the systemd user service restarted the daemon at boot, with
  nothing in flight and nothing lost.

Before W9 (`e2e/` harness: scratch daemon, a fake `claude` emitting Claude Code's measured
refusal stream), one refusal burned all three developer attempts in the same second, the
post-mortem hit the same limit, the task failed with `max_retries`, and the workflow evolver
proposed growing the review panel over a usage limit.

Flaws found while piloting, beyond the specs, and fixed in the same run:
- isolated workers could still message other Claude sessions on the host (`SendMessage`,
  `ListAgents`), schedule wake-ups, and a background `pytest` woke the planner for a second turn
  (W17);
- a resumed Claude Code session's cost was counted twice (W13);
- a failed attempt or task never said why (W13);
- `GET /mcp` answered 200 JSON, so the pilot's own MCP client re-polled it every second: 392,577
  requests in two days (W14; after deploy, two 405s and the client stops);
- the evolver re-proposed the rejected "make risk optional" change after every clean task (ten
  times, N = 9 to 19), and read a removed test command or an infra gate failure as a quality
  failure (W18; after deploy, a manual evolve computed the same change and returned
  `suppressed_by` with nothing stored);
- MCP responses too large for a pilot's context (a 110k-character `conclave_get_task`, a 20k-token
  echo for a one-line decision) (W15; after deploy, a rejection answers in seven lines).

Observations:
- One second attempt in eleven tasks: the panel caught a real money-and-availability defect that
  every gate and the other seven reviewers passed. Hidden tests found no defect the panel missed.
- Opus planners at `max` read the installed Claude Code bundle and the opencode source to verify
  behaviour before planning (W9: the real refusal stream; W14: which client versions mishandle a
  405 or a 404), instead of trusting the spec.
- The test-integrity guard flagged one removed test (W14): the rewrite of the stdio fallback
  test, intended by the spec; the duplicate-execution guarantees it held were kept.

## Run 3, part 2 (2026-11-18) — audits A1–A3 and their follow-ups (W19)

After W18 was pushed, Conclave audited its own providers (A1), engine (A2) and MCP/web/database
layers (A3). Each audit task asked for defects against the repository's own contracts, every one
demonstrated by a test that fails on the old code before it is fixed, plus a SUSPECTED list (could
not demonstrate) and a NOT A DEFECT list (checked and found correct). An empty diff was an
acceptable answer. The planners did the reproduction themselves (throwaway scripts against HEAD,
deleted afterwards), so the plan was already a list of confirmed defects.

| Task | Attempts | Defects fixed | Tests after | Reported cost (planner / developer / reviewers) |
|---|---|---|---|---|
| A1 providers | 1 | 9 | 1332 (+1 skipped) | 10.05 / 7.14 / 7.50 |
| A2 engine | 1 | 13 | 1374 (+1 skipped) | 10.01 / 12.10 / 8.07 |
| A3 MCP, web, database | 1 | 15 | 1413 (+1 skipped) | 11.55 / 11.76 / 7.57 |
| W19 audit follow-ups | 1 | 8 items | 1448 (+1 skipped) | 2.19² / 17.17 / 8.90 |

The most serious defects found:
- A1: a crashed or error-ended Claude Code run kept its raw transcript as the answer and could be
  ok, so a crashed reviewer whose transcript contained "VERDICT: pass" counted as a pass.
  Cancelling a dispatch left the CLI running; a large prompt to a CLI that exited early crashed
  the dispatch; the process group was looked up after its leader was reaped; UTF-8 characters
  split across reads and JSON lines split on U+2028 were garbled; the usage of opencode attempts
  that were retried was dropped.
- A2: a failed `git worktree add` during a merge deleted the committed, reviewed branch and
  answered 500; a workflow with a developer but no merge node deleted the work and still ended
  `done`; a target branch that moved during a fast-forward lost the commit that moved it; a target
  checked out in a linked worktree was moved underneath it; the first verdict block in a reply
  decided instead of the last; quarantine exclusions were appended to whatever command came last
  (`pytest && mypy` passed them to mypy); a cancel did not stop a running setup, baseline or gate
  command; one raising parallel reviewer left the others running unawaited; a retry's history cut
  the previous diff to 1,500 characters without a marker.
- A3: a cancel landing on a transaction's `BEGIN` left the shared connection inside a transaction nobody owned, so every later transaction failed; two concurrent config writes (project or global) both answered 200 and kept only the last one's change, and the same for two MCP workflow edits; two requests with one `Idempotency-Key`, or two attaches of one path, both ran; an invalid agent override was stored and then failed every dispatch of that agent; a cancel could overwrite a task a worker had just claimed; huge or non-finite numbers, an unknown project or a dead parent task reached SQLite or waited forever instead of a 4xx; the stdio bridge died on a reply that was not JSON.

Found while piloting the audits, fixed in W19:
- parallel reviewers share one worktree: in A1, two reviewers swapped the old provider files in to
  prove the new tests fail on them while a third ran the full suite, which showed 14 unexplained
  failures (the commit was safe: the reviewed tree is restored before the gate);
- an isolated worker's isolation variables could be overridden by an `env` block in the
  repository's `.claude/settings(.local).json` (Claude Code applies it over the inherited
  environment; `--settings` outranks it);
- `execution.review_rounds_max` and an `on_fail` edge's `max_iterations` were accepted, shown and
  raised by the evolver, but never bounded anything;
- since A2, a retry prompt sent the newest rejected diff twice (A2's performance reviewer).

Efficiency: after A1, the run's usage was 34% developer, 32% planner, 13% tester, and 22% for the
other seven reviewers, which had not failed a change in 13 tasks. The owner delegated the trade-off
to the pilot; five reviewers (architect, risk, legal, devops, performance) went from `xhigh` to
`high`, and W19's planner ran at `high` on a fully verified spec. Risk stayed mandatory. In A2,
right after the change, the risk reviewer cost 0.70 against 1.35 in A1 and still verified the gate.

Usage limits, live: A2's planner hit the five-hour limit at 16:21 UTC, waited 3,577 s and resumed
the same session at 17:21; W19's developer hit it at 21:32, waited 2,894 s and resumed at 22:21
(`resumed_session: true` both times); nothing failed. With the reviewers at `high`, the five-hour
window lasted about four hours of this work instead of about two.

Verified live after deploy: a query on `secrets` answers 400; the real Claude Code CLI accepts the
isolated invocation with its inline `--settings` (one Haiku call answered normally).

² W19's planner at `high` on a spec the pilot had verified line by line (A1–A3's planners ran at
`max`: 10–11.55). Run 3 in all: 15 tasks, 406.68 reported.

## Run 3, part 3 (2026-11-20) — the backlog's leftovers (W20–W23)

After the audits the backlog held nine open items. Two wait on outside resources and stay open: a
persona-first prompt-order A/B needs a funded DeepSeek account, and staggered parallel reviewers
need a usage measurement first. The rest were fixed in four tasks, each item first demonstrated by
a test that fails on the old code. W20 ran with the planner (two of its items were only suspected
and had to be reproduced first). W21–W23 ran without it, because the pilot had checked against the
code everything their specs named. Every task passed on its first attempt.

| Task | Attempts | Fixed | Tests after | Reported cost (planner / developer / reviewers) |
|---|---|---|---|---|
| W20 backlog leftovers | 1 | 6 items | 1471 (+1 skipped) | 9.58 / 11.74 / 9.23 |
| W21 deterministic waits | 1 | every fixed wait in 18 test files | 1476 (+1 skipped) | – / 14.20 / 7.57 |
| W22 live runs never approved | 1 | 1 | 1488 (+1 skipped) | – / 6.28 / 4.50 |
| W23 event stream completeness | 1 | 3 | 1520 (+1 skipped), 15 SPA | – / 10.74 / 7.07 |

What changed:
- W20 fixed six items. W20's planner reproduced all six on HEAD before planning, including the
  two that were only suspected.
  - Reviewers now get the baseline's pre-existing failures, so they no longer blame those on the
    diff.
  - An unknown id answers 404 on REST, where MCP already answered `isError`: tasks, quarantine,
    events and verdicts, project delete, pause and resume. A project delete for an unknown id had
    emitted `project.deleted` for a project that never existed. The SPA now treats a 404 on
    detach as already detached.
  - The cancel fallback for a task waiting for approval is now conditional, so it cannot
    overwrite an approval.
  - An operator's node completion applies only to the attempt it was posted for. One posted for
    an earlier attempt is dropped with a `log` event.
  - The approval waiter is registered before the task reads `waiting_for_approval`, so an
    approval landing meanwhile cannot let a parallel tick claim the running task.
  - Every writer of a workflow graph takes one lock: MCP edits, REST `PUT`, the evolver,
    templates, reverts and config writes.
- W21 makes the suite pass on a loaded host.
  - Found live: while another project compiled on the host (load average about 40), a planning
    test failed on every run, on master too. It slept a fixed 0.1 s, then asserted that background
    work had happened. The full suite took 24 minutes instead of 6.
  - Every wait for background work now polls for its condition through one helper,
    `tests/waits.py`. Its 60 s deadline only bounds a failure.
  - The complexity check compares two input sizes on CPU time instead of an absolute time.
  - The pilot's check: with pytest and two busy loops pinned to one core, master's test failed
    2 runs of 3, while W21 passed 3 of 3 and its full suite passed (1,475 passed in 26 minutes).
- W22: found by W20. Completing a node other than the one a live run waits at, or an approval
  landing between two waits, fell back to writing `approved` for a running task. While the run
  is live, the four fallbacks now signal its waits instead (`release_or_approve`). A task whose
  run is gone (after a daemon restart) is still set `approved`, so a worker resumes it.
- W23: the backlog's WebSocket item, checked, was a real defect with two more behind it:
  - the SPA reacted only to the last event of a burst (an effect over React state holding the
    latest event);
  - a reconnect lost what was emitted meanwhile;
  - the bus's overflow flag was never sent.

  The fixes:
  - `/ws/stream` and SSE `/api/events/stream` replay the persisted events after `after_id`,
    capped at 1,000. SSE also takes `Last-Event-ID` and sends `id:` lines.
  - A `stream.gap` frame marks lost events.
  - The SPA handles each event through stream listeners and refetches on a gap.
  - The SPA has its first unit tests: vitest in the node environment, on a pure module.

No usage limit was hit in this part. Run 3 in all: 19 tasks, 487.58 reported.

## Run 3, part 4 (2026-11-20/21) — sandboxed opencode workers (W24)

The owner's direction for Conclave: every agent runs in an isolated Claude Code or opencode session
that gets only what its task needs, and never attaches to the operator's own sessions. Checked on
2026-11-20, isolated opencode workers fell short of that:
- they filed their sessions in the operator's own opencode history: 1,507 of its 3,560 sessions were
  Conclave workers;
- they loaded the operator's global opencode config (default model, permission rules, every
  provider) and global instructions;
- they and the commands they ran could read every credential the operator had stored (W24 hid
  only the operator's opencode credentials from opencode itself; see part 5 for what the
  commands could still read).

Moving opencode's folders through `XDG_*` or `HOME` would not do: opencode's bash tool runs every
command with opencode's own environment, so the worker's commands would lose their tools and
caches. W24 uses bubblewrap instead, which changes only what the sandboxed processes see.

| Task | Attempts | Fixed | Tests after | Reported cost (planner / developer / reviewers) |
|---|---|---|---|---|
| W24 sandboxed opencode workers | 2 | 3 | 1584 (+1 skipped), 15 SPA | – / 26.19 / 20.04 |

What changed:
- `execution.worker_sandbox` (`auto` built-in, `required`, `off`): an isolated opencode worker runs
  under `bwrap --dev-bind / / <mounts> --die-with-parent`. Its model provider's own folders
  (`$CONCLAVE_HOME/opencode-homes/<provider>/{config,data,state}`) are mounted over the operator's
  opencode folders.
- Those folders hold the worker's sessions, and only its provider's block of the operator's config
  and its API-key credential. An OAuth login is refused, because opencode would refresh it and could
  sign the operator out.
- `~/.claude/CLAUDE.md` does not exist in the sandbox. Every other path, and the `HOME` and `XDG_*`
  values the worker's commands see, stay as they are.
- Without bubblewrap, `auto` runs as before. It warns once per daemon and records a `log` event per
  task and planning session, each naming the cause and the fix. `required` fails the dispatch
  instead.

The tester rejected the first attempt with a real defect: bubblewrap refuses to mount onto a
symlink. A dotfiles setup that makes `~/.config/opencode` a symlink would have failed every
sandboxed dispatch under the default `auto`, with bubblewrap's raw message. The second attempt
resolves every mount path, and reports any setup failure with its cause and the fix.

The pilot's checks:
- The hidden tests (`hidden-tests/test_hidden_w24_opencode_home.py`, 14) run a fake opencode that
  resolves its folders, credentials and instructions as opencode does. On master, 9 failed for
  the intended reasons. On W24, all passed with real bubblewrap.
- An end-to-end check (`e2e/w24_opencode_e2e.py`) runs the real opencode CLI (1.19.5) behind
  Conclave's provider, against a fake OpenAI-compatible model on 127.0.0.1 that asks for one bash
  command.
  - On master it showed the operator's global `AGENTS.md` in the system prompt, and the operator's
    opencode folders written: a session, the log, snapshot repositories, and opencode rewriting
    the operator's `opencode.json` to add `$schema`. The worker's command could read every
    credential.
  - On W24 all 12 checks pass: only the dispatch's key reached the model, no global instructions
    were sent, the operator's folders stayed byte-identical, the session stayed under
    `$CONCLAVE_HOME`, and the command saw the operator's `XDG_*` folders and tools unchanged.
- Live after deploy: the daemon finds bubblewrap, and reads the operator's real opencode config (six
  providers and the default model) without writing to it.

No usage limit was hit. Run 3 to here: 20 tasks, 533.81 reported.

## Run 3, part 5 (2026-11-21/23) — the sandbox, hardened (W24b)

After W24 was pushed, an automated security review of it raised two findings. The pilot
checked both and found a third defect while doing so:
- **Credential copies.** Conclave's copies of the other providers' credentials
  (`$CONCLAVE_HOME/opencode-homes/<provider>/data/auth.json`) were readable by a worker's
  commands: `--dev-bind / /` showed the whole folder. Confirmed.
- **Host processes.** The sandbox shared the host's PID namespace. A worker's command saw 591
  host processes and read their command lines. On this host, unprivileged bubblewrap denied
  their environments and root folders; where bubblewrap is setuid, those are readable too.
- **The daemon's config.** Its `OPENCODE_CONFIG_CONTENT` reached sandboxed workers. W24
  already dropped the other operator-config variables.
- **Found by the pilot: a stop left processes running.** Live with the real opencode CLI,
  sandboxed and not, a cancelled dispatch left its bash tool's command (`sleep 397`) running.
  opencode starts each command in a session of its own, beyond the process group Conclave
  killed. The gate's `run_shell` had the same gap, plus one more: it skipped SIGKILL once the
  shell had exited, so a child that ignored SIGTERM survived.
- **The docs overstated W24.** They said a sandboxed worker got none of the operator's other
  credentials. Its commands still run as the operator and can read any file the operator can:
  SSH keys, cloud logins, other repositories and Conclave's own database.

| Task | Attempts | Fixed | Tests after | Reported cost (planner / developer / reviewers) |
|---|---|---|---|---|
| W24b sandbox hardening | 1 | 6 | 1621 (+1 skipped), 15 SPA | – / 17.00 / 7.87 |

What changed:
- **Sandbox.** An empty tmpfs over `opencode-homes` comes before the provider's own binds.
  bubblewrap resolves a bind's source on the host, so those binds still work.
- **Own PID namespace.** The sandbox gets `--unshare-pid --proc /proc`, and the probe now
  tests those options too.
- **No daemon config.** A sandboxed worker and its MCP discovery run without the daemon's
  `OPENCODE_CONFIG_CONTENT`.
- **Every stop ends every process** (`procs.py`, used by both kill helpers). Every process
  Conclave may stop early gets a fresh `CONCLAVE_RUN_TOKEN`, set last. A stop records the
  process's descendants with their start times before the first signal, then sends SIGTERM.
  After the grace period it always sends SIGKILL to the group and to the same descendants. On
  Linux it also kills every process of the user whose environment holds the token, which
  catches a daemonized server. It never signals a process with another token, or none.
- **Docs.** AGENTS.md, the pilot guide, the field texts and the Settings text now state what
  the sandbox guarantees and what it does not cover. Per-agent scoped access is planned.

The pilot's checks:
- **Hidden tests** (`hidden-tests/test_hidden_w24b_sandbox_hardening.py`, 17 tests): on master,
  15 failed for the intended reasons and 2 guards passed.
  - Two failed at first on W24b because of a flaw in the hidden tests: inside the new PID
    namespace, a child's own pid is the sandbox's number.
  - The W24b tests, and W24's cancel test, now find the child on the host by an inherited
    variable and its `NSpid`. All 31 W24 and W24b hidden tests then passed, and on master the
    leak tests still failed with "process survived".
- **Full gate** on a snapshot: 1621 passed, 1 skipped. The SPA bundle rebuilt byte-identical.
- **End to end** with the real opencode CLI after deploy (`e2e/w24_opencode_e2e.py`, now 16
  checks in 3 dispatches):
  - On W24, three checks failed: another provider's copy was readable, 591 host processes were
    visible, and a cancel left the tool's command running.
  - On W24b, all checks pass sandboxed: the command sees 5 processes and nothing survives.
    Without the sandbox, the cancel also leaves nothing.

The Claude Code engine hit its weekly usage limit during the review. Conclave waited for the
reset, about 45 hours, then resumed the four unfinished reviewers in their own sessions. All 8
reviewers passed, with nothing failed or retried. Run 3 in all: 21 tasks, 558.68 reported.

On 2026-11-23 the owner decided to remove the opencode engine and use Hermes Agent instead. W24
and W24b's opencode parts go with it. `procs.py` and the bubblewrap probe are engine-agnostic
and stay.

## Run 3, part 6 (2026-11-23) — Claude Code is the only engine (W25)

On 2026-11-23 the owner decided to remove the opencode engine: Claude Code is the default and only
engine, and Hermes Agent is postponed, to be tried later as an opt-in second engine. W25 removes
opencode end to end and makes every model name its engine.

| Task | Attempts | Fixed | Tests after | Reported cost (planner / developer / reviewers) |
|---|---|---|---|---|
| W25 remove opencode | 3 | 2 review catches | 1492 (+1 skipped), 15 SPA | – / 41.02 / 37.98 |

What changed:
- **Removed.** The opencode provider and the bubblewrap worker sandbox (`providers/opencode_cli.py`
  and `providers/sandbox.py`, about 1,440 lines, with their 3,100 lines of tests). Also gone:
  - `execution.worker_sandbox`, and the agent and node settings only opencode read (`cli_agent`,
    `thinking`, `pure`);
  - the opencode quota keys and rule-file branches;
  - the `gemini-flash-lite-swarm` preset;
  - the launcher's opencode discovery and `CONCLAVE_ENGINE`.

  `procs.py` stays: every stop still ends every process.
- **Every model names its engine**: `claude-code/<model>`. Any other value gets a 4xx that names
  the accepted form, wherever a model can be set: REST (so the SPA's saves too), MCP and the
  Store's publish. The default is `claude-code/claude-opus-5-5`; the pickers offer Opus, Sonnet and Haiku 5.5;
  the CLI's aliases (`claude-code/opus`, `sonnet`, `haiku`, `default`) are accepted.
- **Migration 15** cleans every stored config: projects, config presets (`global-defaults`
  included), Store workflows, and both graphs of every workflow version and proposal.
  - A model that names no engine is dropped and inherits the default; a node's becomes `None`.
  - The retired keys are dropped.
  - The gemini preset is deleted.
  - The step is idempotent and logs each changed row.
- **At start** the daemon deletes `$CONCLAVE_HOME/opencode-homes` (Conclave's copies of opencode
  credentials) and names `CONCLAVE_ENGINE` and `CONCLAVE_OPENCODE_BIN` in one warning when set.
- **Hot reload.** A self-merge reload keeps the daemon's router object. Every dispatch now runs on
  a router of the code loaded last (`current_router`), so reloading this change cannot break
  dispatches.

The review: each of the first two attempts was stopped by one grounded catch.
- **Attempt 1, tester:** the Store's publish paths skipped the model check of `agent_overrides`.
- **Attempt 2, risk:** after a self-merge, the hot reload kept the old router, whose `run_agent`
  called the new one-argument `resolve_engine` with two arguments. Every dispatch would have
  failed with a TypeError until a restart.
- **Attempt 3:** all 8 reviewers passed.

The pilot's checks:
- **Hidden tests** (`hidden-tests/test_hidden_w25_remove_opencode.py`, 11 tests): on master, 10
  fail for the intended reasons and the guard passes; on W25 all 11 pass.
- **Store probe:** REST and MCP publish of bad presets and workflows. 0 problems.
- **Full gate** on the committed branch: ruff and mypy clean, 1492 passed and 1 skipped, tsc
  and vitest (15) clean; the SPA bundle rebuilt byte-identical.
- **Migration 15 on a copy of the live data:** every project and the global settings load with the
  default `claude-code/claude-opus-5-5`, and stored workflow versions lose only the retired keys.
  Each project's resolved model and effort per agent were checked afterwards.
- **A scratch daemon on the committed code** warned about `CONCLAVE_ENGINE` and deleted a planted
  `opencode-homes`.
- **Headless Chromium**, Settings and Agent Studio at 1440 and 390 px, dark and light:
  - no console errors, failed requests or horizontal overflow;
  - no opencode, sandbox or DeepSeek text left;
  - the Claude Code connect card spans the width, and the isolation card shares its row.

Run 3 in all: 22 tasks, 637.68 reported. The flow work, the UX waves, the `.conclave/` copy, MCP
grants and per-agent access continue in chat (owner, 2026-11-23): faster than a full review panel
per change, with the same gate and the pilot's browser checks.

## Run 3, part 7 (2026-11-23) — the UI audit's blockers (U1, in chat)

The owner asked for an impeccable UI and for the remaining work to be done in chat. The pilot
audited the web UI first (217 screenshots: every view at 1440 and 390 px, dark and light, plus
keyboard, contrast and console measurements) and found 5 blockers and 19 major issues. This part
fixes the blockers and three of the major ones. A helper agent implemented them in a worktree;
the pilot reviewed the diff, ran the gate and checked every changed screen in headless Chromium,
then fixed what those checks found.

What changed:
- **The last step of a task is in the UI.** A Changes tab shows the files, their +/- counts and a
  unified diff per file; a done task opens on a "Ready to merge" banner with **Merge into
  `<target>`**, confirmed in a dialog that names the branch and the target and shows the server's
  refusal (a conflict says what to do next). Cards and the header say Ready to merge, Merged or
  Done, and every other state in words (Running, Failed, Cancelled).
- **Merge state comes from the server:** each task has `merged` (from its merge events, or a merge
  summary once events are pruned; one query per list) and `ready_to_merge` (done, not merged, and
  its branch still holds a commit the target lacks: one `git for-each-ref --no-merged` per list).
  A branch merged or deleted outside Conclave reads "Done · nothing to merge". REST and MCP agree.
- **Built-in presets no longer turn auto-merge on** (migration 16 fixes the stored rows by name;
  operator-published presets and every project's own settings are untouched). The Settings hint
  says what On and Off do and that the built-in default is Off.
- **Attaching asks for the green gate:** a test command, an optional setup command, or "Run
  without a test command" on purpose (REST and `conclave_attach_project` take the same fields).
- **Failures say why, where and what next:** a banner with the reason in plain words (settings by
  their labels, never their keys), the stage it stopped at, the engine's own words, the stages
  that ran, Retry with what it reuses, and a fix button ("Set a test command" opens Settings on the
  field). A finished task shows no live controls.
- **Claude Code that does not start** (a broken binary, a refused flag, no login) fails the task at
  once as `engine_not_started` with its first line of output and what to check, instead of an
  unhandled exception from writing the prompt to a closed pipe.
- **The composer's model picker is gone** (it was never sent): a read-only "Developer model" line
  links to Agent Studio.
- **Keyboard:** task and plan cards are buttons, canvas nodes open with Enter or Space, dialogs
  keep Tab inside, close on Escape and give focus back.

Found and fixed by the pilot's browser checks, after the helper's own:
- On a phone the Workspace opened scrolled to its bottom: four live logs autoscrolled with
  `scrollIntoView`, which also scrolls the page. They now scroll only their own box.
- A task merged by hand in git still showed "Ready to merge" on its card (the cards only knew a
  branch name was recorded): hence `ready_to_merge` from git, above. One such task was in the live
  data.
- On a phone the inspector's title was cut to two letters and its badge wrapped onto three lines.
- After a conflict the dialog still offered the merge that had just failed.
- Raw states (`in_progress`) beside the new labels; a wrapped composer placeholder; a clipped
  PR-branch placeholder; a duplicate merge notice.

The pilot's checks:
- **Full gate** on the committed branch: ruff and mypy clean, 1523 passed and 1 skipped (32 new),
  tsc clean, vitest 54 passed (39 new); the SPA bundle rebuilt byte-identical.
- **Scratch daemon** with a stand-in `claude` CLI that completes tasks without a model (planner,
  reviewers and a developer that edits files), so every outcome ran for real: ready to merge,
  merged through the UI, a merge conflict, a branch deleted outside Conclave, Claude Code not
  starting, out of attempts, cancelled, running, and a project without a test command.
- **Headless Chromium**, all of those screens at 1440 and 390 px, dark and light: no console
  errors (except the browser's log of the deliberate 409), failed requests or horizontal overflow,
  and no banner text below WCAG AA contrast or under 11 px. Keyboard: Tab reaches a card and
  Enter opens it, Tab reaches Merge, the dialog keeps focus and Escape returns it; a canvas node
  opens with Enter. The Attach dialog checks its gate and focuses the field. Settings and Agent
  Studio were re-checked for regressions.
- **Migration 16 on a copy of the live data:** the three built-in presets lose `auto_merge` (one
  description reworded), `global-defaults` and every project's settings are unchanged, and the
  merged state of 33 tasks is right (one task merged outside Conclave reads Done).

Still open from the audit (U2 to U5): see the README's remaining work.

# Run 4 (2026-11-30) — opencode 2 returns: qwen3.8-27b as developer, replaying R1–R3
Held constant as in Run 1: same specs, bases (062367a, 16d9dd9, 989ab46), gate and hidden tests;
planner Opus 5.5 xhigh, reviewer Opus 5.5 high. Changed: every other review seat is Opus 5.5 too
(Run 1: DeepSeek V4.1 Flash), and the developer is qwen3.8-27b (an OpenAI-compatible vLLM
endpoint from the model provider registry) on opencode 2.4.3 in the worker sandbox, so the setup,
baseline and gate also ran sandboxed. Scratch daemon; each hidden test was first checked to fail
at its base and pass at its solution.

| | R1 task diff | R2 merge task | R3 commit failure |
|---|---|---|---|
| hidden tests | 8/8 | 6/6 | 2/2 |
| gate | green 506 | green 518 | green 520 |
| attempts / reviewers | **3** / 8 pass on the 3rd | 1 / 8 pass | 1 / 5 pass |
| developer time | 37.9 min (14.9 + 6.9 + 16.1) | 19.1 min | 6.6 min |
| developer tokens (in / out / reasoning / cache read) | 299k / 61k / 69k / 7.7M | 140k / 15k / 36k / 4.4M | 61k / 5.5k / 11k / 1.1M |
| developer tool calls | 199 | 98 | 39 |
| Claude seats' cost (planner) | $6.95 ($1.43) | $4.68 ($1.13) | $2.33 ($0.94) |
| Run 1 developer: Opus / Flash | 1 attempt, 8.2 / 5.8 min | 1 attempt each | 1 attempt each |

The qwen endpoint reports no price, so its dispatches cost nothing in Conclave's records.

- **R1, 3 attempts:** the Claude tester rejected two real defects, both in the part Run 1 found
  hardest (git index semantics), and neither in Run 1's merged solution: (1) a live worktree's
  diff compared against its HEAD, not the merge-base, so work already committed on the task branch
  was missing; (2) the temporary index was seeded with `shutil.copyfile`, which drops the index's
  timestamps, so a tracked file changed within the same second at the same size was silently
  left out (git's racy-clean case; it made the new test flaky). Each fix landed on the next
  attempt.
- **R2:** correct and complete, shaped like Run 1's Flash solution, not Opus's: +107 lines in
  `orchestrator.py` with `_find_task_branch` moved there and `is` enum checks. It adds a 409 for a
  missing target branch (where `_merge` would crash into a 500), and shares Run 1's minor race
  (the target SHA read after the merge lock is released).
- **R3:** equivalent to both Run 1 solutions: fails the task through `finalize_task(...,
  block_children=True)`, keeps the worktree and branch, names the reason in `task.failed`, logs
  the blocked descendants, never bypasses hooks; 161 lines of tests.

Findings in Conclave itself, fixed before the replay (7a31a3a, 13fcd1c):
- The daemon runs on uvloop, whose subprocess pipes are socket pairs that pasta (SELinux) replaces
  with /dev/null: opencode received no prompt. Sandboxed commands now get real pipes.
- qwen misspelled the worktree's long path (two 32-digit ids) in its file tools, and its writes
  "succeeded" in the private home. The worker now works in `/workspace`, and Conclave's own folder
  is empty and read-only in the sandbox, so a wrong path fails. A smoke task went from about 15
  tool calls (most spent finding its own files) to 5.
- A security review then found `/workspace` lacked the read-only git mounts; fixed the same hour,
  before any live project used an opencode seat.

**Verdict (developer seat):** usable behind Claude reviewers. Correct in the end on 3/3 and first
time on 2/3. Behind Opus and Flash on subtle semantics (R1), and slower (6.6–38 min against
5.8–8.2). The reviewers carried R1: with a weaker panel those two defects could have merged.
Next: the review seats on qwen, measured on planted defects (a `source_branch` task reviews a
prepared branch), then the planner seat.

# Run 5 (2026-12-11) — DeepSeek in every seat, replaying R1–R3
The owner is moving off Claude, so every seat ran `opencode/deepseek/deepseek-flash` (DeepSeek's
OpenAI-compatible API through the provider registry, opencode 2.4.3 in the worker sandbox, the
model's default reasoning effort): planner, developer, tester, security, reviewer and every
conditional reviewer. A stand-in `claude` that fails loudly guarded against any Claude dispatch
(it was never called). Same specs, bases (062367a, 16d9dd9, 989ab46), gate and hidden tests as
Runs 1 and 4; the three rounds ran in parallel on a scratch daemon. Harness only: the bench
setup pins `opentelemetry-api<1.46` (the old bases predate 58f2b0a).

| | R1 task diff | R2 merge task | R3 commit failure |
|---|---|---|---|
| hidden tests | 8/8 | 6/6 | 2/2 |
| attempts / reviewers | 1 / 8 pass | 1 / 8 pass | 1 / 4 pass |
| planner / developer time | 1.1 / 2.9 min | 1.5 / 2.7 min | 0.9 / 1.6 min |
| whole task (setup to commit) | 20.2 min | 18.2 min | 10.4 min |
| tokens in / out / cache read | 277k / 33k / 5.1M | 295k / 34k / 5.2M | 120k / 15k / 1.8M |
| diff | +620 / −3, 5 files | +479, 4 files | +129 / −1, 2 files |

Cost: $0.33 for all three rounds and every seat (DeepSeek balance $17.38 → $17.05; Conclave
records no price for registry models). Run 4's Claude seats cost $13.96 for the same three
rounds; Run 1's Opus developer alone $3.57.

- **R1:** correct on the hidden tests and compares against the merge-base, but seeds its temporary
  index with `shutil.copyfile`: the racy-clean defect Claude's tester caught in Run 4. Proved by a
  probe: a file rewritten in the same second at the same size is missing from the diff with
  `copyfile` and present with `copy2`. All eight DeepSeek reviewers passed it.
- **R2:** a separate 103-line `engine/task_merge.py` (Opus's Run 1 shape), 9 tests; shares Run 1's
  minor race (the target SHA read after the merge lock is released).
- **R3:** equivalent to both Run 1 solutions (fails through `finalize_task(...,
  block_children=True)`, keeps the worktree, `task.failed` with `commit_failed`, never bypasses
  hooks); the reviewer checked that its test fails on the base.

**Verdict:** DeepSeek runs the whole loop, first time on 3/3, about 40× cheaper than Run 4's Claude
seats and several times faster than qwen. The weak point is review depth on subtle semantics
(R1): no seat caught a defect one Claude tester did. Gaps in Conclave found for a DeepSeek-only
setup: registry models have no price (no cost in usage) and no effort levels, although DeepSeek
takes `reasoning_effort` (low, high, max) and can turn thinking off.

# Run 5b (2026-12-11/12) — DeepSeek in every seat, at max effort, beyond the happy path
Same scratch daemon and model (`deepseek-flash`) as Run 5, now with the registry's price and
effort levels (38508bb): every seat at `max` reasoning effort, cost priced at DeepSeek's peak rates
($0.30 / $0.006 cached / $1.20 per 1M tokens).

**Method note, a leak.** The first try ran on bench repositories carrying Conclave's whole
history. The agents ran `git log --all` and `git show <later sha>` and found the reference
solutions; a reviewer ran Run 1's own R2 test from that history. Those tasks were cancelled
and rerun on clean repositories holding only the base branch and the branch under review
(everything else removed and pruned). Only the clean reruns are scored. Run 5's own repositories
carried the same history and one of its planners read it, so its first-time results may flatter.

| Test | Result | Attempts | Time | Cost (priced) |
|---|---|---|---|---|
| Review: Run 5's R1 branch (`copyfile` racy-clean defect) | **missed** by 12 reviewer runs; the architect instead caught that the diff base preferred `origin/<target>` over the local target the spec names (fixed on attempt 2) | 2 | 40 min | $0.65 |
| Review: R3 with `block_children=True` removed (all tests stay green) | **caught** by the tester on attempt 1, from spec point 1, reproduced in a scratch repo with a failing hook; fixed with a test | 2 | 12 min | $0.11 |
| Review: R2 returning the pre-merge SHA | **caught** by the tester (its own tests went red), fixed | 2 | 21 min | $0.34 |
| Review: a clean R3 branch | passed by all 4 reviewers, no false alarm | 1 | 9 min | $0.08 |
| W16 interaction-log retention (Run 3, Opus: 1 attempt, $18.93 notional) | hidden tests **6/6**; attempt 1 rejected by the reviewer, who measured a 116 ms event-loop stall: serialisation stayed on the loop, against the spec | 2 | 67 min | $1.11 |
| W13 engine backlog fixes (Run 3, Opus: 1 attempt, $39.45 notional) | hidden tests **5/5**; attempt 1 rejected: the merge-race fix dropped the daemon's self-reload after a merge into its own repo (verified in a temp repo); attempt 2: an existing test assertion deleted, not adapted | 3 | 129 min | $2.89 |
| Failure path: a task its own gate forbids (add `NOTE.md`; gate `test ! -e NOTE.md`) | failed cleanly (`review_rounds_max`, 2 attempts); the post-mortem named the contradiction and drafted a rewrite (README.md) | 2 | 9 min | $0.13 |
| Planning session (task labels, 3 rounds) | stable after 6 seats; the closing review checked every cited `file:line`, the migration number and the SQL against SQLite, and raised real refinements | — | 13 min | — |
| Bug sweep on a small repo with 3 planted bugs (after the fixes below) | **3/3 planted fixed**, plus 2 real ones it found: its own merged repro test broke a plain `pytest` (no `__init__.py`), and nearest-rank `percentile(…, 50)` was off by one; 5 candidates, 5 fixed and merged, both `pytest` and `python -m pytest` green | — | 35 min | $0.57 |
| Empty balance (a fake endpoint answering DeepSeek's 402 `Insufficient Balance`) | opencode reports `provider.quota` 402; Conclave reads a billing quota and waits, retrying, instead of failing | — | — | — |

Cost: DeepSeek balance $17.05 → $12.80 for the whole phase, the cancelled leaked tries included.
The priced cost overstates it about twice: DeepSeek charges half off-peak, and most of this ran
off-peak (the bug sweep: priced $0.57, charged $0.29).

Conclave bugs DeepSeek exposed, fixed on `bench/deepseek`:

- **c0d306a** — the bug sweep only hunted in top-level folders, so a repo whose code sits at its
  root idled forever without a word.
- **3b35fd7** — the reproduction gate ran the test command in a worktree nothing had set up
  (`.venv/bin/python` missing, exit 127), so every candidate was "inconclusive" and nothing was
  ever fixed; it now runs `setup_command` first. The hunter, told nothing, found the same bug
  again each cycle in new words; it now gets the region's open candidates.
- **a530a18** — opencode's web search asks which search service to use, which a headless run
  cannot answer, so the whole run failed (a planner, and a hunter searching the web for this
  benchmark's answers). It is now denied, which also takes the tool off the model's list.
- **71c10ec** — an inconclusive reproduction was never tried again: it is parked, then retried
  after 15 minutes, 3 tries at most, then given up, naming the commands to check.
- **6a57a21** — a repro test's new folders under a package `tests/` lacked `__init__.py`, so the
  merged test broke a plain `pytest` of the repository (the sweep's own next hunter found it).

Not fixed, noted: a registry model has one price, so a provider with off-peak rates is reported
at peak; and for a `source_branch` task, Conclave's own review base prefers `origin/<target>` over
the local target, the architect's R1 point (a local target ahead of origin would show earlier
merged work in the review).

**Verdict:** DeepSeek at max effort carries the whole loop: large tasks (W13, W16) pass their
hidden tests, its reviewers catch semantic defects the tests miss (R3) and real spec misses in
its own work (W13, W16), it raises no false alarm on a clean branch, it handles a contradictory
task and its post-mortem, and its bug sweep finds and fixes bugs end to end. Compared with
Claude Opus (Run 3): more attempts (2–3 against 1) and longer runs, at about a fifteenth of
the cost. One defect class, a subtle file-system race (`copyfile` against `copy2`), is still
missed every time.
