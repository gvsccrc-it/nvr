"""The places live viewing takes on this server, and who holds them (#686).

Live video costs the server streams, encodes and bandwidth, so every viewer holds a place and the places are bounded (#487, #488):
tiles for each person, API token and video wall; distinct camera streams with viewers; compatibility (MJPEG) tiles, each an encode of
its own; conversions (an H.265 stream re-encoded, or a privacy mask drawn in); and audio listeners. This module is the ledger: ask for a
place and get it or the reason there is none, and give it back on every way out. It also keeps, for each camera being watched, how many
are watching and when a frame last went out.

The limits are read from this module when a place is asked for, so a test changes them here. Nothing here knows about HTTP: the live
routes (``app/api/live_media.py``) validate, translate a refusal and stream.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

from .live_hub import LiveHub
from .viewing import MAX_LIVE_AUDIO_LISTENERS, MAX_LIVE_STREAMS, MAX_LIVE_TRANSCODES, MAX_LIVE_VIEWERS, MAX_LIVE_VIEWERS_WALL, MAX_MJPEG, MAX_MJPEG_EACH

_live_view_lock = threading.Lock()
_live_view_count = 0
_live_audio_count = 0
_live_camera_status: dict[str, dict[str, object]] = {}
# H.265 conversions in use: stream key -> viewers. A viewer joining a conversion that is running costs nothing more; a new one needs a free place.
_transcodes: dict[tuple[str, ...], int] = {}


def live_counts() -> tuple[int, int]:
    """Live video streams and audio listeners being served right now."""
    with _live_view_lock:
        return _live_view_count, _live_audio_count


def transcode_counts(hub: LiveHub | None = None) -> tuple[int, int]:
    """Re-encodes (H.265 conversions and masked streams, #488) with viewers, and the viewers they serve. Given the hub, the first number is every conversion
    running, including one that is closing because its last viewer has just left."""
    with _live_view_lock:
        watched, viewers = set(_transcodes), sum(_transcodes.values())
    return len(watched | {stream.key for stream in hub.conversions()} if hub is not None else watched), viewers


def converts(variant: Any) -> bool:
    """Whether a live stream is re-encoded here: an H.265 conversion, or the NVR's privacy mask drawn in."""
    return bool(variant.transcode or variant.video_filter)


def _count_transcode(key: tuple[str, ...], limit: int) -> bool:
    with _live_view_lock:
        if key not in _transcodes and len(_transcodes) >= limit:
            return False
        _transcodes[key] = _transcodes.get(key, 0) + 1
        return True


async def acquire_transcode(key: tuple[str, ...], hub: LiveHub) -> bool:
    """A place for a viewer of the conversion with this stream key. Joining one that is running costs nothing more; a new one needs a free
    place among ``MAX_LIVE_TRANSCODES``, counting conversions that are still running after their last viewer left. Those are closed to
    make room, so the number running never passes the limit (#344)."""
    while True:
        running = hub.conversions()
        if any(stream.key == key for stream in running) or len(running) < MAX_LIVE_TRANSCODES:
            # The place is taken in the same step as the look, with nothing awaited between: two viewers cannot both take the last one.
            return _count_transcode(key, MAX_LIVE_TRANSCODES)
        unwatched = [stream for stream in running if not stream.viewers]
        if not unwatched:
            return False
        await hub.evict(unwatched[0])


def release_transcode(key: tuple[str, ...]) -> None:
    with _live_view_lock:
        if key in _transcodes:
            _transcodes[key] -= 1
            if _transcodes[key] <= 0:
                del _transcodes[key]


# Live-view places held, by identity and by stream (#487). A place is (identity, stream key or None for MJPEG).
_places_by_identity: dict[tuple[str, str], int] = {}
_viewers_by_stream: dict[tuple[str, ...], int] = {}
_mjpeg_by_identity: dict[tuple[str, str], int] = {}
_mjpeg_count = 0


def identity_of(user: Any) -> tuple[str, str]:
    """Whose share of live view a viewer uses: a video wall, an API token and a person signed in are each their own (#487)."""
    if getattr(user, "wall", False):
        return ("wall", str(user.token_id))
    if getattr(user, "token_id", None):
        return ("token", str(user.token_id))
    return ("person", str(user["id"]))


def _share_of(identity: tuple[str, str]) -> int:
    return MAX_LIVE_VIEWERS_WALL if identity[0] == "wall" else MAX_LIVE_VIEWERS


def _refusal_of(identity: tuple[str, str], stream_key: tuple[str, ...], mjpeg: bool) -> str | None:
    """Why this identity may not have one more live tile now, or None. Called under the lock."""
    share = _share_of(identity)
    if _places_by_identity.get(identity, 0) >= share:
        who = {"wall": "this video wall has", "token": "this API token has"}.get(identity[0], "you have")
        return f"Live view limit reached: {who} {share} live tiles open already; close one and retry"
    if mjpeg:  # A compatibility (MJPEG) tile: an encode of its own
        if _mjpeg_by_identity.get(identity, 0) >= MAX_MJPEG_EACH:
            return f"Compatibility video limit reached: {MAX_MJPEG_EACH} compatibility-mode tiles are open for you already; close one and retry"
        if _mjpeg_count >= MAX_MJPEG:
            return f"Compatibility video limit reached: the server is encoding {MAX_MJPEG} compatibility-mode tiles, the most it allows; try again shortly"
    elif stream_key not in _viewers_by_stream and len(_viewers_by_stream) >= MAX_LIVE_STREAMS:
        # A stream someone is already watching costs nothing new; a new one needs room among the server's streams
        return f"Server live view limit reached: {MAX_LIVE_STREAMS} camera streams are open, the most this server allows; try again shortly"
    return None


def acquire_live_view(camera_id: str, identity: tuple[str, str] = ("person", "?"), stream_key: tuple[str, ...] | None = None, mjpeg: bool = False) -> bool:
    """Whether a live-view place was taken (``admit_live_view`` says why not)."""
    return admit_live_view(camera_id, identity, stream_key, mjpeg) is None


def admit_live_view(camera_id: str, identity: tuple[str, str] = ("person", "?"), stream_key: tuple[str, ...] | None = None, mjpeg: bool = False) -> str | None:
    """A live-view place, or why there is none (#487). ``stream_key`` is the shared stream a WebSocket viewer joins (the camera itself when
    not given); ``mjpeg`` a compatibility tile, which shares nothing."""
    global _live_view_count, _mjpeg_count
    key = stream_key or (camera_id,)
    with _live_view_lock:
        refusal = _refusal_of(identity, key, mjpeg)
        if refusal is not None:
            return refusal
        _live_view_count += 1
        _places_by_identity[identity] = _places_by_identity.get(identity, 0) + 1
        if mjpeg:
            _mjpeg_by_identity[identity] = _mjpeg_by_identity.get(identity, 0) + 1
            _mjpeg_count += 1
        else:
            _viewers_by_stream[key] = _viewers_by_stream.get(key, 0) + 1
        status_data = _live_camera_status.setdefault(camera_id, {"viewers": 0, "last_frame_at": None})
        status_data["viewers"] = int(status_data["viewers"]) + 1
        return None


def _take_one(table: dict, key: Any) -> None:
    left = table.get(key, 0) - 1
    if left > 0:
        table[key] = left
    else:
        table.pop(key, None)


def mark_camera_fresh(camera_id: str) -> None:
    """A frame of the camera's live stream just went out: what the live status reports as fresh. Streams held ready (``app/live_ready.py``) call this too, so a viewer
    who joins one finds its status current."""
    with _live_view_lock:
        status_data = _live_camera_status.get(camera_id)
        if status_data:
            status_data["last_frame_at"] = datetime.now(timezone.utc).isoformat()


def release_live_view(camera_id: str, identity: tuple[str, str] = ("person", "?"), stream_key: tuple[str, ...] | None = None, mjpeg: bool = False) -> None:
    global _live_view_count, _mjpeg_count
    with _live_view_lock:
        _live_view_count = max(0, _live_view_count - 1)
        _take_one(_places_by_identity, identity)
        if mjpeg:
            _mjpeg_count = max(0, _mjpeg_count - 1)
            _take_one(_mjpeg_by_identity, identity)
        else:
            _take_one(_viewers_by_stream, stream_key or (camera_id,))
        status_data = _live_camera_status.get(camera_id)
        if status_data:
            status_data["viewers"] = max(0, int(status_data["viewers"]) - 1)
            if not status_data["viewers"]:
                _live_camera_status.pop(camera_id, None)


def acquire_live_audio() -> bool:
    global _live_audio_count
    with _live_view_lock:
        if _live_audio_count >= MAX_LIVE_AUDIO_LISTENERS:
            return False
        _live_audio_count += 1
        return True


def release_live_audio() -> None:
    global _live_audio_count
    with _live_view_lock:
        _live_audio_count = max(0, _live_audio_count - 1)


def camera_status(camera_id: str) -> tuple[int, Any]:
    """How many are watching the camera's live video and when a frame last went out (None when none has, or nobody is watching)."""
    with _live_view_lock:
        active = _live_camera_status.get(camera_id)
        return (int(active["viewers"]), active["last_frame_at"]) if active else (0, None)


def held() -> dict[str, Any]:
    """Every place held right now, for a test or a person looking into a limit: nothing in it is a live object."""
    with _live_view_lock:
        return {"views": _live_view_count, "audio": _live_audio_count, "by_identity": dict(_places_by_identity), "streams": dict(_viewers_by_stream),
                "mjpeg": _mjpeg_count, "mjpeg_by_identity": dict(_mjpeg_by_identity), "conversions": dict(_transcodes)}


def forget_all() -> None:
    """Give every place back at once. For tests, which share one process; a server's places end with its process."""
    global _live_view_count, _live_audio_count, _mjpeg_count
    with _live_view_lock:
        _live_view_count = _live_audio_count = _mjpeg_count = 0
        for table in (_places_by_identity, _viewers_by_stream, _mjpeg_by_identity, _live_camera_status, _transcodes):
            table.clear()
