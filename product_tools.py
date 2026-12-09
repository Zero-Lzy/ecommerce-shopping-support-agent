"""商品和库存的只读接口，以及供模型和离线演示共用的执行器。"""
import json
import re
from pathlib import Path

from shopping import CATALOG, assess_fit, decision, validate

TOOLS = {
    "search_products": {
        "description": "按预算与已知适配条件筛选商品。返回逐款判断，候选库存须另查。未知宽度或磁吸条件请省略。",
        "inputSchema": {
            "type": "object", "additionalProperties": False, "required": ["budget_cny"],
            "properties": {
                "budget_cny": {"type": "number", "minimum": 0, "description": "人民币元"},
                "width_mm": {"type": "number", "exclusiveMinimum": 0, "description": "连壳总宽，毫米"},
                "case_ring": {"type": "boolean", "description": "保护壳背面有适配磁吸环"},
            },
        },
    },
    "get_stock": {
        "description": "查询单个 SKU 的当前可售库存。区分有货、缺货和型号不存在。",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["sku"],
                        "properties": {"sku": {"type": "string", "pattern": "^[A-Z][A-Z0-9-]*$"}}},
    },
}


def validate_arguments(tool, arguments):
    if type(arguments) is not dict:
        raise ValueError("参数必须是 JSON 对象")
    if tool == "search_products":
        validate(arguments)
        return
    if set(arguments) != {"sku"} or not isinstance(arguments["sku"], str) or not re.fullmatch("[A-Z][A-Z0-9-]*", arguments["sku"]):
        raise ValueError("需要唯一字段 sku，值为大写 SKU 字符串")


class Catalog:
    def __init__(self, path=CATALOG, sold_out=None):
        rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
        self.products = {p["id"]: p for p in rows}
        self.version = rows[0]["version"]
        self.inventory = {p["id"]: p["stock"] for p in rows}
        if sold_out is not None:
            if sold_out not in self.inventory:
                raise ValueError(f"未知库存样例 {sold_out}")
            self.inventory[sold_out] = 0
            self.version += f"+{sold_out}-zero"

    def search_products(self, arguments):
        checks = [assess_fit(p, arguments) for p in self.products.values()]
        status = "OK" if any(c["status"] != "excluded" for c in checks) else "NOT_FOUND"
        return status, {"products": checks}

    def get_stock(self, arguments):
        sku = arguments["sku"]
        if sku not in self.inventory:
            return "NOT_FOUND", {"sku": sku}
        stock = self.inventory[sku]
        return ("OK" if stock else "OUT_OF_STOCK"), {"sku": sku, "stock": stock}


def dispatch(catalog, call_id, tool, arguments):
    event = {"call_id": call_id, "tool": tool, "raw_arguments": arguments,
             "evidence_id": f"{catalog.version}/{call_id}", "validation": "not_checked",
             "executions": 0, "result": None, "status": "UNKNOWN_TOOL"}
    if tool not in TOOLS:
        return event
    try:
        validate_arguments(tool, arguments)
    except ValueError as exc:
        event.update(validation="invalid", status="INVALID_ARGUMENT", result={"message": str(exc)})
        return event
    event.update(validation="valid", executions=1)
    try:
        status, result = getattr(catalog, tool)(arguments)
    except OSError:
        status, result = "TOOL_ERROR", {"message": "商品数据源暂不可用"}
    event.update(status=status, result=result)
    return event


def tool_turn(catalog, facts, prefix):
    """离线控制器。调用日志与实时模型使用同一 dispatcher。"""
    calls = []

    def call(tool, arguments):
        event = dispatch(catalog, f"{prefix}-{len(calls)+1}", tool, arguments)
        calls.append(event)
        return event

    search = call("search_products", dict(facts))
    if search["status"] not in ("OK", "NOT_FOUND"):
        return {"action": "invalid_input" if search["status"] == "INVALID_ARGUMENT" else "unavailable",
                "reply": search["result"]["message"], "eligible": [], "calls": calls}
    checks = []
    for product in search["result"]["products"]:
        check = dict(product)
        if check["status"] != "excluded":
            stock = call("get_stock", {"sku": check["sku"]})
            if stock["status"] not in ("OK", "OUT_OF_STOCK"):
                return {"action": "unavailable", "reply": "库存查询未能确认，请稍后再比较。", "eligible": [], "calls": calls}
            check["stock"] = stock["result"]["stock"]
            if stock["status"] == "OUT_OF_STOCK":
                check.update(status="excluded", needs=None, reasons=["库存为零"])
        checks.append(check)
    outcome = decision(facts, checks)
    if outcome["action"] == "no_match" and any(c.get("stock") == 0 for c in checks):
        outcome["reply"] = "符合适配条件的型号当前缺货，暂时没有可购款。"
    return {**outcome, "calls": calls}


def run_with_tools(turns, task_id="custom", sold_out=None):
    catalog = Catalog(sold_out=sold_out)
    facts, trace = {}, []
    for n, update in enumerate(turns, 1):
        facts.update(update)
        result = tool_turn(catalog, facts, f"{task_id}-t{n}")
        trace.append({"turn": n, "input": update, **result})
    return {"task_id": task_id, "engine": "offline-tools-v2", "catalog": catalog.version, "turns": trace}
