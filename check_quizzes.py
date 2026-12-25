#!/usr/bin/env python3
"""Checks the quiz files before they reach the group.

Run by the "Validate" workflow on every pull request (so a bad file cannot be merged unnoticed), by
`python admin_quiz.py --preflight`, and by hand:

    python check_quizzes.py            check every file in quizzes/ (folders included)
    python check_quizzes.py --strict   treat warnings as errors too

The expected layout is  quizzes/<Subject>/01_Chapter Name.json  or, for a group of subjects,
quizzes/<Group>/<Subject>/01_Chapter Name.json . Chapters start at 01. Chapter 00 does not exist as a file:
the bot makes "00. All chapters combined" for every subject by itself.

ERRORS (the exit code is 1; fix these before merging):
  * a question that Telegram would refuse or that the bot would silently skip: too long, wrong number of
    options, a correct_index that does not exist, an explanation over 200 characters ...
  * an exam-source tag left in the text, such as "SSC CGL 26/09/2020 (1st Shift)" or
    "Matriculation Level 20/06/2024 (Shift - 4)"
  * a file numbered 00 (reserved for "all chapters combined"), or two files with the same chapter number in one folder
  * a file that is not valid JSON, or has no usable question

WARNINGS (shown, but do not fail the check):
  * a file that is not in a subject folder, or whose name does not look like  01_Chapter Name.json
  * chapters that do not start at 01 or skip a number
  * a chapter with fewer questions than the smallest choice (10): the menu then offers only "All N"
  * a folder that holds chapter files and also subfolders with quizzes (the menu would show only the subfolders)
  * answer options that look merged, e.g. "(a) 1-b, 2-c (b) 1-a, 2-b (c) ..." inside one option
"""

import argparse
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import quiz_bot as qb

SMALLEST_CHOICE = 10            # the smallest "number of questions" button of the admin menu

_EXAM = (r"(?:(?:Matriculation|Matric|Gr\s*aduate|Graduate)\s*Level"
         r"|SSC\s*(?:Stenographer|CGL|CHSL|CPO|MTS)(?:\s*Tier\s*(?:II|I|2|1))?)")
_DATE = r"\d{1,2}\s*/\s*\d{1,2}\s*/\s*\d{4}"
SOURCE_TAG = re.compile(rf"{_EXAM}\s*{_DATE}|\(\s*Shift\s*[-\u2013]\s*\d+\s*\)|{_DATE}\s*\(\s*(?:\d+\s*(?:st|nd|rd|th)\s*)?"
                        r"(?:Shift|Morning|Afternoon|Evening)\s*\)", re.IGNORECASE)
# Three or more labelled parts, each followed by real text: "Karnataka (a) 1-a, 2-c (b) 1-b, 2-a (c) ...".
# Not flagged: "Both (A) and (B)" (two labels) and "(C), (A), (B)" (an order, no text between the labels).
_SHIFT = (r"\(\s*(?:Shift\s*[-\u2013]\s*\d+|(?:\d+\s*(?:st|nd|rd|th)\s*)?Shift|Morning|Afternoon|Evening)\s*\)")
# The whole tag, with the spaces before it, as one piece to cut out: "  SSC CGL 26/09/2020 (1st Shift)".
FULL_TAG = re.compile(rf"\s*{_EXAM}\s*{_DATE}\s*(?:{_SHIFT})?|\s*{_SHIFT}", re.IGNORECASE)


def strip_source_tags(text: str) -> str:
    """The text without exam-source tags (used to recognise an edited question as the same question)."""
    return FULL_TAG.sub(" ", text).strip()


MERGED_OPTIONS = re.compile(r"\(\s*[a-d]\s*\)\s*[^()]{3,}\(\s*[a-d]\s*\)\s*[^()]{3,}\(\s*[a-d]\s*\)", re.IGNORECASE)


class Problem(NamedTuple):
    level: str            # "error" or "warn"
    file: str
    message: str


def check_file(path: Path, name: Optional[str] = None) -> Tuple[List[Problem], int]:
    """Problems of one quiz file and how many valid questions it has. `name` is how the file is shown."""
    name = name or path.name
    problems: List[Problem] = []
    try:
        data = qb.read_json(path)
    except Exception as exc:                      # unreadable or not JSON
        return [Problem("error", name, f"cannot be read as JSON: {exc}")], 0
    if not isinstance(data, list):
        return [Problem("error", name, "must contain a list of questions")], 0

    valid = 0
    seen: Dict[Tuple[str, str], int] = {}
    for number, item in enumerate(data, start=1):
        reason = qb.validate_question(item)
        if reason:
            problems.append(Problem("error", name, f"question #{number}: {reason}"))
            continue
        question, options = item[0], item[1]
        texts = [question] + list(options) + ([item[3]] if len(item) == 4 else [])
        if any(SOURCE_TAG.search(text) for text in texts):
            problems.append(Problem("error", name, f"question #{number}: contains an exam-source tag "
                                                   "(for example 'SSC CGL 26/09/2020 (1st Shift)'): remove it"))
        if any(MERGED_OPTIONS.search(option) for option in options):
            problems.append(Problem("warn", name, f"question #{number}: an answer option looks like several "
                                                  "options merged together ('(a) ... (b) ...')"))
        key = (question.strip(), options[item[2]].strip())
        if key in seen:
            problems.append(Problem("error", name, f"question #{number}: same question and answer as #{seen[key]}"))
            continue
        seen[key] = number
        valid += 1
    if valid == 0:
        problems.append(Problem("error", name, "has no usable question"))
    return problems, valid


def quiz_files(quiz_dir: Path) -> List[Path]:
    """Every quiz file below quiz_dir, folders included (files and folders starting with a dot are ignored)."""
    found = [path for path in quiz_dir.rglob("*.json")
             if path.is_file() and not any(part.startswith(".") for part in path.relative_to(quiz_dir).parts)]
    return sorted(found, key=lambda path: qb.natural_key(path.relative_to(quiz_dir).as_posix()))


def check(quiz_dir: Optional[Path] = None) -> List[Problem]:
    """All problems of every quiz file, including the ones between files."""
    quiz_dir = quiz_dir or qb.QUIZ_DIR
    problems: List[Problem] = []
    numbers: Dict[str, Dict[int, str]] = {}               # folder -> chapter number -> file
    folders_with_files: Dict[str, bool] = {}
    for path in quiz_files(quiz_dir):
        relative = path.relative_to(quiz_dir)
        name = relative.as_posix()
        file_problems, valid = check_file(path, name)
        problems.extend(file_problems)
        folder = relative.parent.as_posix() if len(relative.parts) > 1 else ""
        folders_with_files[folder] = True
        if not folder:
            problems.append(Problem("warn", name, "is not inside a subject folder. "
                                                  "Use  quizzes/<Subject>/01_Chapter Name.json"))
            continue
        match = qb._CHAPTER_STEM.match(path.stem)
        if not match:
            problems.append(Problem("warn", name, "the file name does not start with a chapter number. Use  "
                                                  "01_Chapter Name.json  (it is listed as 'All questions' for now)"))
            continue
        number = int(match.group(1))
        if number == qb.COMBINED_NUMBER:
            problems.append(Problem("error", name, "chapter 00 is reserved for 'All chapters combined' (the bot makes "
                                                   "it by itself): number the chapters from 01"))
            continue
        seen = numbers.setdefault(folder, {})
        if number in seen:
            problems.append(Problem("error", name, f"chapter {number:02d} of this folder already exists in "
                                                   f"{seen[number]}: two files for one chapter"))
        seen.setdefault(number, name)
        if 0 < valid < SMALLEST_CHOICE:
            problems.append(Problem("warn", name, f"only {valid} valid question{"" if valid == 1 else "s"}: the menu offers just "
                                                  f"'All {valid}' (the smallest choice is {SMALLEST_CHOICE})"))
    for folder, chapters in sorted(numbers.items()):
        ordered = sorted(chapters)
        if ordered[0] != 1:
            problems.append(Problem("warn", folder + "/", f"chapters should start at 01 (the first here is "
                                                          f"{ordered[0]:02d})"))
        missing = [f"{n:02d}" for n in range(1, ordered[-1] + 1) if n not in chapters]
        if missing and ordered[0] == 1:
            problems.append(Problem("warn", folder + "/", "chapter number(s) skipped: " + ", ".join(missing)))
    for folder in sorted(folders_with_files):
        below = [other for other in folders_with_files if other != folder and other.startswith(folder + "/")]
        if folder and below:
            problems.append(Problem("warn", folder + "/", "holds chapter files and also subfolders with quizzes: "
                                                          "the menu shows only the subfolders"))
    return problems


def summarize(problems: List[Problem]) -> Tuple[int, int]:
    return (sum(1 for p in problems if p.level == "error"), sum(1 for p in problems if p.level == "warn"))


def main(argv: Any = None) -> int:
    parser = argparse.ArgumentParser(description="Check the quiz files in quizzes/.")
    parser.add_argument("--strict", action="store_true", help="warnings fail the check too")
    args = parser.parse_args(argv)
    problems = check()
    for problem in problems:
        print(f"{'ERROR' if problem.level == 'error' else 'warning'}: {problem.file}: {problem.message}")
    errors, warnings = summarize(problems)
    files = len(quiz_files(qb.QUIZ_DIR))
    print(f"{files} quiz file(s) checked: {errors} error(s), {warnings} warning(s).")
    return 1 if errors or (args.strict and warnings) else 0


if __name__ == "__main__":
    sys.exit(main())
