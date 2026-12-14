"""
Read-only MCP server for the ERP catalog. The resolver agent uses it, and any MCP client
(Claude Desktop, Claude Code) can connect to it the same way. The database is opened
read-only, so no tool can change data.

Run:  python -m mcp_server.server     (stdio)
"""
import json
import logging
import sys
from typing import Any, Callable

from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer

from erp import repository
from erp.db import open_db
from intake.matching import rank

load_dotenv()

# stdout carries the MCP protocol, so logs must go to stderr
logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger("erp-mcp")

mcp = MCPServer("erp", instructions="Read-only access to the product catalog of the ERP.")

PRODUCT_FIELDS = ("sku", "name", "manufacturer_part", "category", "unit", "pack_size", "moq", "stock", "lead_time_days")


def _run(tool: str, query: Callable[[Any], Any]) -> str:
    try:
        with open_db(read_only=True) as connection:
            result = query(connection)
        payload = {"success": True, "results": result}
    except Exception as exc:
        logger.warning("tool_failed tool=%s error=%s", tool, exc)
        payload = {"success": False, "error": f"{type(exc).__name__}: {exc}"}
    return json.dumps(payload, separators=(",", ":"), default=str)


@mcp.tool()
def search_products(query: str, limit: int = 5) -> str:
    """
    Fuzzy search of the product catalog. Accepts German or English descriptions, sizes
    (M8x40, 6205, DN12, 20x2) and part numbers. Returns SKUs with a 0-100 score; a size or
    material in the query that a product lacks lowers its score.
    """
    def query_catalog(c):
        by_sku = {p["sku"]: p for p in repository.products(c)}
        return [{**{k: by_sku[x.sku][k] for k in PRODUCT_FIELDS}, "score": x.score}
                for x in rank(query, list(by_sku.values()), min(max(limit, 1), 10))]
    return _run("search_products", query_catalog)


@mcp.tool()
def get_product(sku: str) -> str:
    """Full product record: name, aliases, manufacturer part, unit, pack size, MOQ, stock, lead time, list price."""
    return _run("get_product", lambda c: repository.get_product(c, sku) or {"error": f"No product {sku}"})


if __name__ == "__main__":
    mcp.run()
