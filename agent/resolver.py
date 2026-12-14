"""
Resolver agent: for order lines the deterministic matcher could not settle, an LLM
searches the catalog through the ERP's MCP server and submits a SKU or "no match".
Its matches are never auto-approved; the rules flag them for a person to confirm.
"""
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from intake.llm import LLM, ToolCaller, ToolSpec, Usage
from intake.matching import base_quantity
from intake.models import MatchedLine
from intake.prompts import RESOLVER_SYSTEM, RESOLVER_USER

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RESOLVER_TOOLS = {"search_products", "get_product"}

SUBMIT_MATCH = ToolSpec(
    name="submit_match",
    description="Submit the final decision for this order line. Call exactly once.",
    parameters={
        "type": "object",
        "properties": {
            "sku": {"type": ["string", "null"], "description": "Catalog SKU, or null if no product clearly matches"},
            "confidence": {"type": "number", "description": "Probability 0-1 that the SKU is correct"},
            "reason": {"type": "string", "description": "One sentence: why this SKU, or which detail is missing"},
        },
        "required": ["sku", "confidence", "reason"],
    },
)


@asynccontextmanager
async def mcp_erp_tools(database: Path) -> AsyncIterator[tuple[list[ToolSpec], ToolCaller]]:
    """Starts the ERP MCP server as a subprocess and exposes its catalog tools."""
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "mcp_server.server"], cwd=str(PROJECT_ROOT),
        env={**os.environ, "ERP_DATABASE": str(database)},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            specs = [ToolSpec(t.name, t.description or "", t.input_schema) for t in listed.tools if t.name in RESOLVER_TOOLS]

            async def call(name: str, arguments: dict) -> str:
                if name not in RESOLVER_TOOLS:
                    return json.dumps({"success": False, "error": f"Unknown tool {name}"})
                result = await session.call_tool(name, arguments)
                return "".join(getattr(block, "text", "") for block in result.content)

            yield specs, call


async def resolve_line(
    llm: LLM, line: MatchedLine, customer_sku: str | None, products: dict[str, dict],
    tools: list[ToolSpec], call: ToolCaller, usage: Usage,
) -> tuple[MatchedLine, list[dict]]:
    candidates = ", ".join(f"{c.sku} ({c.name}, score {c.score:.0f})" for c in line.candidates[:3]) or "none"
    prompt = RESOLVER_USER.format(line_no=line.line_no, description=line.description, quantity=line.ordered_quantity,
                                  unit=line.ordered_unit or "", customer_sku=customer_sku or "none", candidates=candidates)
    run = await llm.run_tools(RESOLVER_SYSTEM, prompt, tools, call, SUBMIT_MATCH, usage)
    decision = run.result or {}
    sku = (decision.get("sku") or "").strip().upper() or None
    reason = str(decision.get("reason") or "agent gave no decision")[:300]

    if sku not in products:   # None, or a SKU the agent made up
        if sku:
            reason = f"agent proposed unknown SKU {sku}"
        return line.model_copy(update={"agent_reason": reason}), run.calls
    product = products[sku]
    return line.model_copy(update={
        "sku": sku, "product_name": product["name"], "method": "agent",
        "confidence": round(float(decision.get("confidence") or 0), 2),
        "quantity": round(base_quantity(line.ordered_quantity, line.ordered_unit, product)),
        "agent_reason": reason,
    }), run.calls
