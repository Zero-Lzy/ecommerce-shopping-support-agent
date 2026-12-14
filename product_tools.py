"""商品和库存的只读接口，以及供模型和离线演示共用的执行器。"""
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from agent_loop import run_loop
from shopping import CATALOG, assess_fit, decision, validate
from retail_trace import span
from tool_metrics import record_tool_call

def validate_stock(arguments):
    if (set(arguments) != {"sku"} or not isinstance(arguments["sku"], str)
            or not re.fullmatch("[A-Z][A-Z0-9-]*", arguments["sku"])):
        raise ValueError("需要唯一字段 sku，值为大写 SKU 字符串")


@dataclass(frozen=True)
class ToolSpec:
    name: str
    version: str
    permission: str
    description: str
    input_schema: dict
    output_statuses: tuple
    validator: Callable[[dict], None]
    handler: Callable[..., tuple]
    exposed_via_mcp: bool = False

    def model_schema(self):
        return {"description": self.description, "inputSchema": self.input_schema}


REGISTRY = {
    spec.name: spec for spec in (
        ToolSpec(
            name="search_products", version="1.0.0", permission="read",
            description="按预算与已知适配条件筛选商品。返回逐款判断，候选库存须另查。未知宽度或磁吸条件请省略。",
            input_schema={
                "type": "object", "additionalProperties": False, "required": ["budget_cny"],
                "properties": {
                    "budget_cny": {"type": "number", "minimum": 0, "description": "人民币元"},
                    "width_mm": {"type": "number", "exclusiveMinimum": 0, "description": "连壳总宽，毫米"},
                    "case_ring": {"type": "boolean", "description": "保护壳背面有适配磁吸环"},
                },
            },
            output_statuses=("OK", "NOT_FOUND"),
            validator=validate,
            handler=lambda catalog, arguments: catalog.search_products(arguments),
        ),
        ToolSpec(
            name="get_stock", version="1.0.0", permission="read",
            description="查询单个 SKU 的当前可售库存。区分有货、缺货和型号不存在。",
            input_schema={"type": "object", "additionalProperties": False, "required": ["sku"],
                          "properties": {"sku": {"type": "string", "pattern": "^[A-Z][A-Z0-9-]*$"}}},
            output_statuses=("OK", "NOT_FOUND", "OUT_OF_STOCK"),
            validator=validate_stock,
            handler=lambda catalog, arguments: catalog.get_stock(arguments),
            exposed_via_mcp=True,
        ),
    )
}
TOOLS = {name: spec.model_schema() for name, spec in REGISTRY.items()}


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


def dispatch(catalog, call_id, tool, arguments, *, version=None):
    with span("tool.dispatch", tool=tool if tool in REGISTRY else "unregistered") as trace:
        result = _dispatch(catalog, call_id, tool, arguments, version=version)
        trace["status"] = result["status"]
        if result["status"] == "TOOL_ERROR":
            trace.update(status="error", error="TOOL_ERROR")
        return result


def _dispatch(catalog, call_id, tool, arguments, *, version):
    record_tool_call(tool)
    event = {"call_id": call_id, "tool": tool, "raw_arguments": arguments,
             "evidence_id": f"{catalog.version}/{call_id}", "validation": "not_checked",
             "executions": 0, "result": None, "status": "UNKNOWN_TOOL"}
    spec = REGISTRY.get(tool)
    if spec is None:
        return event
    if version is not None and version != spec.version:
        event.update(status="UNSUPPORTED_TOOL_VERSION", result={"supported_version": spec.version})
        return event
    try:
        if type(arguments) is not dict:
            raise ValueError("参数必须是 JSON 对象")
        spec.validator(arguments)
    except ValueError as exc:
        event.update(validation="invalid", status="INVALID_ARGUMENT", result={"message": str(exc)})
        return event
    event.update(validation="valid", executions=1)
    try:
        status, result = spec.handler(catalog, arguments)
    except OSError:
        status, result = "TOOL_ERROR", {"message": "商品数据源暂不可用"}
    event.update(status=status, result=result)
    return event


def shopping_workflow(facts):
    """Advance the shopping rules only after the previous tool returns."""
    search = yield "SEARCH_PRODUCTS", "search_products", dict(facts)
    if search["status"] not in ("OK", "NOT_FOUND"):
        return {"action": "invalid_input" if search["status"] == "INVALID_ARGUMENT" else "unavailable",
                "reply": search["result"]["message"], "eligible": []}
    checks = []
    for product in search["result"]["products"]:
        check = dict(product)
        if check["status"] != "excluded":
            stock = yield "CHECK_STOCK", "get_stock", {"sku": check["sku"]}
            if stock["status"] not in ("OK", "OUT_OF_STOCK"):
                return {"action": "unavailable", "reply": "库存查询未能确认，请稍后再比较。", "eligible": []}
            check["stock"] = stock["result"]["stock"]
            if stock["status"] == "OUT_OF_STOCK":
                check.update(status="excluded", needs=None, reasons=["库存为零"])
        checks.append(check)
    outcome = decision(facts, checks)
    if outcome["action"] == "no_match" and any(c.get("stock") == 0 for c in checks):
        outcome["reply"] = "符合适配条件的型号当前缺货，暂时没有可购款。"
    return outcome


DEFAULT_CALL_BUDGET = 8


def checked_stock(event, call_id, sku):
    """Reject inventory evidence that cannot support the requested SKU."""
    if not isinstance(event, dict) or event.get("tool") != "get_stock":
        raise OSError("库存响应缺少工具标识")
    if event.get("call_id") not in (call_id, f"mcp-{call_id}"):
        raise OSError("库存响应与请求不对应")
    status, result = event.get("status"), event.get("result")
    if isinstance(result, dict) and status in ("INVALID_ARGUMENT", "TOOL_ERROR", "UNSUPPORTED_TOOL_VERSION"):
        return event
    if not isinstance(result, dict) or result.get("sku") != sku:
        raise OSError("库存响应与查询商品不一致")
    quantity = result.get("stock")
    if status == "NOT_FOUND" and "stock" not in result:
        return event
    if type(quantity) is int and (
        (status == "OK" and quantity > 0) or (status == "OUT_OF_STOCK" and quantity == 0)
    ):
        return event
    raise OSError("库存状态与数量不一致")


def tool_turn(catalog, facts, prefix, *, max_calls=DEFAULT_CALL_BUDGET, remote_stock=None):
    def execute(tool, arguments, attempt):
        call_id = f"{prefix}-{attempt}"
        if remote_stock is not None and tool == "get_stock":
            try:
                record_tool_call(tool)
                return checked_stock(remote_stock(call_id, arguments), call_id, arguments["sku"])
            except OSError as exc:
                return {"call_id": call_id, "tool": tool, "raw_arguments": arguments, "status": "TOOL_ERROR",
                        "validation": "not_checked", "executions": None, "result": {"message": str(exc)}}
        return dispatch(catalog, call_id, tool, arguments)

    result = run_loop(shopping_workflow(facts), execute, max_calls=max_calls)
    result.setdefault("facts", dict(facts))
    return result


def run_with_tools(turns, task_id="custom", sold_out=None, *, max_calls=DEFAULT_CALL_BUDGET, remote_stock=None):
    catalog = Catalog(sold_out=sold_out)
    facts, trace = {}, []
    for n, update in enumerate(turns, 1):
        facts.update(update)
        result = tool_turn(catalog, facts, f"{task_id}-t{n}", max_calls=max_calls, remote_stock=remote_stock)
        if trace and trace[-1]["state"] == "WAITING_FOR_USER":
            result["state_trace"].insert(0, {"state": "RESUMED", "from": trace[-1]["state"], "input": dict(update)})
        trace.append({"turn": n, "input": update, **result})
    return {"task_id": task_id, "engine": "offline-tools-v2", "catalog": catalog.version, "turns": trace}
