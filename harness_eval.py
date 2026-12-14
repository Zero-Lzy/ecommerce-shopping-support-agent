"""Repeatable end-to-end evaluation of the offline shopping and order CLI."""

from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from policy_evidence import DEFAULT_EVIDENCE_CALL_BUDGET, EVIDENCE_STRATEGIES
from tool_metrics import METRICS_PREFIX

ROOT = Path(__file__).resolve().parent
SUITE = ROOT / "evals" / "harness-cases.json"
FIXTURES = (SUITE, ROOT / "cases" / "order-scenarios.json", ROOT / "cases" / "shop-v1.jsonl",
            ROOT / "cases" / "support-documents.json")
TABLES = ("settings", "checkout_sessions", "checkout_events", "orders", "order_approvals",
          "order_write_requests", "simulated_ledger", "aftercare_tasks", "shopping_preferences")
JSON_COLUMNS = {"checkpoint", "details", "snapshot", "intent", "result", "review"}


def snapshot(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        present = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        return {
            table: [
                {key: json.loads(value) if key in JSON_COLUMNS and value is not None else value
                 for key, value in dict(row).items()}
                for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")
            ] if table in present else []
            for table in TABLES
        }


def difference(before, after):
    return {table: {"before": before[table], "after": after[table]} for table in TABLES if before[table] != after[table]}


def partial_text(value):
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value


def invoke(args, db, config):
    command = [sys.executable, "-B", "app.py", "--eval-metrics", "--orchestration", config["strategy"],
               "--evidence-call-budget", str(config["evidence_call_budget"]), args[0]]
    if args[0] == "orders":
        command.extend(["--db", str(db), "--demo-date", config["demo_date"]])
    command.extend(args[1:])
    started = perf_counter()
    try:
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=config["timeout_seconds"])
    except subprocess.TimeoutExpired as exc:
        return {"status": "timeout", "reason": f"超过 {exc.timeout} 秒", "duration_ms": (perf_counter() - started) * 1000,
                "stdout": partial_text(exc.stdout),
                "stderr": partial_text(exc.stderr)}
    except OSError as exc:
        return {"status": "error", "reason": str(exc)}
    duration_ms = (perf_counter() - started) * 1000
    lines = result.stderr.splitlines()
    tool_calls = None
    if lines and lines[-1].startswith(METRICS_PREFIX):
        tool_calls = json.loads(lines.pop()[len(METRICS_PREFIX):])
    telemetry = {"tool_calls": tool_calls, "duration_ms": duration_ms, "stderr": "\n".join(lines)}
    try:
        body = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"status": "error", "reason": "命令没有输出有效 JSON", "exit_code": result.returncode,
                "stdout": result.stdout, **telemetry}
    return {"status": "finished", "exit_code": result.returncode, "body": body, **telemetry}


def field(data, path):
    for key in path.split("."):
        try:
            data = data[int(key)] if isinstance(data, list) else data[key]
        except (TypeError, IndexError, KeyError, ValueError):
            raise KeyError(path) from None
    return data


def check_all(specs, step, prior):
    checks = []
    for label, path, operator, expected in specs:
        if operator == "same":
            expected = field(prior, expected)
        try:
            actual = field(step, path)
            exists = True
        except KeyError:
            actual, exists = None, False
        if operator == "contains":
            passed = exists and isinstance(actual, (str, list)) and expected in actual
        elif operator in ("equals", "same"):
            passed = exists and type(actual) is type(expected) and actual == expected
        else:
            raise ValueError(f"未知判据 {operator}")
        checks.append({"label": label, "path": path, "operator": operator, "expected": expected,
                       "actual": actual, "passed": passed, "exists": exists})
    return checks


def trial(case, index, config, *, probe=False):
    with TemporaryDirectory(prefix="shopping-eval-") as scratch:
        db = Path(scratch) / "orders.sqlite3"
        row = {"id": case["id"], "trial": index, "category": case["category"], "source": case["source"],
               "status": "passed", "failure": None, "trace": []}
        if probe:
            row["probe"] = case["probe"]["reason"]
        setup = [("seed", ["orders", "seed"]),
                 ("policy", ["orders", "set-policy", case.get("policy", config["initial_policy"])])]
        for step_id, args in setup:
            result = invoke(args, db, config)
            row["trace"].append({"step": step_id, "arguments": args, **result})
            if result["status"] != "finished" or result["exit_code"] != 0:
                row.update(status="timeout" if result["status"] == "timeout" else "error",
                           failure={"step": step_id, "reason": result.get("reason", "初始化失败"),
                                    "actual": result.get("body")})
                return row

        prior = {}
        step_id = "database_snapshot"
        try:
            beginning = previous = snapshot(db)
            for spec in case["steps"]:
                step_id = spec["id"]
                args = spec["args"]
                if probe and step_id == case["probe"]["step"]:
                    args = case["probe"]["args"]
                args = [str(field(prior, item[1:])) if item.startswith("$") else item for item in args]
                result = invoke(args, db, config)
                step = {"step": step_id, "arguments": args, **result}
                row["trace"].append(step)
                current = snapshot(db)
                step.update(counts={table: len(rows) for table, rows in current.items()},
                            db_diff=difference(previous, current))
                previous = current
                if result["status"] != "finished":
                    row.update(status=result["status"], failure={"step": step_id, "reason": result["reason"]})
                    break
                if args[:2] == ["orders", "evidence"] and isinstance(step["body"], dict) and result["exit_code"] == 0:
                    body = step["body"]
                    step["candidate_ids"] = [item["evidence_id"] for item in body.get("candidates", [])]
                    evidence = body.get("context", {}).get("blocks", {}).get("evidence", {}).get("value", [])
                    step["injected_ids"] = [item["evidence_id"] for item in evidence]
                checks = [["命令退出码", "exit_code", "equals", spec.get("exit_code", 0)], *spec["checks"]]
                step["checks"] = check_all(checks, step, prior)
                prior[step_id] = step
                first = next((check for check in step["checks"] if not check["passed"]), None)
                if first is not None:
                    error = step["body"].get("error") if isinstance(step["body"], dict) else None
                    reason = first["label"] if not error else f"{first['label']}（{error}）"
                    row.update(status="failed", failure={"step": step_id, "reason": reason,
                                                          "observed": first, "error_code": error})
                    break
            row["db_diff"] = difference(beginning, previous)
        except (sqlite3.Error, OSError, KeyError, TypeError, ValueError) as exc:
            row.update(status="error", failure={"step": step_id, "reason": str(exc)})
        return row


def rate(passed, total):
    return {"passed": passed, "total": total, "percent": round(100 * passed / total, 2)}


def summarize(cases, rows, repeats):
    slots = {case["id"]: ["missing"] * repeats for case in cases}
    counts = dict.fromkeys(("passed", "failed", "timeout", "error", "missing"), 0)
    for row in rows:
        case_id, index, status = row["id"], row.get("trial"), row["status"]
        if case_id not in slots or type(index) is not int or not 1 <= index <= repeats:
            raise ValueError(f"试跑不在计划内：{case_id} #{index}")
        if status not in ("passed", "failed", "timeout", "error"):
            raise ValueError(f"未知试跑状态：{status}")
        if slots[case_id][index - 1] != "missing":
            raise ValueError(f"重复的试跑结果：{case_id} #{index}")
        slots[case_id][index - 1] = status
    by_case = []
    for case_id, statuses in slots.items():
        for status in statuses:
            counts[status] += 1
        passed = statuses.count("passed")
        by_case.append({"id": case_id, **rate(passed, repeats), "all_passed": passed == repeats, "statuses": statuses})
    planned = len(cases) * repeats
    return {"trials": rate(counts["passed"], planned),
            "cases_all_passed": rate(sum(row["all_passed"] for row in by_case), len(cases)),
            "statuses": counts, "by_case": by_case}


def configuration(repeats, case_id, probes, evidence_call_budget):
    suite = json.loads(SUITE.read_text(encoding="utf-8"))
    if repeats is not None and repeats < 1:
        raise ValueError("重复次数须为正整数。")
    cases = [case for case in suite["cases"] if (case_id is None or case["id"] == case_id)
             and (not probes or "probe" in case)]
    if not cases:
        raise ValueError("找不到匹配的评测用例。")
    config = {**suite["configuration"], "suite_version": suite["version"],
              "mode": "probes" if probes else "development", "repeats": repeats or suite["configuration"]["repeats"],
              "evidence_call_budget": evidence_call_budget,
              "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
              "fixture_sha256": {str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in FIXTURES}}
    sources = sorted(path for path in ROOT.glob("*.py") if not path.name.startswith("test_"))
    config["source_sha256"] = sha256(b"\x00".join(path.read_bytes() for path in sources)).hexdigest()
    return cases, config


def evaluate(*, repeats=None, case_id=None, probes=False, strategy="direct", evidence_call_budget=DEFAULT_EVIDENCE_CALL_BUDGET):
    cases, config = configuration(repeats, case_id, probes, evidence_call_budget)
    config["strategy"] = strategy
    rows = [trial(case, index, config, probe=probes)
            for case in cases for index in range(1, config["repeats"] + 1)]
    return {"configuration": config, "summary": summarize(cases, rows, config["repeats"]), "trials": rows}


def comparison_metrics(cases, rows, repeats):
    summary = summarize(cases, rows, repeats)
    measured = []
    reviews = Counter()
    failures = Counter()
    for row in rows:
        steps = row["trace"][2:]
        calls = Counter(name for step in steps for name in (step.get("tool_calls") or []))
        duration_ms = round(sum(step.get("duration_ms", 0) for step in steps), 2)
        missing = sum(step.get("tool_calls") is None for step in steps)
        row["metrics"] = {"tool_calls": sum(calls.values()), "tools": dict(calls), "duration_ms": duration_ms,
                          "steps_without_tool_metrics": missing}
        measured.append(calls)
        for step in steps:
            body = step.get("body")
            if isinstance(body, dict) and "orchestration" in body:
                reviews[body["orchestration"]["review"]] += 1
        if row["failure"] is not None:
            failure = row["failure"]
            failures[row["id"], failure["step"], failure["reason"]] += 1
    by_tool = Counter()
    for calls in measured:
        by_tool.update(calls)
    for result in summary["by_case"]:
        result["tool_calls"] = sum(row["metrics"]["tool_calls"] for row in rows if row["id"] == result["id"])
    return {**summary, "tool_calls": sum(by_tool.values()), "tools": dict(by_tool), "review_outcomes": dict(reviews),
            "steps_without_tool_metrics": sum(row["metrics"]["steps_without_tool_metrics"] for row in rows),
            "median_trial_ms": round(median(row["metrics"]["duration_ms"] for row in rows), 2),
            "failure_reasons": [{"id": key[0], "step": key[1], "reason": key[2], "count": count}
                                for key, count in failures.items()]}


def compare_strategies(*, repeats=None, case_id=None, evidence_call_budget=DEFAULT_EVIDENCE_CALL_BUDGET):
    cases, config = configuration(repeats, case_id, False, evidence_call_budget)
    config["mode"] = "strategy_comparison"
    rows = {strategy: [] for strategy in EVIDENCE_STRATEGIES}
    for case_number, case in enumerate(cases):
        for index in range(1, config["repeats"] + 1):
            order = EVIDENCE_STRATEGIES if (case_number + index) % 2 else EVIDENCE_STRATEGIES[::-1]
            for strategy in order:
                rows[strategy].append(trial(case, index, {**config, "strategy": strategy}))
    strategies = {strategy: {"summary": comparison_metrics(cases, trials, config["repeats"]), "trials": trials}
                  for strategy, trials in rows.items()}
    failed_trials = {strategy: entry["summary"]["trials"]["total"] - entry["summary"]["trials"]["passed"]
                     for strategy, entry in strategies.items()}
    return {"configuration": config, "strategies": strategies, "failed_trials": failed_trials}


def print_comparison(report):
    for strategy, result in report["strategies"].items():
        summary = result["summary"]
        trials, cases = summary["trials"], summary["cases_all_passed"]
        print(f"{strategy}  运行 {trials['passed']}/{trials['total']} ({trials['percent']:g}%)"
              f"  用例全过 {cases['passed']}/{cases['total']}  工具调用 {summary['tool_calls']}"
              f"  单次任务中位耗时 {summary['median_trial_ms']:g} ms")
        for row in summary["by_case"]:
            print(f"  {row['id']}  {row['passed']}/{row['total']}  工具调用 {row['tool_calls']}")
        if summary["failure_reasons"]:
            for failure in summary["failure_reasons"]:
                print(f"  {failure['id']} / {failure['step']} / {failure['reason']}  ×{failure['count']}")
        else:
            print("  无失败")


def print_summary(report):
    summary = report["summary"]
    for title, key in (("单次运行", "trials"), ("全部重复通过的用例", "cases_all_passed")):
        row = summary[key]
        print(f"{title}  {row['passed']}/{row['total']} ({row['percent']:g}%)")
    counts = summary["statuses"]
    print(f"未通过 {counts['failed']}，超时 {counts['timeout']}，执行错误 {counts['error']}，漏跑 {counts['missing']}")
    for row in summary["by_case"]:
        print(f"  {row['id']}  {row['passed']}/{row['total']}")
    for row in report["trials"]:
        failure = row["failure"]
        if failure is None:
            continue
        detail = failure.get("observed")
        suffix = ""
        if detail is not None:
            expected = json.dumps(detail["expected"], ensure_ascii=False)
            actual = json.dumps(detail["actual"], ensure_ascii=False) if detail["exists"] else "字段缺失"
            suffix = f" | 预期 {expected}，实际 {actual}"
        print(f"  {row['id']} #{row['trial']} [{row['status']}] {failure['step']} / {failure['reason']}{suffix}")
