"""Run the local retail trace exercise and render a self-contained report."""

import argparse
from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from background_jobs import JobQueue
from job_benchmark import ALICE, NOW, events, request, serving
from order_store import OrderStore
from order_writes import OrderWrites
from product_tools import Catalog

TEMPLATE = Path(__file__).with_name("trace_viewer.html")
SESSION = "TRACE_PRIVATE_ORDER"
QUESTION = "这个订单什么状态可以取消？"
PRIVATE_MARKERS = (SESSION, "TRACE_PRIVATE_TOKEN", "TRACE_PRIVATE_KEY")


def observe(port, job_id):
    events(port, job_id, ALICE)
    code, data, _ = request(port, ALICE, "GET", f"/jobs/{job_id}/trace")
    if code != 200:
        raise RuntimeError(f"Trace endpoint failed: {code}")
    return data


def submit(port, **data):
    code, job, _ = request(port, ALICE, "POST", "/jobs", data)
    if code != 202:
        raise RuntimeError(f"Submit failed: {code} {job.get('error')}")
    return observe(port, job["id"])


def metrics(trace):
    categories = {"queue_ms": ("queue.",), "tool_ms": ("tool.",), "sqlite_order_ms": ("sqlite.order_transaction",),
                  "context_ms": ("context.",)}
    spans = trace["spans"]
    return {key: round(sum(row["duration_ns"] or 0 for row in spans if row["name"].startswith(prefixes)) / 1e6, 3)
            for key, prefixes in categories.items()}


def db_counts(path):
    with OrderStore.open(path) as store:
        db = store.db
        return {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("orders", "simulated_ledger", "order_write_requests")}


def verify_parent_links(trace):
    spans = trace["spans"]
    seen = {spans[0]["span_id"]}
    for entry in spans[1:]:
        if entry["parent_span_id"] not in seen or entry["span_id"] in seen:
            return False
        seen.add(entry["span_id"])
    return True


def run_demo():
    with TemporaryDirectory(prefix="retail-trace-") as temporary:
        folder = Path(temporary)
        path = folder / "orders.sqlite3"
        with OrderStore.open(path, create=True) as store:
            store.seed(Catalog())
            store.set_policy("returns-v2")
        queue = JobQueue(path, folder / "queue.sqlite3", workers=2, clock=lambda: NOW)
        with serving(queue) as port:
            shopping = submit(port, kind="shopping", case="SHOP-01", request_key="TRACE_PRIVATE_KEY-shopping")
            selected = shopping["result"]["turns"][-1]["eligible"]
            with OrderStore.open(path) as store:
                store.start(SESSION, Catalog(), selected[0], 1)
                draft = store.resume(SESSION)
                version = draft["version"]
                intent = {"kind": "checkout", "target": SESSION,
                          "amount_fen": draft["purchase"]["quote"]["total_cny"] * 100}
                approval = OrderWrites(store, clock=lambda: NOW).approve(
                    "checkout", SESSION, intent["amount_fen"], version, True)["approval_id"]
            intent["approval_id"] = approval
            rejected = submit(port, **intent, version=version - 1, request_key="TRACE_PRIVATE_KEY-stale")
            stale_counts = db_counts(path)
            confirmed = submit(port, **intent, version=version, request_key="TRACE_PRIVATE_KEY-order")
            order_id = "ORDER-" + SESSION
            aftercare = submit(port, kind="evidence", question=QUESTION, order_id=order_id,
                               request_key="TRACE_PRIVATE_KEY-aftercare")
            low_budget = submit(port, kind="evidence", question=f"TRACE_PRIVATE_TOKEN{QUESTION}", order_id=order_id,
                                evidence_budget=0, request_key="TRACE_PRIVATE_KEY-budget")
            before = db_counts(path)
            replayed = observe(port, low_budget["job_id"])
            after_replay = db_counts(path)
            rerun_code, rerun_job, _ = request(port, ALICE, "POST", f'/jobs/{low_budget["job_id"]}/rerun')
            if rerun_code != 202:
                raise RuntimeError(f"Read-only rerun failed: {rerun_code}")
            rerun = observe(port, rerun_job["id"])
            blocked, reason, _ = request(port, ALICE, "POST", f'/jobs/{confirmed["job_id"]}/rerun')
            after_rerun = db_counts(path)
            other, _, _ = request(port, (ALICE[0], "someone-else"), "GET", f'/jobs/{confirmed["job_id"]}/trace')
        with OrderStore.open(path) as store:
            ledger = OrderWrites(store).ledger(order_id)

    scenarios = {"shopping": shopping, "stale_confirmation": rejected, "checkout": confirmed, "aftercare": aftercare,
                 "budget_fault": low_budget, "budget_rerun": rerun}
    for trace in scenarios.values():
        trace["timing"] = metrics(trace)
    # Read-only equality is checked on the API representation, before its display timing summary.
    replayed["timing"] = metrics(replayed)
    stale_issue = rejected["first_issue"]
    evidence_issue = low_budget["first_issue"]
    checks = {
        "shopping_to_aftercare": (selected == ["A2"] and confirmed["result"]["committed"]
                                 and aftercare["result"]["evidence_refs"]
                                 and confirmed["result"]["order_ref"] == aftercare["result"]["order_ref"]),
        "stale_confirmation_first_issue": (rejected["state"] == "FAILED" and stale_issue["name"] == "order.approval_guard"
                                           and stale_issue["attributes"]["error"] == "APPROVAL_MISMATCH"
                                           and stale_issue["attributes"]["submitted_version"] == 1
                                           and stale_issue["attributes"]["approved_version"] == 2
                                           and stale_counts["simulated_ledger"] == 0),
        "budget_first_issue": (evidence_issue["name"] == "context.assemble"
                               and evidence_issue["attributes"]["error"] == "EVIDENCE_BUDGET_EXHAUSTED"
                               and any(r["name"] == "tool.retrieve_evidence" and r["attributes"]["candidate_count"] > 0
                                       for r in low_budget["spans"]) and low_budget["result"]["evidence_refs"] == []),
        "replay_is_read_only": low_budget == replayed and before == after_replay,
        "rerun_has_new_trace_and_same_diagnostic": (low_budget["trace_id"] != rerun["trace_id"]
                                                   and low_budget["job_id"] != rerun["job_id"]
                                                   and low_budget["trace_id"] == rerun["source_trace_id"]
                                                   and evidence_issue["attributes"] == rerun["first_issue"]["attributes"]),
        "write_rerun_blocked_and_single_ledger": (blocked == 409 and reason["error"] == "WRITE_RERUN_BLOCKED"
                                                 and before == after_rerun and len(ledger) == 1),
        "owner_scope": other == 404,
        "trace_parent_links": all(verify_parent_links(trace) for trace in scenarios.values()),
        "no_private_fields": all(item not in json.dumps(scenarios, ensure_ascii=False) for item in
                                 (*PRIVATE_MARKERS, approval, '"amount_fen"', '"displayed_offer"', '"tenant"', '"actor"')),
    }
    return {"configuration": {"scenario": "retail-trace-v1", "workers": 2, "demo_date": NOW.date().isoformat()},
            "checks": {name: bool(value) for name, value in checks.items()}, "scenarios": scenarios,
            "observed": {"job_states": dict(Counter(trace["state"] for trace in scenarios.values())),
                         "write_rerun_http": blocked, "ledger_count": len(ledger), "database_rows_after_commit": before}}


def render(report, path):
    raw = json.dumps(report, ensure_ascii=False).replace("<", "\\u003c")
    path.write_text(TEMPLATE.read_text(encoding="utf-8").replace("__TRACE_REPORT__", raw), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run the local HTTP exercise and save its report")
    run.add_argument("--output-dir", type=Path, required=True)
    replay = commands.add_parser("replay", help="Render an existing sanitized report without connecting to the service")
    replay.add_argument("report", type=Path)
    replay.add_argument("--html", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "replay":
        render(json.loads(args.report.read_text(encoding="utf-8")), args.html)
        return
    report = run_demo()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    path = args.output_dir / "trace-report.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    render(report, args.output_dir / "trace-viewer.html")
    print(path)
    for key, passed in report["checks"].items():
        print(f"{'PASS' if passed else 'FAIL'} {key}")
    raise SystemExit(int(not all(report["checks"].values())))


if __name__ == "__main__":
    main()
