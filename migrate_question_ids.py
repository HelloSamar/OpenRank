#!/usr/bin/env python3
"""Keep a question's history when you edit its wording.

The bot remembers each question by a fingerprint of its text and correct answer: how often it was asked,
how many people got it right (stats.json) and where it is in the marathon's queue (marathon_state.json). If
you fix a typo, the fingerprint changes and the question looks brand new. Run this tool after editing:

    python migrate_question_ids.py                  preview, comparing with the last commit (git HEAD)
    python migrate_question_ids.py --apply          do it
    python migrate_question_ids.py --from-git HEAD~1 --apply    compare with another commit
    python migrate_question_ids.py --old-dir /path/to/old/quizzes --apply   compare with a folder of old files

For every quiz file that changed it pairs each edited question with its old version (the most similar one,
at least 80% alike) and moves the history across. Questions that were really replaced, or removed, are left
alone. If you also renamed a file, use  python quiz_bot.py --rename OLD NEW  for that part.
"""

import argparse
import difflib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import check_quizzes
import marathon
import quiz_bot as qb

THRESHOLD = 0.8                 # how alike two questions must be to count as "the same question, edited"
ANSWER_THRESHOLD = 0.7          # ... and how alike their correct answers (a changed answer is a different question)
LOW_CONFIDENCE = 0.9            # matches below this are listed so you can check them

Item = Tuple[Any, ...]
Match = Tuple[Item, Item, float]


def stats_id(item: Item) -> str:
    return qb.question_id(item[0], item[1][item[2]])


def queue_id(item: Item) -> str:
    return marathon.own_question_id(item)


def _norm(text: str) -> str:
    """Lower case, one space between words, and no exam-source tag (removing a tag is a typical edit)."""
    return " ".join(check_quizzes.strip_source_tags(text).lower().split())


def similarity(old_item: Item, new_item: Item, threshold: float = THRESHOLD) -> float:
    """How alike two questions are (0-1); 0 when the question or its correct answer differs too much."""
    old_q, new_q = _norm(old_item[0]), _norm(new_item[0])
    old_a, new_a = _norm(old_item[1][old_item[2]]), _norm(new_item[1][new_item[2]])
    questions = difflib.SequenceMatcher(None, old_q, new_q, autojunk=False)
    if questions.real_quick_ratio() < threshold or questions.quick_ratio() < threshold:
        return 0.0
    question_ratio = questions.ratio()
    answer_ratio = difflib.SequenceMatcher(None, old_a, new_a, autojunk=False).ratio()
    if question_ratio < threshold or answer_ratio < ANSWER_THRESHOLD:
        return 0.0
    return 0.7 * question_ratio + 0.3 * answer_ratio


def match_questions(old: List[Item], new: List[Item], threshold: float = THRESHOLD) -> List[Match]:
    """Pair every edited question with its old version: [(old, new, similarity), ...]."""
    old_ids = {stats_id(item) for item in old}
    new_ids = {stats_id(item) for item in new}
    gone = [(i, item) for i, item in enumerate(old) if stats_id(item) not in new_ids]
    fresh = [(j, item) for j, item in enumerate(new) if stats_id(item) not in old_ids]
    candidates: List[Tuple[float, int, int, int, int]] = []
    for i, old_item in gone:
        for j, new_item in fresh:
            ratio = similarity(old_item, new_item, threshold)
            if ratio > 0:
                candidates.append((-ratio, abs(i - j), i, j, 0))
    matches: List[Match] = []
    used_old, used_new = set(), set()
    for negative, _distance, i, j, _unused in sorted(candidates):       # best first; ties: closest position
        if i in used_old or j in used_new:
            continue
        used_old.add(i)
        used_new.add(j)
        matches.append((old[i], new[j], -negative))
    return matches


def apply_matches(quiz_id: str, matches: List[Match], stats: Dict[str, Any],
                  state: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """Move statistics and queue positions from the old fingerprints to the new ones."""
    moved = merged = queued = 0
    questions = stats.setdefault("questions", {})
    queues = state.get("queues") if isinstance(state, dict) else None
    queue = queues.get(quiz_id) if isinstance(queues, dict) else None
    for old_item, new_item, _ratio in matches:
        old_sid, new_sid = stats_id(old_item), stats_id(new_item)
        entry = questions.pop(old_sid, None)
        if isinstance(entry, dict):
            target = questions.get(new_sid)
            if isinstance(target, dict):                                 # the new text already has a history
                for field in ("asked", "correct", "wrong", "skipped"):
                    target[field] = qb.count_of(target, field) + qb.count_of(entry, field)
                target["last_asked"] = max(str(target.get("last_asked", "")), str(entry.get("last_asked", "")))
                merged += 1
            else:
                entry["q"] = new_item[0][:80]
                questions[new_sid] = entry
                moved += 1
        if isinstance(queue, list):
            old_qid, new_qid = queue_id(old_item), queue_id(new_item)
            if old_qid in queue:
                queue[queue.index(old_qid)] = new_qid
                queued += 1
    return {"moved": moved, "merged": merged, "queued": queued}


def load_questions(text: str) -> List[Item]:
    """The valid questions of a quiz file's text (invalid ones have no history to keep)."""
    data = json.loads(text)
    return [tuple(item) for item in data if isinstance(item, list) and not qb.validate_question(item)]


def git_output(args: List[str], cwd: Path) -> Optional[str]:
    try:
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def old_versions(ref: Optional[str], old_dir: Optional[Path]) -> Dict[str, str]:
    """{file name: old text} for the quiz files that exist in both the old version and now."""
    found: Dict[str, str] = {}
    if old_dir is not None:
        for path in sorted(old_dir.glob("*.json")):
            if (qb.QUIZ_DIR / path.name).exists():
                found[path.name] = path.read_text(encoding="utf-8")
        return found
    repo = qb.QUIZ_DIR.parent
    listing = git_output(["diff", "--name-only", ref or "HEAD", "--", qb.QUIZ_DIR.name], repo)
    if listing is None:
        raise RuntimeError("could not read the git history: run this inside the repository "
                           "(or use --old-dir with the folder of old quiz files)")
    for line in listing.splitlines():
        name = Path(line).name
        if not name.endswith(".json") or not (qb.QUIZ_DIR / name).exists():
            continue                                                     # deleted or renamed away
        text = git_output(["show", f"{ref or 'HEAD'}:{qb.QUIZ_DIR.name}/{name}"], repo)
        if text is not None:
            found[name] = text
    return found


def run(ref: Optional[str], old_dir: Optional[Path], apply: bool, threshold: float = THRESHOLD) -> int:
    versions = old_versions(ref, old_dir)
    stats = qb.read_json_object(qb.STATS_FILE, "question statistics") or {}
    state_path = marathon.STATE_FILE
    state = qb.read_json_object(state_path, "marathon state") if state_path.exists() else None
    total = {"moved": 0, "merged": 0, "queued": 0}
    low: List[str] = []
    files = 0
    for name, old_text in sorted(versions.items()):
        quiz_id = name[:-5]
        try:
            old = load_questions(old_text)
            new = load_questions((qb.QUIZ_DIR / name).read_text(encoding="utf-8"))
        except ValueError as exc:
            print(f"{name}: skipped ({exc})")
            continue
        matches = match_questions(old, new, threshold)
        if not matches:
            continue
        files += 1
        done = apply_matches(quiz_id, matches, stats, state)
        for key in total:
            total[key] += done[key]
        low += [f"  {name}: {o[0][:60]!r} -> {n[0][:60]!r} ({ratio:.0%})" for o, n, ratio in matches
                if ratio < LOW_CONFIDENCE]
        print(f"{name}: {len(matches)} edited question(s) matched ({done['moved']} histories moved, "
              f"{done['merged']} merged, {done['queued']} queue positions kept)")
    print(f"\n{files} file(s) with edited questions; {total['moved']} histories moved, {total['merged']} merged, "
          f"{total['queued']} queue positions kept.")
    if low:
        print(f"Please check these {len(low)} lower-confidence match(es):")
        print("\n".join(low))
    if not files:
        print("Nothing to migrate.")
        return 0
    if not apply:
        print("\nThis was only a preview. Run again with --apply to save the changes.")
        return 0
    ok = qb.save_data(qb.STATS_FILE, stats, "The question statistics were not migrated.")
    if state is not None:
        ok = qb.save_data(state_path, state, "The marathon queue was not migrated.") and ok
    print("Saved." if ok else "Saving failed.")
    return 0 if ok else 1


def main(argv: Any = None) -> int:
    parser = argparse.ArgumentParser(description="Carry question history over after editing question wording.")
    parser.add_argument("--from-git", metavar="REF", default="HEAD", help="compare with this commit (default HEAD)")
    parser.add_argument("--old-dir", type=Path, help="compare with a folder of old quiz files instead of git")
    parser.add_argument("--apply", action="store_true", help="save the changes (without it: preview only)")
    parser.add_argument("--threshold", type=float, default=THRESHOLD,
                        help=f"how alike two questions must be, 0-1 (default {THRESHOLD})")
    args = parser.parse_args(argv)
    try:
        return run(args.from_git, args.old_dir, args.apply, args.threshold)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
