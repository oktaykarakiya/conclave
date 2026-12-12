# Conclave Pilot Guide

You are a **pilot**: a model (or person) operating Conclave through its MCP tools. Conclave runs a
team of AI agents on a git repository: plan → develop → multi-agent review → test gate → commit →
merge. Your job is to give it good work, pick the right agents, watch every run, and decide what
lands. This guide is model-agnostic usage knowledge.

**Recipes**: each common job has a short step-by-step recipe with the exact tool calls (start a
session, attach a repository, run a task, review and merge, plan a goal, flow proposals,
investigate a failure). `conclave_get_pilot_guide(section="recipes")` lists them and
`section="recipe: run a task"` returns one; fetch the recipe before the job, and read the guide
section it names when you need the details. MCP clients that support prompts also offer each
recipe as a prompt that fills in its inputs: `start`, `attach_repository`, `run_task`,
`review_and_merge`, `plan_goal`, `flow_proposals` and `investigate_failure` (`prompts/list`,
`prompts/get`; in Claude Code `/mcp__conclave__run_task` and so on).

## 1. Mental model

- **Project** = one attached git repo (`path`) plus its config. Work happens in isolated git
  worktrees under Conclave's data dir; the repo's own checkout is only touched on merge.
- **Task** = one unit of work, run by the project's worker. States: `inbox` (needs approval) →
  `approved` → `in_progress` → `waiting_for_approval` (paused at a human checkpoint) → `done` /
  `failed` / `cancelled` / `blocked` (a parent failed). A worker runs
  `execution.max_parallel_tasks` tasks at once (default 1, i.e. strictly in order).
- **Agents** are roles with personas: `planner` (and planning specialists `architect-as-planner`,
  `pm`, `test-architect`), `developer`, mandatory reviewers `tester`, `security`, `reviewer`,
  conditional reviewers (`architect`, `legal`, `risk`, `performance`, `devops`, triggered by
  what the diff touches), `postmortem`, `repo-analyst`.
- **Workflow** = a graph of nodes (agents, `gate`, `merge`) and edges (`always`, `on_pass`,
  `on_fail`, `on_diff_trigger`). Nodes/edges can pause for a human (`await_human_approval`,
  `pause_after`, `require_human`). `conclave_get_workflow` shows the effective graph.
- **A flow runs exactly as drawn.** Nothing is added to or removed from a task's flow behind
  your back. The green gate runs the test commands only when the flow draws an enabled `gate`
  step (and `execution.require_full_green` is on): a flow without one commits what its steps
  produced without Conclave running the tests. An optional step (`optional: true`, or reached by an `on_diff_trigger` edge) runs
  when one of its `triggers` matches the change, never otherwise: a **path pattern** the change
  touches (without `/` a file name in any folder, `*.sql`, `Dockerfile`; with `/` from the
  repository root, `frontend/**`; `**` spans folders) or a **size rule** (`new_files`,
  `files>5`, `lines>200`). Words in the diff never add a step. The old word triggers
  (`api_change`, `db_change`, ...) are converted to path patterns wherever a flow is read
  (`loop_operation` is dropped). `pipeline_derived` (and the review checkpoint's artifact) names
  each optional reviewer that ran with the trigger and path or size that matched
  (`triggered_by`).
- **Flow review**: a flow can end in a **flow review** step (node kind `flow_review`, agent
  `flow-reviewer`; every built-in flow ends in one). After each finished task (`done`, or failed on
  quality after its attempts; never after a cancel or a failure no flow could prevent) it reads
  the flow's last 10 finished tasks (what they changed, which reviewers ran and why, what each
  caught, red gates, failures) and judges whether the flow should stay as it is (almost always),
  grow, shrink or lacks something. A change it proposes is a **proposal of that flow for the
  user to decide** (§8): **as a pilot, never approve or reject one yourself; tell the user and
  wait for their answer**. Tasks keep running on the flow as it is meanwhile. Every change to the
  main flow, whoever makes it, is recorded as a **version** with its source and reason, and can
  be reverted (§8).
- **Gate** = the project's `execution.baseline_test_command`, run on a baseline before work and
  again after review. Failures the baseline already had reach the planner, the developer and
  every reviewer as pre-existing, so no reviewer blames them on the task's diff. Verdicts from
  reviewers are **grounded**: claims must cite evidence that exists in the diff, or they are
  downgraded to `unknown` (non-blocking). One exception: when the developer changed nothing,
  a reviewer's fail (what is missing, which no diff can show) stands, so an empty change is
  rejected like any other.
- **Branches**: each task gets `<branch_prefix><task_id>` (default `conclave/<id>`) from the
  project's `execution.target_branch`. `auto_merge` is off by default: a green task ends `done`
  on its committed branch and **you** merge it. With `auto_merge` on, a green task merges itself.
  A workflow without an enabled `merge` node never merges: with a developer, a green task still
  ends `done` on its committed, unmerged branch (`merged=False`); a review-only workflow (no
  developer) commits nothing.

## 2. Golden rules

1. **Never let work land unreviewed.** `auto_merge` is off by default; keep it off: read every
   change with `conclave_get_task_diff`, then `conclave_merge_task`. If you turn it on, arm a human
   checkpoint before the merge.
2. **A project without a test command has no gate, so its tasks do not run.** Always set
   `execution.baseline_test_command` (and `setup_command` when the repo needs an environment).
   Without one, every task fails at once with reason `no_test_command`, before any agent runs
   (§3). Verify the command passes on the target branch first, or every task fails at baseline.
3. **Specs decide quality.** Precise, testable requests beat clever models (see §5).
4. **Verify, don't assume.** Check each `agent.result`'s `model_reported` matches the model you
   configured (its `agent.dispatched` `model`: `conclave_get_task_events` with
   `types: ["agent.dispatched", "agent.result"]`); check the merged result yourself when it
   matters.
5. **One change at a time per area.** Tasks that touch the same files should run sequentially and
   be merged before the next one starts, or they will conflict.
6. **Measure model choices** on your own tasks (§8), not by reputation.

## 3. Setting up a project

1. `conclave_attach_project(name, path, default_branch, baseline_test_command, setup_command?)`.
   **Attaching a path that is already attached is refused and changes nothing**: the `isError`
   names that project's id and name. Change that project with `conclave_patch_config`
   (`config`, `name`); to run two configurations against one repository, attach separate clones.
   The project stores only what you choose here (its branch, `config_preset`,
   `workflow_template`, `max_parallel_tasks`, and the gate: `baseline_test_command`,
   `setup_command`, `allow_no_test_command`, stored as those `execution.*` settings); everything
   else is inherited from the global settings (see "Settings layers" below). Give the test
   command here, or every task fails at once with `no_test_command` (golden rule 2). A command is
   a string of at most 4000 characters (stored stripped; a blank one is not stored) and
   `allow_no_test_command` a boolean; anything else is refused (`isError`, REST `422`) and
   nothing is attached. The built-in config presets (`default-balanced`,
   `high-throughput-swarm`, `strict-tdd-audit`) leave `auto_merge` off. A `config_preset` that
   is not a Store config preset, or a `workflow_template` that is neither a Store workflow nor a
   built-in template (`standard`, `fast_track`, `tdd_loop`, `deep_audit`), is refused the same
   way (`isError`, REST `422`) naming it, and nothing is attached: `conclave_store_list` shows
   what exists.
2. `conclave_patch_config(project_id, config={...})` merges into the project's settings
   (`conclave_get_config` shows the effective result; `conclave_get_workflow` the graph;
   `conclave_get_config_schema` the JSON Schema of every valid key, with its type, default and
   description). Key fields:
   - `execution.target_branch`, `execution.auto_merge` (default `false`: a green task ends
     `done` on its branch, unmerged), `execution.setup_command`,
     `execution.baseline_test_command`, `execution.require_full_green`,
     `execution.max_parallel_tasks`, `execution.review_rounds_max` (the attempts that may
     reach review; how it combines with `max_retries` and `max_iterations`: §6)
   - `execution.allow_no_test_command` (default `false`): with `require_full_green` on and no test
     command, a task with a developer fails with reason `no_test_command` before any worktree or
     agent is spent; its summary names the fix. A test command removed while a task runs fails
     that task at its gate the same way (`attempt.failed` and `task.failed` with reason
     `no_test_command`, the same summary): nothing is committed or merged ungated. Set it to
     `true` only to run deliberately without a gate (the gate then passes, and a
     `gate_skipped_no_tests` log event says it ran no tests). Review-only workflows (no developer)
     and `require_full_green: false` are not affected.
   - `execution.test_integrity` (`block` | `warn` | `off`, default `block`): after each developer
     attempt Conclave checks, from git, whether the change deleted a pre-existing test file,
     removed a test without adding it back elsewhere, or added a skip / xfail / todo / `.only`
     marker to a pre-existing test file (Python and JS/TS). Findings go to every reviewer as a
     `TEST INTEGRITY` section, a `test_integrity.flagged` event and the task's result summary. With
     `block` a flagged change is never auto-merged, even with `auto_merge: true` (§8); `warn`
     only flags; `off` skips the check.
   - `execution.worker_isolation` (default `true`): Claude Code workers (`claude-code/<model>`)
     run without this host's own Claude Code setup, with only the built-in tools a coding task
     needs. An isolated worker gets the tools `Task` (subagents), `Bash`, `Read`, `Edit`,
     `Write`, `NotebookEdit`, `WebFetch`, `WebSearch`, `ToolSearch`, `Glob`, `Grep`, `LSP`, the
     todo tools (`TaskCreate`, `TaskGet`, `TaskList`, `TaskUpdate`, `TodoWrite`) and, on Windows,
     `PowerShell` (Claude Code's `--tools`). No other built-in tool: it cannot message other
     Claude sessions on the host (`ListAgents`, `SendMessage`), schedule or trigger agents
     (`CronCreate`, `ScheduleWakeup`, `RemoteTrigger`), push notifications, start workflows,
     watch in the background (`Monitor`) or leave its worktree (`EnterWorktree`,
     `ExitWorktree`). Background tasks and cron jobs are off
     (`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, `CLAUDE_CODE_DISABLE_CRON=1`), so nothing wakes
     a session for another paid turn after its answer. Long commands run in the foreground
     instead: a Bash call may ask for up to the agent's timeout (`BASH_MAX_TIMEOUT_MS`), and one
     that names no timeout stops after 20 minutes, or the agent's timeout when that is shorter
     (`BASH_DEFAULT_TIMEOUT_MS`). It also gets the repository's `.claude/settings.json` and
     `.claude/settings.local.json`, managed settings, its login and
     `--dangerously-skip-permissions`. The isolation variables (`CLAUDE_CODE_DISABLE_*`) are
     also passed as command-line settings (`--settings '{"env": {...}}'`, no file), which
     outrank those two files, so an `env` block in them cannot turn isolation back off: not the
     repository's own, and not one a worker writes during the task (in a git worktree Claude
     Code reads `settings.local.json` from the main checkout). Their permissions and hooks still
     apply, and a value an engine profile's `extra_env` sets wins there too. It gets no MCP
     servers (neither the repository's
     `.mcp.json` nor Conclave's own), no user settings (`~/.claude/settings.json`, so not their
     `model`, `env`, `apiKeyHelper`, hooks or enabled plugins), no skills or slash commands, and
     no auto-memory, which every worktree of a repository shares: a worker that is not isolated
     reads and writes your own memory for that repository. It loads no `CLAUDE.md` or `AGENTS.md`
     itself (`CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`): Conclave sends the project's rule files in its
     prompt instead (see "Project rule files" below). Per-machine prompt sections (working
     directory, environment, git status) move into the first user message, so the system prompt
     is the same in every worktree and caches across dispatches. Outside the worker sandbox a
     worker can still reach the daemon's HTTP API from its shell. It needs Claude Code 2.1.101 or
     later. A CLI older than
     2.1.98 rejects a flag, and the dispatch fails with that error in `agent.result.error`;
     2.1.98 to 2.1.100 accept the flags but can delete Claude Code conversation history older
     than 30 days when user settings are not loaded. What isolation alone does not cover (with
     `execution.sandbox_claude_code` off): the worker's commands run as you and can read any
     file you can (SSH keys, cloud logins, other repositories, Conclave's database with its
     secrets), and keys in the daemon's environment reach the worker. To opt out, for a
     project whose workers need any of that setup (an MCP server such as Playwright for UI
     tests, a skill), another tool or background tasks, set
     `execution.worker_isolation: false` (§11).
   - `execution.sandbox_claude_code` (built-in `true`; projects attached before it store
     `false`): Claude Code workers run in the worker sandbox, as opencode workers do, and so do
     their task's setup, baseline and gate commands (see "Engines and model strings"). They log
     in with the token the operator made with `claude setup-token` and stored in Settings →
     Claude Code login, never with this host's own Claude Code login, and do not start without
     it: the task fails at once with `engine_not_started` naming the fix (a refused or expired
     token too). The pilot never handles that token: ask the operator, whose **Check token**
     there runs one sandboxed request and says whether a worker's commands can read the token.
     Before switching a project on, list the tools its setup and tests need outside the system
     folders in `execution.sandbox_tool_paths` and check its gate in the sandbox; a project whose
     tests need a local service needs `execution.sandbox_network: host`.
   - `execution.sandbox_tool_paths` (default `[]`, at most 20 absolute or `~` paths): the folders
     the worker sandbox shows read-only besides the system folders, for tools installed outside
     them (node from fnm or nvm, uv, a toolchain under your home). Each one's `bin` (or the
     folder itself) goes first on the sandbox's `PATH`. The sandbox runs every opencode worker,
     every Claude Code worker under `execution.sandbox_claude_code`, and the setup, baseline and
     gate commands of their tasks (see "Engines and model strings"). Refused (422): `/`, the home
     folder or a parent of it, Conclave's own folder and folders of logins and keys (`~/.ssh`,
     `~/.config`, ...); a folder that leads there through a symlink is not shown.
   - `execution.sandbox_network` (default `isolated`): the worker sandbox's own network through
     passt's `pasta`: the internet and DNS, nothing of this computer (Conclave's API, local
     databases, any service on its loopback). `host` gives it this computer's network, for a
     project whose tests need a local service; sandboxed workers can then reach Conclave's API.
   - `agent_defaults` (applies to every agent) and `agent_overrides.<agent>`:
     `model`, `effort`, `timeout_minutes`, `max_retries`, `compact_before_start`, `skills`
   - `experimental.planner_enabled`, `experimental.auto_planner_char_threshold` (default `0`: the
     planner runs for every task; a task's `use_planner` wins either way)
   - `ui.model_choices` (default `[]`): the models the UI pickers offer, each
     `claude-code/<model>` or `opencode/<provider>/<model>`. Empty offers the built-in list
     (`claude-code/claude-opus-5-5`, `claude-code/claude-sonnet-5-5`,
     `claude-code/claude-haiku-5-5`) when Claude Code is on this host and every model of the
     provider registry when opencode is; models the settings already use (agent defaults,
     overrides, workflow nodes) are always offered. `conclave_list_models(project_id)`
     (REST `GET /api/models?project_id=<id>`) returns that project's list and its
     `agent_defaults.model` as `default_model`; without `project_id`, the global settings' list.
   - `system.hot_reload_watch` (default `false`): daemon-wide, so only the global settings count
     (a project value is stored but ignored). See §10.
   - `system.interaction_log_retention_days` (an integer, `0`–`3650`, default `90`; `0` keeps
     them forever): daemon-wide too. Interaction logs (the prompts and replies
     `conclave_list_interactions` shows) last updated more than that many days ago are deleted at
     daemon start and then once an hour, in batches. Usage and cost records
     (`conclave_get_task_usage`, `conclave_get_project_usage`) are never deleted. Lowering it
     deletes the older logs within the hour, irreversibly; export them first if you need them (§6).
   - `context.bulk_max_chars` (default 200000), `context.compaction_enabled` (default `false`),
     `context.compaction_max_chars` (default 60000); both limits accept 1000–2000000. Agents always
     get the task request, plan, reviewer feedback, steer and planning prompt whole. Only
     recoverable bulk (diffs, gate/test and setup output) is fitted, per block: to
     `compaction_max_chars` when compaction is on for that agent, else to `bulk_max_chars`. A
     fitted block keeps its head and tail, and a marker in the middle says how much was omitted,
     which setting limited it and the command that shows the rest. The baseline failure output
     Conclave caches per target commit is stored fitted to `bulk_max_chars`, marker included.
   - `compact_before_start` (on an agent or a workflow node): `true` turns compaction on for that
     agent, `false` turns it off, `null` defers to the next layer: node → `agent_overrides.<agent>`
     → `agent_defaults` → `context.compaction_enabled`. A stored `true` (older saved settings)
     therefore means compaction is on; to follow
     `context.compaction_enabled` instead, set it to `null` with `conclave_patch_config`
     (`conclave_configure_agent` ignores null values).
3. Personas: `conclave_list_agents` / `conclave_upsert_agent(name, role, persona_md, project_id)`.
   A persona with `project_id` overrides the global one for that project only. The built-in
   planning personas (`planner`, `architect-as-planner`, `pm`, `test-architect`) are
   research-first: read the code, verify the current official docs of every library, API, CLI
   and service the plan relies on (with web search/fetch tools when available), cite sources
   (URL or `path:line`) and mark anything unverified as `ASSUMPTION`; the planner's JSON plan
   format is unchanged. Seeding only inserts missing personas, so an existing install keeps the
   ones stored in its database: to adopt a new built-in, `conclave_delete_agent(name)` without
   `project_id` resets that global persona to the built-in.

### Settings layers
- The effective config is built from layers, later ones winning: built-in defaults → global
  settings (`conclave_patch_config` without `project_id`) → the project's overrides →
  `agent_overrides.<agent>` on top of `agent_defaults`. That last step runs on the merged
  result, so a global `agent_overrides.<agent>` also beats a project's `agent_defaults` for
  that agent.
- A project stores only its **delta**: the keys whose value differs from what it inherits from
  built-in + global (+ its branch, below). A global change therefore reaches every project's
  next task, except where a project overrides that key.
- Every write is reduced to the delta: sending back the whole `conclave_get_config` document
  stores nothing new, and setting a key to the value it inherits removes the override (it then
  follows later global changes again).
- To unset an override, pass `unset` with dotted paths (at most 100), e.g.
  `unset: ["agent_overrides.reviewer", "execution.setup_command"]`. They are removed from the
  target layer before `config` is applied, so they inherit again; this is the only way to drop
  a project-only entry such as `agent_overrides.<agent>`. `null` is a value, not a delete:
  `setup_command: null` means "no setup command" even when the global settings set one.
- An `agent_overrides.<agent>` entry must be valid agent settings: a write that would leave an
  unknown field or a value out of range (e.g. `timeout_minutes: 0`) in the effective config is
  refused with `isError` (REST `422`) naming each `agent_overrides.<agent>.<field>`, and stores
  nothing. Publishing a Store config preset (`conclave_store_publish`, `POST`/`PUT /api/store`)
  runs the same check on its overrides. An invalid override stored earlier makes every write
  that resolves it fail until it is fixed or unset in the layer that holds it
  (`include_layers: true` shows which); `unset` runs before the check, so removing it always
  works.
- Dicts merge key by key; lists and `workflow` are replaced whole. A project `workflow: null`
  (or the `standard` template) derives the graph from the agents policy even when the global
  settings hold a custom workflow; unset `workflow` to inherit the global graph instead.
- A global patch changes the global layer only. With `apply_to_all_projects: true` (default
  `false`) it also removes the patched and unset keys from every project's delta, so every
  project takes the new global value. A global `conclave_configure_agent` always does this
  for the fields it sets.
- The integration branch is per project. A project inherits its `default_branch` (set at
  attach) as `execution.target_branch`, between the global and project layers, so the effective
  `target_branch` that `conclave_get_config` shows is always the branch its tasks merge into.
  Patching `target_branch` to another branch moves `default_branch` with it (restating the
  current one changes nothing). A project's delta holds a `target_branch` only when it names
  another branch than its `default_branch`, e.g. one an older attach copied from the global
  settings. A global `target_branch` therefore does not move existing projects; with
  `apply_to_all_projects: true` it becomes every project's `default_branch`.
- `conclave_get_config(project_id, include_layers: true)` returns `{effective, global,
  project}`: the effective config, the global payload and the project's stored delta (for
  the global target, `{effective, global}`). REST: `GET /api/projects/{id}/config?layers=true`.

### Engines and model strings
- Every model names its engine: `claude-code/<model>` or `opencode/<provider>/<model>`.
- **Claude Code** (`claude-code/<model>`, e.g. `claude-code/claude-opus-5-5`, the built-in
  default, or `claude-code/claude-sonnet-5-5`) runs on the Claude Code CLI: in the worker sandbox
  with the stored Claude Code token under `execution.sandbox_claude_code` (see below), else on
  the host with its own login.
  The CLI's aliases (`claude-code/opus`, `claude-code/sonnet`, `claude-code/haiku`,
  `claude-code/default`) are accepted too, but not offered. Under `execution.worker_isolation`
  (on by default) the user settings are not read, so `claude-code/default` is Claude Code's own
  default model, not the `model` in `~/.claude/settings.json`: name the model to pin one.
- **opencode** (`opencode/<provider>/<model>`, e.g. `opencode/qwen/qwen3.8-27b`) runs on the
  opencode CLI (2 or later) against a provider of Conclave's **model provider registry**: an
  OpenAI-compatible chat completions endpoint (vLLM, llama.cpp, a hosted API) with the models it
  serves, their context windows and, optionally, each model's price (USD per million tokens:
  input on a cache miss, input from the cache, output; then usage and `total_cost_usd` show what
  its runs cost, else they count 0; a provider's optional off-peak window, a daily UTC span
  with a discount such as DeepSeek's, prices a run that starts in it at the lower rate for its
  whole length) and the reasoning effort levels it accepts (sent as the
  request's `reasoning_effort`; e.g. DeepSeek's `deepseek-flash`: low, high, max). `<provider>` is the registry name (lowercase letters,
  digits and `-`); `<model>` is the provider's model id and may hold a `/`. The operator manages
  the registry in Settings → Model providers (REST `GET`/`POST /api/model-providers`, `PUT` and
  `DELETE /api/model-providers/{name}`, `POST /api/model-providers/{name}/check` for a
  connection test); no MCP tool edits it. A provider's key is stored in Conclave's database and
  never returned: `conclave_list_models` lists the registry with `has_key` only. A stored key
  never follows the base URL to another scheme, host or port: such an update brings the key
  again or removes it (else 422). A provider that
  some settings still use cannot be deleted (409 naming them). opencode is found at
  `CONCLAVE_OPENCODE_BIN`, else `$CONCLAVE_HOME/engines/opencode/current/opencode`, else
  `opencode` on `PATH`.
- Every opencode worker runs in the **worker sandbox** (bubblewrap, Linux), and so does every
  Claude Code worker of a project with `execution.sandbox_claude_code`: the system folders
  read-only, a private home folder per project (`$CONCLAVE_HOME/projects/<id>/sandbox/home`, kept
  between dispatches) at your home's path, the folders of `execution.sandbox_tool_paths`, and
  its working folder: the task worktree, writable (a planning turn reads the attached checkout,
  read-only), which the worker sees at `/workspace` (a short path no model misspells; it is also
  at its real path). Your home folder (keys, logins, other repositories, Conclave's database) does not
  exist in it, nor do `/run`'s sockets or the host's `/tmp`; its environment is built, so no key
  of the daemon's reaches it, and opencode loads no config, rule file or plugin of its own and
  has no web search (its search asks which service to use, which a headless run cannot answer;
  it still fetches pages) (the project's rule files reach it in its prompt; a sandboxed Claude Code worker logs in with the
  stored Claude Code token, `CLAUDE_CODE_OAUTH_TOKEN` in its environment, and never sees this
  host's own Claude Code login). The repository's git data is read-only with a
  config of only its `core` settings, so the worker cannot stage, commit or reach a remote's
  credentials: Conclave commits its changes. Its network is its own (`execution.sandbox_network:
  isolated`, through passt's `pasta`): the internet, nothing on this computer's loopback, so a
  worker cannot reach Conclave's API. Code it wrote runs only there: a task whose agents include
  an opencode one, whose Claude Code workers are sandboxed, or that has had a sandboxed worker,
  runs its setup, baseline and gate commands in the same sandbox, with
  `.venv/bin` first on `PATH` (a setup command must build the environment from tools the
  sandbox shows: add the folders of node, uv and the like to `execution.sandbox_tool_paths`).
  Not covered: the internet (a worker reaches any host, and its provider sees what it reads), a
  daemon bound to another address than the loopback (`CONCLAVE_HOST`; reachable through another
  address of the host, as from the LAN), the provider key (its commands can read it from their
  environment, and so is the Claude Code token, though Claude Code strips it from the commands
  it runs), the repository's own git hooks (they run on the host when Conclave commits), and,
  with `execution.sandbox_claude_code` off, Claude Code agents of the same task, which run on the
  host over code an opencode worker wrote. A host where bubblewrap (or, for an isolated network,
  pasta) cannot start fails each sandboxed dispatch with `engine_not_started`, and such a task's
  setup or gate with exit 126.
- Any other model string is refused where it is saved, naming the accepted forms: `isError`
  here, `422` over REST, for `agent_defaults`, `agent_overrides.<agent>`, workflow nodes,
  `ui.model_choices` and Store presets and workflows. A workflow node with no `model` inherits.
  Whether the registry has an opencode model's provider and model is checked when the agent is
  dispatched (a provider can be added after the settings name it): a missing one fails the
  task with `engine_not_started`, naming Settings → Model providers.
- `effort` (`low` | `medium` | `high` | `xhigh` | `max`) is passed to Claude Code. Unset (the
  default) means **auto**: `xhigh` on Claude Code (`max` only when you set it). A level the model
  lacks (a workflow node's effort is free text) is clamped to the nearest one it has (the lower
  one on a tie), with one `log` event `stage: "effort_clamped"` (§6), and never fails the
  dispatch. Claude Code also falls back on its own when a model lacks the level passed, without
  a Conclave event. A registry model accepts the levels listed for it in Settings → Model providers:
  auto passes none (the endpoint's own default), and a set level it does not list is clamped to
  the nearest one it does (to none when it lists none) with the same event. To go back to auto, unset the field:
  `conclave_patch_config(unset: ["agent_defaults.effort"])` (or `agent_overrides.<agent>.effort`).
- Only configure models that actually work: a Claude Code model with this host's login, a
  registry model whose connection check passes. A quick low-cost task is the cheapest way to
  confirm a new model string end to end. `conclave_list_models` returns `engines`: `available`
  (whether each engine's CLI is on this host), `claude_code_prefix` (`claude-code/`) and
  `opencode_prefix` (`opencode/`), and `model_engines`, each offered model's engine. An
  opencode dispatch reports no cost unless the provider prices its tokens.

### Agent grants

Every agent starts with nothing beyond its worktree and its model. Its settings
(`agent_defaults.grants`, `agent_overrides.<agent>.grants`; Agent Studio → an agent → Grants, or
`conclave_configure_agent(grants=...)`, which replaces them) grant it:
- `credentials`: names from Settings → Credentials (`conclave_list_grant_registries`). A worker
  gets each as its environment variable (`GITHUB_TOKEN`, …), on both engines, and its commands
  can read it. The operator enters the value in Settings; no answer, event or log ever holds it
  (`has_value` only), and an environment variable the sandbox, an engine or Conclave uses
  (`PATH`, `HOME`, `LD_*`, `CONCLAVE_*`, `CLAUDE_*`, …) is refused.
- `mcp_servers`: names from Settings → MCP servers, a local command run inside the agent's
  sandbox or a remote URL. They reach **opencode workers only** (a Claude Code worker loads no
  MCP server, see isolation above). A server names the secrets it needs as `{env:VAR}` of
  credentials it lists, and a granted agent gets those credentials with it; a server holds no
  secret of its own.
- `folders`: `[{path, writable}]`, absolute folders of this computer shown in the agent's
  sandbox at the same path, read-only unless `writable`. The home folder and its parents, the
  folders of keys (`.ssh`, cloud logins, …) and Conclave's home are refused when saved.
- `network`: `isolated` or `host`, overriding `execution.sandbox_network` for this agent.

Folder and network grants apply in the worker sandbox (opencode, and Claude Code with
`execution.sandbox_claude_code`); a Claude Code worker on the host already sees the host. A
grant that cannot be honoured when the agent is dispatched (a credential or server deleted from
the registry, a credential without a value, a missing folder) fails its step with
`engine_not_started`, naming it; a credential or server some settings grant cannot be deleted
(409, naming where). Grant per step, not per team: give the developer the package registry login
it needs, not the reviewers.

### Project rule files
- Every agent prompt has a PROJECT RULES section built from the workspace-level `AGENTS.md` (in
  the directory that holds the attached checkout) and the checkout's root rule file: the first of
  `AGENTS.md`, `CONCLAVE.md` and `CLAUDE.md` that exists, even an empty one. A task reads them from
  its worktree once; a planning turn reads them from the checkout.
- Claude Code loads rule files itself too, so each dispatch gets only the files its engine does not
  load, and every file reaches the model once:
  - An isolated Claude Code worker (`claude-code/<model>`, `execution.worker_isolation`) loads none
    (`CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`) and gets them all: the workspace `AGENTS.md`, the root
    rule file, the root `CLAUDE.md` when that is not the root rule file, and the files `CLAUDE.md`
    imports with `@path`, each under a `# <path>` heading. Imports resolve as Claude Code resolves
    them (relative to the importing file, at most four hops deep, not inside code), but only text
    files inside the worktree: an absolute, `~` or outside path stays as written. Other memory
    files no longer reach it: `.claude/CLAUDE.md`, `CLAUDE.local.md`, `.claude/rules/`,
    `CLAUDE.md` files in subdirectories or above the worktree, the managed `CLAUDE.md` and the
    `@path` imports of `AGENTS.md`. Move such rules into the root files, or turn isolation off.
  - A Claude Code worker that is not isolated loads `CLAUDE.md` with its imports itself, so
    Conclave leaves it out. It still gets `AGENTS.md`, which some Claude Code versions also load:
    a duplicate accepted when isolation is off.
  - An opencode worker loads none (Conclave turns its project config and Claude Code
    compatibility off) and gets them all, as an isolated Claude Code worker does, then a note on
    the sandbox (git is read-only: Conclave commits). A sandboxed Claude Code worker gets what it
    would get on the host, then the same note.
- `CONCLAVE.md` is the Conclave-only rule file: no engine loads it, so every agent gets it from
  Conclave. It is read only when the root has no `AGENTS.md`.

## 4. Choosing models per node (generic strategy)

- **Planning** (every task by default, shapes everything): the strongest reasoning model
  available, high effort. The built-in planning personas already read the code, verify current
  official docs and cite sources (§3); a custom planner persona should do the same.
- **Developer** (most tool calls, most tokens): pick by measurement (§8). A strong, cheap model
  is often as correct as the most expensive one on well-specified tasks; reserve the strongest
  for large, cross-cutting or architectural changes.
- **Reviewers**: use a *different model family* from the developer for the most consequential
  seats (`reviewer`, `security`) — same-family reviewers share the developer's blind spots.
  Mechanical seats (`tester`, conditional reviewers) can use a cheaper model.
- **Background** (`postmortem`, summaries, `repo-analyst`): cheapest capable model.

## 5. Writing task requests (specs)

A good request is a contract the reviewers and the gate can check:
- the **problem** and why it matters, in one or two sentences;
- **exact interfaces**: endpoint paths, tool names, argument names/types/defaults, response
  fields, status/error codes, event names;
- **behaviour rules and edge cases**, numbered;
- **constraints**: what must not change, what to reuse instead of duplicating, safety rules
  (e.g. read-only, never bypass hooks);
- **tests to add** and the **quality gate** command that must stay green;
- **what it needs from outside the repository** (a shared folder, a credential, a service),
  granted to the developer agent first (§3, Agent grants): a developer that cannot get it stops
  blocked rather than inventing it (§6).
Long requests are fine. The planner runs for every task by default
(`experimental.auto_planner_char_threshold: 0`); set `use_planner: false` on a task to skip it, or
raise the threshold so that only longer requests are planned. Prefer several small dependent tasks
(`parent_task_id`) over one giant task; a planning session (§9) can produce the tree for you.

## 6. Running and monitoring

- `conclave_create_task(project_id, request, title, auto_approve=true, use_planner)` →
  `conclave_get_task(task_id)` (the task is under the `task` key) for state and `result_summary`.
  It summarizes each checkpoint and leaves verdict evidence out; pass `include_checkpoints: true`
  or `include_evidence: true` when you need them (§11).
- `conclave_get_task_events(task_id, after_id, types?, include_output?)` returns events in
  **pages** of at most 500, oldest first after `after_id`: loop, passing the last event's `id`
  as `after_id`, until fewer than 500 come back. `types` returns only the types it lists, an
  entry ending in `.` every type that begins with it (`"agent."`): e.g.
  `types: ["agent.dispatched", "agent.result"]` for the model check, or
  `["attempt.failed", "task.failed", "postmortem.draft"]` for a failure. The filter applies
  before the page is cut, so the same loop reads every matching event and a short page means
  the end. The agents' streamed output (`agent.output_chunk`, most of a task's events and its
  bulk) is left out unless `include_output: true` (or `types` names it). Useful types:
  `task.started`, `plan.artifact`, `attempt.started`, `attempt.failed` (`n`, `stage`:
  `developer` | `review` | `gate`, and `reason`: why, on one line of at most 300 characters,
  e.g. `rejected by SECURITY (fail): <its reason>`,
  `inconclusive: mandatory reviewer(s) SECURITY gave no usable verdict (...)`,
  `no reviewer returned a usable verdict`, `test gate not green (exit 1)`, the developer's
  error, `developer blocked: <what is missing>` (with `blocked: true`), `infra_timed_out`,
  `no_test_command`, or `operator rejected: <your message>` when you
  failed the attempt at a checkpoint (§7); a developer failure also has `error`, a gate
  failure `exit_code`), `agent.dispatched` (configured `model`,
  and `effort`: the level it runs with after auto and clamping, `null` when no flag is passed),
  `agent.result` (`ok`, `model_reported`, `cost_usd`, `error`), `agent.verdict`
  (`verdict`, `reason`), `pipeline.derived` (which reviewers will run), `node.started`,
  `node.waiting_for_approval`, `hitl.waiting`, `task.committed`, `task.merged`,
  `task.failed` (payload `reason`, e.g. `no_test_command` or `developer_blocked`), `task.done`
  (`attempts`, `merged`; `no_changes: true` when the developer changed nothing),
  `test_integrity.flagged` (`findings` with `file`, `test`, `kind`; `attempt`; `mode`).
  `agent.output_chunk` (live output) is for debugging only. A `log` event with
  `stage: "gate_skipped_no_tests"` means the gate ran no tests (`allow_no_test_command`). A
  `log` event with `stage: "context_truncated"` marks every cut of a diff or gate/setup output
  in an agent's prompt (`block`, `field`, `original_chars`, `kept_chars`, `agent`, `node_id`),
  and the cut of the baseline output cached for later tasks (`block: "baseline_output"`,
  `agent: null`); there is none when nothing was cut. A `log` event with
  `stage: "effort_clamped"` marks a dispatch whose explicit effort the model does not support
  (`requested`, `used`, `model`, `agent`, `node_id`); the dispatch ran with `used`.
  `quota.waiting` and `quota.resumed` mark a dispatch waiting out a usage limit (see Usage
  limits below).
- **Reviewers share one worktree.** An attempt's reviewers (parallel ones at the same time) and
  the gate after them work in the same worktree, so every reviewer prompt tells the reviewer, in
  Conclave's own text after its persona's, not to change, add or delete any file there, not even
  temporarily, and to run another version (the base, a variant) in its own copy outside the
  worktree (`git worktree add <scratch> <rev>` or `git archive <rev> | tar -x -C <scratch>`),
  removed afterwards. After the reviews, Conclave compares the worktree (caches and `.venv`
  left out) with the tree that was reviewed; if a reviewer changed it anyway, a
  `review.worktree_modified` event (`attempt`, `paths`: at most 50 changed paths, `count`: all
  of them) says so. A verdict of that attempt, or another reviewer's test run, may then rest on
  a disturbed worktree: read that attempt's verdicts with this in mind, and re-run the task if
  one decided the outcome. The commit is never affected: the worktree is restored to the
  reviewed tree before the gate (and reset before a retry), so only reviewed work is tested and
  committed.
- `conclave_get_task_verdicts`, `conclave_get_task_checkpoints` summarize the review. A node the
  task's end interrupted (a cancel, an unhandled error) reads `skipped` with `interrupted: true` in
  its checkpoint artifact once the task is over, never `running` or `waiting_for_approval`.
- **Mandatory reviewers block until they answer.** A reviewer's reply counts only when it ends
  with its JSON verdict block (`pass`, `fail`, `block`, `decline`; a block that declines to judge
  or abstains also counts, as a non-blocking `unknown`). The last verdict block of the reply
  counts: an example or a draft verdict earlier in it never decides. A mandatory reviewer
  (`agents.mandatory`, default `tester`, `security`, `reviewer`) that crashes, times out, comes
  back empty or ends without that block is re-run alone, up to 2 more times, its prompt then
  reminding it to end with the verdict block. If it still has none, its verdict is recorded
  `unknown` (`source: none`, the reason names its last error), a `grounding.warning` names it, and
  the review round fails: the attempt is retried with feedback starting `REVIEW INCONCLUSIVE`
  that names the reviewer, and nothing reaches the gate, commit or merge on that round. This holds
  in review-only workflows too. A conditional reviewer without a verdict is recorded `unknown`
  and does not block; a `grounding.warning` names it and says `non-blocking`. A round in which no
  reviewer gave a usable verdict fails the same way.
- **A failed planner is retried, then reported.** A planner node that fails (a crash, timeout or
  CLI error, an empty reply, or no parsable JSON plan block) is tried up to the planner's
  `max_retries` times in total (`agent_overrides.planner`, else `agent_defaults`; default 3),
  with a short pause between tries. In a custom `workflow`, a prose reply counts as the planner's
  brief. If every try fails, the developer runs without a plan, a `log` event with
  `stage: "planner_failed"` (`attempts`, `error`, `agent`, `node_id`) says so, the planner's
  checkpoint is `failed`, and the result summary says `planned: no (planner failed: <reason>)`
  (the reason cut to its last 300 characters). With `experimental.planner_enabled: false`, a task's
  `use_planner: false` or a workflow without a planner node, no planner runs and nothing is
  reported.
- **A failed task says why its last attempt failed.** Its `result_summary` ends with that
  attempt's `attempt.failed` reason, after any planner and test-integrity notes:
  `failed (max_retries) after 3 attempt(s); last: rejected by SECURITY (fail): <its reason>`.
  Read the `attempt.failed` events for every attempt's reason
  (`conclave_get_task_events` with `types: ["attempt.failed"]`).
- **A developer that lacks something stops instead of guessing.** When the task needs what the
  developer cannot get where it runs (a file or folder, a credential or token, a service, a value
  or decision only the requester has) or contradicts itself, its persona and prompt tell it to
  end its answer with one line `BLOCKED: <what is missing; where it looked>`. Conclave then fails
  the attempt at stage `developer` (`attempt.failed` with `blocked: true` and reason
  `developer blocked: <what>`), discards its changes and fails the task at once, with no
  review, gate, retry or post-mortem: `failed (developer_blocked) after N attempt(s); last:
  developer blocked: <what>`, its `task.failed` with reason `developer_blocked`, `stage` and
  `missing`. It is not a quality failure, so no flow review runs on it, and the tasks after it
  are blocked. A steer you send while that developer runs (`conclave_steer_task`) is taken as
  the missing input instead: the developer runs once more with it, beyond `max_retries`. Only a
  line that starts with `BLOCKED:` counts (after a list bullet, `>` or emphasis), never one in a
  code block, so a report that merely mentions being blocked changes nothing.
- **Three bounds limit the retries; the tightest ends the task.** The developer's `max_retries`
  (default 3) bounds the attempts in all. `execution.review_rounds_max` (default 20) bounds the
  attempts that reach review: once that many have, no further attempt starts. An `on_fail`
  edge's `max_iterations` (default 3) bounds the retries taken through that edge, so attempt 1
  plus at most `max_iterations` retries through it: a retry after a rejecting reviewer follows
  that reviewer's `on_fail` edge back to the developer (every rejecting reviewer's edge, when
  parallel reviewers reject together, and each must still allow it), a retry after a red test
  gate or a gate you failed at a checkpoint follows the gate's, and one after a developer error
  or a round without a usable verdict follows none. A task the developer's `max_retries` ended
  reads `failed (max_retries) after N attempt(s)`, also when another bound ran out at the same
  time; one that another bound ended names it with its value, e.g.
  `failed (review_rounds_max) after 1 attempt(s); stopped by execution.review_rounds_max=1; last:
  ...` or `failed (max_iterations) after 3 attempt(s); stopped by max_iterations=1 of on_fail edge
  e-security-developer-fail (security -> developer); last: ...`, and `task.failed` has that
  `reason`. With the defaults `max_retries` is the tightest bound, so raising an edge's
  `max_iterations` only allows more retries through it
  when that edge is the tightest bound, e.g. after you raise `max_retries`.
- Typical timeline: setup + baseline test run, planner, developer, each reviewer in turn, the
  gate, commit. Poll every 15–60 s; long silences during planning or development are normal.
- Costs are reported per dispatch in `agent.result.cost_usd`. Subscription-backed engines
  report a notional cost that counts against plan limits, not money. A dispatch that waited out
  a usage limit has one usage row per run, each that run's own cost (see Usage limits below).
- `conclave_get_task_usage(task_id)` sums a task's turns and tokens (input, output, cache read,
  cache creation) over its usage rows (`agent_count`, one per agent run), without cost;
  `conclave_get_project_usage(project_id)` gives a project's `calls` and `total_cost_usd`, its
  planning sessions' turns included (§9).
- Interaction logs (`conclave_list_interactions`, `conclave_get_interaction`,
  `conclave_query_interactions`) are kept for `system.interaction_log_retention_days` (§3). Their
  archive file is written only on request, never per dispatch:
  `conclave_get_observability_stats(export_parquet=true)` (REST
  `POST /api/observability/export-parquet`, the History tab's **Export interaction logs**) writes
  every row of all projects, with no cap, to `$CONCLAVE_HOME/INTERACTION_LOGS.parquet` (ZSTD
  Parquet) when `pyarrow` is installed (the `observability` extra:
  `pip install -e ".[observability]"`), else to `INTERACTION_LOGS.jsonl` (JSON Lines), and
  replaces that file atomically. It returns `ok`, `path`, `rows`, `format` (`parquet` or `jsonl`)
  and `size_bytes`. Conclave no longer writes a second copy into the daemon's working directory,
  and `CONCLAVE_PARQUET_SYNC`, which turned that copy off, is gone. Files written before stay
  where they are (an older `INTERACTION_LOGS.parquet` without `pyarrow` holds JSON Lines); delete
  them yourself if you do not need them.
- `conclave_query_interactions(sql, limit)` (REST `POST /api/observability/query`) runs one
  `SELECT` or `WITH` query (no `;`, no writing keyword) on a read-only connection of its own,
  beside the daemon's, so a heavy query holds nothing else up. It is stopped after 10 seconds
  (`isError`, REST `400`: the query took too long); narrow it, e.g. with a `WHERE` on
  `project_id` or a time range. It cannot read the `secrets` table, directly or in a subquery or
  `WITH`, nor SQLite's raw pages (`sqlite_dbpage`): such a query is refused with `isError`
  (REST `400`) naming the table. It returns `columns`, `rows` (at most `limit`, default 200) and
  `row_count`.

### Usage limits
- When an engine refuses work because a usage limit or the balance ran out (Claude Code's
  five-hour or weekly limit, a provider's HTTP 402 or 429), the dispatch **waits, then resumes**
  where it stopped. Nothing fails: no attempt or retry is spent, no plan is skipped, no reviewer
  verdict becomes `unknown`. Every dispatch does this: planner, developer, each reviewer, gate
  fix-ups, post-mortem, planning-session turns, the bug fixer's hunter, repro and consensus
  agents, and a swarm's decomposition. A Claude Code account that goes on past its limit on paid
  extra usage (its rate-limit info then reads `rejected` with `isUsingOverage` or
  `overageInUse`) is still served, so nothing waits. A Claude Code run that reported a refused
  limit but does not end is stopped 2 minutes later (or at the agent's timeout, if sooner) and
  waits the same way; it is never failed as a timeout.
- A wait lasts until the reported reset plus a minute, or `execution.quota_retry_minutes`
  (default 15, 1 to 1440) when the engine gives no reset time; a dispatch refused again waits
  again, with no cap. A reported reset more than 8 days ahead is beyond any usage window (a
  misread value, such as a retry-after in milliseconds read as seconds), so it is ignored and the
  wait lasts `quota_retry_minutes`, as without one: the `quota.waiting` event then has
  `reset_ignored: true` and still shows the reported `resets_at`. A Claude Code request refused
  while its rate-limit info still reads `allowed` (or extra usage serves it) hit a short burst
  limit, not an exhausted window, so it waits `quota_retry_minutes`, not until the window's
  reset. There is one gate per engine account, `claude-code` for every Claude Code dispatch (the
  host's one login) and `opencode/<provider>` for each registry provider (its key): while it is
  closed, every dispatch on that account, in every project, waits for it.
- The interrupted session is continued (Claude Code `--resume`, opencode `--session`) with a short continuation prompt; without a session, or when the engine no longer has it, the
  original prompt runs again.
- Where to see it: the task's (or planning session's) `quota.waiting` event (`engine`, `key`,
  `kind`: `rate_limit` | `billing`, `window`, `resets_at`, `reset_ignored`, `resumes_at`,
  `message`, `agent`, `node_id`) and `quota.resumed` (`engine`, `key`, `waited_seconds`,
  `resumed_session`);
  `conclave_get_engine_quota` (REST `GET /api/engines/quota`) for every gate, until when, and
  Claude Code's latest rate-limit windows (`rate_limit`); the UI's banner; and the webhook
  (`notifications.webhook_url`) receives `quota.waiting` once per gate closing and project.
- Waiting does not count against a task's `execution.wall_clock_budget_minutes`, an agent's
  `timeout_minutes` or an autonomous bug-fixer session's wall-clock cap
  (`bug_fixer.wall_clock_budget_minutes`).
- Costs: the run a limit interrupted keeps a usage row of its own, and each row is that run's own
  cost. Claude Code reports a resumed session's running total, so the resumed run's
  `agent.result.cost_usd` (and its usage row) is that total minus what the session's earlier runs
  already reported: the rows add up to the session's real cost. Claude Code saves those totals
  only when its process exits normally, so a run Conclave stopped (after a refused limit, or at
  its timeout) may leave none to restore: a resumed total below the one already reported is that
  run's own cost, charged in full, and the session's later runs are counted from it. A session
  the engine no longer has starts afresh and counts in full.
- To stop a wait, cancel as usual: `conclave_cancel_task` or `conclave_cancel_planning_session`
  ends it at once. A daemon restart during a wait puts the task back to `approved`; it runs
  again and waits again.
- After the wait the task goes on as before: with `auto_merge: false` (the default) a green task
  still stops at the merge step for you (`conclave_merge_task`).
- `conclave_launch_swarm` with a `prompt` decomposes it inside the call, so the call blocks while
  the planner's gate is closed; pass `units` instead.

## 7. Human in the loop

- `conclave_steer_task(task_id, message, node_id?)`: guidance injected into the next dispatch.
  A steer that arrives once the developer's dispatch has begun reaches the developer in one more
  round (even past `max_retries`): the task does not end without it. One for another step that
  has already run is reported as a `steer.unapplied` event when the task ends.
- `conclave_set_hitl_checkpoint(task_id, target_id, enabled)`: pause a running task after a node
  (e.g. `gate`) or on an edge; the task goes `waiting_for_approval`.
- `conclave_get_hitl_state(task_id)`: `armed` lists the node and edge ids armed on the task,
  `waiting` the ids it is paused at now. Both live in the daemon's memory: a restart clears them.
- `conclave_complete_node(task_id, node_id, status, verdict?, message?)`: resume a paused node
  (`completed`), fail it, or skip it; `message` is passed on as feedback. Failing the developer's
  or the gate's checkpoint, or overriding a reviewer to `fail`, fails the attempt: its
  `attempt.failed` has that `stage` (`developer`, `gate`, `review`) and the reason
  `operator rejected: <message>` (one line), which a task that then fails ends its summary with.
  A completion applies to the node's pass in one attempt only: the node's latest checkpoint
  attempt (over REST, the body's `attempt` when given). Posted while the node is not paused, it
  waits for that pass; once that pass has run, the node's pass in a later attempt drops it
  instead of applying it, with a `log` event (`stage: operator_resolution_dropped`, `node_id`,
  `posted_attempt`, `attempt`). To decide an upcoming pass, arm a pause on it and complete it
  there. `conclave_approve_task` applies to whatever is waiting. Completing a node that is not
  paused also resumes the node the task is paused at, if any: that node takes the completion
  posted for it, else completes. A task still `waiting_for_approval` after a daemon restart has
  no run waiting (`waiting` is empty): an approve or a completion sets it `approved`, and the
  worker resumes it from its checkpoints.
- `conclave_cancel_task(task_id)`: stop a task (its worktree is cleaned up). What it runs stops at
  once, a dispatch or a setup, baseline or gate command (its process group is killed), and the
  task ends `cancelled`; a baseline stopped this way is not cached. `cancelled: false` means
  nothing was stopped, for example a task a worker claimed at that moment: call it again. With a
  `state` too, the task moved on before the cancel: an approval reached a task waiting for
  approval first (`state: approved`), and it was left as it is (REST answers `409` naming it).
- `conclave_approve_task` / `conclave_cascade_approve_task` for tasks created without
  `auto_approve` (e.g. a planning session's task tree).

## 8. Reviewing, merging and comparing

- `conclave_get_task_diff(task_id, stat_only?, max_bytes?)`: live worktree diff while a task
  runs, the task branch diff once done. Review it like a pull request: correctness against the
  spec, error handling, tests that actually exercise the behaviour, no deleted or skipped tests,
  no unrelated changes.
- `conclave_merge_task(task_id)`: merges a `done` task's branch into the target through
  Conclave's guarded merge (conflicts leave everything untouched and return an error). Where the
  target is checked out (your main checkout or a linked worktree), it is merged there, so that
  checkout's files follow the branch; elsewhere the target is fast-forwarded only while it is an
  ancestor of the task's commit, else merged in a temporary worktree, so a commit that moved it
  meanwhile is kept. A checkout with local changes in the way (or a merge of yours in progress
  there) is left untouched: that is a transient error (REST `503`, an `isError` saying `retry`),
  not a conflict; clear it and retry. An auto-merge that meets it ends the task `failed` with
  `merge error into <target>; branch <branch> preserved` (`task.failed` reason `merge_error`; a
  real conflict is `merge_conflict`). If a change is not acceptable, do not merge it: create a
  follow-up task that states exactly what to fix, or cancel and rewrite the spec.
- **Test-integrity flags.** A `test_integrity.flagged` event (and a `test integrity (...)` note in
  the result summary) means the change took pre-existing coverage away: `deleted_file` (a test
  file deleted or moved out of the suite), `removed_test` (a test removed and not added back
  elsewhere in the change) or `skip_marker` (a skip, xfail, todo or focus marker added). Reviewers
  are told to fail such a change unless the request asks for it, so the developer usually
  restores the test on its next attempt. Under `block`, a flagged change that still passes ends
  `done` with `merged=False` on its branch, even with `auto_merge: true`. Read the diff: merge it
  with `conclave_merge_task` only if the removal or skip was intended (say so in the request next
  time), otherwise create a follow-up task that restores the tests and fixes the code. The check
  is conservative: a renamed test shows as a removed one. It reads test code and does not run it,
  so a test config change that deselects tests, or a test switched off by control flow, is not
  flagged; review those in the diff.
- **Comparing models (bake-off)**: give each candidate its own project on its own clone, the
  same base commit, the same spec and the same reviewers; score with acceptance tests the agents
  never see, the gate, review rounds, diff quality, cost and time. Merge the better diff.

### Knowledge and the .conclave/ folder

What a project's agents should know about it (how to run something, a trap in the code, the
company's conventions) is its **knowledge**: titled Markdown items (`conclave_save_knowledge`; at
most 100 of 20000 characters), each for every agent (`agents: ["*"]`) or those named. A
workflow node's `knowledge` (item names) adds items for that step only, e.g. a release checklist
for a release step. Every dispatch gets its agent's and step's active items whole, in its
prompt's REPO KNOWLEDGE section (planning turns too); keep them short and durable, since every
dispatch pays for them. The project's rule files (AGENTS.md, CLAUDE.md, CONCLAVE.md) still reach
every agent as PROJECT RULES. A failed task's post-mortem ends with `LESSONS FOR THE TEAM`; its
lessons become a **proposed** item (`lesson-<task>`) that no agent gets until the owner approves
it (`conclave_approve_knowledge`) or rejects it (`conclave_delete_knowledge`): never decide
those yourself.

The repository keeps the durable copy in **`.conclave/`** (`execution.sync_conclave_dir`; on for
projects attached since, off for those attached before, until their owner turns it on): its
knowledge (`knowledge/<name>.md`), named flows (`flows/<name>.json`), project agents
(`agents/<name>.md`) and the shared settings (`settings.json`: the default flow and the part of
the settings delta about how the team works). The folder is the repository's, and anyone who
commits there (a task's agent too) can change it, so it never holds, and a restore never reads,
commands, sandbox or isolation settings, grants, engine profiles, auto-merge, the gate's rules,
the target branch, notifications or protected paths; nor secrets or run history. Conclave
commits each change to the target branch itself (author Conclave, never pushed), within a
minute or at once for knowledge and flow edits; nothing in a checkout is touched but a
fast-forward where the target is checked out (a local change in the way fails the sync, retried
at the next one, with a `log` event `stage: "repository_folder"`). Conclave's database is the
source: an edit made to the folder in the repository is replaced at the next sync ("replace an
edit made outside Conclave"). A repository attached with a folder already there (`status`:
`foreign: true`) is left alone by every automatic sync: after a reinstall, run
`conclave_conclave_dir(action: "import")` (Settings → Restore from .conclave/), which stores what
validates, names what it skipped and what it held back (`held_back`: set those yourself, after
reading them), and never deletes; `action: "sync"` instead replaces the folder with the
project's (the owner's call).

### Several flows per project

A project can hold several flows: **main**, its own workflow (the config's `workflow`, with its
versions, proposals and templates, edited with the workflow tools above), and any number of
**named flows** (`conclave_save_flow`: a graph, or a copy of `main` or another flow; at most 30),
for example a light flow for docs changes and a full one for risky code. All of a project's
flows share its agents (personas, models and grants): a flow's nodes choose agents, models and
efforts per step as main's do. One flow is the project's **default** (`conclave_set_default_flow`;
`main` until you choose): a task runs the flow named by `conclave_create_task(flow=...)`, else
the default **when it runs**, so planning, bug-fixer and swarm tasks follow the default too.
`task.started` names the flow it ran. A task feeds only its own flow's review (§8), and its flow cannot be
deleted while it is unfinished (nor can the default). A flow deleted under a task that had not
started fails it (`flow_missing`). REST: `GET`/`POST /api/projects/{id}/flows`,
`GET`/`PUT`/`DELETE /api/projects/{id}/flows/{name}`, `PUT /api/projects/{id}/default-flow`.

### Flow reviews and proposals (the user decides)
- **A pending proposal is the user's decision, never yours.** When one appears (a
  `workflow.evolution_proposed` event, `conclave_get_project_status`'s
  `awaiting_user.flow_proposals`, or `conclave_list_workflow_proposals(state: "pending")`), tell
  the user what it changes and why (its `reason.summary`, `reason.changes`, `reason.evidence`,
  `reason.missing`, and how later tasks judged it, below), then wait. Call
  `conclave_decide_workflow_proposal` only with the decision (and reason) the user gave you.
- After each finished task of a flow that ends in a flow review step, the step runs once in the
  project's checkout, read-only, with that step's model and effort. It is told to keep the flow
  unless the tasks give evidence that a change matters, and it answers in a fixed vocabulary that
  Conclave applies itself: `add_reviewer` (an existing agent; with `triggers` it is optional),
  `make_required`, `make_optional`, `set_triggers`, `remove_step`, and `missing` (something the
  team lacks that no agent does: named, never applied). Conclave refuses what the evidence does
  not allow and records why (`reason.dropped`): a step is removed or made optional only after it
  ran on at least 5 of the flow's last 10 tasks without one grounded catch; the developer, gate,
  merge and flow review steps are never changed; at most 3 changes per proposal.
- One proposal per flow waits at a time. While it waits, each later review proposes nothing new
  and only says whether its task supports, contradicts or says nothing about it (a run with
  outcome `noted` and `detail.assessment`), so the user sees whether the evidence grows. A
  rejection stands while the flow is the graph it was made on: the same change is not proposed
  again (outcome `suppressed`). A task on a named flow feeds that flow's review only.
- `conclave_list_flow_reviews(project_id, flow?, proposal_id?)` lists the runs, newest first:
  `outcome` (`keep`, `proposed`, `noted`, `suppressed`, `unreadable`, `failed`), `summary`,
  `detail` (`evidence`, `changes`, `dropped`, `missing`, `assessment`, `tasks_seen`) and
  `proposal_id`; each run also emits `flow_review.completed`. Its dispatch is the task's (usage,
  `agent.result`).
- `conclave_list_workflow_proposals(project_id, state?, flow?, include_graphs?)` lists the
  proposals, newest first, each with the `flow` it changes, its `state`, the `reason` above
  (`changes` in words, `graph_changes` step by step, `ops`, `evidence`, `missing`, `dropped`)
  and the decision, without graphs; `include_graphs: true` adds the `proposed_graph` and the
  `base_graph` it was made from. A change of when a step runs names every trigger it adds and
  removes ("Run devops only when the change matches: adds `*.tf`; removes `Procfile`; 16
  unchanged"), so the user can decide without the graphs.
- `conclave_decide_workflow_proposal(project_id, proposal_id, decision, reason?)`, on the user's
  word: `approve` applies the proposed graph to its flow (main: as a `proposal` version you can
  revert; a named flow: in place, no version); it is refused while the flow differs from
  `base_graph` (reject it: the next review proposes again on the flow as it is). `reject` records
  the decision and leaves the flow alone. It answers in one line: `decision`, `proposal_id`,
  `state`, `summary`, `changes` and `version_id` (the version an approval created, `null` on
  reject or for a named flow); `include_graphs: true` returns the decided proposal and the
  version with their graphs instead, and on approve the live `workflow` and `is_custom`.
- A flow without a flow review step is never reviewed and gets no proposals; add one with
  `conclave_workflow_upsert_node` (`kind: "flow_review"`, `agent: "flow-reviewer"`, after the
  merge step) or in Agent Studio → History.
- `conclave_list_workflow_versions(project_id, limit?)` shows every change, newest first:
  `source` (`evolver`, `operator`, `template`, `revert`, `proposal`), `reason`, `created_at`,
  `graph_after` and `graph_before` (`null` = the pipeline derived from the agents policy). The
  graph, node and edge tools, templates, Store installs, config patches that change `workflow`
  and approved proposals all record one (`evolver` marks versions the removed rule-based
  evolver made); pass `reason` to say why. Writes of a workflow graph run one at a time (these,
  REST's whole-graph `PUT /api/projects/{id}/workflow` and global settings writes), so none
  undoes another it did not see; an approval compares and applies under the same lock, so one
  that lost the race is refused as stale.
- `conclave_revert_workflow(project_id, version_id, reason?)` restores that version's
  `graph_after` as a new `revert` version (history is never deleted); a version holding `null`
  restores the derived pipeline. It returns `changed`, `reverted_to`, `version` and `is_custom`
  without graphs; `include_graphs: true` adds the restored `workflow` and the version's graphs.
- REST: `GET /api/projects/{id}/workflow/versions?limit=`,
  `POST /api/projects/{id}/workflow/versions/{version_id}/revert`,
  `GET /api/projects/{id}/flow-reviews?flow=&proposal_id=`,
  `GET /api/projects/{id}/workflow/proposals?state=&flow=`, and
  `POST /api/projects/{id}/workflow/proposals/{proposal_id}/approve` (or `/reject`); a refused
  approval is a `409`.

## 9. Planning big goals

`conclave_create_planning_session(project_id, prompt, title, max_rounds)` runs a panel of
specialists that debate and build a task tree, for at most `max_rounds` discussion rounds (1–50,
default 5; anything else is refused). Follow it with `conclave_get_planning_session`,
add guidance with `conclave_interject_planning_message`, then `conclave_approve_planning_session`
(creates the tasks) or `conclave_cancel_planning_session`. Review the tree before approving: only
its leaves are carried out, and a leaf's developer sees nothing of the discussion, so each leaf's
description must hold every name, signature, behaviour, error message and acceptance criterion
it needs (interject to ask the planner for that).

What approval creates (`task_ids`, in this order):
- One task for the session itself, `done`, its request the whole prompt; nothing runs on it.
- One task per **leaf** node (a node without children), each a subtask of the session task, in
  plan order: depth first (a parent node's leaves before the next one's), siblings in the order
  the tree shows them. Each runs after the one before it (`after_task_id`; the Workspace shows
  "Runs after: <title>"). A node with children only groups: it is marked approved and gets no
  task.
- A planned task's request is the leaf's description (its title when it has none), then
  `Part of: <title>: <description>` for each node it is under, outermost first, then the
  session's prompt, whole, under THE GOAL THIS PLAN SERVES (marked as context: what it says
  about planning was for the planners).

The tasks land in the `inbox`: approve them all with `conclave_cascade_approve_task` on the
session task (the first id), or one by one. Approving the session again returns the planned
tasks' ids and creates nothing. Then:
- They run one at a time, in plan order: a task is claimed only once its parent and the task it
  runs after are `done`.
- With `execution.auto_merge` off (the default) each must be merged before the next starts: the
  next one stays queued (`approved`) while the one before it is `ready_to_merge`, and the worker
  claims it once that change is merged (read the diff, then `conclave_merge_task`; or merged in
  git by hand). So each task builds on the merged work of those before it. A done task with
  nothing to merge (no branch) holds nothing up. Any subtask waits for its parent's merge so.
- A failure (a merge conflict included) or a cancel blocks the tasks after it and its subtasks,
  transitively (`blocked`): they could never start, and say so. Once you fixed the cause,
  `conclave_cascade_approve_task` on the session task approves every inbox, failed, blocked or
  cancelled task under it again. Deleting a planned task makes the ones after it run after the
  task before it.
- Planning has a cost: each planning turn adds a usage row to its project (no task), so
  `conclave_get_project_usage` counts it; `conclave_get_task_usage` holds a task's own runs only.

## 10. When Conclave works on its own repository

- Develop on a separate branch (not the branch the running daemon is checked out on) and promote
  to the stable branch only when the gate is green.
- The file watcher is off by default: the daemon reloads its own code only when asked, with
  `conclave_reload_system` (or **Reload now** on the Settings page), which waits until no task
  runs unless `force: true`. To reload automatically when files in its checkout change, turn on
  `system.hot_reload_watch` in the global settings
  (`conclave_patch_config(config={"system": {"hot_reload_watch": true}})` without `project_id`).
  It is read live, so no restart is needed, and a project value is ignored. With it on, avoid
  editing that checkout while tasks run.
- `conclave_get_reload_status` shows `watcher_enabled`, `reload_pending` and `changed_files`
  without reloading.
- A hot reload keeps the running daemon objects (the watcher loop, the retention loop), so a
  change to them takes effect after a restart; restart the daemon once after deploying such a
  change. It keeps the daemon's engine router too, but every dispatch after the reload runs on a
  router of the reloaded code. What the daemon does only at its start (the warning about unused
  environment variables, deleting the folders of the removed engine) waits for the next restart.

## 11. Pitfalls and response shapes

- `conclave_get_task` returns `{"task": {...}, "checkpoints": [...], "verdicts": [...],
  "usage": {...}, "hitl": {"armed": [...], "waiting": [...]}}`: the task, request and plan
  included, is under `task`; each checkpoint is only `{node_id, attempt, status, git_tree_sha}`
  (`include_checkpoints: true` returns the full rows, artifacts included); the verdicts, at most
  100 (`conclave_get_task_verdicts` returns up to 200), come without `evidence`
  (`include_evidence: true` adds it); the token totals are under `usage`. List tools may wrap
  lists too (`conclave_list_quarantine` returns `{"integrity": {...}, "entries": [...]}`, and
  `conclave_get_quarantine_integrity` just the integrity block) — read the keys before indexing.
- Answers leave bulk out unless you ask for it. `conclave_list_projects`,
  `conclave_get_project_status` (its `project`) and `conclave_set_project_mode` return each
  project's `id`, `name`, `path`, `default_branch`, `mode` and `created_at`, without its stored
  `config` (`include_config: true`; `conclave_get_config` shows the effective config).
  `conclave_get_task` leaves out checkpoint artifacts and verdict evidence (`include_checkpoints`,
  `include_evidence`). `conclave_list_workflow_proposals`, `conclave_decide_workflow_proposal`
  and `conclave_revert_workflow` leave out every workflow graph (`include_graphs: true`).
  `conclave_get_task_events` leaves out the agents' streamed output (`include_output: true`).
  Tools that change a config or graph still return what they changed, and
  `conclave_get_workflow`, `conclave_list_workflow_versions` and `conclave_store_list` always
  include their graphs.
- Event lists are paged, 500 events per call (§6); a single call is not the full history:
  pass `types` to read only the events you need. The other list tools return one bounded page
  with no cursor: each tool's description gives its cap and order.
- Some MCP clients show each tool with the server's name in front
  (`conclave_conclave_list_projects` for `conclave_list_projects`): they are the same tools,
  with the same arguments.
- Tool errors come back with `isError: true` and a text message; they are not exceptions.
- Over the stdio bridge (`conclave-mcp`) with the daemon down, `initialize`, the tool list, the
  prompts and this guide still answer, but every tool call returns `isError` with
  `Conclave daemon unreachable at <url>: <reason>`. The bridge never runs a tool itself: start
  the daemon (`./conclave` or `systemctl --user start conclave`) and call again. When the daemon
  errors or times out, a request gets a JSON-RPC error from the bridge; a notification (a
  message without an `id`) gets no answer at all, as JSON-RPC requires.
- Attaching an already-attached path is refused with `isError` and changes nothing; change that
  project with `conclave_patch_config` (§3).
- Settings are layered (§3): a global change reaches every project that does not override that
  key, on its next task. To see where a value comes from, call `conclave_get_config` with
  `include_layers: true`.
- A project override hides later global changes to that key. To follow the global value
  again, unset it (`unset: [...]`) or set it to the inherited value.
- `null` sets a value; it does not delete an override. Use `unset` to remove one.
- `apply_to_all_projects` defaults to `false`: a global patch writes nothing into projects. Pass
  `true` to also clear the patched keys from every project, for example when projects still
  override the old value.
- A global `target_branch` alone does not change where a project's tasks merge: patch the
  project's `target_branch`, or pass `apply_to_all_projects: true` (§3).
- A task that fails at **baseline** usually means the test or setup command is wrong for the
  target branch — fix the config, not the code.
- A task that fails with reason `engine_not_started` stopped because its engine exited before it
  read the task: Claude Code (a wrong or broken binary, a flag it refused, no login or a refused
  one; in the sandbox, no stored Claude Code token, or one it refused), or opencode
  (not installed or older than 2, a sandbox that cannot start, a provider or model missing from
  the registry, a key the provider refused, a model it does not serve). Its summary quotes the
  cause; the stage it stopped at (the `task.failed` event's `stage`) is marked `failed`. Fix the
  engine (`claude --version`, the login, `CONCLAVE_CLAUDE_BIN`; for a sandboxed Claude Code
  worker the operator's token in Settings → Claude Code login; for opencode Settings → Model
  providers and its connection check, `CONCLAVE_OPENCODE_BIN`, bubblewrap, passt), then approve it
  again: retries without a fix would fail the same way, so none are made.
- A task that fails with reason `developer_blocked` lacked something only the user can give
  (§6); its summary says what and where the developer looked. Tell the user exactly what is
  missing and ask for it: a grant to the developer agent (a folder or credential, §3 Agent
  grants) or the data itself in a new request. Never approve it again unchanged and never tell
  the developer to guess or invent it; while such a task runs, a steer can supply it.
- A task that fails with reason `no_test_command` had no test command: at once, before any agent
  ran, or at its gate when the command was removed while it ran (nothing was committed). Set
  `execution.baseline_test_command` (or `allow_no_test_command: true`) and approve it again
  (`conclave_approve_task`).
- A `done` task with `ready_to_merge: true` (in `conclave_get_task` and `conclave_list_tasks`;
  `merged: false`, its summary says `merged=False`) waits for you; `merged` turns true once a
  `task.merged` event (or a `task.done` with `merged: true`) records the merge.
  `ready_to_merge` is true only while its branch still holds a commit the target branch lacks: a
  branch merged or deleted outside Conclave (by hand in git) leaves `merged: false` and
  `ready_to_merge: false`, nothing to merge. A `done` task whose summary says `no changes` (its
  `task.done` has `no_changes: true`) built nothing: its developer changed nothing, so nothing
  was committed or merged, even with `auto_merge` on; reviewers can pass an empty change, so read
  their verdicts and tell the user, since a request that asked for a change was not done.
  `auto_merge` is off by default,
  so a green task stays on its branch until you read the diff and call `conclave_merge_task`. To
  merge automatically again, set `execution.auto_merge: true` in the global settings or per
  project. With `not auto-merged` in the summary, `test_integrity: block` held it even though
  `auto_merge` is on (§8). The autonomous bug-fixer follows the same setting: with it off, a
  candidate whose fix task ends `done` is marked fixed while the fix waits on its branch.
- The bug fixer proves each candidate with a test in a fresh worktree, which it sets up with
  `execution.setup_command` first, as a task's. A proof that cannot run (setup or test command
  failing or missing, a timeout) parks the candidate at `deferred` with
  `repro inconclusive (...), try N of 3`; a later cycle tries it again after 15 minutes, and
  after the third try its reason says `given up` and names the commands to check. A sweep that
  only ever parks candidates means the project's setup or test command does not run in a fresh
  worktree. The hunter is told the region's known candidates, so it looks for another bug.
  The bug fixer takes up waiting candidates before it hunts. To send a parked or handed-over
  one back (after fixing the setup, say), `conclave_retry_bug_candidate`; to drop one,
  `conclave_close_bug_candidate` (both also in the Bug-Fixer panel).
- If a model's `model_reported` differs from the configured one, stop and investigate before
  trusting results (wrong engine, wrong model string, or routing problem).
- Settings saved under the first opencode engine (before it was removed, and opencode came back
  with the registry) were cleaned at that upgrade: a stored model that was not
  `claude-code/<model>` was removed, so that agent, node or picker now
  inherits (an agent the built-in default `claude-code/claude-opus-5-5`, unless the global
  settings name another). Read `conclave_get_config(include_layers: true)` and set a cheaper
  `claude-code/<model>` where an agent should not run the default.
- Claude Code workers are isolated by default (§3): a worker that needs an MCP server, a skill or
  slash command, a user plugin, a user-level setting (such as an `env` block or `apiKeyHelper`
  in `~/.claude/settings.json`), a built-in tool outside the allowlist, a background task or a
  memory file other than the root rule files (§3, "Project rule files") does not get it. A Bash command it runs without a timeout of its own stops after 20 minutes instead
  of moving to the background (the agent may ask for up to its `timeout_minutes`). Turn
  isolation off for that project:
  `conclave_patch_config` with `config: {"execution": {"worker_isolation": false}}`. Do the same
  on a host with an administrator's `managed-mcp.json`: Claude Code refuses `--strict-mcp-config`
  there and exits at startup, so every isolated dispatch fails.
- Stopping a task, or a gate or setup command (its cancel or its timeout), ends every process it
  started, including a server it started in a session of its own or that daemonized itself: a
  dev server, database or test fixture started by an agent or a command does not outlive it.
  Each such process carries `CONCLAVE_RUN_TOKEN`, by which the stop finds it.
- Frequent `context_truncated` events mean diffs or test output exceed the limit (§3): agents can
  still run the command named in the marker, but for whole-diff review raise
  `context.bulk_max_chars` (or `compaction_max_chars`), or make the task smaller or the test
  output quieter.
- A repository that commits build output (minified bundles, generated code) should mark it
  `-diff` in its `.gitattributes`, e.g. `dist/** -diff linguist-generated=true`. `git diff` then
  shows each such file as one `Binary files ... differ` line, so the reviewers' diff (and
  `conclave_get_task_diff`) keeps its room for the real change instead of being cut around the
  bundle. Merges still merge those files as text. Conclave marks its own committed UI bundle
  this way.
- A task whose attempts keep failing with `REVIEW INCONCLUSIVE` feedback naming a mandatory
  reviewer never got that reviewer's verdict (§6): read its `agent.result` errors (engine down, a
  wrong model string) and its persona. A custom persona for a reviewer must keep the JSON verdict
  block its built-in ends with.
- `conclave_compact_session` on a task only records a summary and a size estimate; it never
  changes the request or plan that agents receive.
- A flow review never changes a flow by itself: its proposals wait for the user. Check
  `conclave_get_project_status`'s `awaiting_user` (or the `workflow.evolution_proposed` events),
  tell the user, and decide only on their word (§8). A rejection stands while the flow is
  unchanged, so a rejected proposal does not come back after every task.
- Approving a proposal fails with `isError` when its flow changed after it was made (an edit, a
  template, a revert or another approval); reject it, and the next flow review proposes again on
  the flow as it is.
- A revert restores a version's `graph_after`. The workflow a project had before its first
  recorded change is only that version's `graph_before`: to get back to the derived pipeline
  when no version holds `null`, apply the `standard` template (itself recorded).
- Versions record changes to a project's own settings. A global `workflow` change reaches the
  projects that inherit it without a version in their history.

## 12. Tool index

Every MCP tool, grouped by purpose. Read the guide section named for the flow before using a
group for the first time.

### Projects & config
- `conclave_list_projects` — see which repositories are attached before picking a `project_id`.
- `conclave_attach_project` — attach a local git repo with its gate's test (and setup)
  command (an already-attached path is refused); it stores only the settings chosen at attach.
- `conclave_detach_project` — remove a project, stop its worker, and clean in-progress worktrees.
- `conclave_get_project_status` — check whether a project's worker is paused or running, and
  what waits for the user's decision (`awaiting_user`).
- `conclave_pause_project` — stop the worker from starting new tasks.
- `conclave_resume_project` — restart a paused worker.
- `conclave_set_project_mode` — switch between task_queue and autonomous_bug_fixer mode.
- `conclave_get_config` — read the effective config before changing behaviour;
  `include_layers: true` also returns the global and project layers.
- `conclave_patch_config` — merge execution, agent, planning, and workflow settings into a
  project or the global layer; `unset` removes overrides, `apply_to_all_projects` clears the
  patched keys from every project.
- `conclave_get_config_schema` — look up every valid config key with its type, default and
  description.
- `conclave_list_models` — see the models the pickers offer, the default model, the model
  provider registry (without keys) and which engines this host has.

### Tasks
- `conclave_list_tasks` — find tasks, optionally filtered by state; `ready_to_merge` marks a
  done task that waits on its branch, `merged` one already merged.
- `conclave_create_task` — queue a coding or PR-review task (auto_approve=true runs it now).
- `conclave_get_task` — read state, branch, result summary, checkpoint summaries and verdicts
  for one task (`include_checkpoints`, `include_evidence` for the bulk).
- `conclave_get_task_events` — page through execution events while a task runs (`types` picks
  the event types; `include_output` adds the agents' streamed output).
- `conclave_cancel_task` — stop a task you no longer want.
- `conclave_delete_task` — remove a finished task and its records.

### Review & merge
- `conclave_get_task_diff` — review the change as a unified diff before merging.
- `conclave_merge_task` — merge a done task's branch through the guarded merge.
- `conclave_get_task_verdicts` — read grounded reviewer verdicts across attempts.
- `conclave_get_task_checkpoints` — inspect step-level checkpoints and tree SHAs.

### Human-in-the-loop
- `conclave_approve_task` — approve an inbox, failed, blocked, cancelled, or paused task.
- `conclave_cascade_approve_task` — approve a parent and all descendants in dependency order.
- `conclave_set_hitl_checkpoint` — arm or disarm a pause on a node or edge.
- `conclave_get_hitl_state` — see what a task waits on and which pauses are armed on it.
- `conclave_complete_node` — resume, fail, or skip a node paused at a checkpoint.
- `conclave_steer_task` — inject guidance into the next dispatch.

### Workflow
- `conclave_get_workflow` — inspect the effective graph and available presets.
- `conclave_apply_workflow_template` — start from a built-in preset.
- `conclave_set_workflow` — replace the whole graph (validated as a DAG).
- `conclave_workflow_upsert_node` — add or change an agent/stage node.
- `conclave_workflow_remove_node` — drop a node and its edges.
- `conclave_workflow_upsert_edge` — connect or update a directed edge.
- `conclave_workflow_remove_edge` — remove one directed edge.
- `conclave_list_flow_reviews` — what each flow review run concluded after a task.
- `conclave_list_workflow_proposals` — the flow reviews' proposals and their evidence (the
  user's decision; `include_graphs` for the graphs).
- `conclave_decide_workflow_proposal` — relay the user's approve or reject of a proposal.
- `conclave_list_workflow_versions` — see every recorded workflow change, newest first.
- `conclave_revert_workflow` — restore an earlier version's graph as a new version.
- `conclave_list_flows` — list a project's flows (main and named) and its default.
- `conclave_save_flow` — add a named flow (a graph or a copy of another) or change one.
- `conclave_delete_flow` — delete a named flow no unfinished task runs.
- `conclave_set_default_flow` — choose the flow a task runs when it names none.

### Agents
- `conclave_list_agents` — see global and project-scoped personas.
- `conclave_upsert_agent` — create or update a persona with Markdown instructions.
- `conclave_delete_agent` — remove a custom persona or reset a built-in one.
- `conclave_configure_agent` — set model, effort, tooling, retry settings and grants per agent.
- `conclave_list_grant_registries` — list the credentials and MCP servers agents can be granted.
- `conclave_list_knowledge` — list a project's knowledge items (active and proposed).
- `conclave_save_knowledge` — add or change a knowledge item (for every agent or those named).
- `conclave_delete_knowledge` — delete a knowledge item, or reject a proposed one.
- `conclave_approve_knowledge` — approve a proposed item (the owner's decision only).
- `conclave_conclave_dir` — the repository's `.conclave/` folder: status (in step, foreign), sync now (replaces a foreign folder), or restore (shared settings only; `held_back` names the rest).
- `conclave_compact_session` — summarize a task's context, or digest old planning turns.

### Planning
- `conclave_list_planning_sessions` — find planning sessions for a project.
- `conclave_create_planning_session` — start specialists debating a task tree.
- `conclave_get_planning_session` — read the transcript and proposed tree.
- `conclave_interject_planning_message` — add human guidance and trigger a planner turn.
- `conclave_approve_planning_session` — turn the tree's leaves into inbox tasks that run one
  after another (§9).
- `conclave_cancel_planning_session` — stop a session you do not want.

### Quarantine
- `conclave_list_bug_candidates` — review candidates from the autonomous bug-fixer ledger.
- `conclave_list_needs_human` — review the candidates the bug fixer handed to a human.
- `conclave_retry_bug_candidate` — send a parked, handed-over or dismissed candidate back to the
  bug fixer (its fix again when it has a proven test, else proved again).
- `conclave_close_bug_candidate` — close an open candidate (`closed by the operator`).
- `conclave_list_quarantine` — inspect quarantined test patterns and gate health.
- `conclave_get_quarantine_integrity` — check gate health: which quarantine entries expired.
- `conclave_add_quarantine` — quarantine a flaky test pattern until a date.
- `conclave_delete_quarantine` — remove a quarantine entry.

### Store & swarms
- `conclave_store_list` — browse reusable workflows, personas, and config presets.
- `conclave_store_publish` — publish or update an item in the Store.
- `conclave_store_delete` — remove a custom Store item.
- `conclave_store_install` — apply a Store item to a project.
- `conclave_launch_swarm` — run a parallel batch of worktree sessions for mass changes.
- `conclave_get_swarm_status` — check a swarm's progress and task counts.

### Observability
- `conclave_list_interactions` — list logged agent and MCP conversations.
- `conclave_get_interaction` — read one full transcript and tool breakdown.
- `conclave_query_interactions` — run a read-only SQL SELECT over interaction logs (stopped
  after 10 seconds; cannot read secrets).
- `conclave_get_observability_stats` — read aggregated cost, token, and model stats, or export
  every interaction log to a file.
- `conclave_get_task_usage` — read one task's turn and token totals.
- `conclave_get_project_usage` — read one project's usage calls and total cost.

### System
- `conclave_get_engine_quota` — see which engine accounts wait for a usage limit, and until when.
- `conclave_get_reload_status` — check hot-reload state without triggering one.
- `conclave_reload_system` — hot-reload Conclave in place (defers while tasks run).
- `conclave_get_pilot_guide` — fetch a recipe (`section="recipes"` lists them) or re-read this
  guide, one section or all of it.
