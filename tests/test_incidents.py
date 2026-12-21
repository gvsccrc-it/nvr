from __future__ import annotations

from tests.test_support import principal

import os
import tempfile
import unittest
import uuid
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app
from app.principal import administrator, current_user
from app.recording import RecordingManager
from app.store import connect, initialize


class IncidentApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.previous = {key: os.environ.get(key) for key in ("NVR_DB_PATH", "NVR_RECORDINGS_PATH", "NVR_STORAGE_VOLUMES", "NVR_STORAGE_PRESSURE_FREE_BYTES")}
        os.environ["NVR_DB_PATH"] = str(Path(self.temporary.name) / "state.sqlite3")
        self.recordings_root = Path(self.temporary.name) / "recordings"
        self.recordings_root.mkdir()
        os.environ["NVR_RECORDINGS_PATH"] = str(self.recordings_root)
        os.environ["NVR_STORAGE_VOLUMES"] = json.dumps({"default": ""})
        os.environ.pop("NVR_STORAGE_PRESSURE_FREE_BYTES", None)
        initialize()
        self.camera_id = str(uuid.uuid4())
        now = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        with connect() as db:
            db.execute("INSERT INTO users(username,password_hash,role) VALUES('operator','unused','operator')")
            self.operator_id = int(db.execute("SELECT id FROM users WHERE username='operator'").fetchone()[0])
            db.execute("INSERT INTO users(username,password_hash,role) VALUES('administrator','unused','administrator')")
            self.admin_id = int(db.execute("SELECT id FROM users WHERE username='administrator'").fetchone()[0])
            db.execute(
                "INSERT INTO cameras(id,name,stream_url_ciphertext,recording_enabled,recording_mode,recording_status,last_video_at,last_footage_write_at) "
                "VALUES(?,?,X'01',1,'continuous','reconnecting',?,?)",
                (self.camera_id, "Incident camera", now, now),
            )
        self.active_user = principal(self.operator_id, "operator", "operator")
        app.dependency_overrides[current_user] = lambda: self.active_user
        def require_admin():
            if self.active_user["role"] != "administrator":
                raise HTTPException(status_code=403, detail="administrator role required")
            return self.active_user
        app.dependency_overrides[administrator] = require_admin
        self.context = TestClient(app)
        self.client = self.context.__enter__()

    def tearDown(self):
        self.context.__exit__(None, None, None)
        app.dependency_overrides.pop(current_user, None)
        app.dependency_overrides.pop(administrator, None)
        for key, value in self.previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temporary.cleanup()

    def test_archiving_a_camera_recovers_its_open_incidents(self):
        from app.incidents import sync_incident

        with connect() as db:
            sync_incident(db, incident_key=f"recording:{self.camera_id}", camera_id=self.camera_id, fault_type="recording_stopped", summary="Recording stopped", active=True)
        self.active_user = principal(self.admin_id, "administrator", "administrator")
        self.assertEqual(self.client.delete(f"/api/cameras/{self.camera_id}").status_code, 204)
        with connect() as db:
            self.assertEqual(tuple(db.execute("SELECT state,fault_active FROM incidents").fetchone()), ("recovered", 0))

    def test_active_recording_fault_can_be_acknowledged_recovered_and_recur_after_restart(self):
        manager = RecordingManager()
        manager._sync_coverage(self.camera_id)
        response = self.client.get("/api/incidents")
        self.assertEqual(response.status_code, 200, response.text)
        incidents = response.json()["incidents"]
        self.assertEqual(len(incidents), 1)
        incident_id = incidents[0]["id"]
        self.assertEqual(incidents[0]["state"], "active")
        self.assertTrue(incidents[0]["fault_active"])

        acknowledged = self.client.post(f"/api/incidents/{incident_id}/acknowledge")
        self.assertEqual(acknowledged.status_code, 200, acknowledged.text)
        self.assertEqual(acknowledged.json()["state"], "acknowledged")
        self.assertTrue(acknowledged.json()["fault_active"])

        manager._sync_coverage(self.camera_id)
        listing = self.client.get("/api/incidents").json()["incidents"]
        self.assertEqual(len(listing), 1, "repeated observations should update the existing incident")
        self.assertEqual(listing[0]["state"], "acknowledged", "acknowledgement must not clear the active fault")

        now = datetime.now(timezone.utc).isoformat()
        with connect() as db:
            db.execute(
                "UPDATE cameras SET recording_status='recording',last_video_at=?,last_footage_write_at=? WHERE id=?",
                (now, now, self.camera_id),
            )
        manager._sync_coverage(self.camera_id)
        recovered = self.client.get("/api/incidents").json()["incidents"][0]
        self.assertEqual(recovered["state"], "recovered")
        self.assertFalse(recovered["fault_active"])

        self.context.__exit__(None, None, None)
        self.context = TestClient(app)
        self.client = self.context.__enter__()
        persisted = self.client.get("/api/incidents").json()["incidents"][0]
        self.assertEqual(persisted["id"], incident_id)
        self.assertEqual(persisted["state"], "recovered")
        with connect() as db:
            old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
            db.execute(
                "UPDATE cameras SET recording_status='reconnecting',last_footage_write_at=? WHERE id=?",
                (old, self.camera_id),
            )
        manager._sync_coverage(self.camera_id)
        recurrent = self.client.get("/api/incidents").json()["incidents"][0]
        self.assertEqual(recurrent["id"], incident_id)
        self.assertEqual(recurrent["state"], "active")
        self.assertEqual(recurrent["recurrence_count"], 2)
        self.assertEqual([event["event_type"] for event in recurrent["events"]], ["raised", "acknowledged", "recovered", "recurred"])

    def test_operator_cannot_acknowledge_unknown_incident(self):
        response = self.client.post("/api/incidents/not-an-incident/acknowledge")
        self.assertEqual(response.status_code, 404)

    def test_storage_pressure_groups_affected_cameras_and_recovers(self):
        # The recorder's own storage check (housekeeping.sync_storage_health) runs once as the client starts, in a thread, with the threshold as it was then: when it finished
        # between this test's request and its read, it marked the volume healthy again (main's run after #600). What is tested here is the
        # storage page's check, so the client is started again without that loop.
        self.context.__exit__(None, None, None)

        from app import housekeeping

        patch = mock.patch.object(housekeeping, "sync_storage_health", lambda: None)
        patch.start()
        self.addCleanup(patch.stop)
        self.context = TestClient(app)
        self.client = self.context.__enter__()
        os.environ["NVR_STORAGE_PRESSURE_FREE_BYTES"] = "9999999999999999"
        self.active_user = principal(self.admin_id, "administrator", "administrator")
        volume = self.client.get("/api/storage")
        self.assertEqual(volume.status_code, 200, volume.text)
        self.active_user = principal(self.operator_id, "operator", "operator")
        incident = self.storage_incident()
        self.assertTrue(incident["fault_active"])
        self.assertEqual(incident["details"]["affected_cameras"][0]["id"], self.camera_id)

        os.environ["NVR_STORAGE_PRESSURE_FREE_BYTES"] = "0"
        self.active_user = principal(self.admin_id, "administrator", "administrator")
        self.client.get("/api/storage")
        self.active_user = principal(self.operator_id, "operator", "operator")
        incident = self.storage_incident()
        self.assertEqual(incident["state"], "recovered")

    def storage_incident(self) -> dict:
        """The volume's incident, by its kind. The list is newest first, and the recorder raises one for this camera's unusable stream a few
        seconds after the client starts: taken as "the first in the list", that one was read as the volume's whenever it arrived between
        the two reads here (a slow CI shard, 21 December 2026)."""
        storage = [incident for incident in self.client.get("/api/incidents").json()["incidents"] if incident["fault_type"] == "storage"]
        self.assertEqual(len(storage), 1, storage)
        return storage[0]


class WorkerIncidentWebhookTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.previous = os.environ.get("NVR_DB_PATH")
        os.environ["NVR_DB_PATH"] = str(Path(self.temporary.name) / "state.sqlite3")
        initialize()
        with connect() as db:
            db.execute("INSERT INTO webhook_endpoints(id,name,target_url_ciphertext,signing_secret_ciphertext,events_json,enabled,created_at,updated_at) "
                       "VALUES('w','Receiver',X'00',X'00',?,1,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
                       (json.dumps(["system.failure", "system.recovered", "recording.failure", "recording.recovered"]),))

    def tearDown(self):
        if self.previous is None:
            os.environ.pop("NVR_DB_PATH", None)
        else:
            os.environ["NVR_DB_PATH"] = self.previous
        self.temporary.cleanup()

    def test_process_faults_that_do_not_stop_recording_notify_as_system_events(self):
        from app.incidents import sync_incident

        for worker in ("web", "exporter", "background", "rules"):
            with self.subTest(worker=worker), connect() as db:
                for active in (True, False):
                    sync_incident(db, incident_key=f"worker:{worker}", camera_id=None, fault_type=f"worker_{worker}",
                                  summary="stopped" if active else "running", active=active, details={})
                kinds = [row[0] for row in db.execute("SELECT event_type FROM webhook_deliveries WHERE payload_json LIKE ? ORDER BY created_at",
                                                     (f'%"fault_type":"worker_{worker}"%',))]
                self.assertEqual(kinds, ["system.failure", "system.recovered"])


if __name__ == "__main__":
    unittest.main()
