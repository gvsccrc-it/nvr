"""Rules over detections and tracks.

A rule watches cameras (listed directly, or as members of a chosen group) for
objects of chosen classes meeting one condition:

- ``zone_entry``: the object's centre is inside the zone (appearing inside counts);
- ``line_crossing``: the centre crosses the line segment, in the chosen direction.
  ``forward`` is the direction of the arrow the interface draws: rightwards for a
  line drawn top to bottom, upwards for a line drawn left to right;
- ``loitering``: the centre stays inside the zone for the dwell time;
- ``wrong_way``: inside the zone, the centre travels at least ``WRONG_WAY_DISTANCE``
  of the frame against the expected direction from the furthest point it reached.

A condition is evaluated over a whole track, so each object produces at most one
rule event per rule. The earliest moment that meets the condition, falls inside
the rule's schedule and is not within the cooldown of another event on the same
camera becomes the event. A saved rule never fires for moments before it was last
saved. Every rule event raises an alarm (see ``app.alarms``). Test mode replays
the same evaluation over stored tracks without writing.

An ``external_event`` rule is not about objects either: it fires when an event from a building system (a door forced, a panic button; see
``app.external_events``) is tied to a camera it watches, filtered by source, event type and subject, with the usual schedule and cooldown. Test mode
replays the events kept.

A ``tamper`` rule is not about objects. It fires when camera tamper detection (see ``app.tamper``) confirms a covered,
moved or defocused camera, once per detection and for the kinds the rule lists (all three if it lists none): its schedule,
cooldown and scope apply as to any rule, and it raises an alarm labelled with the kind. Test mode replays the tamper
incidents of the last day.

A ``plate`` rule is not about object classes either. It names a watch list (see ``app.plates``): on a deny list it fires when a plate read on a camera it watches
matches an entry that has not expired, on an allow list when the read matches no entry (a plate that is on the list does nothing). It fires once per
track, with the usual schedule, cooldown and scope, and raises an alarm labelled with the plate. Test mode replays the reads kept.

A ``fall`` rule is not about object classes either. It fires when fall detection (see ``app.falls``) decides that a person on a camera it watches has fallen and stayed down,
once per fall, with the usual schedule, cooldown and scope, and raises an alarm labelled "Person fell". Test mode replays the falls kept.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from . import detection_thinning, occupancy
from .alarms import PLATE_LABEL_PREFIX, create_alarm
from .scheduling import mode_at
from .store import connect
from app.clock import parse as _parse

logger = logging.getLogger("nvr.rules")

WRONG_WAY_DISTANCE = 0.1
# An object counts as still while its centre stays within this share of the frame of where it stopped.
STILL_RADIUS = 0.03
TAMPER_KINDS = ("covered", "moved", "defocused")
FULL_FRAME = '{"x":0,"y":0,"width":1,"height":1}'
DIRECTIONS = {"right": (1.0, 0.0), "left": (-1.0, 0.0), "down": (0.0, 1.0), "up": (0.0, -1.0)}
BATCH_SIZE = 5000

# A camera's groups: its policy group and every group it browses in.
CAMERA_GROUPS_SQL = ("SELECT group_id FROM cameras WHERE id=? AND group_id IS NOT NULL "
                     "UNION SELECT group_id FROM camera_group_memberships WHERE camera_id=?")


@dataclass(frozen=True)
class Rule:
    id: str
    name: str
    enabled: bool
    camera_ids: frozenset[str]
    group_ids: frozenset[str]
    condition_type: str
    condition: dict[str, Any]
    classes: frozenset[str]
    schedule: dict[str, Any] | None
    cooldown: timedelta
    active_from: datetime

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Rule":
        return cls(
            id=row["id"], name=row["name"], enabled=bool(row["enabled"]),
            camera_ids=frozenset(json.loads(row["camera_ids_json"])), group_ids=frozenset(json.loads(row["group_ids_json"])),
            condition_type=row["condition_type"], condition=json.loads(row["condition_json"]),
            classes=frozenset(json.loads(row["classes_json"])),
            schedule=json.loads(row["schedule_json"]) if row["schedule_json"] else None,
            cooldown=timedelta(seconds=int(row["cooldown_seconds"])), active_from=_parse(row["active_from"]),
        )

    def watches(self, camera_id: str, groups: Iterable[str], label: str) -> bool:
        in_scope = camera_id in self.camera_ids or not self.group_ids.isdisjoint(groups)
        return in_scope and label in self.classes

    def watches_camera(self, camera_id: str, groups: Iterable[str]) -> bool:
        return camera_id in self.camera_ids or not self.group_ids.isdisjoint(groups)

    def scheduled(self, at: datetime) -> bool:
        if self.schedule is None:
            return True
        intervals = [{**interval, "mode": "continuous"} for interval in self.schedule["intervals"]]
        return mode_at(intervals, self.schedule["timezone"], at) != "disabled"


@dataclass(frozen=True)
class PathPoint:
    detection_id: int
    at: datetime
    x: float
    y: float
    box: dict[str, float]


def path_from_rows(rows: Iterable[sqlite3.Row]) -> list[PathPoint]:
    return [PathPoint(row["id"], _parse(row["detected_at"]), row["box_x"] + row["box_width"] / 2, row["box_y"] + row["box_height"] / 2,
                      {"x": row["box_x"], "y": row["box_y"], "width": row["box_width"], "height": row["box_height"]}) for row in rows]


def _inside(zone: dict[str, float], point: PathPoint) -> bool:
    return zone["x"] <= point.x <= zone["x"] + zone["width"] and zone["y"] <= point.y <= zone["y"] + zone["height"]


# Each condition is a small state machine fed one point of an object's path at a time: ``step(point)`` says whether that point is a
# moment the condition is met. Evaluating a whole path is feeding it every point in order, so a path read in pieces across passes
# (see ``_Follower``) gives exactly the moments the whole path would.
Step = Callable[[PathPoint], bool]


def _zone_entry_steps(condition: dict[str, Any]) -> Step:
    zone = condition["zone"]
    was_inside = False

    def step(point: PathPoint) -> bool:
        nonlocal was_inside
        inside = _inside(zone, point)
        entered = inside and not was_inside
        was_inside = inside
        return entered
    return step


def _line_crossing_steps(condition: dict[str, Any]) -> Step:
    line, direction = condition["line"], condition["direction"]
    ax, ay, bx, by = line["x1"], line["y1"], line["x2"], line["y2"]
    dx, dy = bx - ax, by - ay
    length_squared = dx * dx + dy * dy
    # The forward normal (screen coordinates, y grows downwards).
    nx, ny = dy, -dx
    before: PathPoint | None = None

    def step(after: PathPoint) -> bool:
        nonlocal before
        previous, before = before, after
        if previous is None:
            return False
        side_before = (previous.x - ax) * nx + (previous.y - ay) * ny
        side_after = (after.x - ax) * nx + (after.y - ay) * ny
        forward = side_before < 0 <= side_after
        reverse = side_before >= 0 > side_after
        if not (forward or reverse) or (direction == "forward" and not forward) or (direction == "reverse" and not reverse):
            return False
        fraction = side_before / (side_before - side_after)
        cross_x = previous.x + (after.x - previous.x) * fraction
        cross_y = previous.y + (after.y - previous.y) * fraction
        along = ((cross_x - ax) * dx + (cross_y - ay) * dy) / length_squared
        return 0 <= along <= 1
    return step


def _loitering_steps(condition: dict[str, Any]) -> Step:
    zone, dwell = condition["zone"], timedelta(seconds=condition["dwell_seconds"])
    entered: datetime | None = None
    reported = False

    def step(point: PathPoint) -> bool:
        nonlocal entered, reported
        if not _inside(zone, point):
            entered, reported = None, False
            return False
        entered = entered or point.at
        if not reported and point.at - entered >= dwell:
            reported = True
            return True
        return False
    return step


def _wrong_way_steps(condition: dict[str, Any]) -> Step:
    zone = condition["zone"]
    ex, ey = DIRECTIONS[condition["direction"]]
    furthest: float | None = None
    reported = False

    def step(point: PathPoint) -> bool:
        nonlocal furthest, reported
        if not _inside(zone, point):
            furthest, reported = None, False
            return False
        progress = point.x * ex + point.y * ey
        furthest = progress if furthest is None else max(furthest, progress)
        if not reported and furthest - progress >= WRONG_WAY_DISTANCE:
            reported = True
            return True
        return False
    return step


def _inactivity_steps(condition: dict[str, Any]) -> Step:
    """The first moment an object has stayed put (inside the zone, if there is one) for the set time; it can fire again only after the object has moved."""
    zone, still_for = condition.get("zone"), timedelta(seconds=condition["still_seconds"])
    anchor: PathPoint | None = None
    reported = False

    def step(point: PathPoint) -> bool:
        nonlocal anchor, reported
        if zone is not None and not _inside(zone, point):
            anchor, reported = None, False
            return False
        if anchor is None or math.hypot(point.x - anchor.x, point.y - anchor.y) > STILL_RADIUS:
            anchor, reported = point, False
            return False
        if not reported and point.at - anchor.at >= still_for:
            reported = True
            return True
        return False
    return step


_CONDITIONS: dict[str, Callable[[dict[str, Any]], Step]] = {"zone_entry": _zone_entry_steps, "line_crossing": _line_crossing_steps, "loitering": _loitering_steps,
                                                            "wrong_way": _wrong_way_steps, "inactivity": _inactivity_steps}


def _moments(steps: Step, path: Iterable[PathPoint]) -> list[PathPoint]:
    return [point for point in path if steps(point)]


def _inactivity(condition: dict[str, Any], path: list[PathPoint]) -> list[PathPoint]:
    return _moments(_inactivity_steps(condition), path)


def condition_steps(rule: Rule) -> Step:
    """The rule's condition as a machine to feed a path's points to, one at a time and in order, without holding the path."""
    return _CONDITIONS[rule.condition_type](rule.condition)


def condition_moments(rule: Rule, path: list[PathPoint]) -> list[PathPoint]:
    """Every moment along a track's path that meets the rule's condition, in order."""
    return _moments(_CONDITIONS[rule.condition_type](rule.condition), path)


def _eligible(rule: Rule, point: PathPoint, since: datetime | None, until: datetime | None = None) -> bool:
    return (since is None or point.at >= since) and (until is None or point.at < until) and rule.scheduled(point.at)


def eligible_moments(rule: Rule, path: list[PathPoint], *, since: datetime | None, until: datetime | None = None) -> list[PathPoint]:
    """Moments that meet the condition inside the schedule and [since, until); the cooldown is applied after."""
    return [point for point in condition_moments(rule, path) if _eligible(rule, point, since, until)]


def choose_moment(rule: Rule, moments: list[PathPoint], cooled: Callable[[datetime], bool]) -> PathPoint | None:
    """The first moment no other event on the camera is within the cooldown of."""
    return next((point for point in moments if not (rule.cooldown and cooled(point.at))), None)


def load_rules(db: sqlite3.Connection) -> list[Rule]:
    rules = []
    for row in db.execute("SELECT * FROM rules WHERE enabled=1 ORDER BY created_at,id"):
        try:
            rules.append(Rule.from_row(row))
        except (ValueError, KeyError, TypeError):
            logger.exception("Rule %s cannot be read; it is skipped", row["id"])
    return rules


def _track_path(db: sqlite3.Connection, track_id: str) -> list[PathPoint]:
    # A point for each analysed frame: a still object's thinned rows stand for the frames between them (#512).
    return path_from_rows(detection_thinning.expand(db, db.execute(_ROW_SQL + " ORDER BY detected_at,id", (track_id,))))


class _Follower:
    """How far one rule has got along one object's path: the condition's state, the moments found so far, and the last point it was fed.

    The live pass used to read an object's whole path, from the first moment it was seen, for every new frame: 2 seconds a pass for twenty
    vehicles parked for a day, with a frame arriving every two seconds, so alarms on every camera ran late (#347). A follower is fed only
    the points stored since the last pass. It is kept in memory: after a restart, or whenever what it remembers no longer matches the
    stored path, it is rebuilt from the whole path once."""
    __slots__ = ("fingerprint", "steps", "moments", "count", "last")

    def __init__(self, rule: Rule) -> None:
        self.fingerprint = _fingerprint(rule)
        self.steps = _CONDITIONS[rule.condition_type](rule.condition)
        self.moments: list[PathPoint] = []
        self.count = 0  # Points fed so far; equal to the track's stored count when nothing was missed or removed
        self.last: tuple[str, int] | None = None  # (detected_at as stored, id) of the last point fed: the path's order

    def feed(self, rule: Rule, rows: Iterable[Any]) -> None:
        for row in rows:
            key = (row["detected_at"], row["id"])
            if self.last is not None and key <= self.last:
                continue
            self.last = key
            self.count += 1
            point = path_from_rows((row,))[0]
            if self.steps(point) and _eligible(rule, point, rule.active_from):
                self.moments.append(point)
        del self.moments[:-MAX_REMEMBERED_MOMENTS]


def _fingerprint(rule: Rule) -> str:
    """What a follower's state depends on. A rule that is edited starts again from the whole path."""
    return json.dumps([rule.condition_type, rule.condition, rule.schedule, rule.active_from.isoformat()], sort_keys=True, default=str)


MAX_FOLLOWERS = 20_000  # Rules times objects in view; the least recently used go first
MAX_REMEMBERED_MOMENTS = 1_000  # For an object that meets a condition again and again while the rule is cooling down
_followers: dict[tuple[str, str, str], _Follower] = {}
_followers_lock = threading.Lock()
_ROW_SQL = "SELECT id,track_id,detected_at,box_x,box_y,box_width,box_height,stands_for FROM ai_detections WHERE track_id=?"


def _track_moments(db: sqlite3.Connection, database: str, track: sqlite3.Row, watching: list[Rule]) -> list[tuple[Rule, list[PathPoint]]]:
    """The eligible moments of each watching rule along this track, reading only the points none of them has seen yet."""
    with _followers_lock:
        return _follow(db, database, track, watching)


def _stored_count(db: sqlite3.Connection, track_id: str) -> int:
    row = db.execute("SELECT detection_count FROM ai_tracks WHERE id=?", (track_id,)).fetchone()
    return int(row[0]) if row else 0


def _follow(db: sqlite3.Connection, database: str, track: sqlite3.Row, watching: list[Rule]) -> list[tuple[Rule, list[PathPoint]]]:
    followers: list[tuple[Rule, _Follower]] = []
    for rule in watching:
        key = (database, rule.id, track["id"])
        try:
            follower = _followers.pop(key, None)
            if follower is None or follower.fingerprint != _fingerprint(rule):
                follower = _Follower(rule)
        except Exception:  # noqa: BLE001 - one unreadable rule must not stop the others
            logger.exception("Rule %s could not be evaluated; it is skipped", rule.id)
            continue
        _followers[key] = follower  # Re-inserted: the most recently used are last
        followers.append((rule, follower))
    starts = [follower.last for _, follower in followers]
    everything = _ROW_SQL + " ORDER BY detected_at,id"
    # The AI worker stores points while this reads, so the count is taken before and after: a follower that missed nothing has been fed
    # at least the first and at most the second.
    fewest = _stored_count(db, track["id"])
    if followers and all(start is not None for start in starts):
        earliest = min(start[0] for start in starts if start is not None)
        # New rows stand only for themselves, so this is what was stored; thinned rows (read again after a restart) come back as the
        # frames they stand for, which is what a track's count counts.
        rows = detection_thinning.expand(db, db.execute(_ROW_SQL + " AND detected_at>=? ORDER BY detected_at,id", (track["id"], earliest)))
        whole: list[Any] | None = None
    else:
        rows = whole = detection_thinning.expand(db, db.execute(everything, (track["id"],)))
    most = _stored_count(db, track["id"])
    found = []
    for rule, follower in followers:
        try:
            follower.feed(rule, rows)
            if not fewest <= follower.count <= most:
                # A point was stored out of order, or points were removed: what it remembers is not the stored path. Start again from all of it.
                if whole is None:
                    whole = detection_thinning.expand(db, db.execute(everything, (track["id"],)))
                follower = _followers[(database, rule.id, track["id"])] = _Follower(rule)
                follower.feed(rule, whole)
        except Exception:  # noqa: BLE001 - one unreadable rule must not stop the others
            logger.exception("Rule %s could not be evaluated; it is skipped", rule.id)
            _followers.pop((database, rule.id, track["id"]), None)
            continue
        if follower.moments:
            found.append((rule, list(follower.moments)))
    while len(_followers) > MAX_FOLLOWERS:
        del _followers[next(iter(_followers))]
    return found


def _camera_groups(db: sqlite3.Connection, camera_id: str) -> set[str]:
    return {row[0] for row in db.execute(CAMERA_GROUPS_SQL, (camera_id, camera_id))}


class _Counting:
    """One occupancy rule's running count on one camera (``occupancy.Stretch``), with what it was built for and when it was last fed."""
    __slots__ = ("fingerprint", "stretch", "fed_at")

    def __init__(self, fingerprint: str, stretch: occupancy.Stretch) -> None:
        self.fingerprint, self.stretch, self.fed_at = fingerprint, stretch, time.monotonic()


LATE_AFTER = timedelta(minutes=10)  # An event this far behind the newest detection stored is recorded, and notifies no one
_counting: dict[tuple[str, str, str], _Counting] = {}  # (database file, rule, camera): kept in memory, rebuilt from the stored detections after a restart


def _open_stretch(db: sqlite3.Connection, rule_id: str, camera_id: str) -> sqlite3.Row | None:
    """The rule's last occupancy event on the camera, if its stretch has not been recorded as ended."""
    row = db.execute("SELECT id,occurred_at,ended_at FROM rule_events WHERE rule_id=? AND camera_id=? AND condition_type='occupancy' AND label='occupancy' ORDER BY occurred_at DESC LIMIT 1",
                     (rule_id, camera_id)).fetchone()
    return row if row is not None and row["ended_at"] is None else None


def _begin_counting(db: sqlite3.Connection, rule: Rule, camera_id: str, latest: datetime, up_to_id: int) -> tuple[occupancy.Stretch, list[tuple[str, datetime]]]:
    """A count started from the stored detections of the rule's set time (the worker has restarted, the rule was edited, or the camera
    has had nothing for longer than that). A stretch the rule already reported and never saw end is carried on, not reported again."""
    stretch = occupancy.Stretch(rule.condition)
    start, _ = occupancy.window_for(rule.condition, latest)
    rows, stretch.newest = occupancy.rows_since(db, camera_id, rule.classes, start.isoformat(), None, up_to_id)
    stretch.add(rows)
    first = min(stretch.by_second, default=None)
    events = stretch.advance(int(latest.timestamp()))
    if _open_stretch(db, rule.id, camera_id) is None:
        return stretch, events
    if stretch.streak_start is not None and first is not None and stretch.streak_start <= first:
        # Over the limit for as far back as was read: the stretch that was reported is still going.
        stretch.issued = stretch.streak_start
        stretch.reminded = stretch.settled
        return stretch, [event for event in events if event[0] != "over"]
    return stretch, [("ended", latest), *events]  # It dropped back while nobody was counting


def _occupancy_events(db: sqlite3.Connection, database: str, rules: list[Rule], after_id: int, up_to_id: int) -> list[tuple[Rule, str, str, datetime]]:
    """What each occupancy rule's count has come to on the cameras that had new detections in this pass: (rule, camera, what, when), where
    what is "over" (a stretch has lasted the set time), "reminder" or "ended". A camera with nothing new is not read at all (#513)."""
    watching = [rule for rule in rules if rule.condition_type == "occupancy"]
    if not watching:
        _counting.clear()
        return []
    newest = {row["camera_id"]: (_parse(row["newest"]), row["oldest"]) for row in db.execute(
        "SELECT camera_id,MAX(detected_at) AS newest,MIN(detected_at) AS oldest FROM ai_detections WHERE id>? AND id<=? GROUP BY camera_id", (after_id, up_to_id))}
    events: list[tuple[Rule, str, str, datetime]] = []
    for camera_id, (latest, oldest) in newest.items():
        groups = _camera_groups(db, camera_id)
        for rule in watching:
            if not rule.watches_camera(camera_id, groups):
                continue
            key = (database, rule.id, camera_id)
            try:
                fingerprint = _fingerprint(rule) + json.dumps(sorted(rule.classes))
                counting = _counting.get(key)
                start, _ = occupancy.window_for(rule.condition, latest)
                # Started again when what it has no longer follows on: nothing for longer than the set time, or detections stored out of
                # the order they happened (footage analysed late), which a running count cannot take in.
                if (counting is None or counting.fingerprint != fingerprint or counting.stretch.newest is None or _parse(counting.stretch.newest[0]) < start
                        or oldest < counting.stretch.newest[0]):
                    stretch, found = _begin_counting(db, rule, camera_id, latest, up_to_id)
                    counting = _counting[key] = _Counting(fingerprint, stretch)
                else:
                    rows, counting.stretch.newest = occupancy.rows_since(db, camera_id, rule.classes, counting.stretch.newest[0], counting.stretch.newest, up_to_id)
                    counting.stretch.add(rows)
                    found = counting.stretch.advance(int(latest.timestamp()))
                counting.fed_at = time.monotonic()
                events.extend((rule, camera_id, what, at) for what, at in found)
            except Exception:  # noqa: BLE001 - one unreadable rule must not stop the others
                logger.exception("Rule %s could not be evaluated; it is skipped", rule.id)
                _counting.pop(key, None)
    return events


def _forget_counts(database: str) -> None:
    for key in [key for key in _counting if key[0] == database]:
        del _counting[key]


def _occupancy_gone_quiet(database: str, rules: list[Rule] | None) -> list[tuple[Rule, str, str, datetime]]:
    """Reported stretches on cameras that have had no detection at all for ``occupancy.END_QUIET`` seconds: they have ended. In memory
    only; ``rules`` is None when the caller has not loaded them (nothing new was stored), and then they are found by id."""
    quiet = [(key, counting) for key, counting in _counting.items() if key[0] == database and time.monotonic() - counting.fed_at > occupancy.END_QUIET]
    events = []
    for key, counting in quiet:
        del _counting[key]
        for what, at in counting.stretch.quiet():
            rule = next((rule for rule in rules or () if rule.id == key[1]), None)
            events.append((rule if rule is not None else key[1], key[2], what, at))
    return events  # type: ignore[return-value]


def _record_occupancy(db: sqlite3.Connection, rule: Rule | str, camera_id: str, what: str, at: datetime, late: bool = False) -> None:
    """Write one thing an occupancy count came to, inside the caller's transaction."""
    from . import alarms

    rule_id = rule if isinstance(rule, str) else rule.id
    if what == "over":
        if isinstance(rule, str) or at < rule.active_from or not rule.scheduled(at):
            return
        cooldown = max(rule.cooldown, occupancy.MIN_COOLDOWN)
        if db.execute("SELECT 1 FROM rule_events WHERE rule_id=? AND camera_id=? AND occurred_at>? AND occurred_at<? LIMIT 1",
                      (rule.id, camera_id, (at - cooldown).isoformat(), (at + cooldown).isoformat())).fetchone():
            return
        event_id = str(uuid.uuid4())
        box = json.dumps(rule.condition.get("zone") or occupancy.FULL_FRAME, separators=(",", ":"))
        if db.execute("INSERT OR IGNORE INTO rule_events(id,rule_id,rule_name,camera_id,track_id,detection_id,label,condition_type,occurred_at,box_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (event_id, rule.id, rule.name, camera_id, f"occupancy-{rule.id}-{int(at.timestamp())}", None, "occupancy", "occupancy", at.isoformat(), box)).rowcount:
            create_alarm(db, event_id, late=late)
        return
    stretch = _open_stretch(db, rule_id, camera_id)
    if stretch is None:
        return  # Its report was held back (the rule's quiet time, or its schedule): there is no alarm to add to
    if what == "ended":
        db.execute("UPDATE rule_events SET ended_at=? WHERE id=?", (at.isoformat(), stretch["id"]))
        alarms.stretch_ended(db, stretch["id"], at)
    elif what == "reminder" and not isinstance(rule, str):
        alarms.remind(db, stretch["id"], at, _parse(stretch["occurred_at"]))


def _replay_occupancy(rule: Rule, start: datetime, end: datetime) -> list[dict[str, Any]]:
    with connect() as db:
        cameras = db.execute("SELECT id,name FROM cameras ORDER BY name,id").fetchall()
        events = []
        for camera in cameras:
            if not rule.watches_camera(camera["id"], _camera_groups(db, camera["id"])):
                continue
            rows = occupancy.window_rows(db, camera["id"], rule.classes, start - timedelta(seconds=rule.condition["for_seconds"] + occupancy.WINDOW_MARGIN), end)
            last = None
            for at in occupancy.exceedances(rows, rule.condition):
                if not (start <= at < end) or at < rule.active_from or not rule.scheduled(at):
                    continue
                if last is not None and at - last < max(rule.cooldown, occupancy.MIN_COOLDOWN):
                    continue
                last = at
                events.append({"camera_id": camera["id"], "camera_name": camera["name"], "track_id": None, "label": "occupancy", "occurred_at": at.isoformat(),
                               "box": rule.condition.get("zone") or occupancy.FULL_FRAME})
    return sorted(events, key=lambda event: event["occurred_at"])


def process_pending(batch_size: int = BATCH_SIZE) -> int:
    """Evaluate rules over detections stored since the last pass; return how many were evaluated.

    Evaluation reads without holding the write lock, so detection writes are never
    held up; only recording the resulting events and advancing the cursor takes it.
    """
    with connect() as db:
        cursor = db.execute("SELECT last_detection_id FROM rules_cursor WHERE singleton_id=1").fetchone()[0]
        fresh = db.execute("SELECT id,track_id FROM ai_detections WHERE id>? ORDER BY id LIMIT ?", (cursor, batch_size)).fetchall()
        database = str(db.execute("PRAGMA database_list").fetchone()[2])  # Followers and occupancy counts are kept per database file
        if not fresh:
            # Nothing new to evaluate. A crowd that has left a camera altogether stores nothing either: its stretch is ended here (#513).
            quiet = _occupancy_gone_quiet(database, None)
            if quiet:
                db.execute("BEGIN IMMEDIATE")
                try:
                    for rule, camera_id, what, at in quiet:
                        _record_occupancy(db, rule, camera_id, what, at)
                except BaseException:
                    db.execute("ROLLBACK")
                    raise
                db.execute("COMMIT")
            return 0
        rules = load_rules(db)
        pending: list[tuple[Rule, sqlite3.Row, list[PathPoint]]] = []
        for track_id in dict.fromkeys(row["track_id"] for row in fresh) if rules else ():
            track = db.execute("SELECT id,camera_id,label FROM ai_tracks WHERE id=?", (track_id,)).fetchone()
            if track is None:
                continue
            groups = _camera_groups(db, track["camera_id"])
            watching = [rule for rule in rules if rule.condition_type != "occupancy" and rule.watches(track["camera_id"], groups, track["label"])
                        and db.execute("SELECT 1 FROM rule_events WHERE rule_id=? AND track_id=?", (rule.id, track_id)).fetchone() is None]
            if not watching:
                continue
            for rule, moments in _track_moments(db, database, track, watching):
                pending.append((rule, track, moments))

        occupied = _occupancy_events(db, database, rules, cursor, fresh[-1]["id"])
        # Something found long after it happened (the rules worker was down, or behind) is recorded but tells no one (#514). "Long after"
        # is measured against the newest detection stored, not the clock: an alarm about what the AI has only just analysed is not late.
        head = db.execute("SELECT detected_at FROM ai_detections ORDER BY id DESC LIMIT 1").fetchone()
        late_before = _parse(head["detected_at"]) - LATE_AFTER if head is not None else None
        occupied += _occupancy_gone_quiet(database, rules)

        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("SELECT last_detection_id FROM rules_cursor WHERE singleton_id=1").fetchone()[0] != cursor:
                db.execute("ROLLBACK")
                _forget_counts(database)
                return 0  # another pass already took this batch
            for rule, track, moments in pending:
                def cooled(at: datetime, rule: Rule = rule, camera_id: str = track["camera_id"]) -> bool:
                    return db.execute(
                        "SELECT 1 FROM rule_events WHERE rule_id=? AND camera_id=? AND occurred_at>? AND occurred_at<? LIMIT 1",
                        (rule.id, camera_id, (at - rule.cooldown).isoformat(), (at + rule.cooldown).isoformat())).fetchone() is not None

                moment = choose_moment(rule, moments, cooled)
                if moment is not None:
                    event_id = str(uuid.uuid4())
                    inserted = db.execute(
                        "INSERT OR IGNORE INTO rule_events(id,rule_id,rule_name,camera_id,track_id,detection_id,label,condition_type,occurred_at,box_json) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (event_id, rule.id, rule.name, track["camera_id"], track["id"], moment.detection_id, track["label"],
                         rule.condition_type, moment.at.isoformat(), json.dumps(moment.box, separators=(",", ":"))),
                    ).rowcount
                    if inserted:
                        create_alarm(db, event_id, late=late_before is not None and moment.at < late_before)
            for rule, camera_id, what, at in occupied:
                _record_occupancy(db, rule, camera_id, what, at, late=late_before is not None and at < late_before)
            db.execute("UPDATE rules_cursor SET last_detection_id=? WHERE singleton_id=1", (fresh[-1]["id"],))
        except BaseException:
            db.execute("ROLLBACK")
            _forget_counts(database)  # What the counts came to was not written: they start again from what is stored
            raise
        db.execute("COMMIT")
    return len(fresh)


# --- rules on events (#685) ----------------------------------------------------------------------------------------------------------------
#
# A tamper detection, an external event, a plate read, a sighting and a fall are each one event at one moment on one camera. Which rules
# fire on it is the same question for every kind, asked live (``_fire_event``, as the event is stored) and by a rule's test
# (``_replay_events``, over the events kept): the rule is of that kind, watches the camera, asks about this event, has started, is in
# its schedule and is past its quiet time. A kind (``_EventKind``) supplies only what differs. ``tests/test_rule_triggers.py`` holds
# both to the same answers.

@dataclass(frozen=True)
class _EventKind:
    condition_type: str
    # Live: whether the rule asks about this event (its kinds, its sources, its watch list), with the database at hand.
    asks: Callable[[sqlite3.Connection, Rule, dict[str, Any]], bool]
    # Live: the event row's track, given the event and the row's own new id; its label; its box as JSON text.
    track: Callable[[dict[str, Any], str], str]
    label: Callable[[dict[str, Any]], str]
    box: Callable[[dict[str, Any]], str]
    # The rule's test: the events kept in [start, end) as text, oldest first, each with camera_id, camera_name, at (text), track_id, label
    # and box, and whatever ``asks_kept`` needs; and, read once for the rule, the question asked of each.
    kept: Callable[[sqlite3.Connection, str, str], list[dict[str, Any]]]
    asks_kept: Callable[[sqlite3.Connection, Rule], Callable[[dict[str, Any]], bool]]
    once_a_track: bool = False  # One object fires a rule once, however often it is read or seen


QUIET_SQL = "SELECT 1 FROM rule_events WHERE rule_id=? AND camera_id=? AND occurred_at>? AND occurred_at<? LIMIT 1"
EVENT_SQL = "INSERT OR IGNORE INTO rule_events(id,rule_id,rule_name,camera_id,track_id,detection_id,label,condition_type,occurred_at,box_json) VALUES(?,?,?,?,?,?,?,?,?,?)"


def _fire_event(db: sqlite3.Connection, kind: _EventKind, camera_id: str, at: datetime, event: dict[str, Any]) -> int:
    """Raise an alarm for each rule of this kind that fires on the event, inside the caller's transaction. Returns how many."""
    groups = _camera_groups(db, camera_id)
    fired = 0
    for rule in load_rules(db):
        if rule.condition_type != kind.condition_type or not rule.watches_camera(camera_id, groups):
            continue
        if at < rule.active_from or not rule.scheduled(at) or not kind.asks(db, rule, event):
            continue
        if rule.cooldown and db.execute(QUIET_SQL, (rule.id, camera_id, (at - rule.cooldown).isoformat(), (at + rule.cooldown).isoformat())).fetchone():
            continue
        event_id = str(uuid.uuid4())
        # OR IGNORE: one event for a rule and a track (the table's own rule), so an object read or seen again fires nothing more
        if db.execute(EVENT_SQL, (event_id, rule.id, rule.name, camera_id, kind.track(event, event_id), None, kind.label(event), kind.condition_type, at.isoformat(),
                                  kind.box(event))).rowcount:
            create_alarm(db, event_id)
            fired += 1
    return fired


def _replay_events(kind: _EventKind, rule: Rule, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """The events kept in [start, end) the rule would have fired on; writes nothing."""
    with connect() as db:
        asks = kind.asks_kept(db, rule)
        rows = kind.kept(db, start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat())
        groups = {camera_id: _camera_groups(db, camera_id) for camera_id in {row["camera_id"] for row in rows}}
    events, last, tracks = [], {}, set()
    for row in rows:
        at, camera_id = _parse(row["at"]), row["camera_id"]
        if not rule.watches_camera(camera_id, groups[camera_id]) or at < rule.active_from or not rule.scheduled(at) or not asks(row):
            continue
        if (kind.once_a_track and row["track_id"] in tracks) or (rule.cooldown and camera_id in last and abs(at - last[camera_id]) < rule.cooldown):
            continue
        tracks.add(row["track_id"])
        last[camera_id] = at
        events.append({"camera_id": camera_id, "camera_name": row["camera_name"], "track_id": row["track_id"], "label": row["label"], "occurred_at": at.isoformat(), "box": row["box"]})
    return events


def _tamper_kinds(rule: Rule) -> list[str]:
    return [kind for kind in rule.condition.get("kinds") or TAMPER_KINDS if kind in TAMPER_KINDS]


def _kept_tamper(db: sqlite3.Connection, start: str, end: str) -> list[dict[str, Any]]:
    """The tamper detections of [start, end), from the incident history."""
    rows = db.execute(
        "SELECT i.camera_id,i.fault_type,e.occurred_at,c.name AS camera_name FROM incident_events e JOIN incidents i ON i.id=e.incident_id "
        "JOIN cameras c ON c.id=i.camera_id WHERE i.fault_type LIKE 'tamper\\_%' ESCAPE '\\' AND e.event_type IN ('raised','recurred') "
        "AND e.occurred_at>=? AND e.occurred_at<? ORDER BY e.occurred_at,e.id", (start, end)).fetchall()
    return [{"camera_id": row["camera_id"], "camera_name": row["camera_name"], "at": row["occurred_at"], "track_id": None, "label": row["fault_type"].removeprefix("tamper_"),
             "box": json.loads(FULL_FRAME)} for row in rows]


_TAMPER = _EventKind(
    "tamper",
    asks=lambda db, rule, event: event["kind"] in _tamper_kinds(rule),
    track=lambda event, event_id: f"tamper-{event_id}", label=lambda event: event["kind"], box=lambda event: FULL_FRAME,
    kept=_kept_tamper, asks_kept=lambda db, rule: lambda row: row["label"] in _tamper_kinds(rule))


def fire_tamper(db: sqlite3.Connection, camera_id: str, kind: str, at: datetime) -> int:
    """Raise an alarm for each ``tamper`` rule that watches the camera and the kind, inside the caller's transaction."""
    return _fire_event(db, _TAMPER, camera_id, at, {"kind": kind})


def _replay_tamper(rule: Rule, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """The tamper detections of [start, end) the rule would have fired on, from the incident history."""
    return _replay_events(_TAMPER, rule, start, end)


def _external_matches(rule: Rule, event: dict[str, Any]) -> bool:
    """Whether an external event is one the rule asks about: each list in the condition (sources, event types, subjects) is a filter, and an empty one lets everything through."""
    condition = rule.condition
    return ((not condition.get("source_ids") or event["source_id"] in condition["source_ids"]) and (not condition.get("types") or event["type"] in condition["types"])
            and (not condition.get("subjects") or event["subject"] in condition["subjects"]))


def fire_external(db: sqlite3.Connection, camera_id: str, event: dict[str, Any], at: datetime) -> int:
    """Raise an alarm for each ``external_event`` rule that watches the camera and asks about this event, inside the caller's transaction."""
    groups = _camera_groups(db, camera_id)
    fired = 0
    for rule in load_rules(db):
        if rule.condition_type != "external_event" or not rule.watches_camera(camera_id, groups) or not _external_matches(rule, event):
            continue
        if at < rule.active_from or not rule.scheduled(at):
            continue
        if rule.cooldown and db.execute("SELECT 1 FROM rule_events WHERE rule_id=? AND camera_id=? AND occurred_at>? AND occurred_at<? LIMIT 1",
                                        (rule.id, camera_id, (at - rule.cooldown).isoformat(), (at + rule.cooldown).isoformat())).fetchone():
            continue
        event_id = str(uuid.uuid4())
        db.execute("INSERT INTO rule_events(id,rule_id,rule_name,camera_id,track_id,detection_id,label,condition_type,occurred_at,box_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (event_id, rule.id, rule.name, camera_id, f"external-{event['id']}-{camera_id}", None, event["type"], "external_event", at.isoformat(), FULL_FRAME))
        create_alarm(db, event_id)
        fired += 1
    return fired


def _replay_external(rule: Rule, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """The external events of [start, end) the rule would have fired on, from those kept."""
    with connect() as db:
        rows = db.execute(
            "SELECT e.id,e.source_id,e.type,e.subject,e.occurred_at,k.camera_id,c.name AS camera_name FROM external_events e JOIN external_event_cameras k ON k.event_id=e.id "
            "JOIN cameras c ON c.id=k.camera_id WHERE e.occurred_at>=? AND e.occurred_at<? ORDER BY e.occurred_at,e.id",
            (start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat())).fetchall()
        groups = {row["camera_id"]: _camera_groups(db, row["camera_id"]) for row in rows}
    events, last = [], {}
    for row in rows:
        at = _parse(row["occurred_at"])
        if not rule.watches_camera(row["camera_id"], groups[row["camera_id"]]) or not _external_matches(rule, dict(row)) or at < rule.active_from or not rule.scheduled(at):
            continue
        if rule.cooldown and row["camera_id"] in last and abs(at - last[row["camera_id"]]) < rule.cooldown:
            continue
        last[row["camera_id"]] = at
        events.append({"camera_id": row["camera_id"], "camera_name": row["camera_name"], "track_id": None, "label": row["type"], "occurred_at": at.isoformat(), "box": json.loads(FULL_FRAME)})
    return events


def fire_plate(db: sqlite3.Connection, camera_id: str, track_id: str, plate: str, at: datetime, box: dict[str, float]) -> int:
    """Raise an alarm for each ``plate`` rule that watches the camera and whose watch list this read is a case for, inside the caller's transaction."""
    from .plates import rule_fires

    groups = _camera_groups(db, camera_id)
    fired = 0
    for rule in load_rules(db):
        if rule.condition_type != "plate" or not rule.watches_camera(camera_id, groups):
            continue
        if at < rule.active_from or not rule.scheduled(at) or not rule_fires(db, str(rule.condition.get("watch_list_id")), plate, at):
            continue
        if rule.cooldown and db.execute("SELECT 1 FROM rule_events WHERE rule_id=? AND camera_id=? AND occurred_at>? AND occurred_at<? LIMIT 1",
                                        (rule.id, camera_id, (at - rule.cooldown).isoformat(), (at + rule.cooldown).isoformat())).fetchone():
            continue
        event_id = str(uuid.uuid4())
        inserted = db.execute("INSERT OR IGNORE INTO rule_events(id,rule_id,rule_name,camera_id,track_id,detection_id,label,condition_type,occurred_at,box_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                              (event_id, rule.id, rule.name, camera_id, track_id, None, f"{PLATE_LABEL_PREFIX}{plate}", "plate", at.isoformat(), json.dumps(box, separators=(",", ":")))).rowcount
        if inserted:
            create_alarm(db, event_id)
            fired += 1
    return fired


def _replay_plate(rule: Rule, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """The plate reads of [start, end) the rule would have fired on, from those kept."""
    from .plates import fires_on, load_watch_list

    with connect() as db:
        watch = load_watch_list(db, str(rule.condition.get("watch_list_id")))  # Once, not once per read (#515)
        rows = db.execute(
            "SELECT r.track_id,r.camera_id,r.plate,r.read_at,r.box_json,c.name AS camera_name FROM plate_reads r JOIN cameras c ON c.id=r.camera_id "
            "WHERE r.read_at>=? AND r.read_at<? ORDER BY r.read_at,r.id", (start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat())).fetchall()
        groups = {row["camera_id"]: _camera_groups(db, row["camera_id"]) for row in rows}
        wanted = [row for row in rows if rule.watches_camera(row["camera_id"], groups[row["camera_id"]]) and _parse(row["read_at"]) >= rule.active_from
                  and rule.scheduled(_parse(row["read_at"])) and fires_on(watch, row["plate"], _parse(row["read_at"]))]
    events, last, tracks = [], {}, set()
    for row in wanted:
        at = _parse(row["read_at"])
        if row["track_id"] in tracks or (rule.cooldown and row["camera_id"] in last and abs(at - last[row["camera_id"]]) < rule.cooldown):
            continue
        tracks.add(row["track_id"])
        last[row["camera_id"]] = at
        events.append({"camera_id": row["camera_id"], "camera_name": row["camera_name"], "track_id": row["track_id"], "label": f"{PLATE_LABEL_PREFIX}{row['plate']}", "occurred_at": at.isoformat(),
                       "box": json.loads(row["box_json"])})
    return events


def fire_fall(db: sqlite3.Connection, camera_id: str, track_id: str, at: datetime, box: dict[str, float]) -> int:
    """Raise an alarm for each ``fall`` rule that watches the camera, inside the caller's transaction."""
    groups = _camera_groups(db, camera_id)
    fired = 0
    for rule in load_rules(db):
        if rule.condition_type != "fall" or not rule.watches_camera(camera_id, groups) or at < rule.active_from or not rule.scheduled(at):
            continue
        if rule.cooldown and db.execute("SELECT 1 FROM rule_events WHERE rule_id=? AND camera_id=? AND occurred_at>? AND occurred_at<? LIMIT 1",
                                        (rule.id, camera_id, (at - rule.cooldown).isoformat(), (at + rule.cooldown).isoformat())).fetchone():
            continue
        event_id = str(uuid.uuid4())
        inserted = db.execute("INSERT OR IGNORE INTO rule_events(id,rule_id,rule_name,camera_id,track_id,detection_id,label,condition_type,occurred_at,box_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                              (event_id, rule.id, rule.name, camera_id, track_id, None, "fall", "fall", at.isoformat(), json.dumps(box, separators=(",", ":")))).rowcount
        if inserted:
            create_alarm(db, event_id)
            fired += 1
    return fired


def _face_wanted(rule: Rule, entry_id: str) -> bool:
    """Whether a ``face`` rule asks about this watch entry: its ``entry_ids`` list names the people it is for, and an empty one means anyone on the list."""
    wanted = rule.condition.get("entry_ids") or []
    return not wanted or entry_id in wanted


def fire_face(db: sqlite3.Connection, camera_id: str, track_id: str, entry_id: str, at: datetime, box: dict[str, float]) -> int:
    """Raise an alarm for each ``face`` rule that watches the camera and asks about this entry, inside the caller's transaction."""
    groups = _camera_groups(db, camera_id)
    fired = 0
    for rule in load_rules(db):
        if rule.condition_type != "face" or not rule.watches_camera(camera_id, groups) or not _face_wanted(rule, entry_id) or at < rule.active_from or not rule.scheduled(at):
            continue
        if rule.cooldown and db.execute("SELECT 1 FROM rule_events WHERE rule_id=? AND camera_id=? AND occurred_at>? AND occurred_at<? LIMIT 1",
                                        (rule.id, camera_id, (at - rule.cooldown).isoformat(), (at + rule.cooldown).isoformat())).fetchone():
            continue
        event_id = str(uuid.uuid4())
        inserted = db.execute("INSERT OR IGNORE INTO rule_events(id,rule_id,rule_name,camera_id,track_id,detection_id,label,condition_type,occurred_at,box_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                              (event_id, rule.id, rule.name, camera_id, track_id, None, "face", "face", at.isoformat(), json.dumps(box, separators=(",", ":")))).rowcount
        if inserted:
            create_alarm(db, event_id)
            fired += 1
    return fired


def _replay_face(rule: Rule, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """The sightings of [start, end) the rule would have fired on, from those kept."""
    with connect() as db:
        rows = db.execute(
            "SELECT s.entry_id,s.track_id,s.camera_id,s.seen_at,s.box_json,c.name AS camera_name FROM face_sightings s JOIN cameras c ON c.id=s.camera_id "
            "WHERE s.seen_at>=? AND s.seen_at<? ORDER BY s.seen_at,s.id", (start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat())).fetchall()
        groups = {row["camera_id"]: _camera_groups(db, row["camera_id"]) for row in rows}
    events, last, tracks = [], {}, set()
    for row in rows:
        at = _parse(row["seen_at"])
        if (not rule.watches_camera(row["camera_id"], groups[row["camera_id"]]) or not _face_wanted(rule, row["entry_id"]) or at < rule.active_from or not rule.scheduled(at)
                or row["track_id"] in tracks or (rule.cooldown and row["camera_id"] in last and abs(at - last[row["camera_id"]]) < rule.cooldown)):
            continue
        tracks.add(row["track_id"])
        last[row["camera_id"]] = at
        events.append({"camera_id": row["camera_id"], "camera_name": row["camera_name"], "track_id": row["track_id"], "label": "face", "occurred_at": at.isoformat(), "box": json.loads(row["box_json"])})
    return events


def _replay_fall(rule: Rule, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """The falls of [start, end) the rule would have fired on, from those kept."""
    with connect() as db:
        rows = db.execute(
            "SELECT f.track_id,f.camera_id,f.occurred_at,f.box_json,c.name AS camera_name FROM fall_events f JOIN cameras c ON c.id=f.camera_id "
            "WHERE f.occurred_at>=? AND f.occurred_at<? ORDER BY f.occurred_at,f.id", (start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat())).fetchall()
        groups = {row["camera_id"]: _camera_groups(db, row["camera_id"]) for row in rows}
    events, last = [], {}
    for row in rows:
        at = _parse(row["occurred_at"])
        if not rule.watches_camera(row["camera_id"], groups[row["camera_id"]]) or at < rule.active_from or not rule.scheduled(at):
            continue
        if rule.cooldown and row["camera_id"] in last and abs(at - last[row["camera_id"]]) < rule.cooldown:
            continue
        last[row["camera_id"]] = at
        events.append({"camera_id": row["camera_id"], "camera_name": row["camera_name"], "track_id": row["track_id"], "label": "fall", "occurred_at": at.isoformat(), "box": json.loads(row["box_json"])})
    return events


def replay(rule: Rule, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """What the rule would have fired over stored tracks in [start, end); writes nothing."""
    if rule.condition_type == "tamper":
        return _replay_tamper(rule, start, end)
    if rule.condition_type == "external_event":
        return _replay_external(rule, start, end)
    if rule.condition_type == "plate":
        return _replay_plate(rule, start, end)
    if rule.condition_type == "fall":
        return _replay_fall(rule, start, end)
    if rule.condition_type == "occupancy":
        return _replay_occupancy(rule, start, end)
    if rule.condition_type == "face":
        return _replay_face(rule, start, end)
    start_text, end_text = start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()
    with connect() as db:
        # Camera by camera through the (camera, first seen) index, from the earliest a track still going at the start can have begun: it was a
        # full scan of every track of every camera and a sort (#515)
        from .search import began_since

        cameras = [row["id"] for row in db.execute("SELECT id FROM cameras")]
        tracks = db.execute(
            "SELECT t.id,t.camera_id,t.label,c.name AS camera_name FROM cameras c CROSS JOIN ai_tracks t ON t.camera_id=c.id "  # CROSS: cameras outside, always
            "WHERE t.first_seen_at>=? AND t.first_seen_at<? AND t.last_seen_at>=? ORDER BY t.first_seen_at,t.id",
            (began_since(db, cameras, start), end_text, start_text)).fetchall()
        groups: dict[str, set[str]] = {}
        candidates = []
        for track in tracks:
            camera_groups = groups.setdefault(track["camera_id"], _camera_groups(db, track["camera_id"]))
            if not rule.watches(track["camera_id"], camera_groups, track["label"]):
                continue
            # The whole track, as the worker sees it; only moments inside the window count.
            moments = eligible_moments(rule, _track_path(db, track["id"]), since=start, until=end)
            if moments:
                candidates.append((track, moments))
    fired: dict[str, list[datetime]] = {}
    events = []
    for track, moments in sorted(candidates, key=lambda item: (item[1][0].at, item[0]["id"])):
        times = fired.setdefault(track["camera_id"], [])
        moment = choose_moment(rule, moments, lambda at: any(abs(at - time) < rule.cooldown for time in times))
        if moment is None:
            continue
        times.append(moment.at)
        events.append({"camera_id": track["camera_id"], "camera_name": track["camera_name"], "track_id": track["id"], "label": track["label"],
                       "occurred_at": moment.at.isoformat(), "box": moment.box})
    return sorted(events, key=lambda event: event["occurred_at"])


class RulesManager:
    """Runs ``process_pending`` continuously; a nudge runs it now."""

    def __init__(self, poll_seconds: float = 1.0) -> None:
        self.poll_seconds = poll_seconds
        self.task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()

    async def start(self) -> None:
        self._wake = asyncio.Event()
        self.task = asyncio.create_task(self._run(), name="rules")

    async def stop(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.task = None
        # Evaluate what was stored before stopping, so nothing waits for the next start.
        await asyncio.to_thread(self._drain)

    def nudge(self) -> None:
        self._wake.set()

    def _drain(self) -> None:
        while process_pending():
            pass

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        thinned = loop.time()
        while True:
            try:
                await asyncio.to_thread(self._drain)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep evaluating; the next pass retries the batch
                logger.exception("Rule evaluation failed")
            if loop.time() - thinned >= detection_thinning.PASS_SECONDS:
                # Here, after the rules have seen what is new: only frames they have evaluated, and old enough, are thinned (#512).
                thinned = loop.time()
                try:
                    looked = (await asyncio.to_thread(detection_thinning.thin_pending))["looked"]
                    if looked >= detection_thinning.BATCH * detection_thinning.STEPS_PER_PASS:
                        thinned -= detection_thinning.PASS_SECONDS  # A full pass: more is waiting, so again on the next turn
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - thinning is housekeeping: it never stops rule evaluation
                    logger.exception("Thinning stored detections failed")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_seconds)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
