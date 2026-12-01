"""A camera's footage in a time range: which parts of which recorded files are played, in what order, with which privacy masks (#653).

An export, a redaction review and its preview all need the same answer, and an export is evidence: the review's boxes are keyed to this
timeline, so the two must agree to the microsecond (#645 was the review working it out for itself, differently). This is the one place it
is worked out:

- ``camera_footage`` reads a camera's recordings that touch the range and returns them placed as they follow each other
  (``contiguous_segments``), the privacy zones to draw, and the *spans* to play (``unique_output_spans``): for each file, where it is
  read from and to, and where that lands on the output.
- ``concat_text`` writes spans as an FFmpeg concat list.

Times here are recording times, in the form the recorder writes them (see ``app.clock``). ``parse_time`` reads one.

It was part of ``app/exports.py``; the fixed expected values are tests/test_footage_range.py and tests/test_export_seams.py."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from . import privacy
from .storage import recording_file_path

SEAM_TOLERANCE = timedelta(seconds=2)


def contiguous_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Segments as they follow each other in time.

    The recorder cuts one run of the camera into back-to-back files, but names each file after the whole second it was opened, while a file's length comes from
    its own timestamps. Neighbouring files then disagree by up to a second: read literally, the next file starts "before" the last ended, and the export skips that much
    real footage. A file of the same run, named by the whole second, that starts up to a couple of seconds before the last one ended is placed end to end instead. A gap is left as it is (it is reported
    as a gap, and the last frame is held), and so is a file from another run (the recorder reconnected): its times are its own.
    """
    placed: list[dict[str, Any]] = []
    for segment in sorted(segments, key=lambda item: (parse_time(item["starts_at"]), int(item["id"]))):
        item = dict(segment)
        previous = placed[-1] if placed else None
        if previous is not None and PurePosixPath(previous["relative_path"]).parent == PurePosixPath(item["relative_path"]).parent:
            starts, ends, previous_end = parse_time(item["starts_at"]), parse_time(item["ends_at"]), parse_time(previous["ends_at"])
            if starts.microsecond == 0 and timedelta(0) < previous_end - starts <= SEAM_TOLERANCE:  # The recorder's names are whole seconds; any other start is a time someone chose
                item["starts_at"], item["ends_at"] = previous_end.isoformat(), (previous_end + (ends - starts)).isoformat()
        placed.append(item)
    return placed


def camera_footage(db: sqlite3.Connection, camera_id: str, start: datetime, end: datetime) -> tuple[list[dict[str, Any]], list[dict[str, float]], list[dict[str, Any]]]:
    """One camera's footage in a range: its recorded files placed as they follow each other, the privacy zones to draw, and the spans to play.

    The one place this is worked out. An export and a redaction review of the same range must agree on it to the microsecond, because the
    review's boxes are keyed to this timeline; when the review worked its own out without placing files end to end, the two disagreed at
    every join between files and the export was refused as if the footage had changed (#645)."""
    segments = contiguous_segments([dict(item) for item in db.execute(
        "SELECT id,relative_path,starts_at,ends_at,size_bytes,tier_id FROM recording_segments "
        "WHERE camera_id=? AND starts_at<? AND ends_at>? AND unavailable_at IS NULL ORDER BY starts_at",
        (camera_id, end.isoformat(), start.isoformat()),
    ).fetchall()])
    # Privacy masks: burn in the mask over the whole camera if any of its footage needs it.
    zones: list[dict[str, float]] = []
    for segment in segments:
        zones = zones or privacy.server_zones(db, camera_id, parse_time(segment["starts_at"]))
    return segments, zones, unique_output_spans(start, end, segments)


def unique_output_spans(start: datetime, end: datetime, segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Trim, order, and de-duplicate indexed source intervals for one camera."""
    cursor = start
    output_cursor = 0.0
    spans: list[dict[str, Any]] = []
    for segment in sorted(segments, key=lambda item: (parse_time(item["starts_at"]), int(item["id"]))):
        source_start = max(start, cursor, parse_time(segment["starts_at"]))
        source_end = min(end, parse_time(segment["ends_at"]))
        if source_end <= source_start:
            continue
        duration = (source_end - source_start).total_seconds()
        spans.append({
            "segment": segment,
            "source_start": source_start,
            "source_end": source_end,
            "output_start": output_cursor,
            "output_end": output_cursor + duration,
            "gap_before": source_start > cursor,
        })
        cursor = source_end
        output_cursor += duration
    return spans


def parse_time(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        return result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def ffconcat_quote(path: Path) -> str:
    # ffconcat uses a small quoting language, not shell quoting. Newlines are
    # excluded because segment paths are validated relative paths in storage.
    rendered = path.as_posix()
    if "\n" in rendered or "\r" in rendered:
        raise ValueError("Recording path contains an invalid line break")
    return "file '" + rendered.replace("'", "'\\''") + "'\n"


def concat_text(spans: list[dict[str, Any]]) -> str:
    """Spans as an FFmpeg concat list: each file once for each span, with where in the file to read from (``inpoint``) and to (``outpoint``)."""
    lines = ["ffconcat version 1.0\n"]
    for span in spans:
        segment = span["segment"]
        placed = parse_time(segment["starts_at"])
        lines.append(ffconcat_quote(recording_file_path(segment["relative_path"])))
        lines.append(f"inpoint {(span['source_start'] - placed).total_seconds():.6f}\n")
        lines.append(f"outpoint {(span['source_end'] - placed).total_seconds():.6f}\n")
    return "".join(lines)
