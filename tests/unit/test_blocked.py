"""The developer's BLOCKED line (engine/blocked.py): which lines count, and the reason kept."""

from __future__ import annotations

import pytest

from conclave.agents import DEFAULT_PERSONAS
from conclave.engine.blocked import REASON_MAX_CHARS, find_blocked
from conclave.engine.orchestrator import (
    _ATTEMPT_REASON_CHARS,
    _BLOCKED_PREFIX,
    _BLOCKED_REASON_CHARS,
    _MISSING_INPUT_RULE,
    _build_developer_prompt,
)

_WHY = "the rate table /srv/finance/rates.csv is not readable; looked in /srv/finance and $HOME"


@pytest.mark.parametrize(
    "line",
    [
        f"BLOCKED: {_WHY}",
        f"   BLOCKED: {_WHY}",
        f"- BLOCKED: {_WHY}",
        f"* BLOCKED: {_WHY}",
        f"+ BLOCKED: {_WHY}",
        f"1. BLOCKED: {_WHY}",
        f"> BLOCKED: {_WHY}",
        f"> - BLOCKED: {_WHY}",
        f"## BLOCKED: {_WHY}",
        f"**BLOCKED:** {_WHY}",
        f"**BLOCKED**: {_WHY}",
        f"**BLOCKED: {_WHY}**",
        f"__BLOCKED:__ {_WHY}",
        f"*BLOCKED:* {_WHY}",
        f"`BLOCKED:` {_WHY}",
        f"`BLOCKED`: {_WHY}",
        f"- **BLOCKED:** {_WHY}",
        f"BLOCKED:   {_WHY}   ",
    ],
)
def test_a_blocked_line_gives_its_reason(line: str) -> None:
    text = f"I searched the sandbox.\n\n{line}\n"
    assert find_blocked(text) == _WHY


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Implemented the change; the gate is green.",
        "The task is not blocked: every input was in the repository.",
        "Nothing BLOCKED: me here, all inputs were present.",
        "Status: BLOCKED: no, everything was available.",
        "Blocked: the rate table is missing",  # not uppercase
        "blocked: the rate table is missing",
        "UNBLOCKED: the rate table was found",
        "BLOCKEDNESS: none",
        "BLOCKED the rate table is missing",  # no colon
        "BLOCKED:",
        "BLOCKED:   ",
        "**BLOCKED:**",
        "**BLOCKED:** **",
        "BLOCKED: none",
        "BLOCKED: None.",
        "- BLOCKED: n/a",
        "BLOCKED: <what is missing; where you looked>",
        "```\nBLOCKED: an example line inside a fence\n```",
        "~~~text\nBLOCKED: an example in a tilde fence\n~~~",
        "  ```python\n  # BLOCKED: in an indented fence\n  BLOCKED: x\n  ```",
        "> ```\n> BLOCKED: in a quoted fence\n> ```",
        "````\n```\nBLOCKED: a shorter fence does not close the block\n```\n````",
        "```\nunclosed fence\nBLOCKED: still inside it",
    ],
)
def test_other_mentions_do_not_count(text: str) -> None:
    assert find_blocked(text) is None


def test_the_last_blocked_line_wins() -> None:
    text = "BLOCKED: the first thing\nmore work\n- BLOCKED: the second thing\nThanks."
    assert find_blocked(text) == "the second thing"


def test_a_line_after_a_closed_fence_counts() -> None:
    text = "```\nBLOCKED: an example\n```\nBLOCKED: the real reason"
    assert find_blocked(text) == "the real reason"


def test_an_inline_code_line_is_not_a_fence() -> None:
    # Backticks in a backtick fence's info string make it inline code, not a fence opening.
    text = "```BLOCKED: inline``` was shown\nBLOCKED: the real reason"
    assert find_blocked(text) == "the real reason"


def test_the_reason_is_put_on_one_line_and_bounded_with_a_marker() -> None:
    assert find_blocked("BLOCKED: a   b\tc") == "a b c"
    long = "x" * (REASON_MAX_CHARS + 50)
    cut = find_blocked(f"BLOCKED: {long}")
    assert cut is not None
    assert len(cut) == REASON_MAX_CHARS and cut.endswith("...")
    assert find_blocked(f"BLOCKED: {long}", limit=40) == "x" * 37 + "..."
    exact = "y" * REASON_MAX_CHARS
    assert find_blocked(f"BLOCKED: {exact}") == exact


def test_the_orchestrators_bound_keeps_the_whole_reason_in_the_attempt_reason() -> None:
    # attempt.failed's reason (and the summary's "last:") holds the prefix and the whole reason.
    assert len(_BLOCKED_PREFIX) + _BLOCKED_REASON_CHARS <= _ATTEMPT_REASON_CHARS


def test_the_developer_is_told_how_to_stop_blocked() -> None:
    _, persona = DEFAULT_PERSONAS["developer"]
    assert "BLOCKED: <what is missing; where you looked>" in persona
    assert "non-interactive run is no reason to guess" in persona
    prompt = _build_developer_prompt("add the surcharge rates", test_command="pytest -q")
    # The persona a database seeded before the rule lacks it: every developer prompt repeats it,
    # on one line.
    assert _MISSING_INPUT_RULE in prompt
    assert "\n" not in _MISSING_INPUT_RULE
    assert "BLOCKED: <what is missing; where you looked>" in _MISSING_INPUT_RULE
    # The rule asks for the line only inside a sentence: neither text is read as blocked.
    assert find_blocked(persona) is None
    assert find_blocked(prompt) is None
