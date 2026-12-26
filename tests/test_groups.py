"""Every group and channel is treated like the home group: the menu, quizzes, /mystats.

The real quiz engine and the real quiz threads run against a fake Telegram; only the waiting is skipped.
"""

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import admin_quiz as aq
import open_quiz as oq
import quiz_bot as qb
import test_admin_quiz as ta

HOME, OTHER, ADMIN, MEMBER = -1001111111111, -1002222222222, 101, 7


def ist(hour, minute=0):
    return datetime(2026, 12, 22, hour, minute, tzinfo=qb.LOCAL_TZ)


class FakeBot(ta.FakeApi):
    def __init__(self):
        super().__init__(admins=(ADMIN,))
        self.poll_ids = []

    def __call__(self, method, payload):
        if method == "sendPoll":
            self.calls.append((method, payload))
            self.poll_ids.append(f"p{len(self.calls)}")
            return ta.result(data={"result": {"message_id": len(self.calls), "poll": {"id": self.poll_ids[-1]}}})
        return super().__call__(method, payload)

    def polls(self, chat_id):
        return [p for m, p in self.calls if m == "sendPoll" and str(p["chat_id"]) == str(chat_id)]

    def texts(self, chat_id):
        return [p["text"] for p in self.sent() if str(p["chat_id"]) == str(chat_id)]


def quick_wait(jobs, collector, _seconds):
    """Jobs.wait without the waiting: one person answers, and the other threads get their turn."""
    job = jobs.local.job
    job.collector = collector
    for poll_id in jobs.fake.poll_ids:
        collector._record({"poll_id": poll_id, "user": {"id": MEMBER, "first_name": "Asha"}, "option_ids": [0]})
    jobs._leave()
    jobs._enter(job)


class GroupCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        folder = self.tmp / "quizzes" / "Science"
        folder.mkdir(parents=True)
        (folder / "01_Basics.json").write_text(
            json.dumps([[f"Question {i}?", ["a", "b"], 0] for i in range(12)]), encoding="utf-8")
        self.fake = FakeBot()
        for target, name, value in (
                (qb, "QUIZ_DIR", self.tmp / "quizzes"), (qb, "SCORES_FILE", self.tmp / "scores.json"),
                (qb, "STATS_FILE", self.tmp / "stats.json"), (qb, "ALERTS_FILE", self.tmp / "alerts.json"),
                (qb, "UPDATES_OFFSET_FILE", self.tmp / ".offset"), (oq, "CHATS_DIR", self.tmp / "chats"),
                (oq, "ADMINS_FILE", self.tmp / "admins.json"),
                (qb, "call_telegram", lambda _s, _t, method, payload: self.fake(method, payload)),
                (qb, "owner_alert", mock.MagicMock()), (aq, "commit_data", mock.MagicMock()),
                (oq.Jobs, "wait", quick_wait)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        qb.shutdown_event.clear()

        self.moment = ist(7)
        self.menu = aq.AdminMenu(self.fake, HOME, token_factory=lambda: "home")
        self.menu.wall = lambda: self.moment.timestamp()
        self.listener = aq.Listener(
            "TOKEN", str(HOME), self.fake, self.menu, SimpleNamespace(handle=lambda update: None), None,
            persist=True, now=lambda: self.moment, sleep=lambda s: None)
        self.outside = self.listener.outside = oq.OpenQuiz(self.fake, HOME)
        self.outside.jobs.fake = self.fake
        patcher = mock.patch.object(qb, "WAIT_HOOK", self.outside.jobs.wait)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ----- what happens in Telegram ------------------------------------------------------ #
    def membership(self, old, new, chat_id=OTHER):
        self.listener.route({"update_id": 1, "my_chat_member": {
            "chat": {"id": chat_id, "type": "supergroup", "title": "Second"}, "from": {"id": ADMIN},
            "old_chat_member": {"status": old}, "new_chat_member": {"status": new}}})

    def handle(self, update):
        """What Listener.run does with an update: route it, and start the quiz an admin chose."""
        with mock.patch.object(oq.time, "time", self.moment.timestamp):
            request = self.listener.route(update)
        if request is not None:
            self.listener.start(request)

    def command(self, text="/startOpenRank", user=ADMIN, chat_id=OTHER, chat_type="supergroup"):
        update = ta.command(user, text, chat_id, chat_type, date=self.moment.timestamp())
        update["message"]["chat"]["title"] = "Second"
        self.handle(update)

    def button(self, action, user=ADMIN):
        menu = next(iter(self.outside.menus.values()))
        self.handle(ta.press(f"aq:{menu.menu.token}:{action}", user))

    def run_quiz_from_menu(self, seconds=10):
        for step in ("u:1", "h:1:0", "n:1:0:10", f"t:1:0:10:{seconds}", f"g:1:0:10:{seconds}"):
            self.button(step)
        self.outside.jobs.join()

    def scores(self, chat_id):
        with oq.storage(oq.folder_of(chat_id)):
            return qb.load_scores()


class MembershipTests(GroupCase):
    def test_a_group_that_makes_the_bot_admin_is_registered(self):
        self.membership("left", "administrator")
        self.assertIn("send /startOpenRank here", self.fake.texts(OTHER)[0])
        self.assertNotIn("daily", self.fake.texts(OTHER)[0])
        self.assertEqual(list(oq.groups()), [OTHER])

    def test_a_demoted_or_removed_bot_stops_posting(self):
        for new in ("member", "kicked"):
            self.membership("left", "administrator")
            self.membership("administrator", new)
            self.assertEqual(list(oq.groups()), [])

    def test_private_chats_are_not_groups(self):
        self.command(user=MEMBER, chat_id=MEMBER, chat_type="private")
        self.assertEqual(list(oq.groups()), [])

    def test_the_group_id_is_not_stored_in_plain_text(self):
        self.membership("left", "administrator")
        stored = (oq.folder_of(OTHER) / "scores.json").read_text()
        self.assertNotIn(str(OTHER).lstrip("-"), stored)


class AdminControlTests(GroupCase):
    def test_the_menu_names_the_group_and_has_no_daily_button(self):
        self.command()
        first = self.fake.sent()[-1]
        self.assertIn("Start a quiz \u00B7 Second", first["text"])
        self.assertNotIn("Daily", json.dumps(first["reply_markup"]))

    def test_members_cannot_open_the_menu(self):
        self.command(user=MEMBER)
        self.assertIn("Only the admins", self.fake.sent()[-1]["text"])
        self.assertEqual(list(oq.groups()), [])

    def test_an_admin_quiz_runs_and_repeat_last_survives(self):
        self.command()
        self.run_quiz_from_menu()
        self.assertEqual(len(self.fake.polls(OTHER)), 10)
        self.assertEqual(oq.last_quiz(oq.folder_of(OTHER))["questions"], 10)
        self.command()
        self.assertIn("Repeat last", json.dumps(self.fake.sent()[-1]["reply_markup"]))
        self.assertEqual(list(oq.load_admins().values())[0]["runs"], 1)

    def test_a_command_for_another_bot_is_ignored(self):
        self.outside.menu_args["bot_username"] = "OpenRankBot"
        self.command("/startOpenRank@SomeOtherBot")
        self.assertEqual(self.fake.sent(), [])


class ChannelTests(GroupCase):
    CHANNEL = -1003333333333

    def post(self, text, **extra):
        channel = {"id": self.CHANNEL, "type": "channel", "title": "News"}
        message = {"chat": channel, "sender_chat": channel, "text": text, "date": int(self.moment.timestamp())}
        message.update(extra)
        self.handle({"update_id": 1, "channel_post": message})

    def test_the_command_works_when_posted_in_the_channel(self):
        self.post("/startOpenRank")
        self.assertIn("Choose the subject", self.fake.texts(self.CHANNEL)[-1])
        self.run_quiz_from_menu(60)
        self.assertEqual(len(self.fake.polls(self.CHANNEL)), 10)
        self.assertEqual(self.fake.polls(self.CHANNEL)[0]["open_period"], 60)

    def test_a_subscriber_cannot_use_the_buttons(self):
        self.post("/startOpenRank")
        self.button("u:1", user=MEMBER)
        self.assertIn("Only the admins", self.fake.answers()[-1]["text"])

    def test_stop_works_when_posted_in_the_channel(self):
        self.post("/stopOpenRank")
        self.assertEqual(self.fake.texts(self.CHANNEL), ["No quiz is running there."])

    def test_the_copy_in_a_linked_discussion_group_is_ignored(self):
        update = ta.command(777000, "/startOpenRank", OTHER, "supergroup", date=self.moment.timestamp(),
                            is_automatic_forward=True)
        self.handle(update)
        self.assertEqual(self.fake.sent(), [])

    def test_other_posts_and_commands_in_a_channel_are_ignored(self):
        for text in ("hello", "/quiz", "/mystats"):
            self.post(text)
        self.assertEqual(self.fake.sent(), [])


class PrivateStatsTests(GroupCase):
    def test_mystats_adds_up_every_chat(self):
        self.command()
        self.run_quiz_from_menu()
        self.command(chat_id=HOME)
        for step in ("u:1", "h:1:0", "n:1:0:10", "t:1:0:10:10", "g:1:0:10:10"):
            self.handle(ta.press(f"aq:{self.menu.menu.token}:{step}", ADMIN))
        self.outside.jobs.join()
        text = oq.my_stats_text(MEMBER, now=ist(9))
        self.assertEqual(text.count("Your OpenRank stats"), 1)
        self.assertIn("Quizzes played: 2", text)


if __name__ == "__main__":
    unittest.main()
