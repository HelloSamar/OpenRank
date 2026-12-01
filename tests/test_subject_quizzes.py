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

    def test_subject_quizzes_get_prefix_topic_and_timer(self):
        expected = {
            "Biology": "bio", "Chemistry": "chem", "Current Affairs": "ca",
            "Economics": "eco", "Geography": "geo", "History": "his",
            "Physics": "phy", "Polity": "pol", "Static GK": "gk",
        }
        for quiz_id, prefix in expected.items():
            self.assertEqual(qb.quiz_prefix(quiz_id), prefix, quiz_id)
            self.assertEqual(qb.quiz_title(quiz_id), quiz_id)
            self.assertEqual(qb.quiz_timer(quiz_id), 15, quiz_id)
            self.assertEqual(qb.SUBJECT_BY_PREFIX[prefix], quiz_id)

    def test_legacy_ids_are_unchanged(self):
        self.assertEqual(qb.quiz_prefix("ows000"), "ows")
        self.assertEqual(qb.quiz_title("ows000"), "OWS000")
        self.assertEqual(qb.quiz_prefix("Idioms_idm"), "idm")

    def test_catalog_reports_subject_topics(self):
        rows = {r["id"]: r for r in qb.quiz_catalog()}
        for quiz_id in ("Biology", "Static GK", "Current Affairs"):
            self.assertIn(quiz_id, rows)
            self.assertNotEqual(rows[quiz_id]["topic"], "General", quiz_id)


if __name__ == "__main__":
    unittest.main()
