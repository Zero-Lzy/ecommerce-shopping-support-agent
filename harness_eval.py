"""Repeatable end-to-end evaluation of the offline shopping and order CLI."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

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
    command = [sys.executable, "-B", "app.py", *args]
    if args[0] == "orders":
        command[4:4] = ["--db", str(db), "--demo-date", config["demo_date"]]
    try:
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=config["timeout_seconds"])
    except subprocess.TimeoutExpired as exc:
        return {"status": "timeout", "reason": f"超过 {exc.timeout} 秒", "stdout": partial_text(exc.stdout),
                "stderr": partial_text(exc.stderr)}
    except OSError as exc:
        return {"status": "error", "reason": str(exc)}
    try:
        body = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"status": "error", "reason": "命令没有输出有效 JSON", "exit_code": result.returncode,
                "stdout": result.stdout, "stderr": result.stderr}
    return {"status": "finished", "exit_code": result.returncode, "body": body, "stderr": result.stderr}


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
    by_case = []
    for case in cases:
        statuses = [row["status"] for row in rows if row["id"] == case["id"]]
        by_case.append({"id": case["id"], **rate(statuses.count("passed"), repeats),
                        "all_passed": statuses.count("passed") == repeats, "statuses": statuses})
    planned = len(cases) * repeats
    counts = {status: sum(row["status"] == status for row in rows)
              for status in ("passed", "failed", "timeout", "error")}
    counts["missing"] = planned - sum(counts.values())
    return {"trials": rate(counts["passed"], planned),
            "cases_all_passed": rate(sum(row["all_passed"] for row in by_case), len(cases)),
            "statuses": counts, "by_case": by_case}


def evaluate(*, repeats=None, case_id=None, probes=False):
    suite = json.loads(SUITE.read_text(encoding="utf-8"))
    if repeats is not None and repeats < 1:
        raise ValueError("重复次数须为正整数。")
    cases = [case for case in suite["cases"] if (case_id is None or case["id"] == case_id)
             and (not probes or "probe" in case)]
    if not cases:
        raise ValueError("找不到匹配的评测用例。")
    config = {**suite["configuration"], "suite_version": suite["version"],
              "mode": "probes" if probes else "development", "repeats": repeats or suite["configuration"]["repeats"],
              "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
              "fixture_sha256": {str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in FIXTURES}}
    sources = sorted(path for path in ROOT.glob("*.py") if not path.name.startswith("test_"))
    config["source_sha256"] = sha256(b"\x00".join(path.read_bytes() for path in sources)).hexdigest()
    rows = [trial(case, index, config, probe=probes)
            for case in cases for index in range(1, config["repeats"] + 1)]
    return {"configuration": config, "summary": summarize(cases, rows, config["repeats"]), "trials": rows}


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
