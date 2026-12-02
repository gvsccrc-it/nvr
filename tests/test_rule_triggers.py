"""What each kind of event rule fires on, live and in a rule's test (#685), pinned before the five ``fire_*`` and ``_replay_*`` pairs in
``app/rules.py`` become one module. The same made-up events are given to the live trigger, as their real callers give them, and read
back by the test mode; both must name the same moments."""
from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import alarms as alarms_module
from app import falls, rules
from app.store import connect, initialize

T = datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc)  # A Monday, 10:00 UTC
BOX = {"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.4}
QUIET = 60  # The rules' quiet time (cooldown), seconds
STARTS = 30  # The rule starts 30 s into the scene


def at(seconds: float) -> datetime:
    return T + timedelta(seconds=seconds)


# The scene every kind is given: (seconds, camera, should the rule fire?)
SCENE = (
    (10, "watched", False),   # Before the rule's start
    (40, "other", False),     # A camera the rule does not watch
    (40, "watched", True),
    (70, "watched", False),   # Inside the quiet time of the one at 40
    (110, "watched", True),   # 70 s after it: past the quiet time
    (200, "watched", True),
)
EXPECTED = [at(seconds).isoformat() for seconds, camera, fires in SCENE if fires]


class TriggerCase(unittest.TestCase):
    kind = ""
    condition: dict = {}

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        previous = os.environ.get("NVR_DB_PATH")
        self.addCleanup(lambda: os.environ.pop("NVR_DB_PATH", None) if previous is None else os.environ.__setitem__("NVR_DB_PATH", previous))
        os.environ["NVR_DB_PATH"] = str(Path(self.directory.name) / "state.sqlite3")
        initialize()
        with connect() as db:
            for camera, name in (("watched", "Front door"), ("other", "Corridor")):
                db.execute("INSERT INTO cameras(id,name,stream_url_ciphertext) VALUES(?,?,'x')", (camera, name))
            self.prepare(db)
        self.rule_id = self.add_rule()

    def prepare(self, db) -> None:
        """What the kind needs before any event (a watch list, a watch entry)."""

    def add_rule(self, *, condition: dict | None = None, cooldown: int = QUIET, schedule: dict | None = None, cameras=("watched",), starts: float = STARTS) -> str:
        rule_id = str(uuid.uuid4())
        with connect() as db:
            db.execute("INSERT INTO rules(id,name,camera_ids_json,condition_type,condition_json,classes_json,schedule_json,cooldown_seconds,active_from) VALUES(?,?,?,?,?,?,?,?,?)",
                       (rule_id, f"{self.kind} rule", json.dumps(list(cameras)), self.kind, json.dumps(self.condition if condition is None else condition), "[]",
                        json.dumps(schedule) if schedule else None, cooldown, at(starts).isoformat()))
        return rule_id

    def happen(self, db, camera: str, when: datetime, number: int, **how) -> None:
        """Store one event as its real caller does, and fire the rules for it, inside the caller's transaction."""
        raise NotImplementedError

    def followed(self, db, track: str, camera: str, when: datetime) -> None:
        """The object a read or a sighting belongs to."""
        db.execute("INSERT OR IGNORE INTO ai_tracks(id,camera_id,label,first_seen_at,last_seen_at,model_id,model_version,provider) VALUES(?,?,'person',?,?,'m','1','cpu')",
                   (track, camera, when.isoformat(), when.isoformat()))

    def play(self, scene=SCENE, **how) -> None:
        with connect() as db:
            for number, (seconds, camera, _fires) in enumerate(scene):
                self.happen(db, camera, at(seconds), number, **how)

    def live(self, rule_id: str | None = None) -> list[str]:
        with connect() as db:
            return [row[0] for row in db.execute("SELECT occurred_at FROM rule_events WHERE rule_id=? ORDER BY occurred_at", (rule_id or self.rule_id,))]

    def alarms(self, rule_id: str | None = None) -> list[str]:
        with connect() as db:
            return [row[0] for row in db.execute("SELECT occurred_at FROM alarms WHERE rule_id=? ORDER BY occurred_at", (rule_id or self.rule_id,))]

    def in_test(self, rule_id: str | None = None, start: float = STARTS, end: float = 600) -> list[dict]:
        """The rule's test over [start, end), as ``POST /api/rules/test`` asks it: the rule taken as starting at the window's start."""
        with connect() as db:
            rule = next(rule for rule in rules.load_rules(db) if rule.id == (rule_id or self.rule_id))
        return rules.replay(dataclasses.replace(rule, active_from=at(start)), at(start), at(end))


class Shared:
    """The tests every kind passes. Mixed into one case per kind so each is run with that kind's events."""

    def test_live_and_the_rules_test_fire_on_the_same_moments(self):
        self.play()
        self.assertEqual(self.live(), EXPECTED)
        self.assertEqual(self.alarms(), EXPECTED)  # One alarm for each
        events = self.in_test()
        self.assertEqual([event["occurred_at"] for event in events], EXPECTED)
        self.assertEqual({(event["camera_id"], event["camera_name"]) for event in events}, {("watched", "Front door")})

    def test_without_a_quiet_time_every_watched_event_after_the_start_fires(self):
        every = self.add_rule(cooldown=0)
        self.play()
        expected = [at(seconds).isoformat() for seconds, camera, _ in SCENE if camera == "watched" and seconds >= STARTS]
        self.assertEqual(self.live(every), expected)
        self.assertEqual([event["occurred_at"] for event in self.in_test(every)], expected)

    def test_outside_its_schedule_a_rule_does_not_fire(self):
        mondays_at_noon = {"timezone": "UTC", "intervals": [{"days": [0], "start": "12:00", "end": "13:00"}]}
        mondays_at_ten = {"timezone": "UTC", "intervals": [{"days": [0], "start": "10:00", "end": "11:00"}]}
        outside, inside = self.add_rule(schedule=mondays_at_noon), self.add_rule(schedule=mondays_at_ten)
        self.play()
        self.assertEqual((self.live(outside), self.in_test(outside)), ([], []))
        self.assertEqual(self.live(inside), EXPECTED)
        self.assertEqual([event["occurred_at"] for event in self.in_test(inside)], EXPECTED)

    def test_the_test_reads_only_its_window(self):
        self.play()
        self.assertEqual([event["occurred_at"] for event in self.in_test(start=100, end=150)], [at(110).isoformat()])
        self.assertEqual(self.in_test(start=300, end=600), [])

    def test_a_rule_of_another_kind_is_not_fired(self):
        other_kind = next(kind for kind in ("tamper", "fall") if kind != self.kind)
        with connect() as db:
            db.execute("INSERT INTO rules(id,name,camera_ids_json,condition_type,condition_json,classes_json,cooldown_seconds,active_from) VALUES('another','Another',?,?,'{}','[]',0,?)",
                       (json.dumps(["watched"]), other_kind, at(0).isoformat()))
        self.play()
        self.assertEqual(self.live("another"), [])


class TamperTests(Shared, TriggerCase):
    kind = "tamper"
    condition = {"kinds": ["covered"]}

    def happen(self, db, camera, when, number, kind="covered"):
        incident = f"incident-{number}"
        db.execute("INSERT INTO incidents(id,incident_key,camera_id,fault_type,summary,state,fault_active,first_seen_at,last_seen_at) VALUES(?,?,?,?,?,'active',1,?,?)",
                   (incident, f"tamper:{camera}:{number}", camera, f"tamper_{kind}", "Covered", when.isoformat(), when.isoformat()))
        db.execute("INSERT INTO incident_events(event_id,incident_id,event_type,occurred_at) VALUES(?,?,'raised',?)", (str(uuid.uuid4()), incident, when.isoformat()))
        rules.fire_tamper(db, camera, kind, when)

    def test_only_the_kinds_the_rule_names_and_every_kind_when_it_names_none(self):
        any_kind = self.add_rule(condition={})
        self.play(kind="moved")
        self.assertEqual((self.live(), self.in_test()), ([], []))  # The rule asks about "covered"
        self.assertEqual(self.live(any_kind), EXPECTED)
        events = self.in_test(any_kind)
        self.assertEqual([(event["occurred_at"], event["label"], event["track_id"]) for event in events], [(moment, "moved", None) for moment in EXPECTED])

    def test_the_event_row_names_the_kind_and_the_whole_picture(self):
        self.play()
        with connect() as db:
            row = db.execute("SELECT label,condition_type,box_json,track_id FROM rule_events WHERE rule_id=? ORDER BY occurred_at LIMIT 1", (self.rule_id,)).fetchone()
        self.assertEqual((row["label"], row["condition_type"], row["box_json"]), ("covered", "tamper", rules.FULL_FRAME))
        self.assertTrue(row["track_id"].startswith("tamper-"))
        self.assertEqual(self.in_test()[0]["box"], json.loads(rules.FULL_FRAME))


class ExternalTests(Shared, TriggerCase):
    kind = "external_event"
    condition = {"source_ids": ["door-system"], "types": ["door.forced"]}

    def prepare(self, db):
        db.execute("INSERT INTO event_sources(id,name,kind) VALUES('door-system','Doors','http'),('other-system','Lifts','http')")

    def happen(self, db, camera, when, number, source="door-system", event_type="door.forced", subject="door-1"):
        event_id = f"event-{number}"
        db.execute("INSERT INTO external_events(id,source_id,source_name,event_id,type,subject,message,data_json,occurred_at,received_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (event_id, source, "Doors", event_id, event_type, subject, "", "{}", when.isoformat(), when.isoformat()))
        db.execute("INSERT INTO external_event_cameras(event_id,camera_id) VALUES(?,?)", (event_id, camera))
        rules.fire_external(db, camera, {"id": event_id, "source_id": source, "type": event_type, "subject": subject, "message": ""}, when)

    def test_each_list_in_the_condition_is_a_filter_and_an_empty_one_lets_everything_through(self):
        anything, by_subject = self.add_rule(condition={}), self.add_rule(condition={"subjects": ["door-2"]})
        self.play(source="other-system", event_type="lift.stuck", subject="door-2")
        self.assertEqual((self.live(), self.in_test()), ([], []))  # Another source and type
        for rule_id in (anything, by_subject):
            self.assertEqual(self.live(rule_id), EXPECTED)
            self.assertEqual([(event["occurred_at"], event["label"]) for event in self.in_test(rule_id)], [(moment, "lift.stuck") for moment in EXPECTED])

    def test_the_event_row_names_the_type_and_the_event_it_came_from(self):
        self.play()
        with connect() as db:
            rows = db.execute("SELECT label,condition_type,box_json,track_id FROM rule_events WHERE rule_id=? ORDER BY occurred_at", (self.rule_id,)).fetchall()
        self.assertEqual([(row["label"], row["condition_type"], row["box_json"]) for row in rows], [("door.forced", "external_event", rules.FULL_FRAME)] * 3)
        self.assertEqual([row["track_id"] for row in rows], ["external-event-2-watched", "external-event-4-watched", "external-event-5-watched"])


class PlateTests(Shared, TriggerCase):
    kind = "plate"
    condition = {"watch_list_id": "stolen"}

    def prepare(self, db):
        db.execute("INSERT INTO plate_watch_lists(id,name,kind) VALUES('stolen','Stolen','deny'),('staff','Staff','allow')")
        db.execute("INSERT INTO plate_watch_entries(id,list_id,pattern) VALUES('e1','stolen','ABC123'),('e2','staff','ABC123')")

    def happen(self, db, camera, when, number, plate="ABC123", track=None):
        track = track or f"track-{number}"
        plate = f"XYZ{number:03d}" if plate == "a different reading each time" else plate
        self.followed(db, track, camera, when)
        db.execute("INSERT INTO plate_reads(id,camera_id,track_id,plate,folded,confidence,read_at,box_json,reader) VALUES(?,?,?,?,?,0.9,?,?,'test')",
                   (f"read-{number}", camera, track, plate, plate, when.isoformat(), json.dumps(BOX, separators=(",", ":"))))
        rules.fire_plate(db, camera, track, plate, when, BOX)

    def test_a_deny_list_fires_on_its_plates_and_an_allow_list_on_every_other(self):
        allow = self.add_rule(condition={"watch_list_id": "staff"})
        self.play(plate="XYZ999")
        self.assertEqual((self.live(), self.in_test()), ([], []))  # Not on the deny list
        self.assertEqual(self.live(allow), EXPECTED)  # Not on the allow list either: that is what it fires on
        self.assertEqual([(event["occurred_at"], event["label"]) for event in self.in_test(allow)], [(moment, f"{rules.PLATE_LABEL_PREFIX}XYZ999") for moment in EXPECTED])

    def test_one_vehicle_fires_a_rule_once_however_often_it_is_read(self):
        every = self.add_rule(cooldown=0, condition={"watch_list_id": "staff"})  # An allow list: any plate not on it
        self.play(track="the-same-car", plate="a different reading each time")
        self.assertEqual(self.live(every), [at(40).isoformat()])
        self.assertEqual([event["occurred_at"] for event in self.in_test(every)], [at(40).isoformat()])

    def test_the_event_row_names_the_plate_the_track_and_where_it_was(self):
        self.play()
        with connect() as db:
            row = db.execute("SELECT label,condition_type,box_json,track_id FROM rule_events WHERE rule_id=? ORDER BY occurred_at LIMIT 1", (self.rule_id,)).fetchone()
        self.assertEqual((row["label"], row["condition_type"], json.loads(row["box_json"]), row["track_id"]), (f"{rules.PLATE_LABEL_PREFIX}ABC123", "plate", BOX, "track-2"))
        first = self.in_test()[0]
        self.assertEqual((first["label"], first["box"], first["track_id"]), (f"{rules.PLATE_LABEL_PREFIX}ABC123", BOX, "track-2"))


class FaceTests(Shared, TriggerCase):
    kind = "face"
    condition = {"entry_ids": ["wanted"]}

    def prepare(self, db):
        db.execute("INSERT INTO face_watch_entries(id,name,reason) VALUES('wanted','A person','Banned'),('someone-else','Another','Banned')")

    def happen(self, db, camera, when, number, entry="wanted", track=None):
        track = track or f"track-{number}"
        self.followed(db, track, camera, when)
        db.execute("INSERT INTO face_sightings(id,entry_id,camera_id,track_id,seen_at,similarity,box_json) VALUES(?,?,?,?,?,0.8,?)",
                   (f"sighting-{number}", entry, camera, track, when.isoformat(), json.dumps(BOX, separators=(",", ":"))))
        rules.fire_face(db, camera, track, entry, when, BOX)

    def test_only_the_people_the_rule_names_and_anyone_on_the_list_when_it_names_none(self):
        anyone = self.add_rule(condition={})
        self.play(entry="someone-else")
        self.assertEqual((self.live(), self.in_test()), ([], []))
        self.assertEqual(self.live(anyone), EXPECTED)
        self.assertEqual([event["occurred_at"] for event in self.in_test(anyone)], EXPECTED)

    def test_one_track_fires_a_rule_once(self):
        every = self.add_rule(cooldown=0)
        self.play(track="the-same-person")
        self.assertEqual(self.live(every), [at(40).isoformat()])
        self.assertEqual([event["occurred_at"] for event in self.in_test(every)], [at(40).isoformat()])

    def test_the_event_row_is_labelled_face_with_the_track_and_where_it_was(self):
        self.play()
        with connect() as db:
            row = db.execute("SELECT label,condition_type,box_json,track_id FROM rule_events WHERE rule_id=? ORDER BY occurred_at LIMIT 1", (self.rule_id,)).fetchone()
        self.assertEqual((row["label"], row["condition_type"], json.loads(row["box_json"]), row["track_id"]), ("face", "face", BOX, "track-2"))
        first = self.in_test()[0]
        self.assertEqual((first["label"], first["box"], first["track_id"]), ("face", BOX, "track-2"))


class FallTests(Shared, TriggerCase):
    kind = "fall"

    def happen(self, db, camera, when, number, track=None):
        falls.record_fall(db, camera, track or f"track-{number}", when, 4.0, BOX)

    def test_the_event_row_is_labelled_fall_with_the_track_and_where_it_was(self):
        self.play()
        with connect() as db:
            row = db.execute("SELECT label,condition_type,box_json,track_id FROM rule_events WHERE rule_id=? ORDER BY occurred_at LIMIT 1", (self.rule_id,)).fetchone()
        self.assertEqual((row["label"], row["condition_type"], json.loads(row["box_json"]), row["track_id"]), ("fall", "fall", BOX, "track-2"))
        first = self.in_test()[0]
        self.assertEqual((first["label"], first["box"], first["track_id"]), ("fall", BOX, "track-2"))


class FallAgainTests(TriggerCase):
    """#696: a person who falls, gets up and falls again is one track falling twice. The second fall raised no alarm, because an event row
    is one for a rule and a track; the rule's test showed both."""
    kind = "fall"

    def happen(self, db, camera, when, number, track="one-person"):
        falls.record_fall(db, camera, track, when, 4.0, BOX)

    def test_each_fall_by_the_same_person_raises_its_own_alarm_once_the_quiet_time_has_passed(self):
        self.play()
        self.assertEqual(self.live(), EXPECTED)
        self.assertEqual(self.alarms(), EXPECTED)
        self.assertEqual([event["occurred_at"] for event in self.in_test()], EXPECTED)  # Live and the rule's test agree

    def test_without_a_quiet_time_every_fall_is_an_alarm(self):
        every = self.add_rule(cooldown=0)
        self.play()
        expected = [at(seconds).isoformat() for seconds, camera, _ in SCENE if camera == "watched" and seconds >= STARTS]
        self.assertEqual(self.alarms(every), expected)
        self.assertEqual([event["occurred_at"] for event in self.in_test(every)], expected)

    def test_every_alarm_still_names_the_persons_track(self):
        self.play()
        with connect() as db:
            tracks = [row[0] for row in db.execute("SELECT track_id FROM alarms WHERE rule_id=? ORDER BY occurred_at", (self.rule_id,))]
            keys = [row[0] for row in db.execute("SELECT track_id FROM rule_events WHERE rule_id=? ORDER BY occurred_at", (self.rule_id,))]
        self.assertEqual(tracks, ["one-person"] * 3)  # What playback, the push picture and a PTZ follow look the person up by
        self.assertEqual(len(set(keys)), 3)  # Each fall is its own event
        self.assertEqual(keys[0], "one-person")  # The first as it always was
        self.assertEqual([alarms_module.track_of(key) for key in keys], ["one-person"] * 3)

    def test_whoever_looks_an_event_up_is_given_the_persons_track(self):
        self.play()
        with connect() as db:
            rows = db.execute("SELECT track_id,condition_type FROM rule_events WHERE rule_id=? ORDER BY occurred_at", (self.rule_id,)).fetchall()
        self.assertEqual([alarms_module.event_track(row) for row in rows], ["one-person"] * 3)
        # Other kinds' rows are handed on as written, whatever they hold
        self.assertEqual(alarms_module.event_track({"track_id": "external-a~b-cam", "condition_type": "external_event"}), "external-a~b-cam")
        self.assertIsNone(alarms_module.event_track({"track_id": None, "condition_type": "fall"}))

    def test_a_later_fall_told_twice_is_one_alarm_too(self):
        every = self.add_rule(cooldown=0)
        with connect() as db:
            rules.fire_fall(db, "watched", "one-person", at(40), BOX)
            for _ in range(2):
                rules.fire_fall(db, "watched", "one-person", at(200), BOX)
        self.assertEqual(self.alarms(every), [at(40).isoformat(), at(200).isoformat()])

    def test_the_same_fall_told_twice_is_still_one_alarm(self):
        every = self.add_rule(cooldown=0)
        with connect() as db:
            for _ in range(2):
                rules.fire_fall(db, "watched", "one-person", at(40), BOX)
        self.assertEqual(self.alarms(every), [at(40).isoformat()])

    def test_a_vehicle_and_a_watched_face_still_fire_a_rule_once_a_track(self):
        self.assertFalse(rules._PLATE.again or rules._FACE.again)
        self.assertTrue(rules._FALL.again)


if __name__ == "__main__":
    unittest.main()
