"""Regression checks for redaction, causal attribution and replay isolation."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from background_jobs import JobQueue
from job_benchmark import ALICE, NOW, prepare
from order_store import OrderError


class RetailTraceTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.orders = root / "orders.sqlite3"
        self.approvals = prepare(self.orders)
        self.queue = JobQueue(self.orders, root / "queue.sqlite3", clock=lambda: NOW)

    def complete(self, job_id):
        cursor = 0
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            rows, done = self.queue.events_after(job_id, ALICE, cursor, wait_seconds=0.1)
            if done:
                return self.queue.replay(job_id, ALICE)
            if rows:
                cursor = rows[-1]["seq"]
        self.fail("Task did not finish")

    def test_budget_fault_replay_does_not_write_and_rerun_preserves_diagnosis(self):
        with self.queue.open():
            job, _ = self.queue.submit({"kind": "evidence", "order_id": "RETAIL-DELIVERED-V1", "evidence_budget": 0,
                                        "question": "PRIVATE_QUERY 这单的退货期限？", "request_key": "PRIVATE_REQUEST"}, ALICE)
            trace = self.complete(job["id"])
            self.assertEqual(trace["state"], "SUCCEEDED")
            self.assertEqual(trace["first_issue"]["name"], "context.assemble")
            self.assertEqual(trace["first_issue"]["attributes"]["error"], "EVIDENCE_BUDGET_EXHAUSTED")
            self.assertEqual(trace["first_issue"]["attributes"]["injected_count"], 0)
            with self.queue.changed:
                changes = self.queue.db.total_changes
                self.assertEqual(trace, self.queue.replay(job["id"], ALICE))
                self.assertEqual(changes, self.queue.db.total_changes)
            blob = json.dumps(trace, ensure_ascii=False)
            for forbidden in ("PRIVATE_QUERY", "PRIVATE_REQUEST", "RETAIL-DELIVERED-V1", "demo-shop", '"actor"'):
                self.assertNotIn(forbidden, blob)
            rerun = self.complete(self.queue.rerun(job["id"], ALICE)["id"])
            self.assertNotEqual(trace["trace_id"], rerun["trace_id"])
            self.assertEqual(trace["trace_id"], rerun["source_trace_id"])
            self.assertEqual(trace["first_issue"]["attributes"], rerun["first_issue"]["attributes"])

    def test_timeout_has_a_diagnosis_even_with_legacy_attempts(self):
        with self.queue.open():
            job, _ = self.queue.submit({"kind": "shopping", "case": "SHOP-01", "request_key": "late",
                                        "delay_ms": 100, "timeout_ms": 5}, ALICE)
            trace = self.complete(job["id"])
            self.assertEqual(trace["state"], "TIMED_OUT")
            first = trace["first_issue"]
            self.assertEqual((first["name"], first["attributes"]["error"]), ("worker.attempt", "TIMED_OUT"))
            with self.queue.changed:
                self.queue.db.execute("UPDATE job_trace_spans SET attributes = ? WHERE job_id = ?",
                                      ('{"status":"ok"}', job["id"]))
            legacy = self.queue.replay(job["id"], ALICE)
            self.assertEqual(legacy["first_issue"]["name"], "job.lifecycle")
            self.assertEqual(legacy["first_issue"]["attributes"]["error"], "TIMED_OUT")

    def test_confirm_error_is_attributed_to_guard_and_trace_is_owner_scoped(self):
        approval = self.approvals["live-checkout"]
        with self.queue.open():
            job, _ = self.queue.submit({"kind": "checkout", "target": "live-checkout", "version": 1, "amount_fen": 9900,
                                        "approval_id": approval, "request_key": "audit"}, ALICE)
            trace = self.complete(job["id"])
            first = trace["first_issue"]
            self.assertEqual((trace["state"], first["name"]), ("FAILED", "order.approval_guard"))
            self.assertEqual(first["attributes"]["submitted_version"], 1)
            self.assertEqual(first["attributes"]["approved_version"], 2)
            self.assertNotIn("sqlite.write_order_ledger", [row["name"] for row in trace["spans"]])
            self.assertNotIn(approval, json.dumps(trace))
            with self.assertRaises(OrderError) as missing:
                self.queue.replay(job["id"], (ALICE[0], "bob"))
            self.assertEqual(missing.exception.code, "JOB_NOT_FOUND")
            with self.assertRaises(OrderError) as blocked:
                self.queue.rerun(job["id"], ALICE)
            self.assertEqual(blocked.exception.code, "WRITE_RERUN_BLOCKED")
