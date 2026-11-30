"""Provider seam: the Claude Code and opencode CLI engines, the worker sandbox, dispatch
profiles, effort, and the usage-limit wait shared by every dispatch."""

from __future__ import annotations

from .base import AgentResult, OnChunk, Provider, QuotaExhausted
from .claude_cli import ClaudeCliProvider
from .effort import EffortChoice
from .opencode_cli import OpencodeCliProvider
from .profiles import Invocation, OpencodeTarget, ResolvedProfile, build_invocation
from .quota import (
    CONTINUATION_PROMPT,
    QuotaGate,
    QuotaListener,
    QuotaWait,
    WaitTracker,
    dispatch_with_quota,
    quota_key,
)
from .router import (
    Engine,
    EngineRouter,
    engine_status,
    resolve_dispatch_effort,
    resolve_engine,
)

__all__ = [
    "CONTINUATION_PROMPT",
    "AgentResult",
    "ClaudeCliProvider",
    "EffortChoice",
    "Engine",
    "EngineRouter",
    "Invocation",
    "OnChunk",
    "OpencodeCliProvider",
    "OpencodeTarget",
    "Provider",
    "QuotaExhausted",
    "QuotaGate",
    "QuotaListener",
    "QuotaWait",
    "ResolvedProfile",
    "WaitTracker",
    "build_invocation",
    "dispatch_with_quota",
    "engine_status",
    "quota_key",
    "resolve_dispatch_effort",
    "resolve_engine",
]
