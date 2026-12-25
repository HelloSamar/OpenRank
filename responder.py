"""Small command responder for the OpenRank group bot.

quiz_bot.py calls this on every scheduled run (about every 15 minutes), so replies are
batched and can take up to ~15 minutes (longer while a quiz is being posted).

Commands (the same list you give to BotFather, see COMMANDS):
    /start      asks the person to join the group (hyperlinked)
    /quizlists  every stored quiz: its name and number of questions
    /contact    ask for a quiz on a topic or subject, or write to the owner: opens a direct
                chat with the owner (button) and also passes a written message on
(/request still works as another name for /contact.)

The owner can answer a forwarded message simply by replying to it in the bot's chat: the
reply is passed on to the person. Only the owner's replies are relayed.

This module needs only the standard library. It talks to Telegram through the
`api(method, payload)` function it is given and never imports quiz_bot.
"""

import html
import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("quiz_bot")

MISTAKES_POLL_GAP = 0.6          # seconds between the polls of /mistakes (Telegram sends them in order)
NO_MISTAKES_TEXT = ("\U0001F389 Nothing to review right now. Wrong answers from the live quizzes show up here, and a "
                    "question disappears once you answer it correctly later or review it.")
COMMANDS: List[Tuple[str, str]] = [
    ("start", "How OpenRank works and how to join"),
    ("mystats", "Your accuracy, streak and weakest topics"),
    ("mistakes", "Replay the questions you got wrong"),
    ("quizlists", "See all quizzes and how many questions each has"),
    ("contact", "Request a quiz or chat with the owner directly"),
]

GROUP_URL = "https://t.me/OpenRank"      # the group /start sends people to

MAX_TEXT_LENGTH = 1000          # longest message that is forwarded
MAX_PER_USER = 5                # commands answered per person per RATE_WINDOW_SECONDS (spam guard)
RATE_WINDOW_SECONDS = 60
MAX_RELAY_LENGTH = 3500         # longest owner reply that is passed on

START_TEXT = ('\U0001F44B Hi {name}! Welcome to <b>OpenRank</b> \u2013 quick daily quizzes for SSC, Railway and '
              'Banking aspirants.\n\n'
              '{schedule}'
              '\U0001F3AF Scoring: +2 for a correct answer, \u22120.5 for a wrong one, skipping is free.\n'
              '\U0001F3C6 A weekly leaderboard every Sunday and a \U0001F525 streak for playing every day.\n\n'
              '{next_line}'
              '\U0001F449 <a href="{url}">Join the group</a> and play along.\n\n'
              '\U0001F4CA /mystats \u2013 your accuracy, streak and weakest topics\n'
              '\U0001F501 /mistakes \u2013 replay the questions you got wrong\n'
              '\U0001F4DA /quizlists \u2013 everything you can practise\n\n'
              '\u25B6\uFE0F /startOpenRank \u2013 run a quiz for yourself, here\n'
              'For your group: {group}\n'
              'For your channel: add me as admin, then send me /startOpenRank @channelusername here.')

CONTACT_MARKER = "\u2709\uFE0F Message to the owner"     # first line of the reply prompt
MENU_MARKER = "\u2709\uFE0F Contact the owner"           # first line of the contact menu
OLD_REQUEST_MARKER = "\U0001F4DD Quiz request"            # prompts sent by an earlier version
PROMPT_HEADINGS = {CONTACT_MARKER, MENU_MARKER, OLD_REQUEST_MARKER}

CONTACT_PROMPT = (
    f"{CONTACT_MARKER}\n\n"
    "Reply to this message with what you would like to tell the owner. Want a quiz on a "
    "specific exam topic or subject? Write that here too.\n"
    "Example: SSC CGL \u2013 Reasoning \u2013 syllogisms")
CONTACT_PLACEHOLDER = "Your message to the owner"
CONTACT_MENU_TEXT = (
    f"{MENU_MARKER}\n\n"
    "Want a quiz on a specific exam topic or subject, or have a question?\n\n"
    "Tap the button below to chat with the owner directly.\n"
    "The owner will respond soon! Thanks for reaching out. Please share with friends so we can grow together!")
CONTACT_DIRECT_TEXT = (
    f"{MENU_MARKER}\n\n"
    "Want a quiz on a specific exam topic or subject, or have a question? "
    "Tap the button below to chat with the owner directly.")
CONTACT_BUTTON = "\U0001F4AC Chat with the owner"
NOTE_HEADING = "\u2709\uFE0F Message"
SENT_TEXT = "\u2705 Your message was sent to the owner. If they reply, you will get it here."
UNAVAILABLE_TEXT = "Sorry, this is not available right now. Please try again later."
HINT_TEXT = "I only understand commands. Try /start, /startOpenRank, /mystats, /mistakes, /quizlists or /contact."

TAG = re.compile(r"#u(\d+)")

ApiFunc = Callable[[str, Dict[str, Any]], Any]


def parse_command(text: str) -> Tuple[str, str]:
    """'/request@MyBot SSC CGL' -> ('request', 'SSC CGL'); ordinary text -> ('', text)."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return "", stripped
    head, _, rest = stripped.partition(" ")
    return head[1:].split("@", 1)[0].lower(), rest.strip()


def wanted(update: Dict[str, Any]) -> bool:
    """True for message updates worth keeping: private chats, commands and replies.

    Used to keep ordinary group chatter (if the bot can see it) out of memory.
    """
    message = update.get("message")
    if not isinstance(message, dict):
        return False
    chat = message.get("chat")
    text = message.get("text")
    if not isinstance(chat, dict) or not isinstance(text, str):
        return False
    return (chat.get("type") == "private" or text.lstrip().startswith("/")
            or isinstance(message.get("reply_to_message"), dict))


def display_name(user: Dict[str, Any]) -> str:
    name = " ".join(str(user[k]) for k in ("first_name", "last_name") if user.get(k))
    return name or str(user.get("username") or user.get("id"))


class Responder:
    def __init__(self, api: ApiFunc, quiz_list_text: Callable[[], str],
                 owner_id: Optional[int] = None, max_per_user: int = MAX_PER_USER,
                 owner_username: Optional[str] = None,
                 my_stats_text: Optional[Callable[[int], str]] = None,
                 schedule_lines: Optional[Callable[[], str]] = None,
                 next_line: Optional[Callable[[], str]] = None,
                 mistakes_provider: Optional[Callable[[int], Tuple[List[Tuple[str, List[str], int, str]], int]]] = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 mistakes_restore: Optional[Callable[[int, List[Tuple[str, List[str], int, str]]], None]] = None):
        self.clock = clock
        self.mistakes_restore = mistakes_restore        # (user id, unsent questions) -> keep them for later
        self.api = api
        self.quiz_list_text = quiz_list_text
        self.my_stats_text = my_stats_text              # user id -> the /mystats reply
        self.schedule_lines = schedule_lines            # the daily timetable, for /start
        self.next_line = next_line                      # "Next quiz: today at 8:00 PM IST"
        self.mistakes_provider = mistakes_provider      # user id -> (questions to replay, how many are left)
        self.sleep = sleep
        self.owner_id = owner_id
        self.owner_username = owner_username
        self.max_per_user = max_per_user
        self.recent: Dict[int, List[float]] = {}
        self._redirected: Set[int] = set()
        self._username: Optional[str] = None

    # ----- sending -------------------------------------------------------- #
    def say(self, chat_id: int, text: str, force_reply: Optional[str] = None,
            html_text: bool = False, button: Optional[Tuple[str, str]] = None) -> bool:
        payload: Dict[str, Any] = {"chat_id": chat_id, "text": text}
        if html_text:
            payload["parse_mode"] = "HTML"
            payload["link_preview_options"] = {"is_disabled": True}
        if force_reply:
            payload["reply_markup"] = {"force_reply": True,
                                       "input_field_placeholder": force_reply}
        elif button:
            payload["reply_markup"] = {"inline_keyboard": [[{"text": button[0],
                                                              "url": button[1]}]]}
        result = self.api("sendMessage", payload)
        if not result.ok:
            logger.warning("Could not message chat %s: %s", chat_id,
                           getattr(result, "description", ""))
        return bool(result.ok)

    def username(self) -> Optional[str]:
        if self._username is None:
            result = self.api("getMe", {})
            info = result.data.get("result") if result.ok else None
            self._username = (info.get("username") or "") if isinstance(info, dict) else ""
        return self._username or None

    # ----- main entry ----------------------------------------------------- #
    def handle(self, update: Dict[str, Any]) -> None:
        message = update.get("message")
        if not isinstance(message, dict):
            return
        chat, user, text = message.get("chat"), message.get("from"), message.get("text")
        if (not isinstance(chat, dict) or not isinstance(chat.get("id"), int)
                or not isinstance(user, dict) or not isinstance(user.get("id"), int)
                or user.get("is_bot") or not isinstance(text, str)):
            return
        private = chat.get("type") == "private"
        target = (text.split() or [""])[0].partition("@")[2]
        if not private and target and text.lstrip().startswith("/"):
            name = self.username()
            if name and target.lower() != name.lower():
                return                                # a command for another bot

        if private and self.owner_id is not None and user["id"] == self.owner_id \
                and self._relay_owner_reply(message):
            return

        command, rest = parse_command(text)
        if command == "request":
            command = "contact"                      # the old name still works
        is_reply = self._is_prompt_reply(message)
        if not command and not is_reply:
            if private:
                self._counted(user, lambda: self.say(chat["id"], HINT_TEXT))
            return                                    # ordinary chatter elsewhere: ignore

        if not private:
            if command in dict(COMMANDS):
                self._redirect(chat["id"])
            return

        if command == "start":
            self._counted(user, lambda: self.say(chat["id"], self.start_text(user), html_text=True))
        elif command == "mystats":
            self._counted(user, lambda: self.say(chat["id"], self._stats_reply(user["id"])))
        elif command == "mistakes":
            self._counted(user, lambda: self._mistakes(user["id"], chat["id"]))
        elif command == "quizlists":
            self._counted(user, lambda: self.say(chat["id"], self.quiz_list_text()))
        elif command == "contact":
            self._counted(user, lambda: self._contact(user, chat["id"], rest))
        elif command:
            self._counted(user, lambda: self.say(chat["id"], HINT_TEXT))
        else:                                         # a reply to one of our messages
            self._counted(user, lambda: self._contact(user, chat["id"], text))

    # ----- helpers -------------------------------------------------------- #
    def start_text(self, user: Dict[str, Any]) -> str:
        """The /start reply: what OpenRank is, when quizzes happen, how scoring works, how to join."""
        def piece(source: Optional[Callable[[], str]]) -> str:
            try:
                text = source() if source is not None else ""
            except Exception:
                logger.exception("Could not build part of the /start reply.")
                text = ""
            return html.escape(text) + "\n\n" if text else ""
        schedule = piece(self.schedule_lines)
        group = ("add me as admin to get the daily quizzes there; admins run more with /startOpenRank." if schedule
                 else "add me as admin and send /startOpenRank there.")
        return START_TEXT.format(name=html.escape(str(user.get("first_name") or "there")), url=GROUP_URL,
                                 schedule=schedule, next_line=piece(self.next_line), group=group)

    def _mistakes(self, user_id: int, chat_id: int) -> None:
        """/mistakes: replay the latest wrong answers as untimed quiz polls (the reviewed ones are cleared)."""
        if self.mistakes_provider is None:
            self.say(chat_id, UNAVAILABLE_TEXT)
            return
        try:
            questions, left = self.mistakes_provider(user_id)
        except Exception:
            logger.exception("Could not build /mistakes for user %s.", user_id)
            self.say(chat_id, UNAVAILABLE_TEXT)
            return
        if not questions:
            self.say(chat_id, NO_MISTAKES_TEXT)
            return
        total = len(questions)
        self.say(chat_id, f"\U0001F501 Your {total} latest mistake{'s' if total != 1 else ''}. No timer, not scored: "
                          "take your time. Reviewed questions are cleared; miss one again in a quiz and it comes back.")
        for position, (question, options, correct_index, explanation) in enumerate(questions, start=1):
            prefix = f"Review {position}/{total}: "
            payload = {"chat_id": chat_id, "type": "quiz", "is_anonymous": True, "options": list(options),
                       "question": prefix + question if len(prefix + question) <= 300 else question,
                       "correct_option_id": correct_index}
            if explanation:
                payload["explanation"] = explanation
            if not self.api("sendPoll", payload).ok:
                if self.mistakes_restore is not None:
                    self.mistakes_restore(user_id, questions[position - 1:])
                self.say(chat_id, "\u26A0\uFE0F I could not send every question. Please send /mistakes again later.")
                return
            if position < total:
                self.sleep(MISTAKES_POLL_GAP)
        self.say(chat_id, (f"{left} more mistake{'s' if left != 1 else ''} waiting: send /mistakes again."
                           if left else "That was all of them. Keep playing!"))

    def _stats_reply(self, user_id: int) -> str:
        if self.my_stats_text is None:
            return UNAVAILABLE_TEXT
        try:
            return self.my_stats_text(user_id)
        except Exception:
            logger.exception("Could not build /mystats for user %s.", user_id)
            return UNAVAILABLE_TEXT

    def _counted(self, user: Dict[str, Any], action: Callable[[], Any]) -> None:
        now = self.clock()
        recent = [t for t in self.recent.get(user["id"], []) if now - t < RATE_WINDOW_SECONDS]
        if len(recent) >= self.max_per_user:
            self.recent[user["id"]] = recent
            logger.warning("Too many commands from user %s; ignoring this one.", user["id"])
            return
        self.recent[user["id"]] = recent + [now]
        action()

    @staticmethod
    def _is_prompt_reply(message: Dict[str, Any]) -> bool:
        """True when this message answers one of our contact prompts."""
        reply = message.get("reply_to_message")
        if not isinstance(reply, dict):
            return False
        sender = reply.get("from")
        original = reply.get("text")
        if not isinstance(sender, dict) or not sender.get("is_bot") \
                or not isinstance(original, str):
            return False
        # Only the exact heading counts: a forwarded note ("... #u42") is not a prompt.
        return original.split("\n", 1)[0] in PROMPT_HEADINGS

    def _redirect(self, chat_id: int) -> None:
        if chat_id in self._redirected:
            return
        self._redirected.add(chat_id)
        name = self.username()
        where = f"https://t.me/{name}" if name else "a private chat with me"
        self.say(chat_id, f"Please send this command to me in a private chat: {where}")

    def _direct_chat_link(self) -> Optional[str]:
        return f"https://t.me/{self.owner_username}" if self.owner_username else None

    def _contact(self, user: Dict[str, Any], chat_id: int, text: str) -> None:
        """/contact: text is passed on to the owner; no text offers the ways to reach them."""
        text = text.strip()
        link = self._direct_chat_link()
        button = (CONTACT_BUTTON, link) if link else None
        if not text:
            if self.owner_id is not None and button:
                self.say(chat_id, CONTACT_MENU_TEXT, button=button)
            elif self.owner_id is not None:
                self.say(chat_id, CONTACT_PROMPT, force_reply=CONTACT_PLACEHOLDER)
            elif button:
                self.say(chat_id, CONTACT_DIRECT_TEXT, button=button)
            else:
                self.say(chat_id, UNAVAILABLE_TEXT)
            return
        if len(text) > MAX_TEXT_LENGTH:
            self.say(chat_id, f"That is too long. Please keep it under {MAX_TEXT_LENGTH} "
                              "characters and send it again.")
            return
        if self.owner_id is None:
            logger.warning("A message from user %s (%s) could not be forwarded: OWNER_CHAT_ID "
                           "is not set.", user["id"], display_name(user))
            if button:
                self.say(chat_id, CONTACT_DIRECT_TEXT, button=button)
            else:
                self.say(chat_id, UNAVAILABLE_TEXT)
            return
        handle = f" (@{user['username']})" if user.get("username") else ""
        note = (f"{NOTE_HEADING} #u{user['id']}\n"
                f"From: {display_name(user)}{handle} \u00B7 id {user['id']}\n\n{text}\n\n"
                "\u21A9\uFE0F Reply to this message to answer.")
        if self.say(self.owner_id, note):
            self.say(chat_id, SENT_TEXT)
        else:
            logger.error("Could not deliver a message to the owner. The owner must open the bot "
                         "and press START once, and OWNER_CHAT_ID must be their user id.")
            if button:
                self.say(chat_id, CONTACT_DIRECT_TEXT, button=button)
            else:
                self.say(chat_id, UNAVAILABLE_TEXT)

    def _relay_owner_reply(self, message: Dict[str, Any]) -> bool:
        """Pass the owner's reply to a forwarded note on to the person. True if it was one."""
        reply = message.get("reply_to_message")
        text = message.get("text")
        if not isinstance(reply, dict) or not isinstance(text, str):
            return False
        sender = reply.get("from")
        original = reply.get("text")
        if not isinstance(sender, dict) or not sender.get("is_bot") \
                or not isinstance(original, str):
            return False
        match = TAG.search(original.split("\n", 1)[0])
        if match is None:
            return False
        delivered = self.say(int(match.group(1)),
                             "\U0001F4AC Reply from the owner:\n\n" + text[:MAX_RELAY_LENGTH])
        self.say(self.owner_id or 0, "\u2705 Sent." if delivered else
                 "\u26A0\uFE0F Could not deliver (the person may have blocked the bot).")
        return True
