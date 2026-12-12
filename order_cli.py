"""CLI for the SQLite checkout and historical-policy demo."""

from datetime import date
import sqlite3

from order_store import OrderError, OrderStore
from product_tools import Catalog


def add_order_commands(commands):
    orders = commands.add_parser("orders", help="运行 SQLite 订单、断点恢复与售后资格示例")
    orders.add_argument("--db", required=True, help="SQLite 数据库路径")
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


def run_order_command(args):
    command = args.order_command
    try:
        with OrderStore.open(args.db, create=command == "seed") as store:
            if command == "seed":
                return store.seed(Catalog()), 0
            if command == "start":
                return store.start(args.session, Catalog(), args.sku, args.quantity), 0
            if command == "resume":
                return store.resume(args.session), 0
            if command == "status":
                return store.load(args.session), 0
            if command == "history":
                return store.history(args.session), 0
            if command == "confirm":
                return store.confirm(args.session, args.expected_version, args.confirm), 0
            if command == "set-policy":
                return store.set_policy(args.version), 0
            if command == "show":
                return store.order(args.order_id), 0
            return store.assess(args.order_id, args.action, args.as_of), 0
    except OrderError as exc:
        return {"error": exc.code, "message": str(exc)}, 1
    except sqlite3.Error as exc:
        return {"error": "SQLITE_ERROR", "message": str(exc)}, 1
