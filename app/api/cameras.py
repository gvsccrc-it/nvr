"""Camera inventory, stream sources, credentials, audio probing and motion sources."""
from __future__ import annotations

import asyncio
import sqlite3
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, HTTPException, Request, status

from app import camera_inventory, console
# Adding a camera, and what a camera is, are app/camera_inventory.py (#654). These names are used by the routes here and by other routers.
from app.camera_inventory import (  # noqa: F401
    ADDRESS_FIELDS, CameraCreateRequest, CameraCredentialRotateRequest, CameraProbeRequest, CameraProfileRequest, CameraSourceUpdateRequest, CameraUpdateRequest, MotionSourceUpdateRequest, MotionZoneRequest, camera_view, check_destinations, public_permission, sees_camera_addresses,
    insert_camera, record_discovery_failure, record_discovery_probe,
)
from app.principal import Administrator, CurrentUser
from app.store import connect, read_one
from app.credentials import encrypt, decrypt
from app.recording import safe_stream_url
from app.health import recording_health
from app.onvif_client import normalise_host
from app.onvif_stream import list_camera_stream_profiles
from app import camera_destination, capabilities as camera_capabilities, diagnostics, privacy
from app.retention import effective_retention
from app.api.policies import effective_schedule_view
from app.audit import record as audit_record
from app.privacy_check import request_check as request_mask_check

router = APIRouter()


@router.post("/api/cameras/onvif-profiles")
async def camera_onvif_profiles(
    payload: CameraProfileRequest,
    user: Administrator,
) -> dict[str, object]:
    allowed = public_permission(payload, user)
    await check_destinations(payload, allow_public=allowed)
    try:
        with camera_destination.public_permitted(allowed):
            service_url, profiles = await list_camera_stream_profiles(
                payload.camera_ip, payload.camera_username or "", payload.camera_password or "",
                payload.device_service_url, payload.camera_brand,
            )
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"device_service_url": service_url, "profiles": [profile.__dict__ for profile in profiles]}


@router.post("/api/cameras/test")
async def test_camera_stream(
    payload: CameraProbeRequest,
    user: Administrator,
) -> dict[str, object]:
    allowed = public_permission(payload, user)
    await check_destinations(payload, allow_public=allowed)
    with camera_destination.public_permitted(allowed):
        try:
            stream_url, _ = await camera_inventory.resolve_camera_source(payload)
            safe_stream_url(stream_url)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        started = time.monotonic()
        result = await camera_inventory.probe_stream(stream_url)
    await asyncio.to_thread(diagnostics.record_event, 
        "stream_probe", outcome="success" if result.get("reachable") else "unavailable",
        elapsed_ms=min(60000, int((time.monotonic() - started) * 1000)),
    )
    return result


@router.get("/api/cameras")
@console.federated(console.split_plain, console.combine_cameras)
def list_cameras(user: CurrentUser) -> dict[str, object]:
    with connect() as db:
        rows = [row for row in db.execute("SELECT c.*,g.name AS group_name FROM cameras c LEFT JOIN camera_groups g ON g.id=c.group_id ORDER BY c.name COLLATE NOCASE")
                if user.access.can_see(row["id"])]
        cameras = []
        addresses_shown = sees_camera_addresses(user)
        for row in rows:
            camera = camera_view(row)
            if not addresses_shown:
                camera.update(dict.fromkeys(ADDRESS_FIELDS))  # A map of the camera network is for administrators only (#377)
            if row["group_id"] and not user.access.can_see_group(row["group_id"]):
                camera["group_name"] = None  # Visible through another group; the name of the one that is not is not theirs to see.
            schedule = effective_schedule_view(db, row["id"])
            camera.update(schedule)
            retention_days, retention_source = effective_retention(db, row["id"])
            camera["retention_days"] = retention_days
            camera["retention_policy_source"] = retention_source
            camera["recording_health"] = recording_health(
                enabled=bool(row["enabled"]), recording_enabled=bool(row["recording_enabled"]),
                mode=row["recording_mode"], effective_mode=str(schedule["effective_recording_mode"]),
                recording_status=row["recording_status"], motion_source_status=row["motion_source_status"],
                last_video_at=row["last_video_at"], last_footage_write_at=row["last_footage_write_at"],
            )
            cameras.append(camera)
    return {"cameras": cameras}


@router.post("/api/cameras", status_code=status.HTTP_201_CREATED)
async def create_camera(
    payload: CameraCreateRequest,
    request: Request,
    user: Administrator,
) -> dict[str, object]:
    return await camera_inventory.add_camera(payload, request.app.state.recorders, discovery_claim=getattr(request.state, "discovery_add_claim", None),
                            allow_public=public_permission(payload, user), actor_id=user.id)


def _url_host(url: str | None) -> str | None:
    """The host of an ONVIF address, spelled as camera addresses are stored (lower case, no brackets), or None."""
    if not url:
        return None
    try:
        host = urlsplit(url).hostname
        return normalise_host(host) if host else None
    except ValueError:
        return None


def _login_hosts(row: sqlite3.Row) -> set[str]:
    """The hosts a camera's saved ONVIF login has been given to: its address, and the hosts of its device and event addresses.

    The login is sent to whatever device and event addresses are stored (PTZ, masks, health, backfill, motion events). An address moved to
    any other host must not take the saved login with it: whoever runs that host could then see a digest of the password, which can be
    guessed offline (#472). Moving within one of these hosts (another path or port) keeps it."""
    hosts = {_url_host(row["device_service_url"]), _url_host(row["motion_service_url"])}
    if row["camera_ip"]:
        hosts.add(normalise_host(row["camera_ip"]))
    return {host for host in hosts if host}


def _reuse_source_credentials(current: sqlite3.Row, payload: CameraSourceUpdateRequest) -> CameraSourceUpdateRequest:
    if payload.camera_ip and payload.camera_ip == current["camera_ip"] and not payload.clear_credentials:
        try:
            existing = urlsplit(decrypt(current["stream_url_ciphertext"]))
            existing_user = unquote(existing.username or "")
            existing_password = unquote(existing.password or "")
        except (RuntimeError, ValueError):
            existing_user = existing_password = ""
        updates = {}
        if not payload.camera_username and existing_user:
            updates["camera_username"] = existing_user
        if not payload.camera_password and existing_password:
            updates["camera_password"] = existing_password
        if updates:
            payload = payload.model_copy(update=updates)
    if bool(payload.camera_username) != bool(payload.camera_password):
        raise HTTPException(status_code=422, detail="Provide both camera username and password, or leave both blank")
    return payload




@router.post("/api/cameras/{camera_id}/source/test")
async def test_camera_source_update(
    camera_id: str,
    payload: CameraSourceUpdateRequest,
    user: Administrator,
) -> dict[str, object]:
    current = await asyncio.to_thread(read_one, "SELECT camera_ip,stream_url_ciphertext FROM cameras WHERE id=?", (camera_id,))
    if current is None:
        raise HTTPException(status_code=404, detail="Camera not found")
    payload = _reuse_source_credentials(current, payload)
    allowed = public_permission(payload, user)
    await check_destinations(payload, allow_public=allowed)
    started = time.monotonic()
    with camera_destination.public_permitted(allowed):
        try:
            stream_url, _ = await camera_inventory.resolve_camera_source(payload)
            safe_stream_url(stream_url)
        except (ValueError, HTTPException) as exc:
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        result = await camera_inventory.probe_stream(stream_url)
    await asyncio.to_thread(diagnostics.record_event, "stream_probe", outcome="success" if result.get("reachable") else "unavailable", elapsed_ms=min(60000, int((time.monotonic() - started) * 1000)))
    return result


@router.post("/api/cameras/{camera_id}/source/profiles")
async def list_camera_source_update_profiles(
    camera_id: str,
    payload: CameraSourceUpdateRequest,
    user: Administrator,
) -> dict[str, object]:
    if not payload.camera_ip:
        raise HTTPException(status_code=422, detail="Enter the camera IP address before loading ONVIF profiles")
    current = await asyncio.to_thread(read_one, "SELECT camera_ip,stream_url_ciphertext FROM cameras WHERE id=?", (camera_id,))
    if current is None:
        raise HTTPException(status_code=404, detail="Camera not found")
    payload = _reuse_source_credentials(current, payload)
    allowed = public_permission(payload, user)
    await check_destinations(payload, allow_public=allowed)
    try:
        with camera_destination.public_permitted(allowed):
            service_url, profiles = await list_camera_stream_profiles(
                payload.camera_ip, payload.camera_username or "", payload.camera_password or "",
                payload.device_service_url, payload.camera_brand,
            )
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"device_service_url": service_url, "profiles": [profile.__dict__ for profile in profiles]}


@router.put("/api/cameras/{camera_id}/source")
async def update_camera_source(
    camera_id: str,
    payload: CameraSourceUpdateRequest,
    request: Request,
    user: Administrator,
) -> dict[str, object]:
    current = await asyncio.to_thread(read_one, "SELECT camera_ip,stream_url_ciphertext,device_service_url,motion_service_url,motion_credentials_ciphertext,public_address "
                                                "FROM cameras WHERE id=?", (camera_id,))
    if current is None:
        raise HTTPException(status_code=404, detail="Camera not found")

    entered = (payload.camera_username, payload.camera_password) if payload.camera_ip and payload.camera_username and payload.camera_password else None
    payload = _reuse_source_credentials(current, payload)
    # A new source at a public address needs the tick, whatever the camera had before, one kept from before the rule (grandfathered) too (#474)
    allowed = public_permission(payload, user)
    public = await check_destinations(payload, allow_public=allowed)

    with camera_destination.public_permitted(allowed):
        try:
            stream_url, resolved_service_url = await camera_inventory.resolve_camera_source(payload)
            safe_stream_url(stream_url)
        except (ValueError, HTTPException) as exc:
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        capability = await camera_inventory.probe_stream(stream_url)
        if not capability.get("reachable"):
            raise HTTPException(status_code=422, detail=str(capability.get("reason", "Camera stream could not be opened")))

        live_substream_url = await camera_inventory.check_live_substream(payload, resolved_service_url, capability) if payload.live_substream_profile_token else None

    selected_service_url = resolved_service_url or payload.device_service_url
    # The saved ONVIF login goes only where it has gone before (#472). An ONVIF address on another host takes the login entered with this
    # change, as adding a camera does, or none: it is cleared, and the camera's ONVIF login is entered again under Motion source.
    new_host = _url_host(selected_service_url)
    moved = bool(new_host and current["motion_credentials_ciphertext"] and new_host not in _login_hosts(current))
    onvif_login = "kept" if not moved else ("replaced" if entered else "cleared")
    def save():
        with connect() as db:
            if moved:
                db.execute("UPDATE cameras SET motion_credentials_ciphertext=? WHERE id=?",
                           (encrypt(json.dumps({"username": entered[0], "password": entered[1]}, separators=(",", ":"))) if entered else None, camera_id))
            audit_record(db, user.id, "camera_source_changed", "camera", camera_id, device_host=new_host, onvif_login=onvif_login)
            if public:
                audit_record(db, user.id, "camera_public_address_allowed", "camera", camera_id, change="source", before=current["public_address"])
            db.execute("UPDATE cameras SET public_address=? WHERE id=?", ("allowed" if public else None, camera_id))
            request_mask_check(db, camera_id)  # A new source or login: ask the camera for its privacy masks at the next pass (#468)
            db.execute(
                "UPDATE cameras SET camera_ip=?,camera_brand=?,device_service_url=?,onvif_profile_token=?,live_substream_profile_token=?,"
                "motion_service_url=COALESCE(?,motion_service_url),"
                "stream_url_ciphertext=?,live_substream_url_ciphertext=?,audio_supported=?,audio_enabled=CASE WHEN ?=0 THEN 0 ELSE audio_enabled END,"
                "video_codec=?,video_width=?,video_height=?,last_probe_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),last_error=NULL,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE id=?",
                (payload.camera_ip, payload.camera_brand, selected_service_url, payload.onvif_profile_token,
                 payload.live_substream_profile_token, selected_service_url, encrypt(stream_url.strip()),
                 encrypt(live_substream_url.strip()) if live_substream_url else None,
                 int(bool(capability.get("audio"))), int(bool(capability.get("audio"))),
                 (capability.get("video") or {}).get("codec"), (capability.get("video") or {}).get("width"),
                 (capability.get("video") or {}).get("height"), camera_id),
            )
            camera_capabilities.record(db, camera_id, "video", "ok", "Video is flowing")
            camera_capabilities.record(db, camera_id, "audio", "available" if capability.get("audio") else "unsupported", "The camera carries audio" if capability.get("audio") else "No audio on the stream")

    await asyncio.to_thread(save)
    if not capability.get("audio"):
        privacy.audio_turned_off(camera_id)  # The new stream has no audio, so audio is off for this camera: open streams carrying it end (#489)
    await request.app.state.recorders.sync_camera(camera_id, force_restart=True)
    return await asyncio.to_thread(camera_inventory.saved_view, camera_id)


@router.patch("/api/cameras/{camera_id}")
async def update_camera(
    camera_id: str,
    payload: CameraUpdateRequest,
    request: Request,
    user: Administrator,
) -> dict[str, object]:
    if "name" in payload.model_fields_set and payload.name is None:
        raise HTTPException(status_code=422, detail="Camera name is required")
    if not any(name in payload.model_fields_set for name in ("name", "recording_mode", "recording_enabled", "motion_pre_roll_seconds", "motion_post_roll_seconds", "audio_enabled")):
        raise HTTPException(status_code=422, detail="Specify a camera name, recording setting, buffer duration, or audio setting")
    def save():
        with connect() as db:
            row = db.execute("SELECT recording_mode,recording_enabled,motion_service_url,motion_fallback_enabled,audio_supported,audio_enabled FROM cameras WHERE id=?", (camera_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Camera not found")
            if payload.audio_enabled and row["audio_supported"] is not True and row["audio_supported"] != 1:
                message = "Probe the camera audio capability before enabling audio" if row["audio_supported"] is None else "This camera stream has no supported audio track"
                raise HTTPException(status_code=422, detail=message)
            name_only = payload.model_fields_set == {"name"}
            mode = payload.recording_mode or row["recording_mode"]
            enabled = payload.recording_enabled if payload.recording_enabled is not None else bool(row["recording_enabled"])
            if mode == "disabled":
                enabled = False
            if name_only:
                assignments = ["name=?", "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')"]
                values: list[object] = [payload.name]
            else:
                assignments = ["recording_mode=?", "recording_enabled=?", "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')"]
                values = [mode, int(enabled)]
                if payload.name is not None:
                    assignments.append("name=?")
                    values.append(payload.name)
            audio_enabled = payload.audio_enabled if payload.audio_enabled is not None else bool(row["audio_enabled"])
            if not name_only:
                if payload.audio_enabled is not None:
                    assignments.append("audio_enabled=?"); values.append(int(audio_enabled))
                    if bool(row["audio_enabled"]) != audio_enabled:
                        audit_record(db, int(user["id"]), "camera_audio_enabled" if audio_enabled else "camera_audio_disabled", "camera", camera_id, audio_supported=bool(row["audio_supported"]))
                if payload.motion_pre_roll_seconds is not None:
                    assignments.append("motion_pre_roll_seconds=?"); values.append(payload.motion_pre_roll_seconds)
                if payload.motion_post_roll_seconds is not None:
                    assignments.append("motion_post_roll_seconds=?"); values.append(payload.motion_post_roll_seconds)
                if not enabled:
                    assignments.extend(("recording_status='stopped'", "last_error=NULL"))
                elif mode == "motion" and not row["motion_service_url"] and not row["motion_fallback_enabled"]:
                    assignments.extend(("recording_status='unsupported'", "last_error='Configure an ONVIF event service or enable server motion fallback'"))
                else:
                    assignments.extend(("recording_status='connecting'", "last_error=NULL"))
            values.append(camera_id)
            try:
                db.execute(f"UPDATE cameras SET {','.join(assignments)} WHERE id=?", values)
            except sqlite3.IntegrityError as exc:
                raise HTTPException(status_code=409, detail="A camera with that name already exists") from exc
        return name_only

    name_only = await asyncio.to_thread(save)
    if payload.audio_enabled is False:
        privacy.audio_turned_off(camera_id)  # Open streams carrying this camera's audio end; their viewers come back without it (#489)
    if not name_only:
        await request.app.state.recorders.sync_camera(camera_id, force_restart=True)
    return await asyncio.to_thread(camera_inventory.saved_view, camera_id)


@router.post("/api/cameras/{camera_id}/credentials")
async def rotate_camera_credentials(
    camera_id: str,
    payload: CameraCredentialRotateRequest,
    request: Request,
    user: Administrator,
) -> dict[str, object]:
    # The request carries a whole source, so it is held to the rule as a source change is: a public address needs the tick (#474)
    allowed = public_permission(payload, user)
    public = await check_destinations(payload, allow_public=allowed)
    with camera_destination.public_permitted(allowed):
        try:
            stream_url, _ = await camera_inventory.resolve_camera_source(payload)
            safe_stream_url(stream_url)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        camera = await asyncio.to_thread(read_one, "SELECT id,recording_mode FROM cameras WHERE id=?", (camera_id,))
        if camera is None:
            raise HTTPException(status_code=404, detail="Camera not found")
        capability = await camera_inventory.probe_stream(stream_url)
    if not capability.get("reachable"):
        raise HTTPException(status_code=422, detail=str(capability.get("reason", "Updated camera stream could not be opened")))
    video = capability["video"]
    def save():
        with connect() as db:
            db.execute(
                "UPDATE cameras SET stream_url_ciphertext=?,live_substream_url_ciphertext=NULL,audio_supported=?,audio_enabled=CASE WHEN ?=0 THEN 0 ELSE audio_enabled END,video_codec=?,video_width=?,video_height=?,last_probe_at=?,last_error=NULL,updated_at=? WHERE id=?",
                (encrypt(stream_url), int(bool(capability.get("audio"))), int(bool(capability.get("audio"))), video["codec"], video["width"], video["height"], datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat(), camera_id),
            )
            db.execute("UPDATE cameras SET public_address=? WHERE id=?", ("allowed" if public else None, camera_id))
            if public:
                audit_record(db, user.id, "camera_public_address_allowed", "camera", camera_id, change="credentials")
            request_mask_check(db, camera_id)  # New login: ask the camera for its privacy masks at the next pass (#468)

    await asyncio.to_thread(save)
    await request.app.state.recorders.sync_camera(camera_id, force_restart=True)
    return await asyncio.to_thread(camera_inventory.saved_view, camera_id)


@router.post("/api/cameras/{camera_id}/audio/probe")
async def probe_camera_audio(
    camera_id: str,
    request: Request,
    user: Administrator,
) -> dict[str, object]:
    camera = await asyncio.to_thread(read_one, "SELECT stream_url_ciphertext,audio_enabled,public_address FROM cameras WHERE id=?", (camera_id,))
    if camera is None:
        raise HTTPException(status_code=404, detail="Camera not found")
    try:
        with camera_destination.public_permitted(camera_destination.camera_allows_public(camera)):  # The camera address rule (#474)
            capability = await camera_inventory.probe_stream(decrypt(camera["stream_url_ciphertext"]))
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Camera stream configuration is unavailable") from exc
    if not capability.get("reachable"):
        raise HTTPException(status_code=503, detail=str(capability.get("reason", "Camera stream could not be opened")))
    supported = bool(capability.get("audio"))
    def save():
        with connect() as db:
            db.execute("UPDATE cameras SET audio_supported=?,audio_enabled=CASE WHEN ?=0 THEN 0 ELSE audio_enabled END,last_probe_at=?,updated_at=? WHERE id=?",
                       (int(supported), int(supported), datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat(), camera_id))
            if not supported and camera["audio_enabled"]:
                audit_record(db, int(user["id"]), "camera_audio_disabled", "camera", camera_id, reason="audio_capability_lost")

    await asyncio.to_thread(save)
    if not supported and camera["audio_enabled"]:
        # If the recorder was retaining an audio track, restart it with the safe muted setting.
        await request.app.state.recorders.sync_camera(camera_id, force_restart=True)
    return {"audio_supported": supported, "audio_enabled": bool(camera["audio_enabled"] and supported), "audio_status": "available_disabled" if supported and not camera["audio_enabled"] else "enabled" if supported else "unsupported", "detail": "AAC is used in recordings; live listening is served as MP3 for broad browser playback."}


@router.post("/api/cameras/{camera_id}/motion-source")
async def configure_motion_source(
    camera_id: str,
    payload: MotionSourceUpdateRequest,
    request: Request,
    user: Administrator,
) -> dict[str, object]:
    credentials_supplied = payload.username is not None or payload.password is not None
    if credentials_supplied and bool(payload.username) != bool(payload.password):
        raise HTTPException(status_code=422, detail="Provide both ONVIF motion username and password")
    if payload.service_url:
        # The event address is held to the camera address rule (#474), with the camera's own permission for a public address
        camera = await asyncio.to_thread(read_one, "SELECT public_address FROM cameras WHERE id=?", (camera_id,))
        if camera is None:
            raise HTTPException(status_code=404, detail="Camera not found")
        await check_destinations(SimpleNamespace(motion_service_url=payload.service_url), allow_public=camera_destination.camera_allows_public(camera))
    def save():
        with connect() as db:
            row = db.execute("SELECT recording_mode,recording_enabled,motion_service_url,motion_fallback_enabled,motion_zones_json,motion_sensitivity,motion_pre_roll_seconds,motion_post_roll_seconds,"
                             "camera_ip,device_service_url,motion_credentials_ciphertext FROM cameras WHERE id=?", (camera_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Camera not found")
            service_url = payload.service_url if "service_url" in payload.model_fields_set else row["motion_service_url"]
            new_host = _url_host(service_url)
            if new_host and new_host not in _login_hosts(row) and row["motion_credentials_ciphertext"] and not credentials_supplied:
                # The saved login would go to a host it has never gone to (#472): ask for it again rather than send it.
                raise HTTPException(status_code=422, detail="This event address is on another host than the camera's. Enter the ONVIF username and password "
                                                            "again, so the saved login is not sent to a different device.")
            fallback_enabled = payload.fallback_enabled if payload.fallback_enabled is not None else bool(row["motion_fallback_enabled"])
            if not service_url and not fallback_enabled:
                raise HTTPException(status_code=422, detail="Configure an ONVIF event service or enable server motion fallback")
            assignments = ["motion_service_url=?", "motion_pre_roll_seconds=?", "motion_post_roll_seconds=?", "motion_source_status=?"]
            pre_roll_seconds = payload.pre_roll_seconds if payload.pre_roll_seconds is not None else row["motion_pre_roll_seconds"]
            post_roll_seconds = payload.post_roll_seconds if payload.post_roll_seconds is not None else row["motion_post_roll_seconds"]
            values: list[object] = [service_url, pre_roll_seconds, post_roll_seconds, "untested" if service_url else "unsupported"]
            if credentials_supplied:
                assignments.append("motion_credentials_ciphertext=?")
                values.append(encrypt(json.dumps({"username": payload.username or "", "password": payload.password or ""}, separators=(",", ":"))))
            zones = payload.zones if payload.zones is not None else [MotionZoneRequest.model_validate(zone) for zone in json.loads(row["motion_zones_json"])]
            sensitivity = payload.sensitivity if payload.sensitivity is not None else row["motion_sensitivity"]
            assignments.extend(("motion_fallback_enabled=?", "motion_zones_json=?", "motion_sensitivity=?", "server_motion_status=?"))
            values.extend((int(fallback_enabled), json.dumps([zone.model_dump() for zone in zones], separators=(",", ":")), sensitivity, "waiting" if fallback_enabled else "disabled"))
            assignments.extend(("recording_status=CASE WHEN recording_enabled=1 AND recording_mode='motion' THEN 'connecting' ELSE recording_status END", "last_error=NULL", "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')"))
            values.append(camera_id)
            db.execute(
                f"UPDATE cameras SET {','.join(assignments)} WHERE id=?", values,
            )
            # Recorded once the change is certain to be made. The address holds no login (the request refuses one with credentials in it).
            audit_record(db, user.id, "camera_motion_source_changed", "camera", camera_id, event_host=new_host,
                         onvif_login="replaced" if credentials_supplied else "kept", fallback=bool(fallback_enabled))
            if credentials_supplied:
                request_mask_check(db, camera_id)  # A new ONVIF login: ask the camera for its privacy masks at the next pass (#468)

    await asyncio.to_thread(save)
    await request.app.state.recorders.sync_camera(camera_id, force_restart=True)
    return await asyncio.to_thread(camera_inventory.saved_view, camera_id)