"""The daemon start deletes what the first opencode engine left behind, and names its switch.

``$CONCLAVE_HOME/opencode-homes`` (that engine's copies of opencode credentials) is deleted at
each daemon start, without following a symlink out of the home. ``CONCLAVE_ENGINE`` is no longer
read: when it is set, the start logs one warning naming it and goes on. ``CONCLAVE_OPENCODE_BIN``
picks the opencode binary again, so it warns of nothing. Deterministic: temporary folders, the
FakeProvider.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fake_provider import FakeProvider

from conclave.db import Database
from conclave.db import repositories as repo
from conclave.runtime import Daemon
from conclave.startup_cleanup import remove_opencode_homes, warn_unused_env

_LOGGER = "conclave.startup_cleanup"
_UNUSED = ("CONCLAVE_ENGINE",)


@pytest.fixture(autouse=True)
def _no_unused_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # The daemon that runs this suite may itself have them set.
    for name in _UNUSED:
        monkeypatch.delenv(name, raising=False)


def _homes_with_credentials(home: Path) -> Path:
    homes = home / "opencode-homes"
    for provider in ("deepseek", ".discovery"):
        data = homes / provider / "data"
        data.mkdir(parents=True)
        (data / "auth.json").write_text('{"deepseek": {"type": "api", "key": "k"}}')
    (homes / "deepseek" / "data" / "auth.json").chmod(0o600)
    return homes


def _records(caplog: pytest.LogCaptureFixture, level: int) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == _LOGGER and r.levelno == level]


async def test_daemon_start_deletes_the_folder_and_starts_normally(
    db: Database, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    home = tmp_path / "home"
    homes = _homes_with_credentials(home)
    (home / "conclave.keep").write_text("kept")
    project = await repo.create_project(
        db, name="p", path=str(tmp_path / "repo"), default_branch="main"
    )
    daemon = Daemon(db, home, FakeProvider())
    caplog.set_level(logging.INFO, logger=_LOGGER)
    try:
        await daemon.start()

        assert not homes.exists()
        assert (home / "conclave.keep").read_text() == "kept"  # nothing else in the home
        (info,) = _records(caplog, logging.INFO)
        assert str(homes) in info.getMessage()
        assert _records(caplog, logging.WARNING) == []
        assert project.id in daemon._workers  # the start went on as before
    finally:
        await daemon.shutdown()


async def test_a_daemon_without_the_folder_logs_nothing(
    db: Database, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    daemon = Daemon(db, tmp_path / "home", FakeProvider(), workers_enabled=False)

    await daemon.start()

    assert [r for r in caplog.records if r.name == _LOGGER] == []


def test_a_symlinked_folder_is_unlinked_and_its_target_kept(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    outside = _homes_with_credentials(tmp_path / "elsewhere")
    (home / "opencode-homes").symlink_to(outside, target_is_directory=True)

    assert remove_opencode_homes(home) is True

    assert not (home / "opencode-homes").exists() and not (home / "opencode-homes").is_symlink()
    assert (outside / "deepseek" / "data" / "auth.json").is_file()  # never followed out


def test_symlinks_inside_the_folder_are_not_followed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    homes = _homes_with_credentials(home)
    outside = tmp_path / "operator-config"
    outside.mkdir()
    (outside / "opencode.json").write_text("{}")
    (homes / "deepseek" / "config").symlink_to(outside, target_is_directory=True)
    (homes / "deepseek" / "data" / "linked.json").symlink_to(outside / "opencode.json")

    assert remove_opencode_homes(home) is True

    assert not homes.exists()
    assert (outside / "opencode.json").read_text() == "{}"


def test_a_file_of_that_name_is_deleted_and_nothing_else_is_touched(tmp_path: Path) -> None:
    (tmp_path / "opencode-homes").write_text("stray")
    (tmp_path / "conclave.db-like").write_text("kept")

    assert remove_opencode_homes(tmp_path) is True
    assert not (tmp_path / "opencode-homes").exists()
    assert (tmp_path / "conclave.db-like").read_text() == "kept"
    assert remove_opencode_homes(tmp_path) is False  # nothing left to delete


def test_a_failed_deletion_is_logged_and_never_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _homes_with_credentials(tmp_path)

    def refuse(path: object) -> None:
        raise PermissionError("read-only file system")

    monkeypatch.setattr("conclave.startup_cleanup.shutil.rmtree", refuse)

    assert remove_opencode_homes(tmp_path) is False
    (warning,) = _records(caplog, logging.WARNING)
    assert "opencode-homes" in warning.getMessage()


@pytest.mark.parametrize("names", [_UNUSED], ids=["engine"])
async def test_an_unused_variable_logs_one_warning_and_the_daemon_starts(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    names: tuple[str, ...],
) -> None:
    for name in names:
        monkeypatch.setenv(name, "opencode")
    project = await repo.create_project(
        db, name="p", path=str(tmp_path / "repo"), default_branch="main"
    )
    daemon = Daemon(db, tmp_path / "home", FakeProvider())
    try:
        await daemon.start()

        (warning,) = _records(caplog, logging.WARNING)
        message = warning.getMessage()
        for name in _UNUSED:
            assert (name in message) is (name in names), message
        assert "unused" in message
        assert project.id in daemon._workers
    finally:
        await daemon.shutdown()


def test_no_variable_set_means_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    env = {
        "CONCLAVE_CLAUDE_BIN": "/usr/bin/claude",
        "CONCLAVE_OPENCODE_BIN": "/opt/opencode",  # read again: it picks the opencode binary
        "HOME": "/h",
    }
    assert warn_unused_env(env) == []
    assert _records(caplog, logging.WARNING) == []
