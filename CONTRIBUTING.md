# Changing quizzes or code

## Quiz files

Name every chapter file  `Subject Name_Chapter No_Chapter Name.json`  (see ADMIN_QUIZ.md). Each file is a list of
questions: `["Question?", ["option A", "option B", "option C"], index_of_the_correct_option, "optional explanation"]`.
Questions must not carry exam-source tags such as "SSC CGL 26/09/2020 (1st Shift)".

Before you commit, run:

```
python check_quizzes.py              # errors fail the check; warnings are advice
python migrate_question_ids.py       # if you EDITED the wording of questions: preview ...
python migrate_question_ids.py --apply   # ... then keep their history (statistics, queue place)
python -m unittest discover -s tests # only if you changed code
```

Renamed a file? `python quiz_bot.py --rename OLD NEW` (it updates schedule, sent and stats files too).

## Use pull requests, not direct pushes to main

The bot's server and the GitHub workflows run what is on `main`, so a bad file there reaches the group. Make
changes on a branch, open a pull request and let the **Validate quiz files** check pass before merging.

To make GitHub enforce it (one-time, repository **Settings -> Branches -> Add branch protection rule**, branch
name pattern `main`):

* tick **Require a pull request before merging**
* tick **Require status checks to pass before merging** and add the check named **validate**
* leave **Allow specified actors to bypass** for the bot only if the bot pushes to `main` (the GitHub workflow
  commits `scores.json` and friends to `main`: if you keep that, do NOT tick "Do not allow bypassing" for the
  Actions bot; hosting the bot on a server avoids this problem completely, see HOSTING.md)

Use **Squash and merge** so each change is one commit that is easy to undo (`git revert`).

## Releasing a change

Follow RELEASE_CHECKLIST.md.
