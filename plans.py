"""Who may use the bot, how much, and the daily 7:59 reminder.

limits.json         settings you edit; the bot only reads it
subscriptions.json  one row per private chat, group or channel. The bot only ADDS rows; you edit them
usage.json          today's counts and the day of the last reminder; written by the bot
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import open_quiz
import quiz_bot as qb

logger = logging.getLogger("admin_quiz")

LIMITS_NAME, SUBSCRIPTIONS_NAME, USAGE_NAME = "limits.json", "subscriptions.json", "usage.json"
HIDDEN = "hidden:"                      # in front of an id that is stored unreadably
REMINDER_CATCH_UP_MINUTES = 45          # the bot was restarting at 07:59: still send it, up to this late
DEFAULT_REMINDER = ("\U0001F4DA Practise 10,000+ questions with this quiz bot and keep your streak alive!\n"
                    "\u25B6\uFE0F Tap /startOpenRank to begin.")
DEFAULTS: Dict[str, Any] = {
    "free_days": 7,
    "block_after_free_period": True,
    "readable_ids": False,
    "reminder_time": "07:59",
    "reminder_text": DEFAULT_REMINDER,
    "private": {"questions_per_day": 1000, "quizzes_per_day": 1000},
    "group": {"min_members": 1, "max_members": 100000, "questions_per_day": 1000, "quizzes_per_day": 1000},
    "channel": {"min_members": 1, "max_members": 100000, "questions_per_day": 1000, "quizzes_per_day": 1000},
}


def kind_of(chat_type: Any) -> str:
    """Telegram's chat type as one of: private, group, channel."""
    return chat_type if chat_type in ("private", "channel") else "group"


def _whole(value: Any, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else default


class Plans:
    def __init__(self, api: Callable[[str, Dict[str, Any]], Any], home_id: int, owner: Optional[int] = None,
                 token: str = "", now: Optional[Callable[[], datetime]] = None,
                 folder: Optional[Path] = None) -> None:
        self.api, self.home_id, self.owner, self.token = api, home_id, owner, token
        self.now = now or (lambda: datetime.now(timezone.utc))
        folder = folder or qb.SCORES_FILE.parent
        self.limits_file = folder / LIMITS_NAME
        self.subscriptions_file = folder / SUBSCRIPTIONS_NAME
        self.usage_file = folder / USAGE_NAME

    # ----- files ---------------------------------------------------------------- #
    def _read(self, path: Path) -> Optional[Dict[str, Any]]:
        """The file as a dict ({} if missing). None if it is broken: then it is never overwritten."""
        try:
            return qb.read_json_object(path, path.name) or {}
        except RuntimeError as exc:
            logger.error("%s", exc)
            self._alert(f"broken:{path.name}", f"{path.name} is not valid JSON. Please fix it: {exc}")
            return None

    def _alert(self, key: str, text: str) -> None:
        if self.token:
            qb.owner_alert(self.token, key, text)

    def limits(self) -> Dict[str, Any]:
        found = self._read(self.limits_file) or {}
        result: Dict[str, Any] = {}
        for name, default in DEFAULTS.items():
            value = found.get(name)
            if isinstance(default, dict):
                value = value if isinstance(value, dict) else {}
                result[name] = {key: _whole(value.get(key), number) for key, number in default.items()}
            elif name == "free_days":
                result[name] = _whole(value, default)
            else:
                result[name] = value if isinstance(value, type(default)) else default
        return result

    def today(self) -> date:
        return self.now().astimezone(qb.LOCAL_TZ).date()

    # ----- the list of chats ---------------------------------------------------- #
    @staticmethod
    def chat_id_of(key: str, row: Any) -> Optional[int]:
        """The Telegram id in one row: a plain number, or "hidden:..." (only this bot can read it)."""
        try:
            value = str(row["id"])
            if value.startswith(HIDDEN):
                return int(open_quiz._scramble(bytes.fromhex(value[len(HIDDEN):]), key))
            return int(value)
        except (KeyError, TypeError, ValueError):
            return None

    def _find(self, rows: Dict[str, Any], chat_id: int) -> Tuple[str, Optional[Dict[str, Any]]]:
        key = open_quiz.folder_of(chat_id).name
        if isinstance(rows.get(key), dict):
            return key, rows[key]
        for other, row in rows.items():                       # a row you added by hand with a plain id
            if isinstance(row, dict) and str(row.get("id")) == str(chat_id):
                return other, row
        return key, None

    def register(self, chat_id: int, chat_type: Any, name: str = "") -> Optional[Dict[str, Any]]:
        """The row of this chat; a new chat gets one with its free period. None: the file is broken."""
        rows = self._read(self.subscriptions_file)
        if rows is None:
            return None
        key, row = self._find(rows, chat_id)
        if row is not None:
            return row
        limits = self.limits()
        kind = kind_of(chat_type)
        start = self.today()
        never_ends = chat_id in (self.home_id, self.owner)
        row = {
            "id": chat_id if limits["readable_ids"] else HIDDEN + open_quiz._scramble(str(chat_id).encode(), key).hex(),
            "type": kind,
            "name": str(name or "")[:80],
            "start": start.isoformat(),
            "end": None if never_ends else (start + timedelta(days=max(1, limits["free_days"]) - 1)).isoformat(),
            "questions_per_day": limits[kind]["questions_per_day"],
            "quizzes_per_day": limits[kind]["quizzes_per_day"],
        }
        rows[key] = row
        qb.save_data(self.subscriptions_file, rows, "A new chat was not added to the list.")
        return row

    def note(self, update: Dict[str, Any]) -> None:
        """Add the chat this update comes from, if it is new."""
        message = update.get("message") or update.get("channel_post")
        member = update.get("my_chat_member")
        if isinstance(member, dict):
            if (member.get("new_chat_member") or {}).get("status") not in ("member", "administrator"):
                return
            chat = member.get("chat")
        elif isinstance(message, dict):
            if message.get("is_automatic_forward"):
                return
            chat = message.get("chat")
        else:
            return
        if not isinstance(chat, dict) or not isinstance(chat.get("id"), int):
            return
        name = chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
        public = chat.get("type") != "private" or self.limits()["readable_ids"]
        if chat.get("username") and public:     # a person's @username would identify them in a public repository
            name = f"{name} (@{chat['username']})".strip()
        self.register(chat["id"], chat.get("type"), name)

    def known(self, chat_id: int) -> bool:
        rows = self._read(self.subscriptions_file)
        return rows is None or self._find(rows, chat_id)[1] is not None

    def chat_ids(self) -> List[int]:
        rows = self._read(self.subscriptions_file) or {}
        found = (self.chat_id_of(key, row) for key, row in rows.items())
        return list(dict.fromkeys(chat_id for chat_id in found if chat_id is not None))

    # ----- may this quiz start? ------------------------------------------------- #
    def refusal(self, chat_id: int, chat_type: Any, name: str = "", questions: int = 0) -> Optional[str]:
        """Why a quiz may not start in this chat (None: it may). questions=0: only opening the menu."""
        row = self.register(chat_id, chat_type, name)
        if row is None:
            return None                                       # a broken list must not stop every quiz
        limits = self.limits()
        kind = kind_of(chat_type)
        today = self.today()
        key = self._find(self._read(self.subscriptions_file) or {}, chat_id)[0]   # the row's name in the file
        contact = f"To continue, send me in a private chat: /contact plan {key}"
        try:
            start = date.fromisoformat(row["start"]) if row.get("start") else None
            end = date.fromisoformat(row["end"]) if row.get("end") else None
        except (TypeError, ValueError):
            start = end = None
            self._alert(f"bad-date:{chat_id}", f"A date in {SUBSCRIPTIONS_NAME} for \u201c{row.get('name')}\u201d "
                                               "is not in the form YYYY-MM-DD, so it is not being enforced.")
        if start and today < start:
            return f"\u26D4 Quizzes for this chat start on {start.isoformat()}."
        if end and today > end and limits["block_after_free_period"]:
            return f"\u26D4 The free period or plan for this chat ended on {end.isoformat()}.\n{contact}"

        if kind != "private":
            lowest = _whole(row.get("min_members"), limits[kind]["min_members"])
            highest = _whole(row.get("max_members"), limits[kind]["max_members"])
            count = qb.fetch_member_count(self.api, str(chat_id))
            if count is not None and not lowest <= count <= highest:
                return (f"\u26D4 This bot works in a {kind} with {lowest:,} to {highest:,} members. "
                        f"This one has {count:,}.")

        used = self.used(chat_id)
        most = _whole(row.get("questions_per_day"), limits[kind]["questions_per_day"])
        quizzes = _whole(row.get("quizzes_per_day"), limits[kind]["quizzes_per_day"])
        if used["quizzes"] >= quizzes:
            return f"\u26D4 Daily limit reached: {quizzes:,} quizzes. It resets at midnight IST.\n{contact}"
        left = max(0, most - used["questions"])
        if left == 0 or questions > left:
            return (f"\u26D4 Daily limit: {left:,} of {most:,} questions left today. "
                    f"It resets at midnight IST.\n{contact}")
        return None

    # ----- today's counts ------------------------------------------------------- #
    def _usage(self) -> Dict[str, Any]:
        data = self._read(self.usage_file) or {}
        today = self.today().isoformat()
        if data.get("date") != today or not isinstance(data.get("chats"), dict):
            data = {"date": today, "chats": {}, "reminded_on": data.get("reminded_on")}
        return data

    def used(self, chat_id: int) -> Dict[str, int]:
        entry = self._usage()["chats"].get(open_quiz.folder_of(chat_id).name) or {}
        return {"questions": qb.count_of(entry, "questions"), "quizzes": qb.count_of(entry, "quizzes")}

    def _add(self, chat_id: int, questions: int, quizzes: int) -> str:
        data = self._usage()
        key = open_quiz.folder_of(chat_id).name
        entry = data["chats"].get(key) or {}
        data["chats"][key] = {"questions": max(0, qb.count_of(entry, "questions") + questions),
                              "quizzes": max(0, qb.count_of(entry, "quizzes") + quizzes)}
        qb.save_data(self.usage_file, data, "Today's count was not saved.")
        return data["date"]

    def reserve(self, chat_id: int, questions: int) -> str:
        """Count a quiz as it starts. Returns the day it was counted on."""
        return self._add(chat_id, questions, 1)

    def settle(self, chat_id: int, day: str, reserved: int, sent: int) -> None:
        """Give back the questions that were never posted."""
        if day == self.today().isoformat() and sent < reserved:
            self._add(chat_id, sent - reserved, -1 if sent == 0 else 0)

    # ----- the daily reminder --------------------------------------------------- #
    def reminder_due(self) -> bool:
        limits = self.limits()
        text = str(limits["reminder_time"]).strip()
        if text.lower() in ("", "off"):
            return False
        try:
            clock = datetime.strptime(text, "%H:%M").time()
        except ValueError:
            clock = datetime.strptime(DEFAULTS["reminder_time"], "%H:%M").time()
        local = self.now().astimezone(qb.LOCAL_TZ)
        at = datetime.combine(local.date(), clock, tzinfo=qb.LOCAL_TZ)
        if not at <= local < at + timedelta(minutes=REMINDER_CATCH_UP_MINUTES):
            return False
        return self._usage().get("reminded_on") != local.date().isoformat()

    def mark_reminded(self) -> None:
        data = self._usage()
        data["reminded_on"] = data["date"]
        qb.save_data(self.usage_file, data, "The reminder day was not saved.")

    def reminder_text(self) -> str:
        return self.limits()["reminder_text"].strip() or DEFAULT_REMINDER

