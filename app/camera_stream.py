"""Opening a camera's video stream with FFmpeg: the one place the safety steps are written (#650).

Every part of the NVR that reads a camera does the same things first, and each wrote them out for itself:

1. **Decrypt** the stored address, and check it is an RTSP address in the form the NVR accepts (``safe_stream_url``).
2. **Apply the camera address rule** (#474): FFmpeg is given the address the rule checked, never a name it could look up again and so
   reach somewhere else (``camera_destination.pin_url``). A camera may be at a public address only when its row says so.
3. **Keep the login off the command line** (#272): the address, which holds the camera's user name and password, goes to FFmpeg on
   standard input as a one-line concat list (``manifest_bytes``); the command line says only ``-i pipe:0``.
4. **Allow FFmpeg camera protocols only** (``PROTOCOLS``): it cannot be made to read a local file or fetch a web address.
5. **Give the child the trimmed environment** (``child_environment``), and end it when the reader is done.

The readers: the tamper check, camera inspection, keyframes, detection, live view (the hub and the audio and MJPEG routes) and backfill.
Backfill writes its own concat list (it reads part of a replay) and uses the one wider protocol list, ``REPLAY_PROTOCOLS``.

``source_for`` does 1 and 2 for a stored camera. ``input_args`` and ``manifest_bytes`` are 3 and 4. ``read_once`` and ``start`` run
FFmpeg with all five, for a reader that wants one answer and for one that goes on reading. Callers keep what is theirs: what they ask
FFmpeg to produce, and how they word a failure.

Continuous and motion recording (``app/recording.py``) still open their streams themselves, with these same pieces: they are the code that
must never stop, and whether they move here is the owner's to decide once the other readers have (1 December 2026).

Tests read generated files in place of cameras, so a caller may widen the protocols (``protocols=``); nothing outside the tests does."""
from __future__ import annotations

import asyncio
import shutil
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from . import camera_destination
from .child_env import child_environment

PROTOCOLS = "concat,pipe,rtsp,rtsps,tcp,udp,rtp,tls,crypto"
# For a camera's own recording played back to fill a gap (app/backfill.py): the replay address a camera gives can be a web address, so
# those are allowed there, and nowhere else. The one wider list, kept beside the usual one so there is one place to read both.
REPLAY_PROTOCOLS = "concat,pipe,file,http,https,rtsp,rtsps,tcp,udp,rtp,tls,crypto"


def safe_stream_url(raw: str) -> str:
    """Validate the only supported ingest protocols and remove userinfo/query from display."""
    parsed = urlsplit(raw.strip())
    if parsed.scheme not in {"rtsp", "rtsps"} or not parsed.hostname:
        raise ValueError("Only RTSP and RTSPS camera streams are supported")
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        raise ValueError("Invalid camera stream port")
    if any(ch.isspace() or ch in "'\\\x00" for ch in raw):
        raise ValueError("Camera URL must be URL-encoded and contain no whitespace or quotes")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))


def manifest_bytes(source: str) -> bytes:
    # Feed the source URL to FFmpeg over stdin so camera credentials never appear in argv.
    # RTSP options belong to the nested file opened by the concat demuxer.
    return f"ffconcat version 1.0\nfile {source}\noption rtsp_transport tcp\noption rw_timeout 15000000\n".encode("utf-8")


def input_args(protocols: str | None = None) -> list[str]:
    """The part of an FFmpeg command that reads a camera: the concat list on standard input, camera protocols only."""
    return ["-f", "concat", "-safe", "0", "-protocol_whitelist", protocols or PROTOCOLS, "-i", "pipe:0"]


def source_for(row: Any, *, prefer_substream: bool = False) -> str:
    """The address to give FFmpeg for a stored camera: decrypted, checked, and with its host replaced by the address the camera address
    rule allowed. ``row`` needs ``stream_url_ciphertext`` and ``public_address`` (and ``live_substream_url_ciphertext`` to prefer the
    low-resolution stream, which is used when the camera has one).

    Raises ``ValueError`` (not an address the NVR accepts, or one the rule refuses: ``camera_destination.RefusedDestination`` is one),
    ``OSError`` (the name could not be looked up) or ``RuntimeError`` (the stored address could not be decrypted). No message holds the address."""
    from .credentials import decrypt

    stored = (row["live_substream_url_ciphertext"] if prefer_substream else None) or row["stream_url_ciphertext"]
    return camera_destination.pin_url(safe_stream_url(decrypt(stored)), allow_public=camera_destination.camera_allows_public(row))


def ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


async def start(before: list[str], after: list[str], source: str, *, protocols: str | None = None) -> "asyncio.subprocess.Process | None":
    """Start FFmpeg reading ``source`` and leave it running: ``ffmpeg <before> <the camera input> <after>``, its output on a pipe, its
    errors discarded. None when FFmpeg is not installed. The caller reads ``process.stdout`` and ends the process."""
    executable = ffmpeg()
    if not executable:
        return None
    process = await asyncio.create_subprocess_exec(executable, *before, *input_args(protocols), *after, stdin=asyncio.subprocess.PIPE,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=child_environment())
    assert process.stdin is not None
    try:
        process.stdin.write(manifest_bytes(source))
        await process.stdin.drain()
        process.stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        pass  # FFmpeg ended at once; the reader sees the end of its output
    return process


async def read_once(before: list[str], after: list[str], source: str, *, timeout: float, protocols: str | None = None) -> tuple[int, bytes] | None:
    """Run FFmpeg on ``source`` to its end and return (its exit code, what it wrote). None when it did not finish within ``timeout``
    seconds or could not be run; it is ended either way. Raises ``FileNotFoundError`` when FFmpeg is not installed."""
    executable = ffmpeg()
    if not executable:
        raise FileNotFoundError("FFmpeg is not installed")
    process = await asyncio.create_subprocess_exec(executable, *before, *input_args(protocols), *after, stdin=asyncio.subprocess.PIPE,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=child_environment())
    try:
        output, _ = await asyncio.wait_for(process.communicate(manifest_bytes(source)), timeout=timeout)
    except (asyncio.TimeoutError, OSError):
        return None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return int(process.returncode or 0), output
