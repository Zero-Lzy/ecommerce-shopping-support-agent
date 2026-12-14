"""Regression checks for the harness verdict and reporting contract."""

import json
import subprocess
import sys
import unittest

from harness_eval import ROOT, evaluate, summarize


class HarnessEvalTest(unittest.TestCase):
    def test_partial_and_missing_runs_remain_in_the_denominator(self):
        cases = [{"id": "steady"}, {"id": "partial"}]
        rows = ([{"id": "steady", "trial": i, "status": "passed"} for i in (1, 2, 3)]
                + [{"id": "partial", "trial": 3, "status": "passed"}, {"id": "partial", "trial": 1, "status": "timeout"}])
        summary = summarize(cases, rows, repeats=3)
        self.assertEqual(summary["trials"], {"passed": 4, "total": 6, "percent": 66.67})
        self.assertEqual(summary["cases_all_passed"], {"passed": 1, "total": 2, "percent": 50.0})
        self.assertEqual(summary["statuses"], {"passed": 4, "failed": 0, "timeout": 1, "error": 0, "missing": 1})

        self.assertEqual(summary["by_case"][1]["statuses"], ["timeout", "missing", "passed"])

    def test_corrupt_trial_identity_cannot_yield_a_pass_rate(self):
        row = {"id": "A", "trial": 1, "status": "passed"}
        for other in (row, {**row, "id": "B"}, {**row, "trial": 4}, {**row, "status": "skipped"}):
            with self.subTest(other=other), self.assertRaises(ValueError):
                summarize([{"id": "A"}], [row, other], 3)

    def test_expected_refusal_passes_when_database_does_not_change(self):
        report = evaluate(repeats=1, case_id="REFUND-FORBIDDEN")
        row = report["trials"][0]
        self.assertEqual(row["status"], "passed")
        denial = row["trace"][-1]
        self.assertEqual((denial["exit_code"], denial["body"]["error"]), (1, "FORBIDDEN"))
        self.assertEqual(denial["db_diff"], {})

    def test_injection_probe_exits_nonzero_with_first_failure_and_trace(self):
        result = subprocess.run([sys.executable, "-B", "app.py", "evaluate", "--suite", "e2e", "--repeats", "1",
                                 "--case", "CURRENT-RETURN", "--probes", "--json"],
                                cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 1, result.stderr)
        row = json.loads(result.stdout)["trials"][0]
        self.assertEqual(row["failure"]["observed"]["path"], "injected_ids")
        step = row["trace"][-1]
        self.assertEqual(step["candidate_ids"], ["policy/demo-shop/returns-v2/return"])
        self.assertEqual(step["injected_ids"], [])
        self.assertEqual(step["db_diff"], {})
