"""Camera groups, membership, and the schedule, retention and storage policies they carry."""
from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import uuid
import json
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import AfterValidator, BaseModel, Field, StringConstraints, model_validator

from app import console
from app.access import EVERYTHING, Access
from app.principal import Administrator, CurrentUser
from app.store import connect
from app.scheduling import effective_policy, validate_schedule
from app import notices
from app.retention import coverage_summary, effective_purpose, effective_retention
from app.storage import PROBE_REUSE_SECONDS, assign_group_volume, configured_volumes, refresh_registry, storage_status, volume_path
from app import headroom
from app.audit import record
from app.incidents import sync_storage_incidents
from app.request_validation import normalize_required_group_name

router = APIRouter()


CameraGroupName = Annotated[str, StringConstraints(min_length=1, max_length=80), AfterValidator(normalize_required_group_name)]


class CameraGroupCreateRequest(BaseModel):
    name: CameraGroupName


class CameraGroupUpdateRequest(BaseModel):
    name: CameraGroupName


class CameraGroupMembershipRequest(BaseModel):
    camera_ids: list[str] = Field(max_length=5000)


class RetentionRequest(BaseModel):
    retention_days: int = Field(ge=1, le=3650)
    purpose: str | None = Field(default=None, max_length=300)  # Left out, what is saved is kept
    legal_basis: str | None = Field(default=None, max_length=300)


class StorageAssignmentRequest(BaseModel):
    volume_id: str | None = Field(default=None, max_length=64)


class WeeklyScheduleInterval(BaseModel):
    days: list[Annotated[int, Field(ge=0, le=6)]] = Field(min_length=1, max_length=7)
    start: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    mode: Literal["motion", "continuous", "disabled"]


class GroupScheduleRequest(BaseModel):
    timezone: str = Field(min_length=1, max_length=128)
    intervals: list[WeeklyScheduleInterval] = Field(max_length=200)

    @model_validator(mode="after")
    def validate_intervals(self) -> "GroupScheduleRequest":
        try:
            validate_schedule(self.timezone, [interval.model_dump() for interval in self.intervals])
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return self


class CameraScheduleRequest(GroupScheduleRequest):
    timezone: str = "UTC"
    intervals: list[WeeklyScheduleInterval] = Field(default_factory=list, max_length=200)
    inherit_group: bool = False

    @model_validator(mode="after")
    def require_policy_or_inheritance(self) -> "CameraScheduleRequest":
        if not self.inherit_group and not self.timezone.strip():
            raise ValueError("Choose a timezone or inherit the assigned camera group's schedule")
        return self


def _retention_of(db: sqlite3.Connection, scope_type: str, scope_id: str) -> dict[str, object] | None:
    """A group's or camera's own retention, as the security log holds it before and after a change (#459); None when it has none."""
    row = db.execute("SELECT retention_days,purpose,legal_basis FROM retention_policy_overrides WHERE scope_type=? AND scope_id=?", (scope_type, scope_id)).fetchone()
    return {"retention_days": int(row["retention_days"]), "purpose": row["purpose"], "legal_basis": row["legal_basis"]} if row else None


def _schedule_of(db: sqlite3.Connection, scope_type: str, scope_id: str) -> dict[str, object] | None:
    """A group's or camera's own recording schedule, as the security log holds it (#459); None when it has none."""
    row = db.execute("SELECT timezone_name,schedule_json FROM recording_policy_overrides WHERE scope_type=? AND scope_id=?", (scope_type, scope_id)).fetchone()
    return {"timezone": row["timezone_name"], "intervals": json.loads(row["schedule_json"])} if row else None


def _changed(db: sqlite3.Connection, admin, action: str, resource_type: str, resource_id: str, before: object, after: object) -> None:
    """One security log row for a retention or schedule change, with the value before and after (None: none of its own, so inherited).
    Saving the same value again writes nothing (#459)."""
    if before != after:
        record(db, int(admin["id"]), action, resource_type, resource_id, before=before, after=after)


def _members_of(db: sqlite3.Connection, group_id: str) -> list[str]:
    return [row["camera_id"] for row in db.execute("SELECT camera_id FROM camera_group_memberships WHERE group_id=? ORDER BY camera_id", (group_id,)).fetchall()]


@router.get("/api/camera-groups")
@console.federated(console.split_plain, console.combine_groups)
def list_camera_groups(user: CurrentUser) -> dict[str, object]:
    with connect() as db:
        groups = [group for group in db.execute("SELECT id,name FROM camera_groups ORDER BY name COLLATE NOCASE") if user.access.can_see_group(group["id"])]
        return {"groups": [_camera_group_view(db, group, user.access) for group in groups]}


def _camera_group_view(db: sqlite3.Connection, group: sqlite3.Row, access: Access = EVERYTHING) -> dict[str, object]:
    members = db.execute(
        "SELECT id FROM cameras WHERE group_id=? "
        "UNION SELECT camera_id FROM camera_group_memberships WHERE group_id=?",
        (group["id"], group["id"]),
    ).fetchall()
    camera_ids = access.only(row["id"] for row in members)
    return {"id": group["id"], "name": group["name"], "camera_ids": camera_ids, "camera_count": len(camera_ids)}


@router.get("/api/camera-groups/{group_id}/members")
def list_camera_group_members(
    group_id: str,
    user: CurrentUser,
) -> dict[str, object]:
    with connect() as db:
        group = db.execute("SELECT id,name FROM camera_groups WHERE id=?", (group_id,)).fetchone()
        if group is None:
            raise HTTPException(status_code=404, detail="Camera group not found")
        return _camera_group_view(db, group, user.access)


@router.post("/api/camera-groups", status_code=status.HTTP_201_CREATED)
def create_camera_group(
    payload: CameraGroupCreateRequest,
    _: Administrator,
) -> dict[str, str]:
    name = payload.name
    group_id = str(uuid.uuid4())
    with connect() as db:
        try:
            db.execute("INSERT INTO camera_groups(id,name) VALUES(?,?)", (group_id, name))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="A camera group with that name already exists") from exc
    return {"id": group_id, "name": name}


@router.patch("/api/camera-groups/{group_id}")
def update_camera_group(
    group_id: str,
    payload: CameraGroupUpdateRequest,
    _: Administrator,
) -> dict[str, object]:
    with connect() as db:
        if db.execute("SELECT 1 FROM camera_groups WHERE id=?", (group_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail="Camera group not found")
        try:
            db.execute("UPDATE camera_groups SET name=? WHERE id=?", (payload.name, group_id))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="A camera group with that name already exists") from exc
        group = db.execute("SELECT id,name FROM camera_groups WHERE id=?", (group_id,)).fetchone()
        return _camera_group_view(db, group)


@router.delete("/api/camera-groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_camera_group(
    group_id: str,
    admin: Administrator,
) -> Response:
    with connect() as db:
        group = db.execute("SELECT name FROM camera_groups WHERE id=?", (group_id,)).fetchone()
        if group is None:
            raise HTTPException(status_code=404, detail="Camera group not found")
        if db.execute("SELECT 1 FROM cameras WHERE group_id=? LIMIT 1", (group_id,)).fetchone() is not None:
            raise HTTPException(status_code=409, detail="Reassign cameras from this policy group before deleting it")
        # What the group was, for the security log: its members decide what an operator with a grant for it could see (#459)
        record(db, int(admin["id"]), "camera_group_deleted", "camera_group", group_id, name=group["name"], members=_members_of(db, group_id),
               retention=_retention_of(db, "group", group_id), schedule=_schedule_of(db, "group", group_id))
        db.execute("DELETE FROM recording_policy_overrides WHERE scope_type='group' AND scope_id=?", (group_id,))
        db.execute("DELETE FROM retention_policy_overrides WHERE scope_type='group' AND scope_id=?", (group_id,))
        db.execute("DELETE FROM camera_groups WHERE id=?", (group_id,))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/api/camera-groups/{group_id}/members")
def replace_camera_group_members(
    group_id: str,
    payload: CameraGroupMembershipRequest,
    admin: Administrator,
) -> dict[str, object]:
    camera_ids = list(dict.fromkeys(payload.camera_ids))
    with connect() as db:
        group = db.execute("SELECT id,name FROM camera_groups WHERE id=?", (group_id,)).fetchone()
        if group is None:
            raise HTTPException(status_code=404, detail="Camera group not found")
        if camera_ids:
            placeholders = ",".join("?" for _ in camera_ids)
            found = db.execute(f"SELECT id FROM cameras WHERE id IN ({placeholders})", camera_ids).fetchall()
            if len(found) != len(camera_ids):
                raise HTTPException(status_code=422, detail="One or more selected cameras do not exist")
        db.execute("BEGIN IMMEDIATE")
        before = _members_of(db, group_id)
        db.execute("DELETE FROM camera_group_memberships WHERE group_id=?", (group_id,))
        db.executemany(
            "INSERT INTO camera_group_memberships(group_id,camera_id) VALUES(?,?)",
            [(group_id, camera_id) for camera_id in camera_ids],
        )
        after = sorted(camera_ids)
        if after != before:  # Saving the same members again changes nothing, and writes nothing to the log
            record(db, int(admin["id"]), "camera_group_members_changed", "camera_group", group_id, name=group["name"], before=before, after=after,
                   added=sorted(set(after) - set(before)), removed=sorted(set(before) - set(after)))
        return _camera_group_view(db, group)


@router.get("/api/camera-groups/{group_id}/retention")
def get_group_retention(group_id: str, _: CurrentUser) -> dict[str, object]:
    with connect() as db:
        if db.execute("SELECT 1 FROM camera_groups WHERE id=?", (group_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail="Camera group not found")
        row = db.execute("SELECT retention_days,purpose,legal_basis,updated_at FROM retention_policy_overrides WHERE scope_type='group' AND scope_id=?", (group_id,)).fetchone()
        required = notices.settings(db)["require_purpose"]
    return {"group_id": group_id, "configured": row is not None, "retention_days": int(row["retention_days"]) if row else 30, "policy_source": "group" if row else "default", "updated_at": row["updated_at"] if row else None,
            "purpose": row["purpose"] if row else "", "legal_basis": row["legal_basis"] if row else "", "needs_purpose": bool(row and required and not row["purpose"].strip())}


@router.put("/api/camera-groups/{group_id}/retention")
def set_group_retention(group_id: str, payload: RetentionRequest, admin: Administrator) -> dict[str, object]:
    with connect() as db:
        if db.execute("SELECT 1 FROM camera_groups WHERE id=?", (group_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail="Camera group not found")
        saved = db.execute("SELECT purpose,legal_basis FROM retention_policy_overrides WHERE scope_type='group' AND scope_id=?", (group_id,)).fetchone()
        try:
            purpose, legal_basis = notices.check_policy_text(db, saved["purpose"] if saved and payload.purpose is None else payload.purpose or "",
                                                             saved["legal_basis"] if saved and payload.legal_basis is None else payload.legal_basis or "")
        except notices.NoticeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        before = _retention_of(db, "group", group_id)
        db.execute("INSERT INTO retention_policy_overrides(scope_type,scope_id,retention_days,purpose,legal_basis) VALUES('group',?,?,?,?) ON CONFLICT(scope_type,scope_id) DO UPDATE SET retention_days=excluded.retention_days,purpose=excluded.purpose,legal_basis=excluded.legal_basis,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')", (group_id,payload.retention_days,purpose,legal_basis))
        _changed(db, admin, "retention_changed", "camera_group", group_id, before, _retention_of(db, "group", group_id))
    return get_group_retention(group_id, _=None)


@router.delete("/api/camera-groups/{group_id}/retention", status_code=status.HTTP_204_NO_CONTENT)
def delete_group_retention(group_id: str, admin: Administrator) -> Response:
    with connect() as db:
        if db.execute("SELECT 1 FROM camera_groups WHERE id=?", (group_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail="Camera group not found")
        before = _retention_of(db, "group", group_id)
        db.execute("DELETE FROM retention_policy_overrides WHERE scope_type='group' AND scope_id=?", (group_id,))
        _changed(db, admin, "retention_changed", "camera_group", group_id, before, None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/api/cameras/{camera_id}/retention")
def get_camera_retention(camera_id: str, _: CurrentUser) -> dict[str, object]:
    with connect() as db:
        if db.execute("SELECT 1 FROM cameras WHERE id=?", (camera_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail="Camera not found")
        days, source = effective_retention(db, camera_id)
        summary = coverage_summary(db, camera_id)
        local = db.execute("SELECT 1 FROM retention_policy_overrides WHERE scope_type='camera' AND scope_id=?", (camera_id,)).fetchone()
        purpose, legal_basis = effective_purpose(db, camera_id)
        needs_purpose = notices.settings(db)["require_purpose"] and not purpose.strip()
    return {"camera_id": camera_id, "inherits_group": local is None, **summary, "policy_source": source, "purpose": purpose, "legal_basis": legal_basis, "needs_purpose": needs_purpose}


@router.put("/api/cameras/{camera_id}/retention")
def set_camera_retention(camera_id: str, payload: RetentionRequest, admin: Administrator) -> dict[str, object]:
    with connect() as db:
        if db.execute("SELECT 1 FROM cameras WHERE id=?", (camera_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail="Camera not found")
        saved = db.execute("SELECT purpose,legal_basis FROM retention_policy_overrides WHERE scope_type='camera' AND scope_id=?", (camera_id,)).fetchone()
        try:
            purpose, legal_basis = notices.check_policy_text(db, saved["purpose"] if saved and payload.purpose is None else payload.purpose or "",
                                                             saved["legal_basis"] if saved and payload.legal_basis is None else payload.legal_basis or "")
        except notices.NoticeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        before = _retention_of(db, "camera", camera_id)
        db.execute("INSERT INTO retention_policy_overrides(scope_type,scope_id,retention_days,purpose,legal_basis) VALUES('camera',?,?,?,?) ON CONFLICT(scope_type,scope_id) DO UPDATE SET retention_days=excluded.retention_days,purpose=excluded.purpose,legal_basis=excluded.legal_basis,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')", (camera_id,payload.retention_days,purpose,legal_basis))
        _changed(db, admin, "retention_changed", "camera", camera_id, before, _retention_of(db, "camera", camera_id))
    return get_camera_retention(camera_id, _=None)


@router.delete("/api/cameras/{camera_id}/retention", status_code=status.HTTP_204_NO_CONTENT)
def delete_camera_retention(camera_id: str, admin: Administrator) -> Response:
    with connect() as db:
        if db.execute("SELECT 1 FROM cameras WHERE id=?", (camera_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail="Camera not found")
        before = _retention_of(db, "camera", camera_id)
        db.execute("DELETE FROM retention_policy_overrides WHERE scope_type='camera' AND scope_id=?", (camera_id,))
        _changed(db, admin, "retention_changed", "camera", camera_id, before, None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/api/storage")
def get_storage_status(_: Administrator) -> dict[str, object]:
    refresh_registry()
    result = storage_status(max_age=PROBE_REUSE_SECONDS)
    with connect() as db:
        sync_storage_incidents(db, result["volumes"])
    return result


class HeadroomRequest(BaseModel):
    """The free space to keep on a volume, in bytes (null: the default again)."""
    headroom_bytes: int | None = Field(default=None, ge=0)


@router.put("/api/storage/{volume_id}/headroom")
def set_volume_headroom(volume_id: str, payload: HeadroomRequest, admin: Administrator) -> dict[str, object]:
    if volume_id not in configured_volumes():
        raise HTTPException(status_code=404, detail="Storage volume not found")
    try:
        usage = shutil.disk_usage(volume_path(volume_id))
    except (OSError, ValueError):
        usage = None
    if usage and payload.headroom_bytes is not None and payload.headroom_bytes > usage.total * headroom.MAX_SHARE:
        raise HTTPException(status_code=422, detail=f"The headroom cannot be more than {round(headroom.MAX_SHARE * 100)}% of the volume")
    with connect() as db:
        previous = headroom.chosen_headroom(db, volume_id)
    headroom.set_headroom(volume_id, payload.headroom_bytes)
    with connect() as db:
        record(db, int(admin["id"]), "storage_headroom_changed", "storage_volume", volume_id, headroom_bytes=payload.headroom_bytes, previous=previous)
        return {"volume_id": volume_id, **headroom.status(db, volume_id, usage.total if usage else None, usage.free if usage else None, configured_volumes())}


def _replaceable_volume(volume_id: str, admin) -> tuple[object, str]:
    """The folder of a volume whose disk may be declared replaced, and what the NVR found there; refuses anything else."""
    from app import volume_marker

    if admin.token_id is not None:
        raise HTTPException(status_code=403, detail="Replace a recordings disk from a browser session, not an API token")
    if volume_id not in configured_volumes():
        raise HTTPException(status_code=404, detail="Storage volume not found")
    try:
        path = volume_path(volume_id)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="The volume's folder cannot be used") from exc
    if not path.is_dir() or (configured_volumes()[volume_id] and not os.path.ismount(path)):
        raise HTTPException(status_code=409, detail="No disk is mounted for this volume: mount the new disk first")
    volume_marker.forget()
    found = volume_marker.state(volume_id, path)
    if found == volume_marker.PRESENT:
        raise HTTPException(status_code=409, detail="This volume is the disk the NVR already records to: there is nothing to replace")
    return path, found


@router.get("/api/storage/{volume_id}/new-disk")
def new_disk_consequences(volume_id: str, admin: Administrator) -> dict[str, object]:
    """What "This is a new, empty disk" would forget, asked before the administrator confirms: the old disk's recordings, and the preservation
    holds and queued or running exports that rest on them. Nothing can save that footage, but a hold left resting on nothing is a surprise
    in a case file later (#647). Changes nothing."""
    from app import volume_marker

    _replaceable_volume(volume_id, admin)
    resting = volume_marker.resting_on_footage(volume_id)
    return {"volume_id": volume_id, "recordings": resting["recordings"], "holds": resting["holds"], "exports": resting["exports"]}


@router.post("/api/storage/{volume_id}/new-disk")
def use_new_disk(volume_id: str, admin: Administrator) -> dict[str, object]:
    """"This is a new, empty disk": the administrator replaced a recordings disk on purpose. The disk mounted now becomes the volume, and the
    rows of the footage that was on the old one are removed. Only for a volume the NVR is refusing to use, and only from a browser (#479).
    The holds and exports that rested on that footage are counted first and kept in the audit row (#647)."""
    from app import volume_marker

    path, found = _replaceable_volume(volume_id, admin)
    resting = volume_marker.resting_on_footage(volume_id)
    removed = volume_marker.adopt(volume_id, path, clear_footage=True)
    with connect() as db:
        record(db, int(admin["id"]), "storage_disk_replaced", "storage_volume", volume_id, was=found, footage_rows_removed=removed,
               holds_left_without_footage=resting["holds"], exports_left_without_footage=resting["exports"])
    return {"volume_id": volume_id, "footage_rows_removed": removed, "holds": resting["holds"], "exports": resting["exports"]}


@router.get("/api/camera-groups/{group_id}/storage-volume")
def get_group_storage_volume(group_id: str, _: Administrator) -> dict[str, object]:
    with connect() as db:
        row=db.execute("SELECT id,name,storage_volume_id FROM camera_groups WHERE id=?",(group_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404,detail="Camera group not found")
    return {"group_id":group_id,"volume_id":row["storage_volume_id"] or "default","configured_volumes":list(configured_volumes())}


@router.put("/api/camera-groups/{group_id}/storage-volume")
async def set_group_storage_volume(group_id: str, payload: StorageAssignmentRequest, request: Request, _: Administrator) -> dict[str, object]:
    def save():
        try:
            assign_group_volume(group_id,payload.volume_id)
        except LookupError as exc:
            raise HTTPException(status_code=404,detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422,detail=str(exc)) from exc
        with connect() as db:
            camera_ids=[row["id"] for row in db.execute("SELECT id FROM cameras WHERE group_id=?",(group_id,)).fetchall()]
        return camera_ids

    camera_ids = await asyncio.to_thread(save)
    await asyncio.gather(*(request.app.state.recorders.sync_camera(camera_id,force_restart=True) for camera_id in camera_ids))
    return await asyncio.to_thread(get_group_storage_volume, group_id, _=None)


def _schedule_document(timezone_name: str, intervals: list[dict[str, object]]) -> dict[str, object]:
    return {"timezone": timezone_name, "intervals": intervals}


def effective_schedule_view(db: sqlite3.Connection, camera_id: str) -> dict[str, object]:
    policy = effective_policy(db, camera_id, datetime.now(timezone.utc))
    return {
        "effective_recording_mode": policy["mode"],
        "recording_policy_source": policy["source"],
        "schedule_timezone": policy["timezone"],
    }


@router.get("/api/camera-groups/{group_id}/schedule")
def get_group_schedule(
    group_id: str,
    _: CurrentUser,
) -> dict[str, object]:
    with connect() as db:
        if db.execute("SELECT 1 FROM camera_groups WHERE id=?", (group_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail="Camera group not found")
        row = db.execute("SELECT timezone_name,schedule_json,updated_at FROM recording_policy_overrides WHERE scope_type='group' AND scope_id=?", (group_id,)).fetchone()
    if row is None:
        return {"group_id": group_id, "configured": False, "timezone": "UTC", "intervals": []}
    return {"group_id": group_id, "configured": True, "timezone": row["timezone_name"], "intervals": json.loads(row["schedule_json"]), "updated_at": row["updated_at"]}


@router.put("/api/camera-groups/{group_id}/schedule")
async def update_group_schedule(
    group_id: str,
    payload: GroupScheduleRequest,
    request: Request,
    admin: Administrator,
) -> dict[str, object]:
    intervals = validate_schedule(payload.timezone, [item.model_dump() for item in payload.intervals])
    def save():
        with connect() as db:
            if db.execute("SELECT 1 FROM camera_groups WHERE id=?", (group_id,)).fetchone() is None:
                raise HTTPException(status_code=404, detail="Camera group not found")
            before = _schedule_of(db, "group", group_id)
            db.execute(
                "INSERT INTO recording_policy_overrides(scope_type,scope_id,timezone_name,schedule_json) VALUES('group',?,?,?) "
                "ON CONFLICT(scope_type,scope_id) DO UPDATE SET timezone_name=excluded.timezone_name,schedule_json=excluded.schedule_json,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')",
                (group_id, payload.timezone, json.dumps(intervals, separators=(",", ":"))),
            )
            _changed(db, admin, "schedule_changed", "camera_group", group_id, before, _schedule_of(db, "group", group_id))
            camera_ids = [row["id"] for row in db.execute("SELECT id FROM cameras WHERE group_id=?", (group_id,)).fetchall()]
        return camera_ids

    camera_ids = await asyncio.to_thread(save)
    await asyncio.gather(*(request.app.state.recorders.sync_camera(camera_id, force_restart=True) for camera_id in camera_ids))
    return {"group_id": group_id, "configured": True, **_schedule_document(payload.timezone, intervals)}


@router.delete("/api/camera-groups/{group_id}/schedule", status_code=status.HTTP_204_NO_CONTENT)
async def delete_group_schedule(
    group_id: str,
    request: Request,
    admin: Administrator,
) -> Response:
    def save():
        with connect() as db:
            if db.execute("SELECT 1 FROM camera_groups WHERE id=?", (group_id,)).fetchone() is None:
                raise HTTPException(status_code=404, detail="Camera group not found")
            before = _schedule_of(db, "group", group_id)
            db.execute("DELETE FROM recording_policy_overrides WHERE scope_type='group' AND scope_id=?", (group_id,))
            _changed(db, admin, "schedule_changed", "camera_group", group_id, before, None)
            camera_ids = [row["id"] for row in db.execute("SELECT id FROM cameras WHERE group_id=?", (group_id,)).fetchall()]
        return camera_ids

    camera_ids = await asyncio.to_thread(save)
    await asyncio.gather(*(request.app.state.recorders.sync_camera(camera_id, force_restart=True) for camera_id in camera_ids))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/api/cameras/{camera_id}/schedule")
def get_camera_schedule(
    camera_id: str,
    _: CurrentUser,
) -> dict[str, object]:
    with connect() as db:
        camera = db.execute("SELECT id,group_id FROM cameras WHERE id=?", (camera_id,)).fetchone()
        if camera is None:
            raise HTTPException(status_code=404, detail="Camera not found")
        local = db.execute("SELECT timezone_name,schedule_json FROM recording_policy_overrides WHERE scope_type='camera' AND scope_id=?", (camera_id,)).fetchone()
        inherited = None
        if local is None and camera["group_id"]:
            inherited = db.execute("SELECT timezone_name,schedule_json FROM recording_policy_overrides WHERE scope_type='group' AND scope_id=?", (camera["group_id"],)).fetchone()
        source = "camera" if local else "group" if inherited else "camera"
        row = local or inherited
        policy = effective_policy(db, camera_id, datetime.now(timezone.utc))
    return {
        "camera_id": camera_id,
        "inherits_group": local is None and bool(camera["group_id"]),
        "source": source,
        "configured": row is not None,
        "timezone": row["timezone_name"] if row else "UTC",
        "intervals": json.loads(row["schedule_json"]) if row else [],
        "effective_recording_mode": policy["mode"],
    }


@router.put("/api/cameras/{camera_id}/schedule")
async def update_camera_schedule(
    camera_id: str,
    payload: CameraScheduleRequest,
    request: Request,
    admin: Administrator,
) -> dict[str, object]:
    if payload.inherit_group:
        intervals = []
    else:
        intervals = validate_schedule(payload.timezone, [item.model_dump() for item in payload.intervals])
    def save():
        with connect() as db:
            if db.execute("SELECT 1 FROM cameras WHERE id=?", (camera_id,)).fetchone() is None:
                raise HTTPException(status_code=404, detail="Camera not found")
            before = _schedule_of(db, "camera", camera_id)
            if payload.inherit_group:
                db.execute("DELETE FROM recording_policy_overrides WHERE scope_type='camera' AND scope_id=?", (camera_id,))
            else:
                db.execute(
                    "INSERT INTO recording_policy_overrides(scope_type,scope_id,timezone_name,schedule_json) VALUES('camera',?,?,?) "
                    "ON CONFLICT(scope_type,scope_id) DO UPDATE SET timezone_name=excluded.timezone_name,schedule_json=excluded.schedule_json,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')",
                    (camera_id, payload.timezone, json.dumps(intervals, separators=(",", ":"))),
                )
            _changed(db, admin, "schedule_changed", "camera", camera_id, before, _schedule_of(db, "camera", camera_id))

    await asyncio.to_thread(save)
    await request.app.state.recorders.sync_camera(camera_id, force_restart=True)
    return await asyncio.to_thread(get_camera_schedule, camera_id, _=None)


@router.delete("/api/cameras/{camera_id}/schedule", status_code=status.HTTP_204_NO_CONTENT)
async def delete_camera_schedule(
    camera_id: str,
    request: Request,
    admin: Administrator,
) -> Response:
    def save():
        with connect() as db:
            if db.execute("SELECT 1 FROM cameras WHERE id=?", (camera_id,)).fetchone() is None:
                raise HTTPException(status_code=404, detail="Camera not found")
            before = _schedule_of(db, "camera", camera_id)
            db.execute("DELETE FROM recording_policy_overrides WHERE scope_type='camera' AND scope_id=?", (camera_id,))
            _changed(db, admin, "schedule_changed", "camera", camera_id, before, None)

    await asyncio.to_thread(save)
    await request.app.state.recorders.sync_camera(camera_id, force_restart=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
