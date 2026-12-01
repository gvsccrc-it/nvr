"""A rule's action deliveries as a queue: claiming, one at a time for each action, retrying, giving up, pruning, recovering (#648).

Written on the rule actions' own code before it moved to the shared delivery queue (app/delivery_queue.py), and unchanged by the move.
A relay pulse cut off by a restart is never sent again (#527): that is tests/test_hung_receivers.py, and stays the channel's own step."""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import rule_actions
from app.store import connect, initialize

NOW = datetime(2026, 11, 20, 9, 0, 0, tzinfo=timezone.utc)


def at(moment: datetime) -> str:
    return moment.isoformat()


class RuleActionDeliveryQueueTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        previous = os.environ.get("NVR_DB_PATH")
        self.addCleanup(lambda: os.environ.pop("NVR_DB_PATH", None) if previous is None else os.environ.__setitem__("NVR_DB_PATH", previous))
        os.environ["NVR_DB_PATH"] = str(Path(self.temporary.name) / "state.sqlite3")
        initialize()
        self.now = NOW
        for stand_in in (patch.object(rule_actions, "_now", lambda: self.now), patch.object(rule_actions, "_perform", self.perform), patch.object(rule_actions, "_pruned_at", None)):
            stand_in.start()
            self.addCleanup(stand_in.stop)
        self.performed: list[tuple[str, dict]] = []
        self.answer: tuple[int | None, str | None, bool] = (200, None, False)
        with connect() as db:
            db.execute("PRAGMA foreign_keys=OFF")  # The queue is about deliveries: the rule they belong to is not made here
            for action, enabled in (("desk", 1), ("gate", 1), ("off", 0)):
                db.execute("INSERT INTO rule_actions(id,rule_id,position,type,name,enabled,settings_json) VALUES(?,'rule',0,'webhook',?,?,'{\"k\":1}')", (action, action, enabled))

    async def perform(self, delivery):
        self.performed.append((delivery["id"], dict(delivery)))
        return self.answer

    def queue(self, name: str, action: str | None = "desk", due: datetime | None = None, created: datetime | None = None, status: str = "queued", attempts: int = 0,
              updated: datetime | None = None) -> None:
        with connect() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("INSERT INTO rule_action_deliveries(id,rule_id,action_id,action_name,action_type,rule_event_id,payload_json,status,attempt_count,next_attempt_at,created_at,updated_at) "
                       "VALUES(?,'rule',?,?,'webhook',?,'{}',?,?,?,?,?)", (name, action, action or "gone", f"event {name}", status, attempts, at(due or NOW), at(created or NOW), at(updated or created or NOW)))

    def row(self, name: str):
        with connect() as db:
            return db.execute("SELECT * FROM rule_action_deliveries WHERE id=?", (name,)).fetchone()

    def deliver(self) -> bool:
        return asyncio.run(rule_actions.deliver_one())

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

    def test_an_action_gets_one_delivery_at_a_time_and_does_not_hold_up_another_actions(self):
        """A receiver that does not answer holds up only its own deliveries (#527)."""
        self.queue("being sent", action="desk", status="sending")
        self.queue("desk next", action="desk", due=NOW - timedelta(minutes=5))  # Due first, but its action is busy
        self.queue("gate one", action="gate")
        self.queue("no action", action=None)  # Its action was removed: nothing to wait behind
        claimed = []
        while (delivery := rule_actions._claim()) is not None:
            claimed.append(delivery["id"])
        self.assertEqual(sorted(claimed), ["gate one", "no action"])
        self.assertEqual(self.row("desk next")["status"], "queued")
        rule_actions._finish("being sent", 1, response_status=200)
        self.assertEqual(rule_actions._claim()["id"], "desk next")

    def test_a_failure_that_may_pass_waits_longer_each_time_and_is_given_up_at_the_eighth(self):
        self.queue("one")
        self.answer = (503, "http_503", True)
        waits = []
        for attempt in range(1, rule_actions.MAX_ATTEMPTS + 1):
            self.assertTrue(self.deliver())
            row = self.row("one")
            self.assertEqual((row["attempt_count"], row["last_error"], row["response_status"], row["updated_at"]), (attempt, "http_503", 503, at(self.now)))
            waits.append((datetime.fromisoformat(row["next_attempt_at"]) - self.now).total_seconds())
            if attempt < rule_actions.MAX_ATTEMPTS:
                self.assertEqual(row["status"], "queued")
                self.assertFalse(self.deliver())
                self.now = datetime.fromisoformat(row["next_attempt_at"])
        self.assertEqual(waits, [2, 5, 15, 60, 300, 1800, 3600, 3600])
        self.assertEqual((self.row("one")["status"], self.row("one")["delivered_at"]), ("failed", None))

    def test_a_failure_that_cannot_pass_and_an_action_that_is_gone_or_off_are_given_up_at_once_without_sending(self):
        self.queue("refused")
        self.answer = (400, "http_400", False)
        self.assertTrue(self.deliver())
        self.assertEqual((self.row("refused")["status"], self.row("refused")["attempt_count"]), ("failed", 1))
        self.queue("gone", action=None)
        self.queue("off", action="off")
        self.assertTrue(self.deliver())
        self.assertTrue(self.deliver())
        self.assertEqual([name for name, _ in self.performed], ["refused"])
        for name in ("gone", "off"):
            self.assertEqual((self.row(name)["status"], self.row(name)["last_error"]), ("failed", "action_removed_or_disabled"))

    def test_finished_deliveries_older_than_thirty_days_are_pruned_with_a_delivery_at_most_once_an_hour(self):
        old = NOW - timedelta(days=30, seconds=1)
        for name, status in (("old delivered", "delivered"), ("old failed", "failed")):
            self.queue(name, status=status, updated=old, due=old)
        self.queue("old queued", due=NOW + timedelta(days=1), updated=old)
        self.queue("recent", status="delivered", updated=NOW - timedelta(days=29))
        self.queue("one")
        self.assertTrue(self.deliver())
        with connect() as db:
            self.assertEqual(sorted(row[0] for row in db.execute("SELECT id FROM rule_action_deliveries")), ["old queued", "one", "recent"])
        self.queue("another old", status="failed", updated=old, due=old)
        self.queue("two", action="gate")
        self.assertTrue(self.deliver())
        self.assertIsNotNone(self.row("another old"))  # Not again within the hour (#353)

    def test_a_delivery_cut_off_by_a_restart_is_due_again_at_once_with_its_attempts_kept(self):
        self.queue("cut off", status="sending", due=NOW - timedelta(hours=1), created=NOW - timedelta(hours=1), attempts=3)
        self.queue("delivered", status="delivered", due=NOW - timedelta(hours=1), action="gate")
        self.assertEqual(rule_actions.recover_inflight(), [])  # No relay among them
        row = self.row("cut off")
        self.assertEqual((row["status"], row["attempt_count"], row["last_error"], row["next_attempt_at"], row["updated_at"]),
                         ("queued", 3, "process_restarted", at(NOW), at(NOW - timedelta(hours=1))))
        self.assertEqual(self.row("delivered")["status"], "delivered")
        self.assertTrue(self.deliver())
        self.assertEqual(self.row("cut off")["attempt_count"], 4)


if __name__ == "__main__":
    unittest.main()
