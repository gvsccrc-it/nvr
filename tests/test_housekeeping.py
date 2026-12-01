"""The recorder's housekeeping runner (#651, and #644 before it).

A chore's failure stays with that chore: the others of its pass still run and the pass comes round again. Every failure is said in the log
(once, then at most every few minutes while it lasts) and on the status page until the chore next succeeds. A working chore writes nothing."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests
from app import housekeeping
from app.store import connect, initialize

_ENV = ("NVR_DB_PATH", "NVR_RECORDINGS_PATH", "NVR_CREDENTIAL_KEY_PATH")
RETENTION_CHORES = ("retention", "audit and log pruning", "old run folders", "object pictures", "disk watch")


class Unexpected(Exception):
    """Not a database or file error: the kind that ended a loop for good before #644."""


class Case(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        previous = {key: os.environ.get(key) for key in _ENV}
        self.addCleanup(lambda: [os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value) for key, value in previous.items()])
        os.environ["NVR_DB_PATH"] = str(root / "state.sqlite3")
        os.environ["NVR_RECORDINGS_PATH"] = str(root / "recordings")
        os.environ["NVR_CREDENTIAL_KEY_PATH"] = str(root / "credentials.key")
        initialize()

    def run_pass(self, item: housekeeping.Pass, passes: int, keeper: housekeeping.Housekeeper | None = None):
        """Run one pass ``passes`` times with its pause replaced by one that counts, and return (the pauses, the log records, the runner)."""
        keeper = keeper or housekeeping.Housekeeper((item,))
        pauses: list[float] = []
        real_sleep = asyncio.sleep

        async def pause(seconds, *args, **kwargs):
            pauses.append(seconds)
            if len(pauses) >= passes:
                keeper.stopping = True
            await real_sleep(0)

        async def go():
            with patch.object(housekeeping.asyncio, "sleep", pause):
                await asyncio.wait_for(keeper._run(item), timeout=20)

        with self.assertLogs("nvr.recording", level="DEBUG") as logs:
            housekeeping._log.debug("start")  # So a pass that logs nothing is not an error here
            asyncio.run(go())
        return pauses, [record for record in logs.records if record.getMessage() != "start"], keeper

    def failing(self) -> list[dict]:
        return housekeeping.failing()


class RunnerTests(Case):
    def chores(self, failing: str | None, error: Exception | None, ran: list[str]) -> housekeeping.Pass:
        def chore(name):
            def work():
                ran.append(name)
                if name == failing:
                    raise error
            return housekeeping.Chore(name, work, after_first_pass=name == "disk watch")
        return housekeeping.Pass("retention", 300, tuple(chore(name) for name in RETENTION_CHORES))

    def test_each_chore_can_fail_without_stopping_the_others_or_the_pass(self):
        for failing in RETENTION_CHORES[:-1]:
            for error in (Unexpected("boom"), sqlite3.OperationalError("database is locked"), OSError("disk")):
                with self.subTest(failing=failing, error=type(error).__name__):
                    ran: list[str] = []
                    pauses, records, _ = self.run_pass(self.chores(failing, error, ran), passes=2)
                    self.assertEqual(ran, list(RETENTION_CHORES[:-1]) + list(RETENTION_CHORES))  # Every chore of both passes, in order; the disk watch from the second
                    self.assertEqual(pauses, [300, 300])
                    self.assertEqual([record.getMessage() for record in records], [f"Recorder housekeeping failed: {failing}"])  # Once for a failure that repeats the same way
                    self.assertIs(records[0].exc_info[1], error)
                    self.assertEqual([(item["name"], item["kind"], item["detail"]) for item in self.failing()], [(failing, type(error).__name__, "")])  # The type only, never the text
                    housekeeping._forget_all()

    def test_a_failure_that_lasts_is_said_again_after_the_quiet_period_and_a_new_kind_at_once(self):
        ran: list[str] = []
        with patch.object(housekeeping, "LOG_SECONDS", 0):
            _, records, _ = self.run_pass(self.chores("retention", Unexpected("boom"), ran), passes=3)
        self.assertEqual(len(records), 3)
        keeper = housekeeping.Housekeeper()

        async def three():
            await keeper.failed("retention", Unexpected("one"))
            await keeper.failed("retention", Unexpected("two"))  # The same kind, inside the quiet period: not said again
            await keeper.failed("retention", OSError("three"))  # A different kind: at once

        with self.assertLogs("nvr.recording", level="WARNING") as logs:
            asyncio.run(three())
        self.assertEqual(len(logs.records), 2)
        self.assertEqual([item["kind"] for item in self.failing()], ["OSError"])

    def test_a_chore_that_recovers_leaves_the_status_page_and_is_said_afresh_when_it_next_fails(self):
        outcomes = iter([Unexpected("first"), None, Unexpected("again")])

        def work():
            outcome = next(outcomes)
            if outcome:
                raise outcome

        chore, keeper, seen = housekeeping.Chore("retention", work), housekeeping.Housekeeper(), []

        async def three():
            for _ in range(3):
                await keeper.run_chore(chore)
                seen.append([item["name"] for item in housekeeping.failing()])

        with self.assertLogs("nvr.recording", level="WARNING") as logs:
            asyncio.run(three())
        self.assertEqual((len(logs.records), seen), (2, [["retention"], [], ["retention"]]))

    def test_a_working_chore_writes_nothing(self):
        seen: list[str] = []
        real = sqlite3.connect

        def watching(*args, **kwargs):
            connection = real(*args, **kwargs)
            connection.set_trace_callback(seen.append)
            return connection

        keeper = housekeeping.Housekeeper((housekeeping.Pass("quiet", 30, (housekeeping.Chore("quiet", lambda: None),)),))

        async def start_and_run():
            await keeper.start()  # Starting clears the last recorder's rows only when there are any
            await keeper.run_chore(keeper.passes[0].chores[0])
            await keeper.stop()

        with patch("sqlite3.connect", watching):
            asyncio.run(start_and_run())
        self.assertEqual([statement for statement in seen if statement.lstrip().upper().startswith(("BEGIN", "INSERT", "UPDATE", "DELETE"))], [])

    def test_starting_does_not_give_way_to_anything_else_on_the_loop(self):
        """The recording manager starts the housekeeper in the middle of its own start-up. Waiting there let the camera schedule loop run a
        pass first, which one coverage test noticed (the restart gap it had just marked was no longer the newest thing)."""
        order: list[str] = []

        async def other():
            order.append("another task ran")

        async def go():
            keeper = housekeeping.Housekeeper((housekeeping.Pass("quiet", 30, (housekeeping.Chore("quiet", lambda: order.append("chore")),)),))
            asyncio.get_running_loop().create_task(other())
            await keeper.start()
            order.append("start returned")
            for _ in range(200):
                if "chore" in order:
                    break
                await asyncio.sleep(0.01)
            await keeper.stop()

        asyncio.run(go())
        self.assertEqual(order[0], "start returned")
        self.assertIn("chore", order)  # And the passes do start

    def test_a_new_recorder_forgets_the_last_ones_failures_and_an_old_row_is_not_shown(self):
        with connect() as db:
            db.execute("INSERT INTO housekeeping_failures(name,failing_since,last_failed_at,kind) VALUES('stale','2026-01-01T00:00:00.000Z','2026-01-01T00:00:00.000Z','OSError')")
        self.assertEqual(self.failing(), [])  # Not refreshed for half an hour: its recorder stopped before it could remove it
        housekeeping._forget_all()  # What a recorder does as it starts
        with connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM housekeeping_failures").fetchone()[0], 0)


class RecorderPassTests(Case):
    def test_the_recorders_passes_keep_their_intervals_and_order(self):
        passes = tests.REAL_RECORDER_PASSES(lambda: None)
        self.assertEqual([(item.name, item.every_seconds, [chore.name for chore in item.chores]) for item in passes], [
            ("storage health", 30, ["storage health"]), ("storage headroom", 60, ["storage headroom"]), ("retention", 300, list(RETENTION_CHORES))])
        self.assertEqual([chore.name for item in passes for chore in item.chores if chore.after_first_pass], ["disk watch"])

    def test_recordings_retention_could_not_remove_are_said_without_a_traceback_and_shown(self):
        with patch("app.retention.cleanup_expired_recordings", lambda: {"failed": 3}):
            with self.assertLogs("nvr.recording", level="WARNING") as logs:
                asyncio.run(housekeeping.Housekeeper().run_chore(housekeeping.Chore("retention", housekeeping.retention)))
        self.assertEqual([(record.getMessage(), record.exc_info) for record in logs.records], [("Recorder housekeeping: retention: 3 could not be removed this pass", None)])
        self.assertEqual([(item["name"], item["kind"], item["detail"]) for item in self.failing()], [("retention", "Incomplete", "3 could not be removed this pass")])

    def test_the_status_answer_names_a_chore_whose_last_pass_failed(self):
        from fastapi.testclient import TestClient

        from app.main import app
        from app.principal import Principal, administrator, current_user

        principal = Principal(id=1, username="admin", role="administrator", token_id=None)
        app.dependency_overrides[administrator] = lambda: principal
        app.dependency_overrides[current_user] = lambda: principal
        self.addCleanup(app.dependency_overrides.clear)
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/system/status").json()["housekeeping"], {"failing": []})
            asyncio.run(housekeeping.Housekeeper().failed("disk watch", Unexpected("a path that must not be shown")))
            failing = client.get("/api/system/status").json()["housekeeping"]["failing"]
        self.assertEqual([(item["name"], item["kind"], item["detail"]) for item in failing], [("disk watch", "Unexpected", "")])
        self.assertNotIn("a path that must not be shown", str(failing))


class ScheduleLoopTests(Case):
    def test_the_camera_schedule_loop_outlives_any_error_and_says_so(self):
        from app import recording

        manager, calls, pauses = recording.RecordingManager(), [], []
        real_sleep = asyncio.sleep

        def coverage(*_args):
            calls.append(1)
            raise Unexpected("boom")

        async def pause(seconds, *args, **kwargs):
            pauses.append(seconds)
            if len(pauses) >= 3:
                manager.stopping = True
            await real_sleep(0)

        async def go():
            with patch.object(recording.asyncio, "sleep", pause), patch.object(recording.RecordingManager, "_sync_all_coverage", coverage):
                await asyncio.wait_for(manager._schedule_loop(), timeout=20)

        with self.assertLogs("nvr.recording", level="WARNING") as logs:
            asyncio.run(go())
        self.assertEqual((len(calls), pauses), (3, [5, 5, 5]))
        self.assertEqual([record.getMessage() for record in logs.records], ["Recorder housekeeping failed: camera schedule"])
        self.assertEqual([item["name"] for item in self.failing()], ["camera schedule"])


if __name__ == "__main__":
    unittest.main()
