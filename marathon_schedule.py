#!/usr/bin/env python3
"""When does a marathon session start? (India time, standard library only.)

The marathon no longer has to run non-stop. Set the repository variable MARATHON_START_TIMES to
the India-time clock times at which a session should start, for example ``08:00``. Each session
plays MARATHON_QUIZZES_PER_SESSION quizzes in a row (by default ``all``: one quiz of every subject,
a full round) and then stops until the next start time. The place in the rotation
(marathon_state.json) carries on from session to session.

A full round takes almost six hours and GitHub stops a job after six, so a session that is not
finished when a run's time is nearly up continues in a follow-up run straight away: the run saves
how many quizzes are left ("session_left" in marathon_state.json) and starts the next run.

Settings (environment / repository variables):

    MARATHON_START_TIMES          "HH:MM,HH:MM,..." in IST (24-hour clock). Default "08:00" (once a day).
                                  The word "continuous" brings back the old non-stop marathon.
    MARATHON_QUIZZES_PER_SESSION  Quizzes played per session: a number (1-50) or "all" = one quiz of
                                  every subject (a full round). Default "all".
    MARATHON_START_GRACE_MINUTES  How late a session may still start if GitHub is slow to wake the
                                  workflow (5-720). Later than that, the session is skipped.
                                  Default 90.

How it works on GitHub: the workflow wakes every 15 minutes and runs ``--check``. If a start time
has passed (within the grace period) and its session was not started yet, the slot is written to
marathon_state.json under "sessions" (so it can never start twice) and the workflow plays the
session. Otherwise the run ends in a few seconds.

Usage:
    python marathon_schedule.py --check              decide, claim the slot, write GitHub outputs
    python marathon_schedule.py --check --manual     a person pressed "Run workflow": always due,
                                                     no slot is claimed
    python marathon_schedule.py --pending            write pending=true/false: is part of a session
                                                     still to be played (the workflow then continues)
    python marathon_schedule.py --next               print the upcoming start times
    python marathon_schedule.py --in-window          write inside=true/false: is it now within the
                                                     daily hours of the admin quiz bot
                                                     (ADMIN_BOT_HOURS, India time; see admin_quiz.py)
"""

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))
IST_NAME = "IST"

STATE_FILE = Path(__file__).resolve().parent / "marathon_state.json"

DEFAULT_START_TIMES = "08:00"
DEFAULT_QUIZZES_PER_SESSION = "all"
RESUME_WINDOW_MINUTES = 90       # an unfinished session is continued only this soon after its last quiz
DEFAULT_GRACE_MINUTES = 90
KEEP_SESSION_DAYS = 10
CONTINUOUS_WORDS = ("continuous", "continuously", "always", "nonstop", "non-stop")


class ScheduleError(ValueError):
    """The start-time setting could not be understood."""


def is_continuous(raw: str) -> bool:
    return (raw or "").strip().lower() in CONTINUOUS_WORDS


def parse_times(raw: str) -> List[Tuple[int, int]]:
    """"12:00, 20:30" -> [(12, 0), (20, 30)], sorted and without duplicates."""
    found = set()
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        pieces = part.split(":")
        if len(pieces) != 2 or not all(piece.strip().isdigit() for piece in pieces):
            raise ScheduleError(f"{part!r} is not a time like 09:30 (24-hour clock, India time).")
        hour, minute = int(pieces[0]), int(pieces[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ScheduleError(f"{part!r} is not a valid time of day.")
        found.add((hour, minute))
    if not found:
        raise ScheduleError("No start time given. Use something like 12:00,20:00.")
    return sorted(found)


def slot_key(day, hour: int, minute: int) -> str:
    return f"{day.isoformat()}T{hour:02d}:{minute:02d}"


def slot_moment(day, hour: int, minute: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)


def due_slot(now: datetime, times: List[Tuple[int, int]], sessions: Dict[str, Any],
             grace_minutes: int) -> Optional[Tuple[str, datetime]]:
    """The oldest start time that has passed (within the grace period) and was not started yet."""
    today = now.astimezone(IST).date()
    grace = timedelta(minutes=grace_minutes)
    candidates = []
    for day in (today - timedelta(days=1), today):          # yesterday: a late slot can cross midnight
        for hour, minute in times:
            moment = slot_moment(day, hour, minute)
            key = slot_key(day, hour, minute)
            if moment <= now < moment + grace and key not in sessions:
                candidates.append((moment, key))
    if not candidates:
        return None
    moment, key = min(candidates)
    return key, moment


def upcoming(now: datetime, times: List[Tuple[int, int]], count: int = 5) -> List[datetime]:
    """The next start times after `now`, soonest first."""
    today = now.astimezone(IST).date()
    result = []
    for offset in range(0, 3 + count):
        for hour, minute in times:
            moment = slot_moment(today + timedelta(days=offset), hour, minute)
            if moment > now:
                result.append(moment)
    return sorted(result)[:count]


def format_slot(moment: datetime, now: Optional[datetime] = None) -> str:
    local = moment.astimezone(IST)
    clock = f"{local:%I:%M %p}".lstrip("0")
    if now is not None and local.date() == now.astimezone(IST).date():
        return f"{clock} {IST_NAME}"
    return f"{local:%a} {clock} {IST_NAME}"


def next_session_text(raw_times: str, now: Optional[datetime] = None) -> Optional[str]:
    """For the announcement: 'Next session: Tue 12:00 PM IST', or None when not applicable."""
    if is_continuous(raw_times):
        return None
    try:
        times = parse_times(raw_times or DEFAULT_START_TIMES)
    except ScheduleError:
        return None
    now = now or datetime.now(timezone.utc)
    following = upcoming(now, times, 1)
    return format_slot(following[0], now) if following else None


# --------------------------------------------------------------------------- #
# State (read and written as plain JSON so no other module is needed)
# --------------------------------------------------------------------------- #

def read_state(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state(path: Path, data: Dict[str, Any]) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True, ensure_ascii=False)   # same layout as quiz_bot
            handle.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def claim(path: Path, key: str, now: datetime) -> None:
    """Record that this slot's session has started, and forget slots older than a few days."""
    data = read_state(path)
    sessions = data.get("sessions")
    sessions = dict(sessions) if isinstance(sessions, dict) else {}
    sessions[key] = now.astimezone(timezone.utc).isoformat(timespec="seconds")
    cutoff = (now.astimezone(IST) - timedelta(days=KEEP_SESSION_DAYS)).date().isoformat()
    data["sessions"] = {k: v for k, v in sessions.items() if k[:10] >= cutoff}
    write_state(path, data)


ALWAYS_WORDS = ("", "always", "24h", "24/7", "all", "all day", "allday")


def parse_window(raw: str) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
    """"06:30-23:00" -> ((6, 30), (23, 0)); empty / "always" -> None (no limit).

    The window may cross midnight ("22:00-02:00").
    """
    text = (raw or "").strip().lower()
    if text in ALWAYS_WORDS:
        return None
    parts = text.replace("\u2013", "-").replace("\u2014", "-").replace(" to ", "-").split("-")
    if len(parts) != 2:
        raise ScheduleError(f"{raw!r} is not a time window like 06:00-23:00 (India time).")
    start, end = parse_times(parts[0])[0], parse_times(parts[1])[0]
    if start == end:
        raise ScheduleError(f"{raw!r}: the start and the end of the window must differ "
                            "(leave it empty to run all day).")
    return start, end


def in_window(raw: str, now: datetime) -> bool:
    """True when `now` (any timezone) falls inside the daily India-time window `raw`."""
    window = parse_window(raw)
    if window is None:
        return True
    local = now.astimezone(IST)
    minute = local.hour * 60 + local.minute
    start, end = window[0][0] * 60 + window[0][1], window[1][0] * 60 + window[1][1]
    return start <= minute < end if start < end else (minute >= start or minute < end)


def session_resume(data: Dict[str, Any], now: datetime) -> int:
    """Quizzes still to play of a session that a run handed over, or 0.

    Only a recent hand-over counts: a leftover from a run that died long ago must not start a
    session at a random time of day.
    """
    try:
        left = int(data.get("session_left") or 0)
        updated = datetime.fromisoformat(str(data.get("updated")))
    except (TypeError, ValueError):
        return 0
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    if left > 0 and timedelta(0) <= now - updated <= timedelta(minutes=RESUME_WINDOW_MINUTES):
        return left
    return 0


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #

def quizzes_setting() -> str:
    """"all" or a whole number of quizzes (as text), from MARATHON_QUIZZES_PER_SESSION."""
    raw = os.environ.get("MARATHON_QUIZZES_PER_SESSION", "").strip().lower()
    if not raw:
        return str(DEFAULT_QUIZZES_PER_SESSION)
    if raw in ("all", "0", "every", "full", "round"):
        return "all"
    try:
        return str(min(max(int(raw), 1), 50))
    except ValueError:
        print(f"MARATHON_QUIZZES_PER_SESSION={raw!r} is not a number or 'all'; using "
              f"{DEFAULT_QUIZZES_PER_SESSION}.", file=sys.stderr)
        return str(DEFAULT_QUIZZES_PER_SESSION)

def env_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return min(max(int(raw), low), high)
    except ValueError:
        print(f"{name}={raw!r} is not a whole number; using {default}.", file=sys.stderr)
        return default


def emit(**outputs: str) -> None:
    """Print the decision and, on GitHub, hand it to the next steps."""
    for name, value in outputs.items():
        print(f"{name}={value}")
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            for name, value in outputs.items():
                handle.write(f"{name}={value}\n")


def check(manual: bool, now: Optional[datetime] = None, path: Path = STATE_FILE) -> int:
    now = now or datetime.now(timezone.utc)
    raw = os.environ.get("MARATHON_START_TIMES", "").strip() or DEFAULT_START_TIMES
    quizzes = quizzes_setting()
    grace = env_int("MARATHON_START_GRACE_MINUTES", DEFAULT_GRACE_MINUTES, 5, 720)

    if is_continuous(raw):
        emit(due="true", mode="continuous", quizzes="0", slot="")
        return 0
    left = session_resume(read_state(path), now)
    if left:                                  # a session was handed over a moment ago: finish it
        print(f"Continuing the session: {left} quiz(zes) still to play.")
        emit(due="true", mode="session", quizzes=str(left), slot="")
        return 0
    if manual:
        emit(due="true", mode="session", quizzes=str(quizzes), slot="")
        return 0
    try:
        times = parse_times(raw)
    except ScheduleError as exc:
        print(f"MARATHON_START_TIMES is not valid: {exc}", file=sys.stderr)
        emit(due="false", mode="session", quizzes=str(quizzes), slot="")
        return 2

    due = due_slot(now, times, read_state(path).get("sessions") or {}, grace)
    if due is None:
        following = upcoming(now, times, 1)
        print("No session is due now. Next start: "
              + (format_slot(following[0], now) if following else "unknown"))
        emit(due="false", mode="session", quizzes=str(quizzes), slot="")
        return 0
    key, moment = due
    claim(path, key, now)
    print(f"Session for {format_slot(moment)} is due; starting {quizzes} quiz(zes).")
    emit(due="true", mode="session", quizzes=str(quizzes), slot=key)
    return 0


def window_check(now: Optional[datetime] = None) -> int:
    raw = os.environ.get("ADMIN_BOT_HOURS", "")
    try:
        inside = in_window(raw, now or datetime.now(timezone.utc))
    except ScheduleError as exc:
        print(f"ADMIN_BOT_HOURS is not valid: {exc}", file=sys.stderr)
        emit(inside="false")
        return 2
    print(f"ADMIN_BOT_HOURS={raw or 'always'}: " + ("inside the window." if inside else "outside the window."))
    emit(inside="true" if inside else "false")
    return 0


def pending(now: Optional[datetime] = None, path: Path = STATE_FILE) -> int:
    left = session_resume(read_state(path), now or datetime.now(timezone.utc))
    print(f"session_left={left}")
    emit(pending="true" if left else "false", left=str(left))
    return 0


def main(argv: Any = None) -> int:
    parser = argparse.ArgumentParser(description="Decide when a marathon session starts (India time).")
    parser.add_argument("--check", action="store_true", help="decide whether a session is due now")
    parser.add_argument("--manual", action="store_true",
                        help="with --check: a person started the run, so it is always due")
    parser.add_argument("--in-window", action="store_true",
                        help="is it now inside the daily hours of the admin quiz bot (ADMIN_BOT_HOURS)?")
    parser.add_argument("--pending", action="store_true",
                        help="is part of a handed-over session still to be played?")
    parser.add_argument("--next", nargs="?", type=int, const=5, metavar="N",
                        help="print the next N start times (default 5)")
    args = parser.parse_args(argv)
    if args.next is not None:
        raw = os.environ.get("MARATHON_START_TIMES", "").strip() or DEFAULT_START_TIMES
        if is_continuous(raw):
            print("MARATHON_START_TIMES=continuous: the marathon runs non-stop.")
            return 0
        try:
            times = parse_times(raw)
        except ScheduleError as exc:
            print(f"MARATHON_START_TIMES is not valid: {exc}", file=sys.stderr)
            return 2
        now = datetime.now(timezone.utc)
        for moment in upcoming(now, times, max(1, args.next)):
            print(f"  {moment:%Y-%m-%d} {format_slot(moment)}")
        return 0
    if args.in_window:
        return window_check()
    if args.pending:
        return pending()
    if args.check:
        return check(args.manual)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
