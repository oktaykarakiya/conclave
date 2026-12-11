"""Bug-Fixer discovery routine — one hunter sweep, from region pick to ledger entry.

Ties together the pieces the prior bf tasks landed into a single read-only sweep: pick a
region (:func:`region_scheduler.select_hunt_region`), dispatch the ``hunter`` persona scoped
to it through the existing :class:`AgentRunner`/:class:`Provider` plumbing, parse its single
candidate (:func:`hunter.parse_hunter_candidate`), fingerprint it, dedupe into the ledger
(:func:`repositories.create_bug_candidate`), and announce a genuinely new find on the
:class:`EventBus` as :attr:`EventType.bug_discovered`.

No worker wiring yet: a caller drives one sweep by awaiting :func:`discover_bug`. It returns
the newly-created :class:`BugCandidate` when this turn discovered something new, or ``None``
when there was nothing to hunt (no region survived selection), the hunter produced no usable
candidate (none/hedged/multiple — the parser refuses to guess), or the find duplicated one
already in the ledger.

SECRETS HYGIENE: the hunter reads source, so a ``claim`` may quote a hardcoded secret. The
ledger row and the ``bug.discovered`` event are both LOCAL-ONLY sinks (the project's SQLite db
and the in-process event bus, which only persists to that same db). This routine deliberately
adds no other destination for that text — it is never logged, returned off-box, or forwarded to
a remote — so discovery opens no new exfiltration surface. The hunter's raw output likewise
never leaves memory: ``AgentRunner`` emits only metadata (ok/cost/model), not the response body.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Sequence
from fnmatch import fnmatchcase
from pathlib import Path

from ..config import ConclaveConfig
from ..db import BugCandidate, BugStatus, Database, Project
from ..db import repositories as repo
from ..events import EventBus, EventType
from ..providers import Provider, QuotaGate, WaitTracker
from .coverage_ingest import ingest_coverage
from .hunter import parse_hunter_candidate
from .region_scheduler import select_hunt_region
from .runner import AgentRunner


async def discover_bug(
    db: Database,
    bus: EventBus,
    provider: Provider,
    project: Project,
    config: ConclaveConfig,
    *,
    cancel_event: asyncio.Event | None = None,
    quota_gate: QuotaGate | None = None,
    waits: WaitTracker | None = None,
    home: Path | None = None,
) -> BugCandidate | None:
    """Run one hunter sweep; record and announce a genuinely new candidate, else ``None``.

    The repo's top-level directories (read live from the working tree, minus the
    ``planning.ignore_patterns`` matches) seed the region scheduler's flat fallback. The hunter
    gets no rendered knowledge preamble — repo conventions now come from AGENTS.md, which the
    engine reads natively. ``cancel_event`` is forwarded to the dispatch so a sweep is
    interruptible once a worker drives it; the dispatch waits out a usage limit on
    ``quota_gate`` (the daemon's shared gate), and the wait also counts in ``waits`` when given.
    """
    repo_path = Path(project.path)

    # Refresh hunt priorities from the target repo's coverage report before selecting, so the
    # sweep is genuinely coverage-aware. This is read-only on the working tree and writes only to
    # this project's coverage rows; a missing/corrupt report is a no-op, leaving selection on the
    # scheduler's flat seeding (least-recently-examined) rather than erroring the sweep.
    await ingest_coverage(db, project.id, repo_path=repo_path)

    region = await select_hunt_region(
        db,
        project.id,
        layout_dirs=_repo_layout_dirs(repo_path, config.planning.ignore_patterns),
        planning=config.planning,
    )
    if region is None:
        # Empty project, or every region ignored — nothing to sweep this turn.
        return None

    runner = AgentRunner(
        db, bus, provider, project.id, config, quota_gate=quota_gate, waits=waits, home=home
    )
    known = [
        c for c in await repo.list_bug_candidates(db, project.id, limit=_KNOWN_SCAN)
        if c.region == region.region and c.status != BugStatus.fixed
    ][:_KNOWN_MAX]
    result = await runner.run(
        agent="hunter",
        prompt=_hunt_prompt(region.region, known),
        worktree=repo_path,
        cancel_event=cancel_event,
    )
    if not result.ok or not result.text:
        return None

    candidate = parse_hunter_candidate(result.text)
    if candidate is None:
        # The hunter broke its one-falsifiable-candidate contract; the parser refuses to guess.
        return None

    fingerprint = _fingerprint(candidate.file, candidate.symbol, candidate.claim)

    # Event gate vs. structural dedupe. The pre-check decides whether this find is NEW (and so
    # worth a bug.discovered); create_bug_candidate stays the sole authority that guarantees one
    # row per (project, fingerprint). On a duplicate we still call create_bug_candidate — it is a
    # true no-op that returns the original row untouched — but we stay silent on the bus so a
    # re-sweep of the same region never re-announces a known bug.
    already = await repo.get_bug_candidate_by_fingerprint(db, project.id, fingerprint)
    row = await repo.create_bug_candidate(
        db,
        project_id=project.id,
        fingerprint=fingerprint,
        claim=candidate.claim,
        file=candidate.file,
        symbol=candidate.symbol,
        region=region.region,
        severity=candidate.severity,
    )
    if already is not None:
        return None

    # LOCAL-ONLY sink: the payload (claim included) is persisted to this project's events table
    # and fanned out to in-process subscribers only — see this module's SECRETS HYGIENE note.
    await bus.emit(
        type=EventType.bug_discovered,
        project_id=project.id,
        agent="hunter",
        payload={
            "candidate_id": row.id,
            "fingerprint": row.fingerprint,
            "region": row.region,
            "file": row.file,
            "symbol": row.symbol,
            "severity": row.severity,
            "claim": row.claim,
            "status": row.status.value,
        },
    )
    return row


# --- module helpers ---


def _fingerprint(file: str | None, symbol: str | None, claim: str) -> str:
    """Stable identity for a candidate: file + symbol + normalized claim, SHA-256 hex.

    Only the ``claim`` is normalized (collapse whitespace, casefold) so cosmetic re-wordings of
    the same prose finding collapse to one fingerprint and a re-sweep dedupes rather than piling
    up near-identical rows. ``file``/``symbol`` are case-sensitive identifiers (POSIX paths,
    source symbols), so they are only trimmed, never casefolded. A NUL separator keeps the three
    fields unambiguous so distinct (file, symbol, claim) splits cannot alias to one basis string.
    """
    norm_claim = re.sub(r"\s+", " ", claim).strip().casefold()
    basis = "\x00".join([(file or "").strip(), (symbol or "").strip(), norm_claim])
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


# The region's known candidates shown to the hunter: the newest of so many rows, at most so many,
# each claim cut to one line of so many characters.
_KNOWN_SCAN = 200
_KNOWN_MAX = 20
_KNOWN_CLAIM_CHARS = 240


def _one_line(text: str) -> str:
    return " ".join(text.split())


# The region of the files at the repository root (not inside a folder).
ROOT_REGION = "."
# The file suffixes of source code: a root holding one of them is a hunt region (ROOT_REGION).
_SOURCE_SUFFIXES = frozenset(
    {
        ".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java",
        ".kt", ".kts", ".scala", ".rb", ".php", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".cs",
        ".swift", ".m", ".mm", ".sh", ".bash", ".zsh", ".lua", ".pl", ".pm", ".r", ".jl", ".ex",
        ".exs", ".erl", ".clj", ".dart", ".vue", ".svelte", ".sql", ".zig", ".nim",
    }
)


def _repo_layout_dirs(repo_path: Path, ignore_patterns: Sequence[str]) -> list[str]:
    """The repo's top-level directory names, minus ``ignore_patterns`` matches, sorted, and
    :data:`ROOT_REGION` first when the root itself holds source code (not hidden, not ignored).

    This is the live-file-tree replacement for the old repo-knowledge layout: a single ``scandir``
    of the working tree's root, keeping only directories whose name does not match an ignore glob
    (``fnmatchcase``, so the seeding is deterministic across platforms and lines up with the
    scheduler's own filter). The scheduler re-applies ``ignore_patterns`` at selection time, so
    filtering here is purely to avoid seeding rows we would only skip — a belt-and-suspenders pass.

    Defensive by design: a missing or unreadable repo path degrades to "no seed dirs" (an empty
    list) rather than raising into the sweep, so a project pointed at a path that does not yet
    exist is a clean no-region no-op instead of an error.
    """
    try:
        entries = list(repo_path.iterdir())
    except OSError:
        return []
    dirs = sorted(
        entry.name
        for entry in entries
        if entry.is_dir() and not _is_ignored(entry.name, ignore_patterns)
    )
    # Source files at the root (a flat repo's code, a top-level script) are a region of their own:
    # without it a repo whose code sits only at its root had no region, so a sweep never hunted
    # there. Docs and config alone (README.md, pyproject.toml) do not make the root a region.
    root_code = any(
        entry.is_file()
        and entry.suffix.lower() in _SOURCE_SUFFIXES
        and not entry.name.startswith(".")
        and not _is_ignored(entry.name, ignore_patterns)
        for entry in entries
    )
    return [ROOT_REGION, *dirs] if root_code else dirs


def _is_ignored(name: str, patterns: Sequence[str]) -> bool:
    """True when a top-level directory name matches any ignore glob (case-sensitively)."""
    return any(fnmatchcase(name, pattern) for pattern in patterns)


def _hunt_prompt(region: str, known: Sequence[BugCandidate] = ()) -> str:
    """The region-scoping task body for the hunter; its persona carries the output contract.

    ``known`` are the region's candidates not yet fixed: the hunter is told them so it hunts for
    another bug. A known bug reworded is a new fingerprint, so without them a sweep whose
    reproduction stalls finds the same bug again each cycle.
    """
    scope = (
        "Scan only the files at the repository root, not those inside its folders"
        if region == ROOT_REGION
        else f"Scan only files under `{region}` and ignore everything outside it"
    )
    known_block = ""
    if known:
        lines = "\n".join(
            f"- {c.file or region}{' :: ' + c.symbol if c.symbol else ''}: "
            f"{_one_line(c.claim)[:_KNOWN_CLAIM_CHARS]}"
            for c in known
        )
        known_block = (
            f"ALREADY KNOWN in this region (do not report these again, however worded; find a "
            f"different bug, or none):\n{lines}\n\n"
        )
    return (
        f"REGION: {region}\n\n"
        f"{known_block}"
        f"Hunt for exactly one real, latent bug confined to this region. {scope}. "
        f"End your reply with the single JSON "
        f"candidate block your persona specifies — or no block at all if you cannot state a "
        f"falsifiable claim about wrong behavior."
    )
