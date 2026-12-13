"""Durable aftercare checkpoints and revocable shopping preferences."""

from datetime import timedelta
import json

from order_store import OrderError, encode, require_row
from policy_evidence import PolicySearch, purchase_evidence

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS aftercare_tasks (
        tenant TEXT NOT NULL, actor TEXT NOT NULL, id TEXT NOT NULL,
        order_id TEXT NOT NULL REFERENCES orders(id), policy_version TEXT NOT NULL,
        evidence_id TEXT NOT NULL, version INTEGER NOT NULL,
        stage TEXT NOT NULL CHECK (stage IN ('AWAITING_REVIEW', 'REVIEWED')),
        started_at TEXT NOT NULL, review TEXT,
        PRIMARY KEY (tenant, actor, id)
    )""",
    """CREATE TABLE IF NOT EXISTS shopping_preferences (
        tenant TEXT NOT NULL, actor TEXT NOT NULL, version INTEGER NOT NULL,
        budget_fen INTEGER, source TEXT, updated_at TEXT NOT NULL, expires_at INTEGER,
        PRIMARY KEY (tenant, actor)
    )""",
)


class SupportMemory:
    def __init__(self, store, owner, clock, *, evidence=None):
        self.store = store
        self.db = store.db
        self.scope = (owner["tenant"], owner["actor"])
        self.evidence = evidence if evidence is not None else PolicySearch(store, owner)
        self.clock = clock

    def _ensure_schema(self):
        for ddl in SCHEMA:
            self.db.execute(ddl)

    def _has_table(self, name):
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()

    def _preference_row(self):
        if not self._has_table("shopping_preferences"):
            return None
        return self.db.execute("SELECT * FROM shopping_preferences WHERE tenant = ? AND actor = ?",
                               self.scope).fetchone()

    def preference(self):
        row = self._preference_row()
        if row is None:
            return {"version": 0, "status": "NOT_SET"}
        head = {"version": row["version"], "updated_at": row["updated_at"]}
        if row["budget_fen"] is None:
            return {**head, "status": "DELETED"}
        if row["expires_at"] <= self.clock().timestamp():
            return {**head, "status": "EXPIRED"}
        return {**head, "status": "ACTIVE", "budget_fen": row["budget_fen"],
                "source": row["source"], "expires_at": row["expires_at"]}

    def set_budget(self, budget_fen, expected_version, ttl_days):
        if type(budget_fen) is not int or not 0 <= budget_fen <= 2**63 - 1:
            raise OrderError("INVALID_AMOUNT", "预算须为非负整数分。")
        if type(ttl_days) is not int or not 1 <= ttl_days <= 365:
            raise OrderError("INVALID_TTL", "偏好有效期须为 1 至 365 天。")
        return self._write_budget(expected_version, budget_fen, ttl_days)

    def delete_budget(self, expected_version):
        return self._write_budget(expected_version, None, None)

    def _write_budget(self, expected_version, budget_fen, ttl_days):
        if type(expected_version) is not int or expected_version < 0:
            raise OrderError("INVALID_ARGUMENT", "需要读取时所见的偏好版本。")
        with self.store.transaction():
            self._ensure_schema()
            row = self._preference_row()
            version = row["version"] if row is not None else 0
            if version != expected_version:
                raise OrderError("VERSION_CONFLICT", "偏好已变化，请重读后再修改。")
            now = self.clock()
            expires_at = int((now + timedelta(days=ttl_days)).timestamp()) if ttl_days is not None else None
            source = "explicit_user" if budget_fen is not None else None
            self.db.execute(
                """INSERT INTO shopping_preferences VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (tenant, actor) DO UPDATE SET version = excluded.version,
                   budget_fen = excluded.budget_fen, source = excluded.source,
                   updated_at = excluded.updated_at, expires_at = excluded.expires_at""",
                (*self.scope, version + 1, budget_fen, source, now.isoformat(), expires_at),
            )
            return self.preference()

    def _task_row(self, task_id):
        if not self._has_table("aftercare_tasks"):
            return None
        return self.db.execute("SELECT * FROM aftercare_tasks WHERE tenant = ? AND actor = ? AND id = ?",
                               (*self.scope, task_id)).fetchone()

    def _task_view(self, row):
        review = json.loads(row["review"]) if row["review"] is not None else None
        return {"task_id": row["id"], "order_id": row["order_id"], "stage": row["stage"],
                "version": row["version"], "policy_version": row["policy_version"],
                "evidence_ids": [row["evidence_id"]], "started_at": row["started_at"],
                "completed_steps": ["confirm_order_scope", "pin_purchase_policy"] + (["review_return"] if review else []),
                "pending_steps": [] if review else ["review_return"], "review": review,
                "current_preference": self.preference()}

    def start(self, task_id, order_id):
        if not isinstance(task_id, str) or not task_id.strip():
            raise OrderError("INVALID_ARGUMENT", "需要任务 ID。")
        with self.store.transaction():
            self._ensure_schema()
            existing = self._task_row(task_id)
            if existing is not None:
                if existing["order_id"] != order_id:
                    raise OrderError("TASK_EXISTS", "此任务已绑定其他订单。")
                return self._task_view(existing)
            order = self.evidence.order(order_id)
            clause = purchase_evidence(order, self.scope[0])[0]
            self.db.execute(
                """INSERT INTO aftercare_tasks VALUES (?, ?, ?, ?, ?, ?, 1, 'AWAITING_REVIEW', ?, NULL)""",
                (*self.scope, task_id, order_id, clause.version, clause.evidence_id, self.clock().isoformat()),
            )
            return self.status(task_id)

    def status(self, task_id):
        return self._task_view(require_row(self._task_row(task_id), "TASK_NOT_FOUND", "找不到当前用户的任务。"))

    def review(self, task_id, expected_version):
        if type(expected_version) is not int or expected_version < 1:
            raise OrderError("INVALID_ARGUMENT", "需要读取时所见的任务版本。")
        with self.store.transaction():
            row = require_row(self._task_row(task_id), "TASK_NOT_FOUND", "找不到当前用户的任务。")
            if row["stage"] == "REVIEWED" and expected_version == row["version"] - 1:
                return self._task_view(row)
            if row["stage"] != "AWAITING_REVIEW" or row["version"] != expected_version:
                raise OrderError("VERSION_CONFLICT", "任务已变化，请读取最新交接记录。")
            as_of = self.clock().date()
            result = self.evidence.answer("换货时，原订单的退货期限是多少？", as_of, order_id=row["order_id"])
            if result["scope"]["policy_version"] != row["policy_version"] or result["citations"] != [row["evidence_id"]]:
                raise OrderError("EVIDENCE_CHANGED", "购买条款和交接引用不一致，需要人工复核。")
            assessment = self.store.assess(row["order_id"], "return", as_of)
            review = {"as_of": as_of.isoformat(), "return_eligible": assessment["eligible"],
                      "reason": assessment["reason"], "active_policy_version": assessment["active_policy_version"],
                      "purchase_terms": result["reply"], "exchange_status": "MANUAL_REVIEW_REQUIRED"}
            self.db.execute(
                """UPDATE aftercare_tasks SET version = version + 1, stage = 'REVIEWED', review = ?
                   WHERE tenant = ? AND actor = ? AND id = ?""",
                (encode(review), *self.scope, task_id),
            )
            return {**self.status(task_id), "orchestration": result["orchestration"]}
