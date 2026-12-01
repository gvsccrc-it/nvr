"""The recorder's housekeeping loops outlive whatever one step raises, and say so in the log (#644).

Retention, pruning, the pass over old run folders, the picture sweep and the disk watch share one loop; headroom, storage health and the
camera schedule have one each. A database or file error used to skip the rest of the pass with no log line, and any other error ended the
loop's task for good while the recorder went on reporting healthy, so retention could stop for good unseen."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests

_ENV = ("NVR_DB_PATH", "NVR_RECORDINGS_PATH", "NVR_CREDENTIAL_KEY_PATH")
RETENTION_CHORES = ("retention", "_prune_viewing_audit", "_reconcile_run_folders", "_sweep_track_pictures", "_watch_disks")


class Unexpected(Exception):
    """Not a database or file error: the kind that ended a loop for good."""


class HousekeepingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        previous = {key: os.environ.get(key) for key in _ENV}
        self.addCleanup(lambda: [os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value) for key, value in previous.items()])
        os.environ["NVR_DB_PATH"] = str(root / "state.sqlite3")
        os.environ["NVR_RECORDINGS_PATH"] = str(root / "recordings")
        os.environ["NVR_CREDENTIAL_KEY_PATH"] = str(root / "credentials.key")
        from app.store import initialize

        initialize()

    def run_loop(self, loop_name: str, chores: dict, passes: int):
        """Run one of the manager's loops for ``passes`` passes with each chore replaced, and return (the pauses it took, its log records).
        The loop's pause is replaced by one that counts and, after the last pass, stops the manager, so no test waits on the wall clock."""
        from app import recording

        manager = recording.RecordingManager()
        pauses: list[float] = []
        real_sleep = asyncio.sleep

        async def pause(seconds, *args, **kwargs):
            pauses.append(seconds)
            if len(pauses) >= passes:
                manager.stopping = True
            await real_sleep(0)

        loop = tests.REAL_RETENTION_LOOP if loop_name == "_retention_loop" else getattr(recording.RecordingManager, loop_name)
        patches = [patch("app.recording.asyncio.sleep", pause)]
        for target, stand_in in chores.items():
            patches.append(patch(target, stand_in) if "." in target else patch.object(recording.RecordingManager, target, staticmethod(stand_in)))
        with self.assertLogs("nvr.recording", level="WARNING") as logs:
            for item in patches:
                item.start()
            try:
                asyncio.run(asyncio.wait_for(loop(manager), timeout=20))
            finally:
                for item in reversed(patches):
                    item.stop()
        return pauses, logs.records

    def retention_pass(self, failing: str, error: Exception, passes: int = 2):
        ran: list[str] = []

        def chore(name):
            def work(*_args):
                ran.append(name)
                if name == failing:
                    raise error
                return {"failed": 0} if name == "retention" else None
            return work

        chores = {"app.retention.cleanup_expired_recordings": chore("retention")}
        chores.update({name: chore(name) for name in RETENTION_CHORES[1:]})
        pauses, records = self.run_loop("_retention_loop", chores, passes)
        return ran, pauses, records

    def test_each_retention_chore_can_fail_without_stopping_the_others_or_the_loop(self):
        for failing in RETENTION_CHORES:
            for error in (Unexpected("boom"), sqlite3.OperationalError("database is locked"), OSError("disk")):
                with self.subTest(failing=failing, error=type(error).__name__):
                    ran, pauses, records = self.retention_pass(failing, error)
                    first_pass = [name for name in RETENTION_CHORES if name != "_watch_disks"]  # The disks are read from the second pass
                    self.assertEqual(ran, first_pass + list(RETENTION_CHORES))  # Every chore of both passes ran, in order
                    self.assertEqual(pauses, [300, 300])  # The loop was there for a second pass, at its usual interval
                    failures = [record for record in records if record.exc_info]
                    self.assertEqual(len(failures), 1)  # One line for a failure that repeats the same way, not one a pass
                    self.assertIs(failures[0].exc_info[1], error)

    def test_the_log_line_names_the_chore(self):
        names = {"retention": "retention", "_prune_viewing_audit": "audit and log pruning", "_reconcile_run_folders": "old run folders",
                 "_sweep_track_pictures": "object pictures", "_watch_disks": "disk watch"}
        for failing, name in names.items():
            with self.subTest(failing=failing):
                _, _, records = self.retention_pass(failing, Unexpected("boom"))
                self.assertEqual([record.getMessage() for record in records], [f"Recorder housekeeping failed: {name}"])

    def test_a_failure_that_lasts_is_logged_again_after_the_quiet_period_and_a_new_kind_at_once(self):
        from app import recording

        with patch.object(recording, "CHORE_LOG_SECONDS", 0):
            _, _, records = self.retention_pass("retention", Unexpected("boom"), passes=3)
        self.assertEqual(len(records), 3)
        manager = recording.RecordingManager()
        with self.assertLogs("nvr.recording", level="WARNING") as logs:
            manager._chore_failed("retention", Unexpected("one"))
            manager._chore_failed("retention", Unexpected("two"))  # The same kind, inside the quiet period: not logged
            manager._chore_failed("retention", OSError("three"))  # A different kind: logged at once
        self.assertEqual(len(logs.records), 2)

    def test_a_chore_that_recovers_is_logged_afresh_when_it_next_fails(self):
        from app import recording

        manager = recording.RecordingManager()
        outcomes = iter([Unexpected("first"), None, Unexpected("again")])

        def work():
            outcome = next(outcomes)
            if outcome:
                raise outcome

        async def three():
            for _ in range(3):
                await manager._chore("retention", work)

        with self.assertLogs("nvr.recording", level="WARNING") as logs:
            asyncio.run(three())
        self.assertEqual(len(logs.records), 2)

    def test_recordings_retention_could_not_remove_are_reported(self):
        chores = {"app.retention.cleanup_expired_recordings": lambda: {"failed": 3}}
        chores.update({name: (lambda *_args: None) for name in RETENTION_CHORES[1:]})
        _, records = self.run_loop("_retention_loop", chores, passes=2)
        self.assertEqual([record.getMessage() for record in records], ["Recorder housekeeping: retention, recordings not removed: 3 could not be removed this pass"])

    def test_the_headroom_and_storage_loops_outlive_any_error(self):
        for loop_name, target, interval, name in (("_headroom_loop", "app.headroom.keep_headroom", 60, "storage headroom"),
                                                  ("_storage_loop", "_sync_storage_health", 30, "storage health")):
            for error in (Unexpected("boom"), sqlite3.OperationalError("database is locked")):
                with self.subTest(loop=loop_name, error=type(error).__name__):
                    calls = []

                    def work(*_args, error=error, calls=calls):
                        calls.append(1)
                        raise error

                    pauses, records = self.run_loop(loop_name, {target: work}, passes=3)
                    self.assertEqual((len(calls), pauses), (3, [interval] * 3))
                    self.assertEqual([record.getMessage() for record in records], [f"Recorder housekeeping failed: {name}"])

    def test_the_schedule_loop_outlives_any_error(self):
        calls = []

        def coverage(*_args):
            calls.append(1)
            raise Unexpected("boom")

        pauses, records = self.run_loop("_schedule_loop", {"_sync_all_coverage": coverage}, passes=3)
        self.assertEqual((len(calls), pauses), (3, [5, 5, 5]))
        self.assertEqual([record.getMessage() for record in records], ["Recorder housekeeping failed: camera schedule"])


if __name__ == "__main__":
    unittest.main()
