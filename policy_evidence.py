"""Offline clause retrieval, context assembly and citation tracing."""

from dataclasses import asdict, dataclass
from datetime import date
import json
from pathlib import Path
from urllib.parse import quote

from order_store import DEMO_OWNER, OrderError, check_owner, encode
from product_tools import Catalog, dispatch
from retail_trace import span
from tool_metrics import record_tool_call

DOCUMENTS = Path(__file__).resolve().parent / "cases" / "support-documents.json"
CONTEXT_BUDGETS = {"system": 160, "authoritative_state": 400, "evidence": 320, "recent_dialogue": 240}
EVIDENCE_STRATEGIES = ("direct", "review")
DEFAULT_EVIDENCE_CALL_BUDGET = 2


@dataclass(frozen=True)
class Evidence:
    evidence_id: str
    tenant: str
    version: str
    source: str
    text: str
    keywords: tuple
    sku: str = None
    effective_from: str = None
    effective_until: str = None
    policy: bool = False


def purchase_evidence(order, tenant):
    purchase = order["purchase"]
    order_id = quote(order["order_id"], safe="")
    return policy_clauses(purchase["policy"], tenant, f"order/{order_id}", "orders.snapshot.policy",
                          sku=purchase["sku"]["id"])


def policy_clauses(policy, tenant, prefix, source, *, sku=None):
    version = policy["version"]
    statuses = {"pending": "待处理", "processed": "已处理", "delivered": "已送达"}
    return_status = statuses.get(policy["return_status"], policy["return_status"])
    cancel_status = statuses.get(policy["cancel_status"], policy["cancel_status"])
    return [
        Evidence(f"{prefix}/{version}/return", tenant, version, f"{source}.return_window_days",
                 f"{return_status}订单自送达起 {policy['return_window_days']} 天内可申请退货。",
                 ("退货期限", "退货", "几天"), sku=sku, policy=True),
        Evidence(f"{prefix}/{version}/cancel", tenant, version, f"{source}.cancel_status",
                 f"{cancel_status}订单可申请取消。", ("取消订单", "取消", "撤销"), sku=sku, policy=True),
    ]


def rank(question, documents):
    normalized = "".join(question.casefold().split())
    matches = []
    for document in documents:
        hits = [word for word in document.keywords if word in normalized]
        # A duration qualifier can refine a topic match, but cannot establish the topic.
        if any(word != "几天" for word in hits):
            matches.append((sum(map(len, hits)), document))
    return sorted(matches, key=lambda match: (-match[0], match[1].evidence_id))


def token_estimate(value):
    # UTF-8 bytes are a deliberately conservative proxy, independent of model tokenizers.
    return len((value if isinstance(value, str) else encode(value)).encode("utf-8"))


def assemble(state, documents, question, evidence_budget):
    values = {"system": "引用已注入的条款。价格、库存和兼容以结构化查询为准。",
              "authoritative_state": state, "recent_dialogue": question}
    blocks = {}
    for name, value in values.items():
        size = token_estimate(value)
        budget = CONTEXT_BUDGETS[name]
        fits = size <= budget
        if name == "authoritative_state" and not fits:
            raise OrderError("CONTEXT_BUDGET_EXCEEDED", "权威状态超过上下文预算。")
        blocks[name] = {"budget": budget, "used": size if fits else 0, "value": value if fits else None,
                        "reason": None if fits else "block_budget"}
    injected, cut = [], []
    for _, doc in documents:
        item = {"evidence_id": doc.evidence_id, "source": doc.source, "version": doc.version, "text": doc.text}
        if token_estimate([*injected, item]) <= evidence_budget:
            injected.append(item)
        else:
            cut.append({"evidence_id": doc.evidence_id, "reason": "evidence_budget"})
    blocks["evidence"] = {"budget": evidence_budget, "used": token_estimate(injected) if injected else 0,
                          "value": injected, "cut": cut}
    return blocks


def render_reply(blocks):
    injected = blocks["evidence"]["value"]
    if not injected:
        return "没有可引用的适用条款。", []
    selected = injected[0]
    return f"{selected['text']} [{selected['evidence_id']}]", [selected["evidence_id"]]


class PolicySearch:
    def __init__(self, store, owner, *, strategy="direct", evidence_call_budget=DEFAULT_EVIDENCE_CALL_BUDGET):
        if strategy not in EVIDENCE_STRATEGIES or type(evidence_call_budget) is not int or evidence_call_budget < 1:
            raise OrderError("INVALID_ARGUMENT", "需要有效的编排策略和至少 1 次证据查询预算。")
        self.store = store
        self.owner = owner
        self.strategy = strategy
        self.evidence_call_budget = evidence_call_budget

    def order(self, order_id):
        with span("sqlite.order_snapshot"):
            order = self.store.order(order_id)
            check_owner(order["purchase"], self.owner)
            return order

    def documents(self, order=None):
        tenant = self.owner["tenant"]
        rows = json.loads(DOCUMENTS.read_text(encoding="utf-8"))
        documents = [Evidence(**{**row, "keywords": tuple(row["keywords"])}) for row in rows if row["tenant"] == tenant]
        if order is not None:
            return [doc for doc in documents if not doc.policy] + purchase_evidence(order, tenant)
        if tenant == DEMO_OWNER["tenant"]:
            for row in self.store.db.execute("SELECT version, body FROM policies"):
                policy = {"version": row["version"], **json.loads(row["body"])}
                documents.extend(policy_clauses(policy, tenant, f"policy/{tenant}", "policies.body"))
        return documents

    def answer(self, question, as_of, *, sku=None, order_id=None, width=None, ring=None,
               evidence_budget=CONTEXT_BUDGETS["evidence"], catalog=None):
        if (not isinstance(question, str) or not question.strip() or type(as_of) is not date
                or type(evidence_budget) is not int or evidence_budget < 0):
            raise OrderError("INVALID_ARGUMENT", "需要问题、日期和非负整数证据预算。")
        draft = self.collect(question, as_of, sku, order_id, evidence_budget)
        reply, citations = render_reply(draft["context"]["blocks"])
        trace = {"strategy": self.strategy, "evidence_call_budget": self.evidence_call_budget, "evidence_calls": 1,
                 "review": "not_requested", "draft_citations": citations}
        if self.strategy == "review":
            if self.evidence_call_budget == 1:
                trace["review"] = "fallback"
                trace["reason"] = "evidence_call_budget_exhausted"
            else:
                verified = self.collect(question, as_of, sku, order_id, evidence_budget)
                verified_reply, verified_citations = render_reply(verified["context"]["blocks"])
                original_evidence = draft["context"]["blocks"]["evidence"]["value"]
                verified_evidence = verified["context"]["blocks"]["evidence"]["value"]
                changed = verified["scope"] != draft["scope"] or verified_evidence != original_evidence
                trace.update(evidence_calls=2, review="corrected" if changed else "confirmed")
                draft, reply, citations = verified, verified_reply, verified_citations
        structured = None
        if self.owner["tenant"] == DEMO_OWNER["tenant"] and sku and not order_id:
            structured = self.structured(sku, width, ring, catalog)
        return {**draft, "citations": citations, "reply": reply, "structured": structured, "orchestration": trace}

    def collect(self, question, as_of, sku, order_id, evidence_budget):
        with span("tool.retrieve_evidence") as retrieval:
            state, matches, excluded = self._retrieve(question, as_of, sku, order_id)
            retrieval["candidate_count"] = len(matches)
        with span("context.assemble", evidence_budget=evidence_budget) as context:
            blocks = assemble(state, matches, question, evidence_budget)
            evidence = blocks["evidence"]
            context.update(injected_count=len(evidence["value"]), injected_bytes=evidence["used"])
            if matches and not evidence["value"]:
                context.update(status="degraded", error="EVIDENCE_BUDGET_EXHAUSTED")
        return {"scope": state, "excluded": excluded,
                "candidates": [{**asdict(doc), "score": score} for score, doc in matches],
                "context": {"unit": "utf8_bytes_token_proxy", "blocks": blocks}}

    def _retrieve(self, question, as_of, sku, order_id):
        record_tool_call("retrieve_evidence")
        order = self.order(order_id) if order_id else None
        has_catalog = self.owner["tenant"] == DEMO_OWNER["tenant"]
        if order is not None:
            purchase = order["purchase"]
            if sku is not None and sku != purchase["sku"]["id"]:
                raise OrderError("ORDER_SKU_MISMATCH", "商品与订单快照不符。")
            sku, version = purchase["sku"]["id"], purchase["policy"]["version"]
        elif has_catalog:
            version = self.store.active_policy()["version"]
        else:
            version = None
        state = {"as_of": as_of.isoformat(), "sku": sku, "policy_version": version, "order_id": order_id}
        permitted, excluded = [], []
        for doc in self.documents(order):
            reason = self.excluded_reason(doc, state)
            if reason:
                excluded.append({"evidence_id": doc.evidence_id, "reason": reason})
            else:
                permitted.append(doc)
        return state, rank(question, permitted), excluded

    @staticmethod
    def excluded_reason(doc, state):
        if doc.sku is not None and doc.sku != state["sku"]:
            return "sku"
        if doc.policy and doc.version != state["policy_version"]:
            return "policy_version"
        day = state["as_of"]
        if (doc.effective_from and day < doc.effective_from) or (doc.effective_until and day >= doc.effective_until):
            return "effective_date"
        return None

    @staticmethod
    def structured(sku, width, ring, catalog):
        catalog = catalog or Catalog()
        stock = dispatch(catalog, "evidence-stock", "get_stock", {"sku": sku})
        if stock["status"] not in ("OK", "OUT_OF_STOCK"):
            return {"stock": stock, "product": None, "search_evidence_id": None}
        # Scope to the requested SKU after querying the same authoritative option rules as the Agent Loop.
        facts = {"budget_cny": catalog.products[sku]["price_cny"]}
        if width is not None:
            facts["width_mm"] = width
        if ring is not None:
            facts["case_ring"] = ring
        result = dispatch(catalog, "evidence-product", "search_products", facts)
        if result["status"] == "INVALID_ARGUMENT":
            raise OrderError("INVALID_ARGUMENT", result["result"]["message"])
        product = next(item for item in result["result"]["products"] if item["sku"] == sku)
        return {"stock": stock, "product": product, "search_evidence_id": result["evidence_id"]}
