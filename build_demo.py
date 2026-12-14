"""Build a standalone retail demo with Python source, recorded runs and fixed-suite evidence."""
import argparse
import json
from pathlib import Path
import shutil

from harness_eval import evaluate
from web.demo_runtime import run_demo

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
MODULES = ("agent_loop.py", "product_tools.py", "shopping.py", "retail_trace.py", "tool_metrics.py",
           "cases/shop-v1.jsonl", "web/demo_runtime.py")
PRESETS = [
    ("推荐现货", 100, 82, False, "normal", 8),
    ("缺少条件", 100, None, None, "normal", 8),
    ("适配但缺货", 100, 82, False, "empty", 8),
    ("没有适配型号", 100, 88, False, "normal", 8),
    ("调用预算耗尽", 100, 82, False, "normal", 1),
    ("库存回包错配", 100, 82, False, "mismatch", 8),
]


def build(output, report):
    output.mkdir(parents=True, exist_ok=True)
    presets = []
    for name, *values in PRESETS:
        settings = dict(zip(("budget", "width", "ring", "inventory", "limit"), values))
        presets.append({"name": name, "settings": settings, "result": run_demo(settings)})
    questions = []
    for case in report["summary"]["by_case"]:
        trials = sorted((t for t in report["trials"] if t["id"] == case["id"]), key=lambda t: t["trial"])
        questions.append({**case, "category": trials[0]["category"], "runs": [
            {"trial": t["trial"], "failure": (t["failure"] or {}).get("reason"),
             "steps": [{"id": step["step"], "checks": [[c["label"], c["passed"]] for c in step["checks"]]}
                       for step in t["trace"] if "checks" in step]} for t in trials]})
    data = {"presets": presets, "cases": questions, "summary": report["summary"]["trials"],
            "files": {name.removeprefix("web/"): (ROOT / name).read_text(encoding="utf-8") for name in MODULES}}
    for name in ("index.html", "lab.css", "lab.js"):
        shutil.copyfile(WEB / name, output / name)
    (output / "demo-data.js").write_text("const DEMO = " + json.dumps(data, ensure_ascii=False,
                                        separators=(",", ":")) + ";\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--report", type=Path, help="使用本次已生成的 e2e JSON 报告")
    args = parser.parse_args()
    build(args.output, json.loads(args.report.read_text()) if args.report else evaluate())
