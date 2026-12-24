"""
The order intake workflow as a LangGraph state machine:

    extract ─► match ─► resolve ─► validate ─┬─► commit                 (auto-approved)
                                             ├─► review ─► commit       (human approves; graph pauses here)
                                             └─► reject

A document the LLM could not read goes straight from extract to review, so it is not lost.

Only `extract` and `resolve` use an LLM. Matching, pricing and the approval rules are
deterministic, and `commit` is the only step that writes to the ERP. The review step
uses LangGraph's interrupt(), so a pending order survives a restart when the graph
runs with a persistent checkpointer.
"""
import time
from datetime import date
from pathlib import Path
from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from agent.resolver import mcp_erp_tools, resolve_line
from erp import repository
from erp.db import open_db
from intake.dates import parse_delivery
from intake.llm import LLM, Usage
from intake.matching import base_quantity, match_line
from intake.models import ExtractedOrder, MatchedLine, Proposal
from intake.prompts import EXTRACT_SYSTEM, EXTRACT_USER
from intake.rules import evaluate, price_lines


class OrderState(TypedDict, total=False):
    document: dict            # IncomingDocument
    today: str                # ISO date the rules use as "today"
    source_hash: str
    extracted: dict | None    # ExtractedOrder
    customer: dict | None
    lines: list[dict]         # MatchedLine
    proposal: dict | None     # Proposal
    status: str               # processing, needs_review, confirmed, quoted, rejected, failed
    error: str | None
    doc_id: str | None
    review: dict | None       # reviewer decision
    usage: dict               # summed over all LLM calls
    trace: list[dict]         # one span per step


class Span:
    """Times one step and collects its LLM usage into the run's trace."""

    def __init__(self, name: str, llm: LLM):
        self.name = name
        self.usage = Usage(llm.provider, llm.model)
        self.start = time.perf_counter()

    def close(self, state: OrderState, **attributes) -> dict:
        span = {"step": self.name, "ms": round((time.perf_counter() - self.start) * 1000), **attributes}
        if self.usage.calls:
            span["llm"] = self.usage.as_dict()
        total = dict(state.get("usage") or {"input_tokens": 0, "output_tokens": 0, "calls": 0, "cost_usd": 0.0})
        for key in ("input_tokens", "output_tokens", "calls"):
            total[key] += getattr(self.usage, key)
        total["cost_usd"] = round(total["cost_usd"] + self.usage.cost_usd, 6)
        return {"trace": [*(state.get("trace") or []), span], "usage": total}


def apply_overrides(connection, proposal: Proposal, overrides: dict) -> Proposal:
    """A reviewer replaces the SKU of some lines; quantities are converted and lines repriced."""
    if not overrides:
        return proposal
    lines = []
    for line in proposal.lines:
        sku = overrides.get(str(line.line_no)) or overrides.get(line.line_no)
        if sku:
            product = repository.get_product(connection, sku)
            if product is None:
                raise ValueError(f"Unknown SKU {sku} for line {line.line_no}")
            line = line.model_copy(update={
                "sku": product["sku"], "product_name": product["name"], "method": "reviewer", "confidence": 1.0,
                "quantity": round(base_quantity(line.ordered_quantity, line.ordered_unit, product))})
        lines.append(line)
    lines = price_lines(connection, proposal.customer_id, lines)
    return proposal.model_copy(update={"lines": lines, "total": round(sum(l.line_total or 0 for l in lines), 2)})


def build_graph(llm: LLM, erp_path: Path, tools_factory: Callable = mcp_erp_tools, checkpointer: Any = None,
                use_resolver: bool = True):

    async def extract(state: OrderState) -> dict:
        span = Span("extract", llm)
        document = state["document"]
        prompt = EXTRACT_USER.format(today=state["today"], sender=document.get("sender") or "unknown",
                                     subject=document.get("subject") or "", text=document["text"])
        try:
            extracted = await llm.extract(EXTRACT_SYSTEM, prompt, ExtractedOrder, span.usage)
        except Exception as exc:
            return {"status": "failed", "error": f"extraction failed: {type(exc).__name__}: {exc}"[:500],
                    **span.close(state, ok=False)}
        parsed = parse_delivery(extracted.requested_delivery_text, date.fromisoformat(state["today"]))
        date_source = "llm"
        if parsed:
            extracted.requested_delivery_date, date_source = parsed.isoformat(), "rule"
        return {"extracted": extracted.model_dump(), "status": "processing",
                **span.close(state, ok=True, lines=len(extracted.lines), document_type=extracted.document_type,
                             date_source=date_source if extracted.requested_delivery_date else None)}

    async def match(state: OrderState) -> dict:
        span = Span("match", llm)
        extracted = ExtractedOrder.model_validate(state["extracted"])
        with open_db(erp_path) as connection:
            customer = repository.find_customer(connection, state["document"].get("sender"), extracted.customer_name)
            xref = repository.customer_xref(connection, customer["customer_id"]) if customer else {}
            products = repository.products(connection)
        lines = [match_line(line, products, xref) for line in extracted.lines]
        methods = [line.method for line in lines]
        return {"customer": customer, "lines": [line.model_dump() for line in lines],
                **span.close(state, customer=customer["customer_id"] if customer else None, methods=methods)}

    async def resolve(state: OrderState) -> dict:
        span = Span("resolve", llm)
        lines = [MatchedLine.model_validate(l) for l in state["lines"]]
        open_lines = [l for l in lines if l.sku is None]
        if not open_lines or not use_resolver:
            return span.close(state, skipped=True)
        extracted = ExtractedOrder.model_validate(state["extracted"])
        customer_skus = {l.line_no: l.customer_sku for l in extracted.lines}
        with open_db(erp_path) as connection:
            products = {p["sku"]: p for p in repository.products(connection)}
        resolved, tool_calls = {}, []
        try:
            async with tools_factory(erp_path) as (tools, call):
                for line in open_lines:
                    new_line, calls = await resolve_line(llm, line, customer_skus.get(line.line_no), products, tools, call, span.usage)
                    resolved[line.line_no] = new_line
                    tool_calls.extend({"line_no": line.line_no, **c} for c in calls)
        except Exception as exc:    # LLM or MCP server down: the open lines go to a person
            while isinstance(exc, ExceptionGroup):      # the MCP client wraps errors in task groups
                exc = exc.exceptions[0]
            reason = f"agent failed: {type(exc).__name__}: {exc}"[:300]
            for line in open_lines:
                resolved.setdefault(line.line_no, line.model_copy(update={"agent_reason": reason}))
        lines = [resolved.get(l.line_no, l) for l in lines]
        return {"lines": [l.model_dump() for l in lines],
                **span.close(state, resolved=sum(1 for l in resolved.values() if l.sku), tool_calls=tool_calls)}

    async def validate(state: OrderState) -> dict:
        span = Span("validate", llm)
        extracted = ExtractedOrder.model_validate(state["extracted"])
        lines = [MatchedLine.model_validate(l) for l in state["lines"]]
        document = state["document"]
        source_text = f"{document.get('subject') or ''}\n{document['text']}"
        with open_db(erp_path) as connection:
            proposal = evaluate(connection, extracted, state.get("customer"), lines, date.fromisoformat(state["today"]),
                                source_text, sender_known=bool(document.get("sender")))
        status = {"auto_approve": "processing", "human_review": "needs_review", "reject": "rejected"}[proposal.decision]
        return {"proposal": proposal.model_dump(), "status": status,
                **span.close(state, decision=proposal.decision, issues=[i.code for i in proposal.issues])}

    async def review(state: OrderState) -> dict:
        # Pauses the graph until a reviewer resumes it with Command(resume={...})
        decision = interrupt({"proposal": state.get("proposal")})
        span = Span("review", llm)
        reviewer = str(decision.get("reviewer") or "reviewer")
        if not decision.get("approve"):
            with open_db(erp_path) as connection:
                repository.log(connection, reviewer, "rejected_by_reviewer", None,
                               {"comment": decision.get("comment"), "source_hash": state["source_hash"]})
            return {"status": "rejected", "review": decision, **span.close(state, approved=False, reviewer=reviewer)}
        with open_db(erp_path) as connection:
            proposal = apply_overrides(connection, Proposal.model_validate(state["proposal"]), decision.get("overrides") or {})
        return {"proposal": proposal.model_dump(), "review": decision,
                **span.close(state, approved=True, reviewer=reviewer, overrides=decision.get("overrides") or {})}

    async def commit(state: OrderState) -> dict:
        span = Span("commit", llm)
        proposal = Proposal.model_validate(state["proposal"])
        review_decision = state.get("review")
        mode, actor = ("human", str(review_decision.get("reviewer") or "reviewer")) if review_decision else ("auto", "agent")
        with open_db(erp_path) as connection:
            doc_id = repository.create_sales_document(connection, proposal, mode, actor, state["source_hash"])
        status = "confirmed" if proposal.doc_type == "order" else "quoted"
        return {"doc_id": doc_id, "status": status, **span.close(state, doc_id=doc_id, approval_mode=mode)}

    async def reject(state: OrderState) -> dict:
        span = Span("reject", llm)
        with open_db(erp_path) as connection:
            repository.log(connection, "agent", "document_rejected", None,
                           {"issues": [i["code"] for i in state["proposal"]["issues"]], "source_hash": state["source_hash"]})
        return {"status": "rejected", **span.close(state)}

    def after_extract(state: OrderState) -> str:
        return "review" if state.get("status") == "failed" else "match"

    def route(state: OrderState) -> str:
        return {"auto_approve": "commit", "human_review": "review", "reject": "reject"}[state["proposal"]["decision"]]

    def after_review(state: OrderState) -> str:
        return END if state.get("status") == "rejected" else "commit"

    graph = StateGraph(OrderState)
    for name, node in [("extract", extract), ("match", match), ("resolve", resolve), ("validate", validate),
                       ("review", review), ("commit", commit), ("reject", reject)]:
        graph.add_node(name, node)
    graph.add_edge(START, "extract")
    graph.add_conditional_edges("extract", after_extract, ["match", "review"])
    graph.add_edge("match", "resolve")
    graph.add_edge("resolve", "validate")
    graph.add_conditional_edges("validate", route, ["commit", "review", "reject"])
    graph.add_conditional_edges("review", after_review, ["commit", END])
    graph.add_edge("commit", END)
    graph.add_edge("reject", END)
    return graph.compile(checkpointer=checkpointer)
