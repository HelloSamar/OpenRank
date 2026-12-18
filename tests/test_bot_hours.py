"""Tests for bot_hours.py: the daily hours the admin bot listens (India time)."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot_hours as bh


def utc(hour, minute=0):
    return datetime(2026, 12, 15, hour, minute, tzinfo=timezone.utc)


class WindowTests(unittest.TestCase):
    def test_empty_and_all_day_words_mean_no_limit(self):
        for raw in ("", "  ", "always", "ALL DAY", "24/7"):
            self.assertIsNone(bh.parse_window(raw), raw)
            self.assertTrue(bh.in_window(raw, utc(3)))

    def test_inside_and_outside_in_india_time(self):
        # 06:00-23:00 IST is 00:30-17:30 UTC
        self.assertTrue(bh.in_window("06:00-23:00", utc(0, 30)))
        self.assertFalse(bh.in_window("06:00-23:00", utc(0, 29)))
        self.assertTrue(bh.in_window("06:00-23:00", utc(17, 29)))
        self.assertFalse(bh.in_window("06:00-23:00", utc(17, 30)))

    def test_a_window_may_cross_midnight(self):
        # 22:00-02:00 IST is 16:30-20:30 UTC
        for hour, minute, expected in ((16, 29, False), (16, 30, True), (19, 0, True), (20, 29, True), (20, 30, False)):
            self.assertEqual(bh.in_window("22:00-02:00", utc(hour, minute)), expected, (hour, minute))

    def test_spellings(self):
        self.assertEqual(bh.parse_window("06:00 to 23:30"), ((6, 0), (23, 30)))
        self.assertEqual(bh.parse_window("6:00\u201323:00"), ((6, 0), (23, 0)))

    def test_bad_windows_are_refused(self):
        for bad in ("9", "06:00", "06:00-", "06:00-06:00", "25:00-26:00", "a-b", "06:00-12:00-18:00"):
            with self.subTest(bad=bad), self.assertRaises(bh.ScheduleError):
                bh.parse_window(bad)

    def test_parse_times(self):
        self.assertEqual(bh.parse_times("20:00, 09:30 ,20:00;06:05"), [(6, 5), (9, 30), (20, 0)])
        for bad in ("", "9", "24:00", "12:60", "noon"):
            with self.subTest(bad=bad), self.assertRaises(bh.ScheduleError):
                bh.parse_times(bad)


class CommandLineTests(unittest.TestCase):
    def run_check(self, hours, now):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "github_output"
            out.write_text("")
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out), "ADMIN_BOT_HOURS": hours}):
                code = bh.window_check(now)
            return code, out.read_text().split()

    def test_the_workflow_gets_inside_true_or_false(self):
        self.assertEqual(self.run_check("06:00-23:00", utc(5)), (0, ["inside=true"]))
        self.assertEqual(self.run_check("06:00-23:00", utc(18)), (0, ["inside=false"]))
        self.assertEqual(self.run_check("", utc(18)), (0, ["inside=true"]))

    def test_an_invalid_setting_fails_loudly(self):
        self.assertEqual(self.run_check("nonsense", utc(5)), (2, ["inside=false"]))

    def test_main(self):
        with mock.patch.object(bh, "window_check", return_value=0) as check:
            self.assertEqual(bh.main(["--in-window"]), 0)
        check.assert_called_once()
        self.assertEqual(bh.main([]), 0)                                   # no option: prints the help


if __name__ == "__main__":
    unittest.main()
