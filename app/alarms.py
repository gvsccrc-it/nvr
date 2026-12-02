"""Alarms: what a rule saw, and how people handled it.

Every rule event raises one alarm. An alarm moves from ``new`` to ``acknowledged``
or ``assigned`` (to a user) and finally ``resolved``; comments can be added at any
time. Each step is kept in the alarm's history, written to the audit log and, for
state changes, sent as a signed ``alarm.*`` webhook.

The footage around an alarm (``CLIP_BEFORE`` to ``CLIP_AFTER``) is kept by
retention until the alarm is resolved and the configured number of days has passed.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote
from app.clock import parse as _parse, stamp as _stamp
from .audit import record as audit_record

CLIP_BEFORE = timedelta(seconds=10)
CLIP_AFTER = timedelta(seconds=20)


class AlarmError(Exception):
    """An action that does not apply to the alarm in its current state."""


HISTORY_DAYS = 90  # How long resolved alarms and rule events are kept unless an administrator changes it (#349)
UNHANDLED_DAYS = 30  # An alarm nobody has resolved in this long is closed by the history pass


def _now() -> str:
    return _stamp()


def _record(db: sqlite3.Connection, alarm_id: str, actor_id: int | None, action: str, details: dict[str, Any]) -> None:
    stamp = _now()
    db.execute("INSERT INTO alarm_history(alarm_id,actor_id,action,details_json,occurred_at) VALUES(?,?,?,?,?)",
               (alarm_id, actor_id, action, json.dumps(details, separators=(",", ":"), sort_keys=True), stamp))
    audit_record(db, actor_id, f"alarm_{action}", "alarm", alarm_id, **details)


def _notify(db: sqlite3.Connection, alarm_id: str, event_type: str, actor_id: int | None) -> None:
    from .webhooks import enqueue_event

    alarm = db.execute("SELECT * FROM alarms WHERE id=?", (alarm_id,)).fetchone()
    actor = db.execute("SELECT username FROM users WHERE id=?", (actor_id,)).fetchone() if actor_id else None
    assignee = db.execute("SELECT username FROM users WHERE id=?", (alarm["assigned_to"],)).fetchone() if alarm["assigned_to"] else None
    enqueue_event(db, event_type, {
        "event_id": str(uuid.uuid4()), "event_type": event_type, "occurred_at": _now(),
        "alarm_id": alarm_id, "state": alarm["state"], "alarm_time": alarm["occurred_at"],
        "rule_id": alarm["rule_id"], "rule_name": alarm["rule_name"], "condition_type": alarm["condition_type"],
        "camera_id": alarm["camera_id"], "track_id": alarm["track_id"], "label": alarm["label"],
        "actor": actor["username"] if actor else None, "assigned_to": assignee["username"] if assignee else None,
    })


PLATE_LABEL_PREFIX = "plate:"  # A licence plate alarm's label is this and the plate
SUPPRESSED_LABEL_PREFIX = "suppressed:"  # A summary alarm's label is this and how many alarms were held back
LABEL_TEXT = {"person": "Person", "vehicle": "Vehicle", "covered": "Camera covered", "moved": "Camera moved", "defocused": "Camera defocused", "fall": "Person fell", "occupancy": "Over the occupancy limit", "face": "Watched face seen"}


def label_text(label: object) -> str:
    """How an alarm's label reads in a notification: an object class, what happened to the camera, or a licence plate ("plate:AB12CDE")."""
    if str(label).startswith(PLATE_LABEL_PREFIX):
        return f"Plate {str(label)[len(PLATE_LABEL_PREFIX):]}"
    if str(label).startswith(SUPPRESSED_LABEL_PREFIX):
        count = str(label)[len(SUPPRESSED_LABEL_PREFIX):]
        return "Too many alarms: further ones are being held back" if count == "0" else f"{count} more alarm{'' if count == '1' else 's'} held back"
    return LABEL_TEXT.get(str(label), str(label or "object").capitalize())


# A ceiling for every rule (#514). Nothing capped a noisy rule but the email limits: each alarm is a row, a history row, an audit row,
# webhook rows, a look at every push device and a delivery for each of the rule's actions, all inside the rules worker's one write
# transaction. Past the ceiling a rule's events are still recorded, but no alarm is raised and nothing is sent; one summary alarm says so
# at once and again every SUMMARY_EVERY while it lasts. A fall is never held back.
CEILING_A_MINUTE = 10  # Alarms of one rule on one camera
CEILING_AN_HOUR = 60
SUMMARY_EVERY = timedelta(minutes=10)
NEVER_HELD_BACK = {"fall"}
# An event row is one for a rule and a track (the table's own rule). A person can fall again, so a later fall by the same track is
# written under the track followed by this mark and the fall's time (``rules._fire_event``, #696); ``track_of`` gives the track back.
AGAIN_MARK = "~"


def track_of(event_track: str | None) -> str | None:
    """The object an event row is about: its track, without the mark a later event by the same object carries."""
    return event_track.split(AGAIN_MARK, 1)[0] if event_track else event_track


def _over_ceiling(db: sqlite3.Connection, event: sqlite3.Row, occurred: datetime) -> bool:
    def raised(since: timedelta, limit: int) -> bool:
        return db.execute("SELECT COUNT(*) FROM (SELECT 1 FROM alarms WHERE rule_id=? AND camera_id=? AND occurred_at>? AND occurred_at<=? AND label NOT LIKE 'suppressed:%' LIMIT ?)",
                          (event["rule_id"], event["camera_id"], (occurred - since).isoformat(), occurred.isoformat(), limit)).fetchone()[0] >= limit
    return raised(timedelta(minutes=1), CEILING_A_MINUTE) or raised(timedelta(hours=1), CEILING_AN_HOUR)


def _summary_alarm(db: sqlite3.Connection, event: sqlite3.Row, occurred: datetime, held_back: int) -> str:
    """The one alarm that says a rule's alarms are being held back on a camera: in the inbox, to push devices and to webhooks. It runs
    none of the rule's actions (a relay is not pulsed, a message is not posted, to say that alarms were not sent)."""
    from .push import queue_for_alarm

    event_id, alarm_id, stamp = str(uuid.uuid4()), str(uuid.uuid4()), _now()
    label = f"{SUPPRESSED_LABEL_PREFIX}{held_back}"
    db.execute("INSERT INTO rule_events(id,rule_id,rule_name,camera_id,track_id,detection_id,label,condition_type,occurred_at,box_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
               (event_id, event["rule_id"], event["rule_name"], event["camera_id"], f"suppressed-{event_id}", None, label, event["condition_type"], occurred.isoformat(),
                '{"x":0,"y":0,"width":1,"height":1}'))
    db.execute(
        "INSERT INTO alarms(id,rule_event_id,rule_id,rule_name,camera_id,track_id,label,condition_type,occurred_at,box_json,clip_starts_at,clip_ends_at,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (alarm_id, event_id, event["rule_id"], event["rule_name"], event["camera_id"], None, label, event["condition_type"], occurred.isoformat(),
         '{"x":0,"y":0,"width":1,"height":1}', (occurred - CLIP_BEFORE).isoformat(), (occurred + CLIP_AFTER).isoformat(), stamp, stamp))
    _record(db, alarm_id, None, "created", {"rule_name": event["rule_name"], "camera_id": event["camera_id"], "held_back": held_back})
    _notify(db, alarm_id, "alarm.created", None)
    queue_for_alarm(db, alarm_id)
    return alarm_id


def _hold_back(db: sqlite3.Connection, event: sqlite3.Row, occurred: datetime) -> None:
    """Count an event whose alarm is not raised, and raise the summary alarm when one is due."""
    state = db.execute("SELECT held_back,last_summary_at FROM alarm_suppressions WHERE rule_id=? AND camera_id=?", (event["rule_id"], event["camera_id"])).fetchone()
    if state is None:
        db.execute("INSERT INTO alarm_suppressions(rule_id,camera_id,started_at,held_back,last_summary_at) VALUES(?,?,?,1,?)",
                   (event["rule_id"], event["camera_id"], occurred.isoformat(), occurred.isoformat()))
        _summary_alarm(db, event, occurred, 0)  # Said at once: from here on this rule's alarms on this camera are held back
        return
    held_back = int(state["held_back"]) + 1
    if occurred - _parse(state["last_summary_at"]) >= SUMMARY_EVERY:
        _summary_alarm(db, event, occurred, held_back)
        db.execute("UPDATE alarm_suppressions SET held_back=0,last_summary_at=? WHERE rule_id=? AND camera_id=?", (occurred.isoformat(), event["rule_id"], event["camera_id"]))
    else:
        db.execute("UPDATE alarm_suppressions SET held_back=? WHERE rule_id=? AND camera_id=?", (held_back, event["rule_id"], event["camera_id"]))


def _ceiling_cleared(db: sqlite3.Connection, event: sqlite3.Row, occurred: datetime) -> None:
    """The rule is under its ceiling again: what was held back since the last summary is said once, and the count is put away."""
    state = db.execute("SELECT held_back FROM alarm_suppressions WHERE rule_id=? AND camera_id=?", (event["rule_id"], event["camera_id"])).fetchone()
    if state is None:
        return
    db.execute("DELETE FROM alarm_suppressions WHERE rule_id=? AND camera_id=?", (event["rule_id"], event["camera_id"]))
    if int(state["held_back"]) > 1:  # (The first one held back was announced by the summary that began it)
        # Dated a millisecond before the event that ended the holding back: it speaks of what came before, and that event's own alarm
        # is raised next with the event's time. Given the same time, the two were put in order only by the moment each row was written,
        # to the millisecond, so written within one millisecond they came out in either order (the inbox, and a test that failed on main
        # three runs in nine).
        _summary_alarm(db, event, occurred - timedelta(milliseconds=1), int(state["held_back"]) - 1)


AGAIN_KINDS = {"fall"}


def event_track(event: Any) -> str | None:
    """The object a rule event is about, for whoever looks it up (an alarm, a PTZ follow, the list of events): the person's own track for
    every one of their falls. Other kinds' rows hold their track, or their own key, as written."""
    return track_of(event["track_id"]) if event["condition_type"] in AGAIN_KINDS else event["track_id"]


def create_alarm(db: sqlite3.Connection, rule_event_id: str, *, late: bool = False) -> str | None:
    """Raise the alarm for a rule event, inside the caller's transaction. None when the rule is over its ceiling on this camera (#514): the
    event stays recorded, no alarm is raised and nothing is sent.

    During a maintenance window for the camera (#234) the alarm is kept and marked with the window, but nothing goes out: no pop-in, webhook, push or rule action.
    The same holds for a ``late`` alarm: one for something long past, found when the rules worker caught up after being down (#514)."""
    from . import maintenance

    event = db.execute("SELECT * FROM rule_events WHERE id=?", (rule_event_id,)).fetchone()
    occurred = _parse(event["occurred_at"]).astimezone(timezone.utc)
    if event["rule_id"] is not None and event["condition_type"] not in NEVER_HELD_BACK:
        if _over_ceiling(db, event, occurred):
            _hold_back(db, event, occurred)
            return None
        _ceiling_cleared(db, event, occurred)
    alarm_id = str(uuid.uuid4())
    stamp = _now()
    window = maintenance.covering(db, event["camera_id"], occurred)
    db.execute(
        "INSERT INTO alarms(id,rule_event_id,rule_id,rule_name,camera_id,track_id,label,condition_type,occurred_at,box_json,clip_starts_at,clip_ends_at,created_at,updated_at,maintenance_window_id,maintenance_name) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (alarm_id, event["id"], event["rule_id"], event["rule_name"], event["camera_id"], event_track(event), event["label"], event["condition_type"],
         occurred.isoformat(), event["box_json"], (occurred - CLIP_BEFORE).isoformat(), (occurred + CLIP_AFTER).isoformat(), stamp, stamp,
         window["id"] if window else None, window["name"] if window else None),
    )
    if window is not None:
        _record(db, alarm_id, None, "created", {"rule_name": event["rule_name"], "camera_id": event["camera_id"], "maintenance": window["name"]})
        maintenance.count_held(db, window["id"], "alarm")
        return alarm_id
    if late:
        _record(db, alarm_id, None, "created", {"rule_name": event["rule_name"], "camera_id": event["camera_id"], "late": True})
        return alarm_id
    if db.execute("SELECT 1 FROM rules WHERE id=? AND pop_into_live=1", (event["rule_id"],)).fetchone():
        db.execute("INSERT INTO alarm_pop_ins(alarm_id) VALUES(?)", (alarm_id,))
    _record(db, alarm_id, None, "created", {"rule_name": event["rule_name"], "camera_id": event["camera_id"]})
    _notify(db, alarm_id, "alarm.created", None)
    from .push import queue_for_alarm
    from .rule_actions import queue_for_event
    queue_for_alarm(db, alarm_id)
    queue_for_event(db, event["id"], alarm_id)
    return alarm_id


def stretch_ended(db: sqlite3.Connection, rule_event_id: str, at: datetime) -> None:
    """An occupancy alarm's count has dropped back: the alarm records when (#513). Inside the caller's transaction; nothing is sent."""
    alarm = db.execute("SELECT id FROM alarms WHERE rule_event_id=?", (rule_event_id,)).fetchone()
    if alarm is not None:
        _record(db, alarm["id"], None, "ended", {"ended_at": at.astimezone(timezone.utc).isoformat()})
        db.execute("UPDATE alarms SET updated_at=? WHERE id=?", (_now(), alarm["id"]))


def remind(db: sqlite3.Connection, rule_event_id: str, at: datetime, since: datetime) -> None:
    """An occupancy stretch is still going after the rule's reminder interval: a note on its alarm and a notification to the devices that
    want it. Not a new alarm, and nothing for an alarm that has been resolved or was raised during maintenance."""
    from .push import queue_reminder

    alarm = db.execute("SELECT id,state,maintenance_window_id FROM alarms WHERE rule_event_id=?", (rule_event_id,)).fetchone()
    if alarm is None or alarm["state"] == "resolved" or alarm["maintenance_window_id"] is not None:
        return
    minutes = max(1, round((at - since).total_seconds() / 60))
    _record(db, alarm["id"], None, "reminded", {"at": at.astimezone(timezone.utc).isoformat(), "minutes": minutes})
    db.execute("UPDATE alarms SET updated_at=? WHERE id=?", (_now(), alarm["id"]))
    queue_reminder(db, alarm["id"], f"Still over the limit after {minutes} minute{'' if minutes == 1 else 's'}")


def _open_alarm(db: sqlite3.Connection, alarm_id: str) -> sqlite3.Row:
    alarm = db.execute("SELECT * FROM alarms WHERE id=?", (alarm_id,)).fetchone()
    if alarm is None:
        raise LookupError("Alarm not found")
    return alarm


def _change(alarm_id: str, apply) -> None:
    from .store import connect

    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            apply(db, _open_alarm(db, alarm_id))
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")


def acknowledge(alarm_id: str, actor_id: int) -> None:
    def apply(db: sqlite3.Connection, alarm: sqlite3.Row) -> None:
        if alarm["state"] != "new":
            raise AlarmError("Only a new alarm can be acknowledged")
        stamp = _now()
        db.execute("UPDATE alarms SET state='acknowledged',acknowledged_by=?,acknowledged_at=?,updated_at=? WHERE id=?", (actor_id, stamp, stamp, alarm_id))
        _record(db, alarm_id, actor_id, "acknowledged", {})
        _notify(db, alarm_id, "alarm.acknowledged", actor_id)
    _change(alarm_id, apply)


def assign(alarm_id: str, actor_id: int, assignee_id: int) -> None:
    def apply(db: sqlite3.Connection, alarm: sqlite3.Row) -> None:
        if alarm["state"] == "resolved":
            raise AlarmError("A resolved alarm cannot be assigned")
        assignee = db.execute("SELECT username FROM users WHERE id=?", (assignee_id,)).fetchone()
        if assignee is None:
            raise LookupError("User not found")
        stamp = _now()
        # Assigning someone also acknowledges an alarm nobody had acknowledged yet.
        db.execute("UPDATE alarms SET state='assigned',assigned_to=?,acknowledged_by=coalesce(acknowledged_by,?),acknowledged_at=coalesce(acknowledged_at,?),updated_at=? WHERE id=?",
                   (assignee_id, actor_id, stamp, stamp, alarm_id))
        _record(db, alarm_id, actor_id, "assigned", {"assigned_to": assignee["username"]})
        _notify(db, alarm_id, "alarm.assigned", actor_id)
    _change(alarm_id, apply)


def comment(alarm_id: str, actor_id: int, body: str) -> None:
    def apply(db: sqlite3.Connection, alarm: sqlite3.Row) -> None:
        db.execute("INSERT INTO alarm_comments(id,alarm_id,author_id,body,created_at) VALUES(?,?,?,?,?)", (str(uuid.uuid4()), alarm_id, actor_id, body, _now()))
        db.execute("UPDATE alarms SET updated_at=? WHERE id=?", (_now(), alarm_id))
        _record(db, alarm_id, actor_id, "commented", {"length": len(body)})
    _change(alarm_id, apply)


def resolve(alarm_id: str, actor_id: int, note: str | None) -> None:
    def apply(db: sqlite3.Connection, alarm: sqlite3.Row) -> None:
        if alarm["state"] == "resolved":
            raise AlarmError("The alarm is already resolved")
        stamp = _now()
        if note:
            db.execute("INSERT INTO alarm_comments(id,alarm_id,author_id,body,created_at) VALUES(?,?,?,?,?)", (str(uuid.uuid4()), alarm_id, actor_id, note, stamp))
        db.execute("UPDATE alarms SET state='resolved',resolved_by=?,resolved_at=?,updated_at=? WHERE id=?", (actor_id, stamp, stamp, alarm_id))
        _record(db, alarm_id, actor_id, "resolved", {"with_note": bool(note)})
        _notify(db, alarm_id, "alarm.resolved", actor_id)
    _change(alarm_id, apply)


def delete(alarm_id: str, actor_id: int) -> None:
    def apply(db: sqlite3.Connection, alarm: sqlite3.Row) -> None:
        db.execute("DELETE FROM alarms WHERE id=?", (alarm_id,))
        audit_record(db, actor_id, "alarm_deleted", "alarm", alarm_id, rule_name=alarm["rule_name"], camera_id=alarm["camera_id"], state=alarm["state"])
    _change(alarm_id, apply)


def resolved_footage_days(db: sqlite3.Connection) -> int:
    row = db.execute("SELECT resolved_footage_days FROM alarm_settings WHERE singleton_id=1").fetchone()
    return int(row[0]) if row else 30


def settings(db: sqlite3.Connection) -> dict[str, int]:
    row = db.execute("SELECT resolved_footage_days,history_days FROM alarm_settings WHERE singleton_id=1").fetchone()
    return {"resolved_footage_days": int(row[0]) if row else 30, "history_days": int(row[1]) if row else HISTORY_DAYS}


def resolved_kept_since(db: sqlite3.Connection, now: datetime) -> str:
    """Alarms resolved after this time still keep their footage."""
    return _stamp(now - timedelta(days=resolved_footage_days(db)))  # Compared with resolved_at, so in the same form


def protects_footage(db: sqlite3.Connection, camera_id: str, starts_at: str, ends_at: str, kept_since: str) -> bool:
    """Whether an open, or recently resolved, alarm's clip overlaps this recorded interval."""
    return db.execute(
        "SELECT 1 FROM alarms WHERE camera_id=? AND clip_starts_at<? AND clip_ends_at>? AND (resolved_at IS NULL OR resolved_at>?) LIMIT 1",
        (camera_id, ends_at, starts_at, kept_since),
    ).fetchone() is not None


def alarm_view(db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    return alarm_views(db, [row])[0]


def alarm_views(db: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    """The views of many alarms with two queries in all, for the names of the people and cameras they mention: the alarm list, which every
    open browser tab asks for every five seconds, used to make two queries for each alarm it returned (#349)."""
    people = {row[key] for row in rows for key in ("assigned_to", "acknowledged_by", "resolved_by") if row[key] is not None}
    cameras = {row["camera_id"] for row in rows}
    names = dict(db.execute(f"SELECT id,username FROM users WHERE id IN ({','.join('?' * len(people))})", tuple(people)).fetchall()) if people else {}
    camera_names = dict(db.execute(f"SELECT id,name FROM cameras WHERE id IN ({','.join('?' * len(cameras))})", tuple(cameras)).fetchall()) if cameras else {}
    return [{
        "id": row["id"], "state": row["state"], "occurred_at": row["occurred_at"], "rule_id": row["rule_id"], "rule_name": row["rule_name"],
        "condition_type": row["condition_type"], "camera_id": row["camera_id"], "camera_name": camera_names.get(row["camera_id"]),
        "track_id": row["track_id"], "label": row["label"], "box": json.loads(row["box_json"]),
        "assigned_to": names.get(row["assigned_to"]), "acknowledged_by": names.get(row["acknowledged_by"]), "acknowledged_at": row["acknowledged_at"],
        "resolved_by": names.get(row["resolved_by"]), "resolved_at": row["resolved_at"], "created_at": row["created_at"], "updated_at": row["updated_at"],
        "maintenance": {"id": row["maintenance_window_id"], "name": row["maintenance_name"]} if row["maintenance_window_id"] else None,
    } for row in rows]


def alarm_detail(db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    camera_id = row["camera_id"]
    covering = db.execute(
        "SELECT id FROM recording_segments WHERE camera_id=? AND starts_at<=? AND ends_at>? AND unavailable_at IS NULL ORDER BY starts_at DESC LIMIT 1",
        (camera_id, row["occurred_at"], row["occurred_at"])).fetchone()
    segments = db.execute(
        "SELECT id,starts_at,ends_at FROM recording_segments WHERE camera_id=? AND starts_at<? AND ends_at>? AND unavailable_at IS NULL ORDER BY starts_at LIMIT 20",
        (camera_id, row["clip_ends_at"], row["clip_starts_at"])).fetchall()
    comments = db.execute(
        "SELECT c.id,c.body,c.created_at,u.username AS author FROM alarm_comments c LEFT JOIN users u ON u.id=c.author_id WHERE c.alarm_id=? ORDER BY c.created_at,c.id",
        (row["id"],)).fetchall()
    history = db.execute(
        "SELECT h.action,h.details_json,h.occurred_at,u.username AS actor FROM alarm_history h LEFT JOIN users u ON u.id=h.actor_id WHERE h.alarm_id=? ORDER BY h.id",
        (row["id"],)).fetchall()
    return {
        **alarm_view(db, row),
        "snapshot_url": (f"/api/cameras/{camera_id}/segments/{covering['id']}/snapshot?at={quote(row['occurred_at'])}" if covering else None),
        "clip": {
            "starts_at": row["clip_starts_at"], "ends_at": row["clip_ends_at"],
            "segments": [{"id": segment["id"], "starts_at": segment["starts_at"], "ends_at": segment["ends_at"],
                          "media_url": f"/api/cameras/{camera_id}/segments/{segment['id']}/media"} for segment in segments],
            "note": None if segments else "No recorded footage covers this alarm yet; footage appears once its recording is indexed.",
        },
        "comments": [dict(comment) for comment in comments],
        "history": [{"action": entry["action"], "actor": entry["actor"], "occurred_at": entry["occurred_at"], "details": json.loads(entry["details_json"])} for entry in history],
    }


# --- History (#349) ----------------------------------------------------------------------------------------------------------------------

HISTORY_BATCH = 500  # Rows changed per write transaction, so the pass never holds the write lock for long

# An alarm in a case, or whose clip has footage under a hold, is evidence someone chose to keep: the pass leaves it as it is.
_KEPT = ("(EXISTS (SELECT 1 FROM case_items i WHERE i.kind='alarm' AND i.ref=alarms.id AND i.removed_at IS NULL) OR EXISTS ("
         "SELECT 1 FROM recording_holds h JOIN recording_segments s ON s.id=h.segment_id WHERE h.released_at IS NULL "
         "AND (h.expires_at IS NULL OR h.expires_at>?) AND s.camera_id=alarms.camera_id AND s.starts_at<alarms.clip_ends_at AND s.ends_at>alarms.clip_starts_at))")


def prune_history(now: datetime | None = None) -> dict[str, int]:
    """Close alarms nobody has resolved in ``UNHANDLED_DAYS``, then remove resolved alarms and rule events older than the history period.

    A resolved alarm also keeps its footage for ``resolved_footage_days``; it is kept at least that long too, so removing it never shortens
    what was promised. Alarms in a case or over held footage are neither closed nor removed. Each step reads what is due first and takes the
    write lock only when there is something to do (#280), a batch at a time."""
    from .store import connect, has_row

    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    moment = now.isoformat()
    done = {"closed": 0, "removed_alarms": 0, "removed_rule_events": 0}
    with connect() as db:
        configured = settings(db)
        unhandled_before = (now - timedelta(days=UNHANDLED_DAYS)).isoformat()
        resolved_before = _stamp(now - timedelta(days=max(configured["history_days"], configured["resolved_footage_days"])))
        events_before = (now - timedelta(days=configured["history_days"])).isoformat()

        open_due = f"FROM alarms WHERE state IN ('new','acknowledged','assigned') AND occurred_at<? AND NOT {_KEPT}"
        while has_row(db, f"SELECT 1 {open_due} LIMIT 1", (unhandled_before, moment)):
            ids = [row[0] for row in db.execute(f"SELECT id {open_due} LIMIT ?", (unhandled_before, moment, HISTORY_BATCH))]
            db.execute("BEGIN IMMEDIATE")
            try:
                stamp = _now()
                for alarm_id in ids:
                    db.execute("UPDATE alarms SET state='resolved',resolved_by=NULL,resolved_at=?,updated_at=? WHERE id=? AND state!='resolved'", (stamp, stamp, alarm_id))
                    _record(db, alarm_id, None, "auto_resolved", {"after_days": UNHANDLED_DAYS})
                    _notify(db, alarm_id, "alarm.resolved", None)
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
            done["closed"] += len(ids)

        resolved_due = f"FROM alarms WHERE resolved_at IS NOT NULL AND resolved_at<? AND NOT {_KEPT}"
        while has_row(db, f"SELECT 1 {resolved_due} LIMIT 1", (resolved_before, moment)):
            ids = [row[0] for row in db.execute(f"SELECT id {resolved_due} LIMIT ?", (resolved_before, moment, HISTORY_BATCH))]
            db.execute("BEGIN IMMEDIATE")
            try:
                db.executemany("DELETE FROM alarms WHERE id=?", [(alarm_id,) for alarm_id in ids])  # Comments and history go with them
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
            done["removed_alarms"] += len(ids)

        events_due = "FROM rule_events WHERE occurred_at<? AND NOT EXISTS (SELECT 1 FROM alarms a WHERE a.rule_event_id=rule_events.id)"
        while has_row(db, f"SELECT 1 {events_due} LIMIT 1", (events_before,)):
            ids = [row[0] for row in db.execute(f"SELECT id {events_due} LIMIT ?", (events_before, HISTORY_BATCH))]
            db.execute("BEGIN IMMEDIATE")
            try:
                db.executemany("DELETE FROM rule_events WHERE id=?", [(event_id,) for event_id in ids])
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
            done["removed_rule_events"] += len(ids)
        if done["removed_alarms"] or done["removed_rule_events"]:
            audit_record(db, None, "alarm_history_pruned", "alarm_settings", "1", **{**done, "history_days": configured["history_days"]})
    return done
