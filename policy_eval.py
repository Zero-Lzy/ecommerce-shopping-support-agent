"""Grade the same offline renderer with and without the clause scope filter."""

import json
from pathlib import Path

from policy_evidence import CONTEXT_BUDGETS, assemble, rank, render_reply

CASES = Path(__file__).resolve().parent / "evals" / "policy-cases.json"


def grade(case, candidates, context, citations, reply):
    wanted = case["evidence"]
    injected = [item["evidence_id"] for item in context["evidence"]["value"]]
    passed = {"recall": wanted in candidates,
              "injection": wanted in injected,
              "citation": citations == [wanted] and wanted in injected and case["excerpt"] in reply}
    return {"candidate_ids": candidates, "context": context, "citation_ids": citations, "reply": reply,
            "grades": passed, "first_failure": next((step for step in passed if not passed[step]), None)}


def evaluate(search, as_of):
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    rows = []
    for case in cases:
        query = case["question"]
        args = {name: case[name] for name in ("sku", "order_id", "width", "ring") if name in case}
        scoped = search.answer(query, as_of, **args)
        after = grade(case, [row["evidence_id"] for row in scoped["candidates"]], scoped["context"]["blocks"],
                      scoped["citations"], scoped["reply"])
        order = search.order(args["order_id"]) if "order_id" in args else None
        unscoped = rank(query, search.documents(order))
        context = assemble(scoped["scope"], unscoped, query, CONTEXT_BUDGETS["evidence"])
        reply, citations = render_reply(context)
        before = grade(case, [doc.evidence_id for _, doc in unscoped], context, citations, reply)
        rows.append({"id": case["id"], "question": query, "expected_evidence_id": case["evidence"],
                     "unfiltered": before, "scoped": after, "excluded": scoped["excluded"],
                     "structured": scoped["structured"]})
    scores = {mode: {step: sum(row[mode]["grades"][step] for row in rows) for step in ("recall", "injection", "citation")}
              for mode in ("unfiltered", "scoped")}
    return {"total": len(rows), "scores": scores, "cases": rows}
