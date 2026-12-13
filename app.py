"""电商选购助手。查询适配与库存、演示咨询、复核工具调用。"""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

import harness_eval
from mcp_client import StockClient
from order_cli import add_order_commands, run_order_command
from order_preview import preview_order
from order_store import DEMO_OWNER, OrderError, OrderStore
from order_writes import OrderWrites
from policy_evidence import DEFAULT_EVIDENCE_CALL_BUDGET, EVIDENCE_STRATEGIES
from product_tools import DEFAULT_CALL_BUDGET, REGISTRY, Catalog, dispatch, run_with_tools, tool_turn
from shopping import DEMOS, run
from support_memory import SupportMemory
from tool_metrics import METRICS_PREFIX, capture_tool_calls

EVALS = Path(__file__).resolve().parent / "evals"


def run_shopping(turns, task_id, sold_out, max_calls, use_mcp):
    if use_mcp:
        with StockClient(sold_out) as server:
            return run_with_tools(turns, task_id, sold_out, max_calls=max_calls, remote_stock=server.stock)
    return run_with_tools(turns, task_id, sold_out, max_calls=max_calls)


def demo(case, sold_out=None, *, max_calls=DEFAULT_CALL_BUDGET, use_mcp=False):
    return run_shopping(DEMOS[case], case, sold_out, max_calls, use_mcp)


def recommend_budget(args):
    if args.budget is not None:
        return args.budget
    if args.preference_db is None:
        raise OrderError("BUDGET_REQUIRED", "请提供 --budget 或 --preference-db。")
    with OrderStore.open(args.preference_db) as store:
        identity = OrderWrites(store, tenant=args.tenant, actor=args.actor)
        record = SupportMemory(store, identity.identity, identity.clock).preference()
    if record["status"] != "ACTIVE":
        raise OrderError("BUDGET_REQUIRED", "当前用户没有有效预算偏好；请提供 --budget。")
    return record["budget_fen"] / 100


def diagnostics():
    results = []
    for case in json.loads((EVALS / "tool-cases.json").read_text(encoding="utf-8")):
        catalog = Catalog(sold_out=case.get("sold_out"))
        if "request" in case:
            call = dispatch(catalog, case["id"], **case["request"])
            calls, outcome = [call], call["status"]
        else:
            turn = tool_turn(catalog, case["facts"], case["id"])
            calls, outcome = turn["calls"], {"action": turn["action"], "eligible": turn["eligible"]}
        wanted = case["expected"]
        grades = {
            "tool_selection": [c["tool"] for c in calls] == wanted["tools"],
            "arguments_valid": (None if any(c["validation"] == "not_checked" for c in calls)
                                else all(c["validation"] == "valid" for c in calls)),
            "business_result": outcome == wanted["outcome"],
        }
        matched = (grades == case["expected_grades"]
                   and [c["validation"] for c in calls] == wanted["validation"]
                   and sum(c["executions"] for c in calls) == wanted["executions"])
        results.append({"id": case["id"], "expected": wanted, "expected_grades": case["expected_grades"],
                        "actual": outcome, "calls": calls, "grades": grades, "matched": matched})
    return results


def print_trace(turns):
    for turn in turns:
        print(f"第 {turn['turn']} 轮  →  {turn['action']}  {turn['reply']}")
        if "state_trace" in turn:
            states = " → ".join(step["state"] for step in turn["state_trace"])
            print(f"  状态流转  {states}  ({turn['stop_reason']})")
        for c in turn.get("calls", []):
            args = json.dumps(c["raw_arguments"], ensure_ascii=False)
            count = "执行次数未知" if c["executions"] is None else f"执行 {c['executions']} 次"
            print(f"  {c['call_id']}  {c['tool']} {args}  →  {c['status']}  {count}")


def compare(full=False):
    before = json.loads((EVALS / "before.json").read_text(encoding="utf-8"))
    grade_rows = json.loads((EVALS / "grades.json").read_text(encoding="utf-8"))
    grades = {r["task_id"]: r["rules"] for r in grade_rows}
    for base in before:
        case = base["task_id"]
        after = json.loads((EVALS / (case.lower() + ".json")).read_text(encoding="utf-8"))
        if [t["input"] for t in base["turns"]] != [t["input"] for t in after["turns"]]:
            raise ValueError(f"{case} 模型输入不一致")
        print(f"\n{case}  |  归档模型 {base['model']} → {after['model']}")
        rules = grades[case]
        passed_before = sum(r["before"] == "通过" for r in rules)
        passed_after = sum(r["after"] == "通过" for r in rules)
        print(f"按原规则逐项复核：{passed_before}/4 → {passed_after}/4")
        baseline = run(DEMOS[case], case)
        current = demo(case)
        for i, (old, new) in enumerate(zip(base["turns"], after["turns"])):
            print(f"\n第 {i+1} 轮  |  Python 对照 {baseline['turns'][i]['action']} → {current['turns'][i]['action']}")
            if full:
                print("接入前（模型原文）", old["reply"])
            for c in new["calls"]:
                print("  ", c["call_id"], c["tool"], c["raw_arguments"], c["status"])
            if full:
                print("接入后（模型原文）", new["reply"])
            else:
                print("回复摘录", new["reply"].splitlines()[0])


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--orchestration", choices=EVIDENCE_STRATEGIES, default="direct", help="条款查询和交接的编排策略")
    cli.add_argument("--evidence-call-budget", type=int, default=DEFAULT_EVIDENCE_CALL_BUDGET,
                     help="每次条款问答由收集和审核共享的查询次数")
    cli.add_argument("--eval-metrics", action="store_true", help=argparse.SUPPRESS)
    cmds = cli.add_subparsers(dest="command", required=True)
    d = cmds.add_parser("demo", help="逐轮执行本地工具和选购规则")
    d.add_argument("case", choices=DEMOS)
    d.add_argument("--sold-out", choices=["A2"], help="本次进程内将 A2 库存置零")
    d.add_argument("--baseline", action="store_true", help="运行无工具规则基线")
    d.add_argument("--json", action="store_true")
    recommend = cmds.add_parser("recommend", help="按自定义预算和手机壳条件查询")
    recommend.add_argument("--budget", type=float, help="本轮预算上限，元")
    recommend.add_argument("--preference-db", help="未给本轮预算时读取当前用户保存的预算")
    recommend.add_argument("--tenant", default=DEMO_OWNER["tenant"], help="本地模拟店铺身份")
    recommend.add_argument("--actor", default=DEMO_OWNER["actor"], help="本地模拟用户身份")
    recommend.add_argument("--width", type=float, help="连壳总宽，毫米")
    recommend.add_argument("--ring", choices=("yes", "no"), help="壳背是否有适配磁吸环")
    for command in (d, recommend):
        command.add_argument("--stock-via-mcp", action="store_true", help="通过 MCP stdio 查询库存")
        command.add_argument("--max-calls", type=int, default=DEFAULT_CALL_BUDGET, help="每轮工具请求预算")
    call = cmds.add_parser("call", help="发送单次原始工具请求")
    call.add_argument("tool")
    call.add_argument("arguments", help="JSON 参数")
    call.add_argument("--via-mcp", action="store_true", help="通过 MCP stdio 调用 get_stock")
    call.add_argument("--version", help="要求的本地工具契约版本")
    cmds.add_parser("tools", help="查看本地注册表及 MCP 暴露范围")
    preview = cmds.add_parser("preview-order", help="根据商品快照生成只读订单预览")
    preview.add_argument("--sku", required=True)
    preview.add_argument("--quantity", type=int, default=1)
    check = cmds.add_parser("evaluate", help="运行固定工具样例或端到端用例")
    check.add_argument("--json", action="store_true")
    check.add_argument("--suite", choices=("tools", "e2e"), default="tools", help="端到端批跑使用 e2e")
    check.add_argument("--case", help="仅运行指定的端到端用例")
    check.add_argument("--repeats", type=int, help="端到端用例的重复次数，默认 3")
    check.add_argument("--probes", action="store_true", help="仅运行三个故障对照用例")
    check.add_argument("--compare-strategies", action="store_true", help="用同一题集对照直接答复与证据复核")
    comparison = cmds.add_parser("compare", help="对照存档的真实模型回复，并现场运行前后两版 Python")
    comparison.add_argument("--full", action="store_true", help="逐轮展开前后模型回复原文")
    add_order_commands(cmds)
    args = cli.parse_args()
    if args.evidence_call_budget < 1:
        cli.error("--evidence-call-budget 必须至少为 1。")
    if args.eval_metrics:
        with capture_tool_calls() as calls:
            try:
                run_cli(args, cli)
            finally:
                print(METRICS_PREFIX + json.dumps(calls), file=sys.stderr)
    else:
        run_cli(args, cli)


def run_cli(args, cli):
    if args.command == "orders":
        result, exit_code = run_order_command(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if exit_code:
            raise SystemExit(exit_code)
        return
    if args.command in ("demo", "recommend") and args.max_calls < 0:
        cli.error("--max-calls 必须为非负整数")
    if args.command == "compare":
        compare(args.full)
        return
    if args.command == "evaluate":
        if args.suite == "e2e":
            try:
                if args.compare_strategies:
                    if args.probes:
                        cli.error("--compare-strategies 使用固定题集，不能和 --probes 同时指定。")
                    report = harness_eval.compare_strategies(repeats=args.repeats, case_id=args.case,
                                                             evidence_call_budget=args.evidence_call_budget)
                    if args.json:
                        print(json.dumps(report, ensure_ascii=False, indent=2))
                    else:
                        harness_eval.print_comparison(report)
                    raise SystemExit(int(any(report["failed_trials"].values())))
                report = harness_eval.evaluate(repeats=args.repeats, case_id=args.case, probes=args.probes,
                                               strategy=args.orchestration, evidence_call_budget=args.evidence_call_budget)
            except ValueError as exc:
                cli.error(str(exc))
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                harness_eval.print_summary(report)
            trials = report["summary"]["trials"]
            raise SystemExit(int(trials["passed"] != trials["total"]))
        if args.case is not None or args.repeats is not None or args.probes or args.compare_strategies:
            cli.error("端到端评测选项适用于 --suite e2e。")
        rows = diagnostics()
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for r in rows:
                print(r["id"], r["grades"], "符合预期" if r["matched"] else "与预期不符")
        if not all(r["matched"] for r in rows):
            raise SystemExit(1)
        return
    if args.command == "demo":
        if args.baseline and (args.sold_out or args.stock_via_mcp):
            cli.error("--sold-out 和 --stock-via-mcp 适用于商品工具模式")
        result = run(DEMOS[args.case], args.case) if args.baseline else demo(args.case, args.sold_out, max_calls=args.max_calls, use_mcp=args.stock_via_mcp)
        if not args.json:
            print_trace(result["turns"])
            return
    elif args.command == "recommend":
        try:
            facts = {"budget_cny": recommend_budget(args)}
        except (OrderError, sqlite3.Error) as exc:
            cli.error(str(exc))
        if args.width is not None:
            facts["width_mm"] = args.width
        if args.ring is not None:
            facts["case_ring"] = args.ring == "yes"
        result = run_shopping([facts], "custom", None, args.max_calls, args.stock_via_mcp)
    elif args.command == "tools":
        result = [{"name": spec.name, "version": spec.version, "permission": spec.permission,
                   "mcp": spec.exposed_via_mcp, "business_statuses": spec.output_statuses, **spec.model_schema()}
                  for spec in REGISTRY.values()]
    elif args.command == "preview-order":
        result = preview_order(Catalog(), args.sku, args.quantity)
    else:
        try:
            arguments = json.loads(args.arguments)
        except json.JSONDecodeError as exc:
            cli.error(f"JSON 语法错误：{exc.msg}")
        if args.via_mcp:
            if args.tool != "get_stock" or args.version is not None:
                cli.error("--via-mcp 只提供 get_stock；工具版本由服务端注册表确定")
            with StockClient() as server:
                result = server.stock("cli-1", arguments)
        else:
            result = dispatch(Catalog(), "cli-1", args.tool, arguments, version=args.version)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except OSError as exc:
        raise SystemExit(str(exc))
