"""Tests for the rank medals on the weekly/monthly boards and the sent.json trimming."""

import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import quiz_bot as qb

IST = qb.LOCAL_TZ


def user(name, points, seconds=60.0):
    return {"name": name, "points": points, "correct": int(points), "wrong": 0,
            "skipped": 0, "seconds": seconds}


class MedalTests(unittest.TestCase):
    def lines(self, users):
        start = datetime(2026, 10, 26, tzinfo=IST)
        text = qb.build_weekly_message(start, users, start)
        return [line for line in text.splitlines() if " - " in line and "/" in line]

    def test_top_three_get_medals_and_the_rest_get_numbers(self):
        users = {str(i): user(f"P{i}", 10 - i) for i in range(5)}
        lines = self.lines(users)
        self.assertTrue(lines[0].startswith("\U0001F947 P0"))
        self.assertTrue(lines[1].startswith("\U0001F948 P1"))
        self.assertTrue(lines[2].startswith("\U0001F949 P2"))
        self.assertTrue(lines[3].startswith("4. P3"))
        self.assertTrue(lines[4].startswith("5. P4"))

    def test_tied_people_share_a_medal(self):
        users = {"a": user("A", 9), "b": user("B", 8), "c": user("C", 8), "d": user("D", 5)}
        lines = self.lines(users)
        self.assertTrue(lines[1].startswith("\U0001F948 B"))
        self.assertTrue(lines[2].startswith("\U0001F948 C"))
        self.assertTrue(lines[3].startswith("4. D"))

    def test_the_monthly_board_has_medals_too(self):
        start = datetime(2026, 10, 31, 20, tzinfo=IST)
        text = qb.build_monthly_message(start, {"a": user("A", 3)}, start)
        self.assertIn("\U0001F947 A - ", text)


class FinalResultTests(unittest.TestCase):
    def test_final_result_uses_medals_then_numbers(self):
        cards = [qb.Scorecard(i, f"P{i}", 5 - i, 0, 0, float(5 - i), 10.0) for i in range(4)]
        polls = [qb.SentPoll("p", "q", 0, "a", 0.0, "id")] * 5
        text = qb.build_results_message("T", polls, cards, True, "")
        self.assertIn("\U0001F947 P0 - ", text)
        self.assertIn("\U0001F949 P2 - ", text)
        self.assertIn("4. P3 - ", text)


class TrimSentTests(unittest.TestCase):
    def record(self, count):
        return {f"q{i}@x": {"posted_at": f"2026-10-{i + 1:02d}T06:00:00Z", "sent": 2,
                            "failed": 0, "skipped": 0,
                            "questions": [{"id": "a", "q": "x"}]} for i in range(count)}

    def test_only_the_newest_lists_are_kept_and_no_record_is_removed(self):
        rec = self.record(6)
        dropped = qb.trim_sent_questions(rec, keep=2)
        self.assertEqual(dropped, 4)
        self.assertEqual(len(rec), 6)
        with_lists = sorted(k for k, v in rec.items() if "questions" in v)
        self.assertEqual(with_lists, ["q4@x", "q5@x"])
        self.assertEqual(rec["q0@x"]["sent"], 2)

    def test_nothing_changes_when_under_the_limit(self):
        rec = self.record(3)
        self.assertEqual(qb.trim_sent_questions(rec, keep=5), 0)
        self.assertTrue(all("questions" in v for v in rec.values()))


if __name__ == "__main__":
    unittest.main()
