"""Odd input on the sign-in paths is refused, not answered with a server error (#371)."""
from __future__ import annotations

import ast
import hashlib
import json
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import external_events, mfa, webauthn
from app.principal import WALL_COOKIE_NAME
from app.security import token_digest
from tests.test_access_grants import GrantCase

ODD = "café-\U0001f511"


class DigestTests(unittest.TestCase):
    def test_every_token_the_nvr_issues_has_the_digest_it_always_had(self):
        for token in ("abc", "nvr_AbC-123_xyz", "A" * 43):
            self.assertEqual(token_digest(token), hashlib.sha256(token.encode("ascii")).hexdigest())

    def test_a_token_that_is_not_ascii_is_digested_and_matches_nothing(self):
        self.assertEqual(len(token_digest(ODD)), 64)
        self.assertEqual(len(token_digest("\udcff")), 64)  # A lone surrogate, as a decoded header can hold

    def test_a_signature_that_is_not_ascii_is_wrong_not_an_error(self):
        self.assertFalse(external_events.verify_signature("secret", b"{}", "1700000000", "sha256=" + ODD, now=1700000000))
        self.assertFalse(external_events.verify_signature("secret", b"{}", "1700000000", "sha256=\udcff", now=1700000000))

    def test_a_passkey_answer_that_is_not_shaped_like_one_is_malformed(self):
        rp = webauthn.RelyingParty("nvr.example.test", "https://nvr.example.test")
        for credential in ({"response": "a string"}, {"response": ["a", "list"]}, {"response": None}, {}):
            with self.assertRaises(webauthn.WebAuthnError, msg=credential):
                webauthn.verify_registration(credential, b"challenge", rp)
            with self.assertRaises(webauthn.WebAuthnError, msg=credential):
                webauthn.verify_assertion(credential, b"challenge", rp, b"", 0, False)


    def test_a_one_time_code_of_digits_that_are_not_ascii_matches_nothing(self):
        """#689: ``str.isdigit`` accepts them, and comparing them as text raised."""
        for code in ("\u0661\u0662\u0663\u0664\u0665\u0666", "\uff11\uff12\uff13\uff14\uff15\uff16", "12345\u00b2"):
            self.assertIsNone(mfa.matching_totp_step(b"0" * 20, code, 0), code)
        step = mfa.totp_step()
        self.assertEqual(mfa.matching_totp_step(b"0" * 20, mfa.totp_code(b"0" * 20, step), 0), step)  # A right code is still right

    def test_a_passkey_answer_whose_challenge_is_not_ascii_answers_nothing(self):
        """#689: comparing the challenge as text raised."""
        rp = webauthn.RelyingParty("nvr.example.test", "https://nvr.example.test")
        for challenge in (ODD, "\udcff"):
            raw = webauthn.b64url(json.dumps({"type": "webauthn.get", "challenge": challenge, "origin": rp.origin}).encode("utf-8", "surrogatepass"))
            with self.assertRaises(webauthn.WebAuthnError, msg=challenge):
                webauthn._client_data({"clientDataJSON": raw}, "webauthn.get", b"x" * 32, rp)


# Every place app/ compares two secrets in constant time, and why text a caller sends cannot make it raise: comparing text raises on a
# character outside ASCII (#371, #681, #689). A new comparison belongs here with its reason, compared as bytes when either side is a caller's.
COMPARISONS = {
    ("api_tokens.py", "authenticate"): "two SHA-256 hex digests the NVR made",
    ("failover_link.py", "start_tls"): "two SHA-256 hex digests the NVR made",
    ("known_browser.py", "knows"): "bytes",
    ("mfa.py", "matching_totp_step"): "bytes",
    ("push.py", "verify_thumbnail_token"): "the signature decoded to bytes, and the bytes the NVR made",
    ("security.py", "verify_password"): "two digests as bytes, both made by the NVR",
    ("setup_code.py", "check"): "bytes",
    ("signed.py", "same"): "bytes",  # For a webhook's and an inbound event's signature and a failover pair's (#684)
    ("webauthn.py", "_check_relying_party"): "two SHA-256 digests as bytes: the one in the passkey's answer, already bytes, and the NVR's own",
    ("webauthn.py", "_client_data"): "bytes",
}


def _comparisons() -> dict[tuple[str, str], str]:
    found = {}
    for path in sorted((Path(__file__).resolve().parents[1] / "app").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in (node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
            for call in (node for node in ast.walk(function) if isinstance(node, ast.Call)):
                if isinstance(call.func, ast.Attribute) and call.func.attr == "compare_digest":
                    found[(path.name, function.name)] = ast.unparse(call)
    return found


class ComparisonTests(unittest.TestCase):
    def test_every_constant_time_comparison_is_listed_with_why_it_cannot_raise(self):
        found = _comparisons()
        self.assertEqual(sorted(found), sorted(COMPARISONS), "List the comparison in COMPARISONS, compared as bytes when a caller sends either side")

    def test_a_comparison_listed_as_bytes_encodes_both_sides(self):
        for place, call in _comparisons().items():
            if COMPARISONS.get(place) != "bytes":
                continue
            arguments = ast.parse(call, mode="eval").body.args
            self.assertEqual(len(arguments), 2, call)
            for argument in arguments:
                self.assertTrue(isinstance(argument, ast.Call) and getattr(argument.func, "attr", "") == "encode", f"{place}: {call}")


class RouteTests(GrantCase):
    def test_a_session_or_wall_cookie_that_is_not_ascii_is_not_signed_in(self):
        for name in ("nvr_session", WALL_COOKIE_NAME):
            client = TestClient(self.app, raise_server_exceptions=False)
            response = client.get("/api/cameras", headers={"Cookie": f"{name}=café".encode("utf-8")})
            self.assertEqual(response.status_code, 401, name)

    def test_a_sign_in_challenge_that_is_not_ascii_is_an_ordinary_refusal(self):
        client = TestClient(self.app, raise_server_exceptions=False)
        for path, body in (("/api/auth/mfa/verify", {"challenge": ODD, "code": "123456"}), ("/api/auth/mfa/passkey/options", {"challenge": ODD})):
            response = client.post(path, json=body)
            self.assertIn(response.status_code, (400, 401, 422), f"{path}: {response.status_code} {response.text}")


if __name__ == "__main__":
    unittest.main()
