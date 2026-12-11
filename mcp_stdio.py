"""A minimal MCP stdio server for a single read-only inventory tool."""

import argparse
import json
import sys

from product_tools import Catalog, REGISTRY, dispatch

PROTOCOL_VERSION = "2025-11-25"
EXPOSED = {name: spec for name, spec in REGISTRY.items()
           if spec.permission == "read" and spec.exposed_via_mcp}
ERROR_STATUSES = ("INVALID_ARGUMENT", "TOOL_ERROR", "UNSUPPORTED_TOOL_VERSION")


def tool_schema(spec):
    return {
        "name": spec.name,
        **spec.model_schema(),
        "annotations": {"readOnlyHint": True},
        "outputSchema": {
            "type": "object",
            "required": ["status", "result", "validation", "executions"],
            "properties": {
                "status": {"type": "string", "enum": [*spec.output_statuses, *ERROR_STATUSES]},
                "result": {"type": ["object", "null"]},
                "validation": {"type": "string"},
                "executions": {"type": "integer", "minimum": 0},
            },
        },
    }


class StdioServer:
    def __init__(self, catalog):
        self.catalog = catalog
        self.phase = "new"

    def receive(self, message):
        def error(code, description, request_id=None):
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": description}}

        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            return error(-32600, "Invalid Request")
        method = message["method"]
        if "id" not in message:
            if method == "notifications/initialized" and self.phase == "negotiated":
                self.phase = "ready"
            return None

        rid, params = message["id"], message.get("params", {})
        if type(rid) not in (int, str):
            return error(-32600, "Invalid Request")
        if not isinstance(params, dict):
            return error(-32602, "Invalid params", rid)
        if method == "ping":
            result = {}
        elif method == "initialize":
            if self.phase != "new":
                return error(-32600, "Already initialized", rid)
            if (not isinstance(params.get("protocolVersion"), str)
                    or not isinstance(params.get("capabilities"), dict)
                    or not isinstance(params.get("clientInfo"), dict)):
                return error(-32602, "Invalid initialization parameters", rid)
            self.phase = "negotiated"
            result = {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "shopping-tools", "version": "1.0.0"}}
        elif self.phase != "ready":
            return error(-32000, "Server not initialized", rid)
        elif method == "tools/list":
            result = {"tools": [tool_schema(spec) for spec in EXPOSED.values()]}
        elif method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in EXPOSED:
                return error(-32602, "Unknown tool", rid)
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                return error(-32602, "arguments must be an object", rid)
            event = dispatch(self.catalog, f"mcp-{rid}", name, arguments)
            result = {
                "structuredContent": event,
                "content": [{"type": "text", "text": json.dumps(event, ensure_ascii=False)}],
                "isError": event["status"] in ERROR_STATUSES,
            }
        else:
            return error(-32601, "Method not found", rid)
        return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve(incoming, outgoing, catalog):
    server = StdioServer(catalog)
    for line in incoming:
        try:
            message = json.loads(line)
        except ValueError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            response = server.receive(message)
        if response is not None:
            print(json.dumps(response, ensure_ascii=True), file=outgoing, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sold-out", choices=["A2"], help="使用指定商品库存置零的模拟快照")
    args = parser.parse_args()
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    serve(sys.stdin, sys.stdout, Catalog(sold_out=args.sold_out))
