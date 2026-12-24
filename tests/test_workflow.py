"""The LangGraph workflow, human review, the MCP server and the API, with a stub in place of the LLM."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from agent.resolver import mcp_erp_tools
from agent.service import OrderAgent, ReviewError
from erp import repository
from erp.db import open_db
from intake.models import IncomingDocument
from tests.conftest import TODAY, StubLLM, line, order, stub_tools

# The stub LLM returns fixed extractions; the text contains the identifiers they use (grounding rule)
DOCUMENT = IncomingDocument(sender="j.hoffmann@kranbau-weser.de", subject="Bestellung 4500099999",
                            text="10 Stk KW-100234, 4 Stk SKF 6205-2RSH, Pendelrollenlager 22210E, ball bearing 6205")


def make_agent(tmp_path, erp_path, llm) -> OrderAgent:
    return OrderAgent(llm, erp_path, tmp_path / "runs.db", InMemorySaver(), tools_factory=stub_tools)


def run(coro):
    return asyncio.run(coro)


# ─── Workflow ──────────────────────────────────────────────────────────────────

def test_clean_order_is_booked_without_a_person(tmp_path, erp_path):
    llm = StubLLM(order(line(1, "", 10, customer_sku="KW-100234"), delivery_text="KW 48", delivery="2026-11-20"))
    result = run(make_agent(tmp_path, erp_path, llm).submit(DOCUMENT, today=TODAY))
    assert result["status"] == "confirmed" and result["doc_id"].startswith("SO-")
    assert result["extracted"]["requested_delivery_date"] == "2026-11-27"     # parsed from "KW 48", LLM date ignored
    assert [s["step"] for s in result["trace"]] == ["extract", "match", "resolve", "validate", "commit"]
    assert result["usage"]["calls"] == 1 and result["usage"]["input_tokens"] == 1000
    with open_db(erp_path) as connection:
        document = repository.sales_document(connection, result["doc_id"])
        stock = repository.get_product(connection, "BRG-6205-2RS")["stock"]
    assert document["approval_mode"] == "auto" and document["lines"][0]["quantity"] == 10
    assert stock == 410
    assert llm.resolver_prompts == []           # nothing to resolve, no agent call


def test_unclear_line_goes_to_the_agent_then_to_review_and_is_approved(tmp_path, erp_path):
    llm = StubLLM(order(line(1, "Pendelrollenlager 22210E", 2), line(2, "ball bearing 6205", 4)),
                  matches={1: {"sku": "brg-22210-e", "confidence": 0.95, "reason": "type and size match"}})
    agent = make_agent(tmp_path, erp_path, llm)
    result = run(agent.submit(DOCUMENT, today=TODAY))
    assert result["status"] == "needs_review" and result["waiting_for_review"]
    lines = result["proposal"]["lines"]
    assert (lines[0]["sku"], lines[0]["method"]) == ("BRG-22210-E", "agent")
    assert lines[1]["sku"] is None and lines[1]["agent_reason"] == "detail missing"
    assert {i["code"] for i in result["proposal"]["issues"]} == {"agent_matched", "line_unmatched"}
    assert len(llm.resolver_prompts) == 2
    assert [r["thread_id"] for r in agent.review_queue()] == [result["thread_id"]]

    with pytest.raises(ReviewError, match="no SKU"):
        run(agent.decide(result["thread_id"], True, "anna"))
    approved = run(agent.decide(result["thread_id"], True, "anna", overrides={"2": "BRG-6205-2RS"}))
    assert approved["status"] == "confirmed"
    assert approved["proposal"]["lines"][1]["method"] == "reviewer"
    with open_db(erp_path) as connection:
        document = repository.sales_document(connection, approved["doc_id"])
    assert (document["approval_mode"], document["approved_by"]) == ("human", "anna")
    assert agent.review_queue() == []


def test_agent_cannot_invent_a_sku(tmp_path, erp_path):
    llm = StubLLM(order(line(1, "ball bearing 6205", 4)), matches={1: {"sku": "BRG-9999", "confidence": 1, "reason": "x"}})
    result = run(make_agent(tmp_path, erp_path, llm).submit(DOCUMENT, today=TODAY))
    assert result["proposal"]["lines"][0]["sku"] is None
    assert "unknown SKU BRG-9999" in result["proposal"]["lines"][0]["agent_reason"]


def test_reviewer_rejection_writes_nothing(tmp_path, erp_path):
    agent = make_agent(tmp_path, erp_path, StubLLM(order(line(1, "SKF 6205-2RSH", 4), reference=None)))
    result = run(agent.submit(DOCUMENT, today=TODAY))
    rejected = run(agent.decide(result["thread_id"], False, "anna", comment="customer cancelled"))
    assert rejected["status"] == "rejected" and rejected["doc_id"] is None
    with open_db(erp_path) as connection:
        actions = [e["action"] for e in repository.audit_entries(connection)]
    assert actions[0] == "rejected_by_reviewer"
    with pytest.raises(ReviewError):
        run(agent.decide(result["thread_id"], True, "anna"))      # already decided


def test_failed_extraction_waits_in_the_queue_until_it_is_rejected(tmp_path, erp_path):
    agent = make_agent(tmp_path, erp_path, StubLLM(order(), fail=True))
    result = run(agent.submit(DOCUMENT, today=TODAY))
    assert result["status"] == "failed" and "model unavailable" in result["error"]
    assert [r["thread_id"] for r in agent.review_queue()] == [result["thread_id"]]
    with pytest.raises(ReviewError, match="could not be read"):
        run(agent.decide(result["thread_id"], True, "anna"))
    assert run(agent.decide(result["thread_id"], False, "anna"))["status"] == "rejected"
    assert agent.review_queue() == []


@pytest.mark.parametrize("tools_factory", [stub_tools, mcp_erp_tools])
def test_resolver_outage_sends_the_line_to_review(tmp_path, erp_path, tools_factory):
    class NoResolver(StubLLM):
        async def run_tools(self, *args, **kwargs):
            raise RuntimeError("rate limit")

    llm = NoResolver(order(line(1, "ball bearing 6205", 4)))
    agent = OrderAgent(llm, erp_path, tmp_path / "runs.db", InMemorySaver(), tools_factory=tools_factory)
    result = run(agent.submit(DOCUMENT, today=TODAY))
    assert result["status"] == "needs_review"
    assert result["proposal"]["lines"][0]["agent_reason"] == "agent failed: RuntimeError: rate limit"
    assert [r["thread_id"] for r in agent.review_queue()] == [result["thread_id"]]


def test_duplicate_order_cannot_be_approved_but_rejected(tmp_path, erp_path):
    agent = make_agent(tmp_path, erp_path, StubLLM(order(line(1, "SKF 6205-2RSH", 4), reference="4500018832")))
    result = run(agent.submit(DOCUMENT, today=TODAY))
    with pytest.raises(ReviewError, match="already booked as SO-2026-00412"):
        run(agent.decide(result["thread_id"], True, "anna"))
    assert run(agent.decide(result["thread_id"], False, "anna"))["status"] == "rejected"


def test_document_without_sender_is_not_booked(tmp_path, erp_path):
    agent = make_agent(tmp_path, erp_path, StubLLM(order(line(1, "SKF 6205-2RSH", 4), name="Kranbau Weser GmbH")))
    result = run(agent.submit(DOCUMENT.model_copy(update={"sender": None}), today=TODAY))
    assert result["status"] == "needs_review"
    assert [i["code"] for i in result["proposal"]["issues"]] == ["customer_not_verified"]


def test_unknown_customer_cannot_be_approved(tmp_path, erp_path):
    agent = make_agent(tmp_path, erp_path, StubLLM(order(line(1, "SKF 6205-2RSH", 4))))
    result = run(agent.submit(IncomingDocument(sender="x@unknown.com", text="..."), today=TODAY))
    with pytest.raises(ReviewError, match="customer is unknown"):
        run(agent.decide(result["thread_id"], True, "anna"))


# ─── MCP server (real subprocess, read-only) ───────────────────────────────────

def test_mcp_server_exposes_read_only_catalog_tools(erp_path):
    async def probe():
        async with mcp_erp_tools(erp_path) as (tools, call):
            names = {t.name for t in tools}
            found = json.loads(await call("search_products", {"query": "O-Ring 20x2 Viton", "limit": 2}))
            refused = json.loads(await call("delete_product", {"sku": "BRG-6205-2RS"}))
            return names, found, refused
    names, found, refused = asyncio.run(probe())
    assert names == {"search_products", "get_product"}
    assert found["success"] and found["results"][0]["sku"] == "SEA-OR-FKM-20X2"
    assert refused["success"] is False


def test_mcp_tool_cannot_write(erp_path):
    import mcp_server.server as server
    from erp.db import open_db as open_database
    with open_database(erp_path, read_only=True) as connection:
        with pytest.raises(Exception):
            connection.execute("DELETE FROM products")
    assert json.loads(server.get_product("BRG-6205-2RS"))["results"]["stock"] == 420


# ─── API ───────────────────────────────────────────────────────────────────────

@pytest.fixture
def client(tmp_path, erp_path, monkeypatch):
    from app import api
    monkeypatch.setenv("AGENT_DATABASE", str(tmp_path / "agent.db"))
    llm = StubLLM(order(line(1, "SKF 6205-2RSH", 4), line(2, "ball bearing 6205", 2)))
    api.app.state.agent = make_agent(tmp_path, erp_path, llm)
    with TestClient(api.app) as test_client:
        yield test_client
    api.app.state.agent = None


def test_api_review_flow(client):
    created = client.post("/orders/text", json={"text": "order", "sender": "einkauf@kranbau-weser.de"}).json()
    assert created["status"] == "needs_review"
    assert [r["thread_id"] for r in client.get("/review-queue").json()] == [created["thread_id"]]
    thread = created["thread_id"]

    assert client.post(f"/orders/{thread}/decision", json={"approve": True}).status_code == 422   # reviewer header required
    conflict = client.post(f"/orders/{thread}/decision", json={"approve": True}, headers={"X-Reviewer": "anna"})
    assert conflict.status_code == 409
    done = client.post(f"/orders/{thread}/decision", json={"approve": True, "overrides": {"2": "BRG-6205-ZZ"}},
                       headers={"X-Reviewer": "anna"}).json()
    assert done["status"] == "confirmed" and done["doc_id"].startswith("SO-")
    assert [l["sku"] for l in done["proposal"]["lines"]] == ["BRG-6205-2RS", "BRG-6205-ZZ"]
    assert client.get("/review-queue").json() == []


def test_api_upload_and_errors(client):
    upload = client.post("/orders", files={"file": ("po.txt", b"Bitte 4 Stk SKF 6205-2RSH")}, data={"sender": "x@kranbau-weser.de"})
    assert upload.status_code == 200 and upload.json()["proposal"]["customer_id"] == "C001"
    assert client.post("/orders", files={"file": ("empty.txt", b"   ")}).status_code == 400
    assert client.get("/orders/does-not-exist").status_code == 404
