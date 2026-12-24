"""
OrderAgent runs documents through the graph, resumes paused runs with a reviewer's
decision and keeps a small run table for the review queue.
"""
import json
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from langgraph.types import Command

from agent.graph import build_graph
from agent.resolver import mcp_erp_tools
from erp import repository
from erp.db import open_db
from intake.documents import fingerprint
from intake.llm import LLM
from intake.models import IncomingDocument, Proposal

RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    thread_id   TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL,
    source_name TEXT,
    sender      TEXT,
    status      TEXT NOT NULL,
    decision    TEXT,
    customer_id TEXT,
    total       REAL,
    doc_id      TEXT,
    issues      TEXT,
    latency_ms  REAL,
    cost_usd    REAL
)"""


class ReviewError(ValueError):
    """The run is not waiting for review, or the decision cannot be applied."""


class OrderAgent:
    def __init__(self, llm: LLM, erp_path: Path, runs_path: Path, checkpointer: Any, tools_factory=mcp_erp_tools,
                 use_resolver: bool = True):
        self.erp_path = Path(erp_path)
        self.runs_path = Path(runs_path)
        self.graph = build_graph(llm, self.erp_path, tools_factory, checkpointer, use_resolver)
        with self._runs() as connection:
            connection.execute(RUNS_SCHEMA)

    def _runs(self):
        self.runs_path.parent.mkdir(parents=True, exist_ok=True)
        return open_db(self.runs_path)

    @staticmethod
    def _config(thread_id: str) -> dict:
        return {"configurable": {"thread_id": thread_id}}

    async def submit(self, document: IncomingDocument, today: date | None = None) -> dict:
        thread_id = uuid.uuid4().hex[:12]
        state = {"document": document.model_dump(), "today": (today or date.today()).isoformat(),
                 "source_hash": fingerprint(document), "status": "processing", "trace": [],
                 "usage": {"input_tokens": 0, "output_tokens": 0, "calls": 0, "cost_usd": 0.0}}
        await self.graph.ainvoke(state, self._config(thread_id))
        return await self.get(thread_id, created=True)

    async def decide(self, thread_id: str, approve: bool, reviewer: str, overrides: dict | None = None,
                     comment: str | None = None) -> dict:
        snapshot = await self.graph.aget_state(self._config(thread_id))
        if not snapshot.values:
            raise LookupError(thread_id)
        if "review" not in (snapshot.next or ()):
            raise ReviewError(f"Run {thread_id} is not waiting for review (status {snapshot.values.get('status')})")
        overrides = {str(k): v for k, v in (overrides or {}).items() if v}
        if approve:
            if not snapshot.values.get("proposal"):
                raise ReviewError("Cannot approve: the document could not be read. Reject it and submit it again or enter it by hand.")
            proposal = Proposal.model_validate(snapshot.values["proposal"])
            line_numbers = {str(l.line_no) for l in proposal.lines}
            if unknown := set(overrides) - line_numbers:
                raise ReviewError(f"No such lines: {sorted(unknown)}")
            with open_db(self.erp_path, read_only=True) as connection:
                if proposal.doc_type == "order" and proposal.customer_id and proposal.customer_reference:
                    if existing := repository.order_with_reference(connection, proposal.customer_id, proposal.customer_reference):
                        raise ReviewError(f"Cannot approve: PO {proposal.customer_reference} is already booked as {existing}. Reject it.")
                for line_no, sku in overrides.items():
                    if repository.get_product(connection, sku) is None:
                        raise ReviewError(f"Unknown SKU {sku} for line {line_no}")
            if proposal.customer_id is None:
                raise ReviewError("Cannot approve: the customer is unknown. Reject and create the customer first.")
            unmatched = [l.line_no for l in proposal.lines if l.sku is None and str(l.line_no) not in overrides]
            if unmatched:
                raise ReviewError(f"Cannot approve: lines {unmatched} have no SKU. Give one in overrides.")
        resume = {"approve": approve, "reviewer": reviewer, "overrides": overrides, "comment": comment}
        await self.graph.ainvoke(Command(resume=resume), self._config(thread_id))
        return await self.get(thread_id)

    async def get(self, thread_id: str, created: bool = False) -> dict:
        snapshot = await self.graph.aget_state(self._config(thread_id))
        if not snapshot.values:
            raise LookupError(thread_id)
        values = snapshot.values
        proposal = values.get("proposal") or {}
        result = {
            "thread_id": thread_id,
            "status": values.get("status"),
            "waiting_for_review": "review" in (snapshot.next or ()),
            "doc_id": values.get("doc_id"),
            "error": values.get("error"),
            "decision": proposal.get("decision"),
            "proposal": proposal or None,
            "extracted": values.get("extracted"),
            "review": values.get("review"),
            "usage": values.get("usage"),
            "latency_ms": sum(span["ms"] for span in values.get("trace") or [] if span["step"] != "review"),
            "trace": values.get("trace"),
        }
        self._record(result, values["document"], created)
        return result

    def _record(self, result: dict, document: dict, created: bool) -> None:
        proposal = result["proposal"] or {}
        row = (result["status"], result["decision"], proposal.get("customer_id"), proposal.get("total"), result["doc_id"],
               json.dumps([i["code"] for i in proposal.get("issues", [])]), result["latency_ms"],
               (result["usage"] or {}).get("cost_usd"), result["thread_id"])
        with self._runs() as connection:
            if created:
                connection.execute(
                    "INSERT INTO runs (thread_id, created_at, source_name, sender, status) VALUES (?,?,?,?,?)",
                    (result["thread_id"], datetime.now().isoformat(timespec="seconds"), document.get("source_name"),
                     document.get("sender"), result["status"]))
            connection.execute(
                "UPDATE runs SET status=?, decision=?, customer_id=?, total=?, doc_id=?, issues=?, latency_ms=?, cost_usd=? "
                "WHERE thread_id=?", row)

    def review_queue(self) -> list[dict]:
        """Runs waiting for a person, including documents the LLM could not read (status failed)."""
        with self._runs() as connection:
            rows = connection.execute("SELECT * FROM runs WHERE status IN ('needs_review', 'failed') ORDER BY created_at").fetchall()
        return [{**dict(r), "issues": json.loads(r["issues"] or "[]")} for r in rows]
