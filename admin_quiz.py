#!/usr/bin/env python3
"""The bot you run: it listens to Telegram, starts quizzes for admins and runs the daily timetable.

An admin sends /startOpenRank and taps subject, chapter, number of questions, time and Start. /stopOpenRank
stops a running quiz. The menu comes from the folders in quizzes/ (every subject also gets "00. All chapters
combined"). open_quiz.py does the same for every other group, channel and private chat, several at once.

It has to run all the time (.github/workflows/admin_bot.yml, or any computer: python admin_quiz.py), and only
ONE copy may run: Telegram allows one program per bot to read the incoming messages.
Settings are environment / repository variables: see SETUP.md.

    python admin_quiz.py                  listen
    python admin_quiz.py --preflight      check the token, group, rights, quiz files and settings
    python admin_quiz.py --dry-run        show the settings and the menu; send nothing
    python admin_quiz.py --test-chat      listen in TEST_CHAT_ID; nothing is saved
"""

import argparse
import hashlib
import json
import logging
import os
import random
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

import bot_hours as sched
import daily_schedule as daily
import quiz_bot as qb
import responder

logger = logging.getLogger("quiz_bot")

COMMAND = "startopenrank"               # compared without upper/lower case: /startOpenRank works
COMMAND_DISPLAY = "/startOpenRank"
STOP_COMMAND = "stopopenrank"
STOP_COMMAND_DISPLAY = "/stopOpenRank"
NEXT_QUIZ_HINT = True                    # after every finished quiz, remind the group how to start the next one
NEXT_QUIZ_TEXT = (f"\U0001F501 Want another round? Admins, tap {COMMAND_DISPLAY} to start the next quiz.")
SCHEDULE_POST_KEY = "schedule_post"      # scores.json: the pinned "Daily schedule" message (its text hash and id)
DAILY_OFF_KEY = "daily_off"              # scores.json: an admin switched the daily quizzes off for this group
LAST_QUIZ_KEY = "last_quiz"              # scores.json: the quiz an admin started last ("Repeat last")
DAILY_DONE_KEEP = 40                     # how many finished daily slots are remembered (to never post one twice)
TIDY_GROUP = True                        # delete the bot's own short-lived messages (see Listener.tidy)
TIDY_KEY = "ephemeral"                   # scores.json: messages to delete later (chat, id, time)
TIDY_MAX_HOURS = 36                      # delete them at the latest after this long (Telegram allows 48 hours)
PRACTICE_POLL_GAP = 2.0                  # seconds between the polls of the practice set (Telegram flood limit)
CALLBACK_PREFIX = "aq"                  # callback data: aq:<menu token>:<action>[:args]
DEFAULT_TIMERS: Tuple[int, ...] = (10, 15, 20)
DEFAULT_COUNTS: Tuple[int, ...] = (10, 25, 50, 75, 100)
ALL_QUESTIONS = "All questions"         # the one entry of a quiz that is not split into chapters
MENU_TTL_SECONDS = 600                  # an untouched menu stops working after 10 minutes
STALE_COMMAND_SECONDS = 300             # a /startOpenRank older than this (sent while the bot was off) is ignored
ADMIN_CACHE_SECONDS = 60                # how long "this person is an admin" is remembered
NOTICE_COOLDOWN_SECONDS = 60            # the same "admins only" / "busy" answer is not repeated sooner
SUBJECT_PAGE_SIZE = 20                  # subject buttons per page (2 per row)
CHAPTER_PAGE_SIZE = 10                  # chapter buttons per page (1 per row)
LABEL_LENGTH = 30
CHAPTER_LABEL_LENGTH = 48
POLL_SECONDS = 5                        # long-poll length; a shutdown request waits at most this long
MAINTENANCE_SECONDS = 900               # how often the weekly/monthly leaderboard check runs while idle
MAX_CONFLICTS = 12                      # 409s in a row (another program reads the updates) before giving up
DATA_FILES = ("scores.json", "stats.json", "alerts.json", "chats", "admins.json")
PROGRESS_FILE = qb.BASE_DIR / ".admin_quiz_progress.json"     # what a running quiz has done so far (crash recovery)
RECOVERY_MAX_HOURS = 12                 # an interrupted quiz older than this is not scored any more
HEARTBEAT_SECONDS = 60                  # how often the "I am alive" ping is sent (HEARTBEAT_URL)
HEARTBEAT_STALE_SECONDS = 180           # no ping if the bot itself has been silent this long (it is stuck)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2

Api = Callable[[str, Dict[str, Any]], Any]


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

def env_timers() -> Tuple[int, ...]:
    raw = os.environ.get("ADMIN_TIMERS", "").strip()
    if not raw:
        return DEFAULT_TIMERS
    found: List[int] = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip().lower().rstrip("s").strip()
        if not part:
            continue
        if not part.isdigit() or not qb.MIN_TIMER <= int(part) <= qb.MAX_TIMER:
            logger.warning("ADMIN_TIMERS: %r is not a number of seconds between %d and %d; using %s.",
                           part, qb.MIN_TIMER, qb.MAX_TIMER, ",".join(map(str, DEFAULT_TIMERS)))
            return DEFAULT_TIMERS
        if int(part) not in found:
            found.append(int(part))
    return tuple(found[:6]) or DEFAULT_TIMERS


def env_counts() -> Tuple[int, ...]:
    raw = os.environ.get("ADMIN_COUNTS", "").strip()
    if not raw:
        return DEFAULT_COUNTS
    found: List[int] = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit() or not 1 <= int(part) <= 500:
            logger.warning("ADMIN_COUNTS: %r is not a number of questions between 1 and 500; using %s.",
                           part, ",".join(map(str, DEFAULT_COUNTS)))
            return DEFAULT_COUNTS
        if int(part) not in found:
            found.append(int(part))
    return tuple(sorted(found)[:6]) or DEFAULT_COUNTS


def env_strategy() -> str:
    raw = os.environ.get("ADMIN_QUIZ_STRATEGY", "").strip().lower()
    return raw if raw in qb.STRATEGIES else "random"


def estimate_seconds(count: int, timer: int) -> int:
    """About how long a quiz of `count` questions takes (the poll time plus the gaps and the result)."""
    gap = timer + qb.POLL_GAP_SECONDS
    return int(count * (gap + 1) + timer + qb.RESULT_GRACE_SECONDS + 20)


def default_catalog() -> List[Dict[str, Any]]:
    """Every quiz that can be played, as menu rows. The folders under quizzes/ are the menu:

        quizzes/General Studies/Biology/01_Cell.json     group "General Studies", subject "Biology", chapter 1
        quizzes/Computer Awareness/01_Input Output.json  subject "Computer Awareness", chapter 1

    Each subject also gets a virtual chapter 00, "All chapters combined", made of all its chapter files.
    A file straight in quizzes/ (no folder, an older name such as 'Biology') is a subject of its own with
    one entry, 'All questions'.
    """
    rows: List[Dict[str, Any]] = []
    folders: Dict[str, List[Dict[str, Any]]] = {}
    for row in qb.quiz_catalog():
        if row["error"] or row["questions"] <= 0:
            continue
        quiz_id = row["id"]
        folder, _slash, stem = quiz_id.rpartition("/")
        parts = folder.split("/") if folder else []
        match = qb._CHAPTER_STEM.match(stem)
        if parts and match and int(match.group(1)) != qb.COMBINED_NUMBER:
            subject = parts[-1]
            entry = {"id": quiz_id, "path": parts[:-1] + [subject], "subject": subject,
                     "number": int(match.group(1)), "chapter": match.group(2).strip() or stem,
                     "name": qb.quiz_display_name(quiz_id), "questions": row["questions"]}
            folders.setdefault(folder, []).append(entry)
        else:                                          # an older file, or a file without a chapter number
            subject = qb.quiz_display_name(quiz_id) if not parts else stem
            entry = {"id": quiz_id, "path": parts + [subject] if parts else [subject], "subject": subject,
                     "number": None, "chapter": ALL_QUESTIONS, "name": qb.quiz_display_name(quiz_id),
                     "questions": row["questions"]}
        rows.append(entry)
    for folder, chapters in folders.items():          # chapter 00 of every subject folder
        virtual = qb.combined_id(folder)
        valid, _invalid, error = qb.inspect_quiz(virtual)
        if error or valid <= 0:
            continue
        rows.append({"id": virtual, "path": chapters[0]["path"], "subject": chapters[0]["subject"],
                     "number": qb.COMBINED_NUMBER, "chapter": qb.COMBINED_NAME,
                     "name": qb.quiz_display_name(virtual), "questions": valid})
    return rows


def _chapter_order(row: Dict[str, Any]) -> Tuple[Any, ...]:
    return (row["number"] is None, row["number"] or 0, qb.natural_key(row["chapter"]))


def build_tree(rows: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """The menu as a tree: {node id: {"id", "name", "parent", "children": [ids], "chapters": [rows]}}.

    Node 0 is the top. A node with chapters is a subject; a node with children is a group of subjects.
    Groups, subjects A-Z; chapters 00 first, then by number (2 before 10).
    """
    nodes: Dict[int, Dict[str, Any]] = {0: {"id": 0, "name": "", "parent": 0, "children": [], "chapters": []}}
    known: Dict[Tuple[str, ...], int] = {(): 0}

    def node_for(parts: List[str]) -> int:
        key = tuple(part.casefold() for part in parts)
        if key not in known:
            parent = node_for(parts[:-1])
            node_id = len(nodes)
            nodes[node_id] = {"id": node_id, "name": parts[-1], "parent": parent, "children": [], "chapters": []}
            nodes[parent]["children"].append(node_id)
            known[key] = node_id
        return known[key]

    for row in rows:
        nodes[node_for(row["path"])]["chapters"].append(row)
    for node in nodes.values():
        node["children"].sort(key=lambda i: qb.natural_key(nodes[i]["name"]))
        node["chapters"].sort(key=_chapter_order)
    return nodes


# --------------------------------------------------------------------------- #
# The menu: /startOpenRank -> subject -> chapter -> how many questions -> how much time -> start
# --------------------------------------------------------------------------- #

@dataclass
class StartRequest:
    """What the admin chose; the listener then runs it."""
    quiz_id: str
    name: str
    timer: int
    questions: int
    user_id: int
    user_name: str
    chat_id: int
    message_id: int
    auto: bool = False               # started by the daily timetable, not by an admin
    label: str = ""                  # e.g. "Morning quiz" (shown in the intro of an automatic quiz)
    target: Optional[int] = None     # the chat the quiz runs in (None: the home group)
    kind: str = ""                   # that chat's Telegram type, when it is not the home group


@dataclass
class _Menu:
    token: str
    chat_id: int
    message_id: int
    user_id: int
    nodes: Dict[int, Dict[str, Any]]
    touched: float


def _label(text: str, limit: int = LABEL_LENGTH) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def _user_name(user: Dict[str, Any]) -> str:
    name = " ".join(str(user[k]) for k in ("first_name", "last_name") if user.get(k))
    return name or str(user.get("username") or user.get("id") or "an admin")


def _questions(count: int) -> str:
    return f"{count} question{'' if count == 1 else 's'}"


def _pages(total: int, size: int) -> int:
    return max(1, -(-total // size))


class AdminMenu:
    """The conversation with the admin. Talks to Telegram only through `api(method, payload)`.

    Every button carries everything it needs (subject, chapter, number of questions ...), so an old
    button that is still on somebody's screen can never start the wrong thing.
    """

    def __init__(self, api: Api, group_id: int, owner_id: Optional[int] = None,
                 catalog: Callable[[], List[Dict[str, Any]]] = default_catalog,
                 timers: Tuple[int, ...] = DEFAULT_TIMERS, counts: Tuple[int, ...] = DEFAULT_COUNTS,
                 ttl: float = MENU_TTL_SECONDS, clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time,
                 token_factory: Callable[[], str] = lambda: secrets.token_hex(4),
                 bot_username: Optional[str] = None,
                 stop_callback: Optional[Callable[[], None]] = None):
        self.api = api
        self.stop_callback = stop_callback
        # The quiz an admin started last ({"quiz_id", "name", "questions", "timer"}): offered as "Repeat last".
        self.last: Optional[Dict[str, Any]] = None
        self.load_last: Optional[Callable[[], Optional[Dict[str, Any]]]] = None
        self.where = ""                     # shown in the menu: the chat the quiz will be posted in
        self.kind = ""                      # that chat's Telegram type, when it is not the home group
        # The daily on/off button: daily_switch(flip) returns whether the daily quizzes are on.
        self.daily_switch: Optional[Callable[[bool], bool]] = None
        self.bot_username = (bot_username or "").lstrip("@").lower() or None
        self.group_id = group_id
        self.owner_id = owner_id
        self.catalog = catalog
        self.timers = tuple(timers) or DEFAULT_TIMERS
        self.counts = tuple(sorted(set(counts))) or DEFAULT_COUNTS
        self.ttl = ttl
        self.clock = clock
        self.wall = wall
        self.token_factory = token_factory
        self.menu: Optional[_Menu] = None
        self._admins: Dict[int, Tuple[bool, float]] = {}
        self._notices: Dict[Tuple[int, int], float] = {}

    # ----- which updates are ours -------------------------------------------------- #
    def handles(self, update: Dict[str, Any]) -> bool:
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            return str(callback.get("data") or "").startswith(CALLBACK_PREFIX + ":")
        message = update.get("message")
        if isinstance(message, dict) and isinstance(message.get("text"), str):
            text = message["text"]
            if responder.parse_command(text)[0] not in (COMMAND, STOP_COMMAND):   # ignores upper/lower case
                return False
            head = text.strip().split(None, 1)[0]                    # "/startOpenRank@SomeBot": only if it is us
            target = head.split("@", 1)[1].lower() if "@" in head else ""
            return not (target and self.bot_username and target != self.bot_username)
        return False

    def handle(self, update: Dict[str, Any], busy: Optional[str] = None) -> Optional[StartRequest]:
        """Process one update; returns a StartRequest when the admin has chosen everything.

        `busy` is the name of the quiz that is running right now, if any: nothing new can start, and
        /stopOpenRank stops it.
        """
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            return self._on_callback(callback, busy)
        message = update.get("message")
        if isinstance(message, dict):
            if responder.parse_command(str(message.get("text") or ""))[0] == STOP_COMMAND:
                self._on_stop(message, busy)
                return None
            return self._on_command(message, busy)
        return None

    # ----- who is an admin --------------------------------------------------------- #
    def is_admin(self, user_id: int) -> bool:
        if self.owner_id is not None and user_id == self.owner_id:
            return True
        known = self._admins.get(user_id)
        now = self.clock()
        if known is not None and now - known[1] < ADMIN_CACHE_SECONDS:
            return known[0]
        result = self.api("getChatMember", {"chat_id": self.group_id, "user_id": user_id})
        member = result.data.get("result") if result.ok else None
        if not isinstance(member, dict):
            logger.warning("Could not check whether user %s is an admin (is the bot a member of the group?).",
                           user_id)
            return False
        admin = member.get("status") in ("creator", "administrator")
        self._admins[user_id] = (admin, now)
        return admin

    # ----- /startOpenRank and /stopOpenRank ---------------------------------------- #
    def _sender(self, message: Dict[str, Any]) -> Optional[Tuple[int, int, Dict[str, Any]]]:
        """(chat id, user id, user) when an ADMIN sent this command in a chat we serve; otherwise None.

        Non-admins get a short refusal (at most once a minute).
        """
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            return None
        if chat_id != self.group_id and chat.get("type") != "private":
            return None                                   # some other group: not ours
        date = message.get("date")
        if isinstance(date, (int, float)) and self.wall() - date > STALE_COMMAND_SECONDS:
            return None                                   # sent while the bot was off: do not act on it now
        user = message.get("from") if isinstance(message.get("from"), dict) else {}
        sender_chat = message.get("sender_chat") if isinstance(message.get("sender_chat"), dict) else {}
        # An admin who posts anonymously writes "as the group": only admins can do that.
        anonymous = chat_id == self.group_id and sender_chat.get("id") == chat_id
        user_id = user.get("id")
        if anonymous:
            return chat_id, 0, user
        if not isinstance(user_id, int) or user.get("is_bot"):
            return None
        if not self.is_admin(user_id):
            self._notice(chat_id, user_id, "\u26D4 Only the admins of the group can do that.")
            return None
        return chat_id, user_id, user

    def _on_command(self, message: Dict[str, Any], busy: Optional[str]) -> Optional[StartRequest]:
        sender = self._sender(message)
        if sender is None:
            return None
        chat_id, user_id, user = sender
        if busy:
            self._notice(chat_id, user_id, f"\u23F3 A quiz is running right now ({busy}). "
                                           f"Wait until it ends, or send {STOP_COMMAND_DISPLAY} to stop it.")
            return None
        nodes = build_tree(self.catalog())
        if len(nodes) == 1:
            self._notice(chat_id, user_id, "No quiz is available right now.")
            return None
        self._close_old("This menu was replaced by a newer one.")
        if self.load_last is not None:
            self.last = self.load_last()
        menu = _Menu(token=self.token_factory(), chat_id=chat_id, message_id=0, user_id=user_id,
                     nodes=nodes, touched=self.clock())
        text, markup = self._list_view(menu, 0, 0)
        result = self.api("sendMessage", {"chat_id": chat_id, "text": text, "reply_markup": markup})
        message_data = result.data.get("result") if result.ok else None
        if not isinstance(message_data, dict) or not isinstance(message_data.get("message_id"), int):
            logger.warning("Could not post the quiz menu to chat %s.", chat_id)
            return None
        menu.message_id = message_data["message_id"]
        self.menu = menu
        logger.info("Quiz menu opened by %s in chat %s.", _user_name(user) if user else "an admin", chat_id)
        return None

    def _on_stop(self, message: Dict[str, Any], busy: Optional[str]) -> None:
        sender = self._sender(message)
        if sender is None:
            return
        chat_id, user_id, user = sender
        if not busy:
            self._notice(chat_id, user_id, "No quiz is running right now.")
            return
        if self.stop_callback is not None:
            self.stop_callback()
        logger.info("Quiz stopped by %s.", _user_name(user) if user else "an admin")
        self._notice(chat_id, user_id, f"\u23F9 Stopping {busy}: no more questions will be posted. The question "
                                       "that is open now stays open until its time is up, then the results follow.")

    # ----- the buttons ------------------------------------------------------------- #
    def _on_callback(self, callback: Dict[str, Any], busy: Optional[str]) -> Optional[StartRequest]:
        callback_id = callback.get("id")
        user = callback.get("from") if isinstance(callback.get("from"), dict) else {}
        parts = str(callback.get("data") or "").split(":")

        def answer(text: Optional[str] = None, alert: bool = False) -> None:
            payload: Dict[str, Any] = {"callback_query_id": callback_id}
            if text:
                payload.update({"text": text, "show_alert": alert})
            self.api("answerCallbackQuery", payload)

        menu = self.menu
        if menu is None or len(parts) < 3 or parts[1] != menu.token:
            answer(f"This menu has expired. Send {COMMAND_DISPLAY} again.", True)
            return None
        if self.clock() - menu.touched > self.ttl:
            self._close_old("This menu expired.")
            answer(f"This menu has expired. Send {COMMAND_DISPLAY} again.", True)
            return None
        user_id = user.get("id")
        if not isinstance(user_id, int) or not self.is_admin(user_id):
            answer("Only the admins of the group can use this menu.", True)
            return None
        if parts[2] == "d" and self.daily_switch is not None:       # allowed while a quiz runs, too
            menu.touched = self.clock()
            on = self.daily_switch(True)
            self._edit(menu, *self._list_view(menu, 0, 0))
            answer(f"Daily quizzes are now {'on' if on else 'off'}.")
            return None
        if busy:
            answer("A quiz is running right now. Please wait until it ends.", True)
            return None
        menu.touched = self.clock()

        action, args = parts[2], parts[3:]
        try:
            if action == "x":                                           # cancel
                self.menu = None
                self._edit(menu, f"Cancelled. Send {COMMAND_DISPLAY} to start again.", None)
            elif action == "s":                                         # a list of folders (a page of it)
                self._edit(menu, *self._list_view(menu, int(args[0]), int(args[1])))
            elif action == "u":                                         # a folder was chosen
                node = self._node(menu, int(args[0]))
                if node["children"]:                                    # a group: show its subjects
                    self._edit(menu, *self._list_view(menu, node["id"], 0))
                elif len(node["chapters"]) == 1:                        # nothing to choose: go on
                    self._edit(menu, *self._count_view(menu, node["id"], 0))
                else:
                    self._edit(menu, *self._chapters_view(menu, node["id"], 0))
            elif action == "c":                                         # the chapter list (a page of it)
                self._edit(menu, *self._chapters_view(menu, int(args[0]), int(args[1])))
            elif action == "h":                                         # a chapter was chosen
                self._edit(menu, *self._count_view(menu, int(args[0]), int(args[1])))
            elif action == "n":                                         # the number of questions was chosen
                subject_index, chapter_index, count = int(args[0]), int(args[1]), int(args[2])
                row = self._chapter(menu, subject_index, chapter_index)
                if count not in [value for value, _label_text in self._count_choices(row["questions"])]:
                    raise ValueError("no such number of questions")
                self._edit(menu, *self._timer_view(menu, subject_index, chapter_index, count))
            elif action == "t":                                         # the time was chosen: ask to confirm
                subject_index, chapter_index, count, seconds = (int(a) for a in args[:4])
                self._check_choice(menu, subject_index, chapter_index, count, seconds)
                self._edit(menu, *self._confirm_view(menu, subject_index, chapter_index, count, seconds))
            elif action == "r":                                         # repeat the quiz started last
                subject_index, chapter_index, count, seconds = self._locate_last(menu)
                self._edit(menu, *self._confirm_view(menu, subject_index, chapter_index, count, seconds))
            elif action == "g":                                         # confirmed: go
                subject_index, chapter_index, count, seconds = (int(a) for a in args[:4])
                row = self._check_choice(menu, subject_index, chapter_index, count, seconds)
                self.menu = None
                self._edit(menu, f"\u2705 Starting {row['name']}: {_questions(count)}, {seconds} seconds each.",
                           None)
                answer()
                return StartRequest(quiz_id=row["id"], name=row["name"], timer=seconds, questions=count,
                                    user_id=user_id, user_name=_user_name(user), chat_id=menu.chat_id,
                                    message_id=menu.message_id)
            else:
                raise ValueError("unknown button")
        except (ValueError, IndexError):
            answer("That button does not work any more.", True)
            return None
        answer()
        return None

    # ----- looking things up ------------------------------------------------------- #
    @staticmethod
    def _node(menu: _Menu, node_id: int) -> Dict[str, Any]:
        if node_id not in menu.nodes or node_id == 0:
            raise ValueError("no such folder")
        return menu.nodes[node_id]

    def _chapter(self, menu: _Menu, node_id: int, chapter_index: int) -> Dict[str, Any]:
        chapters = self._node(menu, node_id)["chapters"]
        if not 0 <= chapter_index < len(chapters):
            raise ValueError("no such chapter")
        return chapters[chapter_index]

    @staticmethod
    def _path_name(menu: _Menu, node_id: int) -> str:
        """'General Studies \u203A Biology' for a subject inside a group."""
        names = []
        while node_id:
            names.append(menu.nodes[node_id]["name"])
            node_id = menu.nodes[node_id]["parent"]
        return " \u203A ".join(reversed(names))

    def _check_choice(self, menu: _Menu, subject_index: int, chapter_index: int, count: int,
                      seconds: int) -> Dict[str, Any]:
        """The chapter row, after checking that the number of questions and the time are real choices."""
        row = self._chapter(menu, subject_index, chapter_index)
        if count not in [value for value, _text in self._count_choices(row["questions"])] or seconds not in self.timers:
            raise ValueError("no such choice")
        return row

    def _locate_last(self, menu: _Menu) -> Tuple[int, int, int, int]:
        """Where the quiz started last is in this menu, with its number of questions and time."""
        last = self.last
        if not last:
            raise ValueError("nothing to repeat")
        for node_id, node in menu.nodes.items():
            for chapter_index, row in enumerate(node["chapters"]):
                if row["id"] == last["quiz_id"]:
                    self._check_choice(menu, node_id, chapter_index, last["questions"], last["timer"])
                    return node_id, chapter_index, last["questions"], last["timer"]
        raise ValueError("that quiz is gone")

    def _count_choices(self, available: int) -> List[Tuple[int, str]]:
        """The numbers of questions to offer for a chapter with `available` questions.

        The usual choices that fit, plus 'All N' when the chapter has fewer questions than the largest
        choice and N is not one of the choices.
        """
        choices = [(value, str(value)) for value in self.counts if value <= available]
        if available < max(self.counts) and available not in [value for value, _l in choices]:
            choices.append((available, f"All {available}"))
        return sorted(choices)

    # ----- what the menu looks like ------------------------------------------------ #
    def _list_view(self, menu: _Menu, parent_id: int, page: int) -> Tuple[str, Dict[str, Any]]:
        """The subjects and groups inside one folder (parent 0 is the top)."""
        parent = menu.nodes.get(parent_id) or menu.nodes[0]
        parent_id = parent["id"]
        children = parent["children"]
        pages = _pages(len(children), SUBJECT_PAGE_SIZE)
        page = min(max(page, 0), pages - 1)
        first = page * SUBJECT_PAGE_SIZE
        buttons = []
        for node_id in children[first:first + SUBJECT_PAGE_SIZE]:
            node = menu.nodes[node_id]
            label = node["name"] + (" \u203A" if node["children"] else "")        # a group opens another list
            buttons.append({"text": _label(label), "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:u:{node_id}"})
        keyboard = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        if self.last and page == 0 and parent_id == 0:
            last = self.last
            again = f"\U0001F501 Repeat last: {last['name']} \u00B7 {last['questions']} Q \u00B7 {last['timer']} s"
            keyboard.insert(0, [{"text": _label(again, CHAPTER_LABEL_LENGTH + 12),
                                 "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:r"}])
        nav = self._nav(menu, "s", f"{parent_id}:", page, pages)
        if nav:
            keyboard.append(nav)
        if self.daily_switch is not None and not parent_id:
            state = "ON \u2013 tap to turn off" if self.daily_switch(False) else "OFF \u2013 tap to turn on"
            keyboard.append([{"text": f"\U0001F4C5 Daily quizzes: {state}",
                              "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:d"}])
        bottom = [self._cancel(menu)]
        if parent_id:
            bottom.insert(0, {"text": "\u2B05 Back",
                              "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:s:{parent['parent']}:0"})
        keyboard.append(bottom)
        suffix = f"  (page {page + 1} of {pages})" if pages > 1 else ""
        heading = self._path_name(menu, parent_id)
        if not parent_id:
            heading = "Start a quiz" + (f" \u00B7 {self.where}" if self.where else "")
        return f"\U0001F3AF {heading}{suffix}\n\nChoose the subject:", {"inline_keyboard": keyboard}

    def _chapters_view(self, menu: _Menu, node_id: int, page: int) -> Tuple[str, Dict[str, Any]]:
        node = self._node(menu, node_id)
        chapters = node["chapters"]
        pages = _pages(len(chapters), CHAPTER_PAGE_SIZE)
        page = min(max(page, 0), pages - 1)
        first = page * CHAPTER_PAGE_SIZE
        keyboard = []
        for i, row in enumerate(chapters[first:first + CHAPTER_PAGE_SIZE]):
            label = row["chapter"] if row["number"] is None else f"{row['number']:02d}. {row['chapter']}"
            size = f" \u00B7 {row['questions']}"
            keyboard.append([{"text": _label(label, CHAPTER_LABEL_LENGTH - len(size)) + size,
                              "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:h:{node_id}:{first + i}"}])
        nav = self._nav(menu, "c", f"{node_id}:", page, pages)
        if nav:
            keyboard.append(nav)
        keyboard.append([{"text": "\u2B05 Back",
                          "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:s:{node['parent']}:0"}, self._cancel(menu)])
        suffix = f"  (page {page + 1} of {pages})" if pages > 1 else ""
        return (f"\U0001F3AF {self._path_name(menu, node_id)}{suffix}\n\nChoose the chapter:",
                {"inline_keyboard": keyboard})

    def _count_view(self, menu: _Menu, subject_index: int, chapter_index: int) -> Tuple[str, Dict[str, Any]]:
        row = self._chapter(menu, subject_index, chapter_index)
        node = self._node(menu, subject_index)
        back = (f"s:{node['parent']}:0" if len(node["chapters"]) == 1 else f"c:{subject_index}:0")
        keyboard = [[{"text": label, "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:n:{subject_index}:"
                                                      f"{chapter_index}:{value}"}
                     for value, label in self._count_choices(row["questions"])],
                    [{"text": "\u2B05 Back", "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:{back}"},
                     self._cancel(menu)]]
        return (f"\U0001F3AF {row['name']}\n{_questions(row['questions'])} available\n\n"
                "How many questions do you want?", {"inline_keyboard": keyboard})

    def _timer_view(self, menu: _Menu, subject_index: int, chapter_index: int,
                    count: int) -> Tuple[str, Dict[str, Any]]:
        row = self._chapter(menu, subject_index, chapter_index)
        keyboard = [[{"text": f"{seconds} s", "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:t:{subject_index}:"
                                                               f"{chapter_index}:{count}:{seconds}"}
                     for seconds in self.timers],
                    [{"text": "\u2B05 Back", "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:h:{subject_index}:"
                                                              f"{chapter_index}"},
                     self._cancel(menu)]]
        return (f"\U0001F3AF {row['name']}\n{_questions(count)}\n\nHow much time for each question?",
                {"inline_keyboard": keyboard})

    def _confirm_view(self, menu: _Menu, subject_index: int, chapter_index: int, count: int,
                      seconds: int) -> Tuple[str, Dict[str, Any]]:
        row = self._chapter(menu, subject_index, chapter_index)
        minutes = max(1, round(estimate_seconds(count, seconds) / 60))
        keyboard = [[{"text": "\u25B6 Start", "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:g:{subject_index}:"
                                                              f"{chapter_index}:{count}:{seconds}"}],
                    [{"text": "\u2B05 Back", "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:n:{subject_index}:"
                                                              f"{chapter_index}:{count}"},
                     self._cancel(menu)]]
        where = f"\n\U0001F4CD {self.where}" if self.where else ""
        return (f"\U0001F3AF {row['name']}\n{_questions(count)} \u00B7 {seconds} s each \u00B7 about {minutes} min"
                f"{where}\n\nStart this quiz now?", {"inline_keyboard": keyboard})

    @staticmethod
    def _cancel(menu: _Menu) -> Dict[str, str]:
        return {"text": "\u2716 Cancel", "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:x"}

    @staticmethod
    def _nav(menu: _Menu, action: str, prefix: str, page: int, pages: int) -> List[Dict[str, str]]:
        def data(target: int) -> str:
            return f"{CALLBACK_PREFIX}:{menu.token}:{action}:{prefix}{target}"

        nav = []
        if page > 0:
            nav.append({"text": "\u2B05 Previous", "callback_data": data(page - 1)})
        if page < pages - 1:
            nav.append({"text": "Next \u27A1", "callback_data": data(page + 1)})
        return nav

    def _edit(self, menu: _Menu, text: str, markup: Optional[Dict[str, Any]]) -> None:
        payload = {"chat_id": menu.chat_id, "message_id": menu.message_id, "text": text,
                   "reply_markup": markup if markup is not None else {"inline_keyboard": []}}
        self.api("editMessageText", payload)          # "message is not modified" is harmless

    def _close_old(self, text: str) -> None:
        if self.menu is not None:
            self._edit(self.menu, text + f" Send {COMMAND_DISPLAY} to start again.", None)
            self.menu = None

    def _notice(self, chat_id: int, user_id: int, text: str) -> None:
        """A short answer, not repeated to the same person within a minute (spam guard)."""
        key, now = (chat_id, user_id), self.clock()
        last = self._notices.get(key)
        if last is not None and now - last < NOTICE_COOLDOWN_SECONDS:
            return
        self._notices[key] = now
        if len(self._notices) > 500:
            self._notices = {k: v for k, v in self._notices.items() if now - v < NOTICE_COOLDOWN_SECONDS}
        self.api("sendMessage", {"chat_id": chat_id, "text": text})


# --------------------------------------------------------------------------- #
# Saving to git (only when the workflow asks for it)
# --------------------------------------------------------------------------- #

def commit_data(message: str, directory: Path = qb.BASE_DIR) -> bool:
    """Commit and push scores.json, stats.json and alerts.json. Never raises; returns True if pushed.

    Switched on by ADMIN_COMMIT_DATA=1 (the GitHub workflow). Without it nothing happens, so running the
    bot on your own computer never touches git.
    """
    if os.environ.get("ADMIN_COMMIT_DATA", "").strip() != "1":
        return False

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-c", "user.name=github-actions[bot]",
                               "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com", *args],
                              cwd=directory, capture_output=True, text=True, timeout=120)

    try:
        existing = [name for name in DATA_FILES if (directory / name).exists()]
        if not existing or git("add", *existing).returncode != 0:
            return False
        if git("diff", "--cached", "--quiet").returncode == 0:
            return False                                           # nothing changed
        if git("commit", "-m", message).returncode != 0:
            return False
        for _attempt in range(3):
            git("pull", "--rebase", "--autostash")
            pushed = git("push")
            if pushed.returncode == 0:
                return True
            time.sleep(3)
        logger.warning("Could not push the saved scores to git; they stay on this run's disk.")
    except Exception:
        logger.exception("Could not save to git (the quizzes are not affected).")
    return False


# --------------------------------------------------------------------------- #
# Crash recovery: what a running quiz has done so far
# --------------------------------------------------------------------------- #

class ProgressStore:
    """Saves the state of the quiz that is running, so the scores survive a crash or a restart.

    The file holds the questions already posted and who answered what, with the time each person took
    (not the clock time, which means nothing after a restart). It is deleted when the quiz is finished and scored.
    """

    def __init__(self, path: Path = PROGRESS_FILE):
        self.path = path

    def save(self, meta: Dict[str, Any], polls: List[Any], collector: Any) -> None:
        by_id = {poll.poll_id: poll for poll in polls if poll.poll_id}
        answers: Dict[str, Dict[str, Any]] = {}
        for poll_id, per_user in collector.answers.items():
            poll = by_id.get(poll_id)
            if poll is None:
                continue
            answers[poll_id] = {str(user_id): [name, list(chosen), round(max(0.0, received - poll.sent_at), 3)]
                                for user_id, (name, chosen, received) in per_user.items()}
        data = {"version": 1, "saved": datetime.now(timezone.utc).isoformat(timespec="seconds"), "meta": meta,
                "polls": [{"poll_id": poll.poll_id, "question": poll.question, "correct_index": poll.correct_index,
                           "correct_text": poll.correct_text, "qid": poll.qid} for poll in polls if poll.poll_id],
                "answers": answers}
        qb.save_data(self.path, data, "If the bot stops now, this quiz's scores cannot be recovered.",
                     level=logging.WARNING)

    def load(self) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("meta"), dict)
                or not isinstance(data.get("polls"), list) or not isinstance(data.get("answers"), dict)):
            return None
        return data

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not delete %s.", self.path)


def rebuild(snapshot: Dict[str, Any]) -> Tuple[List[Any], Any]:
    """The polls and an answer collector rebuilt from a saved snapshot (times are seconds taken)."""
    polls = [qb.SentPoll(poll_id=item["poll_id"], question=item["question"], correct_index=int(item["correct_index"]),
                         correct_text=item["correct_text"], sent_at=0.0, qid=item["qid"])
             for item in snapshot["polls"]]
    collector = qb.AnswerCollector(None, "", True, Path(os.devnull))
    for poll_id, per_user in snapshot["answers"].items():
        collector.answers[poll_id] = {int(user_id): (str(entry[0]), [int(o) for o in entry[1]], float(entry[2]))
                                      for user_id, entry in per_user.items()}
    return polls, collector


class Heartbeat(threading.Thread):
    """Pings HEARTBEAT_URL every minute while the bot is alive and not stuck.

    Use a free watcher such as healthchecks.io or UptimeRobot: when the pings stop, it tells you. A bot that
    has died cannot tell you itself.
    """

    def __init__(self, url: str, alive: Callable[[], float], interval: float = HEARTBEAT_SECONDS,
                 stale: float = HEARTBEAT_STALE_SECONDS, clock: Callable[[], float] = time.monotonic,
                 ping: Optional[Callable[[str], None]] = None):
        super().__init__(daemon=True, name="heartbeat")
        self.url, self.alive, self.interval, self.stale, self.clock = url, alive, interval, stale, clock
        self.ping = ping or self._ping
        self.stopping = threading.Event()
        self.pings = 0
        self._failing = False

    @staticmethod
    def _ping(url: str) -> None:
        requests.get(url, timeout=10).raise_for_status()

    def beat(self) -> bool:
        """One round: ping if the bot has been active recently. Returns True if a ping was sent."""
        if self.clock() - self.alive() > self.stale:
            logger.warning("The bot has been silent for over %d s: not sending a heartbeat.", self.stale)
            return False
        try:
            self.ping(self.url)
        except Exception as exc:
            if not self._failing:
                logger.warning("Heartbeat ping failed: %s", type(exc).__name__)
            self._failing = True
            return False
        self._failing = False
        self.pings += 1
        return True

    def run(self) -> None:
        self.beat()
        while not self.stopping.wait(self.interval):
            self.beat()

    def stop(self) -> None:
        self.stopping.set()


# --------------------------------------------------------------------------- #
# The listener
# --------------------------------------------------------------------------- #

Fetch = Callable[[Optional[int], int], Tuple[Optional[int], List[Dict[str, Any]]]]


def real_fetch(session: Any, token: str) -> Fetch:
    """getUpdates as a long poll: returns (HTTP status or None, updates)."""
    def fetch(offset: Optional[int], seconds: int) -> Tuple[Optional[int], List[Dict[str, Any]]]:
        payload: Dict[str, Any] = {"timeout": seconds, "allowed_updates": qb.ALLOWED_UPDATES}
        if offset is not None:
            payload["offset"] = offset
        try:
            response = session.post(f"{qb.TELEGRAM_API_BASE}/bot{token}/getUpdates", json=payload,
                                    timeout=(10, seconds + 10))
        except Exception as exc:          # network trouble: the loop waits and tries again
            logger.warning("Could not read messages: %s", qb.redact(exc, token))
            return None, []
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code != 200 or not isinstance(data, dict) or data.get("ok") is not True:
            if response.status_code != 409:
                logger.warning("Could not read messages: HTTP %d.", response.status_code)
            return response.status_code, []
        result = data.get("result")
        return 200, [u for u in result if isinstance(u, dict)] if isinstance(result, list) else []
    return fetch


def resolve_group_id(api: Api, chat_id: str) -> Optional[int]:
    """CHAT_ID as a number (a @name is looked up)."""
    if re.fullmatch(r"-?\d{1,20}", chat_id.strip()):
        return int(chat_id)
    result = api("getChat", {"chat_id": chat_id})
    found = result.data.get("result") if result.ok else None
    return found.get("id") if isinstance(found, dict) and isinstance(found.get("id"), int) else None


class Listener:
    outside: Any = None       # open_quiz.OpenQuiz: several quizzes at once, in any chat
    ran: Any = None           # called when an admin's quiz was posted
    target: Optional[int] = None   # the group a copy of the listener works for (None: the home group)

    def __init__(self, token: str, chat_id: str, api: Api, menu: AdminMenu, replier: Any, fetch: Fetch, *,
                 persist: bool = True, strategy: str = "random",
                 max_minutes: float = 0, hard_minutes: float = 0, hours: str = "",
                 poll_seconds: int = POLL_SECONDS, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, store: Optional[ProgressStore] = None,
                 session: Any = None,
                 daily_config: Optional[daily.Config] = None, rng: Optional[random.Random] = None,
                 now: Optional[Callable[[], datetime]] = None):
        self.token, self.chat_id, self.api = token, chat_id, api
        self.daily_config = daily_config               # the daily timetable (None: no automatic quizzes)
        self.rng = rng or random.Random()
        self.now = now or (lambda: datetime.now(timezone.utc))          # tests set the time of day
        self.store, self.session = store, session
        self.alive_at = clock()                       # the heartbeat only pings while this keeps moving
        self.backlog: List[Dict[str, Any]] = []       # updates read while recovering a quiz: handled afterwards
        self._meta: Dict[str, Any] = {}
        self.menu, self.replier, self.fetch = menu, replier, fetch
        self.persist, self.strategy = persist, strategy
        self.max_seconds, self.hard_seconds = max_minutes * 60, hard_minutes * 60
        self.hours, self.poll_seconds = hours, poll_seconds
        self.clock, self.sleep = clock, sleep
        self.offset: Optional[int] = None
        self.busy: Optional[str] = None
        self.started = clock()
        self.stop_reason = ""
        self.quizzes_run = 0
        self.last_maintenance: Optional[float] = None

    # ----- one update -------------------------------------------------------------- #
    def route(self, update: Dict[str, Any]) -> Optional[StartRequest]:
        """Answer one update. Returns a StartRequest when an admin has just chosen a quiz."""
        if update.get("poll_answer") is not None:
            if self.outside is not None:
                self.outside.jobs.answer(update["poll_answer"])
            return None                                     # answers matter only while a quiz runs
        if self.outside is not None:
            handled, request = self.outside.route(update)
            if handled:
                return request
        if self.menu.handles(update):
            return self.menu.handle(update, busy=self._home_busy())
        callback = update.get("callback_query")
        if isinstance(callback, dict):                      # a button of something old: stop its spinner
            self.api("answerCallbackQuery", {"callback_query_id": callback.get("id")})
            return None
        if responder.wanted(update) and qb.commands_enabled():
            message = update["message"]
            if (self.busy and message["chat"].get("type") == "private"
                    and responder.parse_command(message["text"])[0] == "mistakes"):
                # Sending a batch takes several seconds and would hold up the running quiz.
                self._say(message["chat"]["id"], "\u23F3 A quiz is running. Send /mistakes again when it ends.")
                return None
            self.replier.handle(update)
        return None

    def hook(self, update: Dict[str, Any]) -> bool:
        """Called by the answer collector for every non-answer update while a quiz is running."""
        self.route(update)                                  # busy is set: nothing can start from here
        return True

    def _home_busy(self) -> Optional[str]:
        return self.busy or (self.outside.jobs.busy(self.outside.home_id) if self.outside is not None else None)

    def _live(self) -> bool:
        return self.outside is not None and bool(self.outside.jobs.running)

    # ----- the quiz ---------------------------------------------------------------- #
    def _say(self, chat_id: int, text: str) -> None:
        self.api("sendMessage", {"chat_id": chat_id, "text": text})

    def fits(self, questions: int, timer: int) -> bool:
        """True if a quiz of this size would end before this job has to stop."""
        estimate = estimate_seconds(questions, timer)
        return not (self.hard_seconds and (self.clock() - self.started) + estimate > self.hard_seconds)

    def _say_temp(self, chat_id: Any, text: str) -> None:
        """A message that is deleted again later (the next quiz starts, or TIDY_MAX_HOURS pass)."""
        result = self.api("sendMessage", {"chat_id": chat_id, "text": text})
        info = result.data.get("result") if getattr(result, "ok", False) and isinstance(result.data, dict) else None
        message_id = info.get("message_id") if isinstance(info, dict) else None
        if not (TIDY_GROUP and self.persist and isinstance(message_id, int)):
            return
        try:
            scores = qb.load_scores()
            items = scores.get(TIDY_KEY)
            items = items if isinstance(items, list) else []
            items.append({"chat": chat_id, "id": message_id, "at": self.now().isoformat(timespec="seconds")})
            scores[TIDY_KEY] = items[-30:]
            qb.save_data(qb.SCORES_FILE, scores, "A short-lived message could not be remembered for deleting.")
        except Exception:
            logger.exception("Could not remember a message for deleting (it simply stays).")

    def tidy(self, older_than_hours: Optional[float] = None) -> None:
        """Delete the remembered short-lived messages (all of them, or only the older ones)."""
        if not (TIDY_GROUP and self.persist):
            return
        try:
            scores = qb.load_scores()
            items = scores.get(TIDY_KEY)
            if not isinstance(items, list) or not items:
                return
            now, keep = self.now(), []
            for item in items:
                try:
                    age = (now - datetime.fromisoformat(item["at"])).total_seconds() / 3600
                    if older_than_hours is not None and age < older_than_hours:
                        keep.append(item)
                        continue
                    self.api("deleteMessage", {"chat_id": item["chat"], "message_id": item["id"]})
                except (KeyError, TypeError, ValueError):
                    continue                                   # a broken entry is dropped
            scores[TIDY_KEY] = keep
            qb.save_data(qb.SCORES_FILE, scores, "The list of messages to delete could not be saved.")
        except Exception:
            logger.exception("Tidying the group failed (the messages simply stay).")

    def start(self, request: StartRequest) -> None:
        if self.outside is not None:
            self.outside.start(self, request)
            return
        if not request.auto and not self.fits(request.questions, request.timer):
            self._say(request.chat_id, "\u23F3 The quiz bot is restarting to stay online. "
                                       f"Please send {COMMAND_DISPLAY} again in about 2 minutes.")
            self.stop_reason = "restart"
            return
        try:
            questions = qb.load_quiz(request.quiz_id)
        except ValueError as exc:
            logger.error("%s", exc)
            if not request.auto:                                       # the group is not told about the timetable
                self._say(request.chat_id, "\u26A0\uFE0F Could not load that quiz. The owner has been told.")
            qb.owner_alert(self.token, f"admin-load:{request.quiz_id}",
                           f"The quiz \u201c{request.name}\u201d could not be loaded for "
                           f"{'the daily timetable' if request.auto else 'an admin'}: {exc}")
            return

        self.tidy()                                             # yesterday's "next quiz" reminders are out of date
        when = self.now()
        entry = qb.QuizPlan(
            when=when, quiz_id=request.quiz_id, pick=request.questions, strategy=self.strategy,
            timer=request.timer, counted=self.persist,
            intro=(f"{request.label}: " if request.label else "")
                  + f"{_questions(request.questions)} \u00B7 {request.timer} seconds each. Good luck!")
        scores = qb.load_scores() if self.persist else None
        stats = qb.load_stats() if self.persist else None
        self._meta = {"quiz_id": request.quiz_id, "name": request.name, "title": qb.quiz_display_name(request.quiz_id),
                      "timer": request.timer, "chat_id": self.chat_id, "persist": self.persist,
                      "started": when.isoformat(timespec="seconds"), "user_name": request.user_name}

        logger.info("=== %s quiz: %s, %d questions, %d s each (started by %s) ===",
                    "Daily" if request.auto else "Admin", request.quiz_id, request.questions, request.timer,
                    request.user_name)
        self._share_offset()
        qb.QUIZ_ABORT.clear()
        self.busy = request.name
        try:
            outcome = qb.run_quiz(questions, self.token, self.chat_id, request.quiz_id, entry=entry,
                                  stats=stats, now=when, scores=scores,
                                  progress=self._progress if self.store is not None and self.persist else None)
        finally:
            self.busy = None
            qb.QUIZ_ABORT.clear()
            self._take_offset_back()
        qb.log_outcome(request.quiz_id, outcome)
        if self.persist:                  # read again: other commands may have saved during the quiz
            scores, stats = qb.load_scores(), qb.load_stats()
        self.quizzes_run += 1
        if not request.auto:
            self._remember_last(request, scores)                        # "Repeat last" means the admin's last quiz

        if outcome.sent == 0:
            if not request.auto:
                self._say(request.chat_id, "\u26A0\uFE0F Nothing could be posted. Is the bot still an admin of the group?")
            if self.target is None:                        # other groups' rights are not the owner's to fix
                qb.owner_alert(self.token, f"admin-post:{request.quiz_id}",
                               f"{'The daily timetable' if request.auto else 'An admin'} started "
                               f"\u201c{request.name}\u201d but nothing could be posted. "
                               "Is the bot still an admin of the group?")
            if self.store is not None:
                self.store.clear()
            return
        if outcome.failed:
            qb.owner_alert(self.token, f"admin-partial:{request.quiz_id}",
                           f"\u201c{request.name}\u201d was only partly posted: {outcome.sent} questions went "
                           f"out, {outcome.failed} failed.")
        if self.ran is not None and not request.auto:
            self.ran(request)
        self._record_outcome(request.quiz_id, outcome, when, scores, stats,
                             f"{'Daily' if request.auto else 'Admin'} quiz: {request.name} ({request.timer} s)")
        if NEXT_QUIZ_HINT and request.kind != "channel":       # nobody can tap a command in a channel
            self._say_temp(self.chat_id, self.next_quiz_text())  # last message of the quiz (tidied later)
        leftovers, qb.COMMAND_INBOX[:] = list(qb.COMMAND_INBOX), []
        for update in leftovers:                      # anything the hook did not take
            self.route(update)

    def _record_outcome(self, quiz_id: str, outcome: Any, when: datetime, scores: Optional[Dict[str, Any]],
                        stats: Optional[Dict[str, Any]], commit_message: str) -> None:
        """Add a finished quiz to the weekly / monthly totals and the question statistics."""
        if self.persist and scores is not None:
            qb.anonymise_scores(scores)                   # the same one-time tidy-up the other modes do
            qb.add_week_activity(scores, quiz_id, outcome.sent, when, outcome.stats)
            milestones: List[str] = []
            if outcome.board:
                milestones = qb.milestone_lines(scores, outcome.board, when)       # before the scores change
                qb.add_to_scores(scores, outcome.board, when)
                qb.add_player_topics(scores, outcome.board, quiz_id)
                qb.add_player_mistakes(scores, getattr(outcome, "mistakes", {}), getattr(outcome, "learned", {}),
                                       quiz_id)
                qb.record_personal_bests(scores, outcome.board)
                qb.update_streaks(scores, outcome.board, when)
            qb.save_data(qb.SCORES_FILE, scores, "This quiz was not added to the weekly and monthly totals.")
            if milestones:
                self.api("sendMessage", {"chat_id": self.chat_id,
                                         "text": "\U0001F389 Milestones\n" + "\n".join(milestones)})
            if stats is not None and outcome.stats:
                qb.record_question_stats(stats, outcome.stats, quiz_id, when)
                qb.save_data(qb.STATS_FILE, stats, "Question statistics for this quiz were not saved.")
            if not str(self.chat_id).isdigit():    # a private chat (personal quiz) has no leaderboard
                now = datetime.now(timezone.utc)
                qb.post_weekly_if_due(self.token, self.chat_id, scores, now)
                qb.post_monthly_if_due(self.token, self.chat_id, scores, now)
            commit_data(commit_message)
        if self.store is not None:
            self.store.clear()                            # scored: nothing left to recover

    def _progress(self, polls: List[Any], collector: Any) -> None:
        if self.store is not None:
            self.store.save(self._meta, polls, collector)

    def _remember_last(self, request: StartRequest, scores: Optional[Dict[str, Any]]) -> None:
        self.menu.last = {"quiz_id": request.quiz_id, "name": request.name, "questions": request.questions,
                          "timer": request.timer}
        if scores is not None:
            scores[LAST_QUIZ_KEY] = self.menu.last         # saved with the results, so it survives restarts

    # ----- the daily timetable --------------------------------------------------------------------- #
    def next_line(self) -> str:
        """'Next quiz: today at 8:00 PM IST' (empty if nothing is scheduled here)."""
        if self.daily_config is None or qb.load_scores().get(DAILY_OFF_KEY):
            return ""
        return daily.next_text(self.daily_config, self.now())

    def next_quiz_text(self) -> str:
        upcoming = self.next_line()
        if not upcoming:
            return NEXT_QUIZ_TEXT
        return f"\u23F0 {upcoming}.\n\U0001F501 Want another round now? Admins, tap {COMMAND_DISPLAY}."

    def run_daily(self) -> None:
        """Run the live quizzes and the practice set whose time has come, in every group."""
        config = self.daily_config
        if not self.persist or config is None or not config.enabled or not daily.window_slots(config, self.now()):
            return                                                   # nothing is near: read no file
        if self.outside is not None:
            self.outside.each_chat(self, Listener._run_due)
            return
        try:
            self._run_due()
        except Exception:
            logger.exception("The daily timetable failed (the bot keeps listening).")

    def _run_due(self) -> None:
        """The timetable slots that are due now in one group."""
        for _ in range(len(self.daily_config.slots)):
            if not self.can_start() or self.stop_reason or qb.shutdown_event.is_set():
                return
            scores = qb.load_scores()
            if scores.get(DAILY_OFF_KEY):
                return
            due = daily.due_slots(self.daily_config, self.now(), scores.setdefault("daily_done", []))
            if not due:
                return
            slot, day = due[0]
            self._run_slot(slot, day, scores)

    # open_quiz replaces these three in the copies it makes for each group.
    def can_start(self) -> bool:
        return not self._home_busy()

    def launch(self, request: StartRequest) -> None:
        self.start(request)

    def launch_practice(self, slot: daily.Slot, row: Dict[str, Any]) -> None:
        self._run_practice(slot, row)

    def _pick(self, scores: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        row = daily.pick_row(default_catalog(), scores.get("daily_recent") or [], self.rng, qb.COMBINED_NUMBER)
        if row is None:
            qb.owner_alert(self.token, "daily-nothing",
                           f"The daily quiz could not start: no subject has {daily.MIN_QUESTIONS} or more valid "
                           "questions.", repeat_hours=24)
        return row

    def _mark(self, scores: Dict[str, Any], slot: daily.Slot, day: Any, quiz_id: str) -> bool:
        """Remember that this slot is being dealt with, before anything is posted (never twice)."""
        done = scores.setdefault("daily_done", [])
        done.append(slot.key(day))
        del done[:-DAILY_DONE_KEEP]
        recent = scores.setdefault("daily_recent", [])
        recent.append(quiz_id)
        del recent[:-12]
        return qb.save_data(qb.SCORES_FILE, scores, "The daily timetable could not be saved, so it was skipped.")

    def _run_slot(self, slot: daily.Slot, day: Any, scores: Dict[str, Any]) -> None:
        row = self._pick(scores)
        if row is None:
            scores["daily_done"].append(slot.key(day))           # do not look again every few seconds
            qb.save_data(qb.SCORES_FILE, scores, "The daily timetable could not be saved.")
            return
        if slot.kind == daily.PRACTICE:
            if self._mark(scores, slot, day, row["id"]):
                commit_data(f"Daily timetable: {slot.key(day)} started")
                self.launch_practice(slot, row)
            return
        if not self.fits(daily.DAILY_QUESTIONS, daily.DAILY_TIMER):
            logger.info("The %s quiz waits: this job is about to end; the next one will run it.", slot.clock)
            self.stop_reason = self.stop_reason or ("restart" if self.hard_seconds else "")
            return
        now = self.now()
        first = next((s for s in self.daily_config.of_kind(daily.QUIZ)), None)
        if slot == first:                                        # first quiz of the day: yesterday's top 3
            try:
                qb.post_top3_if_due(self.token, self.chat_id, scores, now, self.next_line())
            except Exception:
                logger.exception("Could not post yesterday's top 3.")
        if not self._mark(scores, slot, day, row["id"]):
            return
        commit_data(f"Daily timetable: {slot.key(day)} started")      # a restarted job must not run this slot again
        part = "Morning" if slot.hour < 12 else ("Afternoon" if slot.hour < 17 else "Evening")
        self.launch(StartRequest(
            quiz_id=row["id"], name=row["name"], timer=daily.DAILY_TIMER, questions=daily.DAILY_QUESTIONS,
            user_id=0, user_name="the daily timetable", message_id=0,
            chat_id=self.menu.group_id if self.target is None else self.target,
            auto=True, label=f"{part} quiz", target=self.target))

    def _run_practice(self, slot: daily.Slot, row: Dict[str, Any]) -> None:
        """Post the practice set: quiz polls with no timer, not scored. They stay open for the whole day."""
        now = self.now()
        try:
            questions = qb.load_quiz(row["id"])
        except ValueError as exc:
            qb.owner_alert(self.token, f"daily-practice:{row['id']}",
                           f"The practice set \u201c{row['name']}\u201d could not be loaded: {exc}")
            return
        valid, _skipped = qb.filter_valid(questions)
        chosen = qb.select_questions(valid, daily.PRACTICE_QUESTIONS, "random", qb.load_stats(), now,
                                     qb.REPEAT_COOLDOWN_DAYS)
        self.rng.shuffle(chosen)
        total = len(chosen)
        if not total:
            return
        title = qb.quiz_display_name(row["id"])
        header = (f"\U0001F4DD Daily practice \u2013 {title}\n\n{total} questions, no timer: answer them any time "
                  "today. Tap an option to see the explanation. Practice sets are not scored.")
        if not self.api("sendMessage", {"chat_id": self.chat_id, "text": header}).ok:
            if self.target is None:
                qb.owner_alert(self.token, "daily-practice-post",
                               "The daily practice set could not be posted. Is the bot still an admin of the group?",
                               repeat_hours=24)
            return
        sent = 0
        self.tidy()
        for position, (question, options, correct_index, explanation) in enumerate(chosen, start=1):
            payload = {"chat_id": self.chat_id, "type": "quiz", "is_anonymous": True, "options": list(options),
                       "question": f"Q{position}/{total}: {question}" if qb.SHOW_QUESTION_NUMBERS else question,
                       "correct_option_id": correct_index}
            if explanation:
                payload["explanation"] = explanation
            if self.api("sendPoll", payload).ok:
                sent += 1
            self.sleep(PRACTICE_POLL_GAP)
            if qb.stop_requested():                              # shutting down, or /stopOpenRank
                break
        upcoming = self.next_line()
        self._say_temp(self.chat_id, "\u2705 That is today\u2019s practice set."
                       + (f"\n\u23F0 {upcoming}." if upcoming else ""))
        logger.info("Practice set %s posted: %d of %d questions.", row["id"], sent, total)
        commit_data(f"Daily practice: {row['name']}")

    # ----- housekeeping done every few minutes while idle ------------------------------------------- #
    def housekeeping(self, scores: Dict[str, Any], now: datetime) -> bool:
        """Count the group once a day and keep the pinned schedule up to date. True if scores changed."""
        changed = False
        today = qb.day_key(now)
        if today not in (scores.get("members") or {}):
            count = qb.fetch_member_count(self.api, self.chat_id)
            if count is not None:
                qb.record_member_count(scores, count, now)
                changed = True
        if self.daily_config is not None and self._schedule_post(scores):
            changed = True
        return changed

    def _schedule_post(self, scores: Dict[str, Any]) -> bool:
        """Post the 'Daily schedule' message once and pin it; edit it if the timetable changes."""
        text = daily.schedule_text(self.daily_config) if self.daily_config is not None else ""
        if not text:
            return False
        record = scores.get(SCHEDULE_POST_KEY)
        record = record if isinstance(record, dict) else {}
        if scores.get(DAILY_OFF_KEY):                                  # switched off here: unpin the timetable
            if not isinstance(record.get("message_id"), int):
                return False
            self.api("unpinChatMessage", {"chat_id": self.chat_id, "message_id": record["message_id"]})
            del scores[SCHEDULE_POST_KEY]
            return True
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
        if record.get("hash") == digest:
            return False
        if isinstance(record.get("message_id"), int):                      # the timetable changed: edit it
            edited = self.api("editMessageText", {"chat_id": self.chat_id, "message_id": record["message_id"],
                                                  "text": text})
            if edited.ok:
                scores[SCHEDULE_POST_KEY] = {"hash": digest, "message_id": record["message_id"]}
                return True
        sent = self.api("sendMessage", {"chat_id": self.chat_id, "text": text})
        info = sent.data.get("result") if sent.ok and isinstance(sent.data, dict) else None
        message_id = info.get("message_id") if isinstance(info, dict) else None
        if not isinstance(message_id, int):
            logger.warning("Could not post the daily schedule message.")
            return False
        pinned = self.api("pinChatMessage", {"chat_id": self.chat_id, "message_id": message_id,
                                             "disable_notification": True})
        if not pinned.ok and self.target is None:          # other groups' rights are not the owner's to fix
            qb.owner_alert(self.token, "schedule-pin",
                           "I posted the daily schedule but could not pin it. Give the bot the right to pin "
                           "messages (group admin settings), then pin it by hand.", repeat_hours=24 * 7)
        scores[SCHEDULE_POST_KEY] = {"hash": digest, "message_id": message_id}
        return True

    def tick(self) -> None:
        """Called while a quiz waits: the bot is alive and not stuck."""
        self.alive_at = self.clock()

    # ----- a quiz that was interrupted (crash, restart, cancelled job) ------------------------------ #
    def recover(self) -> None:
        """Score and post the quiz that was running when the bot last stopped, if there was one."""
        if self.store is None or not self.persist:
            return
        snapshot = self.store.load()
        if snapshot is None:
            self.store.clear()
            return
        meta = snapshot["meta"]
        try:
            started = datetime.fromisoformat(str(meta.get("started")))
            age_hours = (datetime.now(timezone.utc) - started).total_seconds() / 3600
        except ValueError:
            age_hours = RECOVERY_MAX_HOURS + 1
        if not snapshot["polls"] or age_hours > RECOVERY_MAX_HOURS or not meta.get("persist", True):
            logger.info("Ignoring an old or empty quiz progress file.")
            self.store.clear()
            return
        polls, collector = rebuild(snapshot)
        self._drain(collector, polls, float(meta.get("timer") or 0))
        title = str(meta.get("title") or meta.get("name") or "the quiz")
        logger.warning("Recovering the interrupted quiz %s (%d question(s) asked).", title, len(polls))
        self.api("sendMessage", {"chat_id": meta.get("chat_id") or self.chat_id,
                                 "text": f"\u26A0\uFE0F The quiz bot was restarted during \u201c{title}\u201d. "
                                         f"Results for the {len(polls)} questions asked before that:"})
        scores = qb.load_scores()
        stats = qb.load_stats()
        when = started if started.tzinfo else started.replace(tzinfo=timezone.utc)
        quiz_day = qb._day(when)
        streak_of = lambda card: qb.projected_streak(                    # noqa: E731
            qb._streak_record(scores.get("streaks"), qb.user_key(card.user_id)), quiz_day)
        session = self.session or requests.Session()
        _posted, board = qb.post_results(session, self.token, str(meta.get("chat_id") or self.chat_id), title,
                                         polls, collector, False, int(meta.get("timer") or 0) or None, True, streak_of)
        outcome = qb.QuizOutcome(sent=len(polls), failed=0, skipped=0, board=board,
                                 stats=qb.build_question_stats(polls, collector),
                                 asked=[(poll.qid, poll.question) for poll in polls], stopped=True)
        self._record_outcome(str(meta.get("quiz_id") or "quiz"), outcome, when, scores, stats,
                             f"Recovered quiz: {meta.get('name') or title}")

    def _drain(self, collector: Any, polls: List[Any], timer: float) -> None:
        """Read what Telegram kept while the bot was down: late answers to the interrupted quiz.

        Answers that belong to that quiz go into the collector (counted as the slowest allowed time, since the
        real time is unknown); everything else is kept in `backlog` and handled afterwards as usual.
        """
        known = {poll.poll_id for poll in polls}
        for _round in range(50):
            status, updates = self.fetch(self.offset, 0)
            if status != 200 or not updates:
                break
            for update in updates:
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    self.offset = max(self.offset or 0, update_id + 1)
                answer = update.get("poll_answer")
                if answer is None:
                    self.backlog.append(update)
                    continue
                poll_id, user = answer.get("poll_id"), answer.get("user")
                if poll_id not in known or not isinstance(user, dict) or not isinstance(user.get("id"), int):
                    continue
                chosen = [o for o in answer.get("option_ids") or [] if isinstance(o, int)]
                per_user = collector.answers.setdefault(poll_id, {})
                if user["id"] not in per_user:
                    per_user[user["id"]] = (qb.display_name(user), chosen, timer)

    # ----- sharing the update position with the answer collector ------------------- #
    def _share_offset(self) -> None:
        path = qb.UPDATES_OFFSET_FILE
        try:
            if self.offset is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(str(self.offset))
        except OSError:
            logger.warning("Could not share the update position with the answer collector.")

    def _take_offset_back(self) -> None:
        try:
            text = qb.UPDATES_OFFSET_FILE.read_text().strip()
            if text:
                self.offset = max(self.offset or 0, int(text))
        except (OSError, ValueError):
            pass

    # ----- idle work ---------------------------------------------------------------- #
    def maintenance(self) -> None:
        """Every few minutes, in every group: pinned schedule, member count, old messages, leaderboards."""
        if not self.persist:
            return
        try:
            if self.outside is not None:
                self.outside.each_chat(self, Listener._upkeep)
            else:
                self._upkeep()
            commit_data("Leaderboards posted")
        except Exception:
            logger.exception("The leaderboard check failed (the bot keeps listening).")

    def _upkeep(self) -> None:
        scores = qb.load_scores()
        now = self.now()
        if self.housekeeping(scores, now):
            qb.save_data(qb.SCORES_FILE, scores, "The group size / schedule post could not be saved.")
        self.tidy(older_than_hours=TIDY_MAX_HOURS)
        scores = qb.load_scores()                             # tidy() saved its own change
        qb.post_weekly_if_due(self.token, self.chat_id, scores, now)
        qb.post_monthly_if_due(self.token, self.chat_id, scores, now)

    def should_stop(self) -> str:
        if self.stop_reason:
            return self.stop_reason
        if self.max_seconds and self.clock() - self.started >= self.max_seconds:
            return "time"
        try:
            if self.hours and not sched.in_window(self.hours, datetime.now(timezone.utc)):
                return "window"
        except sched.ScheduleError:
            pass
        return ""

    # ----- the loop ---------------------------------------------------------------- #
    def run(self) -> int:
        conflicts = 0
        logger.info("Listening for %s ...", COMMAND_DISPLAY)
        previous_hook, previous_updates, previous_tick = qb.UPDATE_HOOK, qb.ALLOWED_UPDATES, qb.TICK_HOOK
        qb.UPDATE_HOOK = self.hook                       # answer commands and buttons during a quiz too
        qb.TICK_HOOK = self.tick
        if "callback_query" not in qb.ALLOWED_UPDATES:
            qb.ALLOWED_UPDATES = list(qb.ALLOWED_UPDATES) + ["callback_query"]
        if self.outside is not None and "my_chat_member" not in qb.ALLOWED_UPDATES:
            qb.ALLOWED_UPDATES = list(qb.ALLOWED_UPDATES) + ["my_chat_member"]
        try:
            try:
                self.recover()
            except Exception:
                logger.exception("Could not recover the interrupted quiz (the bot keeps going).")
            while self.backlog:
                backlog_update = self.backlog.pop(0)
                try:
                    request = self.route(backlog_update)
                    if request is not None:
                        self.start(request)
                except Exception:
                    logger.exception("Could not handle one update (the bot keeps listening).")
            while not qb.shutdown_event.is_set():
                self.tick()
                reason = self.should_stop()
                if reason:
                    self.stop_reason = reason
                    if not self._live():
                        break                                # running quizzes finish first
                if self.last_maintenance is None or self.clock() - self.last_maintenance >= MAINTENANCE_SECONDS:
                    self.last_maintenance = self.clock()
                    self.maintenance()
                self.run_daily()
                if self.stop_reason and not self._live():
                    break
                status, updates = self.fetch(self.offset, self.poll_seconds)
                if status == 409:
                    conflicts += 1
                    logger.warning("Another program is reading this bot's messages (%d/%d). Is the scheduler "
                                   "or an old copy of the bot still running?", conflicts, MAX_CONFLICTS)
                    if conflicts >= MAX_CONFLICTS:
                        qb.owner_alert(self.token, "admin-conflict",
                                       "The admin quiz bot cannot read messages because another program "
                                       "uses this bot's token (another copy of the bot, or a webhook). "
                                       "Switch it off.", repeat_hours=12)
                        return EXIT_FAILED
                    self.sleep(10)
                    continue
                if status is None:
                    self.sleep(3)
                    continue
                conflicts = 0
                for update in updates:
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        self.offset = max(self.offset or 0, update_id + 1)
                    try:
                        request = self.route(update)
                        if request is not None:
                            self.start(request)
                            if self.stop_reason and not self._live():
                                break
                    except Exception:
                        logger.exception("Could not handle one update (the bot keeps listening).")
        finally:
            if self.outside is not None:
                self.outside.jobs.join()
            self.confirm()
            qb.UPDATE_HOOK, qb.ALLOWED_UPDATES, qb.TICK_HOOK = previous_hook, previous_updates, previous_tick
        logger.info("Stopped listening (%s). %d quiz(zes) run.", self.stop_reason or "shutdown",
                    self.quizzes_run)
        return EXIT_OK

    def confirm(self) -> None:
        """Tell Telegram everything up to here was handled, so the next run does not see it again."""
        if self.offset is not None:
            self.api("getUpdates", {"offset": self.offset, "limit": 1, "timeout": 0,
                                    "allowed_updates": qb.ALLOWED_UPDATES})


# --------------------------------------------------------------------------- #
# Preflight: is everything ready? (python admin_quiz.py --preflight)
# --------------------------------------------------------------------------- #

Check = Tuple[str, str]          # ("ok" | "warn" | "fail", what was found)


def preflight(api: Api, chat_id: str) -> List[Check]:
    """Ask Telegram and look at the settings: everything that must be right before admins use the bot."""
    checks: List[Check] = []

    def add(level: str, text: str) -> None:
        checks.append((level, text))

    me = api("getMe", {})
    info = me.data.get("result") if me.ok else None
    if not isinstance(info, dict):
        add("fail", "Telegram does not accept BOT_TOKEN (getMe failed). Check the token.")
        return checks
    bot_id, username = info.get("id"), info.get("username")
    add("ok", f"The bot is @{username}.")

    chat = api("getChat", {"chat_id": chat_id})
    chat_info = chat.data.get("result") if chat.ok else None
    if not isinstance(chat_info, dict):
        add("fail", f"The group {chat_id} cannot be found. Is the id right (supergroups start with -100) "
                    "and is the bot a member?")
    else:
        kind = chat_info.get("type")
        add("ok", f"The group is \u201c{chat_info.get('title') or chat_info.get('username') or chat_id}\u201d ({kind}).")
        if kind == "channel":
            add("warn", "CHAT_ID is a channel: Telegram makes polls anonymous there, so answers and scores cannot be read.")
        permissions = chat_info.get("permissions")
        if isinstance(permissions, dict) and permissions.get("can_send_polls") is False:
            add("warn", "Members cannot send polls in this group: the bot can post quizzes only while it is an admin.")
        member = api("getChatMember", {"chat_id": chat_id, "user_id": bot_id})
        member_info = member.data.get("result") if member.ok else None
        status = member_info.get("status") if isinstance(member_info, dict) else None
        if status in ("administrator", "creator"):
            add("ok", "The bot is an admin of the group: it sees every message, so /startOpenRank reaches it.")
            if status == "administrator" and member_info.get("can_pin_messages") is False:
                add("warn", "The bot may not pin messages: the daily schedule message cannot be pinned. "
                            "Give it the right to pin messages.")
        elif status == "member":
            if info.get("can_read_all_group_messages"):
                add("ok", "The bot is a member and privacy mode is off: it sees every message.")
            else:
                add("warn", f"The bot is not an admin and privacy mode is on: only commands written like "
                            f"/startOpenRank@{username} reach it. Make it an admin (recommended).")
        else:
            add("fail", f"The bot is not in the group (status: {status or 'unknown'}). Add it as an admin.")

    owner = os.environ.get("OWNER_CHAT_ID", "").strip()
    if not owner:
        add("warn", "OWNER_CHAT_ID is not set: nobody receives problem alerts, and the owner is always allowed.")
    elif api("getChat", {"chat_id": owner}).ok:
        add("ok", "The owner can be reached for alerts.")
    else:
        add("warn", "The owner cannot be reached: open the bot in a private chat and press START once.")

    link_problem = qb.invite_link_problem()
    if link_problem:
        add("warn", link_problem)
    else:
        add("ok", "The invite link (GROUP_LINK) is set: results and boards say \u201cInvite a friend\u201d.")

    webhook = api("getWebhookInfo", {})
    webhook_url = (webhook.data.get("result") or {}).get("url") if webhook.ok else ""
    if webhook_url:
        add("fail", "A webhook is set for this bot, so it cannot read messages. Remove it: "
                    "https://api.telegram.org/bot<TOKEN>/deleteWebhook")
    else:
        add("ok", "No webhook is set.")
        reader = api("getUpdates", {"timeout": 0, "limit": 1, "allowed_updates": []})
        if reader.status == 409:
            add("fail", "Another program is reading this bot's messages (another copy of this bot, or an old "
                        "workflow, is still running). Switch it off. "
                        "(If this very bot is already running and listening, this is expected.)")
        elif reader.ok:
            add("ok", "Nothing else is reading the bot's messages.")

    rows = default_catalog()
    subjects = [node for node in build_tree(rows).values() if node["chapters"]]
    files = sum(1 for row in rows if row["number"] != qb.COMBINED_NUMBER)
    if subjects:
        add("ok", f"The menu will list {len(subjects)} subject(s) and {files} chapter file(s) "
                  "(each subject also has 00, all chapters combined).")
    else:
        add("fail", "No quiz with valid questions was found in quizzes/.")
    try:
        import check_quizzes
        errors, warnings = check_quizzes.summarize(check_quizzes.check())
        if errors:
            add("fail", f"The quiz files have {errors} error(s): run  python check_quizzes.py")
        elif warnings:
            add("warn", f"The quiz files have {warnings} warning(s): run  python check_quizzes.py")
        else:
            add("ok", "The quiz files pass every check.")
    except Exception as exc:                          # a broken checker must not hide the other results
        add("warn", f"The quiz file check could not run: {exc}")

    try:
        sched.parse_window(os.environ.get("ADMIN_BOT_HOURS", ""))
        add("ok", f"Settings: {', '.join(map(str, env_counts()))} questions; "
                  f"{', '.join(f'{t} s' for t in env_timers())} per question; hours "
                  f"{os.environ.get('ADMIN_BOT_HOURS', '').strip() or 'all day'}.")
    except sched.ScheduleError as exc:
        add("fail", f"ADMIN_BOT_HOURS is not valid: {exc}")
    timetable = daily.load_config()
    if timetable.enabled:
        add("ok", "Daily timetable (India time): " + ", ".join(
            f"{slot.clock} {'quiz' if slot.kind == daily.QUIZ else 'practice set'}" for slot in timetable.slots) + ".")
        hours = os.environ.get("ADMIN_BOT_HOURS", "").strip()
        try:
            if hours:
                outside = [slot.clock for slot in timetable.slots
                           if not sched.in_window(hours, slot.at(datetime.now(daily.IST).date()))]
                if outside:
                    add("warn", f"The bot is not listening at {', '.join(outside)} (ADMIN_BOT_HOURS={hours}), "
                                "so those daily posts will not happen. Widen the hours.")
        except sched.ScheduleError:
            pass
    else:
        add("warn", "The daily timetable is switched off (DAILY_QUIZ_TIMES and DAILY_PRACTICE_TIME): "
                    "quizzes only happen when an admin starts one.")
    if not os.environ.get("SCORES_SALT"):
        add("warn", "SCORES_SALT is not set: people are hidden with the bot token, so changing the token later "
                    "gives everybody a new leaderboard row.")
    if not os.access(qb.BASE_DIR, os.W_OK):
        add("fail", f"The folder {qb.BASE_DIR} is not writable: scores cannot be saved.")
    if not os.environ.get("HEARTBEAT_URL") and not os.environ.get("GITHUB_ACTIONS"):
        add("warn", "HEARTBEAT_URL is not set: you will not hear if the bot dies (see SETUP.md, Heartbeat).")
    return checks


def print_preflight(checks: List[Check]) -> int:
    icon = {"ok": "\u2705", "warn": "\u26A0\uFE0F ", "fail": "\u274C"}
    for level, text in checks:
        print(f"{icon[level]} {text}")
    failed = sum(1 for level, _ in checks if level == "fail")
    warned = sum(1 for level, _ in checks if level == "warn")
    print(f"\n{'NOT READY' if failed else 'READY'}: {failed} problem(s), {warned} warning(s).")
    return EXIT_FAILED if failed else EXIT_OK


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #

def parse_args(argv: Any = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Let admins start quizzes from Telegram (/startOpenRank).")
    parser.add_argument("--dry-run", action="store_true",
                        help="show the settings and the quiz list; send nothing and do not listen")
    parser.add_argument("--preflight", action="store_true",
                        help="check that everything is ready (token, group, admin rights, quizzes ...); send nothing")
    parser.add_argument("--test-chat", action="store_true",
                        help="listen in the test chat (TEST_CHAT_ID) instead of the group; nothing is saved")
    parser.add_argument("--max-minutes", type=float, default=0,
                        help="stop listening after this many minutes (when no quiz is running); 0 = never")
    parser.add_argument("--hard-minutes", type=float, default=0,
                        help="never start a quiz that would not end within this many minutes; 0 = no limit")
    return parser.parse_args(argv)


def handle_signal(signum: int, frame: Any) -> None:
    logger.warning("Received signal %s: shutting down...", signum)
    qb.shutdown_event.set()


def config(test_chat: bool) -> Tuple[str, str]:
    token = (os.environ.get("BOT_TOKEN") or "").strip()
    chat = os.environ.get("TEST_CHAT_ID" if test_chat else "CHAT_ID", "").strip()
    missing = [name for name, value in (("BOT_TOKEN", token), ("TEST_CHAT_ID" if test_chat else "CHAT_ID", chat))
               if not value]
    if missing:
        raise RuntimeError("Missing environment variable(s): " + ", ".join(missing))
    return token, qb.validate_chat_id(chat)


def dry_run() -> int:
    timers, counts, strategy = env_timers(), env_counts(), env_strategy()
    hours = os.environ.get("ADMIN_BOT_HOURS", "").strip()
    try:
        sched.parse_window(hours)
    except sched.ScheduleError as exc:
        print(f"ADMIN_BOT_HOURS is not valid: {exc}")
        return EXIT_CONFIG
    nodes = build_tree(default_catalog())
    subjects = [node for node in nodes.values() if node["chapters"]]
    print(f"Number of questions: {', '.join(map(str, counts))} | time per question: "
          f"{', '.join(f'{t} s' for t in timers)} | strategy: {strategy} | "
          f"listening hours: {hours or 'all day'} (India time)")
    timetable = daily.load_config()
    print("Daily timetable (India time): " + (", ".join(
        f"{slot.clock} {'quiz' if slot.kind == daily.QUIZ else 'practice set'}" for slot in timetable.slots)
        if timetable.enabled else "off"))
    print(f"{len(subjects)} subject(s) in the menu:")

    def show(node_id: int, depth: int) -> None:
        node = nodes[node_id]
        if node_id:
            print(f"{'  ' * depth}{node['name']}" + (" \u203A" if node["children"] else ""))
        for row in node["chapters"]:
            label = row["chapter"] if row["number"] is None else f"{row['number']:02d}. {row['chapter']}"
            print(f"{'  ' * (depth + 2)}{label:<46} {row['questions']:>5} question(s)")
        for child in node["children"]:
            show(child, depth + 1)

    show(0, 0)
    return EXIT_OK if subjects else EXIT_CONFIG


def main(argv: Any = None) -> int:
    qb.setup_logging()
    args = parse_args(argv)
    if args.dry_run:
        return dry_run()
    try:
        token, chat_id = config(args.test_chat)
        sched.parse_window(os.environ.get("ADMIN_BOT_HOURS", ""))
    except (RuntimeError, ValueError) as exc:
        logger.error("%s", exc)
        return EXIT_CONFIG
    if args.test_chat:
        logger.warning("TEST CHAT: listening in the test chat; nothing is saved to the leaderboards.")

    signal.signal(signal.SIGINT, handle_signal)
    try:
        signal.signal(signal.SIGTERM, handle_signal)
    except (ValueError, OSError):
        pass

    with requests.Session() as session, requests.Session() as poll_session:
        def api(method: str, payload: Dict[str, Any]) -> Any:
            return qb.call_telegram(session, token, method, payload)

        if args.preflight:
            return print_preflight(preflight(api, chat_id))
        group_id = resolve_group_id(api, chat_id)
        if group_id is None:
            logger.error("Could not find the chat %s. Check CHAT_ID and that the bot is a member.", chat_id)
            return EXIT_CONFIG
        owner = qb.owner_chat_id()
        me = api("getMe", {})
        info = me.data.get("result") if me.ok else None
        menu = AdminMenu(api, group_id, owner, timers=env_timers(), counts=env_counts(),
                         bot_username=info.get("username") if isinstance(info, dict) else None,
                         stop_callback=qb.QUIZ_ABORT.set)
        timetable = daily.load_config()

        def clock_now() -> datetime:
            return datetime.now(timezone.utc)

        def next_line() -> str:
            return daily.next_text(timetable, clock_now()) if timetable.enabled else ""

        import open_quiz
        home = api("getChat", {"chat_id": group_id})
        menu.where = str((home.data.get("result") or {}).get("title") or "") if home.ok else ""
        if not args.test_chat:
            menu.load_last = lambda: open_quiz.last_quiz(None)
            if timetable.enabled:
                menu.daily_switch = open_quiz.daily_switch(None, lambda: daily.open_keys(timetable, clock_now()))
        replier = responder.Responder(
            api, qb.quiz_list_text, owner, owner_username=qb.owner_username(),
            my_stats_text=lambda user_id: open_quiz.my_stats_text(user_id, next_line=next_line()),
            schedule_lines=lambda: daily.start_lines(timetable), next_line=next_line,
            mistakes_provider=open_quiz.take_mistakes,
            mistakes_restore=open_quiz.restore_mistakes)
        listener = Listener(token, chat_id, api, menu, replier, real_fetch(poll_session, token),
                            persist=not args.test_chat, strategy=env_strategy(),
                            max_minutes=args.max_minutes, hard_minutes=args.hard_minutes,
                            hours=os.environ.get("ADMIN_BOT_HOURS", "").strip(),
                            store=None if args.test_chat else ProgressStore(), session=session,
                            daily_config=None if args.test_chat else timetable)
        listener.outside = open_quiz.OpenQuiz(api, group_id, owner, config=listener.daily_config,
                                              now=listener.now, timers=env_timers(), counts=env_counts(),
                                              bot_username=menu.bot_username)
        jobs, fetch = listener.outside.jobs, listener.fetch
        listener.fetch = lambda offset, seconds: jobs.unlocked(fetch, offset, seconds)
        listener.sleep = replier.sleep = jobs.sleep
        menu.stop_callback = lambda: jobs.stop(group_id)
        heartbeat = None
        url = os.environ.get("HEARTBEAT_URL", "").strip()
        if url and not args.test_chat:
            heartbeat = Heartbeat(url, lambda: listener.alive_at)
            heartbeat.start()
        notify_started(token, args.test_chat)
        qb.PRIVATE_EXTRA = [("startopenrank", "Start a quiz"), ("stopopenrank", "Stop your quiz")]
        qb.sync_bot_commands(token)
        qb.WAIT_HOOK = jobs.wait
        try:
            return listener.run()
        finally:
            qb.PRIVATE_EXTRA, qb.WAIT_HOOK = [], None
            if heartbeat is not None:
                heartbeat.stop()


def notify_started(token: str, test_chat: bool) -> None:
    """Tell the owner the bot has started (not on GitHub, where it restarts every few hours by design)."""
    if test_chat or os.environ.get("GITHUB_ACTIONS") or os.environ.get("ADMIN_NOTIFY_START", "1") == "0":
        return
    owner = qb.owner_chat_id()
    if owner is None:
        return
    try:
        import socket
        qb.send_text(token, str(owner), f"\u2705 The admin quiz bot started on {socket.gethostname()}. "
                                        f"Admins can send {COMMAND_DISPLAY}.")
    except Exception:
        logger.exception("Could not tell the owner that the bot started.")


if __name__ == "__main__":
    sys.exit(main())
