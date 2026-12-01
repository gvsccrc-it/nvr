"""Every module that reads detections or tracks is known, and says how it keeps the privacy masks (#652).

"Privacy masks apply everywhere detections, tracks, pictures or footage leave the server" was kept by each reader remembering to apply
``app.track_privacy`` (or the per-box rule in ``app.privacy``). Nothing stopped a new reader from forgetting. This test reads the source
of every module in ``app/``: one that runs SQL on ``ai_detections`` or ``ai_tracks`` must be listed below, either as applying the rule or
with the reason it need not. A new reader fails here until it is added, which is the moment to decide.

The same goes for an object's first picture: only ``app.track_pictures`` may read one unmasked."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
READS = re.compile(r"\b(?:FROM|JOIN)\s+ai_(?:detections|tracks)\b")
APPLIES_THE_RULE = re.compile(r"track_privacy|box_usable|box_touches|server_zones")

# These apply the mask rule to what they read: their source must mention it.
MASKED = {
    "api/detections.py", "api/footage.py", "api/playback.py", "api/search.py", "detection_thinning.py", "digests.py", "face_scan.py", "insight_totals.py",
    "insights.py", "plates.py", "ptz_tracking.py", "search.py", "semantic.py", "similar.py", "track_privacy.py",
}
# These do not, each for a reason on record.
NOT_MASKED = {
    "rules.py": "Decides whether to raise an alarm; alarms from inside a masked area stay as they are (the owner's decision on #296).",
    "occupancy.py": "Counts people for a rule, as rules.py does (#296). No position or count leaves: the event's box is the rule's zone or the whole frame.",
    "tracks.py": "The writer: it stores what the detector found.",
    "retention.py": "Asks only which cameras have tracks, to expire them. Nothing it reads leaves the server.",
    "cases.py": "Reads a track's id and camera only, to drop from a saved search the tracks of cameras the reader may not see. The ids were given by the "
                "caller, are random (uuid4) and are returned by no API for a wholly masked track, so nothing is learned from their being kept (traced for #652).",
}


def modules() -> dict[str, str]:
    return {path.relative_to(APP).as_posix(): path.read_text(encoding="utf-8") for path in sorted(APP.rglob("*.py")) if "migrations" not in path.parts}


class DetectionReaderTests(unittest.TestCase):
    def test_every_reader_of_detections_or_tracks_is_listed(self):
        readers = {name for name, source in modules().items() if READS.search(source)}
        unknown = sorted(readers - MASKED - set(NOT_MASKED))
        self.assertEqual(unknown, [], "These modules read ai_detections or ai_tracks and are not listed in tests/test_detection_readers.py. Apply app.track_privacy to what "
                                      "they read and add them to MASKED, or add them to NOT_MASKED with the reason nothing masked can leave through them.")
        self.assertEqual(sorted((MASKED | set(NOT_MASKED)) - readers), [], "Listed here but no longer reading detections or tracks: remove them from the list.")
        self.assertEqual(sorted(MASKED & set(NOT_MASKED)), [])

    def test_every_module_listed_as_masked_applies_the_rule(self):
        sources = modules()
        self.assertEqual(sorted(name for name in MASKED if not APPLIES_THE_RULE.search(sources[name])), [])

    def test_only_track_pictures_reads_an_objects_picture_unmasked(self):
        """``track_pictures._read`` is the one place a picture is read without its masks; ``masked`` and ``masked_sync`` are what leaves."""
        outside = sorted(name for name, source in modules().items() if name != "track_pictures.py" and re.search(r"track_pictures\._read|track_pictures\.read\(|\bk\.jpeg\b.*\bResponse\(", source))
        self.assertEqual(outside, [])
        source = modules()["track_pictures.py"]
        self.assertNotRegex(source, r"\ndef read\(")
        for name in ("masked", "masked_sync"):
            self.assertRegex(source, rf"\n(?:async )?def {name}\(")


if __name__ == "__main__":
    unittest.main()
