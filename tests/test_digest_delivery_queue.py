"""A digest's deliveries as a queue: claiming, retrying with longer waits, giving up, recovering after a restart (#648).

Written on the digests' own code before it moved to the shared delivery queue (app/delivery_queue.py), and unchanged by the move."""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import digests, rule_actions
from app.store import connect, initialize

NOW = datetime(2026, 11, 20, 9, 0, 0, tzinfo=timezone.utc)


def at(moment: datetime) -> str:
    return moment.isoformat()


class DigestDeliveryQueueTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        previous = os.environ.get("NVR_DB_PATH")
        self.addCleanup(lambda: os.environ.pop("NVR_DB_PATH", None) if previous is None else os.environ.__setitem__("NVR_DB_PATH", previous))
        os.environ["NVR_DB_PATH"] = str(Path(self.temporary.name) / "state.sqlite3")
        initialize()
        self.now = NOW
        clock = patch.object(digests, "_now", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.performed: list[tuple[str, dict]] = []
        self.answer: tuple[int | None, str | None, bool] = (200, None, False)

        async def perform(delivery):
            self.performed.append((delivery["id"], dict(delivery)))
            return self.answer

        stand_in = patch.object(rule_actions, "_perform", perform)
        stand_in.start()
        self.addCleanup(stand_in.stop)
        with connect() as db:
            db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'reader','unused','operator')")
            db.execute("INSERT INTO digest_schedules(id,name,scope_json,recipient_user_id,shift_json,after_hours_json,last_period_end) VALUES('schedule','Night','{}',1,'{}','{}',?)", (at(NOW),))
            db.execute("INSERT INTO digest_actions(id,schedule_id,position,type,name,settings_json) VALUES('action','schedule',0,'webhook','Desk','{\"k\":1}')")
            db.execute("INSERT INTO digest_actions(id,schedule_id,position,type,name,enabled) VALUES('off','schedule',1,'webhook','Off',0)")

    def queue(self, name: str, action: str | None = "action", due: datetime | None = None, created: datetime | None = None, status: str = "queued", attempts: int = 0) -> None:
        with connect() as db:  # A digest of its own for each: an action delivers a digest once
            db.execute("INSERT INTO digests(id,name,recipient_user_id,period_start,period_end,body_json,text,created_at) VALUES(?,'Night',1,?,?,'{}','text',?)", (f"digest {name}", at(NOW), at(NOW), at(NOW)))
            db.execute("INSERT INTO digest_deliveries(id,digest_id,action_id,action_name,action_type,payload_json,status,attempt_count,next_attempt_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (name, f"digest {name}", action, "Desk", "webhook", "{}", status, attempts, at(due or NOW), at(created or NOW), at(created or NOW)))

    def row(self, name: str):
        with connect() as db:
            return db.execute("SELECT * FROM digest_deliveries WHERE id=?", (name,)).fetchone()

    def deliver(self) -> bool:
        return asyncio.run(digests.deliver_one())

    def test_due_deliveries_go_in_the_order_they_became_due_then_were_made_with_their_actions_settings(self):
        self.queue("later", due=NOW + timedelta(seconds=1))
        self.queue("second", created=NOW - timedelta(minutes=1))
        self.queue("third")
        self.queue("first", due=NOW - timedelta(minutes=5))
        while self.deliver():
            pass
        self.assertEqual([name for name, _ in self.performed], ["first", "second", "third"])
        given = self.performed[0][1]
        self.assertEqual((given["settings_json"], given["action_enabled"], given["attempt_count"], given["secret_ciphertext"]), ('{"k":1}', 1, 1, None))
        done = self.row("first")
        self.assertEqual((done["status"], done["attempt_count"], done["response_status"], done["last_error"], done["delivered_at"], done["updated_at"]),
                         ("delivered", 1, 200, None, at(NOW), at(NOW)))
        self.assertEqual((self.row("later")["status"], self.row("later")["attempt_count"]), ("queued", 0))

    def test_a_failure_that_may_pass_waits_longer_each_time_and_is_given_up_at_the_last_attempt(self):
        self.queue("one")
        self.answer = (503, "http_503", True)
        waits = []
        for attempt in range(1, digests.MAX_ATTEMPTS + 1):
            self.assertTrue(self.deliver())
            row = self.row("one")
            self.assertEqual((row["attempt_count"], row["last_error"], row["response_status"], row["updated_at"]), (attempt, "http_503", 503, at(self.now)))
            waits.append((datetime.fromisoformat(row["next_attempt_at"]) - self.now).total_seconds())
            if attempt < digests.MAX_ATTEMPTS:
                self.assertEqual(row["status"], "queued")
                self.assertFalse(self.deliver())  # Not before its time
                self.now = datetime.fromisoformat(row["next_attempt_at"])
        schedule = rule_actions.RETRY_SECONDS
        self.assertEqual(waits, [schedule[min(attempt - 1, len(schedule) - 1)] for attempt in range(1, digests.MAX_ATTEMPTS + 1)])
        self.assertEqual((self.row("one")["status"], self.row("one")["delivered_at"]), ("failed", None))
        self.assertFalse(self.deliver())

    def test_a_failure_that_cannot_pass_and_an_action_that_is_gone_or_off_are_given_up_at_once_without_sending(self):
        self.queue("refused")
        self.answer = (400, "http_400", False)
        self.assertTrue(self.deliver())
        self.assertEqual((self.row("refused")["status"], self.row("refused")["attempt_count"]), ("failed", 1))
        self.queue("gone", action=None)
        self.queue("off", action="off")
        self.assertTrue(self.deliver())
        self.assertTrue(self.deliver())
        self.assertEqual([name for name, _ in self.performed], ["refused"])  # Neither was sent
        for name in ("gone", "off"):
            self.assertEqual((self.row(name)["status"], self.row(name)["last_error"], self.row(name)["response_status"]), ("failed", "action_removed_or_disabled", None))

    def test_a_delivery_cut_off_by_a_restart_is_due_again_at_once_with_its_attempts_kept(self):
        self.queue("cut off", status="sending", due=NOW - timedelta(hours=1), created=NOW - timedelta(hours=1), attempts=3)
        self.queue("delivered", status="delivered", due=NOW - timedelta(hours=1))
        self.assertFalse(self.deliver())  # One being sent is nobody's to take
        digests.recover_inflight()
        row = self.row("cut off")
        self.assertEqual((row["status"], row["attempt_count"], row["last_error"], row["next_attempt_at"], row["updated_at"]),
                         ("queued", 3, "process_restarted", at(NOW), at(NOW - timedelta(hours=1))))
        self.assertEqual(self.row("delivered")["status"], "delivered")
        self.assertTrue(self.deliver())
        self.assertEqual(self.row("cut off")["attempt_count"], 4)


    def test_digests_older_than_ninety_days_go_on_an_hourly_pass_with_no_new_digest_and_take_their_deliveries(self):
        """They went only when a new digest was stored, so with digests switched off the old ones stayed (#649)."""
        self.queue("old", status="delivered")
        self.queue("recent", status="delivered")
        with connect() as db:
            db.execute("UPDATE digests SET created_at=? WHERE id='digest old'", (at(NOW - digests.KEEP_DIGESTS - timedelta(seconds=1)),))
            db.execute("UPDATE digests SET created_at=? WHERE id='digest recent'", (at(NOW - digests.KEEP_DIGESTS + timedelta(days=1)),))
        with patch.object(digests, "_pruned_at", float("-inf")):
            self.assertEqual(digests.prune_old(), 1)
            self.assertEqual(digests.prune_old(), 0)  # Not again within the hour
        with connect() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT id FROM digests")], ["digest recent"])
            self.assertEqual([row[0] for row in db.execute("SELECT id FROM digest_deliveries")], ["recent"])

    def test_an_hourly_pass_with_no_old_digest_takes_no_write_lock(self):
        import sqlite3

        self.queue("recent", status="delivered")
        seen: list[str] = []
        real = sqlite3.connect

        def watching(*args, **kwargs):
            connection = real(*args, **kwargs)
            connection.set_trace_callback(seen.append)
            return connection

        with patch("sqlite3.connect", watching):
            self.assertEqual(digests.prune_old(force=True), 0)
        self.assertEqual([statement for statement in seen if statement.lstrip().upper().startswith(("BEGIN", "DELETE", "UPDATE", "INSERT"))], [])

if __name__ == "__main__":
    unittest.main()
