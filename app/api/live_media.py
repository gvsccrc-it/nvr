"""Authenticated live video and audio delivery with bounded viewer admission."""
from __future__ import annotations

from app.child_env import child_environment

import asyncio
import json
import shutil
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse

from app import live_places, live_variant
from app.live_hub import LiveHub, Viewer
from app.processes import end_process
from app.principal import Administrator, CurrentUser, current_user, requires_scope
from app.store import connect
from app import camera_destination, camera_stream, network, privacy, viewing_audit
from app.credentials import decrypt
from app.camera_stream import safe_stream_url

router = APIRouter()


@router.get("/api/system/live-startup")
def live_startup(request: Request, _: Administrator) -> dict[str, object]:
    """How long viewers waited for live video recently (since the server started): the summary, and the latest starts with camera names."""
    hub: LiveHub = request.app.state.live_hub
    recent = list(hub.starts)[-30:]
    with connect() as db:
        names = {row["id"]: row["name"] for row in db.execute("SELECT id,name FROM cameras")}
    return {"summary": hub.start_summary(), "recent": [{**entry, "camera": names.get(str(entry.get("camera_id")), "")} for entry in reversed(recent)]}


@router.get("/api/cameras/{camera_id}/live/status")
def live_view_status(camera_id: str, _: CurrentUser) -> dict[str, object]:
    with connect() as db:
        camera = db.execute("SELECT archived_at FROM cameras WHERE id=?", (camera_id,)).fetchone()
        if camera is None:
            raise HTTPException(status_code=404, detail="Camera not found")
        if camera["archived_at"]:
            raise HTTPException(status_code=410, detail="Camera is archived")
    count, last_frame_at = live_places.camera_status(camera_id)
    fresh = False
    if last_frame_at:
        try:
            fresh = (datetime.now(timezone.utc) - datetime.fromisoformat(str(last_frame_at))).total_seconds() <= 12
        except ValueError:
            fresh = False
    state = "live" if fresh else "stale" if count else "not_viewing"
    return {"camera_id": camera_id, "active_viewers": count, "last_frame_at": last_frame_at, "state": state}


@router.get("/api/cameras/{camera_id}/audio/live")
@requires_scope("media")
def live_camera_audio(
    camera_id: str,
    user: CurrentUser,
) -> StreamingResponse:
    with connect() as db:
        camera = db.execute("SELECT stream_url_ciphertext,audio_supported,audio_enabled,archived_at,public_address FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if camera is None:
        raise HTTPException(status_code=404, detail="Camera not found")
    if camera["archived_at"]:
        raise HTTPException(status_code=410, detail="Camera is archived")
    if not camera["audio_enabled"]:
        raise HTTPException(status_code=403, detail="Camera audio listening is disabled by an administrator")
    if not camera["audio_supported"]:
        raise HTTPException(status_code=409, detail="The camera stream does not currently provide a supported audio track")
    executable = shutil.which("ffmpeg")
    if not executable:
        raise HTTPException(status_code=503, detail="Live audio transcoding is unavailable")
    if not live_places.acquire_live_audio():
        raise HTTPException(status_code=503, detail="The live-audio listener is already in use; close it before listening to another camera")
    try:
        source = decrypt(camera["stream_url_ciphertext"])
        safe_stream_url(source)
    except (RuntimeError, ValueError) as exc:
        live_places.release_live_audio()
        raise HTTPException(status_code=503, detail="Camera stream configuration is unavailable") from exc

    # Re-checked every second, as video is: a listener who signs out, is disabled, loses the camera or whose token is revoked stops
    # hearing it, and so does everyone when the camera's audio is turned off (#489).
    guard = privacy.StreamGuard(user, camera_id, False, carries_audio=True)

    async def stream():
        process: asyncio.subprocess.Process | None = None
        upcoming: asyncio.Future | None = None
        watching = viewing_audit.LiveSession(user.id, camera_id, "audio")
        try:
            # FFmpeg is given the address the camera address rule checked, never a name to look up again (#474)
            target = await camera_destination.apin_url(source, allow_public=camera_destination.camera_allows_public(camera))
            process = await asyncio.create_subprocess_exec(
                executable, "-hide_banner", "-loglevel", "error", *camera_stream.input_args(),
                "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "44100", "-b:a", "96k",
                "-c:a", "libmp3lame", "-f", "mp3", "pipe:1",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=child_environment()
            )
            if process.stdin is None or process.stdout is None:
                return
            process.stdin.write(camera_stream.manifest_bytes(target))
            await process.stdin.drain()
            process.stdin.close()
            while True:
                if upcoming is None:
                    upcoming = asyncio.ensure_future(process.stdout.read(32 * 1024))
                done, _ = await asyncio.wait({upcoming}, timeout=privacy.ACCESS_RECHECK_SECONDS)
                if not await guard.check():
                    return
                if not done:
                    continue
                chunk = upcoming.result()
                upcoming = None
                if not chunk:
                    return
                await watching.delivered()
                yield chunk
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError, camera_destination.RefusedDestination):
            return
        finally:
            if upcoming is not None and not upcoming.done():
                upcoming.cancel()
                await asyncio.gather(upcoming, return_exceptions=True)
            await end_process(process, 3)
            live_places.release_live_audio()
            watching.close()

    return StreamingResponse(stream(), media_type="audio/mpeg", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def _allows_public(camera_id: str) -> bool:
    with connect() as db:
        row = db.execute("SELECT public_address FROM cameras WHERE id=?", (camera_id,)).fetchone()
    return row is not None and camera_destination.camera_allows_public(row)


async def _mjpeg_frames(camera_id: str, source: str, quality: str, zones: list | None = None):
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("Live video transcoding is unavailable")
    try:
        # FFmpeg is given the address the camera address rule checked, with the camera's own permission for a public address (#474)
        source = await camera_destination.apin_url(source, allow_public=await asyncio.to_thread(_allows_public, camera_id))
    except (OSError, camera_destination.RefusedDestination) as exc:
        raise RuntimeError(str(exc)) from None
    width, fps, jpeg_quality = (640, 6, 8) if quality == "low" else (1280, 12, 5)
    args = [
        executable, "-hide_banner", "-nostats", "-loglevel", "error", *camera_stream.input_args(),
        "-map", "0:v:0", "-an", "-vf", privacy.with_mask(f"fps={fps},scale={width}:-2:force_original_aspect_ratio=decrease", zones or []),
        "-q:v", str(jpeg_quality), "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
    ]
    process = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=child_environment()
    )
    if process.stdin is None or process.stdout is None:
        raise RuntimeError("Live video transcoder did not start")
    process.stdin.write(camera_stream.manifest_bytes(source))
    await process.stdin.drain()
    process.stdin.close()
    buffer = bytearray()
    try:
        while True:
            chunk = await asyncio.wait_for(process.stdout.read(16384), timeout=15)
            if not chunk:
                break
            buffer.extend(chunk)
            while True:
                start = buffer.find(b"\xff\xd8")
                if start < 0:
                    if len(buffer) > 1:
                        del buffer[:-1]
                    break
                end = buffer.find(b"\xff\xd9", start + 2)
                if end < 0:
                    if start:
                        del buffer[:start]
                    if len(buffer) > 4 * 1024 * 1024:
                        raise RuntimeError("Camera frame exceeded the live-view limit")
                    break
                frame = bytes(buffer[start:end + 2])
                del buffer[:end + 2]
                live_places.mark_camera_fresh(camera_id)
                yield b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n"
    finally:
        await end_process(process, 3)


@router.get("/api/cameras/{camera_id}/live")
@requires_scope("media")
def live_camera(
    camera_id: str,
    user: CurrentUser,
    quality: Literal["low", "high"] = Query(default="low"),
    unmasked: Annotated[bool, Query()] = False,
) -> StreamingResponse:
    with connect() as db:
        camera = db.execute("SELECT stream_url_ciphertext,live_substream_url_ciphertext,archived_at FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if camera is None:
        raise HTTPException(status_code=404, detail="Camera not found")
    if camera["archived_at"]:
        raise HTTPException(status_code=410, detail="Camera is archived")
    try:
        zones = privacy.zones_for(user, camera_id, unmasked=unmasked)
    except privacy.UnmaskedRefused as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    guard = privacy.StreamGuard(user, camera_id, unmasked, trust_version=privacy.trust_version(camera_id))
    if not shutil.which("ffmpeg"):
        raise HTTPException(status_code=503, detail="Live video transcoding is unavailable")
    identity = live_places.identity_of(user)
    refusal = live_places.admit_live_view(camera_id, identity, mjpeg=True)  # A compatibility tile: its own encode, limited per person and in all (#487)
    if refusal is not None:
        raise HTTPException(status_code=503, detail=refusal)
    source = decrypt(camera["live_substream_url_ciphertext"] or camera["stream_url_ciphertext"]) if quality == "low" else decrypt(camera["stream_url_ciphertext"])
    try:
        safe_stream_url(source)
    except ValueError as exc:
        live_places.release_live_view(camera_id, identity, mjpeg=True)
        raise HTTPException(status_code=503, detail="Camera stream configuration is invalid") from exc

    async def stream():
        watching = viewing_audit.LiveSession(user.id, camera_id, quality)
        frames = _mjpeg_frames(camera_id, source, quality, zones)
        upcoming: asyncio.Future | None = None
        try:
            while True:
                if upcoming is None:
                    upcoming = asyncio.ensure_future(frames.__anext__())
                # Wake every second even when the camera is quiet, so a viewer whose access ended is cut off at once (#298), as on the WebSocket.
                done, _ = await asyncio.wait({upcoming}, timeout=privacy.ACCESS_RECHECK_SECONDS)
                if not await guard.check():
                    return  # Masks or grants changed: the viewer reconnects under the new ones.
                if not done:
                    continue
                try:
                    frame = upcoming.result()
                except StopAsyncIteration:
                    return
                upcoming = None
                await watching.delivered()
                yield frame
        except (OSError, RuntimeError, asyncio.TimeoutError):
            return
        finally:
            if upcoming is not None and not upcoming.done():
                upcoming.cancel()  # Inside the frame reader, which ends FFmpeg as it unwinds
                await asyncio.gather(upcoming, return_exceptions=True)
            await frames.aclose()
            live_places.release_live_view(camera_id, identity, mjpeg=True)
            watching.close()

    return StreamingResponse(stream(), media_type="multipart/x-mixed-replace; boundary=frame", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


HEVC_NAMES = live_variant.HEVC_NAMES

# Close codes for the live WebSocket. 44xx mirror the HTTP status they stand for.
CLOSE_UNAUTHORIZED, CLOSE_FORBIDDEN, CLOSE_NOT_FOUND, CLOSE_ARCHIVED = 4401, 4403, 4404, 4410
CLOSE_UNSUPPORTED, CLOSE_BUSY, CLOSE_TOO_SLOW, CLOSE_STREAM_FAILED = 4415, 4429, 4408, 4502


def _same_origin(websocket: WebSocket) -> bool:
    """Refuse cross-site WebSocket handshakes; non-browser clients send no Origin. Behind a trusted proxy the host is the one the proxy reports."""
    origin = websocket.headers.get("origin")
    return True if origin is None else network.origin_allowed(websocket, origin)


def _client_message(message: dict[str, object]) -> dict[str, object]:
    try:
        parsed = json.loads(message.get("text") or "{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def _refuse(websocket: WebSocket, code: int, message: dict[str, object]) -> None:
    await websocket.send_json(message)
    await websocket.close(code=code)


async def _ended(websocket: WebSocket, reason: str | None) -> None:
    """An open stream whose credential or camera access ended (#298): the person is told which, and the socket closes."""
    if reason == "credential":
        await _refuse(websocket, CLOSE_UNAUTHORIZED, {"type": "unauthorized", "detail": "Your sign-in has ended"})
    else:
        await _refuse(websocket, CLOSE_FORBIDDEN, {"type": "forbidden", "detail": "Your access to this camera has ended"})


@dataclass(frozen=True)
class _Refusal:
    code: int
    message: dict[str, object]


def _admit(websocket: WebSocket, camera_id: str, unmasked: bool) -> "_Refusal | tuple[Any, Any, list | None, privacy.StreamGuard]":
    """Everything decided from the database when a viewer connects: who they are, the camera, its masks for them, and the guard that
    keeps checking. Blocking; the handler runs it in a thread."""
    try:
        principal = current_user(websocket)
    except HTTPException as exc:
        if exc.status_code == 404:  # A camera this person may not see, refused exactly as one that does not exist.
            return _Refusal(CLOSE_NOT_FOUND, {"type": "not_found", "detail": "Camera not found"})
        code = CLOSE_UNAUTHORIZED if exc.status_code == 401 else CLOSE_FORBIDDEN
        return _Refusal(code, {"type": "unauthorized" if code == CLOSE_UNAUTHORIZED else "forbidden", "detail": exc.detail})
    with connect() as db:
        camera = db.execute(
            "SELECT stream_url_ciphertext,live_substream_url_ciphertext,video_codec,audio_enabled,archived_at,public_address FROM cameras WHERE id=?",
            (camera_id,),
        ).fetchone()
    if camera is None:
        return _Refusal(CLOSE_NOT_FOUND, {"type": "not_found", "detail": "Camera not found"})
    if camera["archived_at"]:
        return _Refusal(CLOSE_ARCHIVED, {"type": "archived", "detail": "Camera is archived"})
    try:
        zones = privacy.zones_for(principal, camera_id, unmasked=unmasked)
    except privacy.UnmaskedRefused as exc:
        return _Refusal(CLOSE_FORBIDDEN, {"type": "forbidden", "detail": str(exc)})
    return principal, camera, zones, privacy.StreamGuard(principal, camera_id, unmasked, trust_version=privacy.trust_version(camera_id))


def _source_for(camera: Any, variant: Any, fallback: str) -> "str | _Refusal":
    """The camera stream this viewer is served from, or why it cannot be: a codec the browser cannot play directly, or an address that
    cannot be read or is not allowed."""
    if (not variant.video_filter and variant.profile == "main" and variant.codec and variant.codec not in {"h264", "avc", "avc1"}
            and not variant.camera_is_hevc):
        return _Refusal(CLOSE_UNSUPPORTED, {"type": "unsupported", "codec": variant.codec, "fallback": fallback,
                                            "detail": f"{variant.codec.upper()} video cannot be played directly; use the fallback stream"})
    try:
        source = decrypt(camera["live_substream_url_ciphertext"] if variant.profile == "sub" else camera["stream_url_ciphertext"])
        safe_stream_url(source)
    except (RuntimeError, ValueError):
        return _Refusal(CLOSE_STREAM_FAILED, {"type": "error", "detail": "Camera stream configuration is invalid"})
    return source


async def _take_places(camera_id: str, variant: Any, conversion_key: tuple[str, ...], hub: LiveHub, identity: tuple[str, str] = ("person", "?")) -> _Refusal | None:
    """A live-view place for this viewer and, for a converted stream, a conversion place; None when both are taken. Nothing is kept when
    either is refused. The refusal says which limit and whose (#487)."""
    refusal = live_places.admit_live_view(camera_id, identity, conversion_key)
    if refusal is not None:
        return _Refusal(CLOSE_BUSY, {"type": "busy", "detail": refusal})
    # A masked stream is re-encoded as an H.265 conversion is, and shares its limit (#488). At the limit the viewer is refused: a masked camera
    # is never shown unmasked to get round it.
    if live_places.converts(variant) and not await live_places.acquire_transcode(conversion_key, hub):
        live_places.release_live_view(camera_id, identity, conversion_key)
        return _Refusal(CLOSE_BUSY, {"type": "busy", "detail": "All video conversion slots are in use; close another converted or masked view and retry"})
    return None


@dataclass
class _LiveViewer:
    """One live viewer's share of the server while they watch: their place on the camera's stream, their live-view, conversion and audio
    places, and the reads waiting on their socket and their stream. ``close`` gives all of it back."""
    websocket: WebSocket
    camera_id: str
    hub: LiveHub
    stream: Any
    viewer: Viewer
    transcode_key: tuple[str, ...] | None  # Set when this viewer holds a conversion place
    listening: bool
    include_audio: bool
    receiver: asyncio.Task
    getter: asyncio.Task | None = None
    identity: tuple[str, str] = ("person", "?")  # Whose live-view share this place is (#487)
    stream_key: tuple[str, ...] | None = None

    def offer_audio(self, has_audio: bool) -> None:
        """Audio is offered only when the stream really carries a track."""
        if self.listening and not has_audio:
            live_places.release_live_audio()
            self.listening = False
        self.include_audio = has_audio

    def listen(self, wanted: bool) -> str | None:
        """Unmuting claims one of the audio slots; muting returns it. Says why the viewer is not listening, when they asked to."""
        if wanted and not self.listening:
            self.listening = self.include_audio and live_places.acquire_live_audio()
        elif not wanted and self.listening:
            live_places.release_live_audio()
            self.listening = False
        return None if self.listening or not wanted else ("This camera's audio is not enabled" if not self.include_audio else "All live audio slots are in use")

    def close(self) -> None:
        self.receiver.cancel()
        if self.getter is not None:
            self.getter.cancel()
        self.hub.leave(self.stream, self.viewer)
        if self.listening:
            live_places.release_live_audio()
        if self.transcode_key is not None:
            live_places.release_transcode(self.transcode_key)
        live_places.release_live_view(self.camera_id, self.identity, self.stream_key)


async def _start_viewing(session: _LiveViewer, variant: Any, fallback: str) -> bool:
    """Wait up to 20 s for the camera's stream, then send the viewer the ``init`` message and the initialization segment. False when the
    viewer left first or was refused."""
    websocket, stream = session.websocket, session.stream
    await asyncio.wait({session.receiver, asyncio.create_task(stream.ready.wait())}, timeout=20, return_when=asyncio.FIRST_COMPLETED)
    if session.receiver.done():
        return False
    if not stream.ready.is_set() or stream.failed:
        if variant.transcode or variant.hevc_copy:
            # H.265 could not be passed on or converted: only now is the compatibility stream offered.
            await _refuse(websocket, CLOSE_UNSUPPORTED, {"type": "unsupported", "codec": variant.codec, "fallback": fallback, "converted": variant.transcode,
                                                         "detail": "This camera's H.265 video could not be prepared for the browser; use the fallback stream"})
            return False
        await _refuse(websocket, CLOSE_STREAM_FAILED, {"type": "error", "detail": stream.failed or "The camera did not start streaming in time"})
        return False
    wanted = ("hvc1", "hev1") if variant.hevc_copy else ("avc1",)
    if not any(name in (stream.mime or "") for name in wanted):
        await _refuse(websocket, CLOSE_UNSUPPORTED, {"type": "unsupported", "codec": "unknown", "fallback": fallback,
                                                     "detail": "This camera's video cannot be played directly; use the fallback stream"})
        return False
    has_audio = "mp4a" in (stream.mime or "")
    session.offer_audio(has_audio)
    await websocket.send_json({"type": "init", "mime": stream.mime, "profile": variant.profile, "audio": has_audio, "listening": session.listening,
                               "codec": "hevc" if variant.hevc_copy else "h264", "transcoded": variant.transcode, "accelerated": bool(stream.accelerated)})
    await websocket.send_bytes(stream.init)
    return True


async def _deliver(session: _LiveViewer, guard: privacy.StreamGuard, watching: viewing_audit.LiveSession, wait: dict[str, object],
                   asked_at: float, joined_running: bool) -> None:
    """Send the viewer each media fragment as it comes, answer their messages, and end the stream when their access ends, the masks
    change, they fall too far behind or the camera's stream ends."""
    websocket = session.websocket
    while True:
        await watching.delivered()
        if session.getter is None:
            session.getter = asyncio.create_task(session.viewer.queue.get())
        # Wake every second even when the camera is quiet, so a viewer whose access ended is cut off at once.
        done, _ = await asyncio.wait({session.getter, session.receiver}, timeout=privacy.ACCESS_RECHECK_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            if not await guard.check() and guard.reason in {"access", "credential"}:
                await _ended(websocket, guard.reason)
                return
            if guard.reason == "audio":  # Not left playing until the next picture: a quiet camera's audio stops as promptly
                await _send_media(session, guard, b"")
                return
            continue
        if session.receiver in done:
            message = session.receiver.result()
            if message["type"] == "websocket.disconnect":
                return
            request = _client_message(message)
            if request.get("type") == "listen":
                reason = session.listen(bool(request.get("on")))
                await websocket.send_json({"type": "listening", "on": session.listening, "detail": reason})
            session.receiver = asyncio.create_task(websocket.receive())
            continue
        item = session.getter.result()
        session.getter = None
        if not await _send_media(session, guard, item):
            return
        if "first_media_ms" not in wait:
            # The first picture left the server: how long this viewer waited, and, for the viewer who started the camera's stream, where the time went.
            wait["first_media_ms"] = round((time.monotonic() - asked_at) * 1000)
            if not joined_running:
                wait.update(getattr(session.stream, "timing", None) or {})
            session.hub.record_start(wait)  # Measuring never gets in the way of the picture


async def _send_media(session: _LiveViewer, guard: privacy.StreamGuard, item: bytes | None) -> bool:
    """Send one media fragment, once the viewer may still see it as it is. False when the stream ended instead, and the viewer was told why."""
    websocket = session.websocket
    if not await guard.check():
        if guard.reason in {"access", "credential"}:
            await _ended(websocket, guard.reason)
        elif guard.reason == "audio":
            await _refuse(websocket, CLOSE_STREAM_FAILED, {"type": "error", "detail": "This camera's audio was turned off; reconnecting continues without it"})
        else:
            await _refuse(websocket, CLOSE_STREAM_FAILED, {"type": "error", "detail": "This camera's privacy masks changed; reconnecting applies them"})
        return False
    if item is None:
        if session.viewer.closed_reason == "too_slow":
            await _refuse(websocket, CLOSE_TOO_SLOW, {"type": "too_slow", "detail": "Video could not be delivered fast enough; reconnect to resume at live"})
        else:
            await _refuse(websocket, CLOSE_STREAM_FAILED, {"type": "error", "detail": session.stream.failed or "The camera stream ended"})
        return False
    await websocket.send_bytes(item)
    return True


@router.websocket("/api/cameras/{camera_id}/live/stream")
@requires_scope("media")
async def live_stream(
    websocket: WebSocket,
    camera_id: str,
    quality: Literal["low", "high"] = "low",
    audio: bool = False,
    unmasked: bool = False,
    hevc: bool = False,
) -> None:
    """Fragmented MP4 live video for Media Source Extensions.

    ``hevc`` says the browser can play H.265: an H.265 camera is then passed through as it is; otherwise it is converted to H.264 here, once for all of
    its viewers (``init`` says ``transcoded``). The MJPEG ``fallback`` is only for when that fails too.

    Messages: a JSON ``init`` (MIME/codecs, profile, audio), the binary
    initialization segment, then binary media fragments, starting at a keyframe.
    The client may send ``{"type": "listen", "on": true|false}`` to claim or return
    an audio slot; the reply is ``listening``. Refusals send a JSON message with
    ``type`` and close with a 44xx/45xx code;
    ``unsupported`` names the MJPEG ``fallback`` URL for codecs the browser cannot
    play directly.
    """
    if not _same_origin(websocket):
        await websocket.close(code=1008)
        return
    asked_at = time.monotonic()
    await websocket.accept()
    # Who is asking, the camera and its masks are database reads (and, for an API token, a write): in a thread, so that a viewer
    # connecting while the database is busy does not stop every other viewer's video (#355).
    admitted = await asyncio.to_thread(_admit, websocket, camera_id, unmasked)
    if isinstance(admitted, _Refusal):
        await _refuse(websocket, admitted.code, admitted.message)
        return
    principal, camera, zones, guard = admitted
    fallback = f"/api/cameras/{camera_id}/live?quality={quality}" + ("&unmasked=true" if unmasked else "")
    # A masked camera is transcoded with the mask drawn in (H.264, so any camera codec plays).
    variant = live_variant.choose(camera, zones, quality, hevc)
    source = _source_for(camera, variant, fallback)
    if isinstance(source, _Refusal):
        await _refuse(websocket, source.code, source.message)
        return
    hub: LiveHub = websocket.app.state.live_hub
    conversion_key = live_variant.key_of(camera_id, variant, source)  # A conversion is counted by the stream that does it
    identity = live_places.identity_of(principal)
    refused = await _take_places(camera_id, variant, conversion_key, hub, identity)
    if refused is not None:
        await _refuse(websocket, refused.code, refused.message)
        return
    guard.carries_audio = variant.include_audio  # Its audio being turned off ends this stream; the viewer reconnects to video alone (#489)
    listening = audio and variant.include_audio and live_places.acquire_live_audio()
    viewer = Viewer()

    def mark_fresh() -> None:
        live_places.mark_camera_fresh(camera_id)

    joined_running = (running := hub.streams.get(conversion_key)) is not None and running.ready.is_set() and not running.failed
    with camera_destination.public_permitted(camera_destination.camera_allows_public(camera)):  # The camera address rule (#474)
        stream = hub.join(conversion_key, source, variant.include_audio, viewer, mark_fresh, variant.video_filter, variant.transcode, variant.hevc_copy)
    wait: dict[str, object] = {"camera_id": camera_id, "at": datetime.now(timezone.utc).isoformat(), "profile": variant.profile, "mode": variant.mode,
                               "joined_running": joined_running}
    session = _LiveViewer(websocket, camera_id, hub, stream, viewer, conversion_key if live_places.converts(variant) else None, listening, variant.include_audio,
                          asyncio.create_task(websocket.receive()), identity=identity, stream_key=conversion_key)
    watching = viewing_audit.LiveSession(principal.id, camera_id, quality)
    try:
        if not await _start_viewing(session, variant, fallback):
            return
        wait["init_ms"] = round((time.monotonic() - asked_at) * 1000)
        await _deliver(session, guard, watching, wait, asked_at, joined_running)
    except (WebSocketDisconnect, RuntimeError, OSError):
        return
    finally:
        session.close()
        watching.close()
