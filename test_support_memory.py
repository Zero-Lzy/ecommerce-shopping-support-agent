from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent


class SupportMemoryTest(unittest.TestCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.db = Path(data.name) / "orders.sqlite3"
        self.order("seed")

    def cli(self, *args, success=True):
        result = subprocess.run([sys.executable, "-B", str(ROOT / "app.py"), *args],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return json.loads(result.stdout) if result.stdout else result.stderr

    def order(self, *args, day="2026-01-16", tenant="demo-shop", actor="alice", success=True):
        return self.cli("orders", "--db", str(self.db), "--demo-date", day, "--tenant", tenant, "--actor", actor,
                        *args, success=success)

    def set_budget(self, amount, version, *args, **kwargs):
        return self.order("preference", "set", "--budget-fen", str(amount), "--expected-version", str(version), *args, **kwargs)

    def test_restart_uses_purchase_evidence_and_revalidates_at_review(self):
        self.set_budget(10000, 0)
        before = self.order("show", "RETAIL-DELIVERED-V1")
        stage1 = self.order("handoff", "start", "exchange-a2", "RETAIL-DELIVERED-V1")
        self.assertEqual((stage1["version"], stage1["stage"]), (1, "AWAITING_REVIEW"))
        self.assertEqual(stage1["pending_steps"], ["review_return"])
        self.assertEqual(stage1["current_preference"]["budget_fen"], 10000)
        self.order("set-policy", "returns-v2")
        self.set_budget(8500, 1)
        stage2 = self.order("handoff", "review", "exchange-a2", "--expected-version", "1")
        self.assertEqual((stage2["version"], stage2["stage"]), (2, "REVIEWED"))
        self.assertEqual(stage2["evidence_ids"], stage1["evidence_ids"])
        self.assertEqual(stage2["current_preference"]["budget_fen"], 8500)
        self.assertIn("30 天", stage2["review"]["purchase_terms"])
        self.assertEqual(stage2["review"]["active_policy_version"], "returns-v2")
        self.assertTrue(stage2["review"]["return_eligible"])
        self.assertEqual(stage2["review"]["exchange_status"], "MANUAL_REVIEW_REQUIRED")
        after = self.order("show", "RETAIL-DELIVERED-V1")
        self.assertEqual(after, before)
        self.assertEqual(self.order("ledger", "RETAIL-DELIVERED-V1"), [])
        repeated = self.order("handoff", "review", "exchange-a2", "--expected-version", "1", day="2026-02-20")
        self.assertEqual(repeated["review"], stage2["review"])
        self.order("handoff", "start", "late-review", "RETAIL-DELIVERED-V1")
        late = self.order("handoff", "review", "late-review", "--expected-version", "1", day="2026-02-20")
        self.assertEqual(late["review"]["reason"], "OUTSIDE_RETURN_WINDOW")

    def test_deleted_preference_disappears_from_old_task_and_rejects_late_update(self):
        self.set_budget(10000, 0)
        self.order("handoff", "start", "old", "RETAIL-DELIVERED-V1")
        self.set_budget(8500, 1)
        deleted = self.order("preference", "delete", "--expected-version", "2")
        self.assertEqual((deleted["version"], deleted["status"]), (3, "DELETED"))
        self.assertEqual(self.set_budget(15000, 2, success=False)["error"], "VERSION_CONFLICT")
        status = self.order("handoff", "status", "old")
        self.assertEqual(status["current_preference"], deleted)
        self.assertNotIn("budget_fen", status["current_preference"])
        self.assertEqual(self.order("show", "RETAIL-DELIVERED-V1")["purchase"]["policy"]["version"], "returns-v1")
        self.assertEqual(self.set_budget(9000, 3)["version"], 4)

    def test_preferences_and_handoffs_are_isolated_by_actor_and_tenant(self):
        self.set_budget(10000, 0)
        self.order("handoff", "start", "x", "RETAIL-DELIVERED-V1")
        for identity in ({"actor": "bob"}, {"tenant": "other-shop"}):
            with self.subTest(identity=identity):
                self.assertEqual(self.order("preference", "get", **identity)["status"], "NOT_SET")
                self.assertEqual(self.order("handoff", "status", "x", success=False, **identity)["error"], "TASK_NOT_FOUND")
                self.assertEqual(self.order("handoff", "start", "x", "RETAIL-DELIVERED-V1",
                                            success=False, **identity)["error"], "FORBIDDEN")
                self.assertEqual(self.set_budget(7000, 0, **identity)["budget_fen"], 7000)
        self.assertEqual(self.order("preference", "get")["budget_fen"], 10000)

    def test_preference_expiry_and_explicit_budget_on_recommendation(self):
        self.set_budget(10000, 0, "--ttl-days", "1")
        expired = self.order("preference", "get", day="2026-01-17")
        self.assertEqual((expired["version"], expired["status"]), (1, "EXPIRED"))
        self.assertNotIn("budget_fen", expired)
        today = datetime.now(timezone.utc).date().isoformat()
        self.set_budget(10000, 1, day=today)
        args = ("recommend", "--preference-db", str(self.db), "--width", "82", "--ring", "no")
        self.assertEqual(self.cli(*args)["turns"][0]["action"], "recommend")
        self.assertEqual(self.cli(*args, "--budget", "85")["turns"][0]["action"], "no_match")
        self.order("preference", "delete", "--expected-version", "2", day=today)
        self.assertIn("没有有效预算偏好", self.cli(*args, success=False))
