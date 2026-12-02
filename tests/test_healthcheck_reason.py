"""The container's health check says why the NVR is unhealthy (#641).

/healthz answers 503 with the reason ("Database damaged", "Data disk full"). The check printed only "HTTP Error 503", so Docker's health
log, which is what a deploy script can read, did not say whether a new version or the database was at fault."""
from __future__ import annotations

import contextlib
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from app import healthcheck


def answering(status: int, body: bytes):
    """A stand-in NVR whose /healthz gives this answer; yields its address."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the base class's name
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    @contextlib.contextmanager
    def serving():
        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}/healthz"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    return serving()


def check(url: str) -> tuple[int, str]:
    """The check's exit code and its one line. Asked of ``outcome``, not read back from the process's error stream: other threads of a
    whole test run write there too, and a first version of these tests caught one of their lines."""
    with mock.patch.object(healthcheck, "health_url", return_value=url):
        return healthcheck.outcome()


class ReasonTests(unittest.TestCase):
    def test_a_healthy_nvr_passes_and_says_nothing(self):
        with answering(200, b'{"status":"ok"}') as url:
            self.assertEqual(check(url), (0, ""))

    def test_an_unhealthy_nvr_fails_with_the_reason_it_gave(self):
        for reason in ("Database damaged", "Data disk full", "Database unavailable"):
            with answering(503, json.dumps({"detail": reason}).encode()) as url:
                self.assertEqual(check(url), (1, f"unhealthy: {reason}"), reason)

    def test_an_answer_that_gives_no_reason_fails_with_its_status(self):
        for body in (b"", b"not json", b'{"detail": {"nested": true}}', b'["a list"]', b'{"other": "field"}'):
            with answering(503, body) as url:
                code, said = check(url)
            self.assertEqual(code, 1, body)
            self.assertEqual(said, "unhealthy: the NVR answered 503", body)

    def test_a_reason_is_one_short_line_whatever_was_sent(self):
        with answering(503, json.dumps({"detail": "Database\ndamaged " + "x" * 1000}).encode()) as url:
            code, said = check(url)
        self.assertEqual(code, 1)
        self.assertNotIn("\n", said)
        self.assertEqual(len(said), len("unhealthy: ") + healthcheck.REASON_LENGTH)
        self.assertTrue(said.startswith("unhealthy: Database damaged x"))
        with answering(503, json.dumps({"detail": "x" * 3 * healthcheck.REASON_BYTES}).encode()) as url:
            self.assertEqual(check(url), (1, "unhealthy: the NVR answered 503"))  # More than is read: not guessed at

    def test_the_command_prints_what_the_check_said_and_exits_with_its_code(self):
        printed = []
        with mock.patch.object(healthcheck, "outcome", return_value=(1, "unhealthy: Database damaged")), \
                mock.patch.object(healthcheck, "print", lambda *args, **kwargs: printed.append((args, kwargs.get("file"))), create=True):
            self.assertEqual(healthcheck.main(), 1)
        self.assertEqual(printed, [(("unhealthy: Database damaged",), healthcheck.sys.stderr)])
        with mock.patch.object(healthcheck, "outcome", return_value=(0, "")), \
                mock.patch.object(healthcheck, "print", lambda *args, **kwargs: printed.append(args), create=True):
            self.assertEqual(healthcheck.main(), 0)
        self.assertEqual(len(printed), 1)  # A healthy NVR prints nothing

    def test_an_nvr_that_does_not_answer_fails_and_says_so(self):
        with answering(200, b"{}") as url:
            pass  # Stopped: nothing listens there now
        code, said = check(url)
        self.assertEqual(code, 1)
        self.assertTrue(said.startswith("unhealthy: "), said)


if __name__ == "__main__":
    unittest.main()
