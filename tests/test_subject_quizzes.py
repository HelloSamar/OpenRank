"""Regression tests for the newly added subject quiz filenames."""

import unittest

import quiz_bot as qb


class NewSubjectQuizTests(unittest.TestCase):
    def test_unsuffixed_subject_files_are_valid_quiz_ids(self):
        quiz_ids = (
            "Biology", "Chemistry", "Current Affairs", "Economics",
            "Geography", "History", "Physics", "Polity", "Static GK",
        )
        for quiz_id in quiz_ids:
            self.assertTrue(qb.valid_quiz_id(quiz_id), quiz_id)

    def test_subject_quiz_names_are_not_treated_as_legacy_suffixes(self):
        for quiz_id in (
            "Biology", "Chemistry", "Current Affairs", "Economics",
            "Geography", "History", "Physics", "Polity", "Static GK",
        ):
            self.assertEqual(qb.quiz_display_name(quiz_id), quiz_id)


if __name__ == "__main__":
    unittest.main()
