"""The status page can tell a worker that stopped today, and why, from one that stopped often long ago (#733)."""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.incidents import sync_incident
from app.store import connect, initialize
from app.workers import liveness

_ENV = ("NVR_DB_PATH", "NVR_CONTROL_DIR")


class RestartReportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.previous = {key: os.environ.get(key) for key in _ENV}
        os.environ["NVR_DB_PATH"] = str(Path(self.temporary.name) / "state.sqlite3")
        os.environ["NVR_CONTROL_DIR"] = str(Path(self.temporary.name) / "run")
        initialize()

    def tearDown(self):
        for key, value in self.previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temporary.cleanup()

    def stop(self, worker: str, reason: str) -> None:
        with connect() as db:
            sync_incident(db, incident_key=f"worker:{worker}", camera_id=None, fault_type=f"worker_{worker}", summary="stopped", active=True, details={"reason": reason})
            sync_incident(db, incident_key=f"worker:{worker}", camera_id=None, fault_type=f"worker_{worker}", summary="running again", active=False, details={"worker": worker})

    def worker(self, name: str) -> dict[str, object]:
        return next(item for item in liveness.report(True) if item["name"] == name)

    def test_a_worker_that_never_stopped_has_no_recent_stops_and_no_reason(self):
        self.assertEqual((self.worker("recorder")["restarts_24h"], self.worker("recorder")["last_exit_reason"]), (0, None))

    def test_stops_in_the_last_day_are_counted_for_their_own_worker_with_the_last_reason(self):
        self.stop("recorder", "exited by itself")
        self.stop("recorder", "killed by the kernel: a process in the container was killed for lack of memory")
        self.stop("ai", "killed by signal 15")
        recorder, ai, web = self.worker("recorder"), self.worker("ai"), self.worker("web")
        self.assertEqual((recorder["restarts_24h"], recorder["last_exit_reason"]), (2, "killed by the kernel: a process in the container was killed for lack of memory"))
        self.assertEqual((ai["restarts_24h"], ai["last_exit_reason"]), (1, "killed by signal 15"))
        self.assertEqual((web["restarts_24h"], web["last_exit_reason"]), (0, None))

    def test_a_stop_from_before_the_last_day_is_not_counted_and_its_reason_is_still_given(self):
        self.stop("recorder", "exited by itself")
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        with connect() as db:
            db.execute("UPDATE incident_events SET occurred_at=?", (old,))
        recorder = self.worker("recorder")
        self.assertEqual((recorder["restarts_24h"], recorder["last_exit_reason"]), (0, "exited by itself"))

    def test_the_recovery_note_is_not_taken_for_the_reason(self):
        self.stop("recorder", "exited by itself")
        self.assertEqual(self.worker("recorder")["last_exit_reason"], "exited by itself")


if __name__ == "__main__":
    unittest.main()
