"""The NVR runs on a SQLite that has the fix for the WAL-reset bug, and says so when it does not (#455).

The image's SQLite is built in the Dockerfile from a pinned release; nothing else in the tests would notice it going back to Debian's."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from app import sqlite_fix

DOCKERFILE = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")


class VersionTests(unittest.TestCase):
    def test_the_releases_with_the_fix(self):
        for version in ((3, 51, 3), (3, 51, 4), (3, 52, 0), (3, 55, 0), (4, 0, 0), (3, 50, 7), (3, 50, 8), (3, 44, 6)):
            with self.subTest(version=version):
                self.assertTrue(sqlite_fix.has_fix(version))

    def test_the_releases_without_it(self):
        for version in ((3, 46, 1), (3, 51, 2), (3, 51, 0), (3, 50, 6), (3, 44, 5), (3, 45, 9), (3, 40, 1), (3, 7, 0)):
            with self.subTest(version=version):
                self.assertFalse(sqlite_fix.has_fix(version))

    def test_an_unfixed_sqlite_is_an_error_in_the_log_and_a_fixed_one_a_line(self):
        with self.assertLogs("nvr.database", level="INFO") as logs:
            self.assertFalse(sqlite_fix.log_at_startup((3, 46, 1)))
            self.assertTrue(sqlite_fix.log_at_startup((3, 55, 0)))
        self.assertEqual([record.levelname for record in logs.records], ["ERROR", "INFO"])
        self.assertIn("SQLITE 3.46.1 CAN DAMAGE THE DATABASE", logs.output[0])
        self.assertIn("SQLite 3.55.0", logs.output[1])


class ImageTests(unittest.TestCase):
    def test_the_image_builds_a_fixed_sqlite_pinned_by_hash(self):
        match = re.search(r"https://sqlite\.org/\d{4}/sqlite-autoconf-(\d)(\d\d)(\d\d)00\.tar\.gz -o (\S+)", DOCKERFILE)
        self.assertIsNotNone(match, "the Dockerfile no longer builds SQLite from a named release")
        version = tuple(int(part) for part in match.group(1, 2, 3))
        self.assertTrue(sqlite_fix.has_fix(version), version)
        self.assertRegex(DOCKERFILE, rf"echo '[0-9a-f]{{64}}  {re.escape(match.group(4))}' \| sha256sum -c -")
        self.assertIn(f"# sqlite {'.'.join(str(part) for part in version)}\n", DOCKERFILE)

    def test_the_image_loads_it_and_the_build_stops_when_it_does_not(self):
        final = DOCKERFILE[DOCKERFILE.rindex("\nFROM "):]
        self.assertIn("COPY --from=sqlite /opt/sqlite/lib/libsqlite3.so.0 /usr/local/lib/", final)
        self.assertRegex(final, r"ldconfig \\\n\s+&& python -c \"import sqlite3;[^\n]*assert sqlite3\.sqlite_version_info >= \(3, 51, 3\)")
