import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from app import demo
from mcp_client import MCPError, StockClient
from mcp_stdio import PROTOCOL_VERSION, StdioServer
from order_preview import preview_order
from product_tools import Catalog, REGISTRY, dispatch, tool_turn

APP = Path(__file__).with_name("app.py").resolve()
BUSINESS_FIELDS = ("tool", "raw_arguments", "status", "result", "validation", "executions")


def business_result(event):
    return {name: event[name] for name in BUSINESS_FIELDS}


class MCPToolsTest(unittest.TestCase):
    def test_registry_and_discovery_only_expose_read_only_stock(self):
        self.assertEqual(set(REGISTRY), {"search_products", "get_stock"})
        self.assertTrue(all(tool.permission == "read" for tool in REGISTRY.values()))
        with StockClient() as client:
            tools = client.tools()
            self.assertEqual([tool["name"] for tool in tools], ["get_stock"])
            self.assertEqual(tools[0]["inputSchema"], REGISTRY["get_stock"].input_schema)
            self.assertTrue(tools[0]["annotations"]["readOnlyHint"])
            for name in ("search_products", "preview_order", "create_order"):
                with self.subTest(name=name), self.assertRaisesRegex(MCPError, "Unknown tool"):
                    client.request("tools/call", name, {"name": name})

    def test_protocol_initialization_and_version_negotiation(self):
        server = StdioServer(Catalog())
        request = {"jsonrpc": "2.0", "id": 1}
        self.assertEqual(server.receive({**request, "method": "tools/list"})["error"]["code"], -32000)
        response = server.receive({**request, "method": "initialize", "params": {
            "protocolVersion": "unsupported", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1.0.0"},
        }})
        self.assertEqual(response["result"]["protocolVersion"], PROTOCOL_VERSION)
        self.assertEqual(server.receive({**request, "method": "tools/list"})["error"]["code"], -32000)
        self.assertIsNone(server.receive({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(server.receive({**request, "method": "tools/list"})["result"]["tools"][0]["name"], "get_stock")

    def test_local_and_stdio_business_contract(self):
        catalog = Catalog()
        cases = [
            ({"sku": "A2"}, "OK", 1, {"sku": "A2", "stock": 3}),
            ({"sku": "X9"}, "NOT_FOUND", 1, {"sku": "X9"}),
            ({"sku": "M2"}, "OUT_OF_STOCK", 1, {"sku": "M2", "stock": 0}),
            ({}, "INVALID_ARGUMENT", 0, None),
            ({"sku": 82}, "INVALID_ARGUMENT", 0, None),
        ]
        with StockClient() as client:
            for i, (args, status, count, expected) in enumerate(cases):
                with self.subTest(args=args):
                    local = dispatch(catalog, f"local-{i}", "get_stock", args)
                    reply = client.request("tools/call", i, {"name": "get_stock", "arguments": args})
                    remote = reply["structuredContent"]
                    self.assertEqual(business_result(local), business_result(remote))
                    self.assertEqual((remote["status"], remote["executions"]), (status, count))
                    if expected is not None:
                        self.assertEqual(remote["result"], expected)
                    self.assertEqual(remote["call_id"], f"mcp-{i}")
                    self.assertEqual(json.loads(reply["content"][0]["text"]), remote)
                    self.assertEqual(reply["isError"], status == "INVALID_ARGUMENT")

    def test_unregistered_tool_version_never_dispatches(self):
        catalog = Catalog()
        with patch.object(catalog, "get_stock") as backend:
            result = dispatch(catalog, "test-1", "get_stock", {"sku": "A2"}, version="2.0.0")
            backend.assert_not_called()
        self.assertEqual(result["status"], "UNSUPPORTED_TOOL_VERSION")
        self.assertEqual(result["executions"], 0)

    def test_agent_loop_keeps_outcome_with_mcp_transport(self):
        for case, sold_out in [("SHOP-01", None), ("SHOP-01", "A2"), ("SHOP-02", None)]:
            with self.subTest(case=case, sold_out=sold_out):
                local = demo(case, sold_out)["turns"]
                remote = demo(case, sold_out, use_mcp=True)["turns"]
                self.assertEqual(len(local), len(remote))
                for before, after in zip(local, remote):
                    for key in ("state", "stop_reason", "eligible", "reply"):
                        self.assertEqual(before[key], after[key])
                    self.assertEqual([business_result(e) for e in before["calls"]],
                                     [business_result(e) for e in after["calls"]])
                    for event in after["calls"]:
                        self.assertEqual(event["call_id"].startswith("mcp-"), event["tool"] == "get_stock")

    def test_remote_observation_must_identify_the_requested_stock(self):
        facts = {"budget_cny": 100, "width_mm": 82, "case_ring": False}
        catalog = Catalog()
        def observation(call_id, args):
            return dispatch(catalog, call_id, "get_stock", args)
        for patch_event in ({"result": {"sku": "A1", "stock": 3}}, {"result": {"sku": "A2", "stock": 0}},
                            {"result": {"sku": "A2", "stock": True}}, {"call_id": "other"},
                            {"status": "OUT_OF_STOCK"}, {"tool": "search_products"}, {"result": None}):
            def remote(call_id, args):
                return {**observation(call_id, args), **patch_event}
            with self.subTest(patch_event=patch_event):
                result = tool_turn(catalog, facts, "test", remote_stock=remote)
                self.assertEqual((result["stop_reason"], result["eligible"]), ("tool_error", []))
                self.assertEqual(result["calls"][-1]["status"], "TOOL_ERROR")

    def test_bad_rpc_result_becomes_transport_error(self):
        client = StockClient()
        with patch.object(client, "send"):
            client.responses.put('{"jsonrpc":"2.0","id":"x"}')
            with self.assertRaises(MCPError):
                client.request("tools/call", "x", {})
        with patch.object(client, "request", return_value={}):
            with self.assertRaises(MCPError):
                client.stock("x", {"sku": "A2"})

    def test_mcp_transport_counts_remote_inventory_once(self):
        from tool_metrics import capture_tool_calls
        with StockClient() as client, capture_tool_calls() as calls:
            tool_turn(Catalog(), {"budget_cny": 100, "width_mm": 82, "case_ring": False},
                      "metrics", remote_stock=client.stock)
        self.assertEqual(calls, ["search_products", "get_stock"])

    def test_stock_transport_failure_does_not_fall_back_or_recommend(self):
        def stopped(*_):
            raise MCPError("closed")

        catalog = Catalog()
        with patch.object(catalog, "get_stock") as local:
            turn = tool_turn(catalog, {"budget_cny": 100, "width_mm": 82, "case_ring": False},
                             "failure", remote_stock=stopped)
            local.assert_not_called()
        self.assertEqual((turn["stop_reason"], turn["eligible"]), ("tool_error", []))
        self.assertIsNone(turn["calls"][-1]["executions"])


class PreviewTest(unittest.TestCase):
    def test_preview_cli_leaves_seeded_order_database_and_inventory_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "orders.sqlite3"
            with sqlite3.connect(db) as connection:
                connection.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, sku TEXT, quantity INTEGER)")
                connection.execute("INSERT INTO orders VALUES (1, 'A1', 1)")
                before = connection.execute("SELECT * FROM orders").fetchall()
            before_bytes = db.read_bytes()

            command = [sys.executable, "-B", str(APP), "preview-order", "--sku", "A2", "--quantity", "2"]
            for _ in range(2):
                result = json.loads(subprocess.check_output(command, cwd=tmp, text=True))
                self.assertEqual((result["status"], result["preview"]["state"]), ("OK", "PREVIEW"))
                self.assertEqual(result["preview"]["total_cny"], 198)
                self.assertEqual(result["stock_check"]["result"]["stock"], 3)
                self.assertNotIn("order_id", result["preview"])

            with sqlite3.connect(db) as connection:
                self.assertEqual(connection.execute("SELECT * FROM orders").fetchall(), before)
            self.assertEqual(db.read_bytes(), before_bytes)
            self.assertEqual(list(Path(tmp).iterdir()), [db])

    def test_preview_is_read_only_on_success_and_rejection(self):
        catalog = Catalog()
        with patch("sqlite3.connect", side_effect=AssertionError("preview opened an order database")):
            self.assertEqual(preview_order(catalog, "A2", 1)["status"], "OK")
            self.assertEqual(preview_order(catalog, "A2", 4)["status"], "INSUFFICIENT_STOCK")
            self.assertEqual(preview_order(catalog, "M2", 1)["status"], "OUT_OF_STOCK")
            self.assertEqual(preview_order(catalog, "X9", 1)["status"], "NOT_FOUND")
            self.assertEqual(preview_order(catalog, "A2", 0)["status"], "INVALID_ARGUMENT")
        self.assertEqual(catalog.inventory["A2"], 3)
