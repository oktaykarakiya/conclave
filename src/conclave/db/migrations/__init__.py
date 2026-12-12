"""Ordered schema migrations, applied on daemon startup.

Each migration bumps the version and is recorded in ``schema_version``. Migrations
are append-only — never edit a shipped migration; add a new one.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ...config import GLOBAL_DEFAULTS_PRESET, apply_project_overrides
from ...util import now_iso

logger = logging.getLogger("conclave.db.migrations")


@dataclass(frozen=True)
class Migration:
    """One step: SQL statements, a Python data step (``run``), or both — SQL runs first.

    ``run`` receives the connection of the migration's open transaction and must use only
    it: the write lock is held, so a :class:`Database` helper or repository call would
    deadlock. A migration with ``run`` must also insert its version into
    ``pending_data_migrations`` in its SQL; the runner clears it after ``run``, so a step a
    runner without data steps skipped still runs on the next start.
    """

    version: int
    name: str
    sql: str = ""
    run: Callable[[Any], Awaitable[None]] | None = None


_SQL_001 = """
CREATE TABLE projects (
  id              TEXT PRIMARY KEY,
  name            TEXT NOT NULL,
  path            TEXT NOT NULL,
  default_branch  TEXT NOT NULL,
  mode            TEXT NOT NULL DEFAULT 'task_queue',
  config_json     TEXT NOT NULL DEFAULT '{}',
  created_at      TEXT NOT NULL
);

CREATE TABLE secrets (
  id          TEXT PRIMARY KEY,
  name        TEXT NOT NULL UNIQUE,
  value       TEXT NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE TABLE engine_profiles (
  id              TEXT PRIMARY KEY,
  project_id      TEXT,
  name            TEXT NOT NULL,
  arg_mode        TEXT NOT NULL DEFAULT 'inherit',
  base_url        TEXT,
  model           TEXT,
  subagent_model  TEXT,
  effort          TEXT,
  auth_secret_id  TEXT,
  extra_env_json  TEXT NOT NULL DEFAULT '{}',
  created_at      TEXT NOT NULL,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE,
  FOREIGN KEY(auth_secret_id) REFERENCES secrets(id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX idx_engine_profiles_scope_name
  ON engine_profiles(IFNULL(project_id, ''), name);

CREATE TABLE agents (
  id          TEXT PRIMARY KEY,
  project_id  TEXT,
  name        TEXT NOT NULL,
  role        TEXT NOT NULL,
  persona_md  TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX idx_agents_scope_name ON agents(IFNULL(project_id, ''), name);

CREATE TABLE tasks (
  id              TEXT PRIMARY KEY,
  project_id      TEXT NOT NULL,
  title           TEXT NOT NULL DEFAULT '',
  request         TEXT NOT NULL,
  level           INTEGER,
  state           TEXT NOT NULL DEFAULT 'inbox',
  use_planner     INTEGER,
  plan_json       TEXT,
  branch          TEXT,
  result_summary  TEXT,
  origin          TEXT NOT NULL DEFAULT 'operator',
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX idx_tasks_project_state ON tasks(project_id, state);

CREATE TABLE attempts (
  id          TEXT PRIMARY KEY,
  task_id     TEXT NOT NULL,
  n           INTEGER NOT NULL,
  diff_stat   TEXT,
  started_at  TEXT NOT NULL,
  ended_at    TEXT,
  FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE verdicts (
  id              TEXT PRIMARY KEY,
  task_id         TEXT NOT NULL,
  attempt         INTEGER NOT NULL,
  agent           TEXT NOT NULL,
  verdict         TEXT NOT NULL,
  reason          TEXT NOT NULL DEFAULT '',
  source          TEXT NOT NULL DEFAULT 'none',
  grounded_count  INTEGER NOT NULL DEFAULT 0,
  evidence_json   TEXT NOT NULL DEFAULT '[]',
  created_at      TEXT NOT NULL,
  FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id    TEXT,
  task_id       TEXT,
  agent         TEXT,
  type          TEXT NOT NULL,
  payload_json  TEXT NOT NULL DEFAULT '{}',
  ts            TEXT NOT NULL
);
CREATE INDEX idx_events_task ON events(task_id, id);
CREATE INDEX idx_events_project ON events(project_id, id);

CREATE TABLE usage (
  id              TEXT PRIMARY KEY,
  project_id      TEXT,
  task_id         TEXT,
  agent           TEXT NOT NULL,
  model_reported  TEXT,
  cost_usd        REAL,
  num_turns       INTEGER,
  ts              TEXT NOT NULL
);
CREATE INDEX idx_usage_project ON usage(project_id);

CREATE TABLE baselines (
  project_id  TEXT NOT NULL,
  sha         TEXT NOT NULL,
  output      TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  PRIMARY KEY(project_id, sha)
);

CREATE TABLE quarantine (
  id          TEXT PRIMARY KEY,
  project_id  TEXT NOT NULL,
  pattern     TEXT NOT NULL,
  reason      TEXT NOT NULL,
  until       TEXT NOT NULL,
  created_by  TEXT NOT NULL DEFAULT 'operator',
  created_at  TEXT NOT NULL,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX idx_quarantine_project ON quarantine(project_id);

CREATE TABLE repo_knowledge (
  id                    TEXT PRIMARY KEY,
  project_id            TEXT NOT NULL,
  version               INTEGER NOT NULL,
  sha                   TEXT,
  manifest_fingerprint  TEXT,
  knowledge_json        TEXT NOT NULL,
  created_at            TEXT NOT NULL,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX idx_repo_knowledge_project ON repo_knowledge(project_id, version);

CREATE TABLE bug_candidates (
  id                TEXT PRIMARY KEY,
  project_id        TEXT NOT NULL,
  fingerprint       TEXT NOT NULL,
  file              TEXT,
  symbol            TEXT,
  claim             TEXT NOT NULL,
  severity          TEXT,
  status            TEXT NOT NULL DEFAULT 'candidate',
  reproduced        INTEGER NOT NULL DEFAULT 0,
  task_id           TEXT,
  notes             TEXT,
  discovered_at     TEXT NOT NULL,
  last_examined_at  TEXT NOT NULL,
  fixed_at          TEXT,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX idx_bug_fingerprint ON bug_candidates(project_id, fingerprint);

CREATE TABLE coverage (
  id                TEXT PRIMARY KEY,
  project_id        TEXT NOT NULL,
  region            TEXT NOT NULL,
  last_examined_at  TEXT,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX idx_coverage_region ON coverage(project_id, region);
"""

_SQL_002 = """
ALTER TABLE repo_knowledge ADD COLUMN ai_enriched INTEGER NOT NULL DEFAULT 0;
"""

_SQL_003 = """
CREATE TABLE planning_sessions (
  id              TEXT PRIMARY KEY,
  project_id      TEXT NOT NULL,
  title           TEXT NOT NULL DEFAULT '',
  prompt          TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'active',
  turn_number     INTEGER NOT NULL DEFAULT 0,
  max_rounds      INTEGER NOT NULL DEFAULT 5,
  created_at      TEXT NOT NULL,
  completed_at    TEXT,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX idx_planning_sessions_project ON planning_sessions(project_id, created_at DESC);

CREATE TABLE planning_messages (
  id              TEXT PRIMARY KEY,
  session_id      TEXT NOT NULL,
  agent           TEXT NOT NULL,
  role            TEXT NOT NULL DEFAULT 'agent',
  content         TEXT NOT NULL,
  turn_number     INTEGER NOT NULL DEFAULT 0,
  parent_id       TEXT,
  metadata_json   TEXT NOT NULL DEFAULT '{}',
  created_at      TEXT NOT NULL,
  FOREIGN KEY(session_id) REFERENCES planning_sessions(id) ON DELETE CASCADE
);
CREATE INDEX idx_planning_messages_session ON planning_messages(session_id, turn_number, id);

CREATE TABLE planning_task_nodes (
  id              TEXT PRIMARY KEY,
  session_id      TEXT NOT NULL,
  parent_id       TEXT,
  title           TEXT NOT NULL,
  description     TEXT NOT NULL DEFAULT '',
  status          TEXT NOT NULL DEFAULT 'proposed',
  level           INTEGER NOT NULL DEFAULT 0,
  sort_order      INTEGER NOT NULL DEFAULT 0,
  task_id         TEXT,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  FOREIGN KEY(session_id) REFERENCES planning_sessions(id) ON DELETE CASCADE,
  FOREIGN KEY(parent_id) REFERENCES planning_task_nodes(id) ON DELETE SET NULL
);
CREATE INDEX idx_planning_tasks_session ON planning_task_nodes(session_id, parent_id);

ALTER TABLE events ADD COLUMN planning_session_id TEXT;
CREATE INDEX idx_events_planning_session ON events(planning_session_id, id);
"""

_SQL_004 = """
ALTER TABLE tasks ADD COLUMN parent_task_id TEXT;
CREATE INDEX idx_tasks_parent ON tasks(parent_task_id);
"""

_SQL_005 = """
ALTER TABLE usage ADD COLUMN input_tokens INTEGER;
ALTER TABLE usage ADD COLUMN output_tokens INTEGER;
ALTER TABLE usage ADD COLUMN cache_read_tokens INTEGER;
ALTER TABLE usage ADD COLUMN cache_creation_tokens INTEGER;
"""

_SQL_006 = """
CREATE INDEX idx_tasks_project_created ON tasks(project_id, created_at DESC);
CREATE INDEX idx_usage_task ON usage(task_id);
"""

_SQL_007 = """
ALTER TABLE planning_sessions ADD COLUMN stabilization_reason TEXT;
"""

# Migration 8 — promote the Phase-2 Bug-Fixer ledger from scaffold to its real shape.
# bug_candidates and coverage are seeded empty by migration 1 and still have no writers
# (verified), so there is no data to preserve: we DROP and recreate bug_candidates instead
# of performing the 12-step ALTER rebuild SQLite would otherwise demand. The runner wraps
# every migration in one BEGIN/COMMIT, so the DROP + CREATE + index land atomically — a
# failure rolls the whole thing back and leaves the old scaffold intact.
#
# The old two-field status model (status DEFAULT 'candidate' + a separate `reproduced`
# boolean) collapses into a single permissive `status` TEXT column over the 7-state machine
# the controller drives (validation lives in the Pydantic/enum layer, like tasks.state):
#   discovered → reproduced → fixing → fixed
#                          ↘ dismissed_false_positive | declined_needs_human | deferred
# The new columns carry the reproduction artifact (region, repro_test_path/body/hash), the
# fix-retry count (attempts), the human-handoff reason (decline_reason), and the serialized
# consensus payload (consensus_json). coverage gains priority + examined_count so the region
# scheduler can rank and age-out what it has already swept.
_SQL_008 = """
DROP TABLE bug_candidates;

CREATE TABLE bug_candidates (
  id                TEXT PRIMARY KEY,
  project_id        TEXT NOT NULL,
  fingerprint       TEXT NOT NULL,
  file              TEXT,
  symbol            TEXT,
  region            TEXT,
  claim             TEXT NOT NULL,
  severity          TEXT,
  status            TEXT NOT NULL DEFAULT 'discovered',
  repro_test_path   TEXT,
  repro_test_body   TEXT,
  repro_test_hash   TEXT,
  attempts          INTEGER NOT NULL DEFAULT 0,
  decline_reason    TEXT,
  consensus_json    TEXT NOT NULL DEFAULT '{}',
  task_id           TEXT,
  notes             TEXT,
  discovered_at     TEXT NOT NULL,
  last_examined_at  TEXT NOT NULL,
  fixed_at          TEXT,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX idx_bug_fingerprint ON bug_candidates(project_id, fingerprint);

ALTER TABLE coverage ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
ALTER TABLE coverage ADD COLUMN examined_count INTEGER NOT NULL DEFAULT 0;
"""

_SQL_009 = """
CREATE TABLE task_checkpoints (
  task_id       TEXT NOT NULL,
  node_id       TEXT NOT NULL,
  attempt       INTEGER NOT NULL DEFAULT 1,
  status        TEXT NOT NULL DEFAULT 'completed',
  git_tree_sha  TEXT,
  artifact_json TEXT NOT NULL DEFAULT '{}',
  updated_at    TEXT NOT NULL,
  PRIMARY KEY(task_id, node_id, attempt),
  FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE
);
CREATE INDEX idx_task_checkpoints_task ON task_checkpoints(task_id, attempt);

CREATE TABLE idempotency_keys (
  key           TEXT PRIMARY KEY,
  method        TEXT NOT NULL,
  path          TEXT NOT NULL,
  status_code   INTEGER NOT NULL,
  response_json TEXT NOT NULL DEFAULT '{}',
  created_at    TEXT NOT NULL
);
CREATE INDEX idx_idempotency_created ON idempotency_keys(created_at);
"""

_SQL_010 = """
CREATE TABLE store_items (
  id           TEXT PRIMARY KEY,
  kind         TEXT NOT NULL,
  name         TEXT NOT NULL,
  description  TEXT NOT NULL DEFAULT '',
  tags_json    TEXT NOT NULL DEFAULT '[]',
  payload_json TEXT NOT NULL DEFAULT '{}',
  built_in     INTEGER NOT NULL DEFAULT 0,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_store_items_kind_name ON store_items(kind, name);

ALTER TABLE tasks ADD COLUMN swarm_id TEXT;
CREATE INDEX idx_tasks_swarm ON tasks(project_id, swarm_id);
"""

_SQL_011 = """
CREATE TABLE interaction_logs (
  session_id         TEXT PRIMARY KEY,
  title              TEXT NOT NULL DEFAULT '',
  directory          TEXT NOT NULL DEFAULT '',
  path               TEXT NOT NULL DEFAULT '',
  slug               TEXT NOT NULL DEFAULT '',
  model              TEXT NOT NULL DEFAULT '',
  agent              TEXT NOT NULL DEFAULT '',
  cost               REAL NOT NULL DEFAULT 0.0,
  tokens_input       INTEGER NOT NULL DEFAULT 0,
  tokens_output      INTEGER NOT NULL DEFAULT 0,
  tokens_reasoning   INTEGER NOT NULL DEFAULT 0,
  tokens_cache_read  INTEGER NOT NULL DEFAULT 0,
  tokens_cache_write INTEGER NOT NULL DEFAULT 0,
  time_created       INTEGER NOT NULL DEFAULT 0,
  time_updated       INTEGER NOT NULL DEFAULT 0,
  created_at_str     TEXT NOT NULL DEFAULT '',
  updated_at_str     TEXT NOT NULL DEFAULT '',
  duration           REAL NOT NULL DEFAULT 0.0,
  tool_calls_count   INTEGER NOT NULL DEFAULT 0,
  message_count      INTEGER NOT NULL DEFAULT 0,
  user_prompt        TEXT NOT NULL DEFAULT '',
  tool_breakdown     TEXT NOT NULL DEFAULT '{}',
  messages           TEXT NOT NULL DEFAULT '[]',
  project_id         TEXT,
  task_id            TEXT,
  node_id            TEXT,
  source             TEXT NOT NULL DEFAULT 'conclave'
);
CREATE INDEX idx_interaction_logs_time ON interaction_logs(time_updated DESC);
CREATE INDEX idx_interaction_logs_project ON interaction_logs(project_id, time_updated DESC);
CREATE INDEX idx_interaction_logs_agent ON interaction_logs(agent, time_updated DESC);
"""

_SQL_012 = """
ALTER TABLE tasks ADD COLUMN source_branch TEXT;
"""

_SQL_013 = """
CREATE TABLE IF NOT EXISTS pending_data_migrations (
  version  INTEGER PRIMARY KEY
);
INSERT OR IGNORE INTO pending_data_migrations(version) VALUES (13);
"""

# Migration 14 — workflow history and evolver proposals. Every change to a project's workflow
# records a version (the graph after and before it), so any change can be reverted; the
# evolver's suggestions wait in workflow_proposals until a person approves or rejects them.
# Graphs are sort_keys JSON; a NULL graph is the pipeline derived from the agents policy.
_SQL_014 = """
CREATE TABLE workflow_versions (
  id                 TEXT PRIMARY KEY,
  project_id         TEXT NOT NULL,
  created_at         TEXT NOT NULL,
  source             TEXT NOT NULL,
  reason             TEXT NOT NULL DEFAULT '',
  graph_after_json   TEXT,
  graph_before_json  TEXT,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX idx_workflow_versions_project ON workflow_versions(project_id, created_at);

CREATE TABLE workflow_proposals (
  id                   TEXT PRIMARY KEY,
  project_id           TEXT NOT NULL,
  created_at           TEXT NOT NULL,
  state                TEXT NOT NULL DEFAULT 'pending',
  reason_json          TEXT NOT NULL DEFAULT '{}',
  proposed_graph_json  TEXT NOT NULL,
  base_graph_json      TEXT NOT NULL,
  decided_at           TEXT,
  decision_reason      TEXT,
  version_id           TEXT,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX idx_workflow_proposals_project ON workflow_proposals(project_id, state, created_at);
"""

# Migration 15 — Claude Code is the only engine: a data step cleans every stored config of the
# settings only the removed engine read (see _claude_code_only_configs).
_SQL_015 = """
INSERT OR IGNORE INTO pending_data_migrations(version) VALUES (15);
"""


def _json_object(raw: Any) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


async def _normalise_project_config_deltas(conn: Any) -> None:
    """v13: rewrite each project's stored config to its minimal delta (built-in + global).

    Before layering, attach copied ``global-defaults`` into the project and a Settings save
    froze the whole resolved document into it, so later global and built-in changes never
    reached it. The delta is taken against what the project inherits, its ``default_branch``
    included, so it keeps the layered effective config exactly (the step is idempotent) and a
    stored ``execution.target_branch`` naming another branch, so tasks keep merging into the
    same branch. A stored config that is corrupt or does not validate is left as it is.
    """
    cur = await conn.execute(
        "SELECT payload_json FROM store_items WHERE kind = 'config_preset' AND name = ?",
        (GLOBAL_DEFAULTS_PRESET,),
    )
    row = await cur.fetchone()
    global_overrides = (_json_object(row["payload_json"]) if row is not None else None) or {}
    cur = await conn.execute("SELECT id, default_branch, config_json FROM projects")
    projects = list(await cur.fetchall())
    rewritten = 0
    for proj in projects:
        stored = _json_object(proj["config_json"])
        if stored is None:
            logger.warning("project %s: stored config is not a JSON object; left as is", proj["id"])
            continue
        try:
            _, delta = apply_project_overrides(
                global_overrides, stored, default_branch=proj["default_branch"]
            )
        except ValueError as exc:
            logger.warning("project %s: stored config is invalid; left as is: %s", proj["id"], exc)
            continue
        if delta != stored:
            await conn.execute(
                "UPDATE projects SET config_json = ? WHERE id = ?", (json.dumps(delta), proj["id"])
            )
            rewritten += 1
    logger.info(
        "normalised project configs to minimal deltas: %d of %d rewritten",
        rewritten,
        len(projects),
    )


# The model prefix of the one engine left; a stored model without it names no engine (v15).
_V15_MODEL_PREFIX = "claude-code/"
# Agent settings, and workflow node fields, that only the removed engine read (v15).
_V15_AGENT_KEYS = ("cli_agent", "thinking", "pure")
# The built-in config preset that named a model of the removed engine (v15).
_V15_PRESET = "gemini-flash-lite-swarm"


def _v15_foreign_model(value: Any) -> bool:
    """A stored model value that names no engine: neither None nor ``claude-code/<model>``."""
    return value is not None and not (
        isinstance(value, str) and value.startswith(_V15_MODEL_PREFIX)
    )


def _v15_model_entry(path: str, value: Any) -> str:
    """How a removed model is reported: its path, and its value when it is a string."""
    return f"{path} ({value!r})" if isinstance(value, str) else path


def _v15_clean_section(
    parent: dict[str, Any],
    key: str,
    path: str,
    removed: list[str],
    clean: Callable[[dict[str, Any], str, list[str]], None],
) -> None:
    """Apply *clean* to the dict ``parent[key]`` (at *path*), then drop it when that left it
    empty: an override or delta emptied by this step inherits whole."""
    section = parent.get(key)
    if not isinstance(section, dict) or not section:
        return
    before = len(removed)
    clean(section, path, removed)
    if not section and len(removed) > before:
        del parent[key]
        removed.append(f"{path} (left empty)")


def _v15_clean_agent(settings: dict[str, Any], path: str, removed: list[str]) -> None:
    """One agent's stored settings: the retired keys, and a model that names no engine."""
    for key in _V15_AGENT_KEYS:
        if key in settings:
            del settings[key]
            removed.append(f"{path}.{key}")
    if "model" in settings and _v15_foreign_model(settings["model"]):
        removed.append(_v15_model_entry(f"{path}.model", settings.pop("model")))


def _v15_clean_overrides(overrides: dict[str, Any], path: str, removed: list[str]) -> None:
    for agent in list(overrides):
        _v15_clean_section(overrides, agent, f"{path}.{agent}", removed, _v15_clean_agent)


def _v15_clean_execution(execution: dict[str, Any], path: str, removed: list[str]) -> None:
    if "worker_sandbox" in execution:
        del execution["worker_sandbox"]
        removed.append(f"{path}.worker_sandbox")


def _v15_clean_ui(ui: dict[str, Any], path: str, removed: list[str]) -> None:
    """``ui.model_choices`` keeps the entries that name the engine; emptied, it inherits."""
    choices = ui.get("model_choices")
    if not isinstance(choices, list):
        return
    kept = [c for c in choices if isinstance(c, str) and c.strip().startswith(_V15_MODEL_PREFIX)]
    if len(kept) == len(choices):
        return
    removed.extend(
        _v15_model_entry(f"{path}.model_choices[]", c) for c in choices if c not in kept
    )
    if kept:
        ui["model_choices"] = kept
    else:
        del ui["model_choices"]
        removed.append(f"{path}.model_choices (left empty)")


def _v15_clean_graph(graph: Any, path: str, removed: list[str]) -> None:
    """A stored workflow graph's nodes: the retired keys, and a model that names no engine,
    which becomes ``None`` (the node inherits). *path* prefixes what is reported."""
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    if not isinstance(nodes, list):
        return
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        where = f"{path}nodes[{node.get('id', index)}]"
        for key in _V15_AGENT_KEYS:
            if key in node:
                del node[key]
                removed.append(f"{where}.{key}")
        if _v15_foreign_model(node.get("model")):
            removed.append(_v15_model_entry(f"{where}.model", node["model"]))
            node["model"] = None


def _v15_clean_config(layer: dict[str, Any], removed: list[str]) -> None:
    """One stored config layer (a project's delta or a config preset), in place."""
    _v15_clean_section(layer, "agent_defaults", "agent_defaults", removed, _v15_clean_agent)
    _v15_clean_section(layer, "agent_overrides", "agent_overrides", removed, _v15_clean_overrides)
    _v15_clean_section(layer, "execution", "execution", removed, _v15_clean_execution)
    _v15_clean_section(layer, "ui", "ui", removed, _v15_clean_ui)
    _v15_clean_graph(layer.get("workflow"), "workflow.", removed)


async def _claude_code_only_configs(conn: Any) -> None:
    """v15: Claude Code is the only engine, so clean every stored config of what only the removed
    opencode engine read, so that each row loads under the new models (``extra="forbid"``).

    Rows: each project's ``config_json``; every ``config_preset`` store item, ``global-defaults``
    included; and every stored workflow graph (``workflow`` store items, both graphs of each
    workflow version and proposal, and the ``workflow`` of a project or preset). Removed: a model
    that does not start with ``claude-code/`` (``agent_defaults.model``,
    ``agent_overrides.<agent>.model`` and a ``ui.model_choices`` entry, which then inherit; a
    workflow node's ``model``, which becomes ``None``), ``cli_agent``, ``thinking`` and ``pure``
    from agent settings and nodes, ``execution.worker_sandbox``, and an override or section this
    leaves empty. The ``gemini-flash-lite-swarm`` preset is deleted. History (events, usage,
    interaction logs, verdicts) is not touched. Idempotent: a second run finds nothing to change.
    Each changed row is logged with the keys removed, naming no value but model strings.
    """
    changed = 0

    def report(what: str, removed: list[str]) -> None:
        nonlocal changed
        changed += 1
        logger.info("%s: removed %s", what, ", ".join(removed))

    cur = await conn.execute("SELECT id, config_json FROM projects")
    for row in list(await cur.fetchall()):
        layer = _json_object(row["config_json"])
        removed: list[str] = []
        if layer is not None:
            _v15_clean_config(layer, removed)
        if removed:
            await conn.execute(
                "UPDATE projects SET config_json = ? WHERE id = ?", (json.dumps(layer), row["id"])
            )
            report(f"project {row['id']}", removed)

    cur = await conn.execute(
        "SELECT id, kind, name, payload_json FROM store_items "
        "WHERE kind IN ('config_preset', 'workflow')"
    )
    for row in list(await cur.fetchall()):
        if row["kind"] == "config_preset" and row["name"] == _V15_PRESET:
            await conn.execute("DELETE FROM store_items WHERE id = ?", (row["id"],))
            changed += 1
            logger.info("deleted config preset %s", _V15_PRESET)
            continue
        payload = _json_object(row["payload_json"])
        removed = []
        if payload is not None and row["kind"] == "config_preset":
            _v15_clean_config(payload, removed)
        elif payload is not None:
            _v15_clean_graph(payload, "", removed)
        if removed:
            await conn.execute(
                "UPDATE store_items SET payload_json = ? WHERE id = ?",
                (json.dumps(payload), row["id"]),
            )
            kind = "config preset" if row["kind"] == "config_preset" else "store workflow"
            report(f"{kind} {row['name']}", removed)

    for table, columns in (
        ("workflow_versions", ("graph_after_json", "graph_before_json")),
        ("workflow_proposals", ("proposed_graph_json", "base_graph_json")),
    ):
        cur = await conn.execute(f"SELECT id, project_id, {', '.join(columns)} FROM {table}")
        for row in list(await cur.fetchall()):
            removed = []
            updates: dict[str, str] = {}
            for column in columns:
                graph = _json_object(row[column])
                if graph is None:
                    continue
                before = len(removed)
                _v15_clean_graph(graph, f"{column.removesuffix('_json')}.", removed)
                if len(removed) > before:
                    updates[column] = json.dumps(graph, sort_keys=True)  # canonical, as stored
            if updates:
                sets = ", ".join(f"{column} = ?" for column in updates)
                await conn.execute(
                    f"UPDATE {table} SET {sets} WHERE id = ?", (*updates.values(), row["id"])
                )
                what = table.removesuffix("s").replace("_", " ")
                report(f"{what} {row['id']} of project {row['project_id']}", removed)

    logger.info("cleaned stored configs for the Claude Code engine: %d row(s) changed", changed)


# Migration 16 — the built-in config presets no longer turn auto-merge on: a data step removes
# execution.auto_merge from each one still as seeded (see _builtin_presets_without_auto_merge).
_SQL_016 = """
INSERT OR IGNORE INTO pending_data_migrations(version) VALUES (16);
"""

# The config presets the daemon seeds (bootstrap._BUILT_IN_CONFIG_PRESETS), as of v16.
_V16_PRESETS = ("default-balanced", "high-throughput-swarm", "strict-tdd-audit")
# A seeded description that named auto-merge, and what it reads without it.
_V16_DESCRIPTIONS = {
    "Balanced single-flight execution with auto-merge and full green-gate enforcement.": (
        "Balanced single-flight execution with full green-gate enforcement."
    ),
}


async def _builtin_presets_without_auto_merge(conn: Any) -> None:
    """v16: remove ``execution.auto_merge`` from each built-in config preset.

    The seeded presets set it to ``true``, so attaching with one (the attach dialog's default)
    merged every green task unreviewed. Seeding only inserts what is missing, so the rows an
    older daemon seeded are fixed here: each ``config_preset`` store item still flagged
    ``built_in`` and named like a seeded preset loses the key (and an ``execution`` section left
    empty), and a seeded description that named auto-merge is reworded. A preset an operator
    published under one of those names is no longer built-in and is left as it is, as are
    ``global-defaults`` and every project's stored settings: a project that stores
    ``auto_merge`` keeps it. Idempotent: a second run finds nothing to change.
    """
    marks = ", ".join("?" * len(_V16_PRESETS))
    cur = await conn.execute(
        "SELECT id, name, description, payload_json FROM store_items "
        f"WHERE kind = 'config_preset' AND built_in = 1 AND name IN ({marks})",
        _V16_PRESETS,
    )
    changed = 0
    for row in list(await cur.fetchall()):
        payload = _json_object(row["payload_json"])
        execution = payload.get("execution") if payload is not None else None
        removed = isinstance(execution, dict) and "auto_merge" in execution
        if payload is not None and isinstance(execution, dict) and removed:
            del execution["auto_merge"]
            if not execution:
                del payload["execution"]
        description = _V16_DESCRIPTIONS.get(row["description"], row["description"])
        if not removed and description == row["description"]:
            continue
        await conn.execute(
            "UPDATE store_items SET payload_json = ?, description = ?, updated_at = ? "
            "WHERE id = ?",
            (
                json.dumps(payload) if removed else row["payload_json"],
                description,
                now_iso(),
                row["id"],
            ),
        )
        changed += 1
        logger.info("built-in config preset %s: removed execution.auto_merge", row["name"])
    logger.info("built-in config presets without auto-merge: %d row(s) changed", changed)


# Migration 17 — the model provider registry (Settings → Model providers): the OpenAI-compatible
# endpoints opencode workers use, opencode/<name>/<model>. A provider's key is a row of secrets
# (named model-provider:<name>), which no endpoint returns.
_SQL_017 = """
CREATE TABLE model_providers (
  name         TEXT PRIMARY KEY,
  label        TEXT NOT NULL DEFAULT '',
  protocol     TEXT NOT NULL DEFAULT 'openai-chat',
  base_url     TEXT NOT NULL,
  models_json  TEXT NOT NULL DEFAULT '[]',
  secret_id    TEXT REFERENCES secrets(id) ON DELETE SET NULL,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
"""

# Migration 18 — Claude Code workers run in the worker sandbox (execution.sandbox_claude_code,
# built-in on): a data step keeps every project attached before it on the host, as it ran, until
# the operator switches it on (see _claude_code_on_the_host).
_SQL_018 = """
INSERT OR IGNORE INTO pending_data_migrations(version) VALUES (18);
"""


# Migration 19 — the registries agents are granted from (Settings → Credentials, MCP servers): a
# credential's value is a `secrets` row (`credential:<name>`), never part of its own.
# Knowledge items of a project: what its agents know (all of them, or those named), proposed
# items waiting for a person, and existing projects keeping their repository untouched.
_SQL_022 = """
CREATE TABLE knowledge_items (
    project_id  TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    title       TEXT NOT NULL,
    body        TEXT NOT NULL,
    agents_json TEXT NOT NULL DEFAULT '["*"]',
    status      TEXT NOT NULL DEFAULT 'active',
    source      TEXT NOT NULL DEFAULT 'operator',
    task_id     TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (project_id, name)
);
ALTER TABLE projects ADD COLUMN conclave_dir_hash TEXT;
INSERT OR IGNORE INTO pending_data_migrations(version) VALUES (22);
"""

# Named flows of a project beside its main workflow (config.workflow): the project's default
# flow (NULL: main) and the flow each task runs (NULL: its project's default).
_SQL_021 = """
CREATE TABLE project_flows (
    project_id  TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    graph_json  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (project_id, name)
);
ALTER TABLE projects ADD COLUMN default_flow TEXT;
ALTER TABLE tasks ADD COLUMN flow TEXT;
"""

# A provider's off-peak window (JSON: start, end as HH:MM UTC, factor), '' for none.
_SQL_020 = """
ALTER TABLE model_providers ADD COLUMN offpeak_json TEXT NOT NULL DEFAULT '';
"""

_SQL_019 = """
CREATE TABLE credentials (
  name         TEXT PRIMARY KEY,
  env_var      TEXT NOT NULL,
  description  TEXT NOT NULL DEFAULT '',
  secret_id    TEXT REFERENCES secrets(id) ON DELETE SET NULL,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
CREATE TABLE mcp_servers (
  name              TEXT PRIMARY KEY,
  description       TEXT NOT NULL DEFAULT '',
  kind              TEXT NOT NULL,
  command_json      TEXT NOT NULL DEFAULT '[]',
  url               TEXT NOT NULL DEFAULT '',
  environment_json  TEXT NOT NULL DEFAULT '{}',
  headers_json      TEXT NOT NULL DEFAULT '{}',
  credentials_json  TEXT NOT NULL DEFAULT '[]',
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);
"""


async def _claude_code_on_the_host(conn: Any) -> None:
    """v18: store ``execution.sandbox_claude_code: false`` in the config of every project that
    has none, so an upgrade moves no project's Claude Code workers, or its setup and test
    commands, into the sandbox: those may need tools and services of the host that the sandbox
    hides. Projects attached later inherit the built-in (on). A stored config that is not a JSON
    object is left as it is."""
    cur = await conn.execute("SELECT id, config_json FROM projects")
    changed = 0
    for proj in list(await cur.fetchall()):
        stored = _json_object(proj["config_json"])
        if stored is None:
            logger.warning("project %s: stored config is not a JSON object; left as is", proj["id"])
            continue
        execution = stored.get("execution")
        if execution is None:
            execution = stored["execution"] = {}
        if not isinstance(execution, dict):
            logger.warning("project %s: stored execution is not an object; left as is", proj["id"])
            continue
        if "sandbox_claude_code" in execution:
            continue
        execution["sandbox_claude_code"] = False
        await conn.execute(
            "UPDATE projects SET config_json = ? WHERE id = ?", (json.dumps(stored), proj["id"])
        )
        changed += 1
    logger.info("projects keeping Claude Code workers on the host: %d", changed)


async def _conclave_dir_off_for_existing(conn: Any) -> None:
    """v22: store ``execution.sync_conclave_dir: false`` for every project that sets none, so
    an upgrade commits nothing to any repository's target branch until its operator turns the
    .conclave/ folder on. Projects attached later inherit the built-in (on)."""
    cur = await conn.execute("SELECT id, config_json FROM projects")
    for proj in list(await cur.fetchall()):
        stored = _json_object(proj["config_json"])
        if stored is None:
            continue
        execution = stored.setdefault("execution", {})
        if not isinstance(execution, dict) or "sync_conclave_dir" in execution:
            continue
        execution["sync_conclave_dir"] = False
        await conn.execute(
            "UPDATE projects SET config_json = ? WHERE id = ?", (json.dumps(stored), proj["id"])
        )


# Migration 23 — the flow review: a flow's last step proposes changes per flow (named flows
# too), and every run is recorded; the rule-based evolver and its setting are gone (a data step
# removes experimental.workflow_evolution from every stored config, see _without_evolver).
_SQL_023 = """
ALTER TABLE workflow_proposals ADD COLUMN flow TEXT NOT NULL DEFAULT 'main';
CREATE INDEX idx_workflow_proposals_flow ON workflow_proposals(project_id, flow, state);

CREATE TABLE flow_reviews (
  id           TEXT PRIMARY KEY,
  project_id   TEXT NOT NULL,
  flow         TEXT NOT NULL,
  task_id      TEXT,
  created_at   TEXT NOT NULL,
  outcome      TEXT NOT NULL,
  summary      TEXT NOT NULL DEFAULT '',
  detail_json  TEXT NOT NULL DEFAULT '{}',
  proposal_id  TEXT,
  FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX idx_flow_reviews_project ON flow_reviews(project_id, flow, created_at);

INSERT OR IGNORE INTO pending_data_migrations(version) VALUES (23);
"""


# Reasoning tokens an engine reports apart from its output (opencode does; Claude Code counts
# them in its output tokens): kept per dispatch so a task's usage holds what was billed.
_SQL_024 = """
ALTER TABLE usage ADD COLUMN reasoning_tokens INTEGER;
"""


# The task a task runs after (an approved planning session's tasks run one after another, in plan
# order): it is claimed only once that task is done, and blocked when that one fails.
_SQL_025 = """
ALTER TABLE tasks ADD COLUMN after_task_id TEXT;
CREATE INDEX idx_tasks_after ON tasks(after_task_id);
"""


def _v23_without_evolution(layer: dict[str, Any]) -> bool:
    """Remove ``experimental.workflow_evolution`` from one stored config layer, and the
    ``experimental`` section when that leaves it empty; whether anything changed."""
    experimental = layer.get("experimental")
    if not isinstance(experimental, dict) or "workflow_evolution" not in experimental:
        return False
    del experimental["workflow_evolution"]
    if not experimental:
        del layer["experimental"]
    return True


async def _without_evolver(conn: Any) -> None:
    """v23: the rule-based workflow evolver is gone, so its setting
    (``experimental.workflow_evolution``) is removed from each project's stored config and from
    every config preset, for them to load under ``extra="forbid"``. Idempotent."""
    cur = await conn.execute("SELECT id, config_json FROM projects")
    for row in list(await cur.fetchall()):
        layer = _json_object(row["config_json"])
        if layer is not None and _v23_without_evolution(layer):
            await conn.execute(
                "UPDATE projects SET config_json = ? WHERE id = ?", (json.dumps(layer), row["id"])
            )
    cur = await conn.execute(
        "SELECT id, payload_json FROM store_items WHERE kind = 'config_preset'"
    )
    for row in list(await cur.fetchall()):
        payload = _json_object(row["payload_json"])
        if payload is not None and _v23_without_evolution(payload):
            await conn.execute(
                "UPDATE store_items SET payload_json = ? WHERE id = ?",
                (json.dumps(payload), row["id"]),
            )


MIGRATIONS: list[Migration] = [
    Migration(version=1, name="initial_schema", sql=_SQL_001),
    Migration(version=2, name="add_ai_enriched_to_repo_knowledge", sql=_SQL_002),
    Migration(version=3, name="add_planning_sessions", sql=_SQL_003),
    Migration(version=4, name="add_parent_task_id_to_tasks", sql=_SQL_004),
    Migration(version=5, name="add_tokens_to_usage", sql=_SQL_005),
    Migration(version=6, name="add_task_usage_indexes", sql=_SQL_006),
    Migration(version=7, name="add_stabilization_reason_to_planning_sessions", sql=_SQL_007),
    Migration(version=8, name="bug_candidate_ledger_7_state_machine", sql=_SQL_008),
    Migration(version=9, name="workflow_checkpoints_and_idempotency", sql=_SQL_009),
    Migration(version=10, name="store_and_swarms", sql=_SQL_010),
    Migration(version=11, name="interaction_logs_ledger", sql=_SQL_011),
    Migration(version=12, name="add_source_branch_to_tasks", sql=_SQL_012),
    Migration(
        version=13,
        name="normalise_project_config_deltas",
        sql=_SQL_013,
        run=_normalise_project_config_deltas,
    ),
    Migration(version=14, name="workflow_versions_and_proposals", sql=_SQL_014),
    Migration(
        version=15,
        name="claude_code_only_configs",
        sql=_SQL_015,
        run=_claude_code_only_configs,
    ),
    Migration(
        version=16,
        name="builtin_presets_without_auto_merge",
        sql=_SQL_016,
        run=_builtin_presets_without_auto_merge,
    ),
    Migration(version=17, name="model_provider_registry", sql=_SQL_017),
    Migration(
        version=18,
        name="claude_code_on_the_host_for_existing_projects",
        sql=_SQL_018,
        run=_claude_code_on_the_host,
    ),
    Migration(version=19, name="credential_and_mcp_server_registries", sql=_SQL_019),
    Migration(version=20, name="model_provider_offpeak", sql=_SQL_020),
    Migration(version=21, name="named_flows", sql=_SQL_021),
    Migration(
        version=22,
        name="knowledge_items",
        sql=_SQL_022,
        run=_conclave_dir_off_for_existing,
    ),
    Migration(version=23, name="flow_review", sql=_SQL_023, run=_without_evolver),
    Migration(version=24, name="usage_reasoning_tokens", sql=_SQL_024),
    Migration(version=25, name="task_after_task_id", sql=_SQL_025),
]
