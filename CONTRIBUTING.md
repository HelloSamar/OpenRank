# Changing quizzes or code

## Quiz files

Put each chapter in a subject folder and name it  `NN_Chapter Name.json` , numbered **from 01**:

```
quizzes/Computer Awareness/01_Input Output.json
quizzes/General Studies/Biology/01_Cell.json          (a group folder, then the subject folder)
```

Do not create a chapter 00: the bot adds "00. All chapters combined" to every subject by itself (see ADMIN_QUIZ.md).
Each file is a list of questions: `["Question?", ["option A", "option B", "option C"], index_of_the_correct_option, "optional explanation"]`.
Questions must not carry exam-source tags such as "SSC CGL 26/09/2020 (1st Shift)".

Before you commit, run:

```
python check_quizzes.py              # errors fail the check; warnings are advice
python admin_quiz.py --dry-run       # shows the menu exactly as admins will see it
python migrate_question_ids.py       # if you EDITED the wording of questions: preview ...
python migrate_question_ids.py --apply   # ... then keep their history (statistics)
python -m unittest discover -s tests # only if you changed code
```

Moving or renaming a file needs nothing: the history belongs to the question text, not to the file.

## Use pull requests, not direct pushes to main

The Admin Quiz Bot workflow runs what is on `main`, so a bad file there reaches the group. Make
changes on a branch, open a pull request and let the **Validate quiz files** check pass before merging.

To make GitHub enforce it (one-time, repository **Settings -> Branches -> Add branch protection rule**, branch
name pattern `main`):

* tick **Require a pull request before merging**
* tick **Require status checks to pass before merging** and add the check named **validate**
* the **Admin Quiz Bot** workflow commits `scores.json`, `stats.json` and `alerts.json` to `main` after every quiz: so do NOT tick
  "Do not allow bypassing the above settings" (or add the GitHub Actions bot as an allowed actor), or it cannot save the scores

Use **Squash and merge** so each change is one commit that is easy to undo (`git revert`).

## Releasing a change

Follow RELEASE_CHECKLIST.md.
