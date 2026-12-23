"""Tests for the daily timetable: automatic quizzes, the practice set, yesterday's top 3, /mystats,
the group size and the pinned schedule."""
import os
import random
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import admin_quiz as aq
import daily_schedule as ds
import quiz_bot as qb
import responder as rs
import test_admin_quiz as ta

IST = ds.IST


def at(day, hour, minute=0):
    """A moment in India time as a UTC datetime (the bot's clock is UTC)."""
    return datetime(2026, 12, day, hour, minute, tzinfo=IST).astimezone(timezone.utc)


def card(uid, name, correct, wrong, skipped=0):
    return qb.Scorecard(uid, name, correct, wrong, skipped, correct * 2 - wrong * 0.5, 60.0)


# --------------------------------------------------------------------------------------------- #
# The timetable itself
# --------------------------------------------------------------------------------------------- #
class TimetableTests(unittest.TestCase):
    def setUp(self):
        self.config = ds.load_config({})

    def test_the_defaults_are_two_quizzes_and_one_practice_set(self):
        self.assertEqual([(s.kind, s.hour, s.minute) for s in self.config.slots],
                         [("quiz", 8, 0), ("practice", 10, 0), ("quiz", 20, 0)])
        self.assertEqual((ds.DAILY_QUESTIONS, ds.DAILY_TIMER, ds.PRACTICE_QUESTIONS), (10, 15, 10))

    def test_times_can_be_changed_or_switched_off(self):
        config = ds.load_config({"DAILY_QUIZ_TIMES": "07:30, 21:00", "DAILY_PRACTICE_TIME": "off"})
        self.assertEqual([(s.kind, s.clock) for s in config.slots], [("quiz", "7:30 AM"), ("quiz", "9:00 PM")])
        self.assertFalse(ds.load_config({"DAILY_QUIZ_TIMES": "off", "DAILY_PRACTICE_TIME": "none"}).enabled)

    def test_a_bad_value_falls_back_to_the_default(self):
        config = ds.load_config({"DAILY_QUIZ_TIMES": "tomorrow-ish"})
        self.assertEqual([s.clock for s in config.of_kind("quiz")], ["8:00 AM", "8:00 PM"])

    def test_a_slot_is_due_from_its_time_until_the_grace_ends(self):
        for minute, expected in ((59, False), (0, True), (44, True), (46, False)):
            moment = at(22, 7, 59) if minute == 59 else at(22, 8, minute)
            self.assertEqual([s.clock for s, _d in ds.due_slots(self.config, moment, [])] == ["8:00 AM"],
                             expected, minute)

    def test_a_finished_slot_is_not_due_again_and_each_day_is_separate(self):
        done = ["2026-12-22@08:00"]
        self.assertEqual(ds.due_slots(self.config, at(22, 8, 10), done), [])
        self.assertEqual(len(ds.due_slots(self.config, at(23, 8, 10), done)), 1)

    def test_the_next_quiz_text(self):
        self.assertEqual(ds.next_text(self.config, at(22, 8, 30)), "Next quiz: today at 8:00 PM IST")
        self.assertEqual(ds.next_text(self.config, at(22, 21, 0)), "Next quiz: tomorrow at 8:00 AM IST")
        self.assertEqual(ds.next_text(self.config, at(22, 8, 30), "practice"),
                         "Next practice set: today at 10:00 AM IST")
        self.assertEqual(ds.next_text(self.config, at(22, 10, 30), "practice"),
                         "Next practice set: tomorrow at 10:00 AM IST")
        self.assertEqual(ds.next_text(ds.Config(), at(22, 8, 30)), "")

    def test_the_schedule_text_and_start_lines_list_every_slot(self):
        text = ds.schedule_text(self.config)
        for part in ("8:00 AM", "10:00 AM", "8:00 PM", "10-question quiz, 15 seconds each", "practice set", "/mystats",
                     "Weekly leaderboard every Sunday at 7:00 PM"):
            self.assertIn(part, text)
        self.assertEqual(ds.weekly_post_clock(), "7:00 PM")                  # the Sunday 8 PM reset, minus one hour
        self.assertIn("8:00 PM", ds.start_lines(self.config))
        self.assertEqual(ds.schedule_text(ds.Config()), "")

    def test_any_quiz_means_any_subject_but_not_a_repeat_and_never_a_tiny_one(self):
        rows = [{"id": "A/00_All", "number": 0, "questions": 50}, {"id": "B/00_All", "number": 0, "questions": 50},
                {"id": "C", "number": None, "questions": 60}, {"id": "D/01_x", "number": 1, "questions": 500},
                {"id": "E/00_All", "number": 0, "questions": 4}]
        seen = {ds.pick_row(rows, ["A/00_All"], random.Random(n))["id"] for n in range(60)}
        self.assertEqual(seen, {"B/00_All", "C"})                    # not A (recent), not D (a chapter), not E (tiny)
        self.assertEqual(ds.pick_row(rows[:1], ["A/00_All"], random.Random(1))["id"], "A/00_All")   # only one subject
        self.assertIsNone(ds.pick_row([rows[4]], [], random.Random(1)))


# --------------------------------------------------------------------------------------------- #
# The listener runs the timetable
# --------------------------------------------------------------------------------------------- #
class DailyListenerTests(unittest.TestCase):
    setUp = ta.ListenerTests.setUp
    listener = ta.ListenerTests.listener

    def make(self, when, config=None, **kwargs):
        self.moment = when
        return self.listener(daily_config=config or ds.load_config({}), now=lambda: self.moment,
                             rng=random.Random(3), **kwargs)

    def play(self, listener, outcome=None):
        """Run the listener's daily step with the quiz engine replaced; returns the run_quiz calls."""
        calls = []

        def fake_run_quiz(questions, token, chat_id, quiz_id="quiz", **kwargs):
            calls.append((quiz_id, kwargs))
            return outcome or ta.Outcome(sent=10, board=[card(7, "Asha", 8, 2)])

        with mock.patch.object(qb, "load_quiz", return_value=[("Q?", ["a", "b"], 0, "")]), \
                mock.patch.object(qb, "run_quiz", fake_run_quiz), mock.patch.object(qb, "log_outcome"), \
                mock.patch.object(aq, "commit_data"), mock.patch.object(qb, "send_message") as send, \
                mock.patch.object(aq, "default_catalog", return_value=ta.ROWS), \
                mock.patch.object(qb, "owner_alert") as alert:
            listener.run_daily()
        self.send, self.alert = send, alert
        return calls

    # ----- the live quizzes ---------------------------------------------------------------- #
    def test_the_morning_quiz_starts_by_itself_with_ten_questions_and_fifteen_seconds(self):
        listener = self.make(at(22, 8, 5))
        (quiz_id, kwargs), = self.play(listener)
        entry = kwargs["entry"]
        self.assertEqual((entry.pick, entry.timer), (10, 15))
        self.assertIn("@daily-", entry.key)
        self.assertFalse(entry.key.endswith("@manual"))                                 # counts for the leaderboards
        self.assertIn("Morning quiz", entry.intro)
        self.assertTrue(quiz_id in {r["id"] for r in ta.ROWS if r["number"] in (0, None)})
        scores = qb.load_scores()
        self.assertEqual(scores["daily_done"], ["2026-12-22@08:00"])
        self.assertEqual(scores["daily_recent"], [quiz_id])
        self.assertIn("Asha", " ".join(v["name"] for v in scores["days"]["2026-12-22"]["users"].values()))
        self.assertIn("Next quiz: today at 8:00 PM IST", self.api.sent()[-1]["text"])   # the closing message

    def test_it_never_runs_the_same_slot_twice(self):
        listener = self.make(at(22, 8, 5))
        self.assertEqual(len(self.play(listener)), 1)
        self.moment = at(22, 8, 20)
        self.assertEqual(self.play(listener), [])

    def test_the_evening_quiz_is_a_separate_slot_and_picks_another_subject(self):
        listener = self.make(at(22, 8, 5))
        first = self.play(listener)[0][0]
        self.moment = at(22, 20, 2)
        second = self.play(listener)
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first, second[0][0])
        self.assertIn("Evening quiz", second[0][1]["entry"].intro)

    def test_nothing_runs_outside_the_grace_or_for_an_admin_quiz_in_progress(self):
        self.assertEqual(self.play(self.make(at(22, 9, 0))), [])                      # 60 minutes late: skipped
        listener = self.make(at(22, 8, 5))
        listener.busy = "Biology"
        self.assertEqual(self.play(listener), [])

    def test_a_late_start_after_an_admin_quiz_is_still_run_within_the_grace(self):
        listener = self.make(at(22, 8, 40))
        self.assertEqual(len(self.play(listener)), 1)

    def test_nothing_runs_in_the_test_chat_or_without_a_timetable(self):
        self.assertEqual(self.play(self.make(at(22, 8, 5), persist=False)), [])
        listener = self.make(at(22, 8, 5))
        listener.daily_config = None
        self.assertEqual(self.play(listener), [])
        self.assertEqual(self.play(self.make(at(22, 8, 5), config=ds.Config())), [])

    def test_a_quiz_that_cannot_finish_before_the_restart_waits_silently(self):
        listener = self.make(at(22, 8, 5), hard_minutes=1)
        self.assertEqual(self.play(listener), [])
        self.assertEqual(qb.load_scores().get("daily_done", []), [])                  # not marked: the next job runs it
        self.assertEqual(self.api.sent(), [])                                          # no "restarting" message

    def test_yesterdays_top_three_is_posted_once_before_the_first_quiz(self):
        scores = qb.load_scores()
        qb.add_to_scores(scores, [card(1, "Asha", 9, 1), card(2, "Bala", 7, 3), card(3, "Chitra", 5, 5),
                                  card(4, "Dev", 1, 9)], at(21, 20, 0))
        qb.save_data(qb.SCORES_FILE, scores, "x")
        listener = self.make(at(22, 8, 1))
        self.play(listener)
        text = self.send.call_args_list[0].args[2]
        self.assertIn("Yesterday\u2019s top 3", text)
        self.assertIn("\U0001F947 Asha", text)
        self.assertIn("Chitra", text)
        self.assertNotIn("Dev", text)                                                  # only three
        self.assertIn("4 players yesterday", text)
        self.assertEqual(len(self.send.call_args_list), 1)
        self.moment = at(22, 20, 2)
        self.play(listener)
        self.assertEqual(len(self.send.call_args_list), 0)                             # not again in the evening

    def test_no_top_three_when_nobody_played_yesterday(self):
        self.play(self.make(at(22, 8, 1)))
        self.assertEqual(self.send.call_args_list, [])
        self.assertIn("2026-12-21", qb.load_scores()["top3_posted"])                   # and it does not keep checking

    def test_the_admins_repeat_last_is_not_overwritten(self):
        listener = self.make(at(22, 8, 5), last_path=Path(self.tmp.name) / "last.json")
        self.play(listener)
        self.assertFalse((Path(self.tmp.name) / "last.json").exists())

    def test_a_failed_automatic_quiz_alerts_the_owner_but_says_nothing_in_the_group(self):
        listener = self.make(at(22, 8, 5))
        self.play(listener, outcome=ta.Outcome(sent=0, board=[]))
        self.assertTrue(all("Nothing could be posted" not in m["text"] for m in self.api.sent()))
        self.alert.assert_called_once()
        self.assertIn("daily timetable", self.alert.call_args.args[2])

    # ----- the practice set ---------------------------------------------------------------- #
    def questions(self, n=15):
        return [(f"Question {i}?", ["a", "b", "c", "d"], i % 4, f"Because {i}.") for i in range(n)]

    def test_the_practice_set_is_ten_untimed_unscored_polls(self):
        listener = self.make(at(22, 10, 2))
        with mock.patch.object(qb, "load_quiz", return_value=self.questions()), \
                mock.patch.object(aq, "default_catalog", return_value=ta.ROWS), \
                mock.patch.object(aq, "commit_data"), mock.patch.object(qb, "run_quiz") as run_quiz:
            listener.run_daily()
        polls = [p for m, p in self.api.calls if m == "sendPoll"]
        self.assertEqual(len(polls), 10)
        for poll in polls:
            self.assertEqual((poll["type"], poll["is_anonymous"]), ("quiz", True))
            self.assertNotIn("open_period", poll)                                      # no timer
            self.assertTrue(poll["explanation"].startswith("Because"))
        self.assertTrue(polls[0]["question"].startswith("Q1/10: "))
        run_quiz.assert_not_called()                                                   # not a scored quiz
        texts = [p["text"] for p in self.api.sent()]
        self.assertIn("no timer", texts[0])
        self.assertIn("not scored", texts[0])
        self.assertIn("Next quiz: today at 8:00 PM IST", texts[-1])
        self.assertEqual(qb.load_scores().get("days", {}), {})                         # nothing reached the boards
        self.assertEqual(qb.load_scores()["daily_done"], ["2026-12-22@10:00"])

    def test_the_practice_set_is_posted_once(self):
        listener = self.make(at(22, 10, 2))
        with mock.patch.object(qb, "load_quiz", return_value=self.questions()), \
                mock.patch.object(aq, "default_catalog", return_value=ta.ROWS), mock.patch.object(aq, "commit_data"):
            listener.run_daily()
            listener.run_daily()
        self.assertEqual(len([m for m, _p in self.api.calls if m == "sendPoll"]), 10)

    def test_a_small_pool_posts_what_there_is(self):
        listener = self.make(at(22, 10, 2))
        with mock.patch.object(qb, "load_quiz", return_value=self.questions(6)), \
                mock.patch.object(aq, "default_catalog", return_value=ta.ROWS), mock.patch.object(aq, "commit_data"):
            listener.run_daily()
        polls = [p for m, p in self.api.calls if m == "sendPoll"]
        self.assertEqual(len(polls), 6)
        self.assertTrue(polls[0]["question"].startswith("Q1/6"))

    def test_when_the_group_refuses_the_header_the_owner_is_told(self):
        listener = self.make(at(22, 10, 2))
        original = self.api.__call__

        def refuse(method, payload):
            return ta.result(False, status=403) if method == "sendMessage" else original(method, payload)
        listener.api = refuse
        with mock.patch.object(qb, "load_quiz", return_value=self.questions()), \
                mock.patch.object(aq, "default_catalog", return_value=ta.ROWS), \
                mock.patch.object(qb, "owner_alert") as alert:
            listener.run_daily()
        alert.assert_called_once()
        self.assertEqual([m for m, _p in self.api.calls if m == "sendPoll"], [])

    def test_the_closing_message_falls_back_without_a_timetable(self):
        listener = self.make(at(22, 9, 0))
        self.assertIn("Next quiz: today at 8:00 PM IST", listener.next_quiz_text())
        listener.daily_config = None
        self.assertEqual(listener.next_quiz_text(), aq.NEXT_QUIZ_TEXT)

    def test_a_whole_day_through_the_real_listener_loop(self):
        """6 AM to 10 PM: the morning quiz, the practice set and the evening quiz each happen exactly once."""
        start = at(22, 6, 0)
        scores = qb.load_scores()
        qb.add_to_scores(scores, [card(1, "Asha", 9, 1), card(2, "Bala", 4, 6)], at(21, 20, 0))   # yesterday's players
        qb.save_data(qb.SCORES_FILE, scores, "x")

        def fetch(offset, seconds):
            self.clock.now += 60                                                    # one minute passes per round
            return 200, []
        self.moment = start
        listener = self.listener(daily_config=ds.load_config({}), now=lambda: start + timedelta(seconds=self.clock.now),
                                 rng=random.Random(5), max_minutes=16 * 60)
        listener.fetch = fetch
        order = []

        def fake_run_quiz(questions, token, chat_id, quiz_id="quiz", **kwargs):
            order.append(("quiz", kwargs["entry"].when.astimezone(ds.IST).strftime("%H:%M"), quiz_id))
            return ta.Outcome(sent=10, board=[card(7, "Asha", 8, 2)])

        with mock.patch.object(qb, "load_quiz", return_value=self.questions()), \
                mock.patch.object(qb, "run_quiz", fake_run_quiz), mock.patch.object(qb, "log_outcome"), \
                mock.patch.object(aq, "commit_data"), mock.patch.object(qb, "send_message") as send, \
                mock.patch.object(qb, "post_weekly_if_due", return_value=True), \
                mock.patch.object(qb, "post_monthly_if_due", return_value=True), \
                mock.patch.object(aq, "default_catalog", return_value=ta.ROWS), mock.patch.object(qb, "owner_alert"):
            self.assertEqual(listener.run(), aq.EXIT_OK)
        quizzes = [item for item in order if item[0] == "quiz"]
        self.assertEqual([hhmm[:2] for _k, hhmm, _q in quizzes], ["08", "20"])
        self.assertEqual(len([m for m, _p in self.api.calls if m == "sendPoll"]), 10)    # the 10 AM practice set
        self.assertEqual(len([m for m, _p in self.api.calls if m == "pinChatMessage"]), 1)   # schedule pinned once
        self.assertEqual(len(send.call_args_list), 1)                                    # yesterday's top 3, once
        self.assertIn("Asha", send.call_args_list[0].args[2])
        done = qb.load_scores()["daily_done"]
        self.assertEqual(sorted(k[-5:] for k in done), ["08:00", "10:00", "20:00"])
        self.assertEqual(len({q for _k, _t, q in quizzes}), 2)                          # two different subjects

    # ----- group size and the pinned schedule ------------------------------------------------ #
    def test_the_group_is_counted_once_a_day(self):
        listener = self.make(at(22, 12, 0))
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

    def test_the_schedule_is_posted_and_pinned_once_then_edited_when_it_changes(self):
        listener = self.make(at(22, 12, 0))
        scores = {}
        self.assertTrue(listener.housekeeping(scores, self.moment))
        methods = [m for m, _p in self.api.calls]
        self.assertIn("pinChatMessage", methods)
        self.assertIn("Daily schedule", self.api.sent()[0]["text"])
        before = len(self.api.calls)
        self.assertFalse(listener.housekeeping(scores, self.moment))                   # unchanged: nothing sent
        self.assertEqual(len(self.api.calls), before)
        listener.daily_config = ds.load_config({"DAILY_QUIZ_TIMES": "07:00,19:00"})
        self.assertTrue(listener.housekeeping(scores, self.moment))
        self.assertEqual(len(self.api.edits()), 1)
        self.assertIn("7:00 AM", self.api.edits()[0]["text"])
        self.assertEqual(self.api.edits()[0]["message_id"], scores["schedule_post"]["message_id"])

    def test_a_missing_pin_right_alerts_the_owner_but_keeps_the_post(self):
        listener = self.make(at(22, 12, 0))
        original = self.api.__call__
        listener.api = lambda m, p: ta.result(False, status=400) if m == "pinChatMessage" else original(m, p)
        scores = {}
        with mock.patch.object(qb, "owner_alert") as alert:
            self.assertTrue(listener.housekeeping(scores, self.moment))
        alert.assert_called_once()
        self.assertIn("pin", alert.call_args.args[2])


# --------------------------------------------------------------------------------------------- #
# Scores, /mystats and the weekly lines
# --------------------------------------------------------------------------------------------- #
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
        text = qb.my_stats_text(99, {"weeks": {}, "months": {}}, at(22, 9), "Next quiz: today at 8:00 PM IST")
        self.assertIn("No stats yet", text)
        self.assertTrue(text.endswith("Next quiz: today at 8:00 PM IST"))

    def test_mystats_shows_accuracy_streak_strongest_and_weakest(self):
        plays = []
        for day in (20, 21, 22):
            plays.append((at(day, 8), "General Studies/Biology/00_All chapters combined", [card(1, "Asha", 9, 1)]))
            plays.append((at(day, 20), "General Studies/Polity/00_All chapters combined", [card(1, "Asha", 3, 7)]))
            plays.append((at(day, 20, 30), "General Studies/Economics/00_All chapters combined", [card(1, "Asha", 5, 5)]))
        scores = self.scores_after(plays)
        text = qb.my_stats_text(1, scores, at(22, 21), "Next quiz: tomorrow at 8:00 AM IST")
        self.assertIn("Accuracy: 57% (51 correct, 39 wrong)", text)
        self.assertIn("Quizzes played: 9", text)
        self.assertIn("Streak: 3 days (best: 3)", text)
        self.assertIn("Strongest: Biology 90% (30 answered)", text)
        self.assertIn("1. Polity \u2013 30% (30 answered)", text)
        self.assertIn("2. Economics \u2013 50% (30 answered)", text)
        self.assertNotIn("3.", text)                                                  # Biology (90%) is not a weakness
        self.assertTrue(text.endswith("Next quiz: tomorrow at 8:00 AM IST"))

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


# --------------------------------------------------------------------------------------------- #
# The words people see
# --------------------------------------------------------------------------------------------- #
class MessageTests(unittest.TestCase):
    def test_top_three_message_ties_and_singular(self):
        users = {"a": {"name": "Asha", "correct": 5, "wrong": 0, "skipped": 0, "points": 10, "seconds": 30.0, "quizzes": 1}}
        text = qb.build_top3_message(datetime(2026, 12, 21).date(), users, None, at(22, 8), "Next quiz: today at 8:00 PM IST")
        self.assertIn("Yesterday\u2019s top 3 \u2013 Mon 21 Dec", text)
        self.assertIn("1 player yesterday", text)
        self.assertTrue(text.endswith("Next quiz: today at 8:00 PM IST"))

    def test_start_reply_explains_the_schedule_scoring_and_next_quiz(self):
        config = ds.load_config({})
        now = at(22, 9)
        api = mock.MagicMock(return_value=SimpleNamespace(ok=True, data={}, description=""))
        bot = rs.Responder(api, lambda: "", schedule_lines=lambda: ds.start_lines(config),
                           next_line=lambda: ds.next_text(config, now))
        bot.handle({"message": {"chat": {"id": 5, "type": "private"}, "from": {"id": 5, "first_name": "Asha"},
                                "text": "/start"}})
        text = api.call_args.args[1]["text"]
        for part in ("Hi Asha!", "8:00 AM", "10:00 AM", "8:00 PM", "+2 for a correct answer", "\u22120.5",
                     "Next quiz: today at 8:00 PM IST", "Join the group", "/mystats", "/quizlists"):
            self.assertIn(part, text)

    def test_start_still_works_when_the_timetable_is_missing_or_broken(self):
        api = mock.MagicMock(return_value=SimpleNamespace(ok=True, data={}, description=""))

        def boom():
            raise RuntimeError("x")
        bot = rs.Responder(api, lambda: "", schedule_lines=boom)
        bot.handle({"message": {"chat": {"id": 5, "type": "private"}, "from": {"id": 5, "first_name": "Asha"},
                                "text": "/start"}})
        text = api.call_args.args[1]["text"]
        self.assertIn("Join the group", text)
        self.assertNotIn("{", text)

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
