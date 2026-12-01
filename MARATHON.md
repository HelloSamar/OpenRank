# Quiz Marathon

Every quiz in `quizzes/` runs in turn, **100 questions each**, round after round, non-stop.
Before each quiz the bot posts what starts now and the **complete list of what comes next**, with
estimated times (IST). It is independent of `schedule.json`.

## How it works

- Order: all quizzes A to Z (a new quiz file joins at the end of the running round). A round of the
  13 current quizzes takes about 5 hours 50 minutes, then Round 2 starts again.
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
- Non-stop on GitHub: each run lasts about 5 h 35 min, saves its place and starts the next run.
  An hourly check restarts it if the hand-over ever fails.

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
3. Start it: Actions -> Quiz Marathon -> Run workflow (without test_chat). From then on it runs by
   itself.

## Settings (repository variables)

| Variable | Default | Meaning |
|---|---|---|
| `MARATHON_QUESTIONS` | 100 | Questions per quiz |
| `MARATHON_BREAK_SECONDS` | 90 | Pause between the "what is next" post and the quiz |
| `MARATHON_PAUSED` | (empty) | `true` = do nothing and do not restart; also cancel the run in progress |

## Useful commands

- `python marathon.py --plan 20`: the next 20 quizzes with estimated times (no token needed).
- `python marathon.py`: run forever on any computer or server (needs `BOT_TOKEN` and `CHAT_ID`, or
  the `MARATHON_` ones). On your own server this is the most reliable way to run non-stop.

## Good to know

- The marathon keeps one GitHub Actions job busy all day. Public repositories have no minutes limit;
  on a private repository this uses roughly 43,000 minutes a month, far above the free allowance.
- Scores are saved to `scores.json` after every quiz and committed to the repository at the end of
  each run (about every 5 hours 35 minutes). If a run is killed abruptly, at most the quizzes of that
  run could be missing from the committed file.
- If three quizzes in a row post nothing (wrong token, bot removed from the chat), it stops and does
  not restart itself; the hourly safety net tries again once an hour.
