"""Tests for analysis_helpers: results are read on demand, newest first.

Background (2026-12-02): every call used to parse and keep all result.json
files. With 5565 analyses one call needed 3.5 GB of RAM, and overlapping
calls got Home Assistant killed by the kernel. These tests pin down both the
returned values and how many result files a call may open.

Runs without Home Assistant and without pytest:
    python3 -m unittest tests.test_analysis_helpers
Set RTSP_RECORDER_DIR to test a copy of the component in another directory.
"""
import builtins
import importlib
import json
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

# Load analysis_helpers (and the face_matching it imports) as part of a stub
# package, so the component's __init__.py and Home Assistant are not needed.
_PKG = "rtsp_recorder_under_test"
_pkg = types.ModuleType(_PKG)
_pkg.__path__ = [str(COMPONENT_DIR)]
sys.modules[_PKG] = _pkg
helpers = importlib.import_module(f"{_PKG}.analysis_helpers")


def _name(index: int) -> str:
    """Job directory name; a higher index is a newer analysis."""
    return f"analysis_20260101_{index:06d}"


def _video(index: int) -> str:
    return f"/media/rtsp_recordings/Küche/video_{index:04d}.mp4"


class AnalysisHelpersTest(unittest.TestCase):
    RESULTS = 260

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        for index in range(1, self.RESULTS + 1):
            self._write(index, _video(index))
        # Things that must be ignored
        os.makedirs(os.path.join(self.root, "analysis_20251231_235959", "frames"))  # job without result
        os.makedirs(os.path.join(self.root, "something_else"))
        with open(os.path.join(self.root, "analysis_file"), "w", encoding="utf-8") as f:
            f.write("not a directory")

    def _write(self, index: int, video_path: str, **extra) -> None:
        job_dir = os.path.join(self.root, _name(index))
        os.makedirs(os.path.join(job_dir, "frames"), exist_ok=True)
        data = {
            "status": "completed",
            "video_path": video_path,
            "created_utc": _name(index)[len("analysis_"):],
            "device": "cpu",
            "duration_sec": 1.5,
            "frame_count": 2,
            "frames": [{"t": 0}, {"t": 1}],
            "detections": [{"faces": [{"embedding": [0.1] * 8}]}],
        }
        data.update(extra)
        with open(os.path.join(job_dir, "result.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def _count_opens(self, func, *args):
        """Call func and return (result, number of result.json files opened).

        Only successful opens count; a job without a result file costs nothing.
        """
        opened = []
        real_open = builtins.open

        def counting_open(file, *a, **kw):
            handle = real_open(file, *a, **kw)
            if str(file).endswith("result.json"):
                opened.append(str(file))
            return handle

        with mock.patch("builtins.open", counting_open):
            result = func(*args)
        return result, len(opened)

    # ----- _find_analysis_for_video -----

    def test_find_newest_opens_one_file(self):
        result, opens = self._count_opens(helpers._find_analysis_for_video, self.root, _video(self.RESULTS))
        self.assertEqual(result["video_path"], _video(self.RESULTS))
        self.assertNotIn("frames", result)
        self.assertIn("detections", result)
        self.assertEqual(opens, 1)

    def test_find_window_is_200_newest(self):
        inside = self.RESULTS - 199   # 200th newest result
        outside = self.RESULTS - 200  # 201st newest result
        self.assertEqual(helpers._find_analysis_for_video(self.root, _video(inside))["video_path"], _video(inside))
        self.assertIsNone(helpers._find_analysis_for_video(self.root, _video(outside)))

    def test_find_unknown_stops_after_window(self):
        result, opens = self._count_opens(helpers._find_analysis_for_video, self.root, "/media/unknown.mp4")
        self.assertIsNone(result)
        self.assertEqual(opens, 200)

    def test_find_returns_newest_of_duplicates(self):
        self._write(self.RESULTS + 1, _video(self.RESULTS - 5), marker="newer")
        result = helpers._find_analysis_for_video(self.root, _video(self.RESULTS - 5))
        self.assertEqual(result.get("marker"), "newer")

    def test_find_skips_unreadable_results(self):
        broken = os.path.join(self.root, _name(self.RESULTS), "result.json")
        with open(broken, "w", encoding="utf-8") as f:
            f.write('{"status": "started", "video_path": ')
        with open(os.path.join(self.root, _name(self.RESULTS - 1), "result.json"), "w", encoding="utf-8") as f:
            f.write("[]")
        self.assertIsNone(helpers._find_analysis_for_video(self.root, _video(self.RESULTS)))
        # The two unreadable results do not use up the window of 200.
        inside = self.RESULTS - 201
        self.assertEqual(helpers._find_analysis_for_video(self.root, _video(inside))["video_path"], _video(inside))

    def test_find_missing_directory(self):
        self.assertIsNone(helpers._find_analysis_for_video(os.path.join(self.root, "missing"), _video(1)))

    # ----- _read_analysis_results -----

    def test_read_page_loads_only_that_page(self):
        result, opens = self._count_opens(helpers._read_analysis_results, self.root, 20, 2, 25)
        expected = [_video(i) for i in range(self.RESULTS - 25, self.RESULTS - 50, -1)]
        self.assertEqual([item["video_path"] for item in result["items"]], expected)
        self.assertEqual(result["total"], self.RESULTS)
        self.assertEqual(result["page"], 2)
        self.assertEqual(result["per_page"], 25)
        self.assertEqual(result["total_pages"], 11)
        self.assertTrue(all("frames" not in item for item in result["items"]))
        self.assertEqual(opens, 25)

    def test_read_legacy_limit(self):
        result, opens = self._count_opens(helpers._read_analysis_results, self.root, 20)
        self.assertEqual([item["video_path"] for item in result["items"]],
                         [_video(i) for i in range(self.RESULTS, self.RESULTS - 20, -1)])
        self.assertEqual(
            {k: result[k] for k in ("total", "page", "per_page", "total_pages")},
            {"total": self.RESULTS, "page": 1, "per_page": 20, "total_pages": 1},
        )
        self.assertEqual(opens, 20)

    def test_read_page_is_clamped(self):
        low = helpers._read_analysis_results(self.root, 20, 0, 25)
        high = helpers._read_analysis_results(self.root, 20, 999, 25)
        self.assertEqual(low["page"], 1)
        self.assertEqual(high["page"], 11)
        self.assertEqual(len(high["items"]), self.RESULTS - 250)
        self.assertEqual(high["items"][-1]["video_path"], _video(1))

    def test_read_legacy_wrapper(self):
        items = helpers._read_analysis_results_legacy(self.root, 3)
        self.assertEqual([item["video_path"] for item in items],
                         [_video(self.RESULTS), _video(self.RESULTS - 1), _video(self.RESULTS - 2)])

    def test_read_missing_directory(self):
        result = helpers._read_analysis_results(os.path.join(self.root, "missing"), 20, 1, 10)
        self.assertEqual(result, {"items": [], "total": 0, "page": 1, "per_page": 10, "total_pages": 0})

    def test_read_empty_directory(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(helpers._read_analysis_results(empty, 20),
                             {"items": [], "total": 0, "page": 1, "per_page": 20, "total_pages": 1})
            self.assertEqual(helpers._read_analysis_results(empty, 20, 1, 10),
                             {"items": [], "total": 0, "page": 1, "per_page": 10, "total_pages": 0})

    def test_read_limit_zero_and_negative(self):
        for limit in (0, -1):
            result, opens = self._count_opens(helpers._read_analysis_results, self.root, limit)
            self.assertEqual(result["items"], [])
            self.assertEqual(result["total"], self.RESULTS)
            self.assertEqual(opens, 0)

    def test_read_negative_page_is_first_page(self):
        result = helpers._read_analysis_results(self.root, 20, -3, 25)
        self.assertEqual(result["page"], 1)
        self.assertEqual(result["items"][0]["video_path"], _video(self.RESULTS))

    def test_read_is_capped(self):
        cap = helpers._MAX_RESULTS_PER_CALL
        legacy, opens = self._count_opens(helpers._read_analysis_results, self.root, 100000)
        self.assertEqual(len(legacy["items"]), cap)
        self.assertEqual(legacy["per_page"], cap)
        self.assertEqual(opens, cap)
        paged, opens = self._count_opens(helpers._read_analysis_results, self.root, 20, 1, 100000)
        self.assertEqual(len(paged["items"]), cap)
        self.assertEqual(paged["per_page"], cap)
        self.assertEqual(paged["total_pages"], 2)
        self.assertEqual(opens, cap)

    def test_read_skips_result_being_written(self):
        """A half-written newest result is left out, the page is still full."""
        with open(os.path.join(self.root, _name(self.RESULTS), "result.json"), "w", encoding="utf-8") as f:
            f.write('{"status": "started", "video_path": ')
        for args in ((20,), (20, 1, 20)):
            result = helpers._read_analysis_results(self.root, *args)
            self.assertEqual([item["video_path"] for item in result["items"]],
                             [_video(i) for i in range(self.RESULTS - 1, self.RESULTS - 21, -1)])
            self.assertEqual(result["total"], self.RESULTS - 1)
        one = helpers._read_analysis_results(self.root, 1)
        self.assertEqual([item["video_path"] for item in one["items"]], [_video(self.RESULTS - 1)])

    def test_read_orders_by_directory_name(self):
        """A result without created_utc sits where its directory name puts it."""
        path = os.path.join(self.root, _name(self.RESULTS), "result.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"status": "completed", "video_path": "/media/no_created.mp4"}, f)
        items = helpers._read_analysis_results(self.root, 2)["items"]
        self.assertEqual([item["video_path"] for item in items], ["/media/no_created.mp4", _video(self.RESULTS - 1)])

    # ----- _build_analysis_index -----

    def test_index_contains_all_videos(self):
        index, opens = self._count_opens(helpers._build_analysis_index, self.root)
        self.assertEqual(index, {_video(i) for i in range(1, self.RESULTS + 1)})
        self.assertEqual(opens, self.RESULTS)

    def test_index_reads_newest_up_to_limit(self):
        with mock.patch.object(helpers, "_INDEX_LIMIT", 5):
            index, opens = self._count_opens(helpers._build_analysis_index, self.root)
        self.assertEqual(index, {_video(i) for i in range(self.RESULTS, self.RESULTS - 5, -1)})
        self.assertEqual(opens, 5)

    def test_index_missing_directory(self):
        self.assertEqual(helpers._build_analysis_index(os.path.join(self.root, "missing")), set())


if __name__ == "__main__":
    unittest.main()
