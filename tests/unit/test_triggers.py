"""Optional steps run on the paths a change touches or its visible size, never on words."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from conclave.config import AgentsPolicy, ConclaveConfig, NodeKind, WorkflowGraph, WorkflowNode
from conclave.config.triggers import (
    ChangeSet,
    change_set_from_diff,
    matching_triggers,
    normalize_triggers,
    trigger_matches,
    triggers_match,
)
from conclave.engine import derive_review_nodes, get_agent_pipeline, review_triggered_by


def _diff(*paths: str, new: bool = False, body: str = "+x = 1\n") -> str:
    out = []
    for p in paths:
        out.append(f"diff --git a/{p} b/{p}")
        if new:
            out.append("new file mode 100644")
            out.append("--- /dev/null")
        else:
            out.append(f"--- a/{p}")
        out.append(f"+++ b/{p}")
        out.append("@@ -1 +1 @@")
        out.append(body.rstrip("\n"))
    return "\n".join(out) + "\n"


def _change(*paths: str) -> ChangeSet:
    return ChangeSet(paths=paths, new_files=False, files=len(paths), lines=1)


@pytest.mark.parametrize(
    ("pattern", "path", "hit"),
    [
        ("*.sql", "db/schema/001_init.sql", True),  # no '/': a file name in any folder
        ("*.sql", "db/sql/readme.md", False),
        ("Dockerfile", "services/api/Dockerfile", True),
        ("Dockerfile", "docs/dockerfile.md", False),
        ("frontend/**", "frontend/src/App.tsx", True),  # with '/': from the root
        ("frontend/**", "web/frontend/src/App.tsx", False),
        ("**/migrations/**", "src/conclave/db/migrations/m23.py", True),
        ("**/migrations/**", "migrations/0001.sql", True),
        ("src/*.py", "src/a.py", True),
        ("src/*.py", "src/pkg/a.py", False),  # '*' stays within a folder
        ("docs/", "docs/guide/intro.md", True),  # trailing '/': everything below
        ("/Makefile", "Makefile", True),  # a leading '/' anchors
        ("/Makefile", "tools/Makefile", False),
        ("Makefile", "tools/Makefile", True),
        ("file?.txt", "a/file1.txt", True),
        ("[ab].py", "x/a.py", True),
        ("[!ab].py", "x/a.py", False),
        ("*.SQL", "x/y.sql", True),  # case does not matter
    ],
)
def test_path_patterns(pattern: str, path: str, hit: bool) -> None:
    assert (trigger_matches(pattern, _change(path)) == path) is hit


def test_size_rules_say_what_they_saw() -> None:
    change = ChangeSet(paths=("a",), new_files=True, files=7, lines=250)
    assert trigger_matches("new_files", change) == "adds a file"
    assert trigger_matches("files>5", change) == "7 files"
    assert trigger_matches("files>7", change) is None
    assert trigger_matches("lines>200", change) == "250 lines"
    assert trigger_matches("lines>250", change) is None


def test_old_word_triggers_become_path_patterns() -> None:
    assert normalize_triggers(["files_gt_5", "complexity_medium_plus", "new_files"]) == [
        "files>5", "files>3", "new_files",
    ]
    converted = normalize_triggers(["migration", "dockerfile"])
    assert "**/migrations/**" in converted and "Dockerfile" in converted
    # A loop is in every file: no path meaning, dropped.
    assert normalize_triggers(["loop_operation"]) == []
    # A pattern that happens to look like an old name keeps its case-sensitive meaning.
    assert normalize_triggers(["Dockerfile"]) == ["Dockerfile"]
    # Duplicates go, order stays.
    assert normalize_triggers(["*.sql", "db_change", "*.sql"]).count("*.sql") == 1


def test_stored_flows_with_word_triggers_still_load() -> None:
    node = WorkflowNode(id="perf", kind=NodeKind.reviewer, agent="performance",
                        optional=True, triggers=["db_schema", "api_change"])
    assert "**/api/**" in node.triggers and "*.sql" in node.triggers
    assert all(t not in node.triggers for t in ("db_schema", "api_change"))
    # The built-in policy is written in patterns already, and so is an old stored delta.
    policy = AgentsPolicy.model_validate({"conditional": {"risk": {"triggers": ["auth_change"]}}})
    assert "**/auth/**" in policy.conditional["risk"].triggers


@pytest.mark.parametrize(
    ("trigger", "message"),
    [
        ("", "cannot be empty"),
        ("a" * 201, "at most 200"),
        ("src\\api", "use '/'"),
        ("../secrets/**", "inside the repository"),
        ("/", "names no path"),
        ("bad\x01name", "control characters"),
    ],
)
def test_bad_triggers_are_refused_with_a_reason(trigger: str, message: str) -> None:
    with pytest.raises(ValidationError) as exc:
        WorkflowNode(id="n", kind=NodeKind.reviewer, triggers=[trigger])
    assert message in str(exc.value)


def test_the_change_set_of_a_real_git_diff() -> None:
    diff = (
        "diff --git a/src/app.py b/src/app.py\n"
        "index 1..2 100644\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        "--- an SQL comment removed, not a file header\n"
        "+++ a line added that looks like one\n"
        "-old\n"
        "+new\n"
        "diff --git a/old name.txt b/docs/new name.txt\n"
        "similarity index 90%\n"
        "rename from old name.txt\n"
        "rename to docs/new name.txt\n"
        'diff --git "a/caf\\303\\251.md" "b/caf\\303\\251.md"\n'
        "new file mode 100644\n"
        "--- /dev/null\n"
        '+++ "b/caf\\303\\251.md"\n'
        "@@ -0,0 +1 @@\n"
        "+hello\n"
        "diff --git a/img/logo.png b/img/logo.png\n"
        "new file mode 100644\n"
        "Binary files /dev/null and b/img/logo.png differ\n"
    )
    change = change_set_from_diff(diff)
    assert change.paths == (
        "src/app.py", "old name.txt", "docs/new name.txt", "café.md", "img/logo.png",
    )
    assert change.files == 4
    assert change.new_files is True
    assert change.lines == 5  # the four content lines of app.py and café.md's one


def test_a_diff_without_prefixes() -> None:
    diff = "diff --git src/a.py src/a.py\n--- src/a.py\n+++ src/a.py\n@@ -1 +1 @@\n+x\n"
    assert change_set_from_diff(diff).paths == ("src/a.py",)


def test_words_in_the_diff_no_longer_add_reviewers() -> None:
    # The old 'api_change' / 'loop_operation' words appear in the text, not in any path.
    diff = _diff("src/util.py", body='+for user in api.users(): print("token")')
    assert get_agent_pipeline(diff, AgentsPolicy()) == ["tester", "security", "reviewer"]
    # A migration's path adds the reviewers that watch the database.
    migration = _diff("src/db/migrations/m23.py", new=True)
    pipeline = get_agent_pipeline(migration, AgentsPolicy())
    assert {"architect", "risk", "performance", "devops"} <= set(pipeline)


def _flow(*nodes: WorkflowNode) -> ConclaveConfig:
    graph = WorkflowGraph.model_validate({
        "name": "t",
        "nodes": [
            {"id": "developer", "kind": "developer", "agent": "developer"},
            *[n.model_dump() for n in nodes],
            {"id": "gate", "kind": "gate"},
        ],
        "edges": [
            *[{"id": f"d-{n.id}", "source": "developer", "target": n.id, "condition": "always"}
              for n in nodes],
            *[{"id": f"{n.id}-g", "source": n.id, "target": "gate", "condition": "on_pass"}
              for n in nodes],
        ],
    })
    return ConclaveConfig.model_validate({"workflow": graph.model_dump()})


def test_a_flow_runs_exactly_as_drawn_and_says_why() -> None:
    cfg = _flow(
        WorkflowNode(id="reviewer", kind=NodeKind.reviewer, agent="reviewer"),
        WorkflowNode(id="ux", kind=NodeKind.reviewer, agent="ux", optional=True,
                     triggers=["frontend/**"]),
        WorkflowNode(id="dba", kind=NodeKind.reviewer, agent="dba", optional=True,
                     triggers=["*.sql", "files>10"]),
    )
    backend = _diff("src/a.py", "src/b.py")
    assert [n.id for n in derive_review_nodes(backend, cfg)] == ["reviewer"]
    ui = _diff("frontend/src/App.tsx")
    nodes = derive_review_nodes(ui, cfg)
    assert [n.id for n in nodes] == ["reviewer", "ux"]
    assert review_triggered_by(nodes, ui) == {"ux": ["frontend/**: frontend/src/App.tsx"]}
    # Nothing is grafted on a large change, nothing pruned on a tiny one.
    big = _diff(*(f"src/m{i}.py" for i in range(8)), new=True)
    assert [n.id for n in derive_review_nodes(big, cfg)] == ["reviewer"]


def test_matching_triggers_lists_each_reason() -> None:
    change = ChangeSet(paths=("db/x.sql", "src/a.py"), new_files=True, files=2, lines=3)
    assert matching_triggers(["*.sql", "new_files", "frontend/**"], change) == [
        "*.sql: db/x.sql", "new_files: adds a file",
    ]
    assert triggers_match(["frontend/**"], change) is False
