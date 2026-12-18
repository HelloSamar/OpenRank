"""Compatibility support for unsuffixed subject quiz filenames.

Subject quizzes such as ``Biology.json`` or ``Static GK.json`` have no ``_prefix`` in their
file name. This module tells quiz_bot.py which prefix (and therefore which topic and timer)
each of them belongs to.
"""

from quiz_subject_prefixes import SUBJECT_BY_PREFIX

# Lower-cased file name (without .json) -> display name.
SUBJECT_NAMES = {
    "biology": "Biology",
    "chemistry": "Chemistry",
    "current affairs": "Current Affairs",
    "economics": "Economics",
    "geography": "Geography",
    "history": "History",
    "physics": "Physics",
    "polity": "Polity",
    "static gk": "Static GK",
}

# Lower-cased file name -> prefix code, derived from quiz_subject_prefixes.py so the two
# files can never disagree.
_PREFIX_BY_SUBJECT = {subject.casefold(): prefix for prefix, subject in SUBJECT_BY_PREFIX.items()}
SUBJECT_PREFIXES = {key: _PREFIX_BY_SUBJECT[key] for key in SUBJECT_NAMES}

# Usual seconds per question, by prefix.
SUBJECT_TIMER_SECONDS = 15
SUBJECT_TIMERS = {name: SUBJECT_TIMER_SECONDS for name in SUBJECT_NAMES.values()}
TIMER_BY_SUBJECT_PREFIX = {prefix: SUBJECT_TIMER_SECONDS for prefix in SUBJECT_PREFIXES.values()}


def subject_for_quiz_id(quiz_id):
    """Return (display name, prefix) if quiz_id is an unsuffixed subject quiz, else None."""
    key = quiz_id.strip().casefold()
    if key in SUBJECT_NAMES:
        return SUBJECT_NAMES[key], SUBJECT_PREFIXES[key]
    return None
