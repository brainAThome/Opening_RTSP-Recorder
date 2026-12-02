"""Tests for the frame rate plausibility check (recording and analysis).

Background (2026-09-13): ffprobe reports r_frame_rate 90000/1 for some Ring
recordings. That is the stream's time base, not a frame rate. The analysis
took the value and rendered the annotated video with -r 90000: four ffmpeg
processes ran for 28 to 78 minutes.

Only rates between 1 and 60 are accepted now, otherwise the analysis falls
back to 15. recorder_optimized.py applies the same check and sets no -r; at
present no other module of the component imports it.

Runs without Home Assistant and without pytest:
    python3 -m unittest tests.test_fps_plausibility
Set RTSP_RECORDER_DIR to test a copy of the component in another directory.
"""
import asyncio
import importlib
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

COMPONENT_DIR = Path(
    os.environ.get("RTSP_RECORDER_DIR")
    or Path(__file__).resolve().parents[1] / "custom_components" / "rtsp_recorder"
)

# Load the modules as part of a stub package, so the component's __init__.py
# and Home Assistant are not needed.
_PKG = "rtsp_recorder_under_test"
if _PKG not in sys.modules:
    _pkg = types.ModuleType(_PKG)
    _pkg.__path__ = [str(COMPONENT_DIR)]
    sys.modules[_PKG] = _pkg

# analysis.py imports aiohttp at module level; the function under test does
# not use it. Stub it only where it is not installed.
try:
    import aiohttp  # noqa: F401
except ImportError:
    sys.modules["aiohttp"] = types.ModuleType("aiohttp")

analysis = importlib.import_module(f"{_PKG}.analysis")
recorder_optimized = importlib.import_module(f"{_PKG}.recorder_optimized")


def _run(coro):
    """Run a coroutine on a loop of its own.

    Unlike asyncio.run() this leaves the thread's current event loop alone,
    so tests that run later in the same process (pytest with the Home
    Assistant plugin) still find theirs.
    """
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _FakeProcess:
    """Stands in for an asyncio subprocess; returns a fixed stdout."""

    pid = 4711
    returncode = 0

    def __init__(self, stdout: bytes):
        self._stdout = stdout

    async def communicate(self):
        return self._stdout, b""


def _exec_returning(*outputs: bytes):
    """Replacement for asyncio.create_subprocess_exec.

    Returns one fake process per call, in order, and records the commands.
    """
    calls = []
    pending = list(outputs)

    async def fake_exec(*cmd, **_kwargs):
        calls.append(list(cmd))
        return _FakeProcess(pending.pop(0))

    return fake_exec, calls


class AnalysisVideoFpsTest(unittest.TestCase):
    """analysis._get_video_fps: rate of a recorded file."""

    def _fps(self, ffprobe_output: bytes) -> float:
        fake_exec, _ = _exec_returning(ffprobe_output)
        with mock.patch.object(analysis.asyncio, "create_subprocess_exec", fake_exec):
            return _run(analysis._get_video_fps("/media/video.mp4"))

    def test_plausible_rates_are_returned(self):
        self.assertEqual(self._fps(b"15/1\n"), 15.0)
        self.assertEqual(self._fps(b"25\n"), 25.0)
        self.assertAlmostEqual(self._fps(b"30000/1001\n"), 29.97, places=2)

    def test_limits_are_inclusive(self):
        self.assertEqual(self._fps(b"1/1\n"), 1.0)
        self.assertEqual(self._fps(b"60/1\n"), 60.0)

    def test_time_base_is_not_a_frame_rate(self):
        """The value from 2026-09-13: 90000/1 must not reach ffmpeg -r."""
        self.assertEqual(self._fps(b"90000/1\n"), 15.0)

    def test_out_of_range_rates_fall_back(self):
        self.assertEqual(self._fps(b"61/1\n"), 15.0)
        self.assertEqual(self._fps(b"1/2\n"), 15.0)
        self.assertEqual(self._fps(b"0/1\n"), 15.0)

    def test_implausible_rate_is_logged(self):
        with self.assertLogs(analysis._LOGGER, level="WARNING") as logs:
            self._fps(b"90000/1\n")
        self.assertIn("90000.0", logs.output[0])

    def test_unreadable_output_falls_back(self):
        self.assertEqual(self._fps(b""), 15.0)
        self.assertEqual(self._fps(b"N/A\n"), 15.0)
        self.assertEqual(self._fps(b"0/0\n"), 15.0)


class RecorderStreamFpsTest(unittest.TestCase):
    """OptimizedRecorder: rate of the live stream and the resulting command."""

    def setUp(self):
        self.recorder = recorder_optimized.OptimizedRecorder(hass=None)

    def _detect(self, ffprobe_output: bytes):
        fake_exec, _ = _exec_returning(ffprobe_output)
        with mock.patch.object(recorder_optimized.asyncio, "create_subprocess_exec", fake_exec):
            return _run(self.recorder._detect_stream_fps("rtsp://camera/stream"))

    def _ffmpeg_command(self, ffprobe_output: bytes) -> list:
        """Command _start_ffmpeg would run after ffprobe returned the given output."""
        fake_exec, calls = _exec_returning(ffprobe_output, b"")
        with tempfile.TemporaryDirectory() as tmp:
            job = recorder_optimized.RecordingJob(
                camera_name="Haustür",
                output_path=os.path.join(tmp, "Haustür", "video.mp4"),
                duration=60,
                rtsp_url="rtsp://camera/stream",
            )
            with mock.patch.object(recorder_optimized.asyncio, "create_subprocess_exec", fake_exec):
                _run(self.recorder._start_ffmpeg(job))
        self.assertEqual([cmd[0] for cmd in calls], ["ffprobe", "ffmpeg"])
        return calls[1]

    def test_plausible_rates_are_returned(self):
        self.assertEqual(self._detect(b"15/1\n"), 15.0)
        self.assertEqual(self._detect(b"1/1\n"), 1.0)
        self.assertEqual(self._detect(b"60/1\n"), 60.0)
        self.assertAlmostEqual(self._detect(b"30000/1001\n"), 29.97, places=2)

    def test_time_base_is_not_a_frame_rate(self):
        with self.assertLogs(recorder_optimized._LOGGER, level="WARNING") as logs:
            self.assertIsNone(self._detect(b"90000/1\n"))
        self.assertIn("90000.0", logs.output[0])

    def test_out_of_range_rates_are_dropped(self):
        self.assertIsNone(self._detect(b"61/1\n"))
        self.assertIsNone(self._detect(b"1/2\n"))

    def test_unreadable_output_is_dropped(self):
        self.assertIsNone(self._detect(b"N/A\n"))

    def test_command_carries_a_plausible_rate(self):
        cmd = self._ffmpeg_command(b"15/1\n")
        self.assertEqual(cmd[cmd.index("-r") + 1], "15.0")

    def test_command_has_no_rate_for_the_time_base(self):
        self.assertNotIn("-r", self._ffmpeg_command(b"90000/1\n"))


if __name__ == "__main__":
    unittest.main()
