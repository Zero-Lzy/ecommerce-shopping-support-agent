import json
import unittest
from unittest.mock import patch

from product_tools import Catalog, dispatch, tool_turn
from shopping import DEMOS, run
from app import EVALS, demo, diagnostics


class ProductToolsTest(unittest.TestCase):
    def setUp(self):
        self.catalog = Catalog()

    def test_invalid_calls_do_not_reach_product_backend(self):
        invalid = [None, [], {}, {"budget_cny": True}, {"budget_cny": -1},
                   {"budget_cny": 100, "width_mm": "82"}, {"budget_cny": 100, "width_mm": 0},
                   {"budget_cny": float("inf")}, {"budget_cny": 100, "case_ring": 0},
                   {"budget_cny": 100, "extra": None}]
        with patch.object(self.catalog, "search_products") as backend:
            for args in invalid:
                with self.subTest(args=args):
                    event = dispatch(self.catalog, "test", "search_products", args)
                    self.assertEqual((event["status"], event["executions"]), ("INVALID_ARGUMENT", 0))
                    self.assertEqual(event["raw_arguments"], args)
            backend.assert_not_called()

    def test_strict_sku_and_unknown_tool(self):
        with patch.object(self.catalog, "get_stock") as backend:
            for args in [{}, {"sku": " A2"}, {"sku": 2}, {"sku": ""}, {"sku": "A2", "stock": 0}]:
                self.assertEqual(dispatch(self.catalog, "1", "get_stock", args)["status"], "INVALID_ARGUMENT")
            backend.assert_not_called()
        self.assertEqual(dispatch(self.catalog, "2", "set_stock", {})["executions"], 0)

    def test_not_found_zero_and_failure_are_distinct(self):
        for sku, expected in [("X9", "NOT_FOUND"), ("M2", "OUT_OF_STOCK"), ("A2", "OK")]:
            result = dispatch(self.catalog, "one", "get_stock", {"sku": sku})
            self.assertEqual((result["status"], result["executions"]), (expected, 1))
        with patch.object(self.catalog, "get_stock", side_effect=OSError):
            turn = tool_turn(self.catalog, {"budget_cny": 100, "width_mm": 82, "case_ring": False}, "failure")
            self.assertEqual(turn["calls"][-1]["status"], "TOOL_ERROR")
            self.assertEqual((turn["action"], turn["eligible"]), ("unavailable", []))

    def test_zero_budget_is_valid_and_unknown_width_stays_unknown(self):
        first = tool_turn(self.catalog, {"budget_cny": 0}, "zero")
        self.assertEqual([c["status"] for c in first["calls"]], ["NOT_FOUND"])
        first, second = demo("SHOP-01")["turns"]
        self.assertEqual((first["action"], first["eligible"]), ("clarify", []))
        self.assertNotIn("width_mm", first["calls"][0]["raw_arguments"])
        self.assertEqual([c["tool"] for c in second["calls"]], ["search_products", "get_stock"])
        self.assertEqual(second["calls"][1]["raw_arguments"], {"sku": "A2"})

    def test_same_inputs_before_after_and_isolated_inventory_change(self):
        for case, facts in DEMOS.items():
            before = run(facts, case)["turns"]
            after = demo(case)["turns"]
            for old, new in zip(before, after):
                for key in ("input", "facts", "action", "eligible"):
                    self.assertEqual(old[key], new[key])
        self.assertEqual(demo("SHOP-01", "A2")["turns"][-1]["eligible"], [])
        self.assertEqual(demo("SHOP-01")["turns"][-1]["eligible"], ["A2"])

    def test_diagnostic_fixtures_match_expected_results(self):
        rows = diagnostics()
        self.assertTrue(rows)
        for row in rows:
            with self.subTest(case=row["id"]):
                self.assertTrue(row["matched"])

    def test_model_archive_inputs_ids_and_backend_results(self):
        baselines = {r["task_id"]: r for r in json.loads((EVALS / "before.json").read_text())}
        for filename, sold_out in [("shop-01.json", None), ("shop-02.json", None), ("shop-01-zero.json", "A2")]:
            archive = json.loads((EVALS / filename).read_text())
            old = baselines[archive["task_id"]]
            self.assertEqual([t["input"] for t in old["turns"]], [t["input"] for t in archive["turns"]])
            catalog = Catalog(sold_out=sold_out)
            ids = set()
            for turn in archive["turns"]:
                self.assertTrue(turn["reply"].strip() and turn["calls"])
                for event in turn["calls"]:
                    call_id = event["call_id"]
                    self.assertNotIn(call_id, ids)
                    ids.add(call_id)
                    self.assertEqual(event, dispatch(catalog, call_id, event["tool"], event["raw_arguments"]))


class ModelAdapterTest(unittest.TestCase):
    def test_early_tool_request_is_executed_and_returns_to_its_own_id(self):
        from collections import deque
        from model_session import Session

        session = Session.__new__(Session)
        session.number = 0
        session.pending = deque()
        events = [
            {"method": "item/tool/call", "id": 41, "params": {
                "callId": "model-call-7", "tool": "get_stock", "arguments": {"sku": "A2"}}},
            {"id": 1, "result": {}},
            {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "有货 3 件。"}}},
            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
        ]
        with patch.object(session, "send") as send, patch.object(session, "next_event", side_effect=events):
            turn = session.turn("thread", "查 A2", Catalog())
        self.assertEqual(turn["reply"], "有货 3 件。")
        response = send.call_args.args[0]
        self.assertEqual(response["id"], 41)
        payload = json.loads(response["result"]["contentItems"][0]["text"])
        self.assertEqual((payload["call_id"], payload["result"]["stock"]), ("model-call-7", 3))
        self.assertEqual(payload["call_id"], turn["calls"][0]["call_id"])
