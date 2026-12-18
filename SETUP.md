# OpenRank - setup and operations guide

(`README.md` stays the public description. This file is the technical guide. `ADMIN_QUIZ.md` describes what admins
do in Telegram; `CONTRIBUTING.md` how to change quizzes safely.)

## How it works

Quizzes are started by **admins, from Telegram**: an admin sends `/startOpenRank`, taps the subject, the chapter, the number of
questions and the time per question, and confirms. The bot lives in a GitHub Actions job that listens to Telegram all the time
(`.github/workflows/admin_bot.yml`); there is no server to run and nothing is scheduled.

Each question is a poll with a countdown; the next poll appears when the previous one closes. After the last poll the bot posts the
result, adds the marks to the weekly and monthly totals, every Sunday at 7:00 PM IST posts the weekly leaderboard, and on the last
day of every month at 7:00 PM IST posts the monthly leaderboard. If the bot stops in the middle of a quiz, the questions asked so far
are scored and posted when it starts again.

## Files

| File | Purpose |
|---|---|
| `quizzes/` | The questions: one folder per subject (inside a group folder if you like), one file per chapter. See "Quiz files" |
| `quiz_bot.py` | The quiz engine (polls, results, scores, leaderboards) and its settings |
| `admin_quiz.py` | The admin bot: `/startOpenRank`, `/stopOpenRank`, crash recovery, heartbeat, `--preflight` |
| `responder.py` | Answers `/start`, `/quizlists` and `/contact` |
| `bot_hours.py` | The daily hours the bot listens (`ADMIN_BOT_HOURS`) |
| `check_quizzes.py` | Checks the quiz files; run by the Validate workflow |
| `migrate_question_ids.py` | Keeps a question's statistics when you edit its wording |
| `quiz_subject_prefixes.py`, `quiz_subject_support.py` | Subject names the bot recognises (topic of a quiz) |
| `stats.json` | How each question did and when it was last asked (automatic) |
| `scores.json` | Weekly and monthly totals per person, under an anonymous key (automatic) |
| `alerts.json` | When each problem was last reported to you, so you are not told again and again (automatic) |
| `.github/workflows/admin_bot.yml` | Runs the admin bot (also: preflight check, test chat) |
| `.github/workflows/validate.yml` | Checks quiz files and runs the tests on every pull request |
| `tests/` | The automatic tests |

## Quiz files

```
quizzes/
  Computer Awareness/01_Input Output.json            a subject folder with numbered chapter files
  General Studies/Biology/01_Cell.json               a group ("General Studies") of subjects
  General Studies/Biology/02_Genetics.json
  English Vocabulary/Homonyms/01_Homonyms.json
```

- A **subject** is a folder that holds chapter files. A **group** is a folder that holds subject folders; groups can nest.
  The menu follows the folders: groups and subjects A to Z, then the chapters.
- A chapter file is named `NN_Chapter Name.json`. **Chapters start at 01.** Spaces and special characters are fine in all names.
- **Chapter 00 is made by the bot**: every subject also offers "00. All chapters combined", a quiz drawn from all its chapters
  (a question that appears in two chapters is asked once). Never create a file numbered 00.
- Do not leave questions in a file outside a subject folder (an older file straight in `quizzes/` still works, listed as "All questions").
- Git does not keep empty folders: a folder appears in the repository when it holds a file.

Each question is `[question, [options], correct_index, "explanation"]`, and the index starts at 0. The explanation is optional.

```json
[
  ["One who does not believe in the existence of God", ["Theist", "Atheist", "Optimist", "Cynic"], 1,
   "Atheist = one who does not believe in God. A theist believes in God."]
]
```

- The explanation appears when someone picks a wrong answer or taps the lamp icon on the poll.
- Limits (Telegram's own): question up to 288 characters (room is kept for the `Q12/100:` prefix), 2 to 10 options of up to 100 characters
  (no two options identical), explanation up to 200 characters with at most 2 line breaks.
- A question that is invalid, or repeats an earlier one in the same file (same question and same answer), is skipped with a warning.
  `python check_quizzes.py` (and the Validate workflow) reports it as a problem before it goes live.
- Keep exam-source tags (such as "SSC CGL 26/09/2020 (1st Shift)") out of questions; the check rejects them.
- Moving or renaming a file changes nothing for the history: a question is remembered by its text. If you **edit the wording**
  of questions, run `python migrate_question_ids.py` (preview) and `--apply` afterwards to keep their statistics.
- In the group, a quiz is called "Subject - Chapter 3: Chapter Name", or "Subject - All chapters combined".

## Settings in quiz_bot.py

To change one: open `quiz_bot.py` on GitHub, click the pencil, edit the value, commit.

| Setting | Default | Meaning |
|---|---|---|
| `POLL_GAP_SECONDS` | 0 | Extra pause after a poll closes, before the next opens |
| `REPEAT_COOLDOWN_DAYS` | 7 | Questions asked in the last days are avoided when a quiz is drawn from a bigger pool |
| `ANONYMOUS_POLLS` | False | False shows who answered (groups only) |
| `SHUFFLE_QUESTIONS` | True | New random order every time |
| `SHOW_QUESTION_NUMBERS` | True | Each poll starts with `Q3/10:` |
| `POST_RESULTS` | True | Post the final result after each quiz |
| `MARKS_CORRECT` / `MARKS_WRONG` | 2 / 0.5 | +2 right, -0.5 wrong, 0 skipped |
| `SHOW_ANSWER_KEY` | False | Also list the correct answers in the result |
| `POST_WEEKLY` | True | Post the weekly leaderboard |
| `WEEK_RESET_DAY/HOUR/MINUTE` | Sunday 20:00 | When weekly scores reset (India time) |
| `WEEKLY_POST_HOURS_BEFORE_RESET` | 1 | Leaderboard goes out at 7:00 PM |
| `POST_MONTHLY` | True | Post the monthly leaderboard |
| `MONTH_RESET_HOUR/MINUTE` | 20:00 | When monthly scores reset, on the last day of the month (India time) |
| `MONTHLY_POST_HOURS_BEFORE_RESET` | 1 | The monthly leaderboard is posted this many hours before the reset |
| `MONTHLY_MAX_ROWS` | 20 | Most people shown on the monthly leaderboard |
| `MONTHS_TO_KEEP` | 12 | How many months of totals stay in `scores.json` |
| `PIN_WEEKLY_LEADERBOARD` / `PIN_MONTHLY_LEADERBOARD` | False | Pin the leaderboard (the bot needs the pin right) |
| `ALERT_REPEAT_HOURS` | 6 | A problem that is still there is reported this often |
| `SYNC_COMMANDS` | True | When the bot starts, repair its command menu if it is missing or wrong |

The settings an admin chooses per quiz (number of questions, time per question) are the repository variables in `ADMIN_QUIZ.md`.

## Results and the weekly and monthly leaderboards

```
🏆 Biology - Chapter 1: Cell - Final Result

🥇 Asha: 17.5/20
   ✅ 9  ❌ 1  ⏭ 0  ⏱ 1 min 12 sec
```

- Ranked by marks, then by shorter total time. Time is accurate to about a second, and a skipped question counts as its full seconds.
  People with the same score and time share a rank; the top three get 🥇🥈🥉.
- Names and scores need **polls that show names, which Telegram allows in groups but not in channels**. In a channel the bot switches to
  anonymous polls automatically and the end message shows the answer key instead.
- Weekly marks are added up from **Sunday 8:00 PM IST to the next Sunday 8:00 PM IST**; the leaderboard is posted on Sunday at 7:00 PM IST,
  and after 8:00 PM everyone starts again from zero. Monthly marks run from 8:00 PM IST on the last day of the previous month to 8:00 PM IST
  on the last day of this month; the leaderboard is posted at 7:00 PM IST on that day. The bot also checks for a due leaderboard every 15 minutes
  while it listens, so it goes out even on a day without a quiz.
- A quiz belongs to the week and month in which it **started**.
- Every quiz an admin starts counts. Each result ends with *"These scores will be added to the weekly and monthly leaderboards."*
  Quizzes run in the **test chat** do not count and do not change any file.
- **Streaks:** a 🔥 and the number of days appears next to a name once someone has played 2 or more days in a row (IST days). Missing a whole
  day resets it. Stored without Telegram IDs in `scores.json` (key `streaks`); people who stop playing are forgotten after 60 days.
- **Awards:** the weekly and monthly boards add *Best accuracy* and *Fastest* (needs 20 answers; Fastest needs at least 50% right so guessing
  doesn't win), and the weekly board adds *Most improved* (accuracy up at least 5 points on the previous week). None for a single player.
- **Invite line:** add the secret or variable `GROUP_LINK` (your group's invite link) and "Invite a friend: <link>" is added to the results and boards.

## What is remembered, and where

| File | What it remembers | For how long |
|---|---|---|
| `stats.json` | Each question: times asked, right, wrong, skipped, and when it was last asked | Forever |
| `scores.json` | Weekly and monthly totals per person: Telegram name and an anonymous key (a keyed hash; the Telegram ID is not stored) | Last 8 weeks and last 12 months |
| `alerts.json` | When each problem was last reported to the owner | Forever (tiny) |

- The bot saves `scores.json` and `stats.json` to the repository after every quiz (a commit by the Actions bot).
- **Question statistics:** the rate is right / (right + wrong) among people who answered at least once. A new question counts as 50%, and the
  rate is pulled towards 50% while there is little data. Editing a question or its correct answer starts its numbers from zero unless you
  run `migrate_question_ids.py`. They need polls that show names, which means a group.
- `scores.json` holds names. In a **public** repository anyone can read it, so make the repository private before you have real members
  (see the minutes note under "Good to know"). `stats.json` has no personal data.
- **Anonymous scores:** each person is stored under a keyed hash. Add a secret `SCORES_SALT` (any long random text) and **never change it**;
  without it the bot token is used, and a new token would start everyone on a fresh row.

## Commands

| Command | Who | What it does |
|---|---|---|
| `/startOpenRank` | admins | Starts a quiz: subject, chapter, number of questions, time, confirm (see `ADMIN_QUIZ.md`) |
| `/stopOpenRank` | admins | Stops the running quiz; the questions asked so far are scored |
| `/start` | everyone | Asks the person to join the group (`GROUP_URL` at the top of `responder.py`) |
| `/quizlists` | everyone | One line per subject with its chapters and question count |
| `/contact` | everyone | Asks the owner for a quiz or anything else; shows a button to chat with the owner. `/contact your message` passes the message on |

- Everything is answered within seconds while the bot is listening.
- **Set up once:** (1) In @BotFather send `/setcommands`, choose the bot and paste the three lines below. (2) Open the bot yourself and
  press **START**; Telegram only lets a bot message you after that. (3) Add your numeric Telegram ID (for example from @userinfobot) as the
  **secret** `OWNER_CHAT_ID`, and your username without the `@` as the **variable** `OWNER_USERNAME`. Without the secret `/contact` can only
  offer the direct chat; without the variable it asks the person to reply with their message instead of showing the button.

```
start - Join our group
quizlists - See all quizzes and how many questions each has
contact - Request a quiz or chat with the owner directly
```

- `/startOpenRank` and `/stopOpenRank` are not in the menu (Telegram's menu shows every command to everybody). Tell your admins to type them.
- **The menu repairs itself** each time the bot starts: it compares the menu with `COMMANDS` in `responder.py` and fixes it. Set
  `SYNC_COMMANDS = False` to stop this.
- **Answering people:** a message sent through `/contact` reaches you with the person's name, username and ID. Reply to that message and your
  answer is passed on to the person.
- **In the group:** the bot does not answer `/start`, `/quizlists` or `/contact` there; it points the person to a private chat with the bot.
- **Turn the three public commands off:** add a variable `DISABLE_COMMANDS` with the value `true`. `/startOpenRank` keeps working.

## Alerts and safety nets

**Alerts.** The bot sends you a Telegram message (to `OWNER_CHAT_ID`) when something needs you: a quiz could not be loaded, nothing could be
posted (is the bot still an admin of the group?), a quiz was only partly posted, a leaderboard failed, or another program is reading the bot's
messages. A problem that is still there is repeated at most every 6 hours (`ALERT_REPEAT_HOURS`).

**Crash recovery.** The bot saves its progress after every question (`.admin_quiz_progress.json`, not committed). If it stops in the middle of a
quiz, it posts "The quiz bot was restarted during ..." with the results of the questions asked and counts them, including answers given while it
was down. A quiz interrupted more than 12 hours ago is not counted.

**Heartbeat.** Add a secret `HEARTBEAT_URL` (the ping address of a free watcher such as <https://healthchecks.io>, period 5 minutes). The bot
pings every minute while it works, also during quizzes, and stops pinging if it gets stuck; the watcher then tells you.

**Preflight.** Actions -> Admin Quiz Bot -> Run workflow -> tick *preflight*. It checks the token, the group, the bot's rights, webhooks and
competing programs, the quiz files and the settings, and prints a tick, a warning or a cross for each. Fix every cross before the first real quiz.

**Test chat.** Make a private test group, add the bot, and add its ID (it starts with `-100`) as the secret `TEST_CHAT_ID`. Then Actions ->
Admin Quiz Bot -> Run workflow -> tick *test_chat*: the bot listens in the test group, and nothing is saved. Use it before trusting any change.

**Making changes safely.** Use pull requests; merge only when **Validate quiz files** is green (`CONTRIBUTING.md`, `RELEASE_CHECKLIST.md`).

## Telegram

1. Create the bot with @BotFather and add it to your quiz **group**. Make it an **admin** (it then sees every message, which is how it hears
   `/startOpenRank`, and it can always post polls).
2. `CHAT_ID` is the group's numeric ID (negative, like `-1001234567890`).
3. Do not set a webhook on this bot, and do not open `getUpdates` in a browser: only one program can read the bot's updates at a time.

## GitHub (browser only)

1. Create the repository and upload the files (Add file -> Upload files). Keep the folder structure.
2. Settings -> Secrets and variables -> Actions -> **Secrets**: `BOT_TOKEN`, `CHAT_ID`, `OWNER_CHAT_ID`, `SCORES_SALT`
   (optional: `TEST_CHAT_ID`, `GROUP_LINK`, `OWNER_USERNAME`, `HEARTBEAT_URL`).
3. Settings -> Actions -> General -> Workflow permissions: **Read and write**.
4. Actions tab: enable workflows. Run **Admin Quiz Bot** with *preflight* ticked, fix what it lists, run it with *test_chat* ticked and try
   `/startOpenRank` in the test group, then run it without ticks. It keeps itself running (see below).
5. To update a file: open it, click the pencil, paste the new version, commit. Uploading a file with the same name also replaces it.

## Good to know

- A GitHub job can run 6 hours at most, so the listener stops after about 5.5 hours when no quiz is running and starts the next job (a few
  seconds; nothing sent meanwhile is lost). A 15-minute wake-up restarts it if it ever stops. If an admin finishes the menu so close to the
  hand-over that the quiz would not end in time, the bot asks them to send `/startOpenRank` again in 2 minutes.
- **Minutes:** the listener keeps one job busy all day. Public repositories have unlimited free minutes. A **private** repository uses about
  43,000 minutes a month against a free allowance of 2,000: limit the hours with the variable `ADMIN_BOT_HOURS` (for example `18:00-23:00`).
- A quiz takes about (questions x seconds each), for example 50 questions at 15 s is about 14 minutes.
- If Telegram creates a poll but the answer is lost on the way, the retry can post that one question twice. Telegram offers no way to prevent this.
