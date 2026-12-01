"""Removing recorded footage: the one place that decides what protects a recording, and that takes everything of it away (#646).

Footage goes for one of four reasons, and what protects it depends on the reason:

=================  ====  =============  ==========  ============  ============  =======================
reason             hold  queued export  alarm clip  being played  storage away  counted (Privacy page)
=================  ====  =============  ==========  ============  ============  =======================
``RETENTION``      kept  kept           kept        kept          kept          yes
``HEADROOM``       kept  kept           kept        kept          kept          yes
``ADMINISTRATOR``  kept  kept           removed     kept          kept          no
a replaced disk    gone  gone           gone        (no file)     (no disk)     no
=================  ====  =============  ==========  ============  ============  =======================

Retention also keeps what is still inside its camera's policy; keeping a volume's headroom does not (storage comes first). An
administrator's delete is not stopped by an alarm's clip (docs/alarms.md; for one interval, the owner's decision of 1 December 2026): a
preservation hold is what makes footage undeletable. Only the automatic removals are counted on the Privacy page; an administrator's are
in the audit log (docs/retention-purpose.md, #139). A replaced disk took its footage with it, so its rows are forgotten whatever rested on
them (#479); the administrator is shown what rests on them before confirming (#647).

These were four pieces of code with their own checks, and one of them lacked a check the others had (#361). The table is
tests/test_footage_removal.py.

Whoever removes a recording must also remove its files on this machine, forget its masked and converted copies, and delete its copy in an
object store once the row is gone. All of that happens here, so no caller can leave a step out."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .audit import record as audit_record
from .store import connect

RETENTION, HEADROOM, ADMINISTRATOR = "retention", "headroom", "administrator"
CAMERA_BATCH = 200  # Recordings removed in one write transaction when a camera's footage all goes, and at most this many files open at once
VOLUME_BATCH = 500  # Rows forgotten in one write transaction when a disk was replaced

_COLUMNS = "id,camera_id,relative_path,starts_at,ends_at,size_bytes,tier_id,tier_key,tier_sha256"
_RESERVED = "SELECT 1 FROM export_sources s JOIN exports e ON e.id=s.export_id WHERE s.segment_id=? AND e.status IN ('queued','running') LIMIT 1"
_CAMERA_HELD = ("SELECT 1 FROM recording_holds WHERE camera_id=? AND released_at IS NULL AND (expires_at IS NULL OR expires_at>strftime('%Y-%m-%dT%H:%M:%fZ','now')) LIMIT 1")
_CAMERA_RESERVED = ("SELECT 1 FROM export_sources s JOIN recording_segments r ON r.id=s.segment_id "
                    "JOIN exports e ON e.id=s.export_id WHERE r.camera_id=? AND e.status IN ('queued','running') LIMIT 1")


def _remove_in(db: sqlite3.Connection, segment_id: int, reason: str, now: datetime, kept_since: str | None, camera_id: str | None) -> tuple[str, "sqlite3.Row | None"]:
    """Decide, and remove the recording's files and row, inside the caller's write transaction."""
    from .alarms import protects_footage
    from .retention import effective_retention, record_deletion
    from .storage import StorageUnavailable, remove_segment_files

    current = db.execute(f"SELECT {_COLUMNS} FROM recording_segments WHERE id=?", (segment_id,)).fetchone()
    if current is None or (camera_id is not None and current["camera_id"] != camera_id):
        return "gone", None
    if db.execute("SELECT 1 FROM recording_holds WHERE segment_id=? AND released_at IS NULL AND (expires_at IS NULL OR expires_at>?) LIMIT 1",
                  (segment_id, now.astimezone(timezone.utc).isoformat())).fetchone():
        return "held", None
    automatic = reason in (RETENTION, HEADROOM)
    if automatic and protects_footage(db, current["camera_id"], current["starts_at"], current["ends_at"], kept_since or ""):
        return "alarm", None
    if db.execute(_RESERVED, (segment_id,)).fetchone():
        return "reserved", None
    if reason == RETENTION:
        days, _ = effective_retention(db, current["camera_id"])
        current_end = datetime.fromisoformat(current["ends_at"].replace("Z", "+00:00"))
        if current_end.tzinfo is None:
            current_end = current_end.replace(tzinfo=timezone.utc)
        if current_end > now - timedelta(days=days):
            return "young", None
    try:
        if not remove_segment_files([current]):
            return "leased", None
    except StorageUnavailable:
        return "unavailable", None  # The row stays until its storage is back (#338)
    db.execute("DELETE FROM recording_segments WHERE id=?", (segment_id,))
    if automatic:
        record_deletion(db, current["camera_id"], int(current["size_bytes"]), current["starts_at"], current["ends_at"], now)
    return "removed", current


def remove(segment_id: int, reason: str, *, now: datetime | None = None, kept_since: str | None = None, camera_id: str | None = None,
           actor_id: int | None = None) -> tuple[str, "sqlite3.Row | None"]:
    """Remove one recording for ``reason``, in its own short write transaction, unless something protects it.

    Returns ("removed", its row) or why it stayed: "gone" (no such recording, or not this camera's), "held" (a preservation hold), "alarm"
    (an open or recently resolved alarm's clip; ``kept_since`` is ``alarms.resolved_kept_since``, needed for the automatic reasons),
    "reserved" (a queued or running export), "young" (inside its retention policy; ``RETENTION`` only), "leased" (being played) or
    "unavailable" (its storage cannot be reached now).

    An administrator's removal (``actor_id``) is written to the audit log in the same transaction. The recording's copy in an object store
    is deleted after the transaction, outside the write lock."""
    from .tiering import discard_objects

    if reason not in (RETENTION, HEADROOM, ADMINISTRATOR):
        raise ValueError("Unknown reason for removing footage")
    now = now or datetime.now(timezone.utc)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        outcome, current = _remove_in(db, segment_id, reason, now, kept_since, camera_id)
        if outcome == "removed" and reason == ADMINISTRATOR:
            audit_record(db, actor_id, "delete", "recording_segment", str(segment_id), camera_id=current["camera_id"])
    if outcome == "removed":
        discard_objects([current])
    return outcome, current


def _camera_protection(db: sqlite3.Connection, camera_id: str) -> str | None:
    if db.execute(_CAMERA_HELD, (camera_id,)).fetchone():
        return "held"
    if db.execute(_CAMERA_RESERVED, (camera_id,)).fetchone():
        return "reserved"
    return None


def remove_all_of_camera(camera_id: str) -> tuple[str, int]:
    """Remove every recording of a camera, for an administrator: ("removed", how many), or why it stopped and how many had gone by then.

    Everything that can refuse is looked at first, before anything is removed: a hold ("held"), a queued or running export ("reserved"),
    storage that is not there ("unavailable"), a file being played ("leased"). Then the footage goes ``CAMERA_BATCH`` recordings at a time,
    each batch its own short write transaction, so recording and everything else keep writing in between, and no more than a batch of files
    is ever open (#361). One transaction for a camera with a month of footage held the write lock for most of an hour and opened every file
    at once. A removal that stops part-way (a file starts being played, the server restarts) has removed whole batches; running it again
    finishes."""
    from .retention import playback_is_leased
    from .storage import recording_file_path, remove_segment_files
    from .tiering import discard_objects

    with connect() as db:
        protection = _camera_protection(db, camera_id)
        if protection:
            return protection, 0
        segments = db.execute("SELECT id,relative_path,tier_id,tier_key,tier_sha256 FROM recording_segments WHERE camera_id=? ORDER BY id", (camera_id,)).fetchall()
    try:
        for row in segments:
            if row["tier_id"]:
                continue
            # Hot storage that is not there is refused here; and a file being played, one file open at a time.
            if playback_is_leased(recording_file_path(row["relative_path"])):
                return "leased", 0
    except (OSError, ValueError):
        return "unavailable", 0

    removed = 0
    for offset in range(0, len(segments), CAMERA_BATCH):
        batch = segments[offset:offset + CAMERA_BATCH]
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            stopped = _camera_protection(db, camera_id)  # A hold or an export made since the check above still stops what is left
            if not stopped:
                try:
                    if not remove_segment_files(batch):
                        stopped = "leased"
                except OSError:  # Its files are closed again by now; what is left can be removed once the storage is back
                    stopped = "unavailable"
            if stopped:
                db.execute("ROLLBACK")
                return stopped, removed
            marks = ",".join("?" * len(batch))
            db.execute(f"DELETE FROM recording_segments WHERE id IN ({marks})", [row["id"] for row in batch])
        discard_objects(batch)  # Copies in object stores go once the rows are gone, outside the write lock
        removed += len(batch)
    return "removed", removed


def resting_on(db: sqlite3.Connection, where: str, values: tuple[Any, ...] | list[Any]) -> dict[str, int]:
    """What rests on the recordings a filter selects: how many there are, the preservation holds in force on them, and the queued or
    running exports that will read them. Asked before a replaced disk's rows are forgotten, so the administrator is told first (#647)."""
    chosen = f"SELECT id FROM recording_segments WHERE {where}"
    return {
        "recordings": db.execute(f"SELECT COUNT(*) FROM recording_segments WHERE {where}", values).fetchone()[0],
        "holds": db.execute(
            "SELECT COUNT(*) FROM recording_holds h WHERE h.released_at IS NULL AND (h.expires_at IS NULL OR h.expires_at>strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
            f"AND h.segment_id IN ({chosen})", values).fetchone()[0],
        "exports": db.execute(
            "SELECT COUNT(DISTINCT e.id) FROM exports e JOIN export_sources x ON x.export_id=e.id WHERE e.status IN ('queued','running') "
            f"AND x.segment_id IN ({chosen})", values).fetchone()[0],
    }


def forget_rows(where: str, values: tuple[Any, ...] | list[Any]) -> int:
    """Forget the recordings a filter selects because the disk they were on has been replaced (#479): rows only, a batch a transaction.

    Nothing is checked and no file is looked for: the footage went with the disk. A hold on it stays, resting on nothing, and a queued
    export loses its source; ``resting_on`` says how many, and the administrator is shown that before confirming (#647)."""
    removed = 0
    while True:
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                done = db.execute(f"DELETE FROM recording_segments WHERE id IN (SELECT id FROM recording_segments WHERE {where} LIMIT {VOLUME_BATCH})", values).rowcount
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        removed += done
        if done < VOLUME_BATCH:
            return removed
