"""Tests for /mistakes (replay wrong answers), milestones (streaks, personal bests) and tidying the group."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import admin_quiz as aq
import quiz_bot as qb
import responder as rs
import test_admin_quiz as ta
import test_commands as tc

IST = timezone(timedelta(hours=5, minutes=30))


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=IST).astimezone(timezone.utc)


def card(uid, name, correct, wrong, skipped=0):
    return qb.Scorecard(uid, name, correct, wrong, skipped, correct * 2 - wrong * 0.5, 60.0)


def questions(n=12):
    return [(f"Question {i}?", ["a", "b", "c", "d"], i % 4, f"Because {i}.") for i in range(n)]


def qid(question):
    return qb.question_id(question[0], question[1][question[2]])


# --------------------------------------------------------------------------------------------- #
# Capturing the wrong answers while a real quiz runs
# --------------------------------------------------------------------------------------------- #
class CaptureTests(tc.CommandCase):
    def setUp(self):
        super().setUp()
        self.make_quiz("Biology_1_Cells", 6)
        qb.QUIZ_ABORT.clear()
        self.addCleanup(qb.QUIZ_ABORT.clear)

    def test_a_real_quiz_run_reports_who_got_what_wrong(self):
        def also_answer_wrongly(number):                         # the shared fake answers correctly as user 7
            poll = self.fake.polls[number - 1]
            self.fake.add({"update_id": self.fake.new_id(), "poll_answer": {
                "poll_id": str(number), "user": {"id": 8, "first_name": "Ravi"},
                "option_ids": [(poll["correct_option_id"] + 1) % 4]}})
        self.fake.on_poll = also_answer_wrongly
        loaded = qb.load_quiz("Biology_1_Cells")
        outcome = qb.run_quiz(loaded, "tok", "-100", "Biology_1_Cells")
        valid, _skipped = qb.filter_valid(loaded)
        asked = {qb.question_id(q, options[c]) for q, options, c, _e in valid}
        self.assertEqual(set(outcome.mistakes[8]), asked)        # Ravi was wrong on all six
        self.assertEqual(set(outcome.learned[7]), asked)         # Meera was right on all six
        self.assertNotIn(7, outcome.mistakes)
        self.assertNotIn(8, outcome.learned)


# --------------------------------------------------------------------------------------------- #
# Remembering and replaying mistakes
# --------------------------------------------------------------------------------------------- #
class MistakeStoreTests(unittest.TestCase):
    def scores(self, *uids):
        scores = {"weeks": {}, "months": {}}
        qb.add_to_scores(scores, [card(u, f"P{u}", 3, 1) for u in uids], at(22, 8))
        return scores

    def test_wrong_answers_are_remembered_once_and_forgotten_when_answered_right(self):
        scores = self.scores(1)
        qb.add_player_mistakes(scores, {1: ["a", "b"]}, {}, "Q/Biology")
        qb.add_player_mistakes(scores, {1: ["b", "c"]}, {}, "Q/Biology")
        self.assertEqual([i[1] for i in scores["players"][qb.user_key(1)]["mistakes"]], ["a", "b", "c"])
        qb.add_player_mistakes(scores, {}, {1: ["b"]}, "Q/Biology")                       # learned later
        self.assertEqual([i[1] for i in scores["players"][qb.user_key(1)]["mistakes"]], ["a", "c"])
        self.assertEqual(qb.mistakes_waiting(scores, 1), 2)

    def test_the_list_is_capped_and_people_are_kept_apart(self):
        scores = self.scores(1, 2)
        qb.add_player_mistakes(scores, {1: [f"q{n}" for n in range(80)], 2: ["x"]}, {}, "Q")
        self.assertEqual(qb.mistakes_waiting(scores, 1), qb.MAX_MISTAKES)
        self.assertEqual(qb.mistakes_waiting(scores, 2), 1)
        self.assertEqual(qb.mistakes_waiting(scores, 3), 0)
        newest = [i[1] for i in scores["players"][qb.user_key(1)]["mistakes"]][-1]
        self.assertEqual(newest, "q79")                                                   # the oldest are dropped

    def test_a_person_who_is_not_registered_is_ignored(self):
        scores = self.scores(1)
        qb.add_player_mistakes(scores, {99: ["a"]}, {}, "Q")
        self.assertEqual(qb.mistakes_waiting(scores, 99), 0)

    def test_taking_mistakes_returns_the_newest_first_and_clears_them(self):
        qs = questions()
        scores = self.scores(1)
        qb.add_player_mistakes(scores, {1: [qid(q) for q in qs[:5]]}, {}, "Q/Biology")
        with mock.patch.object(qb, "load_quiz", return_value=qs):
            taken, left = qb.take_mistakes(1, scores, limit=3)
            self.assertEqual([t[0] for t in taken], ["Question 4?", "Question 3?", "Question 2?"])
            self.assertEqual(left, 2)
            taken, left = qb.take_mistakes(1, scores, limit=3)
        self.assertEqual([t[0] for t in taken], ["Question 1?", "Question 0?"])
        self.assertEqual(left, 0)
        self.assertEqual(qb.take_mistakes(1, scores), ([], 0))                            # nothing is replayed twice

    def test_a_question_that_no_longer_exists_is_dropped_quietly(self):
        qs = questions(3)
        scores = self.scores(1)
        qb.add_player_mistakes(scores, {1: [qid(qs[0]), "gone"]}, {}, "Q")
        with mock.patch.object(qb, "load_quiz", return_value=qs):
            taken, left = qb.take_mistakes(1, scores)
        self.assertEqual([t[0] for t in taken], ["Question 0?"])
        self.assertEqual(left, 0)

    def test_a_quiz_file_that_cannot_be_loaded_does_not_break_the_rest(self):
        qs = questions(3)
        scores = self.scores(1)
        qb.add_player_mistakes(scores, {1: [qid(qs[0])]}, {}, "Q/A")
        qb.add_player_mistakes(scores, {1: [qid(qs[1])]}, {}, "Q/B")

        def load(quiz_id):
            if quiz_id == "Q/A":
                raise ValueError("broken")
            return qs
        with mock.patch.object(qb, "load_quiz", side_effect=load):
            taken, _left = qb.take_mistakes(1, scores)
        self.assertEqual([t[0] for t in taken], ["Question 1?"])

    def test_mystats_mentions_the_mistakes_waiting(self):
        scores = self.scores(1)
        qb.add_player_mistakes(scores, {1: ["a", "b"]}, {}, "Q")
        self.assertIn("2 mistakes waiting: send /mistakes", qb.my_stats_text(1, scores, at(22, 9)))
        scores["players"][qb.user_key(1)]["mistakes"] = []
        self.assertNotIn("/mistakes", qb.my_stats_text(1, scores, at(22, 9)))


class MistakesCommandTests(unittest.TestCase):
    def bot(self, provider):
        self.api = mock.MagicMock(return_value=SimpleNamespace(ok=True, data={"result": {"username": "OpenRankBot"}},
                                                               description=""))
        self.naps = []
        return rs.Responder(self.api, lambda: "", mistakes_provider=provider, sleep=self.naps.append)

    def send(self, bot, chat_type="private", text="/mistakes"):
        chat = {"id": 5 if chat_type == "private" else -100, "type": chat_type}
        bot.handle({"message": {"chat": chat, "from": {"id": 5, "first_name": "Asha"}, "text": text}})

    def calls(self, method):
        return [c.args[1] for c in self.api.call_args_list if c.args[0] == method]

    def test_the_questions_are_replayed_as_untimed_polls_in_the_private_chat(self):
        qs = [(f"Question {i}?", ["a", "b", "c", "d"], i % 4, f"Because {i}.") for i in range(3)]
        bot = self.bot(lambda uid: (qs, 4))
        self.send(bot)
        polls = self.calls("sendPoll")
        self.assertEqual(len(polls), 3)
        for number, poll in enumerate(polls, start=1):
            self.assertEqual((poll["chat_id"], poll["type"], poll["is_anonymous"]), (5, "quiz", True))
            self.assertNotIn("open_period", poll)
            self.assertTrue(poll["question"].startswith(f"Review {number}/3: "))
            self.assertEqual(poll["correct_option_id"], (number - 1) % 4)
            self.assertTrue(poll["explanation"].startswith("Because"))
        texts = [m["text"] for m in self.calls("sendMessage")]
        self.assertIn("3 latest mistakes", texts[0])
        self.assertIn("4 more mistakes waiting", texts[-1])
        self.assertEqual(len(self.naps), 2)                                                # a pause between polls only

    def test_when_everything_was_reviewed_it_says_so(self):
        bot = self.bot(lambda uid: ([(f"Q{i}?", ["a", "b"], 0, "") for i in range(2)], 0))
        self.send(bot)
        self.assertIn("That was all of them", self.calls("sendMessage")[-1]["text"])

    def test_no_mistakes_gives_a_friendly_answer(self):
        bot = self.bot(lambda uid: ([], 0))
        self.send(bot)
        self.assertEqual(self.calls("sendMessage")[-1]["text"], rs.NO_MISTAKES_TEXT)
        self.assertEqual(self.calls("sendPoll"), [])

    def test_a_long_question_is_sent_without_the_prefix_instead_of_failing(self):
        long_question = "x" * 295
        bot = self.bot(lambda uid: ([(long_question, ["a", "b"], 0, "")], 0))
        self.send(bot)
        self.assertEqual(self.calls("sendPoll")[0]["question"], long_question)

    def test_it_is_answered_in_private_only_and_failures_are_polite(self):
        bot = self.bot(lambda uid: ([("Q?", ["a", "b"], 0, "")], 0))
        self.send(bot, "supergroup", "/mistakes@OpenRankBot")
        self.assertEqual(self.calls("sendPoll"), [])
        self.assertTrue(any("private chat" in m["text"] for m in self.calls("sendMessage")))

        def boom(uid):
            raise RuntimeError("x")
        bot = self.bot(boom)
        self.send(bot)
        self.assertEqual(self.calls("sendMessage")[-1]["text"], rs.UNAVAILABLE_TEXT)
        bot = self.bot(None)
        self.send(bot)
        self.assertEqual(self.calls("sendMessage")[-1]["text"], rs.UNAVAILABLE_TEXT)


# --------------------------------------------------------------------------------------------- #
# Milestones
# --------------------------------------------------------------------------------------------- #
class MilestoneTests(unittest.TestCase):
    def play_days(self, days, board_for_day):
        scores = {"weeks": {}, "months": {}}
        for day in days:
            board = board_for_day(day)
            qb.add_to_scores(scores, board, at(day, 8))
            qb.record_personal_bests(scores, board)
            qb.update_streaks(scores, board, at(day, 8))
        return scores

    def test_a_streak_milestone_is_celebrated_on_the_day_it_is_reached_only(self):
        scores = self.play_days((20, 21), lambda d: [card(1, "Asha", 5, 5)])
        self.assertEqual(qb.milestone_lines(scores, [card(1, "Asha", 5, 5)], at(22, 8)),
                         ["\U0001F525 Asha: 3-day streak!"])
        qb.update_streaks(scores, [card(1, "Asha", 5, 5)], at(22, 8))
        self.assertEqual(qb.milestone_lines(scores, [card(1, "Asha", 5, 5)], at(22, 20)), [])   # second quiz that day
        self.assertEqual(qb.milestone_lines(scores, [card(1, "Asha", 5, 5)], at(23, 8)), [])    # 4 days: no milestone

    def test_other_streak_lengths_are_not_milestones_and_a_broken_streak_restarts(self):
        scores = self.play_days((18, 19), lambda d: [card(1, "Asha", 5, 5)])
        self.assertEqual(qb.milestone_lines(scores, [card(1, "Asha", 5, 5)], at(22, 8)), [])   # a gap: day 1 again

    def test_a_personal_best_needs_history_and_beats_the_old_best(self):
        scores = self.play_days((20, 21), lambda d: [card(1, "Asha", 5, 5)])                      # 2 quizzes: too early
        self.assertEqual([l for l in qb.milestone_lines(scores, [card(1, "Asha", 9, 1)], at(22, 8)) if "best" in l], [])
        scores = self.play_days((19, 20, 21), lambda d: [card(1, "Asha", 5, 5)])                  # 3 quizzes at 50%
        self.assertEqual([l for l in qb.milestone_lines(scores, [card(1, "Asha", 9, 1)], at(22, 8)) if "best" in l],
                         ["\U0001F3AF Asha: new personal best, 90% correct!"])
        qb.record_personal_bests(scores, [card(1, "Asha", 9, 1)])
        self.assertEqual([l for l in qb.milestone_lines(scores, [card(1, "Asha", 7, 3)], at(23, 8)) if "best" in l], [])
        self.assertEqual([l for l in qb.milestone_lines(scores, [card(1, "Asha", 9, 1)], at(23, 8)) if "best" in l], [])

    def test_a_tiny_quiz_never_counts_as_a_personal_best(self):
        scores = self.play_days((19, 20, 21), lambda d: [card(1, "Asha", 5, 5)])
        self.assertEqual([l for l in qb.milestone_lines(scores, [card(1, "Asha", 2, 0)], at(22, 8)) if "best" in l], [])

    def test_a_long_list_is_shortened(self):
        scores = self.play_days((20, 21), lambda d: [card(u, f"P{u}", 5, 5) for u in range(10)])
        lines = qb.milestone_lines(scores, [card(u, f"P{u}", 5, 5) for u in range(10)], at(22, 8))
        self.assertEqual(len(lines), qb.MAX_MILESTONE_LINES + 1)
        self.assertEqual(lines[-1], "...and 4 more")


# --------------------------------------------------------------------------------------------- #
# The listener: milestones after a quiz, and tidying the group
# --------------------------------------------------------------------------------------------- #
class ListenerReviewTests(unittest.TestCase):
    setUp = ta.ListenerTests.setUp
    listener = ta.ListenerTests.listener

    def finish(self, listener, board, mistakes=None, learned=None, when=None):
        outcome = ta.Outcome(sent=10, board=board)
        outcome.mistakes, outcome.learned = mistakes or {}, learned or {}
        listener._record_outcome("Q/Biology", outcome, when or at(22, 8), qb.load_scores(), {}, "x")

    def test_milestones_are_posted_after_the_results_and_progress_is_saved(self):
        scores = qb.load_scores()
        for day in (20, 21):
            qb.add_to_scores(scores, [card(1, "Asha", 5, 5)], at(day, 8))
            qb.update_streaks(scores, [card(1, "Asha", 5, 5)], at(day, 8))
        qb.save_data(qb.SCORES_FILE, scores, "x")
        listener = self.listener()
        with mock.patch.object(qb, "post_weekly_if_due"), mock.patch.object(qb, "post_monthly_if_due"), \
                mock.patch.object(aq, "commit_data"):
            self.finish(listener, [card(1, "Asha", 5, 5)], mistakes={1: ["m1"]})
        texts = [m["text"] for m in self.api.sent()]
        self.assertEqual(texts, ["\U0001F389 Milestones\n\U0001F525 Asha: 3-day streak!"])
        saved = qb.load_scores()["players"][qb.user_key(1)]
        self.assertEqual(saved["mistakes"], [["Q/Biology", "m1"]])
        self.assertEqual(saved["played"], 1)

    def test_no_milestones_means_no_message(self):
        listener = self.listener()
        with mock.patch.object(qb, "post_weekly_if_due"), mock.patch.object(qb, "post_monthly_if_due"), \
                mock.patch.object(aq, "commit_data"):
            self.finish(listener, [card(1, "Asha", 5, 5)])
        self.assertEqual(self.api.sent(), [])

    # ----- tidying ------------------------------------------------------------------------------- #
    def run_one(self, listener):
        self.run_start(listener, self.request())

    run_start = ta.ListenerTests.run_start
    request = ta.ListenerTests.request

    def test_the_closing_message_is_remembered_and_deleted_when_the_next_quiz_starts(self):
        listener = self.listener()
        self.run_one(listener)
        closing = self.api.sent()[-1]
        self.assertIn("/startOpenRank", closing["text"])
        items = qb.load_scores()[aq.TIDY_KEY]
        self.assertEqual(len(items), 1)
        first_id = items[0]["id"]
        self.api.calls.clear()
        self.run_one(listener)                                                              # the next quiz
        deleted = [p for m, p in self.api.calls if m == "deleteMessage"]
        self.assertEqual([p["message_id"] for p in deleted], [first_id])
        order = [m for m, _p in self.api.calls]
        self.assertLess(order.index("deleteMessage"), order.index("sendMessage"))          # cleaned before the new intro
        self.assertEqual(len(qb.load_scores()[aq.TIDY_KEY]), 1)                            # only the new closing message

    def test_the_pinned_schedule_and_results_are_never_tidied(self):
        listener = self.listener(daily_config=None)
        scores = {}
        listener.daily_config = __import__("daily_schedule").load_config({})
        listener.housekeeping(scores, at(22, 12))
        self.run_one(listener)
        self.api.calls.clear()
        listener.tidy()
        deleted = {p["message_id"] for m, p in self.api.calls if m == "deleteMessage"}
        self.assertNotIn(scores["schedule_post"]["message_id"], deleted)
        self.assertEqual(len(deleted), 1)                                                   # only the closing message

    def test_old_messages_go_after_36_hours_even_without_a_quiz(self):
        scores = qb.load_scores()
        scores[aq.TIDY_KEY] = [
            {"chat": -100, "id": 1, "at": (datetime.now(timezone.utc) - timedelta(hours=40)).isoformat(timespec="seconds")},
            {"chat": -100, "id": 2, "at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(timespec="seconds")}]
        qb.save_data(qb.SCORES_FILE, scores, "x")
        listener = self.listener()
        listener.tidy(older_than_hours=aq.TIDY_MAX_HOURS)
        self.assertEqual([p["message_id"] for m, p in self.api.calls if m == "deleteMessage"], [1])
        self.assertEqual([i["id"] for i in qb.load_scores()[aq.TIDY_KEY]], [2])

    def test_a_broken_entry_or_a_failed_delete_never_stops_the_bot(self):
        scores = qb.load_scores()
        scores[aq.TIDY_KEY] = [{"nonsense": True}, {"chat": -100, "id": 5, "at": "yesterday"},
                               {"chat": -100, "id": 6, "at": datetime.now(timezone.utc).isoformat()}]
        qb.save_data(qb.SCORES_FILE, scores, "x")
        listener = self.listener()
        listener.api = mock.MagicMock(side_effect=RuntimeError("telegram is down"))
        listener.tidy()                                                                     # must not raise
        listener.api = self.api
        listener.tidy()
        self.assertEqual(qb.load_scores()[aq.TIDY_KEY], [])

    def test_the_test_chat_never_deletes_or_remembers_anything(self):
        listener = self.listener(persist=False)
        self.run_one(listener)
        self.assertNotIn(aq.TIDY_KEY, qb.load_scores())
        listener.tidy()
        self.assertEqual([m for m, _p in self.api.calls if m == "deleteMessage"], [])

    def test_tidying_can_be_switched_off(self):
        with mock.patch.object(aq, "TIDY_GROUP", False):
            listener = self.listener()
            self.run_one(listener)
            listener.tidy()
        self.assertNotIn(aq.TIDY_KEY, qb.load_scores())
        self.assertEqual([m for m, _p in self.api.calls if m == "deleteMessage"], [])


if __name__ == "__main__":
    unittest.main()
