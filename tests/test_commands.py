"""The fake Telegram shared by the command tests, the answer collector and the quiz list."""

import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import quiz_bot as qb
import test_quiz_bot as tq


OWNER = 900
NOW = datetime(2026, 10, 19, 6, 30, tzinfo=timezone.utc)


def private(update_id, text, user_id=42, name="Asha", **extra):
    message = {"chat": {"id": user_id, "type": "private"},
               "from": {"id": user_id, "first_name": name}, "text": text}
    message.update(extra)
    return {"update_id": update_id, "message": message}


class FakeTelegram:
    """Behaves like Telegram: updates stay until confirmed with a higher offset."""

    def __init__(self):
        self.updates, self.sent, self.polls, self.calls = [], [], [], []
        self.next_id = 1000
        self.fail_updates = None            # e.g. 409
        self.on_poll = None                 # called with the poll number after each sendPoll
        self.fail_polls = False             # every sendPoll is refused
        self.fail_owner = False             # messages to the owner are refused
        self.menus = {}                     # scope -> list of {"command", "description"}
        self.menu_calls = []                # (method, scope)
        self.fail_menu = False              # every command-menu call is refused
        self.pinned = []
        self.message_ids = 0

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def add(self, update):
        self.updates.append(update)

    def new_id(self):
        """Update ids only ever go up, like Telegram's."""
        self.next_id += 1
        return self.next_id

    def post(self, url, json=None, timeout=None):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, json))
        if method == "getUpdates":
            if self.fail_updates:
                return tq.FakeResponse({"ok": False, "description": "Conflict"}, self.fail_updates)
            offset = json.get("offset")
            if offset is not None:
                self.updates = [u for u in self.updates if u["update_id"] >= offset]
            return tq.FakeResponse({"ok": True, "result": self.updates[: json.get("limit", 100)]})
        if method == "sendMessage":
            if self.fail_owner and str(json["chat_id"]) == str(OWNER):
                return tq.FakeResponse({"ok": False, "description": "Forbidden"}, 403)
            self.sent.append(json)
            self.message_ids += 1
            return tq.FakeResponse({"ok": True, "result": {"message_id": self.message_ids}})
        if method in ("getMyCommands", "setMyCommands", "deleteMyCommands"):
            scope = ((json or {}).get("scope") or {}).get("type", "default")
            self.menu_calls.append((method, scope))
            if self.fail_menu:
                return tq.FakeResponse({"ok": False, "description": "Bad Request"}, 400)
            if method == "getMyCommands":
                return tq.FakeResponse({"ok": True, "result": list(self.menus.get(scope, []))})
            if method == "setMyCommands":
                self.menus[scope] = list(json["commands"])
            else:
                self.menus.pop(scope, None)
            return tq.FakeResponse({"ok": True, "result": True})
        if method == "pinChatMessage":
            self.pinned.append(json)
            return tq.FakeResponse({"ok": True, "result": True})
        if method == "getMe":
            return tq.FakeResponse({"ok": True, "result": {"username": "PYQxBot"}})
        if method == "sendPoll":
            if self.fail_polls:
                return tq.FakeResponse({"ok": False, "description": "Bad Request"}, 400)
            self.polls.append(json)
            number = len(self.polls)
            self.add({"update_id": self.new_id(), "poll_answer": {
                "poll_id": str(number), "user": {"id": 7, "first_name": "Meera"},
                "option_ids": [json["correct_option_id"]]}})
            if self.on_poll:
                self.on_poll(number)
            return tq.FakeResponse({"ok": True, "result": {"poll": {"id": str(number)}}})
        return tq.FakeResponse({"ok": False, "description": "unknown"}, 404)

    def texts(self, chat_id):
        return [m["text"] for m in self.sent if m["chat_id"] == chat_id]

    def alerts(self):
        """Messages sent to the owner by the alert function (it sends the id as text)."""
        return [m["text"] for m in self.sent
                if str(m["chat_id"]) == str(OWNER) and m["text"].startswith("\u26A0")]


class CommandCase(tq.SandboxCase):
    def setUp(self):
        super().setUp()
        qb.COMMAND_INBOX.clear()
        self.fake = FakeTelegram()
        self.patches += [mock.patch.object(qb.requests, "Session", self.fake),
                         mock.patch.dict(os.environ, {"OWNER_CHAT_ID": str(OWNER)})]
        for patch in self.patches[-2:]:
            patch.start()
        self.make_quiz("ows900", 3)

    def tearDown(self):
        qb.COMMAND_INBOX.clear()
        super().tearDown()


class ProcessCommandsTests(CommandCase):


    def test_owner_chat_id_parsing(self):
        for raw, expected in (("900", 900), (" 12 ", 12), ("-100", -100), ("", None),
                              ("abc", None), ("12ab", None)):
            with mock.patch.dict(os.environ, {"OWNER_CHAT_ID": raw}):
                self.assertEqual(qb.owner_chat_id(), expected)


class CollectorTests(CommandCase):
    def test_collector_scores_answers_and_keeps_command_messages(self):
        self.fake.add({"update_id": 1, "poll_answer": {
            "poll_id": "p", "user": {"id": 5, "first_name": "Z"}, "option_ids": [1]}})
        self.fake.add(private(2, "/start"))
        self.fake.add({"update_id": 3, "message": {"chat": {"id": -5, "type": "supergroup"},
                                                   "from": {"id": 9}, "text": "chatter"}})
        collector = qb.AnswerCollector(self.fake, "tok", True, self.tmp / ".offset")
        collector._read_once(1)
        self.assertIn("p", collector.answers)
        self.assertEqual([u["update_id"] for u in qb.COMMAND_INBOX], [2])
        payload = self.fake.calls[0][1]
        self.assertEqual(payload["allowed_updates"], ["poll_answer", "message"])

    def test_inbox_is_bounded(self):
        with mock.patch.object(qb, "MAX_COMMAND_INBOX", 2):
            for i in range(1, 6):
                self.fake.add(private(i, "/start", user_id=i))
            qb.AnswerCollector(self.fake, "tok", True, self.tmp / ".offset")._read_once(1)
        self.assertEqual(len(qb.COMMAND_INBOX), 2)


class QuizListTextTests(CommandCase):
    def drop_default_quiz(self):
        (self.tmp / "quizzes" / "ows900.json").unlink()

    def test_each_subject_then_its_parts_with_a_blank_line_between(self):
        self.drop_default_quiz()
        self.make_quiz("English/Idioms/01_One", 3)
        self.make_quiz("English/Idioms/02_Two", 2)
        self.make_quiz("English/Homonyms/01_One", 1)
        self.make_quiz("Computer Awareness/01_Basics", 2)
        self.assertEqual(qb.quiz_list_text(),
                         "Computer Awareness -\n"
                         "Computer Awareness - 1 chapter, 2 questions\n"
                         "\n"
                         "English -\n"
                         "Homonyms - 1 chapter, 1 question\n"
                         "Idioms - 2 chapters, 5 questions")

    def test_spaces_special_characters_and_other_scripts_are_kept_as_written(self):
        self.drop_default_quiz()
        hindi = "\u0939\u093f\u0902\u0926\u0940 \u0935\u094d\u092f\u093e\u0915\u0930\u0923"
        self.make_quiz("One\u2011Word-Substitutions", 2)           # a non-breaking hyphen
        self.make_quiz("Maths & Reasoning (Set 2) - 50% Easy!", 1)
        self.make_quiz(hindi, 4)
        text = qb.quiz_list_text()
        self.assertIn("One\u2011Word-Substitutions - 1 chapter, 2 questions", text)
        self.assertIn("Maths & Reasoning (Set 2) - 50% Easy! - 1 chapter, 1 question", text)
        self.assertIn(f"{hindi} - 1 chapter, 4 questions", text)

    def test_nothing_else_is_added(self):
        self.drop_default_quiz()
        self.make_quiz("Synonyms", 3)
        text = qb.quiz_list_text()
        for extra in ("Stored", "_ows", "ows", "per question", "/request", "Computer", "One Word",
                      "scheduled"):
            self.assertNotIn(extra, text)

    def test_names_come_from_the_file_and_folder(self):
        shown = {"Quiz Name": "Quiz Name", "A & B (set 1)": "A & B (set 1)", "Subject/Notes": "Notes",
                 "General Studies/Biology/02_Genetics": "Biology \u2013 Chapter 2: Genetics"}
        for quiz_id, expected in shown.items():
            self.assertEqual(qb.quiz_display_name(quiz_id), expected, quiz_id)

    def test_list_is_sorted_by_name_ignoring_case(self):
        self.drop_default_quiz()
        for quiz_id in ("cherry", "Banana", "apple"):
            self.make_quiz(quiz_id, 1)
        names = [line[:-2] for line in qb.quiz_list_text().splitlines() if line.endswith(" -")]
        self.assertEqual(names, ["apple", "Banana", "cherry"])

    def test_long_lists_are_cut_to_fit_one_message(self):
        for i in range(250):
            self.make_quiz(f"Gen Quiz Number {i:03d}", 2)
        text = qb.quiz_list_text()
        self.assertLessEqual(len(text), qb.MAX_MESSAGE_LENGTH)
        self.assertRegex(text, r"and \d+ more")

    def test_empty_folder(self):
        for path in (self.tmp / "quizzes").glob("*.json"):
            path.unlink()
        self.assertEqual(qb.quiz_list_text(), "No quizzes are stored yet.")

    def test_owner_username_parsing(self):
        for raw, expected in (("@SamarOwner", "SamarOwner"), (" Samar_1 ", "Samar_1"),
                              ("", None), ("abc", None), ("1abcde", None), ("has space", None)):
            with mock.patch.dict(os.environ, {"OWNER_USERNAME": raw}):
                self.assertEqual(qb.owner_username(), expected)


if __name__ == "__main__":
    unittest.main()
