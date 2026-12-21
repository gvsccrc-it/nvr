"""A camera set to be analysed on a low-resolution stream it does not have is analysed on its main stream, and a camera that cannot be
opened at all is tried less and less often (#735)."""
from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import camera_destination, detection
from app.credentials import encrypt
from app.main import app
from app.principal import current_user
from app.store import connect, initialize
from tests.test_support import principal

_ENV = ("NVR_DB_PATH", "NVR_RECORDINGS_PATH", "NVR_CREDENTIAL_KEY_PATH")


class Case(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.previous = {key: os.environ.get(key) for key in _ENV}
        root = Path(self.temporary.name)
        os.environ["NVR_DB_PATH"] = str(root / "state.sqlite3")
        os.environ["NVR_RECORDINGS_PATH"] = str(root / "recordings")
        os.environ["NVR_CREDENTIAL_KEY_PATH"] = str(root / "credentials.key")
        (root / "recordings").mkdir()
        initialize()
        self.with_sub, self.without_sub = str(uuid.uuid4()), str(uuid.uuid4())
        with connect() as db:
            db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'operator','unused','operator')")
            db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext,live_substream_url_ciphertext) VALUES(?,?,?,?)",
                       (self.with_sub, "Both streams", encrypt("rtsp://camera.example.test/main"), encrypt("rtsp://camera.example.test/low")))
            db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext) VALUES(?,?,?)", (self.without_sub, "Main only", encrypt("rtsp://other.example.test/main")))

    def tearDown(self):
        for key, value in self.previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temporary.cleanup()


class SourceTests(Case):
    def source(self, camera_id: str, use_substream: bool) -> str:
        with patch.object(camera_destination, "pin_url", lambda url, **_: url):
            return detection._camera_source(camera_id, use_substream)

    def test_the_low_resolution_stream_is_used_when_the_camera_has_one(self):
        self.assertEqual(self.source(self.with_sub, True), "rtsp://camera.example.test/low")
        self.assertEqual(self.source(self.with_sub, False), "rtsp://camera.example.test/main")

    def test_a_camera_without_one_is_analysed_on_its_main_stream(self):
        self.assertEqual(self.source(self.without_sub, True), "rtsp://other.example.test/main")

    def test_a_disabled_camera_is_still_refused(self):
        with connect() as db:
            db.execute("UPDATE cameras SET enabled=0 WHERE id=?", (self.without_sub,))
        with self.assertRaises(ValueError):
            self.source(self.without_sub, True)


class SettingsViewTests(Case):
    def test_the_settings_say_when_analysis_is_on_the_main_stream_for_lack_of_another(self):
        app.dependency_overrides[current_user] = lambda: principal(1, "operator", "operator")
        try:
            with TestClient(app) as client:
                missing = client.get(f"/api/cameras/{self.without_sub}/ai").json()
                present = client.get(f"/api/cameras/{self.with_sub}/ai").json()
        finally:
            app.dependency_overrides.pop(current_user, None)
        self.assertEqual((missing["use_substream"], missing["substream_missing"]), (True, True))
        self.assertEqual((present["use_substream"], present["substream_missing"]), (True, False))


class RetryTests(unittest.TestCase):
    def test_the_wait_doubles_from_five_seconds_to_five_minutes(self):
        self.assertEqual([detection.retry_delay(n) for n in range(0, 9)], [5, 5, 10, 20, 40, 80, 160, 300, 300])
        self.assertEqual(detection.retry_delay(10_000), 300)


class LoopTests(Case):
    def test_openings_that_give_no_frame_are_spaced_out_and_one_that_gave_frames_starts_again_at_five_seconds(self):
        import asyncio

        manager = detection.DetectionManager()
        outcomes = iter([RuntimeError("refused"), RuntimeError("refused"), RuntimeError("refused"), True, RuntimeError("refused")])
        waits: list[float] = []

        async def analyse(*_: object) -> bool:
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        async def sleep(seconds: float) -> None:
            waits.append(seconds)
            if len(waits) == 5:
                manager.stopping = True

        async def no_model(*_: object) -> None:
            return None

        async def run() -> None:
            with patch.object(manager, "_analyse_stream", analyse), patch.object(detection.asyncio, "sleep", sleep), \
                 patch.object(manager, "_attribute_model", no_model), patch.object(manager, "_reid_model", no_model), patch.object(manager, "_clip_model", no_model):
                await manager._run(self.without_sub, {"provider": "CPU"}, None)

        asyncio.run(run())
        self.assertEqual(waits, [5, 10, 20, 5, 5])


if __name__ == "__main__":
    unittest.main()
