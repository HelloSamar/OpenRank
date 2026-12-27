"""Tests for admin_quiz.py: an admin starts a quiz from Telegram (/startOpenRank)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import admin_quiz as aq
import bot_hours as ms
import quiz_bot as qb
import responder
import test_commands as tc
import test_quiz_bot as tq

GROUP = -1001234567890
OWNER = 900
ADMIN, ADMIN2, MEMBER = 11, 12, 21
NOW = 1_800_000_000.0                          # the "wall clock" of the tests

def row(subject, number, chapter, questions, group=()):
    """A menu row as default_catalog() builds it. number 0 is the virtual 'all chapters combined', None an older file."""
    path = list(group) + [subject]
    folder = "/".join(path)
    if number is None:
        ident, label = folder, aq.ALL_QUESTIONS                       # an older file: the id is just 'Polity'
    elif number == 0:
        ident, label = qb.combined_id(folder), qb.COMBINED_NAME
    else:
        ident, label = f"{folder}/{number:02d}_{chapter}", chapter
    return {"id": ident, "path": path, "subject": subject, "number": number, "chapter": label,
            "name": qb.quiz_display_name(ident), "questions": questions}


GS = ("General Studies",)
# The menu: "General Studies" (a group: Biology with three chapters given out of order, Chemistry with one),
# "Polity" (an older file with no chapters) and "Static GK" (one chapter with only 20 questions).
ROWS = [row("Biology", 10, "Ecology", 300, GS), row("Biology", 2, "Genetics", 80, GS),
        row("Biology", 1, "Cell Structure", 539, GS), row("Biology", 0, "", 919, GS),
        row("Chemistry", 1, "Atoms", 473, GS), row("Chemistry", 0, "", 473, GS),
        row("Polity", None, "", 60),
        row("Static GK", 4, "Ancient India", 20), row("Static GK", 0, "", 20)]
TREE = aq.build_tree(ROWS)
NODE = {node["name"]: node_id for node_id, node in TREE.items() if node_id}
GSN, BIO, CHEM, POLITY, GK = (NODE[name] for name in ("General Studies", "Biology", "Chemistry", "Polity", "Static GK"))
# chapter positions inside a subject: Biology 00 | 01 Cell | 02 Genetics | 10 Ecology -> 0 1 2 3
COMBINED, CELL, GENETICS, ECOLOGY = 0, 1, 2, 3


def result(ok=True, data=None, status=200):
    return SimpleNamespace(ok=ok, data=data or {}, status=status, description="")


class FakeApi:
    """A tiny Telegram: remembers every call and answers the few methods the menu uses."""

    def __init__(self, admins=(ADMIN, ADMIN2), fail_member_check=False):
        self.admins = set(admins)
        self.fail_member_check = fail_member_check
        self.calls = []
        self.next_message_id = 100

    def __call__(self, method, payload):
        self.calls.append((method, payload))
        if method == "getChatMember":
            if self.fail_member_check:
                return result(False, status=400)
            status = "administrator" if payload["user_id"] in self.admins else "member"
            return result(data={"result": {"status": status}})
        if method == "sendMessage":
            self.next_message_id += 1
            return result(data={"result": {"message_id": self.next_message_id}})
        return result(data={"result": True})

    def sent(self):
        return [p for m, p in self.calls if m == "sendMessage"]

    def edits(self):
        return [p for m, p in self.calls if m == "editMessageText"]

    def answers(self):
        return [p for m, p in self.calls if m == "answerCallbackQuery"]

    def member_checks(self):
        return [p for m, p in self.calls if m == "getChatMember"]


def command(user_id=ADMIN, text="/startOpenRank", chat_id=GROUP, chat_type="supergroup", date=NOW, **extra):
    message = {"chat": {"id": chat_id, "type": chat_type}, "from": {"id": user_id, "first_name": "Asha"},
               "text": text, "date": int(date)}
    message.update(extra)
    return {"update_id": 1, "message": message}


def press(data, user_id=ADMIN, callback_id="cb1"):
    return {"update_id": 2, "callback_query": {"id": callback_id, "from": {"id": user_id, "first_name": "Asha"},
                                               "data": data}}


def with_id(update, update_id):
    """The same update with another update_id (ids only ever go up, like Telegram's)."""
    return {**update, "update_id": update_id}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_menu(api=None, rows=None, clock=None, **kwargs):
    api = api or FakeApi()
    clock = clock or Clock()
    menu = aq.AdminMenu(api, GROUP, kwargs.pop("owner_id", OWNER), catalog=lambda: rows if rows is not None else ROWS,
                        clock=clock, wall=lambda: NOW, token_factory=lambda: "tok1", **kwargs)
    return menu, api, clock


def buttons(markup):
    return [button for row in markup["inline_keyboard"] for button in row]


def names(markup, action):
    return [b["text"] for b in buttons(markup) if b["callback_data"].split(":")[2] == action]


def chapter_names(edit):
    """The names on the chapter list (a rich message with one left-aligned button per line)."""
    return [b["text"] for block in edit["rich_message"]["blocks"] if block["type"] == "buttons"
            for b in block["buttons"]]


def screen_text(edit):
    """The words on a screen, whether it is an ordinary message or a rich one."""
    if "text" in edit:
        return edit["text"]
    return "\n".join(b["text"] for b in edit["rich_message"]["blocks"] if b["type"] == "paragraph")


class LeftAlignedChapterTests(unittest.TestCase):
    """The chapter list: a rich message with left-aligned buttons, and what happens if Telegram refuses."""

    def open(self, refuse=lambda method, payload: False):
        menu, api, _clock = make_menu()
        usual = api.__class__.__call__

        def call(method, payload):
            if refuse(method, payload):
                api.calls.append((method, payload))
                return result(False, data={"description": "Bad Request: not supported"}, status=400)
            return usual(api, method, payload)

        menu.api = call
        menu.handle(command())
        return menu, api

    def test_each_chapter_is_a_left_aligned_button_and_only_the_arrows_stay_below(self):
        menu, api = self.open()
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        edit = api.edits()[-1]
        rows = [b for b in edit["rich_message"]["blocks"] if b["type"] == "buttons"]
        self.assertEqual({(row["align"], len(row["buttons"])) for row in rows}, {("left", 1)})
        self.assertNotIn("text", edit)
        self.assertEqual(names(edit["reply_markup"], "h"), [])

    def test_if_telegram_refuses_the_usual_centred_buttons_are_used(self):
        menu, api = self.open(lambda method, payload: "rich_message" in payload)
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        self.assertEqual(names(api.edits()[-1]["reply_markup"], "h"), chapter_names(api.edits()[-2]))

    def test_the_next_screen_is_an_ordinary_message_again(self):
        menu, api = self.open()
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        menu.handle(press(f"aq:tok1:h:{BIO}:{GENETICS}"))
        self.assertIn("How many questions", api.edits()[-1]["text"])
        self.assertFalse(menu.menu.rich)
        self.assertEqual(len(api.sent()), 1)

    def test_if_the_list_cannot_be_edited_back_a_new_message_replaces_it(self):
        menu, api = self.open(lambda method, payload: method == "editMessageText" and "text" in payload)
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        old = menu.menu.message_id
        menu.handle(press(f"aq:tok1:h:{BIO}:{GENETICS}"))
        self.assertIn("How many questions", api.sent()[-1]["text"])
        self.assertEqual([p["message_id"] for m, p in api.calls if m == "deleteMessage"], [old])
        self.assertNotEqual(menu.menu.message_id, old)


class MenuFlowTests(unittest.TestCase):
    def open(self, **kwargs):
        menu, api, clock = make_menu(**kwargs)
        menu.handle(command())
        return menu, api, clock

    def test_step_1_groups_and_subjects_a_to_z(self):
        menu, api, _ = self.open()
        (sent,) = api.sent()
        self.assertIn("Choose the subject", sent["text"])
        self.assertEqual(names(sent["reply_markup"], "u"), ["General Studies \u203A", "Polity", "Static GK"])
        self.assertEqual(len(sent["reply_markup"]["inline_keyboard"][0]), 2)                  # two per row
        self.assertEqual(sent["reply_markup"]["inline_keyboard"][-1][0]["callback_data"], "aq:tok1:x")

    def test_a_group_opens_the_subjects_inside_it(self):
        menu, api, _ = self.open()
        self.assertIsNone(menu.handle(press(f"aq:tok1:u:{GSN}")))
        edit = api.edits()[-1]
        self.assertIn("General Studies", edit["text"])
        self.assertIn("Choose the subject", edit["text"])
        self.assertEqual(names(edit["reply_markup"], "u"), ["Biology", "Chemistry"])
        back = [b["callback_data"] for b in buttons(edit["reply_markup"])]
        self.assertIn("aq:tok1:s:0:0", back)                                                   # Back: the top

    def test_step_2_chapters_00_first_then_by_number(self):
        menu, api, _ = self.open()
        self.assertIsNone(menu.handle(press(f"aq:tok1:u:{BIO}")))
        edit = api.edits()[-1]
        self.assertIn("General Studies \u203A Biology", screen_text(edit))
        self.assertIn("Choose the chapter", screen_text(edit))
        self.assertEqual(chapter_names(edit),
                         ["00 All chapters combined (919)", "01 Cell Structure (539)",
                          "02 Genetics (80)", "10 Ecology (300)"])
        back = [b["callback_data"] for b in buttons(edit["reply_markup"])]
        self.assertIn(f"aq:tok1:s:{GSN}:0", back)                                              # Back: the group

    def test_step_3_how_many_questions_only_what_the_chapter_can_fill(self):
        menu, api, _ = self.open()
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        menu.handle(press(f"aq:tok1:h:{BIO}:{CELL}"))                                          # 539 questions
        edit = api.edits()[-1]
        self.assertIn("539 questions available", edit["text"])
        self.assertEqual(names(edit["reply_markup"], "n"), ["10", "25", "50", "75", "100"])
        menu.handle(press(f"aq:tok1:h:{BIO}:{GENETICS}"))                                      # 80 questions
        self.assertEqual(names(api.edits()[-1]["reply_markup"], "n"), ["10", "25", "50", "75", "All 80"])
        menu.handle(press(f"aq:tok1:h:{BIO}:{ECOLOGY}"))                                       # 300 questions
        self.assertEqual(names(api.edits()[-1]["reply_markup"], "n"), ["10", "25", "50", "75", "100"])

    def test_step_4_then_the_time_the_summary_and_the_quiz_starts(self):
        menu, api, _ = self.open()
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        menu.handle(press(f"aq:tok1:h:{BIO}:{GENETICS}"))
        self.assertIsNone(menu.handle(press(f"aq:tok1:n:{BIO}:{GENETICS}:50")))
        edit = api.edits()[-1]
        self.assertIn("Biology \u2013 Chapter 2: Genetics", edit["text"])
        self.assertIn("50 questions", edit["text"])
        self.assertEqual(names(edit["reply_markup"], "t"), ["10 s", "15 s", "20 s", "30 s", "60 s"])
        self.assertIsNone(menu.handle(press(f"aq:tok1:t:{BIO}:{GENETICS}:50:15")))               # the summary
        summary = api.edits()[-1]
        self.assertIn("50 questions \u00B7 15 s each \u00B7 about 14 min", summary["text"])
        self.assertIn("Start this quiz now?", summary["text"])
        self.assertEqual(names(summary["reply_markup"], "g"), ["\u25B6 Start"])
        self.assertIsNotNone(menu.menu)                                                          # nothing has started yet
        request = menu.handle(press(f"aq:tok1:g:{BIO}:{GENETICS}:50:15"))
        self.assertEqual((request.quiz_id, request.name, request.timer, request.questions, request.user_id),
                         ("General Studies/Biology/02_Genetics", "Biology \u2013 Chapter 2: Genetics", 15, 50, ADMIN))
        self.assertIn("Starting Biology \u2013 Chapter 2: Genetics: 50 questions, 15 seconds", api.edits()[-1]["text"])
        self.assertEqual(api.edits()[-1]["reply_markup"], {"inline_keyboard": []})               # buttons removed
        self.assertIsNone(menu.menu)

    def test_chapter_00_runs_all_the_chapters_of_the_subject_together(self):
        menu, api, _ = self.open()
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        menu.handle(press(f"aq:tok1:h:{BIO}:{COMBINED}"))
        edit = api.edits()[-1]
        self.assertIn("Biology \u2013 All chapters combined", edit["text"])
        self.assertIn("919 questions available", edit["text"])
        self.assertEqual(names(edit["reply_markup"], "n"), ["10", "25", "50", "75", "100"])
        menu.handle(press(f"aq:tok1:n:{BIO}:{COMBINED}:100"))
        menu.handle(press(f"aq:tok1:t:{BIO}:{COMBINED}:100:20"))
        request = menu.handle(press(f"aq:tok1:g:{BIO}:{COMBINED}:100:20"))
        self.assertEqual((request.quiz_id, request.questions, request.timer),
                         ("General Studies/Biology/00_All chapters combined", 100, 20))
        self.assertEqual(request.quiz_id, qb.combined_id("General Studies/Biology"))

    def test_a_single_chapter_subject_still_offers_00(self):
        menu, api, _ = self.open()
        menu.handle(press(f"aq:tok1:u:{CHEM}"))
        self.assertEqual(chapter_names(api.edits()[-1]), ["00 All chapters combined (473)", "01 Atoms (473)"])

    def test_an_older_file_without_chapters_is_a_subject_of_its_own(self):
        menu, api, _ = self.open()
        menu.handle(press(f"aq:tok1:u:{POLITY}"))                                                # no chapter step
        edit = api.edits()[-1]
        self.assertIn("60 questions available", edit["text"])
        self.assertEqual(names(edit["reply_markup"], "n"), ["10", "25", "50", "All 60"])
        back = [b["callback_data"] for b in buttons(edit["reply_markup"])]
        self.assertIn("aq:tok1:s:0:0", back)
        menu.handle(press(f"aq:tok1:n:{POLITY}:0:60"))
        menu.handle(press(f"aq:tok1:t:{POLITY}:0:60:15"))
        self.assertEqual(menu.handle(press(f"aq:tok1:g:{POLITY}:0:60:15")).quiz_id, "Polity")

    def test_a_tiny_chapter_offers_only_all(self):
        menu, api, _ = self.open()
        menu.handle(press(f"aq:tok1:u:{GK}"))
        menu.handle(press(f"aq:tok1:h:{GK}:1"))                                                  # 04 Ancient India
        self.assertEqual(names(api.edits()[-1]["reply_markup"], "n"), ["10", "All 20"])
        menu.handle(press(f"aq:tok1:n:{GK}:1:20"))
        menu.handle(press(f"aq:tok1:t:{GK}:1:20:10"))
        request = menu.handle(press(f"aq:tok1:g:{GK}:1:20:10"))
        self.assertEqual((request.questions, request.quiz_id), (20, "Static GK/04_Ancient India"))

    def test_a_number_the_chapter_cannot_fill_is_refused(self):
        menu, api, _ = self.open()
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        self.assertIsNone(menu.handle(press(f"aq:tok1:n:{BIO}:{GENETICS}:100")))                 # Genetics has only 80
        self.assertIsNone(menu.handle(press(f"aq:tok1:t:{BIO}:{GENETICS}:100:15")))
        self.assertIsNone(menu.handle(press(f"aq:tok1:g:{BIO}:{GENETICS}:100:15")))
        self.assertTrue(all("does not work" in a["text"] for a in api.answers() if a.get("text")))
        self.assertIsNotNone(menu.menu)                                                          # still open

    def test_buttons_that_make_no_sense_are_refused_and_nothing_starts(self):
        menu, api, _ = self.open()
        bad = (f"aq:tok1:t:{BIO}:{CELL}:25:99", f"aq:tok1:t:99:{CELL}:25:15", f"aq:tok1:t:{BIO}:9:25:15",
               "aq:tok1:t:x", f"aq:tok1:g:{BIO}:{CELL}:25:99", "aq:tok1:g:99:0:25:15", "aq:tok1:g:x",
               "aq:tok1:u:99", "aq:tok1:u:0", f"aq:tok1:h:{BIO}:9", f"aq:tok1:h:{GSN}:0", "aq:tok1:zzz",
               f"aq:tok1:n:{BIO}:0", "aq:tok1:s:99:0", "aq:tok1:c:x:0")
        for data in bad:
            with self.subTest(data=data):
                self.assertIsNone(menu.handle(press(data)))
        self.assertIsNotNone(menu.menu)
        self.assertEqual(sum(1 for a in api.answers() if a.get("text")), len(bad) - 1)           # "s:99:0" shows the top

    def test_back_buttons_lead_one_step_up_and_cancel_ends_it(self):
        menu, api, _ = self.open()
        menu.handle(press(f"aq:tok1:u:{GSN}"))
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        menu.handle(press(f"aq:tok1:h:{BIO}:{GENETICS}"))
        count_markup = api.edits()[-1]["reply_markup"]
        self.assertIn(f"aq:tok1:c:{BIO}:0", [b["callback_data"] for b in buttons(count_markup)])   # back to chapters
        menu.handle(press(f"aq:tok1:c:{BIO}:0"))
        self.assertIn("Choose the chapter", screen_text(api.edits()[-1]))
        menu.handle(press(f"aq:tok1:n:{BIO}:{GENETICS}:50"))
        self.assertIn(f"aq:tok1:h:{BIO}:{GENETICS}",
                      [b["callback_data"] for b in buttons(api.edits()[-1]["reply_markup"])])      # back to how many
        menu.handle(press(f"aq:tok1:s:{GSN}:0"))
        self.assertEqual(names(api.edits()[-1]["reply_markup"], "u"), ["Biology", "Chemistry"])
        menu.handle(press("aq:tok1:s:0:0"))
        self.assertIn("Choose the subject", api.edits()[-1]["text"])
        self.assertIsNone(menu.handle(press("aq:tok1:x")))
        self.assertIn("Cancelled", api.edits()[-1]["text"])
        self.assertIn("/startOpenRank", api.edits()[-1]["text"])
        self.assertIsNone(menu.menu)

    def test_custom_choices(self):
        menu, api, _ = self.open(timers=(12, 30), counts=(10, 20))
        menu.handle(press(f"aq:tok1:h:{CHEM}:1"))
        self.assertEqual(names(api.edits()[-1]["reply_markup"], "n"), ["10", "20"])
        menu.handle(press(f"aq:tok1:n:{CHEM}:1:20"))
        self.assertEqual(names(api.edits()[-1]["reply_markup"], "t"), ["12 s", "30 s"])
        self.assertEqual(menu.handle(press(f"aq:tok1:g:{CHEM}:1:20:30")).timer, 30)

    def test_a_newer_menu_replaces_the_old_one(self):
        tokens = iter(["old1", "new1"])
        api = FakeApi()
        menu = aq.AdminMenu(api, GROUP, OWNER, catalog=lambda: ROWS, clock=Clock(), wall=lambda: NOW,
                            token_factory=lambda: next(tokens))
        menu.handle(command())
        menu.handle(command(ADMIN2))
        self.assertIn("replaced", api.edits()[-1]["text"])
        self.assertIsNone(menu.handle(press(f"aq:old1:u:{BIO}")))
        self.assertIn("expired", api.answers()[-1]["text"])
        menu.handle(press(f"aq:new1:u:{BIO}"))
        self.assertIn("Choose the chapter", screen_text(api.edits()[-1]))

    def test_menu_expires(self):
        menu, api, clock = self.open()
        clock.now += aq.MENU_TTL_SECONDS + 1
        self.assertIsNone(menu.handle(press(f"aq:tok1:u:{BIO}")))
        self.assertIn("expired", api.answers()[-1]["text"])
        self.assertTrue(api.answers()[-1]["show_alert"])
        self.assertIsNone(menu.menu)

    def test_using_the_menu_keeps_it_alive(self):
        menu, api, clock = self.open()
        clock.now += aq.MENU_TTL_SECONDS - 10
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        clock.now += aq.MENU_TTL_SECONDS - 10
        menu.handle(press(f"aq:tok1:h:{BIO}:{CELL}"))
        clock.now += aq.MENU_TTL_SECONDS - 10
        self.assertIsNone(menu.handle(press(f"aq:tok1:n:{BIO}:{CELL}:25")))
        self.assertIsNotNone(menu.menu)

    def test_many_subjects_are_paged(self):
        rows = [row(f"Subject {i:02d}", 1, "Intro", 50) for i in range(45)]
        menu, api, _ = self.open(rows=rows)
        first = api.sent()[0]["reply_markup"]
        self.assertEqual(len(names(first, "u")), aq.SUBJECT_PAGE_SIZE)
        self.assertIn("page 1 of 3", api.sent()[0]["text"])
        self.assertIn("aq:tok1:s:0:1", [b["callback_data"] for b in buttons(first)])
        menu.handle(press("aq:tok1:s:0:2"))
        last = api.edits()[-1]
        self.assertIn("page 3 of 3", last["text"])
        self.assertEqual(len(names(last["reply_markup"], "u")), 5)
        node = next(i for i, n in menu.menu.nodes.items() if n["name"] == "Subject 44")
        menu.handle(press(f"aq:tok1:u:{node}"))                                                  # a subject on page 3
        self.assertIn("Subject 44", api.edits()[-1]["text"])

    def test_many_chapters_are_paged_and_ordered_by_number(self):
        rows = [row("Maths", n, f"Topic {n}", 100) for n in (30, 2, 11, 1, 25, 3, 4, 5, 6, 7, 8, 9, 10, 12, 13)]
        rows.append(row("Maths", 0, "", 100))
        menu, api, _ = self.open(rows=rows)
        node = next(i for i, n in menu.menu.nodes.items() if n["name"] == "Maths")
        menu.handle(press(f"aq:tok1:u:{node}"))
        first = api.edits()[-1]
        self.assertIn("page 1 of 2", screen_text(first))
        self.assertEqual(chapter_names(first)[:3], ["00 All chapters combined (100)", "01 Topic 1 (100)",
                                                    "02 Topic 2 (100)"])
        self.assertEqual(len(chapter_names(first)), aq.CHAPTER_PAGE_SIZE)
        menu.handle(press(f"aq:tok1:c:{node}:1"))
        second = api.edits()[-1]
        self.assertEqual(chapter_names(second), [f"{n} Topic {n} (100)" for n in (10, 11, 12, 13, 25, 30)])
        menu.handle(press(f"aq:tok1:h:{node}:15"))                                              # index counts across pages
        self.assertIn("Chapter 30: Topic 30", api.edits()[-1]["text"])

    def test_groups_can_nest_and_the_path_is_shown(self):
        rows = [row("Grammar", 1, "Noun", 100, ("English", "Basics")), row("Grammar", 0, "", 100, ("English", "Basics")),
                row("Idioms", 1, "Idioms", 100, ("English",)), row("Idioms", 0, "", 100, ("English",))]
        menu, api, _ = self.open(rows=rows)
        english = next(i for i, n in menu.menu.nodes.items() if n["name"] == "English")
        basics = next(i for i, n in menu.menu.nodes.items() if n["name"] == "Basics")
        grammar = next(i for i, n in menu.menu.nodes.items() if n["name"] == "Grammar")
        menu.handle(press(f"aq:tok1:u:{english}"))
        self.assertEqual(names(api.edits()[-1]["reply_markup"], "u"), ["Basics \u203A", "Idioms"])
        menu.handle(press(f"aq:tok1:u:{basics}"))
        self.assertIn("English \u203A Basics", api.edits()[-1]["text"])
        self.assertIn(f"aq:tok1:s:{english}:0", [b["callback_data"] for b in buttons(api.edits()[-1]["reply_markup"])])
        menu.handle(press(f"aq:tok1:u:{grammar}"))
        self.assertIn("English \u203A Basics \u203A Grammar", screen_text(api.edits()[-1]))

    def test_a_folder_with_chapters_and_subfolders_shows_the_subfolders(self):
        rows = [row("Science", 1, "Intro", 100), row("Physics", 1, "Light", 100, ("Science",))]
        menu, api, _ = self.open(rows=rows)
        # "Science" is both a subject (chapter files) and a group (a Physics folder inside): the folder wins
        science = next(i for i, n in menu.menu.nodes.items() if n["name"] == "Science")
        menu.handle(press(f"aq:tok1:u:{science}"))
        self.assertEqual(names(api.edits()[-1]["reply_markup"], "u"), ["Physics"])

    def test_no_quizzes_no_menu(self):
        menu, api, _ = make_menu(rows=[])
        menu.handle(command())
        self.assertIn("No quiz", api.sent()[0]["text"])
        self.assertIsNone(menu.menu)


class TreeTests(unittest.TestCase):
    def test_the_tree_follows_the_folders(self):
        names_by_parent = {n["name"]: [TREE[c]["name"] for c in n["children"]] for i, n in TREE.items() if n["children"]}
        self.assertEqual(names_by_parent, {"": ["General Studies", "Polity", "Static GK"],
                                           "General Studies": ["Biology", "Chemistry"]})
        biology = TREE[BIO]
        self.assertEqual([r["number"] for r in biology["chapters"]], [0, 1, 2, 10])
        self.assertEqual(biology["parent"], GSN)

    def test_case_differences_in_folder_names_are_one_folder(self):
        rows = [row("Biology", 1, "A", 50, ("General Studies",)), row("biology", 2, "B", 50, ("general studies",))]
        tree = aq.build_tree(rows)
        self.assertEqual([n["name"] for n in tree.values() if n["children"]], ["", "General Studies"])
        self.assertEqual(len(next(n for n in tree.values() if n["name"] == "Biology")["chapters"]), 2)


class WhoIsAllowedTests(unittest.TestCase):
    def test_a_normal_member_is_refused_politely_and_only_once_a_minute(self):
        menu, api, clock = make_menu()
        self.assertIsNone(menu.handle(command(MEMBER)))
        self.assertIsNone(menu.handle(command(MEMBER)))
        self.assertEqual(len(api.sent()), 1)
        self.assertIn("Only the admins", api.sent()[0]["text"])
        self.assertIsNone(menu.menu)
        clock.now += aq.NOTICE_COOLDOWN_SECONDS + 1
        menu.handle(command(MEMBER))
        self.assertEqual(len(api.sent()), 2)

    def test_owner_is_always_allowed(self):
        menu, api, _ = make_menu(api=FakeApi(admins=()))
        menu.handle(command(OWNER))
        self.assertIsNotNone(menu.menu)
        self.assertEqual(api.member_checks(), [])                                    # no lookup needed

    def test_anonymous_admin_posting_as_the_group_is_allowed(self):
        menu, api, _ = make_menu(api=FakeApi(admins=()))
        update = command(1087968824, sender_chat={"id": GROUP, "type": "supergroup"})
        update["message"]["from"]["is_bot"] = True
        menu.handle(update)
        self.assertIsNotNone(menu.menu)

    def test_a_channel_posting_in_the_group_is_not_an_admin(self):
        menu, api, _ = make_menu(api=FakeApi(admins=()))
        update = command(777, sender_chat={"id": -100999, "type": "channel"})
        menu.handle(update)
        self.assertIsNone(menu.menu)

    def test_non_admin_cannot_use_a_menu_an_admin_opened(self):
        menu, api, _ = make_menu()
        menu.handle(command())
        self.assertIsNone(menu.handle(press("aq:tok1:u:0", user_id=MEMBER)))
        self.assertIn("Only the admins", api.answers()[-1]["text"])
        self.assertIsNotNone(menu.menu)

    def test_a_second_admin_can_use_the_menu(self):
        menu, api, _ = make_menu()
        menu.handle(command())
        self.assertEqual(menu.handle(press(f"aq:tok1:g:{CHEM}:1:25:15", user_id=ADMIN2)).user_id, ADMIN2)

    def test_membership_check_is_cached_for_a_minute(self):
        menu, api, clock = make_menu()
        menu.handle(command())
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        menu.handle(press("aq:tok1:s:0:0"))
        self.assertEqual(len(api.member_checks()), 1)
        clock.now += aq.ADMIN_CACHE_SECONDS + 1
        menu.handle(press(f"aq:tok1:u:{BIO}"))
        self.assertEqual(len(api.member_checks()), 2)

    def test_a_failed_check_means_not_admin(self):
        menu, api, _ = make_menu(api=FakeApi(fail_member_check=True))
        menu.handle(command())
        self.assertIsNone(menu.menu)

    def test_other_groups_are_ignored_but_a_private_chat_works(self):
        menu, api, _ = make_menu()
        menu.handle(command(chat_id=-100555, chat_type="supergroup"))
        self.assertEqual(api.calls, [])
        menu.handle(command(chat_id=ADMIN, chat_type="private"))
        self.assertEqual(api.sent()[0]["chat_id"], ADMIN)

    def test_old_commands_sent_while_the_bot_was_off_are_ignored(self):
        menu, api, _ = make_menu()
        menu.handle(command(date=NOW - aq.STALE_COMMAND_SECONDS - 5))
        self.assertEqual(api.calls, [])

    def test_commands_for_another_bot_are_not_ours(self):
        menu, api, _ = make_menu(bot_username="MyQuizBot")
        self.assertFalse(menu.handles(command(text="/startOpenRank@OtherBot")))
        self.assertTrue(menu.handles(command(text="/startOpenRank@myquizbot")))
        self.assertTrue(menu.handles(command(text="/startOpenRank")))
        self.assertTrue(menu.handles(command(text="/startopenrank")))                  # upper/lower case does not matter
        self.assertTrue(menu.handles(command(text="/STARTOPENRANK extra words")))
        self.assertFalse(menu.handles(command(text="/startquiz")))                      # the old name is gone
        self.assertFalse(menu.handles(command(text="/quizlists")))
        self.assertFalse(menu.handles(command(text="hello")))
        self.assertTrue(menu.handles(press("aq:tok1:x")))
        self.assertFalse(menu.handles(press("something-else")))

    def test_both_menu_names_reach_the_bot_in_any_spelling(self):
        menu, _api, _ = make_menu(bot_username="MyQuizBot")
        for text in ("/startopenrank", "/startOpenRank", "/startopenrank@OpenRankBot".replace("OpenRankBot", "MyQuizBot"),
                     "/stopopenrank", "/stopOpenRank", "/stopopenrank@MyQuizBot", "/STOPOPENRANK"):
            self.assertTrue(menu.handles(command(text=text)), text)
        self.assertFalse(menu.handles(command(text="/stopopenrank@OtherBot")))

    def test_nothing_starts_while_a_quiz_is_running(self):
        menu, api, _ = make_menu()
        self.assertIsNone(menu.handle(command(), busy="Biology"))
        self.assertIn("running right now (Biology)", api.sent()[0]["text"])
        self.assertIsNone(menu.menu)
        menu.handle(command())
        self.assertIsNone(menu.handle(press("aq:tok1:u:0"), busy="Biology"))
        self.assertIn("running", api.answers()[-1]["text"])


class Outcome:
    def __init__(self, sent=100, failed=0, board=None):
        self.sent, self.failed, self.skipped = sent, failed, 0
        self.board = board if board is not None else [qb.Scorecard(7, "Asha", 90, 10, 0, 175.0, 800.0)]
        self.stats = {"qid1": qb.QuestionResult("Q?", 5, 2, 0)}
        self.asked = []


class ListenerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        for name, value in (("SCORES_FILE", base / "scores.json"), ("STATS_FILE", base / "stats.json"),
                            ("ALERTS_FILE", base / "alerts.json"), ("UPDATES_OFFSET_FILE", base / ".updates_offset")):
            patcher = mock.patch.object(qb, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        qb.shutdown_event.clear()
        self.addCleanup(qb.shutdown_event.clear)
        self.api = FakeApi()
        self.clock = Clock()
        self.menu = aq.AdminMenu(self.api, GROUP, OWNER, catalog=lambda: ROWS, clock=self.clock,
                                 wall=lambda: NOW, token_factory=lambda: "tok1")
        self.replied = []
        self.replier = SimpleNamespace(handle=lambda update: self.replied.append(update))
        self.batches = []
        self.fetched_offsets = []

        def fetch(offset, seconds):
            self.fetched_offsets.append(offset)
            self.clock.now += 1                                           # time passes; a stuck test still ends
            if self.batches:
                batch = self.batches.pop(0)
                return (batch if isinstance(batch, tuple) else (200, batch))
            return 200, []

        self.fetch = fetch

    def listener(self, **kwargs):
        defaults = dict(persist=True, strategy="random", max_minutes=0, hard_minutes=0, hours="",
                        poll_seconds=1, clock=self.clock, sleep=lambda s: None)
        defaults.update(kwargs)
        return aq.Listener("TOKEN", str(GROUP), self.api, self.menu, self.replier, self.fetch, **defaults)

    def request(self, **kwargs):
        values = dict(quiz_id="Chemistry_x", name="Chemistry", timer=15, questions=100, user_id=ADMIN,
                      user_name="Asha", chat_id=GROUP, message_id=101)
        values.update(kwargs)
        return aq.StartRequest(**values)

    # ----- routing ---------------------------------------------------------------- #
    def test_routing(self):
        listener = self.listener()
        listener.route({"update_id": 5, "poll_answer": {"poll_id": "p"}})
        listener.route(press("old-menu-button"))
        self.assertEqual([c[0] for c in self.api.calls], ["answerCallbackQuery"])        # spinner stopped
        listener.route({"update_id": 6, "message": {"chat": {"id": 5, "type": "private"}, "text": "/quizlists",
                                                    "from": {"id": 5}}})
        self.assertEqual(len(self.replied), 1)
        with mock.patch.dict(os.environ, {"DISABLE_COMMANDS": "true"}):
            listener.route({"update_id": 7, "message": {"chat": {"id": 5, "type": "private"}, "text": "/start",
                                                        "from": {"id": 5}}})
        self.assertEqual(len(self.replied), 1)                                           # switched off
        self.assertIsNone(listener.route(command()))                                     # opens the menu
        self.assertIsNotNone(self.menu.menu)

    # ----- running a quiz --------------------------------------------------------- #
    def run_start(self, listener, request, outcome=None, **patches):
        calls = []

        def fake_run_quiz(questions, token, chat_id, quiz_id="quiz", **kwargs):
            calls.append((questions, token, chat_id, quiz_id, kwargs))
            self.assertEqual(listener.busy, "Chemistry")                                  # busy while it runs
            return outcome or Outcome()

        with mock.patch.object(qb, "load_quiz", return_value=[("Q?", ["a", "b"], 0, "")]), \
                mock.patch.object(qb, "run_quiz", fake_run_quiz), mock.patch.object(qb, "log_outcome"), \
                mock.patch.object(qb, "post_weekly_if_due", return_value=True), \
                mock.patch.object(qb, "post_monthly_if_due", return_value=True), \
                mock.patch.object(qb, "owner_alert") as alert:
            listener.start(request)
        return calls, alert

    def test_the_quiz_runs_as_a_normal_scored_quiz_with_the_chosen_time(self):
        listener = self.listener()
        calls, _alert = self.run_start(listener, self.request(timer=20))
        (questions, token, chat_id, quiz_id, kwargs), = calls
        self.assertEqual((token, chat_id, quiz_id), ("TOKEN", str(GROUP), "Chemistry_x"))
        entry = kwargs["entry"]
        self.assertEqual((entry.timer, entry.pick, entry.strategy), (20, 100, "random"))
        self.assertIn("100 questions", entry.intro)
        self.assertIn("20 seconds", entry.intro)
        self.assertTrue(entry.counted)                                   # counts for leaderboards
        self.assertIsNone(listener.busy)
        self.assertEqual(listener.quizzes_run, 1)

    def test_scores_and_statistics_are_saved(self):
        listener = self.listener()
        self.run_start(listener, self.request())
        scores = json.loads(qb.SCORES_FILE.read_text(encoding="utf-8"))
        self.assertTrue(scores["weeks"] and scores["months"])
        stats = json.loads(qb.STATS_FILE.read_text(encoding="utf-8"))
        self.assertIn("qid1", stats["questions"])

    def test_test_chat_saves_nothing_and_counts_for_nothing(self):
        listener = self.listener(persist=False)
        calls, _ = self.run_start(listener, self.request())
        self.assertFalse(calls[0][4]["entry"].counted)
        self.assertIsNone(calls[0][4]["scores"])
        self.assertFalse(qb.SCORES_FILE.exists())

    def test_a_finished_quiz_ends_with_the_start_command_for_the_next_one(self):
        listener = self.listener()
        self.run_start(listener, self.request())
        last = self.api.sent()[-1]
        self.assertEqual(last["chat_id"], str(GROUP))                      # the group, even if started in private
        self.assertIn("/startOpenRank", last["text"])

    def test_the_reminder_can_be_switched_off(self):
        listener = self.listener()
        with mock.patch.object(aq, "NEXT_QUIZ_HINT", False):
            self.run_start(listener, self.request())
        self.assertTrue(all("/startOpenRank" not in m["text"] for m in self.api.sent()))

    def test_no_reminder_when_nothing_was_posted(self):
        listener = self.listener()
        self.run_start(listener, self.request(), outcome=Outcome(sent=0, board=[]))
        self.assertTrue(all("Want another round" not in m["text"] for m in self.api.sent()))

    def test_nothing_posted_tells_the_admin_and_the_owner(self):
        listener = self.listener()
        _calls, alert = self.run_start(listener, self.request(), outcome=Outcome(sent=0, board=[]))
        self.assertIn("Nothing could be posted", self.api.sent()[-1]["text"])
        alert.assert_called_once()
        self.assertFalse(qb.SCORES_FILE.exists())

    def test_a_quiz_that_would_not_finish_before_the_deadline_is_not_started(self):
        listener = self.listener(hard_minutes=60)
        self.clock.now += 50 * 60                                          # 10 minutes left, a quiz needs ~30
        calls, _ = self.run_start(listener, self.request())
        self.assertEqual(calls, [])
        self.assertEqual(listener.stop_reason, "restart")
        self.assertIn("restarting", self.api.sent()[-1]["text"])
        self.assertIn("/startOpenRank", self.api.sent()[-1]["text"])

    def test_a_quiz_that_fits_is_started(self):
        listener = self.listener(hard_minutes=60)
        calls, _ = self.run_start(listener, self.request(timer=10))
        self.assertEqual(len(calls), 1)
        self.assertEqual(listener.stop_reason, "")

    def test_the_update_position_is_handed_to_the_answer_collector_and_back(self):
        listener = self.listener()
        listener.offset = 500
        seen = []

        def fake_run_quiz(*args, **kwargs):
            seen.append(qb.UPDATES_OFFSET_FILE.read_text())
            qb.UPDATES_OFFSET_FILE.write_text("530")                       # the collector read on
            return Outcome()

        with mock.patch.object(qb, "load_quiz", return_value=[]), mock.patch.object(qb, "run_quiz", fake_run_quiz), \
                mock.patch.object(qb, "log_outcome"), mock.patch.object(qb, "post_weekly_if_due"), \
                mock.patch.object(qb, "post_monthly_if_due"):
            listener.start(self.request())
        self.assertEqual(seen, ["500"])
        self.assertEqual(listener.offset, 530)

    # ----- the loop --------------------------------------------------------------- #
    def test_loop_opens_the_menu_runs_the_quiz_and_confirms_what_it_read(self):
        listener = self.listener(max_minutes=1)
        self.batches = [
            [with_id(command(), 40)],
            [with_id(press(f"aq:tok1:u:{CHEM}"), 41)],                    # the subject: its chapters
            [with_id(press(f"aq:tok1:h:{CHEM}:1"), 42)],                  # 01 Atoms
            [with_id(press(f"aq:tok1:n:{CHEM}:1:50"), 43)],
            [with_id(press(f"aq:tok1:t:{CHEM}:1:50:15"), 44)],
            [with_id(press(f"aq:tok1:g:{CHEM}:1:50:15"), 45)],
        ]
        started = []
        with mock.patch.object(listener, "start", side_effect=lambda r: (started.append(r),
                                                                          setattr(self.clock, "now", 1000 + 61))):
            code = listener.run()
        self.assertEqual(code, aq.EXIT_OK)
        self.assertEqual([(r.quiz_id, r.questions, r.timer) for r in started],
                         [("General Studies/Chemistry/01_Atoms", 50, 15)])
        self.assertEqual(listener.stop_reason, "time")
        self.assertEqual(listener.offset, 46)
        self.assertEqual(self.fetched_offsets[:6], [None, 41, 42, 43, 44, 45])
        confirm = [p for m, p in self.api.calls if m == "getUpdates"][-1]
        self.assertEqual((confirm["offset"], confirm["limit"]), (46, 1))

    def test_hook_and_callback_updates_are_active_only_while_listening(self):
        listener = self.listener(max_minutes=1)
        before = (qb.UPDATE_HOOK, list(qb.ALLOWED_UPDATES))
        during = []
        original = listener.should_stop

        def spy():
            during.append((qb.UPDATE_HOOK, list(qb.ALLOWED_UPDATES)))
            self.clock.now += 61
            return original()

        listener.should_stop = spy
        listener.run()
        self.assertEqual(during[0][0], listener.hook)
        self.assertIn("callback_query", during[0][1])
        self.assertEqual((qb.UPDATE_HOOK, list(qb.ALLOWED_UPDATES)), before)

    def test_it_stops_when_the_bots_hours_are_over(self):
        listener = self.listener(hours="06:00-23:00")
        with mock.patch.object(ms, "in_window", return_value=False):
            self.assertEqual(listener.run(), aq.EXIT_OK)
        self.assertEqual(listener.stop_reason, "window")

    def test_another_program_reading_the_messages_is_reported_and_the_bot_gives_up(self):
        listener = self.listener()
        self.batches = [(409, [])] * (aq.MAX_CONFLICTS + 2)
        with mock.patch.object(qb, "owner_alert") as alert:
            self.assertEqual(listener.run(), aq.EXIT_FAILED)
        alert.assert_called_once()
        self.assertIn("another program", alert.call_args[0][2])

    def test_network_trouble_is_survived(self):
        listener = self.listener(max_minutes=1)
        self.batches = [(None, []), (None, []), (200, [])]
        sleeps = []
        listener.sleep = sleeps.append
        original = listener.should_stop
        calls = {"n": 0}

        def should_stop():
            calls["n"] += 1
            if calls["n"] > 3:
                self.clock.now += 61
            return original()

        listener.should_stop = should_stop
        self.assertEqual(listener.run(), aq.EXIT_OK)
        self.assertEqual(sleeps, [3, 3])

    def test_one_broken_update_does_not_stop_the_bot(self):
        listener = self.listener(max_minutes=1)
        self.batches = [[{"update_id": 1, "callback_query": "not a dict"}, with_id(command(), 2)]]
        original = listener.should_stop
        calls = {"n": 0}

        def should_stop():
            calls["n"] += 1
            if calls["n"] > 1:
                self.clock.now += 61
            return original()

        listener.should_stop = should_stop
        with mock.patch.object(listener, "route", side_effect=[RuntimeError("boom"), None]) as route:
            self.assertEqual(listener.run(), aq.EXIT_OK)
        self.assertEqual(route.call_count, 2)
        self.assertEqual(listener.offset, 3)

    def test_leaderboards_are_checked_when_idle(self):
        listener = self.listener(max_minutes=1)
        with mock.patch.object(qb, "post_weekly_if_due") as weekly, mock.patch.object(qb, "post_monthly_if_due") as monthly:
            listener.maintenance()
        weekly.assert_called_once()
        monthly.assert_called_once()
        quiet = self.listener(persist=False)
        with mock.patch.object(qb, "post_weekly_if_due") as weekly:
            quiet.maintenance()
        weekly.assert_not_called()


class AdminFake(tc.FakeTelegram):
    """The commands test's fake Telegram, plus what the admin menu needs."""

    def __init__(self, admins):
        super().__init__()
        self.admins = set(admins)
        self.edits, self.answered = [], []

    def post(self, url, json=None, timeout=None):
        method = url.rsplit("/", 1)[-1]
        if method in ("getChatMember", "editMessageText", "answerCallbackQuery"):
            self.calls.append((method, json))
        if method == "getChatMember":
            status = "administrator" if json["user_id"] in self.admins | {4242} else "member"
            return tq.FakeResponse({"ok": True, "result": {"status": status}})
        if method == "getMe":
            return tq.FakeResponse({"ok": True, "result": {"id": 4242, "username": "OpenRankBot"}})
        if method == "getChat":
            return tq.FakeResponse({"ok": True, "result": {"id": GROUP, "title": "OpenRank", "type": "supergroup"}})
        if method == "getWebhookInfo":
            return tq.FakeResponse({"ok": True, "result": {"url": ""}})
        if method == "editMessageText":
            self.edits.append(json)
            return tq.FakeResponse({"ok": True, "result": True})
        if method == "answerCallbackQuery":
            self.answered.append(json)
            return tq.FakeResponse({"ok": True, "result": True})
        return super().post(url, json=json, timeout=timeout)


class EndToEndTests(tc.CommandCase):
    """The real quiz code against a fake Telegram: /startquiz -> quiz -> time -> quiz is posted and scored."""

    def setUp(self):
        super().setUp()
        self.fake = AdminFake({ADMIN})
        for patch in self.patches[-2:-1]:
            patch.stop()
        session = mock.patch.object(qb.requests, "Session", self.fake)
        session.start()
        self.addCleanup(session.stop)
        self.make_quiz("General Studies/Biology/01_Cell Structure", 3)
        tree = aq.build_tree(aq.default_catalog())                      # the menu as the real quiz files make it
        self.bio = next(i for i, node in tree.items() if node["name"] == "Biology")
        api = lambda method, payload: qb.call_telegram(self.fake, "tok", method, payload)          # noqa: E731
        self.menu = aq.AdminMenu(api, GROUP, OWNER, wall=lambda: NOW, token_factory=lambda: "tok1")
        self.replier = responder.Responder(api, qb.quiz_list_text, OWNER)
        ticks = iter(range(0, 10 ** 9))
        self.listener = aq.Listener("tok", str(GROUP), api, self.menu, self.replier, aq.real_fetch(self.fake, "tok"),
                                    persist=True, strategy="random", poll_seconds=1, sleep=lambda s: None,
                                    max_minutes=3, clock=lambda: float(next(ticks)))          # ends a stuck test
        original = self.listener.start

        def start_then_stop(request):
            original(request)
            self.listener.stop_reason = "test"

        self.listener.start = start_then_stop

    def queue(self, update):
        self.fake.add(with_id(update, self.fake.new_id()))

    def texts_to(self, chat_id):
        """Messages to a chat; the quiz uses CHAT_ID as text, the menu the number: both are the same chat."""
        return [m["text"] for m in self.fake.sent if str(m["chat_id"]) == str(chat_id)]

    def test_whole_conversation(self):
        self.queue(command(ADMIN))                                            # /startOpenRank in the group
        self.queue(press(f"aq:tok1:u:{self.bio}"))                            # subject Biology: its chapters
        self.queue(press(f"aq:tok1:h:{self.bio}:1"))                          # 01 Cell Structure (00 is first)
        self.queue(press(f"aq:tok1:n:{self.bio}:1:3"))                        # "All 3" questions
        self.queue(press(f"aq:tok1:t:{self.bio}:1:3:15"))                     # 15 seconds
        self.queue(press(f"aq:tok1:g:{self.bio}:1:3:15"))                     # Start

        def during_the_quiz(number):
            if number != 2:
                return
            self.queue(command(MEMBER))                                       # a member tries
            self.queue(command(ADMIN))                                        # an admin tries a second quiz
            self.queue(with_id({"message": {"chat": {"id": 55, "type": "private"}, "from": {"id": 55,
                                "first_name": "Ravi"}, "text": "/quizlists"}}, 0))

        self.fake.on_poll = during_the_quiz
        with mock.patch.object(qb, "post_weekly_if_due", return_value=True), \
                mock.patch.object(qb, "post_monthly_if_due", return_value=True):
            self.assertEqual(self.listener.run(), aq.EXIT_OK)

        calls = [m for m, _ in self.fake.calls]
        group_texts = self.texts_to(GROUP)
        # 1. the menu, then the quiz with the chosen time
        menu_message = next(m for m in self.fake.sent if m["chat_id"] == GROUP and "reply_markup" in m)
        self.assertEqual([b["text"] for b in buttons(menu_message["reply_markup"])][:1], ["General Studies \u203A"])
        self.assertIn("Starting Biology \u2013 Chapter 1: Cell Structure", self.fake.edits[-1]["text"])
        self.assertIn("Choose the subject", menu_message["text"])
        edited = [screen_text(e) for e in self.fake.edits]
        self.assertTrue(any("Choose the chapter" in t for t in edited))                  # the chapters were shown
        self.assertTrue(any("How many questions" in t for t in edited))                  # step 3 was shown
        self.assertTrue(any("How much time" in t for t in edited))                       # step 4 was shown
        self.assertTrue(any("Start this quiz now?" in t for t in edited))                # the summary was shown
        self.assertEqual(len(self.fake.polls), 3)
        self.assertTrue(all(poll["open_period"] == 15 for poll in self.fake.polls))
        self.assertLess(calls.index("editMessageText"), calls.index("sendPoll"))
        self.assertTrue(any("3 questions" in t and "15 seconds" in t for t in group_texts))      # the intro
        # 2. answered while the quiz was running (before the last question was posted)
        last_poll = max(i for i, c in enumerate(self.fake.calls) if c[0] == "sendPoll")

        def first_message(predicate):
            return next(i for i, c in enumerate(self.fake.calls) if c[0] == "sendMessage" and predicate(c[1]))

        self.assertLess(first_message(lambda m: "Only the admins" in m["text"]), last_poll)
        self.assertLess(first_message(lambda m: "running right now" in m["text"]), last_poll)
        self.assertLess(first_message(lambda m: m["chat_id"] == 55), last_poll)
        self.assertIn("Biology", self.fake.texts(55)[0])
        # 3. results, scores, statistics
        self.assertTrue(any("Meera" in t for t in group_texts))
        scores = json.loads(qb.SCORES_FILE.read_text(encoding="utf-8"))
        self.assertTrue(any(user["name"] == "Meera" for week in scores["weeks"].values()
                            for user in week["users"].values()))
        self.assertTrue(json.loads(qb.STATS_FILE.read_text(encoding="utf-8"))["questions"])
        # 4. everything read was confirmed; nothing is waiting for the next run
        waiting = [u for u in self.fake.updates if u["update_id"] < self.listener.offset]
        self.assertEqual(waiting, [])
        self.assertIsNone(qb.UPDATE_HOOK)

    def test_chapter_00_plays_questions_from_every_chapter_of_the_subject(self):
        self.write("quizzes/General Studies/Biology/02_Genetics.json",
                   [[f"Genetics question {i}?", ["a", "b", "c"], i % 3] for i in range(3)])
        self.queue(command(ADMIN))
        self.queue(press(f"aq:tok1:u:{self.bio}"))
        self.queue(press(f"aq:tok1:h:{self.bio}:0"))                          # 00 All chapters combined: 3 + 3 questions
        self.queue(press(f"aq:tok1:n:{self.bio}:0:6"))
        self.queue(press(f"aq:tok1:t:{self.bio}:0:6:10"))
        self.queue(press(f"aq:tok1:g:{self.bio}:0:6:10"))
        with mock.patch.object(qb, "post_weekly_if_due", return_value=True), \
                mock.patch.object(qb, "post_monthly_if_due", return_value=True):
            self.assertEqual(self.listener.run(), aq.EXIT_OK)
        asked = " ".join(poll["question"] for poll in self.fake.polls)
        self.assertEqual(len(self.fake.polls), 6)
        self.assertIn("Genetics question", asked)                                  # from chapter 02
        self.assertIn("Question number", asked)                                    # from chapter 01
        self.assertTrue(any("All chapters combined" in t for t in self.texts_to(GROUP)))
        self.assertTrue(all(poll["open_period"] == 10 for poll in self.fake.polls))

    def test_only_admins_start_anything(self):
        self.queue(command(MEMBER))
        self.queue(command(MEMBER, chat_id=MEMBER, chat_type="private"))
        self.listener.should_stop = lambda: "test" if self.fake.calls and self.listener.offset else ""
        with mock.patch.object(self.listener, "start") as start:
            self.listener.run()
        start.assert_not_called()
        self.assertEqual(self.fake.polls, [])
        replies = self.texts_to(GROUP) + self.texts_to(MEMBER)
        self.assertEqual(len(replies), 2)
        self.assertTrue(all("Only the admins" in t for t in replies))


class CollectorHookTests(unittest.TestCase):
    """quiz_bot.AnswerCollector hands non-answer updates to UPDATE_HOOK (used by the admin bot)."""

    class Session:
        def __init__(self, updates):
            self.updates = updates

        def post(self, url, json=None, timeout=None):
            return SimpleNamespace(status_code=200, json=lambda: {"ok": True, "result": self.updates})

    def collector(self, updates):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return qb.AnswerCollector(self.Session(updates), "T", True, Path(tmp.name) / "offset")

    def setUp(self):
        qb.COMMAND_INBOX.clear()
        self.addCleanup(qb.COMMAND_INBOX.clear)
        self.addCleanup(setattr, qb, "UPDATE_HOOK", qb.UPDATE_HOOK)

    UPDATES = [
        {"update_id": 1, "message": {"chat": {"id": 1, "type": "private"}, "text": "/start", "from": {"id": 1}}},
        {"update_id": 2, "poll_answer": {"poll_id": "p1", "user": {"id": 7, "first_name": "A"}, "option_ids": [1]}},
        {"update_id": 3, "callback_query": {"id": "c", "data": "aq:x:x", "from": {"id": 1}}},
    ]

    def test_without_a_hook_nothing_changes(self):
        qb.UPDATE_HOOK = None
        collector = self.collector(self.UPDATES)
        collector._read_once(1)
        self.assertEqual(len(qb.COMMAND_INBOX), 1)
        self.assertIn("p1", collector.answers)

    def test_hook_gets_everything_except_answers_after_the_answers_were_recorded(self):
        collector = self.collector(self.UPDATES)
        seen = []

        def hook(update):
            seen.append((update["update_id"], "p1" in collector.answers))
            return True

        qb.UPDATE_HOOK = hook
        collector._read_once(1)
        self.assertEqual(seen, [(1, True), (3, True)])                    # the answer was already recorded
        self.assertEqual(qb.COMMAND_INBOX, [])                             # handled: not kept
        self.assertEqual(collector.offset, 4)

    def test_an_unhandled_command_is_still_kept_and_a_failing_hook_is_harmless(self):
        collector = self.collector(self.UPDATES)
        qb.UPDATE_HOOK = lambda update: False
        collector._read_once(1)
        self.assertEqual(len(qb.COMMAND_INBOX), 1)
        qb.COMMAND_INBOX.clear()

        def boom(update):
            raise RuntimeError("boom")

        qb.UPDATE_HOOK = boom
        collector = self.collector(self.UPDATES)
        collector._read_once(1)
        self.assertEqual(len(qb.COMMAND_INBOX), 1)


class SettingsAndGitTests(unittest.TestCase):
    def env(self, **values):
        patcher = mock.patch.dict(os.environ, values, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_timers(self):
        self.env(ADMIN_TIMERS="")
        self.assertEqual(aq.env_timers(), (10, 15, 20, 30, 60))
        self.env(ADMIN_TIMERS="12, 30s ,12")
        self.assertEqual(aq.env_timers(), (12, 30))
        self.env(ADMIN_TIMERS="10,x")
        self.assertEqual(aq.env_timers(), (10, 15, 20, 30, 60))
        self.env(ADMIN_TIMERS="1,15")
        self.assertEqual(aq.env_timers(), (10, 15, 20, 30, 60))                    # 1 s is below the minimum

    def test_counts_and_strategy(self):
        self.env(ADMIN_COUNTS="", ADMIN_QUIZ_STRATEGY="")
        self.assertEqual((aq.env_counts(), aq.env_strategy()), ((10, 25, 50, 75, 100), "random"))
        self.env(ADMIN_COUNTS="50, 10 ,50", ADMIN_QUIZ_STRATEGY="Hardest")
        self.assertEqual((aq.env_counts(), aq.env_strategy()), ((10, 50), "hardest"))
        self.env(ADMIN_COUNTS="lots", ADMIN_QUIZ_STRATEGY="weird")
        self.assertEqual((aq.env_counts(), aq.env_strategy()), ((10, 25, 50, 75, 100), "random"))
        self.env(ADMIN_COUNTS="0,25")
        self.assertEqual(aq.env_counts(), (10, 25, 50, 75, 100))

    def test_the_estimate_is_the_documented_formula(self):
        expected = 100 * (15 + qb.POLL_GAP_SECONDS + 1) + 15 + qb.RESULT_GRACE_SECONDS + 20
        self.assertEqual(aq.estimate_seconds(100, 15), expected)
        self.assertGreater(aq.estimate_seconds(100, 20), aq.estimate_seconds(100, 10))
        self.assertGreater(aq.estimate_seconds(100, 15), aq.estimate_seconds(50, 15))

    def make_folder(self, files):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        good = json.dumps([["Question?", ["a", "b"], 0, ""]] * 3)
        for name, text in files.items():
            (folder / f"{name}.json").parent.mkdir(parents=True, exist_ok=True)
            (folder / f"{name}.json").write_text(good if text is None else text, encoding="utf-8")
        return folder

    def test_the_real_catalog_follows_the_folders_and_adds_chapter_00(self):
        folder = self.make_folder({
            "General Studies/Biology/03_Cell Structure": None, "General Studies/Biology/10_Ecology": None,
            "General Studies/Biology/02_Genetics": None, "General Studies/Biology/01_Intro": None,
            "English Vocabulary/Idioms/01_Idioms": None, "Computer Awareness/01_Networks": None,
            "Static GK/01_Ancient India": None, "Polity": None,                         # an older file, no folder
            "General Studies/Broken/01_Chapter": "not json", "General Studies/Empty/01_Chapter": "[]",
            ".hidden/Secret/01_Chapter": None})
        with mock.patch.object(qb, "QUIZ_DIR", folder):
            rows = aq.default_catalog()
        tree = aq.build_tree(rows)
        top = [tree[i]["name"] for i in tree[0]["children"]]
        self.assertEqual(top, ["Computer Awareness", "English Vocabulary", "General Studies", "Polity", "Static GK"])
        general = next(n for n in tree.values() if n["name"] == "General Studies")
        self.assertEqual([tree[i]["name"] for i in general["children"]], ["Biology"])      # broken / empty: left out
        biology = tree[general["children"][0]]["chapters"]
        self.assertEqual([(r["number"], r["chapter"]) for r in biology],
                         [(0, "All chapters combined"), (1, "Intro"), (2, "Genetics"), (3, "Cell Structure"),
                          (10, "Ecology")])                                               # 00 first, 2 before 10
        self.assertEqual(biology[0]["id"], "General Studies/Biology/00_All chapters combined")
        self.assertEqual(biology[0]["questions"], 1)                                       # the same question 5 times: 1
        self.assertEqual(biology[1]["id"], "General Studies/Biology/01_Intro")
        self.assertEqual(biology[1]["name"], "Biology \u2013 Chapter 1: Intro")
        polity = next(n for n in tree.values() if n["name"] == "Polity")["chapters"]
        self.assertEqual([(r["number"], r["chapter"], r["id"]) for r in polity], [(None, "All questions", "Polity")])
        self.assertNotIn("Secret", [n["name"] for n in tree.values()])

    def test_chapter_00_counts_each_question_once_across_chapters(self):
        one = json.dumps([["Same question?", ["a", "b"], 0, ""], ["Only in one?", ["a", "b"], 1, ""]])
        two = json.dumps([["Same question?", ["a", "b"], 0, ""], ["Only in two?", ["a", "b"], 0, ""]])
        folder = self.make_folder({"Maths/Algebra/01_Basics": one, "Maths/Algebra/02_More": two})
        with mock.patch.object(qb, "QUIZ_DIR", folder):
            rows = aq.default_catalog()
            combined = next(r for r in rows if r["number"] == 0)
            self.assertEqual(combined["questions"], 3)                                  # 4 minus the repeated one
            self.assertEqual(len(qb.load_quiz(combined["id"])), 4)                      # filter_valid drops the repeat

    def test_a_file_that_is_not_numbered_is_listed_on_its_own(self):
        folder = self.make_folder({"General Studies/Biology/Notes": None, "General Studies/Biology/01_Cells": None})
        with mock.patch.object(qb, "QUIZ_DIR", folder):
            tree = aq.build_tree(aq.default_catalog())
        names = sorted(n["name"] for n in tree.values() if n["name"])
        self.assertEqual(names, ["Biology", "General Studies", "Notes"])

    def test_older_and_new_files_of_one_subject_share_a_subject(self):
        rows = [row("Biology", 1, "Cells", 50), row("biology", None, "", 40)]
        rows[1]["subject"] = "biology"
        tree = aq.build_tree(rows)
        biology = next(n for n in tree.values() if n["name"] == "Biology")
        self.assertEqual([r["chapter"] for r in biology["chapters"]], ["Cells", "All questions"])   # numbered first

    def test_the_real_files_all_appear(self):
        tree = aq.build_tree(aq.default_catalog())
        subjects = [n for n in tree.values() if n["chapters"]]
        self.assertTrue(subjects)
        for subject in subjects:
            self.assertTrue(all(r["questions"] > 0 for r in subject["chapters"]))
            numbers = [r["number"] for r in subject["chapters"] if r["number"] is not None]
            if numbers:
                self.assertEqual(numbers[0], 0, subject["name"])                         # 00 is first everywhere

    def test_group_id_by_number_or_name(self):
        self.assertEqual(aq.resolve_group_id(FakeApi(), "-1001234567890"), -1001234567890)
        api = lambda method, payload: result(data={"result": {"id": -100777}})      # noqa: E731
        self.assertEqual(aq.resolve_group_id(api, "@OpenRank"), -100777)
        self.assertIsNone(aq.resolve_group_id(lambda m, p: result(False), "@Nope"))

    def test_git_is_left_alone_unless_asked(self):
        with mock.patch.dict(os.environ, {"ADMIN_COMMIT_DATA": ""}), mock.patch.object(subprocess, "run") as run:
            self.assertFalse(aq.commit_data("x"))
        run.assert_not_called()

    def test_scores_are_committed_when_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git = lambda *a: subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True, check=True)   # noqa: E731
            git("init", "-q")
            git("config", "user.email", "t@example.com")
            git("config", "user.name", "T")
            (repo / "scores.json").write_text("{}")
            git("add", "scores.json")
            git("commit", "-qm", "start")
            with mock.patch.dict(os.environ, {"ADMIN_COMMIT_DATA": "1"}), mock.patch.object(aq.time, "sleep"):
                self.assertFalse(aq.commit_data("nothing changed", repo))              # nothing to commit
                (repo / "scores.json").write_text('{"weeks": {}}')
                (repo / "other.txt").write_text("not a data file")
                self.assertFalse(aq.commit_data("Admin quiz: Test", repo))             # no remote: push fails
            log = git("log", "--format=%s").stdout.split("\n")
            self.assertIn("Admin quiz: Test", log)
            self.assertEqual(git("status", "--porcelain").stdout.strip(), "?? other.txt")   # only data files


class NameStructureTests(unittest.TestCase):
    """Quiz files named  <Subject>/NN_Chapter Name.json ."""

    def test_names_from_folders(self):
        cases = {"General Studies/Biology/03_Cell Structure": "Biology \u2013 Chapter 3: Cell Structure",
                 "Maths/10_Percentage": "Maths \u2013 Chapter 10: Percentage",
                 "English Vocabulary/Idioms/01_Idioms": "Idioms \u2013 Chapter 1: Idioms",
                 "General Studies/Biology/00_All chapters combined": "Biology \u2013 All chapters combined",
                 "Brand New/Topics/02_Something": "Topics \u2013 Chapter 2: Something",
                 "Loose file": "Loose file"}
        for quiz_id, expected in cases.items():
            self.assertEqual(qb.quiz_display_name(quiz_id), expected, quiz_id)

    def test_the_combined_id(self):
        self.assertEqual(qb.combined_id("General Studies/Biology"), "General Studies/Biology/00_All chapters combined")
        for yes in ("General Studies/Biology/00_All chapters combined", "A/00_x", "A/B/00_anything", "A/000_x"):
            self.assertTrue(qb.is_combined_id(yes), yes)
        for no in ("00_x", "A/01_x", "A/B/10_x", "A/x", "Biology"):
            self.assertFalse(qb.is_combined_id(no), no)

    def test_natural_order(self):
        names = ["Chapter 10", "chapter 2", "Chapter 1", "Chapter 21", "Chapter 3"]
        self.assertEqual(sorted(names, key=qb.natural_key),
                         ["Chapter 1", "chapter 2", "Chapter 3", "Chapter 10", "Chapter 21"])

    def test_quizlists_shows_one_line_per_subject_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Biology"
            folder.mkdir()
            good = json.dumps([[f"Question {i}?", ["a", "b"], 0, ""] for i in range(3)])
            for name in ("10_Ecology", "2_Genetics"):
                (folder / f"{name}.json").write_text(good, encoding="utf-8")
            with mock.patch.object(qb, "QUIZ_DIR", Path(tmp)):
                self.assertEqual(qb.quiz_list_text(), "Biology -\nBiology - 2 chapters, 6 questions")


class WindowTests(unittest.TestCase):
    def at(self, hour, minute=0):
        return datetime(2026, 12, 15, hour, minute, tzinfo=ms.IST)

    def test_window_inside_and_outside(self):
        self.assertTrue(ms.in_window("", self.at(3)))
        self.assertTrue(ms.in_window("always", self.at(3)))
        self.assertTrue(ms.in_window("06:00-23:00", self.at(6)))
        self.assertTrue(ms.in_window("06:00-23:00", self.at(22, 59)))
        self.assertFalse(ms.in_window("06:00-23:00", self.at(23)))
        self.assertFalse(ms.in_window("06:00-23:00", self.at(5, 59)))

    def test_window_across_midnight_and_other_timezones(self):
        for hour, expected in ((21, False), (22, True), (23, True), (0, True), (1, True), (2, False)):
            self.assertEqual(ms.in_window("22:00-02:00", self.at(hour)), expected, hour)
        utc = datetime(2026, 12, 15, 0, 30, tzinfo=timezone.utc)                       # 06:00 IST
        self.assertTrue(ms.in_window("06:00-23:00", utc))

    def test_bad_windows(self):
        for bad in ("9", "06:00", "06:00-", "06:00-06:00", "25:00-26:00", "a-b"):
            with self.subTest(bad=bad), self.assertRaises(ms.ScheduleError):
                ms.parse_window(bad)
        self.assertEqual(ms.parse_window("06:00 to 23:30"), ((6, 0), (23, 30)))

    def test_workflow_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            out.write_text("")
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out), "ADMIN_BOT_HOURS": "06:00-23:00"}):
                self.assertEqual(ms.window_check(self.at(12)), 0)
                self.assertEqual(ms.window_check(self.at(3)), 0)
            self.assertEqual(out.read_text().split(), ["inside=true", "inside=false"])
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out), "ADMIN_BOT_HOURS": "nonsense"}):
                self.assertEqual(ms.window_check(self.at(12)), 2)


if __name__ == "__main__":
    unittest.main()
