from collections import deque
import unittest
from unittest.mock import Mock, patch

from agent_loop import run_loop
from model_session import Session
from product_tools import Catalog, run_with_tools, tool_turn
from shopping import DEMOS


class ShoppingLoopTest(unittest.TestCase):
    def test_incomplete_request_returns_control_and_can_resume(self):
        turns = DEMOS["SHOP-01"]
        pending, = run_with_tools(turns[:1], "SHOP-01")["turns"]
        self.assertEqual((pending["state"], pending["stop_reason"]), ("WAITING_FOR_USER", "missing_information"))
        self.assertEqual(pending["eligible"], [])
        self.assertEqual(len(pending["open_questions"]), 2)
        self.assertNotIn("width_mm", pending["facts"])

        first, second = run_with_tools(turns, "SHOP-01")["turns"]
        self.assertEqual(first, pending)
        self.assertEqual(second["state_trace"][0]["state"], "RESUMED")
        self.assertEqual(second["facts"], {"budget_cny": 100, "width_mm": 82, "case_ring": False})
        self.assertEqual((second["state"], second["stop_reason"]), ("COMPLETED", "recommendation_ready"))
        self.assertEqual(second["eligible"], ["A2"])
        self.assertEqual(second["calls"][-1]["result"], {"sku": "A2", "stock": 3})

    def test_no_match_exits_after_product_lookup(self):
        catalog = Catalog()
        with patch.object(catalog, "get_stock") as stock:
            turn = tool_turn(catalog, DEMOS["SHOP-02"][0], "SHOP-02")
        self.assertEqual((turn["state"], turn["stop_reason"]), ("COMPLETED", "no_match"))
        self.assertEqual(turn["eligible"], [])
        self.assertEqual([call["status"] for call in turn["calls"]], ["NOT_FOUND"])
        stock.assert_not_called()

    def test_budget_stops_before_dispatch_and_accepts_exact_fit(self):
        facts = {**DEMOS["SHOP-01"][0], **DEMOS["SHOP-01"][1]}
        catalog = Catalog()
        with patch.object(catalog, "get_stock") as stock:
            turn = tool_turn(catalog, facts, "budget", max_calls=1)
        stock.assert_not_called()
        self.assertEqual((turn["state"], turn["stop_reason"]), ("STOPPED", "call_budget_exhausted"))
        self.assertEqual(len(turn["calls"]), 1)
        self.assertEqual(turn["state_trace"][-1]["remaining_calls"], 0)
        self.assertEqual(tool_turn(catalog, facts, "exact", max_calls=2)["eligible"], ["A2"])

    def test_same_request_with_identical_observations_stops_before_fourth_execution(self):
        def repetitive():
            while True:
                yield "CHECK_STOCK", "get_stock", {"sku": "A2"}

        execute = Mock(side_effect=lambda tool, args, n: {
            "call_id": str(n), "status": "OK", "result": {"sku": "A2", "stock": 3},
        })
        turn = run_loop(repetitive(), execute, max_calls=8)
        self.assertEqual(turn["stop_reason"], "repeated_no_progress")
        self.assertEqual(execute.call_count, 3)

    def test_model_adapter_stops_before_dispatch_after_its_budget(self):
        session = Mock(spec=Session)
        request = {"method": "item/tool/call", "id": 1, "params": {
            "callId": "stock", "tool": "get_stock", "arguments": {"sku": "A2"}}}
        session.pending = deque([request, request])
        with self.assertRaisesRegex(RuntimeError, "call_budget_exhausted"):
            Session.turn(session, "thread", "库存", Catalog(), max_calls=1)
        self.assertEqual(session.send.call_count, 1)
        self.assertTrue(session.send.call_args.args[0]["result"]["success"])

    def test_new_observation_allows_same_request_to_progress(self):
        def four_observations():
            for _ in range(4):
                yield "CHECK_STOCK", "get_stock", {"sku": "A2"}
            return {"action": "recommend", "eligible": ["A2"]}

        execute = Mock(side_effect=lambda tool, args, n: {
            "call_id": str(n), "status": "OK", "result": {"sku": "A2", "stock": n},
        })
        turn = run_loop(four_observations(), execute, max_calls=8)
        self.assertEqual(turn["stop_reason"], "recommendation_ready")
        self.assertEqual(execute.call_count, 4)
