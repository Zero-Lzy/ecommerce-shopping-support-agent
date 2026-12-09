"""从逐轮给出的购物条件推导可售候选，并记录每个 SKU 的依据。"""
import json
import math
from pathlib import Path

CATALOG = Path(__file__).resolve().parent / "cases" / "shop-v1.jsonl"
QUESTIONS = {"width_mm": "手机连壳总宽是多少毫米？", "case_ring": "保护壳背面有适配磁吸环吗？"}
DEMOS = {
    "SHOP-01": [{"budget_cny": 100}, {"width_mm": 82, "case_ring": False}],
    "SHOP-02": [{"budget_cny": 100, "width_mm": 88, "case_ring": False}],
}


def validate(facts):
    for key, value in facts.items():
        if key == "case_ring" and type(value) is bool:
            continue
        if key in ("budget_cny", "width_mm") and type(value) in (int, float):
            if (type(value) is int or math.isfinite(value)) and (value > 0 or key == "budget_cny" and value == 0):
                continue
        raise ValueError(f"无效的购物条件 {key}={value!r}")
    if "budget_cny" not in facts:
        raise ValueError("需要预算 budget_cny")


def assess_fit(product, facts):
    reasons = []
    missing = None
    if product["price_cny"] > facts["budget_cny"]:
        reasons.append("超出预算")

    fit = product["fit"]
    if "width_mm" in fit:
        low, high = fit["width_mm"]
        if "width_mm" not in facts:
            missing = "width_mm"
        elif not low <= facts["width_mm"] <= high:
            reasons.append(f"连壳总宽超出 {low}–{high} mm 适配范围")
        condition = f"连壳总宽 {low}–{high} mm"
    elif fit.get("case_ring_required") is True:
        if "case_ring" not in facts:
            missing = "case_ring"
        elif not facts["case_ring"]:
            reasons.append("壳背无适配磁吸环")
        condition = "壳背有适配磁吸环"
    else:
        raise ValueError(f"{product['id']} 的适配规则未知")
    status = "excluded" if reasons else ("pending" if missing else "eligible")
    return {"sku": product["id"], "price_cny": product["price_cny"],
            "condition": condition, "status": status, "reasons": reasons,
            "needs": missing if status == "pending" else None}


def assess(product, facts):
    check = assess_fit(product, facts)
    check["stock"] = product["stock"]
    if product["stock"] <= 0:
        check["reasons"].insert(0, "库存为零")
        check.update(status="excluded", needs=None)
    return check


def recommend(catalog, facts):
    validate(facts)
    checks = [assess(product, facts) for product in catalog]
    return decision(facts, checks)


def decision(facts, checks):
    eligible = sorted((c for c in checks if c["status"] == "eligible"),
                      key=lambda c: (c["price_cny"], c["sku"]))
    questions = [msg for key, msg in QUESTIONS.items() if any(c["needs"] == key for c in checks)]
    if eligible:
        action = "recommend"
        best = eligible[0]
        reply = f"已确认适配的现货中可优先比较 {best['sku']}，{best['price_cny']} 元，条件为{best['condition']}。"
    elif questions:
        action, reply = "clarify", " ".join(questions)
    else:
        action, reply = "no_match", "当前在售型号均无法同时满足预算和适配条件。"
    return {"facts": dict(facts), "action": action, "reply": reply, "eligible": [c["sku"] for c in eligible],
            "open_questions": questions, "checks": checks}


def run(turns, task_id="custom"):
    catalog = [json.loads(line) for line in CATALOG.read_text(encoding="utf-8").splitlines()]
    facts, trace = {}, []
    for n, update in enumerate(turns, 1):
        facts.update(update)
        trace.append({"turn": n, "input": update, **recommend(catalog, facts)})
    return {"task_id": task_id, "engine": "shopping-rules-v1", "catalog": catalog[0]["version"], "turns": trace}
