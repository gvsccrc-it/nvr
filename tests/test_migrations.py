from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import app.migrations as migrations
from app.migrations import m0001_baseline
from app.store import connect, database_path, initialize

FIXTURES = Path(__file__).parent / "fixtures"
ALL_VERSIONS = [version for version, _ in migrations.MIGRATIONS]


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.previous = os.environ.get("NVR_DB_PATH")
        self.path = Path(self.temporary.name) / "state.sqlite3"
        os.environ["NVR_DB_PATH"] = str(self.path)

    def tearDown(self):
        if self.previous is None:
            os.environ.pop("NVR_DB_PATH", None)
        else:
            os.environ["NVR_DB_PATH"] = self.previous
        self.temporary.cleanup()

    def _load(self, script: str) -> None:
        db = sqlite3.connect(self.path, isolation_level=None)
        try:
            db.executescript(script)
        finally:
            db.close()

    def _versions(self) -> list[int]:
        with connect() as db:
            return [row[0] for row in db.execute("SELECT version FROM schema_migrations ORDER BY version")]

    def _copies(self) -> list[Path]:
        return sorted(self.path.parent.glob(f"{self.path.name}.pre-migration-*"))

    def _rows(self, db: sqlite3.Connection, table: str, columns: list[str] | None = None) -> list[tuple]:
        selected = ",".join(columns) if columns else "*"
        return [tuple(row) for row in db.execute(f"SELECT {selected} FROM {table} ORDER BY rowid")]

    def _columns(self, db: sqlite3.Connection, table: str) -> list[str]:
        return [row[1] for row in db.execute(f"PRAGMA table_info({table})")]

    def test_fresh_database_is_created_by_migrations_and_rerun_is_a_no_op(self):
        initialize()
        self.assertEqual(self._versions(), ALL_VERSIONS)
        self.assertEqual(self._copies(), [])
        initialize()
        self.assertEqual(self._versions(), ALL_VERSIONS)
        with connect() as db:
            m0001_baseline.verify(db)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_unversioned_current_schema_is_stamped_without_changing_data(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        m0001_baseline.upgrade(db)
        db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'admin','unused','administrator')")
        db.execute("INSERT INTO camera_groups(id,name) VALUES('g1','Dock')")
        db.execute(
            "INSERT INTO cameras(id,name,stream_url_ciphertext,created_at,updated_at,group_id) "
            "VALUES('c1','Dock East',x'00','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z','g1')"
        )
        db.execute("INSERT INTO camera_group_memberships(group_id,camera_id) VALUES('g1','c1')")
        tables = ("users", "camera_groups", "cameras", "camera_group_memberships")
        columns = {table: self._columns(db, table) for table in tables}
        before = {table: self._rows(db, table, columns[table]) for table in tables}
        db.close()

        initialize()

        self.assertEqual(self._versions(), ALL_VERSIONS)
        with connect() as db:
            # Later migrations may add columns; every value that existed is unchanged.
            after = {table: self._rows(db, table, columns[table]) for table in tables}
        self.assertEqual(after, before)
        self.assertEqual(len(self._copies()), 1)

    def test_legacy_databases_upgrade_and_keep_their_records(self):
        for fixture in ("legacy_single_camera.sql", "legacy_grouped_motion.sql"):
            with self.subTest(fixture=fixture):
                for leftover in self.path.parent.iterdir():
                    leftover.unlink()
                self._load((FIXTURES / fixture).read_text())

                initialize()

                self.assertEqual(self._versions(), ALL_VERSIONS)
                with connect() as db:
                    m0001_baseline.verify(db)
                    self.assertEqual(db.execute("SELECT username FROM users WHERE id=1").fetchone()[0], "fixture-admin")
                    session = db.execute("SELECT session_id,user_id FROM sessions").fetchone()
                    self.assertEqual(session["user_id"], 1)
                    self.assertTrue(session["session_id"])
                    camera = db.execute("SELECT name,recording_enabled FROM cameras WHERE id='camera-a'").fetchone()
                    self.assertEqual(camera["name"], "Fixture Camera A")
                    segment = db.execute("SELECT relative_path FROM recording_segments WHERE camera_id='camera-a'").fetchone()
                    self.assertEqual(segment["relative_path"], "camera-a/2026/01/01/000000.mp4")
                    if fixture == "legacy_grouped_motion.sql":
                        membership = db.execute("SELECT group_id FROM camera_group_memberships WHERE camera_id='camera-a'").fetchone()
                        self.assertEqual(membership["group_id"], "group-lobby")
                copies = self._copies()
                self.assertEqual(len(copies), 1)
                copy = sqlite3.connect(copies[0])
                try:
                    tables = {row[0] for row in copy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                finally:
                    copy.close()
                self.assertNotIn("schema_migrations", tables)
                self.assertEqual(copies[0].stat().st_mode & 0o777, 0o600)

    def test_upgraded_legacy_database_serves_the_application(self):
        self._load((FIXTURES / "legacy_grouped_motion.sql").read_text())
        from app.main import app

        with TestClient(app) as client:
            status = client.get("/api/setup/status")
        self.assertEqual(status.status_code, 200)
        self.assertFalse(status.json()["setup_required"])
        self.assertEqual(self._versions(), ALL_VERSIONS)

    def test_rebuild_database_gains_detections_with_its_data_intact(self):
        rebuild = [(version, module) for version, module in migrations.MIGRATIONS if version <= 6]
        with mock.patch.object(migrations, "MIGRATIONS", rebuild):
            initialize()
        with connect() as db:
            db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'admin','unused','administrator')")
            db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext) VALUES('c1','Dock East',x'00')")
            db.execute("INSERT INTO recording_segments(camera_id,relative_path,starts_at,ends_at,size_bytes) "
                       "VALUES('c1','c1/a.mp4','2026-10-01T00:00:00+00:00','2026-10-01T00:01:00+00:00',10)")
            db.execute("INSERT INTO ai_observations(id,camera_id,label,confidence,box_json,first_seen_at,last_seen_at,frame_width,frame_height,model_id,model_version) "
                       "VALUES('o1','c1','person',0.8,'{}','2026-10-01T00:00:10+00:00','2026-10-01T00:00:20+00:00',448,256,'m','v')")
            tables = ("users", "cameras", "recording_segments", "ai_observations")
            # Later migrations may add columns; the data in the existing ones must be untouched.
            columns = {table: self._columns(db, table) for table in tables}
            before = {table: self._rows(db, table, columns[table]) for table in tables}

        initialize()

        self.assertEqual(self._versions(), ALL_VERSIONS)
        with connect() as db:
            self.assertEqual({table: self._rows(db, table, columns[table]) for table in tables}, before)
            self.assertEqual(db.execute("SELECT count(*) FROM ai_detections").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM ai_tracks").fetchone()[0], 0)
        self.assertEqual(len(self._copies()), 1)

    def test_coverage_reasons_confirm_open_intervals_and_code_existing_ones(self):
        before = [(version, module) for version, module in migrations.MIGRATIONS if version <= 15]
        with mock.patch.object(migrations, "MIGRATIONS", before):
            initialize()
        with connect() as db:
            db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext) VALUES('c1','Dock East',x'00')")
            for kind, reason, ends in (("covered", "Fresh video and expected recording writes are present", "2026-10-02T00:00:00+00:00"),
                                       ("expected_idle", "Recording is disabled by camera or schedule policy", "2026-10-03T00:00:00+00:00"),
                                       ("failure", "Camera stream is unavailable", "2026-10-04T00:00:00+00:00"),
                                       ("uncertain", "No fresh decodable video has been observed", None)):
                db.execute("INSERT INTO coverage_intervals(camera_id,coverage_kind,reason,starts_at,ends_at) VALUES('c1',?,?,'2026-10-01T00:00:00+00:00',?)", (kind, reason, ends))

        initialize()

        with connect() as db:
            rows = db.execute("SELECT coverage_kind,reason_code,checked_at FROM coverage_intervals ORDER BY id").fetchall()
        self.assertEqual([row["reason_code"] for row in rows], [None, "recording_disabled", "camera_offline", "unknown"])
        # Only the interval still open is confirmed, and as of the upgrade, so no outage is invented for the weeks before it.
        self.assertEqual([row["checked_at"] is not None for row in rows], [False, False, False, True])
        self.assertGreater(rows[3]["checked_at"], "2026-10-24")

    def test_rules_start_after_detections_stored_before_the_upgrade(self):
        before_rules = [(version, module) for version, module in migrations.MIGRATIONS if version <= 7]
        with mock.patch.object(migrations, "MIGRATIONS", before_rules):
            initialize()
        with connect() as db:
            db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'admin','unused','administrator')")
            db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext) VALUES('c1','Dock East',x'00')")
            db.execute("INSERT INTO ai_tracks(id,camera_id,label,first_seen_at,last_seen_at,model_id,model_version,provider) "
                       "VALUES('t1','c1','person','2026-10-01T00:00:00+00:00','2026-10-01T00:00:00+00:00','m','v','CPU')")
            for second in range(3):
                db.execute("INSERT INTO ai_detections(camera_id,track_id,detected_at,label,confidence,box_x,box_y,box_width,box_height,model_id,model_version,provider) "
                           "VALUES('c1','t1',?,'person',0.9,0.1,0.1,0.1,0.1,'m','v','CPU')", (f"2026-10-01T00:00:0{second}+00:00",))

        initialize()

        self.assertEqual(self._versions(), ALL_VERSIONS)
        from app.rules import process_pending
        self.assertEqual(process_pending(), 0)

    def test_unrecognised_database_is_refused_untouched(self):
        self._load("CREATE TABLE inventory(id INTEGER PRIMARY KEY); INSERT INTO inventory VALUES(7);")
        original = self.path.read_bytes()

        with self.assertRaisesRegex(migrations.MigrationError, "not a recognized NVR database"):
            initialize()

        db = sqlite3.connect(self.path)
        try:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            db.close()
        self.assertEqual(tables, {"inventory"})
        self.assertEqual(self._copies(), [])
        self.assertEqual(self.path.read_bytes()[:100], original[:100])

    def test_database_that_cannot_reach_the_baseline_is_not_stamped(self):
        self._load(
            "CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT, role TEXT, created_at TEXT);"
            "CREATE TABLE ai_runtime_settings(singleton_id INTEGER PRIMARY KEY);"
        )
        with self.assertRaises(migrations.MigrationError):
            initialize()
        db = sqlite3.connect(self.path)
        try:
            recorded = db.execute(
                "SELECT count(*) FROM sqlite_master WHERE name='schema_migrations'"
            ).fetchone()[0] and db.execute("SELECT count(*) FROM schema_migrations").fetchone()[0]
        finally:
            db.close()
        self.assertFalse(recorded)
        self.assertEqual(len(self._copies()), 1)

    def test_newer_schema_is_refused(self):
        initialize()
        with connect() as db:
            db.execute("INSERT INTO schema_migrations(version,name,applied_at) VALUES(999,'future','2030-01-01T00:00:00Z')")
        with self.assertRaisesRegex(migrations.MigrationError, "newer release"):
            initialize()

    def test_failed_migration_rolls_back_and_keeps_the_copy(self):
        initialize()
        with connect() as db:
            db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'admin','unused','administrator')")

        def broken(db):
            db.execute("CREATE TABLE half_applied(id INTEGER)")
            db.execute("UPDATE users SET username='changed'")
            raise ValueError("deliberate failure")

        failing = types.SimpleNamespace(NAME="deliberate", upgrade=broken)
        next_version = migrations.latest_version() + 1
        with mock.patch.object(migrations, "MIGRATIONS", [*migrations.MIGRATIONS, (next_version, failing)]):
            with self.assertRaisesRegex(migrations.MigrationError, f"Schema migration {next_version} .*pre-migration copy"):
                initialize()

        self.assertEqual(self._versions(), ALL_VERSIONS)
        with connect() as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='half_applied'").fetchone())
            self.assertEqual(db.execute("SELECT username FROM users WHERE id=1").fetchone()[0], "admin")
        self.assertEqual(len(self._copies()), 1)

    def test_pre_migration_hook_runs_and_copies_are_bounded(self):
        initialize()
        with connect() as db:
            db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'admin','unused','administrator')")
        calls = []
        first = migrations.latest_version() + 1
        for version in range(first, first + 5):
            step = types.SimpleNamespace(NAME=f"step{version}", upgrade=lambda db: None)
            with mock.patch.object(migrations, "MIGRATIONS", [*migrations.MIGRATIONS, *[
                (number, types.SimpleNamespace(NAME=f"step{number}", upgrade=lambda db: None)) for number in range(first, version)
            ], (version, step)]), mock.patch.object(migrations, "pre_migration_hooks", [calls.append]):
                initialize()
        self.assertEqual(calls, [database_path()] * 5)
        self.assertEqual(len(self._copies()), migrations.PRE_MIGRATION_COPIES_KEPT)

    def _database_with_a_pending_migration(self):
        initialize()
        with connect() as db:
            db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'admin','unused','administrator')")
        version = migrations.latest_version() + 1
        return mock.patch.object(migrations, "MIGRATIONS", [*migrations.MIGRATIONS, (version, types.SimpleNamespace(NAME="next", upgrade=lambda db: None))])

    def test_an_upgrade_says_how_long_its_copies_took(self):
        # The NVR answers nothing until these are done, so the log says how long they took (#418).
        pending = self._database_with_a_pending_migration()

        def backup_hook(path):
            return None

        with pending, mock.patch.object(migrations, "pre_migration_hooks", [backup_hook]), self.assertLogs(migrations.logger, level="INFO") as logged:
            initialize()
        self.assertTrue(any(re.search(r"The pre-migration copy took \d+\.\d s", line) for line in logged.output), logged.output)
        self.assertTrue(any(re.search(r"The pre-migration hook backup_hook took \d+\.\d s", line) for line in logged.output), logged.output)

    def test_a_full_disk_removes_older_copies_to_make_room_and_the_upgrade_goes_ahead(self):
        pending = self._database_with_a_pending_migration()
        old = self.path.with_name(self.path.name + ".pre-migration-v1-to-v2-20200101T000000000000Z")
        with old.open("wb") as handle:
            handle.truncate(4 << 30)  # A sparse 4 GB copy: its size counts, it takes no real space
        os.utime(old, (1, 1))
        total = 40 << 30  # The reserve is 2 GB: removing the old copy turns 1 GB free into 5 GB

        def usage(target):
            return types.SimpleNamespace(total=total, used=total - (1 << 30), free=(1 << 30) if old.exists() else (5 << 30))

        with pending, mock.patch.object(migrations.shutil, "disk_usage", usage):
            initialize()
        self.assertFalse(old.exists())
        self.assertEqual(len(self._copies()), 1)
        self.assertEqual(self._versions()[-1], migrations.latest_version() + 1)

    def test_older_copies_are_kept_when_removing_them_all_would_not_make_room(self):
        """On a disk that has filled, the old copies are what a recovery needs: none is removed for an upgrade that is refused anyway (#634)."""
        pending = self._database_with_a_pending_migration()
        before = self._versions()
        old = self.path.with_name(self.path.name + ".pre-migration-v1-to-v2-20200101T000000000000Z")
        with old.open("wb") as handle:
            handle.truncate(1 << 30)
        os.utime(old, (1, 1))
        total = 40 << 30
        usage = lambda target: types.SimpleNamespace(total=total, used=total, free=0)  # noqa: E731
        with pending, mock.patch.object(migrations.shutil, "disk_usage", usage), self.assertRaisesRegex(migrations.MigrationError, "not enough free disk space"):
            initialize()
        self.assertTrue(old.exists())
        self.assertEqual(self._versions(), before)

    def test_no_room_even_after_removing_copies_stops_with_a_clear_message_and_changes_nothing(self):
        pending = self._database_with_a_pending_migration()
        before = self._versions()
        usage = lambda target: types.SimpleNamespace(total=100, used=100, free=0)  # noqa: E731
        with pending, mock.patch.object(migrations.shutil, "disk_usage", usage), self.assertRaisesRegex(migrations.MigrationError, "not enough free disk space"):
            initialize()
        self.assertEqual(self._versions(), before)
        self.assertEqual(self._copies(), [])

    def test_a_copy_that_would_leave_less_than_the_disks_reserve_is_refused_and_changes_nothing(self):
        """The copy must leave 5% of the disk free (at least 256 MB), not just 64 MB: an upgrade must not fill the database's disk (#634)."""
        pending = self._database_with_a_pending_migration()
        before = self._versions()
        size = migrations._database_bytes(self.path)
        total = 100 << 30  # A 100 GB disk: 5 GB must stay free after the copy
        short = lambda target: types.SimpleNamespace(total=total, used=total - size - (4 << 30), free=size + (4 << 30))  # noqa: E731
        with pending, mock.patch.object(migrations.shutil, "disk_usage", short), \
                self.assertRaisesRegex(migrations.MigrationError, r"5120 MB must stay free after it so the disk never fills"):
            initialize()
        self.assertEqual(self._versions(), before)
        self.assertEqual(self._copies(), [])
        room = lambda target: types.SimpleNamespace(total=total, used=total - size - (6 << 30), free=size + (6 << 30))  # noqa: E731
        with pending, mock.patch.object(migrations.shutil, "disk_usage", room):
            initialize()
        self.assertEqual(len(self._copies()), 1)
        self.assertEqual(self._versions()[-1], migrations.latest_version() + 1)

    def test_a_copy_that_fails_part_way_leaves_nothing_behind(self):
        initialize()

        class FullDisk:
            def backup(self, target):
                target.execute("CREATE TABLE half(x)")  # Some of the copy is already written
                raise sqlite3.OperationalError("database or disk is full")

        with self.assertRaises(sqlite3.OperationalError):
            migrations._pre_migration_copy(FullDisk(), self.path, 1, 2)  # type: ignore[arg-type]
        self.assertEqual(self._copies(), [])
        self.assertEqual(list(self.path.parent.glob("*-journal")), [])


class CopyRotationTests(unittest.TestCase):
    """Which copies are made and which are kept (#455, #529)."""

    setUp = MigrationTests.setUp
    tearDown = MigrationTests.tearDown
    _copies = MigrationTests._copies

    def _earlier_copies(self, *ages_in_days: float) -> list[Path]:
        made = []
        for index, age in enumerate(ages_in_days):
            copy = self.path.with_name(f"{self.path.name}.pre-migration-v{index + 1}-to-v{index + 2}-2026110{index + 1}T000000000000Z")
            shutil.copyfile(self.path, copy)
            when = time.time() - age * 86400
            os.utime(copy, (when, when))
            made.append(copy)
        return made

    def _failing_step(self):
        def broken(db):
            raise ValueError("deliberate failure")

        version = migrations.latest_version() + 1
        return mock.patch.object(migrations, "MIGRATIONS", [*migrations.MIGRATIONS, (version, types.SimpleNamespace(NAME="broken", upgrade=broken))])

    def _filled(self) -> None:
        initialize()
        db = sqlite3.connect(self.path)
        db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'admin','unused','administrator')")
        db.execute("CREATE TABLE filler(id INTEGER PRIMARY KEY, body TEXT)")
        db.executemany("INSERT INTO filler(body) VALUES(?)", [("x" * 300,) for _ in range(3000)])
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.close()

    def _zero_page(self, number: int) -> None:
        with self.path.open("r+b") as handle:
            handle.seek((number - 1) * 4096)
            handle.write(bytes(4096))

    def test_a_migration_that_keeps_failing_copies_once_and_keeps_the_earlier_versions_copies(self):
        self._filled()
        earlier = self._earlier_copies(0.3, 0.2, 0.1)
        hooks = []
        with self._failing_step(), mock.patch.object(migrations, "pre_migration_hooks", [hooks.append]):
            for start in range(4):
                with self.assertRaises(migrations.MigrationError) as failed, self.assertLogs(migrations.logger, level="INFO") as logged:
                    initialize()
                if start:
                    self.assertTrue(any("using the copy it made" in line for line in logged.output), logged.output)
                self.assertIn("pre-migration copy is", str(failed.exception))
        copies = self._copies()
        self.assertEqual(len(hooks), 1, "the configuration backup was not made again either")
        self.assertEqual(len(copies), 3)
        self.assertEqual(sum(1 for copy in copies if f"-to-v{migrations.latest_version() + 1}-" in copy.name), 1, "one copy of the failing step")
        self.assertEqual([copy for copy in earlier if copy.exists()], earlier[1:], "the usual pruning, once")

    def test_a_copy_from_a_failed_start_is_not_used_for_another_file_or_another_upgrade(self):
        self._filled()
        with self._failing_step():
            with self.assertRaises(migrations.MigrationError):
                initialize()
            replaced = self.path.with_name("restored.sqlite3")
            shutil.copyfile(self.path, replaced)
            os.replace(replaced, self.path)  # What a restore does: another file under the same name
            with self.assertRaises(migrations.MigrationError):
                initialize()
        self.assertEqual(len(self._copies()), 2)

    def test_a_successful_upgrade_forgets_the_failed_attempt(self):
        self._filled()
        with self._failing_step(), self.assertRaises(migrations.MigrationError):
            initialize()
        self.assertTrue(migrations._attempt_file(self.path).exists())
        version = migrations.latest_version() + 1
        with mock.patch.object(migrations, "MIGRATIONS", [*migrations.MIGRATIONS, (version, types.SimpleNamespace(NAME="fixed", upgrade=lambda db: None))]):
            initialize()
        self.assertFalse(migrations._attempt_file(self.path).exists())
        self.assertEqual(len(self._copies()), 1)

    def test_a_file_that_fails_the_probe_is_not_copied_and_removes_no_copy(self):
        self._filled()
        earlier = self._earlier_copies(3, 2, 1)
        db = sqlite3.connect(self.path)
        root = db.execute("SELECT rootpage FROM sqlite_master WHERE name='filler'").fetchone()[0]
        db.close()
        self._zero_page(root)
        with self._database_with_a_pending_migration_step(), self.assertLogs(migrations.logger, level="ERROR") as logged:
            initialize()
        self.assertIn("no pre-migration copy was made", logged.output[0])
        self.assertEqual(self._copies(), earlier)

    def test_a_copy_with_a_lost_page_is_set_aside_and_the_healthy_copies_stay(self):
        from app import db_health

        self._filled()
        earlier = self._earlier_copies(3, 2, 1)
        self._zero_page(self.path.stat().st_size // 4096 - 1)  # Deep in the last table: the probe cannot see it
        self.assertTrue(db_health.check(full=False, path=self.path).ok)
        with self._database_with_a_pending_migration_step(), self.assertLogs(migrations.logger, level="ERROR") as logged:
            initialize()
        self.assertEqual(self._copies(), earlier)
        self.assertIn("THE DATABASE FILE IS DAMAGED", logged.output[0])
        aside = list(self.path.parent.glob(f"{self.path.name}.damaged-copy-*"))
        self.assertEqual(len(aside), 1)
        self.assertIn(aside[0].name, logged.output[0])
        self.assertEqual(db_health.damage_reported()["where"], "pre-migration copy")
        with self._database_with_a_pending_migration_step(1), self.assertLogs(migrations.logger, level="ERROR"):
            initialize()
        self.assertEqual(len(list(self.path.parent.glob(f"{self.path.name}.damaged-copy-*"))), 1, "one damaged copy is enough for a salvage")

    def test_one_copy_at_least_a_day_older_than_the_newest_is_kept_beside_the_newest_three(self):
        self._filled()
        earlier = self._earlier_copies(5, 2, 0.02, 0.01)
        with self._database_with_a_pending_migration_step():
            initialize()
        copies = self._copies()
        self.assertEqual(len(copies), 4)
        self.assertEqual([copy.exists() for copy in earlier], [False, True, True, True], "the two-day-old copy stays; the five-day-old one goes")

    def test_a_long_step_says_it_is_still_running(self):
        self._filled()

        def slow(db):
            db.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<400000) SELECT COUNT(*) FROM n").fetchone()

        version = migrations.latest_version() + 1
        with mock.patch.object(migrations, "MIGRATIONS", [*migrations.MIGRATIONS, (version, types.SimpleNamespace(NAME="slow", upgrade=slow))]), \
                mock.patch.object(migrations, "STEP_PROGRESS_SECONDS", 0.0), self.assertLogs(migrations.logger, level="INFO") as logged:
            initialize()
        self.assertTrue(any(re.search(rf"Schema migration {version} \(slow\) is still running after \d+ s", line) for line in logged.output), logged.output)

    def _database_with_a_pending_migration_step(self, offset: int = 0):
        first = migrations.latest_version() + 1
        return mock.patch.object(migrations, "MIGRATIONS", [*migrations.MIGRATIONS, *[
            (number, types.SimpleNamespace(NAME=f"step{number}", upgrade=lambda db: None)) for number in range(first, first + offset + 1)]])


if __name__ == "__main__":
    unittest.main()
