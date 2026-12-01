"""The email outbox as a queue: claiming, retrying with longer waits, giving up, recovering after a restart, pruning (#648).

Written on the outbox's own code before it moved to the shared delivery queue (app/delivery_queue.py), and unchanged by the move: what the
outbox does with a queued email is the same. The pruning tests are #649's: old emails now go on an hourly pass, not after a successful send."""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import email_outbox, ms_mail
from app.store import connect, initialize

NOW = datetime(2026, 11, 20, 9, 0, 0, tzinfo=timezone.utc)


def at(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


class OutboxQueueTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        previous = os.environ.get("NVR_DB_PATH")
        self.addCleanup(lambda: os.environ.pop("NVR_DB_PATH", None) if previous is None else os.environ.__setitem__("NVR_DB_PATH", previous))
        os.environ["NVR_DB_PATH"] = str(Path(self.temporary.name) / "state.sqlite3")
        initialize()
        self.now = NOW
        clock = patch.object(email_outbox, "_now", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.sent: list[str] = []
        self.failure: ms_mail.MailError | None = None
        send = patch.object(ms_mail, "send", self.send)
        send.start()
        self.addCleanup(send.stop)

    def send(self, recipients, subject, body, **_):
        if self.failure is not None:
            raise self.failure
        self.sent.append(subject)
        return {}

    def queue(self, name: str, due: datetime | None = None, created: datetime | None = None, status: str = "queued", updated: datetime | None = None) -> None:
        with connect() as db:
            db.execute("INSERT INTO email_outbox(id,kind,subject,body,recipients_json,status,next_attempt_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       (name, "incident", name, "body", '["it@example.test"]', status, at(due or NOW), at(created or NOW), at(updated or created or NOW)))

    def row(self, name: str):
        with connect() as db:
            return db.execute("SELECT * FROM email_outbox WHERE id=?", (name,)).fetchone()

    def test_due_emails_go_in_the_order_they_became_due_then_were_made_and_one_not_yet_due_waits(self):
        self.queue("later", due=NOW + timedelta(seconds=1))
        self.queue("second", due=NOW, created=NOW - timedelta(minutes=1))
        self.queue("third", due=NOW, created=NOW)
        self.queue("first", due=NOW - timedelta(minutes=5), created=NOW)
        while email_outbox.deliver_one():
            pass
        self.assertEqual(self.sent, ["first", "second", "third"])
        self.assertEqual((self.row("later")["status"], self.row("later")["attempt_count"]), ("queued", 0))
        sent = self.row("first")
        self.assertEqual((sent["status"], sent["attempt_count"], sent["last_error"], sent["sent_at"], sent["updated_at"]), ("sent", 1, None, at(NOW), at(NOW)))
        self.assertFalse(email_outbox.deliver_one())  # Nothing due: nothing claimed

    def test_a_send_that_may_work_later_waits_longer_each_time_and_is_given_up_at_the_eighth(self):
        self.queue("mail")
        self.failure = ms_mail.MailError("throttled", retryable=True)
        waits = []
        for attempt in range(1, email_outbox.MAX_ATTEMPTS + 1):
            self.assertTrue(email_outbox.deliver_one())
            row = self.row("mail")
            self.assertEqual((row["attempt_count"], row["last_error"], row["updated_at"]), (attempt, "email_throttled", at(self.now)))
            waits.append((datetime.fromisoformat(row["next_attempt_at"]) - self.now).total_seconds())
            if attempt < email_outbox.MAX_ATTEMPTS:
                self.assertEqual(row["status"], "queued")
                self.assertFalse(email_outbox.deliver_one())  # Not before its time
                self.now = datetime.fromisoformat(row["next_attempt_at"])
        self.assertEqual(waits, [2, 5, 15, 60, 300, 1800, 3600, 3600])
        self.assertEqual(self.row("mail")["status"], "failed")
        self.assertFalse(email_outbox.deliver_one())
        self.assertEqual(self.sent, [])

    def test_a_send_that_cannot_work_is_given_up_at_once(self):
        self.queue("mail")
        self.failure = ms_mail.MailError("rejected")
        self.assertTrue(email_outbox.deliver_one())
        row = self.row("mail")
        self.assertEqual((row["status"], row["attempt_count"], row["last_error"], row["sent_at"]), ("failed", 1, "email_rejected", None))
        self.assertFalse(email_outbox.deliver_one())

    def test_an_email_cut_off_by_a_restart_is_due_again_at_once_with_its_attempts_kept(self):
        self.queue("cut off", status="sending", due=NOW - timedelta(hours=1), updated=NOW - timedelta(hours=1))
        self.queue("sent", status="sent", due=NOW - timedelta(hours=1))
        with connect() as db:
            db.execute("UPDATE email_outbox SET attempt_count=3 WHERE id='cut off'")
        self.assertFalse(email_outbox.deliver_one())  # One being sent is nobody's to take
        email_outbox.recover_inflight()
        row = self.row("cut off")
        self.assertEqual((row["status"], row["attempt_count"], row["last_error"], row["next_attempt_at"], row["updated_at"]),
                         ("queued", 3, "process_restarted", at(NOW), at(NOW - timedelta(hours=1))))
        self.assertEqual(self.row("sent")["status"], "sent")
        self.assertTrue(email_outbox.deliver_one())
        self.assertEqual((self.sent, self.row("cut off")["attempt_count"]), (["cut off"], 4))

    def test_finished_emails_older_than_thirty_days_go_on_an_hourly_pass_whether_or_not_anything_is_sent(self):
        """They went only after a successful send, so when email stopped working nothing was removed (#649)."""
        old, recent = NOW - timedelta(days=30, seconds=1), NOW - timedelta(days=29)
        self.queue("old sent", status="sent", created=old)
        self.queue("old failed", status="failed", created=old)
        self.queue("old queued", status="queued", due=NOW + timedelta(days=1), created=old)  # Not finished: kept whatever its age
        self.queue("recent sent", status="sent", created=recent)
        self.failure = ms_mail.MailError("throttled", retryable=True)  # Email is not working
        with patch.object(email_outbox, "_pruned_at", float("-inf")):
            self.assertFalse(email_outbox.deliver_one())  # Nothing due, nothing sent
            with connect() as db:
                self.assertEqual(sorted(row[0] for row in db.execute("SELECT id FROM email_outbox")), ["old queued", "recent sent"])
            self.queue("another old", status="sent", created=old)
            email_outbox.deliver_one()
            self.assertIsNotNone(self.row("another old"))  # Not again within the hour
            self.assertEqual(email_outbox.prune_old(force=True), 1)

    def test_an_hourly_pass_with_nothing_old_takes_no_write_lock(self):
        import sqlite3

        self.queue("recent sent", status="sent", created=NOW - timedelta(days=1))
        seen: list[str] = []
        real = sqlite3.connect

        def watching(*args, **kwargs):
            connection = real(*args, **kwargs)
            connection.set_trace_callback(seen.append)
            return connection

        with patch("sqlite3.connect", watching):
            self.assertEqual(email_outbox.prune_old(force=True), 0)
        self.assertEqual([statement for statement in seen if statement.lstrip().upper().startswith(("BEGIN", "DELETE", "UPDATE", "INSERT"))], [])

if __name__ == "__main__":
    unittest.main()
