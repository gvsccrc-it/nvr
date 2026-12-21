"""An incident ends when nothing is left to end it (#734).

Two were listed as "still active" on the reporting site weeks after they were true: a camera's fault, open when the camera was archived,
and "the recorder process stopped", raised by a supervisor that was replaced (a redeploy) before the recorder came back."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from app import incidents
from app.migrations import m0114_archived_camera_incidents
from app.store import connect, initialize
from app.workers import liveness, supervisor

_ENV = ("NVR_DB_PATH", "NVR_CONTROL_DIR")


class Case(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.previous = {key: os.environ.get(key) for key in _ENV}
        os.environ["NVR_DB_PATH"] = str(Path(self.temporary.name) / "state.sqlite3")
        os.environ["NVR_CONTROL_DIR"] = str(Path(self.temporary.name) / "run")
        initialize()
        self.camera_id = str(uuid.uuid4())
        with connect() as db:
            db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext) VALUES(?,?,X'01')", (self.camera_id, "Camera"))

    def tearDown(self):
        for key, value in self.previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temporary.cleanup()

    def raise_fault(self, key: str = "recording", camera: bool = True) -> None:
        with connect() as db:
            incidents.sync_incident(db, incident_key=f"{key}:{self.camera_id}" if camera else key, camera_id=self.camera_id if camera else None,
                                    fault_type="recording_stopped", summary="Recording stopped", active=True)

    def archive(self) -> None:
        with connect() as db:
            db.execute("UPDATE cameras SET archived_at='2026-12-01T00:00:00+00:00',enabled=0 WHERE id=?", (self.camera_id,))

    def rows(self) -> list[dict]:
        with connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM incidents ORDER BY incident_key")]

    def events(self) -> list[str]:
        with connect() as db:
            return [row[0] for row in db.execute("SELECT event_type FROM incident_events ORDER BY id")]


class ArchivedCameraTests(Case):
    def test_archiving_recovers_the_cameras_open_incidents_and_leaves_the_others(self):
        self.raise_fault("recording")
        self.raise_fault("tamper")
        self.raise_fault("worker:recorder", camera=False)
        with connect() as db:
            self.assertEqual(incidents.close_for_camera(db, self.camera_id, "The camera was archived"), 2)
        states = {row["incident_key"].split(":")[0]: (row["state"], row["fault_active"]) for row in self.rows()}
        self.assertEqual(states, {"recording": ("recovered", 0), "tamper": ("recovered", 0), "worker": ("active", 1)})
        self.assertEqual(self.events().count("recovered"), 2)
        with connect() as db:
            self.assertEqual(incidents.close_for_camera(db, self.camera_id, "The camera was archived"), 0)
            self.assertEqual(incidents.list_incidents(db, "active")[0]["incident_key"], "worker:recorder")

    def test_the_recovery_says_why(self):
        self.raise_fault()
        with connect() as db:
            incidents.close_for_camera(db, self.camera_id, "The camera was archived")
            details = db.execute("SELECT details_json FROM incident_events WHERE event_type='recovered'").fetchone()[0]
        self.assertIn("The camera was archived", details)

    def test_a_fault_seen_after_archiving_raises_nothing(self):
        self.archive()
        self.raise_fault()
        self.assertEqual(self.rows(), [])

    def test_a_recovered_incident_does_not_recur_on_an_archived_camera(self):
        self.raise_fault()
        with connect() as db:
            incidents.close_for_camera(db, self.camera_id, "The camera was archived")
        self.archive()
        self.raise_fault()
        self.assertEqual([(row["state"], row["recurrence_count"]) for row in self.rows()], [("recovered", 1)])
        self.assertEqual(self.events(), ["raised", "recovered"])

    def test_a_camera_in_use_still_raises_and_recurs(self):
        self.raise_fault()
        with connect() as db:
            incidents.sync_incident(db, incident_key=f"recording:{self.camera_id}", camera_id=self.camera_id, fault_type="recording_stopped", summary="x", active=False)
        self.raise_fault()
        self.assertEqual(self.events(), ["raised", "recovered", "recurred"])

    def test_the_migration_recovers_the_ones_already_there_and_only_those(self):
        other = str(uuid.uuid4())
        with connect() as db:
            db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext) VALUES(?,?,X'01')", (other, "In use"))
            incidents.sync_incident(db, incident_key=f"recording:{other}", camera_id=other, fault_type="recording_stopped", summary="x", active=True)
        self.raise_fault()
        self.archive()
        with connect() as db:
            with self.assertRaises(RuntimeError):
                m0114_archived_camera_incidents.verify(db)
            m0114_archived_camera_incidents.upgrade(db)
            m0114_archived_camera_incidents.verify(db)
            counted = db.execute("SELECT event_count,(SELECT COUNT(*) FROM incident_events e WHERE e.incident_id=i.id) FROM incidents i WHERE camera_id=?", (self.camera_id,)).fetchone()
        self.assertEqual(tuple(counted), (2, 2))
        by_camera = {row["camera_id"]: row["state"] for row in self.rows()}
        self.assertEqual(by_camera, {self.camera_id: "recovered", other: "active"})


class ReplacedSupervisorTests(Case):
    def running_worker(self) -> supervisor.Worker:
        worker = supervisor.Worker("recorder", "app.workers.recorder")
        worker.process = type("Process", (), {"pid": os.getpid(), "poll": lambda self: None})()
        worker.started_at = time.monotonic()
        liveness.pulse("recorder")
        return worker

    def test_a_new_supervisor_recovers_the_incident_the_last_one_left(self):
        self.raise_fault("worker:recorder", camera=False)
        worker = self.running_worker()
        supervisor.Supervisor([worker])._watch(worker)
        self.assertEqual([(row["state"], row["fault_active"]) for row in self.rows()], [("recovered", 0)])
        self.assertFalse(worker.incident_active)

    def test_with_nothing_left_open_it_writes_nothing(self):
        worker = self.running_worker()
        supervisor.Supervisor([worker])._watch(worker)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.events(), [])
        self.assertFalse(worker.incident_active)

    def test_a_worker_that_is_not_running_yet_keeps_the_incident(self):
        self.raise_fault("worker:recorder", camera=False)
        worker = self.running_worker()
        liveness.pulse_path("recorder").unlink()
        supervisor.Supervisor([worker])._watch(worker)
        self.assertEqual([row["state"] for row in self.rows()], ["active"])


if __name__ == "__main__":
    unittest.main()
