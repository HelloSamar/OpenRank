"""Tests for the two messages posted after the quizzes: tomorrow's schedule and the quiz list."""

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


def entry(quiz_id, when, pick=None):
    return qb.ScheduleEntry(when=when, quiz_id=quiz_id, key=f"{quiz_id}@{when:%Y%m%d%H%M}", pick=pick)


class NextDayMessageTests(unittest.TestCase):
    now = datetime(2026, 11, 2, 12, 30, tzinfo=IST)

    def test_lists_only_tomorrows_quizzes_in_time_order(self):
        schedule = [
            entry("Idioms_idm", datetime(2026, 11, 3, 12, 1, tzinfo=IST), 100),
            entry("One Word_ows", datetime(2026, 11, 3, 12, 0, tzinfo=IST), 100),
            entry("Idioms_idm", datetime(2026, 11, 2, 12, 1, tzinfo=IST), 100),    # today
            entry("Idioms_idm", datetime(2026, 11, 4, 12, 1, tzinfo=IST), 100),    # day after
        ]
        with mock.patch.dict(os.environ, {"OWNER_USERNAME": "samar_owner"}):
            text = qb.build_next_day_message(schedule, self.now)
        self.assertIn("Tomorrow's Quiz Schedule", text)
        self.assertIn("Tue 03 Nov", text)
        self.assertLess(text.index("12:00 PM IST \u2013 One Word"),
                        text.index("12:01 PM IST \u2013 Idioms"))
        self.assertEqual(text.count("Idioms"), 1)
        self.assertIn("100 questions", text)
        self.assertIn('contact <a href="https://t.me/samar_owner">the owner</a>.', text)

    def test_quiz_names_are_escaped_for_html(self):
        schedule = [entry("Q & A <b>_ows", datetime(2026, 11, 3, 12, 0, tzinfo=IST))]
        text = qb.build_next_day_message(schedule, self.now)
        self.assertIn("Q &amp; A &lt;b&gt;", text)

    def test_nothing_scheduled(self):
        with mock.patch.dict(os.environ, {"OWNER_USERNAME": ""}):
            text = qb.build_next_day_message([], self.now)
        self.assertIn("No quiz is scheduled for tomorrow.", text)
        self.assertIn("contact the owner.", text)
        self.assertNotIn("<a ", text)

    def test_utc_time_late_in_the_evening_uses_the_local_date(self):
        now = datetime(2026, 11, 2, 19, 0, tzinfo=timezone.utc)          # 12:30 AM IST on the 3rd
        schedule = [entry("Idioms_idm", datetime(2026, 11, 4, 12, 0, tzinfo=IST))]
        self.assertIn("Wed 04 Nov", qb.build_next_day_message(schedule, now))


class AfterQuizPostTests(ts.SafetyCase):
    def texts(self):
        return self.fake.texts("-100")

    def due(self):
        self.schedule(("ows900", ts.NOW - timedelta(minutes=5)))

    def test_both_messages_follow_a_posted_quiz(self):
        self.due()
        self.run_it()
        joined = [t for t in self.texts() if "Tomorrow's Quiz Schedule" in t or "All Quizzes" in t]
        self.assertEqual(len(joined), 2)
        self.assertIn("contact", joined[0])
        self.assertTrue(all(c["parse_mode"] == "HTML" for c in self.fake.sent
                            if "Quiz Schedule" in c["text"] or "All Quizzes" in c["text"]))
        self.assertIn("3 questions", joined[1])
        self.assertIn("Want more quizzes? Contact", joined[1])

    def test_nothing_extra_when_no_quiz_was_posted(self):
        self.schedule()                         # only the far-future filler entry
        self.run_it()
        self.assertFalse([t for t in self.texts()
                          if "Tomorrow's Quiz Schedule" in t or "All Quizzes" in t])

    def test_each_message_can_be_switched_off(self):
        self.due()
        with mock.patch.object(qb, "POST_NEXT_DAY_SCHEDULE", False):
            self.run_it()
        joined = " ".join(self.texts())
        self.assertNotIn("Tomorrow's Quiz Schedule", joined)
        self.assertIn("All Quizzes", joined)


class PostInfoRunTests(ts.SafetyCase):
    def run_main(self, args):
        env = {"BOT_TOKEN": "tok", "CHAT_ID": "-100", "TEST_CHAT_ID": "-200"}
        with mock.patch.dict(os.environ, env), mock.patch.object(qb.signal, "signal"):
            return qb.main(args)

    def kinds(self, chat):
        return sorted("schedule" if "Quiz Schedule" in t else "list"
                      for t in self.fake.texts(chat)
                      if "Quiz Schedule" in t or "All Quizzes" in t)

    def test_post_info_goes_to_the_group_and_records_nothing(self):
        self.schedule()
        self.assertEqual(self.run_main(["--post-info"]), 0)
        self.assertEqual(self.kinds("-100"), ["list", "schedule"])
        self.assertFalse((self.tmp / "sent.json").exists())

    def test_post_info_with_test_chat_goes_only_to_the_test_chat(self):
        self.schedule()
        self.assertEqual(self.run_main(["--post-info", "--test-chat"]), 0)
        self.assertEqual(self.kinds("-200"), ["list", "schedule"])
        self.assertEqual(self.kinds("-100"), [])

    def test_post_info_dry_run_sends_nothing(self):
        self.schedule()
        self.assertEqual(self.run_main(["--post-info", "--dry-run"]), 0)
        self.assertEqual(self.fake.sent, [])


if __name__ == "__main__":
    unittest.main()
