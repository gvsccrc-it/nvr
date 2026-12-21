"""A failed export says why in words, without an error number or a path on the server (#737)."""
from __future__ import annotations

import errno
import unittest

from app import exports


class FailureReasonTests(unittest.TestCase):
    def test_a_full_disk_is_said_in_words_with_what_to_do(self):
        reason = exports.failure_reason(OSError(errno.ENOSPC, "No space left on device", "/recordings/exports/abc.zip.partial"))
        self.assertIn("ran out of room", reason)
        self.assertIn("retry the export", reason)
        for raw in ("Errno", "28", "/recordings", "abc.zip"):
            self.assertNotIn(raw, reason)

    def test_no_operating_system_error_shows_its_number_or_its_path(self):
        for number in (errno.ENOSPC, errno.EDQUOT, errno.EACCES, errno.EPERM, errno.EROFS, errno.EIO, errno.ENOENT, errno.EMFILE):
            with self.subTest(errno=errno.errorcode[number]):
                reason = exports.failure_reason(OSError(number, "Some text from the system", "/data/secret-place/file"))
                self.assertNotIn("Errno", reason)
                self.assertNotIn("/data", reason)
                self.assertLessEqual(len(reason), 500)
                self.assertTrue(reason.endswith("."))

    def test_a_folder_that_cannot_be_written_names_permissions(self):
        self.assertIn("not allowed to write", exports.failure_reason(PermissionError(errno.EACCES, "Permission denied", "/recordings/exports")))

    def test_another_disk_error_keeps_the_systems_words(self):
        self.assertIn("input/output error", exports.failure_reason(OSError(errno.EIO, "Input/output error")))

    def test_the_nvrs_own_reasons_are_unchanged(self):
        self.assertEqual(exports.failure_reason(RuntimeError("Camera A has no footage in this range")), "Camera A has no footage in this range")
        self.assertEqual(exports.failure_reason(OSError("no number")), "no number")


if __name__ == "__main__":
    unittest.main()
