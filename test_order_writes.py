"""Fixed simulations for approval, idempotency and atomic checkout/refund writes."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from order_store import OrderError, OrderStore
from order_writes import OrderWrites
from product_tools import Catalog

ROOT = Path(__file__).resolve().parent
REFUND_ORDER = "RETAIL-DELIVERED-V1"
NOW = datetime(2026, 1, 16, tzinfo=timezone.utc)


class OrderWritesTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "orders.sqlite3"
        with OrderStore.open(self.path, create=True) as store:
            store.seed(Catalog())
            store.set_policy("returns-v2")

    def cli_args(self, *args):
        return [sys.executable, "-B", str(ROOT / "app.py"), "orders", "--db", str(self.path),
                "--demo-date", "2026-01-16", *args]

    def cli(self, *args):
        return json.loads(subprocess.check_output(self.cli_args(*args), text=True, timeout=10))

    def refund_approval(self, amount=3000):
        return self.cli("approve", "refund", REFUND_ORDER, "--amount-fen", str(amount), "--confirm")["approval_id"]

    def refund_args(self, key, approval, amount=3000):
        return ("execute", "refund", REFUND_ORDER, "--amount-fen", str(amount), "--key", key, "--approval", approval)

    def assert_error(self, status, operation, *args):
        with self.assertRaises(OrderError) as caught:
            operation(*args)
        self.assertEqual(caught.exception.code, status)

    def test_response_lost_then_lookup_and_nine_retries_leave_one_refund(self):
        self.assertEqual(self.cli("request", "refund-10")["status"], "NO_COMMITTED_RESULT")
        approval = self.refund_approval()
        # Perform delivery 1, then terminate before the CLI writes the response.
        child = """
import os
import sys
from datetime import datetime, timezone
from order_store import OrderStore
from order_writes import OrderWrites

with OrderStore.open(sys.argv[1]) as store:
    writes = OrderWrites(store, clock=lambda: datetime(2026, 1, 16, tzinfo=timezone.utc))
    writes.execute("refund-10", sys.argv[2], "refund", "RETAIL-DELIVERED-V1", 3000)
    os._exit(74)
"""
        lost = subprocess.run([sys.executable, "-B", "-c", child, str(self.path), approval], cwd=ROOT,
                              capture_output=True, text=True, timeout=10)
        self.assertEqual((lost.returncode, lost.stdout), (74, ""), lost.stderr)
        saved = self.cli("request", "refund-10")
        self.assertEqual((saved["status"], saved["amount_fen"]), ("COMMITTED", 3000))
        for _ in range(9):
            self.assertEqual(self.cli(*self.refund_args("refund-10", approval)), saved)
        ledger = self.cli("ledger", REFUND_ORDER)
        self.assertEqual([(row["kind"], row["amount_fen"], row["ledger_id"]) for row in ledger],
                         [("refund", 3000, saved["ledger_id"])])

    def test_authorization_conflicts_and_replay_after_approval_expires(self):
        approval = self.refund_approval()
        with OrderStore.open(self.path) as store:
            writes = OrderWrites(store, clock=lambda: NOW)
            bob = OrderWrites(store, actor="bob", clock=lambda: NOW)
            another_shop = OrderWrites(store, tenant="other-shop", clock=lambda: NOW)
            later = OrderWrites(store, clock=lambda: NOW + timedelta(minutes=6))

            self.assert_error("CONFIRMATION_REQUIRED", writes.approve, "refund", REFUND_ORDER, 3000, None, False)
            self.assert_error("CONFIRMATION_REQUIRED", writes.execute, "unsigned", "missing", "refund", REFUND_ORDER, 3000)
            self.assert_error("FORBIDDEN", bob.approve, "refund", REFUND_ORDER, 3000, None, True)
            self.assert_error("FORBIDDEN", another_shop.execute, "foreign", approval, "refund", REFUND_ORDER, 3000)
            self.assert_error("APPROVAL_MISMATCH", writes.execute, "wrong-amount", approval, "refund", REFUND_ORDER, 3100)
            self.assert_error("APPROVAL_EXPIRED", later.execute, "expired", approval, "refund", REFUND_ORDER, 3000)
            self.assertEqual(writes.ledger(REFUND_ORDER), [])
            self.assertEqual(store.db.execute("SELECT count(*) FROM order_write_requests").fetchone()[0], 0)

            result = writes.execute("authorized", approval, "refund", REFUND_ORDER, 3000)
            self.assert_error("IDEMPOTENCY_CONFLICT", writes.execute, "authorized", approval, "refund", REFUND_ORDER, 3100)
            self.assert_error("APPROVAL_ALREADY_USED", writes.execute, "second-intent", approval, "refund", REFUND_ORDER, 3000)
            self.assert_error("FORBIDDEN", bob.execute, "authorized", approval, "refund", REFUND_ORDER, 3000)
            self.assertEqual(later.execute("authorized", approval, "refund", REFUND_ORDER, 3000), result)
            self.assertEqual(bob.lookup("authorized")["status"], "NO_COMMITTED_RESULT")
            self.assertEqual(another_shop.lookup("authorized")["status"], "NO_COMMITTED_RESULT")
            self.assertEqual(len(writes.ledger(REFUND_ORDER)), 1)
            self.assertEqual(store.db.execute("SELECT count(*) FROM order_write_requests").fetchone()[0], 1)

    def test_refund_rechecks_eligibility_and_remaining_amount_at_execution(self):
        with OrderStore.open(self.path) as store:
            writes = OrderWrites(store, clock=lambda: NOW)
            self.assert_error("REFUND_INELIGIBLE", writes.approve,
                              "refund", "RETAIL-DELIVERED-V2", 3000, None, True)
            approval1 = writes.approve("refund", REFUND_ORDER, 6000, None, True)["approval_id"]
            approval2 = writes.approve("refund", REFUND_ORDER, 6000, None, True)["approval_id"]
            writes.execute("first-partial", approval1, "refund", REFUND_ORDER, 6000)
            self.assert_error("REFUND_LIMIT_EXCEEDED", writes.execute,
                              "second-partial", approval2, "refund", REFUND_ORDER, 6000)
            self.assertEqual([row["amount_fen"] for row in writes.ledger(REFUND_ORDER)], [6000])
            self.assertEqual(writes.lookup("second-partial")["status"], "NO_COMMITTED_RESULT")

    def test_concurrent_checkout_with_same_key_replays_across_processes(self):
        self.cli("start", "checkout-a2", "--sku", "A2", "--quantity", "2")
        self.cli("resume", "checkout-a2")
        approval = self.cli("approve", "checkout", "checkout-a2", "--amount-fen", "19800",
                            "--expected-version", "2", "--confirm")["approval_id"]
        args = self.cli_args("execute", "checkout", "checkout-a2", "--amount-fen", "19800",
                             "--expected-version", "2", "--approval", approval, "--key", "a2-checkout")
        with subprocess.Popen(args, stdout=subprocess.PIPE, text=True) as first, \
                subprocess.Popen(args, stdout=subprocess.PIPE, text=True) as second:
            results = [json.loads(p.communicate(timeout=10)[0]) for p in (first, second)]
        self.assertEqual((first.returncode, second.returncode), (0, 0))
        self.assertEqual(results[0], results[1])
        order_id = results[0]["order_id"]
        self.assertEqual((order_id, results[0]["checkpoint"]["stage"]), ("ORDER-checkout-a2", "COMPLETED"))
        self.assertEqual(len(self.cli("ledger", order_id)), 1)
        self.assertEqual(self.cli("show", order_id)["purchase"]["confirmation"]["approval_id"], approval)

    def test_request_key_is_scoped_to_tenant(self):
        with OrderStore.open(self.path) as store:
            for tenant in ("store-a", "store-b"):
                writes = OrderWrites(store, tenant=tenant, actor="bob", clock=lambda: NOW)
                session = "checkout-" + tenant
                store.start(session, Catalog(), "A2", 1, owner=writes.identity)
                store.resume(session)
                approval = writes.approve("checkout", session, 9900, 2, True)["approval_id"]
                result = writes.execute("shared-key", approval, "checkout", session, 9900, 2)
                self.assertEqual(writes.lookup("shared-key")["order_id"], "ORDER-" + session)
                self.assertEqual(len(writes.ledger(result["order_id"])), 1)
            rows = store.db.execute("SELECT tenant FROM order_write_requests WHERE request_key = ? ORDER BY tenant",
                                    ("shared-key",)).fetchall()
            self.assertEqual([row["tenant"] for row in rows], ["store-a", "store-b"])

    def test_ledger_and_order_and_checkpoint_roll_back_if_result_write_fails(self):
        self.cli("start", "atomic-a2", "--sku", "A2")
        self.cli("resume", "atomic-a2")
        with OrderStore.open(self.path) as store:
            writes = OrderWrites(store, clock=lambda: NOW)
            approval = writes.approve("checkout", "atomic-a2", 9900, 2, True)["approval_id"]
            store.db.execute("""CREATE TEMP TRIGGER reject_result BEFORE INSERT ON order_write_requests
                                BEGIN SELECT RAISE(ABORT, 'injected result failure'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected result failure"):
                writes.execute("atomic", approval, "checkout", "atomic-a2", 9900, 2)
            self.assertEqual(store.load("atomic-a2")["stage"], "AWAITING_CONFIRMATION")
            self.assertEqual([event["version"] for event in store.history("atomic-a2")], [1, 2])
            self.assertIsNone(store.db.execute("SELECT id FROM orders WHERE id = 'ORDER-atomic-a2'").fetchone())
            self.assertEqual(store.db.execute("SELECT count(*) FROM simulated_ledger").fetchone()[0], 0)
            self.assertEqual(writes.lookup("atomic")["status"], "NO_COMMITTED_RESULT")
            store.db.execute("DROP TRIGGER reject_result")
            self.assertEqual(writes.execute("atomic", approval, "checkout", "atomic-a2", 9900, 2)["status"], "COMMITTED")
