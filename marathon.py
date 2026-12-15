#!/usr/bin/env python3
"""Non-stop quiz marathon: every quiz in quizzes/ runs in turn, 100 questions each, round after round.

This is independent of schedule.json: it has its own state file (marathon_state.json) and its own
workflow (.github/workflows/marathon.yml), and never reads or writes schedule.json, sent.json or
stats.json. It reuses the Telegram posting code of quiz_bot.py, so polls, timers and result
messages look exactly like the normal quizzes. Scores DO count: every quiz is added to the weekly
and monthly leaderboards in scores.json (also streaks), and the weekly and monthly leaderboard
posts are made by the marathon when they are due.

Before every quiz it posts what is starting now and the complete list of what comes next, with
estimated start times. Questions are drawn from a shuffled queue per quiz, so nothing repeats
until every question of that quiz has been asked once.

It can run non-stop, or in sessions that start at fixed India-time clock times (see
marathon_schedule.py and MARATHON.md): the workflow starts a session with --max-quizzes N and the
marathon stops by itself after N quizzes.

Usage:
    python marathon.py --plan            show the next quizzes and times (no token needed)
    python marathon.py                   run forever
    python marathon.py --max-quizzes 4   play 4 quizzes (one session) and stop
    python marathon.py --max-quizzes all play one quiz of every subject (a full round) and stop
    python marathon.py --max-minutes 335 run until this time budget is nearly used up, then stop
                                         cleanly (the workflow starts the next run by itself)
    python marathon.py --test-chat --max-quizzes 1   try one quiz in the test chat; nothing is saved

Settings (environment): MARATHON_BOT_TOKEN and MARATHON_CHAT_ID (fall back to BOT_TOKEN and
CHAT_ID), MARATHON_QUESTIONS (default 100), MARATHON_BREAK_SECONDS (default 90, the pause
between the announcement and the quiz), MARATHON_PAUSED=true (do nothing and exit).
"""

import argparse
import hashlib
import html as htmllib
import json
import logging
import os
import random
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import marathon_schedule as sched
import quiz_bot as qb

logger = logging.getLogger("marathon")

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "marathon_state.json"
STATE_VERSION = 1

QUESTIONS_PER_QUIZ = 100
BREAK_SECONDS = 90               # pause between the "what is next" post and the quiz itself
MAX_FAILED_IN_A_ROW = 3          # stop (and do not restart) when this many quizzes in a row post nothing
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2


def env_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("%s=%r is not a whole number; using %d.", name, raw, default)
        return default
    return min(max(value, low), high)


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #

def fresh_state() -> Dict[str, Any]:
    return {"version": STATE_VERSION, "round": 1, "position": 0, "order": [], "queues": {},
            "played": {}, "sessions": {}, "session_left": 0, "updated": None}


def load_state(path: Path = None) -> Dict[str, Any]:
    path = path or STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fresh_state()
    except (OSError, ValueError) as exc:
        logger.error("Could not read %s (%s); starting a new marathon state.", path.name, exc)
        return fresh_state()
    state = fresh_state()
    if isinstance(data, dict):
        for key in state:
            if key in data and type(data[key]) is type(state[key]):
                state[key] = data[key]
    return state


def save_state(state: Dict[str, Any], path: Path = None) -> bool:
    path = path or STATE_FILE
    state["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return qb.save_data(path, state, "The marathon may repeat a quiz after the next restart.")


# --------------------------------------------------------------------------- #
# What to play
# --------------------------------------------------------------------------- #

def available_quizzes() -> List[Tuple[str, int]]:
    """Every readable quiz with at least one valid question: (quiz id, valid questions), A-Z."""
    found = []
    for path in qb.QUIZ_DIR.glob("*.json"):
        valid, _invalid, error = qb.inspect_quiz(path.stem)
        if error or valid < 1:
            logger.warning("Skipping %s: %s", path.stem, error or "no valid questions")
            continue
        found.append((path.stem, valid))
    return sorted(found, key=lambda item: qb.natural_key(qb.quiz_display_name(item[0])))


def refresh_order(state: Dict[str, Any], ids: List[str]) -> None:
    """Keep the running order, drop quizzes that are gone, and add new ones at the end of the round."""
    order = [quiz_id for quiz_id in state["order"] if quiz_id in ids]
    if state["position"] == 0 or not order:
        order = list(ids)                      # a round starts: use the fresh A-Z order
        state["position"] = 0
    else:
        order += [quiz_id for quiz_id in ids if quiz_id not in order]
    if state["position"] >= len(order):
        state["position"] = 0
        state["round"] += 1
        order = list(ids)
    state["order"] = order


def advance(state: Dict[str, Any]) -> None:
    state["position"] += 1
    if state["position"] >= len(state["order"]):
        state["position"] = 0
        state["round"] += 1


def own_question_id(question: Tuple[Any, ...]) -> str:
    text, options, correct_index = question[0], question[1], question[2]
    return hashlib.sha1(f"{text}\x1f{options[correct_index]}".encode("utf-8")).hexdigest()[:16]


def draw_questions(valid: List[Any], quiz_id: str, state: Dict[str, Any], count: int,
                   rng: random.Random) -> List[Any]:
    """Take `count` questions from the quiz's shuffled queue; refill it only when it runs out."""
    by_id = {own_question_id(item): item for item in valid}
    queue = [qid for qid in state["queues"].get(quiz_id, []) if qid in by_id]
    count = min(count, len(by_id))
    chosen = queue[:count]
    queue = queue[count:]
    if len(chosen) < count:                    # the queue ran out: start a new pass through the quiz
        need = count - len(chosen)
        rest = [qid for qid in by_id if qid not in chosen]
        rng.shuffle(rest)
        chosen += rest[:need]
        queue = rest[need:]
    state["queues"][quiz_id] = queue
    return [by_id[qid] for qid in chosen]


def estimate_seconds(quiz_id: str, count: int) -> int:
    timer = qb.quiz_timer(quiz_id) or qb.DELAY_BETWEEN_POLLS
    gap = timer + qb.POLL_GAP_SECONDS
    # about a second per poll for Telegram, then the last poll closing and the result message
    return int(count * (gap + 1) + timer + qb.RESULT_GRACE_SECONDS + 20)


def plan_after(state: Dict[str, Any], sizes: Dict[str, int], start: datetime, break_seconds: int,
               count: int) -> List[Tuple[str, int, datetime]]:
    """Every quiz from the current one to the end of the round: (id, questions, estimated start)."""
    rows = []
    moment = start
    for quiz_id in state["order"][state["position"]:]:
        questions = min(count, sizes.get(quiz_id, count))
        rows.append((quiz_id, questions, moment))
        moment += timedelta(seconds=estimate_seconds(quiz_id, questions) + break_seconds + 5)
    return rows


def plan_session(state: Dict[str, Any], sizes: Dict[str, int], start: datetime, break_seconds: int,
                 count: int, quizzes: int) -> List[Tuple[str, int, datetime]]:
    """The next `quizzes` quizzes of a session: (id, questions, estimated start).

    Unlike plan_after this does not stop at the end of the round: a session that starts in the middle
    of the rotation continues with the first quizzes of the next round.
    """
    order = state["order"]
    rows = []
    moment = start
    for step in range(quizzes):
        quiz_id = order[(state["position"] + step) % len(order)]
        questions = min(count, sizes.get(quiz_id, count))
        rows.append((quiz_id, questions, moment))
        moment += timedelta(seconds=estimate_seconds(quiz_id, questions) + break_seconds + 5)
    return rows


def clock(moment: datetime, today) -> str:
    local = moment.astimezone(qb.LOCAL_TZ)
    day = "" if local.date() == today else f"{local:%a} "
    return f"{day}{qb.format_clock(moment)}"


def announcement(state: Dict[str, Any], sizes: Dict[str, int], now: datetime, break_seconds: int,
                 count: int, session_left: int = 0, next_session: Optional[str] = None) -> str:
    """The post before each quiz: what starts now and everything that comes next, as Telegram HTML.

    With `session_left` (quizzes still to play in this session, this one included) only those quizzes
    are listed, and the post says when the next session starts instead of "never stops".
    """
    first_start = now + timedelta(seconds=break_seconds)
    if session_left:
        rows = plan_session(state, sizes, first_start, break_seconds, count, session_left)
    else:
        rows = plan_after(state, sizes, first_start, break_seconds, count)
    today = now.astimezone(qb.LOCAL_TZ).date()
    title = lambda quiz_id: htmllib.escape(qb.quiz_display_name(quiz_id), quote=False)   # noqa: E731
    first_id, first_questions, first_start = rows[0]
    timer = qb.quiz_timer(first_id)
    lines = [f"\U0001F3C1 <b>Quiz Marathon \u2013 Round {state['round']}</b>", "",
             f"\u25B6\uFE0F <b>Now:</b> {title(first_id)} \u2013 {first_questions} questions"
             + (f", {timer} s each" if timer else ""),
             f"\u23F0 Starts at {clock(first_start, today)} {qb.LOCAL_TZ_NAME}"]
    later = rows[1:]
    if later:
        lines += ["", "\u23ED <b>Next:</b>"]
        for number, (quiz_id, questions, moment) in enumerate(later, start=1):
            lines.append(f"{number}. {clock(moment, today)} \u2013 {title(quiz_id)} ({questions} Qs)")
    end = rows[-1][2] + timedelta(seconds=estimate_seconds(rows[-1][0], rows[-1][1]))
    if session_left:
        lines += ["", f"\U0001F51A This session ends around {clock(end, today)} {qb.LOCAL_TZ_NAME}."]
        if next_session:
            lines.append(f"\U0001F552 Next session: {next_session}")
        lines.append("\u2705 Times are estimates.")
        return qb.join_message(lines)
    restart = state["order"][0] if state["order"] else first_id
    lines += ["", f"\U0001F501 Round {state['round']} ends around {clock(end, today)}; "
                  f"then Round {state['round'] + 1} starts again with {title(restart)}.",
              "\u2705 Times are estimates. The marathon never stops."]
    return qb.join_message(lines)


# --------------------------------------------------------------------------- #
# The loop
# --------------------------------------------------------------------------- #

def run_marathon(token: str, chat_id: str, state: Dict[str, Any], *, count: int, break_seconds: int,
                 max_minutes: float = 0, max_quizzes: int = 0, persist: bool = True,
                 rng: Optional[random.Random] = None,
                 scores: Optional[Dict[str, Any]] = None,
                 next_session: Optional[str] = None) -> int:
    rng = rng or random.Random()
    started = time.monotonic()
    played_now = failed_in_a_row = 0

    while not qb.shutdown_event.is_set():
        quizzes = available_quizzes()
        if not quizzes:
            logger.error("No quiz with valid questions found in quizzes/.")
            return EXIT_CONFIG
        sizes = dict(quizzes)
        refresh_order(state, [quiz_id for quiz_id, _ in quizzes])
        quiz_id = state["order"][state["position"]]
        questions = min(count, sizes[quiz_id])

        if max_quizzes and played_now >= max_quizzes:
            logger.info("Reached --max-quizzes (%d).", max_quizzes)
            state["session_left"] = 0                  # the session is complete
            if persist:
                save_state(state)
            return EXIT_OK
        # Hand over before a quiz that would not fit in this run (always play at least one per run).
        needed = estimate_seconds(quiz_id, questions) + break_seconds
        if max_minutes and played_now and (time.monotonic() - started) + needed > max_minutes * 60:
            logger.info("Time budget of %s minutes is used up; handing over to the next run.", max_minutes)
            # A session that did not finish continues in the next run with the quizzes still to play.
            state["session_left"] = max(0, max_quizzes - played_now) if max_quizzes else 0
            if persist:
                save_state(state)
            return EXIT_OK

        now = datetime.now(timezone.utc)
        session_left = max_quizzes - played_now if max_quizzes else 0
        if not qb.send_text(token, chat_id, announcement(state, sizes, now, break_seconds, count,
                                                         session_left, next_session), html=True):
            logger.warning("Could not post the 'what is next' message.")
        if qb.shutdown_event.wait(break_seconds):
            break

        try:
            valid, _skipped = qb.filter_valid(qb.load_quiz(quiz_id))
        except ValueError as exc:
            logger.error("%s", exc)
            advance(state)
            continue
        chosen = draw_questions(valid, quiz_id, state, count, rng)
        logger.info("Round %d: %s with %d question(s).", state["round"], quiz_id, len(chosen))
        quiz_start = datetime.now(timezone.utc)
        # With scores, the quiz is a normal scored quiz: results carry the leaderboard note and
        # streaks. Without scores (test chat) it is posted like a manual run and counts for nothing.
        entry = None
        if scores is not None:
            entry = qb.ScheduleEntry(when=quiz_start, quiz_id=quiz_id,
                                     key=f"{quiz_id}@marathon-r{state['round']}-{state['position']}")
        outcome = qb.run_quiz(chosen, token, chat_id, quiz_id, entry=entry, now=quiz_start, scores=scores)
        qb.log_outcome(quiz_id, outcome)

        if outcome.sent == 0:
            failed_in_a_row += 1
            # Nothing was posted: keep the questions for next time and do not move on.
            state["queues"][quiz_id] = [own_question_id(item) for item in chosen] + state["queues"].get(quiz_id, [])
            if failed_in_a_row >= MAX_FAILED_IN_A_ROW:
                logger.error("%d quizzes in a row posted nothing. Check BOT_TOKEN/CHAT_ID and that the bot "
                             "may post in the chat. Stopping.", failed_in_a_row)
                state["session_left"] = 0              # do not chain further runs after a failure
                if persist:
                    save_state(state)
                return EXIT_FAILED
            qb.shutdown_event.wait(30)
            continue
        failed_in_a_row = 0
        played_now += 1
        state["played"][quiz_id] = state["played"].get(quiz_id, 0) + 1
        advance(state)
        if persist:
            save_state(state)
        if scores is not None and outcome.board:
            qb.add_to_scores(scores, outcome.board, quiz_start)
            qb.update_streaks(scores, outcome.board, quiz_start)
            qb.save_data(qb.SCORES_FILE, scores, "This quiz was not added to the weekly and monthly totals.")
        if scores is not None:
            # The same checks the normal scheduler makes after its quizzes; each posts only when due.
            qb.post_weekly_if_due(token, chat_id, scores, datetime.now(timezone.utc))
            qb.post_monthly_if_due(token, chat_id, scores, datetime.now(timezone.utc))
        # Answer /start, /quizlists ... that people sent while the quiz was running (the normal
        # scheduler does this after its quizzes; with only the marathon running, nobody else would).
        qb.process_commands(token)
    state["session_left"] = 0
    if persist:
        save_state(state)
    return EXIT_OK


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #

def marathon_config(test_chat: bool) -> Tuple[str, str]:
    token = (os.environ.get("MARATHON_BOT_TOKEN") or os.environ.get("BOT_TOKEN") or "").strip()
    chat = os.environ.get("TEST_CHAT_ID" if test_chat else "MARATHON_CHAT_ID", "").strip()
    if not test_chat and not chat:
        chat = os.environ.get("CHAT_ID", "").strip()
    missing = [name for name, value in (("MARATHON_BOT_TOKEN or BOT_TOKEN", token),
                                        ("TEST_CHAT_ID" if test_chat else "MARATHON_CHAT_ID or CHAT_ID", chat))
               if not value]
    if missing:
        raise RuntimeError("Missing environment variable(s): " + ", ".join(missing))
    return token, qb.validate_chat_id(chat)


def print_plan(state: Dict[str, Any], count: int, break_seconds: int, limit: int) -> int:
    quizzes = available_quizzes()
    if not quizzes:
        print("No quiz with valid questions found in quizzes/.")
        return EXIT_CONFIG
    sizes = dict(quizzes)
    preview = json.loads(json.dumps(state))
    refresh_order(preview, [quiz_id for quiz_id, _ in quizzes])
    moment = datetime.now(timezone.utc)
    today = moment.astimezone(qb.LOCAL_TZ).date()
    print(f"Round {preview['round']}, position {preview['position'] + 1} of {len(preview['order'])}. "
          f"{count} questions per quiz, {break_seconds} s break.")
    shown = 0
    while shown < limit:
        for quiz_id, questions, start in plan_after(preview, sizes, moment, break_seconds, count):
            print(f"  {clock(start, today):>14} {qb.LOCAL_TZ_NAME}  {qb.quiz_display_name(quiz_id)} "
                  f"({questions} Qs, ~{estimate_seconds(quiz_id, questions) // 60} min)")
            moment = start + timedelta(seconds=estimate_seconds(quiz_id, questions) + break_seconds + 5)
            shown += 1
            if shown >= limit:
                break
        preview["position"] = 0
        preview["round"] += 1
        print(f"  --- Round {preview['round']} ---" if shown < limit else "")
    return EXIT_OK


ALL_QUIZZES = -1


def quota(value: str) -> int:
    """--max-quizzes: a whole number, or "all" for one full round (every quiz once)."""
    if str(value).strip().lower() == "all":
        return ALL_QUIZZES
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number or 'all'") from None
    if number < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return number


def parse_args(argv: Any = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Non-stop quiz marathon (independent of schedule.json).")
    parser.add_argument("--plan", nargs="?", type=int, const=13, metavar="N",
                        help="print the next N quizzes (default 13) with estimated times and exit")
    parser.add_argument("--max-minutes", type=float, default=0,
                        help="stop cleanly before a quiz that would not fit in this many minutes (0 = no limit)")
    parser.add_argument("--max-quizzes", type=quota, default=0,
                        help="stop after this many quizzes (0 = no limit; 'all' = one full round, "
                             "every quiz once)")
    parser.add_argument("--test-chat", action="store_true",
                        help="post to TEST_CHAT_ID instead of the real group; nothing is saved or counted")
    return parser.parse_args(argv)


def main(argv: Any = None) -> int:
    qb.setup_logging()
    args = parse_args(argv)
    count = env_int("MARATHON_QUESTIONS", QUESTIONS_PER_QUIZ, 1, 1000)
    break_seconds = env_int("MARATHON_BREAK_SECONDS", BREAK_SECONDS, 0, 3600)

    if args.plan is not None:
        return print_plan(load_state(), count, break_seconds, max(1, args.plan))
    if os.environ.get("MARATHON_PAUSED", "").strip().lower() in ("1", "true", "yes"):
        logger.warning("MARATHON_PAUSED is set: nothing to do.")
        return EXIT_OK
    try:
        token, chat_id = marathon_config(args.test_chat)
    except (RuntimeError, ValueError) as exc:
        logger.error("%s", exc)
        return EXIT_CONFIG
    if args.test_chat:
        logger.warning("TEST CHAT: posting to the test chat; marathon_state.json is not changed.")

    signal.signal(signal.SIGINT, qb.handle_signal)
    try:
        signal.signal(signal.SIGTERM, qb.handle_signal)
    except Exception:
        pass
    state = fresh_state() if args.test_chat else load_state()
    scores = None
    if not args.test_chat:
        qb.sync_bot_commands(token)            # keep the bot's command menu up to date
        try:
            scores = qb.load_scores()
            if qb.anonymise_scores(scores):
                qb.save_data(qb.SCORES_FILE, scores, "scores.json still contains Telegram IDs.")
        except RuntimeError as exc:
            logger.error("%s. Scores are not counted in this run.", exc)
    if args.max_quizzes == ALL_QUIZZES:
        args.max_quizzes = len(available_quizzes())
        if not args.max_quizzes:
            logger.error("No quiz with valid questions found in quizzes/.")
            return EXIT_CONFIG
    next_session = None
    if args.max_quizzes and not args.test_chat:
        next_session = sched.next_session_text(os.environ.get("MARATHON_START_TIMES", "").strip()
                                               or sched.DEFAULT_START_TIMES)
    return run_marathon(token, chat_id, state, count=count, break_seconds=break_seconds,
                        max_minutes=args.max_minutes, max_quizzes=args.max_quizzes,
                        persist=not args.test_chat, scores=scores, next_session=next_session)


if __name__ == "__main__":
    sys.exit(main())
