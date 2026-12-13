"""SQLite checkout checkpoints, audit events, and purchase-time order snapshots."""

from contextlib import contextmanager
from datetime import date
import json
from pathlib import Path
import sqlite3

from order_preview import preview_order

DEMO_OWNER = {"tenant": "demo-shop", "actor": "alice"}

SCENARIOS = Path(__file__).resolve().parent / "cases" / "order-scenarios.json"
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS policies (
    version TEXT PRIMARY KEY, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    policy_version TEXT NOT NULL REFERENCES policies(version)
);
CREATE TABLE IF NOT EXISTS checkout_sessions (
    id TEXT PRIMARY KEY,
    version INTEGER NOT NULL CHECK (version >= 1),
    stage TEXT NOT NULL CHECK (stage IN ('LOOKUP_RECORDED', 'AWAITING_CONFIRMATION', 'COMPLETED')),
    checkpoint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    session_id TEXT UNIQUE REFERENCES checkout_sessions(id),
    status TEXT NOT NULL,
    delivered_on TEXT,
    snapshot TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checkout_events (
    session_id TEXT NOT NULL REFERENCES checkout_sessions(id),
    version INTEGER NOT NULL,
    event TEXT NOT NULL,
    details TEXT NOT NULL,
    PRIMARY KEY (session_id, version)
);
COMMIT;
"""


class OrderError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def require_row(row, code, message):
    if row is None:
        raise OrderError(code, message)
    return row


def check_owner(purchase, owner):
    if purchase.get("owner", DEMO_OWNER) != owner:
        raise OrderError("FORBIDDEN", "此订单或会话不属于当前店铺与用户。")


def purchase_snapshot(catalog, sku, quote, policy):
    product = catalog.products[sku]
    return {"quote": quote, "sku": product.copy(), "policy": policy,
            "displayed_offer": f"{sku}，单价 {quote['unit_price_cny']} 元，共 {quote['quantity']} 件。{policy['terms']}"}


class OrderStore:
    def __init__(self, connection):
        self.db = connection

    @classmethod
    @contextmanager
    def open(cls, path, *, create=False):
        # mode=rw avoids silently creating a second database on a misspelled recovery path.
        target = str(path) if create else Path(path).resolve().as_uri() + "?mode=rw"
        db = sqlite3.connect(target, uri=not create, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            if create:
                db.executescript(SCHEMA)
            yield cls(db)
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def seed(self, catalog):
        cases = json.loads(SCENARIOS.read_text(encoding="utf-8"))
        with self.transaction():
            for version, policy in cases["policies"].items():
                self.db.execute("INSERT INTO policies VALUES (?, ?) ON CONFLICT(version) DO NOTHING",
                                (version, encode(policy)))
            self.db.execute("INSERT INTO settings VALUES (1, ?) ON CONFLICT(id) DO NOTHING",
                            (cases["initial_active_policy"],))
            for row in cases["orders"]:
                sku = row["sku"]
                preview = preview_order(catalog, sku, 1)["preview"]
                policy = {"version": row["policy_version"], **cases["policies"][row["policy_version"]]}
                snapshot = {**purchase_snapshot(catalog, sku, preview, policy),
                            "owner": row.get("owner", DEMO_OWNER)}
                self.db.execute(
                    """INSERT INTO orders (id, status, delivered_on, snapshot) VALUES (?, ?, ?, ?)
                       ON CONFLICT(id) DO NOTHING""",
                    (row["id"], row["status"], row.get("delivered_on"), encode(snapshot)),
                )
        return {"fixture_ids": [row["id"] for row in cases["orders"]], "active_policy": self.active_policy()}

    def active_policy(self):
        row = self.db.execute("""SELECT p.version, p.body FROM settings AS s
                                 JOIN policies AS p ON p.version = s.policy_version WHERE s.id = 1""").fetchone()
        require_row(row, "POLICY_MISSING", "请先初始化演示数据库。")
        return {"version": row["version"], **json.loads(row["body"])}

    def set_policy(self, version):
        with self.transaction():
            require_row(self.db.execute("SELECT 1 FROM policies WHERE version = ?", (version,)).fetchone(),
                        "POLICY_NOT_FOUND", "未知政策版本。")
            self.db.execute("UPDATE settings SET policy_version = ? WHERE id = 1", (version,))
            return self.active_policy()

    @staticmethod
    def checkpoint(row):
        return {"session_id": row["id"], "version": row["version"], "stage": row["stage"],
                **json.loads(row["checkpoint"])}

    def load(self, session_id):
        row = self.db.execute("SELECT * FROM checkout_sessions WHERE id = ?", (session_id,)).fetchone()
        return self.checkpoint(require_row(row, "SESSION_NOT_FOUND", "找不到对应的会话检查点。"))

    def history(self, session_id):
        self.load(session_id)
        rows = self.db.execute("SELECT version, event, details FROM checkout_events WHERE session_id = ? ORDER BY version",
                               (session_id,))
        return [{"version": row["version"], "event": row["event"], "details": json.loads(row["details"])}
                for row in rows]

    def record_event(self, session_id, version, stage, details):
        self.db.execute("INSERT INTO checkout_events VALUES (?, ?, ?, ?)",
                        (session_id, version, stage, encode(details)))

    def start(self, session_id, catalog, sku, quantity, *, owner=None):
        if not session_id.strip() or type(quantity) is not int or quantity < 1:
            raise OrderError("INVALID_ARGUMENT", "需要会话 ID 和正整数数量。")
        owner = DEMO_OWNER if owner is None else owner
        with self.transaction():
            row = self.db.execute("SELECT * FROM checkout_sessions WHERE id = ?", (session_id,)).fetchone()
            if row is not None:
                existing = self.checkpoint(row)
                if existing["purchase"].get("owner", DEMO_OWNER) != owner:
                    raise OrderError("FORBIDDEN", "此会话不属于当前店铺与用户。")
                quote = existing["purchase"]["quote"]
                if quote["sku"] != sku or quote["quantity"] != quantity:
                    raise OrderError("SESSION_EXISTS", "会话已绑定其他商品或数量，请使用新的会话 ID。")
                return existing
            preview = preview_order(catalog, sku, quantity)
            if preview["status"] != "OK":
                raise OrderError(preview["status"], "无法按请求的商品和数量生成草稿。")
            purchase = purchase_snapshot(catalog, sku, preview["preview"], self.active_policy())
            details = {"purchase": {**purchase, "owner": owner},
                       "stock_evidence": preview["stock_check"]}
            self.db.execute("INSERT INTO checkout_sessions VALUES (?, 1, 'LOOKUP_RECORDED', ?)",
                            (session_id, encode(details)))
            self.record_event(session_id, 1, "LOOKUP_RECORDED", details)
            return self.load(session_id)

    def advance(self, state, stage, **new_details):
        session_id = state["session_id"]
        details = {k: v for k, v in state.items() if k not in ("session_id", "version", "stage")}
        details.update(new_details)
        version = state["version"] + 1
        cursor = self.db.execute(
            """UPDATE checkout_sessions SET version = ?, stage = ?, checkpoint = ?
               WHERE id = ? AND version = ?""",
            (version, stage, encode(details), session_id, state["version"]),
        )
        if cursor.rowcount != 1:
            raise OrderError("VERSION_CONFLICT", "检查点已变化，请读取最新状态。")
        self.record_event(session_id, version, stage, details)
        return self.load(session_id)

    def resume(self, session_id):
        with self.transaction():
            state = self.load(session_id)
            if state["stage"] == "LOOKUP_RECORDED":
                return self.advance(state, "AWAITING_CONFIRMATION")
            return state

    def confirm(self, session_id, expected_version, approved):
        # Preserve the original demo command while using the same guarded executor.
        from order_writes import OrderWrites

        if approved is not True:
            raise OrderError("CONFIRMATION_REQUIRED", "必须明确确认该订单草稿。")
        return OrderWrites(self).confirm_legacy(session_id, expected_version)

    def confirmable(self, session_id, expected_version):
        state = self.load(session_id)
        if type(expected_version) is not int or expected_version != state["version"]:
            raise OrderError("VERSION_CONFLICT", "检查点已变化，请读取最新状态。")
        if state["stage"] != "AWAITING_CONFIRMATION":
            raise OrderError("INVALID_STAGE", "只有待确认草稿可以提交。")
        if state["purchase"]["policy"]["version"] != self.active_policy()["version"]:
            raise OrderError("POLICY_CHANGED", "政策已更新，请用新会话获取并确认新的报价条款。")
        return state

    def _commit_checkout(self, state, approval_id):
        session_id = state["session_id"]
        order_id = "ORDER-" + session_id
        snapshot = {
            **state["purchase"],
            "confirmation": {"session_id": session_id, "version": state["version"],
                             "explicit": True, "approval_id": approval_id},
        }
        self.db.execute("INSERT INTO orders (id, session_id, status, snapshot) VALUES (?, ?, ?, ?)",
                        (order_id, session_id, "pending", encode(snapshot)))
        return self.advance(state, "COMPLETED", order_id=order_id)

    def order(self, order_id):
        row = self.db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        require_row(row, "ORDER_NOT_FOUND", "找不到订单。")
        return {"order_id": row["id"], "status": row["status"], "delivered_on": row["delivered_on"],
                "purchase": json.loads(row["snapshot"])}

    def assess(self, order_id, action, as_of):
        if action not in ("cancel", "return"):
            raise OrderError("INVALID_ACTION", "仅支持取消与退货资格查询。")
        order = self.order(order_id)
        purchase_policy = order["purchase"]["policy"]
        if order["status"] != purchase_policy[action + "_status"]:
            reason = "ORDER_STATUS_NOT_ELIGIBLE"
        elif action == "return":
            days = (as_of - date.fromisoformat(order["delivered_on"])).days
            reason = "ELIGIBLE" if 0 <= days <= purchase_policy["return_window_days"] else "OUTSIDE_RETURN_WINDOW"
        else:
            reason = "ELIGIBLE"
        return {"order_id": order_id, "action": action, "order_status": order["status"],
                "eligible": reason == "ELIGIBLE", "reason": reason,
                "purchase_policy": purchase_policy, "active_policy_version": self.active_policy()["version"]}
