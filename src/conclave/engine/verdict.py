"""Verdict parsing and evidence grounding (ported from team-ai).

``parse_verdict`` extracts a structured verdict from agent output (JSON block, with a
legacy ``VERDICT: …`` string fallback). ``check_grounding`` is the anti-hallucination
core: a non-PASS verdict whose cited evidence does not exist in the task's diff *and*
on disk (within the task worktree) is downgraded to ``unknown`` so the loop never
thrashes on a phantom finding. ``decline`` (the bug-fixer's "do not auto-fix") is
grounded exactly like ``fail``/``block``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

_JSON_BLOCK = re.compile(
    r"```(?:json)?\s*(\{(?:[^`]|`(?!``))*?\"verdict\"\s*:[^`]*?\})\s*```",
    re.DOTALL | re.IGNORECASE,
)
_VERDICT_STRING = re.compile(r"VERDICT: (PASS|DECLINE|BLOCK|FAIL)")
_VALID = {"pass", "fail", "block", "decline"}
_GROUNDABLE = {"fail", "block", "decline"}


class ParsedVerdict(BaseModel):
    verdict: str = "unknown"
    reason: str = ""
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    source: str = "none"  # "json" | "string" | "none"
    raw: str = ""


def _build_parsed_verdict(data: dict[str, Any], raw_str: str) -> ParsedVerdict:
    verdict = str(data.get("verdict", "unknown")).strip().lower()
    if verdict not in _VALID:
        verdict = "unknown"
    evidence = data.get("evidence") or []
    if not isinstance(evidence, list):
        evidence = []
    return ParsedVerdict(
        verdict=verdict,
        reason=str(data.get("reason", "")).strip(),
        evidence=evidence,
        source="json",
        raw=raw_str,
    )


def parse_verdict(log_text: str) -> ParsedVerdict:
    """Extract a structured verdict from agent log output.

    The verdict contract asks every reviewer to END its reply with its verdict block, so within
    each form (a fenced JSON block, then a bare JSON object, then a legacy ``VERDICT: …`` string)
    the last one counts: an earlier one (the format example echoed back, a draft) never decides.
    """
    for match in reversed(list(_JSON_BLOCK.finditer(log_text))):
        try:
            data = json.loads(match.group(1))
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            return _build_parsed_verdict(data, match.group(0))

    if '"verdict"' in log_text.lower():
        decoder = json.JSONDecoder()
        last: tuple[dict[str, Any], str] | None = None
        idx = 0
        while (idx := log_text.find("{", idx)) != -1:
            try:
                # Decoded in place: *end* is an index into log_text, which is never copied.
                obj, end = decoder.raw_decode(log_text, idx)
            except (json.JSONDecodeError, ValueError):
                idx += 1
                continue
            if isinstance(obj, dict) and "verdict" in obj:
                last = (obj, log_text[idx:end])
                idx = end  # its nested objects are part of it, not later verdicts
            else:
                idx += 1
        if last is not None:
            return _build_parsed_verdict(*last)

    strings = list(_VERDICT_STRING.finditer(log_text.upper()))
    if strings:
        token = strings[-1].group(1)
        if token == "PASS":
            return ParsedVerdict(verdict="pass", source="string", raw="VERDICT: PASS")
        parts = re.split(r"VERDICT:", log_text, flags=re.IGNORECASE)
        tail = parts[-1].strip() if len(parts) > 1 else "Issues found"
        return ParsedVerdict(
            verdict=token.lower(), reason=tail, source="string", raw=f"VERDICT: {token}"
        )
    return ParsedVerdict()


def check_grounding(
    verdict: ParsedVerdict,
    current_diff: str,
    worktree: Path,
    *,
    developer_ran: bool = False,
) -> tuple[ParsedVerdict, list[str]]:
    """Verify a non-PASS verdict's evidence references code in this task's diff and on disk.

    Returns the (possibly downgraded) verdict plus a list of grounding warnings. When the
    agent supplied structured evidence but none of it is grounded, the verdict is demoted
    to ``unknown`` so the orchestrator does not loop on a hallucinated finding.

    *developer_ran* and the change is empty (the developer changed nothing): a non-PASS verdict
    stands as given. Its finding is what is missing, which no diff can show, and that nothing
    was built is a fact, not a phantom; demoting it would let every empty change pass.
    """
    warnings: list[str] = []

    if verdict.verdict not in _GROUNDABLE:
        return verdict, warnings
    if developer_ran and not current_diff.strip():
        warnings.append(
            "grounding: the developer changed nothing, so this verdict on the missing change "
            "stands without diff evidence"
        )
        return verdict, warnings
    if verdict.source != "json":
        # String-source verdicts carry no structured evidence; nothing to ground.
        return verdict, warnings
    if not verdict.evidence:
        warnings.append("grounding: non-PASS verdict with no structured evidence — cannot verify")
        return verdict, warnings

    grounded = 0
    for item in verdict.evidence:
        if not isinstance(item, dict):
            warnings.append(f"grounding: malformed evidence entry: {item!r}")
            continue
        file = item.get("file")
        if not file or not isinstance(file, str):
            warnings.append(f"grounding: evidence missing file: {item}")
            continue
        if file not in current_diff:
            warnings.append(f"grounding: evidence file {file!r} not in this task's diff")
            continue
        # Resolve the evidence path safely before checking on-disk existence.
        # A crafted evidence path with '..' or an absolute path can escape the
        # worktree — reject those outright so grounding never reads outside the
        # task's sandbox.
        resolved = (worktree / file).resolve()
        if not resolved.is_relative_to(worktree.resolve()):
            warnings.append(
                f"grounding: evidence file {file!r} resolves outside the worktree — rejected"
            )
            continue
        if not resolved.is_file():
            warnings.append(f"grounding: evidence file {file!r} does not exist on disk")
            continue
        grounded += 1

    if grounded == 0:
        warnings.append(
            f"grounding: 0/{len(verdict.evidence)} evidence items verified — "
            "downgrading verdict to 'unknown'"
        )
        reason = (verdict.reason + " [DOWNGRADED: no grounded evidence]").strip()
        return verdict.model_copy(update={"verdict": "unknown", "reason": reason}), warnings

    return verdict, warnings
