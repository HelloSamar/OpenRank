# Admin-started quizzes (`/startOpenRank`)

Quizzes are started by **an admin of the group, from Telegram**.

**Quiz moderators.** The bot has no separate "moderator" role: a quiz moderator is simply a Telegram admin of the group. To add one, make the
person an admin, switch **off** every permission you do not want them to have (the bot only checks that they are an admin) and give them
the custom title "Quiz Moderator". The bot recognises a new admin within about a minute. Everybody else can only ask: `/request <topic>`
(or `/contact`) to the bot in a private chat reaches the owner.

How it works:

1. The admin sends `/startOpenRank` (in the group, or to the bot in a private chat).
2. The bot lists the **subjects** as buttons. A subject that belongs to a group (for example *General Studies*) is shown under the
   group's name, marked with `›`: tap the group first, then the subject.
3. The bot lists the **chapters** of the subject: **`00. All chapters combined`** first, then `01. ...`, `02. ...`. The admin taps one.
4. The bot asks **how many questions**: 10, 25, 50, 75 or 100.
5. The bot asks the **time per question**: 10 s, 15 s or 20 s.
6. The bot shows a **summary** ("50 questions · 15 s each · about 14 min. Start this quiz now?"). The admin taps **Start**.
7. The quiz starts. Quiz polls, results, the weekly and monthly leaderboards, streaks and question statistics work as always.

Back and Cancel buttons are on every step. Nothing is started until **Start** is tapped.

**Chapter 00** plays questions from every chapter of the subject (a question that is in two chapters is asked only once). Each subject has
one, even when it has a single chapter. Questions asked recently in any chapter are avoided first, so chapter 00 and the single chapters
share one memory.

**Repeat last:** once a quiz has been started, the first screen has a button "Repeat last: ..." with the same chapter, number of questions and
time (it still asks for the Start tap).

**Stopping a quiz:** an admin sends `/stopOpenRank`. No further questions are posted; the question that is open stays open until its time is
up, then the results of the questions asked so far are posted and counted.

**If the bot stops in the middle of a quiz** (crash, restart, cancelled job): the bot saves its progress after every question. When it starts
again it posts "The quiz bot was restarted during ..." with the results of the questions asked, and counts them, including answers people gave
while the bot was down (those count as the slowest time). A quiz interrupted more than 12 hours ago, or one run in the test chat, is not counted.

## The quiz folders are the menu

The menu is built from the folders in `quizzes/` every time `/startOpenRank` is sent, so a new chapter appears without any other change:

```
quizzes/Computer Awareness/01_Input Output.json            -> Computer Awareness > 01. Input Output
quizzes/General Studies/Biology/01_Cell.json               -> General Studies > Biology > 01. Cell
quizzes/General Studies/Biology/02_Genetics.json           -> General Studies > Biology > 02. Genetics
```

- **Chapters start at 01.** Number them with two digits (`01`, `02`, ... `10`): the buttons are ordered by number.
- **Do not create a `00` file**: `00. All chapters combined` is made by the bot. The check refuses a file numbered 00.
- A group can hold subjects, and groups can hold groups. A folder should hold either chapter files or other folders, not both.
- In the group, a quiz is called "Biology - Chapter 2: Genetics" or "Biology - All chapters combined".
- A chapter with fewer questions than a choice shows **All N** instead (a chapter with 60 questions offers 10, 25, 50 and All 60).
- Questions are picked at random, avoiding ones asked in the last 7 days.

`python admin_quiz.py --dry-run` prints the menu exactly as it will appear (folders, chapters, question counts): run it after changing the folders.

## Before the first real quiz: the preflight check

```
python admin_quiz.py --preflight               (on GitHub: Actions -> Admin Quiz Bot -> Run workflow -> tick "preflight")
python admin_quiz.py --preflight --test-chat   (the same for the test chat)
```

It asks Telegram and looks at your settings, and prints a tick, a warning or a cross for: the token, the group, whether the bot is an admin
there, a webhook or another program that would block the bot, the owner alert address, the quiz files (`check_quizzes.py`), the settings,
`SCORES_SALT` and the heartbeat. Fix every cross before going live. (If this same bot is already running and listening, the "another program
is reading the messages" line is expected.)

## Checking the quiz files

`python check_quizzes.py` (also run by the **Validate quiz files** check on every pull request) fails on: questions Telegram would refuse or the
bot would skip, exam-source tags left in a question, a file numbered 00, two files with the same chapter number in one folder, and unreadable
files. It warns about chapters that do not start at 01 or skip a number, chapters with fewer than 25 questions, files outside a subject folder
or without a number, a folder that holds both chapters and subfolders, and answer options that look merged together. See `CONTRIBUTING.md`.

Edited the wording of questions? Run `python migrate_question_ids.py` (preview) and `--apply`: it keeps each question's statistics instead of
treating it as new. Moving or renaming a file needs nothing.

## Who can use it

Only admins of the group (and the owner, `OWNER_CHAT_ID`). The bot asks Telegram whether the person is an administrator of the group
(`CHAT_ID`); everybody else gets a short "only the admins" answer. Anonymous admins work too. Only one quiz runs at a time: while one is
running, `/startOpenRank` says so and points to `/stopOpenRank`. A menu stops working after 10 minutes without a tap. `/start`, `/quizlists` and
`/contact` get an answer within seconds, and the weekly and monthly leaderboards are posted when due.

## How it runs

The bot is `admin_quiz.py`, run by the **Admin Quiz Bot** workflow (`.github/workflows/admin_bot.yml`): a GitHub job that listens to Telegram
for about 5 h 30 min, then starts the next job. Scores are saved to the repository after every quiz. A 15-minute wake-up restarts it if it
ever stops.

### Cost on GitHub (read this)

An always-listening job keeps one runner busy. **Public repositories: no limit. Private repositories: about 43,000 minutes a month, and
GitHub's free allowance is 2,000**, so it would be billed. Use the variable `ADMIN_BOT_HOURS` to listen only when admins are likely to start a
quiz, for example `06:00-23:00` (India time) uses about 30% fewer minutes; `18:00-23:00` about 80% fewer. Outside the hours the bot does not run
at all and `/startOpenRank` gets no answer.

## Setup

1. Apply these files and push to `main`. Secrets: `BOT_TOKEN`, `CHAT_ID`, `OWNER_CHAT_ID`, `SCORES_SALT` (keep it unchanged or people start new
   leaderboard rows); optional `OWNER_USERNAME`, `GROUP_LINK`, `TEST_CHAT_ID`, `HEARTBEAT_URL`. The bot must be a member of the group and an
   **admin** of it: an admin bot sees every message in the group, which is what makes the command reach it. (A bot that is not an admin only
   sees commands written like `/startOpenRank@YourBotName`.)
2. **Check, then try it:** Actions, **Admin Quiz Bot**, **Run workflow**, tick **preflight** (fix every cross). Then run it again with
   **test_chat** ticked and, in your test chat, send `/startOpenRank` and run a short quiz. Nothing is saved to the leaderboards in test mode.
   `RELEASE_CHECKLIST.md` lists what to try.
3. **Go live:** Actions, **Admin Quiz Bot**, **Run workflow** (untick both). It then keeps itself running.

Settings are repository variables (Settings, Secrets and variables, Actions, Variables). All optional:

| Variable | Default | Meaning |
|---|---|---|
| `ADMIN_BOT_HOURS` | all day | India-time hours the bot listens, e.g. `06:00-23:00` (may cross midnight: `22:00-02:00`) |
| `ADMIN_COUNTS` | `10,25,50,75,100` | the choices for the number of questions (1 to 500, up to 6 choices) |
| `ADMIN_TIMERS` | `10,15,20` | the time choices in seconds (5 to 600, up to 6 choices) |
| `ADMIN_QUIZ_STRATEGY` | `random` | `random` or `hardest` (the questions fewest people got right) |
| `DAILY_QUIZ_TIMES` | `08:00,20:00` | India-time hours of the automatic live quizzes (10 questions, 15 s each). `off` switches them off |
| `DAILY_PRACTICE_TIME` | `10:00` | India-time hour of the automatic practice set (10 questions, no timer, not scored). `off` switches it off |
| `ADMIN_BOT_PAUSED` | | `true` = do nothing and do not restart (also cancel the run in progress) |
| `HEARTBEAT_URL` (secret) | | ping address of a free watcher (healthchecks.io): you are told when the bot stops |

## Good to know

* A job can run 6 hours at most. Every ~5.5 hours the bot hands over to the next job (a few seconds, and nothing sent meanwhile is lost;
  Telegram keeps it). If an admin finishes the menu so close to the hand-over that the quiz would not end in time, the bot says so and asks
  them to send `/startOpenRank` again in 2 minutes.
* A command sent more than 5 minutes before the bot saw it (for example while it was off) is ignored, so an old command never starts a quiz at
  a surprising moment.
* Group admins see `/startopenrank` and `/stopopenrank` when they type "/" in the group (Telegram menus only accept lowercase names; upper/lower
  case does not matter to the bot, so `/startOpenRank` works too). Ordinary members see the normal menu.
* Not an admin? The bot answers once a minute at most, so nobody can spam the group with refusals.
* If the bot says another program is reading its messages, a second copy of the bot is running, or a webhook is set for the bot.
* Admins can start an extra quiz at any time; the daily timetable (below) runs by itself.

## The daily timetable (automatic)

While the bot is listening it runs, every day, India time:

| Time | What |
|---|---|
| 08:00 | a live quiz: 10 questions, 15 seconds each, scored (leaderboards, streaks). Just before it, yesterday's top 3 is posted |
| 10:00 | a practice set: 10 questions posted at once, no timer, not scored, answer any time that day |
| 20:00 | the same kind of live quiz as in the morning |

* The subject is picked at random from the **all chapters combined** quiz of each subject (never one of the last 6 picks), so small chapters
  are no problem. Questions asked recently are skipped, as in every other quiz.
* A slot that the bot misses (it was busy with an admin quiz, or restarting) is still run up to 45 minutes late; after that it is skipped.
* The bot posts and **pins** a "Daily schedule" message once, and edits it if you change the times. It needs the right to pin messages.
* **`/mystats`** (in a private chat with the bot) shows a person's accuracy, streak, strongest subject and the subjects to revise first.
* Once a day the bot counts the group; the weekly summary shows the members and how many of them played.
* **`/mistakes`** (private chat) replays a person's latest wrong answers as untimed quiz polls, 10 at a time, newest first. A question is
  cleared once it has been reviewed, or answered correctly in a later quiz; miss it again and it comes back. Only the question ids are
  stored, under the same hashed person key as the scores (at most 60 per person).
* **Milestones:** after a quiz the bot posts one "🎉 Milestones" message when somebody's streak reaches 3, 7, 14, 30, 50, 100, 200 or 365
  days, or when they beat their own best share of correct answers (after at least 3 quizzes, in quizzes of 5 or more questions).
* **Tidy group:** the short-lived "next quiz" message (and the end of the practice set) is deleted when the next quiz starts, and
  at the latest after 36 hours. Results, leaderboards, milestones and the pinned schedule are never deleted. Set `TIDY_GROUP = False`
  at the top of `admin_quiz.py` to switch this off.
* Run `preflight` to check that the bot listens at those hours (`ADMIN_BOT_HOURS`) and may pin messages.
