from datetime import date
import unittest

from order_store import DEMO_OWNER, OrderError, OrderStore
from policy_evidence import PolicySearch
from policy_eval import evaluate
from product_tools import Catalog

DAY = date(2026, 1, 16)


class PolicyEvidenceTest(unittest.TestCase):
    def setUp(self):
        context = OrderStore.open(":memory:", create=True)
        self.store = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.catalog = Catalog()
        self.store.seed(self.catalog)
        self.store.set_policy("returns-v2")
        self.search = PolicySearch(self.store, DEMO_OWNER)

    def test_same_five_questions_distinguish_recall_from_injection_and_citation(self):
        report = evaluate(self.search, DAY)
        self.assertEqual(report["total"], 5)
        self.assertEqual(report["scores"]["unfiltered"], {"recall": 5, "injection": 3, "citation": 3})
        self.assertEqual(report["scores"]["scoped"], {"recall": 5, "injection": 5, "citation": 5})
        before, after = report["cases"][0]["unfiltered"], report["cases"][0]["scoped"]
        self.assertEqual(before["first_failure"], "injection")
        self.assertIn("30 天", before["reply"])
        self.assertIn("7 天", after["reply"])
        self.assertIn("30 天", report["cases"][1]["scoped"]["reply"])

    def test_uncovered_delivery_and_exchange_questions_have_no_return_citation(self):
        for question in ("发货要几天？", "可以换货吗？"):
            with self.subTest(question=question):
                answer = self.search.answer(question, DAY)
                self.assertEqual(answer["candidates"], [])
                self.assertEqual(answer["citations"], [])
                self.assertIn("没有可引用", answer["reply"])

    def test_expired_document_and_other_tenant_are_filtered_before_scoring(self):
        expired = "copy/demo-shop/A2/promo/returns"
        return_question = "A2 退货期限是多少？"
        previous = self.search.answer(return_question, date(2026, 1, 7), sku="A2", evidence_budget=1024)
        today = self.search.answer(return_question, date(2026, 1, 8), sku="A2")
        self.assertIn(expired, {doc["evidence_id"] for doc in previous["candidates"]})
        self.assertIn({"evidence_id": expired, "reason": "effective_date"}, today["excluded"])
        self.assertNotIn(expired, {doc["evidence_id"] for doc in today["candidates"]})
        # An order lookup uses the purchase snapshot even during that promotion.
        historic = self.search.answer(return_question, date(2026, 1, 7), order_id="RETAIL-DELIVERED-V1")
        self.assertEqual(historic["citations"], ["order/RETAIL-DELIVERED-V1/returns-v1/return"])
        wrong_sku = self.search.answer("如何安装？", DAY, sku="M1")
        self.assertEqual(wrong_sku["citations"], [])
        own = self.search.answer("如何安装？", DAY, sku="A2")
        other = PolicySearch(self.store, {"tenant": "other-shop", "actor": "alice"})
        theirs = other.answer("如何安装？", DAY, sku="A2")
        self.assertEqual(own["citations"], ["manual/demo-shop/A2/rev1/mount"])
        self.assertEqual(theirs["citations"], ["manual/other-shop/A2/rev1/mount"])
        self.assertIsNone(theirs["scope"]["policy_version"])
        self.assertIsNone(theirs["structured"])
        self.assertTrue(all(doc["tenant"] == "demo-shop" for doc in own["candidates"]))
        with self.assertRaises(OrderError) as raised:
            other.answer(return_question, DAY, order_id="RETAIL-DELIVERED-V1")
        self.assertEqual(raised.exception.code, "FORBIDDEN")

    def test_context_budget_keeps_recall_but_clears_citations_and_logs_clipping(self):
        result = self.search.answer("退货期限是多少？", DAY, evidence_budget=0)
        self.assertTrue(result["candidates"])
        block = result["context"]["blocks"]["evidence"]
        self.assertEqual(block["value"], [])
        self.assertEqual(block["cut"], [{"evidence_id": "policy/demo-shop/returns-v2/return", "reason": "evidence_budget"}])
        self.assertEqual(result["citations"], [])

    def test_structured_tools_can_disagree_with_a_manual_match(self):
        result = self.search.answer("A2 怎么安装？", DAY, sku="A2", width=88, catalog=Catalog(sold_out="A2"))
        self.assertEqual(result["citations"], ["manual/demo-shop/A2/rev1/mount"])
        self.assertEqual(result["structured"]["product"]["status"], "excluded")
        self.assertEqual(result["structured"]["stock"]["status"], "OUT_OF_STOCK")
        self.assertEqual(result["structured"]["product"]["price_cny"], 99)
