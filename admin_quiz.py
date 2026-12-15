#!/usr/bin/env python3
"""Admin-started quizzes: an admin of the group starts a quiz from Telegram.

    1. An admin sends  /startOpenRank  (in the group, or to the bot in a private chat).
    2. The bot lists the SUBJECTS as buttons. The admin taps one.
    3. The bot lists the CHAPTERS of that subject (chapter number and name). The admin taps one.
    4. The bot asks how many questions: 25, 50, 75 or 100.
    5. The bot asks the time per question: 10 s, 15 s or 20 s.
    6. The quiz starts at once. Everything else works as for every other quiz: the questions
       are posted as quiz polls, the results and leaderboards are posted, the scores count for the
       weekly and monthly leaderboards and the question statistics are kept.

The subjects and chapters come from the file names in quizzes/:

    Subject Name_Chapter No_Chapter Name.json      e.g.  Biology_3_Cell Structure.json

Files named another way (for example the older 'Biology.json' or 'Idioms_idm.json') are listed as a
subject of their own with one entry, 'All questions'. A subject with only one entry skips the chapter
step. A chapter with fewer questions than a choice offers "All N" instead of the choices it cannot fill.

Only admins (and the owner, OWNER_CHAT_ID) can do this: the bot asks Telegram whether the person
is an administrator of the group (CHAT_ID). Everybody else gets a short "admins only" answer.

For this to work the bot has to be listening all the time (a command must be answered within a
second, and a button within a few seconds), so this is a long-running program. It runs
- on GitHub Actions (.github/workflows/admin_bot.yml): a job that listens for about 5.5 hours and then
  starts the next job, or
- on any computer or server:  python admin_quiz.py
While it runs, the scheduler (quiz.yml) and the marathon (marathon.yml) must be off: Telegram allows
only ONE program per bot to read the incoming messages.

It also answers /start, /quizlists and /contact (see responder.py) - now within seconds - and posts
the weekly and monthly leaderboards when they are due.

Settings (environment / repository variables):
    BOT_TOKEN, CHAT_ID           as for the other quizzes (the group the quizzes go to)
    OWNER_CHAT_ID                the owner's user id: always allowed, gets problem alerts
    ADMIN_COUNTS                 the choices for the number of questions. Default "25,50,75,100"
    ADMIN_TIMERS                 the choices for the time per question. Default "10,15,20"
    ADMIN_QUIZ_STRATEGY          "random" (default) or "hardest"
    ADMIN_BOT_HOURS              India-time hours the bot listens, e.g. "06:00-23:00". Default: all day
    ADMIN_COMMIT_DATA            "1" = commit scores.json/stats.json to git after each quiz
                                 (the workflow sets this)

Usage:
    python admin_quiz.py                      listen (until stopped)
    python admin_quiz.py --dry-run            show the settings and the subject / chapter list; send nothing
    python admin_quiz.py --test-chat          listen in the test chat (TEST_CHAT_ID); nothing is saved
    python admin_quiz.py --max-minutes 330 --hard-minutes 345
                                              what the workflow uses: stop listening after 330 minutes
                                              (when idle) and never start a quiz that would not end
                                              within 345 minutes, so the next job can take over
"""

import argparse
import logging
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import marathon_schedule as sched
import quiz_bot as qb
import responder

logger = logging.getLogger("quiz_bot")

COMMAND = "startopenrank"               # compared without upper/lower case: /startOpenRank works
COMMAND_DISPLAY = "/startOpenRank"
CALLBACK_PREFIX = "aq"                  # callback data: aq:<menu token>:<action>[:args]
DEFAULT_TIMERS: Tuple[int, ...] = (10, 15, 20)
DEFAULT_COUNTS: Tuple[int, ...] = (25, 50, 75, 100)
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
DATA_FILES = ("scores.json", "stats.json", "alerts.json")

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
    """About how long a quiz of `count` questions takes (the same formula as the marathon's)."""
    gap = timer + qb.POLL_GAP_SECONDS
    return int(count * (gap + 1) + timer + qb.RESULT_GRACE_SECONDS + 20)


def default_catalog() -> List[Dict[str, Any]]:
    """Every quiz that can be played, as menu rows.

    A file named  Subject Name_Chapter No_Chapter Name  becomes a chapter of that subject. Any other
    file (an older name such as 'Biology' or 'Idioms_idm') is a subject of its own with one entry,
    'All questions'.
    """
    rows: List[Dict[str, Any]] = []
    for row in qb.quiz_catalog():
        if row["error"] or row["questions"] <= 0:
            continue
        parsed = qb.parse_chapter_id(row["id"])
        if parsed:
            subject, number, chapter = parsed
            known = qb.subject_for_quiz_id(subject)
            subject = known[0] if known else subject
        else:
            subject, number, chapter = qb.quiz_display_name(row["id"]), None, ALL_QUESTIONS
        rows.append({"id": row["id"], "subject": subject, "number": number, "chapter": chapter,
                     "name": qb.quiz_display_name(row["id"]), "questions": row["questions"]})
    return rows


def group_by_subject(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """[{'name': 'Biology', 'chapters': [row, ...]}, ...]: subjects A-Z, chapters by number (2 before 10)."""
    grouped: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        entry = grouped.setdefault(row["subject"].casefold(), {"name": row["subject"], "chapters": []})
        entry["chapters"].append(row)
    subjects = sorted(grouped.values(), key=lambda item: qb.natural_key(item["name"]))
    for item in subjects:
        item["chapters"].sort(key=lambda r: (r["number"] is None, r["number"] or 0, qb.natural_key(r["chapter"])))
    return subjects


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


@dataclass
class _Menu:
    token: str
    chat_id: int
    message_id: int
    user_id: int
    subjects: List[Dict[str, Any]]
    touched: float


def _label(text: str, limit: int = LABEL_LENGTH) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def _user_name(user: Dict[str, Any]) -> str:
    name = " ".join(str(user[k]) for k in ("first_name", "last_name") if user.get(k))
    return name or str(user.get("username") or user.get("id") or "an admin")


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
                 token_factory: Callable[[], str] = lambda: secrets.token_hex(2),
                 bot_username: Optional[str] = None):
        self.api = api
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
            if responder.parse_command(text)[0] != COMMAND:         # parse_command ignores upper/lower case
                return False
            head = text.strip().split(None, 1)[0]                    # "/startOpenRank@SomeBot": only if it is us
            target = head.split("@", 1)[1].lower() if "@" in head else ""
            return not (target and self.bot_username and target != self.bot_username)
        return False

    def handle(self, update: Dict[str, Any], busy: Optional[str] = None) -> Optional[StartRequest]:
        """Process one update; returns a StartRequest when the admin has chosen everything.

        `busy` is the name of the quiz that is running right now, if any: nothing new can start.
        """
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            return self._on_callback(callback, busy)
        message = update.get("message")
        if isinstance(message, dict):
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

    # ----- /startOpenRank ---------------------------------------------------------- #
    def _on_command(self, message: Dict[str, Any], busy: Optional[str]) -> Optional[StartRequest]:
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            return None
        if chat_id != self.group_id and chat.get("type") != "private":
            return None                                   # some other group: not ours
        date = message.get("date")
        if isinstance(date, (int, float)) and self.wall() - date > STALE_COMMAND_SECONDS:
            return None                                   # sent while the bot was off: do not start now
        user = message.get("from") if isinstance(message.get("from"), dict) else {}
        sender_chat = message.get("sender_chat") if isinstance(message.get("sender_chat"), dict) else {}
        # An admin who posts anonymously writes "as the group": only admins can do that.
        anonymous = chat_id == self.group_id and sender_chat.get("id") == chat_id
        user_id = user.get("id")
        if anonymous:
            user_id, admin = 0, True
        elif not isinstance(user_id, int) or user.get("is_bot"):
            return None
        else:
            admin = self.is_admin(user_id)
        if not admin:
            self._notice(chat_id, user_id, "\u26D4 Only the admins of the group can start a quiz.")
            return None
        if busy:
            self._notice(chat_id, user_id, f"\u23F3 A quiz is running right now ({busy}). "
                                           f"Please wait until it ends, then send {COMMAND_DISPLAY} again.")
            return None
        subjects = group_by_subject(self.catalog())
        if not subjects:
            self._notice(chat_id, user_id, "No quiz is available right now.")
            return None
        self._close_old("This menu was replaced by a newer one.")
        menu = _Menu(token=self.token_factory(), chat_id=chat_id, message_id=0, user_id=user_id,
                     subjects=subjects, touched=self.clock())
        text, markup = self._subjects_view(menu, 0)
        result = self.api("sendMessage", {"chat_id": chat_id, "text": text, "reply_markup": markup})
        message_data = result.data.get("result") if result.ok else None
        if not isinstance(message_data, dict) or not isinstance(message_data.get("message_id"), int):
            logger.warning("Could not post the quiz menu to chat %s.", chat_id)
            return None
        menu.message_id = message_data["message_id"]
        self.menu = menu
        logger.info("Quiz menu opened by %s in chat %s.", _user_name(user) if user else "an admin", chat_id)
        return None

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
        if busy:
            answer("A quiz is running right now. Please wait until it ends.", True)
            return None
        menu.touched = self.clock()

        action, args = parts[2], parts[3:]
        try:
            if action == "x":                                           # cancel
                self.menu = None
                self._edit(menu, f"Cancelled. Send {COMMAND_DISPLAY} to start again.", None)
            elif action == "s":                                         # the subject list (a page of it)
                self._edit(menu, *self._subjects_view(menu, int(args[0])))
            elif action == "u":                                         # a subject was chosen
                subject = self._subject(menu, int(args[0]))
                if len(subject["chapters"]) == 1:                       # nothing to choose: go on
                    self._edit(menu, *self._count_view(menu, int(args[0]), 0))
                else:
                    self._edit(menu, *self._chapters_view(menu, int(args[0]), 0))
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
            elif action == "t":                                         # the time was chosen: go
                subject_index, chapter_index, count, seconds = (int(a) for a in args[:4])
                row = self._chapter(menu, subject_index, chapter_index)
                if (count not in [value for value, _label_text in self._count_choices(row["questions"])]
                        or seconds not in self.timers):
                    raise ValueError("no such choice")
                self.menu = None
                self._edit(menu, f"\u2705 Starting {row['name']}: {count} questions, {seconds} seconds each.",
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
    def _subject(menu: _Menu, index: int) -> Dict[str, Any]:
        if not 0 <= index < len(menu.subjects):
            raise ValueError("no such subject")
        return menu.subjects[index]

    def _chapter(self, menu: _Menu, subject_index: int, chapter_index: int) -> Dict[str, Any]:
        chapters = self._subject(menu, subject_index)["chapters"]
        if not 0 <= chapter_index < len(chapters):
            raise ValueError("no such chapter")
        return chapters[chapter_index]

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
    def _subjects_view(self, menu: _Menu, page: int) -> Tuple[str, Dict[str, Any]]:
        pages = _pages(len(menu.subjects), SUBJECT_PAGE_SIZE)
        page = min(max(page, 0), pages - 1)
        first = page * SUBJECT_PAGE_SIZE
        buttons = [{"text": _label(item["name"]), "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:u:{first + i}"}
                   for i, item in enumerate(menu.subjects[first:first + SUBJECT_PAGE_SIZE])]
        keyboard = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        nav = self._nav(menu, "s", "", page, pages)
        if nav:
            keyboard.append(nav)
        keyboard.append([self._cancel(menu)])
        suffix = f"  (page {page + 1} of {pages})" if pages > 1 else ""
        return f"\U0001F3AF Start a quiz{suffix}\n\nChoose the subject:", {"inline_keyboard": keyboard}

    def _chapters_view(self, menu: _Menu, subject_index: int, page: int) -> Tuple[str, Dict[str, Any]]:
        subject = self._subject(menu, subject_index)
        chapters = subject["chapters"]
        pages = _pages(len(chapters), CHAPTER_PAGE_SIZE)
        page = min(max(page, 0), pages - 1)
        first = page * CHAPTER_PAGE_SIZE
        keyboard = []
        for i, row in enumerate(chapters[first:first + CHAPTER_PAGE_SIZE]):
            label = row["chapter"] if row["number"] is None else f"{row['number']}. {row['chapter']}"
            keyboard.append([{"text": _label(label, CHAPTER_LABEL_LENGTH),
                              "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:h:{subject_index}:{first + i}"}])
        nav = self._nav(menu, "c", f"{subject_index}:", page, pages)
        if nav:
            keyboard.append(nav)
        keyboard.append([{"text": "\u2B05 Subjects", "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:s:0"},
                         self._cancel(menu)])
        suffix = f"  (page {page + 1} of {pages})" if pages > 1 else ""
        return f"\U0001F3AF {subject['name']}{suffix}\n\nChoose the chapter:", {"inline_keyboard": keyboard}

    def _count_view(self, menu: _Menu, subject_index: int, chapter_index: int) -> Tuple[str, Dict[str, Any]]:
        row = self._chapter(menu, subject_index, chapter_index)
        back = ("s:0" if len(self._subject(menu, subject_index)["chapters"]) == 1
                else f"c:{subject_index}:0")
        keyboard = [[{"text": label, "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:n:{subject_index}:"
                                                      f"{chapter_index}:{value}"}
                     for value, label in self._count_choices(row["questions"])],
                    [{"text": "\u2B05 Back", "callback_data": f"{CALLBACK_PREFIX}:{menu.token}:{back}"},
                     self._cancel(menu)]]
        return (f"\U0001F3AF {row['name']}\n{row['questions']} questions available\n\n"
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
        return (f"\U0001F3AF {row['name']}\n{count} questions\n\nHow much time for each question?",
                {"inline_keyboard": keyboard})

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
    def __init__(self, token: str, chat_id: str, api: Api, menu: AdminMenu, replier: Any, fetch: Fetch, *,
                 persist: bool = True, strategy: str = "random",
                 max_minutes: float = 0, hard_minutes: float = 0, hours: str = "",
                 poll_seconds: int = POLL_SECONDS, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.token, self.chat_id, self.api = token, chat_id, api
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
            return None                                     # answers matter only while a quiz runs
        if self.menu.handles(update):
            return self.menu.handle(update, busy=self.busy)
        callback = update.get("callback_query")
        if isinstance(callback, dict):                      # a button of something old: stop its spinner
            self.api("answerCallbackQuery", {"callback_query_id": callback.get("id")})
            return None
        if responder.wanted(update) and qb.commands_enabled():
            self.replier.handle(update)
        return None

    def hook(self, update: Dict[str, Any]) -> bool:
        """Called by the answer collector for every non-answer update while a quiz is running."""
        self.route(update)                                  # busy is set: nothing can start from here
        return True

    # ----- the quiz ---------------------------------------------------------------- #
    def _say(self, chat_id: int, text: str) -> None:
        self.api("sendMessage", {"chat_id": chat_id, "text": text})

    def start(self, request: StartRequest) -> None:
        estimate = estimate_seconds(request.questions, request.timer)
        if self.hard_seconds and (self.clock() - self.started) + estimate > self.hard_seconds:
            self._say(request.chat_id, "\u23F3 The quiz bot is restarting to stay online. "
                                       f"Please send {COMMAND_DISPLAY} again in about 2 minutes.")
            self.stop_reason = "restart"
            return
        try:
            questions = qb.load_quiz(request.quiz_id)
        except ValueError as exc:
            logger.error("%s", exc)
            self._say(request.chat_id, "\u26A0\uFE0F Could not load that quiz. The owner has been told.")
            qb.owner_alert(self.token, f"admin-load:{request.quiz_id}",
                           f"The quiz \u201c{request.name}\u201d could not be loaded for an admin: {exc}")
            return

        when = datetime.now(timezone.utc)
        key = f"{request.quiz_id}@admin-{when:%Y%m%d%H%M%S}" if self.persist else f"{request.quiz_id}@manual"
        entry = qb.ScheduleEntry(
            when=when, quiz_id=request.quiz_id, key=key, pick=request.questions, strategy=self.strategy,
            timer=request.timer, no_repeat_days=None,
            intro=f"{request.questions} questions \u00B7 {request.timer} seconds each. Good luck!")
        scores = qb.load_scores() if self.persist else None
        stats = qb.load_stats() if self.persist else None

        logger.info("=== Admin quiz: %s, %d questions, %d s each (started by %s) ===",
                    request.quiz_id, request.questions, request.timer, request.user_name)
        self._share_offset()
        self.busy = request.name
        try:
            outcome = qb.run_quiz(questions, self.token, self.chat_id, request.quiz_id, entry=entry,
                                  stats=stats, now=when, scores=scores)
        finally:
            self.busy = None
            self._take_offset_back()
        qb.log_outcome(request.quiz_id, outcome)
        self.quizzes_run += 1

        if outcome.sent == 0:
            self._say(request.chat_id, "\u26A0\uFE0F Nothing could be posted. Is the bot still an admin of the group?")
            qb.owner_alert(self.token, f"admin-post:{request.quiz_id}",
                           f"An admin started \u201c{request.name}\u201d but nothing could be posted. "
                           "Is the bot still an admin of the group?")
            return
        if outcome.failed:
            qb.owner_alert(self.token, f"admin-partial:{request.quiz_id}",
                           f"\u201c{request.name}\u201d was only partly posted: {outcome.sent} questions went "
                           f"out, {outcome.failed} failed.")
        if self.persist and scores is not None:
            qb.anonymise_scores(scores)                   # the same one-time tidy-up the other modes do
            if outcome.board:
                qb.add_to_scores(scores, outcome.board, when)
                qb.update_streaks(scores, outcome.board, when)
                qb.save_data(qb.SCORES_FILE, scores, "This quiz was not added to the weekly and monthly totals.")
            if stats is not None and outcome.stats:
                qb.record_question_stats(stats, outcome.stats, request.quiz_id, when)
                qb.save_data(qb.STATS_FILE, stats, "Question statistics for this quiz were not saved.")
            now = datetime.now(timezone.utc)
            qb.post_weekly_if_due(self.token, self.chat_id, scores, now)
            qb.post_monthly_if_due(self.token, self.chat_id, scores, now)
            commit_data(f"Admin quiz: {request.name} ({request.timer} s)")
        leftovers, qb.COMMAND_INBOX[:] = list(qb.COMMAND_INBOX), []
        for update in leftovers:                      # anything the hook did not take
            self.route(update)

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
        """Post the weekly / monthly leaderboard when it is due (normally the scheduler's job)."""
        if not self.persist:
            return
        try:
            scores = qb.load_scores()
            now = datetime.now(timezone.utc)
            qb.post_weekly_if_due(self.token, self.chat_id, scores, now)
            qb.post_monthly_if_due(self.token, self.chat_id, scores, now)
            commit_data("Leaderboards posted")
        except Exception:
            logger.exception("The leaderboard check failed (the bot keeps listening).")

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
        previous_hook, previous_updates = qb.UPDATE_HOOK, qb.ALLOWED_UPDATES
        qb.UPDATE_HOOK = self.hook                       # answer commands and buttons during a quiz too
        if "callback_query" not in qb.ALLOWED_UPDATES:
            qb.ALLOWED_UPDATES = list(qb.ALLOWED_UPDATES) + ["callback_query"]
        try:
            while not qb.shutdown_event.is_set():
                reason = self.should_stop()
                if reason:
                    self.stop_reason = reason
                    break
                if self.last_maintenance is None or self.clock() - self.last_maintenance >= MAINTENANCE_SECONDS:
                    self.last_maintenance = self.clock()
                    self.maintenance()
                status, updates = self.fetch(self.offset, self.poll_seconds)
                if status == 409:
                    conflicts += 1
                    logger.warning("Another program is reading this bot's messages (%d/%d). Is the scheduler "
                                   "or the marathon still switched on?", conflicts, MAX_CONFLICTS)
                    if conflicts >= MAX_CONFLICTS:
                        qb.owner_alert(self.token, "admin-conflict",
                                       "The admin quiz bot cannot read messages because another program "
                                       "uses this bot's token (the Quiz Scheduler or the Quiz Marathon "
                                       "workflow, or a webhook). Switch it off.", repeat_hours=12)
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
                            if self.stop_reason:
                                break
                    except Exception:
                        logger.exception("Could not handle one update (the bot keeps listening).")
        finally:
            self.confirm()
            qb.UPDATE_HOOK, qb.ALLOWED_UPDATES = previous_hook, previous_updates
        logger.info("Stopped listening (%s). %d admin quiz(zes) run.", self.stop_reason or "shutdown",
                    self.quizzes_run)
        return EXIT_OK

    def confirm(self) -> None:
        """Tell Telegram everything up to here was handled, so the next run does not see it again."""
        if self.offset is not None:
            self.api("getUpdates", {"offset": self.offset, "limit": 1, "timeout": 0,
                                    "allowed_updates": qb.ALLOWED_UPDATES})


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #

def parse_args(argv: Any = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Let admins start quizzes from Telegram (/startOpenRank).")
    parser.add_argument("--dry-run", action="store_true",
                        help="show the settings and the quiz list; send nothing and do not listen")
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
    subjects = group_by_subject(default_catalog())
    print(f"Number of questions: {', '.join(map(str, counts))} | time per question: "
          f"{', '.join(f'{t} s' for t in timers)} | strategy: {strategy} | "
          f"listening hours: {hours or 'all day'} (India time)")
    print(f"{len(subjects)} subject(s) in the menu:")
    for subject in subjects:
        print(f"  {subject['name']}")
        for row in subject["chapters"]:
            label = row["chapter"] if row["number"] is None else f"{row['number']}. {row['chapter']}"
            print(f"      {label:<44} {row['questions']:>5} questions   [{row['id']}]")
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

    import requests
    with requests.Session() as session, requests.Session() as poll_session:
        def api(method: str, payload: Dict[str, Any]) -> Any:
            return qb.call_telegram(session, token, method, payload)

        group_id = resolve_group_id(api, chat_id)
        if group_id is None:
            logger.error("Could not find the chat %s. Check CHAT_ID and that the bot is a member.", chat_id)
            return EXIT_CONFIG
        owner = qb.owner_chat_id()
        me = api("getMe", {})
        info = me.data.get("result") if me.ok else None
        menu = AdminMenu(api, group_id, owner, timers=env_timers(), counts=env_counts(),
                         bot_username=info.get("username") if isinstance(info, dict) else None)
        replier = responder.Responder(api, qb.quiz_list_text, owner, owner_username=qb.owner_username())
        listener = Listener(token, chat_id, api, menu, replier, real_fetch(poll_session, token),
                            persist=not args.test_chat, strategy=env_strategy(),
                            max_minutes=args.max_minutes, hard_minutes=args.hard_minutes,
                            hours=os.environ.get("ADMIN_BOT_HOURS", "").strip())
        qb.sync_bot_commands(token)
        return listener.run()


if __name__ == "__main__":
    sys.exit(main())
