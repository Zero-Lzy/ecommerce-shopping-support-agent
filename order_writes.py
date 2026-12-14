"""Guarded checkout and refund writes against one local SQLite database."""

from datetime import datetime, timezone
from hashlib import sha256
import json
from uuid import NAMESPACE_URL, uuid4, uuid5

from order_store import DEMO_OWNER, OrderError, check_owner, encode
from retail_trace import span

# Each successful execution owns one approval and one (tenant, request key) pair.
# SQLite creates these tables transactionally, including when opening a Week 5 database.
WRITE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS order_approvals (
        id TEXT PRIMARY KEY, tenant TEXT NOT NULL, actor TEXT NOT NULL,
        intent TEXT NOT NULL, expires_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS order_write_requests (
        tenant TEXT NOT NULL, request_key TEXT NOT NULL, actor TEXT NOT NULL,
        fingerprint TEXT NOT NULL, result TEXT NOT NULL,
        PRIMARY KEY (tenant, request_key)
    )""",
    """CREATE TABLE IF NOT EXISTS simulated_ledger (
        id INTEGER PRIMARY KEY,
        tenant TEXT NOT NULL, request_key TEXT NOT NULL,
        approval_id TEXT NOT NULL UNIQUE REFERENCES order_approvals(id),
        order_id TEXT NOT NULL REFERENCES orders(id),
        kind TEXT NOT NULL CHECK (kind IN ('checkout', 'refund')),
        amount_fen INTEGER NOT NULL CHECK (amount_fen > 0),
        UNIQUE (tenant, request_key),
        FOREIGN KEY (tenant, request_key) REFERENCES order_write_requests(tenant, request_key)
            DEFERRABLE INITIALLY DEFERRED
    )""",
    "CREATE INDEX IF NOT EXISTS ledger_order_kind ON simulated_ledger(order_id, kind)",
)


class OrderWrites:
    def __init__(self, store, *, tenant=DEMO_OWNER["tenant"], actor=DEMO_OWNER["actor"], clock=None):
        if not all(isinstance(v, str) and v.strip() for v in (tenant, actor)):
            raise OrderError("INVALID_IDENTITY", "需要明确的店铺和用户。")
        self.store = store
        self.db = store.db
        self.identity = {"tenant": tenant, "actor": actor}
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _ensure_schema(self):
        for ddl in WRITE_SCHEMA:
            self.db.execute(ddl)

    def check_owner(self, purchase):
        check_owner(purchase, self.identity)

    def _intent(self, kind, target, amount_fen, expected_version):
        if kind not in ("checkout", "refund") or not isinstance(target, str) or not target.strip():
            raise OrderError("INVALID_ARGUMENT", "需要指定受支持的操作和目标。")
        if type(amount_fen) is not int or not 0 < amount_fen <= 2**63 - 1:
            raise OrderError("INVALID_AMOUNT", "金额须为正整数分。")
        if kind == "checkout" and (type(expected_version) is not int or expected_version < 1):
            raise OrderError("INVALID_ARGUMENT", "下单需要确认时所见的检查点版本。")
        if kind == "refund" and expected_version is not None:
            raise OrderError("INVALID_ARGUMENT", "退款不使用检查点版本。")
        return {"kind": kind, "target": target, "amount_fen": amount_fen, "expected_version": expected_version}

    def _check_business(self, intent, now):
        target = intent["target"]
        if intent["kind"] == "checkout":
            self.check_owner(self.store.load(target)["purchase"])
            state = self.store.confirmable(target, intent["expected_version"])
            if state["purchase"]["quote"]["total_cny"] * 100 != intent["amount_fen"]:
                raise OrderError("AMOUNT_MISMATCH", "下单金额与已保存的报价不符。")
            return state

        order = self.store.order(target)
        self.check_owner(order["purchase"])
        eligibility = self.store.assess(target, "return", now.date())
        if not eligibility["eligible"]:
            raise OrderError("REFUND_INELIGIBLE", eligibility["reason"])
        refunded = self.db.execute(
            "SELECT COALESCE(SUM(amount_fen), 0) FROM simulated_ledger WHERE order_id = ? AND kind = 'refund'",
            (target,),
        ).fetchone()[0]
        paid = order["purchase"]["quote"]["total_cny"] * 100
        if intent["amount_fen"] > paid - refunded:
            raise OrderError("REFUND_LIMIT_EXCEEDED", "退款金额超过订单剩余可退金额。")
        return order

    def _approve(self, intent, approval_id, now):
        self._check_business(intent, now)
        expires_at = int(now.timestamp()) + 300
        self.db.execute("INSERT INTO order_approvals VALUES (?, ?, ?, ?, ?)",
                        (approval_id, self.identity["tenant"], self.identity["actor"], encode(intent), expires_at))
        return {"approval_id": approval_id, **self.identity, **intent, "expires_at": expires_at}

    def approve(self, kind, target, amount_fen, expected_version, confirmed):
        if confirmed is not True:
            raise OrderError("CONFIRMATION_REQUIRED", "必须显式批准当前操作。")
        intent = self._intent(kind, target, amount_fen, expected_version)
        with self.store.transaction():
            self._ensure_schema()
            return self._approve(intent, uuid4().hex, self.clock())

    def _request_row(self, request_key):
        return self.db.execute(
            "SELECT actor, fingerprint, result FROM order_write_requests WHERE tenant = ? AND request_key = ?",
            (self.identity["tenant"], request_key),
        ).fetchone()

    def _check_request_key(self, request_key):
        if not isinstance(request_key, str) or not request_key.strip():
            raise OrderError("INVALID_ARGUMENT", "需要请求唯一键。")

    def lookup(self, request_key):
        self._check_request_key(request_key)
        exists = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'order_write_requests'"
        ).fetchone()
        row = self._request_row(request_key) if exists else None
        if row is None or row["actor"] != self.identity["actor"]:
            return {"status": "NO_COMMITTED_RESULT", "request_key": request_key}
        return json.loads(row["result"])

    def ledger(self, order_id):
        self.check_owner(self.store.order(order_id)["purchase"])
        exists = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'simulated_ledger'"
        ).fetchone()
        if not exists:
            return []
        rows = self.db.execute(
            """SELECT id AS ledger_id, order_id, kind, amount_fen, request_key, approval_id
               FROM simulated_ledger WHERE order_id = ? AND tenant = ? ORDER BY id""",
            (order_id, self.identity["tenant"]),
        )
        return [dict(row) for row in rows]

    def _execute(self, request_key, approval_id, intent, now):
        fingerprint = sha256(encode({**intent, "approval_id": approval_id}).encode("utf-8")).hexdigest()
        with span("sqlite.request_lookup") as trace:
            existing = self._request_row(request_key)
            trace["idempotency_hit"] = existing is not None
            if existing is not None:
                if existing["actor"] != self.identity["actor"]:
                    raise OrderError("FORBIDDEN", "请求键不属于当前用户。")
                if existing["fingerprint"] != fingerprint:
                    raise OrderError("IDEMPOTENCY_CONFLICT", "同一请求键不能用于不同的参数或批准。")
                return json.loads(existing["result"])

        with span("order.approval_guard", submitted_version=intent["expected_version"]) as trace:
            self._validate_approval(approval_id, intent, now, trace)
        with span("order.business_rules"):
            state = self._check_business(intent, now)
        with span("sqlite.write_order_ledger"):
            return self._write_result(state, intent, approval_id, request_key, fingerprint)

    def _validate_approval(self, approval_id, intent, now, trace):
        approval = self.db.execute("SELECT * FROM order_approvals WHERE id = ?", (approval_id,)).fetchone()
        if approval is None:
            raise OrderError("CONFIRMATION_REQUIRED", "缺少对应的批准记录。")
        if any(approval[key] != value for key, value in self.identity.items()):
            raise OrderError("FORBIDDEN", "批准记录不属于当前店铺与用户。")
        if approval["intent"] != encode(intent):
            trace["approved_version"] = json.loads(approval["intent"])["expected_version"]
            raise OrderError("APPROVAL_MISMATCH", "请求与批准的目标、金额或版本不同。")
        if approval["expires_at"] <= now.timestamp():
            raise OrderError("APPROVAL_EXPIRED", "批准已过期，请重新确认。")
        if self.db.execute("SELECT 1 FROM simulated_ledger WHERE approval_id = ?", (approval_id,)).fetchone():
            raise OrderError("APPROVAL_ALREADY_USED", "该批准已被另一个请求使用。")

    def _write_result(self, state, intent, approval_id, request_key, fingerprint):
        checkpoint = self.store._commit_checkout(state, approval_id) if intent["kind"] == "checkout" else None
        order_id = (checkpoint or state)["order_id"]
        ledger = self.db.execute(
            """INSERT INTO simulated_ledger (tenant, request_key, approval_id, order_id, kind, amount_fen)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (self.identity["tenant"], request_key, approval_id, order_id, intent["kind"], intent["amount_fen"]),
        )
        result = {
            "status": "COMMITTED", "request_key": request_key, "order_id": order_id, "kind": intent["kind"],
            "approval_id": approval_id, "amount_fen": intent["amount_fen"], "ledger_id": ledger.lastrowid,
        }
        if checkpoint is not None:
            result["checkpoint"] = checkpoint
        self.db.execute("INSERT INTO order_write_requests VALUES (?, ?, ?, ?, ?)",
                        (self.identity["tenant"], request_key, self.identity["actor"], fingerprint, encode(result)))
        return result

    def execute(self, request_key, approval_id, kind, target, amount_fen, expected_version=None):
        self._check_request_key(request_key)
        intent = self._intent(kind, target, amount_fen, expected_version)
        with span("sqlite.order_transaction", kind=kind):
            with self.store.transaction():
                self._ensure_schema()
                return self._execute(request_key, approval_id, intent, self.clock())

    def confirm_legacy(self, session_id, expected_version):
        with self.store.transaction():
            self._ensure_schema()
            state = self.store.load(session_id)
            self.check_owner(state["purchase"])
            state = self.store.confirmable(session_id, expected_version)
            amount_fen = state["purchase"]["quote"]["total_cny"] * 100
            intent = self._intent("checkout", session_id, amount_fen, expected_version)
            approval_id = uuid5(NAMESPACE_URL, "shopping-demo-checkout:" + session_id).hex
            now = self.clock()
            self._approve(intent, approval_id, now)
            result = self._execute(uuid4().hex, approval_id, intent, now)
            return result["checkpoint"]
