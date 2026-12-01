"""Room on a disk for a large file (#683): the reserve of #634 in one place."""
from __future__ import annotations

import types
import unittest
from pathlib import Path
from unittest import mock

from app import data_disk, disk_room

GB = 1 << 30
MB = 1 << 20


def disk(total: int, free: int):
    return mock.patch.object(disk_room, "usage", lambda _folder: types.SimpleNamespace(total=total, used=total - free, free=free))


class RoomTests(unittest.TestCase):
    def test_a_write_must_leave_the_reserve_and_never_less_than_the_writers_own_least(self):
        self.assertEqual(disk_room.left_free(100 * GB, 64 * MB), 5 * GB)  # 5% of the disk
        self.assertEqual(disk_room.left_free(1 * GB, 64 * MB), data_disk.RESERVE_MIN_BYTES)  # at least 256 MB
        self.assertEqual(disk_room.left_free(1 * GB, 512 * MB), 512 * MB)  # or the writer's own least, when that is more

    def test_short_says_what_is_missing_or_nothing(self):
        with disk(100 * GB, 6 * GB):
            self.assertIsNone(disk_room.short("/data", 1 * GB, least=64 * MB))
            self.assertIsNone(disk_room.short("/data", 1 * GB - 1, least=64 * MB))
        with disk(100 * GB, 6 * GB - 1):
            missing = disk_room.short("/data", 1 * GB, least=64 * MB)
        self.assertEqual((missing.folder, missing.needed, missing.free, missing.kept), (Path("/data"), 6 * GB, 6 * GB - 1, 5 * GB))

    def test_a_recovery_keeps_only_its_own_small_margin(self):
        with disk(100 * GB, 1 * GB):
            self.assertIsNone(disk_room.short("/data", 100 * MB, least=64 * MB, reserve=False))
            self.assertEqual(disk_room.short("/data", 1 * GB, least=64 * MB, reserve=False).kept, 64 * MB)

    def test_sizes_are_said_in_megabytes_then_gigabytes(self):
        self.assertEqual([disk_room.megabytes(value) for value in (0, 1, 5 * MB, GB - 1, GB, 5 * GB + GB // 2)], ["1 MB", "1 MB", "5 MB", "1023 MB", "1.0 GB", "5.5 GB"])


if __name__ == "__main__":
    unittest.main()
