from __future__ import annotations

import unittest

from studio.server import live


class LiveClipWindowTest(unittest.TestCase):
    """Метка — момент нажатия хоткея; клип — предыдущие секунды до неё."""

    def test_clip_is_previous_seconds_before_mark(self) -> None:
        text, intervals = live.build_timecodes([{"offset_sec": 300.0}], 60.0)
        self.assertEqual(intervals, [(240.0, 300.0)])
        self.assertEqual(text, "00:04:00-00:05:00")

    def test_clip_does_not_include_time_after_press(self) -> None:
        _, intervals = live.build_timecodes([{"offset_sec": 100.0}], 45.0)
        self.assertEqual(intervals, [(55.0, 100.0)])

    def test_mark_near_stream_start_starts_at_zero(self) -> None:
        _, intervals = live.build_timecodes([{"offset_sec": 20.0}], 60.0)
        self.assertEqual(intervals, [(0.0, 20.0)])

    def test_vod_shorter_than_mark_shifts_window_back(self) -> None:
        _, intervals = live.build_timecodes(
            [{"offset_sec": 100.0}], 60.0, duration=90.0
        )
        self.assertEqual(intervals, [(30.0, 90.0)])

    def test_mark_far_beyond_vod_is_skipped(self) -> None:
        text, intervals = live.build_timecodes(
            [{"offset_sec": 500.0}], 60.0, duration=100.0
        )
        self.assertEqual(intervals, [])
        self.assertEqual(text, "")

    def test_marks_sorted_and_duplicates_collapsed(self) -> None:
        marks = [
            {"offset_sec": 300.0},
            {"offset_sec": 100.0},
            {"offset_sec": 100.4},
            {"offset_sec": None},
        ]
        _, intervals = live.build_timecodes(marks, 60.0)
        self.assertEqual(intervals, [(40.0, 100.0), (240.0, 300.0)])

    def test_clip_window_helper(self) -> None:
        self.assertEqual(live.clip_window(120.0, 60.0), (60.0, 120.0))
        self.assertEqual(live.clip_window(10.0, 60.0), (0.0, 10.0))
        # Минимальная длина клипа — 5 секунд.
        self.assertEqual(live.clip_window(100.0, 1.0), (95.0, 100.0))


if __name__ == "__main__":
    unittest.main()
