#!/usr/bin/env python3
"""The bot's daily timetable (India time, standard library only).

Three things happen in the group every day, all of them settings you can change:

    08:00 and 20:00   a live quiz: 10 questions, 15 seconds each, scored for the leaderboards ("quiz")
    10:00             a practice set: 10 questions posted at once, no timer, not scored ("practice")

The repository variables DAILY_QUIZ_TIMES (default "08:00,20:00") and DAILY_PRACTICE_TIME (default "10:00") change
the times; "off" switches that part off.  This module only decides WHAT is due WHEN; admin_quiz.py posts it.
"""

import logging
import os
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

import bot_hours as sched

logger = logging.getLogger("quiz_bot")

IST = timezone(timedelta(hours=5, minutes=30))
TZ_NAME = "IST"

DAILY_QUESTIONS = 10             # questions in every live quiz
DAILY_TIMER = 15                 # seconds per question in a live quiz
PRACTICE_QUESTIONS = 10          # questions in the practice set
GRACE_MINUTES = 45               # a slot is still run when the bot was busy or restarting, up to this late
MIN_QUESTIONS = 10               # a quiz with fewer questions than this is never picked
RECENT_QUIZZES = 6               # how many of the latest picks are skipped when choosing the next one
OFF_WORDS = {"off", "none", "no", "false", "0", "disabled", "disable"}

QUIZ = "quiz"
PRACTICE = "practice"


@dataclass(frozen=True)
class Slot:
    kind: str                    # QUIZ or PRACTICE
    hour: int
    minute: int

    def key(self, day: date) -> str:
        """What is stored once the slot of that day has been dealt with: '2026-12-22@08:00'."""
        return f"{day.isoformat()}@{self.hour:02d}:{self.minute:02d}"

    def at(self, day: date) -> datetime:
        return datetime(day.year, day.month, day.day, self.hour, self.minute, tzinfo=IST)

    @property
    def clock(self) -> str:
        return f"{self.hour % 12 or 12}:{self.minute:02d} {'AM' if self.hour < 12 else 'PM'}"

    @property
    def emoji(self) -> str:
        if self.kind == PRACTICE:
            return "\U0001F4DD"                                    # memo
        return "\U0001F305" if self.hour < 12 else ("\u2600\uFE0F" if self.hour < 17 else "\U0001F319")

    @property
    def what(self) -> str:
        if self.kind == PRACTICE:
            return f"{PRACTICE_QUESTIONS}-question practice set, answer any time"
        return f"{DAILY_QUESTIONS}-question quiz, {DAILY_TIMER} seconds each"


@dataclass(frozen=True)
class Config:
    slots: Tuple[Slot, ...] = ()

    @property
    def enabled(self) -> bool:
        return bool(self.slots)

    def of_kind(self, kind: str) -> Tuple[Slot, ...]:
        return tuple(slot for slot in self.slots if slot.kind == kind)


def _times(raw: str, default: str, name: str) -> List[Tuple[int, int]]:
    text = (raw or "").strip()
    if not text:
        text = default
    if text.lower() in OFF_WORDS:
        return []
    try:
        return sched.parse_times(text)
    except sched.ScheduleError as exc:
        logger.warning("%s: %s Using %s.", name, exc, default)
        return sched.parse_times(default)


def load_config(environ: Optional[Mapping[str, str]] = None) -> Config:
    env = os.environ if environ is None else environ
    quiz_times = _times(env.get("DAILY_QUIZ_TIMES", ""), "08:00,20:00", "DAILY_QUIZ_TIMES")
    practice_times = _times(env.get("DAILY_PRACTICE_TIME", ""), "10:00", "DAILY_PRACTICE_TIME")
    slots = [Slot(QUIZ, h, m) for h, m in quiz_times] + [Slot(PRACTICE, h, m) for h, m in practice_times[:1]]
    slots.sort(key=lambda slot: (slot.hour, slot.minute))
    return Config(tuple(slots))


def local(moment: datetime) -> datetime:
    return moment.astimezone(IST)


def today(moment: datetime) -> date:
    return local(moment).date()


def window_slots(config: Config, now: datetime, grace_minutes: int = GRACE_MINUTES) -> List[Tuple[Slot, date]]:
    """Slots whose time has come and is not more than `grace_minutes` ago (done or not)."""
    here = local(now)
    found: List[Tuple[Slot, date]] = []
    for day in (here.date() - timedelta(days=1), here.date()):
        for slot in config.slots:
            start = slot.at(day)
            if start <= here < start + timedelta(minutes=grace_minutes):
                found.append((slot, day))
    return sorted(found, key=lambda item: item[0].at(item[1]))


def open_keys(config: Config, now: datetime) -> List[str]:
    """The keys of the slots that could run now: marked done so that switching a group on starts nothing at once."""
    return [slot.key(day) for slot, day in window_slots(config, now)]


def due_slots(config: Config, now: datetime, done: Collection[str],
              grace_minutes: int = GRACE_MINUTES) -> List[Tuple[Slot, date]]:
    return [(slot, day) for slot, day in window_slots(config, now, grace_minutes) if slot.key(day) not in done]


def next_slot(config: Config, now: datetime, kind: Optional[str] = None) -> Optional[Tuple[Slot, datetime]]:
    """The next slot that starts after `now` (of one kind, if given) and when it starts."""
    here = local(now)
    best: Optional[Tuple[Slot, datetime]] = None
    for offset in range(0, 3):
        day = here.date() + timedelta(days=offset)
        for slot in config.slots:
            if kind is not None and slot.kind != kind:
                continue
            start = slot.at(day)
            if start > here and (best is None or start < best[1]):
                best = (slot, start)
    return best


def when_text(start: datetime, now: datetime) -> str:
    days = (local(start).date() - today(now)).days
    word = "today" if days == 0 else ("tomorrow" if days == 1 else f"{local(start):%A}")
    clock = f"{local(start).hour % 12 or 12}:{local(start).minute:02d} {'AM' if local(start).hour < 12 else 'PM'}"
    return f"{word} at {clock} {TZ_NAME}"


def next_text(config: Config, now: datetime, kind: Optional[str] = QUIZ) -> str:
    """'Next quiz: tomorrow at 8:00 AM IST', or '' when nothing is scheduled."""
    upcoming = next_slot(config, now, kind)
    if upcoming is None:
        return ""
    slot, start = upcoming
    label = "practice set" if slot.kind == PRACTICE else "quiz"
    return f"Next {label}: {when_text(start, now)}"


def weekly_post_clock() -> str:
    """When the weekly leaderboard is posted ('7:00 PM'): WEEKLY_POST_HOURS_BEFORE_RESET before the Sunday reset."""
    import quiz_bot as qb                                  # imported here: this module stays light for its own tests
    minutes = (qb.WEEK_RESET_HOUR * 60 + qb.WEEK_RESET_MINUTE - qb.WEEKLY_POST_HOURS_BEFORE_RESET * 60) % (24 * 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def schedule_text(config: Config) -> str:
    """The message pinned in the group."""
    if not config.enabled:
        return ""
    lines = [f"\U0001F4C5 Daily schedule ({TZ_NAME})", ""]
    lines += [f"{slot.emoji} {slot.clock} \u2013 {slot.what}" for slot in config.slots]
    lines += ["", f"\U0001F3C6 Weekly leaderboard every Sunday at {weekly_post_clock()}",
              "\U0001F525 Play every day to build a streak",
              "\U0001F4CA /mystats in a private chat with me shows your progress",
              "\U0001F6E0 Admins: /startOpenRank starts a quiz any time and switches these daily quizzes on or off"]
    return "\n".join(lines)


def start_lines(config: Config) -> str:
    """The timetable as shown in the /start reply (no title line of its own beyond 'Every day')."""
    if not config.enabled:
        return ""
    return "\n".join([f"\U0001F4C5 Every day ({TZ_NAME}):"]
                     + [f"{slot.emoji} {slot.clock} \u2013 {slot.what}" for slot in config.slots])


def eligible_rows(rows: Sequence[Dict[str, Any]], combined_number: int = 0,
                  min_questions: int = MIN_QUESTIONS) -> List[Dict[str, Any]]:
    """One row per subject: its 'all chapters combined' quiz (or an older single-file quiz)."""
    return [row for row in rows
            if (row.get("number") in (combined_number, None)) and int(row.get("questions") or 0) >= min_questions]


def pick_row(rows: Sequence[Dict[str, Any]], recent: Sequence[str], rng: Optional[random.Random] = None,
             combined_number: int = 0) -> Optional[Dict[str, Any]]:
    """Any subject at random, but not one of the latest picks (unless there is nothing else)."""
    rng = rng or random.Random()
    pool = eligible_rows(rows, combined_number)
    if not pool:
        return None
    avoid = set(recent[-RECENT_QUIZZES:])
    fresh = [row for row in pool if row["id"] not in avoid]
    if not fresh:                                       # fewer subjects than the memory: start over
        avoid = set(recent[-1:])
        fresh = [row for row in pool if row["id"] not in avoid] or pool
    return rng.choice(fresh)
