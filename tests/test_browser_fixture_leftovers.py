"""Re-seeding the browser fixtures leaves nothing of an earlier journey's recordings behind (#674).

The fixture cameras have the same ids in every journey. A journey that turns recording on records them for real from the simulated camera
and leaves run folders on disk; the next journey's seeding deleted the cameras' rows and kept the files. The recorder's pass over old run
folders (#484, every five minutes) then indexed those files for the re-seeded camera of the same id, so for a few seconds a camera the
fixture gives no footage had some. The Insights journey, which expects "There is no recording to show behind it", failed when that pass
landed between its seeding and its heatmap request (once, on #672)."""
from __future__ import annotations

import importlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

_ENV = ("NVR_DB_PATH", "NVR_RECORDINGS_PATH", "NVR_CREDENTIAL_KEY_PATH", "NVR_BROWSER_FIXTURE_PASSWORD_PATH", "NVR_BROWSER_FIXTURE_MANIFEST", "NVR_STORAGE_VOLUMES")


class FixtureLeftoverTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        previous = {key: os.environ.get(key) for key in _ENV}
        self.addCleanup(lambda: [os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value) for key, value in previous.items()])
        os.environ.update({"NVR_DB_PATH": str(root / "state.sqlite3"), "NVR_RECORDINGS_PATH": str(root / "recordings"), "NVR_CREDENTIAL_KEY_PATH": str(root / "credentials.key"),
                           "NVR_BROWSER_FIXTURE_PASSWORD_PATH": str(root / "password"), "NVR_BROWSER_FIXTURE_MANIFEST": str(root / "fixtures.json")})
        os.environ.pop("NVR_STORAGE_VOLUMES", None)
        (root / "recordings").mkdir()
        (root / "password").write_text("Fixture-Passw0rd-For-Tests!", encoding="utf-8")
        sys.modules.pop("tests.browser.seed_fixtures", None)  # It reads the password path as it is imported
        self.seed = importlib.import_module("tests.browser.seed_fixtures")
        self.addCleanup(sys.modules.pop, "tests.browser.seed_fixtures", None)

    def finished_run(self, camera_id: str) -> Path:
        """A run folder as an earlier journey's recording leaves it: finished segments in FFmpeg's list, quiet for an hour."""
        from app.storage import camera_recordings_dir

        run = camera_recordings_dir(camera_id) / "0123456789abcdef0123456789abcdef"
        run.mkdir(parents=True)
        lines = []
        for index in range(3):
            segment = run / f"segment-20261122T12{index:02d}00Z.mp4"
            segment.write_bytes(b"v" * 500)
            lines.append(f"{segment.name},{index * 60}.0,{index * 60 + 60}.0\n")
        (run / "segments.csv").write_text("".join(lines), encoding="utf-8")
        old = time.time() - 3600
        for path in run.iterdir():
            os.utime(path, (old, old))
        return run

    def recordings_of(self, camera_id: str) -> int:
        from app.store import connect

        with connect() as db:
            return db.execute("SELECT COUNT(*) FROM recording_segments WHERE camera_id=?", (camera_id,)).fetchone()[0]

    def test_a_recording_left_by_an_earlier_journey_does_not_come_back_after_the_next_seeding(self):
        from app.recording import RecordingManager

        camera_id = self.seed.seed_fixtures(3)["camera_ids"][0]
        run = self.finished_run(camera_id)  # An earlier journey recorded Camera 001
        again = self.seed.seed_fixtures(3)  # The next journey: the same camera id, and the fixture gives it no footage
        self.assertEqual(again["camera_ids"][0], camera_id)
        self.assertFalse(run.exists(), "the earlier journey's run folder is still on disk")
        RecordingManager()._reconcile_run_folders()  # The recorder's pass over old run folders
        self.assertEqual(self.recordings_of(camera_id), 0)

    def test_footage_the_fixture_asks_for_is_still_there(self):
        seeded = self.seed.seed_fixtures(2, footage=True)
        self.assertEqual(self.recordings_of(seeded["camera_ids"][0]), 2)  # Camera 1: two intervals
        again = self.seed.seed_fixtures(2, footage=True)  # And seeding again leaves exactly that
        self.assertEqual(self.recordings_of(again["camera_ids"][0]), 2)
        from app.storage import camera_recordings_dir

        self.assertEqual(sorted(path.name for path in camera_recordings_dir(again["camera_ids"][0]).iterdir()), ["fixture-0000.mp4", "fixture-0150.mp4"])


if __name__ == "__main__":
    unittest.main()
