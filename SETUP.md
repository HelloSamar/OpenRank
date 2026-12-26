# OpenRank: setup and operations

`README.md` is the public description. This is the guide for the owner and the admins.

## For admins (in Telegram)

`/startOpenRank` opens the menu: subject, chapter, number of questions, time per question, then **Start**.
The menu shows where the quiz will be posted. Once a quiz has run there, it also offers **Repeat last**.
`/stopOpenRank` stops the running quiz; the questions already asked are scored.

| Where you send it | Where the quiz runs |
|---|---|
| In a group (you are its admin) | that group |
| In a private chat with the bot | your own chat (the home group's admins: the home group) |
| `/startOpenRank @name` in a private chat | that channel or group (you are its admin) |

A "quiz moderator" is simply a Telegram admin; switch off any admin permission you do not want them to have.
In a channel, post `/startOpenRank` or `/stopOpenRank` in the channel itself. Subscribers see those posts and
the menu, but only admins can use the buttons. (`/quiz` and `/admins` still work but are not listed.)

## Posts the bot makes by itself

| When (India) | What | Where |
|---|---|---|
| 7:59 AM | reminder to practise (up to 45 minutes late if restarting) | every chat in `subscriptions.json` |
| Sunday 7:00 PM | weekly leaderboard | each group |
| Last day of the month, 7:01 PM | monthly leaderboard | each group |

A private chat is added to the list the first time it writes to the bot.

## Limits, free period and subscriptions

`limits.json` holds the settings. Edit it on GitHub:

| Setting | Default | Meaning |
|---|---|---|
| `group` / `channel`: `min_members`, `max_members` | 1, 100000 | outside this range no quiz starts (Telegram's count includes the bot) |
| `private` / `group` / `channel`: `questions_per_day`, `quizzes_per_day` | 1000, 1000 | given to new chats |
| `free_days` | 7 | free period of a new chat, counting the first day |
| `block_after_free_period` | true | `false` = nobody is stopped |
| `readable_ids` | false | `true` = new rows show the real id and a person's @username (private repository only) |
| `reminder_time`, `reminder_text` | 07:59 | `off` switches the reminder off |

`subscriptions.json` is created by the bot, one row per chat. Someone who is stopped is told to send
`/contact plan <code>`; the code is the row's name in the file. You can also find a chat by `name`. Change:

* `end`: the last allowed day (`YYYY-MM-DD`), or `null` for no end. The home group and owner start with `null`.
* `questions_per_day`, `quizzes_per_day`: this chat's limits. You may also add `min_members` / `max_members`.

Do not delete a row to block a chat (it would be added again with a new free week): set `end` to a past day.
The bot picks up your edits within about 15 minutes. Today's counts are in `usage.json`; do not edit it.
`/mistakes` replays are not counted.

## Quiz files

```
quizzes/Computer Awareness/01_Introduction.json        subject folder / numbered chapter file
quizzes/General Studies/Biology/02_Genetics.json       group folder / subject folder / chapter file
```

The menu follows the folders. Number chapters from 01; `00. All chapters combined` is made by the bot.
Each file is a list of `["Question?", ["option A", "option B"], correct_index, "optional explanation"]`, the
index starting at 0. Limits: question 288 characters, 2 to 10 different options of 100, explanation 200.

Check before committing:

```
python check_quizzes.py                    # errors must be fixed; warnings are advice
python admin_quiz.py --dry-run             # the menu as admins will see it
python migrate_question_ids.py [--apply]   # after editing question wording: keeps their statistics
python -m unittest discover -s tests       # after changing code
```

Use a pull request and merge when the **Validate quiz files** check is green.

## Setup on GitHub

1. Create the bot with @BotFather, add it to your group and make it an **admin**.
2. Repository → Settings → Secrets and variables → Actions → **Secrets**: `BOT_TOKEN`, `CHAT_ID` (the group's
   id, like `-1001234567890`), `OWNER_CHAT_ID` (your numeric id), `SCORES_SALT` (long random text; **never
   change it**, or people start new leaderboard rows and other groups must be added again).
   Optional: `TEST_CHAT_ID`, `GROUP_LINK`, `OWNER_USERNAME`, `HEARTBEAT_URL`.
3. Settings → Actions → General → Workflow permissions: **Read and write**.
4. Actions → **Admin Quiz Bot** → Run workflow with **preflight** ticked and fix every cross. Run it with
   **test_chat** ticked and try a short quiz in the test group (nothing is saved). Then run it without ticks.

Press **START** in your own chat with the bot, so it can send you alerts. Never run a second copy of the bot
or set a webhook: Telegram lets only one program read a bot's messages.

Optional **variables** (same settings page):

| Variable | Default | Meaning |
|---|---|---|
| `ADMIN_COUNTS` | `10,25,50,75,100` | choices for the number of questions |
| `ADMIN_TIMERS` | `10,15,20,30,60` | choices for the seconds per question |
| `ADMIN_QUIZ_STRATEGY` | `random` | or `hardest` |
| `ADMIN_BOT_HOURS` | all day | hours the bot listens, e.g. `06:00-23:00` |
| `ADMIN_BOT_PAUSED` | | `true` = stop (also cancel the running job) |
| `DISABLE_COMMANDS` | | `true` = no `/start`, `/mystats`, `/mistakes`, `/quizlist`, `/contact` |

Marks, leaderboard days and other defaults are at the top of `quiz_bot.py`.

## Running it

* The **Admin Quiz Bot** job listens for about 5.5 hours, then starts the next one; a 15-minute wake-up
  restarts it if it stops. A public repository has no minutes limit. A private one would use about 43,000
  minutes a month (2,000 are free): limit it with `ADMIN_BOT_HOURS`. The reminder and leaderboards are not sent outside those hours.
* **Alerts** go to `OWNER_CHAT_ID`: a quiz that could not be loaded or posted, a failed leaderboard,
  another program using the token.
* **Heartbeat:** `HEARTBEAT_URL` (for example from healthchecks.io, period 5 minutes) tells you when the bot
  stops or hangs.
* **A stop in the middle of a quiz:** a normal stop or cancel posts the results so far, if there is time.
  After a crash, the home group's quiz is recovered when the bot runs on your own computer or server
  (`python admin_quiz.py`); on GitHub a crashed job loses that progress.

## Data

`scores.json` and `stats.json` (home group), `chats/<code>/` (every other chat), `admins.json` and
`alerts.json`, `usage.json` and `subscriptions.json` are written by the bot and committed. Do not edit them while
it runs, except `subscriptions.json` (above).
People are stored under a keyed hash, **with their Telegram name**; group ids are scrambled. In a public
repository anyone can read the names, so weigh that before you have real members.
