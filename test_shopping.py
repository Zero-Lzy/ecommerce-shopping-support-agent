import unittest

from shopping import DEMOS, run


class ShoppingTest(unittest.TestCase):
    def test_clarification_then_supported_choice(self):
        first, second = run(DEMOS["SHOP-01"])["turns"]
        self.assertEqual((first["action"], first["eligible"]), ("clarify", []))
        self.assertNotIn("width_mm", first["facts"])
        self.assertEqual(len(first["open_questions"]), 2)
        self.assertEqual((second["action"], second["eligible"]), ("recommend", ["A2"]))
        self.assertEqual(second["facts"]["budget_cny"], 100)

    def test_no_match_has_explanations(self):
        turn, = run(DEMOS["SHOP-02"])["turns"]
        self.assertEqual(turn["action"], "no_match")
        self.assertTrue(all(c["reasons"] for c in turn["checks"]))

    def test_width_endpoints_and_price_order(self):
        for width, expected in [(65, ["A1"]), (75, ["A1", "A2"]), (78, ["A1", "A2"]), (86, ["A2"])]:
            with self.subTest(width=width):
                turn, = run([{"budget_cny": 99, "width_mm": width, "case_ring": False}])["turns"]
                self.assertEqual(turn["eligible"], expected)

    def test_partial_evidence_and_changed_budget(self):
        first, second = run([{"budget_cny": 120, "case_ring": True}, {"budget_cny": 0}])["turns"]
        self.assertEqual(first["eligible"], ["M1"])
        self.assertEqual(first["checks"][-1]["reasons"], ["库存为零"])
        self.assertEqual((second["action"], second["open_questions"]), ("no_match", []))

    def test_reject_bad_inputs(self):
        for update in [{}, {"budget_cny": -1}, {"budget_cny": float("nan")}, {"budget_cny": 100, "width_mm": 0}]:
            with self.subTest(update=update), self.assertRaises(ValueError):
                run([update])
