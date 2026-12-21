"""The data disk: how full it is, and what the NVR itself keeps on it (#634).

The database lives on a Docker volume on the host's system disk, and so, by default, do the copies made before each upgrade and the
configuration backups. On the reporting site that disk filled to 100%; SQLite then failed every write with "disk I/O error" and the NVR
looked damaged when it was only out of room. Nothing in the NVR said the disk was filling, nor what on it was the NVR's.

This module answers both without shell access:

* ``usage()``: how full the disk holding the database is, against the same limit the site's monitor uses. ``WARN_PERCENT`` (85) is a
  warning, ``FAIL_PERCENT`` (90) a failure. It is one ``statvfs`` call.
* ``report()``: that, plus the NVR's own files on it by kind: the database and its write-ahead log, the copies made before upgrades, files
  a person left from a recovery (``*.damaged``, ``*.salvaged``, ``*.before-restore-*``: listed by name, never removed, so the operator
  decides), backups, temporary work and the rest. Reading the sizes walks the data folder, so the answer is kept for ``CACHE_SECONDS``.
* ``reserve()``: how much must stay free after the NVR makes a large file of its own there (a pre-migration copy or a backup): 5% of the
  disk and never less than 256 MB. A copy that would go below it is refused with a message saying how much is needed where.
* ``watch()``: one log line when the disk crosses a limit, and a reminder each hour while it stays over one. It writes nothing to the
  database, so it still speaks when the disk is full.
* ``full()``: the disk is out of room (under ``FULL_BELOW_BYTES`` free), so a "disk I/O error" from SQLite means that and not damage.
"""
from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

WARN_PERCENT = 85.0  # The system health view warns from here
FAIL_PERCENT = 90.0  # The site's monitor alerts from here; the self-test fails
FULL_BELOW_BYTES = 64 << 20  # Less free than this and SQLite cannot be relied on to write at all
RESERVE_SHARE = 0.05  # Left free after a pre-migration copy or a backup ...
RESERVE_MIN_BYTES = 256 << 20  # ... and never less than this
CACHE_SECONDS = 60.0  # The breakdown walks folders; the status page asks every 15 s
WALK_LIMIT = 200_000  # Files counted in one breakdown at most; a larger folder is reported as "at least"
REMIND_SECONDS = 3600.0
LEFTOVERS_LISTED = 20

# The one list of working folders made beside the database (#683). Each writer takes its names from here, so a folder cannot be made
# that this page does not count as temporary: a backup, a restore and a check of a backup (cleared by ``backup.remove_leftovers``), and a
# standby's sync (``failover.remove_leftovers``). Each holds an unencrypted copy of the database or the configuration while in use.
BACKUP_WORK_PREFIXES = (".backup-", ".restore-", ".verify-")
FAILOVER_WORK_PREFIX = ".failover-"
TEMPORARY_PREFIXES = (*BACKUP_WORK_PREFIXES, FAILOVER_WORK_PREFIX, ".nvr-write-check-", "credentials-")
TEMPORARY_SUFFIXES = (".part", ".partial", "-journal")


def data_folder() -> Path:
    from .store import database_path

    return database_path().parent


def reserve(total: int) -> int:
    """What a pre-migration copy or a backup must leave free on a disk of ``total`` bytes."""
    return max(RESERVE_MIN_BYTES, int(total * RESERVE_SHARE))


def _megabytes(value: int) -> str:
    return f"{value / (1 << 30):.1f} GB" if value >= 1 << 30 else f"{max(0, value) >> 20} MB"


def _state(percent: float) -> str:
    return "critical" if percent >= FAIL_PERCENT else "warning" if percent >= WARN_PERCENT else "ok"


def usage(folder: Path | None = None) -> dict[str, Any]:
    """How full the disk holding ``folder`` (the database's) is. ``state`` is ok, warning, critical or unknown."""
    folder = folder or data_folder()
    try:
        disk = shutil.disk_usage(folder)
    except OSError as error:
        return {"path": str(folder), "total_bytes": None, "free_bytes": None, "used_percent": None, "state": "unknown",
                "warn_percent": WARN_PERCENT, "fail_percent": FAIL_PERCENT, "message": f"The disk holding {folder} could not be read: {error.strerror or error}"}
    # As df counts it: what is used out of what an ordinary user could use (the root-only reserve left out), so the figure matches the monitor's.
    usable = disk.used + disk.free
    percent = round(100.0 * disk.used / usable, 1) if usable > 0 else 0.0
    state = "critical" if disk.free < FULL_BELOW_BYTES else _state(percent)
    return {"path": str(folder), "total_bytes": int(disk.total), "free_bytes": int(disk.free), "used_percent": percent, "state": state,
            "warn_percent": WARN_PERCENT, "fail_percent": FAIL_PERCENT, "message": _message(folder, state, percent, int(disk.free))}


def _message(folder: Path, state: str, percent: float, free: int) -> str:
    where = f"The disk holding the database ({folder})"
    if free < FULL_BELOW_BYTES:
        return (f"{where} is full ({_megabytes(free)} free). The database cannot be written until space is freed; errors such as "
                "\"disk I/O error\" mean this, not that the database is damaged. Free space on the host's disk, then restart the NVR.")
    if state == "critical":
        return f"{where} is {percent:g}% full, over the {FAIL_PERCENT:g}% limit ({_megabytes(free)} free). Free space on it before it fills."
    if state == "warning":
        return f"{where} is {percent:g}% full ({_megabytes(free)} free); the limit is {FAIL_PERCENT:g}%. Free space on it soon."
    return f"{where} is {percent:g}% full ({_megabytes(free)} free)."


def full(folder: Path | None = None) -> bool:
    """Whether the disk holding the database has run out of room. False when it cannot be read."""
    try:
        return shutil.disk_usage(folder or data_folder()).free < FULL_BELOW_BYTES
    except OSError:
        return False


def means_full(error: BaseException) -> bool:
    """Whether a SQLite error is what a full disk looks like, and the disk is in fact full."""
    text = str(error).lower()
    return ("disk i/o error" in text or "database or disk is full" in text or "no space left" in text) and full()


# --- what the NVR keeps there ----------------------------------------------------------------------------------------------------------

CATEGORIES = (
    ("database", "Database and its write-ahead log"),
    ("database_copies", "Copies made before upgrades (kept: the newest three, one a day older, one damaged copy)"),
    ("recovery_leftovers", "Files left from a recovery (never removed by the NVR: delete them yourself once the NVR runs well)"),
    ("backups", "Configuration backups"),
    ("temporary", "Temporary work (removed when the work ends or at the next start)"),
    ("tier_cache", "Cache of footage fetched back from cold storage"),
    ("models", "Downloaded AI models"),
    ("other", "Other files in the data folder"),
)


def _is_leftover(name: str) -> bool:
    return ".before-restore-" in name or name.endswith((".damaged", ".salvaged"))


def _kind(name: str, database: str) -> str:
    if name in (database, f"{database}-wal", f"{database}-shm"):
        return "database"
    if name.startswith((f"{database}.pre-migration-", f"{database}.damaged-copy-")):
        return "database_copies"
    if _is_leftover(name):
        return "recovery_leftovers"
    if name.startswith(TEMPORARY_PREFIXES) or name.endswith(TEMPORARY_SUFFIXES):
        return "temporary"
    if name == "tier-cache":
        return "tier_cache"
    if name == "models":
        return "models"
    return "other"


class _Walk:
    def __init__(self) -> None:
        self.files = 0
        self.partial = False

    def size(self, path: Path) -> int:
        """Bytes under ``path`` (a file or a folder), not following links and staying on its disk."""
        try:
            status = path.lstat()
        except OSError:
            return 0
        if not path.is_dir() or path.is_symlink():
            self.files += 1
            return status.st_size
        total = 0
        for root, folders, names in os.walk(path, onerror=lambda _error: None):
            for name in names:
                if self.files >= WALK_LIMIT:
                    self.partial = True
                    return total
                self.files += 1
                try:
                    total += os.lstat(os.path.join(root, name)).st_size
                except OSError:
                    pass
            folders[:] = [folder for folder in folders if _on_disk(os.path.join(root, folder), status.st_dev)]
        return total


def _on_disk(path: str, device: int) -> bool:
    """A real folder (not a link) on the same disk: a disk mounted inside the data folder is not the data disk's."""
    try:
        status = os.lstat(path)
    except OSError:
        return False
    return not os.path.islink(path) and status.st_dev == device


def _same_disk(path: Path, folder: Path) -> bool | None:
    try:
        return os.stat(path).st_dev == os.stat(folder).st_dev
    except OSError:
        return None


def breakdown(folder: Path | None = None) -> dict[str, Any]:
    """The NVR's own files on the data disk, by kind, largest first, with the recovery leftovers named one by one."""
    from . import backup
    from .recording import motion_buffer_path, recordings_path
    from .store import database_path

    folder = (folder or data_folder()).resolve()
    database = database_path().name
    walk = _Walk()
    sizes = {key: 0 for key, _label in CATEGORIES}
    counts = {key: 0 for key, _label in CATEGORIES}
    leftovers: list[dict[str, Any]] = []
    elsewhere: dict[str, dict[str, Any]] = {}
    backups_folder = backup.destination().resolve()
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        kind = "backups" if entry == backups_folder else _kind(entry.name, database)
        size = walk.size(entry)
        sizes[kind] += size
        counts[kind] += 1
        if kind == "recovery_leftovers":
            leftovers.append({"name": entry.name, "bytes": size})
    recordings = recordings_path()
    for key, path in (("backups", backups_folder), ("temporary", motion_buffer_path())):
        if path == folder or folder in path.parents or not path.exists():
            continue  # Inside the data folder (counted above under its own name), or not there at all
        if key == "temporary" and recordings in path.parents:
            continue  # With the recordings, where it is by default: that disk's room is the storage page's, not this one's
        size = walk.size(path)
        if _same_disk(path, folder) is False:
            elsewhere[key] = {"path": str(path), "bytes": size}
            continue
        sizes[key] += size
        counts[key] += 1
    categories = [{"key": key, "label": label, "bytes": sizes[key], "entries": counts[key]} for key, label in CATEGORIES if sizes[key] or counts[key]]
    categories.sort(key=lambda item: item["bytes"], reverse=True)
    leftovers.sort(key=lambda item: item["bytes"], reverse=True)
    return {"categories": categories, "total_bytes": sum(sizes.values()), "largest": categories[0]["key"] if categories else None,
            "recovery_leftovers": leftovers[:LEFTOVERS_LISTED], "recovery_leftover_count": len(leftovers),
            "elsewhere": [{"key": key, **value} for key, value in elsewhere.items()], "partial": walk.partial}


_cache: dict[str, Any] = {}
_cache_lock = threading.Lock()


def report(now: float | None = None) -> dict[str, Any]:
    """``usage()`` now, and the breakdown as measured at most ``CACHE_SECONDS`` ago."""
    now = time.monotonic() if now is None else now
    folder = data_folder()
    with _cache_lock:
        kept = _cache.get("breakdown")
        if kept is None or _cache.get("folder") != folder or now - _cache.get("at", 0.0) >= CACHE_SECONDS:
            from app.clock import stamp

            kept = {**breakdown(folder), "measured_at": stamp()}
            _cache.update(breakdown=kept, folder=folder, at=now)
    return {**usage(folder), "owned": kept}


def forget() -> None:
    """Measure again at the next ``report()`` (tests, and after the NVR freed space itself)."""
    with _cache_lock:
        _cache.clear()


# --- saying so in the log ----------------------------------------------------------------------------------------------------------------

_watched: dict[str, Any] = {"state": "ok", "said": 0.0}


def watch(now: float | None = None) -> str:
    """Log when the disk crosses a limit and every ``REMIND_SECONDS`` while it stays over one; returns the state. Called every minute."""
    now = time.monotonic() if now is None else now
    state = usage()
    current = state["state"]
    if current == "unknown":
        return current
    changed = current != _watched["state"]
    if current == "ok":
        if changed:
            logger.info("%s", state["message"])
    elif changed or now - _watched["said"] >= REMIND_SECONDS:
        largest = _largest_owned()
        logger.log(logging.ERROR if current == "critical" else logging.WARNING, "%s%s", state["message"], largest)
        _watched["said"] = now
    _watched["state"] = current
    return current


def _largest_owned() -> str:
    try:
        owned = report()["owned"]
    except Exception:  # noqa: BLE001 - the warning matters more than the detail
        return ""
    return largest_use(owned)


def largest_use(owned: dict[str, Any]) -> str:
    """The NVR's largest use of the disk, for the warning. The motion buffer is in the container's own layer by default: another file
    system to the NVR, and the same host disk. A buffer of 16 GB filled that disk while the warning named the configuration backups, the
    largest thing it could see (#723): the buffer is named when it holds more than anything in the data folder."""
    top = owned["categories"][0] if owned["categories"] else None
    buffer = next((item for item in owned.get("elsewhere", []) if item["key"] == "temporary"), None)
    if buffer is not None and buffer["bytes"] > (top["bytes"] if top else 0):
        return (f" The motion buffer in {buffer['path']} holds {_megabytes(buffer['bytes'])}: it is on another file system, which Docker may keep "
                "on this same disk.")
    if top is None:
        return ""
    return f" The NVR's largest use of it: {top['label'].split(' (')[0].lower()}, {_megabytes(top['bytes'])}."
