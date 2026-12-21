"""A limit on what one camera's motion pre-buffer may hold on disk (#723).

The buffer is a short HLS stream FFmpeg writes for each motion-recorded camera (``recording._motion_buffer_args``). FFmpeg keeps the
newest N segments and removes the rest, which bounds the buffer only while every segment is the two seconds it is asked to be. On the
reporting site one camera's stream stopped dividing: each "two-second" segment was written for a hundred minutes and reached 1.8 GB,
the newest 51 of them were kept as asked, and 16 GB of buffer filled the disk the database is on. Recording stopped for twenty hours.

``Guard.check`` is called every few seconds beside the buffer's FFmpeg and does three things:

* **A segment that does not end.** The newest segment still being written ``OPEN_SECONDS`` after it was first seen, or larger than
  ``SEGMENT_BYTES``, is a stream that has stopped dividing. The answer names it; the caller ends that FFmpeg, which is started again
  on an empty folder as after any interruption.
* **A cap in bytes.** The oldest segments are removed while the camera's buffer is over its cap (``NVR_MOTION_BUFFER_CAMERA_MB``, 256
  by default). The newest few are never removed: they are the seconds before an event.
* **A disk that is nearly full.** While the disk under the buffer has less free than ``tight_below`` (2 GB, or 2% of a larger disk)
  the cap is ``TIGHT_BYTES``: the buffer gives way before the disk is full, whatever filled it. It is a measure of free room and not
  of how full the disk is, because the buffer is on the recordings disk by default and that disk is kept nearly full on purpose.

Segments that FFmpeg should have removed long ago (it was killed, or could not) go by age.

Nothing here opens a database or raises: a buffer that cannot be listed is left alone and looked at again.
"""
from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import env_numbers

OPEN_SECONDS = 60.0  # A segment is asked to be 2 s and ends at a keyframe: cameras' keyframes are seconds apart, never a minute
SEGMENT_BYTES = 128 << 20  # 2 s of the heaviest camera stream is a few megabytes
TIGHT_FREE_BYTES = 2 << 30
TIGHT_FREE_SHARE = 0.02
TIGHT_BYTES = 32 << 20
KEPT_NEWEST = 5  # Never removed for the cap: about ten seconds
STALE_SLACK_SECONDS = 300.0  # A segment this much older than the buffer is long is a leftover
WRITING_SECONDS = 10.0  # Written to this recently: still open


def camera_cap_bytes() -> int:
    """The most one camera's buffer may hold (NVR_MOTION_BUFFER_CAMERA_MB, 256 by default, 16 to 16384)."""
    return env_numbers.whole_number("NVR_MOTION_BUFFER_CAMERA_MB", 256, 16, 16384) << 20


@dataclass
class Verdict:
    """What one look at a camera's buffer found and did."""
    runaway: str | None = None  # Why its FFmpeg must be restarted, in words for the camera's status
    removed: int = 0
    removed_bytes: int = 0
    held_bytes: int = 0
    tight: bool = False


@dataclass
class Guard:
    folder: Path
    keep_seconds: float  # How long the buffer is meant to be: the playlist's length
    cap_bytes: int = field(default_factory=camera_cap_bytes)
    _newest: str | None = None
    _newest_since: float = 0.0

    def check(self, now: float | None = None, clock: float | None = None) -> Verdict:
        """``now``: the monotonic time; ``clock``: the wall-clock time files' dates are compared with."""
        now = time.monotonic() if now is None else now
        clock = time.time() if clock is None else clock
        verdict = Verdict()
        segments = self._segments()
        if not segments:
            self._newest = None
            return verdict
        name, size, modified = segments[-1]
        if name != self._newest:
            self._newest, self._newest_since = name, now
        open_for = now - self._newest_since
        if size > SEGMENT_BYTES:
            verdict.runaway = f"one piece of its stream grew to {size >> 20} MB where a few are expected"
        elif open_for > OPEN_SECONDS and clock - modified < WRITING_SECONDS:
            verdict.runaway = f"one piece of its stream was still being written after {open_for:.0f} s where 2 are expected"
        verdict.tight = _tight(self.folder)
        cap = min(self.cap_bytes, TIGHT_BYTES) if verdict.tight else self.cap_bytes
        held = sum(size for _name, size, _modified in segments)
        oldest_kept = clock - self.keep_seconds - STALE_SLACK_SECONDS
        for old_name, old_size, old_modified in segments[:-KEPT_NEWEST]:
            if held <= cap and old_modified >= oldest_kept:
                continue
            try:
                (self.folder / old_name).unlink()
            except FileNotFoundError:
                pass  # FFmpeg removed it first
            except OSError:
                continue
            held -= old_size
            verdict.removed += 1
            verdict.removed_bytes += old_size
        verdict.held_bytes = held
        return verdict

    def _segments(self) -> list[tuple[str, int, float]]:
        """The buffer's segments, oldest first: FFmpeg numbers them in order, six digits or more."""
        found = []
        try:
            with os.scandir(self.folder) as entries:
                for entry in entries:
                    if not entry.name.startswith("segment-") or not entry.name.endswith(".ts"):
                        continue
                    try:
                        status = entry.stat()
                    except OSError:
                        continue  # Removed between the listing and the look at it
                    found.append((entry.name, status.st_size, status.st_mtime))
        except OSError:
            return []
        return sorted(found, key=lambda item: (len(item[0]), item[0]))


def tight_below(total_bytes: int) -> int:
    """The free room under which a disk of this size is nearly full: 2 GB, or 2% of it when that is more."""
    return max(TIGHT_FREE_BYTES, int(total_bytes * TIGHT_FREE_SHARE))


def _tight(folder: Path) -> bool:
    try:
        usage = shutil.disk_usage(folder)
    except OSError:
        return False
    return usage.free < tight_below(usage.total)


def clear_leftovers(root: Path) -> int:
    """Remove the camera buffers a recorder that was killed left under ``root``, and return how many. Called before any camera starts.
    In ``/tmp`` a new container began without them; on the recordings disk they would stay. Only a folder that holds a buffer (its
    playlist or a segment) is removed: the setting can name any folder, and nothing else in it is touched."""
    removed = 0
    try:
        children = [child for child in root.iterdir() if child.is_dir() and not child.is_symlink()]
    except OSError:
        return 0
    for child in children:
        try:
            holds_buffer = (child / "live.m3u8").exists() or any(child.glob("segment-*.ts"))
        except OSError:
            continue
        if holds_buffer:
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
    return removed
