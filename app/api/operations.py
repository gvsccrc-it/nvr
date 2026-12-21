"""Administrator system status and opt-in support diagnostics."""
from __future__ import annotations

import os
import json

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from app.version import APP_VERSION
from app.workers import liveness, supervised
from app.principal import Administrator
from app.store import connect, database_path
from app import acceleration, data_disk, db_size, diagnostics, housekeeping, self_test

router = APIRouter()


class DiagnosticCaptureRequest(BaseModel):
    enabled: bool
    hours: int = Field(default=4, ge=1, le=24)


def _live(request: Request) -> dict[str, int]:
    """Live video being served from this process: streams and viewers, and the re-encodes running, H.265 conversions and masked streams
    together, with how many of them are masked (#488). One that is closing after its last viewer left still uses the processor, so it is
    counted."""
    from app.live_places import live_counts, transcode_counts
    from app.viewing import MAX_LIVE_TRANSCODES
    hub = getattr(request.app.state, "live_hub", None)
    viewers, listeners = live_counts()
    conversions, converted = transcode_counts(hub)
    masked = sum(1 for stream in hub.conversions() if stream.video_filter is not None) if hub is not None else 0
    return {"viewers": viewers, "audio_listeners": listeners, "conversions": conversions, "masked_conversions": masked, "conversion_limit": MAX_LIVE_TRANSCODES,
            "converted_viewers": converted}


@router.get("/api/system/status")
def system_status(request: Request, user: Administrator) -> dict[str, object]:
    db_path = database_path()
    with connect() as db:
        admin_count = db.execute("SELECT COUNT(*) FROM users WHERE role='administrator'").fetchone()[0]
        camera_count = db.execute("SELECT COUNT(*) FROM cameras").fetchone()[0]
        archived_count = db.execute("SELECT COUNT(*) FROM cameras WHERE archived_at IS NOT NULL").fetchone()[0]
    try:
        disk = os.statvfs(db_path.parent)
        storage = {"available_bytes": disk.f_bavail * disk.f_frsize, "total_bytes": disk.f_blocks * disk.f_frsize}
    except OSError:
        storage = {"available_bytes": None, "total_bytes": None}
    workers = liveness.report(supervised())
    return {
        "application": "Workplace NVR",
        "version": APP_VERSION,
        "application_status": "healthy" if all(worker["alive"] for worker in workers) else "degraded",
        "workers": workers,
        "database": "connected",
        "configured_administrators": admin_count,
        "configured_cameras": camera_count,
        "archived_cameras": archived_count,  # Counted in configured_cameras: the page read "34 cameras" where 11 were in use (#741)
        "storage": storage,
        "database_size": db_size.report(),
        "data_disk": data_disk.report(),
        "housekeeping": {"failing": housekeeping.failing()},  # The recorder's retention, pruning and disk checks whose last pass failed (#651)
        "self_test": self_test.latest(),
        "acceleration": acceleration.current(),
        "live": _live(request),
    }


@router.get("/api/diagnostics/status")
def diagnostics_status(_: Administrator) -> dict[str, object]:
    return diagnostics.capture_status()


@router.post("/api/diagnostics/capture")
def diagnostics_capture(
    payload: DiagnosticCaptureRequest,
    _: Administrator,
) -> dict[str, object]:
    return diagnostics.set_capture(payload.enabled, payload.hours)


@router.get("/api/diagnostics/bundle")
def diagnostics_bundle(_: Administrator) -> Response:
    return Response(
        content=json.dumps(diagnostics.bundle(), indent=2),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="nvr-diagnostics.json"', "Cache-Control": "no-store"},
    )
