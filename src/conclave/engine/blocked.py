"""A developer's sanctioned stop: the ``BLOCKED: <reason>`` line that ends its answer.

When a task needs something the developer cannot get in its worktree or sandbox (a file or
folder, a credential, a service, a value or decision only the requester has), or contradicts
itself, the developer persona tells it to stop and end its answer with one line
``BLOCKED: <what is missing; where it looked>`` instead of inventing what is missing. The
orchestrator then fails the attempt (and, without an operator steer to supply the input, the
task) with that reason. Pure: no I/O.
"""

from __future__ import annotations

import re

# The longest reason kept; a longer one is cut with a visible "..." marker.
REASON_MAX_CHARS = 500

# What may come before BLOCKED on its line: indentation, blockquote markers, then one list
# bullet, ordered-list number or heading marker.
_PREFIX = re.compile(r"[ \t]*(?:>[ \t]*)*(?:(?:[-*+]|\d{1,3}[.)]|#{1,6})[ \t]+)?")
# BLOCKED, exactly uppercase, with markdown emphasis or backticks around it or its colon
# (`**BLOCKED:**`, `**BLOCKED**:`, `` `BLOCKED:` ``), then the reason.
_BLOCKED = re.compile(
    r"(?P<open>[*_`]{0,3})BLOCKED(?P<mid>[*_`]{0,3}):(?P<close>[*_`]{0,3})(?P<reason>.*)"
)
# A fence line: its indentation and blockquote markers, then three or more backticks or tildes.
_FENCE = re.compile(r"[ \t]*(?:>[ \t]*)*(?P<fence>`{3,}|~{3,})(?P<info>.*)")
# Reasons that say nothing is missing (a model filling the line in on a run that did not stop),
# compared lowercased, without trailing punctuation.
_NOT_A_REASON = frozenset(
    {"none", "no", "n/a", "na", "nothing", "nil", "null", "false", "-", "—",
     "<what is missing; where you looked>"}
)
_EMPHASIS = "*_` "


def find_blocked(text: str, *, limit: int = REASON_MAX_CHARS) -> str | None:
    """The reason of the last ``BLOCKED: <reason>`` line of *text*, else ``None``.

    A line counts when ``BLOCKED`` (exactly uppercase) starts it, after optional indentation,
    blockquote ``>`` markers and one list bullet, ordered-list number or heading marker, with
    optional markdown emphasis or backticks around ``BLOCKED`` or its colon, and a non-empty
    reason follows the colon. A line inside a fenced code block, ``BLOCKED`` within a sentence
    ("not blocked", "is BLOCKED: ...") and a reason that says nothing is missing (``none``,
    ``n/a``) do not count. The reason is put on one line and cut to *limit* characters, ending
    in ``...`` when cut.
    """
    found: str | None = None
    fence: str | None = None  # the open fence's marker while inside a fenced block
    for line in text.splitlines():
        fenced = _FENCE.fullmatch(line)
        if fence is not None:
            if fenced is not None and _closes(fence, fenced.group("fence"), fenced.group("info")):
                fence = None
            continue
        if fenced is not None and not (
            fenced.group("fence")[0] == "`" and "`" in fenced.group("info")
        ):
            fence = fenced.group("fence")
            continue
        reason = _reason(line)
        if reason is not None:
            found = reason
    if found is None:
        return None
    return found if len(found) <= limit else found[: max(0, limit - 3)] + "..."


def _closes(opening: str, marker: str, info: str) -> bool:
    """Whether a fence line of *marker* with *info* after it closes the block *opening* began:
    the same character, at least as many, nothing after it."""
    return marker[0] == opening[0] and len(marker) >= len(opening) and not info.strip()


def _reason(line: str) -> str | None:
    """The reason when *line* is a BLOCKED line (outside any fence), else ``None``."""
    prefix = _PREFIX.match(line)
    start = prefix.end() if prefix is not None else 0
    match = _BLOCKED.match(line, start)
    if match is None:
        return None
    reason = match.group("reason").strip()
    opening = match.group("open")
    # `**BLOCKED: reason**`: the emphasis opened before BLOCKED closes after the reason.
    if opening and not match.group("mid") and not match.group("close"):
        closing = opening[::-1]
        if reason.endswith(closing):
            reason = reason[: -len(closing)]
    reason = " ".join(reason.split())
    if not reason.strip(_EMPHASIS):
        return None
    if reason.lower().rstrip(".!;:") in _NOT_A_REASON:
        return None
    return reason
