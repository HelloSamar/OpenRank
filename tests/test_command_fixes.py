import unittest
from types import SimpleNamespace
from unittest import mock

import quiz_bot as qb
import responder as rs


def question(n):
    return (f"Question {n}?", ["a", "b", "c", "d"], 0, "")


class MistakeFixTests(unittest.TestCase):
    def setUp(self):
        self.qs = [question(n) for n in range(15)]
        self.ids = [qb.question_id(q[0], q[1][q[2]]) for q in self.qs]
        self.scores = {"players": {qb.user_key(1): {"mistakes": []}}}
        self.items = self.scores["players"][qb.user_key(1)]["mistakes"]

    def test_stale_entries_do_not_hide_older_mistakes(self):
        self.items.extend([["Q", self.ids[0]]] + [["Q", "gone"]] * 10)
        with mock.patch.object(qb, "load_quiz", return_value=self.qs):
            taken, left = qb.take_mistakes(1, self.scores)
        self.assertEqual(([t[0] for t in taken], left), (["Question 0?"], 0))

    def test_unsent_questions_are_kept(self):
        self.items.extend([["Q", i] for i in self.ids[:3]])
        api = mock.MagicMock(side_effect=lambda method, payload: SimpleNamespace(
            ok=method != "sendPoll", data={}, description=""))
        with mock.patch.object(qb, "load_quiz", return_value=self.qs):
            bot = rs.Responder(api, lambda: "", sleep=lambda s: None,
                               mistakes_provider=lambda u: qb.take_mistakes(u, self.scores),
                               mistakes_restore=lambda u, q: qb.restore_mistakes(u, q, self.scores))
            bot.handle({"message": {"chat": {"id": 1, "type": "private"}, "from": {"id": 1},
                                    "text": "/mistakes"}})
        self.assertEqual(self.scores["players"][qb.user_key(1)]["mistakes"], [["Q", i] for i in self.ids[:3]])


class RateLimitTests(unittest.TestCase):
    def test_the_limit_resets_after_a_minute(self):
        now, api = [0.0], mock.MagicMock(return_value=SimpleNamespace(ok=True, data={}, description=""))
        bot = rs.Responder(api, lambda: "LIST", max_per_user=2, clock=lambda: now[0])
        update = {"message": {"chat": {"id": 1, "type": "private"}, "from": {"id": 1}, "text": "/quizlists"}}
        for _ in range(4):
            bot.handle(update)
        first = api.call_count
        now[0] = 61.0
        bot.handle(update)
        self.assertEqual((first, api.call_count), (2, 3))
