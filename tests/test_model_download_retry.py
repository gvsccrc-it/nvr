"""The plate models for the tests are asked for again when a download fails in passing (#675)."""
from __future__ import annotations

import io
import unittest
import urllib.error
from unittest import mock

from tests.fixtures import real_plate_models


def expired():
    return urllib.error.HTTPError("https://example.test/model.onnx", 618, "jwt:expired", None, None)  # type: ignore[arg-type]


class DownloadRetryTests(unittest.TestCase):
    def download(self, answers):
        answers = iter(answers)

        def urlopen(url, timeout=None):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(answer)

        with mock.patch("urllib.request.urlopen", urlopen), mock.patch.object(real_plate_models, "DOWNLOAD_PAUSE_SECONDS", 0):
            return real_plate_models._download("https://example.test/model.onnx")

    def test_a_download_that_fails_in_passing_is_asked_for_again(self):
        self.assertEqual(self.download([expired(), expired(), b"model"]), b"model")

    def test_one_that_keeps_failing_is_given_up_with_its_error(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.download([expired()] * real_plate_models.DOWNLOAD_ATTEMPTS)
        self.assertEqual(caught.exception.code, 618)

    def test_the_image_build_asks_again_on_any_error_too(self):
        from pathlib import Path

        dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")
        downloads = [line for line in dockerfile.splitlines() if "curl " in line and "https://" in line]
        self.assertTrue(downloads)
        self.assertEqual([line for line in downloads if "--retry-all-errors" not in line], [])  # curl's plain --retry does not count a status like 618


if __name__ == "__main__":
    unittest.main()
