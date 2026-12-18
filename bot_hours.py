#!/usr/bin/env python3
"""The hours the admin quiz bot listens (India time, standard library only).

ADMIN_BOT_HOURS is a daily window such as "06:00-23:00" (it may cross midnight: "22:00-02:00"). Empty or "always"
means all day. The workflow asks this module, before installing anything, whether it is inside the window:

    python3 bot_hours.py --in-window        writes inside=true or inside=false (for GitHub), exit code 2 if invalid
"""

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))
ALWAYS_WORDS = ("", "always", "24h", "24/7", "all", "all day", "allday")


class ScheduleError(ValueError):
    """The hours setting could not be understood."""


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
        raise ScheduleError("No time given. Use something like 09:30.")
    return sorted(found)


def parse_window(raw: str) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
    """"06:30-23:00" -> ((6, 30), (23, 0)); empty / "always" -> None (no limit)."""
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


def emit(**outputs: str) -> None:
    """Print the answer and, on GitHub, hand it to the next steps."""
    for name, value in outputs.items():
        print(f"{name}={value}")
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            for name, value in outputs.items():
                handle.write(f"{name}={value}\n")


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


def main(argv: Any = None) -> int:
    parser = argparse.ArgumentParser(description="Is it now inside the admin bot's daily hours (ADMIN_BOT_HOURS)?")
    parser.add_argument("--in-window", action="store_true", help="write inside=true/false")
    args = parser.parse_args(argv)
    if args.in_window:
        return window_check()
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
