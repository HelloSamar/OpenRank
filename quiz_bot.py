#!/usr/bin/env python3
"""
Scheduled Telegram Quiz Poll poster.

This file is a modified version that adds:
- --intro CLI option for manual runs
- SIGINT/SIGTERM graceful shutdown handling
- getUpdates offset persistence to BASE_DIR/.updates_offset
- Optional webhook scaffold (opt-in via WEBHOOK_ENABLED env var)

All other behaviour remains as in the original project.
"""

import argparse
import hashlib
import hmac
import html as htmllib
import json
import logging
import os
import queue
import random
import re
import sys
import tempfile
import time
import signal
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
import threading

import requests
import responder
from quiz_subject_prefixes import SUBJECT_BY_PREFIX as _SUBJECT_BY_PREFIX
from quiz_subject_support import TIMER_BY_SUBJECT_PREFIX, subject_for_quiz_id
from http.server import BaseHTTPRequestHandler, HTTPServer

# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

TELEGRAM_API_BASE = "https://api.telegram.org"

DELAY_BETWEEN_POLLS = 15        # pause between quiz sets (and the wait if a quiz has no timer)
MAX_ATTEMPTS = 3                # total tries per request (1 initial + 2 retries)
BACKOFF_BASE = 2                # retry delay = BACKOFF_BASE ** attempt seconds
MAX_RETRY_AFTER = 120           # cap for Telegram's "retry_after" (HTTP 429)
REQUEST_TIMEOUT = (10, 30)      # (connect, read) timeouts in seconds

# --- Poll behaviour (change these to taste) ---------------------------------
POLL_TIMER_SECONDS = 15           # default
TIMER_BY_PREFIX = {
    "ows": 10,    # one word substitution
    "idm": 15,    # idioms
    "rsn": 25,    # reasoning
    "mth": 60,    # maths
    "cmp": 15,    # computer knowledge
}
TIMER_BY_PREFIX.update({k: v for k, v in TIMER_BY_SUBJECT_PREFIX.items() if k not in TIMER_BY_PREFIX})
POLL_GAP_SECONDS = 0              # extra pause after a poll closes, before the next one

REPEAT_COOLDOWN_DAYS = 7
STRATEGIES = ("random", "hardest")

ANONYMOUS_POLLS = False
SHUFFLE_QUESTIONS = True        # random order every time a set is posted
SHOW_QUESTION_NUMBERS = True    # question text starts with "Q3/10: "
QUESTION_PREFIX_RESERVE = 12

POST_RESULTS = True
MARKS_CORRECT = 2.0
MARKS_WRONG = 0.5
SHOW_ANSWER_KEY = False
RESULTS_MAX_ROWS = 20
RESULT_GRACE_SECONDS = 3
MAX_LONG_POLL = 3               # keep short: a shutdown request waits for the current poll

SUBJECT_BY_PREFIX = dict(_SUBJECT_BY_PREFIX)

# --- Safety nets ----------------------------------------------------------------
MAX_LATE_HOURS = 12             # a quiz later than this is skipped, not posted (0 = never skip)
SCHEDULE_WARN_DAYS = 14         # tell the owner when less than this many days are scheduled
ALERT_REPEAT_HOURS = 6          # a problem that is still there is repeated this often
PIN_WEEKLY_LEADERBOARD = False  # True: pin the weekly leaderboard (the bot needs the "pin" right)
SYNC_COMMANDS = True            # keep the bot's command menu equal to COMMANDS in responder.py

# After the last quiz of a run, post two extra messages: tomorrow's schedule and the list of
# all quizzes, each with a "contact the owner" note. Set to False to switch one off.
POST_NEXT_DAY_SCHEDULE = True
POST_QUIZ_LIST = True

# Engagement extras
REMINDER_MINUTES_BEFORE = 30     # reminder post this long before a quiz (0 = no reminders)
STREAK_MIN_SHOW = 2              # show a streak (fire + days) from this many days in a row
STREAK_KEEP_DAYS = 60            # forget people who have not played for this long
AWARD_MIN_ANSWERS = 20           # answers needed before someone can win an award
AWARD_MIN_ACCURACY = 0.5         # "Fastest" only counts people who got at least this share right
IMPROVED_MIN_GAIN = 0.05         # "Most improved" needs at least +5 percentage points accuracy

POST_WEEKLY = True
LOCAL_TZ_NAME = "IST"
LOCAL_TZ = timezone(timedelta(hours=5, minutes=30))
WEEK_RESET_DAY = 6
WEEK_RESET_HOUR = 20
WEEK_RESET_MINUTE = 0
WEEKLY_POST_HOURS_BEFORE_RESET = 1
WEEKLY_CATCHUP_HOURS = 12
WEEKLY_MAX_ROWS = 20
WEEKS_TO_KEEP = 8

# Monthly leaderboard: a month runs from 8:00 PM IST on the last day of the previous month to
# 8:00 PM IST on the last day of this month (the same idea as the weekly reset).
POST_MONTHLY = True
MONTH_RESET_HOUR = 20
MONTH_RESET_MINUTE = 0
MONTHLY_POST_HOURS_BEFORE_RESET = 1
MONTHLY_CATCHUP_HOURS = 12
MONTHLY_MAX_ROWS = 20
MONTHS_TO_KEEP = 12
PIN_MONTHLY_LEADERBOARD = False  # True: pin the monthly leaderboard (the bot needs the "pin" right)
LEADERBOARD_NOTE = "\u2705 These scores will be added to the weekly and monthly leaderboards."

MAX_QUESTION_LENGTH = 300
MAX_OPTION_LENGTH = 100
MAX_EXPLANATION_LENGTH = 200
MIN_OPTIONS = 2
MAX_OPTIONS = 10
MIN_TIMER = 5
MAX_TIMER = 600
MAX_MESSAGE_LENGTH = 4000

BASE_DIR = Path(__file__).resolve().parent
QUIZ_DIR = BASE_DIR / "quizzes"
SCHEDULE_FILE = BASE_DIR / "schedule.json"
SENT_FILE = BASE_DIR / "sent.json"
# Only the newest quizzes in sent.json keep their question list; older records keep just the
# "already posted" facts (key, posted_at, sent, failed, skipped). Nothing reads the lists back.
SENT_QUESTION_LISTS_TO_KEEP = 14
SCORES_FILE = BASE_DIR / "scores.json"
STATS_FILE = BASE_DIR / "stats.json"
UPDATES_OFFSET_FILE = BASE_DIR / ".updates_offset"
ALERTS_FILE = BASE_DIR / "alerts.json"      # when each problem was last reported to the owner

MAX_QUIZ_ID_LENGTH = 150


def valid_quiz_id(quiz_id: Any) -> bool:
    """A quiz id is the path of the file inside quizzes/, without '.json'.

    A file straight in quizzes/ has an id like 'Synonyms Set 1_ows'. A file inside folders has an id like
    'General Studies/Biology/01_Cell': the folders, then the file name, separated by '/'.
    Spaces and special characters are fine. Not allowed: nothing at all, more than 150 characters, '\\',
    control characters (a line break, for example), an empty part ('a//b'), a part that starts with a dot
    (this also rules out '..'), or a space at the start or end of the id or of a part.
    """
    if not isinstance(quiz_id, str) or not 1 <= len(quiz_id) <= MAX_QUIZ_ID_LENGTH:
        return False
    if quiz_id != quiz_id.strip() or "\\" in quiz_id:
        return False
    if any(unicodedata.category(ch) == "Cc" for ch in quiz_id):
        return False
    for part in quiz_id.split("/"):
        if not part or part != part.strip() or part.startswith("."):
            return False
    return True


def quiz_ids() -> List[str]:
    """Every quiz file under quizzes/, folders included, as an id ('General Studies/Biology/01_Cell').

    Files and folders whose name starts with a dot are ignored. Sorted so that 'Chapter 2' comes before 'Chapter 10'.
    """
    found: List[str] = []
    try:
        for path in QUIZ_DIR.rglob("*.json"):
            relative = path.relative_to(QUIZ_DIR)
            if path.is_file() and not any(part.startswith(".") for part in relative.parts):
                found.append(relative.with_suffix("").as_posix())
    except OSError:
        return []
    return sorted(found, key=natural_key)


COMBINED_NUMBER = 0
COMBINED_NAME = "All chapters combined"
_CHAPTER_STEM = re.compile(r"^(\d{1,3})_(.*)$")


def combined_id(folder: str) -> str:
    """The id of the virtual quiz that holds every chapter of a subject folder: 'General Studies/Biology/00_All ...'."""
    return f"{folder}/{COMBINED_NUMBER:02d}_{COMBINED_NAME}"


def is_combined_id(quiz_id: str) -> bool:
    """Chapter number 00 of a subject folder means 'all its chapters together' (there is no file for it)."""
    folder, slash, stem = quiz_id.rpartition("/")
    match = _CHAPTER_STEM.match(stem)
    return bool(slash and folder and match and int(match.group(1)) == COMBINED_NUMBER)


def chapter_ids_in(folder: str) -> List[str]:
    """The numbered chapter files (01, 02 ...) directly inside a folder, in order."""
    found = []
    for quiz_id in quiz_ids():
        parent, _slash, stem = quiz_id.rpartition("/")
        match = _CHAPTER_STEM.match(stem)
        if parent == folder and match and int(match.group(1)) != COMBINED_NUMBER:
            found.append((int(match.group(1)), natural_key(stem), quiz_id))
    return [quiz_id for _number, _key, quiz_id in sorted(found)]

Question = Tuple[str, List[str], int, str]

logger = logging.getLogger("quiz_bot")
QUESTION_ID_CACHE: Dict[Tuple[str, str], str] = {}
MEDALS = {1: "\U0001F947", 2: "\U0001F948", 3: "\U0001F949"}

# Graceful shutdown event
shutdown_event = threading.Event()
# Set to end the quiz that is running now (the bot itself keeps running): the questions already posted are
# scored and the results are posted, exactly as after a normal ending. admin_quiz.py sets it for /stopOpenRank.
QUIZ_ABORT = threading.Event()
# Optional: called about every few seconds while a quiz waits (admin_quiz.py uses it as a heartbeat).
TICK_HOOK: Optional[Callable[[], None]] = None


def stop_requested() -> bool:
    """True when the bot is shutting down or an admin asked to stop the running quiz."""
    return shutdown_event.is_set() or QUIZ_ABORT.is_set()


def wait_or_stop(seconds: float) -> None:
    """Sleep for `seconds`, but wake up at once when a stop is requested."""
    deadline = time.monotonic() + seconds
    while not stop_requested():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        shutdown_event.wait(min(remaining, 0.5))

# Webhook configuration (opt-in)
WEBHOOK_ENABLED = os.environ.get("WEBHOOK_ENABLED", "false").lower() in ("1", "true", "yes")


def _env_port(name: str, default: int) -> int:
    try:
        port = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return port if 0 < port < 65536 else default


WEBHOOK_PORT = _env_port("WEBHOOK_PORT", 8080)
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")  # optional shared secret header
MAX_WEBHOOK_BODY = 1_000_000  # bytes; Telegram updates are far smaller
# poll_answer objects received by the webhook server, drained by AnswerCollector.
WEBHOOK_UPDATES: "queue.Queue[Dict[str, Any]]" = queue.Queue()

# Commands (/start, /quizlists, /request, /contact): see responder.py.
# Both the answer collector and the responder ask for messages as well as poll answers,
# so Telegram keeps messages that arrive while a quiz is running.
ALLOWED_UPDATES = ["poll_answer", "message"]
COMMAND_INBOX: List[Dict[str, Any]] = []   # command messages the collector saw during a quiz
# Optional: called for every update the collector reads that is not a poll answer (admin_quiz.py uses
# it to answer commands and menu buttons at once, even while a quiz is running). Return True when the
# update was handled; otherwise it is kept for process_commands as before.
UPDATE_HOOK: Optional[Callable[[Dict[str, Any]], bool]] = None
MAX_COMMAND_INBOX = 1000
WAIT_HOOK: Optional[Callable[[Any, float], None]] = None   # admin_quiz.py: run quizzes side by side
MAX_COMMAND_FETCHES = 5                    # x100 updates per run; the rest waits for the next run

# --------------------------------------------------------------------------- #
# Data classes
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class ScheduleEntry:
    when: datetime
    quiz_id: str
    key: str
    pick: Optional[int] = None
    strategy: str = ""
    timer: Optional[int] = None
    no_repeat_days: Optional[int] = None
    intro: Optional[str] = None


@dataclass
class TelegramResult:
    ok: bool
    data: Dict[str, Any]
    status: Optional[int]

    @property
    def description(self) -> str:
        return str(self.data.get("description", ""))


@dataclass
class SentPoll:
    poll_id: Optional[str]
    question: str
    correct_index: int
    correct_text: str
    sent_at: float
    qid: str


@dataclass
class Scorecard:
    user_id: int
    name: str
    correct: int
    wrong: int
    skipped: int
    score: float
    seconds: float


@dataclass
class QuestionResult:
    question: str
    correct: int
    wrong: int
    skipped: int


@dataclass
class QuizOutcome:
    sent: int
    failed: int
    skipped: int
    board: List[Scorecard]
    stats: Dict[str, QuestionResult] = field(default_factory=dict)
    asked: List[Tuple[str, str]] = field(default_factory=list)
    stopped: bool = False        # ended early because an admin asked to stop it
    mistakes: Dict[int, List[str]] = field(default_factory=dict)   # person -> questions answered wrongly
    learned: Dict[int, List[str]] = field(default_factory=dict)    # person -> questions answered correctly

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def validate_chat_id(chat_id: str) -> str:
    chat_id = chat_id.strip()
    if not chat_id:
        raise RuntimeError("CHAT_ID is empty.")
    if chat_id.startswith("@") and len(chat_id) > 1:
        return chat_id
    if re.fullmatch(r"-?\d+", chat_id):
        return chat_id
    if chat_id.startswith("https://") or chat_id.startswith("http://"):
        raise RuntimeError(
            "CHAT_ID looks like a URL, not a Telegram chat ID. "
            "Use a numeric chat ID (for example -1001234567890) or @channelname."
        )
    raise RuntimeError(
        "Invalid CHAT_ID. Use a numeric Telegram chat ID such as -1001234567890 "
        "or a public @channelname. For private channels/groups, use the numeric chat ID "
        "from getUpdates and make sure the bot is a member/admin."
    )


def get_config() -> Tuple[str, str]:
    token = os.environ.get("BOT_TOKEN", "").strip()
    chat_id = os.environ.get("CHAT_ID", "").strip()
    missing = [name for name, value in (("BOT_TOKEN", token), ("CHAT_ID", chat_id)) if not value]
    if missing:
        raise RuntimeError("Missing required environment variable(s): " + ", ".join(missing))
    return token, validate_chat_id(chat_id)


def redact(text: Any, token: str) -> str:
    if not token:
        return str(text)
    return str(text).replace(token, "***")


_JSON_STRING = r'"(?:\\.|[^"\\])*"'
_COMMENT_OR_STRING = re.compile(_JSON_STRING + r"|//[^\n]*|/\*.*?\*/", re.DOTALL)
_TRAILING_COMMA_OR_STRING = re.compile(_JSON_STRING + r"|,(?=\s*[\]}])")


def strip_json_comments(text: str) -> str:
    def drop_comment(match: "re.Match[str]") -> str:
        piece = match.group(0)
        return piece if piece.startswith('"') else "\n" * piece.count("\n")

    def drop_comma(match: "re.Match[str]") -> str:
        piece = match.group(0)
        return "" if piece == "," else piece

    return _TRAILING_COMMA_OR_STRING.sub(drop_comma, _COMMENT_OR_STRING.sub(drop_comment, text))


def read_json(path: Path, allow_comments: bool = False) -> Any:
    text = path.read_text(encoding="utf-8-sig")
    return json.loads(strip_json_comments(text) if allow_comments else text)


def read_json_object(path: Path, label: str) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    try:
        data = read_json(path)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"cannot load {label}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"{label} must contain a JSON object")
    return data


def write_json_atomic(path: Path, data: Any) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_data(path: Path, data: Any, consequence: str, level: int = logging.ERROR) -> bool:
    try:
        write_json_atomic(path, data)
    except OSError as exc:
        logger.log(level, "Could not save %s (%s). %s", path.name, exc, consequence)
        return False
    return True


def count_of(entry: Dict[str, Any], name: str) -> int:
    try:
        return max(0, int(entry.get(name, 0)))
    except (TypeError, ValueError):
        return 0


def number_of(entry: Dict[str, Any], name: str) -> float:
    try:
        return float(entry.get(name, 0))
    except (TypeError, ValueError):
        return 0.0


def stamp(moment: datetime, seconds: bool = False) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ" if seconds
                                                    else "%Y-%m-%dT%H:%MZ")


def format_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def log_outcome(quiz_id: str, outcome: "QuizOutcome") -> None:
    logger.info("%s finished: sent=%d failed=%d skipped=%d",
                quiz_id, outcome.sent, outcome.failed, outcome.skipped)


def normalize_timer(value: Any) -> Optional[int]:
    if value is None or value == 0:
        return None
    if isinstance(value, int) and not isinstance(value, bool) and MIN_TIMER <= value <= MAX_TIMER:
        return value
    logger.warning("Timer %r is not 0 or a whole number from %d to %d; using no timer.",
                   value, MIN_TIMER, MAX_TIMER)
    return None


CHAPTER_ID = re.compile(r"^(?P<subject>.+?)_(?P<number>\d{1,4})_(?P<chapter>.+)$")
_PREFIX_BY_SUBJECT_NAME = {name.casefold(): prefix for prefix, name in _SUBJECT_BY_PREFIX.items()}


def parse_chapter_id(quiz_id: str) -> Optional[Tuple[str, int, str]]:
    """'Biology_3_Cell Structure' -> ('Biology', 3, 'Cell Structure'); None for any other id.

    The structure is  Subject Name_Chapter No_Chapter Name : three parts separated by underscores,
    with a whole number in the middle. Spaces and special characters are fine inside the parts.
    """
    match = CHAPTER_ID.match(quiz_id)
    if match is None:
        return None
    subject, chapter = match.group("subject").strip(), match.group("chapter").strip()
    if not subject or not chapter:
        return None
    return subject, int(match.group("number")), chapter


def natural_key(text: str) -> List[Any]:
    """Sort key that puts 'Chapter 2' before 'Chapter 10' and ignores upper/lower case."""
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", text)]


def split_quiz_id(quiz_id: str) -> Tuple[str, str]:
    """Split a quiz id into (name, prefix).

    A chapter quiz, 'Biology_3_Cell Structure' (Subject_Chapter No_Chapter Name), is shown as
    'Biology \u2013 Chapter 3: Cell Structure'; its prefix (speed and topic) is the subject's.

    The id is 'Quiz Name_ows': the name comes first (spaces and special characters are fine),
    then an underscore and the prefix that decides the speed. The underscore that counts is the
    last one. An id without that pattern, such as the older 'ows000', is returned whole as its
    own name, with its leading letters as the prefix. A plain subject file such as 'Biology' or
    'Static GK' is recognised by name and mapped to its subject prefix.
    """
    subject = subject_for_quiz_id(quiz_id)
    if subject:
        return subject
    folder, slash, stem = quiz_id.rpartition("/")
    in_folder = _CHAPTER_STEM.match(stem) if slash and folder.rpartition("/")[2] else None
    if in_folder:                                              # 'General Studies/Biology/01_Cell'
        subject_name = folder.rpartition("/")[2]
        number, chapter_name = int(in_folder.group(1)), in_folder.group(2).strip()
        known = subject_for_quiz_id(subject_name)
        prefix = known[1] if known else _PREFIX_BY_SUBJECT_NAME.get(subject_name.casefold(), "")
        shown = known[0] if known else subject_name
        if number == COMBINED_NUMBER:
            return f"{shown} \u2013 {COMBINED_NAME}", prefix
        return f"{shown} \u2013 Chapter {number}: {chapter_name}", prefix
    chapter = parse_chapter_id(quiz_id)
    if chapter:
        subject_name, number, chapter_name = chapter
        known = subject_for_quiz_id(subject_name)
        prefix = known[1] if known else _PREFIX_BY_SUBJECT_NAME.get(subject_name.casefold(), "")
        shown = known[0] if known else subject_name
        return f"{shown} \u2013 Chapter {number}: {chapter_name}", prefix
    name, underscore, tail = quiz_id.rpartition("_")
    if underscore and name.strip() and tail.strip():
        return name.strip(), tail.strip().lower()
    match = re.match(r"[A-Za-z]+", quiz_id)
    return quiz_id, (match.group(0).lower() if match else "")


def quiz_prefix(quiz_id: str) -> str:
    return split_quiz_id(quiz_id)[1]


def quiz_title(quiz_id: str) -> str:
    """The name used in the group's messages: the quiz name as written, without the prefix."""
    name = split_quiz_id(quiz_id)[0]
    if subject_for_quiz_id(quiz_id):
        return name
    return quiz_id.upper() if name == quiz_id else name


def quiz_timer(quiz_id: str, override: Optional[int] = None) -> Optional[int]:
    if override is not None:
        return normalize_timer(override)
    prefix = quiz_prefix(quiz_id)
    if prefix in TIMER_BY_PREFIX:
        return normalize_timer(TIMER_BY_PREFIX[prefix])
    return normalize_timer(POLL_TIMER_SECONDS)

# --------------------------------------------------------------------------- #
# Quiz files
# --------------------------------------------------------------------------- #

def validate_question(item: Any) -> str:
    if not isinstance(item, (tuple, list)) or len(item) not in (3, 4):
        return "entry must be [question, [options], correct_index, optional explanation]"

    question, options, correct_index = item[0], item[1], item[2]

    if not isinstance(question, str) or not question.strip():
        return "question must be a non-empty string"
    max_question = MAX_QUESTION_LENGTH - (QUESTION_PREFIX_RESERVE if SHOW_QUESTION_NUMBERS else 0)
    if len(question) > max_question:
        return f"question exceeds {max_question} characters"

    if not isinstance(options, (list, tuple)):
        return "options must be a list"
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        return f"need {MIN_OPTIONS}-{MAX_OPTIONS} options, got {len(options)}"
    for opt in options:
        if not isinstance(opt, str) or not opt.strip():
            return "every option must be a non-empty string"
        if len(opt) > MAX_OPTION_LENGTH:
            return f"an option exceeds {MAX_OPTION_LENGTH} characters"
    if len({opt.strip() for opt in options}) != len(options):
        return "options must all be different (Telegram does not accept identical options)"

    if not isinstance(correct_index, int) or isinstance(correct_index, bool):
        return "correct_index must be an integer"
    if not 0 <= correct_index < len(options):
        return (f"correct_index {correct_index} is out of range "
                f"(0-{len(options) - 1})")

    if len(item) == 4:
        explanation = item[3]
        if not isinstance(explanation, str):
            return "explanation must be text"
        if len(explanation) > MAX_EXPLANATION_LENGTH:
            return f"explanation exceeds {MAX_EXPLANATION_LENGTH} characters"
        if explanation.count("\n") > 2:
            return "explanation can have at most 2 line breaks"

    return ""


def filter_valid(questions: List[Any]) -> Tuple[List[Question], int]:
    valid: List[Question] = []
    first_seen: Dict[str, int] = {}
    skipped = 0
    for number, item in enumerate(questions, start=1):
        problem = validate_question(item)
        if not problem:
            qid = question_id(item[0], item[1][item[2]])
            if qid in first_seen:
                problem = f"same question and answer as #{first_seen[qid]}"
            else:
                first_seen[qid] = number
        if problem:
            skipped += 1
            logger.warning("Skipping question #%d: %s", number, problem)
        else:
            valid.append((item[0], list(item[1]), item[2], item[3] if len(item) == 4 else ""))
    return valid, skipped


def _match_key(name: str) -> str:
    """A name with letter case, look-alike dashes and compatibility characters ignored."""
    text = unicodedata.normalize("NFKC", name).casefold()
    return "".join("-" if unicodedata.category(ch) == "Pd" else ch for ch in text).strip()


def similar_quiz_ids(quiz_id: str) -> List[str]:
    """Quiz files whose name only differs in letter case or look-alike characters."""
    key = _match_key(quiz_id)
    return [name for name in quiz_ids() if name != quiz_id and _match_key(name) == key]


def lookalike_characters(name: str) -> List[str]:
    """Characters that look like a plain hyphen or space but are not (hard to type exactly)."""
    found = {ch for ch in name
             if ord(ch) > 127 and unicodedata.category(ch) in ("Pd", "Zs", "Cf")}
    return [f"U+{ord(ch):04X} {unicodedata.name(ch, 'unknown character')}" for ch in sorted(found)]


def load_quiz(quiz_id: str) -> List[Any]:
    if not valid_quiz_id(quiz_id):
        raise ValueError(
            f"invalid quiz id {quiz_id!r} (use the path of the file inside quizzes/ without .json; no backslash, "
            "no line breaks, no empty part, no space or dot at the start of a part, no space at its end)"
        )
    if is_combined_id(quiz_id):
        folder = quiz_id.rpartition("/")[0]
        chapters = chapter_ids_in(folder)
        if not chapters:
            raise ValueError(f"cannot load {quiz_id}: quizzes/{folder} has no numbered chapter file (01_..., 02_...)")
        combined: List[Any] = []
        for chapter in chapters:
            try:
                combined.extend(load_quiz(chapter))
            except ValueError as exc:                      # one broken chapter must not take the others down
                logger.warning("Skipping %s in the combined quiz: %s", chapter, exc)
        if not combined:
            raise ValueError(f"cannot load {quiz_id}: none of the chapters in quizzes/{folder} could be read")
        return combined
    path = QUIZ_DIR / f"{quiz_id}.json"
    shown = path.relative_to(QUIZ_DIR).as_posix()
    try:
        data = read_json(path)
    except (OSError, ValueError) as exc:
        hint = similar_quiz_ids(quiz_id)
        extra = (f" (a file with a similar name exists: {', '.join(hint)}; names must match "
                 "exactly, including letter case)") if hint else ""
        raise ValueError(f"cannot load quizzes/{shown}: {exc}{extra}") from exc
    if not isinstance(data, list):
        raise ValueError(f"quizzes/{shown} must contain a JSON list of questions")
    return data

# --------------------------------------------------------------------------- #
# Schedule and sent record
# --------------------------------------------------------------------------- #

def parse_time(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("'at' must be text like 2026-10-19T09:00Z")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def whole_number(item: Dict[str, Any], name: str, low: int, high: Optional[int],
                 rule: str) -> Optional[int]:
    value = item.get(name)
    if value is None:
        return None
    if (not isinstance(value, int) or isinstance(value, bool) or value < low
            or (high is not None and value > high)):
        raise ValueError(f"'{name}' must be {rule}")
    return value


def parse_schedule_entry(item: Any) -> ScheduleEntry:
    if not isinstance(item, dict):
        raise ValueError('entry must look like {"quiz": "Idioms_idm", "at": "..."}')
    quiz_id = item.get("quiz")
    if not valid_quiz_id(quiz_id):
        raise ValueError(f"invalid quiz id {quiz_id!r}")
    when = parse_time(item.get("at"))

    timer = whole_number(item, "timer", MIN_TIMER, MAX_TIMER,
                         f"a whole number of seconds from {MIN_TIMER} to {MAX_TIMER}")
    pick = whole_number(item, "pick", 0, None,
                        "a whole number: 0 for all questions, or how many to choose")
    pick = pick or None
    no_repeat = whole_number(item, "no_repeat_days", 0, 3650,
                              "a whole number of days, 0 to 3650")
    strategy = item.get("strategy")
    if strategy is not None and strategy not in STRATEGIES:
        raise ValueError("'strategy' must be one of: " + ", ".join(STRATEGIES))
    if pick is None and (strategy is not None or no_repeat is not None):
        raise ValueError("'strategy' and 'no_repeat_days' only work together with "
                         "'pick' (1 or more)")

    # Optional intro
    intro = item.get("intro")
    if intro is not None and not isinstance(intro, str):
        raise ValueError("'intro' must be text")
    if isinstance(intro, str) and len(intro) > MAX_MESSAGE_LENGTH:
        raise ValueError(f"'intro' exceeds max message length ({MAX_MESSAGE_LENGTH} chars)")

    return ScheduleEntry(when=when, quiz_id=quiz_id, key=f"{quiz_id}@{stamp(when)}",
                         pick=pick, strategy=strategy or ("random" if pick else ""),
                         timer=timer, no_repeat_days=no_repeat, intro=intro)


def load_schedule() -> List[ScheduleEntry]:
    try:
        data = read_json(SCHEDULE_FILE, allow_comments=False)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"cannot load schedule.json: {exc}") from exc
    if not isinstance(data, list):
        raise RuntimeError("schedule.json must contain a JSON list")

    entries: List[ScheduleEntry] = []
    seen = set()
    for number, item in enumerate(data, start=1):
        try:
            entry = parse_schedule_entry(item)
        except ValueError as exc:
            logger.warning("Skipping schedule entry #%d: %s", number, exc)
            continue
        if entry.key in seen:
            logger.warning("Skipping schedule entry #%d: duplicate of %s", number, entry.key)
            continue
        seen.add(entry.key)
        entries.append(entry)

    entries.sort(key=lambda entry: entry.when)
    return entries


def trim_sent_questions(sent_record: Dict[str, Any],
                        keep: int = SENT_QUESTION_LISTS_TO_KEEP) -> int:
    """Drop the question list from all but the `keep` newest records that have one.

    The record itself (and so the "already posted" check) is never removed. Returns how many
    lists were dropped.
    """
    with_lists = [(str(value.get("posted_at", "")), key) for key, value in sent_record.items()
                  if isinstance(value, dict) and value.get("questions")]
    with_lists.sort()
    dropped = 0
    for _posted_at, key in with_lists[:max(0, len(with_lists) - keep)]:
        del sent_record[key]["questions"]
        dropped += 1
    return dropped


def load_sent() -> Dict[str, Any]:
    return read_json_object(SENT_FILE, "sent.json") or {}

# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #

def call_telegram(
    session: requests.Session,
    token: str,
    method: str,
    payload: Dict[str, Any],
) -> TelegramResult:
    url = f"{TELEGRAM_API_BASE}/bot{token}/{method}"
    last = TelegramResult(ok=False, data={}, status=None)

    for attempt in range(1, MAX_ATTEMPTS + 1):
        delay = BACKOFF_BASE ** attempt

        try:
            response = session.post(url, json=payload, timeout=REQUEST_TIMEOUT)
        except requests.exceptions.RequestException as exc:
            last = TelegramResult(ok=False, data={}, status=None)
            logger.warning("Attempt %d/%d: network error: %s",
                           attempt, MAX_ATTEMPTS, redact(exc, token))
        else:
            try:
                data = response.json()
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}

            if response.status_code == 200 and data.get("ok") is True:
                return TelegramResult(ok=True, data=data, status=200)

            last = TelegramResult(ok=False, data=data, status=response.status_code)
            description = data.get("description") or response.text[:200]
            logger.warning("Attempt %d/%d: HTTP %d: %s", attempt, MAX_ATTEMPTS,
                           response.status_code, redact(description, token))

            if response.status_code == 429:
                retry_after = (data.get("parameters") or {}).get("retry_after")
                if isinstance(retry_after, int) and retry_after > 0:
                    delay = min(retry_after + 1, MAX_RETRY_AFTER)
            elif response.status_code < 500:
                logger.error("Not retrying: this error will not fix itself.")
                if "chat not found" in str(description).lower():
                    logger.error(
                        "Telegram says the chat was not found. Check CHAT_ID, make sure "
                        "the bot is a member/admin of the target chat, and use the numeric "
                        "ID for private channels/groups."
                    )
                return last

        if attempt < MAX_ATTEMPTS:
            logger.info("Retrying in %d seconds...", delay)
            time.sleep(delay)

    return last


def send_message(token: str, chat_id: str, text: str,
                 session: Optional[requests.Session] = None,
                 html: bool = False) -> TelegramResult:
    payload: Dict[str, Any] = {"chat_id": chat_id, "text": text}
    if html:
        payload["parse_mode"] = "HTML"
        payload["disable_web_page_preview"] = True
    if session is not None:
        return call_telegram(session, token, "sendMessage", payload)
    with requests.Session() as own_session:
        return call_telegram(own_session, token, "sendMessage", payload)


def send_text(token: str, chat_id: str, text: str,
              session: Optional[requests.Session] = None, html: bool = False) -> bool:
    if html:
        return send_message(token, chat_id, text, session, html=True).ok
    return send_message(token, chat_id, text, session).ok


def pin_message(token: str, chat_id: str, result: TelegramResult) -> bool:
    """Pin a message that was just sent (quietly). A missing right is logged, not fatal."""
    info = result.data.get("result") if isinstance(result.data, dict) else None
    message_id = info.get("message_id") if isinstance(info, dict) else None
    if not isinstance(message_id, int):
        return False
    with requests.Session() as session:
        pinned = call_telegram(session, token, "pinChatMessage",
                               {"chat_id": chat_id, "message_id": message_id,
                                "disable_notification": True})
    if not pinned.ok:
        logger.warning("Could not pin the message (the bot needs the right to pin messages): %s",
                       redact(pinned.description, token))
    return pinned.ok


def send_quiz_poll(
    session: requests.Session,
    token: str,
    chat_id: str,
    question: str,
    options: List[str],
    correct_index: int,
    anonymous: bool,
    explanation: str = "",
    timer: Optional[int] = None,
) -> TelegramResult:
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "question": question,
        "options": list(options),
        "type": "quiz",
        "is_anonymous": anonymous,
        "correct_option_id": correct_index,
    }
    if explanation:
        payload["explanation"] = explanation
    if timer:
        payload["open_period"] = timer
    return call_telegram(session, token, "sendPoll", payload)


def extract_poll_id(data: Dict[str, Any]) -> Optional[str]:
    result = data.get("result")
    poll = result.get("poll") if isinstance(result, dict) else None
    poll_id = poll.get("id") if isinstance(poll, dict) else None
    return poll_id if isinstance(poll_id, str) else None


def display_name(user: Dict[str, Any]) -> str:
    full = " ".join(part for part in (user.get("first_name"), user.get("last_name"))
                    if isinstance(part, str) and part.strip()).strip()
    if full:
        return full
    username = user.get("username")
    if isinstance(username, str) and username:
        return "@" + username
    return f"User {user.get('id')}"


class AnswerCollector:
    """Collects who answered which poll while the script waits.

    Supports getUpdates polling and an external caller pushing poll_answer updates
    via `record_update` (used by the optional webhook server).
    """

    def __init__(self, session: requests.Session, token: str, enabled: bool, offset_file: Path):
        self.session = session
        self.token = token
        self.enabled = enabled
        self.offset: Optional[int] = None
        self.answers: Dict[str, Dict[int, Tuple[str, List[int], float]]] = {}
        self.offset_file = offset_file
        self.use_webhook = WEBHOOK_ENABLED
        # Load persisted offset if available
        self._load_offset()

    def _load_offset(self) -> None:
        try:
            if self.offset_file.exists():
                text = self.offset_file.read_text().strip()
                if text:
                    self.offset = int(text)
        except Exception:
            logger.warning("Could not load updates offset; "
                           "starting from current getUpdates position.")

    def _save_offset(self) -> None:
        try:
            if self.offset is not None:
                self.offset_file.write_text(str(self.offset))
        except Exception:
            logger.warning("Could not persist updates offset.")

    def disable(self, reason: str) -> None:
        if self.enabled and reason:
            logger.warning("%s", reason)
        self.enabled = False

    def wait(self, seconds: float) -> None:
        if WAIT_HOOK is not None:
            WAIT_HOOK(self, seconds)
            return
        deadline = time.monotonic() + seconds
        while True:
            if TICK_HOOK is not None:
                try:
                    TICK_HOOK()
                except Exception:
                    logger.exception("The tick hook failed (quiz posting is not affected).")
            if stop_requested():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if not self.enabled:
                wait_or_stop(remaining)
                return
            self._read_once(remaining)

    def _read_once(self, remaining: float) -> None:
        if self.use_webhook:
            # Answers arrive through the webhook server; getUpdates would conflict.
            try:
                update = WEBHOOK_UPDATES.get(timeout=max(0.0, min(1.0, remaining)))
            except queue.Empty:
                return
            self.record_update(update)
            return

        long_poll = max(1, min(int(remaining), MAX_LONG_POLL))
        payload: Dict[str, Any] = {"timeout": long_poll, "allowed_updates": ALLOWED_UPDATES}
        if self.offset is not None:
            payload["offset"] = self.offset
        url = f"{TELEGRAM_API_BASE}/bot{self.token}/getUpdates"

        try:
            response = self.session.post(url, json=payload, timeout=(10, long_poll + 10))
        except requests.exceptions.RequestException as exc:
            logger.warning("Could not read answers: %s", redact(exc, self.token))
            time.sleep(min(2, remaining))
            return

        try:
            data = response.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}

        if response.status_code == 409:
            self.disable("Cannot read answers (a webhook is set, or something else is "
                         "reading this bot's updates). Scores will not be shown.")
            return
        if response.status_code != 200 or data.get("ok") is not True:
            logger.warning("Could not read answers: HTTP %d: %s", response.status_code,
                           redact(data.get("description", ""), self.token))
            time.sleep(min(2, remaining))
            return

        others: List[Dict[str, Any]] = []
        for update in data.get("result") or []:
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                self.offset = update_id + 1
                self._save_offset()
            self._record(update.get("poll_answer"))
            others.append(update)
        # Everything else is handled after all answers of this batch were recorded, so a slow reply
        # to a command can never delay the time stamp of somebody's answer.
        for update in others:
            if UPDATE_HOOK is not None and update.get("poll_answer") is None:
                try:
                    if UPDATE_HOOK(update):
                        continue
                except Exception:
                    logger.exception("The update hook failed (quiz posting is not affected).")
            if responder.wanted(update) and len(COMMAND_INBOX) < MAX_COMMAND_INBOX:
                COMMAND_INBOX.append(update)

    def _record(self, poll_answer: Any) -> None:
        if not isinstance(poll_answer, dict):
            return
        poll_id = poll_answer.get("poll_id")
        user = poll_answer.get("user")
        if not isinstance(poll_id, str) or not isinstance(user, dict):
            return
        user_id = user.get("id")
        if not isinstance(user_id, int):
            return
        option_ids = poll_answer.get("option_ids")
        chosen = ([o for o in option_ids if isinstance(o, int)]
                  if isinstance(option_ids, list) else [])
        self.answers.setdefault(poll_id, {})[user_id] = (
            display_name(user), chosen, time.monotonic())

    # Allow external delivery of poll_answer updates (webhook mode)
    def record_update(self, poll_answer: Dict[str, Any]) -> None:
        self._record(poll_answer)

# --------------------------------------------------------------------------- #
# Results
# --------------------------------------------------------------------------- #

def format_marks(value: float) -> str:
    return f"{value:g}"


def format_duration(seconds: float) -> str:
    total = round(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} hr {minutes} min"
    if minutes:
        return f"{minutes} min {secs} sec"
    return f"{secs} sec"


def ranked(rows: List[Any], key: Callable[[Any], Any]) -> Iterator[Tuple[int, Any]]:
    rank, previous = 0, None
    for index, row in enumerate(rows, start=1):
        row_key = key(row)
        if row_key != previous:
            rank, previous = index, row_key
        yield rank, row


def rank_marker(rank: int) -> str:
    return MEDALS.get(rank, f"{rank}.")


def stat_line(correct: int, wrong: int, skipped: int, seconds: float,
               quizzes: Optional[int] = None) -> str:
    played = ""
    if quizzes is not None:
        played = f"  \U0001F4DD {quizzes} {'quiz' if quizzes == 1 else 'quizzes'}"
    return (f"   \u2705 {correct}  \u274C {wrong}  \u23ED {skipped}{played}"
            f"  \u23F1 {format_duration(seconds)}")


def join_message(lines: List[str]) -> str:
    text = "\n".join(lines)
    if len(text) > MAX_MESSAGE_LENGTH:
        text = text[:MAX_MESSAGE_LENGTH - 10].rstrip() + "\n..."
    return text


def build_scoreboard(polls: List[SentPoll],
                     answers: Dict[str, Dict[int, Tuple[str, List[int], float]]],
                     timer: Optional[int] = None) -> List[Scorecard]:
    limit = float(timer or 0)
    total_polls = len(polls)

    names: Dict[int, str] = {}
    answered_counts: Dict[int, int] = {}
    correct_counts: Dict[int, int] = {}
    wrong_counts: Dict[int, int] = {}
    elapsed_totals: Dict[int, float] = {}

    for poll in polls:
        if poll.poll_id is None:
            continue
        poll_answers = answers.get(poll.poll_id, {})
        for user_id, (name, chosen, received) in poll_answers.items():
            if not chosen:
                continue
            names[user_id] = name
            answered_counts[user_id] = answered_counts.get(user_id, 0) + 1
            if chosen == [poll.correct_index]:
                correct_counts[user_id] = correct_counts.get(user_id, 0) + 1
            else:
                wrong_counts[user_id] = wrong_counts.get(user_id, 0) + 1
            elapsed = max(0.0, received - poll.sent_at)
            elapsed_totals[user_id] = elapsed_totals.get(user_id, 0.0) + (
                min(elapsed, limit) if limit else elapsed
            )

    cards: List[Scorecard] = []
    for user_id, name in names.items():
        correct = correct_counts.get(user_id, 0)
        wrong = wrong_counts.get(user_id, 0)
        skipped = total_polls - answered_counts.get(user_id, 0)
        seconds = elapsed_totals.get(user_id, 0.0) + skipped * (limit if limit else 0.0)
        score = correct * MARKS_CORRECT - wrong * MARKS_WRONG
        cards.append(Scorecard(user_id, name, correct, wrong, skipped, score, seconds))

    cards.sort(key=lambda card: (-card.score, round(card.seconds), card.name.lower()))
    return cards


def build_results_message(title: str, polls: List[SentPoll], board: List[Scorecard],
                          scores_available: bool, reason: str,
                          counts_toward_leaderboards: bool = False,
                          streak_of: Optional[Callable[[Scorecard], int]] = None,
                          new_player_of: Optional[Callable[[Scorecard], bool]] = None) -> str:
    total = len(polls)
    if scores_available:
        lines = [f"\U0001F3C6 {title} - Final Result", ""]
        if board:
            max_score = format_marks(total * MARKS_CORRECT)
            for rank, card in ranked(board[:RESULTS_MAX_ROWS],
                                     lambda c: (c.score, round(c.seconds))):
                marker = rank_marker(rank)
                streak = streak_text(streak_of(card)) if streak_of else ""
                lines.append(
                    f"{marker} {card.name}{streak} : {format_marks(card.score)}/{max_score}, "
                    f"\u2705 {card.correct}, \u274C {card.wrong}, "
                    f"\u23ED {card.skipped}, \u23F1 {format_duration(card.seconds)}"
                )
            if len(board) > RESULTS_MAX_ROWS:
                lines += ["", f"...and {len(board) - RESULTS_MAX_ROWS} more"]
            newcomers = [card.name for card in board if new_player_of and new_player_of(card)]
            if newcomers:
                lines += ["", welcome_line(newcomers)]
            if counts_toward_leaderboards:
                lines += ["", LEADERBOARD_NOTE]
            invite = invite_line()
            if invite:
                lines += ["", invite]
        else:
            lines += ["Nobody answered this time."]
    else:
        lines = [f"\U0001F3C6 {title} - Quiz complete", "", reason]
    if SHOW_ANSWER_KEY or not scores_available:
        lines += ["", "Answer key"]
        lines += [f"Q{number}: {poll.correct_text}" for number, poll in enumerate(polls, start=1)]
    return join_message(lines)


def post_results(session: requests.Session, token: str, chat_id: str, title: str,
                 polls: List[SentPoll], collector: AnswerCollector,
                 anonymous: bool, timer: Optional[int] = None,
                 counts_toward_leaderboards: bool = False,
                 streak_of: Optional[Callable[[Scorecard], int]] = None,
                 new_player_of: Optional[Callable[[Scorecard], bool]] = None
                 ) -> Tuple[bool, List[Scorecard]]:
    if anonymous:
        scores_available = False
        reason = "Scores are not shown because these polls are anonymous."
    elif not collector.enabled:
        scores_available = False
        reason = "Scores could not be collected this time."
    else:
        scores_available = True
        reason = ""

    board = build_scoreboard(polls, collector.answers, timer) if scores_available else []
    if scores_available:
        logger.info("Collected answers from %d participant(s).", len(board))

    text = build_results_message(title, polls, board, scores_available, reason,
                                 counts_toward_leaderboards, streak_of, new_player_of)
    posted = send_text(token, chat_id, text, session)
    if posted:
        logger.info("SUCCESS: result message posted.")
    else:
        logger.warning("The result message could not be posted.")
    return posted, board


def run_quiz(questions: List[Any], token: str, chat_id: str, quiz_id: str = "quiz",
             entry: Optional[ScheduleEntry] = None,
             stats: Optional[Dict[str, Any]] = None,
             now: Optional[datetime] = None,
             manual_intro: Optional[str] = None,
             scores: Optional[Dict[str, Any]] = None,
             progress: Optional[Callable[[List[SentPoll], "AnswerCollector"], None]] = None) -> QuizOutcome:
    """Post one quiz and its results.

    `progress(sent_polls, collector)`, if given, is called after every poll and every wait, so a caller can
    save what happened so far (admin_quiz.py does, to recover from a crash).
    """
    QUIZ_ABORT.clear()                      # a stop asked for before this quiz began does not count
    title = quiz_title(quiz_id)
    timer = quiz_timer(quiz_id, entry.timer if entry else None)
    valid, skipped = filter_valid(questions)

    if entry is not None and entry.pick is not None:
        before = len(valid)
        if entry.strategy == "hardest" and stats is None:
            logger.warning("Question statistics are not available; picking randomly instead.")
        cooldown = (entry.no_repeat_days if entry.no_repeat_days is not None
                    else REPEAT_COOLDOWN_DAYS)
        valid = select_questions(valid, entry.pick, entry.strategy, stats,
                                 now or datetime.now(timezone.utc), cooldown)
        if entry.pick > before:
            logger.info("'pick' is %d but the quiz has only %d questions, so all are used.",
                        entry.pick, before)
        else:
            logger.info("Selected %d of %d questions (%s, no repeats within %d days).",
                        len(valid), before, entry.strategy, cooldown)

    if SHUFFLE_QUESTIONS and len(valid) > 1:
        random.shuffle(valid)
        logger.info("Question order shuffled.")
    total = len(valid)
    gap = (timer or DELAY_BETWEEN_POLLS) + POLL_GAP_SECONDS
    logger.info("Countdown: %s per poll.", f"{timer} seconds" if timer else "none")

    sent = failed = 0
    sent_polls: List[SentPoll] = []
    board: List[Scorecard] = []
    question_stats: Dict[str, QuestionResult] = {}
    anonymous = ANONYMOUS_POLLS
    # Scheduled quizzes are added to the weekly and monthly totals; manual runs are not.
    counts_toward_leaderboards = entry is not None and not entry.key.endswith("@manual")
    streak_of: Optional[Callable[[Scorecard], int]] = None
    new_player_of: Optional[Callable[[Scorecard], bool]] = None
    if counts_toward_leaderboards and scores is not None and entry is not None:
        quiz_day = _day(entry.when)
        streak_of = lambda card: projected_streak(                       # noqa: E731
            _streak_record(scores.get("streaks"), user_key(card.user_id)), quiz_day)
        new_player_of = lambda card: is_new_player(scores, card.user_id)  # noqa: E731

    with requests.Session() as session:
        collector = AnswerCollector(session, token, enabled=POST_RESULTS and not anonymous,
                                    offset_file=UPDATES_OFFSET_FILE)

        # Send intro (schedule entry override first, then manual intro)
        intro_text = None
        if entry is not None and entry.intro:
            intro_text = entry.intro
        elif manual_intro:
            intro_text = manual_intro
        if intro_text and valid and not shutdown_event.is_set():
            text = f"\U0001F4DD {title} - Starting now\n\n{intro_text}"
            if not send_text(token, chat_id, text, session):
                logger.warning("Could not post the intro message for %s.", quiz_id)

        def report_progress() -> None:
            if progress is not None:
                try:
                    progress(sent_polls, collector)
                except Exception:
                    logger.exception("Could not save the quiz progress (the quiz goes on).")

        results_posted = False
        stopped = False
        try:
            for position, (question, options, correct_index, explanation) in enumerate(
                    valid, start=1):
                if stop_requested():
                    stopped = QUIZ_ABORT.is_set() and not shutdown_event.is_set()
                    logger.warning("%s — stopping quiz early.",
                                   "Stopped by an admin" if stopped else "Shutdown requested")
                    break

                shown = f"Q{position}/{total}: {question}" if SHOW_QUESTION_NUMBERS else question
                logger.info("Posting poll %d/%d: %s", position, total, question)
                try:
                    result = send_quiz_poll(session, token, chat_id, shown, options,
                                            correct_index, anonymous, explanation, timer)

                    if (not result.ok and not anonymous and result.status == 400
                            and "chat not found" not in result.description.lower()):
                        retry = send_quiz_poll(session, token, chat_id, shown, options,
                                               correct_index, True, explanation, timer)
                        if retry.ok:
                            logger.warning(
                                "Telegram refused a non-anonymous poll (normal for channels). "
                                "Switching to anonymous polls; names and scores will not be shown.")
                            anonymous = True
                            collector.disable("")
                            result = retry
                except Exception as exc:
                    result = TelegramResult(ok=False, data={}, status=None)
                    logger.error("Unexpected error while sending poll: %s", redact(exc, token))

                if result.ok:
                    sent += 1
                    sent_polls.append(SentPoll(
                        poll_id=extract_poll_id(result.data),
                        question=question,
                        correct_index=correct_index,
                        correct_text=options[correct_index],
                        sent_at=time.monotonic(),
                        qid=question_id(question, options[correct_index]),
                    ))
                    logger.info("SUCCESS: poll %d/%d posted.", position, total)
                else:
                    failed += 1
                    logger.error("FAILED: poll %d/%d could not be posted.", position, total)
                report_progress()

                if position < total and not stop_requested():
                    logger.info("Waiting %d seconds before the next poll...", gap)
                    collector.wait(gap)
                    report_progress()

            if QUIZ_ABORT.is_set() and not shutdown_event.is_set():
                # Stopped during the last wait or between polls: the polls already posted still get their results.
                QUIZ_ABORT.clear()
                stopped = stopped or sent + failed < total
            if stopped:
                QUIZ_ABORT.clear()
                send_text(token, chat_id, f"\u23F9 The quiz was stopped by an admin after {sent} of {total} "
                                          "questions. The last question is still open; results follow.", session)

            if POST_RESULTS and sent_polls and not shutdown_event.is_set():
                wait_seconds = (timer or DELAY_BETWEEN_POLLS) + RESULT_GRACE_SECONDS
                logger.info("Waiting %d seconds for the last poll to close...", wait_seconds)
                collector.wait(wait_seconds)
                try:
                    _posted, board = post_results(session, token, chat_id, title,
                                                  sent_polls, collector, anonymous, timer,
                                                  counts_toward_leaderboards, streak_of, new_player_of)
                    results_posted = True
                except Exception as exc:
                    logger.error("Could not post the result: %s", redact(exc, token))

        except (KeyboardInterrupt, SystemExit) as exc:
            logger.warning("Quiz run interrupted (%s). Attempting to post partial results.", exc)
        except Exception as exc:
            logger.error("Fatal error during quiz run: %s", redact(exc, token))
        finally:
            if POST_RESULTS and sent_polls and not results_posted:
                try:
                    logger.info("Posting partial results for %d sent poll(s)...", len(sent_polls))
                    short_wait = min((timer or DELAY_BETWEEN_POLLS) + RESULT_GRACE_SECONDS, 10)
                    collector.wait(short_wait)
                    try:
                        _posted, board = post_results(session, token, chat_id, title,
                                                      sent_polls, collector, anonymous, timer,
                                                      counts_toward_leaderboards, streak_of, new_player_of)
                    except Exception as exc:
                        logger.error("Could not post partial results: %s", redact(exc, token))
                except Exception:
                    logger.exception("Unexpected failure while attempting to post partial results.")

        question_stats = build_question_stats(sent_polls, collector)
        mistakes, learned = build_mistakes(sent_polls, collector)

    return QuizOutcome(sent=sent, failed=failed, skipped=skipped, board=board,
                       stats=question_stats,
                       asked=[(poll.qid, poll.question) for poll in sent_polls], stopped=stopped,
                       mistakes=mistakes, learned=learned)

# --------------------------------------------------------------------------- #
# Messages posted after the quizzes: tomorrow's schedule and the list of all quizzes
# --------------------------------------------------------------------------- #

def owner_contact_text() -> str:
    """'the owner' as a link to the owner's Telegram chat (HTML), from OWNER_USERNAME.

    Without a valid username it is plain text; the owner's numeric ID is never put in a message.
    """
    username = owner_username()
    return f'<a href="https://t.me/{username}">the owner</a>' if username else "the owner"


def format_clock(moment: datetime) -> str:
    local = moment.astimezone(LOCAL_TZ)
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def build_next_day_message(schedule: List[ScheduleEntry], now: datetime) -> str:
    """Tomorrow's quizzes (the next calendar day in local time), as HTML for Telegram."""
    tomorrow = now.astimezone(LOCAL_TZ).date() + timedelta(days=1)
    rows = sorted((e for e in schedule if e.when.astimezone(LOCAL_TZ).date() == tomorrow),
                  key=lambda e: e.when)
    lines = ["\U0001F4C5 Tomorrow's Quiz Schedule", f"{tomorrow:%a %d %b}", ""]
    if rows:
        for entry in rows:
            count = ""
            if entry.pick:
                count = f" \u2013 {entry.pick} question{'' if entry.pick == 1 else 's'}"
            lines.append(f"\u23F0 {format_clock(entry.when)} {LOCAL_TZ_NAME} \u2013 "
                         f"{htmllib.escape(quiz_display_name(entry.quiz_id), quote=False)}{count}")
    else:
        lines.append("No quiz is scheduled for tomorrow.")
    lines += ["", f"\U0001F4E9 To change this schedule, contact {owner_contact_text()}."]
    return join_message(lines)


def build_quiz_list_message() -> str:
    """Every stored quiz with its question count, as HTML for Telegram."""
    return "\n".join([
        "\U0001F4DA All Quizzes",
        "",
        htmllib.escape(quiz_list_text(), quote=False),
        "",
        f"\U0001F4E9 Want more quizzes? Contact {owner_contact_text()}.",
    ])


def build_reminder_message(entries: List[ScheduleEntry]) -> str:
    """'Quiz starts soon' post for the entries about to start."""
    lines = ["\U0001F514 Quiz Reminder", "", "Get ready, starting soon:"]
    for entry in sorted(entries, key=lambda e: e.when):
        count = f" \u2013 {entry.pick} questions" if entry.pick and entry.pick != 1 else ""
        lines.append(f"\u23F0 {format_clock(entry.when)} {LOCAL_TZ_NAME} \u2013 "
                     f"{quiz_display_name(entry.quiz_id)}{count}")
    invite = invite_line()
    if invite:
        lines += ["", invite]
    return join_message(lines)


def post_reminders(token: str, chat_id: str, schedule: List[ScheduleEntry],
                   sent_record: Dict[str, Any], scores: Optional[Dict[str, Any]],
                   now: datetime) -> bool:
    """Post one reminder for the quizzes starting within REMINDER_MINUTES_BEFORE.

    Each quiz is reminded once; that is remembered in scores.json ("reminded"). A failure is only
    logged and never stops the quiz run. Returns False only if posting was tried and failed.
    """
    if REMINDER_MINUTES_BEFORE <= 0 or scores is None:
        return True
    try:
        reminded = scores.setdefault("reminded", {})
        window = timedelta(minutes=REMINDER_MINUTES_BEFORE)
        soon = [e for e in schedule if now < e.when <= now + window
                and e.key not in sent_record and e.key not in reminded]
        if not soon:
            return True
        if not send_text(token, chat_id, build_reminder_message(soon)):
            logger.warning("The quiz reminder could not be posted.")
            return False
        logger.info("SUCCESS: quiz reminder posted for %s.", ", ".join(e.quiz_id for e in soon))
        for entry in soon:
            reminded[entry.key] = stamp(now, seconds=True)
        cutoff = now - timedelta(days=3)
        for key in [k for k, v in reminded.items() if (parse_stamp(v) or now) < cutoff]:
            del reminded[key]
        save_data(SCORES_FILE, scores, "The reminder may be posted again.")
        return True
    except Exception as exc:  # noqa: BLE001 - a reminder must never stop the quiz run
        logger.warning("The quiz reminder could not be posted: %s", exc)
        return False


def quizzes_left_today(schedule: List[ScheduleEntry], sent_record: Dict[str, Any],
                       now: datetime) -> bool:
    return any(_day(e.when) == _day(now) and e.key not in sent_record for e in schedule)


def post_after_quiz_messages(token: str, chat_id: str, schedule: List[ScheduleEntry],
                             now: datetime) -> bool:
    """Post tomorrow's schedule and the quiz list. A failure is only logged; never raises.

    Returns True when every enabled message was posted.
    """
    all_posted = True
    posts = []
    if POST_NEXT_DAY_SCHEDULE:
        posts.append(("tomorrow's schedule", lambda: build_next_day_message(schedule, now)))
    if POST_QUIZ_LIST:
        posts.append(("quiz list", build_quiz_list_message))
    for label, build in posts:
        try:
            if send_text(token, chat_id, build(), html=True):
                logger.info("SUCCESS: %s posted.", label)
            else:
                logger.warning("The %s could not be posted.", label)
                all_posted = False
        except Exception as exc:  # noqa: BLE001 - this extra must never stop the quiz run
            logger.warning("The %s could not be posted: %s", label, exc)
            all_posted = False
    return all_posted


# --------------------------------------------------------------------------- #
# Weekly and monthly leaderboards
# --------------------------------------------------------------------------- #

def format_local(moment: datetime) -> str:
    local = moment.astimezone(LOCAL_TZ)
    hour12 = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{local:%a %d %b}, {hour12}:{local.minute:02d} {suffix}"


def week_start_for(moment: datetime) -> datetime:
    local = moment.astimezone(LOCAL_TZ)
    days_back = (local.weekday() - WEEK_RESET_DAY) % 7
    start = (local - timedelta(days=days_back)).replace(
        hour=WEEK_RESET_HOUR, minute=WEEK_RESET_MINUTE, second=0, microsecond=0)
    if start > local:
        start -= timedelta(days=7)
    return start.astimezone(timezone.utc)


def week_key(start: datetime) -> str:
    return stamp(start)


def _last_day_reset(year: int, month: int) -> datetime:
    """The reset moment of a month: the month's last day at MONTH_RESET_HOUR:MINUTE local time."""
    first_of_next = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=LOCAL_TZ)
    last_day = first_of_next - timedelta(days=1)
    return last_day.replace(hour=MONTH_RESET_HOUR, minute=MONTH_RESET_MINUTE,
                            second=0, microsecond=0)


def month_period_for(moment: datetime) -> Tuple[datetime, datetime]:
    """(start, end) in UTC of the monthly period that contains `moment`.

    A month runs from the last day of the previous month at 8:00 PM local time to the last day
    of this month at 8:00 PM local time. After that moment the next month has begun.
    """
    local = moment.astimezone(LOCAL_TZ)
    end = _last_day_reset(local.year, local.month)
    if local >= end:
        start = end
        end = _last_day_reset(local.year + (local.month == 12), local.month % 12 + 1)
    else:
        start = _last_day_reset(local.year - (local.month == 1), (local.month - 2) % 12 + 1)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def month_start_for(moment: datetime) -> datetime:
    return month_period_for(moment)[0]


def month_key(start: datetime) -> str:
    return stamp(start)


def load_scores() -> Dict[str, Any]:
    data = read_json_object(SCORES_FILE, "scores.json") or {}
    weeks, posted = data.get("weeks"), data.get("weekly_posted")
    months, month_posted = data.get("months"), data.get("monthly_posted")
    streaks, reminded = data.get("streaks"), data.get("reminded")
    loaded = dict(data)                          # keep every other section too (players, days, members, daily_done ...)
    loaded.update({"weeks": weeks if isinstance(weeks, dict) else {},
                   "weekly_posted": posted if isinstance(posted, list) else [],
                   "months": months if isinstance(months, dict) else {},
                   "monthly_posted": month_posted if isinstance(month_posted, list) else [],
                   "streaks": streaks if isinstance(streaks, dict) else {},
                   "reminded": reminded if isinstance(reminded, dict) else {}})
    return loaded


def user_key(user_id: int) -> str:
    """How a person is stored in scores.json: a keyed hash, never their Telegram ID.

    The secret is SCORES_SALT if set, otherwise the bot token. Keep it unchanged, or the same
    person would start a new row.
    """
    secret = os.environ.get("SCORES_SALT") or os.environ.get("BOT_TOKEN") or "pyqxbot"
    digest = hmac.new(secret.encode("utf-8"), str(user_id).encode("utf-8"),
                      hashlib.sha256).hexdigest()
    return f"u{digest[:16]}"


def _merge_user(target: Dict[str, Any], entry: Dict[str, Any]) -> None:
    if not target.get("name") and entry.get("name"):
        target["name"] = entry["name"]
    target["points"] = round(number_of(target, "points") + number_of(entry, "points"), 2)
    target["seconds"] = round(number_of(target, "seconds") + number_of(entry, "seconds"), 1)
    for field_name in ("correct", "wrong", "skipped", "quizzes"):
        target[field_name] = count_of(target, field_name) + count_of(entry, field_name)


def anonymise_scores(scores: Dict[str, Any]) -> bool:
    """Replace Telegram IDs used as keys by hashed keys. Returns True if anything changed."""
    changed = False
    for week in scores["weeks"].values():
        users = week.get("users") if isinstance(week, dict) else None
        if not isinstance(users, dict):
            continue
        for key in [k for k in users if isinstance(k, str) and k.isdigit()]:
            entry = users.pop(key)
            target = users.setdefault(user_key(int(key)), {})
            if isinstance(entry, dict):
                _merge_user(target, entry)
            changed = True
    return changed


def _add_board(users: Dict[str, Any], board: List[Scorecard]) -> None:
    for card in board:
        entry = users.setdefault(user_key(card.user_id), {})
        entry["name"] = card.name
        entry["points"] = round(number_of(entry, "points") + card.score, 2)
        entry["correct"] = count_of(entry, "correct") + card.correct
        entry["wrong"] = count_of(entry, "wrong") + card.wrong
        entry["skipped"] = count_of(entry, "skipped") + card.skipped
        entry["seconds"] = round(number_of(entry, "seconds") + card.seconds, 1)
        entry["quizzes"] = count_of(entry, "quizzes") + 1


def add_to_scores(scores: Dict[str, Any], board: List[Scorecard], when: datetime) -> None:
    """Add one quiz's results to both the weekly and the monthly totals."""
    scores.setdefault("months", {})
    scores.setdefault("monthly_posted", [])
    register_players(scores, board, when)
    _add_board(scores.setdefault("days", {}).setdefault(day_key(when), {})
               .setdefault("users", {}), board)
    for old_day in sorted(scores["days"])[:-DAYS_TO_KEEP]:
        del scores["days"][old_day]
    _add_board(scores["weeks"].setdefault(week_key(week_start_for(when)), {})
               .setdefault("users", {}), board)
    _add_board(scores["months"].setdefault(month_key(month_start_for(when)), {})
               .setdefault("users", {}), board)
    for old_key in sorted(scores["weeks"])[:-WEEKS_TO_KEEP]:
        del scores["weeks"][old_key]
    for old_key in sorted(scores["months"])[:-MONTHS_TO_KEEP]:
        del scores["months"][old_key]


def add_week_activity(scores: Dict[str, Any], quiz_id: str, questions_posted: int,
                      when: datetime,
                      results: Optional[Dict[str, "QuestionResult"]] = None) -> None:
    """Count one posted quiz, its questions and (if given) its right/wrong answers in the week."""
    week = scores["weeks"].setdefault(week_key(week_start_for(when)), {})
    activity = week.get("activity")
    if not isinstance(activity, dict):
        activity = week["activity"] = {}
    activity["quizzes"] = count_of(activity, "quizzes") + 1
    chapters = activity.get("chapters")
    if not isinstance(chapters, dict):
        chapters = activity["chapters"] = {}
    chapters[quiz_id] = count_of(chapters, quiz_id) + max(0, questions_posted)
    if results:
        answers = activity.get("answers")
        if not isinstance(answers, dict):
            answers = activity["answers"] = {}
        record = answers.get(quiz_id)
        if not isinstance(record, dict):
            record = answers[quiz_id] = {}
        record["correct"] = count_of(record, "correct") + sum(r.correct for r in results.values())
        record["wrong"] = count_of(record, "wrong") + sum(r.wrong for r in results.values())


def week_activity(scores: Dict[str, Any], start: datetime) -> Optional[Dict[str, Any]]:
    """The quiz and chapter counts stored for the week starting at `start`.

    None for a week that was recorded before these counts were kept.
    """
    week = scores["weeks"].get(week_key(start))
    activity = week.get("activity") if isinstance(week, dict) else None
    return activity if isinstance(activity, dict) else None


MIN_ANSWERS_FOR_CHAPTER_RATE = 10


def _week_totals(users: Optional[Dict[str, Any]]) -> Dict[str, int]:
    people = [entry for entry in (users or {}).values() if isinstance(entry, dict)]
    correct = sum(count_of(entry, "correct") for entry in people)
    wrong = sum(count_of(entry, "wrong") for entry in people)
    return {"players": len(people), "correct": correct, "wrong": wrong,
            "answered": correct + wrong,
            "skipped": sum(count_of(entry, "skipped") for entry in people),
            "plays": sum(count_of(entry, "quizzes") for entry in people)}


def _percent(correct: int, answered: int) -> Optional[int]:
    return round(100 * correct / answered) if answered else None


def build_week_summary(users: Dict[str, Any], activity: Optional[Dict[str, Any]],
                       previous_users: Optional[Dict[str, Any]] = None,
                       previous_activity: Optional[Dict[str, Any]] = None,
                       top_chapters: int = 5,
                       new_players: Optional[int] = None,
                       members: Optional[Tuple[int, Optional[int]]] = None) -> List[str]:
    """'Week at a glance' lines for the weekly board.

    Quizzes run, players, average players per quiz, answers, skipped, correct ratio, the
    top chapters by questions asked and the hardest / easiest chapter, with last week's
    figures beside the totals when last week has any.
    """
    now_totals = _week_totals(users)
    before = _week_totals(previous_users) if previous_users else None

    def last(value: Any) -> str:
        return f" (last week: {value})" if before is not None else ""

    lines = ["\U0001F4CA Week at a glance"]
    if activity is not None:
        quizzes = count_of(activity, "quizzes")
        previous_quizzes = (f" (last week: {count_of(previous_activity, 'quizzes')})"
                            if previous_activity is not None and before is not None else "")
        lines.append(f"Quizzes run: {quizzes}{previous_quizzes}")
    lines.append(f"Players: {now_totals['players']}{last(before['players'] if before else '')}")
    if members is not None:
        total, before_members = members
        lines.append(f"Group members: {total}"
                     + (f" (last week: {before_members})" if before_members is not None else ""))
        if total > 0:
            lines.append(f"Played this week: {now_totals['players']} of {total} "
                         f"({round(100 * now_totals['players'] / total)}%)")
    if new_players is not None:
        new_players = max(0, min(new_players, now_totals["players"]))
        lines.append(f"New players: {new_players}, returning: {now_totals['players'] - new_players}")
    if activity is not None and count_of(activity, "quizzes"):
        average = now_totals["plays"] / count_of(activity, "quizzes")
        lines.append(f"Average players per quiz: {average:.1f}")
    lines.append(f"Questions answered: {now_totals['answered']} (\u2705 {now_totals['correct']} correct, "
                 f"\u274C {now_totals['wrong']} wrong){last(before['answered'] if before else '')}")
    lines.append(f"Skipped: {now_totals['skipped']}{last(before['skipped'] if before else '')}")
    rate = _percent(now_totals["correct"], now_totals["answered"])
    if rate is None:
        lines.append("Correct ratio: no answers yet")
    else:
        before_rate = _percent(before["correct"], before["answered"]) if before else None
        lines.append(f"Correct ratio: {now_totals['correct']}/{now_totals['answered']} = {rate}%"
                     + (f" (last week: {before_rate}%)" if before_rate is not None else ""))

    chapters = activity.get("chapters") if activity is not None else None
    if isinstance(chapters, dict):
        ranked_chapters = sorted(
            ((quiz_id, count_of(chapters, quiz_id)) for quiz_id in chapters),
            key=lambda item: (-item[1], quiz_title(item[0]).casefold()))
        ranked_chapters = [item for item in ranked_chapters if item[1] > 0][:top_chapters]
        if ranked_chapters:
            lines += ["", f"Top {len(ranked_chapters)} chapters by questions asked:"]
            lines += [f"{place}. {quiz_title(quiz_id)} - {count}"
                      for place, (quiz_id, count) in enumerate(ranked_chapters, start=1)]

    answers = activity.get("answers") if activity is not None else None
    if isinstance(answers, dict):
        rated = []
        for quiz_id, record in answers.items():
            if not isinstance(record, dict):
                continue
            right, wrong = count_of(record, "correct"), count_of(record, "wrong")
            if right + wrong >= MIN_ANSWERS_FOR_CHAPTER_RATE:
                rated.append((right / (right + wrong), quiz_title(quiz_id).casefold(), quiz_id))
        if len(rated) >= 2:
            rated.sort()
            hardest, easiest = rated[0], rated[-1]
            lines += ["", f"Hardest chapter: {quiz_title(hardest[2])} ({round(100 * hardest[0])}% correct)",
                      f"Easiest chapter: {quiz_title(easiest[2])} ({round(100 * easiest[0])}% correct)"]
    return lines


def backfill_players(scores: Dict[str, Any]) -> None:
    """Make sure every person already in the stored weeks and months is in scores['players'].

    A person's 'first' is the week they first appear in. Someone found only in an older month
    (outside the weeks still kept) is marked 'before:<month>', so they are never called new.
    """
    players = scores.setdefault("players", {})
    if not isinstance(players, dict):
        players = scores["players"] = {}
    for week_id in sorted(scores.get("weeks", {})):
        week = scores["weeks"][week_id]
        users = week.get("users") if isinstance(week, dict) else None
        for key in (users if isinstance(users, dict) else {}):
            players.setdefault(key, {"first": week_id})
    for month_id in sorted(scores.get("months", {})):
        month = scores["months"][month_id]
        users = month.get("users") if isinstance(month, dict) else None
        for key in (users if isinstance(users, dict) else {}):
            players.setdefault(key, {"first": f"before:{month_id}"})


def register_players(scores: Dict[str, Any], board: List[Scorecard], when: datetime) -> None:
    """Remember the week each person first played (kept for good; only hashed keys are stored)."""
    backfill_players(scores)                         # first, so nobody already known looks new
    first = week_key(week_start_for(when))
    for card in board:
        scores["players"].setdefault(user_key(card.user_id), {"first": first})


def is_new_player(scores: Dict[str, Any], user_id: int) -> bool:
    """True if this person has never been scored before."""
    key = user_key(user_id)
    if key in (scores.get("players") or {}) or key in (scores.get("streaks") or {}):
        return False
    for group in ("weeks", "months"):
        for period in (scores.get(group) or {}).values():
            users = period.get("users") if isinstance(period, dict) else None
            if isinstance(users, dict) and key in users:
                return False
    return True


def count_new_players(scores: Dict[str, Any], start: datetime) -> int:
    """How many people in the week starting at `start` played for the first time that week."""
    backfill_players(scores)
    this_week = week_key(start)
    return sum(1 for key in week_users(scores, start)
               if (scores["players"].get(key) or {}).get("first") == this_week)


def welcome_line(names: List[str]) -> str:
    shown = names[:5]
    who = ", ".join(shown) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
    return (f"\U0001F44B Welcome to OpenRank, {who}! Every correct answer is +{format_marks(MARKS_CORRECT)}, "
            f"every wrong one -{format_marks(MARKS_WRONG)}, and skipping costs nothing. "
            "Play again tomorrow to start a streak.")


DAYS_TO_KEEP = 10               # days of results kept for "yesterday's top 3"
MEMBER_DAYS_TO_KEEP = 120       # days of group-size snapshots kept
MIN_TOPIC_ANSWERS = 5           # a subject needs this many answers before /mystats ranks it
WEAK_BELOW = 0.7                # a subject under this share correct is listed as one to revise
MAX_TOPICS_PER_PLAYER = 80


def day_key(moment: datetime) -> str:
    """The India-time calendar day of a moment, e.g. '2026-12-22'."""
    return _day(moment).isoformat()


def topic_of(quiz_id: str) -> str:
    """The subject a quiz belongs to: 'General Studies/Biology/05_Tissues' -> 'Biology'."""
    folder, _slash, _stem = quiz_id.rpartition("/")
    if folder:
        name = folder.split("/")[-1]
        known = subject_for_quiz_id(name)
        return known[0] if known else name
    return quiz_display_name(quiz_id)


def add_player_topics(scores: Dict[str, Any], board: List[Scorecard], quiz_id: str) -> None:
    """Remember, for each player, how many answers were right and wrong in each subject."""
    players = scores.setdefault("players", {})
    topic = topic_of(quiz_id)
    for card in board:
        entry = players.get(user_key(card.user_id))
        if not isinstance(entry, dict):
            continue
        topics = entry.get("topics")
        if not isinstance(topics, dict):
            topics = entry["topics"] = {}
        if topic not in topics and len(topics) >= MAX_TOPICS_PER_PLAYER:
            continue
        record = topics.get(topic)
        if not (isinstance(record, list) and len(record) == 2):
            record = topics[topic] = [0, 0]
        record[0] += card.correct
        record[1] += card.wrong


def _topic_rates(entry: Dict[str, Any]) -> List[Tuple[float, str, int]]:
    """[(share correct, subject, answers)] for the subjects with enough answers, worst first."""
    rated = []
    topics = entry.get("topics") if isinstance(entry, dict) else None
    for topic, record in (topics or {}).items():
        if isinstance(record, list) and len(record) == 2 and all(isinstance(n, int) for n in record):
            answered = record[0] + record[1]
            if answered >= MIN_TOPIC_ANSWERS:
                rated.append((record[0] / answered, str(topic), answered))
    return sorted(rated)


def my_stats_text(user_id: int, scores: Optional[Dict[str, Any]] = None,
                  now: Optional[datetime] = None, next_line: str = "") -> str:
    """The /mystats reply (sent in a private chat only): accuracy, streak, strongest and weakest subjects."""
    scores = scores if scores is not None else load_scores()
    now = now or datetime.now(timezone.utc)
    key = user_key(user_id)
    correct = wrong = skipped = quizzes = 0
    for month in (scores.get("months") or {}).values():
        users = month.get("users") if isinstance(month, dict) else None
        entry = users.get(key) if isinstance(users, dict) else None
        if isinstance(entry, dict):
            correct += count_of(entry, "correct")
            wrong += count_of(entry, "wrong")
            skipped += count_of(entry, "skipped")
            quizzes += count_of(entry, "quizzes")
    footer = ["", next_line] if next_line else []
    if not quizzes:
        return "\n".join(["\U0001F4CA No stats yet", "",
                          "You have not played a quiz yet. Join the group and answer the next one: your accuracy, "
                          "streak and weakest topics will appear here."] + footer)

    answered = correct + wrong
    lines = ["\U0001F4CA Your OpenRank stats", ""]
    lines.append(f"\U0001F3AF Accuracy: {round(100 * correct / answered)}% ({correct} correct, {wrong} wrong)"
                 if answered else "\U0001F3AF Accuracy: no answers yet")
    lines.append(f"\U0001F4DD Quizzes played: {quizzes} \u00B7 \u23ED skipped: {skipped}")
    record = _streak_record(scores.get("streaks"), key)
    streak, best = current_streak(record, _day(now)), count_of(record, "best")
    lines.append(f"\U0001F525 Streak: {streak} day{'s' if streak != 1 else ''} (best: {max(best, streak)})"
                 + ("" if streak else " \u2013 play today to start one"))

    rated = _topic_rates((scores.get("players") or {}).get(key) or {})
    if len(rated) >= 2:
        weakest = [item for item in rated if item[0] < WEAK_BELOW][:3]
        best_rate, best_topic, best_count = rated[-1]
        lines += ["", f"\U0001F4AA Strongest: {best_topic} {round(100 * best_rate)}% ({best_count} answered)"]
        if weakest:
            lines += ["\u26A0\uFE0F Revise these first:"]
            lines += [f"{place}. {topic} \u2013 {round(100 * rate)}% ({count} answered)"
                      for place, (rate, topic, count) in enumerate(weakest, start=1)]
        else:
            lines += ["\u2705 No weak spots yet \u2013 keep it up!"]
    else:
        lines += ["", "Play a few quizzes in different subjects and I will show your strongest and weakest topics."]
    waiting = mistakes_waiting(scores, user_id)
    if waiting:
        lines += ["", f"\U0001F501 {waiting} mistake{'s' if waiting != 1 else ''} waiting: send /mistakes to review them."]
    return "\n".join(lines + footer)


def build_top3_message(day: Any, users: Dict[str, Any], streaks: Optional[Dict[str, Any]],
                       now: datetime, next_line: str = "") -> str:
    """'Yesterday's top 3': the best scores of one day, with the number of players."""
    keyed = [(key, entry) for key, entry in users.items() if isinstance(entry, dict)]
    keyed.sort(key=lambda ke: (-number_of(ke[1], "points"), round(number_of(ke[1], "seconds")),
                               str(ke[1].get("name", "")).lower()))
    keys = {id(entry): key for key, entry in keyed}
    rows = [entry for _key, entry in keyed]
    lines = [f"\U0001F31F Yesterday\u2019s top 3 \u2013 {day:%a %d %b}", ""]
    for rank, entry in ranked(rows[:3], lambda e: (number_of(e, "points"), round(number_of(e, "seconds")))):
        correct, wrong = count_of(entry, "correct"), count_of(entry, "wrong")
        skipped = count_of(entry, "skipped")
        total = format_marks((correct + wrong + skipped) * MARKS_CORRECT)
        streak = streak_text(current_streak(_streak_record(streaks, keys[id(entry)]), _day(now)))
        lines.append(f"{rank_marker(rank)} {entry.get('name', 'Unknown')}{streak} : "
                     f"{format_marks(number_of(entry, 'points'))}/{total}, \u2705 {correct}, \u274C {wrong}")
    lines += ["", f"{len(rows)} player{'s' if len(rows) != 1 else ''} yesterday. Can you beat them today?"]
    if next_line:
        lines.append(next_line)
    return "\n".join(lines)


def post_top3_if_due(token: str, chat_id: str, scores: Dict[str, Any], now: datetime,
                     next_line: str = "") -> bool:
    """Post yesterday's top 3 once (before the first quiz of the day). True if a message was sent."""
    yesterday = _day(now) - timedelta(days=1)
    posted = scores.setdefault("top3_posted", [])
    if yesterday.isoformat() in posted:
        return False
    users = ((scores.get("days") or {}).get(yesterday.isoformat()) or {}).get("users")
    sent = False
    if isinstance(users, dict) and users:
        sent = send_message(token, chat_id, build_top3_message(yesterday, users, scores.get("streaks"),
                                                                now, next_line)).ok
        if not sent:
            return False                                 # try again at the next check
    posted.append(yesterday.isoformat())
    del posted[:-14]
    return sent


def fetch_member_count(api: Callable[[str, Dict[str, Any]], Any], chat_id: Any) -> Optional[int]:
    """The number of people in the group (Telegram counts the bot and the admins too)."""
    result = api("getChatMemberCount", {"chat_id": chat_id})
    count = result.data.get("result") if getattr(result, "ok", False) and isinstance(result.data, dict) else None
    return count if isinstance(count, int) and count >= 0 else None


def record_member_count(scores: Dict[str, Any], count: int, now: datetime) -> None:
    members = scores.setdefault("members", {})
    members[day_key(now)] = count
    for old in sorted(members)[:-MEMBER_DAYS_TO_KEEP]:
        del members[old]


def member_figures(scores: Dict[str, Any], now: datetime) -> Optional[Tuple[int, Optional[int]]]:
    """(members now, members a week earlier or None) from the saved daily counts; None if never counted."""
    members = scores.get("members")
    if not isinstance(members, dict) or not members:
        return None
    latest_day = max(members)
    latest = members[latest_day]
    if not isinstance(latest, int):
        return None
    try:
        cutoff = (datetime.fromisoformat(latest_day) - timedelta(days=7)).date().isoformat()
    except ValueError:
        return latest, None
    earlier = [day for day in members if day <= cutoff and isinstance(members[day], int)]
    return latest, (members[max(earlier)] if earlier else None)


MAX_MISTAKES = 60                # wrong answers remembered per person
REVIEW_BATCH = 10                # questions sent by one /mistakes
STREAK_MILESTONES = (3, 7, 14, 30, 50, 100, 200, 365)
PERSONAL_BEST_MIN_QUIZZES = 3    # a "personal best" needs a history to beat
PERSONAL_BEST_MIN_QUESTIONS = 5
MAX_MILESTONE_LINES = 6


_TAKEN_MISTAKES: Dict[str, Dict[str, str]] = {}    # person -> {question id: quiz} of the last batch


def _mistake_items(entry: Any) -> List[List[str]]:
    items = entry.get("mistakes") if isinstance(entry, dict) else None
    return [i for i in (items or []) if isinstance(i, list) and len(i) == 2 and all(isinstance(x, str) for x in i)]


def add_player_mistakes(scores: Dict[str, Any], mistakes: Dict[int, List[str]],
                        learned: Dict[int, List[str]], quiz_id: str) -> None:
    """Remember each person's wrong answers (question ids only); a question answered right later is forgotten."""
    players = scores.setdefault("players", {})
    for user_id in set(mistakes) | set(learned):
        entry = players.get(user_key(user_id))
        if not isinstance(entry, dict):
            continue
        right = set(learned.get(user_id, []))
        items = [i for i in _mistake_items(entry) if i[1] not in right]
        have = {i[1] for i in items}
        for qid in mistakes.get(user_id, []):
            if qid not in have:
                items.append([quiz_id, qid])
                have.add(qid)
        entry["mistakes"] = items[-MAX_MISTAKES:]


def mistakes_waiting(scores: Dict[str, Any], user_id: int) -> int:
    return len(_mistake_items((scores.get("players") or {}).get(user_key(user_id))))


def take_mistakes(user_id: int, scores: Optional[Dict[str, Any]] = None,
                  limit: int = REVIEW_BATCH) -> Tuple[List[Tuple[str, List[str], int, str]], int]:
    """The latest wrong answers of a person as questions to replay, and how many are still waiting.

    The questions handed out count as reviewed and are removed from the list.
    """
    own = scores is None
    scores = scores if scores is not None else load_scores()
    entry = (scores.get("players") or {}).get(user_key(user_id))
    items = _mistake_items(entry)
    if not items:
        return [], 0
    index: Dict[str, Dict[str, Any]] = {}
    questions: List[Tuple[str, List[str], int, str]] = []
    refs: Dict[str, str] = {}
    position = len(items)
    while position and len(questions) < limit:                      # the newest first
        position -= 1
        quiz_id, qid = items[position]
        if quiz_id not in index:
            try:
                valid, _skipped = filter_valid(load_quiz(quiz_id))
            except ValueError:
                valid = []
            index[quiz_id] = {question_id(q, options[correct]): (q, options, correct, explanation)
                              for q, options, correct, explanation in valid}
        if qid in index[quiz_id]:                                   # deleted or edited ones are skipped
            questions.append(index[quiz_id][qid])
            refs[qid] = quiz_id
    entry["mistakes"] = items[:position]
    _TAKEN_MISTAKES[user_key(user_id)] = refs
    if own:
        save_data(SCORES_FILE, scores, "The reviewed mistakes could not be saved.")
    return questions, len(entry["mistakes"])


def restore_mistakes(user_id: int, questions: List[Tuple[str, List[str], int, str]],
                     scores: Optional[Dict[str, Any]] = None) -> None:
    """Put back questions that take_mistakes handed out but that could not be sent."""
    own = scores is None
    scores = scores if scores is not None else load_scores()
    entry = (scores.get("players") or {}).get(user_key(user_id))
    if not isinstance(entry, dict):
        return
    refs = _TAKEN_MISTAKES.get(user_key(user_id), {})
    items = _mistake_items(entry)
    for question, options, correct, _explanation in reversed(questions):    # newest goes last
        qid = question_id(question, options[correct])
        if qid in refs:
            items.append([refs[qid], qid])
    entry["mistakes"] = items[-MAX_MISTAKES:]
    if own:
        save_data(SCORES_FILE, scores, "The unsent mistakes could not be saved.")


def milestone_lines(scores: Dict[str, Any], board: List[Scorecard], when: datetime) -> List[str]:
    """Lines to celebrate: a streak that reaches a milestone today, a new personal best. Call BEFORE the
    scores and streaks are updated with this quiz."""
    day = _day(when)
    lines: List[str] = []
    for card in board:
        key = user_key(card.user_id)
        record = _streak_record(scores.get("streaks"), key)
        if _record_day(record) != day:
            streak = projected_streak(record, day)
            if streak in STREAK_MILESTONES:
                lines.append(f"\U0001F525 {card.name}: {streak}-day streak!")
        entry = (scores.get("players") or {}).get(key)
        entry = entry if isinstance(entry, dict) else {}
        total = card.correct + card.wrong + card.skipped
        if total >= PERSONAL_BEST_MIN_QUESTIONS and count_of(entry, "played") >= PERSONAL_BEST_MIN_QUIZZES:
            share = card.correct / total                      # the share of the questions answered correctly
            if share > number_of(entry, "best_share") + 1e-9 and share > 0:
                lines.append(f"\U0001F3AF {card.name}: new personal best, {round(100 * share)}% correct!")
    if len(lines) > MAX_MILESTONE_LINES:
        lines = lines[:MAX_MILESTONE_LINES] + [f"...and {len(lines) - MAX_MILESTONE_LINES} more"]
    return lines


def record_personal_bests(scores: Dict[str, Any], board: List[Scorecard]) -> None:
    """Count the quiz for each person and keep their best share of the top score."""
    players = scores.setdefault("players", {})
    for card in board:
        entry = players.get(user_key(card.user_id))
        if not isinstance(entry, dict):
            continue
        entry["played"] = count_of(entry, "played") + 1
        total = card.correct + card.wrong + card.skipped
        if total >= PERSONAL_BEST_MIN_QUESTIONS:
            share = round(card.correct / total, 4)
            if share > number_of(entry, "best_share"):
                entry["best_share"] = share


def invite_link_problem() -> str:
    """Why the 'Invite a friend' line is missing, or '' when it is switched on."""
    if invite_line():
        return ""
    if os.environ.get("GROUP_LINK", "").strip():
        return ("GROUP_LINK is set but is not a Telegram link (it must look like "
                "https://t.me/yourgroup), so the 'Invite a friend' line is switched off.")
    return ("GROUP_LINK is not set, so the 'Invite a friend' line is missing from the results and "
            "boards. Add your group's invite link as the secret or variable GROUP_LINK.")


def invite_line() -> str:
    """'Invite a friend' line from GROUP_LINK (secret or variable); empty when not set/valid."""
    link = os.environ.get("GROUP_LINK", "").strip()
    if re.fullmatch(r"https://(?:t|telegram)\.me/\S+", link):
        return f"\U0001F465 Invite a friend: {link}"
    return ""


def _day(moment: datetime) -> Any:
    return moment.astimezone(LOCAL_TZ).date()


def _streak_record(scores_streaks: Optional[Dict[str, Any]], key: str) -> Dict[str, Any]:
    record = (scores_streaks or {}).get(key)
    return record if isinstance(record, dict) else {}


def _record_day(record: Dict[str, Any]) -> Any:
    try:
        return datetime.strptime(str(record.get("last", "")), "%Y-%m-%d").date()
    except ValueError:
        return None


def projected_streak(record: Dict[str, Any], day: Any) -> int:
    """The streak a person has once they play on `day` (days in a row, local time)."""
    last, count = _record_day(record), count_of(record, "count")
    if last == day:
        return max(count, 1)
    if last is not None and last == day - timedelta(days=1):
        return count + 1
    return 1


def current_streak(record: Dict[str, Any], today: Any) -> int:
    """The streak still alive on `today`: played today or yesterday, otherwise 0."""
    last = _record_day(record)
    if last is None or last < today - timedelta(days=1):
        return 0
    return count_of(record, "count")


def update_streaks(scores: Dict[str, Any], board: List[Scorecard], when: datetime) -> None:
    """Count this quiz's day for everyone on the board (once per person per day)."""
    streaks = scores.setdefault("streaks", {})
    day = _day(when)
    for card in board:
        key = user_key(card.user_id)
        record = _streak_record(streaks, key)
        count = projected_streak(record, day)
        last = _record_day(record)
        if last is not None and last > day:          # an older quiz re-run: leave it alone
            continue
        streaks[key] = {"last": day.isoformat(), "count": count,
                        "best": max(count_of(record, "best"), count)}
    cutoff = day - timedelta(days=STREAK_KEEP_DAYS)
    for key in [k for k, v in streaks.items()
                if not isinstance(v, dict) or (_record_day(v) or cutoff) < cutoff]:
        del streaks[key]


def streak_text(days: int) -> str:
    return f" \U0001F525{days}" if days >= STREAK_MIN_SHOW else ""


def _accuracy(entry: Dict[str, Any]) -> Tuple[int, float]:
    answered = count_of(entry, "correct") + count_of(entry, "wrong")
    return answered, (count_of(entry, "correct") / answered if answered else 0.0)


def build_awards(users: Dict[str, Any], previous: Optional[Dict[str, Any]] = None) -> List[str]:
    """Extra awards below a leaderboard: best accuracy, fastest and (weekly) most improved."""
    people = [(k, e) for k, e in users.items() if isinstance(e, dict)]
    if len(people) < 2:
        return []
    eligible = [(k, e) for k, e in people if _accuracy(e)[0] >= AWARD_MIN_ANSWERS]
    lines: List[str] = []

    def name(entry: Dict[str, Any]) -> str:
        return str(entry.get("name") or "Unknown")

    if len(eligible) >= 2:
        _k, best = max(eligible, key=lambda ke: (_accuracy(ke[1])[1], _accuracy(ke[1])[0],
                                                  number_of(ke[1], "points")))
        lines.append(f"\U0001F3AF Best accuracy: {name(best)} ({_accuracy(best)[1] * 100:.0f}%)")
        quick = [(k, e) for k, e in eligible if _accuracy(e)[1] >= AWARD_MIN_ACCURACY]
        if quick:
            _k, fast = min(quick, key=lambda ke: (number_of(ke[1], "seconds") / _accuracy(ke[1])[0],
                                                  str(ke[1].get("name", "")).lower()))
            per_answer = number_of(fast, "seconds") / _accuracy(fast)[0]
            lines.append(f"\u26A1 Fastest: {name(fast)} ({per_answer:.1f}s per answer)")

    if previous:
        gains = []
        for key, entry in people:
            old = previous.get(key)
            if not isinstance(old, dict):
                continue
            now_answered, now_acc = _accuracy(entry)
            old_answered, old_acc = _accuracy(old)
            if (now_answered >= AWARD_MIN_ANSWERS and old_answered >= AWARD_MIN_ANSWERS
                    and now_acc - old_acc >= IMPROVED_MIN_GAIN):
                gains.append((now_acc - old_acc, entry, old_acc, now_acc))
        if gains:
            _gain, entry, old_acc, now_acc = max(gains, key=lambda g: g[0])
            lines.append(f"\U0001F4C8 Most improved: {name(entry)} "
                         f"({old_acc * 100:.0f}% \u2192 {now_acc * 100:.0f}%)")
    return ["\U0001F3C5 Awards"] + lines if lines else []


def _board_message(heading: str, start: datetime, end: datetime, users: Dict[str, Any],
                   now: datetime, max_rows: int, new_period_text: str,
                   streaks: Optional[Dict[str, Any]] = None,
                   awards: Optional[List[str]] = None,
                   summary: Optional[List[str]] = None,
                   short_rows: bool = False) -> str:
    keyed = [(key, entry) for key, entry in users.items() if isinstance(entry, dict)]
    keyed.sort(key=lambda ke: (-number_of(ke[1], "points"), round(number_of(ke[1], "seconds")),
                               str(ke[1].get("name", "")).lower()))
    rows = [entry for _key, entry in keyed]
    keys = {id(entry): key for key, entry in keyed}
    today = _day(now)

    lines = [
        heading,
        f"{format_local(start)} to {format_local(end)} {LOCAL_TZ_NAME}",
        "",
    ]
    # Ties share a rank (and a medal), using the same key the rows are sorted by.
    for rank, entry in ranked(rows[:max_rows],
                              lambda e: (number_of(e, "points"), round(number_of(e, "seconds")))):
        correct = count_of(entry, "correct")
        wrong = count_of(entry, "wrong")
        skipped = count_of(entry, "skipped")
        max_score = format_marks((correct + wrong + skipped) * MARKS_CORRECT)
        marker = rank_marker(rank)
        streak = streak_text(current_streak(_streak_record(streaks, keys[id(entry)]), today))
        if short_rows:                                 # "name : score, right, wrong, skipped" (no time)
            lines.append(
                f"{marker} {entry.get('name', 'Unknown')}{streak} : "
                f"{format_marks(number_of(entry, 'points'))}/{max_score}, "
                f"\u2705 {correct}, \u274C {wrong}, \u23ED {skipped}"
            )
            continue
        lines.append(
            f"{marker} {entry.get('name', 'Unknown')}{streak} - "
            f"{format_marks(number_of(entry, 'points'))}/{max_score}, "
            f"\u2705 {correct}, \u274C {wrong}, "
            f"\u23ED {skipped}, \u23F1 {format_duration(number_of(entry, 'seconds'))}"
        )
    if len(rows) > max_rows:
        lines += ["", f"...and {len(rows) - max_rows} more"]

    if summary:
        lines += [""] + summary
    if awards:
        lines += [""] + awards
    lines.append("")
    if now < end:
        lines.append(f"Scores reset on {format_local(end)} {LOCAL_TZ_NAME}.")
    else:
        lines.append(new_period_text)
    invite = invite_line()
    if invite:
        lines += ["", invite]
    return join_message(lines)


def build_weekly_message(week_start: datetime, users: Dict[str, Any], now: datetime,
                         streaks: Optional[Dict[str, Any]] = None,
                         previous_users: Optional[Dict[str, Any]] = None,
                         activity: Optional[Dict[str, Any]] = None,
                         previous_activity: Optional[Dict[str, Any]] = None,
                         new_players: Optional[int] = None,
                         members: Optional[Tuple[int, Optional[int]]] = None) -> str:
    return _board_message("\U0001F3C6 Weekly Leaderboard", week_start,
                          week_start + timedelta(days=7), users, now, WEEKLY_MAX_ROWS,
                          "A new week has started.", streaks, build_awards(users, previous_users),
                          build_week_summary(users, activity, previous_users, previous_activity,
                                             new_players=new_players, members=members),
                          short_rows=True)


def build_monthly_message(month_start: datetime, users: Dict[str, Any], now: datetime,
                          streaks: Optional[Dict[str, Any]] = None) -> str:
    month_end = month_period_for(month_start)[1]
    return _board_message("\U0001F4C5 Monthly Leaderboard", month_start, month_end, users, now,
                          MONTHLY_MAX_ROWS, "A new month has started.", streaks,
                          build_awards(users))


def week_users(scores: Dict[str, Any], start: datetime) -> Dict[str, Any]:
    """The per-user totals stored for the week starting at `start` (may be empty)."""
    week = scores["weeks"].get(week_key(start))
    users = week.get("users") if isinstance(week, dict) else None
    return users if isinstance(users, dict) else {}


def post_weekly_if_due(token: str, chat_id: str, scores: Dict[str, Any],
                       now: datetime) -> bool:
    """Post the weekly leaderboard when its time has come (once per week).

    Returns:
        False only if posting was attempted and failed.
    """
    if not POST_WEEKLY:
        return True

    current = week_start_for(now)
    for start in (current, current - timedelta(days=7)):
        key = week_key(start)
        week_end = start + timedelta(days=7)
        post_time = week_end - timedelta(hours=WEEKLY_POST_HOURS_BEFORE_RESET)
        if post_time > now or now - post_time > timedelta(hours=WEEKLY_CATCHUP_HOURS):
            continue
        if key in scores["weekly_posted"]:
            return True
        users = week_users(scores, start)
        if not users:
            logger.info("The weekly leaderboard is due but nobody has scored this week.")
            return True

        logger.info("=== Posting the weekly leaderboard ===")
        posted = send_message(token, chat_id, build_weekly_message(
            start, users, now, scores.get("streaks"),
            week_users(scores, start - timedelta(days=7)),
            week_activity(scores, start),
            week_activity(scores, start - timedelta(days=7)),
            count_new_players(scores, start),
            member_figures(scores, now)))
        if not posted.ok:
            logger.error("The weekly leaderboard could not be posted; it will be "
                         "retried on the next run.")
            owner_alert(token, f"weekly:{key}",
                        "The weekly leaderboard could not be posted. It will be retried at the "
                        "next check.")
            return False
        logger.info("SUCCESS: weekly leaderboard posted.")
        problem = invite_link_problem()
        if problem:                                   # tell the owner once a week
            owner_alert(token, "invite-link", problem, repeat_hours=24 * 7)
        if PIN_WEEKLY_LEADERBOARD:
            pin_message(token, chat_id, posted)

        scores["weekly_posted"] = [*scores["weekly_posted"], key][-WEEKS_TO_KEEP:]
        return save_data(SCORES_FILE, scores, "The leaderboard may be posted again.",
                         logging.CRITICAL)
    return True

def month_users(scores: Dict[str, Any], start: datetime) -> Dict[str, Any]:
    """The per-user totals stored for the month starting at `start` (may be empty)."""
    month = scores.get("months", {}).get(month_key(start))
    users = month.get("users") if isinstance(month, dict) else None
    return users if isinstance(users, dict) else {}


def post_monthly_if_due(token: str, chat_id: str, scores: Dict[str, Any],
                        now: datetime) -> bool:
    """Post the monthly leaderboard when its time has come (once per month).

    It is posted MONTHLY_POST_HOURS_BEFORE_RESET hours before the month ends, that is on the
    last day of the month, and a late run still posts it within MONTHLY_CATCHUP_HOURS.

    Returns:
        False only if posting was attempted and failed.
    """
    if not POST_MONTHLY:
        return True

    scores.setdefault("months", {})
    scores.setdefault("monthly_posted", [])
    current_start = month_start_for(now)
    for start in (current_start, month_start_for(current_start - timedelta(seconds=1))):
        key = month_key(start)
        month_end = month_period_for(start)[1]
        post_time = month_end - timedelta(hours=MONTHLY_POST_HOURS_BEFORE_RESET)
        if post_time > now or now - post_time > timedelta(hours=MONTHLY_CATCHUP_HOURS):
            continue
        if key in scores["monthly_posted"]:
            return True
        users = month_users(scores, start)
        if not users:
            logger.info("The monthly leaderboard is due but nobody has scored this month.")
            return True

        logger.info("=== Posting the monthly leaderboard ===")
        posted = send_message(token, chat_id, build_monthly_message(
            start, users, now, scores.get("streaks")))
        if not posted.ok:
            logger.error("The monthly leaderboard could not be posted; it will be "
                         "retried on the next run.")
            owner_alert(token, f"monthly:{key}",
                        "The monthly leaderboard could not be posted. It will be retried at "
                        "the next check.")
            return False
        logger.info("SUCCESS: monthly leaderboard posted.")
        if PIN_MONTHLY_LEADERBOARD:
            pin_message(token, chat_id, posted)

        scores["monthly_posted"] = [*scores["monthly_posted"], key][-MONTHS_TO_KEEP:]
        return save_data(SCORES_FILE, scores, "The leaderboard may be posted again.",
                         logging.CRITICAL)
    return True

# --------------------------------------------------------------------------- #
# Question statistics and selection
# --------------------------------------------------------------------------- #

def question_id(question: str, correct_text: str) -> str:
    normalized_question = " ".join(question.lower().split())
    normalized_answer = " ".join(correct_text.lower().split())
    key = (normalized_question, normalized_answer)
    cached = QUESTION_ID_CACHE.get(key)
    if cached is not None:
        return cached
    text = f"{normalized_question}|{normalized_answer}"
    value = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    QUESTION_ID_CACHE[key] = value
    return value


def load_stats() -> Dict[str, Any]:
    data = read_json_object(STATS_FILE, "stats.json") or {}
    questions = data.get("questions")
    return {"questions": questions if isinstance(questions, dict) else {}}


def smoothed_rate(entry: Dict[str, Any]) -> float:
    correct = count_of(entry, "correct")
    wrong = count_of(entry, "wrong")
    return (correct + 1) / (correct + wrong + 2)


def parse_stamp(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return parse_time(value)
    except ValueError:
        return None


def build_question_stats(polls: List[SentPoll],
                         collector: AnswerCollector) -> Dict[str, QuestionResult]:
    participants: set[int] = set()
    for poll in polls:
        if not poll.poll_id:
            continue
        for user_id, (_name, chosen, _received) in collector.answers.get(poll.poll_id, {}).items():
            if chosen:
                participants.add(user_id)

    results: Dict[str, QuestionResult] = {}
    for poll in polls:
        result = results.setdefault(poll.qid, QuestionResult(poll.question, 0, 0, 0))
        answered: set[int] = set()
        answers = collector.answers.get(poll.poll_id, {}) if poll.poll_id else {}
        for user_id, (_name, chosen, _received) in answers.items():
            if not chosen:
                continue
            answered.add(user_id)
            if chosen == [poll.correct_index]:
                result.correct += 1
            else:
                result.wrong += 1
        result.skipped += len(participants - answered)
    return results


def build_mistakes(polls: List[SentPoll], collector: AnswerCollector
                   ) -> Tuple[Dict[int, List[str]], Dict[int, List[str]]]:
    """(wrong, right): for each person who answered, the ids of the questions they got wrong / right."""
    wrong: Dict[int, List[str]] = {}
    right: Dict[int, List[str]] = {}
    for poll in polls:
        if not poll.poll_id:
            continue
        for user_id, (_name, chosen, _received) in collector.answers.get(poll.poll_id, {}).items():
            if not chosen:
                continue
            target = right if chosen == [poll.correct_index] else wrong
            ids = target.setdefault(user_id, [])
            if poll.qid not in ids:
                ids.append(poll.qid)
    return wrong, right


def record_question_stats(stats: Dict[str, Any], results: Dict[str, QuestionResult],
                          quiz_id: str, when: datetime) -> None:
    questions = stats.setdefault("questions", {})
    asked_at = stamp(when, seconds=True)
    for qid, result in results.items():
        entry = questions.setdefault(qid, {})
        entry["q"] = result.question[:80]
        entry["quiz"] = quiz_id
        entry["asked"] = count_of(entry, "asked") + 1
        entry["correct"] = count_of(entry, "correct") + result.correct
        entry["wrong"] = count_of(entry, "wrong") + result.wrong
        entry["skipped"] = count_of(entry, "skipped") + result.skipped
        entry["last_asked"] = asked_at


def select_questions(valid: List[Question], count: int, strategy: str,
                      stats: Optional[Dict[str, Any]], now: datetime,
                      cooldown_days: Optional[int] = None) -> List[Question]:
    if count >= len(valid):
        return list(valid)

    known: Dict[str, Any] = stats["questions"] if stats else {}

    def info(item: Question) -> Dict[str, Any]:
        entry = known.get(question_id(item[0], item[1][item[2]]))
        return entry if isinstance(entry, dict) else {}

    days = REPEAT_COOLDOWN_DAYS if cooldown_days is None else cooldown_days
    cutoff = now - timedelta(days=days)
    fresh: List[Question] = []
    recent: List[Question] = []
    for item in valid:
        asked = parse_stamp(info(item).get("last_asked"))
        (recent if asked is not None and asked > cutoff else fresh).append(item)

    if strategy == "hardest":
        fresh.sort(key=lambda item: (
            count_of(info(item), "asked"),
            smoothed_rate(info(item)),
            random.random(),
        ))
    else:
        random.shuffle(fresh)
    chosen = fresh[:count]

    if len(chosen) < count:
        recent.sort(key=lambda item: str(info(item).get("last_asked", "")))
        chosen += recent[:count - len(chosen)]
    return chosen

# --------------------------------------------------------------------------- #
# Run modes
# --------------------------------------------------------------------------- #

def inspect_quiz(quiz_id: str) -> Tuple[int, int, str]:
    try:
        valid, skipped = filter_valid(load_quiz(quiz_id))
    except ValueError as exc:
        return 0, 0, str(exc)
    return len(valid), skipped, ""


def dry_run_report(schedule: List[ScheduleEntry], sent_record: Dict[str, Any],
                   scores: Optional[Dict[str, Any]], stats: Optional[Dict[str, Any]],
                   now: datetime) -> int:
    problems = 0
    scheduled_ids = {entry.quiz_id for entry in schedule}
    quiz_files = set(quiz_ids())
    checked = {quiz_id: inspect_quiz(quiz_id) for quiz_id in sorted(quiz_files | scheduled_ids)}

    by_case: Dict[str, List[str]] = {}
    for name in quiz_files:
        by_case.setdefault(name.casefold(), []).append(name)
    for names in by_case.values():
        if len(names) > 1:
            problems += 1
            logger.info("PROBLEM: quiz files whose names differ only by upper/lower case: %s "
                        "(Windows and Mac treat them as one file). Rename one of them.",
                        ", ".join(sorted(names)))
    for name in sorted(quiz_files | scheduled_ids):
        odd = lookalike_characters(name)
        if odd:
            logger.info("NOTE: %r contains look-alike characters (%s). A plain '-' or space is "
                        "easier to type exactly, and the name in schedule.json must match the "
                        "file name exactly.", name, "; ".join(odd))

    def describe(quiz_id: str, timer: Optional[int]) -> Tuple[str, bool]:
        valid, invalid, error = checked[quiz_id]
        if error:
            return f"PROBLEM: {error}", True
        detail = f"{valid} valid question(s), {timer} s timer" if timer else \
            f"{valid} valid question(s), no timer"
        if invalid or not valid:
            return detail + f", {invalid} invalid", True
        return detail, False

    logger.info("--- Schedule ---")
    if not schedule:
        logger.info("schedule.json has no valid entries.")
    for entry in schedule:
        if entry.key in sent_record:
            status = "already posted"
        elif entry.when <= now:
            too_late = bool(MAX_LATE_HOURS) and now - entry.when > timedelta(hours=MAX_LATE_HOURS)
            status = "LATE: skipped" if too_late else "DUE"
        else:
            status = "upcoming"
        detail, bad = describe(entry.quiz_id, quiz_timer(entry.quiz_id, entry.timer))
        if entry.pick is not None:
            days = (entry.no_repeat_days if entry.no_repeat_days is not None
                    else REPEAT_COOLDOWN_DAYS)
            detail += f", picks {entry.pick} ({entry.strategy}), no repeats for {days} d"
            available = checked[entry.quiz_id][0]
            if entry.pick > available > 0:
                detail += f" - the quiz has only {available}, so all are used"
        else:
            detail += ", runs all questions"
        problems += bad
        logger.info("%s | %-10s | %-14s | %s",
                    format_utc(entry.when), entry.quiz_id, status, detail)

    upcoming_times = [entry.when for entry in schedule if entry.when > now]
    if upcoming_times:
        days_left = (max(upcoming_times) - now).days
        logger.info("Schedule: %d upcoming entr%s, the last on %s (%d days from now).",
                    len(upcoming_times), "y" if len(upcoming_times) == 1 else "ies",
                    format_utc(max(upcoming_times)), days_left)
        if days_left < SCHEDULE_WARN_DAYS:
            logger.info("NOTE: less than %d days are scheduled; add more entries to "
                        "schedule.json.", SCHEDULE_WARN_DAYS)
    else:
        logger.info("NOTE: no upcoming entries are scheduled.")

    unscheduled = [quiz_id for quiz_id in sorted(quiz_files) if quiz_id not in scheduled_ids]
    if unscheduled:
        logger.info("--- Quiz files not in the schedule ---")
    for quiz_id in unscheduled:
        detail, bad = describe(quiz_id, quiz_timer(quiz_id))
        problems += bad
        logger.info("%-10s | %s", quiz_id, detail)

    logger.info("--- Weekly leaderboard ---")
    if scores is None:
        problems += 1
        logger.info("scores.json is not valid (see the error above).")
    else:
        start = week_start_for(now)
        logger.info("Current week: %s to %s %s; %d participant(s) so far.",
                    format_local(start), format_local(start + timedelta(days=7)),
                    LOCAL_TZ_NAME, len(week_users(scores, start)))
        post_time = start + timedelta(days=7) - timedelta(hours=WEEKLY_POST_HOURS_BEFORE_RESET)
        logger.info("The leaderboard is posted on %s %s.", format_local(post_time), LOCAL_TZ_NAME)
        logger.info("--- Monthly leaderboard ---")
        m_start, m_end = month_period_for(now)
        logger.info("Current month: %s to %s %s; %d participant(s) so far.",
                    format_local(m_start), format_local(m_end), LOCAL_TZ_NAME,
                    len(month_users(scores, m_start)))
        logger.info("The leaderboard is posted on %s %s.",
                    format_local(m_end - timedelta(hours=MONTHLY_POST_HOURS_BEFORE_RESET)),
                    LOCAL_TZ_NAME)

    logger.info("--- Question statistics ---")
    if stats is None:
        problems += 1
        logger.info("stats.json is not valid (see the error above).")
    else:
        tracked = [entry for entry in stats["questions"].values() if isinstance(entry, dict)]
        logger.info("%d question(s) tracked.", len(tracked))
        tried = [e for e in tracked if count_of(e, "correct") + count_of(e, "wrong") >= 3]
        tried.sort(key=smoothed_rate)
        if tried:
            logger.info("Lowest right-answer rate first:")
        for entry in tried[:5]:
            right, wrong = count_of(entry, "correct"), count_of(entry, "wrong")
            logger.info("  %3d%% right (%d of %d) - %s",
                        round(100 * right / (right + wrong)), right, right + wrong,
                        entry.get("q", "?"))
    return problems


def run_scheduled(token: str, chat_id: str, dry_run: bool,
                 now: Optional[datetime] = None) -> int:
    schedule = load_schedule()
    sent_record = load_sent()
    exit_code = 0
    quizzes_posted = 0

    scores: Optional[Dict[str, Any]]
    try:
        scores = load_scores()
    except RuntimeError as exc:
        logger.error("%s. Weekly scores are switched off for this run.", exc)
        scores = None
        exit_code = 1
    stats: Optional[Dict[str, Any]]
    try:
        stats = load_stats()
    except RuntimeError as exc:
        logger.error("%s. Question statistics are switched off for this run.", exc)
        stats = None
        exit_code = 1

    def current_time() -> datetime:
        return now if now is not None else datetime.now(timezone.utc)

    migrated = scores is not None and anonymise_scores(scores)

    if dry_run:
        return 1 if dry_run_report(schedule, sent_record, scores, stats, current_time()) else 0

    if migrated and scores is not None:
        logger.info("Replacing Telegram IDs in scores.json by anonymous keys.")
        if not save_data(SCORES_FILE, scores, "scores.json still contains Telegram IDs."):
            exit_code = 1

    sync_bot_commands(token)
    process_commands(token)

    start_time = current_time()
    due = [e for e in schedule if e.when <= start_time and e.key not in sent_record]
    if MAX_LATE_HOURS:
        late_limit = timedelta(hours=MAX_LATE_HOURS)
        late = [e for e in due if start_time - e.when > late_limit]
        if late:
            due = [e for e in due if e not in late]
            skip_late_entries(token, late, sent_record, start_time)
    check_schedule_end(token, schedule, start_time)
    post_reminders(token, chat_id, schedule, sent_record, scores, start_time)
    if not due:
        upcoming = [e for e in schedule if e.when > start_time and e.key not in sent_record]
        if upcoming:
            logger.info("Nothing due. Next: %s at %s.", upcoming[0].quiz_id,
                        format_utc(upcoming[0].when))
        else:
            logger.info("Nothing due and nothing upcoming.")
    else:
        logger.info("%d quiz set(s) due: %s", len(due), ", ".join(e.quiz_id for e in due))

    for index, entry in enumerate(due, start=1):
        if shutdown_event.is_set():
            logger.warning("Shutdown requested - not starting %s.", entry.quiz_id)
            exit_code = 1
            break
        logger.info("=== Posting %s (scheduled for %s) ===", entry.quiz_id,
                    format_utc(entry.when))
        try:
            questions = load_quiz(entry.quiz_id)
        except ValueError as exc:
            logger.error("%s", exc)
            owner_alert(token, f"load:{entry.key}",
                        f"The quiz \u201c{quiz_title(entry.quiz_id)}\u201d (due "
                        f"{format_utc(entry.when)}) could not be posted: {exc}\n\nCheck the file "
                        "name in quizzes/ against schedule.json. It will be retried at every "
                        "check until it works.")
            exit_code = 1
            continue

        outcome = run_quiz(questions, token, chat_id, entry.quiz_id, entry=entry,
                           stats=stats, now=current_time(), scores=scores)
        log_outcome(entry.quiz_id, outcome)

        if outcome.sent == 0:
            logger.error("Nothing was posted for %s; it stays due and will be "
                         "retried on the next run.", entry.quiz_id)
            owner_alert(token, f"post:{entry.key}",
                        f"Nothing could be posted for \u201c{quiz_title(entry.quiz_id)}\u201d (due "
                        f"{format_utc(entry.when)}). It will be retried at the next check. Is the "
                        "bot still an admin of the group?")
            exit_code = 1
        else:
            if outcome.failed:
                logger.warning("%s was only partly posted (%d failed). It is "
                               "recorded as sent; remove it from sent.json to "
                               "post it again.", entry.quiz_id, outcome.failed)
                owner_alert(token, f"partial:{entry.key}",
                            f"\u201c{quiz_title(entry.quiz_id)}\u201d was only partly posted: "
                            f"{outcome.sent} questions went out, {outcome.failed} failed. It is "
                            "recorded as posted.")
                exit_code = 1
            sent_record[entry.key] = {
                "posted_at": stamp(datetime.now(timezone.utc), seconds=True),
                "sent": outcome.sent,
                "failed": outcome.failed,
                "skipped": outcome.skipped,
                "questions": [{"id": qid, "q": text[:60]} for qid, text in outcome.asked],
            }
            quizzes_posted += 1
            trim_sent_questions(sent_record)
            if not save_data(SENT_FILE, sent_record,
                             "Stopping to avoid duplicate posts.", logging.CRITICAL):
                owner_alert(token, "records-not-saved",
                            "The record of posted quizzes could not be saved, so a quiz might be "
                            "posted twice. Check the Actions log.", repeat_hours=1)
                return 1

            if scores is not None:
                add_week_activity(scores, entry.quiz_id, outcome.sent, entry.when, outcome.stats)
                if outcome.board:
                    add_to_scores(scores, outcome.board, entry.when)
                    add_player_topics(scores, outcome.board, entry.quiz_id)
                    add_player_mistakes(scores, outcome.mistakes, outcome.learned, entry.quiz_id)
                    record_personal_bests(scores, outcome.board)
                    update_streaks(scores, outcome.board, entry.when)
                if not save_data(SCORES_FILE, scores,
                                 "This quiz was not added to the weekly and monthly totals."):
                    exit_code = 1

            if stats is not None and outcome.stats:
                record_question_stats(stats, outcome.stats, entry.quiz_id, entry.when)
                if not save_data(STATS_FILE, stats,
                                 "Question statistics for this quiz were not saved."):
                    exit_code = 1

        if index < len(due) and not shutdown_event.is_set():
            logger.info("Waiting %d seconds before the next quiz set...",
                        DELAY_BETWEEN_POLLS)
            shutdown_event.wait(DELAY_BETWEEN_POLLS)

    if (quizzes_posted and not shutdown_event.is_set()
            and not quizzes_left_today(schedule, sent_record, current_time())):
        post_after_quiz_messages(token, chat_id, schedule, current_time())

    if scores is not None and not post_weekly_if_due(token, chat_id, scores, current_time()):
        exit_code = 1
    if scores is not None and not post_monthly_if_due(token, chat_id, scores, current_time()):
        exit_code = 1

    if due or COMMAND_INBOX:
        process_commands(token)         # messages that arrived while a quiz was running

    return exit_code


def load_alerts() -> Dict[str, str]:
    """When each problem was last reported to the owner (alerts.json)."""
    try:
        data = read_json_object(ALERTS_FILE, "alerts.json") or {}
    except RuntimeError:
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def owner_alert(token: str, key: str, text: str, repeat_hours: Optional[float] = None,
                now: Optional[datetime] = None) -> bool:
    """Message the owner about a problem, at most once per `repeat_hours` for the same `key`.

    Never raises: an alert that cannot be sent (no OWNER_CHAT_ID, owner never pressed START) is
    only logged.
    """
    try:
        owner = owner_chat_id()
        if owner is None or not token:
            return False
        moment = now or datetime.now(timezone.utc)
        alerts = load_alerts()
        last = parse_stamp(alerts.get(key))
        gap = timedelta(hours=ALERT_REPEAT_HOURS if repeat_hours is None else repeat_hours)
        if last is not None and moment - last < gap:
            return False
        if not send_text(token, str(owner), "\u26A0\uFE0F " + text[:MAX_MESSAGE_LENGTH]):
            logger.warning("Could not alert the owner (open the bot and press START once, and "
                           "check OWNER_CHAT_ID).")
            return False
        alerts[key] = stamp(moment, seconds=True)
        cutoff = moment - timedelta(days=30)
        alerts = {k: v for k, v in alerts.items() if (parse_stamp(v) or moment) > cutoff}
        save_data(ALERTS_FILE, alerts, "The owner may be told about the same problem again.")
        return True
    except Exception:
        logger.exception("Could not alert the owner.")
        return False


def skip_late_entries(token: str, late: List[ScheduleEntry], sent_record: Dict[str, Any],
                      now: datetime) -> None:
    """Do not post quizzes that are far too late (an outage, a rename): record and report them."""
    lines = []
    for entry in late:
        hours = int((now - entry.when).total_seconds() // 3600)
        logger.warning("Skipping %s scheduled for %s: it is %d hours late (the limit is %d).",
                       entry.quiz_id, format_utc(entry.when), hours, MAX_LATE_HOURS)
        sent_record[entry.key] = {"posted_at": stamp(now, seconds=True), "sent": 0, "failed": 0,
                                  "skipped": 0, "late": True, "questions": []}
        lines.append(f"\u2022 {quiz_title(entry.quiz_id)} (due {format_utc(entry.when)})")
    save_data(SENT_FILE, sent_record, "The late quizzes may be skipped again.", logging.WARNING)
    token_part = hashlib.sha1("|".join(e.key for e in late).encode("utf-8")).hexdigest()[:10]
    owner_alert(token, f"late:{token_part}",
                f"Skipped {len(late)} quiz(zes) that were more than {MAX_LATE_HOURS} hours late:\n"
                + "\n".join(lines)
                + "\n\nTo post one anyway: GitHub > Actions > Quiz Scheduler > Run workflow, and "
                  "type its name.")


def check_schedule_end(token: str, schedule: List[ScheduleEntry], now: datetime) -> None:
    """Warn the owner (once a day) when the schedule is about to run out."""
    upcoming = [entry.when for entry in schedule if entry.when > now]
    if upcoming and max(upcoming) - now >= timedelta(days=SCHEDULE_WARN_DAYS):
        return
    if upcoming:
        days = (max(upcoming) - now).days
        text = (f"Only {days} day(s) of quizzes are left in schedule.json (the last is on "
                f"{format_utc(max(upcoming))}). Add more entries so the daily quizzes continue.")
    else:
        text = "No upcoming quizzes are scheduled. Add entries to schedule.json."
    owner_alert(token, "schedule-end", text, repeat_hours=24, now=now)


COMMAND_SCOPES = ("all_private_chats", "all_group_chats", "all_chat_administrators")

# What a group admin sees after typing "/" in the group. Only admins see this list, so ordinary members
# are not shown commands that do nothing for them. Telegram menu names must be lower case; the bot
# itself accepts /startOpenRank, /startopenrank and /startOpenRank@OpenRankBot alike.
ADMIN_SCOPE = "all_chat_administrators"
ADMIN_COMMANDS: List[Tuple[str, str]] = [
    ("startopenrank", "Start a quiz (admins only)"),
    ("stopopenrank", "Stop the running quiz (admins only)"),
]
PRIVATE_EXTRA: List[Tuple[str, str]] = []   # extra private-chat commands (set by admin_quiz.py)
ADMIN_MENU = True               # show ADMIN_COMMANDS to the admins of the group; False removes that list


def sync_bot_commands(token: str) -> bool:
    """Make sure the bot's command menu shows exactly COMMANDS from responder.py.

    The menu is a Telegram setting that can silently disappear (a bot setting changed, another
    program, a new bot). Checking it at every run costs a few quick calls and repairs it within
    15 minutes. Never raises; a problem here never affects the quizzes.
    """
    if not SYNC_COMMANDS or not commands_enabled():
        return True
    try:
        return _sync_bot_commands(token)
    except Exception:
        logger.exception("Could not check the command menu (quiz posting is not affected).")
        return False


def _sync_bot_commands(token: str) -> bool:
    wanted = list(responder.COMMANDS)
    payload = [{"command": command, "description": description} for command, description in wanted]

    def pairs(items: Any) -> List[Tuple[Any, Any]]:
        return [(item.get("command"), item.get("description"))
                for item in items if isinstance(item, dict)]

    repaired: List[str] = []
    with requests.Session() as session:
        def current(scope: Optional[str]) -> Optional[List[Any]]:
            body: Dict[str, Any] = {} if scope is None else {"scope": {"type": scope}}
            result = call_telegram(session, token, "getMyCommands", body)
            found = result.data.get("result") if result.ok else None
            return found if isinstance(found, list) else None

        have = current(None)
        if have is None:
            logger.warning("Could not read the bot's command menu; leaving it alone.")
            return False
        if pairs(have) != wanted:
            if call_telegram(session, token, "setMyCommands", {"commands": payload}).ok:
                repaired.append("the missing menu" if not have else "the wrong menu")
            else:
                logger.warning("Could not set the bot's command menu.")
                return False
        admin_wanted = list(ADMIN_COMMANDS)
        admin_payload = [{"command": c, "description": d} for c, d in admin_wanted]
        for scope in COMMAND_SCOPES:
            extra = current(scope)
            if scope == ADMIN_SCOPE:                     # the one list that is meant to differ
                if ADMIN_MENU and pairs(extra or []) != admin_wanted:
                    if call_telegram(session, token, "setMyCommands",
                                     {"commands": admin_payload, "scope": {"type": scope}}).ok:
                        logger.info("Set the command menu for group admins (/startopenrank, /stopopenrank).")
                    else:
                        logger.warning("Could not set the command menu for group admins.")
                elif not ADMIN_MENU and extra:
                    call_telegram(session, token, "deleteMyCommands", {"scope": {"type": scope}})
                continue
            # A separate list for one kind of chat hides the main one there: remove it.
            if scope == "all_private_chats" and PRIVATE_EXTRA:   # individuals and channel admins start quizzes here
                private_wanted = wanted + PRIVATE_EXTRA
                if pairs(extra or []) != private_wanted:
                    call_telegram(session, token, "setMyCommands", {
                        "commands": [{"command": c, "description": d} for c, d in private_wanted],
                        "scope": {"type": scope}})
                continue
            if extra and pairs(extra) != wanted:
                if call_telegram(session, token, "deleteMyCommands",
                                 {"scope": {"type": scope}}).ok:
                    repaired.append(f"a different list for {scope.replace('_', ' ')}")
    if repaired:
        logger.warning("The command menu was not as expected; restored: %s.", ", ".join(repaired))
        owner_alert(token, "commands-restored",
                    "The bot's command menu was not what it should be, so I restored it "
                    f"({', '.join(repaired)}). If this keeps happening, something else is "
                    "changing the menu: another program using this bot's token, or a different "
                    "bot that you are editing in BotFather.", repeat_hours=24)
    return True


def quiz_display_name(quiz_id: str) -> str:
    """The name shown to people: 'Synonyms Set 1_ows' -> 'Synonyms Set 1'.

    What follows the last underscore (ows, idm, cmp ...) only decides the speed and is not
    shown. An id that does not follow the 'Name_prefix' pattern is shown as it is.
    """
    return split_quiz_id(quiz_id)[0]


def quiz_list_text() -> str:
    """The /quizlists reply: one line per subject (or per older single quiz file) with its question count."""
    rows = [r for r in quiz_catalog() if not r["error"] and r["questions"] > 0]
    if not rows:
        return "No quizzes are stored yet."
    folders: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        folder = row["id"].rpartition("/")[0]
        if folder and _CHAPTER_STEM.match(row["id"].rpartition("/")[2]):
            folders.setdefault(folder, []).append(row)
        else:
            folders[row["id"]] = [row]                       # an older single file: its own line
    lines = []
    for key, members in folders.items():
        total = sum(r["questions"] for r in members)
        questions = f"{total} question{'' if total == 1 else 's'}"
        if key == members[0]["id"]:
            lines.append(f"\u2022 {quiz_display_name(key)} \u2013 {questions}")
        else:
            chapters = f"{len(members)} chapter{'' if len(members) == 1 else 's'}"
            lines.append(f"\u2022 {' \u203A '.join(key.split('/'))} \u2013 {chapters}, {questions}")
    shown = lines
    while len("\n".join(shown)) + 40 > MAX_MESSAGE_LENGTH and len(shown) > 1:
        shown = shown[:-1]
    extra = f"\n\u2026and {len(lines) - len(shown)} more." if len(shown) < len(lines) else ""
    return "\n".join(shown) + extra


def owner_chat_id() -> Optional[int]:
    raw = os.environ.get("OWNER_CHAT_ID", "").strip()
    return int(raw) if re.fullmatch(r"-?\d{1,20}", raw) else None


def owner_username() -> Optional[str]:
    """The owner's Telegram username (OWNER_USERNAME), used for the direct-chat button."""
    raw = os.environ.get("OWNER_USERNAME", "").strip().lstrip("@")
    return raw if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", raw) else None


def commands_enabled() -> bool:
    off = os.environ.get("DISABLE_COMMANDS", "").strip().lower() in ("1", "true", "yes", "on")
    return not (WEBHOOK_ENABLED or off)


def process_commands(token: str) -> bool:
    """Answer the commands people have sent to the bot. Never raises.

    Reads the waiting messages, replies, then tells Telegram they were handled (so they are
    not delivered again). A problem here is logged but never affects the quizzes.
    """
    if not commands_enabled() or shutdown_event.is_set():
        COMMAND_INBOX.clear()
        return True
    try:
        _process_commands(token)
        return True
    except Exception:
        logger.exception("Could not answer commands (quiz posting is not affected).")
        return False


def _process_commands(token: str) -> None:
    updates: Dict[int, Dict[str, Any]] = {
        u["update_id"]: u for u in COMMAND_INBOX if isinstance(u.get("update_id"), int)}
    COMMAND_INBOX.clear()

    with requests.Session() as session:
        def api(method: str, payload: Dict[str, Any]) -> TelegramResult:
            return call_telegram(session, token, method, payload)

        offset: Optional[int] = None
        for _ in range(MAX_COMMAND_FETCHES):
            payload: Dict[str, Any] = {"timeout": 0, "limit": 100,
                                       "allowed_updates": ALLOWED_UPDATES}
            if offset is not None:
                payload["offset"] = offset
            result = api("getUpdates", payload)
            if not result.ok:
                logger.warning("Could not read commands%s: %s",
                               " (a webhook is set, or something else reads this bot's "
                               "updates)" if result.status == 409 else "",
                               redact(result.description, token))
                break
            batch = result.data.get("result")
            if not isinstance(batch, list) or not batch:
                break
            ids = [u["update_id"] for u in batch
                   if isinstance(u, dict) and isinstance(u.get("update_id"), int)]
            for update in batch:
                if isinstance(update, dict) and isinstance(update.get("update_id"), int):
                    updates[update["update_id"]] = update
            if not ids:
                break
            offset = max(ids) + 1
            if len(batch) < 100:
                break

        todo = [updates[i] for i in sorted(updates) if responder.wanted(updates[i])]
        if todo:
            logger.info("Answering %d command message(s)...", len(todo))
            replier = responder.Responder(api, quiz_list_text, owner_chat_id(),
                                          owner_username=owner_username(), my_stats_text=my_stats_text)
            for update in todo:
                try:
                    replier.handle(update)
                except Exception:
                    logger.exception("Could not answer one command message.")
        if offset is not None:
            # Confirm what was read, otherwise Telegram would deliver it again next run.
            api("getUpdates", {"offset": offset, "limit": 1, "timeout": 0,
                               "allowed_updates": ALLOWED_UPDATES})


def quiz_catalog(now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Every quiz file with its topic, question count, timer and schedule status."""
    now = now or datetime.now(timezone.utc)
    try:
        schedule = load_schedule()
    except RuntimeError:
        schedule = []
    upcoming: Dict[str, int] = {}
    for entry in schedule:
        if entry.when > now:
            upcoming[entry.quiz_id] = upcoming.get(entry.quiz_id, 0) + 1

    rows: List[Dict[str, Any]] = []
    for quiz_id in quiz_ids():
        valid, invalid, error = inspect_quiz(quiz_id)
        rows.append({
            "id": quiz_id,
            "topic": SUBJECT_BY_PREFIX.get(quiz_prefix(quiz_id), "General"),
            "questions": valid,
            "invalid": invalid,
            "timer": quiz_timer(quiz_id),
            "upcoming": upcoming.get(quiz_id, 0),
            "error": error,
        })
    return rows


def format_quiz_list(rows: List[Dict[str, Any]]) -> str:
    if not rows:
        return "No quizzes found in the quizzes/ folder."
    lines = ["Available quizzes", ""]
    width = max(len(row["topic"]) for row in rows)
    for row in rows:
        timer = f"{row['timer']} s" if row["timer"] else "no timer"
        status = (f"{row['upcoming']} scheduled" if row["upcoming"] else "not scheduled")
        if row["error"]:
            detail = f"PROBLEM: {row['error']}"
        else:
            detail = f"{row['questions']:>5} questions | {timer:>8} | {status}"
            if row["invalid"]:
                detail += f" | {row['invalid']} invalid"
        lines.append(f"{row['id']:<10} {row['topic']:<{width}}  {detail}")
    return "\n".join(lines)


def run_list() -> int:
    print(format_quiz_list(quiz_catalog()))
    return 0


def _id_forms(quiz_id: str) -> List[str]:
    """How an id can appear inside a JSON file: as typed, or with \\uXXXX escapes."""
    forms = [json.dumps(quiz_id, ensure_ascii=False)[1:-1], json.dumps(quiz_id)[1:-1]]
    return list(dict.fromkeys(forms))


def _replace_quiz_field(text: str, old: str, new: str) -> Tuple[str, int]:
    """Change "quiz": "old" into "quiz": "new" (schedule.json, stats.json)."""
    total = 0
    new_form = json.dumps(new, ensure_ascii=False)[1:-1]
    for form in _id_forms(old):
        pattern = re.compile(r'("quiz"\s*:\s*")' + re.escape(form) + '(")')
        text, count = pattern.subn(lambda m: m.group(1) + new_form + m.group(2), text)
        total += count
    return text, total


def _replace_sent_keys(text: str, old: str, new: str) -> Tuple[str, int]:
    """Change the keys "old@2026-10-19T06:30Z" in sent.json."""
    total = 0
    new_form = json.dumps(new, ensure_ascii=False)[1:-1]
    for form in _id_forms(old):
        marker = '"' + form + "@"
        total += text.count(marker)
        text = text.replace(marker, '"' + new_form + "@")
    return text, total


def _write_text_atomic(path: Path, text: str) -> None:
    descriptor, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def rename_quiz(old_id: str, new_id: str, apply: bool = True) -> List[str]:
    """Rename a quiz everywhere at once: the file, schedule.json, sent.json and stats.json.

    If the file already has the new name (it was renamed by hand), only the references are
    updated. Nothing is changed if any check fails. Returns a description of what was done.
    """
    for label, quiz_id in (("old", old_id), ("new", new_id)):
        if not valid_quiz_id(quiz_id):
            raise ValueError(f"the {label} name {quiz_id!r} is not a valid quiz name "
                             "(use the file name without .json)")
    if old_id == new_id:
        raise ValueError("the old and the new name are the same")
    old_path, new_path = QUIZ_DIR / f"{old_id}.json", QUIZ_DIR / f"{new_id}.json"
    existing = quiz_ids()
    clash = [name for name in existing
             if name.casefold() == new_id.casefold() and name not in (old_id, new_id)]
    if clash:
        raise ValueError(f"a quiz file named {clash[0]!r} already exists (names that differ only "
                         "by upper/lower case count as the same file)")
    if old_path.exists() and new_path.exists():
        raise ValueError(f"quizzes/{new_path.name} already exists; choose another new name")
    if old_path.exists():
        move_file = True
    elif new_path.exists():
        move_file = False
    else:
        hint = similar_quiz_ids(old_id)
        raise ValueError(f"there is no quizzes/{old_path.name}"
                         + (f" (similar: {', '.join(hint)})" if hint else "")
                         + f" and no quizzes/{new_path.name}")

    if move_file:
        lines = [f"Rename quizzes/{old_path.name} -> quizzes/{new_path.name}"]
    else:
        lines = [f"Keep quizzes/{new_path.name} (it already has the new name)"]
    originals: Dict[Path, str] = {}
    updated: Dict[Path, str] = {}
    for path, kind in ((SCHEDULE_FILE, "quiz"), (SENT_FILE, "sent"), (STATS_FILE, "quiz")):
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        new_text, count = (_replace_sent_keys if kind == "sent" else _replace_quiz_field)(
            text, old_id, new_id)
        if count:
            try:
                parsed = json.loads(new_text)
            except ValueError as exc:
                raise ValueError(
                    f"{path.name} would become invalid ({exc}); nothing changed") from exc
            if path == SCHEDULE_FILE and any(
                    isinstance(item, dict) and item.get("quiz") == old_id for item in parsed):
                raise ValueError("schedule.json still refers to the old name; nothing changed")
            originals[path], updated[path] = text, new_text
        lines.append(f"{path.name}: {count} reference(s) {'changed' if apply else 'would change'}")
    if not apply:
        return ["Preview only (nothing was changed):", *lines]

    moved = False
    try:
        for path, new_text in updated.items():
            _write_text_atomic(path, new_text)
        if move_file:
            os.replace(old_path, new_path)
            moved = True
    except OSError as exc:
        for path, text in originals.items():
            try:
                _write_text_atomic(path, text)
            except OSError:
                pass
        if moved and new_path.exists() and not old_path.exists():
            os.replace(new_path, old_path)
        raise ValueError(f"the rename failed and was undone: {exc}") from exc
    return lines


def run_rename(old_id: str, new_id: str, dry_run: bool) -> int:
    try:
        for line in rename_quiz(old_id, new_id, apply=not dry_run):
            logger.info("%s", line)
    except ValueError as exc:
        logger.error("%s", exc)
        return 2
    return 0


def run_weekly_preview(token: str, chat_id: str, dry_run: bool) -> int:
    try:
        scores = load_scores()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 2

    now = datetime.now(timezone.utc)
    start = week_start_for(now)
    users = week_users(scores, start)
    if not users:
        logger.info("Nobody has scored yet this week; nothing to post.")
        return 0

    text = build_weekly_message(start, users, now, scores.get("streaks"),
                                week_users(scores, start - timedelta(days=7)),
                                week_activity(scores, start),
                                week_activity(scores, start - timedelta(days=7)),
                                count_new_players(scores, start),
                                member_figures(scores, now))
    if dry_run:
        logger.info("Weekly leaderboard preview:\n%s", text)
        return 0
    if send_text(token, chat_id, text):
        logger.info("SUCCESS: this week's standings were posted.")
        return 0
    logger.error("The standings could not be posted.")
    return 1


def run_monthly_preview(token: str, chat_id: str, dry_run: bool) -> int:
    try:
        scores = load_scores()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 2

    now = datetime.now(timezone.utc)
    start = month_start_for(now)
    users = month_users(scores, start)
    if not users:
        logger.info("Nobody has scored yet this month; nothing to post.")
        return 0

    text = build_monthly_message(start, users, now, scores.get("streaks"))
    if dry_run:
        logger.info("Monthly leaderboard preview:\n%s", text)
        return 0
    if send_text(token, chat_id, text):
        logger.info("SUCCESS: this month's standings were posted.")
        return 0
    logger.error("The standings could not be posted.")
    return 1


def run_manual(quiz_id: str, token: str, chat_id: str, dry_run: bool, intro: Optional[str]) -> int:
    quiz_id = quiz_id.strip()
    if quiz_id.lower() == "weekly":
        return run_weekly_preview(token, chat_id, dry_run)
    if quiz_id.lower() == "monthly":
        return run_monthly_preview(token, chat_id, dry_run)

    try:
        questions = load_quiz(quiz_id)
    except ValueError as exc:
        logger.error("%s", exc)
        return 2

    if dry_run:
        valid, skipped = filter_valid(questions)
        logger.info("%s: %d valid question(s), %d invalid.", quiz_id, len(valid), skipped)
        return 0 if valid and not skipped else 1

    logger.info("Manual run: posting %s now (schedule, sent record, weekly scores and "
                "question statistics are unchanged). Using 10s timer for this manual run.",
                quiz_id)
    now = datetime.now(timezone.utc)
    manual_entry = ScheduleEntry(
        when=now,
        quiz_id=quiz_id,
        key=f"{quiz_id}@manual",
        pick=None,
        strategy="",
        timer=10,
        no_repeat_days=None,
        intro=intro,
    )
    outcome = run_quiz(questions, token, chat_id, quiz_id, entry=manual_entry, manual_intro=intro)
    log_outcome(quiz_id, outcome)
    return 0 if outcome.sent > 0 and outcome.failed == 0 else 1

# --------------------------------------------------------------------------- #
# Webhook server (minimal, opt-in)
# --------------------------------------------------------------------------- #

class WebhookHandler(BaseHTTPRequestHandler):
    def _reply(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:
        if WEBHOOK_SECRET:
            # Telegram's own header for setWebhook(secret_token=...) is accepted too.
            secret = (self.headers.get("X-Webhook-Secret")
                      or self.headers.get("X-Telegram-Bot-Api-Secret-Token") or "")
            if not hmac.compare_digest(secret.encode("utf-8"), WEBHOOK_SECRET.encode("utf-8")):
                self._reply(403)
                return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._reply(400)
            return
        if length < 0:
            self._reply(400)
            return
        if length > MAX_WEBHOOK_BODY:
            self._reply(413)
            return
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            payload = {}
        # We expect a Telegram update such as {"update_id": 1, "poll_answer": {...}}
        poll_answer = payload.get("poll_answer") if isinstance(payload, dict) else None
        if isinstance(poll_answer, dict):
            WEBHOOK_UPDATES.put(poll_answer)
        self._reply(200)


def run_webhook_server() -> HTTPServer:
    server = HTTPServer(("", WEBHOOK_PORT), WebhookHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Webhook server listening on port %d", WEBHOOK_PORT)
    return server

# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def run_post_info(token: str, chat_id: str, dry_run: bool) -> int:
    """Manual run: post (or with --dry-run, print) tomorrow's schedule and the quiz list."""
    try:
        schedule = load_schedule()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 2
    now = datetime.now(timezone.utc)
    if dry_run:
        print(build_next_day_message(schedule, now))
        print()
        print(build_quiz_list_message())
        return 0
    return 0 if post_after_quiz_messages(token, chat_id, schedule, now) else 1


def parse_args(argv: Any = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Post scheduled Telegram Quiz Polls."
    )
    parser.add_argument("--quiz", metavar="ID",
                        help="post this quiz set now, ignoring the schedule (e.g. ows001)")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate files and show what would happen; send nothing")
    parser.add_argument("--list", action="store_true",
                        help="show the available quizzes and exit")
    parser.add_argument("--rename", nargs=2, metavar=("OLD", "NEW"),
                        help="rename a quiz everywhere (file, schedule.json, sent.json, "
                             "stats.json); with --dry-run only show what would change")
    parser.add_argument("--post-info", action="store_true",
                        help="post only tomorrow's schedule and the quiz list now (no quiz); "
                             "with --dry-run just print them")
    parser.add_argument("--test-chat", action="store_true",
                        help="with --quiz or --post-info: post to the chat in TEST_CHAT_ID "
                             "instead of the group")
    parser.add_argument("--intro", metavar="TEXT",
                        help="show this intro when running a manual quiz")
    return parser.parse_args(argv)


def handle_signal(signum, frame):
    logger.warning("Received signal %s: shutting down...", signum)
    shutdown_event.set()


def main(argv: Any = None) -> int:
    setup_logging()
    args = parse_args(argv)

    # Install signal handlers for graceful shutdown
    signal.signal(signal.SIGINT, handle_signal)
    try:
        signal.signal(signal.SIGTERM, handle_signal)
    except Exception:
        # Windows may not have SIGTERM
        pass

    if args.list:
        return run_list()
    if args.post_info and args.dry_run:
        return run_post_info("", "", True)
    if args.rename:
        return run_rename(args.rename[0], args.rename[1], args.dry_run)

    token = chat_id = ""
    if not args.dry_run:
        try:
            token, chat_id = get_config()
        except RuntimeError as exc:
            logger.error("%s", exc)
            return 2
    if args.test_chat:
        if not args.quiz and not args.post_info:
            logger.error("--test-chat only works together with --quiz or --post-info.")
            return 2
        raw_test_chat = os.environ.get("TEST_CHAT_ID", "").strip()
        if not raw_test_chat:
            logger.error("TEST_CHAT_ID is not set. Add it as a repository secret first.")
            return 2
        try:
            chat_id = validate_chat_id(raw_test_chat)
        except (ValueError, RuntimeError) as exc:
            logger.error("TEST_CHAT_ID: %s", exc)
            return 2
        logger.warning("TEST CHAT: posting to the test chat, not to the real group.")

    # Optionally start webhook server
    webhook_server = None
    if WEBHOOK_ENABLED:
        webhook_server = run_webhook_server()

    try:
        if args.post_info:
            return run_post_info(token, chat_id, False)
        if args.quiz:
            return run_manual(args.quiz, token, chat_id, args.dry_run, args.intro)
        return run_scheduled(token, chat_id, args.dry_run)
    except RuntimeError as exc:
        logger.error("%s", exc)
        if not args.quiz and not args.dry_run:
            error_key = hashlib.sha1(str(exc).encode("utf-8")).hexdigest()[:10]
            owner_alert(token, f"run-error:{error_key}",
                        f"The quiz check stopped with an error, so nothing will be posted until "
                        f"it is fixed: {exc}")
        return 2
    finally:
        if webhook_server:
            webhook_server.shutdown()
            webhook_server.server_close()


if __name__ == "__main__":
    sys.exit(main())
