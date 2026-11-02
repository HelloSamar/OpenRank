"""Tests for streaks, awards, the invite line and quiz reminders."""

import os
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import quiz_bot as qb
import test_safety as ts

IST = qb.LOCAL_TZ


def person(name, correct, wrong=0, seconds=100.0, skipped=0):
    return {"name": name, "points": float(correct), "correct": correct, "wrong": wrong,
            "skipped": skipped, "seconds": seconds, "quizzes": 1}


class StreakTests(unittest.TestCase):
    def play(self, scores, day, uid=7):
        when = datetime(2026, 11, day, 12, 0, tzinfo=IST)
        qb.update_streaks(scores, [qb.Scorecard(uid, "A", 1, 1, 0, 1.0, 5.0)], when)

    def test_consecutive_days_build_a_streak_and_a_gap_resets_it(self):
        scores = {"streaks": {}}
        for day in (2, 3, 4):
            self.play(scores, day)
        record = scores["streaks"][qb.user_key(7)]
        self.assertEqual((record["count"], record["best"]), (3, 3))
        self.play(scores, 6)                                   # skipped the 5th
        record = scores["streaks"][qb.user_key(7)]
        self.assertEqual((record["count"], record["best"]), (1, 3))

    def test_two_quizzes_on_one_day_count_once(self):
        scores = {"streaks": {}}
        self.play(scores, 2)
        self.play(scores, 2)
        self.assertEqual(scores["streaks"][qb.user_key(7)]["count"], 1)

    def test_a_streak_stays_alive_until_the_end_of_the_next_day(self):
        record = {"last": "2026-11-02", "count": 4, "best": 4}
        self.assertEqual(qb.current_streak(record, date(2026, 11, 3)), 4)
        self.assertEqual(qb.current_streak(record, date(2026, 11, 4)), 0)
        self.assertEqual(qb.projected_streak(record, date(2026, 11, 3)), 5)

    def test_old_players_are_forgotten(self):
        scores = {"streaks": {"old": {"last": "2026-01-01", "count": 3, "best": 3}}}
        self.play(scores, 2)
        self.assertNotIn("old", scores["streaks"])

    def test_the_board_shows_the_fire_only_from_two_days(self):
        start = datetime(2026, 11, 1, 20, tzinfo=IST)
        now = datetime(2026, 11, 3, 12, tzinfo=IST)
        users = {"a": person("Asha", 9), "b": person("Bala", 8)}
        streaks = {"a": {"last": "2026-11-03", "count": 5, "best": 5},
                   "b": {"last": "2026-11-03", "count": 1, "best": 1}}
        text = qb.build_weekly_message(start, users, now, streaks)
        self.assertIn("Asha \U0001F5255 - ", text)
        self.assertIn("Bala - ", text)

    def test_final_result_shows_the_streak(self):
        cards = [qb.Scorecard(1, "Asha", 3, 3, 0, 0, 5.0)]
        polls = [qb.SentPoll("p", "q", 0, "a", 0.0, "id")] * 3
        text = qb.build_results_message("T", polls, cards, True, "", True, lambda card: 4)
        self.assertIn("Asha \U0001F5254 - ", text)


class AwardTests(unittest.TestCase):
    def test_best_accuracy_and_fastest(self):
        users = {"a": person("Asha", 27, 3, 150.0),      # 90%, 5.0 s per answer
                 "b": person("Bala", 24, 6, 90.0),       # 80%, 3.0 s per answer
                 "c": person("Chitra", 5, 0, 5.0)}       # too few answers
        lines = qb.build_awards(users)
        self.assertEqual(lines[0], "\U0001F3C5 Awards")
        self.assertIn("Best accuracy: Asha (90%)", lines[1])
        self.assertIn("Fastest: Bala (3.0s per answer)", lines[2])

    def test_fastest_ignores_people_who_guess(self):
        users = {"a": person("Asha", 24, 6, 150.0),
                 "b": person("Guess", 5, 25, 20.0)}      # 17% right
        self.assertNotIn("Guess", " ".join(qb.build_awards(users)))

    def test_most_improved_compares_with_the_previous_week(self):
        previous = {"a": person("Asha", 15, 15), "b": person("Bala", 24, 6)}
        users = {"a": person("Asha", 24, 6), "b": person("Bala", 24, 6)}
        lines = qb.build_awards(users, previous)
        self.assertIn("Most improved: Asha (50% \u2192 80%)", lines[-1])

    def test_no_awards_for_a_single_person_or_too_few_answers(self):
        self.assertEqual(qb.build_awards({"a": person("A", 30)}), [])
        self.assertEqual(qb.build_awards({"a": person("A", 3), "b": person("B", 2)}), [])

    def test_awards_are_in_the_weekly_message(self):
        start = datetime(2026, 11, 1, 20, tzinfo=IST)
        users = {"a": person("Asha", 27, 3), "b": person("Bala", 24, 6)}
        text = qb.build_weekly_message(start, users, datetime(2026, 11, 3, tzinfo=IST))
        self.assertIn("Awards", text)


class InviteLineTests(unittest.TestCase):
    def test_only_a_telegram_link_is_used(self):
        with mock.patch.dict(os.environ, {"GROUP_LINK": "https://t.me/+AbCd123"}):
            self.assertEqual(qb.invite_line(), "\U0001F465 Invite a friend: https://t.me/+AbCd123")
        for bad in ("", "t.me/x", "https://evil.example/x", "javascript:alert(1)"):
            with mock.patch.dict(os.environ, {"GROUP_LINK": bad}):
                self.assertEqual(qb.invite_line(), "")

    def test_it_is_added_to_the_final_result_and_the_boards(self):
        cards = [qb.Scorecard(1, "Asha", 3, 3, 0, 0, 5.0)]
        polls = [qb.SentPoll("p", "q", 0, "a", 0.0, "id")] * 3
        start = datetime(2026, 11, 1, 20, tzinfo=IST)
        with mock.patch.dict(os.environ, {"GROUP_LINK": "https://t.me/mygroup"}):
            self.assertIn("https://t.me/mygroup", qb.build_results_message("T", polls, cards, True, ""))
            self.assertIn("https://t.me/mygroup",
                          qb.build_weekly_message(start, {"a": person("A", 3)}, start))


def entry(quiz_id, when, pick=20):
    return qb.ScheduleEntry(when=when, quiz_id=quiz_id, key=f"{quiz_id}@{when:%Y%m%d%H%M}", pick=pick)


class ReminderTests(ts.SafetyCase):
    def texts(self):
        return [t for t in self.fake.texts("-100") if "Quiz Reminder" in t]

    def test_a_reminder_is_posted_once_for_a_quiz_that_starts_soon(self):
        self.schedule(("ows900", ts.NOW + timedelta(minutes=20)))
        self.run_it()
        self.run_it()
        reminders = self.texts()
        self.assertEqual(len(reminders), 1)
        self.assertIn("Get ready", reminders[0])

    def test_no_reminder_when_the_quiz_is_far_away(self):
        self.schedule(("ows900", ts.NOW + timedelta(hours=3)))
        self.run_it()
        self.assertEqual(self.texts(), [])

    def test_reminders_can_be_switched_off(self):
        self.schedule(("ows900", ts.NOW + timedelta(minutes=20)))
        with mock.patch.object(qb, "REMINDER_MINUTES_BEFORE", 0):
            self.run_it()
        self.assertEqual(self.texts(), [])

    def test_quizzes_starting_together_share_one_reminder(self):
        a = entry("A_ows", ts.NOW + timedelta(minutes=20))
        b = entry("B_idm", ts.NOW + timedelta(minutes=21))
        text = qb.build_reminder_message([b, a])
        self.assertLess(text.index("A"), text.index("B"))
        self.assertEqual(text.count("\u23F0"), 2)


class LastQuizOfTheDayTests(ts.SafetyCase):
    def test_the_after_quiz_posts_wait_for_the_last_quiz_of_the_day(self):
        self.schedule(("ows900", ts.NOW - timedelta(minutes=5)),
                      ("ows900", ts.NOW + timedelta(hours=1)))       # later today
        self.run_it()
        joined = " ".join(self.fake.texts("-100"))
        self.assertNotIn("All Quizzes", joined)
        self.assertNotIn("Tomorrow's Quiz Schedule", joined)


if __name__ == "__main__":
    unittest.main()
