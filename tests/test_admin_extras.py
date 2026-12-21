"""Tests for /stopOpenRank, Repeat last, crash recovery, heartbeat, preflight and the quiz-file checker."""

import json
import os
import signal
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import admin_quiz as aq
import check_quizzes as cq
import quiz_bot as qb
import responder
import test_admin_quiz as ta
import test_commands as tc
from test_admin_quiz import ADMIN, BIO, COMBINED, GENETICS, GROUP, MEMBER, OWNER, command, press

NOW_UTC = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)


class RepeatLastTests(unittest.TestCase):
    LAST = {"quiz_id": "General Studies/Biology/02_Genetics", "name": "Biology \u2013 Chapter 2: Genetics",
            "questions": 50, "timer": 15}

    def open(self, last):
        menu, api, clock = ta.make_menu()
        menu.last = last
        menu.handle(command())
        return menu, api

    def test_no_button_until_a_quiz_was_started(self):
        menu, api = self.open(None)
        self.assertEqual(ta.names(api.sent()[0]["reply_markup"], "r"), [])

    def test_the_button_names_the_last_quiz_and_leads_to_the_summary(self):
        menu, api = self.open(dict(self.LAST))
        first_row = api.sent()[0]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(first_row[0]["text"],
                         "\U0001F501 Repeat last: Biology \u2013 Chapter 2: Genetics \u00B7 50 Q \u00B7 15 s")
        self.assertIsNone(menu.handle(press("aq:tok1:r")))
        self.assertIn("50 questions \u00B7 15 s each", api.edits()[-1]["text"])          # asks to confirm, no auto start
        request = menu.handle(press(f"aq:tok1:g:{BIO}:{GENETICS}:50:15"))
        self.assertEqual((request.quiz_id, request.questions, request.timer),
                         ("General Studies/Biology/02_Genetics", 50, 15))

    def test_the_combined_quiz_can_be_repeated_too(self):
        last = {"quiz_id": qb.combined_id("General Studies/Biology"), "name": "Biology \u2013 All chapters combined",
                "questions": 100, "timer": 20}
        menu, api = self.open(last)
        menu.handle(press("aq:tok1:r"))
        self.assertIn("100 questions \u00B7 20 s each", api.edits()[-1]["text"])
        request = menu.handle(press(f"aq:tok1:g:{BIO}:{COMBINED}:100:20"))
        self.assertEqual(request.quiz_id, "General Studies/Biology/00_All chapters combined")

    def test_a_changed_or_missing_quiz_is_refused_not_guessed(self):
        for last in (dict(self.LAST, quiz_id="Gone/01_Chapter"),            # the file no longer exists
                     dict(self.LAST, questions=100),                       # Genetics has only 80 questions now
                     dict(self.LAST, timer=7)):                            # that time is no longer offered
            with self.subTest(last=last):
                menu, api = self.open(last)
                self.assertIsNone(menu.handle(press("aq:tok1:r")))
                self.assertIn("does not work", api.answers()[-1]["text"])
                self.assertIsNotNone(menu.menu)

    def test_back_from_the_summary_returns_to_the_time_choice(self):
        menu, api = self.open(None)
        for data in (f"aq:tok1:u:{BIO}", f"aq:tok1:h:{BIO}:1", f"aq:tok1:n:{BIO}:1:50", f"aq:tok1:t:{BIO}:1:50:15"):
            menu.handle(press(data))
        back = [b["callback_data"] for b in ta.buttons(api.edits()[-1]["reply_markup"])]
        self.assertIn(f"aq:tok1:n:{BIO}:1:50", back)
        menu.handle(press(back[-2]))
        self.assertIn("How much time", api.edits()[-1]["text"])


class StopCommandTests(unittest.TestCase):
    def make(self):
        stops = []
        menu, api, clock = ta.make_menu()
        menu.stop_callback = lambda: stops.append(1)
        return menu, api, stops

    def test_an_admin_stops_the_running_quiz(self):
        menu, api, stops = self.make()
        menu.handle(command(text="/stopOpenRank"), busy="Biology")
        self.assertEqual(stops, [1])
        self.assertIn("Stopping Biology", api.sent()[-1]["text"])

    def test_nothing_to_stop(self):
        menu, api, stops = self.make()
        menu.handle(command(text="/stopOpenRank"), busy=None)
        self.assertEqual(stops, [])
        self.assertIn("No quiz is running", api.sent()[-1]["text"])

    def test_only_admins_can_stop(self):
        menu, api, stops = self.make()
        menu.handle(command(MEMBER, text="/stopOpenRank"), busy="Biology")
        self.assertEqual(stops, [])
        self.assertIn("Only the admins", api.sent()[-1]["text"])

    def test_the_owner_can_stop_and_other_bots_commands_are_ignored(self):
        menu, api, stops = self.make()
        menu.bot_username = "myquizbot"
        menu.handle(command(OWNER, text="/stopOpenRank@myquizbot"), busy="Polity")
        self.assertEqual(stops, [1])
        self.assertFalse(menu.handles(command(text="/stopOpenRank@OtherBot")))
        self.assertTrue(menu.handles(command(text="/STOPOPENRANK")))

    def test_the_busy_message_tells_how_to_stop(self):
        menu, api, stops = self.make()
        menu.handle(command(), busy="Biology")
        self.assertIn("/stopOpenRank", api.sent()[-1]["text"])


def make_collector(answers):
    """A collector that holds {poll_id: {user_id: (name, option_ids, seconds_after_poll_was_sent)}}."""
    collector = qb.AnswerCollector(None, "", True, Path(os.devnull))
    collector.answers = {poll_id: {uid: (name, opts, 100.0 + secs) for uid, (name, opts, secs) in users.items()}
                         for poll_id, users in answers.items()}
    return collector


def make_polls(count=3):
    return [qb.SentPoll(poll_id=f"p{i}", question=f"Question {i}?", correct_index=1, correct_text="b",
                        sent_at=100.0, qid=f"qid{i}") for i in range(1, count + 1)]


class ProgressStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = aq.ProgressStore(Path(self.tmp.name) / "progress.json")

    def test_round_trip_keeps_who_answered_what_and_how_fast(self):
        polls = make_polls()
        collector = make_collector({"p1": {7: ("Meera", [1], 4.5), 8: ("Ravi", [0], 9.0)}, "p2": {7: ("Meera", [1], 3.0)}})
        self.store.save({"title": "Biology"}, polls, collector)
        data = self.store.load()
        self.assertEqual(data["meta"], {"title": "Biology"})
        rebuilt_polls, rebuilt = aq.rebuild(data)
        self.assertEqual([(p.poll_id, p.question, p.correct_index, p.qid) for p in rebuilt_polls],
                         [(p.poll_id, p.question, p.correct_index, p.qid) for p in polls])
        self.assertEqual(rebuilt.answers["p1"][7], ("Meera", [1], 4.5))
        self.assertEqual(rebuilt.answers["p1"][8], ("Ravi", [0], 9.0))
        self.assertTrue(rebuilt.enabled)

    def test_unreadable_or_foreign_files_are_ignored(self):
        self.assertIsNone(self.store.load())
        for text in ("not json", "[]", json.dumps({"version": 2}), json.dumps({"version": 1, "meta": {}})):
            self.store.path.write_text(text, encoding="utf-8")
            self.assertIsNone(self.store.load(), text)

    def test_clear(self):
        self.store.save({}, make_polls(1), make_collector({}))
        self.store.clear()
        self.assertFalse(self.store.path.exists())
        self.store.clear()                                                       # clearing twice is fine


class RecoveryTests(tc.CommandCase):
    """A quiz was running when the bot stopped: its questions are scored and the results are posted."""

    def setUp(self):
        super().setUp()
        self.store = aq.ProgressStore(self.tmp / "progress.json")
        self.api = ta.FakeApi()
        self.batches = []
        self.menu = aq.AdminMenu(self.api, GROUP, OWNER, catalog=lambda: ta.ROWS, wall=lambda: ta.NOW)

        def fetch(offset, seconds):
            return (200, self.batches.pop(0)) if self.batches else (200, [])

        self.listener = aq.Listener("tok", str(GROUP), self.api, self.menu, SimpleNamespace(handle=lambda u: None),
                                    fetch, persist=True, store=self.store, session=self.fake)

    def snapshot(self, hours_ago=0.1, persist=True, polls=3):
        started = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat(timespec="seconds")
        meta = {"quiz_id": "Biology_1_Cells", "name": "Biology \u2013 Chapter 1: Cells", "title": "Biology",
                "timer": 15, "chat_id": str(GROUP), "persist": persist, "started": started, "user_name": "Asha"}
        answers = {"p1": {7: ("Meera", [1], 4.0), 8: ("Ravi", [0], 9.0)}, "p2": {7: ("Meera", [1], 5.0)}}
        self.store.save(meta, make_polls(polls), make_collector(answers))

    def texts(self):
        return [m["text"] for m in self.fake.sent] + [p["text"] for p in self.api.sent()]

    def test_the_interrupted_quiz_is_scored_and_its_results_posted(self):
        self.snapshot()
        self.listener.recover()
        texts = self.texts()
        self.assertTrue(any("restarted during \u201cBiology\u201d" in t and "3 questions" in t for t in texts))
        self.assertTrue(any("Meera" in t for t in texts))                              # the results message
        scores = json.loads(qb.SCORES_FILE.read_text(encoding="utf-8"))
        names = [user["name"] for week in scores["weeks"].values() for user in week["users"].values()]
        self.assertIn("Meera", names)
        self.assertIn("Ravi", names)
        self.assertTrue(json.loads(qb.STATS_FILE.read_text(encoding="utf-8"))["questions"])
        self.assertFalse(self.store.path.exists())                                     # not recovered twice

    def test_answers_given_while_the_bot_was_down_are_counted_other_updates_are_kept(self):
        self.snapshot()
        late = {"update_id": 5, "poll_answer": {"poll_id": "p3", "user": {"id": 9, "first_name": "Late"},
                                                "option_ids": [1]}}
        other_quiz = {"update_id": 6, "poll_answer": {"poll_id": "someone-elses", "user": {"id": 10,
                                                                                          "first_name": "Nope"},
                                                      "option_ids": [1]}}
        message = ta.with_id(command(), 7)
        self.batches = [[late, other_quiz, message]]
        self.listener.recover()
        self.assertTrue(any("Late" in t for t in self.texts()))
        self.assertFalse(any("Nope" in t for t in self.texts()))
        self.assertEqual([u["update_id"] for u in self.listener.backlog], [7])           # handled later as usual
        self.assertEqual(self.listener.offset, 8)

    def test_an_old_or_empty_snapshot_is_dropped_without_scoring(self):
        self.snapshot(hours_ago=aq.RECOVERY_MAX_HOURS + 1)
        self.listener.recover()
        self.assertFalse(self.store.path.exists())
        self.assertFalse(qb.SCORES_FILE.exists())
        self.snapshot(polls=0)
        self.listener.recover()
        self.assertFalse(self.store.path.exists())
        self.assertEqual(self.texts(), [])

    def test_test_chat_quizzes_are_never_scored(self):
        self.snapshot(persist=False)                                 # a quiz that ran in the test chat
        self.listener.recover()
        self.assertFalse(qb.SCORES_FILE.exists())
        self.assertFalse(self.store.path.exists())                   # simply forgotten
        self.snapshot()                                              # a real quiz, but this bot runs in test mode
        quiet = aq.Listener("tok", str(GROUP), self.api, self.menu, None, lambda o, s: (200, []), persist=False,
                            store=self.store, session=self.fake)
        quiet.recover()
        self.assertFalse(qb.SCORES_FILE.exists())
        self.assertTrue(self.store.path.exists())                    # left for the real bot

    def test_run_recovers_first_then_listens_and_handles_what_was_waiting(self):
        self.snapshot()
        self.batches = [[ta.with_id(command(), 7)]]
        ticks = iter(range(0, 10 ** 6))
        self.listener.clock = lambda: float(next(ticks))
        self.listener.max_seconds = 120
        self.listener.run()
        self.assertFalse(self.store.path.exists())
        self.assertTrue(any("restarted during" in t for t in self.texts()))
        self.assertIsNotNone(self.menu.menu)                      # the waiting /startOpenRank was answered

    def test_progress_is_saved_while_a_quiz_runs_and_removed_when_it_is_scored(self):
        self.make_quiz("General Studies/Biology/01_Cells", 3)
        seen = []

        def fake_run_quiz(questions, token, chat_id, quiz_id="quiz", progress=None, **kwargs):
            polls = make_polls(2)
            collector = make_collector({"p1": {7: ("Meera", [1], 3.0)}})
            progress(polls, collector)
            seen.append(self.store.load())
            return qb.QuizOutcome(sent=2, failed=0, skipped=0, board=[], stats={}, stopped=True)

        request = aq.StartRequest("General Studies/Biology/01_Cells", "Biology \u2013 Chapter 1: Cells", 15, 3, ADMIN,
                                  "Asha", GROUP, 1)
        with mock.patch.object(qb, "run_quiz", fake_run_quiz), mock.patch.object(qb, "log_outcome"), \
                mock.patch.object(qb, "post_weekly_if_due"), mock.patch.object(qb, "post_monthly_if_due"):
            self.listener.last_path = self.tmp / "last.json"
            self.listener.start(request)
        self.assertEqual(seen[0]["meta"]["quiz_id"], "General Studies/Biology/01_Cells")
        self.assertEqual(len(seen[0]["polls"]), 2)
        self.assertFalse(self.store.path.exists())
        self.assertEqual(self.menu.last, {"quiz_id": "General Studies/Biology/01_Cells",
                                          "name": "Biology \u2013 Chapter 1: Cells",
                                          "questions": 3, "timer": 15})
        self.assertEqual(json.loads((self.tmp / "last.json").read_text()), self.menu.last)


class EndToEndExtraTests(tc.CommandCase):
    """The real quiz code against the fake Telegram: stopping a quiz, and recovering a real snapshot."""

    def setUp(self):
        super().setUp()
        self.fake = ta.AdminFake({ADMIN})
        for patch in self.patches[-2:-1]:                 # replace the base class's fake Telegram with ours
            patch.stop()
        session = mock.patch.object(qb.requests, "Session", self.fake)
        session.start()
        self.addCleanup(session.stop)
        self.make_quiz("General Studies/Biology/01_Cells", 6)         # Biology: 00 (combined) and 01 (6 questions)
        tree = aq.build_tree(aq.default_catalog())
        self.bio = next(i for i, node in tree.items() if node["name"] == "Biology")
        api = lambda method, payload: qb.call_telegram(self.fake, "tok", method, payload)          # noqa: E731
        self.menu = aq.AdminMenu(api, GROUP, OWNER, wall=lambda: ta.NOW, token_factory=lambda: "tok1",
                                 stop_callback=qb.QUIZ_ABORT.set)
        self.replier = responder.Responder(api, qb.quiz_list_text, OWNER)
        self.store = aq.ProgressStore(self.tmp / "progress.json")
        ticks = iter(range(0, 10 ** 9))
        self.listener = aq.Listener("tok", str(GROUP), api, self.menu, self.replier, aq.real_fetch(self.fake, "tok"),
                                    persist=True, strategy="random", poll_seconds=1, sleep=lambda s: None,
                                    max_minutes=3, clock=lambda: float(next(ticks)), store=self.store,
                                    session=self.fake)                      # the clock ends a stuck test
        original = self.listener.start

        def start_then_stop(request):
            original(request)
            self.listener.stop_reason = "test"

        self.listener.start = start_then_stop
        self.addCleanup(qb.QUIZ_ABORT.clear)

    def queue(self, update):
        self.fake.add(ta.with_id(update, self.fake.new_id()))

    def texts_to(self, chat_id):
        return [m["text"] for m in self.fake.sent if str(m["chat_id"]) == str(chat_id)]

    def walk(self, count, timer=15):
        self.queue(command(ADMIN))
        self.queue(press(f"aq:tok1:u:{self.bio}"))
        self.queue(press(f"aq:tok1:h:{self.bio}:1"))                       # 01 (00 is the combined one)
        self.queue(press(f"aq:tok1:n:{self.bio}:1:{count}"))
        self.queue(press(f"aq:tok1:t:{self.bio}:1:{count}:{timer}"))
        self.queue(press(f"aq:tok1:g:{self.bio}:1:{count}:{timer}"))

    def test_an_admin_stops_the_quiz_and_the_bot_carries_on(self):
        self.walk(6)

        def during_the_quiz(number):
            if number == 1:
                self.queue(command(ADMIN, text="/stopOpenRank"))
                self.queue(command(MEMBER, text="/stopOpenRank"))

        self.fake.on_poll = during_the_quiz
        with mock.patch.object(qb, "post_weekly_if_due"), mock.patch.object(qb, "post_monthly_if_due"):
            self.assertEqual(self.listener.run(), aq.EXIT_OK)
        texts = self.texts_to(GROUP)
        self.assertLess(len(self.fake.polls), 6)                                   # stopped before the last question
        self.assertTrue(any("Stopping" in t for t in texts))                       # the admin was told
        self.assertTrue(any("Only the admins" in t for t in texts))                # the member was refused
        self.assertTrue(any("stopped by an admin after" in t for t in texts))
        self.assertTrue(any("Meera" in t for t in texts))                          # results of what was asked
        self.assertFalse(qb.QUIZ_ABORT.is_set())
        self.assertFalse(self.store.path.exists())                                 # scored, nothing left to recover
        scores = json.loads(qb.SCORES_FILE.read_text(encoding="utf-8"))
        self.assertTrue(scores["weeks"])

    def test_a_snapshot_taken_during_a_real_quiz_is_enough_to_recover_it(self):
        saved = self.tmp / "snapshot-at-poll-3.json"
        original = self.listener._progress

        def keep_copy(polls, collector):
            original(polls, collector)
            if len(polls) == 3 and not saved.exists():
                saved.write_bytes(self.store.path.read_bytes())

        self.listener._progress = keep_copy
        self.walk(6)
        with mock.patch.object(qb, "post_weekly_if_due"), mock.patch.object(qb, "post_monthly_if_due"):
            self.listener.run()
        self.assertEqual(len(self.fake.polls), 6)
        self.assertTrue(saved.exists())

        # "the bot died after the 3rd question": a new bot finds only that snapshot
        qb.SCORES_FILE.unlink()
        self.fake.sent.clear()
        self.store.path.write_bytes(saved.read_bytes())
        fresh = aq.Listener("tok", str(GROUP), self.listener.api, self.menu, self.replier, lambda o, s: (200, []),
                            persist=True, store=self.store, session=self.fake)
        with mock.patch.object(qb, "post_weekly_if_due"), mock.patch.object(qb, "post_monthly_if_due"):
            fresh.recover()
        texts = self.texts_to(GROUP)
        self.assertTrue(any("restarted during" in t and "3 questions" in t for t in texts))
        self.assertTrue(any("Meera" in t for t in texts))
        scores = json.loads(qb.SCORES_FILE.read_text(encoding="utf-8"))
        self.assertTrue(any(u["name"] == "Meera" for w in scores["weeks"].values() for u in w["users"].values()))
        self.assertFalse(self.store.path.exists())


class CommandLineTests(tc.CommandCase):
    """main(): the wiring from the environment to a running bot."""

    def setUp(self):
        super().setUp()
        self.fake = ta.AdminFake({ADMIN})
        for patch in self.patches[-2:-1]:                 # replace the base class's fake Telegram with ours
            patch.stop()
        session = mock.patch.object(qb.requests, "Session", self.fake)
        session.start()
        self.addCleanup(session.stop)
        self.make_quiz("General Studies/Biology/01_Cells", 30)
        env = {"BOT_TOKEN": "123:abc", "CHAT_ID": str(GROUP), "SCORES_SALT": "s",
               "HEARTBEAT_URL": "", "GITHUB_ACTIONS": "true", "ADMIN_BOT_HOURS": ""}
        saved = {name: os.environ.get(name) for name in env}           # put back only what this test changes
        os.environ.update(env)

        def restore():
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

        self.addCleanup(restore)
        for number in (signal.SIGINT, signal.SIGTERM):                 # main() installs its own handlers
            self.addCleanup(signal.signal, number, signal.getsignal(number))
        self.addCleanup(qb.logger.setLevel, qb.logger.level)
        for name, value in (("PROGRESS_FILE", self.tmp / "progress.json"), ("LAST_FILE", self.tmp / "last.json")):
            p = mock.patch.object(aq, name, value)
            p.start()
            self.addCleanup(p.stop)
        qb.shutdown_event.clear()
        self.addCleanup(qb.shutdown_event.clear)

    def test_preflight_reports_ready_for_a_healthy_setup(self):
        with mock.patch("builtins.print") as shown, mock.patch.object(cq, "check", return_value=[]):
            code = aq.main(["--preflight"])
        output = "\n".join(str(call.args[0]) for call in shown.call_args_list if call.args)
        self.assertIn("READY", output)
        self.assertNotIn("NOT READY", output, output)
        self.assertEqual(code, aq.EXIT_OK)

    def test_preflight_without_credentials_is_a_configuration_error(self):
        with mock.patch.dict(os.environ, {"BOT_TOKEN": ""}):
            self.assertEqual(aq.main(["--preflight"]), aq.EXIT_CONFIG)

    def test_the_bot_starts_listens_and_stops_after_its_time(self):
        self.fake.add({"update_id": 3, **command(ADMIN)})
        self.fake.updates[-1]["update_id"] = self.fake.new_id()
        started = qb.time.monotonic()
        self.assertEqual(aq.main(["--max-minutes", "0.003"]), aq.EXIT_OK)           # about 0.2 seconds
        self.assertLess(qb.time.monotonic() - started, 20)
        self.assertTrue(any("Choose the subject" in m.get("text", "") for m in self.fake.sent))   # the menu was posted
        self.assertIsNone(qb.UPDATE_HOOK)
        self.assertIsNone(qb.TICK_HOOK)


class HeartbeatTests(unittest.TestCase):
    def test_pings_only_while_the_bot_is_active(self):
        now = {"t": 1000.0}
        alive = {"t": 1000.0}
        pings = []
        beat = aq.Heartbeat("https://hc.example/abc", lambda: alive["t"], stale=180, clock=lambda: now["t"],
                            ping=pings.append)
        self.assertTrue(beat.beat())
        now["t"] += 100
        self.assertTrue(beat.beat())                          # silent for 100 s: still fine
        now["t"] += 200
        self.assertFalse(beat.beat())                         # silent for 300 s: stuck, so no ping (a watcher alerts)
        alive["t"] = now["t"]
        self.assertTrue(beat.beat())
        self.assertEqual(pings, ["https://hc.example/abc"] * 3)

    def test_a_failing_ping_is_harmless_and_logged_once(self):
        def failing(url):
            raise OSError("no network")

        beat = aq.Heartbeat("https://hc.example/abc", lambda: 0.0, clock=lambda: 0.0, ping=failing)
        with self.assertLogs("quiz_bot", level="WARNING") as logs:
            self.assertFalse(beat.beat())
            self.assertFalse(beat.beat())
        self.assertEqual(len(logs.output), 1)

    def test_the_thread_beats_and_stops(self):
        pings = []
        beat = aq.Heartbeat("https://hc.example/abc", lambda: 0.0, interval=0.01, clock=lambda: 0.0, ping=pings.append)
        beat.start()
        deadline = qb.time.monotonic() + 3
        while len(pings) < 3 and qb.time.monotonic() < deadline:
            qb.time.sleep(0.01)
        beat.stop()
        beat.join(2)
        self.assertGreaterEqual(len(pings), 3)
        self.assertFalse(beat.is_alive())


class PreflightApi:
    """Answers getMe / getChat / getChatMember / getWebhookInfo / getUpdates from a table."""

    def __init__(self, **overrides):
        self.table = {
            "getMe": (True, {"id": 42, "username": "OpenRankBot", "can_read_all_group_messages": False}, 200),
            "getChat": (True, {"id": GROUP, "title": "OpenRank", "type": "supergroup"}, 200),
            "getChatMember": (True, {"status": "administrator"}, 200),
            "getWebhookInfo": (True, {"url": ""}, 200),
            "getUpdates": (True, [], 200),
        }
        self.table.update(overrides)

    def __call__(self, method, payload):
        ok, data, status = self.table.get(method, (True, {}, 200))
        if method == "getChat" and str(payload.get("chat_id")) == "777":                   # the owner's private chat
            ok, data, status = self.table.get("owner", (True, {"id": 777}, 200))
        return SimpleNamespace(ok=ok, data={"result": data} if ok else {}, status=status, description="")


class PreflightTests(unittest.TestCase):
    def run_it(self, **overrides):
        env = {"OWNER_CHAT_ID": "777", "SCORES_SALT": "salt", "HEARTBEAT_URL": "https://hc.example/x",
               "GROUP_LINK": "https://t.me/OpenRank"}
        env.update(overrides.pop("env", {}))
        with mock.patch.dict(os.environ, env), mock.patch.object(aq, "default_catalog", return_value=ta.ROWS), \
                mock.patch.object(cq, "check", return_value=[]):
            return aq.preflight(PreflightApi(**overrides), str(GROUP))

    def levels(self, checks):
        return [level for level, _ in checks]

    def test_everything_fine(self):
        checks = self.run_it()
        self.assertEqual(set(self.levels(checks)), {"ok"}, checks)
        self.assertEqual(aq.print_preflight(checks), aq.EXIT_OK)

    def test_a_missing_invite_link_is_a_warning(self):
        checks = self.run_it(env={"GROUP_LINK": ""})
        self.assertTrue(any(level == "warn" and "GROUP_LINK" in text for level, text in checks), checks)
        self.assertEqual(aq.print_preflight(checks), aq.EXIT_OK)         # a warning, not a failure

    def test_a_bad_token_stops_early(self):
        checks = self.run_it(getMe=(False, {}, 401))
        self.assertEqual(self.levels(checks), ["fail"])
        self.assertEqual(aq.print_preflight(checks), aq.EXIT_FAILED)

    def test_group_problems(self):
        self.assertIn("fail", self.levels(self.run_it(getChat=(False, {}, 400))))
        member = self.run_it(getChatMember=(True, {"status": "member"}, 200))
        self.assertTrue(any(level == "warn" and "privacy mode" in text for level, text in member))
        reading = self.run_it(getChatMember=(True, {"status": "member"}, 200),
                              getMe=(True, {"id": 42, "username": "B", "can_read_all_group_messages": True}, 200))
        self.assertNotIn("fail", self.levels(reading))
        self.assertTrue(any(level == "fail" and "not in the group" in text for level, text in
                            self.run_it(getChatMember=(True, {"status": "left"}, 200))))
        channel = self.run_it(getChat=(True, {"id": GROUP, "title": "News", "type": "channel"}, 200))
        self.assertTrue(any(level == "warn" and "channel" in text for level, text in channel))

    def test_another_reader_or_a_webhook_is_a_failure(self):
        conflict = self.run_it(getUpdates=(False, {}, 409))
        self.assertTrue(any(level == "fail" and "Another program" in text for level, text in conflict))
        webhook = self.run_it(getWebhookInfo=(True, {"url": "https://example.com/hook"}, 200))
        self.assertTrue(any(level == "fail" and "webhook" in text for level, text in webhook))

    def test_the_owner_and_settings(self):
        silent = self.run_it(owner=(False, {}, 400))
        self.assertTrue(any(level == "warn" and "START" in text for level, text in silent))
        with mock.patch.dict(os.environ, {"OWNER_CHAT_ID": "", "ADMIN_BOT_HOURS": "nonsense", "SCORES_SALT": "",
                                          "HEARTBEAT_URL": "", "GITHUB_ACTIONS": ""}), \
                mock.patch.object(aq, "default_catalog", return_value=[]), mock.patch.object(cq, "check", return_value=[]):
            checks = aq.preflight(PreflightApi(), str(GROUP))
        text = " | ".join(t for _, t in checks)
        for expected in ("OWNER_CHAT_ID is not set", "ADMIN_BOT_HOURS is not valid", "SCORES_SALT", "HEARTBEAT_URL",
                         "No quiz with valid questions"):
            self.assertIn(expected, text)

    def test_quiz_file_problems_are_reported(self):
        with mock.patch.object(cq, "check", return_value=[cq.Problem("error", "x.json", "bad")]):
            with mock.patch.dict(os.environ, {"OWNER_CHAT_ID": "777", "SCORES_SALT": "s", "HEARTBEAT_URL": "u"}), \
                    mock.patch.object(aq, "default_catalog", return_value=ta.ROWS):
                checks = aq.preflight(PreflightApi(), str(GROUP))
        self.assertTrue(any(level == "fail" and "1 error" in text for level, text in checks))


class QuizFileCheckTests(unittest.TestCase):
    def folder(self, files):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, data in files.items():
            path = Path(tmp.name) / f"{name}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return Path(tmp.name)

    def many(self, n, prefix="Question"):
        return [[f"{prefix} {i}?", ["a", "b", "c"], i % 3, ""] for i in range(n)]

    def problems(self, files):
        return [(p.level, p.file, p.message) for p in cq.check(self.folder(files))]

    def levels(self, files):
        return sorted({(level, file) for level, file, _msg in self.problems(files)})

    CELLS = "General Studies/Biology/01_Cells"

    def test_a_clean_layout_has_no_problems(self):
        files = {self.CELLS: self.many(30), "General Studies/Biology/02_Genetics": self.many(30, "G"),
                 "Computer Awareness/01_Input": self.many(30, "C")}
        self.assertEqual(self.problems(files), [])

    def test_exam_source_tags_are_errors(self):
        tagged = ("Which river? SSC CGL 26/09/2020 (1st Shift)",
                  "Capital of India? Matriculation Level 20/06/2024 (Shift - 4)",
                  "Largest planet? SSC CPO 11/11/2022 (Morning)", "Largest planet? (Shift - 2)")
        for text in tagged:
            with self.subTest(text=text):
                found = self.problems({self.CELLS: [[text, ["a", "b"], 0, ""]] + self.many(30)})
                self.assertTrue(any(level == "error" and "exam-source tag" in msg for level, _f, msg in found), text)
        in_option = self.problems({self.CELLS: [["Q?", ["a SSC CGL 26/09/2020 (1st Shift)", "b"], 0, ""]]
                                   + self.many(30)})
        self.assertTrue(any("exam-source tag" in msg for _l, _f, msg in in_option))

    def test_ordinary_dates_and_words_are_fine(self):
        text = "Who signed the treaty on 15/08/1947 in the Shift Register chapter of Graduate Level studies?"
        self.assertEqual(self.problems({self.CELLS: [[text, ["a", "b"], 0, ""]] + self.many(30)}), [])

    def test_questions_telegram_would_refuse_are_errors(self):
        cases = {"too long": [["x" * 400, ["a", "b"], 0, ""]], "one option": [["Q?", ["a"], 0, ""]],
                 "bad index": [["Q?", ["a", "b"], 5, ""]],
                 "twelve options": [["Q?", [str(i) for i in range(12)], 0, ""]],
                 "long option": [["Q?", ["a" * 150, "b"], 0, ""]], "same options": [["Q?", ["a", "a"], 0, ""]]}
        for label, data in cases.items():
            with self.subTest(label=label):
                found = self.problems({self.CELLS: data + self.many(30)})
                self.assertTrue(any(level == "error" and "question #1" in msg for level, _f, msg in found), label)

    def test_broken_files_are_errors_and_are_named_with_their_folder(self):
        found = self.problems({"Biology/01_A": "not json", "Biology/02_B": [], "Biology/03_C": {"a": 1}})
        self.assertEqual([(level, file) for level, file, _m in found],
                         [("error", "Biology/01_A.json"), ("error", "Biology/02_B.json"),
                          ("error", "Biology/03_C.json")])

    def test_chapter_00_is_reserved_for_all_chapters_combined(self):
        found = self.problems({"Biology/00_Everything": self.many(30), "Biology/01_Cells": self.many(30, "C")})
        self.assertTrue(any(level == "error" and "chapter 00 is reserved" in msg for level, _f, msg in found))

    def test_two_files_for_one_chapter_in_a_folder(self):
        found = self.problems({"Biology/03_Cells": self.many(30), "Biology/03_Other": self.many(30, "Other"),
                               "Biology/01_A": self.many(30, "A"), "Biology/02_B": self.many(30, "B")})
        self.assertTrue(any(level == "error" and "two files for one chapter" in msg for level, _f, msg in found))
        same = self.problems({"Physics/03_Light": self.many(30), "Chemistry/03_Light": self.many(30)})   # other folders
        self.assertFalse(any(level == "error" for level, _f, _m in same))

    def test_chapters_should_start_at_01_and_not_skip_numbers(self):
        late = self.problems({"Biology/02_A": self.many(30), "Biology/03_B": self.many(30, "B")})
        self.assertTrue(any("should start at 01" in msg for _l, _f, msg in late))
        gap = self.problems({"Biology/01_A": self.many(30), "Biology/04_B": self.many(30, "B")})
        self.assertTrue(any("skipped: 02, 03" in msg for _l, _f, msg in gap))
        fine = self.problems({"Biology/01_A": self.many(30), "Biology/02_B": self.many(30, "B")})
        self.assertEqual(fine, [])

    def test_files_outside_a_subject_folder_or_without_a_number_are_warnings(self):
        found = self.levels({"Polity": self.many(30), "Biology/Notes": self.many(30, "N"),
                             "Biology/01_A": self.many(30, "A")})
        self.assertEqual(found, [("warn", "Biology/Notes.json"), ("warn", "Polity.json")])

    def test_small_chapters_are_warnings(self):
        found = self.problems({"Biology/01_Cells": self.many(10)})
        self.assertEqual([(level, "All 10" in msg) for level, _f, msg in found], [("warn", True)])

    def test_a_folder_with_files_and_subfolders_is_a_warning(self):
        found = self.problems({"Science/01_Intro": self.many(30), "Science/Physics/01_Light": self.many(30, "L")})
        self.assertTrue(any(level == "warn" and "only the subfolders" in msg for level, _f, msg in found))

    def test_hidden_folders_and_files_are_ignored(self):
        files = {".git/01_x": "not json", "Biology/.draft": "not json", "Biology/01_A": self.many(30)}
        self.assertEqual(self.problems(files), [])

    def test_duplicate_question_in_one_file(self):
        found = self.problems({self.CELLS: self.many(30) + [["Question 4?", ["a", "b", "c"], 1, ""]]})
        self.assertTrue(any(level == "error" and "same question and answer" in msg for level, _f, msg in found))

    def test_merged_options_are_found_but_normal_ones_are_not(self):
        merged = ["Karnataka (a) 1-a, 2-c, 3-b (b) 1-a, 2-b, 3-c (c) 1-c, 2-b, 3-a", "1-b, 2-c, 3-a"]
        normal = [["Q1?", ["Both (A) and (B)", "Neither (A) nor (B)", "Only (A)"], 0, ""],
                  ["Q2?", ["(C), (A), (B)", "(A), (B), (C)"], 0, ""]]
        found = self.problems({self.CELLS: [["Match", merged, 1, ""]] + normal + self.many(30)})
        self.assertEqual([(level, "question #1" in msg) for level, _f, msg in found], [("warn", True)])

    def test_the_command_line(self):
        folder = self.folder({"Biology/01_Cells": self.many(10)})
        with mock.patch.object(qb, "QUIZ_DIR", folder):
            self.assertEqual(cq.main([]), 0)                                            # a warning only
            self.assertEqual(cq.main(["--strict"]), 1)

    def test_the_real_quiz_files_pass(self):
        errors, _warnings = cq.summarize(cq.check())
        self.assertEqual(errors, 0)


class StartNoticeTests(unittest.TestCase):
    def test_the_owner_hears_that_the_bot_started_except_on_github_or_in_test_mode(self):
        with mock.patch.object(qb, "owner_chat_id", return_value=777), mock.patch.object(qb, "send_text") as send:
            with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "", "ADMIN_NOTIFY_START": "1"}):
                aq.notify_started("tok", test_chat=False)
                send.assert_called_once()
                self.assertIn("/startOpenRank", send.call_args[0][2])
                aq.notify_started("tok", test_chat=True)
            with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
                aq.notify_started("tok", test_chat=False)
            with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "", "ADMIN_NOTIFY_START": "0"}):
                aq.notify_started("tok", test_chat=False)
            self.assertEqual(send.call_count, 1)


if __name__ == "__main__":
    unittest.main()
