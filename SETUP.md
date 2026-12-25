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

The home group's admins can practise alone with `/quiz` in a private chat. A "quiz moderator" is simply a
Telegram admin; switch off any admin permission you do not want them to have.

## Every group gets the same

The home group (`CHAT_ID`) and every group where the bot is made an admin get:

| Time (India) | What |
|---|---|
| 8:00 AM | live quiz: 10 questions, 15 s each (yesterday's top 3 is posted just before) |
| 10:00 AM | practice set: 10 polls, no timer, not scored |
| 8:00 PM | live quiz, like the morning one |

plus a pinned schedule, the weekly leaderboard (Sunday 7:00 PM) and the monthly one (last day, 7:00 PM).
Each group has its own scores; `/mystats` adds them up for the person.

* A group's admins switch its daily quizzes off or on with the button at the bottom of the first menu screen.
* A group is added when the bot is made admin there, or when an admin there uses `/startOpenRank`.
  For a group that added the bot earlier, do one of the two once. Removing the bot, or its admin rights, ends it.
* A slot that could not run (busy or restarting) is run up to 45 minutes late, then skipped.
* The subject is random, never one of the last 6, drawn from that subject's "All chapters combined".
* The pinned schedule needs the right to pin messages.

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
| `DAILY_QUIZ_TIMES` | `08:00,20:00` | live quiz times, India time (`off` = none) |
| `DAILY_PRACTICE_TIME` | `10:00` | practice set time (`off` = none) |
| `ADMIN_COUNTS` | `10,25,50,75,100` | choices for the number of questions |
| `ADMIN_TIMERS` | `10,15,20` | choices for the seconds per question |
| `ADMIN_QUIZ_STRATEGY` | `random` | or `hardest` |
| `ADMIN_BOT_HOURS` | all day | hours the bot listens, e.g. `06:00-23:00` |
| `ADMIN_BOT_PAUSED` | | `true` = stop (also cancel the running job) |
| `DISABLE_COMMANDS` | | `true` = no `/start`, `/mystats`, `/mistakes`, `/quizlists`, `/contact` |

For 10:00 AM to be a third scored quiz, set `DAILY_QUIZ_TIMES=08:00,10:00,20:00` and
`DAILY_PRACTICE_TIME=off`. Marks, leaderboard days and other defaults are at the top of `quiz_bot.py`.

## Running it

* The **Admin Quiz Bot** job listens for about 5.5 hours, then starts the next one; a 15-minute wake-up
  restarts it if it stops. A public repository has no minutes limit. A private one would use about 43,000
  minutes a month (2,000 are free): limit it with `ADMIN_BOT_HOURS`. No daily quiz runs outside those hours.
* **Alerts** go to `OWNER_CHAT_ID`: a quiz that could not be loaded or posted, a failed leaderboard,
  another program using the token.
* **Heartbeat:** `HEARTBEAT_URL` (for example from healthchecks.io, period 5 minutes) tells you when the bot
  stops or hangs.
* **A stop in the middle of a quiz:** a normal stop or cancel posts the results so far, if there is time.
  After a crash, the home group's quiz is recovered when the bot runs on your own computer or server
  (`python admin_quiz.py`); on GitHub a crashed job loses that progress.

## Data

`scores.json` and `stats.json` (home group), `chats/<code>/` (every other chat), `admins.json` and
`alerts.json` are written by the bot and committed after each quiz. Do not edit them while it runs.
People are stored under a keyed hash, **with their Telegram name**; group ids are scrambled. In a public
repository anyone can read the names, so weigh that before you have real members.
