"""Tests for the India-time session schedule of the marathon (marathon_schedule.py)."""

import argparse
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import random

import marathon as mr
import marathon_schedule as ms
import quiz_bot as qb

IST = ms.IST


def ist(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=IST)


class ParseTests(unittest.TestCase):
    def test_parses_sorts_and_removes_duplicates(self):
        self.assertEqual(ms.parse_times("20:00, 09:30 ,20:00;06:05"), [(6, 5), (9, 30), (20, 0)])

    def test_rejects_bad_input(self):
        for bad in ("", "  ,  ", "9", "24:00", "12:60", "noon", "12:00:00", "-1:00", "12:xx"):
            with self.subTest(bad=bad), self.assertRaises(ms.ScheduleError):
                ms.parse_times(bad)

    def test_continuous_words(self):
        self.assertTrue(ms.is_continuous(" Continuous "))
        self.assertFalse(ms.is_continuous("12:00"))
        self.assertFalse(ms.is_continuous(""))


class DueTests(unittest.TestCase):
    times = [(12, 0), (20, 0)]

    def test_not_due_before_the_start_time(self):
        self.assertIsNone(ms.due_slot(ist(2026, 12, 14, 11, 59), self.times, {}, 90))

    def test_due_from_the_start_time_until_the_grace_period_ends(self):
        for moment in (ist(2026, 12, 14, 12, 0), ist(2026, 12, 14, 13, 29)):
            key, slot = ms.due_slot(moment, self.times, {}, 90)
            self.assertEqual(key, "2026-12-14T12:00")
            self.assertEqual(slot, ist(2026, 12, 14, 12, 0))
        self.assertIsNone(ms.due_slot(ist(2026, 12, 14, 13, 30), self.times, {}, 90))

    def test_a_started_slot_is_never_due_again(self):
        sessions = {"2026-12-14T12:00": "x"}
        self.assertIsNone(ms.due_slot(ist(2026, 12, 14, 12, 20), self.times, sessions, 90))
        key, _ = ms.due_slot(ist(2026, 12, 14, 20, 5), self.times, sessions, 90)
        self.assertEqual(key, "2026-12-14T20:00")

    def test_utc_clock_is_converted_to_india_time(self):
        # 06:30 UTC is 12:00 IST; 06:29 UTC is not yet.
        self.assertIsNone(ms.due_slot(datetime(2026, 12, 14, 6, 29, tzinfo=timezone.utc), self.times, {}, 90))
        key, _ = ms.due_slot(datetime(2026, 12, 14, 6, 30, tzinfo=timezone.utc), self.times, {}, 90)
        self.assertEqual(key, "2026-12-14T12:00")

    def test_late_evening_slot_still_counts_after_midnight(self):
        key, _ = ms.due_slot(ist(2026, 12, 15, 0, 20), [(23, 30)], {}, 90)
        self.assertEqual(key, "2026-12-14T23:30")

    def test_upcoming_and_text(self):
        now = ist(2026, 12, 14, 12, 5)
        self.assertEqual(ms.upcoming(now, self.times, 3),
                         [ist(2026, 12, 14, 20), ist(2026, 12, 15, 12), ist(2026, 12, 15, 20)])
        self.assertEqual(ms.next_session_text("12:00,20:00", now), "8:00 PM IST")
        self.assertEqual(ms.next_session_text("12:00", now), "Tue 12:00 PM IST")
        self.assertIsNone(ms.next_session_text("continuous", now))
        self.assertIsNone(ms.next_session_text("rubbish", now))


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "marathon_state.json"
        self.output = Path(self.tmp.name) / "github_output"

    def run_check(self, now, manual=False, **env):
        settings = {"GITHUB_OUTPUT": str(self.output), "MARATHON_START_TIMES": "12:00,20:00"}
        settings.update(env)
        self.output.write_text("", encoding="utf-8")
        with mock.patch.dict(os.environ, settings, clear=False):
            code = ms.check(manual, now=now, path=self.path)
        values = dict(line.split("=", 1) for line in self.output.read_text(encoding="utf-8").splitlines())
        return code, values

    def test_claims_the_slot_once_and_keeps_the_rest_of_the_state(self):
        self.path.write_text(json.dumps({"round": 3, "position": 5, "queues": {"A": ["x"]}}), encoding="utf-8")
        code, out = self.run_check(ist(2026, 12, 14, 12, 7), MARATHON_QUIZZES_PER_SESSION="6")
        self.assertEqual((code, out["due"], out["slot"], out["quizzes"], out["mode"]),
                         (0, "true", "2026-12-14T12:00", "6", "session"))
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual((saved["round"], saved["position"], saved["queues"]), (3, 5, {"A": ["x"]}))
        self.assertIn("2026-12-14T12:00", saved["sessions"])
        # the next wake-up 15 minutes later must not start it again
        _code, again = self.run_check(ist(2026, 12, 14, 12, 22))
        self.assertEqual(again["due"], "false")

    def test_nothing_due_changes_nothing(self):
        _code, out = self.run_check(ist(2026, 12, 14, 15, 0))
        self.assertEqual(out["due"], "false")
        self.assertFalse(self.path.exists())

    def test_default_times_when_the_variable_is_empty(self):
        _code, out = self.run_check(ist(2026, 12, 14, 8, 3), MARATHON_START_TIMES="")
        self.assertEqual((out["due"], out["slot"], out["quizzes"]), ("true", "2026-12-14T08:00", "all"))
        _code, later = self.run_check(ist(2026, 12, 14, 20, 3), MARATHON_START_TIMES="")   # once a day only
        self.assertEqual(later["due"], "false")

    def test_manual_run_is_always_due_and_claims_nothing(self):
        _code, out = self.run_check(ist(2026, 12, 14, 15, 0), manual=True)
        self.assertEqual((out["due"], out["slot"]), ("true", ""))
        self.assertFalse(self.path.exists())

    def test_continuous_mode(self):
        _code, out = self.run_check(ist(2026, 12, 14, 15, 0), MARATHON_START_TIMES="continuous")
        self.assertEqual((out["due"], out["mode"]), ("true", "continuous"))

    def test_bad_setting_fails_loudly_and_starts_nothing(self):
        code, out = self.run_check(ist(2026, 12, 14, 12, 0), MARATHON_START_TIMES="noon")
        self.assertEqual((code, out["due"]), (2, "false"))

    def test_old_sessions_are_forgotten(self):
        self.path.write_text(json.dumps({"sessions": {"2026-11-01T12:00": "x", "2026-12-13T20:00": "y"}}),
                             encoding="utf-8")
        self.run_check(ist(2026, 12, 14, 12, 1))
        sessions = json.loads(self.path.read_text(encoding="utf-8"))["sessions"]
        self.assertEqual(sorted(sessions), ["2026-12-13T20:00", "2026-12-14T12:00"])

    def test_marathon_state_keeps_the_claimed_sessions(self):
        self.path.write_text(json.dumps({"sessions": {"2026-12-14T12:00": "x"}}), encoding="utf-8")
        state = mr.load_state(self.path)
        self.assertEqual(state["sessions"], {"2026-12-14T12:00": "x"})
        self.assertTrue(mr.save_state(state, self.path))
        self.assertIn("2026-12-14T12:00", json.loads(self.path.read_text(encoding="utf-8"))["sessions"])


class QuizzesSettingTests(unittest.TestCase):
    def setting(self, value):
        env = {} if value is None else {"MARATHON_QUIZZES_PER_SESSION": value}
        with mock.patch.dict(os.environ, env, clear=False):
            if value is None:
                os.environ.pop("MARATHON_QUIZZES_PER_SESSION", None)
            return ms.quizzes_setting()

    def test_all_is_the_default_and_numbers_are_limited(self):
        self.assertEqual(self.setting(None), "all")
        self.assertEqual(self.setting(" ALL "), "all")
        self.assertEqual(self.setting("0"), "all")
        self.assertEqual(self.setting("6"), "6")
        self.assertEqual(self.setting("500"), "50")
        self.assertEqual(self.setting("lots"), "all")


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "marathon_state.json"
        self.output = Path(self.tmp.name) / "github_output"

    def stamp(self, moment):
        return moment.astimezone(timezone.utc).isoformat(timespec="seconds")

    def call(self, func, *args, **kwargs):
        self.output.write_text("", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.output), "MARATHON_START_TIMES": "08:00"}):
            func(*args, **kwargs)
        return dict(line.split("=", 1) for line in self.output.read_text(encoding="utf-8").splitlines())

    def test_session_resume_needs_a_recent_hand_over(self):
        now = ist(2026, 12, 14, 13, 40)
        recent = {"session_left": 2, "updated": self.stamp(now - timedelta(minutes=3))}
        self.assertEqual(ms.session_resume(recent, now), 2)
        stale = {"session_left": 2, "updated": self.stamp(now - timedelta(hours=3))}
        self.assertEqual(ms.session_resume(stale, now), 0)
        self.assertEqual(ms.session_resume({"session_left": 0, "updated": self.stamp(now)}, now), 0)
        self.assertEqual(ms.session_resume({"session_left": 2}, now), 0)                 # no timestamp
        self.assertEqual(ms.session_resume({"session_left": "x", "updated": "?"}, now), 0)

    def test_follow_up_run_plays_the_rest_without_using_a_slot(self):
        now = ist(2026, 12, 14, 13, 40)
        self.path.write_text(json.dumps({"session_left": 2, "updated": self.stamp(now - timedelta(minutes=2))}),
                             encoding="utf-8")
        for manual in (True, False):                 # the dispatched run, or a wake-up as a safety net
            out = self.call(ms.check, manual, now=now, path=self.path)
            self.assertEqual((out["due"], out["quizzes"], out["slot"]), ("true", "2", ""))
        self.assertNotIn("sessions", json.loads(self.path.read_text(encoding="utf-8")))

    def test_old_leftover_does_not_start_a_session_at_a_random_time(self):
        now = ist(2026, 12, 14, 15, 0)
        self.path.write_text(json.dumps({"session_left": 2, "updated": self.stamp(now - timedelta(hours=5))}),
                             encoding="utf-8")
        out = self.call(ms.check, False, now=now, path=self.path)
        self.assertEqual(out["due"], "false")

    def test_pending_reports_whether_the_session_continues(self):
        now = datetime.now(timezone.utc)
        self.path.write_text(json.dumps({"session_left": 5, "updated": self.stamp(now)}), encoding="utf-8")
        self.assertEqual(self.call(ms.pending, path=self.path)["pending"], "true")
        self.path.write_text(json.dumps({"session_left": 0, "updated": self.stamp(now)}), encoding="utf-8")
        self.assertEqual(self.call(ms.pending, path=self.path)["pending"], "false")


class SessionChainTests(unittest.TestCase):
    """A full round that does not fit in one GitHub job is finished by follow-up runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        quiz_dir = Path(self.tmp.name) / "quizzes"
        quiz_dir.mkdir()
        self.names = ["Biology", "History", "Physics", "Polity", "Static GK"]
        for name in self.names:
            data = [[f"{name} {i}?", ["a", "b", "c", "d"], i % 4, "x"] for i in range(30)]
            (quiz_dir / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
        self.state_path = Path(self.tmp.name) / "marathon_state.json"
        for target, value in ((qb, ("QUIZ_DIR", quiz_dir)), (mr, ("STATE_FILE", self.state_path))):
            patcher = mock.patch.object(target, *value)
            patcher.start()
            self.addCleanup(patcher.stop)
        qb.shutdown_event.clear()
        self.addCleanup(qb.shutdown_event.clear)
        self.output = Path(self.tmp.name) / "github_output"

    def play(self, state, quizzes, minutes=0):
        played = []

        def fake_quiz(questions, token, chat_id, quiz_id="quiz", **_):
            played.append(quiz_id)
            return qb.QuizOutcome(sent=len(questions), failed=0, skipped=0, board=[])

        with mock.patch.object(qb, "run_quiz", fake_quiz), mock.patch.object(qb, "send_text", return_value=True), \
                mock.patch.object(qb, "log_outcome"), mock.patch.object(qb, "process_commands", return_value=True):
            code = mr.run_marathon("t", "c", state, count=100, break_seconds=0, persist=True,
                                   max_quizzes=quizzes, max_minutes=minutes, rng=random.Random(5))
        return code, played

    def next_quota(self, now):
        self.output.write_text("", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.output), "MARATHON_START_TIMES": "08:00"}):
            ms.check(True, now=now, path=self.state_path)           # the follow-up run is a dispatch
        return dict(line.split("=", 1) for line in self.output.read_text(encoding="utf-8").splitlines())

    def test_a_round_split_over_three_runs_plays_every_quiz_exactly_once(self):
        state = mr.fresh_state()
        total = len(self.names)
        code, first = self.play(state, total, minutes=0.001)        # time is up after one quiz
        self.assertEqual((code, first, state["session_left"]), (mr.EXIT_OK, ["Biology"], total - 1))

        out = self.next_quota(datetime.now(timezone.utc))           # what the next workflow run would do
        self.assertEqual(out["quizzes"], str(total - 1))
        state = mr.load_state(self.state_path)
        _code, second = self.play(state, int(out["quizzes"]), minutes=0.001)
        self.assertEqual((second, state["session_left"]), (["History"], total - 2))

        out = self.next_quota(datetime.now(timezone.utc))
        state = mr.load_state(self.state_path)
        _code, third = self.play(state, int(out["quizzes"]))        # enough time: finishes the round
        self.assertEqual(third, ["Physics", "Polity", "Static GK"])
        self.assertEqual(state["session_left"], 0)
        self.assertEqual(state["round"], 2)
        self.assertEqual(state["position"], 0)                       # tomorrow starts at the first subject again
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["session_left"], 0)
        self.assertEqual(sorted(first + second + third), sorted(self.names))

    def test_all_means_one_quiz_of_every_subject(self):
        self.assertEqual(mr.quota("all"), mr.ALL_QUIZZES)
        self.assertEqual(mr.quota("7"), 7)
        for bad in ("x", "-2"):
            with self.subTest(bad=bad), self.assertRaises(argparse.ArgumentTypeError):
                mr.quota(bad)
        captured = {}

        def fake_run(token, chat_id, state, **kwargs):
            captured.update(kwargs)
            return mr.EXIT_OK

        with mock.patch.object(mr, "run_marathon", fake_run), \
                mock.patch.object(mr, "marathon_config", return_value=("t", "c")), \
                mock.patch.object(qb, "sync_bot_commands"), mock.patch.object(qb, "load_scores", return_value={}), \
                mock.patch.object(qb, "anonymise_scores", return_value=False):
            self.assertEqual(mr.main(["--max-quizzes", "all"]), mr.EXIT_OK)
        self.assertEqual(captured["max_quizzes"], len(self.names))

    def test_a_failed_session_does_not_chain_on(self):
        state = mr.fresh_state()
        state["session_left"] = 4

        def failing(questions, token, chat_id, quiz_id="quiz", **_):
            return qb.QuizOutcome(sent=0, failed=len(questions), skipped=0, board=[])

        with mock.patch.object(qb, "run_quiz", failing), mock.patch.object(qb, "send_text", return_value=True), \
                mock.patch.object(qb, "log_outcome"), mock.patch.object(qb.shutdown_event, "wait", return_value=False):
            code = mr.run_marathon("t", "c", state, count=100, break_seconds=0, persist=True, max_quizzes=4)
        self.assertEqual((code, state["session_left"]), (mr.EXIT_FAILED, 0))


class SessionAnnouncementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        quiz_dir = Path(self.tmp.name)
        for name in ("Biology", "History", "Physics", "Polity"):
            questions = [[f"{name} {i}?", ["a", "b", "c", "d"], i % 4, "x"] for i in range(30)]
            (quiz_dir / f"{name}.json").write_text(json.dumps(questions), encoding="utf-8")
        patcher = mock.patch.object(qb, "QUIZ_DIR", quiz_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_session_post_lists_only_this_sessions_quizzes_and_the_next_start(self):
        state, sizes = mr.fresh_state(), dict(mr.available_quizzes())
        mr.refresh_order(state, list(sizes))
        now = datetime(2026, 12, 14, 6, 30, tzinfo=timezone.utc)
        text = mr.announcement(state, sizes, now, 90, 100, session_left=2, next_session="8:00 PM IST")
        self.assertIn("Now:</b> Biology", text)
        self.assertIn("History", text)
        self.assertNotIn("Physics", text)
        self.assertNotIn("Polity", text)
        self.assertIn("Next session: 8:00 PM IST", text)
        self.assertIn("This session ends around", text)
        self.assertNotIn("never stops", text)

    def test_session_that_starts_mid_rotation_lists_the_quizzes_after_the_round_wraps(self):
        state, sizes = mr.fresh_state(), dict(mr.available_quizzes())
        mr.refresh_order(state, list(sizes))
        state["position"] = 2                                   # Physics, Polity, then Biology, History again
        now = datetime(2026, 12, 15, 2, 30, tzinfo=timezone.utc)
        text = mr.announcement(state, sizes, now, 90, 100, session_left=4)
        self.assertIn("Now:</b> Physics", text)
        for name in ("Polity", "Biology", "History"):
            self.assertIn(name, text)
        self.assertEqual(text.count("Biology"), 1)
        # the end time covers all four quizzes, not only the two that are left in this round
        rows = mr.plan_session(state, sizes, now, 90, 100, 4)
        self.assertEqual([q for q, _, _ in rows], ["Physics", "Polity", "Biology", "History"])
        self.assertEqual(len(mr.plan_after(state, sizes, now, 90, 100)), 2)
        self.assertTrue(rows[-1][2] > rows[1][2])

    def test_last_quiz_of_a_session_has_no_next_list(self):
        state, sizes = mr.fresh_state(), dict(mr.available_quizzes())
        mr.refresh_order(state, list(sizes))
        text = mr.announcement(state, sizes, datetime.now(timezone.utc), 0, 100, session_left=1)
        self.assertNotIn("Next:</b>", text)
        self.assertNotIn("History", text)


if __name__ == "__main__":
    unittest.main()
