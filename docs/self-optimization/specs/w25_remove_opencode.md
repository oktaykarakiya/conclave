Remove the opencode engine. Claude Code becomes the only engine and the default, and every stored setting that named opencode is cleaned up.

CONTEXT. The owner decided on 2026-11-23 to drop opencode. Hermes Agent arrives later as an opt-in second engine, in its own task, and per-agent MCP grants in another. Until then Claude Code is the only engine.

The owner's principle for Conclave: "this tool is simple, does what it says, and can do this efficiently. The user needs to provide all the tool needs." So nothing may stay behind that only made sense for opencode, and a setting that no longer does anything must not exist.

Today opencode is the default engine (`CONCLAVE_ENGINE`, `providers/router.py`) and `deepseek/deepseek-flash` is the built-in model. It accounts for about 1,600 lines in three modules plus references across the code base. On the live daemon only the global default model and one project's inherited default still name it; every configured agent override is already `claude-code/claude-opus-5-5`.

REQUIRED CHANGES.

A. Remove opencode and everything that exists only for it:
- Delete these modules outright:
  - `src/conclave/providers/opencode_cli.py`;
  - `src/conclave/providers/sandbox.py`. Only opencode workers were sandboxed, and the generic bubblewrap probe has no other user.
- Remove from `providers/effort.py` the opencode parts: `OpencodeVariants`, `parse_verbose_models` and the opencode docstring. Keep `choose_effort` and the Claude effort handling.
- Remove the `WorkerSandbox` setting:
  - the enum and `execution.worker_sandbox` in `config/models.py`;
  - `ResolvedProfile.sandbox`;
  - `sandbox_fallback_payload` and the `worker_sandbox` log event in `engine/runner.py`;
  - the sandbox notice in `planning/session.py`;
  - the MCP `worker_sandbox` property (`mcp/tools.py`);
  - the Settings "Worker sandbox" select;
  - the `hot_reload.py` entries.
- Remove the agent settings that only opencode read: `cli_agent`, `thinking` and `pure` (`config/models.py`), with their MCP, REST and SPA counterparts (`types.ts`, `runtime.py` `_CLI_AGENTS`, the models catalog's `cli_agents`).
- In `providers/router.py`, remove `Engine.opencode`, `parse_engine` and the `CONCLAVE_ENGINE` default handling, `CONCLAVE_OPENCODE_BIN`, and the opencode instances in `EngineRouter`. Keep the router itself, with Claude Code as its one engine: the Hermes task adds the second.
- In `providers/quota.py`, remove the `opencode/<provider>` quota keys.
- In `engine/project_rules.py`, remove the opencode branch: what opencode loads natively. The Claude Code rules (isolated or not) stay exactly as they are.
- In `providers/claude_cli.py`, remove the Windows `.cmd` resolver's hard-coded `node_modules/opencode-ai/...` path. Keep the generic `.cmd` resolution.
- Replace the `"opencode/default"` fallbacks in `engine/runner.py`, `planning/session.py` and `observability/parquet_sync.py` with the model actually used, or `"unknown"`. Replace profiles named `"opencode"` with the Claude Code profile.
- Remove the MCP connect snippets for opencode (`mcp/server.py` `opencode_remote_json`/`opencode_stdio_json`, `api.ts`, the "Connect OpenCode" card in `SettingsView.tsx`). Keep the Claude Code connect card.
- Remove the built-in store preset `gemini-flash-lite-swarm` from `bootstrap.py`; it names an opencode model.
- In the launcher `./conclave`, remove opencode discovery, the `CONCLAVE_ENGINE` default and every opencode mention.
- `src/conclave/procs.py` is engine-agnostic and stays unchanged in behaviour (only its docstring's opencode example changes). So do the quota gate, `choose_effort`, `run_shell` and the Claude Code isolation (W8, W17, W19).

B. Claude Code is the default, and every model names its engine:
- `AgentSettings.model` defaults to `claude-code/claude-opus-5-5`.
- A model string must start with `claude-code/`. Saving any other value is refused with a 4xx that names the accepted form. This covers REST, MCP, the agent studio, workflow nodes and `ui.model_choices`. Nothing is silently routed to another engine.
- The built-in model choices are `claude-code/claude-opus-5-5`, `claude-code/claude-sonnet-5-5` and `claude-code/claude-haiku-5-5`. The CLI's aliases (`claude-code/opus`, `sonnet`, `haiku`, `default`) stay accepted, but are not offered.
- `CONCLAVE_ENGINE` and `CONCLAVE_OPENCODE_BIN` are no longer read. If either is set, the daemon logs one warning at start naming it as unused, and starts normally.

C. Migration 15, append-only: a Python data step (like migration 13), registered in `pending_data_migrations` and idempotent, so running it twice changes nothing more. It cleans every stored config:
- **Which rows:**
  - `projects.config_json`;
  - every `config_preset` store item's payload, `global-defaults` included;
  - the graph JSON of `workflow_versions` and `workflow_proposals`.
- **What it removes:**
  - every model value that does not start with `claude-code/`, in `agent_defaults.model`, `agent_overrides.<agent>.model`, workflow nodes' `model` and the `ui.model_choices` entries. Each such setting then inherits (`agent_defaults` falls back to the built-in default);
  - `cli_agent`, `thinking` and `pure` wherever an agent's settings are stored;
  - `execution.worker_sandbox`;
  - an override or delta that becomes empty.
- **The seeded preset:** the `gemini-flash-lite-swarm` store item is deleted if present.
- **Every changed row** must still load under the new models (`extra="forbid"`).
- **Reporting:** the step logs each changed project, preset and workflow row with the keys it removed, at INFO, never values other than model strings.
- **Untouched:** history: events, usage, interaction logs, verdicts.

D. On daemon start, delete `$CONCLAVE_HOME/opencode-homes` when it exists. It holds Conclave's copies of opencode credentials. Log one INFO line, and never follow a symlink out of `$CONCLAVE_HOME`.

E. Docs, in the same change:
- AGENTS.md:
  - the Project line, the Engines bullet (Claude Code the only engine for now, Hermes Agent planned as an opt-in second);
  - the Commands block, the `providers/` row;
  - the isolation bullet (remove the opencode and worker-sandbox passages);
  - the rule-files bullet; the Env vars bullet;
  - the test count.
- README.md.
- `src/conclave/mcp/pilot_guide.md`: engines and model strings, §3 isolation, usage-limit keys, §11 pitfalls, and the live-environment footer.
- `pilot_brief.md` if needed.
- `TODO.md` and `docs/ENTERPRISE-READINESS.md`.
- Leave `docs/self-optimization/` alone: it is history.

F. Tests:
- **Delete** the opencode-only tests, and nothing else: `tests/unit/test_opencode_sandbox.py`, `tests/unit/test_opencode_provider.py`, `tests/unit/test_opencode_isolation.py`, `tests/integration/test_worker_sandbox.py`, and the opencode cases of `tests/unit/test_effort.py`, `tests/unit/test_engine_router.py` and `tests/integration/test_stopped_processes.py`. The test-integrity guard will flag these deletions; they are this task's purpose.
- **Rewrite** every other test that used opencode as an example engine or quota key to use Claude Code or the FakeProvider, keeping what it asserts.
- **Add tests for:**
  - migration 15 on stored configs holding each removed key and value: projects, the global preset, workflow versions and proposals, empty overrides, idempotence;
  - the 4xx for a model without `claude-code/`, on REST and MCP;
  - the built-in default model and the offered choices;
  - the `opencode-homes` clean-up (including a symlink pointing outside);
  - the unused-variable warning;
  - the engines and models endpoints;
  - the MCP live-environment footer.
- **Add a guard test** that no file under `src/conclave` (the SPA bundle included) or `frontend/src` mentions "opencode" (case-insensitive), except migration 15 and the start-up clean-up.

CONSTRAINTS:
- Never run the real `claude` CLI in tests.
- Keep `mypy --strict` and ruff clean.
- Rebuild the SPA.
- Run the full gate: `ruff check src tests && mypy && pytest -q`, then `cd frontend && npx tsc --noEmit && npm run build && npx vitest run`.
- Update the test count in AGENTS.md.

---

PILOT STEER (sent during the run, after the pilot inspected a copy of the live database):

`cli_agent` and `thinking` also exist on workflow nodes, and the Claude Code path never reads them. So remove them there too:
- the `WorkflowNode` fields (`config/graph.py`);
- the `cli_agent_override`/`thinking_override` parameters and their callers (`engine/runner.py`, `engine/orchestrator.py`);
- the matching arguments of the MCP `conclave_workflow_upsert_node` tool;
- any workflow-editor fields in the SPA.

Migration 15 must remove `cli_agent`, `thinking` and `pure` from every workflow node too, wherever a graph is stored:
- `projects.config_json` under `workflow.nodes[*]`;
- config presets;
- `workflow_versions.graph_after_json`/`graph_before_json`;
- `workflow_proposals.proposed_graph_json`/`base_graph_json`.

A node `model` of null is fine (it inherits) and stays as it is. On the live daemon every stored graph carries these two keys on its nodes, so after migration 15 every graph must load under the new `WorkflowNode` (`extra="forbid"`).
