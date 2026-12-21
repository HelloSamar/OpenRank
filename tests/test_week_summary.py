"""Tests for the 'Week at a glance' block of the weekly leaderboard."""
import os
import sys
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import quiz_bot as qb

IST = timezone(timedelta(hours=5, minutes=30))


def person(name, correct, wrong=0, skipped=0):
    return {"name": name, "correct": correct, "wrong": wrong, "skipped": skipped,
            "points": correct * 2 - wrong * 0.5, "seconds": 60.0, "quizzes": 1}


class WeekSummaryTests(unittest.TestCase):
    def test_counts_and_ratio(self):
        users = {"a": person("Asha", 30, 10, 5), "b": person("Bala", 20, 20)}
        activity = {"quizzes": 4, "chapters": {"English Vocabulary/Idioms/01_A": 40}}
        lines = qb.build_week_summary(users, activity)
        text = "\n".join(lines)
        self.assertIn("Quizzes run: 4", text)
        self.assertIn("Players: 2", text)
        self.assertIn("Questions answered: 80 (\u2705 50 correct, \u274C 30 wrong)", text)   # skipped not counted
        self.assertIn("Correct ratio: 50/80 = 62%", text)

    def test_top_five_chapters_by_question_count(self):
        chapters = {f"English Vocabulary/Idioms/{n:02d}_{c}": n * 10
                    for n, c in enumerate("ABCDEFG", start=1)}
        lines = qb.build_week_summary({"a": person("A", 1)}, {"quizzes": 7, "chapters": chapters})
        rows = [line for line in lines if line[:2] in ("1.", "2.", "3.", "4.", "5.", "6.")]
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0], "1. Idioms \u2013 Chapter 7: G - 70")
        self.assertEqual(rows[4], "5. Idioms \u2013 Chapter 3: C - 30")

    def test_week_without_activity_record_skips_quizzes_and_chapters(self):
        text = "\n".join(qb.build_week_summary({"a": person("A", 3, 1)}, None))
        self.assertNotIn("Quizzes run", text)
        self.assertNotIn("chapters", text)
        self.assertIn("Players: 1", text)

    def test_no_answers_does_not_divide_by_zero(self):
        text = "\n".join(qb.build_week_summary({"a": person("A", 0, 0, 5)}, {"quizzes": 1}))
        self.assertIn("Questions answered: 0", text)
        self.assertIn("no answers yet", text)

    def test_add_week_activity_accumulates_per_week(self):
        scores = {"weeks": {}}
        when = datetime(2026, 12, 15, 10, tzinfo=IST)
        qb.add_week_activity(scores, "Idioms_idm", 20, when)
        qb.add_week_activity(scores, "Idioms_idm", 10, when)
        qb.add_week_activity(scores, "Homonyms_vcb", 15, when)
        act = qb.week_activity(scores, qb.week_start_for(when))
        self.assertEqual(act["quizzes"], 3)
        self.assertEqual(act["chapters"], {"Idioms_idm": 30, "Homonyms_vcb": 15})
        self.assertEqual(qb.week_users(scores, qb.week_start_for(when)), {})   # no users added

    def test_weekly_message_contains_the_summary(self):
        start = datetime(2026, 11, 1, 20, tzinfo=IST)
        users = {"a": person("Asha", 27, 3)}
        text = qb.build_weekly_message(start, users, start, activity={"quizzes": 2, "chapters": {"Idioms_idm": 40}})
        self.assertIn("Week at a glance", text)
        self.assertIn("Quizzes run: 2", text)
        self.assertIn("1. Idioms - 40", text)


class ExtraSummaryTests(unittest.TestCase):
    def test_skipped_and_average_players_per_quiz(self):
        users = {"a": {**person("Asha", 5, 1, 4), "quizzes": 3}, "b": {**person("Bala", 5, 1, 2), "quizzes": 1}}
        text = "\n".join(qb.build_week_summary(users, {"quizzes": 2}))
        self.assertIn("Skipped: 6", text)
        self.assertIn("Average players per quiz: 2.0", text)       # 4 plays / 2 quizzes

    def test_last_week_comparison(self):
        now = {"a": person("Asha", 21, 4)}
        before = {"a": person("Asha", 10, 10), "b": person("Bala", 10, 10)}
        text = "\n".join(qb.build_week_summary(now, {"quizzes": 3}, before, {"quizzes": 5}))
        self.assertIn("Quizzes run: 3 (last week: 5)", text)
        self.assertIn("Players: 1 (last week: 2)", text)
        self.assertIn("Questions answered: 25 (\u2705 21 correct, \u274C 4 wrong) (last week: 40)", text)
        self.assertIn("Correct ratio: 21/25 = 84% (last week: 50%)", text)

    def test_no_comparison_when_last_week_is_empty(self):
        text = "\n".join(qb.build_week_summary({"a": person("A", 3, 1)}, {"quizzes": 1}, {}, None))
        self.assertNotIn("last week", text)

    def test_hardest_and_easiest_chapter(self):
        activity = {"quizzes": 3, "answers": {
            "English Vocabulary/Idioms/01_A": {"correct": 9, "wrong": 1},       # 90%
            "English Vocabulary/Homonyms/01_A": {"correct": 4, "wrong": 8},     # 33%
            "Idioms_idm": {"correct": 1, "wrong": 2}}}                          # too few answers
        text = "\n".join(qb.build_week_summary({"a": person("A", 14, 11)}, activity))
        self.assertIn("Hardest chapter: Homonyms \u2013 Chapter 1: A (33% correct)", text)
        self.assertIn("Easiest chapter: Idioms \u2013 Chapter 1: A (90% correct)", text)

    def test_no_hardest_easiest_with_fewer_than_two_chapters(self):
        activity = {"quizzes": 1, "answers": {"Idioms_idm": {"correct": 9, "wrong": 1}}}
        self.assertNotIn("Hardest", "\n".join(qb.build_week_summary({"a": person("A", 9, 1)}, activity)))

    def test_add_week_activity_records_right_and_wrong_per_chapter(self):
        scores = {"weeks": {}}
        when = datetime(2026, 12, 15, 10, tzinfo=IST)
        results = {"q1": qb.QuestionResult("q1", 3, 1, 0), "q2": qb.QuestionResult("q2", 2, 2, 1)}
        qb.add_week_activity(scores, "Idioms_idm", 2, when, results)
        qb.add_week_activity(scores, "Idioms_idm", 2, when, results)
        act = qb.week_activity(scores, qb.week_start_for(when))
        self.assertEqual(act["answers"]["Idioms_idm"], {"correct": 10, "wrong": 6})


def card(uid, name, correct=3, wrong=1):
    return qb.Scorecard(uid, name, correct, wrong, 0, correct * 2 - wrong * 0.5, 30.0)


class PlayerRegistryTests(unittest.TestCase):
    def setUp(self):
        self.when = datetime(2026, 12, 15, 10, tzinfo=IST)
        self.start = qb.week_start_for(self.when)

    def test_existing_players_are_backfilled_and_not_new(self):
        old_week = qb.week_key(self.start - timedelta(days=7))
        scores = {"weeks": {old_week: {"users": {qb.user_key(1): person("Asha", 5)}}}, "months": {}}
        qb.add_to_scores(scores, [card(1, "Asha"), card(2, "Bala")], self.when)
        self.assertEqual(qb.count_new_players(scores, self.start), 1)      # only Bala
        self.assertEqual(scores["players"][qb.user_key(1)]["first"], old_week)

    def test_first_week_counts_everyone_as_new_only_once(self):
        scores = {"weeks": {}, "months": {}}
        qb.add_to_scores(scores, [card(1, "Asha")], self.when)
        qb.add_to_scores(scores, [card(1, "Asha")], self.when + timedelta(hours=3))
        self.assertEqual(qb.count_new_players(scores, self.start), 1)
        self.assertEqual(qb.week_users(scores, self.start)[qb.user_key(1)]["quizzes"], 2)

    def test_someone_only_in_an_old_month_is_never_new(self):
        scores = {"weeks": {}, "months": {"2026-03-31T14:30Z": {"users": {qb.user_key(7): person("Old", 5)}}}}
        self.assertFalse(qb.is_new_player(scores, 7))
        qb.add_to_scores(scores, [card(7, "Old")], self.when)
        self.assertEqual(qb.count_new_players(scores, self.start), 0)

    def test_is_new_player(self):
        scores = {"weeks": {}, "months": {}}
        self.assertTrue(qb.is_new_player(scores, 5))
        qb.add_to_scores(scores, [card(5, "Eve")], self.when)
        self.assertFalse(qb.is_new_player(scores, 5))
        self.assertTrue(qb.is_new_player(scores, 6))

    def test_summary_shows_new_and_returning(self):
        users = {"a": person("A", 3), "b": person("B", 3), "c": person("C", 3)}
        text = "\n".join(qb.build_week_summary(users, None, new_players=1))
        self.assertIn("New players: 1, returning: 2", text)
        self.assertNotIn("New players", "\n".join(qb.build_week_summary(users, None)))


class WelcomeAndInviteTests(unittest.TestCase):
    def results(self, new_ids):
        polls = [qb.SentPoll("p", "q", 0, "a", 0.0, "id")] * 4
        board = [card(1, "Asha"), card(2, "Bala")]
        return qb.build_results_message("T", polls, board, True, "", True, None,
                                        lambda c: c.user_id in new_ids)

    def test_new_players_are_welcomed_by_name(self):
        text = self.results({2})
        self.assertIn("Welcome to OpenRank, Bala!", text)
        self.assertNotIn("Asha!", text)
        self.assertIn("+2", text)

    def test_no_welcome_when_nobody_is_new(self):
        self.assertNotIn("Welcome", self.results(set()))

    def test_many_newcomers_are_shortened(self):
        line = qb.welcome_line([f"P{n}" for n in range(8)])
        self.assertIn("P4 and 3 more", line)
        self.assertNotIn("P5", line)

    def test_owner_is_told_once_a_week_after_the_post_when_the_link_is_missing(self):
        now = datetime(2026, 10, 25, 13, 45, tzinfo=timezone.utc)
        start = qb.week_start_for(now)
        scores = {"weekly_posted": [], "months": {}, "weeks": {qb.week_key(start): {
            "users": {"u1": person("Ravi", 3)}}}}
        ok = qb.TelegramResult(ok=True, data={}, status=200)
        for link, expected in (("", 1), ("https://t.me/OpenRank", 0)):
            scores["weekly_posted"] = []
            with mock.patch.dict(os.environ, {"GROUP_LINK": link}), \
                    mock.patch.object(qb, "send_message", return_value=ok), \
                    mock.patch.object(qb, "save_data", return_value=True), \
                    mock.patch.object(qb, "owner_alert") as alert:
                self.assertTrue(qb.post_weekly_if_due("tok", "-100", scores, now))
            self.assertEqual(alert.call_count, expected, link)

    def test_invite_link_problem(self):
        with mock.patch.dict(os.environ, {"GROUP_LINK": ""}):
            self.assertIn("not set", qb.invite_link_problem())
        with mock.patch.dict(os.environ, {"GROUP_LINK": "example.com/x"}):
            self.assertIn("not a Telegram link", qb.invite_link_problem())
        with mock.patch.dict(os.environ, {"GROUP_LINK": "https://t.me/OpenRank"}):
            self.assertEqual(qb.invite_link_problem(), "")


class WeeklyRowFormatTests(unittest.TestCase):
    def test_weekly_rows_use_a_colon_and_show_no_time(self):
        start = datetime(2026, 12, 13, 14, 30, tzinfo=timezone.utc)
        users = {"a": {"name": ".....", "correct": 16, "wrong": 2, "skipped": 3, "points": 31, "seconds": 175.0, "quizzes": 1},
                 "b": {"name": "Samar", "correct": 5, "wrong": 2, "skipped": 125, "points": 9, "seconds": 1903.0, "quizzes": 1}}
        text = qb.build_weekly_message(start, users, start + timedelta(days=7))
        self.assertIn("\U0001F947 ..... : 31/42, \u2705 16, \u274C 2, \u23ED 3\n", text)
        self.assertIn("\U0001F948 Samar : 9/264, \u2705 5, \u274C 2, \u23ED 125\n", text)
        self.assertNotIn("\u23F1", text)

    def test_monthly_rows_are_unchanged(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        users = {"a": {"name": "samar", "correct": 4, "wrong": 2, "skipped": 4, "points": 7, "seconds": 69.0, "quizzes": 1}}
        text = qb._board_message("M", start, start + timedelta(days=30), users, start, 20, "x")
        self.assertIn("samar - 7/20, \u2705 4, \u274C 2, \u23ED 4, \u23F1 1 min 9 sec", text)


if __name__ == "__main__":
    unittest.main()
