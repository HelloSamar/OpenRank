#!/usr/bin/env python3
"""Checks the quiz files before they reach the group.

Run by the "Validate" workflow on every pull request (so a bad file cannot be merged unnoticed), by
`python admin_quiz.py --preflight`, and by hand:

    python check_quizzes.py            check every file in quizzes/
    python check_quizzes.py --strict   treat warnings as errors too

ERRORS (the exit code is 1; fix these before merging):
  * a question that Telegram would refuse or that the bot would silently skip: too long, wrong number of
    options, a correct_index that does not exist, an explanation over 200 characters ...
  * an exam-source tag left in the text, such as "SSC CGL 26/09/2020 (1st Shift)" or
    "Matriculation Level 20/06/2024 (Shift - 4)"
  * two files for the same chapter (same subject and chapter number), or two files with the same display name
  * a file that is not valid JSON, or has no usable question

WARNINGS (shown, but do not fail the check):
  * a file name that looks like a chapter file but whose middle part is not a whole number
    (the right form is  Subject Name_Chapter No_Chapter Name.json)
  * a chapter with fewer questions than the smallest choice (25): the menu then offers only "All N"
  * answer options that look merged, e.g. "(a) 1-b, 2-c (b) 1-a, 2-b (c) ..." inside one option
"""

import argparse
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import quiz_bot as qb

SMALLEST_CHOICE = 25            # the smallest "number of questions" button of the admin menu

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
LOOKS_LIKE_CHAPTER = re.compile(r"^.+?_[^_]+_.+$")


class Problem(NamedTuple):
    level: str            # "error" or "warn"
    file: str
    message: str


def check_file(path: Path) -> Tuple[List[Problem], int]:
    """Problems of one quiz file and how many valid questions it has."""
    name = path.name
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


def check(quiz_dir: Optional[Path] = None) -> List[Problem]:
    """All problems of every quiz file, including the ones between files."""
    quiz_dir = quiz_dir or qb.QUIZ_DIR
    problems: List[Problem] = []
    chapters: Dict[Tuple[str, int], str] = {}
    names: Dict[str, str] = {}
    for path in sorted(quiz_dir.glob("*.json"), key=lambda p: qb.natural_key(p.stem)):
        file_problems, valid = check_file(path)
        problems.extend(file_problems)
        quiz_id = path.stem
        parsed = qb.parse_chapter_id(quiz_id)
        if parsed:
            subject, number, _chapter = parsed
            known = qb.subject_for_quiz_id(subject)
            key = ((known[0] if known else subject).casefold(), number)
            if key in chapters:
                problems.append(Problem("error", path.name, f"chapter {number} of {subject} already exists in "
                                                            f"{chapters[key]}: two files for one chapter"))
            chapters[key] = path.name
            if 0 < valid < SMALLEST_CHOICE:
                problems.append(Problem("warn", path.name, f"only {valid} valid questions: the menu offers just "
                                                           f"'All {valid}' (the smallest choice is {SMALLEST_CHOICE})"))
        elif LOOKS_LIKE_CHAPTER.match(quiz_id) and quiz_id.count("_") >= 2:
            problems.append(Problem("warn", path.name, "looks like a chapter file but the middle part is not a whole "
                                                       "number. Use  Subject Name_Chapter No_Chapter Name.json"))
        shown = qb.quiz_display_name(quiz_id).casefold()
        if shown in names:
            problems.append(Problem("error", path.name, f"shows up as the same quiz name as {names[shown]}"))
        names[shown] = path.name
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
    files = len(list(qb.QUIZ_DIR.glob("*.json")))
    print(f"{files} quiz file(s) checked: {errors} error(s), {warnings} warning(s).")
    return 1 if errors or (args.strict and warnings) else 0


if __name__ == "__main__":
    sys.exit(main())
