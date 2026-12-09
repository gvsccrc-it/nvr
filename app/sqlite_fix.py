"""Whether the SQLite this process loaded has the fix for the "WAL-reset bug" (#455).

SQLite 3.7.0 to 3.51.2 can lose committed pages of a database in write-ahead-log mode when two connections write or checkpoint at the same
instant: a checkpoint that starts just as another connection resets the log marks part of the new log as already copied, and a later
checkpoint skips it. The file then has pages from before a change that the rest of it relies on: zero-filled pages, a table's page holding
another table's rows, indexes out of step. The NVR's workers are several processes writing one database all day, which is the pattern
the bug needs, and the reporting site's database kept losing writes in just this way on SQLite 3.46.1 (Debian 13's); that the bug was the
cause there is likely and not proven. It is fixed in 3.51.3, and in 3.50.7 and 3.44.6 on their own branches (https://sqlite.org/wal.html, section 11).

The container image builds its own SQLite for this reason (the ``sqlite`` stage of the Dockerfile). An installation run some other way uses
whatever SQLite its Python was built against, so the supervisor says at every start which one that is."""
from __future__ import annotations

import logging
import sqlite3

logger = logging.getLogger("nvr.database")

FIXED_IN = (3, 51, 3)
BACKPORTS = {(3, 50): (3, 50, 7), (3, 44): (3, 44, 6)}  # The fix on an older branch: that branch's releases from this one on


def has_fix(version: tuple[int, ...]) -> bool:
    version = tuple(version[:3])
    if version >= FIXED_IN:
        return True
    backport = BACKPORTS.get(version[:2])
    return backport is not None and version >= backport


def log_at_startup(version: tuple[int, ...] | None = None) -> bool:
    """One line naming the SQLite in use; an error when it can damage the database. Returns whether it has the fix."""
    version = tuple(sqlite3.sqlite_version_info if version is None else version)
    text = ".".join(str(part) for part in version)
    if has_fix(version):
        logger.info("SQLite %s", text)
        return True
    logger.error("SQLITE %s CAN DAMAGE THE DATABASE: it has the WAL-reset bug, which loses saved changes when several workers write at once. "
                 "It is fixed in SQLite 3.51.3 and later. Use the NVR's own container image, which carries a fixed SQLite, or a Python built against one. "
                 "See docs/database-recovery.md.", text)
    return False
