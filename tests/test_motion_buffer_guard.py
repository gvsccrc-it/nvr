"""A camera's motion pre-buffer stays under a limit in bytes, and a stream that stops dividing into segments has its FFmpeg restarted (#723).

On the reporting site one camera's "two-second" segments were each written for a hundred minutes and reached 1.8 GB; FFmpeg kept the
newest 51 as asked, and 16 GB of buffer filled the disk the database is on."""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import data_disk, motion_buffer, recording
from app.workers import supervisor

MB = 1 << 20


class GuardCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.folder = Path(self.temporary.name)
        self.clock = 1_800_000_000.0
        self.full = patch.object(motion_buffer, "_tight", lambda folder: False)
        self.full.start()

    def tearDown(self):
        self.full.stop()
        self.temporary.cleanup()

    def segment(self, number: int, size: int, age: float = 0.0) -> Path:
        path = self.folder / f"segment-{number:06d}.ts"
        with path.open("wb") as handle:
            handle.truncate(size)  # Sparse: the size counts, no disk is used
        os.utime(path, (self.clock - age, self.clock - age))
        return path

    def names(self) -> list[str]:
        return sorted(path.name for path in self.folder.glob("segment-*.ts"))

    def guard(self, cap: int = 64 * MB, keep: float = 100.0) -> motion_buffer.Guard:
        return motion_buffer.Guard(self.folder, keep_seconds=keep, cap_bytes=cap)


class CapTests(GuardCase):
    def test_a_buffer_under_its_cap_is_left_alone(self):
        for number in range(51):
            self.segment(number, MB, age=(51 - number) * 2)
        verdict = self.guard().check(now=0, clock=self.clock)
        self.assertEqual((verdict.removed, verdict.runaway, verdict.held_bytes), (0, None, 51 * MB))
        self.assertEqual(len(self.names()), 51)

    def test_the_oldest_go_until_it_is_under_its_cap(self):
        for number in range(20):
            self.segment(number, 10 * MB, age=(20 - number) * 2)
        verdict = self.guard(cap=64 * MB).check(now=0, clock=self.clock)
        self.assertEqual(verdict.removed, 14)
        self.assertEqual(verdict.removed_bytes, 140 * MB)
        self.assertLessEqual(verdict.held_bytes, 64 * MB)
        self.assertEqual(self.names(), [f"segment-{number:06d}.ts" for number in range(14, 20)])

    def test_the_newest_few_are_never_removed_for_the_cap(self):
        for number in range(8):
            self.segment(number, 40 * MB, age=(8 - number) * 2)
        self.guard(cap=16 * MB).check(now=0, clock=self.clock)
        self.assertEqual(self.names(), [f"segment-{number:06d}.ts" for number in range(8 - motion_buffer.KEPT_NEWEST, 8)])

    def test_segments_are_taken_in_the_order_ffmpeg_numbers_them_past_six_digits(self):
        for number in (999_998, 999_999, 1_000_000, 1_000_001, 1_000_002, 1_000_003, 1_000_004):
            self.segment(number, 30 * MB)
        self.guard(cap=16 * MB).check(now=0, clock=self.clock)
        self.assertNotIn("segment-999998.ts", self.names())
        self.assertIn("segment-1000004.ts", self.names())

    def test_a_leftover_far_older_than_the_buffer_is_long_goes_by_age(self):
        self.segment(1, MB, age=100 + motion_buffer.STALE_SLACK_SECONDS + 60)
        for number in range(2, 12):
            self.segment(number, MB, age=(12 - number) * 2)
        verdict = self.guard(keep=100).check(now=0, clock=self.clock)
        self.assertEqual(verdict.removed, 1)
        self.assertNotIn("segment-000001.ts", self.names())

    def test_a_nearly_full_disk_shrinks_the_buffer_whatever_its_cap(self):
        for number in range(20):
            self.segment(number, 10 * MB, age=(20 - number) * 2)
        with patch.object(motion_buffer, "_tight", lambda folder: True):
            verdict = self.guard(cap=1024 * MB).check(now=0, clock=self.clock)
        self.assertTrue(verdict.tight)
        self.assertLessEqual(verdict.held_bytes, max(motion_buffer.TIGHT_BYTES, motion_buffer.KEPT_NEWEST * 10 * MB))
        self.assertEqual(len(self.names()), motion_buffer.KEPT_NEWEST)

    def test_other_files_and_a_missing_folder_are_left_alone(self):
        (self.folder / "live.m3u8").write_text("#EXTM3U\n")
        (self.folder / "capture-1").mkdir()
        self.assertEqual(self.guard(cap=0).check(now=0, clock=self.clock).removed, 0)
        self.assertTrue((self.folder / "live.m3u8").exists())
        gone = motion_buffer.Guard(self.folder / "not-there", keep_seconds=100, cap_bytes=MB)
        self.assertEqual(gone.check(now=0, clock=self.clock), motion_buffer.Verdict())

    def test_the_cap_comes_from_the_environment_within_limits(self):
        with patch.dict(os.environ, {"NVR_MOTION_BUFFER_CAMERA_MB": "64"}):
            self.assertEqual(motion_buffer.camera_cap_bytes(), 64 * MB)
        with patch.dict(os.environ, {"NVR_MOTION_BUFFER_CAMERA_MB": "1"}):
            self.assertEqual(motion_buffer.camera_cap_bytes(), 16 * MB)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NVR_MOTION_BUFFER_CAMERA_MB", None)
            self.assertEqual(motion_buffer.camera_cap_bytes(), 256 * MB)


class TightTests(unittest.TestCase):
    def test_nearly_full_is_little_free_room_not_a_share_used(self):
        """The buffer is on the recordings disk, which is kept about 95% full on purpose: that is not "nearly full"."""
        gigabyte = 1 << 30
        self.assertEqual(motion_buffer.tight_below(60 * gigabyte), 2 * gigabyte)  # A small system disk: under 2 GB free
        self.assertEqual(motion_buffer.tight_below(4000 * gigabyte), 80 * gigabyte)  # A 4 TB recordings disk: under 2%

        def usage(total: int, free: int):
            return type("Usage", (), {"total": total, "free": free, "used": total - free})()

        with patch.object(motion_buffer.shutil, "disk_usage", lambda folder: usage(4000 * gigabyte, 200 * gigabyte)):
            self.assertFalse(motion_buffer._tight(Path("/anywhere")))  # 95% full with its 5% headroom free
        with patch.object(motion_buffer.shutil, "disk_usage", lambda folder: usage(4000 * gigabyte, 40 * gigabyte)):
            self.assertTrue(motion_buffer._tight(Path("/anywhere")))
        with patch.object(motion_buffer.shutil, "disk_usage", lambda folder: usage(60 * gigabyte, 6 * gigabyte)):
            self.assertFalse(motion_buffer._tight(Path("/anywhere")))
        with patch.object(motion_buffer.shutil, "disk_usage", lambda folder: usage(60 * gigabyte, gigabyte)):
            self.assertTrue(motion_buffer._tight(Path("/anywhere")))

    def test_a_disk_that_cannot_be_measured_is_not_called_full(self):
        self.assertFalse(motion_buffer._tight(Path("/not/a/folder/anywhere")))


class LocationTests(unittest.TestCase):
    def test_the_buffer_is_on_the_recordings_disk_unless_the_setting_says_otherwise(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.dict(os.environ, {"NVR_RECORDINGS_PATH": folder}):
                os.environ.pop("NVR_MOTION_BUFFER_PATH", None)
                self.assertEqual(recording.motion_buffer_path(), Path(folder).resolve() / ".motion-buffer")
                with patch.dict(os.environ, {"NVR_MOTION_BUFFER_PATH": ""}):
                    self.assertEqual(recording.motion_buffer_path(), Path(folder).resolve() / ".motion-buffer")
                with patch.dict(os.environ, {"NVR_MOTION_BUFFER_PATH": folder + "/elsewhere"}):
                    self.assertEqual(recording.motion_buffer_path(), Path(folder).resolve() / "elsewhere")

    def test_buffers_a_killed_recorder_left_are_cleared_and_nothing_else_is(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for camera in ("camera-a", "camera-b"):
                (root / camera).mkdir()
            (root / "camera-a" / "live.m3u8").write_text("#EXTM3U\n")
            (root / "camera-a" / "segment-000001.ts").write_bytes(b"x")
            (root / "camera-b" / "segment-000009.ts").write_bytes(b"x")
            (root / "someone-elses").mkdir()
            (root / "someone-elses" / "keep.txt").write_text("keep")
            (root / "a-file.txt").write_text("keep")
            self.assertEqual(motion_buffer.clear_leftovers(root), 2)
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["a-file.txt", "someone-elses"])
            self.assertTrue((root / "someone-elses" / "keep.txt").exists())
            self.assertEqual(motion_buffer.clear_leftovers(root / "not-there"), 0)

    def test_the_data_disk_report_leaves_out_a_buffer_that_is_with_the_recordings(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "data").mkdir()
            (root / "recordings" / ".motion-buffer" / "camera-a").mkdir(parents=True)
            (root / "recordings" / ".motion-buffer" / "camera-a" / "segment-000001.ts").write_bytes(b"x" * 4096)
            (root / "custom" / "camera-a").mkdir(parents=True)
            (root / "custom" / "camera-a" / "segment-000001.ts").write_bytes(b"x" * 4096)
            settings = {"NVR_DB_PATH": str(root / "data" / "state.sqlite3"), "NVR_RECORDINGS_PATH": str(root / "recordings"), "NVR_BACKUP_PATH": str(root / "data" / "backups")}
            with patch.dict(os.environ, settings):
                os.environ.pop("NVR_MOTION_BUFFER_PATH", None)
                with_recordings = data_disk.breakdown(root / "data")
                with patch.dict(os.environ, {"NVR_MOTION_BUFFER_PATH": str(root / "custom")}):
                    custom = data_disk.breakdown(root / "data")
            counted = lambda report: next((item["bytes"] for item in report["categories"] if item["key"] == "temporary"), 0) + sum(item["bytes"] for item in report["elsewhere"] if item["key"] == "temporary")  # noqa: E731
            self.assertEqual(counted(with_recordings), 0)
            self.assertGreaterEqual(counted(custom), 4096)


class RunawayTests(GuardCase):
    def test_a_segment_still_being_written_after_a_minute_is_a_stream_that_stopped_dividing(self):
        guard = self.guard()
        self.segment(1, MB)
        self.assertIsNone(guard.check(now=0, clock=self.clock).runaway)
        self.clock += 30
        self.segment(1, 20 * MB)  # The same segment, written again just now
        self.assertIsNone(guard.check(now=30, clock=self.clock).runaway)
        self.clock += 40
        self.segment(1, 50 * MB)
        self.assertIn("still being written after 70 s", guard.check(now=70, clock=self.clock).runaway)

    def test_segments_that_follow_one_another_are_never_one(self):
        guard = self.guard()
        for step in range(60):
            self.clock += 2
            self.segment(step, MB)
            self.assertIsNone(guard.check(now=step * 2, clock=self.clock).runaway)

    def test_a_segment_nothing_is_writing_to_is_not_one(self):
        """FFmpeg has stalled: the watch's own freshness check deals with that. Nothing is growing."""
        guard = self.guard()
        self.segment(1, MB)
        guard.check(now=0, clock=self.clock)
        self.assertIsNone(guard.check(now=500, clock=self.clock + 500).runaway)

    def test_a_segment_far_too_large_is_one_at_once(self):
        self.segment(1, motion_buffer.SEGMENT_BYTES + MB)
        self.assertIn("grew to 129 MB", self.guard(cap=4096 * MB).check(now=0, clock=self.clock).runaway)

    def test_a_buffer_fed_one_segment_that_never_closes_stays_under_its_cap(self):
        """The ticket's case, a second at a time: every segment FFmpeg "finishes" was written for far too long, and the newest keeps growing."""
        guard = self.guard(cap=256 * MB)
        restarts, largest = 0, 0
        size, number = 0, 0
        for second in range(0, 600, 5):
            self.clock += 5
            size += 2 * MB  # 3 Mbit/s, never cut
            self.segment(number, size)
            verdict = guard.check(now=second, clock=self.clock)
            largest = max(largest, sum(path.stat().st_size for path in self.folder.glob("segment-*.ts")))
            if verdict.runaway:
                restarts += 1
                for path in self.folder.glob("segment-*.ts"):
                    path.unlink()  # As the recorder does when it ends the buffer's FFmpeg
                size, number = 0, number + 1
        self.assertGreaterEqual(restarts, 5)
        self.assertLessEqual(largest, 256 * MB)


class WatchTests(unittest.TestCase):
    def test_the_recorder_ends_a_runaway_buffers_ffmpeg_and_says_why(self):
        class Process:
            returncode = None
            killed = 0

            def kill(self):
                self.killed += 1
                self.returncode = -9

        class Assembler:
            async def poll(self):
                return None

        class Runaway:
            def check(self):
                return motion_buffer.Verdict(runaway="one piece of its stream grew to 1829 MB where a few are expected")

        manager = recording.RecordingManager()
        process, statuses = Process(), []
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(recording, "MOTION_GUARD_SECONDS", 0.0), \
             patch.object(manager, "_set_status", lambda camera_id, value, error=None, fault=None, **_: statuses.append((value, error, fault))), \
             self.assertLogs("nvr.recording", level="ERROR") as logs:
            asyncio.run(asyncio.wait_for(manager._watch_motion_buffer("camera-a", process, Path(folder), Assembler(), "rtsp://camera.example.test/main", Runaway()), 5))
        self.assertEqual(process.killed, 1)
        self.assertEqual(statuses, [("reconnecting", "The motion buffer was restarted: one piece of its stream grew to 1829 MB where a few are expected", "stream_error")])
        self.assertIn("the motion buffer was restarted", logs.output[0])


class FreshWriteTests(unittest.TestCase):
    def test_a_motion_cameras_video_is_said_to_be_arriving_at_most_every_five_seconds(self):
        """#721: the watch passes once a second, and wrote the cameras table on every pass for every motion-recorded camera."""
        class Process:
            returncode = None

        manager = recording.RecordingManager()
        passes = {"count": 0}

        class Assembler:
            async def poll(self):
                passes["count"] += 1
                if passes["count"] > 4:
                    manager.stopping = True

        asked: list[float] = []

        async def no_sleep(_seconds: float) -> None:
            return None

        with tempfile.TemporaryDirectory() as folder, \
             patch.object(recording, "newest_is_fresh", lambda *_args, **_kwargs: True), \
             patch.object(recording.asyncio, "sleep", no_sleep), \
             patch.object(manager, "_mark_video_fresh", lambda camera_id, at_most_every=0.0: asked.append(at_most_every)):
            asyncio.run(asyncio.wait_for(manager._watch_motion_buffer("camera-a", Process(), Path(folder), Assembler(), "rtsp://camera.example.test/main"), 5))
        self.assertTrue(asked)
        self.assertEqual(set(asked), {recording.CAMERA_WRITE_SECONDS})

    def test_the_write_itself_is_skipped_inside_that_time(self):
        manager = recording.RecordingManager()
        written: list[str] = []

        class Database:
            def __enter__(self):
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def execute(self, sql: str, _values: tuple) -> None:
                written.append(sql)

        with patch.object(recording, "connect", Database):
            for _ in range(5):
                manager._mark_video_fresh("camera-a", recording.CAMERA_WRITE_SECONDS)
        self.assertEqual(len(written), 1)


class SupervisorBackoffTests(unittest.TestCase):
    def test_the_wait_doubles_to_a_minute(self):
        self.assertEqual([supervisor.backoff_seconds(count) for count in (1, 2, 3, 6, 7, 8)], [1, 2, 4, 32, 60, 60])

    def test_thousands_of_exits_in_a_row_do_not_overflow(self):
        """2 ** 1100 does not fit a float: on a full disk every pass of the watch raised OverflowError and the worker was not started again."""
        for count in (1024, 1100, 5000, 10 ** 9):
            self.assertEqual(supervisor.backoff_seconds(count), supervisor.BACKOFF_MAX_SECONDS)
        self.assertEqual(supervisor.backoff_seconds(0), 1)


class WarningTests(unittest.TestCase):
    def test_the_disk_warning_names_the_buffer_when_it_holds_more_than_anything_in_the_data_folder(self):
        owned = {"categories": [{"key": "backups", "label": "Configuration backups", "bytes": 3_700 * MB, "entries": 7}],
                 "elsewhere": [{"key": "temporary", "path": "/var/buffer", "bytes": 16_000 * MB}]}
        text = data_disk.largest_use(owned)
        self.assertIn("The motion buffer in /var/buffer holds", text)
        self.assertNotIn("backups", text)

    def test_otherwise_it_names_the_largest_kind_as_before(self):
        owned = {"categories": [{"key": "backups", "label": "Configuration backups", "bytes": 3_700 * MB, "entries": 7}],
                 "elsewhere": [{"key": "temporary", "path": "/var/buffer", "bytes": 30 * MB}]}
        self.assertIn("configuration backups", data_disk.largest_use(owned))
        self.assertEqual(data_disk.largest_use({"categories": [], "elsewhere": []}), "")


if __name__ == "__main__":
    unittest.main()
