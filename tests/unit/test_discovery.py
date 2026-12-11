"""Unit tests for the Bug-Fixer discovery routine (``discover_bug``).

One read-only hunter sweep: pick a region, dispatch the hunter, parse its single candidate,
fingerprint it, dedupe into the ledger, and announce a genuinely new find. These tests pin the
contract end-to-end with a deterministic, LLM-free Provider double: a fresh candidate is stored
``discovered`` and emits exactly one ``bug.discovered``; a repeat fingerprint (including a
cosmetic re-wording of the same claim) is a silent no-op; an empty project or an unparseable
hunter reply discovers nothing.
"""

from __future__ import annotations

import json
from pathlib import Path

from conclave.config import ConclaveConfig
from conclave.db import BugStatus, Database, EventRow
from conclave.db import repositories as repo
from conclave.engine import discover_bug
from conclave.events import EventBus, EventType
from conclave.providers import AgentResult


def _candidate_block(
    *,
    file: str = "src/app.py",
    symbol: str = "f",
    claim: str = "f returns n+1 for empty input",
    severity: str = "high",
) -> str:
    """A well-formed single-candidate hunter reply (the JSON contract ``parse_hunter`` expects)."""
    body = json.dumps({"file": file, "symbol": symbol, "claim": claim, "severity": severity})
    return f"```json\n{body}\n```"


class _HunterProvider:
    """Provider double that returns a scripted hunter reply per dispatch.

    ``texts`` scripts successive replies (the last repeats once exhausted); ``calls`` records how
    many dispatches happened so a test can assert a no-region sweep never reaches the provider.
    """

    def __init__(self, *, text: str | None = None, texts: list[str] | None = None) -> None:
        if texts is not None:
            self._texts = list(texts)
        else:
            self._texts = [text if text is not None else _candidate_block()]
        self.calls = 0

    async def run_agent(
        self, *, profile, prompt, timeout_seconds, cwd=None, on_chunk=None, cancel_event=None
    ) -> AgentResult:
        text = self._texts[min(self.calls, len(self._texts) - 1)]
        self.calls += 1
        return AgentResult(ok=True, text=text, model_reported="fake", cost_usd=0.0)


def _discovered(events: list[EventRow]) -> list[EventRow]:
    return [e for e in events if e.type == EventType.bug_discovered]


# --- happy path: persist + announce -----------------------------------------


async def test_discovers_persists_and_emits(db: Database) -> None:
    """A fresh candidate lands as ``discovered`` and emits exactly one ``bug.discovered``."""
    p = await repo.create_project(db, name="demo", path="/tmp/demo", default_branch="main")
    await repo.upsert_coverage_region(db, project_id=p.id, region="src/conclave")
    bus = EventBus(db)
    provider = _HunterProvider()

    found = await discover_bug(db, bus, provider, p, ConclaveConfig())

    assert found is not None
    assert found.status is BugStatus.discovered
    assert found.region == "src/conclave"  # the claimed sweep region rides along on the row
    assert found.file == "src/app.py"
    assert found.symbol == "f"
    assert found.claim == "f returns n+1 for empty input"

    # Exactly one ledger row, and it is the returned candidate.
    rows = await repo.list_bug_candidates(db, p.id)
    assert len(rows) == 1 and rows[0].id == found.id

    # Exactly one bug.discovered event, tagged to the hunter and carrying the candidate identity.
    events = _discovered(await repo.list_events(db, project_id=p.id))
    assert len(events) == 1
    assert events[0].agent == "hunter"
    assert events[0].payload["candidate_id"] == found.id
    assert events[0].payload["fingerprint"] == found.fingerprint
    assert events[0].payload["status"] == BugStatus.discovered.value
    # The claim round-trips into the LOCAL event payload — a permitted local-only sink.
    assert events[0].payload["claim"] == found.claim


# --- coverage-aware selection: the sweep hunts the thinnest-covered region --


async def test_sweep_consumes_coverage_priorities(db: Database, tmp_path: Path) -> None:
    """A sweep ingests the repo's coverage.json and hunts the thinnest-covered region first."""
    p = await repo.create_project(db, name="demo", path=str(tmp_path), default_branch="main")
    report = {
        "files": {
            "src/lo/a.py": {"summary": {"covered_lines": 1, "num_statements": 10}},  # 10%
            "src/hi/b.py": {"summary": {"covered_lines": 9, "num_statements": 10}},  # 90%
        }
    }
    (tmp_path / "coverage.json").write_text(json.dumps(report), encoding="utf-8")
    bus = EventBus(db)
    provider = _HunterProvider()

    found = await discover_bug(db, bus, provider, p, ConclaveConfig())

    # The low-coverage region outranks the high-coverage one and is the region actually swept —
    # proof the ingest is wired in, not dead code.
    assert found is not None and found.region == "src/lo"
    rows = {r.region: r for r in await repo.list_coverage_regions(db, p.id)}
    assert rows["src/lo"].priority == 90 and rows["src/hi"].priority == 10


# --- flat-fallback seeding from the live repo file tree ---------------------


async def test_seeds_regions_from_repo_file_tree(db: Database, tmp_path: Path) -> None:
    """With no coverage rows, the sweep seeds regions from the repo's real top-level dirs.

    This pins the rework that replaced repo-knowledge layout seeding with a live ``iterdir`` of
    the working tree: top-level directories become seedable regions, ``ignore_patterns`` matches
    (``.git``, ``.venv``) and plain files are dropped, and the swept region is one of the real
    dirs — proof the file tree, not a knowledge row, drives the flat fallback.
    """
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / ".git").mkdir()  # ignore_patterns floor — must never be seeded
    (tmp_path / ".venv").mkdir()  # ignore_patterns floor — must never be seeded
    (tmp_path / "README.md").write_text("not a dir", encoding="utf-8")  # files are not regions
    p = await repo.create_project(db, name="demo", path=str(tmp_path), default_branch="main")
    bus = EventBus(db)
    provider = _HunterProvider()

    found = await discover_bug(db, bus, provider, p, ConclaveConfig())

    assert found is not None
    assert found.region in {"src", "tests"}  # swept one of the real, non-ignored dirs
    seeded = {r.region for r in await repo.list_coverage_regions(db, p.id)}
    assert seeded == {"src", "tests"}  # only real dirs; .git/.venv/files excluded


async def test_a_flat_repo_sweeps_its_root(db: Database, tmp_path: Path) -> None:
    """Code at the root only (no folders): the root is a region, and the hunter is told to scan
    the root's files, not a folder. Before, such a repo had no region and was never swept."""
    (tmp_path / "stats.py").write_text("def mean(v):\n    return sum(v) / len(v)\n")
    (tmp_path / "README.md").write_text("# stats\n")
    p = await repo.create_project(db, name="flat", path=str(tmp_path), default_branch="main")
    prompts: list[str] = []

    class _Recording(_HunterProvider):
        async def run_agent(self, **kw):  # type: ignore[no-untyped-def,override]
            prompts.append(kw["prompt"])
            return await super().run_agent(**kw)

    found = await discover_bug(db, EventBus(db), _Recording(), p, ConclaveConfig())
    assert found is not None and found.region == "."
    assert {r.region for r in await repo.list_coverage_regions(db, p.id)} == {"."}
    assert "Scan only the files at the repository root" in prompts[0]


async def test_docs_at_the_root_alone_make_no_region(db: Database, tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "README.md").write_text("# demo\n")
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    (tmp_path / ".hidden.py").write_text("x = 1\n")
    p = await repo.create_project(db, name="demo", path=str(tmp_path), default_branch="main")
    await discover_bug(db, EventBus(db), _HunterProvider(), p, ConclaveConfig())
    assert {r.region for r in await repo.list_coverage_regions(db, p.id)} == {"src"}


async def test_the_hunter_is_told_the_regions_known_bugs(db: Database, tmp_path: Path) -> None:
    """A second sweep of a region names the candidates it already has (not the fixed ones, nor
    another region's), so the hunter looks for another bug instead of rewording a known one."""
    (tmp_path / "app").mkdir()
    p = await repo.create_project(db, name="demo", path=str(tmp_path), default_branch="main")
    prompts: list[str] = []

    class _Recording(_HunterProvider):
        async def run_agent(self, **kw):  # type: ignore[no-untyped-def,override]
            prompts.append(kw["prompt"])
            return await super().run_agent(**kw)

    provider = _Recording(texts=[
        _candidate_block(
            file="app/stats.py", symbol="percentile", claim="p=100 raises\nIndexError"
        ),
        _candidate_block(file="app/stats.py", symbol="mean", claim="mean([]) divides by zero"),
    ])
    fixed = await repo.create_bug_candidate(
        db, project_id=p.id, fingerprint="fp-fixed", claim="an old fixed bug",
        file="app/old.py", symbol="g", region="app",
    )
    for step in (BugStatus.reproduced, BugStatus.fixing, BugStatus.fixed):
        await repo.transition_bug_status(db, fixed.id, step)
    await repo.create_bug_candidate(
        db, project_id=p.id, fingerprint="fp-elsewhere", claim="a bug in another region",
        file="lib/x.py", symbol="h", region="lib",
    )

    await discover_bug(db, EventBus(db), provider, p, ConclaveConfig())
    await discover_bug(db, EventBus(db), provider, p, ConclaveConfig())

    assert "ALREADY KNOWN" not in prompts[0]
    assert "- app/stats.py :: percentile: p=100 raises IndexError" in prompts[1]
    assert "an old fixed bug" not in prompts[1]
    assert "another region" not in prompts[1]


# --- dedupe: a repeat fingerprint is a silent no-op -------------------------


async def test_duplicate_fingerprint_is_noop(db: Database) -> None:
    """A second sweep yielding the same fingerprint stores nothing new and stays silent."""
    p = await repo.create_project(db, name="demo", path="/tmp/demo", default_branch="main")
    await repo.upsert_coverage_region(db, project_id=p.id, region="src/conclave")
    bus = EventBus(db)
    provider = _HunterProvider()  # identical candidate every dispatch → identical fingerprint

    first = await discover_bug(db, bus, provider, p, ConclaveConfig())
    assert first is not None

    second = await discover_bug(db, bus, provider, p, ConclaveConfig())
    assert second is None  # duplicate fingerprint → no-op

    # Still exactly one row and exactly one announcement, even though both sweeps dispatched.
    assert len(await repo.list_bug_candidates(db, p.id)) == 1
    assert len(_discovered(await repo.list_events(db, project_id=p.id))) == 1
    assert provider.calls == 2


async def test_claim_normalization_dedupes_cosmetic_rewordings(db: Database) -> None:
    """A claim differing only in whitespace/case collapses to the same fingerprint."""
    p = await repo.create_project(db, name="demo", path="/tmp/demo", default_branch="main")
    await repo.upsert_coverage_region(db, project_id=p.id, region="src/a")
    await repo.upsert_coverage_region(db, project_id=p.id, region="src/b")
    bus = EventBus(db)
    provider = _HunterProvider(
        texts=[
            _candidate_block(claim="f returns n+1 for empty input"),
            _candidate_block(claim="F  returns   N+1 for empty INPUT"),
        ]
    )

    first = await discover_bug(db, bus, provider, p, ConclaveConfig())
    second = await discover_bug(db, bus, provider, p, ConclaveConfig())

    assert first is not None
    assert second is None  # same finding, only reworded → deduped
    assert len(await repo.list_bug_candidates(db, p.id)) == 1


async def test_distinct_fingerprints_each_discovered(db: Database) -> None:
    """Two genuinely different findings each persist and each announce."""
    p = await repo.create_project(db, name="demo", path="/tmp/demo", default_branch="main")
    await repo.upsert_coverage_region(db, project_id=p.id, region="src/a")
    await repo.upsert_coverage_region(db, project_id=p.id, region="src/b")
    bus = EventBus(db)
    provider = _HunterProvider(
        texts=[
            _candidate_block(claim="f returns n+1 for empty input"),
            _candidate_block(claim="g drops the last element"),
        ]
    )

    first = await discover_bug(db, bus, provider, p, ConclaveConfig())
    second = await discover_bug(db, bus, provider, p, ConclaveConfig())

    assert first is not None and second is not None
    assert first.fingerprint != second.fingerprint
    assert len(await repo.list_bug_candidates(db, p.id)) == 2
    assert len(_discovered(await repo.list_events(db, project_id=p.id))) == 2


# --- nothing to discover -----------------------------------------------------


async def test_no_region_is_noop(db: Database, tmp_path: Path) -> None:
    """An empty repo tree seeds no region, never dispatches the hunter, and discovers nothing."""
    # An empty working tree (no top-level dirs to seed) and no pre-seeded coverage rows: the
    # file-tree fallback yields nothing, so selection returns None before any dispatch.
    p = await repo.create_project(db, name="demo", path=str(tmp_path), default_branch="main")
    bus = EventBus(db)
    provider = _HunterProvider()

    assert await discover_bug(db, bus, provider, p, ConclaveConfig()) is None
    assert provider.calls == 0  # no region ⇒ no hunter dispatch
    assert await repo.list_bug_candidates(db, p.id) == []
    assert _discovered(await repo.list_events(db, project_id=p.id)) == []


async def test_unparseable_output_is_noop(db: Database) -> None:
    """A hunter reply that breaks the one-candidate contract stores nothing and stays silent."""
    p = await repo.create_project(db, name="demo", path="/tmp/demo", default_branch="main")
    await repo.upsert_coverage_region(db, project_id=p.id, region="src/conclave")
    bus = EventBus(db)
    provider = _HunterProvider(text="I scanned the region but found nothing actionable.")

    assert await discover_bug(db, bus, provider, p, ConclaveConfig()) is None
    assert await repo.list_bug_candidates(db, p.id) == []
    assert _discovered(await repo.list_events(db, project_id=p.id)) == []
