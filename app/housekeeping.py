"""The recorder's housekeeping: the steps that run on a timer beside recording, and the runner that keeps them going (#651).

Retention, pruning of the audit and logs, the pass over old run folders, the sweep of object pictures, the disk watch, storage headroom and
storage health were methods of ``RecordingManager`` and shared its loops. They are plain functions here (a *chore* each), grouped into
*passes* that run at their own interval, and ``Housekeeper`` runs them. What it promises:

- **A chore's failure stays with that chore.** Whatever it raises, the chores after it in the pass still run and the pass comes round
  again (#644: a file or database error used to skip the rest silently, and any other error ended the loop for good).
- **Every failure is said**: in the server log at once when it starts or changes kind, then at most every ``LOG_SECONDS`` while it lasts;
  and in ``housekeeping_failures``, which the status page reads (``failing``), until the chore next succeeds. Only the error's type is
  kept there, never its text.
- **A working chore writes nothing.** The table is touched when a chore starts failing, while it goes on failing (as often as the log),
  and when it recovers.
- **Chores run in a thread**, never on the recorder's event loop, and one at a time within a pass, in order.

An alert for a chore that keeps failing is not part of this (the owner's decision of 1 December 2026: the log and the status page).
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

from . import security_log, viewing_audit
from .clock import now as clock_now, stamp
from .store import connect, has_row

STALE_AFTER = timedelta(minutes=30)
LOG_SECONDS = 300  # A chore that keeps failing the same way is logged, and its row refreshed, this often and not every pass
_log = logging.getLogger("nvr.recording")  # The recorder's logger: these lines were its own


class Incomplete(Exception):
    """A chore ran but could not finish its work; the message says what is left, in words that are safe to show."""


@dataclass(frozen=True)
class Chore:
    name: str  # As the log and the status page show it
    work: Callable[[], Any]
    after_first_pass: bool = False  # Not on the pass made as the recorder starts


@dataclass(frozen=True)
class Pass:
    name: str
    every_seconds: float
    chores: tuple[Chore, ...]


# --- the chores ------------------------------------------------------------------------------------------------------------------------------

def retention() -> None:
    """Remove recordings past their camera's policy, and everything that expires with them."""
    from .retention import cleanup_expired_recordings

    result = cleanup_expired_recordings()
    if result.get("failed"):
        raise Incomplete(f"{result['failed']} could not be removed this pass")


def storage_headroom() -> None:
    from .headroom import keep_headroom

    keep_headroom()


def prune_logs() -> None:
    """The viewing audit, old backfill jobs, the security log and kept talk audio."""
    with connect() as db:
        viewing_audit.close_orphans(db)  # What a crash left open, once it has gone quiet; at start alone, a full restart's own were too fresh to close
        viewing_audit.prune(db)
        from . import backfill  # Here: backfill imports the recorder

        backfill.prune_jobs(db)  # Jobs about time older than the camera's oldest footage (#475)
        security_log.prune(db)
    from . import talk

    talk.clear_old_recordings()  # Kept talk audio goes after 30 days whether or not anyone talks again (#478)


def sweep_track_pictures() -> None:
    """Delete the picture files of objects whose detections have expired (#512), a bounded number a step, until none is left to do now."""
    from . import track_pictures

    for _ in range(20):
        if track_pictures.sweep()["removed"] < track_pictures.SWEEP_BATCH:
            break


def watch_disks() -> None:
    """The retention forecast every pass, and the disks' SMART health when it is due: an incident for each failing disk or camera that will not keep its policy."""
    from . import forecast, smart

    volumes = smart.volumes_to_read()
    with connect() as db:
        forecast.sync_incidents(db, forecast.refresh(db))  # Worked out here and kept: the scrape and the forecast pages read it (#460)
        due = smart.due(db, volume_ids=volumes)
    if due:
        smart.refresh(volumes)


def sync_storage_health() -> None:
    from .incidents import sync_storage_incidents
    from .storage import storage_status

    status = storage_status()
    with connect() as db:
        sync_storage_incidents(db, status["volumes"])


def recorder_passes(reconcile_run_folders: Callable[[], Any]) -> tuple[Pass, ...]:
    """The recorder's passes, at the intervals they have always had. The pass over old run folders is the recording manager's own (it
    indexes what an earlier recorder left), so it is handed in. The functions are looked up as this is called, when the recorder starts."""
    return (
        Pass("storage health", 30, (Chore("storage health", sync_storage_health),)),
        Pass("storage headroom", 60, (Chore("storage headroom", storage_headroom),)),  # Often enough that a busy site cannot fill the disk between passes
        Pass("retention", 300, (
            Chore("retention", retention),
            Chore("audit and log pruning", prune_logs),
            Chore("old run folders", reconcile_run_folders),
            Chore("object pictures", sweep_track_pictures),
            Chore("disk watch", watch_disks, after_first_pass=True),  # The disks are read from the second pass, so starting up runs no external command
        )),
    )


# --- the runner ------------------------------------------------------------------------------------------------------------------------------

class Housekeeper:
    def __init__(self, passes: tuple[Pass, ...] = ()) -> None:
        self.passes = passes
        self.tasks: list[asyncio.Task[None]] = []
        self.stopping = False
        self._failures: dict[str, tuple[str, float]] = {}  # Chore -> (kind of failure, when it was last said)

    async def start(self) -> None:
        """Start the passes. Returns at once, without giving way to anything else on the loop: whoever starts the recorder goes on to its
        next step exactly as before (the passes used to be tasks the recording manager created and did not wait for)."""
        self.stopping = False
        self.tasks = [asyncio.create_task(self._begin(), name="housekeeping")]

    async def _begin(self) -> None:
        await asyncio.to_thread(_forget_all)  # A new recorder knows nothing of the last one's failures; each chore says its own again
        if not self.stopping:
            self.tasks += [asyncio.create_task(self._run(item), name=f"housekeeping-{item.name.replace(' ', '-')}") for item in self.passes]

    async def stop(self) -> None:
        self.stopping = True
        while self.tasks:  # The first task adds the passes' tasks; whatever is there by now is ended
            tasks, self.tasks = self.tasks, []
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, item: Pass) -> None:
        first = True
        while not self.stopping:
            for chore in item.chores:
                if first and chore.after_first_pass:
                    continue
                await self.run_chore(chore)
            first = False
            await asyncio.sleep(item.every_seconds)

    async def run_chore(self, chore: Chore) -> None:
        try:
            await asyncio.to_thread(chore.work)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - whatever a chore raises stays with it (see the module docstring)
            await self.failed(chore.name, error)
        else:
            await self.succeeded(chore.name)

    async def failed(self, name: str, error: BaseException) -> None:
        """Say that ``name`` failed. Also for a loop that is not a pass here (the recorder's camera schedule)."""
        kind = type(error).__name__
        last = self._failures.get(name)
        now = time.monotonic()
        if last is not None and last[0] == kind and now - last[1] < LOG_SECONDS:
            return
        self._failures[name] = (kind, now)
        if isinstance(error, Incomplete):
            _log.warning("Recorder housekeeping: %s: %s", name, error)
        else:
            _log.error("Recorder housekeeping failed: %s", name, exc_info=error)
        await asyncio.to_thread(_remember, name, kind, str(error) if isinstance(error, Incomplete) else "")

    async def succeeded(self, name: str) -> None:
        if self._failures.pop(name, None) is not None:
            await asyncio.to_thread(_forget, name)


def _remember(name: str, kind: str, detail: str) -> None:
    try:
        now = stamp()
        with connect() as db:
            db.execute("INSERT INTO housekeeping_failures(name,failing_since,last_failed_at,kind,detail) VALUES(?,?,?,?,?) "
                       "ON CONFLICT(name) DO UPDATE SET last_failed_at=excluded.last_failed_at,kind=excluded.kind,detail=excluded.detail", (name, now, now, kind, detail))
    except Exception:  # noqa: BLE001 - the failure is in the log; the database may be what is failing
        pass


def _forget(name: str) -> None:
    try:
        with connect() as db:
            db.execute("DELETE FROM housekeeping_failures WHERE name=?", (name,))
    except Exception:  # noqa: BLE001 - tried again when the chore next recovers
        pass


def _forget_all() -> None:
    try:
        with connect() as db:
            if has_row(db, "SELECT 1 FROM housekeeping_failures LIMIT 1"):  # Read first: starting up takes no write lock for nothing (#280)
                db.execute("DELETE FROM housekeeping_failures")
    except Exception:  # noqa: BLE001 - a row left over is replaced or removed as its chore next runs
        pass


def failing() -> list[dict[str, str]]:
    """The chores whose last pass failed, for the status page: name, since when, when last, and what kind of failure. A row not refreshed
    for ``STALE_AFTER`` is left out: a chore that still fails refreshes its row every few minutes, so an old one is from a recorder that
    stopped before it could remove it."""
    fresh = stamp(clock_now() - STALE_AFTER)
    with connect() as db:
        return [{"name": row["name"], "failing_since": row["failing_since"], "last_failed_at": row["last_failed_at"], "kind": row["kind"], "detail": row["detail"]}
                for row in db.execute("SELECT name,failing_since,last_failed_at,kind,detail FROM housekeeping_failures WHERE last_failed_at>? ORDER BY name", (fresh,))]
