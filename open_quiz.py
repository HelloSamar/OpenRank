"""Quizzes for every chat, several at once but only one per chat.

Every group where the bot is an admin (and every group where an admin uses it) gets what the home group gets:
the daily quizzes, the pinned schedule, yesterday's top 3 and the weekly and monthly leaderboards.
Admins switch a group's daily quizzes off and on with the button in the /startOpenRank menu.

/startOpenRank            yourself (private chat) or this group (admins)
/startOpenRank @channel   in private: your channel or group (its admins)
/stopOpenRank             stops that chat's quiz (same forms)
/quiz                     in private: a quiz for yourself (for the home group's admins)
/admins                   owner only: who ran quizzes, and how often

Each chat keeps its own scores and statistics in chats/<hash>/. To reach a group again, its id is kept there
too, scrambled with SCORES_SALT (or the bot token), so the repository does not show which groups use the bot.

Each quiz runs in its own thread, but only the thread holding the lock does any work; it lets go while
waiting. So the bot's files are never changed by two quizzes at the same moment.
"""
import contextlib
import copy
import hashlib
import hmac
import json
import os
import threading
import time
from datetime import datetime, timezone

import admin_quiz as aq
import daily_schedule as daily
import quiz_bot as qb
import responder

CHATS_DIR = qb.BASE_DIR / "chats"      # one folder for every chat other than the home group
ADMINS_FILE = qb.BASE_DIR / "admins.json"
MAX_RUNNING = 20                       # keeps the bot within Telegram's sending limits
GROUP_TYPES = ("group", "supergroup")
GROUP_KEY = "chat"                     # scores.json of a group with daily quizzes: its scrambled id
ANOTHER_ROUND = "\U0001F501 Want another round? Tap /startOpenRank."


@contextlib.contextmanager
def storage(folder):
    """Use one chat's score and statistics files for a while (None: the ones in use, the home group's)."""
    before = qb.SCORES_FILE, qb.STATS_FILE
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=True)
        qb.SCORES_FILE, qb.STATS_FILE = folder / "scores.json", folder / "stats.json"
    try:
        yield
    finally:
        qb.SCORES_FILE, qb.STATS_FILE = before


def folder_of(chat_id):
    salt = os.environ.get("SCORES_SALT", "")
    return CHATS_DIR / hashlib.sha256(f"{salt}:{chat_id}".encode()).hexdigest()[:16]


def _update_scores(folder, change):
    """Let change(scores) edit one chat's scores; they are saved if it returns True."""
    with storage(folder):
        scores = qb.load_scores()
        if change(scores):
            qb.save_data(qb.SCORES_FILE, scores, "A group setting could not be saved.")
        return scores


# ---- the groups that get the daily quizzes ------------------------------------------------------------ #
def _scramble(data, folder_name):
    """Hide or reveal a chat id (XOR with a keystream only this bot can make)."""
    secret = (os.environ.get("SCORES_SALT") or os.environ.get("BOT_TOKEN") or "").encode()
    stream = hmac.new(secret, f"chat:{folder_name}".encode(), hashlib.sha256).digest()
    return bytes(a ^ b for a, b in zip(data, stream))


def remember_group(chat_id, open_slots=()):
    """Add a group to the daily rounds. `open_slots` (running right now) are skipped: nothing starts at once."""
    folder = folder_of(chat_id)

    def add(scores):
        if GROUP_KEY in scores:
            return False
        scores[GROUP_KEY] = _scramble(str(chat_id).encode(), folder.name).hex()
        scores["daily_done"] = list(scores.get("daily_done") or []) + list(open_slots)
        return True
    _update_scores(folder, add)


def forget_group(chat_id):
    """The bot was removed or demoted: no more daily quizzes there (the scores are kept)."""
    folder = folder_of(chat_id)
    if (folder / "scores.json").exists():
        _update_scores(folder, lambda scores: scores.pop(GROUP_KEY, None) is not None)


def groups():
    """The ids of the groups in the daily rounds."""
    for path in sorted(CHATS_DIR.glob("*/scores.json")):
        try:
            hidden = json.loads(path.read_text(encoding="utf-8"))[GROUP_KEY]
            chat_id = int(_scramble(bytes.fromhex(hidden), path.parent.name))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if folder_of(chat_id) == path.parent:          # unreadable after a change of SCORES_SALT
            yield chat_id


def daily_switch(folder, open_slots):
    """The menu's daily button for one chat (None: home): switch(flip) -> whether the daily quizzes are on."""
    def switch(flip):
        def change(scores):
            if not flip:
                return False
            scores[aq.DAILY_OFF_KEY] = not scores.get(aq.DAILY_OFF_KEY)
            if not scores[aq.DAILY_OFF_KEY]:           # switched on: do not start a quiz at once
                scores["daily_done"] = list(scores.get("daily_done") or []) + open_slots()
            return True
        return not _update_scores(folder, change).get(aq.DAILY_OFF_KEY)
    return switch


def last_quiz(folder):
    """The quiz an admin started last in this chat, for "Repeat last"."""
    with storage(folder):
        last = qb.load_scores().get(aq.LAST_QUIZ_KEY)
    return last if isinstance(last, dict) and {"quiz_id", "name", "questions", "timer"} <= set(last) else None


# ---- private chat: /mystats and /mistakes cover every chat the person played in ------------------------ #
def _folders_with(user_id):
    """Home first (None), then every other chat where this person has played."""
    key = qb.user_key(user_id)
    for folder in [None] + sorted(path.parent for path in CHATS_DIR.glob("*/scores.json")):
        with storage(folder):
            played = key in (qb.load_scores().get("players") or {})
        if played:
            yield folder


def my_stats_text(user_id, **kwargs):
    """One /mystats reply that adds up every chat the person has played in."""
    key = qb.user_key(user_id)
    months, topics, mistakes, streak, best = {}, {}, [], {}, 0
    for folder in _folders_with(user_id):
        with storage(folder):
            scores = qb.load_scores()
        for month, data in scores["months"].items():
            entry = (data.get("users") or {}).get(key)
            if entry:
                users = months.setdefault(month, {"users": {}})["users"]
                qb._merge_user(users.setdefault(key, {}), entry)
        record = scores["streaks"].get(key) or {}
        best = max(best, qb.count_of(record, "best"))
        if str(record.get("last", "")) > str(streak.get("last", "")):
            streak = record
        player = scores["players"][key]
        for topic, (right, wrong) in (player.get("topics") or {}).items():
            total = topics.setdefault(topic, [0, 0])
            total[0], total[1] = total[0] + right, total[1] + wrong
        mistakes += player.get("mistakes") or []
    merged = {"months": months, "streaks": {key: {**streak, "best": best}},
              "players": {key: {"topics": topics, "mistakes": mistakes}}}
    return qb.my_stats_text(user_id, merged, **kwargs)


_taken_from = {}


def take_mistakes(user_id):
    """The next mistakes of one chat, and how many are still waiting in all of them."""
    questions, left = [], 0
    for folder in _folders_with(user_id):
        with storage(folder):
            if questions:
                left += qb.mistakes_waiting(qb.load_scores(), user_id)
            else:
                questions, waiting = qb.take_mistakes(user_id)
                left += waiting
                _taken_from[user_id] = folder
    return questions, left


def restore_mistakes(user_id, questions):
    with storage(_taken_from.get(user_id)):
        qb.restore_mistakes(user_id, questions)


# ---- admins ------------------------------------------------------------------------------------------- #
class _TargetMenu(aq.AdminMenu):
    """The normal quiz menu, with the permission check made against the target chat."""

    def __init__(self, api, target, private, **kwargs):
        super().__init__(api, target, **kwargs)
        self.private = private

    def is_admin(self, user_id):
        if self.private:
            return user_id == self.group_id
        return super().is_admin(user_id)

    def _sender(self, message):        # already checked by OpenQuiz
        user = message.get("from") or {}
        return message["chat"]["id"], user.get("id") or 0, user


def load_admins():
    try:
        data = json.loads(ADMINS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record_admin(user_id, name):
    admins = load_admins()
    row = admins.setdefault(qb.user_key(user_id), {"runs": 0})
    row["name"], row["runs"] = name, row["runs"] + 1
    qb.save_data(ADMINS_FILE, admins, "The admin's quiz count was not saved.")


# ---- running several quizzes -------------------------------------------------------------------------- #
class Job:
    def __init__(self, name, folder):
        self.name, self.folder = name, folder
        self.abort, self.collector, self.thread = threading.Event(), None, None


class Jobs:
    def __init__(self):
        self.lock = threading.Lock()
        self.lock.acquire()                 # the main loop has the first turn
        self.running = {}                   # chat id -> Job
        self.local = threading.local()
        self.saved = None
        self.home_files = qb.SCORES_FILE, qb.STATS_FILE

    def busy(self, chat):
        job = self.running.get(chat)
        return job.name if job else None

    def stop(self, chat):
        if chat in self.running:
            self.running[chat].abort.set()

    def answer(self, poll_answer):
        for job in list(self.running.values()):
            if job.collector is not None:
                job.collector._record(poll_answer)

    def unlocked(self, work, *args):
        self.lock.release()
        try:
            return work(*args)
        finally:
            self.lock.acquire()

    def sleep(self, seconds):
        """A pause in the main loop that does not hold up the quizzes."""
        self.unlocked(time.sleep, seconds)

    def pause(self, seconds):
        """The same inside a job's thread: the job's files are put away while the others work."""
        job = self.local.job
        self._leave()
        try:
            time.sleep(seconds)
        finally:
            self._enter(job)

    def _enter(self, job):
        self.lock.acquire()
        self.saved = qb.SCORES_FILE, qb.STATS_FILE, qb.QUIZ_ABORT
        qb.QUIZ_ABORT = job.abort
        if job.folder is None:
            qb.SCORES_FILE, qb.STATS_FILE = self.home_files
        else:
            job.folder.mkdir(parents=True, exist_ok=True)
            qb.SCORES_FILE, qb.STATS_FILE = job.folder / "scores.json", job.folder / "stats.json"

    def _leave(self):
        qb.SCORES_FILE, qb.STATS_FILE, qb.QUIZ_ABORT = self.saved
        self.lock.release()

    def wait(self, collector, seconds):
        """qb.WAIT_HOOK: a quiz waits while the others, and the main loop, carry on."""
        job = self.local.job
        job.collector = collector
        self._leave()
        try:
            end = time.monotonic() + seconds
            while not qb.shutdown_event.is_set() and time.monotonic() < end:
                if job.abort.wait(max(0, min(0.5, end - time.monotonic()))):
                    break
        finally:
            self._enter(job)

    def launch(self, chat, name, folder, work):
        job = self.running[chat] = Job(name, folder)

        def body():
            self.local.job = job
            self._enter(job)
            try:
                work()
            except Exception:
                aq.logger.exception("A quiz failed (the others are not affected).")
            finally:
                self.running.pop(chat, None)
                self._leave()

        job.thread = threading.Thread(target=body, daemon=True)
        job.thread.start()

    def join(self):
        for job in list(self.running.values()):
            self.unlocked(job.thread.join, 120)


class OpenQuiz:
    def __init__(self, api, home_id, owner=None, config=None, now=None, **menu_args):
        self.api, self.home_id, self.owner, self.menu_args = api, home_id, owner, menu_args
        self.config = config                  # the daily timetable (None: no daily quizzes)
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.home = aq.AdminMenu(api, home_id, **menu_args)
        self.jobs = Jobs()
        self.menus = {}       # menu token -> menu

    def say(self, chat_id, text):
        return self.api("sendMessage", {"chat_id": chat_id, "text": text})

    def open_slots(self):
        return daily.open_keys(self.config, self.now()) if self.config is not None else []

    def each_chat(self, listener, action):
        """action(view) for the home group and every other group in the daily rounds, with its own files."""
        for chat_id in [None] + [chat for chat in groups() if chat != self.home_id]:
            view = self.view(listener, chat_id)
            try:
                with storage(None if chat_id is None else folder_of(chat_id)):
                    action(view)
            except Exception:
                aq.logger.exception("The daily work for one group failed (the others are not affected).")
            listener.stop_reason = listener.stop_reason or view.stop_reason

    def view(self, listener, chat_id):
        """A copy of the listener that works for one group (None: the home group)."""
        view = copy.copy(listener)
        key = self.home_id if chat_id is None else chat_id
        folder = None if chat_id is None else folder_of(chat_id)
        view.outside, view.target, view.sleep = None, chat_id, self.jobs.pause
        view.can_start = lambda: not self.jobs.busy(key) and len(self.jobs.running) < MAX_RUNNING
        view.launch = lambda request: self.start(listener, request)
        view.launch_practice = lambda slot, row: self.jobs.launch(
            key, "the practice set", folder, lambda: view._run_practice(slot, row))
        if chat_id is not None:
            view.chat_id, view.store = str(chat_id), None
        return view

    def membership(self, change):
        """The bot was added, promoted, demoted or removed somewhere."""
        chat = change.get("chat") or {}
        old = (change.get("old_chat_member") or {}).get("status")
        new = (change.get("new_chat_member") or {}).get("status")
        if chat.get("type") == "private" or chat.get("id") == self.home_id:
            return
        if chat.get("type") in GROUP_TYPES:
            if new == "administrator":
                remember_group(chat["id"], self.open_slots())
            elif old == "administrator" or new in ("left", "kicked"):
                forget_group(chat["id"])
        if old in ("left", "kicked") and new in ("member", "administrator"):
            self.welcome(chat, (change.get("from") or {}).get("id"))

    def welcome(self, chat, adder):
        channel = chat.get("type") == "channel"
        name = "@" + chat["username"] if chat.get("username") else chat.get("id")
        how = f"send me /startOpenRank {name} in a private chat" if channel else "send /startOpenRank here"
        daily_line = ""
        if not channel and self.config is not None and self.config.enabled:
            times = ", ".join(slot.clock for slot in self.config.slots)
            daily_line = (f" The daily quizzes ({times} IST) then start by themselves; the /startOpenRank menu "
                          "can switch them off.")
        text = (f"\U0001F44B Thanks for adding me! I run quiz polls.\n\n1. Make me an admin.{daily_line}\n"
                f"2. To start a quiz, {how}.\n3. To stop one, use /stopOpenRank the same way.\n\n"
                "I keep the scores, and the name of each admin who runs a quiz.")
        if not (channel and adder and self.say(adder, text).ok):
            self.say(chat.get("id"), text)

    def route(self, update):
        """(handled, StartRequest or None)."""
        if update.get("my_chat_member"):
            self.membership(update["my_chat_member"])
            return True, None
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            parts = str(callback.get("data") or "").split(":")
            menu = self.menus.get(parts[1]) if len(parts) > 2 else None
            if menu is None:
                return False, None
            request = menu.handle(update, busy=self.jobs.busy(menu.group_id))
            if request is not None:
                request.target, request.kind = menu.group_id, menu.kind
            return True, request
        message = update.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("text"), str):
            return False, None
        command = responder.parse_command(message["text"])[0]
        if command not in ("quiz", "admins", aq.COMMAND, aq.STOP_COMMAND):
            return False, None
        words = message["text"].split()
        head = words[0].partition("@")[2].lower()
        bot = self.menu_args.get("bot_username")
        if head and bot and head != bot.lower():
            return True, None
        chat, user = message["chat"], message.get("from") or {}
        chat_id, target, private = chat["id"], chat["id"], chat.get("type") == "private"
        if command == "quiz" and not private:
            return False, None                     # in groups, /quiz often belongs to another bot
        if command == "admins":
            if private and user.get("id") == self.owner:
                rows = sorted(load_admins().values(), key=lambda row: -row["runs"])
                lines = [f"{row['name']}: {row['runs']}" for row in rows]
                self.say(chat_id, ("Quizzes run by each admin\n" + "\n".join(lines))[:4000]
                         if lines else "Nobody has run a quiz yet.")
            return True, None
        anonymous = (message.get("sender_chat") or {}).get("id") == chat_id
        kind, title = chat.get("type"), chat.get("title")
        if private and len(words) > 1:
            wanted = words[1].rsplit("t.me/", 1)[-1].strip("/")
            if not wanted.startswith(("@", "-")):
                wanted = "@" + wanted
            found = self.api("getChat", {"chat_id": wanted})
            if not found.ok:
                self.say(chat_id, "I cannot find that chat. Add me to it as admin, then send "
                                  "/startOpenRank @itsusername")
                return True, None
            info = found.data["result"]
            target, private, kind, title = info["id"], False, info.get("type"), info.get("title")
        own = private and target == chat_id
        stop_personal = command == aq.STOP_COMMAND and self.jobs.busy(chat_id)
        if command != "quiz" and (chat_id == self.home_id
                                  or (own and not stop_personal and self.home.is_admin(user.get("id")))):
            return False, None                     # the home group's own menu handles it
        if message.get("date") and time.time() - message["date"] > aq.STALE_COMMAND_SECONDS:
            return True, None
        if target == self.home_id:
            self.say(chat_id, "For that group, use /startOpenRank.")
            return True, None
        menu = _TargetMenu(self.api, target, private, **self.menu_args)
        if not private and not anonymous and not menu.is_admin(user.get("id")):
            check = self.api("getChatMember", {"chat_id": target, "user_id": user.get("id")})
            self.home._notice(chat_id, user.get("id"), "\u26D4 Only the admins of that chat can do that."
                              if check.ok else "I cannot check that chat. Make me an admin there, then try again.")
            return True, None
        if command == aq.STOP_COMMAND:
            self.say(chat_id, "\u23F9 Stopping the quiz." if self.jobs.busy(target) else "No quiz is running there.")
            self.jobs.stop(target)
            return True, None
        if kind in GROUP_TYPES:
            remember_group(target, self.open_slots())
            if self.config is not None and self.config.enabled:
                menu.daily_switch = daily_switch(folder_of(target), self.open_slots)
        menu.kind, menu.where = kind or "", "just for you" if private else str(title or "this chat")
        menu.load_last = lambda: last_quiz(folder_of(target))
        menu._on_command(message, self.jobs.busy(target))
        if menu.menu is not None:
            self.menus[menu.menu.token] = menu
            while len(self.menus) > 200:
                self.menus.pop(next(iter(self.menus)))
        return True, None

    def start(self, listener, request):
        """Run this quiz beside any others."""
        target = self.home_id if request.target is None else request.target
        home = target == self.home_id
        refusal = None
        if self.jobs.busy(target):
            refusal = "A quiz is already running in that chat."
        elif not request.auto and len(self.jobs.running) >= MAX_RUNNING:
            refusal = "Too many quizzes are running. Please try again in a few minutes."
        elif not request.auto and (listener.stop_reason or not listener.fits(request.questions, request.timer)):
            refusal = "The bot is about to restart. Please try again later, or choose fewer questions."
            if not self.jobs.running:
                listener.stop_reason = listener.stop_reason or "restart"
        if refusal:
            if not request.auto:
                self.say(request.chat_id, refusal)
            return
        clone = copy.copy(listener)          # this quiz's own settings
        clone.outside, clone.sleep = None, time.sleep
        if not home:
            clone.chat_id, clone.store, clone.target = str(target), None, target
            clone.menu = copy.copy(listener.menu)
            if request.kind in ("private", "channel"):
                clone.daily_config = None    # no daily quizzes there
            if request.kind == "private":
                clone.next_quiz_text = lambda: ANOTHER_ROUND
        if clone.persist:
            clone.ran = lambda done: record_admin(done.user_id, done.user_name)
        listener.quizzes_run += 1
        self.jobs.launch(target, request.name, None if home else folder_of(target),
                         lambda: clone.start(request))
