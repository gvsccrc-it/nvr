"""What saving the failover settings allows, refuses and writes (#684): pinned through the route before the rules moved out of it, and
asked of ``failover.change_settings`` directly since."""
from __future__ import annotations

import json

from app import failover, failover_link
from app.store import connect
from tests.test_failover import PEER_FINGERPRINT, SECRET, FailoverCase

HTTPS, HTTP = "https://192.0.2.20:8443", "http://192.0.2.20:8000"
TIMES = {"silence_seconds": 12, "lease_seconds": 5, "sync_seconds": 60}


class SettingsRulesTests(FailoverCase):
    def put(self, **body):
        return self.admin.put("/api/admin/failover", json={**TIMES, **body})

    def settings(self) -> dict:
        with connect() as db:
            return failover.read_settings(db)

    def saved(self, **columns) -> None:
        """Set columns as an earlier version left them."""
        with connect() as db:
            db.execute(f"UPDATE failover_settings SET {','.join(f'{name}=?' for name in columns)}", tuple(columns.values()))

    def last_audit(self) -> dict:
        with connect() as db:
            row = db.execute("SELECT details_json FROM audit_log WHERE action='failover_settings_changed' ORDER BY id DESC LIMIT 1").fetchone()
        return json.loads(row["details_json"])

    def test_becoming_a_standby_starts_its_watch_and_saving_it_again_does_not(self):
        self.assertEqual(self.put(role="standby", peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT, secret=SECRET).status_code, 200)
        first = self.state()
        self.assertIsNotNone(first["watching_since"])
        self.assertEqual((first["last_renewed_at"], first["takeover_active"], first["takeover_started_at"], first["yield_until"], first["last_error"], first["peer_state"]),
                         (None, 0, None, None, None, None))
        with connect() as db:
            failover._set_state(db, watching_since="2020-01-01T00:00:00.000Z", last_error="kept", last_renewed_at="2020-01-01T00:00:01.000Z")
        self.assertEqual(self.put(role="standby", peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT).status_code, 200)
        again = self.state()
        self.assertEqual((again["watching_since"], again["last_error"], again["last_renewed_at"]), ("2020-01-01T00:00:00.000Z", "kept", "2020-01-01T00:00:01.000Z"))

    def test_leaving_standby_clears_the_takeover_marks_and_nothing_else(self):
        self.put(role="standby", peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT, secret=SECRET)
        with connect() as db:
            failover._set_state(db, yield_until="2030-01-01T00:00:00.000Z", last_error="kept")
        for role in ("primary", "off"):
            body = {"role": role} if role == "off" else {"role": role, "peer_url": HTTPS, "peer_fingerprint": PEER_FINGERPRINT}
            self.assertEqual(self.put(**body).status_code, 200, role)
            state = self.state()
            self.assertEqual((state["takeover_active"], state["yield_until"], state["last_error"]), (0, None, "kept"), role)
        off = self.settings()
        self.assertEqual((off["role"], off["peer_url"], off["peer_fingerprint"], off["has_secret"]), ("off", None, None, True))  # The secret stays; the pair does not

    def test_the_other_nvr_is_needed_for_any_role_but_off_and_the_first_secret_too(self):
        self.assertEqual(self.put(role="primary").status_code, 422)
        self.assertEqual(self.put(role="primary", peer_url="  ").status_code, 422)
        refused = self.put(role="primary", peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT)
        self.assertEqual(refused.status_code, 422)
        self.assertIn("failover secret", refused.json()["detail"])
        self.assertEqual(self.settings()["role"], "off")

    def test_a_plain_address_is_saved_only_when_an_unencrypted_link_is_allowed(self):
        refused = self.put(role="primary", peer_url=HTTP, secret=SECRET)
        self.assertEqual((refused.status_code, refused.json()["detail"]), (422, failover.UNENCRYPTED_OUT))
        self.assertEqual(self.put(role="primary", peer_url=HTTP, secret=SECRET, allow_unencrypted=True).status_code, 200)
        saved = self.settings()
        self.assertEqual((saved["peer_url"], saved["allow_unencrypted"], saved["legacy_link"]), (HTTP, True, False))
        self.assertEqual(self.last_audit()["allow_unencrypted"], True)
        self.assertEqual(self.put(role="primary", peer_url=HTTP).status_code, 422)  # Asked again without it: not kept from before
        self.assertEqual(self.put(role="off", allow_unencrypted=True).status_code, 200)
        self.assertEqual((self.settings()["allow_unencrypted"], self.last_audit()["allow_unencrypted"]), (False, False))  # Off allows nothing

    def test_a_pair_from_before_the_upgrade_is_kept_while_its_address_stays_the_same(self):
        self.put(role="primary", peer_url=HTTP, secret=SECRET, allow_unencrypted=True)
        self.saved(legacy_link=1, allow_unencrypted=0)
        self.assertEqual(self.put(role="primary", peer_url=HTTP).status_code, 200)
        self.assertEqual((self.settings()["legacy_link"], self.last_audit()["kept_from_upgrade"]), (True, True))
        self.assertEqual(self.put(role="standby", peer_url=HTTP).status_code, 200)  # Another role, the same address: still kept
        self.assertTrue(self.settings()["legacy_link"])
        moved = self.put(role="standby", peer_url="http://192.0.2.21:8000")
        self.assertEqual((moved.status_code, moved.json()["detail"]), (422, failover.UNENCRYPTED_OUT))
        self.assertTrue(self.settings()["legacy_link"])  # A refused save changes nothing
        self.assertEqual(self.put(role="standby", peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT).status_code, 200)
        self.assertEqual((self.settings()["legacy_link"], self.last_audit()["kept_from_upgrade"]), (False, False))
        self.saved(legacy_link=1, peer_url=HTTP, peer_fingerprint=None)
        self.assertEqual(self.put(role="off").status_code, 200)
        self.assertFalse(self.settings()["legacy_link"])  # Switched off: the next pair is a new one

    def test_an_https_pair_needs_a_fingerprint_unless_it_was_saved_without_one_and_is_still_on(self):
        refused = self.put(role="primary", peer_url=HTTPS, secret=SECRET)
        self.assertEqual((refused.status_code, refused.json()["detail"]), (422, failover.FINGERPRINT_REQUIRED))
        self.put(role="primary", peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT, secret=SECRET)
        self.saved(peer_fingerprint=None)
        self.assertEqual(self.put(role="primary", peer_url=HTTPS).status_code, 200)
        self.assertIsNone(self.settings()["peer_fingerprint"])
        self.saved(role="off")
        self.assertEqual(self.put(role="primary", peer_url=HTTPS).status_code, 422)  # Off in between: a new pair

    def test_a_fingerprint_is_for_an_https_address_and_never_this_nvrs_own(self):
        with_plain = self.put(role="primary", peer_url=HTTP, secret=SECRET, allow_unencrypted=True, peer_fingerprint=PEER_FINGERPRINT)
        self.assertEqual(with_plain.status_code, 422)
        self.assertIn("https://", with_plain.json()["detail"])
        own = self.put(role="primary", peer_url=HTTPS, secret=SECRET, peer_fingerprint=failover_link.display(failover_link.certificate()[1]))
        self.assertEqual(own.status_code, 422)
        self.assertIn("this NVR's own fingerprint", own.json()["detail"])
        self.assertEqual(self.put(role="primary", peer_url=HTTPS, secret=SECRET, peer_fingerprint="not a fingerprint").status_code, 422)
        self.assertEqual(self.settings()["role"], "off")

    def test_what_was_saved_is_in_the_audit_log_without_the_secret(self):
        self.assertEqual(self.put(role="primary", peer_url=HTTPS + "/", peer_fingerprint=PEER_FINGERPRINT, secret=SECRET).status_code, 200)
        details = self.last_audit()
        self.assertEqual((details["role"], details["peer"], details["secret_changed"], details["allow_unencrypted"], details["kept_from_upgrade"]),
                         ("primary", HTTPS, True, False, False))
        self.assertEqual(details["peer_fingerprint"], failover_link.display(failover_link.normalize_fingerprint(PEER_FINGERPRINT)))
        self.assertNotIn(SECRET, json.dumps(details))
        self.put(role="primary", peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT)
        self.assertEqual(self.last_audit()["secret_changed"], False)
        with connect() as db:
            self.assertEqual(failover.shared_secret(db), SECRET)  # Left out: the saved one is kept


class ChangeSettingsTests(FailoverCase):
    """The same rules asked of the module, with no request: what the router now only translates."""

    def user(self) -> int:
        with connect() as db:
            return int(db.execute("SELECT id FROM users WHERE role='administrator' ORDER BY id LIMIT 1").fetchone()[0])

    def test_a_refusal_carries_its_status_and_changes_nothing(self):
        cases = (
            (dict(role="primary"), 422, "Enter the address of the other NVR"),
            (dict(role="primary", peer_url=HTTP, secret=SECRET), 422, failover.UNENCRYPTED_OUT),
            (dict(role="primary", peer_url=HTTPS, secret=SECRET), 422, failover.FINGERPRINT_REQUIRED),
            (dict(role="primary", peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT), 422, f"Enter a failover secret of at least {failover.MIN_SECRET_LENGTH} characters, the same on both NVRs"),
        )
        for wanted, status, detail in cases:
            with self.assertRaises(failover.SettingsRefused) as refused:
                failover.change_settings(self.user(), **TIMES, **wanted)
            self.assertEqual((refused.exception.status, refused.exception.detail), (status, detail), wanted)
        with connect() as db:
            self.assertEqual(failover.read_settings(db)["role"], "off")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_log WHERE action='failover_settings_changed'").fetchone()[0], 0)

    def test_a_standby_recording_in_the_primarys_place_is_not_changed(self):
        failover.change_settings(self.user(), role="standby", peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT, secret=SECRET, **TIMES)
        with connect() as db:
            failover._set_state(db, takeover_active=1)
        for role in ("off", "primary"):
            with self.assertRaises(failover.SettingsRefused) as refused:
                failover.change_settings(self.user(), role=role, peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT, **TIMES)
            self.assertEqual(refused.exception.status, 409, role)
        failover.change_settings(self.user(), role="standby", peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT, **{**TIMES, "sync_seconds": 120})  # Its own settings may still change
        self.assertEqual(self.state()["takeover_active"], 1)

    def test_only_a_standby_is_asked_to_sync(self):
        with self.assertRaises(failover.SettingsRefused) as refused:
            failover.request_sync(self.user())
        self.assertEqual(refused.exception.status, 409)
        failover.change_settings(self.user(), role="standby", peer_url=HTTPS, peer_fingerprint=PEER_FINGERPRINT, secret=SECRET, **TIMES)
        failover.request_sync(self.user())
        self.assertEqual(self.state()["sync_requested"], 1)

    def test_the_router_uses_no_private_name_of_the_module(self):
        from pathlib import Path

        import app.api.failover as router

        self.assertNotIn("failover._", Path(router.__file__).read_text(encoding="utf-8"))
