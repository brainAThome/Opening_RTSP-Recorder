"""Tests for the second ffmpeg run with AAC audio in recorder.py.

Background (2026-12-02): cameras that send G.711 audio (pcm_alaw, pcm_mulaw)
cannot be recorded with "-c copy" into MP4; ffmpeg ends at once with
"Could not find tag for codec pcm_alaw in stream #1, codec not currently
supported in container". The monitor now starts ffmpeg a second time, copies
the video and encodes the audio as AAC.

Runs without Home Assistant, without pytest and without ffmpeg:
    python3 -m unittest tests.test_recorder_aac_fallback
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

# Load recorder (and the helpers it imports) as part of a stub package, so the
# component's __init__.py and Home Assistant are not needed.
_PKG = "rtsp_recorder_under_test"
if _PKG not in sys.modules:
    _pkg = types.ModuleType(_PKG)
    _pkg.__path__ = [str(COMPONENT_DIR)]
    sys.modules[_PKG] = _pkg
recorder = importlib.import_module(f"{_PKG}.recorder")

URL = "rtsp://user:secret@192.0.2.10:554/stream1"
G711_ERROR = (
    b"[mp4 @ 0x55d0] Could not find tag for codec pcm_alaw in stream #1, "
    b"codec not currently supported in container\n"
    b"Could not write header for output file #0 (incorrect codec parameters ?): Invalid argument\n"
)
OTHER_ERROR = b"[tcp @ 0x55d0] Connection to tcp://192.0.2.10:554 failed: Connection refused\n"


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
    """Stands in for an asyncio subprocess that has already finished."""

    pid = 4711

    def __init__(self, returncode: int, stderr: bytes = b""):
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self):
        return b"", self._stderr


class _FakeFfmpeg:
    """Replacement for asyncio.create_subprocess_exec.

    Records every command. A recording run (input is the RTSP URL) ends with
    the next prepared result and writes its output file on success; a remux
    run (input is a file) always succeeds.
    """

    def __init__(self, *recording_results):
        self.commands = []
        self._results = list(recording_results)

    async def __call__(self, *cmd, **_kwargs):
        cmd = list(cmd)
        self.commands.append(cmd)
        source = cmd[cmd.index("-i") + 1]
        if source.startswith("rtsp://"):
            returncode, stderr = self._results.pop(0)
        else:
            returncode, stderr = 0, b""
        if returncode == 0:
            with open(cmd[-1], "wb") as f:
                f.write(b"video")
        return _FakeProcess(returncode, stderr)

    @property
    def recording_runs(self):
        return [c for c in self.commands if c[c.index("-i") + 1].startswith("rtsp://")]


class MonitorRecordingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.final_path = os.path.join(self._tmp.name, "Opening_IndoorCam", "video.mp4")
        self.tmp_path = self.final_path + ".tmp"
        os.makedirs(os.path.dirname(self.final_path))
        self.results = []
        patcher = mock.patch.object(recorder, "log_to_file", lambda msg: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _on_complete(self, path, success, error_msg):
        self.results.append((path, success, error_msg))

    def _monitor(self, first_process, ffmpeg, **kwargs):
        with mock.patch.object(recorder.asyncio, "create_subprocess_exec", ffmpeg):
            _run(
                recorder._monitor_recording(
                    first_process, self.tmp_path, self.final_path, self._on_complete, **kwargs
                )
            )

    def _write_tmp(self, content: bytes = b"video"):
        with open(self.tmp_path, "wb") as f:
            f.write(content)

    def test_g711_audio_starts_a_second_run_with_aac(self):
        ffmpeg = _FakeFfmpeg((0, b""))
        self._monitor(_FakeProcess(1, G711_ERROR), ffmpeg, rtsp_url=URL, duration=60)

        self.assertEqual(len(ffmpeg.recording_runs), 1)
        cmd = ffmpeg.recording_runs[0]
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertEqual(cmd[cmd.index("-i") + 1], URL)
        self.assertEqual(cmd[cmd.index("-t") + 1], "60")
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")
        self.assertEqual(cmd[cmd.index("-rtsp_transport") + 1], "tcp")
        self.assertEqual(cmd[-1], self.tmp_path)
        # The output name ends in ".tmp", so the format has to be named
        self.assertEqual(cmd[cmd.index("-f") + 1], "mp4")
        self.assertEqual(cmd[cmd.index("-movflags") + 1], "+faststart")
        self.assertEqual(cmd[cmd.index("-b:a") + 1], "64k")
        self.assertEqual(cmd[cmd.index("-ar") + 1], "16000")
        self.assertEqual(cmd[cmd.index("-ac") + 1], "1")
        # Options that belong to the output must follow the input
        self.assertLess(cmd.index("-i"), cmd.index("-t"))
        self.assertLess(cmd.index("-i"), cmd.index("-c:a"))

        self.assertEqual(self.results, [(self.final_path, True, None)])
        self.assertTrue(os.path.exists(self.final_path))
        self.assertFalse(os.path.exists(self.tmp_path))

    def test_each_g711_message_triggers_the_second_run(self):
        for stderr in (
            b"Could not find tag for codec pcm_mulaw in stream #1\n",
            b"codec not currently supported in container\n",
            b"Stream #0:1: Audio: pcm_mulaw, 8000 Hz, mono\nConversion failed!\n",
            b"Stream #0:1: Audio: pcm_alaw, 8000 Hz, mono\nConversion failed!\n",
        ):
            with self.subTest(stderr=stderr):
                ffmpeg = _FakeFfmpeg((0, b""))
                self._monitor(_FakeProcess(1, stderr), ffmpeg, rtsp_url=URL, duration=30)
                self.assertEqual(len(ffmpeg.recording_runs), 1)
                os.remove(self.final_path)

    def test_only_the_end_of_the_error_output_is_examined(self):
        """Present behaviour: the last 500 characters of stderr decide."""
        ffmpeg = _FakeFfmpeg((0, b""))
        self._monitor(_FakeProcess(1, G711_ERROR + b"x" * 250), ffmpeg, rtsp_url=URL, duration=60)
        self.assertEqual(len(ffmpeg.recording_runs), 1)
        os.remove(self.final_path)

        ffmpeg = _FakeFfmpeg()
        self._monitor(_FakeProcess(1, G711_ERROR + b"x" * 500), ffmpeg, rtsp_url=URL, duration=60)
        self.assertEqual(ffmpeg.commands, [])
        self.assertFalse(self.results[-1][1])

    def test_leftover_of_the_failed_run_is_removed_first(self):
        self._write_tmp(b"broken")
        seen = []

        class Ffmpeg(_FakeFfmpeg):
            async def __call__(inner, *cmd, **kwargs):
                if not inner.commands:
                    seen.append(os.path.exists(self.tmp_path))
                return await super().__call__(*cmd, **kwargs)

        self._monitor(_FakeProcess(1, G711_ERROR), Ffmpeg((0, b"")), rtsp_url=URL, duration=60)
        self.assertEqual(seen, [False])
        self.assertEqual(self.results, [(self.final_path, True, None)])

    def test_second_run_is_not_repeated_when_it_fails_too(self):
        ffmpeg = _FakeFfmpeg((1, G711_ERROR))
        self._monitor(_FakeProcess(1, G711_ERROR), ffmpeg, rtsp_url=URL, duration=60)

        self.assertEqual(len(ffmpeg.commands), 1)
        self.assertEqual(len(self.results), 1)
        path, success, error_msg = self.results[0]
        self.assertEqual(path, self.final_path)
        self.assertFalse(success)
        self.assertTrue(error_msg)
        self.assertFalse(os.path.exists(self.final_path))

    def test_other_errors_do_not_start_a_second_run(self):
        ffmpeg = _FakeFfmpeg()
        self._monitor(_FakeProcess(1, OTHER_ERROR), ffmpeg, rtsp_url=URL, duration=60)

        self.assertEqual(ffmpeg.commands, [])
        self.assertEqual(len(self.results), 1)
        self.assertFalse(self.results[0][1])

    def test_successful_recording_is_not_repeated(self):
        self._write_tmp()
        ffmpeg = _FakeFfmpeg()
        self._monitor(_FakeProcess(0), ffmpeg, rtsp_url=URL, duration=60)

        self.assertEqual(ffmpeg.recording_runs, [])
        self.assertEqual(self.results, [(self.final_path, True, None)])

    def test_without_url_and_duration_nothing_is_repeated(self):
        """The former call without the two new arguments keeps its behaviour."""
        ffmpeg = _FakeFfmpeg()
        self._monitor(_FakeProcess(1, G711_ERROR), ffmpeg)

        self.assertEqual(ffmpeg.commands, [])
        self.assertFalse(self.results[0][1])


class RecordStreamTest(unittest.TestCase):
    """async_record_stream hands URL and duration to the monitor."""

    def test_g711_camera_is_recorded_with_the_second_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            final_path = os.path.join(tmp, "Opening_IndoorCam", "video.mp4")
            ffmpeg = _FakeFfmpeg((1, G711_ERROR), (0, b""))
            results = []

            async def scenario():
                tasks = []
                hass = types.SimpleNamespace(
                    async_create_task=lambda coro: tasks.append(asyncio.ensure_future(coro))
                )
                await recorder.async_record_stream(
                    hass, URL, 45, final_path,
                    on_complete=lambda *args: results.append(args),
                )
                await asyncio.gather(*tasks)

            with mock.patch.object(recorder, "log_to_file", lambda msg: None), \
                    mock.patch.object(recorder.asyncio, "create_subprocess_exec", ffmpeg):
                _run(scenario())

            first, second = ffmpeg.recording_runs
            self.assertEqual(first[first.index("-c") + 1], "copy")
            self.assertEqual(second[second.index("-c:a") + 1], "aac")
            self.assertEqual(second[second.index("-i") + 1], URL)
            self.assertEqual(second[second.index("-t") + 1], "45")
            self.assertEqual(second[-1], first[-1])
            self.assertEqual(results, [(final_path, True, None)])
            self.assertTrue(os.path.exists(final_path))


if __name__ == "__main__":
    unittest.main()
