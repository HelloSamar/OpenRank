"""Tests for the member and daily limits, the free period, the 7:59 reminder, monthly-after-weekly
posting and saving subscriptions.json without overwriting the owner's edits."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import admin_quiz as aq
import plans as pl
import quiz_bot as qb
import test_admin_quiz as ta
import test_groups as tg

HOME, GROUP, CHANNEL, PERSON = -1001111111111, -1002222222222, -1003333333333, 555


def ist(day, hour=12, minute=0, month=12):
    return datetime(2026, month, day, hour, minute, tzinfo=qb.LOCAL_TZ)


class Api:
    def __init__(self, members=50):
        self.members, self.calls = members, []

    def __call__(self, method, payload):
        self.calls.append((method, payload))
        if method == "getChatMemberCount":
            return ta.result(data={"result": self.members})
        return ta.result(data={"result": {"message_id": len(self.calls)}})


class PlansCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.moment = ist(1)
        self.api = Api()
        self.plans = pl.Plans(self.api, HOME, owner=1, now=lambda: self.moment, folder=self.tmp)

    def rows(self):
        return json.loads(self.plans.subscriptions_file.read_text())

    def set_limits(self, **values):
        self.plans.limits_file.write_text(json.dumps(values))


class RegisterTests(PlansCase):
    def test_a_new_chat_gets_seven_days_and_its_id_is_hidden(self):
        row = self.plans.register(GROUP, "supergroup", "Batch")
        self.assertEqual((row["type"], row["start"], row["end"]), ("group", "2026-12-01", "2026-12-07"))
        self.assertEqual((row["questions_per_day"], row["quizzes_per_day"]), (1000, 1000))
        self.assertNotIn(str(GROUP).lstrip("-"), self.plans.subscriptions_file.read_text())
        self.assertEqual(self.plans.chat_ids(), [GROUP])

    def test_registering_again_does_not_start_a_new_period(self):
        self.plans.register(PERSON, "private", "A")
        self.moment = ist(20)
        self.assertEqual(self.plans.register(PERSON, "private", "A")["start"], "2026-12-01")

    def test_the_home_group_and_the_owner_never_end(self):
        self.assertIsNone(self.plans.register(HOME, "supergroup")["end"])
        self.assertIsNone(self.plans.register(1, "private")["end"])

    def test_readable_ids(self):
        self.set_limits(readable_ids=True)
        self.assertEqual(self.plans.register(PERSON, "private")["id"], PERSON)

    def test_a_broken_list_is_never_overwritten_and_stops_nobody(self):
        self.plans.subscriptions_file.write_text("{oops")
        self.assertIsNone(self.plans.register(GROUP, "group"))
        self.assertIsNone(self.plans.refusal(GROUP, "group", questions=10))
        self.assertEqual(self.plans.subscriptions_file.read_text(), "{oops")

    def test_updates_add_private_group_and_channel(self):
        self.plans.note({"message": {"chat": {"id": PERSON, "type": "private", "first_name": "A"}, "text": "hi"}})
        self.plans.note({"channel_post": {"chat": {"id": CHANNEL, "type": "channel", "title": "News"}}})
        self.plans.note({"my_chat_member": {"chat": {"id": GROUP, "type": "group", "title": "G"},
                                            "new_chat_member": {"status": "member"}}})
        self.assertEqual(sorted(row["type"] for row in self.rows().values()), ["channel", "group", "private"])


    def test_hidden_ids_are_always_read_back_correctly(self):
        chats = list(range(1000, 1300)) + [-1009999999999, 999999999]
        for chat_id in chats:
            self.plans.register(chat_id, "private")
        self.assertEqual(sorted(self.plans.chat_ids()), sorted(chats))


    def test_a_persons_username_is_not_stored_but_a_groups_is(self):
        self.plans.note({"message": {"chat": {"id": PERSON, "type": "private", "first_name": "A",
                                              "username": "secretname"}, "text": "hi"}})
        self.plans.note({"message": {"chat": {"id": GROUP, "type": "group", "title": "G",
                                              "username": "publicgroup"}, "text": "hi"}})
        text = self.plans.subscriptions_file.read_text()
        self.assertNotIn("secretname", text)
        self.assertIn("publicgroup", text)


class RefusalTests(PlansCase):
    def test_blocked_the_day_after_the_free_period(self):
        self.assertIsNone(self.plans.refusal(GROUP, "group", questions=10))
        self.moment = ist(7, 23, 59)
        self.assertIsNone(self.plans.refusal(GROUP, "group", questions=10))
        self.moment = ist(8, 0, 1)
        refusal = self.plans.refusal(GROUP, "group", questions=10)
        self.assertIn("ended on 2026-12-07", refusal)
        self.assertIn(f"/contact plan {next(iter(self.rows()))}", refusal)     # the owner can find the row

    def test_blocking_can_be_switched_off(self):
        self.plans.register(GROUP, "group")
        self.set_limits(block_after_free_period=False)
        self.moment = ist(20)
        self.assertIsNone(self.plans.refusal(GROUP, "group", questions=10))

    def test_a_row_added_by_hand_with_a_plain_id_counts(self):
        self.plans.subscriptions_file.write_text(json.dumps({"mine": {"id": GROUP, "end": "2026-11-30"}}))
        self.assertIn("ended", self.plans.refusal(GROUP, "group"))
        self.assertEqual(len(self.rows()), 1)

    def test_member_limits_for_groups_and_channels_only(self):
        self.set_limits(group={"min_members": 10, "max_members": 40}, channel={"min_members": 60})
        self.assertIn("10 to 40 members", self.plans.refusal(GROUP, "group"))
        self.assertIn("60 to 100,000 members", self.plans.refusal(CHANNEL, "channel"))
        self.assertIsNone(self.plans.refusal(PERSON, "private"))

    def test_one_to_one_lakh_by_default(self):
        for members, allowed in ((1, True), (100000, True), (100001, False)):
            self.api.members = members
            self.assertEqual(self.plans.refusal(GROUP, "group") is None, allowed, members)

    def test_a_thousand_questions_a_day_then_again_tomorrow(self):
        for _ in range(10):
            self.assertIsNone(self.plans.refusal(HOME, "group", questions=100))
            self.plans.reserve(HOME, 100)
        self.assertIn("0 of 1,000 questions left", self.plans.refusal(HOME, "group", questions=10))
        self.moment = ist(2)
        self.assertIsNone(self.plans.refusal(HOME, "group", questions=100))

    def test_quiz_count_limit(self):
        self.set_limits(group={"quizzes_per_day": 1})
        self.plans.register(HOME, "group")
        self.plans.reserve(HOME, 10)
        self.assertIn("1 quizzes", self.plans.refusal(HOME, "group", questions=10))

    def test_questions_never_posted_are_given_back(self):
        day = self.plans.reserve(HOME, 100)
        self.plans.settle(HOME, day, 100, 40)
        self.assertEqual(self.plans.used(HOME), {"questions": 40, "quizzes": 1})
        day = self.plans.reserve(HOME, 10)
        self.plans.settle(HOME, day, 10, 0)
        self.assertEqual(self.plans.used(HOME), {"questions": 40, "quizzes": 1})


class ReminderTests(PlansCase):
    def test_due_from_759_for_45_minutes_and_only_once_a_day(self):
        for hour, minute, due in ((7, 58, False), (7, 59, True), (8, 43, True), (8, 44, False)):
            self.moment = ist(1, hour, minute)
            self.assertEqual(self.plans.reminder_due(), due, (hour, minute))
        self.moment = ist(1, 7, 59)
        self.plans.mark_reminded()
        self.assertFalse(self.plans.reminder_due())
        self.moment = ist(2, 7, 59)
        self.assertTrue(self.plans.reminder_due())

    def test_every_stored_chat_gets_it_in_batches(self):
        chats = [HOME, GROUP, CHANNEL] + list(range(1000, 1040))
        for chat_id in chats:
            self.plans.register(chat_id, "private" if chat_id > 0 else "group")
        self.moment = ist(1, 7, 59)
        listener = aq.Listener("T", str(HOME), self.api, aq.AdminMenu(self.api, HOME), None, None,
                               plans=self.plans, sleep=lambda s: None)
        with mock.patch.object(aq, "commit_data"):
            listener.remind()
            self.assertEqual(len(self.api.calls), aq.REMINDER_BATCH)
            while listener.reminders:
                listener.remind()
            listener.remind()
        self.assertEqual(sorted(p["chat_id"] for _m, p in self.api.calls), sorted(chats))
        self.assertIn("10,000+", self.api.calls[0][1]["text"])


class MonthlyAfterWeeklyTests(unittest.TestCase):
    def test_monthly_is_posted_one_minute_after_the_weekly_time(self):
        users = {"a": {"name": "A", "points": 4, "correct": 2, "wrong": 0, "skipped": 0, "seconds": 5,
                       "quizzes": 1}}
        month = qb.month_key(qb.month_start_for(ist(31, 12)))
        for minute, posts in ((0, 0), (1, 1)):
            scores = {"months": {month: {"users": users}}, "monthly_posted": [], "streaks": {}}
            with mock.patch.object(qb, "send_message", return_value=ta.result()) as send, \
                    mock.patch.object(qb, "save_data", return_value=True):
                qb.post_monthly_if_due("T", "-1", scores, ist(31, 19, minute))
            self.assertEqual(send.call_count, posts, minute)

    def test_both_times_are_checked_at_once(self):
        self.assertEqual(qb.leaderboard_minute(ist(27, 19, 0)), "2026-12-27 19:00")     # a Sunday
        self.assertEqual(qb.leaderboard_minute(ist(31, 19, 1)), "2026-12-31 19:01")     # the last day
        self.assertEqual(qb.leaderboard_minute(ist(30, 19, 1)), "")


class NoQuizMissesTheBoardTests(unittest.TestCase):
    """A quiz that finishes after a board is posted must be on the next one."""

    def scores(self):
        return {"weeks": {}, "weekly_posted": [], "months": {}, "monthly_posted": [], "streaks": {}}

    def play(self, scores, uid, name, saved, started=None):
        card = qb.Scorecard(uid, name, 1, 0, 0, 2, 5.0)
        qb.add_to_scores(scores, [card], started or saved, saved)

    def post(self, function, scores, now):
        with mock.patch.object(qb, "send_message", return_value=ta.result()) as send, \
                mock.patch.object(qb, "save_data", return_value=True):
            function("T", "-1", scores, now)
        return send.call_args[0][2] if send.called else ""

    def test_weekly(self):
        scores = self.scores()
        self.play(scores, 1, "Early", ist(27, 18, 59))                          # Sunday, before the post
        self.play(scores, 2, "Crossing", ist(27, 19, 5), started=ist(27, 18, 50))
        self.play(scores, 3, "Late", ist(27, 19, 30))
        first = self.post(qb.post_weekly_if_due, scores, ist(27, 19, 31))       # even if posted late
        self.assertIn("Early", first)
        self.assertNotIn("Crossing", first)
        self.assertNotIn("Late", first)
        self.assertIn("Sun 20 Dec, 7:00 PM to Sun 27 Dec, 7:00 PM", first)
        second = self.post(qb.post_weekly_if_due, scores, datetime(2027, 1, 3, 19, 0, tzinfo=qb.LOCAL_TZ))
        self.assertIn("Crossing", second)
        self.assertIn("Late", second)
        self.assertNotIn("Early", second)

    def test_monthly(self):
        scores = self.scores()
        self.play(scores, 1, "Early", ist(31, 19, 0))
        self.play(scores, 2, "Late", ist(31, 19, 30))
        first = self.post(qb.post_monthly_if_due, scores, ist(31, 19, 31))
        self.assertIn("Early", first)
        self.assertNotIn("Late", first)
        january = datetime(2027, 1, 31, 19, 1, tzinfo=qb.LOCAL_TZ)
        self.assertIn("Late", self.post(qb.post_monthly_if_due, scores, january))

    def test_a_sunday_that_ends_the_month(self):
        moment = datetime(2027, 1, 31, 19, 0, 30, tzinfo=qb.LOCAL_TZ)          # between the two posts
        self.assertEqual(qb.week_start_for(qb.weekly_board_time(moment)).astimezone(qb.LOCAL_TZ).day, 31)
        self.assertEqual(qb.monthly_board_time(moment), moment)

    def test_the_streak_day_is_still_the_day_the_quiz_started(self):
        scores = self.scores()
        self.play(scores, 1, "A", ist(28, 0, 5), started=ist(27, 23, 55))
        self.assertEqual(list(scores["days"]), [qb.day_key(ist(27, 23, 55))])

    def test_the_stored_keys_do_not_change(self):
        scores = self.scores()
        self.play(scores, 1, "A", ist(26, 12))
        self.assertEqual(list(scores["weeks"]), ["2026-12-20T14:30Z"])
        self.assertEqual(list(scores["months"]), ["2026-11-30T14:30Z"])


class LimitsThroughTheBotTests(tg.GroupCase):
    def setUp(self):
        super().setUp()
        self.plans = pl.Plans(self.fake, tg.HOME, now=lambda: self.moment, folder=self.tmp)
        self.listener.plans = self.outside.plans = self.plans

    def test_a_quiz_is_counted(self):
        self.command()
        self.run_quiz_from_menu()
        self.assertEqual(self.plans.used(tg.OTHER), {"questions": 10, "quizzes": 1})

    def test_an_ended_chat_gets_no_menu(self):
        self.command()
        self.moment = self.moment + timedelta(days=8)
        self.command()
        self.assertIn("ended on", self.fake.sent()[-1]["text"])

    def test_the_daily_limit_stops_the_start(self):
        self.command()
        self.plans.reserve(tg.OTHER, 995)
        self.run_quiz_from_menu()
        self.assertEqual(self.fake.polls(tg.OTHER), [])
        self.assertIn("5 of 1,000 questions left", self.fake.sent()[-1]["text"])


class SavingToGitTests(unittest.TestCase):
    """The real git: the owner edits subscriptions.json on GitHub while the bot is running."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        env = mock.patch.dict(os.environ, {"ADMIN_COMMIT_DATA": "1", "GIT_CONFIG_GLOBAL": os.devnull})
        env.start()
        self.addCleanup(env.stop)
        self.git(root, "init", "-q", "--bare", "-b", "main", "remote.git")
        for name in ("owner", "bot"):
            self.git(root, "clone", "-q", "remote.git", name)
            for key, value in (("user.name", name), ("user.email", f"{name}@example.com"),
                               ("init.defaultBranch", "main")):
                self.git(root / name, "config", key, value)
        self.owner, self.bot = root / "owner", root / "bot"
        self.git(self.owner, "checkout", "-q", "-B", "main")
        self.write(self.owner, {"a": {"id": 1, "end": "2026-12-07"}, "b": {"id": 2, "end": "2026-12-07"}})
        self.push("start")
        self.git(self.bot, "pull", "-q", "origin", "main")
        self.git(self.bot, "checkout", "-q", "-B", "main", "origin/main")

    def git(self, folder, *args):
        return subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True, text=True).stdout

    def write(self, folder, rows):
        qb.write_json_atomic(folder / "subscriptions.json", rows)

    def read(self, folder):
        return json.loads((folder / "subscriptions.json").read_text())

    def push(self, message):
        self.git(self.owner, "add", "-A")
        self.git(self.owner, "commit", "-qm", message)
        self.git(self.owner, "push", "-q", "origin", "main")

    def test_the_owners_edit_and_the_bots_new_row_are_both_kept(self):
        self.write(self.owner, {"a": {"id": 1, "end": "2027-12-31"}})          # extended a, deleted b
        self.push("owner edit")
        self.write(self.bot, {**self.read(self.bot), "c": {"id": 3, "end": "2027-01-01"}})
        self.assertTrue(aq.commit_data("save", self.bot))
        self.git(self.owner, "pull", "-q", "origin", "main")
        self.assertEqual(self.read(self.owner), {"a": {"id": 1, "end": "2027-12-31"},
                                                 "c": {"id": 3, "end": "2027-01-01"}})
        self.assertEqual(self.read(self.bot), self.read(self.owner))

    def test_an_edit_arrives_even_when_there_is_nothing_to_save(self):
        self.write(self.owner, {"a": {"id": 1, "end": "2030-01-01"}})
        self.push("owner edit")
        aq.commit_data("save", self.bot, pull=True)
        self.assertEqual(self.read(self.bot)["a"]["end"], "2030-01-01")


if __name__ == "__main__":
    unittest.main()
