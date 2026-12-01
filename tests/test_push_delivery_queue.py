"""Push deliveries as a queue: claiming in order, counting attempts, retrying with longer waits, giving up (#648).

Written on the push module's own code before its claim moved to the shared delivery queue (app/delivery_queue.py), and unchanged by the
move. What a push service's answer means for the device (forgotten on 410, and so on) and what happens to a delivery cut off by a restart
(#523) stay the push module's own."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx

from app import native_push, push
from app.store import connect
from tests.test_push_limits import Case

NOW = datetime(2026, 11, 22, 9, 0, 0, tzinfo=timezone.utc)


def at(moment: datetime) -> str:
    return moment.isoformat()


class PushDeliveryQueueTests(Case):
    def setUp(self):
        super().setUp()
        self.now = NOW
        self.sent: list[str] = []
        self.answer: tuple[int | None, str | None] = (200, None)

        def send(client, kind, token, payload):
            self.sent.append(payload["name"])
            return self.answer

        for stand_in in (patch.object(push, "_now", lambda: self.now), patch.object(native_push, "send", send)):
            stand_in.start()
            self.addCleanup(stand_in.stop)
        with connect() as db:
            db.execute("INSERT INTO push_subscriptions(id,user_id,endpoint,p256dh,auth,kind) VALUES('phone',1,'fcm:token','k','a','fcm')")
        self.client = httpx.Client()
        self.addCleanup(self.client.close)

    def queue(self, name: str, due: datetime | None = None) -> None:
        with connect() as db:  # No alarm: a maintenance reminder, which needs no camera
            db.execute("INSERT INTO push_deliveries(id,subscription_id,alarm_id,payload_json,next_attempt_at,created_at) VALUES(?,'phone',NULL,?,?,?)", (name, f'{{"name":"{name}"}}', at(due or NOW), at(NOW)))

    def row(self, name: str):
        with connect() as db:
            return db.execute("SELECT * FROM push_deliveries WHERE id=?", (name,)).fetchone()

    def deliver(self) -> list[str]:
        return push.deliver_due(self.client)

    def test_due_deliveries_go_in_the_order_they_became_due_and_one_not_yet_due_waits(self):
        self.queue("later", due=NOW + timedelta(seconds=1))
        self.queue("second", due=NOW - timedelta(minutes=1))
        self.queue("first", due=NOW - timedelta(minutes=5))
        self.assertEqual(self.deliver(), ["sent", "sent"])
        self.assertEqual(self.sent, ["first", "second"])
        self.assertEqual((self.row("first")["status"], self.row("first")["attempt_count"], self.row("first")["last_error"]), ("sent", 1, None))
        self.assertEqual((self.row("later")["status"], self.row("later")["attempt_count"]), ("queued", 0))
        self.assertEqual(self.deliver(), [])

    def test_a_failure_waits_longer_each_time_and_is_given_up_at_the_last_attempt(self):
        self.queue("one")
        self.answer = (500, "HTTP 500")
        waits = []
        for attempt in range(1, push.MAX_ATTEMPTS + 1):
            last = attempt == push.MAX_ATTEMPTS
            self.assertEqual(self.deliver(), ["failed" if last else "retrying"])
            row = self.row("one")
            self.assertEqual((row["attempt_count"], row["last_error"], row["status"]), (attempt, "HTTP 500", "failed" if last else "queued"))
            if not last:
                waits.append((datetime.fromisoformat(row["next_attempt_at"]) - self.now).total_seconds())
                self.assertEqual(self.deliver(), [])  # Not before its time
                self.now = datetime.fromisoformat(row["next_attempt_at"])
        self.assertEqual(waits, list(push.RETRY_SECONDS[:push.MAX_ATTEMPTS - 1]))
        self.assertEqual(self.deliver(), [])

    def test_a_refusal_is_given_up_at_once_and_a_device_that_is_gone_is_forgotten_with_its_queue(self):
        self.queue("refused")
        self.answer = (400, "HTTP 400")
        self.assertEqual(self.deliver(), ["failed"])
        self.assertEqual((self.row("refused")["status"], self.row("refused")["attempt_count"]), ("failed", 1))
        self.queue("gone")
        self.answer = (410, "HTTP 410")
        self.assertEqual(self.deliver(), ["removed"])
        with connect() as db:
            self.assertEqual((db.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0], db.execute("SELECT COUNT(*) FROM push_deliveries").fetchone()[0]), (0, 0))


if __name__ == "__main__":
    import unittest

    unittest.main()
