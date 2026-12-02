"""The signatures the NVR makes and checks (#684), pinned byte for byte before their shared steps became ``app/signed.py``: other systems
(a webhook receiver, an inbound event's sender, the other NVR of a failover pair) depend on every one of these bytes."""
from __future__ import annotations

import unittest
from unittest import mock

from app import external_events, failover, webhooks

SECRET = "a-shared-secret-of-enough-length"
WHEN = 1_800_000_000
NVR_SIGNATURE = "sha256=de81c22d06da0a04804dfa7c2602fff329b0c393ea7628994bbeb85f62a77738"
REQUEST = {
    "X-Failover-Timestamp": "1800000000",
    "X-Failover-Signature": "sha256=bbbb421a8a49f0440c7e235f661f3b539cba985085339c9083ddc4c65ae4cc04",
    "X-Failover-Nonce": "nnnnnnnnnnnnnnnnnnnn",
    "X-Failover-Signature-2": "sha256=52f7696b507ae710afeeb06e3618b85bcb34663ea0ad4c76bbfeedb3afc9b641",
}
ANSWER = {"X-Failover-Timestamp": "1800000000", "X-Failover-Signature": "sha256=3bedde1151247b00561d47c8539b0c73f83bd00c635e2e5d9a446666fa38fba8"}
LEASE = "/api/inbound/failover/lease"


class MadeTests(unittest.TestCase):
    def test_a_webhook_and_an_inbound_event_carry_the_same_signature_over_the_time_and_the_body(self):
        with mock.patch("time.time", return_value=WHEN):
            sent = webhooks.signed_headers(SECRET, "evt-1", "alarm.created", b'{"a":1}')
            event = external_events.sign(SECRET, b'{"a":1}')
        self.assertEqual(sent, {"Content-Type": "application/json", "X-NVR-Event-ID": "evt-1", "X-NVR-Event-Type": "alarm.created", "X-NVR-Timestamp": "1800000000",
                                "X-NVR-Signature": NVR_SIGNATURE})
        self.assertEqual(event, {"X-NVR-Timestamp": "1800000000", "X-NVR-Signature": NVR_SIGNATURE})

    def test_a_failover_request_and_its_answer_are_signed_as_they_always_were(self):
        request = failover.sign(SECRET, "POST", LEASE, b'{"a":1}', timestamp=WHEN, nonce="n" * 20)
        self.assertEqual(request, REQUEST)
        self.assertEqual(failover.sign_answer(SECRET, LEASE, b'{"ok":true}', request["X-Failover-Signature-2"], timestamp=WHEN), ANSWER)


class CheckedTests(unittest.TestCase):
    def test_an_inbound_event_is_believed_for_five_minutes_and_only_as_signed(self):
        for now, believed in ((WHEN, True), (WHEN + 300, True), (WHEN - 300, True), (WHEN + 301, False), (WHEN - 301, False)):
            self.assertEqual(external_events.verify_signature(SECRET, b'{"a":1}', str(WHEN), NVR_SIGNATURE, now=now), believed, now)
        for secret, body, stamp, signature in ((SECRET + "x", b'{"a":1}', str(WHEN), NVR_SIGNATURE), (SECRET, b'{"a":2}', str(WHEN), NVR_SIGNATURE),
                                               (SECRET, b'{"a":1}', str(WHEN + 1), NVR_SIGNATURE), (SECRET, b'{"a":1}', str(WHEN), NVR_SIGNATURE[7:]),
                                               (SECRET, b'{"a":1}', str(WHEN), NVR_SIGNATURE.upper()), (SECRET, b'{"a":1}', str(WHEN), None),
                                               (SECRET, b'{"a":1}', None, NVR_SIGNATURE), (SECRET, b'{"a":1}', "soon", NVR_SIGNATURE),
                                               (SECRET, b'{"a":1}', str(WHEN), "sha256=café")):
            self.assertFalse(external_events.verify_signature(secret, body, stamp, signature, now=WHEN), (secret, body, stamp, signature))

    def test_a_failover_request_is_obeyed_for_a_minute_and_says_why_it_is_not(self):
        lower = {name.lower(): value for name, value in REQUEST.items()}
        old_style = {"x-failover-timestamp": lower["x-failover-timestamp"], "x-failover-signature": lower["x-failover-signature"]}
        self.assertEqual(failover.request_problem(SECRET, "POST", LEASE, b'{"a":1}', old_style, now=WHEN), "outdated")  # Right, but without the one-time value
        self.assertEqual(failover.request_problem(SECRET, "POST", LEASE, b'{"a":1}', old_style, now=WHEN + 61), "clock:61")
        self.assertEqual(failover.request_problem(SECRET, "POST", LEASE, b'{"a":1}', old_style, now=WHEN - 61), "clock:-61")
        self.assertEqual(failover.request_problem(SECRET, "POST", LEASE, b'{"a":2}', old_style, now=WHEN), "signature")
        self.assertEqual(failover.request_problem(SECRET, "GET", LEASE, b'{"a":1}', old_style, now=WHEN), "signature")
        self.assertEqual(failover.request_problem(SECRET, "POST", LEASE, b'{"a":1}', {**lower, "x-failover-signature-2": lower["x-failover-signature"]}, now=WHEN), "signature")
        self.assertEqual(failover.request_problem(SECRET, "POST", LEASE, b'{"a":1}', {**lower, "x-failover-signature-2": lower["x-failover-signature-2"][7:]}, now=WHEN), "signature")
        with mock.patch.dict(failover._seen_nonces, clear=True):
            self.assertIsNone(failover.request_problem(SECRET, "POST", LEASE, b'{"a":1}', lower, now=WHEN + 60))
            self.assertEqual(failover.request_problem(SECRET, "POST", LEASE, b'{"a":1}', lower, now=WHEN + 60), "replay")
        self.assertTrue(failover.verify(SECRET, "POST", LEASE, b'{"a":1}', str(WHEN), REQUEST["X-Failover-Signature"], now=WHEN + 60))
        self.assertFalse(failover.verify(SECRET, "POST", LEASE, b'{"a":1}', str(WHEN), REQUEST["X-Failover-Signature"], now=WHEN + 61))

    def test_a_failover_answer_is_believed_only_for_its_own_request(self):
        asked = REQUEST["X-Failover-Signature-2"]
        self.assertIsNone(failover.answer_problem(SECRET, LEASE, b'{"ok":true}', asked, str(WHEN), ANSWER["X-Failover-Signature"], now=WHEN))
        self.assertEqual(failover.answer_problem(SECRET, LEASE, b'{"ok":true}', asked, str(WHEN), ANSWER["X-Failover-Signature"], now=WHEN + 61), "clock:61")
        self.assertEqual(failover.answer_problem(SECRET, LEASE, b'{"ok":true}', REQUEST["X-Failover-Signature"], str(WHEN), ANSWER["X-Failover-Signature"], now=WHEN), "signature")
        self.assertEqual(failover.answer_problem(SECRET, LEASE, b'{"ok":false}', asked, str(WHEN), ANSWER["X-Failover-Signature"], now=WHEN), "signature")
        self.assertEqual(failover.answer_problem(SECRET, LEASE, b'{"ok":true}', asked, "later", ANSWER["X-Failover-Signature"], now=WHEN), "signature")


if __name__ == "__main__":
    unittest.main()
