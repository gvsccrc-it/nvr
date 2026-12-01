"""Background export jobs, downloads and evidence verification."""
from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator, Callable, Literal

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field, model_validator

from app.principal import Administrator, CurrentUser, requires_scope
from app.audit import record
from app import exports as export_rules
from app.store import connect
from app.retention import acquire_playback, release_playback
from app import dewarp, footage_chain, viewing_audit
from app import copies_budget, package_checks, queue_turns
from app.evidence_package import MAX_VERIFY_PACKAGE_BYTES, verify_evidence_file
from app.exports import create_export_record, export_output_path, get_export, list_exports, request_cancel, _job_view, MAX_EXPORT_CAMERAS, MAX_EXPORT_WINDOW
from app.audit import record as audit_record

router = APIRouter()


def _visible_export(row, user):
    """An export of cameras this person may all see; any other is indistinguishable from one that does not exist."""
    if row is not None and not user.access.unrestricted and not all(user.access.can_see(camera_id) for camera_id in json.loads(row["camera_ids_json"])):
        return None
    return row


def _export_for(job_id: str, user):
    row = _visible_export(get_export(job_id, int(user["id"]), user["role"] == "administrator"), user)
    if row is None:
        raise HTTPException(status_code=404, detail="Export job not found")
    return row


class DewarpExport(BaseModel):
    """The dewarped view to render for one fisheye camera: the same geometry and the same pan, tilt and field of view as in Live."""
    mode: Literal["view", "panorama", "double_panorama"] = "view"
    pan: float = Field(default=0, ge=-180, le=180)
    tilt: float = Field(default=-90, ge=-90, le=90)
    fov: float = Field(default=90, ge=dewarp.MIN_VIEW_FOV, le=dewarp.MAX_VIEW_FOV)


class ExportRequest(BaseModel):
    camera_ids: list[str] = Field(min_length=1, max_length=MAX_EXPORT_CAMERAS)
    start: datetime
    end: datetime
    output_modes: list[Literal["individual", "grid"]] = Field(default_factory=lambda: ["individual", "grid"], min_length=1, max_length=2)
    tile_camera_ids: list[str | None] = Field(default_factory=list, max_length=16)
    grid_resolution: Literal["1080p", "4k"] = "1080p"
    include_audio: bool = False
    audio_camera_id: str | None = None
    redaction_review_id: str | None = Field(default=None, max_length=64)
    # A fisheye camera's individual file can be rendered as a dewarped view (the same geometry as Live) instead of the raw circle.
    dewarp: dict[str, DewarpExport] = Field(default_factory=dict, max_length=MAX_EXPORT_CAMERAS)

    @model_validator(mode="after")
    def validate_interval(self) -> "ExportRequest":
        if len(set(self.camera_ids)) != len(self.camera_ids):
            raise ValueError("Choose each camera only once")
        if len(set(self.output_modes)) != len(self.output_modes):
            raise ValueError("Choose each export output only once")
        if self.include_audio and self.audio_camera_id is not None and self.audio_camera_id not in self.camera_ids:
            raise ValueError("Audio source must be one of the selected cameras")
        if self.audio_camera_id is not None and (not self.include_audio or "grid" not in self.output_modes):
            raise ValueError("A grid audio source requires audio and a synchronized grid output")
        if self.include_audio and "grid" in self.output_modes and not self.audio_camera_id:
            raise ValueError("Choose one selected camera as the grid audio source")
        if self.tile_camera_ids and (len(self.tile_camera_ids) not in {1, 4, 9, 16} or
                len([item for item in self.tile_camera_ids if item is not None]) != len(set(item for item in self.tile_camera_ids if item is not None)) or
                set(item for item in self.tile_camera_ids if item is not None) != set(self.camera_ids)):
            raise ValueError("Grid tiles must include each selected camera exactly once")
        if self.redaction_review_id and self.output_modes != ["individual"]:
            raise ValueError("Redacted exports contain individual camera files only")
        if self.dewarp:
            if not set(self.dewarp) <= set(self.camera_ids):
                raise ValueError("A dewarped view names a camera that is not in the export")
            if "individual" not in self.output_modes:
                raise ValueError("A dewarped view is rendered in the individual camera file: include the individual output")
            if self.redaction_review_id:
                raise ValueError("Redaction marks regions of the raw picture: choose redaction or a dewarped view, not both")
        if self.start.tzinfo is None or self.end.tzinfo is None or self.end <= self.start:
            raise ValueError("Export interval must include timezone-aware start and end times")
        if self.end - self.start > MAX_EXPORT_WINDOW:
            raise ValueError("Exports are limited to 24 hours per job")
        return self


class ExportStorageSettings(BaseModel):
    # How long a finished export's package is kept: 7 days unless an administrator chooses otherwise, at most 30 (#362).
    retention_days: int = Field(ge=1, le=export_rules.MAX_EXPORT_RETENTION_DAYS)


def _export_storage() -> dict[str, object]:
    with connect() as db:
        days = export_rules.retention_days(db)
    return {**copies_budget.view(), "retention_days": days, "max_retention_days": export_rules.MAX_EXPORT_RETENTION_DAYS}


@router.get("/api/export-storage")
def get_export_storage(_: Administrator) -> dict[str, object]:
    """How much of the recordings disk exports, case packages and playback copies use, against their shared budget, and how long exports are kept."""
    return _export_storage()


@router.put("/api/export-storage")
def put_export_storage(payload: ExportStorageSettings, admin: Administrator) -> dict[str, object]:
    with connect() as db:
        before = export_rules.retention_days(db)
        db.execute("UPDATE export_settings SET retention_days=?,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE singleton_id=1", (payload.retention_days,))
        record(db, admin.id, "export_retention_changed", "export_settings", "1", before=before, after=payload.retention_days)
    return _export_storage()


@router.get("/api/exports")
@requires_scope("export")
def get_exports(user: CurrentUser) -> dict[str, object]:
    # Filtered before the page is cut, so exports of hidden cameras cannot push a person's own off it.
    jobs = list_exports(int(user["id"]), user["role"] == "administrator", limit=50 if user.access.unrestricted else 1000)
    return {"exports": [job for job in jobs if all(user.access.can_see(camera_id) for camera_id in job["camera_ids"])][:50]}


@router.get("/api/exports/limits")
@requires_scope("export")
def get_export_limits(user: CurrentUser) -> dict[str, object]:
    """The queue's limits as they apply to this person, for the export page (#504). Before /api/exports/{job_id}, which would take "limits" as an id."""
    limits = queue_turns.export_limits()
    with connect() as db:
        active = db.execute("SELECT COUNT(*) FROM exports WHERE requested_by=? AND status IN ('queued','running')", (int(user["id"]),)).fetchone()[0]
    return {"places": limits["places"], "kept_for_case_packages": limits["kept_for_case_packages"], "job_hours": limits["job_hours"],
            "each": limits["each_administrator"] if user["role"] == "administrator" else limits["each"], "active": active}


@router.post("/api/exports", status_code=status.HTTP_202_ACCEPTED)
@requires_scope("export")
async def create_export(
    payload: ExportRequest,
    request: Request,
    user: CurrentUser,
) -> dict[str, object]:
    start, end = payload.start.astimezone(timezone.utc), payload.end.astimezone(timezone.utc)
    # A camera this person may not see goes down exactly the path of one that does not exist, whatever the queue's state.
    unknown = {camera_id: f"hidden-{uuid.uuid4()}" for camera_id in payload.camera_ids if not user.access.can_see(camera_id)}

    def swap(camera_id: str) -> str:
        return unknown.get(camera_id, camera_id)

    return await _submit(request, user, lambda: create_export_record(
        int(user["id"]), [swap(camera_id) for camera_id in payload.camera_ids], start, end, payload.output_modes,
        [None if camera_id is None else swap(camera_id) for camera_id in payload.tile_camera_ids],
        payload.grid_resolution, payload.include_audio, swap(payload.audio_camera_id) if payload.audio_camera_id else None,
        redaction_review_id=payload.redaction_review_id,
        dewarp={swap(camera_id): view.model_dump() for camera_id, view in payload.dewarp.items()}))


async def _submit(request: Request, user: dict, create: Callable[[], str]) -> dict[str, object]:
    """Validate and record a job, then hand it to the export worker. The database work runs in a thread; the hand-over needs the event loop (#354)."""
    try:
        job_id = await asyncio.to_thread(create)
    except LookupError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except copies_budget.BudgetFull as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    except OverflowError as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": str(getattr(exc, "retry_after", 60))}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        request.app.state.exports.enqueue(job_id)
    except (AttributeError, RuntimeError) as exc:
        def failed() -> None:
            with connect() as db:
                db.execute("UPDATE exports SET status='failed',error=?,completed_at=?,updated_at=? WHERE id=?", ("Export worker is unavailable", datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat(), job_id))
                audit_record(db, int(user["id"]), "export_failed", "export", job_id, reason="worker_unavailable")

        await asyncio.to_thread(failed)
        raise HTTPException(status_code=503, detail="Export worker is unavailable") from exc
    return await asyncio.to_thread(lambda: _job_view(get_export(job_id, int(user["id"]))))


@router.post("/api/exports/{job_id}/retry", status_code=status.HTTP_202_ACCEPTED)
@requires_scope("export")
async def retry_export(job_id: str, request: Request, user: CurrentUser) -> dict[str, object]:
    """Repeat a finished-unsuccessfully job as a new attempt; the original stays as it was."""
    row = await asyncio.to_thread(_export_for, job_id, user)
    if row["status"] not in {"failed", "cancelled"}:
        raise HTTPException(status_code=409, detail="Only failed or canceled exports can be retried")
    original = _job_view(row)
    return await _submit(request, user, lambda: create_export_record(
        int(user["id"]), original["camera_ids"],
        datetime.fromisoformat(original["start"]).astimezone(timezone.utc), datetime.fromisoformat(original["end"]).astimezone(timezone.utc),
        original["output_modes"], original["tile_camera_ids"], original["grid_resolution"], original["include_audio"],
        original["audio_camera_id"], retry_of=job_id, redaction_review_id=original["redaction_review_id"], dewarp=original["dewarp"], dewarp_lenses=original["dewarp_lenses"]))


@router.get("/api/exports/{job_id}")
@requires_scope("export")
def get_export_status(job_id: str, user: CurrentUser) -> dict[str, object]:
    row = _export_for(job_id, user)
    return _job_view(row)


@router.post("/api/exports/{job_id}/cancel")
@requires_scope("export")
async def cancel_export(job_id: str, request: Request, user: CurrentUser) -> dict[str, object]:
    def ask() -> str:
        _export_for(job_id, user)
        try:
            return request_cancel(job_id, int(user["id"]), user["role"] == "administrator")
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    if await asyncio.to_thread(ask) == "cancel_requested":
        await request.app.state.exports.cancel(job_id)
    return await asyncio.to_thread(lambda: _job_view(get_export(job_id, int(user["id"]), user["role"] == "administrator")))


@router.get("/api/exports/{job_id}/download")
@requires_scope("export")
def download_export(job_id: str, user: CurrentUser) -> FileResponse:
    row = _export_for(job_id, user)
    if row["status"] == "completed" and row["expires_at"] and datetime.now(timezone.utc) >= datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00")):
        from app.exports import expire_exports
        expire_exports()
        raise HTTPException(status_code=410, detail="Evidence package expired after seven days")
    try:
        path = export_output_path(row)
    except FileNotFoundError as exc:
        status_code = 410 if row["status"] == "completed" else 409
        raise HTTPException(status_code=status_code, detail="Evidence package is unavailable" if status_code == 410 else str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=410, detail="Export file is unavailable") from exc
    if not path.is_file():
        raise HTTPException(status_code=410, detail="Export file is unavailable")
    # A package made before a camera's privacy masks were set or changed carries footage they now hide.
    with connect() as db:
        for camera_id in json.loads(row["camera_ids_json"]):
            masks = db.execute("SELECT zones_json,updated_at FROM privacy_masks WHERE camera_id=?", (camera_id,)).fetchone()
            if masks and json.loads(masks["zones_json"]) and masks["updated_at"] > row["created_at"]:
                raise HTTPException(status_code=409, detail="This export was made before the camera's current privacy masks; export again to download it masked")
    acquire_playback(path)
    # A resumed or ranged download is one download.
    viewing_audit.safely(viewing_audit.record_events, int(user["id"]), json.loads(row["camera_ids_json"]), "download", job_id, timedelta(minutes=10))
    return FileResponse(path, media_type="application/zip", filename=f"nvr-export-{job_id}.zip", background=BackgroundTask(release_playback, path))


@asynccontextmanager
async def received_package(request: Request, too_large: str) -> AsyncIterator[tuple[Path, str]]:
    """The uploaded package as a temporary file and its SHA-256, written as it arrives and removed afterwards whatever happens.

    It used to be collected in memory, copied, and each file in it read whole: three times the upload at the peak, about 6 GiB in the web
    worker for a package near the limit (#359). The file goes on the recordings volume, not on the system disk, in a folder of its own that
    the exports' budget does not count (#503). At most ``package_checks.MAX_UPLOADS`` checks run at once (429 past that), and an upload that
    would take the volume below its headroom is refused part-way (507) and its file removed."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_VERIFY_PACKAGE_BYTES:
        raise HTTPException(status_code=413, detail=too_large)
    try:
        slot = package_checks.Slot().__enter__()
    except package_checks.Busy as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "30"}) from exc
    path: Path | None = None
    try:
        folder = package_checks.directory()
        await run_in_threadpool(folder.mkdir, parents=True, exist_ok=True)
        try:
            if declared and declared.isdigit():
                await run_in_threadpool(package_checks.ensure_room, folder, int(declared))
            handle = await run_in_threadpool(lambda: tempfile.NamedTemporaryFile(dir=folder, prefix="upload-", suffix=".zip", delete=False))
            path = Path(handle.name)
            digest, size, checked = hashlib.sha256(), 0, 0
            try:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_VERIFY_PACKAGE_BYTES:
                        raise HTTPException(status_code=413, detail=too_large)
                    if size - checked >= package_checks.ROOM_CHECK_EVERY:  # What has arrived since the last look, before it is written
                        await run_in_threadpool(package_checks.ensure_room, folder, size - checked)
                        checked = size
                    digest.update(chunk)
                    await run_in_threadpool(handle.write, chunk)
            finally:
                await run_in_threadpool(handle.close)
        except package_checks.NoRoom as exc:
            raise HTTPException(status_code=507, detail=str(exc)) from exc
        try:
            yield path, digest.hexdigest()
        except package_checks.NoRoom as exc:  # A case package's clips are copied beside the upload to be opened
            raise HTTPException(status_code=507, detail=str(exc)) from exc
    finally:
        if path is not None:
            await run_in_threadpool(path.unlink, missing_ok=True)
        slot.__exit__(None, None, None)


@router.post("/api/exports/{job_id}/verify")
@requires_scope("export")
async def verify_export_evidence(job_id: str, request: Request, user: CurrentUser) -> dict[str, object]:
    """Check manifest checksums against uploaded package bytes; media probing is separate."""
    row = await asyncio.to_thread(_export_for, job_id, user)
    if row["status"] != "completed":
        raise HTTPException(status_code=409, detail="Evidence package is not ready")
    async with received_package(request, "Evidence package exceeds the verification size limit") as (path, uploaded_sha256):
        result = await run_in_threadpool(lambda: verify_evidence_file(path, job_id, footage_chain.public_key()))
    # What a package says about itself is only as good as the package: its bytes are compared with the file this NVR issued (#363).
    issued = row["package_sha256"]
    result["issued_hash_recorded"] = bool(issued)
    result["matches_issued_package"] = (uploaded_sha256 == issued) if issued else None
    # The job knows which cameras its package was signed for, so a stripped or downgraded chain.json fails.
    expected = (json.loads(row["metadata_json"]) if row["metadata_json"] else {}).get("signed_footage", {})
    chain = result.get("chain")
    still_signed = {camera["camera_id"] for camera in chain["cameras"] if camera["status"] == "valid"} if chain else set()
    unsigned = sorted(camera_id for camera_id, state in expected.items() if state == "signed" and camera_id not in still_signed)
    if unsigned and (chain is None or chain["valid"]):
        result["chain"] = {**(chain or {"cameras": []}), "valid": False, "error": f"cameras {unsigned} were signed when exported, but are not signed in this chain.json"}
    valid = result["checksums_valid"] and (result.get("chain") is None or result["chain"]["valid"]) and result["matches_issued_package"] is not False
    action = "evidence_verified" if valid else "evidence_verification_failed"
    def note():
        with connect() as db:
            audit_record(db, int(user["id"]), action, "export", job_id, outcome="valid" if valid else "invalid", file_count=len(result["files"]), chain=None if result.get("chain") is None else ("valid" if result["chain"]["valid"] else "invalid"), issued_package="not_recorded" if not issued else "matches" if result["matches_issued_package"] else "differs")

    await asyncio.to_thread(note)
    origin = ("This is the package this NVR issued, byte for byte. " if result["matches_issued_package"] else
              "This is NOT the package this NVR issued: its bytes differ, whatever its own list of checksums says. " if result["matches_issued_package"] is False else
              "This export was made before the NVR kept the hash of what it issued, so the package can only be checked against its own list. ")
    return {**result, "media_validation": "not_performed", "authenticity": origin + "The checksums inside a package are unsigned: on their own they detect accidental or later byte changes but do not prove package origin, creation time, or camera timestamp accuracy. "
                                                                "The signed chain (chain.json) shows the source recordings match what this NVR hashed when they were written, if signed_by_this_installation is true."}
