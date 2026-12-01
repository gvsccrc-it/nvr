"""Room on a disk for a large file the NVR is about to write beside its database or its backups (#683).

One place for the rule that such a file must leave the disk's reserve free (5% of it, at least 256 MB, ``app.data_disk.reserve``): a full
data disk makes SQLite fail every write (#634). Each writer says how much it will write and the least it wants left; ``short`` answers with
what is missing, and the writer words its own refusal. ``usage`` is the one call that reads a disk's size, so a test can stand in for the disk.
"""
from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import data_disk


def usage(folder: Path | str) -> Any:
    """The disk holding ``folder``: ``total``, ``used`` and ``free`` bytes."""
    return shutil.disk_usage(folder)


def megabytes(value: int) -> str:
    return f"{value / (1 << 30):.1f} GB" if value >= 1 << 30 else f"{max(1, value >> 20)} MB"


def database_bytes(database: Path) -> int:
    """The most a copy of the database can take: the file and its write-ahead log."""
    return sum(item.stat().st_size for item in (database, database.with_name(database.name + "-wal")) if item.exists())


def left_free(total: int, least: int) -> int:
    """What must stay free on a disk of ``total`` bytes after a write: its reserve, and never less than ``least``."""
    return max(least, data_disk.reserve(int(total)))


@dataclass(frozen=True)
class Shortfall:
    """Why a write was not started: ``needed`` bytes must be free in ``folder`` (the file and ``kept``, what stays free after it); ``free`` are."""
    folder: Path
    needed: int
    free: int
    kept: int


def short(folder: Path | str, size: int, *, least: int, reserve: bool = True) -> Shortfall | None:
    """None when ``size`` bytes can be written in ``folder`` leaving the disk's reserve (or only ``least``, for a recovery a person runs,
    which a nearly full disk must not stop); otherwise what is missing."""
    disk = usage(folder)
    kept = left_free(disk.total, least) if reserve else least
    needed = size + kept
    return None if disk.free >= needed else Shortfall(Path(folder), needed, int(disk.free), kept)
