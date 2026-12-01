"""What protects a recording from each way it can be removed, as one table (#646).

Footage is removed five ways: retention (past its policy), the headroom pass (the disk is short of room), an administrator deleting one
interval, an administrator deleting all of an archived camera's footage, and an administrator saying a volume's disk was replaced. Each
checked what protects a recording in its own code, and #361 was one of them missing a check the others had. This table is what each does
today; it was written before the checks were brought into one module and must read the same afterwards.

The differences are on record and deliberate:
- an administrator's deletes are not stopped by an alarm's clip (docs/alarms.md; the owner's decision of 1 December 2026 for one interval).
  A preservation hold is what makes footage undeletable;
- only the automatic removals are counted on the Privacy page (docs/retention-purpose.md, #139);
- a replaced disk's footage is gone already: its rows are forgotten whatever rested on them (#479, #647)."""
from __future__ import annotations

import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import headroom
from app.main import app
from app.principal import Principal, administrator, current_user
from app.retention import acquire_playback, cleanup_expired_recordings, release_playback
from app.storage import storage_status
from app.store import connect
from tests.test_headroom import NOW
from tests.test_volume_marker import MarkerCase

KEPT, REMOVED = "kept", "removed"
WAYS = ("retention", "headroom", "one interval", "archived camera", "disk replaced")
PROTECTIONS = ("nothing", "hold", "queued export", "alarm clip", "being played", "storage away")
COUNTED = {"retention", "headroom"}  # On the Privacy page's record of deletions
# (way, protection) -> what happens to the recording, and for an administrator's request the HTTP answer.
EXPECTED = {
    ("retention", "nothing"): (REMOVED, None), ("retention", "hold"): (KEPT, None), ("retention", "queued export"): (KEPT, None),
    ("retention", "alarm clip"): (KEPT, None), ("retention", "being played"): (KEPT, None), ("retention", "storage away"): (KEPT, None),
    ("headroom", "nothing"): (REMOVED, None), ("headroom", "hold"): (KEPT, None), ("headroom", "queued export"): (KEPT, None),
    ("headroom", "alarm clip"): (KEPT, None), ("headroom", "being played"): (KEPT, None), ("headroom", "storage away"): (KEPT, None),
    ("one interval", "nothing"): (REMOVED, 204), ("one interval", "hold"): (KEPT, 409), ("one interval", "queued export"): (KEPT, 409),
    ("one interval", "alarm clip"): (REMOVED, 204), ("one interval", "being played"): (KEPT, 409), ("one interval", "storage away"): (KEPT, 503),
    ("archived camera", "nothing"): (REMOVED, 204), ("archived camera", "hold"): (KEPT, 409), ("archived camera", "queued export"): (KEPT, 409),
    ("archived camera", "alarm clip"): (REMOVED, 204), ("archived camera", "being played"): (KEPT, 409), ("archived camera", "storage away"): (KEPT, 503),
    # The disk is gone, so there is no file to be played and the storage is away by definition.
    ("disk replaced", "nothing"): (REMOVED, 200), ("disk replaced", "hold"): (REMOVED, 200), ("disk replaced", "queued export"): (REMOVED, 200),
    ("disk replaced", "alarm clip"): (REMOVED, 200),
}


class FootageRemovalTable(MarkerCase):
    CAPACITY = 150  # The test disk: with the one 100-unit recording on it, 50 are free

    def setUp(self):
        super().setUp()
        for volume in ("default", "archive"):
            headroom.set_headroom(volume, 0)
        with connect() as db:
            db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'admin','unused','administrator')")
        principal = Principal(id=1, username="admin", role="administrator", token_id=None)
        app.dependency_overrides[administrator] = lambda: principal
        app.dependency_overrides[current_user] = lambda: principal
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)
        self.camera = self.cameras["north"]
        self.segment_id = self.segment("north", hours_ago=24 * 400)  # Far past any retention policy
        with connect() as db:
            row = db.execute("SELECT relative_path,starts_at,ends_at FROM recording_segments WHERE id=?", (self.segment_id,)).fetchone()
        self.path, self.starts_at, self.ends_at = self.root / row["relative_path"], row["starts_at"], row["ends_at"]
        storage_status()  # The volume's marker is on the disk
        discard = patch("app.tiering.discard_objects")
        self.discarded = discard.start()
        self.addCleanup(discard.stop)

    def protect(self, protection: str) -> None:
        with connect() as db:
            if protection == "hold":
                db.execute("INSERT INTO recording_holds(id,segment_id,camera_id) VALUES(?,?,?)", (str(uuid.uuid4()), self.segment_id, self.camera))
            elif protection == "queued export":
                db.execute("INSERT INTO exports(id,camera_ids_json,requested_start,requested_end,status,created_at,updated_at) VALUES('export','[]',?,?,'queued',?,?)", (NOW.isoformat(),) * 4)
                db.execute("INSERT INTO export_sources(export_id,segment_id) VALUES('export',?)", (self.segment_id,))
            elif protection == "alarm clip":  # An open alarm whose clip is this recording
                db.execute("INSERT INTO alarms(id,rule_name,camera_id,label,condition_type,occurred_at,box_json,clip_starts_at,clip_ends_at,created_at,updated_at) "
                           "VALUES('alarm','Rule',?,'person','zone_entry',?,'{}',?,?,?,?)", (self.camera, self.starts_at, self.starts_at, self.ends_at, NOW.isoformat(), NOW.isoformat()))
        if protection == "being played":
            acquire_playback(self.path)
            self.addCleanup(release_playback, self.path)
        if protection == "storage away":
            self.disk_did_not_mount()

    def remove(self, way: str) -> int | None:
        if way == "retention":
            if self.protection == "storage away":
                with self.assertLogs("nvr.retention", level="WARNING"):
                    cleanup_expired_recordings(NOW)
            else:
                cleanup_expired_recordings(NOW)
        elif way == "headroom":
            headroom.set_headroom("default", 60)  # More than the 50 free: the pass removes the oldest footage it may
            headroom.keep_headroom(NOW)
        elif way == "one interval":
            return self.client.delete(f"/api/cameras/{self.camera}/segments/{self.segment_id}").status_code
        elif way == "archived camera":
            with connect() as db:
                db.execute("UPDATE cameras SET archived_at=? WHERE id=?", (NOW.isoformat(), self.camera))
            return self.client.request("DELETE", f"/api/cameras/{self.camera}/footage", json={"confirm_camera_name": "north"}).status_code
        elif way == "disk replaced":
            self.disk_did_not_mount()
            return self.client.post("/api/storage/default/new-disk").status_code
        return None

    def check(self, way: str, protection: str) -> None:
        outcome, answer = EXPECTED[way, protection]
        self.protection = protection
        self.protect(protection)
        self.assertEqual(self.remove(way), answer)
        with connect() as db:
            row = db.execute("SELECT 1 FROM recording_segments WHERE id=?", (self.segment_id,)).fetchone()
            counted = db.execute("SELECT COALESCE(SUM(segments),0) FROM retention_deletions").fetchone()[0]
            holds = db.execute("SELECT segment_id FROM recording_holds").fetchall()
            sources = db.execute("SELECT COUNT(*) FROM export_sources").fetchone()[0]
        self.assertEqual(KEPT if row else REMOVED, outcome)
        self.assertEqual(counted, 1 if outcome == REMOVED and way in COUNTED else 0)
        if outcome == KEPT:
            if protection != "storage away":
                self.assertTrue(self.path.is_file(), "a recording that stays keeps its file")
            self.discarded.assert_not_called()
        elif way == "disk replaced":
            self.discarded.assert_not_called()  # Nothing is looked for elsewhere: a copy in another tier keeps its row (the filter leaves it out)
            self.assertEqual([hold["segment_id"] for hold in holds], [None] if protection == "hold" else [])  # The hold stays, resting on nothing (#647)
            self.assertEqual(sources, 0)  # A queued export loses its source without a word (#647)
        else:
            self.assertFalse(self.path.exists(), "a removed recording's file goes with it")
            self.assertEqual([[item["id"] for item in call.args[0]] for call in self.discarded.call_args_list], [[self.segment_id]])  # Its copy in an object store is asked for once


def _case(way: str, protection: str):
    def test(self):
        self.check(way, protection)
    test.__name__ = f"test_{way}_with_{protection}".replace(" ", "_")
    return test


for _way, _protection in EXPECTED:
    setattr(FootageRemovalTable, _case(_way, _protection).__name__, _case(_way, _protection))

assert set(EXPECTED) == {(way, protection) for way in WAYS for protection in PROTECTIONS} - {("disk replaced", "being played"), ("disk replaced", "storage away")}
