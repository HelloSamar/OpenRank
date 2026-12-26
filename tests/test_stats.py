"""Tests for /mystats, subjects, the daily totals and the group size."""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import quiz_bot as qb
import responder as rs
import test_admin_quiz as ta

IST = qb.LOCAL_TZ


def at(day, hour, minute=0):
    """A moment in India time as a UTC datetime (the bot's clock is UTC)."""
    return datetime(2026, 12, day, hour, minute, tzinfo=IST).astimezone(timezone.utc)


def card(uid, name, correct, wrong, skipped=0):
    return qb.Scorecard(uid, name, correct, wrong, skipped, correct * 2 - wrong * 0.5, 60.0)


class GroupSizeTests(unittest.TestCase):
    setUp = ta.ListenerTests.setUp
    listener = ta.ListenerTests.listener

    def test_the_group_is_counted_once_a_day(self):
        self.moment = at(22, 12, 0)
        listener = self.listener(now=lambda: self.moment)
        counts = []

        def api(method, payload):
            if method == "getChatMemberCount":
                counts.append(1)
                return ta.result(data={"result": 87})
            return self.api(method, payload)
        listener.api = api
        scores = {}
        self.assertTrue(listener.housekeeping(scores, self.moment))
        self.assertEqual(scores["members"], {"2026-12-22": 87})
        listener.housekeeping(scores, self.moment)
        self.assertEqual(len(counts), 1)                                               # not again the same day


class SavedScoresTests(unittest.TestCase):
    def test_sections_the_loader_does_not_know_survive_a_load_and_save(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(qb, "SCORES_FILE", Path(tmp) / "scores.json"):
            Path(tmp, "scores.json").write_text(json.dumps({
                "weeks": {}, "players": {"u1": {"first": "w"}}, "days": {"2026-12-21": {"users": {}}},
                "members": {"2026-12-21": 80}, "daily_done": ["2026-12-22@08:00"], "schedule_post": {"hash": "h"}}))
            scores = qb.load_scores()
            qb.save_data(qb.SCORES_FILE, scores, "x")
            again = qb.load_scores()
        for key in ("players", "days", "members", "daily_done", "schedule_post"):
            self.assertIn(key, again, key)
        self.assertEqual(again["daily_done"], ["2026-12-22@08:00"])
        self.assertEqual(again["months"], {})                      # the known sections are still filled in


class StatsTests(unittest.TestCase):
    def test_topics_are_the_subject_of_a_quiz_id(self):
        self.assertEqual(qb.topic_of("General Studies/Biology/05_Tissues"), "Biology")
        self.assertEqual(qb.topic_of("General Studies/Biology/00_All chapters combined"), "Biology")
        self.assertEqual(qb.topic_of("Computer Awareness/05_Hardware"), "Computer Awareness")
        self.assertEqual(qb.topic_of("Idioms_idm"), qb.quiz_display_name("Idioms_idm"))

    def scores_after(self, plays):
        scores = {"weeks": {}, "months": {}}
        for when, quiz_id, board in plays:
            qb.add_to_scores(scores, board, when)
            qb.add_player_topics(scores, board, quiz_id)
            qb.update_streaks(scores, board, when)
        return scores

    def test_the_day_board_keeps_ten_days(self):
        scores = {"weeks": {}, "months": {}}
        for day in range(1, 16):
            qb.add_to_scores(scores, [card(1, "Asha", 5, 1)], at(day, 20))
        self.assertEqual(len(scores["days"]), qb.DAYS_TO_KEEP)
        self.assertIn("2026-12-15", scores["days"])
        self.assertNotIn("2026-12-01", scores["days"])

    def test_mystats_for_somebody_who_never_played(self):
        text = qb.my_stats_text(99, {"weeks": {}, "months": {}}, at(22, 9))
        self.assertIn("No stats yet", text)

    def test_mystats_shows_accuracy_streak_strongest_and_weakest(self):
        plays = []
        for day in (20, 21, 22):
            plays.append((at(day, 8), "General Studies/Biology/00_All chapters combined", [card(1, "Asha", 9, 1)]))
            plays.append((at(day, 20), "General Studies/Polity/00_All chapters combined", [card(1, "Asha", 3, 7)]))
            plays.append((at(day, 20, 30), "General Studies/Economics/00_All chapters combined", [card(1, "Asha", 5, 5)]))
        scores = self.scores_after(plays)
        text = qb.my_stats_text(1, scores, at(22, 21))
        self.assertIn("Accuracy: 57% (51 correct, 39 wrong)", text)
        self.assertIn("Quizzes played: 9", text)
        self.assertIn("Streak: 3 days (best: 3)", text)
        self.assertIn("Strongest: Biology 90% (30 answered)", text)
        self.assertIn("1. Polity \u2013 30% (30 answered)", text)
        self.assertIn("2. Economics \u2013 50% (30 answered)", text)
        self.assertNotIn("3.", text)                                                  # Biology (90%) is not a weakness

    def test_mystats_with_no_weak_subject_says_so(self):
        plays = [(at(22, 8), "A/Biology/00_x", [card(1, "Asha", 9, 1)]),
                 (at(22, 20), "A/Polity/00_x", [card(1, "Asha", 8, 2)])]
        text = qb.my_stats_text(1, self.scores_after(plays), at(22, 21))
        self.assertIn("No weak spots yet", text)
        self.assertNotIn("Revise these first", text)

    def test_mystats_does_not_rank_subjects_with_too_few_answers(self):
        scores = self.scores_after([(at(22, 8), "General Studies/Biology/00_x", [card(1, "Asha", 2, 1)])])
        text = qb.my_stats_text(1, scores, at(22, 9))
        self.assertIn("Play a few quizzes in different subjects", text)
        self.assertNotIn("Strongest", text)

    def test_mystats_is_private_to_each_person(self):
        scores = self.scores_after([(at(22, 8), "A/B/00_x", [card(1, "Asha", 5, 0), card(2, "Bala", 0, 5)])])
        self.assertIn("100%", qb.my_stats_text(1, scores, at(22, 9)))
        self.assertIn("0%", qb.my_stats_text(2, scores, at(22, 9)))
        self.assertIn("No stats yet", qb.my_stats_text(3, scores, at(22, 9)))

    def test_member_figures_compare_with_a_week_earlier(self):
        scores = {}
        self.assertIsNone(qb.member_figures(scores, at(22, 9)))
        qb.record_member_count(scores, 80, at(14, 9))
        qb.record_member_count(scores, 87, at(21, 9))
        self.assertEqual(qb.member_figures(scores, at(22, 9)), (87, 80))
        only_now = {}
        qb.record_member_count(only_now, 50, at(21, 9))
        self.assertEqual(qb.member_figures(only_now, at(22, 9)), (50, None))

    def test_the_weekly_summary_shows_group_size_and_share_who_played(self):
        users = {"a": {"name": "A", "correct": 5, "wrong": 1, "skipped": 0, "points": 9, "seconds": 5.0, "quizzes": 1},
                 "b": {"name": "B", "correct": 3, "wrong": 3, "skipped": 0, "points": 4, "seconds": 5.0, "quizzes": 1}}
        text = "\n".join(qb.build_week_summary(users, None, members=(80, 70)))
        self.assertIn("Group members: 80 (last week: 70)", text)
        self.assertIn("Played this week: 2 of 80 (2%)", text)
        self.assertNotIn("Group members", "\n".join(qb.build_week_summary(users, None)))


class MessageTests(unittest.TestCase):
    def test_mystats_command_is_answered_in_private_and_redirected_in_a_group(self):
        api = mock.MagicMock(return_value=SimpleNamespace(ok=True, data={"result": {"username": "OpenRankBot"}},
                                                          description=""))
        bot = rs.Responder(api, lambda: "", my_stats_text=lambda uid: f"stats for {uid}")
        bot.handle({"message": {"chat": {"id": 5, "type": "private"}, "from": {"id": 5, "first_name": "A"},
                                "text": "/mystats"}})
        self.assertEqual(api.call_args.args[1]["text"], "stats for 5")
        api.reset_mock()
        bot.handle({"message": {"chat": {"id": -100, "type": "supergroup"}, "from": {"id": 5, "first_name": "A"},
                                "text": "/mystats@OpenRankBot"}})
        texts = [c.args[1].get("text", "") for c in api.call_args_list if c.args[0] == "sendMessage"]
        self.assertTrue(texts and "private chat" in texts[0])                           # never shown in the group
        self.assertTrue(all("stats for" not in t for t in texts))

    def test_a_failing_stats_lookup_gives_a_polite_answer(self):
        api = mock.MagicMock(return_value=SimpleNamespace(ok=True, data={}, description=""))

        def boom(uid):
            raise RuntimeError("broken")
        bot = rs.Responder(api, lambda: "", my_stats_text=boom)
        bot.handle({"message": {"chat": {"id": 5, "type": "private"}, "from": {"id": 5, "first_name": "A"},
                                "text": "/mystats"}})
        self.assertEqual(api.call_args.args[1]["text"], rs.UNAVAILABLE_TEXT)


if __name__ == "__main__":
    unittest.main()
