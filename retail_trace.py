"""Allowlisted local trace recording and read-only projection for retail jobs."""

from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import hmac
import json
import time
from uuid import uuid4

SCHEMA = """
CREATE TABLE IF NOT EXISTS job_trace_config (
    id INTEGER PRIMARY KEY CHECK (id = 1), ref_key BLOB NOT NULL
);
INSERT OR IGNORE INTO job_trace_config VALUES (1, randomblob(32));
CREATE TABLE IF NOT EXISTS job_trace_links (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id), source_trace_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS job_trace_spans (
    span_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id), parent_span_id TEXT NOT NULL,
    name TEXT NOT NULL, started_ns INTEGER NOT NULL, ended_ns INTEGER, duration_ns INTEGER,
    attributes TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS job_trace_spans_lookup ON job_trace_spans(job_id, started_ns);
"""

_current = ContextVar("retail_trace", default=None)
NUMBERS = {"attempt", "candidate_count", "injected_count", "evidence_budget", "injected_bytes", "approved_version",
           "submitted_version", "completed", "total"}
LABELS = {
    "kind": {"shopping", "evidence", "report", "checkout", "refund"},
    "tool": {"search_products", "get_stock", "unregistered"},
    "status": {"running", "ok", "error", "degraded", "OK", "NOT_FOUND", "OUT_OF_STOCK", "TOOL_ERROR",
               "INVALID_ARGUMENT", "UNKNOWN_TOOL", "UNSUPPORTED_TOOL_VERSION"},
    "state": {"QUEUED", "RUNNING", "COMMITTING", "SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"},
    "strategy": {"direct", "review"},
}
ERRORS = {"APPROVAL_MISMATCH", "APPROVAL_EXPIRED", "APPROVAL_ALREADY_USED", "CONFIRMATION_REQUIRED", "FORBIDDEN",
          "INVALID_ARGUMENT", "INVALID_AMOUNT", "VERSION_CONFLICT", "INVALID_STAGE", "POLICY_CHANGED",
          "REFUND_LIMIT_EXCEEDED", "REFUND_INELIGIBLE", "AMOUNT_MISMATCH", "ORDER_NOT_FOUND", "SESSION_NOT_FOUND",
          "ORDER_SKU_MISMATCH", "POLICY_MISSING", "CONTEXT_BUDGET_EXCEEDED", "EVIDENCE_BUDGET_EXHAUSTED",
          "IDEMPOTENCY_CONFLICT", "TOOL_ERROR", "WORKER_ERROR", "TIMED_OUT"}


def integer_attributes(attributes):
    return {key: attributes[key] for key in NUMBERS if type(attributes.get(key)) is int}


def safe_attributes(attributes):
    result = integer_attributes(attributes)
    for key, labels in LABELS.items():
        value = attributes.get(key)
        if isinstance(value, str) and value in labels:
            result[key] = value
    if "error" in attributes:
        value = attributes["error"]
        result["error"] = value if isinstance(value, str) and value in ERRORS else "WORKER_ERROR"
    if type(attributes.get("idempotency_hit")) is bool:
        result["idempotency_hit"] = attributes["idempotency_hit"]
    return result


def trace_id(job_id):
    return sha256(f"retail-job:{job_id}".encode()).hexdigest()[:32]


def root_id(job_id):
    return sha256(f"retail-root:{job_id}".encode()).hexdigest()[:16]


@contextmanager
def bind_trace(sink, parent):
    token = _current.set((sink, parent))
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def span(name, **attributes):
    context = _current.get()
    if context is None:
        yield attributes
        return
    sink, parent = context
    span_id = uuid4().hex[:16]
    began = time.time_ns()
    timer = time.monotonic_ns()
    record = {"span_id": span_id, "parent_span_id": parent, "name": name, "started_ns": began}
    sink({**record, "attributes": safe_attributes({**attributes, "status": "running"})})
    try:
        with bind_trace(sink, span_id):
            yield attributes
    except Exception as exc:
        attributes.update(status="error", error=getattr(exc, "code", "WORKER_ERROR"))
        raise
    finally:
        sink({**record, "ended_ns": time.time_ns(), "duration_ns": time.monotonic_ns() - timer,
              "attributes": safe_attributes({"status": "ok", **attributes})})


def reference(key, value):
    return hmac.new(key, value.encode(), sha256).hexdigest()[:16]


def public_result(key, kind, result):
    if not isinstance(result, dict):
        return None
    if "error" in result:
        return safe_attributes({"error": result["error"]})
    if kind == "shopping":
        return {"turns": [{"action": row["action"] if row["action"] in {"clarify", "recommend", "no_match"} else "other",
                           "eligible": [sku for sku in row["eligible"] if sku in {"A1", "A2", "M1", "M2"}]}
                          for row in result.get("turns", [])]}
    if kind in ("checkout", "refund"):
        return {"committed": result.get("status") == "COMMITTED", "order_ref": reference(key, result["order_id"])}
    if kind == "report":
        return {"answers": [public_result(key, "evidence", answer) for answer in result.get("answers", [])]}
    scope = result.get("scope", {})
    version = scope.get("policy_version")
    return {"policy_version": version if version in {"returns-v1", "returns-v2"} else None,
            "order_ref": reference(key, scope["order_id"]) if scope.get("order_id") else None,
            "evidence_refs": [reference(key, item) for item in result.get("citations", [])]}


def replay(db, job):
    job_id = job["id"]
    root = root_id(job_id)
    trace = trace_id(job_id)
    key = db.execute("SELECT ref_key FROM job_trace_config WHERE id = 1").fetchone()[0]
    link = db.execute("SELECT source_trace_id FROM job_trace_links WHERE job_id = ?", (job_id,)).fetchone()
    events = [{**dict(row), "data": safe_attributes(json.loads(row["data"]))}
              for row in db.execute("SELECT seq, event, at_ns, data FROM job_events WHERE job_id = ? ORDER BY seq", (job_id,))]
    spans = [{**dict(row), "attributes": json.loads(row["attributes"])} for row in db.execute(
        """SELECT span_id, parent_span_id, name, started_ns, ended_ns, duration_ns, attributes
           FROM job_trace_spans WHERE job_id = ? ORDER BY started_ns, rowid""", (job_id,))]
    started = None
    for event in events:
        if event["event"] in ("QUEUED", "RECOVERED"):
            started = event
        elif started is not None and event["event"] in ("STARTED", "CANCELLED"):
            wait_id = sha256(f"{trace}:wait:{started['seq']}".encode()).hexdigest()[:16]
            spans.append({"span_id": wait_id, "parent_span_id": root, "name": "queue.wait",
                          "started_ns": started["at_ns"], "ended_ns": event["at_ns"],
                          "duration_ns": max(0, event["at_ns"] - started["at_ns"]), "attributes": {"status": "ok"}})
            started = None
    spans.sort(key=lambda item: item["started_ns"])
    issues = [item for item in spans if item["attributes"].get("status") in ("error", "degraded")]
    issue_parents = {item["parent_span_id"] for item in issues}
    first = min((item for item in issues if item["span_id"] not in issue_parents),
                key=lambda item: item["ended_ns"], default=None)
    root_span = {"span_id": root, "parent_span_id": None, "name": "job.lifecycle", "started_ns": job["submitted_ns"],
                 "ended_ns": job["ended_ns"], "duration_ns": None if job["ended_ns"] is None else
                 max(0, job["ended_ns"] - job["submitted_ns"]), "attributes": {"state": job["state"]}}
    if first is None and job["state"] in ("FAILED", "TIMED_OUT"):
        terminal = next((event for event in reversed(events) if event["event"] == job["state"]), None)
        code = (terminal or {}).get("data", {}).get("error", job["state"])
        root_span["attributes"].update(safe_attributes({"status": "error", "error": code}))
        first = root_span
    payload = json.loads(job["payload"])
    input_summary = {"kind": job["kind"], "delay_ms": payload["delay_ms"], "timeout_ms": payload["timeout_ms"]}
    if job["kind"] in ("evidence", "report"):
        input_summary.update(evidence_budget=payload.get("evidence_budget", 320),
                             question_count=len(payload.get("questions", [None])), order_bound=bool(payload.get("order_id")))
    return {"schema_version": 1, "trace_id": trace, "job_id": job_id, "source_trace_id": link[0] if link else None,
            "state": job["state"], "workflow": "offline-python-direct", "model_calls": 0,
            "input": input_summary,
            "result": public_result(key, job["kind"], json.loads(job["result"]) if job["result"] else None),
            "events": events, "spans": [root_span, *spans], "first_issue": first}
