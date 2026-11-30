"""Shared pytest fixtures."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from conclave.db import Database


@pytest.fixture(autouse=True)
def _no_host_opencode(monkeypatch: pytest.MonkeyPatch) -> None:
    """opencode is not installed on the test "host" unless a test installs a fake one: an
    opencode on the machine's PATH must not change what the tests see."""
    monkeypatch.setenv("CONCLAVE_OPENCODE_BIN", "/nonexistent/conclave-test/opencode")


@pytest_asyncio.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(tmp_path / "conclave.db")
    await database.connect()
    try:
        yield database
    finally:
        await database.close()
