"""Regression tests for durable queue boundaries and committed-order recovery."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from background_jobs import JobQueue
from job_benchmark import ALICE, NOW, prepare
from order_store import OrderError, OrderStore
from order_writes import OrderWrites

ROOT = Path(__file__).resolve().parent


class BackgroundJobsTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.orders = self.root / "orders.sqlite3"
        self.jobs = self.root / "jobs.sqlite3"
        self.approvals = prepare(self.orders)

    def queue(self, queue_class=JobQueue, **kwargs):
        return queue_class(self.orders, self.jobs, clock=lambda: NOW, workers=1, **kwargs)

    def checkout(self):
        return {"kind": "checkout", "target": "live-checkout", "version": 2, "amount_fen": 9900,
                "approval_id": self.approvals["live-checkout"], "request_key": "checkout"}

    def event(self, queue, job_id, wanted):
        cursor, trace = 0, []
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            batch, done = queue.events_after(job_id, ALICE, cursor, wait_seconds=0.1)
            trace.extend(batch)
            if trace:
                cursor = trace[-1]["seq"]
            if any(row["event"] == wanted for row in trace):
                return trace
            if done:
                break
        self.fail(f"缺少 {wanted}，实际事件：{trace}")

    def test_queue_capacity_is_released_on_cancel_and_scoped_by_owner(self):
        with self.queue(pending_limit=1).open() as queue:
            running, _ = queue.submit({"kind": "shopping", "case": "SHOP-01", "request_key": "hold", "delay_ms": 4000}, ALICE)
            self.event(queue, running["id"], "STARTED")
            pending, _ = queue.submit(self.checkout(), ALICE)
            with self.assertRaises(OrderError) as full:
                queue.submit({"kind": "shopping", "case": "SHOP-02", "request_key": "full"}, ALICE)
            self.assertEqual(full.exception.code, "QUEUE_FULL")
            with self.assertRaises(OrderError) as missing:
                queue.cancel(pending["id"], (ALICE[0], "bob"))
            self.assertEqual(missing.exception.code, "JOB_NOT_FOUND")
            duplicate, replayed = queue.submit(self.checkout(), ALICE)
            self.assertTrue(replayed)
            self.assertEqual(duplicate["id"], pending["id"])
            self.assertEqual(queue.cancel(pending["id"], ALICE)["outcome"], "CANCELLED")
            next_job, _ = queue.submit({"kind": "shopping", "case": "SHOP-02", "request_key": "full"}, ALICE)
            queue.cancel(running["id"], ALICE)
            self.event(queue, next_job["id"], "SUCCEEDED")
        with self.queue().open() as queue:
            batch, done = queue.events_after(pending["id"], ALICE, 1)
            self.assertTrue(done)
            self.assertEqual([(row["seq"], row["event"]) for row in batch], [(2, "CANCELLED")])
        with OrderStore.open(self.orders) as store:
            self.assertEqual(OrderWrites(store).lookup("checkout")["status"], "NO_COMMITTED_RESULT")

    def test_cancel_after_commit_boundary_preserves_actual_receipt(self):
        entered = threading.Event()
        release = threading.Event()

        class PausedBeforeWrite(JobQueue):
            def _execute(self, *args):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test did not release commit")
                return super()._execute(*args)

        with self.queue(PausedBeforeWrite).open() as queue:
            job, _ = queue.submit(self.checkout(), ALICE)
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(queue.cancel(job["id"], ALICE)["outcome"], "TOO_LATE")
            finally:
                release.set()
            self.event(queue, job["id"], "SUCCEEDED")
            result = queue.status(job["id"], ALICE)["result"]
        with OrderStore.open(self.orders) as store:
            writes = OrderWrites(store)
            self.assertEqual(result, writes.lookup("checkout"))
            self.assertEqual(len(writes.ledger("ORDER-live-checkout")), 1)

    def test_process_death_after_write_recovers_same_intent_and_ledger(self):
        child = """
from datetime import datetime, timezone
import json, os, sys, threading
from background_jobs import JobQueue

class StopAfterWrite(JobQueue):
    def _execute(self, *args):
        super()._execute(*args)
        os._exit(74)

with StopAfterWrite(sys.argv[1], sys.argv[2], workers=1,
                    clock=lambda: datetime(2026, 1, 16, tzinfo=timezone.utc)).open() as queue:
    queue.submit(json.loads(sys.argv[3]), ('demo-shop', 'alice'))
    threading.Event().wait(8)
"""
        result = subprocess.run([sys.executable, "-B", "-c", child, str(self.orders), str(self.jobs), json.dumps(self.checkout())],
                                cwd=ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 74, result.stderr)
        with OrderStore.open(self.orders) as store:
            committed = OrderWrites(store).lookup("checkout")
            self.assertEqual(committed["status"], "COMMITTED")
        with self.queue().open() as queue:
            job, replayed = queue.submit(self.checkout(), ALICE)
            self.assertTrue(replayed)
            trace = self.event(queue, job["id"], "SUCCEEDED")
            self.assertEqual([row["event"] for row in trace],
                             ["QUEUED", "STARTED", "COMMITTING", "RECOVERED", "STARTED", "COMMITTING", "SUCCEEDED"])
            self.assertEqual(queue.status(job["id"], ALICE)["result"], committed)
            replay = queue.replay(job["id"], ALICE)
            attempts = [span for span in replay["spans"] if span["name"] == "worker.attempt"]
            self.assertEqual([span["attributes"]["attempt"] for span in attempts], [1, 2])
            self.assertIsNone(attempts[0]["ended_ns"])
            lookups = [span for span in replay["spans"] if span["name"] == "sqlite.request_lookup"]
            self.assertEqual([span["attributes"]["idempotency_hit"] for span in lookups], [False, True])
        with OrderStore.open(self.orders) as store:
            self.assertEqual(len(OrderWrites(store).ledger("ORDER-live-checkout")), 1)
