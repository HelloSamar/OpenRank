"""Tests for stopping a running quiz, the progress callback and the tick hook (quiz_bot.run_quiz)."""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import quiz_bot as qb
import test_commands as tc
import test_quiz_bot as tq


class QuizControlTests(tc.CommandCase):
    def setUp(self):
        super().setUp()
        self.make_quiz("Biology_1_Cells", 6)
        qb.QUIZ_ABORT.clear()
        self.addCleanup(qb.QUIZ_ABORT.clear)
        self.addCleanup(setattr, qb, "TICK_HOOK", qb.TICK_HOOK)

    def run_it(self, **kwargs):
        questions = qb.load_quiz("Biology_1_Cells")
        return qb.run_quiz(questions, "tok", "-100", "Biology_1_Cells", **kwargs)

    def texts(self):
        return [m["text"] for m in self.fake.sent]

    def test_a_stop_ends_the_quiz_and_scores_what_was_asked(self):
        self.fake.on_poll = lambda number: qb.QUIZ_ABORT.set() if number == 2 else None
        outcome = self.run_it()
        self.assertEqual(len(self.fake.polls), 2)
        self.assertTrue(outcome.stopped)
        self.assertEqual(outcome.sent, 2)
        self.assertTrue(any("stopped by an admin after 2 of 6" in t for t in self.texts()))
        self.assertTrue(any("Meera" in t for t in self.texts()))                 # results of the 2 questions
        self.assertFalse(qb.QUIZ_ABORT.is_set())                                  # the bot is ready for the next quiz
        notice = next(i for i, t in enumerate(self.texts()) if "stopped by an admin" in t)
        results = next(i for i, t in enumerate(self.texts()) if "Meera" in t)
        self.assertLess(notice, results)

    def test_a_normal_quiz_is_not_reported_as_stopped(self):
        outcome = self.run_it()
        self.assertEqual((outcome.sent, outcome.stopped), (6, False))
        self.assertFalse(any("stopped by an admin" in t for t in self.texts()))

    def test_a_stop_during_the_last_wait_is_not_a_stop(self):
        self.fake.on_poll = lambda number: qb.QUIZ_ABORT.set() if number == 6 else None
        outcome = self.run_it()
        self.assertEqual((outcome.sent, outcome.stopped), (6, False))
        self.assertFalse(qb.QUIZ_ABORT.is_set())

    def test_a_stop_asked_for_before_the_quiz_began_is_ignored(self):
        qb.QUIZ_ABORT.set()
        outcome = self.run_it()
        self.assertEqual((outcome.sent, outcome.stopped), (6, False))

    def test_shutdown_still_stops_everything(self):
        self.fake.on_poll = lambda number: qb.shutdown_event.set() if number == 3 else None
        self.addCleanup(qb.shutdown_event.clear)
        outcome = self.run_it()
        self.assertEqual(outcome.sent, 3)
        self.assertFalse(outcome.stopped)                                         # a shutdown is not an admin's stop

    def test_progress_is_reported_after_every_poll_and_failures_are_harmless(self):
        seen = []

        def progress(polls, collector):
            seen.append(len(polls))
            if len(seen) == 2:
                raise RuntimeError("disk full")

        outcome = self.run_it(progress=progress)
        self.assertEqual(outcome.sent, 6)                                         # the quiz went on
        self.assertEqual(max(seen), 6)
        self.assertGreaterEqual(len(seen), 6)

    def test_the_tick_hook_runs_while_the_collector_waits_and_cannot_break_it(self):
        ticks = []

        def tick():
            ticks.append(1)
            raise RuntimeError("heartbeat server down")

        qb.TICK_HOOK = tick
        with mock.patch.object(qb.AnswerCollector, "wait", tq.REAL_WAIT):          # the sandbox stubs the real one
            collector = qb.AnswerCollector(self.fake, "tok", True, self.tmp / ".offset2")
            collector.wait(0.05)
            quiet = qb.AnswerCollector(self.fake, "tok", False, self.tmp / ".offset3")
            quiet.wait(0.01)
        self.assertGreaterEqual(len(ticks), 2)

    def test_the_real_wait_returns_at_once_after_a_stop(self):
        qb.QUIZ_ABORT.set()
        with mock.patch.object(qb.AnswerCollector, "wait", tq.REAL_WAIT):
            collector = qb.AnswerCollector(self.fake, "tok", True, self.tmp / ".offset2")
            started = qb.time.monotonic()
            collector.wait(30)
        self.assertLess(qb.time.monotonic() - started, 1)

    def test_wait_or_stop_wakes_early(self):
        qb.QUIZ_ABORT.set()
        with mock.patch.object(qb.shutdown_event, "wait") as sleep:
            qb.wait_or_stop(30)
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
