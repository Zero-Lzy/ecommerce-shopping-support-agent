"""Persistent local job queue and event journal for the retail workflows."""

from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
import time
from uuid import uuid4

from order_store import OrderError, OrderStore, encode, require_row
from order_writes import OrderWrites
from policy_evidence import CONTEXT_BUDGETS, PolicySearch
from product_tools import run_with_tools
import retail_trace
from shopping import DEMOS

TERMINAL = {"SUCCEEDED", "CANCELLED", "TIMED_OUT", "FAILED"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, tenant TEXT NOT NULL, actor TEXT NOT NULL,
    request_key TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
    state TEXT NOT NULL, submitted_ns INTEGER NOT NULL, started_ns INTEGER, ended_ns INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0,
    commit_started INTEGER NOT NULL DEFAULT 0, result TEXT,
    UNIQUE (tenant, request_key)
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE TABLE IF NOT EXISTS job_events (
    job_id TEXT NOT NULL REFERENCES jobs(id), seq INTEGER NOT NULL,
    event TEXT NOT NULL, at_ns INTEGER NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (job_id, seq)
);
"""


def string(value, max_length=200):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= max_length


def validate_job(payload):
    if not isinstance(payload, dict):
        raise OrderError("INVALID_JOB", "需要 JSON 对象。")
    kind = payload.get("kind")
    if not isinstance(kind, str) or kind not in ("shopping", "evidence", "report", "checkout", "refund"):
        raise OrderError("INVALID_JOB", "未知任务类型。")
    common = {"kind", "request_key", "delay_ms", "timeout_ms"}
    extra = {"shopping": {"case", "sold_out"}, "evidence": {"question", "sku", "order_id", "evidence_budget"},
             "report": {"questions", "sku", "order_id", "evidence_budget"}, "checkout": {"target", "approval_id", "amount_fen", "version"},
             "refund": {"target", "approval_id", "amount_fen"}}[kind]
    if payload.keys() - common - extra or not string(payload.get("request_key")):
        raise OrderError("INVALID_JOB", "需要请求键，字段须符合任务契约。")
    job = {"timeout_ms": 2000, "delay_ms": 0, **payload}
    if (type(job["timeout_ms"]) is not int or not 1 <= job["timeout_ms"] <= 30_000
            or type(job["delay_ms"]) is not int or not 0 <= job["delay_ms"] <= 10_000):
        raise OrderError("INVALID_JOB", "超时或模拟等待参数无效。")
    if kind == "shopping" and (not string(job.get("case")) or job["case"] not in DEMOS
                               or job.get("sold_out") not in (None, "A2")):
        raise OrderError("INVALID_JOB", "需要已知购物场景和库存变体。")
    if kind in ("evidence", "report"):
        questions = [job.get("question")] if kind == "evidence" else job.get("questions")
        budget = job.get("evidence_budget", CONTEXT_BUDGETS["evidence"])
        if (not isinstance(questions, list) or not 1 <= len(questions) <= 5
                or not all(string(q, 500) for q in questions)
                or type(budget) is not int or not 0 <= budget <= CONTEXT_BUDGETS["evidence"]
                or any(key in job and not string(job[key]) for key in ("order_id", "sku"))):
            raise OrderError("INVALID_JOB", "需要有效问题和查询范围。")
    if kind in ("checkout", "refund"):
        if (not string(job.get("target")) or not string(job.get("approval_id"))
                or type(job.get("amount_fen")) is not int or not 1 <= job["amount_fen"] <= 2**63 - 1
                or (kind == "checkout" and (type(job.get("version")) is not int or job["version"] < 1))):
            raise OrderError("INVALID_JOB", "需要已批准的目标、金额和适用版本。")
    return job


def job_view(row):
    return {**{k: row[k] for k in ("id", "kind", "state", "attempts", "submitted_ns", "started_ns", "ended_ns")},
            "trace_id": retail_trace.trace_id(row["id"]),
            "result": json.loads(row["result"]) if row["result"] is not None else None}


class JobQueue:
    def __init__(self, orders_db, queue_db, *, workers=3, tenant_limit=1, pending_limit=10, report_limit=1, clock=None):
        if any(type(v) is not int or v < 1 for v in (workers, tenant_limit, pending_limit, report_limit)):
            raise ValueError("队列额度必须为正整数。")
        self.orders_db = Path(orders_db)
        self.queue_db = Path(queue_db).resolve()
        if self.orders_db.resolve() == self.queue_db:
            raise ValueError("队列与业务应使用不同的 SQLite 文件。")
        self.limits = {"workers": workers, "tenant_limit": tenant_limit, "pending_limit": pending_limit,
                       "report_limit": report_limit}
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.changed = threading.Condition()
        self.active = {}
        self.closing = False

    @contextmanager
    def open(self):
        import fcntl

        # A single local scheduler owns a queue file. The OS frees this lock on exit.
        with self.queue_db.with_suffix(self.queue_db.suffix + ".lock").open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OrderError("QUEUE_IN_USE", "同一个本地队列已由另一个进程打开。") from exc
            with closing(sqlite3.connect(self.queue_db, isolation_level=None, check_same_thread=False)) as db:
                self.db = db
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                db.executescript(SCHEMA)
                db.executescript(retail_trace.SCHEMA)
                with self.changed:
                    for row in db.execute("SELECT * FROM jobs WHERE state IN ('RUNNING', 'COMMITTING')").fetchall():
                        if row["cancel_requested"] and not row["commit_started"]:
                            self._finish(row, "CANCELLED")
                        else:
                            self._transition(row["id"], "RECOVERED", "QUEUED", previous_state=row["state"])
                    self.closing = False
                pool = [threading.Thread(target=self._worker, name=f"retail-worker-{i}")
                        for i in range(self.limits["workers"])]
                for worker in pool:
                    worker.start()
                try:
                    yield self
                finally:
                    with self.changed:
                        self.closing = True
                        self.changed.notify_all()
                    for worker in pool:
                        worker.join()

    def _row(self, job_id):
        return self.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

    def _owned(self, job_id, owner):
        row = self._row(job_id)
        return require_row(row if row is not None and (row["tenant"], row["actor"]) == owner else None,
                           "JOB_NOT_FOUND", "找不到该任务。")

    @contextmanager
    def _transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _record(self, job_id, event, state, data):
        self.db.execute("""INSERT INTO job_events SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ?
                           FROM job_events WHERE job_id = ?""",
                        (job_id, event, time.time_ns(), encode({"state": state, **data}), job_id))

    def _transition(self, job_id, event, state, *, fields=None, **details):
        changes = {"state": state, **(fields or {})}
        with self._transaction():
            self.db.execute(f"UPDATE jobs SET {', '.join(key + ' = ?' for key in changes)} WHERE id = ?",
                            (*changes.values(), job_id))
            self._record(job_id, event, state, details)
        self.changed.notify_all()

    def submit(self, payload, owner, *, source_trace_id=None):
        if len(owner) != 2 or not all(string(value, 100) for value in owner):
            raise OrderError("INVALID_IDENTITY", "需要有效的店铺和用户身份。")
        job = validate_job(payload)
        body = encode(job)
        with self.changed:
            row = self.db.execute("SELECT * FROM jobs WHERE tenant = ? AND request_key = ?",
                                  (owner[0], job["request_key"])).fetchone()
            if row is not None:
                if row["actor"] != owner[1]:
                    raise OrderError("FORBIDDEN", "请求键不属于当前用户。")
                if row["payload"] != body:
                    raise OrderError("IDEMPOTENCY_CONFLICT", "同一请求键不能修改请求。")
                return job_view(row), True
            count = self.db.execute("SELECT COUNT(*) FROM jobs WHERE state = 'QUEUED'").fetchone()[0]
            if count >= self.limits["pending_limit"] or self.closing:
                raise OrderError("QUEUE_FULL", "队列暂不可接单，请使用原请求键退避重试。")
            job_id = uuid4().hex
            with self._transaction():
                self.db.execute("""INSERT INTO jobs (id, tenant, actor, request_key, kind, payload, state, submitted_ns)
                                   VALUES (?, ?, ?, ?, ?, ?, 'QUEUED', ?)""",
                                (job_id, *owner, job["request_key"], job["kind"], body, time.time_ns()))
                self._record(job_id, "QUEUED", "QUEUED", {"kind": job["kind"]})
                if source_trace_id is not None:
                    self.db.execute("INSERT INTO job_trace_links VALUES (?, ?)", (job_id, source_trace_id))
            self.changed.notify_all()
            return job_view(self._row(job_id)), False

    def status(self, job_id, owner):
        with self.changed:
            return job_view(self._owned(job_id, owner))

    def replay(self, job_id, owner):
        with self.changed:
            return retail_trace.replay(self.db, self._owned(job_id, owner))

    def rerun(self, job_id, owner):
        with self.changed:
            row = self._owned(job_id, owner)
            if row["kind"] in ("checkout", "refund"):
                raise OrderError("WRITE_RERUN_BLOCKED", "订单写入需沿用原请求键恢复，不能创建新的写入意图。")
            if row["state"] not in TERMINAL:
                raise OrderError("JOB_NOT_FINISHED", "等待任务结束后再重跑。")
            payload = json.loads(row["payload"])
            payload["request_key"] = "rerun-" + uuid4().hex
            job, _ = self.submit(payload, owner, source_trace_id=retail_trace.trace_id(job_id))
            return job

    def _save_span(self, job_id, record):
        with self.changed:
            try:
                self.db.execute("""INSERT INTO job_trace_spans VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(span_id) DO UPDATE SET ended_ns = excluded.ended_ns, duration_ns = excluded.duration_ns,
                    attributes = excluded.attributes""",
                    (record["span_id"], job_id, record["parent_span_id"], record["name"], record["started_ns"],
                     record.get("ended_ns"), record.get("duration_ns"), encode(record["attributes"])))
            except sqlite3.Error:
                # Diagnostic writes must not alter business outcomes.
                pass

    def cancel(self, job_id, owner):
        with self.changed:
            row = self._owned(job_id, owner)
            if row["state"] in TERMINAL:
                outcome = "ALREADY_FINISHED"
            elif row["commit_started"]:
                outcome = "TOO_LATE"
            elif row["state"] == "QUEUED":
                self._finish(row, "CANCELLED")
                outcome = "CANCELLED"
            else:
                if not row["cancel_requested"]:
                    self._transition(job_id, "CANCEL_REQUESTED", "RUNNING", fields={"cancel_requested": 1})
                self.active[job_id][1].set()
                outcome = "REQUESTED"
            return {"outcome": outcome, **job_view(self._row(job_id))}

    def events_after(self, job_id, owner, after, *, wait_seconds=0):
        with self.changed:
            deadline = time.monotonic() + wait_seconds
            while True:
                row = self._owned(job_id, owner)
                latest = self.db.execute("SELECT MAX(seq) FROM job_events WHERE job_id = ?", (job_id,)).fetchone()[0]
                if not 0 <= after <= latest:
                    raise OrderError("INVALID_CURSOR", "事件游标超出该任务范围。")
                rows = self.db.execute("""SELECT seq, event, at_ns, data FROM job_events
                                          WHERE job_id = ? AND seq > ? ORDER BY seq""", (job_id, after)).fetchall()
                remaining = deadline - time.monotonic()
                done = row["state"] in TERMINAL
                if rows or done or self.closing or remaining <= 0:
                    return [{**dict(event), "data": json.loads(event["data"])} for event in rows], done or self.closing
                self.changed.wait(remaining)

    def _next(self):
        active = [entry[0] for entry in self.active.values()]
        reports = sum(row["kind"] == "report" for row in active)
        for row in self.db.execute("SELECT * FROM jobs WHERE state = 'QUEUED' ORDER BY rowid"):
            if sum(other["tenant"] == row["tenant"] for other in active) >= self.limits["tenant_limit"]:
                continue
            if row["kind"] != "report" or reports < self.limits["report_limit"]:
                return row
        return None

    def _finish(self, row, state, result=None):
        self._transition(row["id"], state, state,
                         fields={"ended_ns": time.time_ns(), "result": encode(result)},
                         **({"error": result["error"]} if state == "FAILED" else {}))

    def _worker(self):
        while True:
            with self.changed:
                while not self.closing and (row := self._next()) is None:
                    self.changed.wait()
                if self.closing:
                    return
                job_id = row["id"]
                stop = threading.Event()
                self.active[job_id] = (row, stop)
                self._transition(job_id, "STARTED", "RUNNING",
                                 fields={"started_ns": row["started_ns"] or time.time_ns(), "attempts": row["attempts"] + 1},
                                 attempt=row["attempts"] + 1)
            try:
                with retail_trace.bind_trace(lambda record: self._save_span(job_id, record), retail_trace.root_id(job_id)):
                    with ExitStack() as spans:
                        attempt = spans.enter_context(retail_trace.span("worker.attempt", attempt=row["attempts"] + 1,
                                                                      kind=row["kind"]))
                        state, result = self._run(row, stop)
                        with self.changed:
                            if stop.is_set():
                                state, result = "CANCELLED", None
                            attempt["state"] = state
                            if state in ("FAILED", "TIMED_OUT"):
                                attempt.update(status="error", error=result["error"] if result else "TIMED_OUT")
                            # Readers observing a terminal event also see its completed attempt.
                            spans.close()
                            self._finish(row, state, result)
            finally:
                with self.changed:
                    del self.active[job_id]
                    self.changed.notify_all()

    def _run(self, row, stop):
        job = json.loads(row["payload"])
        deadline = time.monotonic() + job["timeout_ms"] / 1000
        if not row["commit_started"]:
            stop.wait(min(job["delay_ms"] / 1000, max(0, deadline - time.monotonic())))
        writes = row["kind"] in ("checkout", "refund")
        with self.changed:
            if not row["commit_started"]:
                if stop.is_set():
                    return "CANCELLED", None
                if time.monotonic() >= deadline:
                    return "TIMED_OUT", None
            if writes:
                self._transition(row["id"], "COMMITTING", "COMMITTING", fields={"commit_started": 1})
        try:
            result = self._execute(row, job, stop, deadline)
            state = "SUCCEEDED"
        except OrderError as exc:
            state, result = "FAILED", {"error": exc.code, "message": str(exc)}
        except Exception as exc:
            state, result = "FAILED", {"error": "WORKER_ERROR", "message": str(exc)}
        if not writes and time.monotonic() >= deadline:
            return "TIMED_OUT", None
        return state, result

    def _execute(self, row, job, stop, deadline):
        kind = row["kind"]
        if kind == "shopping":
            with retail_trace.span("workflow.shopping"):
                return run_with_tools(DEMOS[job["case"]], job["case"], job.get("sold_out"))
        with OrderStore.open(self.orders_db) as store:
            owner = {key: row[key] for key in ("tenant", "actor")}
            if kind in ("checkout", "refund"):
                # The business executor checks the original intent on both first delivery and recovery.
                return OrderWrites(store, **owner, clock=self.clock).execute(
                    job["request_key"], job["approval_id"], kind, job["target"], job["amount_fen"], job.get("version"))
            search = PolicySearch(store, owner, strategy="direct")
            scope = {key: job[key] for key in ("sku", "order_id", "evidence_budget") if key in job}
            day = self.clock().date()
            with retail_trace.span("workflow.evidence", strategy="direct", kind=kind):
                if kind == "evidence":
                    return search.answer(job["question"], day, **scope)
                answers = []
                for question in job["questions"]:
                    if stop.is_set() or time.monotonic() >= deadline:
                        break
                    answers.append(search.answer(question, day, **scope))
                    with self.changed:
                        self._transition(row["id"], "PROGRESS", "RUNNING", completed=len(answers), total=len(job["questions"]))
                return {"answers": answers}
