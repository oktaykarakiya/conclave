"""Reproduction gate — prove a discovered bug with a test that FAILS on the unfixed code.

This is the Bug-Fixer's "prove it first" stage and the counterpart to discovery: discovery finds
a suspected bug and the ``repro`` persona synthesizes a focused failing test
(:func:`conclave.engine.repro.parse_repro_test`); this gate is what makes that test EARN the
``reproduced`` status by running it against the current, still-buggy checkpoint and DEMANDING a
real assertion failure. Nothing advances a candidate toward an auto-fix on the strength of a
synthesized test alone — the test has to actually fail on the code as it stands.

:func:`reproduce_bug` drives one ``discovered`` candidate through the gate:

* RE-VALIDATE the model-derived test path with the *bf-repro-pathguard*
  (:func:`conclave.engine.repro.repro_pathguard`) BEFORE touching the filesystem. The path was
  already vetted when the :class:`ReproTest` was parsed, so this is defense in depth — the same
  "re-resolve inside the sandbox" discipline :func:`conclave.engine.verdict.check_grounding` uses
  on evidence paths. A rejected path short-circuits the whole gate before any worktree is created
  or any byte is written.
* Create a CLEAN, throwaway worktree at the current checkpoint via the shared
  :class:`WorktreeManager`, drop the test into THAT worktree ONLY (never the operator's checkout),
  and run it through :func:`conclave.engine.gate.run_tests`.
* CLASSIFY the :class:`GateResult` strictly:

  - ``failed`` (a real assertion failure) → the bug is REPRODUCED: pin the proven test
    (path + body + a SHA-256 of the body, the *bf-integrity-repro-pin* used later for an
    as-merged re-verification), advance ``discovered → reproduced``, and announce
    ``bug.reproduced``.
  - ``passed`` → the asserted-correct behaviour ALREADY holds on the unfixed code, so the claim
    was a FALSE POSITIVE: advance ``discovered → dismissed_false_positive`` and announce
    ``bug.dismissed``.
  - ``timed_out`` / ``missing_command`` (or a skipped, uncommanded run) → INFRA NOISE, not proof
    either way: mirror ENG-7 by retrying once and, if it persists, abort WITHOUT transitioning the
    candidate. A toolchain failure must never be mistaken for a reproduced (or dismissed) bug.
  - a run stopped by the cycle's cancel event (its process group killed, no retry started) is no
    proof either: the outcome is ``infra`` and the candidate keeps its status.

A repro that asserts a behaviour CHANGE in already-covered code (signalled by the caller, the only
layer with the coverage / existing-test context to judge it) is held back from the auto-
``reproduced`` path: even a genuine failure routes to ``declined_needs_human`` so a human can
confirm it is a real defect rather than a disagreement with intended, already-tested behaviour.

SECRETS HYGIENE: a synthesized test body can quote source that includes a hardcoded secret. The
body is written only into the throwaway worktree and persisted only to this project's SQLite row
(:func:`conclave.db.repositories.set_repro_artifacts`) — both local-only sinks, exactly as in
discovery. The emitted events carry the test PATH and its hash, never the body, so the gate opens
no new exfiltration surface.
"""

from __future__ import annotations

import asyncio
import hashlib
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel

from ..config import ConclaveConfig
from ..db import BugCandidate, BugStatus, Database, Project
from ..db import repositories as repo
from ..events import EventBus, EventType
from ..providers.sandbox import SandboxSpec
from .gate import GateResult, run_tests
from .gitio import run_shell
from .repro import ReproTest, repro_pathguard
from .worktree import WorktreeError, WorktreeManager

# Gate outcomes that are toolchain noise rather than evidence about the bug — neither a
# reproduction nor a dismissal. Mirrors the orchestrator's ENG-7 infra-failure handling.
_INFRA_OUTCOMES = frozenset({"timed_out", "missing_command"})
# The end of a failed setup's output that its log event carries.
_SETUP_TAIL_CHARS = 1500


class ReproOutcome(StrEnum):
    """How one trip through the reproduction gate resolved."""

    reproduced = "reproduced"  # failed on the unfixed code → a real bug, pinned
    dismissed = "dismissed"  # passed on the unfixed code → false positive
    declined = "declined"  # failed, but a covered-behaviour change → needs a human
    infra = "infra"  # timed out / missing command / skipped → no proof either way
    rejected = "rejected"  # bf-repro-pathguard rejected the path → nothing was written
    ineligible = "ineligible"  # candidate was not in `discovered`


class ReproResult(BaseModel):
    """The gate's classification plus the candidate as it stands after the gate ran.

    For :attr:`ReproOutcome.reproduced`/``dismissed``/``declined`` the ``candidate`` is the
    post-transition row (new status, and for ``reproduced`` the pinned artifacts); for
    ``infra``/``rejected``/``ineligible`` no DB change happened and it is the input candidate.
    """

    outcome: ReproOutcome
    candidate: BugCandidate


async def reproduce_bug(
    db: Database,
    bus: EventBus,
    project: Project,
    config: ConclaveConfig,
    candidate: BugCandidate,
    repro: ReproTest,
    *,
    wm: WorktreeManager,
    test_command: str | None,
    timeout_seconds: int = 1800,
    asserts_covered_behavior_change: bool = False,
    cancel_event: asyncio.Event | None = None,
    sandbox: SandboxSpec | None = None,
    setup_command: str | None = None,
    setup_timeout_seconds: int = 900,
) -> ReproResult:
    """Prove (or refute) one ``discovered`` candidate with its synthesized repro test.

    Runs ``repro`` in a fresh throwaway worktree at the target branch's current tip — the unfixed
    checkpoint where the bug, if real, still lives — and classifies the gate result per this
    module's contract. ``test_command`` is the command that executes the repro inside the worktree
    (caller-scoped to the repro test, mirroring :func:`run_tests`); a ``None``/skipped command is
    treated as inconclusive infra, never as a pass. ``asserts_covered_behavior_change`` is the
    caller's heightened-scrutiny signal: when set, a genuine failure routes to a human review
    (``declined_needs_human``) instead of auto-advancing to ``reproduced``. Once
    ``cancel_event`` is set the gate stops: a running test command is killed, no retry starts, and
    the outcome is ``infra`` with the candidate unchanged. ``setup_command`` (the project's
    ``execution.setup_command``) provisions the throwaway worktree first, as a task's worktree is,
    since the test command often runs from what it installs (``.venv/bin/python``); a setup that
    fails is infra, never evidence.

    The throwaway worktree is always cleaned up. The operator's own checkout is never touched.
    """
    # Only a `discovered` candidate is eligible — this gate IS the discovered → {reproduced,
    # dismissed, declined} step. Anything else is a caller error we decline to act on rather than
    # force an illegal transition through the guard.
    if candidate.status != BugStatus.discovered:
        return ReproResult(outcome=ReproOutcome.ineligible, candidate=candidate)

    # bf-repro-pathguard, defense in depth: the path was vetted when the ReproTest was parsed, but
    # this gate is the WRITER, so it re-validates before touching disk. A rejected path short-
    # circuits BEFORE any worktree is created or any byte is written.
    safe_path = repro_pathguard(repro.path)
    if safe_path is None:
        await _log(bus, project.id, candidate, "pathguard", "repro test path rejected by pathguard")
        return ReproResult(outcome=ReproOutcome.rejected, candidate=candidate)

    if cancel_event is not None and cancel_event.is_set():
        return await _cancelled(bus, project, candidate)

    base_branch = config.execution.target_branch or project.default_branch
    slug = f"repro-{candidate.id}"
    branch = f"{config.execution.branch_prefix}{slug}"

    try:
        worktree = await wm.create(slug, base_branch, branch)
    except WorktreeError as exc:
        # Could not even stand up the throwaway checkout — infra noise, not evidence either way.
        await _log(bus, project.id, candidate, "worktree", f"repro worktree setup failed: {exc}")
        return ReproResult(outcome=ReproOutcome.infra, candidate=candidate)

    try:
        if setup_command:
            rc, out = await run_shell(
                worktree, setup_command,
                timeout_seconds=setup_timeout_seconds,
                cancel_event=cancel_event,
                sandbox=sandbox,
            )
            if cancel_event is not None and cancel_event.is_set():
                return await _cancelled(bus, project, candidate)
            if rc != 0:
                await _log(
                    bus, project.id, candidate, "setup",
                    f"repro worktree setup failed (exit {rc}): {out[-_SETUP_TAIL_CHARS:]}",
                )
                return ReproResult(outcome=ReproOutcome.infra, candidate=candidate)
        if not _write_repro(worktree, safe_path, repro.body):
            # The guarded path still resolved outside the worktree (belt-and-suspenders) — refuse
            # rather than write through it.
            await _log(
                bus, project.id, candidate, "write", "repro test path escaped the worktree"
            )
            return ReproResult(outcome=ReproOutcome.rejected, candidate=candidate)
        gate = await _run_with_infra_retry(
            worktree, test_command, timeout_seconds, cancel_event, sandbox
        )
    finally:
        # The worktree is throwaway: always remove it (and its branch), success or failure, so a
        # proven/refuted candidate never strands a dangling checkout.
        await wm.cleanup(slug, branch)

    # A run stopped by a cancel is no proof either way, whatever its exit code says.
    if cancel_event is not None and cancel_event.is_set():
        return await _cancelled(bus, project, candidate)
    return await _classify(
        db,
        bus,
        project,
        candidate,
        repro,
        safe_path,
        gate,
        asserts_covered_behavior_change=asserts_covered_behavior_change,
    )


def resolve_repro_test_path(
    worktree: Path, candidate_path: object, *, tests_dir: str = "tests"
) -> Path | None:
    """The *bf-repro-realpath-guard*: resolve a model-chosen repro path under the tests tree.

    Pure (no writes, no mkdir): it RESOLVES a candidate path on disk and reports whether it is a
    legitimate in-tree test target, returning the resolved absolute :class:`~pathlib.Path`
    (symlinks followed — the *realpath*) when accepted, or ``None`` for anything we refuse to write
    through. The caller does the writing; this only decides.

    This is the filesystem-aware counterpart to the lexical :func:`repro_pathguard`. That guard
    vets the raw STRING (absolute, ``..``, ``~``, Windows separators, non-``test_*`` names) without
    touching disk; this one is layered ON TOP for defense in depth and adds the one check a string
    guard fundamentally cannot make — a *symlink escape*, where every lexical component looks
    contained but a symlinked directory (or file) redirects the resolved target outside the tests
    tree. So a candidate must FIRST clear ``repro_pathguard`` (rejecting absolute / ``..`` paths
    before any disk access), THEN its realpath must be ``is_relative_to`` the resolved tests root.

    Both sides are resolved before the comparison: the tests root via ``.resolve()`` too, so a
    worktree reached through a symlinked prefix (a ``/tmp`` symlink, a pytest ``tmp_path``) still
    compares correctly. Confinement is to ``<tests_dir>`` specifically — stricter than the bare
    worktree — because a synthesized reproduction belongs under the project's tests tree and
    nowhere else.
    """
    # Lexical gate first: cheap, and it rejects the raw-string escape vectors (absolute, ``..``,
    # ``~``, ``\``, control chars, non-test names) before this layer ever touches the filesystem.
    safe = repro_pathguard(candidate_path)
    if safe is None:
        return None
    # Realpath both the candidate and the tests root, then demand containment. ``.resolve()``
    # follows every existing symlink component, so a path that is lexically clean but escapes via a
    # symlinked directory resolves outside ``tests_root`` and is refused here.
    tests_root = (worktree / tests_dir).resolve()
    target = (worktree / safe).resolve()
    if not target.is_relative_to(tests_root):
        return None
    return target


# --- module helpers ---


async def _classify(
    db: Database,
    bus: EventBus,
    project: Project,
    candidate: BugCandidate,
    repro: ReproTest,
    safe_path: str,
    gate: GateResult,
    *,
    asserts_covered_behavior_change: bool,
) -> ReproResult:
    """Map a final :class:`GateResult` to a status transition + event (or to a no-op)."""
    # Only a real run that passed or failed is proof. A skipped run (no command), an infra outcome
    # or a cancelled run is NOT proof in either direction — checked BEFORE `passed`, so an
    # uncommanded/skipped gate can never be mistaken for "passes on the unfixed code" and wrongly
    # dismiss a real bug.
    if gate.skipped or gate.outcome not in ("failed", "passed"):
        await _log(
            bus,
            project.id,
            candidate,
            "gate",
            f"repro gate inconclusive (outcome={gate.outcome}, exit={gate.exit_code})",
        )
        return ReproResult(outcome=ReproOutcome.infra, candidate=candidate)

    if gate.outcome == "failed":
        return await _reproduced_or_declined(
            db, bus, project, candidate, repro, safe_path,
            asserts_covered_behavior_change=asserts_covered_behavior_change,
        )

    # outcome == "passed": the correct behaviour already holds on the unfixed code → false positive.
    reason = "repro test passed on the unfixed checkpoint — claim is a false positive"
    dismissed = await repo.transition_bug_status(
        db, candidate.id, BugStatus.dismissed_false_positive, decline_reason=reason
    )
    await bus.emit(
        type=EventType.bug_dismissed,
        project_id=project.id,
        payload=_event_payload(dismissed, reason=reason),
    )
    return ReproResult(outcome=ReproOutcome.dismissed, candidate=dismissed)


async def _reproduced_or_declined(
    db: Database,
    bus: EventBus,
    project: Project,
    candidate: BugCandidate,
    repro: ReproTest,
    safe_path: str,
    *,
    asserts_covered_behavior_change: bool,
) -> ReproResult:
    """The genuine-failure branch: pin + reproduce, or hold for human review."""
    if asserts_covered_behavior_change:
        # A genuine failure, but the claim asserts a behaviour change in already-covered code with
        # no contradicting existing test: it may be a disagreement with intended behaviour rather
        # than a defect. Route to a human instead of auto-advancing toward a fix.
        reason = (
            "repro failed on the unfixed code but asserts a behaviour change in already-covered "
            "code with no contradicting existing test — needs human review"
        )
        declined = await repo.transition_bug_status(
            db, candidate.id, BugStatus.declined_needs_human, decline_reason=reason
        )
        await bus.emit(
            type=EventType.bug_declined,
            project_id=project.id,
            payload=_event_payload(declined, reason=reason),
        )
        return ReproResult(outcome=ReproOutcome.declined, candidate=declined)

    # Pin the proven test (bf-integrity-repro-pin) THEN advance the status. The artifact write and
    # the guarded transition are deliberately separate calls — see set_repro_artifacts — so each is
    # independently auditable. The hash is taken over the exact body that was written and proven,
    # so a later as-merged re-verification can detect any tampering with the pinned test.
    body = repro.body
    await repo.set_repro_artifacts(
        db, candidate.id, path=safe_path, body=body, hash=_repro_hash(body)
    )
    reproduced = await repo.transition_bug_status(db, candidate.id, BugStatus.reproduced)
    await bus.emit(
        type=EventType.bug_reproduced,
        project_id=project.id,
        payload=_event_payload(reproduced),
    )
    return ReproResult(outcome=ReproOutcome.reproduced, candidate=reproduced)


async def _run_with_infra_retry(
    worktree: Path,
    command: str | None,
    timeout_seconds: int,
    cancel_event: asyncio.Event | None = None,
    sandbox: SandboxSpec | None = None,
) -> GateResult:
    """Run the repro gate, retrying once on an infra outcome (ENG-7 mirror), in *sandbox* when
    given (the project's agents include an opencode one).

    A single transient toolchain hiccup (a timeout, a momentarily missing command) must not be
    read as "couldn't reproduce", so an infra outcome buys exactly one retry before the caller
    treats it as inconclusive. Once *cancel_event* is set the running command is stopped and no
    retry starts.
    """
    gate = await run_tests(
        worktree,
        command,
        timeout_seconds=timeout_seconds,
        cancel_event=cancel_event,
        sandbox=sandbox,
    )
    cancelled = cancel_event is not None and cancel_event.is_set()
    if gate.outcome in _INFRA_OUTCOMES and not cancelled:
        gate = await run_tests(
            worktree,
            command,
            timeout_seconds=timeout_seconds,
            cancel_event=cancel_event,
            sandbox=sandbox,
        )
    return gate


def _write_repro(worktree: Path, safe_path: str, body: str) -> bool:
    """Write the test body into the worktree's tests tree at ``safe_path``, or refuse if it escapes.

    ``safe_path`` already passed the lexical bf-repro-pathguard, but this is the WRITER, so the
    target is RE-RESOLVED on disk through :func:`resolve_repro_test_path` (the realpath confinement
    that also catches a symlink escape, mirroring :func:`check_grounding`) before any byte is
    written — a path resolving outside ``worktree/tests`` is refused rather than written through.
    """
    target = resolve_repro_test_path(worktree, safe_path)
    if target is None:
        return False
    markers = package_markers(worktree, safe_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    for marker in markers:
        (worktree / marker).touch()
    target.write_text(body, encoding="utf-8")
    return True


def package_markers(root: Path, rel_path: str) -> list[str]:
    """The ``__init__.py`` files the new folders of the test at *rel_path* need under *root*.

    When the test goes into folders that do not exist yet and the nearest existing one is a
    package (has an ``__init__.py``, as ``tests/`` often is), each new folder must be one too:
    otherwise pytest imports the test by its own folder (rootdir insertion), the project's code
    is not importable from there and a plain ``pytest`` fails to collect it (``python -m pytest``,
    which also puts the working folder on the path, hides it). Else nothing.
    """
    folders = PurePosixPath(rel_path).parts[:-1]
    existing = 0
    while existing < len(folders) and root.joinpath(*folders[: existing + 1]).is_dir():
        existing += 1
    if existing in (0, len(folders)):
        return []
    if not root.joinpath(*folders[:existing], "__init__.py").is_file():
        return []
    return [
        "/".join(folders[: depth + 1]) + "/__init__.py" for depth in range(existing, len(folders))
    ]


def _repro_hash(body: str) -> str:
    """SHA-256 of the proven test body — the *bf-integrity-repro-pin*."""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _event_payload(candidate: BugCandidate, *, reason: str | None = None) -> dict[str, Any]:
    """Local-only event payload: candidate identity, status, and the pinned test path/hash.

    Deliberately carries the test PATH and HASH but never the body — see this module's SECRETS
    HYGIENE note. ``repro_test_*`` are ``None`` for the dismissed/declined paths (no pin stored).
    """
    payload: dict[str, Any] = {
        "candidate_id": candidate.id,
        "fingerprint": candidate.fingerprint,
        "region": candidate.region,
        "file": candidate.file,
        "symbol": candidate.symbol,
        "status": candidate.status.value,
        "repro_test_path": candidate.repro_test_path,
        "repro_test_hash": candidate.repro_test_hash,
    }
    if reason is not None:
        payload["reason"] = reason
    return payload


async def _cancelled(bus: EventBus, project: Project, candidate: BugCandidate) -> ReproResult:
    """The result of a gate stopped by its cancel event: inconclusive, the candidate unchanged."""
    await _log(bus, project.id, candidate, "gate", "repro gate cancelled")
    return ReproResult(outcome=ReproOutcome.infra, candidate=candidate)


async def _log(
    bus: EventBus, project_id: str, candidate: BugCandidate, stage: str, message: str
) -> None:
    """Emit a local ``log`` event for an inconclusive/refused gate (no bug-state change)."""
    await bus.emit(
        type=EventType.log,
        project_id=project_id,
        payload={"stage": f"repro/{stage}", "message": message, "candidate_id": candidate.id},
    )
