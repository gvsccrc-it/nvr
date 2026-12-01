"""The FFmpeg commands recording runs, written out in full (#650).

Continuous recording and the motion buffer are the code that must never stop. Their commands are fixed here, argument for argument, as
they were before their camera input came from ``app.camera_stream``, and must read the same after: the login on standard input, camera
protocols only, the video copied and never re-encoded."""
from __future__ import annotations

import unittest
from pathlib import Path

from app import recording

INPUT = ["-f", "concat", "-safe", "0", "-protocol_whitelist", "concat,pipe,rtsp,rtsps,tcp,udp,rtp,tls,crypto", "-i", "pipe:0"]


class RecordingCommandTests(unittest.TestCase):
    def test_continuous_recording(self):
        for audio in (False, True):
            with self.subTest(audio=audio):
                self.assertEqual(recording._continuous_args("/usr/bin/ffmpeg", audio, Path("/rec/cam/run"), Path("/rec/cam/run/segments.csv"), 60), [
                    "/usr/bin/ffmpeg", "-hide_banner", "-nostats", "-loglevel", "error", "-progress", "pipe:1", *INPUT,
                    "-map", "0:v:0", *recording.audio_recording_args(audio), "-c:v", "copy", "-f", "segment",
                    "-segment_time", "60", "-reset_timestamps", "1", "-segment_format", "mp4", "-segment_format_options", "movflags=+faststart",
                    "-segment_list", "/rec/cam/run/segments.csv", "-segment_list_type", "csv", "-strftime", "1", "/rec/cam/run/segment-%Y%m%dT%H%M%SZ.mp4"])

    def test_the_motion_buffer(self):
        row = {"motion_pre_roll_seconds": 10, "motion_post_roll_seconds": 20, "audio_enabled": 1}
        self.assertEqual(recording._motion_buffer_args("/usr/bin/ffmpeg", Path("/spool"), row), [  # type: ignore[arg-type]
            "/usr/bin/ffmpeg", "-hide_banner", "-nostats", "-loglevel", "warning", "-progress", "pipe:1", *INPUT,
            "-map", "0:v:0", *recording.audio_recording_args(True), "-c:v", "copy", "-f", "hls", "-hls_time", "2", "-hls_list_size", "45",
            "-hls_flags", "delete_segments+append_list+omit_endlist+program_date_time", "-hls_segment_filename", "/spool/segment-%06d.ts", "/spool/live.m3u8"])

    def test_no_command_holds_a_camera_address(self):
        """The address, with its login, is fed on standard input: these lists are all a process listing would show."""
        for args in (recording._continuous_args("ffmpeg", True, Path("/r"), Path("/r/l.csv"), 60),
                     recording._motion_buffer_args("ffmpeg", Path("/s"), {"motion_pre_roll_seconds": 5, "motion_post_roll_seconds": 5, "audio_enabled": 0})):  # type: ignore[arg-type]
            self.assertFalse([item for item in args if "rtsp://" in item or "@" in item])
            self.assertEqual(args[args.index("-i") + 1], "pipe:0")


if __name__ == "__main__":
    unittest.main()
