"""Regression tests for quiz_bot.py (no network, no real Telegram calls).

Run with:  python -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import quiz_bot as qb

REPO = Path(__file__).resolve().parent.parent
# SandboxCase replaces these to avoid waiting; a few tests need the real ones.
REAL_WAIT = qb.AnswerCollector.wait
REAL_SLEEP = time.sleep


class FakeResponse:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status
        self.text = json.dumps(data)

    def json(self):
        return self._data


class FakeTelegram:
    """Stands in for requests.Session: records messages, answers every poll correctly."""

    def __init__(self):
        self.messages, self.polls, self.delivered = [], [], 0

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, timeout=None):
        method = url.rsplit("/", 1)[-1]
        if method == "sendPoll":
            self.polls.append(json)
            poll_id = str(len(self.polls))
            return FakeResponse({"ok": True, "result": {"poll": {"id": poll_id}}})
        if method == "sendMessage":
            self.messages.append(json["text"])
            return FakeResponse({"ok": True, "result": {}})
        if method == "getUpdates":
            updates = []
            while self.delivered < len(self.polls):
                poll = self.polls[self.delivered]
                self.delivered += 1
                updates.append({
                    "update_id": 100 + self.delivered,
                    "poll_answer": {"poll_id": str(self.delivered),
                                    "user": {"id": 7, "first_name": "Asha"},
                                    "option_ids": [poll["correct_option_id"]]},
                })
            return FakeResponse({"ok": True, "result": updates})
        return FakeResponse({"ok": False, "description": "unknown"}, 404)


class SandboxCase(unittest.TestCase):
    """Runs the bot against a temporary directory with the waiting removed."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "quizzes").mkdir()
        self.patches = [
            mock.patch.object(qb, "QUIZ_DIR", self.tmp / "quizzes"),
            mock.patch.object(qb, "SCORES_FILE", self.tmp / "scores.json"),
            mock.patch.object(qb, "STATS_FILE", self.tmp / "stats.json"),
            mock.patch.object(qb, "ALERTS_FILE", self.tmp / "alerts.json"),
            mock.patch.object(qb, "UPDATES_OFFSET_FILE", self.tmp / ".offset"),
            mock.patch.object(qb.time, "sleep", lambda *_: None),
            mock.patch.object(qb.AnswerCollector, "wait",
                              lambda self, seconds: self._read_once(1)),
        ]
        for p in self.patches:
            p.start()
        qb.shutdown_event.clear()

    def tearDown(self):
        qb.shutdown_event.clear()
        for p in self.patches:
            p.stop()

    def write(self, name, data):
        (self.tmp / name).parent.mkdir(parents=True, exist_ok=True)
        (self.tmp / name).write_text(json.dumps(data), encoding="utf-8")

    def make_quiz(self, quiz_id="ows900", count=3):
        self.write(f"quizzes/{quiz_id}.json",
                   [[f"Question number {i}?", ["a", "b", "c"], i % 3] for i in range(count)])


class WeeklyTests(unittest.TestCase):
    def test_week_users_empty_and_present(self):
        start = qb.week_start_for(datetime(2026, 10, 20, tzinfo=timezone.utc))
        scores = {"weeks": {}, "weekly_posted": []}
        self.assertEqual(qb.week_users(scores, start), {})
        scores["weeks"][qb.week_key(start)] = {"users": {"1": {"name": "A"}}}
        self.assertEqual(qb.week_users(scores, start), {"1": {"name": "A"}})

    def test_post_weekly_if_due_posts_once(self):
        now = datetime(2026, 10, 25, 13, 45, tzinfo=timezone.utc)  # Sun 19:15 IST
        start = qb.week_start_for(now)
        scores = {"weeks": {qb.week_key(start): {"users": {
            "1": {"name": "Asha", "points": 4, "correct": 2, "wrong": 0,
                  "skipped": 0, "seconds": 10, "quizzes": 1}}}},
            "weekly_posted": []}
        sent = []
        def fake_send(*args, **kwargs):
            sent.append(args[2])
            return qb.TelegramResult(ok=True, data={"result": {"message_id": 5}}, status=200)

        with mock.patch.object(qb, "send_message", fake_send), \
                mock.patch.object(qb, "save_data", lambda *a, **k: True):
            self.assertTrue(qb.post_weekly_if_due("t", "c", scores, now))
            self.assertTrue(qb.post_weekly_if_due("t", "c", scores, now))
        self.assertEqual(len(sent), 1)
        self.assertIn("Weekly Leaderboard", sent[0])
        self.assertEqual(scores["weekly_posted"], [qb.week_key(start)])

    def test_post_weekly_not_due_midweek(self):
        now = datetime(2026, 10, 21, 6, 30, tzinfo=timezone.utc)
        scores = {"weeks": {}, "weekly_posted": []}
        with mock.patch.object(qb, "send_text", side_effect=AssertionError):
            self.assertTrue(qb.post_weekly_if_due("t", "c", scores, now))


class RepoDataTests(unittest.TestCase):
    def test_every_quiz_file_of_the_repository_is_valid(self):
        ids = qb.quiz_ids()
        self.assertTrue(ids)
        for quiz_id in ids:
            valid, skipped = qb.filter_valid(qb.load_quiz(quiz_id))
            self.assertTrue(valid, quiz_id)
            self.assertEqual(skipped, 0, quiz_id)


class RunQuizTests(SandboxCase):


    def test_intro_not_sent_for_empty_quiz(self):
        self.write("quizzes/ows902.json", [])
        fake = FakeTelegram()
        with mock.patch.object(qb.requests, "Session", fake):
            outcome = qb.run_quiz([], "tok", "-100", "ows902")
        self.assertEqual(outcome.sent, 0)
        self.assertEqual(fake.messages, [])

    def test_atomic_write_cleans_temp_file_on_error(self):
        target = self.tmp / "x.json"
        with self.assertRaises(TypeError):
            qb.write_json_atomic(target, {"bad": object()})
        self.assertEqual([p.name for p in self.tmp.glob(".tmp-*")], [])


class QuizNameTests(SandboxCase):
    """Quiz files are named 'Quiz Name_ows.json': the name, then the prefix after the underscore."""

    def test_names_may_have_spaces_and_special_characters(self):
        good = ["Synonyms Set 1_ows", "One\u2011Word-Substitutions_ows", "A & B (Set 2) 50%!_idm",
                "\u0939\u093f\u0902\u0926\u0940_ows", "O'Neil's quiz #3, part [1]_mth",
                "ows000", "x"]
        for quiz_id in good:
            self.assertTrue(qb.valid_quiz_id(quiz_id), quiz_id)

    def test_unsafe_or_broken_ids_are_refused(self):
        bad = ["", "../schedule", "a/../b", "a//b", "/a", "a/", "a/.hidden", ".hidden/a", "a\\b", " lead", "trail ",
               "a/ b", "a /b", "line\nbreak", "tab\there", "x" * 151, None, 5]
        for quiz_id in bad:
            self.assertFalse(qb.valid_quiz_id(quiz_id), repr(quiz_id))
        for quiz_id in ("../schedule", "a//b", "a\\b", "line\nbreak"):
            with self.assertRaises(ValueError):
                qb.load_quiz(quiz_id)

    def test_folder_paths_are_valid_ids(self):
        for quiz_id in ("ows900", "General Studies/Biology/01_Cell", "English Vocabulary/One Word Substitutions/02_A&B",
                        "a/b", "x" * 150):
            self.assertTrue(qb.valid_quiz_id(quiz_id), quiz_id)


class ShutdownTests(SandboxCase):
    def test_disabled_collector_wakes_on_shutdown(self):
        collector = qb.AnswerCollector(mock.Mock(), "tok", False, self.tmp / ".offset")
        threading.Timer(0.2, qb.shutdown_event.set).start()
        started = time.monotonic()
        with mock.patch.object(qb.AnswerCollector, "wait", REAL_WAIT), \
                mock.patch.object(qb.time, "sleep", REAL_SLEEP):
            collector.wait(10)
        self.assertLess(time.monotonic() - started, 2)

    def test_long_poll_is_short_enough_for_github_cancel(self):
        self.assertLessEqual(qb.MAX_LONG_POLL, 5)

    def test_quiz_id_with_trailing_newline_rejected(self):
        with self.assertRaises(ValueError):
            qb.load_quiz("ows000\n")


if __name__ == "__main__":
    unittest.main()
