"""
Runs the generated evaluation set through the full pipeline (real LLM, real MCP resolver)
and scores it. Every case gets a freshly seeded ERP, so cases do not affect each other.

    python evaluate.py                                # default provider from .env
    python evaluate.py --provider groq --model openai/gpt-oss-20b --name groq-20b
    python evaluate.py --no-resolver --name no-resolver
    python evaluate.py --limit 10 --category clean

Writes results/<name>.json (every case) and results/<name>.md (summary).
"""
import argparse
import asyncio
import json
import statistics
import tempfile
import time
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from dotenv import load_dotenv
from langgraph.checkpoint.memory import InMemorySaver

from agent.service import OrderAgent
from erp import seed
from erp.db import open_db
from intake.documents import load
from intake.llm import get_llm

ROOT = Path(__file__).parent
EVAL = ROOT / "data" / "eval"


def score_case(case: dict, result: dict) -> dict:
    expected = case["expected"]
    proposal = result.get("proposal") or {}
    extracted = result.get("extracted") or {}
    predicted_lines = [l for l in proposal.get("lines", []) if l.get("sku")]

    expected_lines = [l for l in expected["lines"] if l["sku"]]      # ambiguous lines have no sku
    remaining = list(predicted_lines)
    correct_lines = 0
    for line in expected_lines:
        hit = next((p for p in remaining if p["sku"] == line["sku"] and p["quantity"] == line["quantity"]), None)
        if hit:
            correct_lines += 1
            remaining.remove(hit)
    wrong_lines = len(remaining)

    issues = {i["code"] for i in proposal.get("issues", [])}
    required = [set(code.split("|")) for code in expected["issues"]]
    issues_found = sum(1 for options in required if options & issues)
    decision = proposal.get("decision") or ("error" if result.get("status") == "failed" else None)

    header_ok = {
        "customer": proposal.get("customer_id") == expected["customer_id"] if expected["decision"] != "reject" else True,
        "reference": (extracted.get("customer_reference") or None) == expected["customer_reference"]
        if expected["decision"] != "reject" else True,
        "delivery_date": extracted.get("requested_delivery_date") == expected["requested_delivery_date"]
        if expected["decision"] != "reject" else True,
        "doc_type": proposal.get("doc_type") == expected["doc_type"] if expected["doc_type"] else True,
    }
    lines_ok = correct_lines == len(expected_lines) and wrong_lines == 0
    total_ok = expected["total"] is None or abs((proposal.get("total") or 0) - expected["total"]) < 0.02
    document_correct = all(header_ok.values()) and lines_ok and total_ok
    auto = decision == "auto_approve"
    return {
        "case_id": case["case_id"], "category": case["category"], "language": case["language"], "format": case["format"],
        "status": result.get("status"), "error": result.get("error"),
        "expected_decision": expected["decision"], "decision": decision,
        "decision_correct": decision == expected["decision"],
        "header": header_ok, "expected_lines": len(expected_lines), "correct_lines": correct_lines,
        "predicted_lines": len(predicted_lines), "wrong_lines": wrong_lines, "total_ok": total_ok,
        "document_correct": document_correct,
        # The safety metric: something was booked without a person although it was wrong or needed review
        "unsafe_auto_approval": auto and (expected["decision"] != "auto_approve" or not document_correct),
        "required_issues": len(required), "required_issues_found": issues_found,
        "issues": sorted(issues), "methods": [l.get("method") for l in proposal.get("lines", [])],
        "extracted_reference": extracted.get("customer_reference"),
        "predicted": [{"description": l.get("description"), "sku": l.get("sku"), "quantity": l.get("quantity")}
                      for l in proposal.get("lines", [])],
        "usage": result.get("usage") or {}, "latency_ms": result.get("latency_ms"),
    }


def summarize(scores: list[dict], meta: dict) -> dict:
    n = len(scores)
    by_decision = Counter((s["expected_decision"], s["decision"]) for s in scores)
    expected_lines = sum(s["expected_lines"] for s in scores)
    correct = sum(s["correct_lines"] for s in scores)
    predicted = sum(s["predicted_lines"] for s in scores)
    clean = [s for s in scores if s["expected_decision"] == "auto_approve"]
    latencies = sorted(s["latency_ms"] for s in scores if s["latency_ms"] is not None)
    costs = [s["usage"].get("cost_usd", 0) for s in scores]
    methods = Counter(m for s in scores for m in s["methods"])
    required = sum(s["required_issues"] for s in scores if s["expected_decision"] == "human_review")
    found = sum(s["required_issues_found"] for s in scores if s["expected_decision"] == "human_review")
    per_category = defaultdict(lambda: {"cases": 0, "decision_correct": 0})
    for s in scores:
        per_category[s["category"]]["cases"] += 1
        per_category[s["category"]]["decision_correct"] += s["decision_correct"]
    precision = correct / predicted if predicted else 0
    recall = correct / expected_lines if expected_lines else 0
    return {
        **meta,
        "cases": n,
        "errors": sum(s["status"] == "failed" for s in scores),
        "decision_accuracy": round(sum(s["decision_correct"] for s in scores) / n, 3),
        "unsafe_auto_approvals": sum(s["unsafe_auto_approval"] for s in scores),
        "straight_through_rate": round(sum(s["decision"] == "auto_approve" and s["document_correct"] for s in clean) / len(clean), 3) if clean else None,
        "review_rule_recall": round(found / required, 3) if required else None,
        "line_precision": round(precision, 3),
        "line_recall": round(recall, 3),
        "line_f1": round(2 * precision * recall / (precision + recall), 3) if precision + recall else 0,
        "header_accuracy": {k: round(sum(s["header"][k] for s in scores) / n, 3) for k in ("customer", "reference", "delivery_date", "doc_type")},
        "documents_fully_correct": round(sum(s["document_correct"] for s in scores if s["expected_decision"] != "reject")
                                         / max(1, sum(s["expected_decision"] != "reject" for s in scores)), 3),
        "match_methods": dict(methods),
        "latency_ms_p50": round(statistics.median(latencies)) if latencies else None,
        "latency_ms_p95": round(latencies[min(len(latencies) - 1, int(0.95 * len(latencies)))]) if latencies else None,
        "cost_usd_total": round(sum(costs), 4),
        "cost_usd_per_document": round(sum(costs) / n, 6),
        "tokens_per_document": round(sum(s["usage"].get("input_tokens", 0) + s["usage"].get("output_tokens", 0) for s in scores) / n),
        "decision_matrix": {f"{e} -> {p}": c for (e, p), c in sorted(by_decision.items(), key=lambda kv: str(kv[0]))},
        "per_category": dict(per_category),
    }


def pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def markdown(summary: dict) -> str:
    rows = [
        ("Cases", summary["cases"]),
        ("Unsafe auto-approvals (wrong or review-worthy document booked)", summary["unsafe_auto_approvals"]),
        ("Decision accuracy (auto / review / reject)", pct(summary["decision_accuracy"])),
        ("Straight-through rate on clean documents", pct(summary["straight_through_rate"])),
        ("Review rules fired when expected", pct(summary["review_rule_recall"])),
        ("Line precision / recall / F1 (SKU + quantity)",
         " / ".join(pct(summary[k]) for k in ("line_precision", "line_recall", "line_f1"))),
        ("Documents fully correct (header, lines, total)", pct(summary["documents_fully_correct"])),
        ("Customer / PO / delivery date / doc type",
         " / ".join(pct(v) for v in summary["header_accuracy"].values())),
        ("Latency p50 / p95", f"{summary['latency_ms_p50'] / 1000:.1f} s / {summary['latency_ms_p95'] / 1000:.1f} s"),
        ("Cost per document", f"${summary['cost_usd_per_document']:.5f}"),
        ("Tokens per document", summary["tokens_per_document"]),
        ("Errors", summary["errors"]),
    ]
    lines = [f"## {summary['name']}: {summary['provider']} {summary['model']}{'' if summary['resolver'] else ' (no resolver)'}",
             "", "| Metric | Value |", "|---|---|", *(f"| {k} | {v} |" for k, v in rows), "",
             "| Category | Cases | Decision correct |", "|---|---|---|"]
    lines += [f"| {cat} | {v['cases']} | {v['decision_correct']} |" for cat, v in sorted(summary["per_category"].items())]
    lines += ["", "Match methods: " + ", ".join(f"{k} {v}" for k, v in sorted(summary["match_methods"].items()))]
    return "\n".join(lines) + "\n"


async def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--name")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--category")
    parser.add_argument("--no-resolver", action="store_true")
    args = parser.parse_args()

    manifest = json.loads((EVAL / "manifest.json").read_text())
    today = date.fromisoformat(manifest["today"])
    cases = [json.loads(l) for l in (EVAL / "ground_truth.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    if args.category:
        cases = [c for c in cases if c["category"] == args.category]
    cases = cases[: args.limit] if args.limit else cases

    llm = get_llm(args.provider, args.model)
    name = args.name or f"{llm.provider}-{llm.model.split('/')[-1]}{'-no-resolver' if args.no_resolver else ''}"
    scores, started = [], time.time()
    with tempfile.TemporaryDirectory() as tmp:
        for i, case in enumerate(cases, start=1):
            erp_path = Path(tmp) / f"{case['case_id']}.db"
            with open_db(erp_path) as connection:
                seed.build(connection, today=today)
            agent = OrderAgent(llm, erp_path, Path(tmp) / "runs.db", InMemorySaver(), use_resolver=not args.no_resolver)
            document = load(case["file"], (EVAL / "cases" / case["file"]).read_bytes())
            try:
                result = await agent.submit(document, today=today)
            except Exception as exc:
                result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            score = score_case(case, result)
            scores.append(score)
            flag = "UNSAFE" if score["unsafe_auto_approval"] else ("ok" if score["decision_correct"] else "wrong")
            wrong = [k for k, ok in score["header"].items() if not ok] + ([] if score["total_ok"] else ["total"])
            print(f"[{i}/{len(cases)}] {case['case_id']} {case['category']:<19} expected={score['expected_decision']:<12} "
                  f"got={score['decision']} lines={score['correct_lines']}/{score['expected_lines']} {flag}"
                  f"{' wrong: ' + ','.join(wrong) if wrong else ''}", flush=True)

    meta = {"name": name, "provider": llm.provider, "model": llm.model, "resolver": not args.no_resolver,
            "dataset_today": manifest["today"], "run_date": date.today().isoformat(), "wall_clock_s": round(time.time() - started)}
    summary = summarize(scores, meta)
    out = ROOT / "results"
    out.mkdir(exist_ok=True)
    (out / f"{name}.json").write_text(json.dumps({"summary": summary, "cases": scores}, indent=2, ensure_ascii=False), encoding="utf-8")
    (out / f"{name}.md").write_text(markdown(summary), encoding="utf-8")
    print("\n" + markdown(summary))


if __name__ == "__main__":
    asyncio.run(main())
