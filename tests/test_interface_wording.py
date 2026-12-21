"""What the pages are given to say, for the wording faults of the 21 December walk-through (#741)."""
from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app import self_test, storage
from app.main import app
from app.principal import administrator, current_user
from app.store import connect, initialize
from tests.test_support import principal

_ENV = ("NVR_DB_PATH", "NVR_RECORDINGS_PATH", "NVR_STORAGE_VOLUMES")


class Case(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.previous = {key: os.environ.get(key) for key in _ENV}
        root = Path(self.temporary.name)
        os.environ["NVR_DB_PATH"] = str(root / "state.sqlite3")
        os.environ["NVR_RECORDINGS_PATH"] = str(root / "recordings")
        os.environ.pop("NVR_STORAGE_VOLUMES", None)
        (root / "recordings").mkdir()
        initialize()
        self.in_use, self.archived = str(uuid.uuid4()), str(uuid.uuid4())
        with connect() as db:
            db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'administrator','unused','administrator')")
            db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext,recording_enabled) VALUES(?,?,X'01',1)", (self.in_use, "In use"))
            db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext,archived_at,enabled) VALUES(?,?,X'01','2026-11-01T00:00:00+00:00',0)", (self.archived, "Archived"))

    def tearDown(self):
        for key, value in self.previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temporary.cleanup()


class SelfTestTimeTests(Case):
    def test_a_stored_time_is_written_as_the_site_writes_its_dates(self):
        with connect() as db:
            db.execute("UPDATE site_display_settings SET time_zone='America/New_York',date_format='friendly',clock_format='12' WHERE singleton_id=1")
            display = db.execute("SELECT time_zone,date_format,clock_format FROM site_display_settings WHERE singleton_id=1").fetchone()
        written = self_test._site_time("2026-12-21T04:33:30.690867+00:00", display)
        self.assertEqual(written, "Dec 20, 2026 11:33:30 PM")
        self.assertEqual(self_test._site_time("2026-12-21T04:33:30Z", display), "Dec 20, 2026 11:33:30 PM")

    def test_a_time_that_cannot_be_read_or_is_missing_is_left_as_it_is(self):
        with connect() as db:
            display = db.execute("SELECT time_zone,date_format,clock_format FROM site_display_settings WHERE singleton_id=1").fetchone()
        self.assertEqual(self_test._site_time("not a time", display), "not a time")
        self.assertIsNone(self_test._site_time(None, display))
        self.assertEqual(self_test._site_time("2026-12-21T04:33:30+00:00", None), "2026-12-21T04:33:30+00:00")

    def test_the_camera_check_says_the_last_footage_without_a_raw_timestamp(self):
        now = datetime.now(timezone.utc)
        start, end = (now - timedelta(hours=2)).isoformat(), (now - timedelta(hours=1)).isoformat()
        with connect() as db:
            db.execute("INSERT INTO coverage_intervals(camera_id,starts_at,ends_at,coverage_kind,reason) VALUES(?,?,?,'covered','test')", (self.in_use, start, end))
            db.execute("INSERT INTO recording_segments(camera_id,relative_path,starts_at,ends_at,size_bytes) VALUES(?,?,?,?,1)", (self.in_use, "a.mp4", start, end))
        result = next(item for item in self_test._check_cameras(now) if item["camera_id"] == self.in_use)
        self.assertTrue(result["passed"])
        self.assertEqual(result["last_footage_at"], end)
        self.assertNotIn(end, result["detail"])
        self.assertNotIn("+00:00", result["detail"])
        self.assertRegex(result["detail"], r"^In use: last footage \w{3} \d{1,2}, \d{4} ")


class CameraCountTests(Case):
    def test_the_status_page_is_told_how_many_cameras_are_archived(self):
        app.dependency_overrides[current_user] = lambda: principal(1, "administrator", "administrator")
        app.dependency_overrides[administrator] = lambda: principal(1, "administrator", "administrator")
        try:
            with TestClient(app) as client:
                status = client.get("/api/system/status").json()
        finally:
            app.dependency_overrides.pop(current_user, None)
            app.dependency_overrides.pop(administrator, None)
        self.assertEqual((status["configured_cameras"], status["archived_cameras"]), (2, 1))

    def test_a_volumes_cameras_say_which_are_archived(self):
        default = next(volume for volume in storage.storage_status()["volumes"] if volume["id"] == "default")
        self.assertEqual({camera["name"]: camera["archived"] for camera in default["cameras"]}, {"In use": False, "Archived": True})


if __name__ == "__main__":
    unittest.main()
