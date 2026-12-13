"""CLI for the SQLite checkout and historical-policy demo."""

from datetime import date, datetime, time, timezone
import sqlite3

from order_store import DEMO_OWNER, OrderError, OrderStore
from order_writes import OrderWrites
from policy_evidence import CONTEXT_BUDGETS, PolicySearch
from policy_eval import evaluate
from product_tools import Catalog
from support_memory import SupportMemory


def add_order_commands(commands):
    orders = commands.add_parser("orders", help="运行 SQLite 订单、断点恢复与售后资格示例")
    orders.add_argument("--db", required=True, help="SQLite 数据库路径")
    orders.add_argument("--tenant", default=DEMO_OWNER["tenant"], help="本地模拟店铺身份")
    orders.add_argument("--actor", default=DEMO_OWNER["actor"], help="本地模拟用户身份")
    orders.add_argument("--demo-date", type=date.fromisoformat, help="固定演示时钟为所选日期 UTC 零点")
    sub = orders.add_subparsers(dest="order_command", required=True)
    sub.add_parser("seed", help="初始化演示订单和政策")
    start = sub.add_parser("start", help="查询库存并保存订单草稿")
    start.add_argument("session")
    start.add_argument("--sku", required=True)
    start.add_argument("--quantity", type=int, default=1)
    for name, help_text in (("resume", "恢复到待确认阶段"), ("status", "查看当前检查点"),
                            ("history", "查看已提交事件")):
        sub.add_parser(name, help=help_text).add_argument("session")
    confirm = sub.add_parser("confirm", help="明确批准并提交本地模拟订单")
    confirm.add_argument("session")
    confirm.add_argument("--expected-version", type=int, required=True)
    confirm.add_argument("--confirm", action="store_true", required=True)
    sub.add_parser("set-policy", help="切换当前演示政策").add_argument("version")
    show = sub.add_parser("show", help="读取订单与购买快照")
    show.add_argument("order_id")
    assess = sub.add_parser("assess", help="按购买时政策检查售后资格")
    assess.add_argument("order_id")
    assess.add_argument("--action", choices=("cancel", "return"), required=True)
    assess.add_argument("--as-of", type=date.fromisoformat, required=True)
    approve = sub.add_parser("approve", help="批准指定操作、金额和对象")
    approve.add_argument("--confirm", action="store_true", required=True)
    execute = sub.add_parser("execute", help="用批准记录与请求键执行模拟下单或退款")
    execute.add_argument("--key", required=True)
    execute.add_argument("--approval", required=True)
    for parser in (approve, execute):
        parser.add_argument("kind", choices=("checkout", "refund"))
        parser.add_argument("target", help="下单传会话 ID，退款传订单 ID")
        parser.add_argument("--amount-fen", type=int, required=True)
        parser.add_argument("--expected-version", type=int, help="下单时必填")
    sub.add_parser("request", help="按请求键查已提交的模拟结果").add_argument("key")
    sub.add_parser("ledger", help="查看订单关联的模拟流水").add_argument("order_id")
    evidence = sub.add_parser("evidence", help="检索条款并输出候选、注入和引用")
    evidence.add_argument("question")
    evidence.add_argument("--sku")
    evidence.add_argument("--order-id")
    evidence.add_argument("--width", type=float, help="待核验的连壳宽度，毫米")
    evidence.add_argument("--ring", choices=("yes", "no"))
    evidence.add_argument("--evidence-budget", type=int, default=CONTEXT_BUDGETS["evidence"])
    sub.add_parser("evidence-eval", help="对照五题的召回、注入和引用结果")

    handoff = sub.add_parser("handoff", help="保存或恢复两阶段售后咨询").add_subparsers(
        dest="handoff_action", required=True)
    open_task = handoff.add_parser("start", help="保存订单和证据 ID，等待下一阶段复核")
    open_task.add_argument("task_id")
    open_task.add_argument("order_id")
    handoff.add_parser("status", help="查看任务及当前偏好").add_argument("task_id")
    review = handoff.add_parser("review", help="恢复交接并复核历史条款与资格")
    review.add_argument("task_id")
    review.add_argument("--expected-version", type=int, required=True)

    preferences = sub.add_parser("preference", help="查看或撤销可跨会话使用的预算偏好").add_subparsers(
        dest="preference_action", required=True)
    preferences.add_parser("get")
    set_budget = preferences.add_parser("set")
    set_budget.add_argument("--budget-fen", type=int, required=True)
    set_budget.add_argument("--ttl-days", type=int, default=30)
    delete_budget = preferences.add_parser("delete")
    for parser in (set_budget, delete_budget):
        parser.add_argument("--expected-version", type=int, required=True)


def run_support_command(args, writes):
    command = args.order_command
    search = PolicySearch(writes.store, writes.identity, strategy=args.orchestration,
                          evidence_call_budget=args.evidence_call_budget)
    if command in ("evidence", "evidence-eval"):
        as_of = writes.clock().date()
        if command == "evidence-eval":
            report = evaluate(search, as_of)
            return report, int(report["scores"]["scoped"]["citation"] != report["total"])
        ring = None if args.ring is None else args.ring == "yes"
        return search.answer(args.question, as_of, sku=args.sku, order_id=args.order_id,
                             width=args.width, ring=ring, evidence_budget=args.evidence_budget), 0

    memory = SupportMemory(writes.store, writes.identity, writes.clock, evidence=search)
    if command == "handoff":
        if args.handoff_action == "start":
            return memory.start(args.task_id, args.order_id), 0
        if args.handoff_action == "review":
            return memory.review(args.task_id, args.expected_version), 0
        return memory.status(args.task_id), 0
    if args.preference_action == "set":
        return memory.set_budget(args.budget_fen, args.expected_version, args.ttl_days), 0
    if args.preference_action == "delete":
        return memory.delete_budget(args.expected_version), 0
    return memory.preference(), 0



def run_order_command(args):
    command = args.order_command
    try:
        with OrderStore.open(args.db, create=command == "seed") as store:
            clock = None
            if args.demo_date is not None:
                def clock():
                    return datetime.combine(args.demo_date, time.min, tzinfo=timezone.utc)

            writes = OrderWrites(store, tenant=args.tenant, actor=args.actor, clock=clock)
            if command == "seed":
                return store.seed(Catalog()), 0
            if command == "start":
                return store.start(args.session, Catalog(), args.sku, args.quantity, owner=writes.identity), 0
            if command in ("resume", "status", "history"):
                state = store.load(args.session)
                writes.check_owner(state["purchase"])
                if command == "resume":
                    return store.resume(args.session), 0
                if command == "history":
                    return store.history(args.session), 0
                return state, 0
            if command == "confirm":
                return writes.confirm_legacy(args.session, args.expected_version), 0
            if command == "set-policy":
                return store.set_policy(args.version), 0
            if command == "approve":
                return writes.approve(args.kind, args.target, args.amount_fen, args.expected_version, args.confirm), 0
            if command == "execute":
                return writes.execute(args.key, args.approval, args.kind, args.target,
                                      args.amount_fen, args.expected_version), 0
            if command == "request":
                return writes.lookup(args.key), 0
            if command == "ledger":
                return writes.ledger(args.order_id), 0
            if command in ("evidence", "evidence-eval", "handoff", "preference"):
                return run_support_command(args, writes)
            order = store.order(args.order_id)
            writes.check_owner(order["purchase"])
            if command == "show":
                return order, 0
            return store.assess(args.order_id, args.action, args.as_of), 0
    except OrderError as exc:
        return {"error": exc.code, "message": str(exc)}, 1
    except sqlite3.Error as exc:
        return {"error": "SQLITE_ERROR", "message": str(exc)}, 1
