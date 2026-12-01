"""The shared delivery queue at its own interface (#648): what a channel is promised, whatever it sends.

It is exercised here on the email outbox's table with a queue description of this test's own, so nothing below depends on what the outbox
chooses. How the outbox itself behaves is tests/test_email_outbox_queue.py; that an idle claim takes no write lock is tests/test_idle_claims.py."""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import delivery_queue
from app.store import connect, initialize

NOW = datetime(2026, 11, 20, 9, 0, 0, tzinfo=timezone.utc)


def at(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


QUEUE = delivery_queue.Queue(table="email_outbox", stamp=at, retry_seconds=(10, 100), max_attempts=4, keep=timedelta(days=2))


class DeliveryQueueTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        previous = os.environ.get("NVR_DB_PATH")
        self.addCleanup(lambda: os.environ.pop("NVR_DB_PATH", None) if previous is None else os.environ.__setitem__("NVR_DB_PATH", previous))
        os.environ["NVR_DB_PATH"] = str(Path(self.temporary.name) / "state.sqlite3")
        initialize()

    def add(self, name: str, status: str = "queued", due: datetime = NOW, updated: datetime = NOW) -> None:
        with connect() as db:
            db.execute("INSERT INTO email_outbox(id,kind,subject,body,recipients_json,status,next_attempt_at,created_at,updated_at) VALUES(?,'incident',?,'b','[]',?,?,?,?)",
                       (name, name, status, at(due), at(NOW), at(updated)))

    def row(self, name: str):
        with connect() as db:
            return db.execute("SELECT * FROM email_outbox WHERE id=?", (name,)).fetchone()

    def test_a_claim_counts_the_attempt_and_no_one_else_can_take_the_row(self):
        self.add("one")
        claimed = delivery_queue.claim(QUEUE, NOW)
        self.assertEqual((claimed["id"], claimed["attempt_count"]), ("one", 1))
        self.assertEqual((self.row("one")["status"], self.row("one")["attempt_count"]), ("sending", 1))  # Counted before anything is sent
        self.assertIsNone(delivery_queue.claim(QUEUE, NOW))

    def test_a_row_taken_between_the_read_and_the_lock_is_not_claimed_twice(self):
        self.add("one")
        real = delivery_queue.has_row

        def taken_meanwhile(db, sql, params=()):
            found = real(db, sql, params)
            with connect() as other:  # Another claimer gets there first
                other.execute("UPDATE email_outbox SET status='sending' WHERE id='one'")
            return found

        with patch.object(delivery_queue, "has_row", taken_meanwhile):
            self.assertIsNone(delivery_queue.claim(QUEUE, NOW))
        self.assertEqual(self.row("one")["attempt_count"], 0)
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")  # The claim left no transaction open: the write lock is free
            db.execute("COMMIT")

    def test_a_failure_waits_by_the_queues_own_schedule_and_says_whether_it_will_be_tried_again(self):
        self.add("one")
        outcomes = []
        for attempt in (1, 2, 3, 4):
            outcomes.append(delivery_queue.failed(QUEUE, "one", attempt, "busy", NOW, retryable=True))
            self.assertEqual(self.row("one")["next_attempt_at"], at(NOW + timedelta(seconds=(10, 100, 100, 100)[attempt - 1])))
        self.assertEqual(outcomes, [True, True, True, False])  # The fourth is the queue's last
        self.assertEqual((self.row("one")["status"], self.row("one")["last_error"]), ("failed", "busy"))
        self.add("two")
        self.assertFalse(delivery_queue.failed(QUEUE, "two", 1, "refused", NOW, retryable=False))
        self.assertEqual(self.row("two")["status"], "failed")

    def test_success_clears_the_error_and_recovery_touches_only_what_was_being_sent(self):
        self.add("one")
        delivery_queue.failed(QUEUE, "one", 1, "busy", NOW, retryable=True)
        delivery_queue.succeeded(QUEUE, "one", NOW + timedelta(seconds=10))
        row = self.row("one")
        self.assertEqual((row["status"], row["last_error"], row["sent_at"]), ("sent", None, at(NOW + timedelta(seconds=10))))
        self.add("cut off", status="sending", due=NOW - timedelta(hours=1))
        self.add("waiting", due=NOW + timedelta(hours=1))
        delivery_queue.recover(QUEUE, NOW)
        self.assertEqual((self.row("cut off")["status"], self.row("cut off")["next_attempt_at"], self.row("cut off")["last_error"]), ("queued", at(NOW), "process_restarted"))
        self.assertEqual((self.row("waiting")["next_attempt_at"], self.row("one")["status"]), (at(NOW + timedelta(hours=1)), "sent"))

    def test_pruning_removes_only_finished_rows_past_the_queues_keep(self):
        old = NOW - timedelta(days=2, seconds=1)
        for name, status, updated in (("old sent", "sent", old), ("old failed", "failed", old), ("old queued", "queued", old), ("old sending", "sending", old), ("new sent", "sent", NOW)):
            self.add(name, status=status, updated=updated, due=NOW + timedelta(days=1))
        self.assertEqual(delivery_queue.prune(QUEUE, NOW), 2)
        with connect() as db:
            self.assertEqual(sorted(row[0] for row in db.execute("SELECT id FROM email_outbox")), ["new sent", "old queued", "old sending"])


if __name__ == "__main__":
    unittest.main()
