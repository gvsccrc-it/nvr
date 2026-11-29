from __future__ import annotations

import io
import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.migrations as migrations
from app import backup
from app.application import create_app
from app.credentials import decrypt, encrypt
from app.store import connect, initialize
from tests.test_support import TEST_PASSWORD, principal, setup_code

PASSPHRASE = "correct horse battery staple"
FIXTURES = Path(__file__).parent / "fixtures"


class BackupCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.backups = root / "backups"
        self.recordings = root / "recordings"
        self.recordings.mkdir()
        self.environment = {
            "NVR_DB_PATH": str(root / "data" / "nvr.sqlite3"),
            "NVR_CREDENTIAL_KEY_PATH": str(root / "secrets" / "credentials.key"),
            "NVR_RECORDINGS_PATH": str(self.recordings),
            "NVR_BACKUP_PATH": str(self.backups),
            "NVR_CONTROL_DIR": str(root / "data" / "run"),
            "NVR_BACKUP_PASSPHRASE": PASSPHRASE,
        }
        self.previous = {key: os.environ.get(key) for key in (*self.environment, "NVR_BACKUP_KEEP", "NVR_STORAGE_VOLUMES")}
        os.environ.update(self.environment)
        os.environ.pop("NVR_STORAGE_VOLUMES", None)
        initialize()

    def tearDown(self):
        for key, value in self.previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temporary.cleanup()

    def _seed(self) -> None:
        with connect() as db:
            db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'keeper','unused','administrator')")
            db.execute("INSERT INTO camera_groups(id,name) VALUES('g1','Loading dock')")
            db.execute(
                "INSERT INTO cameras(id,name,stream_url_ciphertext,recording_mode,group_id) VALUES('c1','Dock East',?,'motion','g1')",
                (encrypt("rtsp://camera.invalid/stream?secret=fixture"),),
            )
            db.execute("UPDATE site_branding SET app_name='North Hall' WHERE singleton_id=1")


class BackupTests(BackupCase):
    def test_push_keys_survive_a_backup_and_restore(self):
        from app import push
        from cryptography.hazmat.primitives.asymmetric import ec

        self._seed()
        before = push.public_key()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        database = Path(os.environ["NVR_DB_PATH"])
        for leftover in (database, Path(f"{database}-wal"), Path(f"{database}-shm"), Path(os.environ["NVR_CREDENTIAL_KEY_PATH"])):
            leftover.unlink(missing_ok=True)
        initialize()
        self.assertNotEqual(push.public_key(), before)  # a new installation would have new keys

        backup.restore(archive, force=True)
        self.assertEqual(push.public_key(), before)
        # The restored private key still signs for the same public key, so existing subscriptions keep working.
        with connect() as db:
            private, public = push._keys(db)
        self.assertIsInstance(private, ec.EllipticCurvePrivateKey)
        self.assertTrue(push.vapid_header("https://push.example.com/abc", private, public).startswith("vapid t="))

    def _files(self) -> list[Path]:
        return sorted(self.backups.glob("*.nvrbackup"))

    def test_disabled_without_passphrase_and_never_writes_plaintext(self):
        os.environ.pop("NVR_BACKUP_PASSPHRASE")
        with TestClient(create_app(start_workers=False)) as client:
            self.assertEqual(client.post("/api/setup/admin", json={"username": "keeper", "password": TEST_PASSWORD, "setup_code": setup_code()}).status_code, 201)
            state = client.get("/api/backups").json()
            self.assertFalse(state["enabled"])
            self.assertIn("NVR_BACKUP_PASSPHRASE", state["disabled_reason"])
            refused = client.post("/api/backups")
            self.assertEqual(refused.status_code, 409)
        with self.assertRaises(backup.BackupError):
            backup.create_backup("manual")
        self.assertFalse(self.backups.exists() and any(self.backups.iterdir()))
        backup.sync_backup_incident()
        with connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM incidents WHERE fault_type='backup' AND fault_active=1").fetchone())

    def test_passphrase_can_come_from_a_secret_file(self):
        os.environ.pop("NVR_BACKUP_PASSPHRASE")
        secret_file = Path(self.temporary.name) / "backup-passphrase"
        secret_file.write_text(f"{PASSPHRASE}\n", encoding="utf-8")
        self.previous.setdefault("NVR_BACKUP_PASSPHRASE_FILE", os.environ.get("NVR_BACKUP_PASSPHRASE_FILE"))
        os.environ["NVR_BACKUP_PASSPHRASE_FILE"] = str(secret_file)
        self.assertIsNone(backup.disabled_reason())
        self.assertEqual(backup.passphrase(), PASSPHRASE)
        self._seed()
        created = backup.create_backup("manual")
        self.assertEqual([path.name for path in self._files()], [created["file_name"]])
        # A missing file reads as unset.
        os.environ["NVR_BACKUP_PASSPHRASE_FILE"] = str(secret_file.with_name("missing"))
        self.assertIn("NVR_BACKUP_PASSPHRASE", backup.disabled_reason())

    def test_requested_backup_runs_in_background_and_is_encrypted(self):
        self._seed()
        with TestClient(create_app()) as client:
            client.cookies.clear()
            with connect() as db:
                db.execute("DELETE FROM users")
            self.assertEqual(client.post("/api/setup/admin", json={"username": "keeper", "password": TEST_PASSWORD, "setup_code": setup_code()}).status_code, 201)
            anonymous = TestClient(client.app)  # no second lifespan: one backup manager only
            self.assertEqual(anonymous.post("/api/backups").status_code, 401)
            queued = client.post("/api/backups")
            self.assertEqual(queued.status_code, 202, queued.text)
            run_id = queued.json()["run"]["id"]
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                state = client.get("/api/backups").json()
                run = next(run for run in state["runs"] if run["id"] == run_id)
                if run["status"] in {"succeeded", "failed"}:
                    break
                time.sleep(0.2)
            self.assertEqual(run["status"], "succeeded", run)
            # A first start after the daily time also takes its scheduled backup, which can
            # finish just before or just after the requested one; the latest is the last success.
            latest = max((item for item in state["runs"] if item["status"] == "succeeded"), key=lambda item: item["finished_at"])
            self.assertEqual(state["last_success"]["id"], latest["id"])
            self.assertIn(latest["id"], {run_id} | {item["id"] for item in state["runs"] if item["kind"] == "scheduled"})
            self.assertFalse(state["stale"])
            self.assertIn(run["file_name"], [item["file_name"] for item in state["stored"]])
        archive = self.backups / run["file_name"]
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        content = archive.read_bytes()
        for plaintext in (b"SQLite format 3", b"Dock East", b"North Hall", Path(os.environ["NVR_CREDENTIAL_KEY_PATH"]).read_bytes()):
            self.assertNotIn(plaintext, content)
        with connect() as db:
            self.assertEqual(db.execute("SELECT action FROM audit_log WHERE resource_type='backup'").fetchone()[0], "backup_requested")

    def test_tampered_truncated_or_wrongly_unlocked_backups_are_refused(self):
        self._seed()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        original = archive.read_bytes()
        cases = {
            "altered": original[:200] + bytes([original[200] ^ 1]) + original[201:],
            "truncated": original[:-40],
            "trailing": original + b"x",
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(backup.BackupError):
                    backup.decrypt_stream(io.BytesIO(data), io.BytesIO(), PASSPHRASE)
        with self.assertRaisesRegex(backup.BackupError, "Wrong passphrase"):
            backup.decrypt_stream(io.BytesIO(original), io.BytesIO(), "a different passphrase")
        with self.assertRaisesRegex(backup.BackupError, "not an NVR configuration backup"):
            backup.decrypt_stream(io.BytesIO(b"PK\x03\x04" + original), io.BytesIO(), PASSPHRASE)

    def _members(self, archive: Path) -> dict[str, bytes]:
        import tarfile
        plain = io.BytesIO()
        backup.decrypt_stream(io.BytesIO(archive.read_bytes()), plain, PASSPHRASE)
        plain.seek(0)
        with tarfile.open(fileobj=plain, mode="r") as tar:
            return {member.name: tar.extractfile(member).read() for member in tar.getmembers()}

    def test_the_manifest_holds_each_files_sha256_and_a_restore_checks_it(self):
        import hashlib
        import json
        import tarfile
        self._seed()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        members = self._members(archive)
        manifest = json.loads(members["manifest.json"])
        self.assertEqual(manifest["files"], {name: hashlib.sha256(members[name]).hexdigest() for name in backup.MEMBERS})

        # Encrypted correctly, but the manifest names another hash for the database: refused before anything is replaced.
        manifest["files"]["nvr.sqlite3"] = hashlib.sha256(b"something else").hexdigest()
        members["manifest.json"] = json.dumps(manifest).encode()
        plain = io.BytesIO()
        with tarfile.open(fileobj=plain, mode="w") as tar:
            for name, data in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        forged = self.backups / "forged.nvrbackup"
        with forged.open("wb") as target:
            backup.encrypt_stream(io.BytesIO(plain.getvalue()), target, PASSPHRASE)
        database = Path(os.environ["NVR_DB_PATH"])
        before = database.read_bytes()
        with self.assertRaisesRegex(backup.BackupError, "Checksum mismatch for nvr.sqlite3"):
            backup.restore(forged, force=True)
        self.assertEqual(database.read_bytes(), before)

    def test_restore_round_trip_and_missing_footage_is_marked_unavailable(self):
        self._seed()
        present = self.recordings / "c1" / "present.mp4"
        present.parent.mkdir()
        present.write_bytes(b"footage")
        with connect() as db:
            for name, start, end in (("present", "10:00:00", "10:01:00"), ("missing", "10:01:00", "10:02:00")):
                db.execute(
                    "INSERT INTO recording_segments(camera_id,relative_path,starts_at,ends_at,size_bytes) VALUES('c1',?,?,?,7)",
                    (f"c1/{name}.mp4", f"2026-10-20T{start}+00:00", f"2026-10-20T{end}+00:00"),
                )
        archive = self.backups / backup.create_backup("manual")["file_name"]

        # Lose the installation: database replaced, key destroyed.
        database = Path(os.environ["NVR_DB_PATH"])
        for leftover in (database, Path(f"{database}-wal"), Path(f"{database}-shm"), Path(os.environ["NVR_CREDENTIAL_KEY_PATH"])):
            leftover.unlink(missing_ok=True)
        initialize()
        with connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cameras").fetchone()[0], 0)

        result = backup.restore(archive)
        self.assertTrue(backup.restore_marker().exists())
        self.assertTrue(result["previous_files"])
        with connect() as db:
            camera = db.execute("SELECT name,stream_url_ciphertext,group_id FROM cameras WHERE id='c1'").fetchone()
            self.assertEqual(db.execute("SELECT app_name FROM site_branding").fetchone()[0], "North Hall")
            self.assertEqual(db.execute("SELECT username FROM users WHERE id=1").fetchone()[0], "keeper")
        self.assertEqual((camera["name"], camera["group_id"]), ("Dock East", "g1"))
        self.assertEqual(decrypt(camera["stream_url_ciphertext"]), "rtsp://camera.invalid/stream?secret=fixture")

        outcome = backup.reconcile_after_restore()
        self.assertEqual(outcome["marked_unavailable"], 1)
        self.assertFalse(backup.restore_marker().exists())
        self.assertIsNone(backup.reconcile_after_restore())

        from app.principal import current_user

        app = create_app(start_workers=False)
        app.dependency_overrides[current_user] = lambda: principal(1, "keeper", "administrator")
        with TestClient(app) as client:
            listed = {segment["starts_at"][11:19]: segment for segment in client.get("/api/cameras/c1/segments").json()["segments"]}
            self.assertTrue(listed["10:00:00"]["available"])
            self.assertFalse(listed["10:01:00"]["available"])
            self.assertIsNone(listed["10:01:00"]["media_url"])
            timeline = client.post("/api/playback/timeline", json={
                "camera_ids": ["c1"], "start": "2026-10-20T10:00:00Z", "end": "2026-10-20T10:02:00Z",
            }).json()["cameras"][0]
        self.assertEqual(len(timeline["segments"]), 1)
        self.assertEqual([(gap["state"], gap["reason"]) for gap in timeline["gaps"]],
                         [("failure", "Footage file was not found after a configuration restore")])

    def test_a_restore_writes_only_the_database_and_key_unencrypted(self):
        # Restoring used to decrypt the whole backup to a tar next to the database, then unpack it: two unencrypted copies again.
        self._seed()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        database = Path(os.environ["NVR_DB_PATH"])
        listings: list[set[str]] = []
        real_read = backup._Opener.read

        def watching(opener, size=-1):
            staging = next(database.parent.glob(".restore-*"), None)
            if staging is not None:
                listings.append({item.name for item in staging.iterdir()})
            return real_read(opener, size)

        with patch.object(backup._Opener, "read", watching):
            backup.restore(archive, force=True)
        self.assertTrue(listings)
        self.assertTrue(all(listing <= {"nvr.sqlite3", "credentials.key"} for listing in listings), listings[:3])
        with connect() as db:
            self.assertEqual(db.execute("SELECT name FROM cameras WHERE id='c1'").fetchone()[0], "Dock East")

    def test_a_restore_without_room_is_refused_and_changes_nothing(self):
        self._seed()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        database = Path(os.environ["NVR_DB_PATH"])
        before = database.read_bytes()
        real = shutil.disk_usage
        with patch.object(backup.shutil, "disk_usage", lambda folder: real(folder)._replace(free=1 << 20)), \
                self.assertRaisesRegex(backup.BackupError, "Not enough free space to restore: it needs about .* and there is 1 MB"):
            backup.restore(archive, force=True)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(sorted(item.name for item in database.parent.glob("*before-restore*")), [])
        self.assertEqual(list(database.parent.glob(".restore-*")), [])

    def test_a_backup_cut_short_is_refused_before_anything_is_replaced(self):
        self._seed()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        cut = self.backups / "cut.nvrbackup"
        cut.write_bytes(archive.read_bytes()[:-40])  # Its final chunk is lost
        database = Path(os.environ["NVR_DB_PATH"])
        before = database.read_bytes()
        with self.assertRaises(backup.BackupError):
            backup.restore(cut, force=True)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(sorted(item.name for item in database.parent.glob("*before-restore*")), [])
        self.assertEqual(list(database.parent.glob(".restore-*")), [])

    def test_restore_refuses_a_running_installation_and_unmounted_recordings_defer_reconciliation(self):
        self._seed()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        with connect() as db:
            db.execute("INSERT INTO worker_status(name,state,heartbeat_at) VALUES('recorder','running',?)", (datetime.now(timezone.utc).isoformat(),))
        with self.assertRaisesRegex(backup.BackupError, "appears to be running"):
            backup.restore(archive)
        backup.restore(archive, force=True)
        os.environ["NVR_RECORDINGS_PATH"] = str(self.recordings / "not-mounted")
        self.assertIsNone(backup.reconcile_after_restore())
        self.assertTrue(backup.restore_marker().exists())

    def test_old_backups_are_pruned(self):
        os.environ["NVR_BACKUP_KEEP"] = "2"
        names = [backup.create_backup("manual")["file_name"] for _ in range(4)]
        self.assertEqual([path.name for path in self._files()], names[-2:])

    def test_a_standbys_sync_backups_never_push_out_the_others(self):
        # A primary with a standby makes a "failover" backup every few minutes (#342).
        os.environ["NVR_BACKUP_KEEP"] = "4"
        kept = [backup.create_backup(kind)["file_name"] for kind in ("pre_migration", "scheduled", "scheduled", "manual")]
        syncs = [backup.create_backup("failover")["file_name"] for _ in range(6)]
        self.assertEqual(sorted(path.name for path in self._files()), sorted(kept + syncs[-backup.FAILOVER_KEEP:]))
        newer = backup.create_backup("scheduled")["file_name"]
        self.assertEqual(sorted(path.name for path in self._files()), sorted(kept[1:] + [newer] + syncs[-backup.FAILOVER_KEEP:]))

    def test_schedule_runs_once_per_day_after_the_site_time(self):
        def due(moment: str) -> bool:
            return backup.scheduled_run_due(datetime.fromisoformat(moment))

        with connect() as db:
            db.execute("UPDATE site_display_settings SET time_zone='America/Chicago'")
        self.assertTrue(due("2026-10-22T12:00:00+00:00"))
        with connect() as db:
            db.execute("INSERT INTO backup_runs(id,kind,status,created_at) VALUES('s1','scheduled','succeeded','2026-10-22T07:20:00.000Z')")
        self.assertFalse(due("2026-10-22T12:00:00+00:00"))
        # 02:16 Chicago on the next day is still before that day's 02:17 boundary.
        self.assertFalse(due("2026-10-23T07:16:00+00:00"))
        self.assertTrue(due("2026-10-23T07:18:00+00:00"))

    def test_failed_and_stale_backups_raise_an_incident_that_recovers(self):
        self.backups.parent.mkdir(exist_ok=True)
        self.backups.write_text("not a directory")
        run = backup.start_scheduled_run()
        with self.assertRaises(backup.BackupError):
            backup.execute_run(run)
        with connect() as db:
            incident = db.execute("SELECT * FROM incidents WHERE fault_type='backup'").fetchone()
            delivery_type = db.execute(
                "SELECT event_type FROM incident_events WHERE incident_id=?", (incident["id"],)
            ).fetchone()
        self.assertEqual(incident["state"], "active")
        self.assertIn("not writable", incident["summary"])
        self.assertIsNotNone(delivery_type)

        self.backups.unlink()
        backup.execute_run(backup.start_scheduled_run())
        with connect() as db:
            self.assertEqual(db.execute("SELECT state FROM incidents WHERE fault_type='backup'").fetchone()[0], "recovered")
            db.execute("UPDATE backup_runs SET finished_at='2026-01-01T00:00:00.000Z'")
        backup.sync_backup_incident()
        with connect() as db:
            self.assertEqual(db.execute("SELECT state,summary FROM incidents WHERE fault_type='backup'").fetchone()[0], "active")

    def test_pre_migration_hook_backs_up_a_database_before_it_changes(self):
        database = Path(os.environ["NVR_DB_PATH"])
        for leftover in (database, Path(f"{database}-wal"), Path(f"{database}-shm")):
            leftover.unlink(missing_ok=True)
        import sqlite3

        legacy = sqlite3.connect(database)
        legacy.executescript((FIXTURES / "legacy_grouped_motion.sql").read_text())
        legacy.close()
        with patch.object(migrations, "pre_migration_hooks", [backup.pre_migration_backup]):
            initialize()
        files = self._files()
        self.assertEqual(len(files), 1)
        self.assertIn("pre-migration", files[0].name)

    # --- space (#328) ---------------------------------------------------------------

    def _leftovers(self) -> list[str]:
        """Anything a backup leaves next to the database or among the backups besides finished backups."""
        database = Path(os.environ["NVR_DB_PATH"])
        return sorted([item.name for item in database.parent.glob(".backup-*")] + [item.name for item in self.backups.glob(".*.partial")])

    def test_a_backup_without_room_is_refused_up_front_and_leaves_the_good_one_alone(self):
        good = backup.create_backup("manual")["file_name"]
        before = (self.backups / good).read_bytes()
        database = Path(os.environ["NVR_DB_PATH"])
        real = shutil.disk_usage

        def nearly_full(folder):
            usage = real(folder)
            return usage._replace(free=(1 << 20) if Path(folder) == database.parent else usage.free)

        with patch.object(backup.shutil, "disk_usage", nearly_full), self.assertRaises(backup.BackupError) as caught:
            backup.create_backup("manual")
        message = str(caught.exception)
        self.assertIn("Not enough free space for a backup", message)
        self.assertIn(f"free in {database.parent}", message)
        self.assertIn("and there is 1 MB", message)
        self.assertEqual([path.name for path in self._files()], [good])
        self.assertEqual((self.backups / good).read_bytes(), before)
        self.assertEqual(self._leftovers(), [])

    def test_on_one_disk_the_check_counts_the_snapshot_and_the_encrypted_backup(self):
        database = Path(os.environ["NVR_DB_PATH"])
        self.backups.mkdir(exist_ok=True)
        snapshot = backup._database_bytes(database)
        real = shutil.disk_usage
        # Room for the snapshot and the margin, but not for the encrypted backup as well: the database and the backups share a disk here.
        with patch.object(backup.shutil, "disk_usage", lambda folder: real(folder)._replace(free=snapshot + backup.SPACE_MARGIN + 1)):
            with self.assertRaises(backup.BackupError):
                backup.create_backup("manual")
        self.assertEqual(self._files(), [])
        self.assertEqual(self._leftovers(), [])

    def test_a_backup_that_would_leave_less_than_the_disks_reserve_is_refused_and_logged(self):
        """Room for the backup itself is not enough: 5% of the disk (at least 256 MB) must stay free after it, so it never fills the disk (#634)."""
        good = backup.create_backup("manual")["file_name"]
        total = 100 << 30
        real = shutil.disk_usage
        # 4 GB free: plenty for this small backup, but less than the 5 GB a 100 GB disk keeps free.
        with patch.object(backup.shutil, "disk_usage", lambda folder: real(folder)._replace(total=total, free=4 << 30)), \
                self.assertLogs(backup.logger, level="ERROR") as logged, self.assertRaises(backup.BackupError) as caught:
            backup.create_backup("manual")
        self.assertIn("Not enough free space for a backup", str(caught.exception))
        self.assertIn("5.0 GB left free after it so the disk never fills", str(caught.exception))
        self.assertIn("Not enough free space for a backup", logged.output[0])
        self.assertEqual([path.name for path in self._files()], [good])
        self.assertEqual(self._leftovers(), [])
        with patch.object(backup.shutil, "disk_usage", lambda folder: real(folder)._replace(total=total, free=6 << 30)):
            backup.create_backup("manual")
        self.assertEqual(len(self._files()), 2)

    def test_a_disk_that_fills_while_writing_leaves_nothing_behind(self):
        good = backup.create_backup("manual")["file_name"]
        import errno

        def full(_descriptor):
            raise OSError(errno.ENOSPC, "No space left on device")

        with patch.object(backup.os, "fsync", full), self.assertRaises(backup.BackupError) as caught:
            backup.create_backup("manual")
        self.assertEqual(str(caught.exception), "Could not write the backup: No space left on device")
        self.assertEqual([path.name for path in self._files()], [good])
        self.assertEqual(self._leftovers(), [])

    def test_only_the_one_snapshot_is_ever_unencrypted_on_disk(self):
        # The archive used to be written in full next to the snapshot before it was encrypted: two plaintext copies of the database.
        database = Path(os.environ["NVR_DB_PATH"])
        with connect() as db:
            db.execute("CREATE TABLE padding(value BLOB)")
            db.executemany("INSERT INTO padding VALUES(?)", [(os.urandom(64 << 10),) for _ in range(64)])  # A database of several megabytes
        listings: list[dict[str, int]] = []
        real_write = backup._Sealer.write

        def watching(sealer, data):
            if len(listings) < 64:  # What is in the staging folder while the backup is being encrypted
                staging = next(database.parent.glob(".backup-*"))
                listings.append({item.name: item.stat().st_size for item in staging.iterdir()})
            return real_write(sealer, data)

        with patch.object(backup._Sealer, "write", watching):
            result = backup.create_backup("manual")
        self.assertTrue(listings)
        self.assertTrue(all(set(listing) == {"nvr.sqlite3"} for listing in listings), listings[:3])
        restored = io.BytesIO()
        with (self.backups / result["file_name"]).open("rb") as sealed:
            backup.decrypt_stream(sealed, restored, PASSPHRASE)
        self.assertGreater(len(restored.getvalue()), 4 << 20)  # The whole database went in

    def test_the_encrypted_format_round_trips_at_chunk_boundaries(self):
        for size in (0, 1, backup.CHUNK_BYTES - 1, backup.CHUNK_BYTES, backup.CHUNK_BYTES + 1, 3 * backup.CHUNK_BYTES):
            plain = os.urandom(size)
            sealed, opened = io.BytesIO(), io.BytesIO()
            backup.encrypt_stream(io.BytesIO(plain), sealed, PASSPHRASE)
            sealed.seek(0)
            backup.decrypt_stream(sealed, opened, PASSPHRASE)
            self.assertEqual(opened.getvalue(), plain, size)
            chunks = max(1, -(-size // backup.CHUNK_BYTES))  # Whole chunks, the last one marked final; an empty backup is one empty chunk
            self.assertEqual(len(sealed.getvalue()), len(backup.MAGIC) + 36 + chunks * (4 + 16) + size, size)

    def test_cli_restore_reports_errors_without_traceback(self):
        missing = self.backups / "none.nvrbackup"
        self.backups.mkdir(exist_ok=True)
        missing.write_bytes(b"junk")
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(backup.main(["restore", str(missing), "--force"]), 1)
        self.assertIn("not an NVR configuration backup", stderr.getvalue())


class VerifyTests(BackupCase):
    """``python -m app.backup verify <file>``: whether a backup could be restored, checked without changing anything."""

    def leftovers(self) -> list[str]:
        return sorted(path.name for path in Path(os.environ["NVR_DB_PATH"]).parent.iterdir() if path.name.startswith(".verify-"))

    def test_a_good_backup_is_reported_and_the_installation_is_untouched(self):
        self._seed()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        database = Path(os.environ["NVR_DB_PATH"])
        with connect() as db:
            db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext,recording_mode) VALUES('c2','Added after the backup',X'01','disabled')")
        before = database.read_bytes()
        report = backup.verify(archive)
        self.assertEqual(report["database_integrity"], "ok")
        self.assertEqual(report["kind"], "manual")
        self.assertEqual((report["cameras"], report["users"]), (1, 1))  # What the backup holds, not the live database's two cameras
        self.assertIsNotNone(report["schema_version"])
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(self.leftovers(), [])  # Nothing unencrypted is left behind

    def test_it_runs_while_the_nvr_is_running(self):
        # Unlike a restore, a check changes nothing, so a running installation is no reason to refuse it.
        self._seed()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        with patch.object(backup, "_installation_running", return_value=True):
            self.assertEqual(backup.verify(archive)["database_integrity"], "ok")

    def test_a_damaged_or_wrongly_unlocked_backup_fails_and_leaves_nothing_behind(self):
        self._seed()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        original = archive.read_bytes()
        damaged = self.backups / "damaged.nvrbackup"
        damaged.write_bytes(original[:200] + bytes([original[200] ^ 1]) + original[201:])
        with self.assertRaises(backup.BackupError):
            backup.verify(damaged)
        with patch.dict(os.environ, {"NVR_BACKUP_PASSPHRASE": "a different passphrase"}):
            with self.assertRaisesRegex(backup.BackupError, "Wrong passphrase"):
                backup.verify(archive)
        with self.assertRaisesRegex(backup.BackupError, "There is no backup"):
            backup.verify(self.backups / "missing.nvrbackup")
        self.assertEqual(self.leftovers(), [])

    def test_a_database_that_fails_its_integrity_check_is_reported(self):
        self._seed()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        real = backup.sqlite3.connect

        class Damaged:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, sql, *args):
                if sql.startswith("PRAGMA integrity_check"):
                    return self.connection.execute("SELECT 'row 3 missing from index'")
                return self.connection.execute(sql, *args)

            def close(self):
                self.connection.close()

        with patch.object(backup.sqlite3, "connect", lambda *args, **kwargs: Damaged(real(*args, **kwargs))):
            with self.assertRaisesRegex(backup.BackupError, "failed its integrity check"):
                backup.verify(archive)

    def test_the_command_prints_the_report_or_the_error(self):
        self._seed()
        archive = self.backups / backup.create_backup("manual")["file_name"]
        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(backup.main(["verify", str(archive)]), 0)
        self.assertIn('"database_integrity": "ok"', stdout.getvalue())
        junk = self.backups / "junk.nvrbackup"
        junk.write_bytes(b"junk")
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(backup.main(["verify", str(junk)]), 1)
        self.assertIn("not an NVR configuration backup", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
