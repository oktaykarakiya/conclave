"""Shared pytest fixtures."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from conclave.config import models
from conclave.db import Database


@pytest.fixture(autouse=True)
def _no_host_opencode(monkeypatch: pytest.MonkeyPatch) -> None:
    """opencode is not installed on the test "host" unless a test installs a fake one: an
    opencode on the machine's PATH must not change what the tests see."""
    monkeypatch.setenv("CONCLAVE_OPENCODE_BIN", "/nonexistent/conclave-test/opencode")


# Claude Code workers run on the host in this suite unless a test turns the worker sandbox on
# (``execution.sandbox_claude_code``, built-in on): the FakeProvider stands in for them, and a test
# project's setup and test commands run as they did before the sandbox. Set before the test
# modules are collected too, so a config they build at import sees the same built-in. A test of
# the sandbox sets the setting in its config, or patches this built-in back on.
models.SANDBOX_CLAUDE_CODE_BUILTIN = False


@pytest.fixture(autouse=True)
def _claude_code_on_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts with Claude Code on the host (a hot reload of ``conclave.config.models``
    in an earlier test restores the shipped built-in)."""
    monkeypatch.setattr(models, "SANDBOX_CLAUDE_CODE_BUILTIN", False)


@pytest_asyncio.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(tmp_path / "conclave.db")
    await database.connect()
    try:
        yield database
    finally:
        await database.close()
