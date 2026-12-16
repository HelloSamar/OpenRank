# Release checklist

Use this for every change that reaches the real group. It takes about 15 minutes.

## Before merging

- [ ] The pull request shows a green **Validate quiz files** check.
- [ ] New or renamed quiz files follow `Subject Name_Chapter No_Chapter Name.json`.
- [ ] If question wording was edited: `python migrate_question_ids.py --apply` was run and its result committed.
- [ ] `python admin_quiz.py --dry-run` lists the subjects and chapters you expect, with the right question counts.

## Try it in the test chat (never first in the real group)

- [ ] `python admin_quiz.py --preflight --test-chat` (or Actions -> Admin Quiz Bot -> preflight + test_chat) has no red cross.
- [ ] Run the bot with `--test-chat`. As an admin send `/startOpenRank`, walk through every step, start a short quiz
      (for example `ADMIN_COUNTS=5`).
- [ ] Answer a few questions with a second account: the results message names you and the points look right.
- [ ] `/stopOpenRank` in the middle of a quiz stops it and posts the results of the questions asked.
- [ ] A normal member sending `/startOpenRank` is told "Only the admins of the group can do that."

## Going live

- [ ] Merge the pull request (squash). Update the server (`deploy/update.sh`, restart if code changed) or let GitHub restart.
- [ ] `python admin_quiz.py --preflight` on the live settings has no red cross.
- [ ] In the real group an admin sends `/startOpenRank` and the menu appears within a few seconds.
- [ ] The heartbeat watcher shows the bot as up. The owner got the "bot started" message.

## If something goes wrong

* A bad quiz file: fix it and push, or `git revert` the change. The bot reads quiz files fresh at every menu.
* A bad code change: `git revert` it, update the server, restart the bot.
* The bot is stuck in a quiz: an admin sends `/stopOpenRank`. If it does not react, restart the bot: the scores of the
  questions asked so far are recovered and posted when it starts again.
* Scores look wrong: restore the last backup of `scores.json` (HOSTING.md, section 5).
