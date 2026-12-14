# Quiz Marathon

Every quiz in `quizzes/` runs in turn, **100 questions each**, round after round. It runs in
**sessions that start at fixed India-time (IST) clock times** you choose, a set number of quizzes per
session, instead of non-stop. (Set `MARATHON_START_TIMES` to `continuous` for the old non-stop mode.)
Before each quiz the bot posts what starts now, what else is in this session and when the next session
starts, with estimated times (IST). It is independent of `schedule.json`.

## When it runs

Set these in GitHub: Settings -> Secrets and variables -> Actions -> **Variables**. No file needs
editing, and a change applies from the next wake-up.

| Variable | Default | Meaning |
|---|---|---|
| `MARATHON_START_TIMES` | `08:00` (once a day) | Session start times, India time, 24-hour clock, comma-separated. The number of times is the number of sessions per day. `continuous` = non-stop (old behaviour) |
| `MARATHON_QUIZZES_PER_SESSION` | `all` | Quizzes played at each start: a number (1-50), or `all` = one quiz of **every subject** (a full round, 13 quizzes today). Each quiz takes about 20-30 minutes (see `python marathon.py --plan`) |
| `MARATHON_START_GRACE_MINUTES` | 90 | How late a session may still start when GitHub is slow to wake the workflow. After that the session is skipped, not run late |

Examples: `08:00` (the default) = every subject once a day, starting at 8 AM; `09:00,21:00` with
`MARATHON_QUIZZES_PER_SESSION=6` = two sessions of 6 quizzes; `07:30` with `1` = one quiz a day.

**A full round does not fit in one GitHub job.** All 13 quizzes take about 5 h 45 min, and GitHub
stops a job after 6 hours. So a run stops cleanly after about 5 h 35 min, saves how many quizzes of the
session are still to play (`session_left` in `marathon_state.json`), commits it and starts a follow-up
run that plays the rest straight away. With the default settings a session that starts at 8 AM plays
about 11 quizzes in the first run and the last 2 in a second run, and ends around 2 PM IST. Each
subject is played exactly once per session, in A-Z order, continuing from where the rotation stopped.
A follow-up is only started right after a hand-over (within about 90 minutes), so an old leftover can
never start a session at a random time of day.

How it works: the workflow wakes every 15 minutes (at :11, :26, :41, :56) and runs
`marathon_schedule.py --check`. If a start time has passed and its session has not started yet, the
slot is written to `marathon_state.json` (under `sessions`) **before** playing, so a slot can never
start twice. Otherwise the run ends in seconds. GitHub may start a scheduled run a few minutes late,
so a session can begin a little after the exact minute. The place in the rotation carries on from
session to session (the next session continues with the next quiz). Pressing **Run workflow** by hand
starts an extra session immediately and does not use up a slot.

`python marathon_schedule.py --next` prints the upcoming start times (it reads `MARATHON_START_TIMES`
from the environment).

## How it works

- Order: all quizzes A to Z (a new quiz file joins at the end of the running round). A round of the
  13 current quizzes takes about 5 hours 50 minutes; with sessions it is spread over several sessions
  and Round 2 starts when the last quiz of the round has been played.
- Questions: each quiz keeps a shuffled queue, so a question is not asked again until every
  question of that quiz has been asked. A quiz with fewer than 100 questions uses all of them.
- Speed: the usual timer of each quiz (15 s for the subject quizzes, 10 s for One-Word
  Substitutions ...). Results are posted after every quiz, as usual.
- Scores: **every marathon quiz counts toward the weekly and monthly leaderboards** (+2 correct, -0.5
  wrong, as usual), and toward daily streaks. The results message after each quiz says so. The
  marathon posts the weekly leaderboard (Sunday 7 PM IST) and the monthly one (last day of the month,
  7 PM IST) itself when they are due, exactly like the normal scheduler.
- State: `marathon_state.json` (the place in the rotation and the queues) and `scores.json` (shared
  with the normal bot, so nothing is lost if you switch back). The marathon never reads or writes
  `schedule.json`, `sent.json` or `stats.json`. Question statistics (used by the "hardest" pick of
  the normal schedule) are not recorded by the marathon.
- Sessions on GitHub: a run plays its quizzes, saves its place and ends. A run is limited to about
  5 h 35 min (GitHub's job limit); a longer session simply continues in a follow-up run (see above).
  In `continuous` mode each run instead lasts about 5 h 35 min, saves its place and starts the next
  run itself; the 15-minute wake-up acts as the safety net.

## Set up

1. The marathon uses your existing secrets `BOT_TOKEN` and `CHAT_ID`; nothing new is needed. (If you
   ever get a second bot, the secrets `MARATHON_BOT_TOKEN` and `MARATHON_CHAT_ID` are used first.)
   **Switch the normal scheduler off first**: Actions -> Quiz Scheduler -> the three dots ->
   Disable workflow. Telegram allows only one program to collect answers per bot, so the marathon and
   the scheduler would disturb each other, and their quizzes would mix in one chat.
   While the scheduler is off, only tomorrow's-schedule posts and the quiz reminders stop; the
   marathon takes over the weekly and monthly leaderboards and answers the bot's commands
   (`/start`, `/quizlists` ...) after every quiz.
2. Try it: Actions -> Quiz Marathon -> Run workflow, tick **test_chat** (needs `TEST_CHAT_ID`). It
   plays one quiz in the test chat and saves nothing.
3. Set the variables above (or keep the defaults). From then on it starts by itself at each start
   time. To play a session right now, use Actions -> Quiz Marathon -> Run workflow (without test_chat).

## Settings (repository variables)

Other variables:

| Variable | Default | Meaning |
|---|---|---|
| `MARATHON_QUESTIONS` | 100 | Questions per quiz |
| `MARATHON_BREAK_SECONDS` | 90 | Pause between the "what is next" post and the quiz |
| `MARATHON_PAUSED` | (empty) | `true` = do nothing and do not restart; also cancel the run in progress |

## Useful commands

- `python marathon.py --plan 20`: the next 20 quizzes with estimated times (no token needed).
- `python marathon.py`: run forever on any computer or server (needs `BOT_TOKEN` and `CHAT_ID`, or
  the `MARATHON_` ones). On your own server this is the most reliable way to run non-stop.
- `python marathon.py --max-quizzes 4`: play one session of 4 quizzes and stop. On your own server you
  can start this from cron at fixed times, e.g. `CRON_TZ=Asia/Kolkata` then `0 12,20 * * *`.

## Good to know

- In session mode the marathon uses GitHub Actions minutes only while a session plays, plus a few
  seconds for each 15-minute wake-up (roughly 1,500 minutes a month for the wake-ups). Public
  repositories have no minutes limit. In `continuous` mode one job is busy all day: on a private
  repository that is roughly 43,000 minutes a month, far above the free allowance.
- Scores are saved to `scores.json` after every quiz and committed to the repository at the end of
  each run (at the end of each session). If a run is killed abruptly, at most the quizzes of that
  run could be missing from the committed file.
- If three quizzes in a row post nothing (wrong token, bot removed from the chat), it stops and does
  not restart itself; the next start time (or the next 15-minute wake-up in `continuous` mode)
  tries again.
