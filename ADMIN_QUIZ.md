# Admin-started quizzes (`/startOpenRank`)

Instead of quizzes starting by themselves, **an admin of the group starts a quiz from Telegram**:

1. The admin sends `/startOpenRank` (in the group, or to the bot in a private chat).
2. The bot lists the **subjects** as buttons. The admin taps one.
3. The bot lists the **chapters** of that subject (chapter number and name). The admin taps one.
4. The bot asks **how many questions**: 25, 50, 75 or 100.
5. The bot asks the **time per question**: 10 s, 15 s or 20 s.
6. The bot shows a **summary** ("50 questions · 15 s each · about 14 min. Start this quiz now?"). The admin taps **Start**.
7. The quiz starts. Everything else works as before: quiz polls, results, the weekly and monthly
   leaderboards, streaks and question statistics.

Back and Cancel buttons are on every step. Nothing is started until **Start** is tapped.

**Repeat last:** once a quiz has been started, the first screen of `/startOpenRank` has a button
"Repeat last: ..." with the same chapter, number of questions and time (it still asks for the Start tap).

**Stopping a quiz:** an admin sends `/stopOpenRank`. No further questions are posted; the question that is open
stays open until its time is up, then the results of the questions asked so far are posted and counted.

**If the bot stops in the middle of a quiz** (crash, restart, cancelled job): the bot saves its progress after every
question. When it starts again it posts "The quiz bot was restarted during ..." with the results of the questions that
were asked, and counts them, including answers people gave while the bot was down (those count as the slowest time).
A quiz interrupted more than 12 hours ago, or one run in the test chat, is not counted.

## Naming the quiz files

The subjects and chapters come from the file names in `quizzes/`. Name each chapter's file like this, with
**underscores between three parts**:

```
Subject Name_Chapter No_Chapter Name.json
```

| File name | Subject | Chapter button | Shown in the group |
|---|---|---|---|
| `Biology_1_Cell Structure.json` | Biology | 1. Cell Structure | Biology – Chapter 1: Cell Structure |
| `Biology_2_Genetics.json` | Biology | 2. Genetics | Biology – Chapter 2: Genetics |
| `Static GK_10_Ancient India.json` | Static GK | 10. Ancient India | Static GK – Chapter 10: Ancient India |

* Subjects are sorted A to Z, chapters by number (2 comes before 10).
* The middle part must be a whole number. Spaces and special characters are fine in the other two parts.
  The subject name must be written the same way in every file of that subject (upper/lower case does not matter).
* Files that do not follow this (for example the current `Biology.json` or `Idioms_idm.json`) still work: each
  appears as a subject of its own with one entry, **All questions**. A subject with only one entry skips the
  chapter step. So you can rename the files one subject at a time. (If you keep `Biology.json` and also add
  `Biology_1_...` files, **All questions** is listed after the numbered chapters.)
* A chapter with fewer questions than a choice shows **All N** instead (a chapter with 60 questions offers
  25, 50 and All 60). Questions are picked at random, avoiding ones asked in the last 7 days.
* The same names appear in `/quizlists` and in the quiz messages, so rename the files and everything follows.
  If you rename a file that already has scores or statistics, run `python quiz_bot.py --rename OLD NEW` so its
  history goes with it.

`python admin_quiz.py --dry-run` prints the subjects, the chapters and the question counts exactly as the menu
will list them: run it after renaming files.

## Who can use it

Only admins of the group (and the owner, `OWNER_CHAT_ID`). The bot asks Telegram whether the person is an
administrator of the group (`CHAT_ID`); everybody else gets a short "only the admins" answer. Anonymous
admins work too. Only one quiz runs at a time: while one is running, `/startOpenRank` answers "a quiz is
running right now". A menu stops working after 10 minutes without a tap. `/start`, `/quizlists` and `/contact`
now get an answer within seconds, and the weekly and monthly leaderboards are still posted when due.

## Before the first real quiz: the preflight check

```
python admin_quiz.py --preflight               (on GitHub: Actions -> Admin Quiz Bot -> Run workflow -> tick "preflight")
python admin_quiz.py --preflight --test-chat   (the same for the test chat)
```

It asks Telegram and looks at your settings, and prints a tick, a warning or a cross for: the token, the group, whether the
bot is an admin there, a webhook or another program that would block the bot, the owner alert address, the quiz files
(`check_quizzes.py`), the settings, `SCORES_SALT`, and the heartbeat. Fix every cross before going live.
(If this same bot is already running and listening, the "another program is reading the messages" line is expected.)

## Checking the quiz files

`python check_quizzes.py` (also run by the **Validate quiz files** check on every pull request) fails on: questions Telegram
would refuse or the bot would skip, exam-source tags left in a question, two files for one chapter, and unreadable files.
It warns about chapters with fewer than 25 questions, file names that look like chapter files but are not, and answer
options that look merged together. See CONTRIBUTING.md.

Edited the wording of questions? Run `python migrate_question_ids.py` (preview) and `--apply`: it keeps each question's
statistics and queue place instead of treating it as new.

## How it runs (important)

Telegram only talks to a program that is running right then, and a button has to be answered within a
second or two. So this bot **listens all the time**. It is `admin_quiz.py`, and it runs either

* **on GitHub Actions** (`.github/workflows/admin_bot.yml`): a job that listens for about 5 h 30 min and
  then starts the next job. Scores are saved to the repository after every quiz; or
* **on any computer or server**: `python admin_quiz.py` (needs `BOT_TOKEN` and `CHAT_ID`; set
  `OWNER_CHAT_ID` too). This is the cheapest and most reliable way. **HOSTING.md** has the steps for a server
  (systemd or Docker, backups, updates) and for the heartbeat that tells you when the bot has stopped.

### Cost on GitHub (read this)

An always-listening job keeps one runner busy. **Public repositories: no limit. Private repositories:
about 43,000 minutes a month, and GitHub's free allowance is 2,000**, so it would be billed. Use the
variable `ADMIN_BOT_HOURS` to listen only when admins are likely to start a quiz, for example
`06:00-23:00` (India time) uses about 30% fewer minutes; `18:00-23:00` about 80% fewer. Outside the hours the
bot does not run at all and `/startOpenRank` gets no answer.

## Setup

1. **The old automatic quizzes are switched off for you.** Telegram lets only one program per bot read its messages. The
   **Admin Quiz Bot** workflow disables the **Quiz Scheduler** and the **Quiz Marathon** workflows each time it starts (set
   `ADMIN_BOT_KEEP_OTHERS` to `true` to prevent that). To bring one back later, enable it in the Actions tab.
2. Apply these files and push to `main`. Secrets are the same as before (`BOT_TOKEN`, `CHAT_ID`,
   `OWNER_CHAT_ID`, optionally `OWNER_USERNAME`, `GROUP_LINK`, `SCORES_SALT`, `TEST_CHAT_ID`). Keep
   `SCORES_SALT` unchanged or people start new leaderboard rows. The bot must be a member of the group and,
   as now, an **admin** of it: an admin bot sees every message in the group, which is what makes the command
   reach it. (A bot that is not an admin only sees commands written like `/startOpenRank@YourBotName`.)
3. **Check, then try it:** Actions, **Admin Quiz Bot**, **Run workflow**, tick **preflight** (fix every cross). Then run it
   again with **test_chat** ticked and, in your test chat, send `/startOpenRank` and run a short quiz. Nothing is saved to
   the leaderboards in test mode. RELEASE_CHECKLIST.md lists what to try.
4. **Go live:** Actions, **Admin Quiz Bot**, **Run workflow** (untick test_chat). It then keeps itself running;
   a 15-minute wake-up restarts it if it ever stops.

Settings are repository variables (Settings, Secrets and variables, Actions, Variables). All optional:

| Variable | Default | Meaning |
|---|---|---|
| `ADMIN_BOT_HOURS` | all day | India-time hours the bot listens, e.g. `06:00-23:00` (may cross midnight: `22:00-02:00`) |
| `ADMIN_COUNTS` | `25,50,75,100` | the choices for the number of questions (1 to 500, up to 6 choices) |
| `ADMIN_TIMERS` | `10,15,20` | the time choices in seconds (5 to 600, up to 6 choices) |
| `ADMIN_QUIZ_STRATEGY` | `random` | `random` or `hardest` (the questions fewest people got right) |
| `ADMIN_BOT_PAUSED` | | `true` = do nothing and do not restart (also cancel the run in progress) |
| `ADMIN_BOT_KEEP_OTHERS` | | `true` = do not switch off the Quiz Scheduler and the Quiz Marathon |
| `HEARTBEAT_URL` (secret) | | ping address of a free watcher (healthchecks.io): you are told when the bot stops |

## Good to know

* A job can run 6 hours at most. Every ~5.5 hours the bot hands over to the next job (a few seconds, and
  nothing sent meanwhile is lost; Telegram keeps it). If an admin finishes the menu so close to the hand-over
  that the quiz would not end in time, the bot says so and asks them to send `/startOpenRank` again in 2 minutes.
* A command sent more than 5 minutes before the bot saw it (for example while it was off) is ignored, so an old
  command never starts a quiz at a surprising moment.
* Telegram's "/" menu only accepts lowercase command names, so `/startOpenRank` is not in that menu. Typing it
  works (upper/lower case does not matter to the bot: `/startopenrank` works too). Tell your admins the command.
* Not an admin? The bot answers once a minute at most, so nobody can spam the group with refusals.
* If the bot says another program is reading its messages, the Quiz Scheduler or Quiz Marathon is still on
  (step 1), or a webhook is set for the bot.
* Nothing is scheduled in this mode: the admins decide when a quiz runs.
