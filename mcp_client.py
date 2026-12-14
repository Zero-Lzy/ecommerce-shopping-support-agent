"""A synchronous client for the project's local MCP stdio inventory server."""

import json
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Thread

from mcp_stdio import PROTOCOL_VERSION

SERVER = Path(__file__).with_name("mcp_stdio.py")


class MCPError(OSError):
    pass


class StockClient:
    def __init__(self, sold_out=None):
        self.command = [sys.executable, "-B", str(SERVER)]
        if sold_out is not None:
            self.command.extend(["--sold-out", sold_out])
        self.process = None
        self.responses = Queue()

    def __enter__(self):
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True, encoding="utf-8")
        self.reader = Thread(target=self.read_responses, daemon=True)
        self.reader.start()
        try:
            server = self.request("initialize", "initialize", {
                "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                "clientInfo": {"name": "shopping-cli", "version": "1.0.0"},
            })
            if server.get("protocolVersion") != PROTOCOL_VERSION:
                raise MCPError("MCP 协议版本不一致")
            self.send({"method": "notifications/initialized"})
            return self
        except (OSError, ValueError):
            self.__exit__(None, None, None)
            raise

    def read_responses(self):
        try:
            for line in self.process.stdout:
                self.responses.put(line)
        finally:
            self.responses.put(None)

    def __exit__(self, *_):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.reader.join(timeout=2)
        self.process.stdout.close()

    def send(self, message):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def request(self, method, request_id, params):
        self.send({"id": request_id, "method": method, "params": params})
        try:
            line = self.responses.get(timeout=5)
        except Empty as exc:
            raise MCPError("等待 MCP 响应超时") from exc
        if line is None:
            raise MCPError("MCP 进程提前退出")
        try:
            response = json.loads(line)
        except ValueError as exc:
            raise MCPError("MCP 返回无效 JSON") from exc
        if not isinstance(response, dict) or response.get("jsonrpc") != "2.0" or response.get("id") != request_id:
            raise MCPError("MCP 返回的请求 ID 不匹配")
        if "error" in response:
            detail = response["error"]
            raise MCPError(str(detail.get("message", "MCP 调用失败")) if isinstance(detail, dict) else "MCP 调用失败")
        if not isinstance(response.get("result"), dict):
            raise MCPError("MCP 响应缺少有效结果")
        return response["result"]

    def tools(self):
        return self.request("tools/list", "list", {})["tools"]

    def stock(self, call_id, arguments):
        result = self.request("tools/call", call_id, {"name": "get_stock", "arguments": arguments})
        event = result.get("structuredContent")
        if not isinstance(event, dict):
            raise MCPError("MCP 库存响应缺少结构化结果")
        return event
