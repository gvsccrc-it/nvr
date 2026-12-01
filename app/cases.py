"""Case files (#129): everything about one incident, held and exported together.

A case has an owner, members and a status. People other than its members and administrators cannot tell it exists. Its items are clips (a
camera and a time range), marks, notes, alarms, saved searches and exports. The footage of every clip is held (``recording_holds`` rows
that carry the case's id) while the case is open, so the existing hold rules keep it from being deleted; removing a clip, or closing the
case after a confirmation, releases only the holds this case placed. Items on a camera a person may not see are not shown to them. Every
opening and change is recorded in ``case_audit``.

One evidence package covers the whole case: an export of each clip (with its own manifest and signed chain), the notes, the audit and a
manifest of the lot, which verifies offline. Packages are built by the exporter's poll loop (``advance_packages``) so a long export
does not depend on a browser staying open.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import access as access_rules, viewing_audit
from .footage_chain import file_sha256
from .storage import segment_available
from .store import connect
from app.clock import now as _now, parse as _parse
from .audit import record as audit_record

MAX_TITLE = 200
MAX_TEXT = 5000
MAX_CLIP = timedelta(hours=24)
MAX_ITEMS = 500
MAX_SEARCH_TRACKS = 200
MAX_OPEN_CASES = 25  # For each person: holding footage is not free
MAX_PACKAGES = 5  # For each case
PACKAGE_TIMEOUT = timedelta(hours=6)
MIN_PACKAGE_FREE_BYTES = 256 * 1024**2
OPEN, CLOSED = "open", "closed"
OPENED_AGAIN_AFTER = timedelta(minutes=10)
PACKAGE_DIRECTORY = "cases"


class CaseError(Exception):
    """A request the case cannot take (status code in ``status``)."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def audit(db: sqlite3.Connection, case_id: str, actor_id: int | None, action: str, **detail: Any) -> None:
    db.execute("INSERT INTO case_audit(case_id,actor_id,action,detail_json,created_at) VALUES(?,?,?,?,?)",
               (case_id, actor_id, action, json.dumps(detail, sort_keys=True), _iso(_now())))


def _username(db: sqlite3.Connection, user_id: int | None) -> str | None:
    row = db.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone() if user_id is not None else None
    return row["username"] if row else None


# --- who may open a case -----------------------------------------------------------------------------------------------------------

def is_member(db: sqlite3.Connection, case_id: str, user_id: int) -> bool:
    return db.execute("SELECT 1 FROM case_members WHERE case_id=? AND user_id=?", (case_id, user_id)).fetchone() is not None


def find(db: sqlite3.Connection, case_id: str, user: Any) -> sqlite3.Row | None:
    """The case if this person is a member or an administrator; otherwise None, which is what a case that does not exist gives."""
    row = db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
    if row is None:
        return None
    if user["role"] == "administrator" or is_member(db, case_id, int(user["id"])):
        return row
    return None


def is_manager(db: sqlite3.Connection, row: sqlite3.Row, user: Any) -> bool:
    """The owner and administrators may change who is in a case, rename it and close it."""
    return user["role"] == "administrator" or row["owner_id"] == int(user["id"])


def record_denied(db: sqlite3.Connection, case_id: str, user: Any) -> None:
    """A try at a case this person is not in, for the administrators' audit log (the case's own trail is for its members)."""
    audit_record(db, int(user["id"]), "case_access_denied", "case", case_id)


def record_opened(db: sqlite3.Connection, case_id: str, user: Any) -> None:
    """Opening a case is audited, once for each stretch of use rather than for every refresh."""
    recent = db.execute("SELECT created_at FROM case_audit WHERE case_id=? AND actor_id=? AND action='opened' ORDER BY id DESC LIMIT 1",
                        (case_id, int(user["id"]))).fetchone()
    if recent is None or _now() - _parse(recent["created_at"]) >= OPENED_AGAIN_AFTER:
        audit(db, case_id, int(user["id"]), "opened")


# --- cases -------------------------------------------------------------------------------------------------------------------------

def create_case(db: sqlite3.Connection, owner_id: int, title: str, description: str = "") -> str:
    title, description = title.strip(), description.strip()
    if not title or len(title) > MAX_TITLE:
        raise CaseError(f"Give the case a title of up to {MAX_TITLE} characters")
    if len(description) > MAX_TEXT:
        raise CaseError(f"The description is limited to {MAX_TEXT} characters")
    if db.execute("SELECT COUNT(*) FROM cases WHERE owner_id=? AND status='open'", (owner_id,)).fetchone()[0] >= MAX_OPEN_CASES:
        raise CaseError(f"You own {MAX_OPEN_CASES} open cases: close one before starting another", 409)
    case_id = str(uuid.uuid4())
    now = _iso(_now())
    db.execute("INSERT INTO cases(id,title,description,owner_id,created_at) VALUES(?,?,?,?,?)", (case_id, title, description, owner_id, now))
    db.execute("INSERT INTO case_members(case_id,user_id,added_by,added_at) VALUES(?,?,?,?)", (case_id, owner_id, owner_id, now))
    audit(db, case_id, owner_id, "created", title=title)
    return case_id


def _counts(db: sqlite3.Connection, case_id: str, access: access_rules.Access) -> dict[str, int]:
    """Items of each kind that this person may see (an item on a camera they may not see is not even counted)."""
    counts = {kind: 0 for kind in ("clip", "mark", "note", "alarm", "search", "export")}
    for item in db.execute("SELECT * FROM case_items WHERE case_id=? AND removed_at IS NULL", (case_id,)):
        if all(access.can_see(camera_id) for camera_id in _item_cameras(item)):
            counts[item["kind"]] += 1
    return counts


def summary(db: sqlite3.Connection, row: sqlite3.Row, user: Any) -> dict[str, Any]:
    return {"id": row["id"], "title": row["title"], "status": row["status"], "owner": _username(db, row["owner_id"]), "owner_id": row["owner_id"],
            "created_at": row["created_at"], "closed_at": row["closed_at"], "counts": _counts(db, row["id"], user.access)}


def list_cases(db: sqlite3.Connection, user: Any, status: str | None = None) -> list[dict[str, Any]]:
    clauses, values = [], []
    if user["role"] != "administrator":
        clauses.append("id IN (SELECT case_id FROM case_members WHERE user_id=?)")
        values.append(int(user["id"]))
    if status in (OPEN, CLOSED):
        clauses.append("status=?")
        values.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return [summary(db, row, user) for row in db.execute(f"SELECT * FROM cases {where} ORDER BY created_at DESC LIMIT 200", values)]


def _item_cameras(row: sqlite3.Row) -> list[str]:
    if row["kind"] == "export":
        return list(json.loads(row["data_json"]).get("camera_ids", []))
    return [row["camera_id"]] if row["camera_id"] else []


def _visible_tracks(db: sqlite3.Connection, track_ids: list[str], access: access_rules.Access) -> list[str]:
    seen: set[str] = set()
    for start in range(0, len(track_ids), 500):
        part = track_ids[start:start + 500]
        for found in db.execute(f"SELECT id,camera_id FROM ai_tracks WHERE id IN ({','.join('?' * len(part))})", part):
            if access.can_see(found["camera_id"]):
                seen.add(found["id"])
    return [track for track in track_ids if track in seen]


def item_view(db: sqlite3.Connection, row: sqlite3.Row, user: Any) -> dict[str, Any]:
    """An item, or just that it exists when it concerns a camera this person may not see."""
    if not all(user.access.can_see(camera_id) for camera_id in _item_cameras(row)):
        return {"id": row["id"], "kind": row["kind"], "restricted": True, "added_at": row["added_at"]}
    view = {"id": row["id"], "kind": row["kind"], "restricted": False, "camera_id": row["camera_id"], "starts_at": row["starts_at"], "ends_at": row["ends_at"],
            "ref": row["ref"], "text": row["text"], "data": json.loads(row["data_json"]), "added_by": _username(db, row["added_by"]), "added_at": row["added_at"]}
    if row["kind"] == "search":  # Found by the person who saved it, with their access: others see the results of theirs
        view["data"]["track_ids"] = _visible_tracks(db, view["data"].get("track_ids", []), user.access)
    if row["camera_id"]:
        camera = db.execute("SELECT name FROM cameras WHERE id=?", (row["camera_id"],)).fetchone()
        view["camera_name"] = camera["name"] if camera else None
    return view


def held_segment_ids(db: sqlite3.Connection, case_id: str) -> set[int]:
    return {row[0] for row in db.execute("SELECT segment_id FROM recording_holds WHERE case_id=? AND released_at IS NULL AND segment_id IS NOT NULL", (case_id,))}


def detail(db: sqlite3.Connection, row: sqlite3.Row, user: Any) -> dict[str, Any]:
    items = [item_view(db, item, user) for item in db.execute("SELECT * FROM case_items WHERE case_id=? AND removed_at IS NULL ORDER BY added_at,rowid", (row["id"],))]
    members = [{"user_id": member["user_id"], "username": member["username"], "added_at": member["added_at"], "owner": member["user_id"] == row["owner_id"]}
               for member in db.execute("SELECT m.user_id,u.username,m.added_at FROM case_members m JOIN users u ON u.id=m.user_id WHERE m.case_id=? ORDER BY m.added_at", (row["id"],))]
    packages = [package_view(package) for package in db.execute("SELECT * FROM case_packages WHERE case_id=? ORDER BY created_at DESC LIMIT 20", (row["id"],))]
    return {**summary(db, row, user), "description": row["description"], "items": items, "restricted_items": sum(1 for item in items if item["restricted"]),
            "members": members, "held_segments": len(held_segment_ids(db, row["id"])), "packages": packages,
            "can_manage": is_manager(db, row, user)}


def update_case(db: sqlite3.Connection, row: sqlite3.Row, actor_id: int, title: str | None, description: str | None) -> None:
    if title is not None:
        title = title.strip()
        if not title or len(title) > MAX_TITLE:
            raise CaseError(f"Give the case a title of up to {MAX_TITLE} characters")
        db.execute("UPDATE cases SET title=? WHERE id=?", (title, row["id"]))
    if description is not None:
        if len(description.strip()) > MAX_TEXT:
            raise CaseError(f"The description is limited to {MAX_TEXT} characters")
        db.execute("UPDATE cases SET description=? WHERE id=?", (description.strip(), row["id"]))
    audit(db, row["id"], actor_id, "updated", title=title is not None, description=description is not None)


# --- members -----------------------------------------------------------------------------------------------------------------------

def add_member(db: sqlite3.Connection, row: sqlite3.Row, actor_id: int, user_id: int) -> None:
    if db.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone() is None:
        raise CaseError("No such user", 404)
    if is_member(db, row["id"], user_id):
        raise CaseError("Already a member of this case", 409)
    db.execute("INSERT INTO case_members(case_id,user_id,added_by,added_at) VALUES(?,?,?,?)", (row["id"], user_id, actor_id, _iso(_now())))
    audit(db, row["id"], actor_id, "member_added", user=_username(db, user_id))


def remove_member(db: sqlite3.Connection, row: sqlite3.Row, actor_id: int, user_id: int) -> None:
    if user_id == row["owner_id"]:
        raise CaseError("The owner stays in the case", 409)
    if db.execute("DELETE FROM case_members WHERE case_id=? AND user_id=?", (row["id"], user_id)).rowcount != 1:
        raise CaseError("Not a member of this case", 404)
    audit(db, row["id"], actor_id, "member_removed", user=_username(db, user_id))


# --- holds -------------------------------------------------------------------------------------------------------------------------

def _available_segments(db: sqlite3.Connection, camera_id: str, start: datetime, end: datetime) -> list[sqlite3.Row]:
    """The recorded intervals of the camera in range whose file is on disk: a segment that has gone cannot be held."""
    rows = db.execute("SELECT id,starts_at,ends_at,relative_path FROM recording_segments WHERE camera_id=? AND starts_at<? AND ends_at>? AND unavailable_at IS NULL ORDER BY starts_at",
                      (camera_id, _iso(end), _iso(start))).fetchall()
    found = []
    for row in rows:
        try:
            if segment_available(row["relative_path"]):
                found.append(row)
        except OSError:
            continue
    return found


def hold_segments(db: sqlite3.Connection, case_id: str, camera_id: str, segments: list[sqlite3.Row], actor_id: int) -> int:
    """Hold these segments for the case (a hold of its own, alongside any other); how many were not already held for it."""
    held = held_segment_ids(db, case_id)
    added = 0
    for segment in segments:
        if segment["id"] in held:
            continue
        db.execute("INSERT INTO recording_holds(id,segment_id,camera_id,created_by,case_id) VALUES(?,?,?,?,?)", (str(uuid.uuid4()), segment["id"], camera_id, actor_id, case_id))
        added += 1
    return added


def release_holds(db: sqlite3.Connection, case_id: str, actor_id: int, keep: set[int] | None = None) -> int:
    """Let go of the holds this case placed (all of them, or all but those on ``keep``). Holds placed by hand or by other cases stay."""
    keep = keep or set()
    rows = db.execute("SELECT id,segment_id FROM recording_holds WHERE case_id=? AND released_at IS NULL", (case_id,)).fetchall()
    released = 0
    for hold in rows:
        if hold["segment_id"] in keep:
            continue
        db.execute("UPDATE recording_holds SET released_by=?,released_at=? WHERE id=?", (actor_id, _iso(_now()), hold["id"]))
        released += 1
    return released


# --- items -------------------------------------------------------------------------------------------------------------------------

def _open_case(row: sqlite3.Row) -> None:
    if row["status"] != OPEN:
        raise CaseError("This case is closed", 409)


def _room(db: sqlite3.Connection, case_id: str) -> None:
    if db.execute("SELECT COUNT(*) FROM case_items WHERE case_id=? AND removed_at IS NULL", (case_id,)).fetchone()[0] >= MAX_ITEMS:
        raise CaseError(f"A case holds up to {MAX_ITEMS} items", 409)


def _camera(db: sqlite3.Connection, user: Any, camera_id: str) -> sqlite3.Row:
    camera = db.execute("SELECT id,name FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if camera is None or not user.access.can_see(camera_id):
        raise CaseError("Camera not found", 404)  # A camera this person may not see is just as missing
    return camera


def _insert(db: sqlite3.Connection, case_id: str, actor_id: int, kind: str, *, camera_id: str | None = None, starts_at: str | None = None, ends_at: str | None = None,
            ref: str | None = None, text: str = "", data: dict[str, Any] | None = None) -> str:
    item_id = str(uuid.uuid4())
    db.execute("INSERT INTO case_items(id,case_id,kind,camera_id,starts_at,ends_at,ref,text,data_json,added_by,added_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (item_id, case_id, kind, camera_id, starts_at, ends_at, ref, text, json.dumps(data or {}, sort_keys=True), actor_id, _iso(_now())))
    return item_id


def _covered_seconds(segments: list[sqlite3.Row], start: datetime, end: datetime) -> float:
    spans = sorted((max(start, _parse(item["starts_at"])), min(end, _parse(item["ends_at"]))) for item in segments)
    total, cursor = 0.0, start
    for begin, finish in spans:
        begin = max(begin, cursor)
        if finish > begin:
            total += (finish - begin).total_seconds()
            cursor = finish
    return total


def _check_clip_range(start: datetime, end: datetime) -> None:
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        raise CaseError("A clip needs a start and an end with a time zone, the end after the start")
    if end - start > MAX_CLIP:
        raise CaseError("A clip is at most 24 hours; add several for a longer stretch")
    if end > _now() + timedelta(seconds=5):
        raise CaseError("A clip must be of footage already recorded")


def clip_footage(db: sqlite3.Connection, user: Any, camera_id: str, start: datetime, end: datetime) -> list[sqlite3.Row] | None:
    """The segments of a clip about to be added whose file is there, found before the caller takes the write lock (#506).

    A day of footage is 1,440 files to look for, and one that has moved to a cold tier costs two database connections: done under the lock, no
    other process could write for seconds or minutes. None when the clip will be refused anyway (a camera this person may not see, a range that
    is not allowed), so that ``add_clip`` refuses it with the usual answer and nothing is looked for."""
    try:
        _check_clip_range(start, end)
    except CaseError:
        return None
    if not user.access.can_see(camera_id):
        return None
    return _available_segments(db, camera_id, start, end)


def add_clip(db: sqlite3.Connection, row: sqlite3.Row, user: Any, camera_id: str, start: datetime, end: datetime, label: str = "",
             found: list[sqlite3.Row] | None = None) -> str:
    """A camera and a time range of recorded footage, which is held for as long as the case is open and the clip stays in it.

    ``found`` is ``clip_footage``'s answer, worked out before the write lock was taken; of it, only segments still in the index are held."""
    _open_case(row)
    _room(db, row["id"])
    camera = _camera(db, user, camera_id)
    _check_clip_range(start, end)
    if found is None:
        segments = _available_segments(db, camera_id, start, end)
    else:
        found_ids = {segment["id"] for segment in found}
        segments = [segment for segment in db.execute(
            "SELECT id,starts_at,ends_at,relative_path FROM recording_segments WHERE camera_id=? AND starts_at<? AND ends_at>? AND unavailable_at IS NULL ORDER BY starts_at",
            (camera_id, _iso(end), _iso(start))) if segment["id"] in found_ids]
    if not segments:
        raise CaseError("No recorded footage is available in that range")
    covered = _covered_seconds(segments, start, end)
    held = hold_segments(db, row["id"], camera_id, segments, int(user["id"]))
    item = _insert(db, row["id"], int(user["id"]), "clip", camera_id=camera_id, starts_at=_iso(start), ends_at=_iso(end), text=label.strip()[:200],
                   data={"segments": len(segments), "covered_seconds": round(covered, 1), "uncovered_seconds": round((end - start).total_seconds() - covered, 1)})
    audit(db, row["id"], int(user["id"]), "clip_added", item=item, camera_id=camera_id, camera=camera["name"], start=_iso(start), end=_iso(end), segments_held=held)
    return item


def add_mark(db: sqlite3.Connection, row: sqlite3.Row, user: Any, camera_id: str, at: datetime, text: str) -> str:
    _open_case(row)
    _room(db, row["id"])
    camera = _camera(db, user, camera_id)
    if at.tzinfo is None:
        raise CaseError("A mark needs a time with a time zone")
    text = text.strip()
    if not text or len(text) > 500:
        raise CaseError("Say what the mark is, in up to 500 characters")
    item = _insert(db, row["id"], int(user["id"]), "mark", camera_id=camera_id, starts_at=_iso(at), text=text)
    audit(db, row["id"], int(user["id"]), "mark_added", item=item, camera_id=camera_id, camera=camera["name"], at=_iso(at))
    return item


def add_note(db: sqlite3.Connection, row: sqlite3.Row, user: Any, text: str) -> str:
    """Notes are only ever added: what was written, by whom and when stays as it was."""
    _open_case(row)
    _room(db, row["id"])
    text = text.strip()
    if not text or len(text) > MAX_TEXT:
        raise CaseError(f"A note has 1 to {MAX_TEXT} characters")
    item = _insert(db, row["id"], int(user["id"]), "note", text=text)
    audit(db, row["id"], int(user["id"]), "note_added", item=item)
    return item


def add_alarm(db: sqlite3.Connection, row: sqlite3.Row, user: Any, alarm_id: str) -> str:
    _open_case(row)
    _room(db, row["id"])
    alarm = db.execute("SELECT id,camera_id,rule_name,occurred_at,label FROM alarms WHERE id=?", (alarm_id,)).fetchone()
    if alarm is None or not user.access.can_see(alarm["camera_id"]):
        raise CaseError("Alarm not found", 404)
    item = _insert(db, row["id"], int(user["id"]), "alarm", camera_id=alarm["camera_id"], starts_at=alarm["occurred_at"], ref=alarm_id, text=alarm["rule_name"],
                   data={"label": alarm["label"]})
    audit(db, row["id"], int(user["id"]), "alarm_added", item=item, camera_id=alarm["camera_id"], alarm=alarm_id)
    return item


def add_search(db: sqlite3.Connection, row: sqlite3.Row, user: Any, title: str, params: dict[str, Any], track_ids: list[str]) -> str:
    """A saved search: what was asked and the objects it found, of the cameras this person may see."""
    _open_case(row)
    _room(db, row["id"])
    title = title.strip()[:200]
    if not title:
        raise CaseError("Give the search a name")
    if len(json.dumps(params)) > 2000 or not all(isinstance(key, str) and isinstance(value, (str, int, float, bool, list, type(None))) for key, value in params.items()):
        raise CaseError("The search parameters are too large or not simple values")
    track_ids = list(dict.fromkeys(track_ids))[:MAX_SEARCH_TRACKS]
    seen = set()
    for start in range(0, len(track_ids), 500):
        part = track_ids[start:start + 500]
        for found in db.execute(f"SELECT id,camera_id FROM ai_tracks WHERE id IN ({','.join('?' * len(part))})", part):
            if user.access.can_see(found["camera_id"]):
                seen.add(found["id"])
    visible = [track for track in track_ids if track in seen]  # In the order the search listed them
    item = _insert(db, row["id"], int(user["id"]), "search", text=title, data={"params": params, "track_ids": visible})
    audit(db, row["id"], int(user["id"]), "search_added", item=item, results=len(visible))
    return item


def add_export(db: sqlite3.Connection, row: sqlite3.Row, user: Any, export_id: str) -> str:
    _open_case(row)
    _room(db, row["id"])
    export = db.execute("SELECT * FROM exports WHERE id=?", (export_id,)).fetchone()
    cameras = json.loads(export["camera_ids_json"]) if export else []
    if export is None or (user["role"] != "administrator" and export["requested_by"] != int(user["id"])) or not all(user.access.can_see(camera_id) for camera_id in cameras):
        raise CaseError("Export not found", 404)
    item = _insert(db, row["id"], int(user["id"]), "export", ref=export_id, starts_at=export["requested_start"], ends_at=export["requested_end"],
                   data={"camera_ids": cameras, "status": export["status"]})
    audit(db, row["id"], int(user["id"]), "export_added", item=item, export=export_id)
    return item


def remove_item(db: sqlite3.Connection, row: sqlite3.Row, user: Any, item_id: str) -> None:
    _open_case(row)
    item = db.execute("SELECT * FROM case_items WHERE id=? AND case_id=? AND removed_at IS NULL", (item_id, row["id"])).fetchone()
    if item is None or not all(user.access.can_see(camera_id) for camera_id in _item_cameras(item)):
        raise CaseError("Item not found", 404)
    if item["kind"] == "note":
        raise CaseError("A note stays in the case: add another to correct it", 409)
    if item["added_by"] != int(user["id"]) and not is_manager(db, row, user):
        raise CaseError("Only the person who added this, the case's owner or an administrator can remove it", 403)
    db.execute("UPDATE case_items SET removed_at=?,removed_by=? WHERE id=?", (_iso(_now()), int(user["id"]), item_id))
    released = 0
    if item["kind"] == "clip":
        # The holds the remaining clips need, from the index alone (#506): which segments overlap them. Looking for each segment's file here
        # held the write lock for as long as thousands of file checks took; a segment whose file has gone keeps its hold until the case lets go.
        needed = {segment_id for (segment_id,) in db.execute(
            "SELECT s.id FROM case_items c JOIN recording_segments s ON s.camera_id=c.camera_id AND s.starts_at<c.ends_at AND s.ends_at>c.starts_at "
            "AND s.unavailable_at IS NULL WHERE c.case_id=? AND c.kind='clip' AND c.removed_at IS NULL", (row["id"],))}
        released = release_holds(db, row["id"], int(user["id"]), keep=needed)
    audit(db, row["id"], int(user["id"]), "item_removed", item=item_id, kind=item["kind"], holds_released=released)


def close_case(db: sqlite3.Connection, row: sqlite3.Row, actor_id: int, confirmed: bool) -> int:
    """Close the case and let its footage go back to normal retention. Needs a confirmation naming what is released; returns the holds released."""
    _open_case(row)
    held = len(held_segment_ids(db, row["id"]))
    if not confirmed:
        raise CaseError(f"Closing releases the hold on {held} recorded interval{'s' if held != 1 else ''}: footage not held by anything else becomes eligible for deletion under its retention policy. Confirm to close.", 409)
    released = release_holds(db, row["id"], actor_id)
    db.execute("UPDATE cases SET status='closed',closed_at=?,closed_by=? WHERE id=?", (_iso(_now()), actor_id, row["id"]))
    audit(db, row["id"], actor_id, "closed", holds_released=released)
    return released


def record_item_viewed(db: sqlite3.Connection, row: sqlite3.Row, user: Any, item_id: str) -> None:
    """Someone opened an item of the case (a clip in Playback, say): recorded for the case, once for each stretch of use of that item."""
    item = db.execute("SELECT * FROM case_items WHERE id=? AND case_id=? AND removed_at IS NULL", (item_id, row["id"])).fetchone()
    if item is None or not all(user.access.can_see(camera_id) for camera_id in _item_cameras(item)):
        raise CaseError("Item not found", 404)
    recent = db.execute("SELECT created_at,detail_json FROM case_audit WHERE case_id=? AND actor_id=? AND action='item_viewed' ORDER BY id DESC LIMIT 50",
                        (row["id"], int(user["id"]))).fetchall()
    for event in recent:
        if json.loads(event["detail_json"]).get("item") == item_id and _now() - _parse(event["created_at"]) < OPENED_AGAIN_AFTER:
            return
    camera = db.execute("SELECT name FROM cameras WHERE id=?", (item["camera_id"],)).fetchone() if item["camera_id"] else None
    audit(db, row["id"], int(user["id"]), "item_viewed", item=item_id, kind=item["kind"], camera_id=item["camera_id"], camera=camera["name"] if camera else None, at=item["starts_at"])


# --- audit ---------------------------------------------------------------------------------------------------------------------------

def audit_extract(db: sqlite3.Connection, case_id: str, access: access_rules.Access = access_rules.EVERYTHING) -> list[dict[str, Any]]:
    """The case's audit. What an event says about a camera this person may not see (its name, the time range) is left out of it."""
    events = []
    for row in db.execute("SELECT * FROM case_audit WHERE case_id=? ORDER BY id", (case_id,)):
        detail = json.loads(row["detail_json"])
        if detail.get("camera_id") and not access.can_see(detail["camera_id"]):
            detail = {"restricted": True}
        elif "camera_id" in detail and not access.unrestricted:
            detail = {key: value for key, value in detail.items() if key != "camera_id"}
        events.append({"at": row["created_at"], "actor": _username(db, row["actor_id"]), "action": row["action"], "detail": detail})
    return events


# --- packages ------------------------------------------------------------------------------------------------------------------------

def package_view(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "status": row["status"], "error": row["error"], "omitted_items": row["omitted"], "created_at": row["created_at"],
            "completed_at": row["completed_at"], "size_bytes": row["size_bytes"], "sha256": row["sha256"]}


def _clips_for(db: sqlite3.Connection, case_id: str, access: access_rules.Access) -> tuple[list[sqlite3.Row], int]:
    """The case's clips this person may see, and how many they may not."""
    clips = db.execute("SELECT * FROM case_items WHERE case_id=? AND kind='clip' AND removed_at IS NULL ORDER BY added_at,rowid", (case_id,)).fetchall()
    visible = [clip for clip in clips if access.can_see(clip["camera_id"])]
    return visible, len(clips) - len(visible)


def request_package(db: sqlite3.Connection, row: sqlite3.Row, user: Any) -> str:
    """Start an evidence package of the clips this person may see. It is built in the background, from an export of each clip."""
    clips, omitted = _clips_for(db, row["id"], user.access)
    if not clips:
        raise CaseError("This case has no clips you may export", 422)
    if db.execute("SELECT 1 FROM case_packages WHERE case_id=? AND status='building'", (row["id"],)).fetchone():
        raise CaseError("A package for this case is already being built", 409)
    if db.execute("SELECT COUNT(*) FROM case_packages WHERE case_id=?", (row["id"],)).fetchone()[0] >= MAX_PACKAGES:
        raise CaseError(f"A case keeps up to {MAX_PACKAGES} packages: delete an old one first", 409)
    package_id = str(uuid.uuid4())
    db.execute("INSERT INTO case_packages(id,case_id,requested_by,omitted,created_at) VALUES(?,?,?,?,?)", (package_id, row["id"], int(user["id"]), omitted, _iso(_now())))
    db.executemany("INSERT INTO case_package_clips(package_id,item_id) VALUES(?,?)", ((package_id, clip["id"]) for clip in clips))
    audit(db, row["id"], int(user["id"]), "package_requested", package=package_id, clips=len(clips), omitted=omitted)
    return package_id


def _fail(db: sqlite3.Connection, package: sqlite3.Row, reason: str) -> None:
    db.execute("UPDATE case_packages SET status='failed',error=?,completed_at=? WHERE id=?", (reason, _iso(_now()), package["id"]))
    audit(db, package["case_id"], package["requested_by"], "package_failed", package=package["id"], reason=reason)


def advance_packages() -> None:
    """Move every package being built one step: start the exports of its clips as the export queue has room, and when all are done, assemble it."""
    from .exports import create_export_record
    with connect() as db:
        packages = db.execute("SELECT * FROM case_packages WHERE status='building' ORDER BY created_at").fetchall()
    for package in packages:
        try:
            with connect() as db:
                if _now() - _parse(package["created_at"]) > PACKAGE_TIMEOUT:
                    _fail(db, package, "The package was not finished in six hours: its exports did not complete")
                    continue
                _advance(db, package, create_export_record)
        except Exception as exc:  # noqa: BLE001 - a package that cannot be built is failed, not retried for ever
            with connect() as db:
                _fail(db, package, f"The package could not be built: {str(exc)[:200]}")


def _advance(db: sqlite3.Connection, package: sqlite3.Row, create_export_record: Any) -> None:
    rows = db.execute("SELECT p.item_id,p.export_id,i.camera_id,i.starts_at,i.ends_at FROM case_package_clips p JOIN case_items i ON i.id=p.item_id WHERE p.package_id=? ORDER BY i.added_at,i.rowid",
                      (package["id"],)).fetchall()
    for clip in rows:
        if clip["export_id"] is None:
            try:
                export_id = create_export_record(int(package["requested_by"]), [clip["camera_id"]], _parse(clip["starts_at"]), _parse(clip["ends_at"]), ["individual"],
                                                 case_package=True)
            except OverflowError:
                return  # No place in the export queue, or the person's share is used: the next poll tries again (#504)
            except (LookupError, ValueError) as exc:
                _fail(db, package, f"A clip could not be exported: {exc}")
                return
            db.execute("UPDATE case_package_clips SET export_id=? WHERE package_id=? AND item_id=?", (export_id, package["id"], clip["item_id"]))
    states = [db.execute("SELECT e.status,e.error FROM case_package_clips p LEFT JOIN exports e ON e.id=p.export_id WHERE p.package_id=? AND p.item_id=?", (package["id"], clip["item_id"])).fetchone()
              for clip in rows]
    for state in states:
        if state is None or state["status"] is None or state["status"] in ("failed", "cancelled"):
            _fail(db, package, f"A clip's export {'was canceled' if state and state['status'] == 'cancelled' else 'failed'}" + (f": {state['error']}" if state and state["error"] else ""))
            return
    if all(state["status"] == "completed" for state in states):
        assemble(db, package)


def _case_json(db: sqlite3.Connection, case: sqlite3.Row, package: sqlite3.Row, access: access_rules.Access, exports_by_item: dict[str, str]) -> tuple[dict[str, Any], int]:
    """The case as the package records it. The clips are those the package was requested for (a clip added or removed since is not in it)."""
    items, omitted = [], 0
    for item in db.execute("SELECT * FROM case_items WHERE case_id=? ORDER BY added_at,rowid", (case["id"],)):
        if item["kind"] == "clip":
            if item["id"] not in exports_by_item:
                continue
        elif item["removed_at"] is not None:
            continue
        if not all(access.can_see(camera_id) for camera_id in _item_cameras(item)):
            omitted += 1
            continue
        entry = {"id": item["id"], "kind": item["kind"], "camera_id": item["camera_id"], "starts_at": item["starts_at"], "ends_at": item["ends_at"], "ref": item["ref"],
                 "text": item["text"], "data": json.loads(item["data_json"]), "added_by": _username(db, item["added_by"]), "added_at": item["added_at"]}
        if item["kind"] == "search":
            entry["data"]["track_ids"] = _visible_tracks(db, entry["data"].get("track_ids", []), access)
        if item["kind"] == "clip":
            entry["package_file"] = None  # Filled in as the files are written
            entry["export_id"] = exports_by_item.get(item["id"])
            # What is recorded now, not when the clip was added: footage can have been lost since.
            start, end = _parse(item["starts_at"]), _parse(item["ends_at"])
            covered = _covered_seconds(_available_segments(db, item["camera_id"], start, end), start, end)
            entry["coverage"] = {"covered_seconds": round(covered, 1), "uncovered_seconds": round((end - start).total_seconds() - covered, 1)}
        items.append(entry)
    members = [row["username"] for row in db.execute("SELECT u.username FROM case_members m JOIN users u ON u.id=m.user_id WHERE m.case_id=? ORDER BY m.added_at", (case["id"],))]
    omitted += int(package["omitted"])  # The clips on cameras the requester may not see, counted when they asked
    return {"case_id": case["id"], "title": case["title"], "description": case["description"], "status": case["status"], "owner": _username(db, case["owner_id"]),
            "created_at": case["created_at"], "closed_at": case["closed_at"], "members": members, "items": items}, omitted


def assemble(db: sqlite3.Connection, package: sqlite3.Row) -> None:
    """Write the case's evidence package: each clip's export, the notes, the audit and a manifest of every file."""
    from .recording import recordings_path
    case = db.execute("SELECT * FROM cases WHERE id=?", (package["case_id"],)).fetchone()
    requester = db.execute("SELECT id,role FROM users WHERE id=?", (package["requested_by"],)).fetchone()
    if case is None or requester is None:
        _fail(db, package, "The case or the person who asked for the package no longer exists")
        return
    access = access_rules.resolve(db, int(requester["id"]), requester["role"])
    mapping = {row["item_id"]: row["export_id"] for row in db.execute("SELECT item_id,export_id FROM case_package_clips WHERE package_id=?", (package["id"],))}
    document, omitted = _case_json(db, case, package, access, mapping)
    root = recordings_path().resolve()
    sources: dict[str, Path] = {}
    for entry in document["items"]:
        if entry["kind"] != "clip":
            continue
        export = db.execute("SELECT output_relative_path FROM exports WHERE id=?", (entry["export_id"],)).fetchone()
        path = (root / export["output_relative_path"]).resolve() if export and export["output_relative_path"] else None
        if path is None or root not in path.parents or not path.is_file():
            _fail(db, package, "A clip's export file is no longer available")
            return
        name = f"clips/{len(sources) + 1:02d}-{entry['export_id']}.zip"
        entry["package_file"] = name
        sources[name] = path
    provenance = package_provenance(db, package)
    if masks_newer_than_footage(db, provenance["rendered_at"]):
        _fail(db, package, "A privacy mask was set after a clip was exported, so the clip is not masked: build the package again")
        return
    if not all(access.can_see(camera_id) for camera_id in provenance["cameras"]):
        _fail(db, package, "Access to a camera in the package ended before it was put together")
        return
    notes = [entry for entry in document["items"] if entry["kind"] == "note"]
    notes_markdown = "".join(f"## {entry['added_at']} {entry['added_by'] or ''}\n\n{entry['text']}\n\n" for entry in notes) or "No notes.\n"
    generated = _iso(_now())
    metadata = {"case_id": case["id"], "package_id": package["id"], "generated_at": generated, "generated_by": _username(db, requester["id"]), "omitted_items": omitted,
                "audit_reference": {"resource_type": "case", "resource_id": case["id"]}}
    documents = {
        "case.json": json.dumps(document, indent=2, sort_keys=True).encode(),
        "notes.json": json.dumps(notes, indent=2, sort_keys=True).encode(),
        "notes.md": notes_markdown.encode(),
        "audit.json": json.dumps(audit_extract(db, case["id"], access), indent=2, sort_keys=True).encode(),
        "metadata.json": json.dumps(metadata, indent=2, sort_keys=True).encode(),
    }
    # The case document names each clip's file, so it is written last of the documents that name files (above) and hashed as written.
    directory = root / PACKAGE_DIRECTORY / case["id"]
    directory.mkdir(parents=True, exist_ok=True)
    from . import copies_budget
    from .exports import free_floor

    size = sum(source.stat().st_size for source in sources.values())
    if shutil.disk_usage(directory).free < size + max(MIN_PACKAGE_FREE_BYTES, free_floor(directory)):
        _fail(db, package, "There is not enough free space to write the package without eating into the recordings' headroom")
        return
    try:
        copies_budget.make_room(size)  # Playback copies go first; then the package is refused, with the reason (#362)
    except copies_budget.BudgetFull as exc:
        _fail(db, package, str(exc))
        return
    target = directory / f"{package['id']}.zip"
    temporary = target.with_suffix(".partial")
    files = []
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_STORED) as archive:
            for name, content in documents.items():
                archive.writestr(name, content)
                files.append({"path": name, "size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()})
            for name, source in sources.items():
                archive.write(source, name)
                files.append({"path": name, "size_bytes": source.stat().st_size, "sha256": file_sha256(source)})
            archive.writestr("integrity.json", json.dumps({"algorithm": "sha256", "files": files}, indent=2, sort_keys=True))
        os.replace(temporary, target)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        _fail(db, package, f"The package could not be written: {str(exc)[:160]}")
        return
    db.execute("UPDATE case_packages SET status='ready',relative_path=?,size_bytes=?,sha256=?,completed_at=?,provenance_json=? WHERE id=?",
               (str(target.relative_to(root)), target.stat().st_size, file_sha256(target), _iso(_now()), json.dumps(provenance, sort_keys=True), package["id"]))
    audit(db, case["id"], int(requester["id"]), "package_ready", package=package["id"], clips=len(sources), omitted=omitted)


def package_path(row: sqlite3.Row) -> Path:
    from .recording import recordings_path
    if row["status"] != "ready" or not row["relative_path"]:
        raise FileNotFoundError("The package is not ready")
    root = recordings_path().resolve()
    path = (root / row["relative_path"]).resolve()
    if root not in path.parents:
        raise ValueError("The package path is invalid")
    return path


def verify_package_bytes(content: bytes, case_id: str, package_id: str, installation_key: str | None = None) -> dict[str, Any]:
    """``verify_package_file`` for a package already in memory (a small one, or a test's)."""
    return verify_package_file(io.BytesIO(content), case_id, package_id, installation_key)


def verify_package_file(package: Any, case_id: str, package_id: str, installation_key: str | None = None) -> dict[str, Any]:
    """Check an uploaded case package offline: every file against its manifest, and every clip's own evidence package, in full.

    The package is read from a file, a piece at a time: nothing of it is held whole in memory, and each clip's own package is copied to a
    temporary file to be opened (#359). Blocking: callers on an event loop run it in a thread.

    ``complete`` says the case's clips are all there (a package of someone with less access can be valid and not complete)."""
    from . import package_checks
    from .evidence_package import MAX_VERIFY_PACKAGE_BYTES, member_digest, read_integrity_manifest, verify_evidence_file
    budget = package_checks.Budget(MAX_VERIFY_PACKAGE_BYTES)  # The package and every clip in it together (#503)
    try:
        package_checks.check_directory(package)
        with zipfile.ZipFile(package) as archive:
            names, manifest = read_integrity_manifest(archive, budget)
            expected = {entry["path"]: entry for entry in manifest["files"]}
            delivered = set(names) - {"integrity.json"}
            if len(expected) != len(manifest["files"]) or delivered != set(expected):
                return {"checksums_valid": False, "files": [], "clips": [], "complete": False, "error": "package contents do not match the integrity manifest"}
            metadata = package_checks.read_json(archive, "metadata.json")
            if not isinstance(metadata, dict) or metadata.get("case_id") != case_id or metadata.get("package_id") != package_id or metadata.get("audit_reference") != {"resource_type": "case", "resource_id": case_id}:
                return {"checksums_valid": False, "files": [], "clips": [], "complete": False, "error": "package identity does not match the requested package"}
            files, valid = [], True
            for name in sorted(delivered):
                size, digest = member_digest(archive, name)
                matches = size == expected[name].get("size_bytes") and digest == expected[name].get("sha256")
                valid = valid and matches
                files.append({"path": name, "size_bytes": size, "sha256": digest, "matches": matches})
            document = package_checks.read_json(archive, "case.json")
            clips, every_clip = [], True
            for entry in (item for item in document.get("items", []) if item.get("kind") == "clip"):
                name = entry.get("package_file")
                if not name or name not in delivered:
                    clips.append({"item_id": entry.get("id"), "export_id": entry.get("export_id"), "present": False, "valid": False, "error": "the clip's file is missing from the package"})
                    every_clip = False
                    continue
                # A package inside a package: opened from disk, not from memory (#359), and on the recordings volume within its headroom,
                # never in the system's temporary folder (#503). What it declares inside is drawn from the same budget as the package.
                folder = package_checks.directory()
                folder.mkdir(parents=True, exist_ok=True)
                package_checks.ensure_room(folder, archive.getinfo(name).file_size)
                with tempfile.TemporaryFile(dir=folder, prefix="clip-") as spooled, archive.open(name) as member:
                    shutil.copyfileobj(member, spooled, 1024 * 1024)
                    spooled.seek(0)
                    inner = verify_evidence_file(spooled, entry.get("export_id"), installation_key, budget)
                inner_valid = bool(inner["checksums_valid"]) and (inner.get("chain") is None or bool(inner["chain"]["valid"]))
                every_clip = every_clip and inner_valid
                clips.append({"item_id": entry.get("id"), "export_id": entry.get("export_id"), "present": True, "valid": inner_valid, "error": inner.get("error"),
                              "uncovered_seconds": (entry.get("coverage") or {}).get("uncovered_seconds"),
                              "chain": None if inner.get("chain") is None else ("valid" if inner["chain"]["valid"] else "invalid")})
            notes_present = {"notes.json", "notes.md", "audit.json"} <= delivered
            partial = [clip["item_id"] for clip in clips if (clip.get("uncovered_seconds") or 0) > 0]
            return {"checksums_valid": valid, "files": files, "clips": clips, "clips_valid": every_clip, "notes_and_audit_present": notes_present, "partial_clips": partial,
                    "omitted_items": metadata.get("omitted_items", 0), "complete": valid and every_clip and notes_present and metadata.get("omitted_items", 0) == 0,
                    "error": None if valid else "one or more file checksums do not match"}
    except (zipfile.BadZipFile, KeyError, TypeError, ValueError, AttributeError, json.JSONDecodeError) as exc:
        return {"checksums_valid": False, "files": [], "clips": [], "complete": False, "error": f"invalid case package: {str(exc)[:200]}"}


class PackageRefused(Exception):
    """A package that may not be handed out now: the status to answer with, what to say, and a short code for the audit trail."""

    def __init__(self, status: int, detail: str, code: str) -> None:
        super().__init__(detail)
        self.status, self.detail, self.code = status, detail, code


def package_provenance(db: sqlite3.Connection, package: sqlite3.Row) -> dict[str, Any]:
    """The cameras in a package, when each was rendered (the earliest export of that camera's clips; the package's own start when the export is gone) and the
    version (``updated_at``) of the mask each had then, or None for none. Kept with the package when it is built (#302)."""
    rendered: dict[str, str] = {}
    for row in db.execute("SELECT i.camera_id,e.created_at FROM case_package_clips p JOIN case_items i ON i.id=p.item_id LEFT JOIN exports e ON e.id=p.export_id WHERE p.package_id=?", (package["id"],)):
        when = row["created_at"] or package["created_at"]
        if row["camera_id"] not in rendered or _parse(when) < _parse(rendered[row["camera_id"]]):
            rendered[row["camera_id"]] = when
    masks: dict[str, str | None] = {}
    for camera_id in rendered:
        mask = db.execute("SELECT zones_json,updated_at FROM privacy_masks WHERE camera_id=?", (camera_id,)).fetchone()
        masks[camera_id] = mask["updated_at"] if mask and json.loads(mask["zones_json"]) else None
    return {"cameras": sorted(rendered), "rendered_at": rendered, "masks": masks}


def masks_newer_than_footage(db: sqlite3.Connection, rendered_at: dict[str, str]) -> list[str]:
    """The cameras whose mask now (one that hides something) was set or changed after their footage in the package was rendered."""
    stale = []
    for camera_id, when in rendered_at.items():
        mask = db.execute("SELECT zones_json,updated_at FROM privacy_masks WHERE camera_id=?", (camera_id,)).fetchone()
        if mask and json.loads(mask["zones_json"]) and _parse(mask["updated_at"]) > _parse(when):
            stale.append(camera_id)
    return sorted(stale)


def check_download(db: sqlite3.Connection, package: sqlite3.Row, user: Any) -> None:
    """Whether this person may be given this package now (#302): every camera in it is one they may see today, and no mask has been drawn over one since it was made.
    Raises PackageRefused. Nothing here records a download: that is for after the file is found."""
    provenance = json.loads(package["provenance_json"]) if package["provenance_json"] else package_provenance(db, package)
    if not all(user.access.can_see(camera_id) for camera_id in provenance["cameras"]):
        raise PackageRefused(404, "Package not found", "access")  # All of it or none of it, and indistinguishable from a package they never had
    if masks_newer_than_footage(db, provenance["rendered_at"]):
        raise PackageRefused(409, "This package was made before a camera's current privacy masks; build the package again to download it masked", "mask")


def package_cameras(db: sqlite3.Connection, package_id: str) -> list[str]:
    return [row[0] for row in db.execute("SELECT DISTINCT i.camera_id FROM case_package_clips p JOIN case_items i ON i.id=p.item_id WHERE p.package_id=?", (package_id,))]


def record_download(db: sqlite3.Connection, user: Any, package_id: str, case_id: str) -> None:
    cameras = package_cameras(db, package_id)
    viewing_audit.record_events(db, int(user["id"]), cameras, "download", package_id)
    audit(db, case_id, int(user["id"]), "package_downloaded", package=package_id)
