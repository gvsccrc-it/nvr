"""The queue under the ways alerts leave the NVR: claim what is due, wait longer after each failure, give up, recover after a restart, prune (#648).

Webhooks, rule actions, digests, push and the NVR's own emails each keep a table of things to send, and each carried its own copy of the
same steps. A fix made in one copy was not made in the others (#379, #527, #353 were each that). The steps are here once; a channel keeps
only what it sends and how one attempt is made, and describes its table with a ``Queue``.

The tables stay as they are, with their own column and status names (the owner's decision of 1 December 2026: no migration), so a
``Queue`` names them. The email outbox, digests, rule actions and webhooks are wholly on it. Push takes its claim from here and keeps
the rest: what a push service's answer means for the device, and what happens to a delivery a restart cut off (#523), are its own. The
external heartbeat is one settings row with a next time, not a queue, and is not here.

What every caller relies on:

- **An idle pass takes no write lock** (#280). ``claim`` reads for due work first, on its own, and only then begins a write transaction.
- **A row is claimed once.** The claim marks it as being sent inside the transaction that chose it.
- **One at a time for each destination**, where a queue names one (``one_at_a_time_for``): a row is not claimed while another for the same
  destination is being sent, so a receiver that does not answer holds up only its own, and its deliveries arrive in order (#379, #527).
- **Attempts are counted when a row is claimed**, so a send that kills the process still counts.
- **Times are compared as text**, so a queue writes every time in one form: its ``stamp``."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from .store import connect, has_row


@dataclass(frozen=True)
class Queue:
    """One channel's table. ``stamp`` writes a time the way the table's rows already hold it."""
    table: str
    stamp: Callable[[datetime], str]
    retry_seconds: tuple[int, ...]  # The wait after the first failure, the second, ...; the last is used from then on
    max_attempts: int
    keep: timedelta | None = None  # How long a finished row is kept for the recent list; None when the rows go with what they belong to
    sending: str = "sending"
    done: str = "sent"
    failed: str = "failed"
    done_at: str = "sent_at"  # The column a successful send's time is written to
    error: str = "last_error"
    response_status: bool = False  # Whether the table keeps the receiver's HTTP status for each attempt
    # What a claim needs beside the row itself (the action's settings and secret, say): more columns, and the joins that supply them.
    # The queue's own table is ``d`` in both.
    extra_columns: str = ""
    joins: str = ""
    one_at_a_time_for: str | None = None  # The column that names a row's destination; a row with none there waits behind nothing
    order: str = "d.next_attempt_at,d.created_at"  # Which due row goes first
    recovery_is_a_change: bool = False  # Whether recovering a row after a restart also moves its ``updated_at``
    has_updated_at: bool = True  # Whether the table has an ``updated_at`` for a claim to move


def claim(queue: Queue, now: datetime) -> dict[str, Any] | None:
    """The next due row, marked as being sent, with ``attempt_count`` already counting this attempt; None when nothing is due.
    Due rows go in the queue's ``order``: unless it says otherwise, the order they became due, then the order they were made."""
    stamp = queue.stamp(now)
    columns = "d.*" + (f",{queue.extra_columns}" if queue.extra_columns else "")
    with connect() as db:
        if not has_row(db, f"SELECT 1 FROM {queue.table} WHERE status='queued' AND next_attempt_at<=? LIMIT 1", (stamp,)):
            return None
        db.execute("BEGIN IMMEDIATE")
        try:
            free = (f"AND NOT EXISTS (SELECT 1 FROM {queue.table} busy WHERE busy.{queue.one_at_a_time_for}=d.{queue.one_at_a_time_for} AND busy.status='{queue.sending}') "
                    if queue.one_at_a_time_for else "")
            row = db.execute(f"SELECT {columns} FROM {queue.table} d {queue.joins} WHERE d.status='queued' AND d.next_attempt_at<=? {free}"
                             f"ORDER BY {queue.order} LIMIT 1", (stamp,)).fetchone()
            if row is None:  # Another claimer took it between the read and the lock
                db.execute("COMMIT")
                return None
            attempt = int(row["attempt_count"]) + 1
            touched, values = (",updated_at=?", (stamp,)) if queue.has_updated_at else ("", ())
            db.execute(f"UPDATE {queue.table} SET status=?,attempt_count=?{touched} WHERE id=?", (queue.sending, attempt, *values, row["id"]))
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")
    return {**dict(row), "attempt_count": attempt}


def succeeded(queue: Queue, row_id: str, now: datetime, *, response_status: int | None = None) -> None:
    stamp = queue.stamp(now)
    answered, values = ("response_status=?,", (response_status,)) if queue.response_status else ("", ())
    with connect() as db:
        db.execute(f"UPDATE {queue.table} SET status=?,{answered}{queue.error}=NULL,{queue.done_at}=?,updated_at=? WHERE id=?", (queue.done, *values, stamp, stamp, row_id))


def failed(queue: Queue, row_id: str, attempt: int, error: str, now: datetime, *, retryable: bool, response_status: int | None = None) -> bool:
    """Record a failed attempt. A failure that may pass is queued again after a wait that grows with each attempt, until ``max_attempts``;
    any other is given up. Returns whether it will be tried again."""
    retry = retryable and attempt < queue.max_attempts
    wait = queue.retry_seconds[min(attempt - 1, len(queue.retry_seconds) - 1)]
    answered, values = ("response_status=?,", (response_status,)) if queue.response_status else ("", ())
    with connect() as db:
        db.execute(f"UPDATE {queue.table} SET status=?,{answered}{queue.error}=?,next_attempt_at=?,updated_at=? WHERE id=?",
                   ("queued" if retry else queue.failed, *values, error, queue.stamp(now + timedelta(seconds=wait)), queue.stamp(now), row_id))
    return retry


def recover(queue: Queue, now: datetime) -> None:
    """At start: rows a stopped process left marked as being sent are due again at once. Their attempts stay counted."""
    stamp = queue.stamp(now)
    touched, values = (",updated_at=?", (stamp,)) if queue.recovery_is_a_change else ("", ())
    with connect() as db:
        db.execute(f"UPDATE {queue.table} SET status='queued',next_attempt_at=?{touched},{queue.error}='process_restarted' WHERE status=?", (stamp, *values, queue.sending))


def prune(queue: Queue, now: datetime) -> int:
    """Remove finished rows (sent or given up) last touched more than ``keep`` ago; returns how many."""
    if queue.keep is None:
        return 0
    with connect() as db:
        return db.execute(f"DELETE FROM {queue.table} WHERE status IN (?,?) AND updated_at<?", (queue.done, queue.failed, queue.stamp(now - queue.keep))).rowcount
