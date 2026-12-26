"""Tests for the safety nets: owner alerts, late quizzes, name checks, rename helper,
test chat, anonymous scores and the weekly pin."""

import itertools
import json
import os
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import quiz_bot as qb
import responder
import test_commands as tc

REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 10, 22, 8, 0, tzinfo=timezone.utc)


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%MZ")


class SafetyCase(tc.CommandCase):
    """CommandCase gives: a fake Telegram, OWNER_CHAT_ID=900, a quiz called ows900 (3 questions).

    The fake bot starts with a correct command menu, so the menu repair stays silent here.
    """

    def setUp(self):
        super().setUp()
        self.fake.menus = {"default": [{"command": c, "description": d}
                                       for c, d in responder.COMMANDS]}


# --------------------------------------------------------------------------- alerts
class AlertTests(SafetyCase):
    def test_a_problem_is_reported_once_per_period_and_repeated_later(self):
        self.assertTrue(qb.owner_alert("tok", "k1", "something broke", now=NOW))
        in_5h, in_7h = NOW + timedelta(hours=5), NOW + timedelta(hours=7)
        self.assertFalse(qb.owner_alert("tok", "k1", "something broke", now=in_5h))
        self.assertTrue(qb.owner_alert("tok", "k1", "something broke", now=in_7h))
        self.assertTrue(qb.owner_alert("tok", "k2", "another thing", now=NOW))      # other key
        self.assertEqual(len(self.fake.alerts()), 3)
        self.assertTrue(self.fake.alerts()[0].startswith("\u26A0\uFE0F something broke"))
        self.assertIn("k1", json.loads((self.tmp / "alerts.json").read_text()))

    def test_custom_repeat_period(self):
        qb.owner_alert("tok", "daily", "x", repeat_hours=24, now=NOW)
        self.assertFalse(qb.owner_alert("tok", "daily", "x", repeat_hours=24,
                                        now=NOW + timedelta(hours=23)))
        self.assertTrue(qb.owner_alert("tok", "daily", "x", repeat_hours=24,
                                       now=NOW + timedelta(hours=25)))

    def test_without_an_owner_nothing_is_sent(self):
        with mock.patch.dict(os.environ, {"OWNER_CHAT_ID": ""}):
            self.assertFalse(qb.owner_alert("tok", "k", "x", now=NOW))
        self.assertEqual(self.fake.sent, [])
        self.assertFalse((self.tmp / "alerts.json").exists())

    def test_an_unreachable_owner_is_retried_next_time(self):
        self.fake.fail_owner = True
        self.assertFalse(qb.owner_alert("tok", "k", "x", now=NOW))
        self.assertFalse((self.tmp / "alerts.json").exists())
        self.fake.fail_owner = False
        self.assertTrue(qb.owner_alert("tok", "k", "x", now=NOW))

    def test_an_alert_never_raises(self):
        with mock.patch.object(qb, "send_text", side_effect=RuntimeError("boom")):
            self.assertFalse(qb.owner_alert("tok", "k", "x", now=NOW))

    def test_old_alert_records_are_forgotten(self):
        self.write("alerts.json", {"old": iso(NOW - timedelta(days=40)),
                                   "recent": iso(NOW - timedelta(days=2))})
        qb.owner_alert("tok", "new", "x", now=NOW)
        self.assertEqual(sorted(json.loads((self.tmp / "alerts.json").read_text())),
                         ["new", "recent"])


class FailureAlertTests(SafetyCase):


    def test_a_weekly_leaderboard_failure_is_reported(self):
        now = datetime(2026, 10, 25, 13, 45, tzinfo=timezone.utc)      # Sunday 19:15 IST
        start = qb.week_start_for(now)
        scores = {"weekly_posted": [], "weeks": {qb.week_key(start): {
            "users": {"u1": {"name": "Ravi", "points": 3}}}}}
        real = qb.send_message

        def refuse_group(token, chat_id, text, session=None):
            if chat_id == "-100":
                return qb.TelegramResult(ok=False, data={}, status=500)
            return real(token, chat_id, text, session)

        with mock.patch.object(qb, "send_message", refuse_group):
            self.assertFalse(qb.post_weekly_if_due("tok", "-100", scores, now))
        self.assertIn("weekly leaderboard could not be posted", self.fake.alerts()[0])


# --------------------------------------------------------------------------- name checks
class NameCheckTests(SafetyCase):


    def test_similar_ids_ignore_case_and_dash_variants(self):
        self.make_quiz("One\u2011Word-Substitutions_ows", 2)
        self.assertEqual(qb.similar_quiz_ids("one-word-substitutions_OWS"),
                         ["One\u2011Word-Substitutions_ows"])
        self.assertEqual(qb.similar_quiz_ids("ows900"), [])
        with self.assertRaises(ValueError) as caught:
            qb.load_quiz("ONE-WORD-SUBSTITUTIONS_ows")
        self.assertIn("similar name exists", str(caught.exception))


# --------------------------------------------------------------------------- anonymous scores
class AnonymousScoresTests(SafetyCase):
    def test_keys_are_stable_hashes_without_the_id(self):
        key = qb.user_key(8630381516)
        self.assertEqual(key, qb.user_key(8630381516))
        self.assertNotEqual(key, qb.user_key(8630381517))
        self.assertNotIn("8630381516", key)
        self.assertRegex(key, r"^u[0-9a-f]{16}$")

    def test_the_secret_changes_the_key(self):
        with mock.patch.dict(os.environ, {"SCORES_SALT": "one"}):
            first = qb.user_key(5)
        with mock.patch.dict(os.environ, {"SCORES_SALT": "two"}):
            second = qb.user_key(5)
        with mock.patch.dict(os.environ, {"SCORES_SALT": "", "BOT_TOKEN": "t1"}):
            third = qb.user_key(5)
        self.assertEqual(len({first, second, third}), 3)

    def test_old_scores_are_converted_and_merged(self):
        scores = {"weekly_posted": [], "weeks": {"w": {"users": {
            "123": {"name": "Asha", "points": 4.0, "correct": 2, "wrong": 0, "skipped": 1,
                    "seconds": 10.0, "quizzes": 1},
            qb.user_key(123): {"name": "Asha K", "points": 1.5, "correct": 1, "wrong": 1,
                               "skipped": 0, "seconds": 5.0, "quizzes": 1},
            "999": {"name": "Ravi", "points": 2.0}}}}}
        self.assertTrue(qb.anonymise_scores(scores))
        users = scores["weeks"]["w"]["users"]
        self.assertEqual(sorted(users), sorted([qb.user_key(123), qb.user_key(999)]))
        merged = users[qb.user_key(123)]
        self.assertEqual((merged["points"], merged["correct"], merged["quizzes"]), (5.5, 3, 2))
        self.assertEqual(merged["name"], "Asha K")
        self.assertFalse(qb.anonymise_scores(scores))                  # nothing left to do


# --------------------------------------------------------------------------- weekly pin
class PinTests(SafetyCase):
    def weekly(self):
        now = datetime(2026, 10, 25, 13, 45, tzinfo=timezone.utc)
        start = qb.week_start_for(now)
        scores = {"weekly_posted": [], "weeks": {qb.week_key(start): {
            "users": {"u1": {"name": "Ravi", "points": 3}}}}}
        return qb.post_weekly_if_due("tok", "-100", scores, now), scores

    def test_off_by_default(self):
        self.assertFalse(qb.PIN_WEEKLY_LEADERBOARD)
        self.assertTrue(self.weekly()[0])
        self.assertEqual(self.fake.pinned, [])

    def test_the_leaderboard_is_pinned_when_switched_on(self):
        with mock.patch.object(qb, "PIN_WEEKLY_LEADERBOARD", True):
            ok, _ = self.weekly()
        self.assertTrue(ok)
        self.assertEqual(len(self.fake.pinned), 1)
        self.assertEqual(self.fake.pinned[0]["message_id"], 1)
        self.assertTrue(self.fake.pinned[0]["disable_notification"])

    def test_a_refused_pin_is_not_fatal(self):
        real_post = self.fake.post

        def refuse_pin(url, json=None, timeout=None):
            if url.endswith("pinChatMessage"):
                return tc.tq.FakeResponse({"ok": False, "description": "not enough rights"}, 400)
            return real_post(url, json=json, timeout=timeout)

        self.fake.post = refuse_pin
        with mock.patch.object(qb, "PIN_WEEKLY_LEADERBOARD", True):
            ok, scores = self.weekly()
        self.assertTrue(ok)
        self.assertEqual(len(scores["weekly_posted"]), 1)


# --------------------------------------------------------------------------- workflows
class WorkflowFileTests(unittest.TestCase):
    """Plain-text checks (no YAML library needed in CI)."""

    def read(self, name):
        return (REPO / ".github" / "workflows" / name).read_text(encoding="utf-8")

    def test_only_the_two_workflows_that_are_used_exist(self):
        found = sorted(path.name for path in (REPO / ".github" / "workflows").glob("*.yml"))
        self.assertEqual(found, ["admin_bot.yml", "validate.yml"])

    def test_the_listener_wakes_up_off_the_top_of_the_hour_every_15_minutes(self):
        match = re.search(r'cron:\s*"([^"]+)"', self.read("admin_bot.yml"))
        minutes = [int(m) for m in match.group(1).split()[0].split(",")]
        self.assertEqual(len(minutes), 4)
        self.assertNotIn(0, minutes)
        self.assertEqual([b - a for a, b in itertools.pairwise(minutes)], [15, 15, 15])

    def test_a_hung_run_cannot_hold_the_lock_for_hours(self):
        for name, limit in (("admin_bot.yml", 355), ("validate.yml", 10)):         # GitHub stops any job after 360 min
            minutes = int(re.search(r"timeout-minutes:\s*(\d+)", self.read(name)).group(1))
            self.assertLessEqual(minutes, limit, name)

    def test_the_listener_stops_before_the_job_limit_and_keeps_one_listener_only(self):
        text = self.read("admin_bot.yml")
        self.assertIn("--max-minutes 330 --hard-minutes 345", text)
        self.assertRegex(text, r"concurrency:\s*\n\s+group: .*admin-quiz-bot")
        self.assertIn("cancel-in-progress: false", text)

    def test_the_admin_workflow_has_the_inputs_and_secrets(self):
        text = self.read("admin_bot.yml")
        for needle in ("test_chat:", "preflight:", "type: boolean", "BOT_TOKEN", "CHAT_ID", "TEST_CHAT_ID", "SCORES_SALT",
                       "OWNER_CHAT_ID", "HEARTBEAT_URL", "--test-chat", "--preflight", "admin_quiz.commit_data(",
                       "bot_hours.py --in-window", "gh workflow run admin_bot.yml"):
            self.assertIn(needle, text)
        import admin_quiz                                   # the final save step goes through commit_data
        for name in ("scores.json", "stats.json", "alerts.json", "usage.json"):
            self.assertIn(name, admin_quiz.DATA_FILES)
        self.assertEqual(admin_quiz.SUBSCRIPTIONS_FILE, "subscriptions.json")

    def test_the_removed_workflows_are_not_referenced_any_more(self):
        for name in ("admin_bot.yml", "validate.yml"):
            text = self.read(name)
            for old in ("quiz.yml", "marathon", "rename-quiz", "schedule.json", "sent.json", "marathon_state"):
                self.assertNotIn(old, text, f"{name} still mentions {old}")

    def test_the_validate_workflow_checks_the_quiz_files_and_runs_the_tests(self):
        text = self.read("validate.yml")
        for needle in ("pull_request:", "python check_quizzes.py", "unittest discover"):
            self.assertIn(needle, text)

    def test_inputs_are_never_pasted_into_shell_scripts(self):
        """Typed input must reach the script only through env variables (no script injection)."""
        for name in ("admin_bot.yml", "validate.yml"):
            for line in self.read(name).splitlines():
                if "${{ inputs." in line:
                    allowed = (r"^\s+(([A-Z_]+|group): \$\{\{ inputs\.\w+( && '[\w-]+' \|\| '[\w-]+')? \}\}|if: .*)\s*$")
                    self.assertRegex(line, allowed, line)


if __name__ == "__main__":
    unittest.main()
