"""Tests for the monthly leaderboard and the "added to weekly and monthly" note."""

import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import quiz_bot as qb
import test_safety as ts

IST = qb.LOCAL_TZ


def ist(*args):
    return datetime(*args, tzinfo=IST)


def card(user_id, name, correct, wrong, skipped, seconds=60.0):
    score = correct * qb.MARKS_CORRECT - wrong * qb.MARKS_WRONG
    return qb.Scorecard(user_id, name, correct, wrong, skipped, score, seconds)


class MonthPeriodTests(unittest.TestCase):
    def period(self, moment):
        start, end = qb.month_period_for(moment)
        return start.astimezone(IST), end.astimezone(IST)

    def test_a_month_runs_from_the_last_day_to_the_last_day_at_8pm(self):
        self.assertEqual(self.period(ist(2026, 11, 2, 12)),
                         (ist(2026, 10, 31, 20), ist(2026, 11, 30, 20)))

    def test_the_last_day_before_8pm_still_belongs_to_the_old_month(self):
        self.assertEqual(self.period(ist(2026, 10, 31, 19, 59)),
                         (ist(2026, 9, 30, 20), ist(2026, 10, 31, 20)))

    def test_at_8pm_on_the_last_day_the_new_month_starts(self):
        self.assertEqual(self.period(ist(2026, 10, 31, 20, 0)),
                         (ist(2026, 10, 31, 20), ist(2026, 11, 30, 20)))

    def test_december_january_and_leap_february(self):
        self.assertEqual(self.period(ist(2026, 12, 31, 21)),
                         (ist(2026, 12, 31, 20), ist(2027, 1, 31, 20)))
        self.assertEqual(self.period(ist(2027, 1, 15)),
                         (ist(2026, 12, 31, 20), ist(2027, 1, 31, 20)))
        self.assertEqual(self.period(ist(2028, 2, 10)),
                         (ist(2028, 1, 31, 20), ist(2028, 2, 29, 20)))
        self.assertEqual(self.period(ist(2027, 3, 1)),
                         (ist(2027, 2, 28, 20), ist(2027, 3, 31, 20)))


class MonthlyTotalsTests(unittest.TestCase):
    def empty(self):
        return {"weeks": {}, "weekly_posted": [], "months": {}, "monthly_posted": []}

    def test_a_quiz_is_added_to_the_week_and_the_month(self):
        scores = self.empty()
        qb.add_to_scores(scores, [card(1, "samar", 4, 2, 4)], ist(2026, 11, 2, 12))
        qb.add_to_scores(scores, [card(1, "samar", 5, 0, 5)], ist(2026, 11, 3, 12))
        month = qb.month_users(scores, qb.month_start_for(ist(2026, 11, 3)))
        row = month[qb.user_key(1)]
        self.assertEqual((row["points"], row["correct"], row["wrong"], row["quizzes"]),
                         (17.0, 9, 2, 2))
        week = qb.week_users(scores, qb.week_start_for(ist(2026, 11, 3)))
        self.assertEqual(week[qb.user_key(1)]["points"], 17.0)

    def test_a_quiz_on_the_last_day_before_8pm_counts_for_the_ending_month(self):
        scores = self.empty()
        qb.add_to_scores(scores, [card(1, "A", 2, 0, 0)], ist(2026, 10, 31, 12))
        qb.add_to_scores(scores, [card(1, "A", 3, 0, 0)], ist(2026, 11, 1, 12))
        october = qb.month_users(scores, qb.month_start_for(ist(2026, 10, 31, 12)))
        november = qb.month_users(scores, qb.month_start_for(ist(2026, 11, 1, 12)))
        self.assertEqual(october[qb.user_key(1)]["correct"], 2)
        self.assertEqual(november[qb.user_key(1)]["correct"], 3)

    def test_only_the_last_twelve_months_are_kept(self):
        scores = self.empty()
        for month in range(1, 13):
            qb.add_to_scores(scores, [card(1, "A", 1, 0, 0)], ist(2026, month, 10, 12))
        qb.add_to_scores(scores, [card(1, "A", 1, 0, 0)], ist(2027, 1, 10, 12))
        qb.add_to_scores(scores, [card(1, "A", 1, 0, 0)], ist(2027, 2, 10, 12))
        self.assertEqual(len(scores["months"]), qb.MONTHS_TO_KEEP)

    def test_old_scores_files_without_months_still_load(self):
        scores = {"weeks": {}, "weekly_posted": []}
        qb.add_to_scores(scores, [card(1, "A", 1, 0, 0)], ist(2026, 11, 2, 12))
        self.assertEqual(len(scores["months"]), 1)

    def test_the_message_uses_the_same_compact_format(self):
        start = qb.month_start_for(ist(2026, 11, 2))
        users = {"u1": {"name": "samar", "points": 7, "correct": 4, "wrong": 2,
                        "skipped": 4, "seconds": 69}}
        message = qb.build_monthly_message(start, users, ist(2026, 11, 30, 19, 7))
        self.assertIn("Monthly Leaderboard", message)
        self.assertIn("samar - 7/20, \u2705 4, \u274C 2, \u23ED 4, \u23F1 1 min 9 sec", message)
        self.assertIn("Scores reset on Mon 30 Nov, 8:00 PM IST.", message)


class PostMonthlyTests(unittest.TestCase):
    def scores_for(self, moment):
        scores = {"weeks": {}, "weekly_posted": [], "months": {}, "monthly_posted": []}
        qb.add_to_scores(scores, [card(1, "Asha", 9, 1, 0)], moment)
        return scores

    def post(self, scores, now):
        sent = []

        def fake_send(*args, **kwargs):
            sent.append(args[2])
            return qb.TelegramResult(ok=True, data={"result": {"message_id": 5}}, status=200)

        with mock.patch.object(qb, "send_message", fake_send), \
                mock.patch.object(qb, "save_data", lambda *a, **k: True):
            ok = qb.post_monthly_if_due("t", "c", scores, now.astimezone(timezone.utc))
        return ok, sent

    def test_it_posts_once_on_the_last_day_at_7pm(self):
        scores = self.scores_for(ist(2026, 11, 10, 12))
        ok, sent = self.post(scores, ist(2026, 11, 30, 19, 7))
        self.assertTrue(ok)
        self.assertEqual(len(sent), 1)
        self.assertIn("Monthly Leaderboard", sent[0])
        again_ok, again = self.post(scores, ist(2026, 11, 30, 19, 22))
        self.assertTrue(again_ok)
        self.assertEqual(again, [])
        self.assertEqual(scores["monthly_posted"],
                         [qb.month_key(qb.month_start_for(ist(2026, 11, 10)))])

    def test_a_late_run_still_posts_within_twelve_hours(self):
        scores = self.scores_for(ist(2026, 11, 10, 12))
        _, sent = self.post(scores, ist(2026, 11, 30, 23, 0))
        self.assertEqual(len(sent), 1)
        self.assertIn("A new month has started.", sent[0])

    def test_nothing_is_posted_in_the_middle_of_the_month(self):
        scores = self.scores_for(ist(2026, 11, 10, 12))
        ok, sent = self.post(scores, ist(2026, 11, 15, 19, 7))
        self.assertTrue(ok)
        self.assertEqual(sent, [])

    def test_nothing_is_posted_when_nobody_scored(self):
        scores = {"weeks": {}, "weekly_posted": [], "months": {}, "monthly_posted": []}
        ok, sent = self.post(scores, ist(2026, 11, 30, 19, 7))
        self.assertTrue(ok)
        self.assertEqual(sent, [])

    def test_a_failed_post_is_retried_and_not_recorded(self):
        scores = self.scores_for(ist(2026, 11, 10, 12))
        failed = qb.TelegramResult(ok=False, data={}, status=500)
        with mock.patch.object(qb, "send_message", return_value=failed), \
                mock.patch.object(qb, "owner_alert", return_value=False):
            ok = qb.post_monthly_if_due("t", "c", scores,
                                        ist(2026, 11, 30, 19, 7).astimezone(timezone.utc))
        self.assertFalse(ok)
        self.assertEqual(scores["monthly_posted"], [])

    def test_the_switch_turns_it_off(self):
        scores = self.scores_for(ist(2026, 11, 10, 12))
        with mock.patch.object(qb, "POST_MONTHLY", False):
            ok, sent = self.post(scores, ist(2026, 11, 30, 19, 7))
        self.assertTrue(ok)
        self.assertEqual(sent, [])


class LeaderboardNoteTests(ts.SafetyCase):
    def run_main(self, args):
        env = {"BOT_TOKEN": "tok", "CHAT_ID": "-100"}
        with mock.patch.dict(os.environ, env), mock.patch.object(qb.signal, "signal"):
            return qb.main(args)

    def group_texts(self):
        return [m["text"] for m in self.fake.sent if str(m["chat_id"]) == "-100"]

    def test_a_scheduled_result_says_scores_are_added_to_both_leaderboards(self):
        self.schedule(("ows900", ts.NOW - timedelta(hours=1)))
        self.run_it()
        results = [t for t in self.group_texts() if "Final Result" in t]
        self.assertEqual(len(results), 1)
        self.assertIn(qb.LEADERBOARD_NOTE, results[0])
        self.assertIn("weekly and monthly", results[0])

    def test_a_scheduled_run_updates_the_monthly_totals_in_scores_json(self):
        self.schedule(("ows900", ts.NOW - timedelta(hours=1)))
        self.run_it()
        data = json.loads((self.tmp / "scores.json").read_text())
        self.assertEqual(len(data["months"]), 1)
        users = next(iter(data["months"].values()))["users"]
        self.assertEqual(list(users), [qb.user_key(7)])

    def test_a_manual_run_does_not_make_that_promise(self):
        self.assertEqual(self.run_main(["--quiz", "ows900"]), 0)
        results = [t for t in self.group_texts() if "Final Result" in t]
        self.assertEqual(len(results), 1)
        self.assertNotIn("leaderboard", results[0])
        self.assertFalse((self.tmp / "scores.json").exists()
                         and json.loads((self.tmp / "scores.json").read_text()).get("months"))

    def test_the_note_is_not_added_when_scores_could_not_be_collected(self):
        text = qb.build_results_message("Quiz", [], [], False, "Scores could not be collected.", True)
        self.assertNotIn("leaderboard", text)


if __name__ == "__main__":
    unittest.main()
