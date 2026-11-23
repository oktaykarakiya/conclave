"""Reasoning effort per dispatch: an unset effort means auto, an unsupported one is clamped.

``AgentSettings.effort`` of ``None`` is "auto", resolved for the engine that runs the model. On
Claude Code that is ``xhigh``: its CLI accepts low, medium, high, xhigh and max, and ``max`` is
never the automatic choice. An explicit level the engine does not support is clamped to the
nearest supported level instead of failing the dispatch. :func:`choose_effort` is the pure rule;
the router's ``resolve_dispatch_effort`` applies it per dispatch.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Effort

# Every level an engine may report, lowest first. The distance between two levels decides
# which supported level replaces an unsupported one.
EFFORT_SCALE: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_RANK = {level: rank for rank, level in enumerate(EFFORT_SCALE)}
# The levels auto may pick: the configurable ones, so never none or minimal.
_AUTO_LEVELS: tuple[str, ...] = tuple(e.value for e in Effort)

CLAUDE_CODE_EFFORTS: frozenset[str] = frozenset(_AUTO_LEVELS)
CLAUDE_CODE_AUTO_EFFORT: str = Effort.xhigh.value


@dataclass(frozen=True)
class EffortChoice:
    """The effort a dispatch asked for (``None`` = auto) and the one it runs with."""

    requested: str | None
    used: str | None

    @property
    def clamped(self) -> bool:
        """An explicit level was replaced because the model does not support it."""
        return self.requested is not None and self.used != self.requested


def choose_effort(
    requested: str | None, supported: frozenset[str] | None, *, auto: str | None = None
) -> EffortChoice:
    """Pick the effort for one dispatch (pure).

    *supported* is the set of levels the model accepts, or ``None`` when that is unknown. Auto
    (*requested* ``None``) uses *auto* when given, else the highest supported configurable
    level, else no level. An explicit level is kept when support is unknown, when it is
    supported, or when it is not on :data:`EFFORT_SCALE` (a custom variant). Otherwise it is
    clamped to the nearest supported level on the scale (the lower one on a tie), or to no level
    when the model supports none.
    """
    if requested is None:
        if auto is not None:
            return EffortChoice(None, auto)
        levels = [level for level in _AUTO_LEVELS if supported and level in supported]
        return EffortChoice(None, levels[-1] if levels else None)
    if supported is None or requested in supported or requested not in _RANK:
        return EffortChoice(requested, requested)
    candidates = [level for level in EFFORT_SCALE if level in supported]
    if not candidates:
        return EffortChoice(requested, None)
    want = _RANK[requested]
    used = min(candidates, key=lambda level: (abs(_RANK[level] - want), _RANK[level]))
    return EffortChoice(requested, used)
