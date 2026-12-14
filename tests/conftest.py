import re
from contextlib import asynccontextmanager
from datetime import date

import pytest

from erp import seed
from erp.db import open_db
from intake.llm import ToolRun
from intake.models import ExtractedLine, ExtractedOrder

TODAY = date(2026, 11, 3)


@pytest.fixture
def erp_path(tmp_path, monkeypatch):
    """Seeded demo ERP in a temp folder; ERP_DATABASE points to it."""
    path = tmp_path / "erp.db"
    with open_db(path) as connection:
        seed.build(connection, today=TODAY)
    monkeypatch.setenv("ERP_DATABASE", str(path))
    return path


@pytest.fixture
def db(erp_path):
    with open_db(erp_path) as connection:
        yield connection


def line(n: int, description: str, quantity: float, unit: str | None = "pcs", customer_sku: str | None = None,
         manufacturer_part: str | None = None, price: float | None = None) -> ExtractedLine:
    return ExtractedLine(line_no=n, customer_sku=customer_sku, manufacturer_part=manufacturer_part,
                         description=description, quantity=quantity, unit=unit, requested_unit_price=price)


def order(*lines: ExtractedLine, reference: str | None = "4500099999", doc_type: str = "order",
          delivery: str | None = None, delivery_text: str | None = None, name: str | None = None) -> ExtractedOrder:
    return ExtractedOrder(document_type=doc_type, customer_name=name, customer_reference=reference,
                          requested_delivery_text=delivery_text, requested_delivery_date=delivery,
                          delivery_address=None, notes=None, lines=list(lines))


class StubLLM:
    """Stands in for the model: returns a fixed extraction and fixed resolver decisions per line."""
    provider = "stub"
    model = "stub-model"

    def __init__(self, extracted: ExtractedOrder, matches: dict[int, dict] | None = None, fail: bool = False):
        self.extracted = extracted
        self.matches = matches or {}
        self.fail = fail
        self.resolver_prompts: list[str] = []

    async def extract(self, system, user, schema, usage):
        usage.add(1000, 200, 5.0)
        if self.fail:
            raise RuntimeError("model unavailable")
        return self.extracted.model_copy(deep=True)

    async def run_tools(self, system, user, tools, call, finish_tool, usage, max_turns=6):
        usage.add(500, 100, 5.0)
        self.resolver_prompts.append(user)
        line_no = int(re.search(r"Order line (\d+)", user).group(1))
        await call("search_products", {"query": "probe"})
        decision = self.matches.get(line_no, {"sku": None, "confidence": 0.0, "reason": "detail missing"})
        return ToolRun(result=decision, calls=[{"tool": "search_products", "arguments": {}, "ok": True},
                                               {"tool": finish_tool.name, "arguments": decision, "ok": True}])


@asynccontextmanager
async def stub_tools(database):
    async def call(name, arguments):
        return '{"success":true,"results":[]}'
    yield [], call
