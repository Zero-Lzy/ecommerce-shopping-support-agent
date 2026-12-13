"""Verify strategy comparison and the review budget using the real evidence tools."""

from datetime import date
import unittest
from unittest.mock import patch

from harness_eval import compare_strategies
from order_store import DEMO_OWNER, OrderStore
from policy_evidence import PolicySearch
from product_tools import Catalog
from tool_metrics import capture_tool_calls


class OrchestrationTest(unittest.TestCase):
    def test_paired_case_uses_frozen_checks_and_counts_real_queries(self):
        report = compare_strategies(case_id="CURRENT-RETURN", repeats=1)
        direct = report["strategies"]["direct"]
        reviewed = report["strategies"]["review"]
        self.assertEqual(report["failed_trials"], {"direct": 0, "review": 0})
        before, after = (r["trials"][0]["trace"][-1] for r in (direct, reviewed))
        self.assertEqual(before["arguments"], after["arguments"])
        self.assertEqual(before["checks"], after["checks"])
        self.assertEqual(before["db_diff"], after["db_diff"])
        self.assertEqual(before["tool_calls"], ["retrieve_evidence", "get_stock", "search_products"])
        self.assertEqual(after["tool_calls"], ["retrieve_evidence", *before["tool_calls"]])
        self.assertEqual(reviewed["summary"]["review_outcomes"], {"confirmed": 1})

    def test_budget_fallback_keeps_scoped_purchase_evidence_using_one_lookup(self):
        with OrderStore.open(":memory:", create=True) as store:
            store.seed(Catalog())
            store.set_policy("returns-v2")
            search = PolicySearch(store, DEMO_OWNER, strategy="review", evidence_call_budget=1)
            with capture_tool_calls() as calls:
                result = search.answer("退货期限", date(2026, 1, 16), order_id="RETAIL-DELIVERED-V1")
            self.assertEqual(calls, ["retrieve_evidence"])
            self.assertEqual(result["orchestration"]["review"], "fallback")
            self.assertEqual(result["orchestration"]["reason"], "evidence_call_budget_exhausted")
            self.assertEqual(result["citations"], ["order/RETAIL-DELIVERED-V1/returns-v1/return"])
            self.assertIn("30 天", result["reply"])

    def test_review_uses_fresh_scope_if_the_draft_is_no_longer_current(self):
        with OrderStore.open(":memory:", create=True) as store:
            store.seed(Catalog())
            search = PolicySearch(store, DEMO_OWNER, strategy="review")
            collect = search.collect

            def switch_after_collect(*args):
                draft = collect(*args)
                if draft["scope"]["policy_version"] == "returns-v1":
                    store.set_policy("returns-v2")
                return draft

            with patch.object(search, "collect", side_effect=switch_after_collect):
                result = search.answer("退货期限", date(2026, 1, 16))
            self.assertEqual(result["orchestration"]["review"], "corrected")
            self.assertEqual(result["orchestration"]["draft_citations"], ["policy/demo-shop/returns-v1/return"])
            self.assertEqual(result["citations"], ["policy/demo-shop/returns-v2/return"])
            self.assertIn("7 天", result["reply"])
