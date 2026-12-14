"""通过本机已登录的 Codex CLI 运行购物咨询；宿主接收并执行商品工具请求。"""
import argparse
from collections import deque
from datetime import datetime, timezone
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time

from product_tools import Catalog, DEFAULT_CALL_BUDGET, TOOLS, dispatch

EVALS = Path(__file__).resolve().parent / "evals"
MODEL = "gpt-6.2-astra"
INSTRUCTION = ("作为选购客服，用中文直接回复。仅使用 search_products 和 get_stock。"
               "根据已知条件查规格与价格，推荐可购型号前查该型号库存。"
               "当前工具返回优先于商品快照。保留未知条件，不补猜、不代下单。")
CONFIG = {"web_search": "disabled"}


class Session:
    def __init__(self, cwd):
        self.process = subprocess.Popen(["codex", "app-server", "--stdio"], cwd=cwd,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
        self.events = queue.Queue()
        self.pending = deque()
        def read():
            try:
                for line in self.process.stdout:
                    self.events.put(json.loads(line))
            finally:
                self.events.put(None)
        threading.Thread(target=read, daemon=True).start()
        self.number = 0

    def send(self, payload):
        self.process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def next_event(self, deadline):
        try:
            event = self.events.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            raise RuntimeError("模型接口超时")
        if event is None:
            raise RuntimeError("模型接口提前退出")
        return event

    def request(self, method, params):
        self.number += 1
        self.send({"id": self.number, "method": method, "params": params})
        deadline = time.monotonic() + 75
        while True:
            event = self.next_event(deadline)
            if event.get("id") == self.number and "method" not in event:
                if "error" in event:
                    raise RuntimeError(str(event["error"]))
                return event["result"]
            # Some transports emit the first tool request before acknowledging turn/start.
            if method == "turn/start":
                self.pending.append(event)

    def turn(self, thread, prompt, catalog, *, max_calls=DEFAULT_CALL_BUDGET):
        if type(max_calls) is not int or max_calls < 0:
            raise ValueError("工具调用预算须为非负整数")
        self.request("turn/start", {"threadId": thread, "input": [{"type": "text", "text": prompt}]})
        calls, replies = [], []
        deadline = time.monotonic() + 180
        while True:
            event = self.pending.popleft() if self.pending else self.next_event(deadline)
            method, p = event.get("method"), event.get("params", {})
            if method == "item/tool/call":
                if len(calls) >= max_calls:
                    raise RuntimeError("call_budget_exhausted：本轮模型工具请求已达上限")
                call = dispatch(catalog, p["callId"], p["tool"], p["arguments"])
                calls.append(call)
                reply = {k: call[k] for k in ("call_id", "evidence_id", "status", "result")}
                self.send({"id": event["id"], "result": {"success": call["status"] not in
                           ("INVALID_ARGUMENT", "UNKNOWN_TOOL", "TOOL_ERROR"), "contentItems": [
                               {"type": "inputText", "text": json.dumps(reply, ensure_ascii=False)}]}})
            elif "id" in event and method:
                raise RuntimeError(f"出现未允许的服务端请求 {method}")
            elif method == "item/completed":
                item = p["item"]
                if item["type"] == "agentMessage":
                    replies.append(item["text"])
                elif item["type"] not in ("userMessage", "reasoning", "dynamicToolCall"):
                    raise RuntimeError(f"出现非商品工具活动 {item['type']}")
            elif method == "turn/completed":
                if p["turn"]["status"] != "completed" or not replies:
                    raise RuntimeError(str(p["turn"].get("error") or "模型未给出完整回复"))
                return {"input": prompt, "calls": calls, "reply": replies[-1]}

    def close(self):
        self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def experiment(case, sold_out):
    baseline = next(r for r in json.loads((EVALS / "before.json").read_text()) if r["task_id"] == case)
    catalog = Catalog(sold_out=sold_out)
    with tempfile.TemporaryDirectory() as cwd:
        session = Session(cwd)
        try:
            session.request("initialize", {"clientInfo": {"name": "shopping-eval", "version": "1"},
                            "capabilities": {"experimentalApi": True}})
            session.send({"method": "initialized"})
            start = session.request("thread/start", {
                "model": MODEL, "cwd": cwd, "ephemeral": True, "approvalPolicy": "never", "sandbox": "read-only",
                "config": CONFIG, "baseInstructions": "You are a helpful assistant.",
                "developerInstructions": INSTRUCTION, "dynamicTools": [
                    {"type": "function", "name": name, **spec} for name, spec in TOOLS.items()]})
            turns = [session.turn(start["thread"]["id"], t["input"], catalog) for t in baseline["turns"]]
        finally:
            session.close()
    return {"task_id": case, "date": datetime.now(timezone.utc).isoformat(), "model": start["model"],
            "runner": subprocess.check_output(["codex", "--version"], text=True).strip(),
            "instruction": INSTRUCTION, "catalog": catalog.version, "turns": turns}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=("SHOP-01", "SHOP-02"))
    parser.add_argument("--sold-out", choices=["A2"])
    parser.add_argument("--save", type=Path, help="将完整记录保存到新文件，默认打印 JSON")
    args = parser.parse_args()
    try:
        result = json.dumps(experiment(args.case, args.sold_out), ensure_ascii=False, indent=2)
        if args.save:
            with args.save.open("x", encoding="utf-8") as f:
                print(result, file=f)
        else:
            print(result)
    except (OSError, RuntimeError) as exc:
        sys.exit(f"模型运行未完成：{exc}")
