"""Every camera's "video is arriving" time is written in one transaction at most every five seconds (#721).

Each camera used to commit its own row every five seconds: on the reporting site the ``cameras`` table took about eight commits a
second. The time recorded is still the moment each camera's video was seen."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from app import recording
from app.clock import parse
from app.store import connect, initialize

_ENV = ("NVR_DB_PATH", "NVR_RECORDINGS_PATH")


class Counting:
    """``connect`` as the recorder calls it, counting the transactions that wrote."""

    def __init__(self) -> None:
        self.commits = 0
        self.fail = False

    def __call__(self):
        if self.fail:
            raise sqlite3.OperationalError("database is locked")
        self.commits += 1
        return connect()


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.previous = {key: os.environ.get(key) for key in _ENV}
        os.environ["NVR_DB_PATH"] = str(Path(self.temporary.name) / "state.sqlite3")
        os.environ["NVR_RECORDINGS_PATH"] = str(Path(self.temporary.name) / "recordings")
        initialize()
        self.cameras = [str(uuid.uuid4()) for _ in range(8)]
        with connect() as db:
            for camera in self.cameras:
                db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext) VALUES(?,?,X'01')", (camera, camera[:8]))
        self.manager = recording.RecordingManager()
        self.now = 1000.0
        self.counting = Counting()
        self.patches = [patch.object(recording.time, "monotonic", lambda: self.now), patch.object(recording, "connect", self.counting)]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        for key, value in self.previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temporary.cleanup()

    def mark(self, camera: str) -> None:
        self.manager._mark_video_fresh(camera, recording.CAMERA_WRITE_SECONDS)

    def stored(self) -> dict[str, str | None]:
        with connect() as db:
            return {row["id"]: row["last_video_at"] for row in db.execute("SELECT id,last_video_at FROM cameras")}

    def test_eight_cameras_over_a_minute_make_one_write_every_five_seconds_not_one_each(self):
        for second in range(60):
            self.now = 1000.0 + second
            for camera in self.cameras:
                self.mark(camera)  # The watch of every camera passes every second or two
        self.assertLessEqual(self.counting.commits, 13)  # 60 s / 5 s, and the first: it was 8 cameras x 12
        self.assertGreaterEqual(self.counting.commits, 11)
        self.assertTrue(all(self.stored().values()))

    def test_every_camera_noted_since_the_last_write_is_in_the_next_one(self):
        self.mark(self.cameras[0])  # Written at once: nothing was written before
        self.assertEqual(self.counting.commits, 1)
        for offset, camera in enumerate(self.cameras[1:5], start=1):
            self.now = 1000.0 + offset
            self.mark(camera)
        self.assertEqual(self.counting.commits, 1)
        self.assertEqual(sum(value is not None for value in self.stored().values()), 1)
        self.now = 1005.5
        self.mark(self.cameras[5])
        self.assertEqual(self.counting.commits, 2)
        stored = self.stored()
        self.assertEqual([stored[camera] is not None for camera in self.cameras], [True, True, True, True, True, True, False, False])

    def test_a_cameras_own_time_is_the_moment_it_was_seen_in_the_stored_form(self):
        self.mark(self.cameras[0])
        value = self.stored()[self.cameras[0]]
        self.assertRegex(value, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertIsNotNone(parse(value))

    def test_one_camera_alone_is_written_every_five_seconds_as_before(self):
        for second in range(0, 21):
            self.now = 1000.0 + second
            self.mark(self.cameras[0])
        self.assertEqual(self.counting.commits, 5)  # At 0, 5, 10, 15 and 20 s

    def test_a_call_without_a_limit_writes_at_once(self):
        self.manager._mark_video_fresh(self.cameras[0])
        self.manager._mark_video_fresh(self.cameras[1])
        self.assertEqual(self.counting.commits, 2)
        self.assertEqual(sum(value is not None for value in self.stored().values()), 2)

    def test_a_write_that_fails_is_raised_and_its_times_go_with_the_next_one(self):
        self.mark(self.cameras[0])
        self.now = 1002.0
        self.mark(self.cameras[1])  # Waiting
        self.now = 1006.0
        self.counting.fail = True
        with self.assertRaises(sqlite3.Error):
            self.mark(self.cameras[2])
        self.counting.fail = False
        self.assertIsNone(self.stored()[self.cameras[1]])
        self.now = 1007.0
        self.mark(self.cameras[3])  # The next pass of any camera tries again at once
        stored = self.stored()
        self.assertTrue(all(stored[camera] for camera in self.cameras[:4]))

    def test_an_archived_or_removed_cameras_time_harms_nothing(self):
        self.mark("not-a-camera")
        self.assertEqual(self.counting.commits, 1)


if __name__ == "__main__":
    unittest.main()
