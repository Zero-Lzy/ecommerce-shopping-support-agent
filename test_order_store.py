from datetime import date
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from order_store import OrderError, OrderStore
from product_tools import Catalog

ROOT = Path(__file__).resolve().parent
SESSION = "SHOP-01-CHECKOUT"
ORDER_ID = "ORDER-" + SESSION


class OrderStoreTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.db = Path(scratch.name) / "orders demo.sqlite3"
        self.catalog = Catalog()
        with OrderStore.open(self.db, create=True) as store:
            store.seed(self.catalog)

    def cli_args(self, *args, db=None):
        return [sys.executable, "-B", str(ROOT / "app.py"), "orders", "--db", str(db or self.db), *args]

    def cli(self, *args, db=None):
        result = subprocess.check_output(self.cli_args(*args, db=db), text=True, timeout=10)
        return json.loads(result)

    def crash(self, operations, db=None):
        script = """
import os
import sys
from order_store import OrderStore
from product_tools import Catalog

with OrderStore.open(sys.argv[1]) as store:
""" + "\n".join("    " + line for line in operations.strip().splitlines())
        result = subprocess.run([sys.executable, "-B", "-c", script, str(db or self.db), SESSION],
                                cwd=ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 73, result.stderr)

    def test_recovery_after_lookup_and_before_confirmation_matches_uninterrupted_run(self):
        self.crash("""
store.start(sys.argv[2], Catalog(), 'A2', 2)
os._exit(73)
""")
        looked_up = self.cli("status", SESSION)
        self.assertEqual((looked_up["stage"], looked_up["version"]), ("LOOKUP_RECORDED", 1))
        self.assertEqual(looked_up["stock_evidence"]["result"], {"sku": "A2", "stock": 3})

        self.crash("""
store.resume(sys.argv[2])
os._exit(73)
""")
        pending = self.cli("resume", SESSION)
        self.assertEqual((pending["stage"], pending["version"]), ("AWAITING_CONFIRMATION", 2))
        self.assertEqual(pending["purchase"], looked_up["purchase"])
        self.assertEqual(len(self.cli("history", SESSION)), 2)
        with OrderStore.open(self.db) as store, patch("order_store.preview_order", side_effect=AssertionError):
            self.assertEqual(store.resume(SESSION), pending)
            with self.assertRaisesRegex(OrderError, "找不到订单"):
                store.order(ORDER_ID)

        self.cli("confirm", SESSION, "--expected-version", "2", "--confirm")
        uninterrupted = self.db.with_name("uninterrupted.sqlite3")
        with OrderStore.open(uninterrupted, create=True) as store:
            store.seed(self.catalog)
            store.start(SESSION, self.catalog, "A2", 2)
            store.resume(SESSION)
            store.confirm(SESSION, 2, True)
            expected_history = store.history(SESSION)
            expected_order = store.order(ORDER_ID)
        self.assertEqual(self.cli("show", ORDER_ID), expected_order)
        self.assertEqual(self.cli("history", SESSION), expected_history)

    def test_process_death_inside_commit_rolls_back_order_event_and_checkpoint(self):
        self.cli("start", SESSION, "--sku", "A2")
        self.cli("resume", SESSION)
        self.crash("""
write_event = store.record_event
def exit_after_writing(*args):
    write_event(*args)
    os._exit(73)
store.record_event = exit_after_writing
store.confirm(sys.argv[2], 2, True)
""")
        with OrderStore.open(self.db) as store:
            self.assertEqual(store.load(SESSION)["stage"], "AWAITING_CONFIRMATION")
            self.assertEqual([row["version"] for row in store.history(SESSION)], [1, 2])
            self.assertIsNone(store.db.execute("SELECT 1 FROM orders WHERE id = ?", (ORDER_ID,)).fetchone())
        self.assertEqual(self.cli("confirm", SESSION, "--expected-version", "2", "--confirm")["version"], 3)

    def test_purchase_snapshot_applies_after_return_policy_update(self):
        when = date(2026, 1, 16)
        with OrderStore.open(self.db) as store:
            old_order = store.order("RETAIL-DELIVERED-V1")
            store.set_policy("returns-v2")
            eligible = store.assess("RETAIL-DELIVERED-V1", "return", when)
            rollover = store.assess("RETAIL-DELIVERED-V2", "return", when)
            self.assertEqual(store.order("RETAIL-DELIVERED-V1"), old_order)
        self.assertEqual(eligible["active_policy_version"], "returns-v2")
        self.assertEqual(eligible["purchase_policy"]["version"], "returns-v1")
        self.assertEqual(eligible["purchase_policy"]["return_window_days"], 30)
        self.assertTrue(eligible["eligible"])
        self.assertEqual(rollover["purchase_policy"]["return_window_days"], 7)
        self.assertEqual(rollover["reason"], "OUTSIDE_RETURN_WINDOW")

    def test_retail_status_rules_are_read_only(self):
        when = date(2026, 1, 16)
        with OrderStore.open(self.db) as store:
            self.assertTrue(store.assess("RETAIL-PENDING", "cancel", when)["eligible"])
            self.assertFalse(store.assess("RETAIL-PROCESSED", "cancel", when)["eligible"])
            self.assertFalse(store.assess("RETAIL-PENDING", "return", when)["eligible"])
            self.assertEqual(store.order("RETAIL-PENDING")["status"], "pending")
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 4)

    def test_confirmation_requires_current_stage_explicit_approval_and_reviewed_policy(self):
        with OrderStore.open(self.db) as store:
            store.start(SESSION, self.catalog, "A2", 1)
            with self.assertRaises(OrderError) as too_early:
                store.confirm(SESSION, 1, True)
            self.assertEqual(too_early.exception.code, "INVALID_STAGE")
            store.resume(SESSION)
            with self.assertRaises(OrderError) as unapproved:
                store.confirm(SESSION, 2, False)
            self.assertEqual(unapproved.exception.code, "CONFIRMATION_REQUIRED")
            store.set_policy("returns-v2")
            with self.assertRaises(OrderError) as stale_policy:
                store.confirm(SESSION, 2, True)
            self.assertEqual(stale_policy.exception.code, "POLICY_CHANGED")
            self.assertEqual(len(store.history(SESSION)), 2)
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 4)

    def test_two_processes_cannot_commit_the_same_checkpoint(self):
        self.cli("start", SESSION, "--sku", "A2")
        self.cli("resume", SESSION)
        args = self.cli_args("confirm", SESSION, "--expected-version", "2", "--confirm")
        with subprocess.Popen(args, stdout=subprocess.PIPE, text=True) as first, \
                subprocess.Popen(args, stdout=subprocess.PIPE, text=True) as second:
            outcomes = [(p, json.loads(p.communicate(timeout=10)[0])) for p in (first, second)]
        self.assertEqual(sorted(p.returncode for p, _ in outcomes), [0, 1])
        errors = [value["error"] for p, value in outcomes if p.returncode]
        self.assertEqual(errors, ["VERSION_CONFLICT"])
        with OrderStore.open(self.db) as store:
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM orders WHERE id = ?", (ORDER_ID,)).fetchone()[0], 1)
            self.assertEqual([event["version"] for event in store.history(SESSION)], [1, 2, 3])

    def test_missing_db_does_not_create_an_empty_file(self):
        missing = self.db.with_name("missing.sqlite3")
        with self.assertRaises(sqlite3.OperationalError), OrderStore.open(missing):
            pass
        self.assertFalse(missing.exists())
