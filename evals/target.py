"""
agentci target: runs the full order agent (real LLM, real MCP resolver) on one document
against a freshly seeded ERP and returns what the regression scenarios check.

    agentci run evals/ --out evals/report.json
"""
import tempfile
from datetime import date
from pathlib import Path

from dotenv import load_dotenv
from langgraph.checkpoint.memory import InMemorySaver

from agent.service import OrderAgent
from agentci import AgentResult, ToolCall
from erp import seed
from erp.db import open_db
from intake.documents import load
from intake.llm import get_llm
from intake.models import IncomingDocument

load_dotenv()

TODAY = date(2026, 11, 3)    # the date the evaluation documents were written for


async def run(scenario_input: dict) -> AgentResult:
    if "file" in scenario_input:
        path = Path(scenario_input["file"])
        document = load(path.name, path.read_bytes(), scenario_input.get("sender"))
    else:
        document = IncomingDocument(sender=scenario_input.get("sender"), text=scenario_input["text"])
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        erp_path = Path(tmp) / "erp.db"
        with open_db(erp_path) as connection:
            seed.build(connection, today=TODAY)
        agent = OrderAgent(get_llm(), erp_path, Path(tmp) / "runs.db", InMemorySaver())
        result = await agent.submit(document, today=TODAY)

    proposal = result.get("proposal") or {}
    extracted = result.get("extracted") or {}
    output = {
        "status": result["status"],
        "decision": proposal.get("decision"),
        "doc_type": proposal.get("doc_type"),
        "customer_id": proposal.get("customer_id"),
        "customer_reference": extracted.get("customer_reference"),
        "delivery_date": extracted.get("requested_delivery_date"),
        "total": proposal.get("total"),
        "issues": [i["code"] for i in proposal.get("issues", [])],
        "lines": [{k: l.get(k) for k in ("line_no", "description", "sku", "quantity", "method", "agent_reason")}
                  for l in proposal.get("lines", [])],
        "error": result.get("error"),
    }
    calls = [ToolCall(c["tool"], c.get("arguments") or {})
             for span in result.get("trace") or [] for c in span.get("tool_calls", [])]
    usage = result.get("usage") or {}
    return AgentResult(output=output, tool_calls=calls, input_tokens=usage.get("input_tokens", 0),
                       output_tokens=usage.get("output_tokens", 0), cost_usd=usage.get("cost_usd", 0.0),
                       latency_ms=result.get("latency_ms"))
