"""Run the repeatable ten-job retail load against the local HTTP/SSE API."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
import math
from pathlib import Path
import platform
from statistics import median
from tempfile import TemporaryDirectory
from threading import Thread
import time

from background_jobs import JobQueue, TERMINAL
from job_api import JobHTTPServer
from order_store import OrderStore
from order_writes import OrderWrites
from product_tools import Catalog

NOW = datetime(2026, 1, 16, tzinfo=timezone.utc)
ALICE = ("demo-shop", "alice")
QUESTIONS = ["这笔订单的退货期限是多少天？", "什么状态的订单可以取消？"]


@contextmanager
def serving(queue):
    with queue.open(), JobHTTPServer(queue) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def request(port, owner, method, path, payload=None):
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        headers = {"X-Tenant": owner[0], "X-Actor": owner[1], "Content-Type": "application/json"}
        connection.request(method, path, None if payload is None else json.dumps(payload), headers)
        with connection.getresponse() as response:
            return response.status, json.loads(response.read()), response.getheader("Retry-After")
    finally:
        connection.close()


def events(port, job_id, owner, *, after=None, stop_at=None):
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        headers = {"X-Tenant": owner[0], "X-Actor": owner[1]}
        if after is not None:
            headers["Last-Event-ID"] = str(after)
        connection.request("GET", f"/jobs/{job_id}/events", headers=headers)
        with connection.getresponse() as response:
            assert response.status in (200, 204), response.status
            stream, fields = [], {}
            for raw in response:
                line = raw.decode("utf-8").rstrip("\r\n")
                if not line and fields:
                    event = json.loads(fields["data"])
                    assert event["seq"] == int(fields["id"]) and event["event"] == fields["event"]
                    stream.append(event)
                    fields = {}
                    if event["event"] == stop_at:
                        break
                elif line and not line.startswith(":"):
                    key, value = line.split(":", 1)
                    fields[key] = value.lstrip()
            return stream
    finally:
        connection.close()


def prepare(orders_db):
    catalog = Catalog()
    with OrderStore.open(orders_db, create=True) as store:
        store.seed(catalog)
        store.set_policy("returns-v2")
        writes = OrderWrites(store, clock=lambda: NOW)
        approvals = {}
        for target in ("cancel-checkout", "live-checkout"):
            store.start(target, catalog, "A2", 1)
            store.resume(target)
            approvals[target] = writes.approve("checkout", target, 9900, 2, True)["approval_id"]
    return approvals


def workload(approvals):
    other = ("other-shop", "bob")
    return [
        ("slow-report", ALICE, {"kind": "report", "order_id": "RETAIL-DELIVERED-V1", "questions": QUESTIONS, "delay_ms": 500}),
        ("queued-cancel", ALICE, {"kind": "checkout", "target": "cancel-checkout", "version": 2, "amount_fen": 9900,
                                  "approval_id": approvals["cancel-checkout"]}),
        ("checkout", ALICE, {"kind": "checkout", "target": "live-checkout", "version": 2, "amount_fen": 9900,
                              "approval_id": approvals["live-checkout"], "delay_ms": 15}),
        ("old-evidence", ALICE, {"kind": "evidence", "order_id": "RETAIL-DELIVERED-V1", "question": QUESTIONS[0]}),
        ("other-manual", other, {"kind": "evidence", "sku": "A2", "question": "如何安装？"}),
        ("second-report", other, {"kind": "report", "sku": "A2", "questions": ["如何安装？"], "delay_ms": 220}),
        ("shopping", ("branch-a", "claire"), {"kind": "shopping", "case": "SHOP-01"}),
        ("timeout", ("branch-a", "claire"), {"kind": "shopping", "case": "SHOP-01", "delay_ms": 210, "timeout_ms": 60}),
        ("running-cancel", ("branch-b", "dana"), {"kind": "shopping", "case": "SHOP-01", "delay_ms": 500}),
        ("no-match", ("branch-c", "elena"), {"kind": "shopping", "case": "SHOP-02"}),
    ]


def distribution(values):
    ordered = sorted(values)
    return {"n": len(values), "p50_ms": round(median(values), 2),
            "p95_ms": round(ordered[math.ceil(len(values) * 0.95) - 1], 2), "max_ms": round(ordered[-1], 2)}


def peak(rows):
    points = [(row[key], count) for row in rows if row["started_ns"] is not None
              for key, count in (("started_ns", 1), ("ended_ns", -1))]
    current = highest = 0
    for _, count in sorted(points):
        current += count
        highest = max(highest, current)
    return highest


def backpressure(orders_db, root):
    queue = JobQueue(orders_db, root / "backpressure.sqlite3", workers=1, pending_limit=1, clock=lambda: NOW)
    with serving(queue) as port:
        def submit(key, delay=0):
            return request(port, ALICE, "POST", "/jobs", {"kind": "shopping", "case": "SHOP-01", "request_key": key,
                                                         "delay_ms": delay})
        _, active, _ = submit("busy", 400)
        events(port, active["id"], ALICE, stop_at="STARTED")
        queued_code, pending, _ = submit("waiting")
        rejected, refusal, retry = submit("retry-same-key")
        request(port, ALICE, "POST", f'/jobs/{pending["id"]}/cancel')
        if retry is not None:
            time.sleep(float(retry))
        readmitted, _, _ = submit("retry-same-key")
    return {"queued_http": queued_code, "full_http": rejected, "error": refusal.get("error"),
            "retry_after_seconds": retry, "same_key_retry_http": readmitted}


def benchmark():
    with TemporaryDirectory(prefix="retail-jobs-") as scratch:
        root = Path(scratch)
        orders_db = root / "orders.sqlite3"
        approvals = prepare(orders_db)
        queue = JobQueue(orders_db, root / "queue.sqlite3", clock=lambda: NOW)
        with serving(queue) as port:
            rows = {}
            for name, owner, body in workload(approvals):
                payload = {**body, "request_key": name}
                code, created, _ = request(port, owner, "POST", "/jobs", payload)
                assert code == 202, (name, code, created)
                rows[name] = (*owner, payload, created["id"])
            slow = rows["slow-report"][3]
            initial = events(port, slow, ALICE, stop_at="STARTED")
            queued_cancel = request(port, ALICE, "POST", f'/jobs/{rows["queued-cancel"][3]}/cancel')[1]
            _, _, payload, checkout = rows["checkout"]
            replay_code, replay, _ = request(port, ALICE, "POST", "/jobs", payload)
            running = rows["running-cancel"]
            events(port, running[3], running[:2], stop_at="STARTED")
            running_cancel = request(port, running[:2], "POST", f"/jobs/{running[3]}/cancel")[1]
            resumed_at_ns = time.time_ns()
            resumed = events(port, slow, ALICE, after=initial[-1]["seq"])
            complete = events(port, slow, ALICE)
            consumed = events(port, slow, ALICE, after=complete[-1]["seq"])
            trials = []
            for name, (tenant, actor, payload, job_id) in rows.items():
                owner = (tenant, actor)
                trace = events(port, job_id, owner)
                code, status, _ = request(port, owner, "GET", f"/jobs/{job_id}")
                assert code == 200 and status["state"] in TERMINAL
                started, submitted, ended = (status[key] for key in ("started_ns", "submitted_ns", "ended_ns"))
                trials.append({"name": name, "tenant": tenant, "actor": actor, "input": payload, **status, "events": trace,
                               "wait_ms": round((started - submitted) / 1e6, 3) if started is not None else None,
                               "run_ms": round((ended - started) / 1e6, 3) if started is not None else None,
                               "end_to_end_ms": round((ended - submitted) / 1e6, 3)})
        with OrderStore.open(orders_db) as store:
            writes = OrderWrites(store, clock=lambda: NOW)
            ledger = writes.ledger("ORDER-live-checkout")
            cancelled_order = store.db.execute("SELECT COUNT(*) FROM orders WHERE id = 'ORDER-cancel-checkout'").fetchone()[0]
            cancelled_receipt = writes.lookup("queued-cancel")
            receipt = writes.lookup("checkout")
        capacity = backpressure(orders_db, root)

    by_name = {trial["name"]: trial for trial in trials}
    expected_special = {"queued-cancel": "CANCELLED", "running-cancel": "CANCELLED", "timeout": "TIMED_OUT"}
    pending = by_name["queued-cancel"]
    checkout_job = by_name["checkout"]
    old_evidence = by_name["old-evidence"]
    shared_peak = peak(trials)
    tenant_peak = max(peak([row for row in trials if row["tenant"] == tenant]) for tenant in {row["tenant"] for row in trials})
    report_peak = peak([row for row in trials if row["kind"] == "report"])
    checks = {
        "ten_expected_terminals": all(row["state"] == expected_special.get(row["name"], "SUCCEEDED") for row in trials),
        "queued_cancel_prevented_write": (queued_cancel["outcome"] == "CANCELLED" and pending["started_ns"] is None
                                          and cancelled_order == 0 and cancelled_receipt["status"] == "NO_COMMITTED_RESULT"),
        "running_cancel_cleaned_up": (running_cancel["outcome"] == "REQUESTED"
                                       and by_name["running-cancel"]["state"] == "CANCELLED"),
        "timeout_before_work": [item["event"] for item in by_name["timeout"]["events"]] == ["QUEUED", "STARTED", "TIMED_OUT"],
        "same_key_same_job_one_order_write": (replay_code == 200 and replay["id"] == checkout and replay["replayed"]
                                               and receipt == checkout_job["result"] and len(ledger) == 1),
        "sse_disconnect_and_resume": (len(initial) == 2 and bool(resumed) and initial + resumed == complete and not consumed
                                       and [event["seq"] for event in complete] == list(range(1, len(complete) + 1))),
        "direct_policy_strategy": (old_evidence["result"]["orchestration"]["strategy"] == "direct"
                                   and "30 天" in old_evidence["result"]["reply"]),
        "bounded_and_isolated": (shared_peak <= queue.limits["workers"] and tenant_peak == 1 and report_peak == 1
                                 and by_name["other-manual"]["ended_ns"] < by_name["slow-report"]["ended_ns"]
                                 and checkout_job["started_ns"] >= by_name["slow-report"]["ended_ns"]),
        "backpressure_and_retry": capacity == {"queued_http": 202, "full_http": 429, "error": "QUEUE_FULL",
                                                "retry_after_seconds": "1", "same_key_retry_http": 202},
    }
    return {"configuration": {**queue.limits, "workload": "retail-local-mix-v1", "task_count": len(trials),
                              "python": platform.python_version(), "platform": platform.platform(),
                              "simulation_date": NOW.date().isoformat(), "strategy": "direct"},
            "latency": {key: distribution([row[key] for row in trials if row[key] is not None])
                        for key in ("wait_ms", "run_ms", "end_to_end_ms")},
            "concurrency_observed": {"workers": shared_peak, "per_tenant": tenant_peak, "reports": report_peak},
            "checks": checks, "trials": trials, "backpressure": capacity,
            "sse": {"initial_ids": [e["seq"] for e in initial], "resumed_ids": [e["seq"] for e in resumed],
                    "reconnected_while_running": resumed_at_ns < by_name["slow-report"]["ended_ns"]},
            "write_audit": {"checkout_ledger": ledger, "cancelled_checkout_rows": cancelled_order}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    report = benchmark()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for row in report["trials"]:
            print(row["name"], row["state"], "wait_ms", row["wait_ms"], "run_ms", row["run_ms"])
        print(report["latency"])
        print(report["checks"])
    raise SystemExit(int(not all(report["checks"].values())))


if __name__ == "__main__":
    main()
