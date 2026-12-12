from __future__ import annotations

from ..config import AgentsPolicy
from ..config.triggers import change_set_from_diff, triggers_match


def get_agent_pipeline(diff: str, policy: AgentsPolicy) -> list[str]:
    """The reviewers of the built-in policy for *diff*: every mandatory one, then each
    conditional one whose triggers (paths the change touches, or its size) match."""
    pipeline = list(policy.mandatory)
    change = change_set_from_diff(diff)
    for agent, conditional in policy.conditional.items():
        if agent in pipeline:
            continue
        if triggers_match(conditional.triggers, change):
            pipeline.append(agent)
    return pipeline
