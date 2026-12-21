"""Incidents left open on cameras that were archived are recovered (#734).

Archiving a camera stopped everything that watched it, so nothing ever ended a fault that was open at that moment: it stayed "active" in
the list and in the header's count for as long as the camera stayed archived. Archiving now recovers them; this does it for the ones
already there. Each gets a ``recovered`` note in its history saying why. Nothing is sent for them: they are weeks old.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone

NAME = "archived_camera_incidents"
_STALE = "SELECT i.id FROM incidents i JOIN cameras c ON c.id=i.camera_id WHERE i.fault_active=1 AND c.archived_at IS NOT NULL"


def upgrade(db: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    details = json.dumps({"reason": "The camera was archived"}, sort_keys=True)
    for row in db.execute(_STALE).fetchall():
        db.execute("UPDATE incidents SET state='recovered',fault_active=0,recovered_at=?,held_by_window=NULL,event_count=event_count+1 WHERE id=?", (now, row[0]))
        db.execute("INSERT INTO incident_events(event_id,incident_id,event_type,actor_id,occurred_at,details_json) VALUES(?,?,'recovered',NULL,?,?)",
                   (str(uuid.uuid4()), row[0], now, details))


def verify(db: sqlite3.Connection) -> None:
    if db.execute(_STALE).fetchone():
        raise RuntimeError("An archived camera still has an open incident")
