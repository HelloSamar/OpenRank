"""Tests for the independent non-stop quiz marathon (marathon.py)."""

import json
import random
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import marathon as mr
import quiz_bot as qb


def make_quiz(count, tag):
    return [[f"{tag} question {i}?", ["a", "b", "c", "d"], i % 4, "because"] for i in range(count)]


class MarathonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.quiz_dir = Path(self.tmp.name) / "quizzes"
        self.quiz_dir.mkdir()
        for name, count in (("Biology", 230), ("History", 100), ("Tiny Quiz_ows", 40), ("Zebra_idm", 120)):
            (self.quiz_dir / f"{name}.json").write_text(json.dumps(make_quiz(count, name)), encoding="utf-8")
        (self.quiz_dir / "Broken.json").write_text("{not json", encoding="utf-8")
        patcher = mock.patch.object(qb, "QUIZ_DIR", self.quiz_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        qb.shutdown_event.clear()
        self.addCleanup(qb.shutdown_event.clear)

    def test_available_quizzes_are_sorted_and_skip_broken_files(self):
        ids = [quiz_id for quiz_id, _ in mr.available_quizzes()]
        self.assertEqual(ids, ["Biology", "History", "Tiny Quiz_ows", "Zebra_idm"])

    def test_draw_never_repeats_until_every_question_was_asked(self):
        valid, _ = qb.filter_valid(make_quiz(230, "Biology"))
        state, rng, seen = mr.fresh_state(), random.Random(1), []
        for _ in range(2):                                   # 200 of 230 questions
            seen += [q[0] for q in mr.draw_questions(valid, "Biology", state, 100, rng)]
        self.assertEqual(len(seen), len(set(seen)))
        third = [q[0] for q in mr.draw_questions(valid, "Biology", state, 100, rng)]
        self.assertEqual(len(third), 100)
        self.assertEqual(len(set(third)), 100)               # no duplicate inside one quiz
        self.assertEqual(len(set(seen) | set(third)), 230)   # the pass was completed first

    def test_small_quiz_uses_every_question(self):
        valid, _ = qb.filter_valid(make_quiz(40, "Tiny"))
        picked = mr.draw_questions(valid, "Tiny", mr.fresh_state(), 100, random.Random(2))
        self.assertEqual(len(picked), 40)

    def test_rotation_visits_every_quiz_then_starts_the_next_round(self):
        state = mr.fresh_state()
        ids = ["A", "B", "C"]
        order = []
        for _ in range(7):
            mr.refresh_order(state, ids)
            order.append((state["round"], state["order"][state["position"]]))
            mr.advance(state)
        self.assertEqual(order, [(1, "A"), (1, "B"), (1, "C"), (2, "A"), (2, "B"), (2, "C"), (3, "A")])

    def test_new_quiz_is_added_to_the_end_of_the_running_round(self):
        state = mr.fresh_state()
        mr.refresh_order(state, ["A", "B"])
        mr.advance(state)
        mr.refresh_order(state, ["A", "B", "C"])
        self.assertEqual(state["order"], ["A", "B", "C"])
        self.assertEqual(state["position"], 1)

    def test_announcement_lists_everything_that_comes_next(self):
        state = mr.fresh_state()
        sizes = dict(mr.available_quizzes())
        mr.refresh_order(state, list(sizes))
        text = mr.announcement(state, sizes, datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc), 90, 100)
        self.assertIn("Now:</b> Biology \u2013 100 questions", text)
        for name in ("History", "Tiny Quiz", "Zebra"):
            self.assertIn(name, text)
        self.assertNotIn("_ows", text)
        self.assertIn("Round 2 starts again with Biology", text)
        self.assertLess(len(text), qb.MAX_MESSAGE_LENGTH)

    def test_titles_are_html_escaped(self):
        (self.quiz_dir / "Q&A <1>_ows.json").write_text(json.dumps(make_quiz(5, "x")), encoding="utf-8")
        state = mr.fresh_state()
        sizes = dict(mr.available_quizzes())
        mr.refresh_order(state, list(sizes))
        text = mr.announcement(state, sizes, datetime.now(timezone.utc), 0, 100)
        self.assertIn("Q&amp;A &lt;1&gt;", text)

    def run_loop(self, scores=None, **kwargs):
        posts, played = [], []
        self.entries = []

        def fake_quiz(questions, token, chat_id, quiz_id="quiz", entry=None, **_):
            played.append((quiz_id, [q[0] for q in questions]))
            self.entries.append(entry)
            board = [qb.Scorecard(user_id=42, name="Asha", correct=9, wrong=1, skipped=0, score=17.5, seconds=70)]
            return qb.QuizOutcome(sent=len(questions), failed=0, skipped=0, board=board)

        def fake_text(token, chat_id, text, session=None, html=False):
            posts.append(text)
            return True

        state = mr.fresh_state()
        self.commands_answered = 0

        def fake_commands(token):
            self.commands_answered += 1
            return True

        with mock.patch.object(qb, "run_quiz", fake_quiz), mock.patch.object(qb, "send_text", fake_text), \
                mock.patch.object(qb, "log_outcome"), mock.patch.object(qb, "process_commands", fake_commands), \
                mock.patch.object(qb, "SCORES_FILE", Path(self.tmp.name) / "scores.json"), \
                mock.patch.object(qb, "post_weekly_if_due", self.fake_weekly), \
                mock.patch.object(qb, "post_monthly_if_due", self.fake_monthly):
            code = mr.run_marathon("t", "c", state, count=100, break_seconds=0, persist=False,
                                   rng=random.Random(3), scores=scores, **kwargs)
        return code, state, posts, played

    def setUp_leaderboard_calls(self):
        self.weekly_checks = self.monthly_checks = 0

    def fake_weekly(self, token, chat_id, scores, now):
        self.weekly_checks += 1
        return True

    def fake_monthly(self, token, chat_id, scores, now):
        self.monthly_checks += 1
        return True

    def test_scores_count_toward_weekly_and_monthly(self):
        self.setUp_leaderboard_calls()
        with mock.patch.object(qb, "SCORES_FILE", Path(self.tmp.name) / "none.json"):
            scores = qb.load_scores()                                       # empty, never the real scores.json
        code, _state, _posts, played = self.run_loop(scores=scores, max_quizzes=3)
        self.assertEqual(code, mr.EXIT_OK)
        self.assertEqual(len(played), 3)
        self.assertTrue(all(e is not None and not e.key.endswith("@manual") for e in self.entries))
        now = datetime.now(timezone.utc)
        week = qb.week_users(scores, qb.week_start_for(now))
        self.assertEqual(len(week), 1)
        self.assertEqual(next(iter(week.values()))["points"], 52.5)         # 3 quizzes x 17.5
        self.assertEqual(next(iter(week.values()))["quizzes"], 3)
        month = scores["months"][qb.month_key(qb.month_start_for(now))]["users"]
        self.assertEqual(next(iter(month.values()))["points"], 52.5)
        self.assertEqual((self.weekly_checks, self.monthly_checks), (3, 3))  # leaderboards checked after each quiz
        saved = json.loads((Path(self.tmp.name) / "scores.json").read_text(encoding="utf-8"))
        self.assertTrue(saved["weeks"])

    def test_without_scores_nothing_is_counted(self):
        self.setUp_leaderboard_calls()
        _code, _state, _posts, _played = self.run_loop(scores=None, max_quizzes=2)
        self.assertTrue(all(e is None for e in self.entries))
        self.assertEqual((self.weekly_checks, self.monthly_checks), (0, 0))
        self.assertFalse((Path(self.tmp.name) / "scores.json").exists())

    def test_loop_plays_every_quiz_with_up_to_100_questions_in_order(self):
        code, state, posts, played = self.run_loop(max_quizzes=5)
        self.assertEqual(code, mr.EXIT_OK)
        self.assertEqual([q for q, _ in played], ["Biology", "History", "Tiny Quiz_ows", "Zebra_idm", "Biology"])
        self.assertEqual([len(qs) for _, qs in played], [100, 100, 40, 100, 100])
        self.assertEqual(len(posts), 5)                      # one "what is next" post before each quiz
        self.assertEqual(state["round"], 2)
        self.assertEqual(state["position"], 1)
        self.assertEqual(self.commands_answered, 5)          # commands are answered after every quiz
        biology = [q for name, qs in played if name == "Biology" for q in qs]
        self.assertEqual(len(biology), len(set(biology)))    # no repeat across rounds

    def test_loop_hands_over_when_the_time_budget_is_used_up(self):
        code, _state, _posts, played = self.run_loop(max_minutes=0.001)
        self.assertEqual(code, mr.EXIT_OK)
        self.assertEqual(len(played), 1)                     # at least one quiz, then the hand-over

    def test_loop_gives_up_when_nothing_can_be_posted(self):
        calls = []

        def failing(questions, token, chat_id, quiz_id="quiz", **_):
            calls.append(quiz_id)
            return qb.QuizOutcome(sent=0, failed=len(questions), skipped=0, board=[])

        state = mr.fresh_state()
        with mock.patch.object(qb, "run_quiz", failing), mock.patch.object(qb, "send_text", return_value=True), \
                mock.patch.object(qb, "log_outcome"), mock.patch.object(qb.shutdown_event, "wait", return_value=False):
            code = mr.run_marathon("t", "c", state, count=100, break_seconds=0, persist=False)
        self.assertEqual(code, mr.EXIT_FAILED)
        self.assertEqual(len(calls), mr.MAX_FAILED_IN_A_ROW)
        self.assertEqual(state["position"], 0)               # did not move on

    def test_state_round_trip(self):
        path = Path(self.tmp.name) / "marathon_state.json"
        state = mr.fresh_state()
        state.update(round=4, position=2, order=["A", "B", "C"], queues={"A": ["x"]})
        self.assertTrue(mr.save_state(state, path))
        loaded = mr.load_state(path)
        self.assertEqual((loaded["round"], loaded["position"], loaded["queues"]), (4, 2, {"A": ["x"]}))
        path.write_text("garbage", encoding="utf-8")
        self.assertEqual(mr.load_state(path)["round"], 1)

    def test_marathon_never_touches_the_schedule_sent_or_stats_records(self):
        source = Path(mr.__file__).read_text(encoding="utf-8")
        for name in ("load_schedule", "load_sent", "load_stats", "SENT_FILE", "STATS_FILE", "SCHEDULE_FILE"):
            self.assertNotIn(name, source)


if __name__ == "__main__":
    unittest.main()
