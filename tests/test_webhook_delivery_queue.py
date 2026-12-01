"""Webhook deliveries as a queue: claiming, retrying with longer waits, giving up, recovering after a restart (#648).

Written on the webhooks' own code before it moved to the shared delivery queue (app/delivery_queue.py), and unchanged by the move. One
delivery at a time for each receiver, and pruning in batches, are tests/test_webhook_delivery.py and tests/test_webhook_drops.py."""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import webhooks
from app.store import connect, initialize

LONG_AGO = datetime(2026, 11, 20, 9, 0, 0, tzinfo=timezone.utc)


def at(moment: datetime) -> str:
    return moment.isoformat()


class WebhookDeliveryQueueTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        previous = os.environ.get("NVR_DB_PATH")
        self.addCleanup(lambda: os.environ.pop("NVR_DB_PATH", None) if previous is None else os.environ.__setitem__("NVR_DB_PATH", previous))
        os.environ["NVR_DB_PATH"] = str(Path(self.temporary.name) / "state.sqlite3")
        initialize()
        with connect() as db:
            for endpoint, enabled in (("desk", 1), ("gate", 1), ("off", 0)):
                db.execute("INSERT INTO webhook_endpoints(id,name,target_url_ciphertext,signing_secret_ciphertext,events_json,allow_private,enabled,created_at,updated_at) "
                           "VALUES(?,?,X'01',X'02','[]',1,?,?,?)", (endpoint, endpoint, enabled, at(LONG_AGO), at(LONG_AGO)))

    def queue(self, name: str, endpoint: str | None = "desk", due: datetime | None = None, created: datetime | None = None, status: str = "queued", attempts: int = 0) -> None:
        with connect() as db:
            db.execute("INSERT INTO webhook_deliveries(id,endpoint_id,endpoint_name,event_id,event_type,payload_json,status,attempt_count,next_attempt_at,created_at,updated_at) "
                       "VALUES(?,?,?,?,'ai.detection','{}',?,?,?,?,?)", (name, endpoint, endpoint or "gone", f"event {name}", status, attempts, at(due or LONG_AGO), at(created or LONG_AGO), at(created or LONG_AGO)))

    def row(self, name: str):
        with connect() as db:
            return db.execute("SELECT * FROM webhook_deliveries WHERE id=?", (name,)).fetchone()

    def test_a_receivers_deliveries_go_in_the_order_they_were_made_with_the_receivers_settings(self):
        self.queue("second", created=LONG_AGO + timedelta(seconds=1), due=LONG_AGO - timedelta(hours=1))  # Due earlier, made later: the order is by when it was made
        self.queue("first", created=LONG_AGO)
        self.queue("not yet", endpoint="gate", due=datetime.now(timezone.utc) + timedelta(hours=1))
        self.queue("no receiver", endpoint=None)  # Its receiver was removed: never claimed
        claimed = webhooks.claim_due_delivery()
        self.assertEqual((claimed["id"], claimed["attempt_count"], claimed["target_url_ciphertext"], claimed["signing_secret_ciphertext"], claimed["allow_private"], claimed["endpoint_enabled"]),
                         ("first", 1, b"\x01", b"\x02", 1, 1))
        self.assertEqual((self.row("first")["status"], self.row("first")["attempt_count"]), ("delivering", 1))
        self.assertIsNone(webhooks.claim_due_delivery())  # The receiver's next waits for this one; the others are not due or have no receiver
        webhooks.finish_delivery("first", 1, response_status=204)
        done = self.row("first")
        self.assertEqual((done["status"], done["response_status"], done["error_code"], done["delivered_at"] is not None, done["delivered_at"] == done["updated_at"]), ("delivered", 204, None, True, True))
        self.assertEqual(webhooks.claim_due_delivery()["id"], "second")
        self.assertEqual((self.row("no receiver")["status"], self.row("not yet")["status"]), ("queued", "queued"))

    def test_a_delivery_to_a_receiver_that_is_switched_off_is_still_claimed(self):
        self.queue("one", endpoint="off")
        self.assertEqual(webhooks.claim_due_delivery()["endpoint_enabled"], 0)  # What to do with it is the sender's to decide

    def test_a_failure_that_may_pass_waits_longer_each_time_and_is_given_up_at_the_eighth(self):
        self.queue("one")
        waits = []
        for attempt in range(1, webhooks.MAX_ATTEMPTS + 1):
            before = datetime.now(timezone.utc)
            webhooks.finish_delivery("one", attempt, response_status=503, error_code="http_503", retryable=True)
            row = self.row("one")
            waits.append(round((datetime.fromisoformat(row["next_attempt_at"]) - before).total_seconds()))
            self.assertEqual((row["status"], row["response_status"], row["error_code"], row["delivered_at"]), ("queued" if attempt < webhooks.MAX_ATTEMPTS else "failed", 503, "http_503", None))
        self.assertEqual(waits, [2, 5, 15, 60, 300, 1800, 3600, 3600])

    def test_a_failure_that_cannot_pass_is_given_up_at_once_and_one_with_no_code_gets_a_plain_one(self):
        self.queue("refused")
        webhooks.finish_delivery("refused", 1, response_status=400, error_code="http_400")
        self.assertEqual((self.row("refused")["status"], self.row("refused")["error_code"]), ("failed", "http_400"))
        self.queue("unknown", endpoint="gate")
        webhooks.finish_delivery("unknown", 1, retryable=True)
        self.assertEqual((self.row("unknown")["status"], self.row("unknown")["error_code"], self.row("unknown")["response_status"]), ("queued", "delivery_failed", None))

    def test_a_delivery_cut_off_by_a_restart_is_due_again_at_once_with_its_attempts_kept(self):
        self.queue("cut off", status="delivering", due=LONG_AGO, attempts=3)
        self.queue("delivered", status="delivered", endpoint="gate")
        self.assertIsNone(webhooks.claim_due_delivery())  # One being delivered is nobody's to take, and holds its receiver
        before = datetime.now(timezone.utc)
        webhooks.recover_inflight()
        row = self.row("cut off")
        self.assertEqual((row["status"], row["attempt_count"], row["error_code"]), ("queued", 3, "process_restarted"))
        self.assertGreaterEqual(datetime.fromisoformat(row["next_attempt_at"]), before)
        self.assertGreaterEqual(datetime.fromisoformat(row["updated_at"]), before)  # Unlike the other channels, recovery counts as a change to the row
        self.assertEqual(self.row("delivered")["status"], "delivered")
        self.assertEqual(webhooks.claim_due_delivery()["attempt_count"], 4)


if __name__ == "__main__":
    unittest.main()
