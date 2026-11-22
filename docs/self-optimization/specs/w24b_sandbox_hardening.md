Harden W24's worker sandbox, and make every stop (a cancel or a timeout) end all processes of the stopped agent CLI or shell command. A security review of W24 and the pilot's live checks with the real opencode CLI 1.19.5 found the defects below; the pilot's hidden tests demonstrate each one on the current code.

CONTEXT. W24 runs an isolated opencode worker as `bwrap --dev-bind / / <mounts> --die-with-parent -- opencode run ...` (`providers/sandbox.py`: `bwrap_command`, `dispatch_mounts`, `sandbox_status`; `providers/opencode_cli.py`: `_launch`, `_sandboxed_launch`, `_worker_env`). Its docs promise that a worker uses only its own provider's config block and credential. The defects:

1. Conclave's copies of other providers' credentials are readable. Each provider's folders live in `$CONCLAVE_HOME/opencode-homes/<provider>/{config,data,state}`; its `data/auth.json` holds the operator's credential for that provider. `--dev-bind / /` shows all of `opencode-homes` to a worker's commands, so an `anthropic/...` worker can read `$CONCLAVE_HOME/opencode-homes/deepseek/data/auth.json`.
2. The host's processes are visible. The sandbox shares the host's PID namespace and /proc, so a worker's commands read every host process's command line (`/proc/<pid>/cmdline`). Where bubblewrap is installed setuid, it creates no user namespace, and they can also read `/proc/<pid>/environ` and enter `/proc/<pid>/root` of the operator's other processes, the daemon included. That exposes the daemon's environment and, through its root, the operator's real opencode folders that the mounts hide.
3. A stopped opencode dispatch leaves the command its bash tool runs alive. opencode starts each command in a session of its own, so `providers/claude_cli.py` `_kill_process_group(pid)` never reaches it. That helper sends SIGTERM to the CLI's process group, waits 0.3 s, then sends SIGKILL to the group; the providers, the MCP discovery and `effort.py` all share it. Found live with the real CLI, sandboxed and not: after a cancel, the tool's `sleep 397` kept running. A test suite or dev server started by an agent outlives its task, holds the worktree and burns CPU. Claude Code ends its own commands on SIGTERM (checked live), but a fake CLI that detaches a child leaks it the same way.
4. `run_shell` (`engine/gitio.py`; the gate, the setup and baseline commands, the SPA build) has the same gap, and one more. Its `_kill_process_group(proc, ...)` sends SIGTERM to the group and returns as soon as the shell leader exits, without sending SIGKILL, so a child that ignores SIGTERM keeps running. Children in a session of their own are never signalled: a test runner's server, or a helper the command daemonized before it exited.
5. The daemon's `OPENCODE_CONFIG_CONTENT` reaches a sandboxed worker. `_worker_env` merges the MCP-disable object into the daemon's value, so any permission rules, other providers or keys in it reach the worker. W24 already drops `OPENCODE_CONFIG` and `OPENCODE_CONFIG_DIR`, which carry the same kind of operator config.
6. The docs overstate the guarantee. They say a sandboxed worker never gets the operator's other credentials, but its commands run as the operator and can read any file the operator can: SSH keys, cloud logins, other repositories, and `$CONCLAVE_HOME/conclave.db` with its `secrets` table. Per-agent scoped access is planned as a separate task. This task makes the opencode statements true, and says plainly what the sandbox does not cover.

REQUIRED CHANGES.

A. The sandbox (`providers/sandbox.py`, `providers/opencode_cli.py`):
1. Hide `opencode-homes`. Every sandboxed dispatch, and the MCP discovery that runs in its sandbox, puts an empty tmpfs over `$CONCLAVE_HOME/opencode-homes`, as `opencode_homes()` resolves it, with symlinks resolved like every mount path. Mount it before the provider's own folders are bound over the operator's; bubblewrap resolves bind sources on the host, so those binds still work. The pilot checked this with bwrap 0.12.0. The worker then reaches its provider's folders only at the operator's opencode paths, and neither another provider's folders nor `.discovery`.
2. Give the sandbox its own PID namespace. `bwrap_command` adds `--unshare-pid --proc /proc`: the sandbox gets its own PID namespace and a fresh /proc, so its processes see only each other. When the sandbox's first process ends, the kernel ends every process in it, detached ones included. The operator-config discovery's sandbox gets the same options.
3. Probe what a dispatch uses. `sandbox_status()` probes with the same namespace options a dispatch uses: `<bwrap> --dev-bind / / --unshare-pid --proc /proc -- true`, which must exit 0 within 10 s. A host where these options fail has no sandbox:
   - under `auto`, the dispatch falls back with the existing warning and `log` event, whose reason quotes the probe and its stderr tail;
   - under `required`, it fails and names the cause.
4. Drop the daemon's config content. A sandboxed dispatch drops the daemon's `OPENCODE_CONFIG_CONTENT` together with the four variables W24 drops (`_OPERATOR_SETUP_ENV`).
   - The worker's `OPENCODE_CONFIG_CONTENT` is the MCP-disable object alone, and is unset when no MCP server was found.
   - A profile's `extra_env` still sets it, applied last as before.
   - The MCP discovery in the worker's sandbox also runs without the daemon's value, because it describes the worker's own config.
   - The operator-config discovery keeps the daemon's value, so a provider block defined there still reaches the worker's config block.
   - Dispatches without the sandbox keep W10's merge: `off`, `auto` without bubblewrap, and dispatches that are not isolated.

B. End a stopped process completely. This applies to both kill helpers: `providers/claude_cli.py` `_kill_process_group`, and `engine/gitio.py` `_kill_process_group`, which `run_shell` uses. Put the shared logic in one new module (for example `src/conclave/procs.py`) that both use:
1. Tag every process with a run token. Every process Conclave starts and may stop early gets the environment variable `CONCLAVE_RUN_TOKEN`, set to a fresh random value. Set it last: a profile's `extra_env` cannot override it. This covers:
   - an agent CLI run, including each retry and resume;
   - an MCP or operator-config discovery;
   - an effort probe;
   - a `run_shell` command.
2. Record before the first signal. Record the process's descendants, with each one's start time:
   - on Linux, every process whose parent chain in `/proc/<pid>/stat` leads to it, and its start time (field 22);
   - on other POSIX systems, the same from `ps -A -o pid=,ppid=`.
3. Send SIGTERM to its process group and to the recorded descendants.
4. After the grace period (unchanged: 0.3 s for the CLI helper, and `run_shell`'s existing wait of up to 2 s for the shell leader), send SIGKILL to all of the following:
   - its process group, always, also when the leader has already exited;
   - every recorded descendant that is still the same process (same start time; on other POSIX systems, still present);
   - any new descendants of those;
   - on Linux, every process of the same user whose `/proc/<pid>/environ` holds `CONCLAVE_RUN_TOKEN=<its token>`. This catches a command that daemonized itself and left the tree. Read environ only to find the token; never log or keep the rest.
5. Never signal any other process: not a concurrent command (another token), not the daemon, and not a process Conclave did not start.
6. Windows keeps `taskkill /F /T`.
7. Read the process table in a thread, so the event loop never blocks. Skip entries that cannot be read, silently.

C. Docs, in the same change. Update:
- AGENTS.md's isolation bullet;
- `src/conclave/mcp/pilot_guide.md`, §3 (`execution.worker_sandbox`) and the §11 pitfalls;
- the `worker_isolation` and `worker_sandbox` field descriptions in `config/models.py`;
- the MCP `worker_sandbox` property text;
- the Settings text (then rebuild the SPA).

State what the sandbox guarantees:
- opencode itself loads only its provider's block and credential, and never the operator's sessions, global config or instructions;
- the operator's opencode folders are never written;
- Conclave's copies of other providers' credentials and the host's other processes are hidden from the worker;
- every process of a stopped worker ends.

State what it does not cover:
- the worker's commands run as the operator, and can read any other file the operator can: SSH keys, cloud logins, other repositories, Conclave's database;
- keys in the daemon's environment reach the worker.

Say that per-agent scoped access is planned. In the pitfalls, add two items:
- a sandboxed worker's commands see only the sandbox's processes: `ps`, `kill` and `/proc` reach nothing of the host's;
- stopping a task, or a gate or setup command, ends every process it started, including servers it started in a session of their own or daemonized.

D. Tests. They must be deterministic, and must never run the real opencode or Claude Code:
- Unit tests:
  - the argv of `bwrap_command` and its mounts: the new flags, the tmpfs before the binds, resolved paths;
  - the probe's argv;
  - the environment: the daemon's `OPENCODE_CONFIG_CONTENT` is dropped only when sandboxed, and `extra_env` still wins;
  - the process walk, on a stubbed process table: descendants are found; a recorded pid whose start time changed is not signalled; a process with another token, or none, is not signalled.
- Integration tests use a fake opencode, a fake claude, and `run_shell` commands. Each starts:
  - a child in a session of its own, while its parent stays alive;
  - a daemonized child, whose parent has exited;
  - a child that ignores SIGTERM.

  After a cancel and after a timeout, none of these children survives. Run them sandboxed (skipped without bubblewrap) and without the sandbox. A concurrent command's processes, and a process Conclave did not start, must survive.
- Sandbox tests:
  - another provider's copy is unreadable by the worker's commands;
  - the daemon's pid is not visible to them;
  - a fake bwrap that fails on `--unshare-pid` makes the sandbox unavailable.
- Update W24's and W10's tests where they assert the exact argv or environment; never delete a test.

CONSTRAINTS:
- Never run the real `opencode run` or Claude Code.
- Keep the sandbox code paths guarded for Linux.
- Keep `mypy --strict` and ruff clean.
- Rebuild the SPA when the Settings text changes.
- Run the full gate: `ruff check src tests && mypy && pytest -q`, then `cd frontend && npx tsc --noEmit && npm run build && npx vitest run`.
- Update the test count in AGENTS.md.
