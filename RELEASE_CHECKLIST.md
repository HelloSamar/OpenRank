# Release checklist

Use this for every change that reaches the real group. It takes about 15 minutes.

## Before merging

- [ ] The pull request shows a green **Validate quiz files** check.
- [ ] New quiz files are in a subject folder and named `NN_Chapter Name.json`, numbered from 01 (never 00).
- [ ] If question wording was edited: `python migrate_question_ids.py --apply` was run and its result committed.
- [ ] `python admin_quiz.py --dry-run` lists the groups, subjects and chapters you expect (each subject with a 00), with the right question counts.

## Try it in the test chat (never first in the real group)

- [ ] `python admin_quiz.py --preflight --test-chat` (or Actions -> Admin Quiz Bot -> preflight + test_chat) has no red cross.
- [ ] Run the bot with `--test-chat`. As an admin send `/startOpenRank`, walk through every step, start a short quiz
      (for example `ADMIN_COUNTS=5`).
- [ ] Answer a few questions with a second account: the results message names you and the points look right.
- [ ] `/stopOpenRank` in the middle of a quiz stops it and posts the results of the questions asked.
- [ ] A normal member sending `/startOpenRank` is told "Only the admins of the group can do that."

## Going live

- [ ] Merge the pull request (squash). The Admin Quiz Bot reads the new quiz files the next time someone sends `/startOpenRank`; after a code change, run the workflow again (or wait for the next hand-over, at most about 5.5 hours).
- [ ] Actions -> Admin Quiz Bot -> preflight has no red cross.
- [ ] In the real group an admin sends `/startOpenRank` and the menu appears within a few seconds.
- [ ] The heartbeat watcher (if you use one) shows the bot as up.

## If something goes wrong

* A bad quiz file: fix it and push, or `git revert` the change. The bot reads quiz files fresh at every menu.
* A bad code change: `git revert` it and run the Admin Quiz Bot workflow again.
* The bot is stuck in a quiz: an admin sends `/stopOpenRank`. If it does not react, cancel the run and start the workflow again: the scores of the
  questions asked so far are recovered and posted when it starts again.
* Scores look wrong: open the history of `scores.json` on GitHub and restore an earlier version (every quiz is a commit).
