"""The data disk: how full it is, what on it is the NVR's, and saying so before it fills (#634)."""
from __future__ import annotations

import logging
import os
import sqlite3
import sys
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import backup, data_disk, db_health, self_test
from app import migrations
from app.application import create_app
from app.store import initialize
from tests.test_support import TEST_PASSWORD, setup_code

Usage = namedtuple("Usage", "total used free")
GB = 1 << 30


def disk_at(percent: float, total: int = 100 * GB):
    used = int(total * percent / 100)
    return lambda _folder: Usage(total, used, total - used)


class DataDiskCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.data = root / "data"
        self.backups = root / "backups"
        self.environment = {
            "NVR_DB_PATH": str(self.data / "nvr.sqlite3"),
            "NVR_BACKUP_PATH": str(self.backups),
            "NVR_CONTROL_DIR": str(self.data / "run"),
            "NVR_MOTION_BUFFER_PATH": str(root / "motion-buffer"),
            "NVR_CREDENTIAL_KEY_PATH": str(root / "secrets" / "credentials.key"),
            "NVR_RECORDINGS_PATH": str(root / "recordings"),
        }
        self.previous = {key: os.environ.get(key) for key in self.environment}
        os.environ.update(self.environment)
        (root / "recordings").mkdir()
        data_disk.forget()
        data_disk._watched.update(state="ok", said=0.0)

    def tearDown(self):
        data_disk.forget()
        data_disk._watched.update(state="ok", said=0.0)
        for key, value in self.previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temporary.cleanup()


class LimitTests(DataDiskCase):
    def test_under_85_percent_is_ok_from_85_a_warning_and_from_90_a_failure(self):
        self.data.mkdir()
        for percent, state in ((84.9, "ok"), (85.0, "warning"), (89.9, "warning"), (90.0, "critical"), (97.0, "critical")):
            with mock.patch.object(data_disk.shutil, "disk_usage", disk_at(percent)):
                found = data_disk.usage()
            self.assertEqual(found["state"], state, percent)
            self.assertEqual(found["used_percent"], percent)
            self.assertEqual((found["warn_percent"], found["fail_percent"]), (85.0, 90.0))
        with mock.patch.object(data_disk.shutil, "disk_usage", disk_at(87.0)):
            self.assertIn("87% full", data_disk.usage()["message"])
            self.assertIn("the limit is 90%", data_disk.usage()["message"])

    def test_the_percentage_is_counted_as_df_counts_it(self):
        """Out of what is usable: the root-only reserve (total minus used minus free) is left out, as the monitor's df does."""
        self.data.mkdir()
        with mock.patch.object(data_disk.shutil, "disk_usage", lambda _folder: Usage(100 * GB, 90 * GB, 5 * GB)):
            self.assertEqual(data_disk.usage()["used_percent"], round(100 * 90 / 95, 1))

    def test_a_disk_with_almost_nothing_free_is_full_and_says_it_is_not_damage(self):
        self.data.mkdir()
        with mock.patch.object(data_disk.shutil, "disk_usage", lambda _folder: Usage(100 * GB, 100 * GB - (1 << 20), 1 << 20)):
            found = data_disk.usage()
            self.assertTrue(data_disk.full())
            self.assertTrue(data_disk.means_full(sqlite3.OperationalError("disk I/O error")))
            self.assertTrue(data_disk.means_full(sqlite3.OperationalError("database or disk is full")))
            self.assertFalse(data_disk.means_full(sqlite3.OperationalError("database is locked")))
        self.assertEqual(found["state"], "critical")
        self.assertIn("is full", found["message"])
        self.assertIn("not that the database is damaged", found["message"])
        with mock.patch.object(data_disk.shutil, "disk_usage", disk_at(50)):
            self.assertFalse(data_disk.means_full(sqlite3.OperationalError("disk I/O error")))  # A real I/O error on a disk with room

    def test_an_unreadable_disk_is_unknown_not_an_error(self):
        with mock.patch.object(data_disk.shutil, "disk_usage", side_effect=OSError(5, "Input/output error")):
            found = data_disk.usage()
            self.assertFalse(data_disk.full())
        self.assertEqual(found["state"], "unknown")
        self.assertIsNone(found["used_percent"])

    def test_the_reserve_is_five_percent_of_the_disk_and_never_under_256_mb(self):
        self.assertEqual(data_disk.reserve(100 * GB), 5 * GB)
        self.assertEqual(data_disk.reserve(1 * GB), 256 << 20)


class BreakdownTests(DataDiskCase):
    def _write(self, path: Path, size: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)

    def test_the_nvrs_files_are_counted_by_kind_and_recovery_leftovers_are_named(self):
        database = self.data / "nvr.sqlite3"
        self._write(database, 5000)
        self._write(self.data / "nvr.sqlite3-wal", 1000)
        self._write(self.data / "nvr.sqlite3.pre-migration-v1-to-v2-20261101T000000000000Z", 4000)
        self._write(self.data / "nvr.sqlite3.pre-migration-v2-to-v3-20261102T000000000000Z", 4000)
        self._write(self.data / "nvr.sqlite3.damaged-copy-v3-to-v4-20261103T000000000000Z", 3000)
        self._write(self.data / "nvr.sqlite3.damaged", 9000)
        self._write(self.data / "nvr.sqlite3-wal.damaged", 700)
        self._write(self.data / "nvr.sqlite3.salvaged", 8000)
        self._write(self.data / "nvr.sqlite3.before-restore-20261104T000000Z", 600)
        self._write(self.data / ".backup-abc" / "nvr.sqlite3", 2500)
        self._write(self.data / "tier-cache" / "c1" / "segment.mp4", 1500)
        self._write(self.data / "run" / "web.pulse", 10)
        self._write(self.backups / "nvr-config-20261101T000000Z.nvrbackup", 6000)
        self._write(self.backups / "nvr-config-20261102T000000Z.nvrbackup", 6000)
        self._write(Path(os.environ["NVR_MOTION_BUFFER_PATH"]) / "c1" / "000.ts", 400)

        found = data_disk.breakdown()
        sizes = {item["key"]: item["bytes"] for item in found["categories"]}
        self.assertEqual(sizes, {"database": 6000, "database_copies": 11000, "recovery_leftovers": 18300, "backups": 12000,
                                 "temporary": 2900, "tier_cache": 1500, "other": 10})
        self.assertEqual(found["largest"], "recovery_leftovers")
        self.assertEqual([item["key"] for item in found["categories"]][:2], ["recovery_leftovers", "backups"])  # Largest first
        self.assertEqual(found["total_bytes"], sum(sizes.values()))
        self.assertEqual([(item["name"], item["bytes"]) for item in found["recovery_leftovers"]],
                         [("nvr.sqlite3.damaged", 9000), ("nvr.sqlite3.salvaged", 8000), ("nvr.sqlite3-wal.damaged", 700),
                          ("nvr.sqlite3.before-restore-20261104T000000Z", 600)])
        self.assertEqual(found["recovery_leftover_count"], 4)
        self.assertFalse(found["partial"])

    def test_backups_kept_inside_the_data_folder_are_counted_once_as_backups(self):
        os.environ["NVR_BACKUP_PATH"] = str(self.data / "backups")
        self._write(self.data / "nvr.sqlite3", 100)
        self._write(self.data / "backups" / "nvr-config-1.nvrbackup", 700)
        sizes = {item["key"]: item["bytes"] for item in data_disk.breakdown()["categories"]}
        self.assertEqual(sizes, {"database": 100, "backups": 700})

    def test_a_huge_folder_is_counted_up_to_a_limit_and_said_to_be_partial(self):
        for number in range(5):
            self._write(self.data / "other" / f"{number}", 10)
        with mock.patch.object(data_disk, "WALK_LIMIT", 3):
            found = data_disk.breakdown()
        self.assertTrue(found["partial"])
        self.assertEqual(found["total_bytes"], 30)

    def test_the_breakdown_is_measured_again_only_after_a_minute(self):
        self._write(self.data / "nvr.sqlite3", 100)
        first = data_disk.report(now=1000.0)["owned"]
        self._write(self.data / "nvr.sqlite3.salvaged", 500)
        self.assertEqual(data_disk.report(now=1000.0 + data_disk.CACHE_SECONDS - 1)["owned"], first)
        later = data_disk.report(now=1000.0 + data_disk.CACHE_SECONDS)["owned"]
        self.assertEqual(later["recovery_leftover_count"], 1)

    def test_nothing_the_nvr_tidies_removes_what_a_person_left_from_a_recovery(self):
        """Copies before upgrades and interrupted backups are bounded and removed by the NVR; *.damaged and *.salvaged are only reported."""
        database = self.data / "nvr.sqlite3"
        initialize()
        leftovers = [self.data / name for name in ("nvr.sqlite3.damaged", "nvr.sqlite3-wal.damaged", "nvr.sqlite3.salvaged",
                                                   "nvr.sqlite3.before-restore-20261104T000000Z")]
        for leftover in leftovers:
            self._write(leftover, 100)
        for number in range(6):
            copy = self.data / f"nvr.sqlite3.pre-migration-v{number}-to-v{number + 1}-2026110{number}T000000000000Z"
            self._write(copy, 10)
            os.utime(copy, (1000 + number, 1000 + number))
        migrations._prune_copies(database)
        backup.remove_leftovers()
        self.assertEqual(len(list(self.data.glob("nvr.sqlite3.pre-migration-*"))), migrations.PRE_MIGRATION_COPIES_KEPT)
        self.assertTrue(all(leftover.exists() for leftover in leftovers))


class WatchTests(DataDiskCase):
    def setUp(self):
        super().setUp()
        self.data.mkdir()

    def test_crossing_a_limit_is_logged_once_with_a_reminder_each_hour_and_the_recovery_too(self):
        with self.assertLogs(data_disk.logger, level="INFO") as logged:
            with mock.patch.object(data_disk.shutil, "disk_usage", disk_at(80)):
                self.assertEqual(data_disk.watch(now=0.0), "ok")
            with mock.patch.object(data_disk.shutil, "disk_usage", disk_at(86)):
                self.assertEqual(data_disk.watch(now=10.0), "warning")
                data_disk.watch(now=70.0)  # Still a warning: not said again yet
                data_disk.watch(now=10.0 + data_disk.REMIND_SECONDS)  # An hour on: reminded
            with mock.patch.object(data_disk.shutil, "disk_usage", disk_at(91)):
                self.assertEqual(data_disk.watch(now=10.0 + data_disk.REMIND_SECONDS + 60), "critical")
            with mock.patch.object(data_disk.shutil, "disk_usage", disk_at(70)):
                self.assertEqual(data_disk.watch(now=10.0 + data_disk.REMIND_SECONDS + 120), "ok")
        levels = [line.split(":", 1)[0] for line in logged.output]
        self.assertEqual(levels, ["WARNING", "WARNING", "ERROR", "INFO"], logged.output)
        self.assertIn("86% full", logged.output[0])
        self.assertIn("over the 90% limit", logged.output[2])
        self.assertIn("70% full", logged.output[3])

    def test_the_self_test_fails_over_90_percent_and_passes_with_a_warning_under_it(self):
        with mock.patch.object(data_disk.shutil, "disk_usage", disk_at(92)):
            [failed] = self_test._check_data_disk()
        with mock.patch.object(data_disk.shutil, "disk_usage", disk_at(87)):
            [warned] = self_test._check_data_disk()
        with mock.patch.object(data_disk.shutil, "disk_usage", side_effect=OSError(5, "Input/output error")):
            [unknown] = self_test._check_data_disk()
        self.assertEqual((failed["kind"], failed["passed"]), ("data_disk", False))
        self.assertIn("92% full", failed["detail"])
        self.assertTrue(warned["passed"])
        self.assertIn("87% full", warned["detail"])
        self.assertIsNone(unknown["passed"])


class FullDiskLogTests(DataDiskCase):
    def setUp(self):
        super().setUp()
        self.data.mkdir()

    def _record(self, error: BaseException) -> logging.LogRecord:
        try:
            raise RuntimeError("Rule evaluation failed") from error
        except RuntimeError:
            return logging.LogRecord("nvr.rules", logging.ERROR, __file__, 1, "Rule evaluation failed", None, sys.exc_info())

    def test_a_disk_io_error_on_a_full_disk_is_said_once_as_a_full_disk_and_not_recorded_as_damage(self):
        damage = db_health.DamageLogFilter("rules")
        with mock.patch.object(data_disk.shutil, "disk_usage", lambda _folder: Usage(100 * GB, 100 * GB, 0)):
            first = self._record(sqlite3.OperationalError("disk I/O error"))
            self.assertTrue(damage.filter(first))
            self.assertFalse(damage.filter(self._record(sqlite3.OperationalError("disk I/O error"))))  # The next is left out
        self.assertEqual(first.levelname, "ERROR")
        self.assertIsNone(first.exc_info)
        self.assertIn("THE DATA DISK IS FULL", first.getMessage())
        self.assertIn("not that the database is damaged", first.getMessage())
        self.assertIsNone(db_health.damage_reported())

    def test_a_disk_io_error_on_a_disk_with_room_is_logged_as_before(self):
        damage = db_health.DamageLogFilter("rules")
        with mock.patch.object(data_disk.shutil, "disk_usage", disk_at(50)):
            record = self._record(sqlite3.OperationalError("disk I/O error"))
            self.assertTrue(damage.filter(record))
        self.assertIsNotNone(record.exc_info)  # The traceback is kept
        self.assertEqual(record.getMessage(), "Rule evaluation failed")

    def test_damage_on_a_full_disk_says_the_disk_is_full_too(self):
        damage = db_health.DamageLogFilter("rules")
        with mock.patch.object(data_disk.shutil, "disk_usage", lambda _folder: Usage(100 * GB, 100 * GB, 0)):
            record = self._record(sqlite3.DatabaseError("database disk image is malformed"))
            self.assertTrue(damage.filter(record))
        self.assertIn("THE DATABASE FILE IS DAMAGED", record.getMessage())
        self.assertIn("The data disk is also full", record.getMessage())


class SystemStatusTests(DataDiskCase):
    def setUp(self):
        super().setUp()
        self.context = TestClient(create_app(start_workers=False))
        self.client = self.context.__enter__()
        self.assertEqual(self.client.post("/api/setup/admin", json={"username": "keeper", "password": TEST_PASSWORD, "setup_code": setup_code()}).status_code, 201)

    def tearDown(self):
        self.context.__exit__(None, None, None)
        super().tearDown()

    def test_the_system_status_reports_the_data_disk_and_what_on_it_is_the_nvrs(self):
        (self.data / "nvr.sqlite3.salvaged").write_bytes(b"x" * 1234)
        data_disk.forget()
        with mock.patch.object(data_disk.shutil, "disk_usage", disk_at(87)):
            status = self.client.get("/api/system/status").json()
        disk = status["data_disk"]
        self.assertEqual((disk["state"], disk["used_percent"], disk["warn_percent"], disk["fail_percent"]), ("warning", 87.0, 85.0, 90.0))
        keys = [item["key"] for item in disk["owned"]["categories"]]
        self.assertIn("database", keys)
        self.assertIn("recovery_leftovers", keys)
        self.assertEqual(disk["owned"]["recovery_leftovers"], [{"name": "nvr.sqlite3.salvaged", "bytes": 1234}])
        self.assertIn("storage", status)  # The older figures stay for anything that reads them

    def test_the_health_check_says_the_data_disk_is_full_rather_than_damaged(self):
        with mock.patch.object(data_disk.shutil, "disk_usage", lambda _folder: Usage(100 * GB, 100 * GB, 0)):
            response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "Data disk full")
        self.assertEqual(self.client.get("/healthz").status_code, 200)


if __name__ == "__main__":
    unittest.main()


class WorkingFolderNameTests(unittest.TestCase):
    """The working folders a backup and a standby's sync make beside the database are the ones the data-disk page counts as temporary and
    their own sweeps remove (#683): one list of names, so a new one cannot be made that nothing counts or clears."""

    def test_every_working_folder_a_writer_makes_is_counted_as_temporary(self):
        from app import failover

        self.assertTrue(set(backup.WORK_PREFIXES) <= set(data_disk.TEMPORARY_PREFIXES))
        self.assertIn(failover.WORK_PREFIX, data_disk.TEMPORARY_PREFIXES)

    def test_a_backup_names_its_working_folders_only_from_the_list_its_sweep_clears(self):
        import re

        source = Path(backup.__file__).read_text(encoding="utf-8")
        used = set(re.findall(r'_work_folder\("([^"]+)"', source)) | set(re.findall(r"_work_folder\(data_disk\.([A-Z_]+)", source))
        self.assertTrue(used, "a backup, a restore and a check each make a working folder")
        self.assertEqual({name if name.startswith(".") else getattr(data_disk, name) for name in used}, set(backup.WORK_PREFIXES))

    def test_a_sync_names_its_working_folders_from_the_one_its_sweep_clears(self):
        import re

        from app import failover

        source = Path(failover.__file__).read_text(encoding="utf-8")
        made = re.findall(r"TemporaryDirectory\(prefix=([^,]+),", source)
        self.assertEqual(len(made), 3)
        self.assertTrue(all(prefix.startswith(("WORK_PREFIX", 'f"{WORK_PREFIX}')) for prefix in made), made)
