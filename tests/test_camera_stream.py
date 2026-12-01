"""Opening a camera's stream: the safety steps, at the one place they are written (#650).

The login never reaches a command line, FFmpeg is allowed camera protocols only, the camera address rule (#474) decides the address it is
given, the child gets the trimmed environment, and a reader that does not finish is ended."""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import camera_destination, camera_stream
from app.credentials import encrypt

FFMPEG = shutil.which("ffmpeg")
SECRET = "rtsp://viewer:s3cret-pass@camera.example.test:554/stream1"


class Spawned:
    """What ``asyncio.create_subprocess_exec`` was asked for, with a stand-in process."""

    def __init__(self, hang: bool = False) -> None:
        self.args: tuple = ()
        self.kwargs: dict = {}
        self.fed = b""
        self.hang, self.killed, self.returncode = hang, False, None
        self.stdin = mock.Mock()
        self.stdin.write = lambda data: setattr(self, "fed", self.fed + data)
        self.stdin.drain = mock.AsyncMock()

    async def __call__(self, *args, **kwargs):
        self.args, self.kwargs = args, kwargs
        return self

    async def communicate(self, data: bytes):
        self.fed += data
        if self.hang:
            await asyncio.sleep(60)
        self.returncode = 0
        return b"frame", b""

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        self.returncode = -9
        return -9


class CommandTests(unittest.TestCase):
    def run_with(self, spawned: Spawned, call):
        with mock.patch.object(camera_stream.asyncio, "create_subprocess_exec", spawned), mock.patch.object(camera_stream, "ffmpeg", lambda: "/usr/bin/ffmpeg"):
            return asyncio.run(call())

    def test_the_login_goes_to_ffmpeg_on_standard_input_and_never_on_the_command_line(self):
        for name, call in (("read_once", lambda: camera_stream.read_once(["-nostdin"], ["-f", "rawvideo", "-"], SECRET, timeout=5)),
                           ("start", lambda: camera_stream.start(["-v", "error"], ["pipe:1"], SECRET))):
            with self.subTest(name):
                spawned = Spawned()
                self.run_with(spawned, call)
                self.assertNotIn("s3cret-pass", " ".join(map(str, spawned.args)))
                self.assertNotIn("camera.example.test", " ".join(map(str, spawned.args)))
                self.assertIn(SECRET.encode(), spawned.fed)
                self.assertEqual(list(spawned.args[:1]) + list(spawned.args[-1:]), ["/usr/bin/ffmpeg", "-" if name == "read_once" else "pipe:1"])

    def test_ffmpeg_is_allowed_camera_protocols_only_unless_a_test_widens_them(self):
        self.assertEqual(camera_stream.input_args(), ["-f", "concat", "-safe", "0", "-protocol_whitelist", "concat,pipe,rtsp,rtsps,tcp,udp,rtp,tls,crypto", "-i", "pipe:0"])
        for word in ("file", "http", "https"):
            self.assertNotIn(word, camera_stream.PROTOCOLS.split(","))
        self.assertEqual(camera_stream.input_args("concat,pipe,file")[4:6], ["-protocol_whitelist", "concat,pipe,file"])

    def test_the_child_gets_the_trimmed_environment_and_its_errors_go_nowhere(self):
        spawned = Spawned()
        with mock.patch.object(camera_stream, "child_environment", lambda: {"ONLY": "this"}):
            self.run_with(spawned, lambda: camera_stream.read_once([], ["-"], SECRET, timeout=5))
        self.assertEqual(spawned.kwargs["env"], {"ONLY": "this"})
        self.assertEqual(spawned.kwargs["stderr"], asyncio.subprocess.DEVNULL)  # FFmpeg's own messages can quote the address

    def test_a_reader_that_does_not_finish_in_time_is_ended_and_gives_nothing(self):
        spawned = Spawned(hang=True)
        self.assertIsNone(self.run_with(spawned, lambda: camera_stream.read_once([], ["-"], SECRET, timeout=0.05)))
        self.assertTrue(spawned.killed)

    def test_without_ffmpeg_a_one_shot_read_says_so_and_a_running_reader_is_none(self):
        with mock.patch.object(camera_stream, "ffmpeg", lambda: None):
            with self.assertRaises(FileNotFoundError):
                asyncio.run(camera_stream.read_once([], ["-"], SECRET, timeout=1))
            self.assertIsNone(asyncio.run(camera_stream.start([], ["-"], SECRET)))

    def test_the_manifest_is_one_file_read_over_tcp_with_a_deadline(self):
        self.assertEqual(camera_stream.manifest_bytes("rtsp://camera.example.test/stream"),
                         b"ffconcat version 1.0\nfile rtsp://camera.example.test/stream\noption rtsp_transport tcp\noption rw_timeout 15000000\n")


class OnePlaceTests(unittest.TestCase):
    """The steps are written once. These read the source of ``app/``: the pieces are not imported from, or written out in, any other module."""

    APP = Path(__file__).resolve().parent.parent / "app"

    def sources(self) -> dict[str, str]:
        return {path.relative_to(self.APP).as_posix(): path.read_text(encoding="utf-8") for path in self.APP.rglob("*.py")}

    def test_the_protocol_list_is_written_only_in_camera_stream(self):
        """Every FFmpeg input that reads a camera is built by ``input_args``. The stream probe (ffprobe, whose command has another shape)
        names the list and does not write it out."""
        whitelists = sorted(name for name, source in self.sources().items() if "-protocol_whitelist" in source)
        self.assertEqual(whitelists, ["camera_stream.py", "recording.py"])
        self.assertEqual(self.sources()["recording.py"].count("-protocol_whitelist"), 1)  # The probe alone
        self.assertEqual(sorted(name for name, source in self.sources().items() if "rtsp,rtsps,tcp,udp" in source), ["camera_stream.py"])

    def test_no_module_uses_the_pieces_by_their_old_private_names(self):
        """Recording was the last (the owner's decision of 1 December 2026: the small step)."""
        users = sorted(name for name, source in self.sources().items() if "_manifest_bytes" in source or "_PROTOCOLS" in source.replace("STREAM_PROTOCOLS", "").replace("REPLAY_PROTOCOLS", ""))
        self.assertEqual(users, [])

    def test_web_addresses_are_allowed_only_for_a_cameras_replay(self):
        self.assertEqual(sorted(set(camera_stream.REPLAY_PROTOCOLS.split(",")) - set(camera_stream.PROTOCOLS.split(","))), ["file", "http", "https"])
        users = sorted(name for name, source in self.sources().items() if "REPLAY_PROTOCOLS" in source)
        self.assertEqual(users, ["backfill.py", "camera_stream.py"])


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        previous = os.environ.get("NVR_CREDENTIAL_KEY_PATH")
        self.addCleanup(lambda: os.environ.pop("NVR_CREDENTIAL_KEY_PATH", None) if previous is None else os.environ.__setitem__("NVR_CREDENTIAL_KEY_PATH", previous))
        os.environ["NVR_CREDENTIAL_KEY_PATH"] = str(Path(self.temporary.name) / "credentials.key")

    def row(self, main: str, sub: str | None = None, public: str | None = None) -> dict:
        return {"stream_url_ciphertext": encrypt(main), "live_substream_url_ciphertext": encrypt(sub) if sub else None, "public_address": public}

    def test_the_address_given_to_ffmpeg_is_the_one_the_camera_address_rule_checked(self):
        seen = []

        def pin(url, *, allow_public=None):
            seen.append((url, allow_public))
            return url.replace("camera.example.test", "192.0.2.10")

        with mock.patch.object(camera_destination, "pin_url", pin):
            private = camera_stream.source_for(self.row("rtsp://viewer:pw@camera.example.test/main"))
            public = camera_stream.source_for(self.row("rtsp://viewer:pw@camera.example.test/main", public="allowed"))
        self.assertEqual((private, public), ("rtsp://viewer:pw@192.0.2.10/main",) * 2)  # The login, path and port as written; the host as checked
        self.assertEqual([allowed for _, allowed in seen], [False, True])  # A public address only for a camera whose row allows one

    def test_the_low_resolution_stream_is_used_when_asked_for_and_the_camera_has_one(self):
        with mock.patch.object(camera_destination, "pin_url", lambda url, **_: url):
            both = self.row("rtsp://camera.example.test/main", "rtsp://camera.example.test/sub")
            self.assertEqual(camera_stream.source_for(both, prefer_substream=True), "rtsp://camera.example.test/sub")
            self.assertEqual(camera_stream.source_for(both), "rtsp://camera.example.test/main")
            self.assertEqual(camera_stream.source_for(self.row("rtsp://camera.example.test/main"), prefer_substream=True), "rtsp://camera.example.test/main")

    def test_an_address_that_is_not_a_camera_stream_or_that_the_rule_refuses_is_an_error_that_holds_no_address(self):
        for stored in ("http://camera.example.test/stream", "file:///etc/passwd", "rtsp://camera.example.test/a b"):
            with self.subTest(stored), self.assertRaises(ValueError) as caught:
                camera_stream.source_for(self.row(stored))
            self.assertNotIn("camera.example.test", str(caught.exception))
        with self.assertRaises(camera_destination.RefusedDestination) as refused:
            camera_stream.source_for(self.row("rtsp://viewer:pw@169.254.169.254/main"))  # A link-local address: never a camera
        self.assertNotIn("169.254.169.254", str(refused.exception))


@unittest.skipUnless(FFMPEG, "FFmpeg is required")
class RealFfmpegTests(unittest.TestCase):
    def test_one_frame_is_read_from_a_generated_file_standing_in_for_a_camera(self):
        import subprocess

        with tempfile.TemporaryDirectory() as folder:
            clip = Path(folder) / "clip.mp4"
            subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x48:r=5:d=1", "-pix_fmt", "yuv420p", str(clip)], check=True, timeout=60)
            with mock.patch.object(camera_stream, "manifest_bytes", lambda source: f"ffconcat version 1.0\nfile {source}\n".encode()):
                answer = asyncio.run(camera_stream.read_once(["-nostdin", "-v", "error"], ["-an", "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "-"],
                                                             f"file:{clip}", timeout=30, protocols="concat,pipe,file"))
                refused = asyncio.run(camera_stream.read_once(["-nostdin", "-v", "error"], ["-an", "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "-"],
                                                              f"file:{clip}", timeout=30))
        self.assertEqual((answer[0], len(answer[1])), (0, 64 * 48))
        self.assertNotEqual(refused[0], 0)  # With camera protocols only, a file is not read
        self.assertEqual(refused[1], b"")


if __name__ == "__main__":
    unittest.main()
