from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from . import env_numbers, headroom, volume_marker
from .recording import recordings_path
from .store import connect

VOLUME_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")


def configured_volumes() -> dict[str, str]:
    raw = os.environ.get("NVR_STORAGE_VOLUMES", "")
    values = {"default": ""} if not raw else json.loads(raw)
    if not isinstance(values, dict) or "default" not in values:
        raise ValueError("NVR_STORAGE_VOLUMES must be a JSON object containing a default volume")
    cleaned: dict[str, str] = {}
    for name, relative in values.items():
        if not isinstance(name, str) or not VOLUME_NAME_RE.fullmatch(name) or not isinstance(relative, str):
            raise ValueError("Invalid storage volume name or path")
        path = Path(relative)
        if path.is_absolute() or any(part in {"..", "."} for part in path.parts):
            raise ValueError("Storage volume paths must stay within NVR_RECORDINGS_PATH")
        cleaned[name] = path.as_posix().strip(".")
    return cleaned


def refresh_registry(db=None) -> None:
    volumes = configured_volumes()
    if db is not None:
        for name, relative in volumes.items():
            db.execute("INSERT INTO storage_volumes(id,relative_path) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET relative_path=excluded.relative_path", (name,relative))
        return
    with connect() as conn:
        refresh_registry(conn)


def volume_path(volume_id: str) -> Path:
    volumes = configured_volumes()
    if volume_id not in volumes:
        raise OSError("Storage volume is not configured")
    root = recordings_path()
    path = (root / volumes[volume_id]).resolve()
    if path != root and root not in path.parents:
        raise OSError("Storage volume path escapes the recordings root")
    return path


def camera_recordings_dir(camera_id: str) -> Path:
    with connect() as db:
        row = db.execute("SELECT g.storage_volume_id FROM cameras c LEFT JOIN camera_groups g ON g.id=c.group_id WHERE c.id=?", (camera_id,)).fetchone()
    volume_id = row["storage_volume_id"] if row and row["storage_volume_id"] else "default"
    path = volume_path(volume_id)
    if volume_id == "default" and not path.exists():
        path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise OSError("Assigned recording volume is missing")
    if volume_id != "default" and not os.path.ismount(path):
        raise OSError("Assigned recording volume is not mounted")
    found = volume_marker.state(volume_id, path)
    if found != volume_marker.PRESENT:  # An empty folder where the disk should be: recording into it would fill the disk underneath (#479)
        raise OSError(f"Recording volume {volume_id} cannot be used: {volume_marker.explain(found)}")
    return path / camera_id


class StorageUnavailable(OSError):
    """The storage a segment is on cannot be reached right now (a volume that is not mounted, a local cold tier that is not there). Its footage is
    not gone: nothing that removes footage may treat it as already removed (#338)."""


def _hot_file_path(relative_path: str) -> Path:
    """Where a segment's file is on the hot storage: the path, checked to be inside a configured and available volume."""
    root=recordings_path()
    candidate=(root/relative_path).resolve()
    if root not in candidate.parents:
        raise OSError("Recorded file path escapes the recordings root")
    volumes=configured_volumes()
    matches=[]
    for name,relative in volumes.items():
        base=(root/relative).resolve()
        if candidate==base or base in candidate.parents:
            matches.append((len(base.parts),name,base))
    if not matches:
        raise OSError("Recorded file does not belong to a configured storage volume")
    _,name,base=max(matches)
    if name!="default" and (not base.is_dir() or not os.path.ismount(base)):
        raise StorageUnavailable("Recorded file storage volume is unavailable")
    if not volume_marker.verified(name, base):  # The default volume too: its folder exists even when its disk is not mounted (#479)
        raise StorageUnavailable("Recorded file storage volume is unavailable")
    return candidate


def recording_file_path(relative_path: str) -> Path:
    """The file to read for a segment, wherever the segment is: on the hot storage, on a local cold tier, or fetched from an object store into the read-through cache."""
    from . import tiering

    try:
        hot=_hot_file_path(relative_path)
    except OSError as error:
        cold=tiering.cold_path(relative_path)  # Footage that has moved does not need its hot volume
        if cold is None:
            raise error
        return cold
    if hot.is_file():
        return hot
    cold=tiering.cold_path(relative_path)
    return cold if cold is not None else hot


def fetch_cold_sources(camera_ids, start, end) -> dict[str, Path]:
    """Bring the footage of these cameras in [start, end) that has moved to a cold tier within reach, before a caller takes the database's write
    lock to lease it.

    Leasing sources is done under the write lock, so retention cannot remove a file between choosing it and leasing it. Finding a cold source's
    file downloads it from a bucket tier, and an hour of cold footage is sixty downloads: done under the lock, no process could write for as
    long as they took, every worker's heartbeat failed and the export failed anyway (#358). Fetched here first, the files are in the cache when
    the lock is taken, which then only checks and leases them. An error (an unreachable bucket) is raised here, with no lock held.

    Returns where each one was found, by its relative path, so the caller need not look again under the lock: finding a cold file takes two
    database connections, and for 5,000 of them that was 18 s under the lock, longer than any other writer waits (#506)."""
    with connect() as db:
        paths = [row[0] for camera_id in camera_ids for row in db.execute(
            "SELECT relative_path FROM recording_segments WHERE camera_id=? AND starts_at<? AND ends_at>? AND unavailable_at IS NULL AND tier_id IS NOT NULL ORDER BY starts_at",
            (camera_id, end.isoformat(), start.isoformat()))]
    return {relative_path: recording_file_path(relative_path) for relative_path in paths}


def segment_available(relative_path: str) -> bool:
    """Whether a segment's footage exists, without fetching it from an object store to find out."""
    from . import tiering

    try:
        if _hot_file_path(relative_path).is_file():
            return True
    except OSError:
        pass
    return tiering.segment_present(relative_path)


def remove_segment_files(rows) -> bool:
    """Delete the files of segments wherever they are on this machine (hot file, local cold file, cached copy): False, and nothing deleted, while any is being played.

    A segment's copy in an object store is not here: once its row is gone the caller passes the rows to ``tiering.discard_objects``.

    Raises ``StorageUnavailable``, and deletes nothing, when a segment's storage cannot be reached: "no file found" on a disk that is not mounted
    is not "already deleted", and the caller must keep the segment's row (#338)."""
    from . import tiering
    from .retention import unlink_many_if_unleased

    paths: list[Path] = []
    for row in rows:
        try:
            hot=_hot_file_path(row["relative_path"])
        except StorageUnavailable:
            if not row["tier_id"]:
                raise  # Its only copy is on the volume that is not there
            hot=None  # It has moved to a cold tier; that copy is looked for below
        except OSError:
            hot=None
        paths.extend(tiering.local_files(row, hot))
    removed = unlink_many_if_unleased(paths)
    if removed:
        from .privacy import forget_copies

        forget_copies(paths)  # A masked or converted copy does not outlive its footage (#362)
    return removed


def _probe_writable(path: Path) -> tuple[bool, float | None]:
    if not path.is_dir() or not os.access(path, os.W_OK):
        return False, None
    started = time.monotonic()
    try:
        with tempfile.NamedTemporaryFile(prefix=".nvr-write-check-", dir=path, delete=True) as probe:
            probe.write(b"nvr")
            probe.flush()
            os.fsync(probe.fileno())
    except OSError:
        return False, None
    return True, round((time.monotonic() - started) * 1000, 1)


_probes: dict[str, tuple[float, tuple[bool, float | None]]] = {}
PROBE_REUSE_SECONDS = 60.0


def _probe_cached(path: Path, max_age: float) -> tuple[bool, float | None]:
    """The write test of a volume, reusing one younger than ``max_age`` seconds. The recorder's own loop asks for a fresh one every time."""
    key = str(path)
    found = _probes.get(key)
    if max_age > 0 and found is not None and time.monotonic() - found[0] < max_age:
        return found[1]
    result = _probe_writable(path)
    _probes[key] = (time.monotonic(), result)
    return result


PRESSURE_MINUTES = 15  # "Pressure" is less than this much recording left, at the rate the volume is being written
RATE_WINDOW_MINUTES = 10


def pressure_threshold(db, camera_ids: list[str], configured: int, now=None) -> int:
    """The free space below which a volume is under pressure: the configured reserve, or ``PRESSURE_MINUTES`` of recording at the rate its
    cameras have been writing, whichever is more. A fixed 1 GiB is ten seconds' warning at 200 cameras (#491). A reserve of 0 turns the
    warning off, as it always did."""
    from datetime import datetime, timedelta, timezone

    if configured <= 0 or not camera_ids:
        return max(0, configured)
    since = ((now or datetime.now(timezone.utc)) - timedelta(minutes=RATE_WINDOW_MINUTES)).isoformat()
    written = 0
    for start in range(0, len(camera_ids), 500):
        part = camera_ids[start:start + 500]
        written += db.execute(f"SELECT COALESCE(SUM(size_bytes),0) FROM recording_segments WHERE camera_id IN ({','.join('?' * len(part))}) AND starts_at>=?", (*part, since)).fetchone()[0]
    return max(configured, int(written / RATE_WINDOW_MINUTES * PRESSURE_MINUTES))


def storage_status(max_age: float = 0.0) -> dict[str, object]:
    """Every volume's state. A write test (create, write and fsync a file) is part of it; ``max_age`` lets a caller that only displays the
    result reuse a test that recent instead of repeating it on each request or scrape (#280). The default is a fresh test."""
    volumes = configured_volumes()
    with connect() as db:
        cameras = db.execute("SELECT c.id,c.name,c.recording_status,c.last_error,c.archived_at,g.storage_volume_id FROM cameras c LEFT JOIN camera_groups g ON g.id=c.group_id").fetchall()
    result=[]
    devices: dict[str, int]={}  # The disk under each volume that is there, to say which volumes share one
    minimum_free=env_numbers.whole_number("NVR_STORAGE_PRESSURE_FREE_BYTES", 1 << 30, 0, 1 << 40)
    for name, relative in volumes.items():
        try:
            path=volume_path(name)
            exists=path.is_dir()
            writable,write_latency=_probe_cached(path,max_age) if exists else (False,None)
            usage=shutil.disk_usage(path) if exists else None
            free=usage.free if usage else None
            capacity=usage.total if usage else None
            mount_expected=bool(relative)
            mounted=exists and (os.path.ismount(path) if mount_expected else True)
            marker=volume_marker.state(name,path) if exists and mounted else volume_marker.PRESENT
            with connect() as db:
                pressure_below=pressure_threshold(db,[camera["id"] for camera in cameras if (camera["storage_volume_id"] or "default")==name],minimum_free)
            state="missing" if not exists or not mounted else "wrong_disk" if marker==volume_marker.WRONG_DISK else "disk_not_mounted" if marker==volume_marker.UNMARKED else "read_only" if not writable else "slow" if write_latency is not None and write_latency>250 else "pressure" if free is not None and free<pressure_below else "healthy"
            if state=="missing":
                # A folder that is there while its disk is not mounted sits on another disk: its numbers were that disk's, so a missing
                # volume showed the default volume's free space and a headroom "kept" (#732)
                free=None; capacity=None
            else:
                devices[name]=os.stat(path).st_dev
        except (OSError,ValueError):
            path=recordings_path()/relative
            exists=path.is_dir(); mounted=False; writable=False; write_latency=None; free=None; capacity=None; state="unavailable"; pressure_below=minimum_free
        assigned=[dict(id=camera["id"],name=camera["name"],recording_status=camera["recording_status"],last_error=camera["last_error"],archived=bool(camera["archived_at"])) for camera in cameras if (camera["storage_volume_id"] or "default")==name]
        at_risk=state in {"pressure","missing","read_only","unavailable","slow","wrong_disk","disk_not_mounted"} and bool(assigned)
        with connect() as db:
            headroom_status=headroom.status(db,name,capacity,free,volumes)
        result.append({"id":name,"headroom":headroom_status,"relative_path":relative,"exists":exists,"mounted":mounted,"writable":writable,"write_latency_ms":write_latency,"capacity_bytes":capacity,"free_bytes":free,"pressure_below_bytes":pressure_below,"state":state,"retention_at_risk":at_risk,"cameras":assigned})
    for volume in result:
        # Two volumes on one disk report the same free space: it is one amount of room, not two (#732)
        volume["shares_disk_with"]=sorted(other for other, device in devices.items() if other!=volume["id"] and devices.get(volume["id"])==device)
    unconfigured={camera["storage_volume_id"] for camera in cameras if camera["storage_volume_id"] and camera["storage_volume_id"] not in volumes}
    for name in sorted(unconfigured):
        assigned=[dict(id=camera["id"],name=camera["name"],recording_status=camera["recording_status"],last_error=camera["last_error"],archived=bool(camera["archived_at"])) for camera in cameras if camera["storage_volume_id"]==name]
        result.append({"id":name,"relative_path":None,"exists":False,"mounted":False,"writable":False,"write_latency_ms":None,"capacity_bytes":None,"free_bytes":None,"state":"unconfigured","retention_at_risk":bool(assigned),"cameras":assigned})
    return {"volumes":result,"minimum_free_bytes":minimum_free}


def assign_group_volume(group_id: str, volume_id: str | None) -> None:
    volumes=configured_volumes()
    if volume_id is not None and volume_id not in volumes:
        raise ValueError("Storage volume is not configured")
    refresh_registry()
    with connect() as db:
        if db.execute("SELECT 1 FROM camera_groups WHERE id=?",(group_id,)).fetchone() is None:
            raise LookupError("Camera group not found")
        db.execute("UPDATE camera_groups SET storage_volume_id=? WHERE id=?",(volume_id,group_id))
