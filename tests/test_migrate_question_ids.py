"""Tests for migrate_question_ids.py: question history survives edits to the wording."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import marathon
import migrate_question_ids as mq
import quiz_bot as qb


def q(text, correct="Right", wrong=("Wrong one", "Wrong two")):
    return [text, [correct, *wrong], 0, ""]


OLD = [q("Which river is the longest in India?", "Ganga"),
       q("Who wrote the Indian national anthem?", "Tagore"),
       q("What is the capital of Karnataka?", "Bengaluru"),
       q("Which gas do plants take in? SSC CGL 26/09/2020 (1st Shift)", "Carbon dioxide")]


class MatchTests(unittest.TestCase):
    def test_a_typo_fix_and_a_removed_tag_are_matched(self):
        new = [OLD[0], q("Who wrote the Indian national anthem ?", "Tagore"), OLD[2],
               q("Which gas do plants take in?", "Carbon dioxide")]
        matches = mq.match_questions([tuple(x) for x in OLD], [tuple(x) for x in new])
        self.assertEqual(sorted(m[0][0][:12] for m in matches), ["Which gas do", "Who wrote th"])
        self.assertTrue(all(ratio >= mq.THRESHOLD for _o, _n, ratio in matches))

    def test_unchanged_and_really_different_questions_are_left_alone(self):
        new = [OLD[0], OLD[1], OLD[2], q("Name the smallest planet in the solar system", "Mercury")]
        matches = mq.match_questions([tuple(x) for x in OLD], [tuple(x) for x in new])
        self.assertEqual(matches, [])

    def test_each_old_question_is_used_once_and_the_closest_wins(self):
        old = [tuple(q("What is the capital of Karnataka?", "Bengaluru"))]
        new = [tuple(q("What is the capital of Karnataka state?", "Bengaluru")),
               tuple(q("What is the capital city of Karnataka?", "Bengaluru"))]
        matches = mq.match_questions(old, new)
        self.assertEqual(len(matches), 1)
        best = max(new, key=lambda item: mq.similarity(old[0], item))
        self.assertEqual(matches[0][1], best)

    def test_a_changed_answer_is_a_different_question(self):
        old = [tuple(q("Largest ocean on Earth?", "Pacific"))]
        new = [tuple(q("Largest ocean on Earth?", "Atlantic"))]
        self.assertEqual(mq.match_questions(old, new), [])                # same wording, but the answer changed
        near = [tuple(q("Largest ocean on Earth?", "Pacific Ocean"))]       # an answer reworded a little: still the same
        self.assertEqual(len(mq.match_questions(old, near)), 1)


class ApplyTests(unittest.TestCase):
    def test_history_moves_and_the_queue_keeps_its_place(self):
        old, new = tuple(OLD[3]), tuple(q("Which gas do plants take in?", "Carbon dioxide"))
        stats = {"questions": {mq.stats_id(old): {"q": "old", "quiz": "Biology", "asked": 3, "correct": 5,
                                                  "last_asked": "2026-12-01T00:00:00Z"}}}
        state = {"queues": {"Biology": ["a", mq.queue_id(old), "b"]}}
        done = mq.apply_matches("Biology", [(old, new, 0.95)], stats, state)
        self.assertEqual(done, {"moved": 1, "merged": 0, "queued": 1})
        self.assertNotIn(mq.stats_id(old), stats["questions"])
        entry = stats["questions"][mq.stats_id(new)]
        self.assertEqual((entry["asked"], entry["correct"], entry["q"]), (3, 5, "Which gas do plants take in?"))
        self.assertEqual(state["queues"]["Biology"], ["a", mq.queue_id(new), "b"])

    def test_two_histories_are_added_together(self):
        old, new = tuple(OLD[3]), tuple(q("Which gas do plants take in?", "Carbon dioxide"))
        stats = {"questions": {
            mq.stats_id(old): {"asked": 2, "correct": 4, "wrong": 1, "last_asked": "2026-12-05T00:00:00Z"},
            mq.stats_id(new): {"asked": 1, "correct": 1, "wrong": 0, "last_asked": "2026-12-09T00:00:00Z", "q": "n"}}}
        done = mq.apply_matches("Biology", [(old, new, 0.95)], stats, None)
        self.assertEqual(done["merged"], 1)
        merged = stats["questions"][mq.stats_id(new)]
        self.assertEqual((merged["asked"], merged["correct"], merged["wrong"], merged["last_asked"]),
                         (3, 5, 1, "2026-12-09T00:00:00Z"))

    def test_questions_without_history_are_fine(self):
        old, new = tuple(OLD[0]), tuple(q("Which river is the longest in India ?", "Ganga"))
        self.assertEqual(mq.apply_matches("Geography", [(old, new, 0.97)], {}, {"queues": {}}),
                         {"moved": 0, "merged": 0, "queued": 0})


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "quizzes").mkdir()
        self.old_dir = self.base / "old"
        self.old_dir.mkdir()
        for target, value in ((qb, ("QUIZ_DIR", self.base / "quizzes")), (qb, ("STATS_FILE", self.base / "stats.json")),
                              (marathon, ("STATE_FILE", self.base / "marathon_state.json"))):
            patcher = mock.patch.object(target, *value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, folder, name, questions):
        (folder / f"{name}.json").write_text(json.dumps(questions), encoding="utf-8")

    def setup_history(self):
        old_items = [tuple(x) for x in OLD]
        self.write(self.old_dir, "Biology_1_Cells", OLD)
        edited = [OLD[0], OLD[1], OLD[2], q("Which gas do plants take in?", "Carbon dioxide")]
        self.write(self.base / "quizzes", "Biology_1_Cells", edited)
        stats = {"questions": {mq.stats_id(old_items[3]): {"q": "x", "quiz": "Biology_1_Cells", "asked": 4,
                                                           "correct": 9, "last_asked": "2026-12-01T00:00:00Z"}}}
        (self.base / "stats.json").write_text(json.dumps(stats), encoding="utf-8")
        state = {"queues": {"Biology_1_Cells": [mq.queue_id(old_items[3])]}}
        (self.base / "marathon_state.json").write_text(json.dumps(state), encoding="utf-8")
        return old_items

    def test_a_preview_changes_nothing_and_apply_saves(self):
        old_items = self.setup_history()
        before = (self.base / "stats.json").read_text(encoding="utf-8")
        self.assertEqual(mq.run(None, self.old_dir, apply=False), 0)
        self.assertEqual((self.base / "stats.json").read_text(encoding="utf-8"), before)
        self.assertEqual(mq.run(None, self.old_dir, apply=True), 0)
        stats = json.loads((self.base / "stats.json").read_text(encoding="utf-8"))
        new_item = (qb.read_json(self.base / "quizzes" / "Biology_1_Cells.json"))[3]
        self.assertEqual(list(stats["questions"]), [qb.question_id(new_item[0], new_item[1][new_item[2]])])
        self.assertEqual(stats["questions"][qb.question_id(new_item[0], new_item[1][0])]["asked"], 4)
        state = json.loads((self.base / "marathon_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["queues"]["Biology_1_Cells"], [mq.queue_id(tuple(new_item))])
        self.assertNotEqual(state["queues"]["Biology_1_Cells"], [mq.queue_id(old_items[3])])

    def test_files_that_only_exist_on_one_side_are_skipped(self):
        self.write(self.old_dir, "Old Name_1_Gone", OLD)
        self.write(self.base / "quizzes", "New Name_1_Here", OLD)
        self.assertEqual(mq.run(None, self.old_dir, apply=True), 0)

    def test_nothing_edited_nothing_to_do(self):
        self.write(self.old_dir, "Biology_1_Cells", OLD)
        self.write(self.base / "quizzes", "Biology_1_Cells", OLD)
        self.assertEqual(mq.run(None, self.old_dir, apply=True), 0)
        self.assertFalse((self.base / "stats.json").exists())

    def test_it_reads_the_old_version_from_git(self):
        repo = self.base

        def git(*args):
            return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)

        git("init", "-q")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "T")
        self.write(repo / "quizzes", "Biology_1_Cells", OLD)
        git("add", "quizzes")
        git("commit", "-qm", "start")
        old_items = [tuple(x) for x in OLD]
        (repo / "stats.json").write_text(json.dumps({"questions": {mq.stats_id(old_items[3]): {"asked": 2}}}),
                                         encoding="utf-8")
        edited = [OLD[0], OLD[1], OLD[2], q("Which gas do plants take in?", "Carbon dioxide")]
        self.write(repo / "quizzes", "Biology_1_Cells", edited)                                  # edited, not committed
        self.assertEqual(mq.run("HEAD", None, apply=True), 0)
        stats = json.loads((repo / "stats.json").read_text(encoding="utf-8"))
        self.assertEqual(len(stats["questions"]), 1)
        self.assertEqual(next(iter(stats["questions"].values()))["asked"], 2)

    def test_outside_a_repository_it_says_so(self):
        with mock.patch.object(mq, "git_output", return_value=None):
            self.assertEqual(mq.main(["--from-git", "HEAD"]), 2)


if __name__ == "__main__":
    unittest.main()
