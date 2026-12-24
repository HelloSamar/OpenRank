"""Quizzes for every chat, several at once but only one per chat.

/startOpenRank            yourself (private chat) or this group (admins)
/startOpenRank @channel   in private: your channel or group (its admins)
/stopOpenRank             stops that chat's quiz (same forms)
/quiz                     personal quiz, for the home group's admins
/admins                   owner only: who ran quizzes, and how often

Each quiz runs in its own thread, but only the thread holding the lock does any work; it lets go while
waiting. So the bot's files are never changed by two quizzes at the same moment.
"""
import contextlib
import copy
import hashlib
import json
import os
import threading
import time

import admin_quiz as aq
import quiz_bot as qb
import responder

CHATS_DIR = qb.BASE_DIR / "chats"      # one scores.json and stats.json for every other chat
ADMINS_FILE = qb.BASE_DIR / "admins.json"
MAX_RUNNING = 20                       # keeps the bot within Telegram's sending limits
ANOTHER_ROUND = "\U0001F501 Want another round? Tap /startOpenRank."


@contextlib.contextmanager
def storage(folder):
    """Use one chat's score and statistics files for a while (None: the home group's)."""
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


def _folders_with(user_id):
    """Home first (None), then every other chat where this person has a score."""
    for folder in [None] + sorted(CHATS_DIR.glob("*")):
        with storage(folder):
            if qb.user_key(user_id) in (qb.load_scores().get("players") or {}):
                yield folder


def my_stats_text(user_id, **kwargs):
    texts = []
    for folder in _folders_with(user_id):
        with storage(folder):
            texts.append(qb.my_stats_text(user_id, **(kwargs if folder is None else {})))
    return "\n\n".join(texts[:4]) or "No stats yet. Finish a quiz (/startOpenRank), then send /mystats."


_taken_from = {}


def take_mistakes(user_id):
    result = [], 0
    for folder in _folders_with(user_id):
        with storage(folder):
            result = qb.take_mistakes(user_id)
        if result[0]:
            _taken_from[user_id] = folder
            break
    return result


def restore_mistakes(user_id, questions):
    folder = _taken_from.get(user_id)
    with storage(folder):
        qb.restore_mistakes(user_id, questions)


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

    def _enter(self, job):
        self.lock.acquire()
        self.saved = qb.SCORES_FILE, qb.STATS_FILE, qb.QUIZ_ABORT
        qb.QUIZ_ABORT = job.abort
        if job.folder is not None:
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
    def __init__(self, api, home_id, owner=None, **menu_args):
        self.api, self.home_id, self.owner, self.menu_args = api, home_id, owner, menu_args
        self.home = aq.AdminMenu(api, home_id, **menu_args)
        self.jobs = Jobs()
        self.menus = {}       # menu token -> menu
        self.targets = {}     # (menu chat, menu message) -> target chat

    def say(self, chat_id, text):
        return self.api("sendMessage", {"chat_id": chat_id, "text": text})

    def welcome(self, change):
        chat = change.get("chat") or {}
        old = (change.get("old_chat_member") or {}).get("status")
        new = (change.get("new_chat_member") or {}).get("status")
        if (chat.get("type") == "private" or chat.get("id") == self.home_id
                or old not in ("left", "kicked") or new not in ("member", "administrator")):
            return
        channel = chat.get("type") == "channel"
        name = "@" + chat["username"] if chat.get("username") else chat.get("id")
        how = (f"send me /startOpenRank {name} in a private chat" if channel else "send /startOpenRank here")
        text = (f"\U0001F44B Thanks for adding me! I run quiz polls.\n\n1. Make me an admin.\n2. To start, {how}."
                "\n3. To stop, use /stopOpenRank the same way.\n\n"
                "I keep the name of each admin who runs a quiz and how many quizzes they run.")
        adder = (change.get("from") or {}).get("id")
        if not (channel and adder and self.say(adder, text).ok):
            self.say(chat.get("id"), text)

    def route(self, update):
        """(handled, StartRequest or None)."""
        if update.get("my_chat_member"):
            self.welcome(update["my_chat_member"])
            return True, None
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            parts = str(callback.get("data") or "").split(":")
            menu = self.menus.get(parts[1]) if len(parts) > 2 else None
            if menu is None:
                return False, None
            request = menu.handle(update, busy=self.jobs.busy(menu.group_id))
            if request is not None:
                self.targets[(request.chat_id, request.message_id)] = menu.group_id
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
        if command == "admins":
            if private and user.get("id") == self.owner:
                rows = sorted(load_admins().values(), key=lambda row: -row["runs"])
                lines = [f"{row['name']}: {row['runs']}" for row in rows]
                self.say(chat_id, ("Quizzes run by each admin\n" + "\n".join(lines))[:4000]
                         if lines else "Nobody has run a quiz yet.")
            return True, None
        anonymous = (message.get("sender_chat") or {}).get("id") == chat_id
        if private and len(words) > 1:
            wanted = words[1].rsplit("t.me/", 1)[-1].strip("/")
            if not wanted.startswith(("@", "-")):
                wanted = "@" + wanted
            found = self.api("getChat", {"chat_id": wanted})
            if not found.ok:
                self.say(chat_id, "I cannot find that chat. Add me to it as admin, then send "
                                  "/startOpenRank @itsusername")
                return True, None
            target, private = found.data["result"]["id"], False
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
        menu._on_command(message, self.jobs.busy(target))
        if menu.menu is not None:
            self.menus[menu.menu.token] = menu
            while len(self.menus) > 200:
                self.menus.pop(next(iter(self.menus)))
        return True, None

    def start(self, listener, request):
        """Run this quiz beside any others."""
        target = self.targets.pop((request.chat_id, request.message_id), self.home_id)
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
            clone.chat_id, clone.store, clone.last_path, clone.daily_config = str(target), None, None, None
            clone.persist, clone.menu = True, copy.copy(listener.menu)
            clone.next_quiz_text = lambda: ANOTHER_ROUND
        if clone.persist:
            clone.ran = lambda done: record_admin(done.user_id, done.user_name)
        self.jobs.launch(target, request.name, None if home else folder_of(target),
                         lambda: clone.start(request))
