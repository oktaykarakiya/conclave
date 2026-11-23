"""The daemon's start-up clean-up of what the removed opencode engine left outside the database.

Claude Code is Conclave's only engine; migration 15 cleaned the stored settings that named
opencode. Two things outlived it: ``$CONCLAVE_HOME/opencode-homes``, Conclave's copies of the
operator's opencode credentials (with each model provider's opencode sessions and config), which
:func:`remove_opencode_homes` deletes, and the environment variables that configured the engine,
which nothing reads any more, so :func:`warn_unused_env` names them.
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Mapping
from pathlib import Path

logger = logging.getLogger("conclave.startup_cleanup")

# Conclave's opencode folders, one per model provider, under the daemon's home.
OPENCODE_HOMES = "opencode-homes"
# The variables that configured the opencode engine: its default-engine switch and its binary.
UNUSED_ENV = ("CONCLAVE_ENGINE", "CONCLAVE_OPENCODE_BIN")


def remove_opencode_homes(home: Path) -> bool:
    """Delete ``<home>/opencode-homes`` when it exists; return whether it was deleted.

    No symlink is followed out of *home*: a symlink of that name is removed itself, and the
    folder's tree is deleted without following the symlinks in it. A failure is logged, never
    raised, so the daemon starts all the same.
    """
    path = home / OPENCODE_HOMES
    try:
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            return False
    except OSError:
        logger.warning("could not delete %s", path, exc_info=True)
        return False
    logger.info("deleted %s: Conclave's copies of opencode credentials, no longer used", path)
    return True


def warn_unused_env(env: Mapping[str, str]) -> list[str]:
    """The variables of :data:`UNUSED_ENV` that *env* sets, named in one warning when any is."""
    unused = [name for name in UNUSED_ENV if name in env]
    if unused:
        plural = len(unused) > 1
        logger.warning(
            "unused environment variable%s %s: Claude Code is the only engine (models are "
            "claude-code/<model>), so nothing reads %s",
            "s" if plural else "",
            ", ".join(unused),
            "them" if plural else "it",
        )
    return unused


def run_startup_cleanup(home: Path, env: Mapping[str, str]) -> None:
    """The clean-up of one daemon start in *home* with the environment *env*: the warning
    (:func:`warn_unused_env`), then the folder (:func:`remove_opencode_homes`). Blocking file
    I/O, so the daemon runs it in a worker thread."""
    warn_unused_env(env)
    remove_opencode_homes(home)
