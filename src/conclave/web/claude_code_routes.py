"""REST routes of the Claude Code token (Settings → Claude Code login).

Claude Code workers in the worker sandbox (``execution.sandbox_claude_code``) never see the
operator's own login: they log in with a token the operator makes with ``claude setup-token`` and
stores here. It goes in and never comes out: every answer says only whether one is stored and
when it was saved. The check runs one short Claude Code request in a sandbox with it.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..config import ArgMode
from ..config.resolver import resolve_project_config
from ..db import repositories as repo
from ..providers import ClaudeCliProvider, ResolvedProfile
from ..providers.profiles import ClaudeSandbox
from ..providers.router import claude_bin
from ..providers.sandbox import SandboxNetwork, SandboxSpec
from ..runtime import Daemon
from .deps import get_daemon

router = APIRouter(prefix="/api/engines/claude-code", tags=["engines"])

# A token is one line of printable characters without spaces; `claude setup-token` prints one
# that starts with sk-ant-oat. An API key (sk-ant-api…) is another kind of login.
_TOKEN_RE = re.compile(r"[\x21-\x7e]{20,4096}")
_API_KEY_PREFIX = "sk-ant-api"
# The check: one short request on the smallest model, in a sandbox of its own, that runs one shell
# command there, which says whether the commands a worker runs can read the token (Claude Code
# strips it from their environment) without ever printing it.
# The command builds its answer when it runs, so a reply that quotes the command holds neither.
_HIDDEN = "conclave-check-token-hidden"
_VISIBLE = "conclave-check-token-visible"
_CHECK_COMMAND = (
    'echo conclave-check-token-$(if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then echo visible; '
    "else echo hidden; fi)"
)
_CHECK_PROMPT = (
    "Run this exact shell command with the Bash tool, then reply with only its output:\n\n"
    + _CHECK_COMMAND
)
_CHECK_MODEL = "haiku"
_CHECK_TIMEOUT_S = 120
_CHECK_DETAIL_CHARS = 300


class TokenInput(BaseModel):
    """A Claude Code token made by ``claude setup-token``."""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=4096, repr=False)

    @field_validator("token")
    @classmethod
    def _check_token(cls, value: str) -> str:
        token = value.strip()
        if token.startswith(_API_KEY_PREFIX):
            raise ValueError(
                "this is an Anthropic API key, not a Claude Code token: run `claude setup-token` "
                "in a terminal and paste the token it prints"
            )
        if not _TOKEN_RE.fullmatch(token):
            raise ValueError(
                "a Claude Code token is one line of 20 to 4096 characters without spaces: paste "
                "the token `claude setup-token` prints"
            )
        return token


async def _status(daemon: Daemon) -> dict[str, Any]:
    saved_at = await repo.claude_code_token_saved_at(daemon.db)
    return {"has_token": saved_at is not None, "saved_at": saved_at}


@router.get("/token")
async def get_token_status(daemon: Daemon = Depends(get_daemon)) -> dict[str, Any]:
    """Whether a Claude Code token is stored, and when it was saved; never the token."""
    return await _status(daemon)


@router.put("/token")
async def save_token(body: TokenInput, daemon: Daemon = Depends(get_daemon)) -> dict[str, Any]:
    """Store the Claude Code token sandboxed workers log in with, replacing any other."""
    await repo.save_claude_code_token(daemon.db, body.token)
    return await _status(daemon)


@router.delete("/token")
async def delete_token(daemon: Daemon = Depends(get_daemon)) -> dict[str, Any]:
    """Remove the stored Claude Code token (sandboxed Claude Code workers then do not start)."""
    await repo.delete_claude_code_token(daemon.db)
    return await _status(daemon)


def check_sandbox(home: Path, *, network: SandboxNetwork, tool_paths: list[str]) -> SandboxSpec:
    """The sandbox of a token check: one of its own under the daemon's *home*, with the global
    settings' network and tool folders."""
    return SandboxSpec(
        root=home / "engines" / "claude-code" / "check-sandbox",
        tool_paths=tuple(tool_paths),
        network=network,
    )


@router.post("/token/check")
async def check_token(daemon: Daemon = Depends(get_daemon)) -> dict[str, Any]:
    """Run one short Claude Code request in a sandbox with the stored token, which runs one shell
    command there: whether it answers, how long it took, whether the command ran and whether it
    could read the token (``token_hidden``), and the engine's own words when it does not answer."""
    token = await repo.claude_code_token(daemon.db)
    if not token:
        raise HTTPException(status_code=409, detail="no Claude Code token is stored")
    config = await resolve_project_config(daemon.db, None)
    spec = check_sandbox(
        daemon.home,
        network=config.execution.sandbox_network,
        tool_paths=list(config.execution.sandbox_tool_paths),
    )
    folder = spec.root / "work"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    profile = ResolvedProfile(
        name="claude-code",
        arg_mode=ArgMode.flag,
        model=_CHECK_MODEL,
        cli=claude_bin(),
        isolated=True,
        sandbox=ClaudeSandbox(spec=spec, writable=False, token=token),
    )
    started = time.monotonic()
    result = await ClaudeCliProvider().run_agent(
        profile=profile, prompt=_CHECK_PROMPT, timeout_seconds=_CHECK_TIMEOUT_S, cwd=folder
    )
    ms = int((time.monotonic() - started) * 1000)
    if result.ok:
        text = result.text or ""
        hidden: bool | None = None
        if result.tool_breakdown.get("Bash", 0) > 0:  # it ran a command, not just answered
            hidden = False if _VISIBLE in text else True if _HIDDEN in text else None
        return {
            "ok": True,
            "ms": ms,
            "model": result.model_reported,
            "detail": None,
            "ran_command": hidden is not None,
            "token_hidden": hidden,
        }
    detail = (result.error or result.text or "no answer").strip()
    if result.quota is not None:
        detail = f"the token works, but a usage limit holds: {result.quota.message}"
    return {
        "ok": False,
        "ms": ms,
        "model": None,
        "detail": detail[:_CHECK_DETAIL_CHARS],
        "ran_command": False,
        "token_hidden": None,
    }
