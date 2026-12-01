"""A camera's footage in a time range: which parts of which recorded files are played, in fixed expected values (#653).

Exports are evidence, so no offset may move. These were written on the code as it stood in ``app/exports.py`` and ``app/redaction.py``,
before the range logic was lifted into ``app/footage_range.py``, and read the same afterwards. The awkward cases: a range inside one
file, files that join (the next is named a second before the last ended), a gap, a real overlap, another run, and a range cut mid-file."""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import exports, redaction
from app.store import connect, initialize

T0 = datetime(2026, 11, 4, 10, 0, 0, tzinfo=timezone.utc)


def t(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


class FootageRangeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        previous = {key: os.environ.get(key) for key in ("NVR_DB_PATH", "NVR_RECORDINGS_PATH", "NVR_STORAGE_VOLUMES")}
        self.addCleanup(lambda: [os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value) for key, value in previous.items()])
        os.environ["NVR_DB_PATH"] = str(root / "state.sqlite3")
        os.environ["NVR_RECORDINGS_PATH"] = str(root / "recordings")
        os.environ.pop("NVR_STORAGE_VOLUMES", None)
        self.recordings = root / "recordings"
        self.recordings.mkdir()
        initialize()
        with connect() as db:
            db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext,recording_mode) VALUES('cam','Dock',X'01','disabled')")

    def file(self, run: str, name: str, starts: float, seconds: float) -> int:
        relative = f"cam/{run}/{name}.mp4"
        (self.recordings / relative).parent.mkdir(parents=True, exist_ok=True)
        (self.recordings / relative).write_bytes(b"x")
        with connect() as db:
            return int(db.execute("INSERT INTO recording_segments(camera_id,relative_path,starts_at,ends_at,size_bytes) VALUES('cam',?,?,?,1)",
                                  (relative, t(starts).isoformat(), t(starts + seconds).isoformat())).lastrowid)

    def spans(self, start: float, end: float) -> list[tuple]:
        """(file, where in the file it is read from and to, where on the output it lands from and to, whether a gap comes before it)."""
        with connect() as db:
            _, _, spans = exports.camera_footage(db, "cam", t(start), t(end))
        names = []
        for span in spans:
            placed = exports._parse_time(span["segment"]["starts_at"])
            names.append((Path(span["segment"]["relative_path"]).stem, round((span["source_start"] - placed).total_seconds(), 6), round((span["source_end"] - placed).total_seconds(), 6),
                          round(span["output_start"], 6), round(span["output_end"], 6), span["gap_before"]))
        return names

    def test_a_range_inside_one_file_reads_only_that_part(self):
        self.file("run", "a", 0, 60)
        self.assertEqual(self.spans(10, 25.5), [("a", 10.0, 25.5, 0.0, 15.5, False)])

    def test_files_that_join_are_played_end_to_end_with_nothing_skipped(self):
        # Each named the whole second it was opened, a little before the last one ended.
        self.file("run", "a", 0, 10.13)
        self.file("run", "b", 10, 10.13)
        self.file("run", "c", 20, 10.0)
        self.assertEqual(self.spans(0, 30), [("a", 0.0, 10.13, 0.0, 10.13, False), ("b", 0.0, 10.13, 10.13, 20.26, False), ("c", 0.0, 9.74, 20.26, 30.0, False)])
        self.assertEqual(self.spans(5, 22), [("a", 5.0, 10.13, 0.0, 5.13, False), ("b", 0.0, 10.13, 5.13, 15.26, False), ("c", 0.0, 1.74, 15.26, 17.0, False)])

    def test_a_gap_is_left_out_of_the_output_and_marked(self):
        self.file("run", "a", 0, 10)
        self.file("run", "b", 25, 10)
        self.assertEqual(self.spans(0, 40), [("a", 0.0, 10.0, 0.0, 10.0, False), ("b", 0.0, 10.0, 10.0, 20.0, True)])
        self.assertEqual(self.spans(12, 30), [("b", 0.0, 5.0, 0.0, 5.0, True)])  # The range starts in the gap

    def test_a_real_overlap_is_played_once(self):
        self.file("run", "a", 0, 20)
        self.file("run", "b", 15, 20)  # Five seconds of the same time, more than a join: its times are its own
        self.assertEqual(self.spans(0, 40), [("a", 0.0, 20.0, 0.0, 20.0, False), ("b", 5.0, 20.0, 20.0, 35.0, False)])
        self.file("run", "inside", 2, 3)  # Wholly inside what is already played: left out
        self.assertEqual([span[0] for span in self.spans(0, 40)], ["a", "b"])

    def test_a_file_of_another_run_keeps_its_own_times_even_at_a_join(self):
        self.file("run", "a", 0, 10.5)
        self.file("reconnected", "b", 10, 10)  # The recorder reconnected: not placed end to end
        self.assertEqual(self.spans(0, 20), [("a", 0.0, 10.5, 0.0, 10.5, False), ("b", 0.5, 10.0, 10.5, 20.0, False)])

    def test_footage_marked_unavailable_and_footage_outside_the_range_are_not_used(self):
        self.file("run", "before", -30, 10)
        gone = self.file("run", "gone", 0, 10)
        self.file("run", "kept", 10, 10)
        with connect() as db:
            db.execute("UPDATE recording_segments SET unavailable_at=? WHERE id=?", (T0.isoformat(), gone))
        self.assertEqual(self.spans(0, 20), [("kept", 0.0, 10.0, 0.0, 10.0, True)])

    def test_the_concat_list_names_each_file_with_where_to_read_it_from_and_to(self):
        self.file("run", "a", 0, 10.13)
        self.file("run", "b it's", 10, 10)
        with connect() as db:
            plan = redaction._sources(db, "cam", t(5), t(15))
        folder = (self.recordings / "cam" / "run").resolve().as_posix()
        self.assertEqual(redaction._concat_text(plan["spans"]),
                         f"ffconcat version 1.0\nfile '{folder}/a.mp4'\ninpoint 5.000000\noutpoint 10.130000\nfile '{folder}/b it'\\''s.mp4'\ninpoint 0.000000\noutpoint 4.870000\n")


if __name__ == "__main__":
    unittest.main()
