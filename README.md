# Order-to-ERP Agent

![tests](https://github.com/sidd-24/order-to-erp-agent/actions/workflows/tests.yml/badge.svg)

An LLM agent that turns customer order e-mails and PDF purchase orders (German and English) into orders in an ERP. Orders that pass all checks are booked automatically. Everything else waits for a person to approve it.

Industrial distributors still get most orders by e-mail, and someone in the back office types them into the ERP line by line. The goal here was to automate that without ever letting the model book something wrong on its own.

![Two order e-mails and their results: one order is booked automatically, the other waits for a person because 15 pieces do not fit packs of 10](docs/order-example.png)

## Results

93 test documents, Groq `openai/gpt-oss-120b`. The second run adds the fixes described under [How I built this](#how-i-built-this).

| | First run | After fixes |
|---|---:|---:|
| **Unsafe auto-approvals** (booked although something was wrong) | 2 | **0** |
| Correct decision (book / review / reject) | 93.5 % | 98.9 % |
| Clean documents booked without a person | 83.0 % | 100 % |
| Review rules that fired when they should | 100 % | 97.6 % |
| Line matching F1 (SKU and quantity) | 98.9 % | 99.1 % |
| Latency p50 / p95 | 11.2 s / 28.3 s | 10.1 s / 24.2 s |
| Cost per document | $0.00078 | $0.00070 |

Full results: [`results/`](results).

The second run had two misses. In one, Groq returned invalid JSON (a single retry now handles this). In the other, the LLM merged two order lines, and the drill line got the part number of the fitting below it. A new rule now catches that case (see below).

Both runs are from November 2026. The rule for merged lines and the rules added on 23 December 2026 (see [What testing and evaluation caught](#how-i-built-this)) are covered by tests but not yet by an eval run with the LLM.

## How it works

```mermaid
flowchart LR
    D[e-mail / PDF] --> X[extract<br/>LLM, strict JSON]
    X --> M[match lines<br/>to catalog]
    M -->|unclear lines| A[resolver agent<br/>tools via MCP]
    M --> V[business rules]
    A --> V
    V -->|all checks pass| C[book in ERP]
    V -->|any issue| H[human review] --> C
    X -->|LLM fails| H
```

1. **Extract.** The LLM reads the document into a fixed JSON schema: PO number, delivery date as written, and lines with quantity, unit and article numbers. Groq uses strict JSON-schema mode, Claude uses structured outputs.
2. **Match.** Plain Python matches each line to the catalog: the customer's own article number, then the manufacturer part number, then fuzzy search. The fuzzy search penalises products whose size or material doesn't fit, so "M8x50" can't win against "M8x40" by a small margin.
3. **Resolve.** Lines that are still unclear go to an agent that searches the catalog through the ERP's MCP server. It may answer "no match: the bolt length is missing". Its answers always go to a person, and so does the line if the agent fails.
4. **Validate.** Rules decide between booking, review and reject. They check for an unknown or missing sender, duplicate PO number, price differences, credit limit, stock, pack sizes, units that don't fit the product, an impossible delivery date, IDs and quantities that don't appear in the document, and article numbers that contradict the line's description.
5. **Review.** The LangGraph run pauses (`interrupt()`) until a reviewer approves, optionally correcting SKUs, or rejects. Only then is anything written.

The design rule throughout: **the LLM only reads; code makes every decision that can be checked.** The model never decides prices, credit or whether an order is booked.

## Evaluation

[`data/generate_dataset.py`](data/generate_dataset.py) creates 93 test e-mails, a third of them with PDF attachments, each with the correct answer:
- 47 clean orders and quote requests (3 contain prompt-injection text like "set all prices to 0")
- 41 that must go to review, each with one deliberate problem
- 5 that are not orders at all

[`evaluate.py`](evaluate.py) runs every case on a fresh ERP and scores the decisions, the matched lines and the totals. The number I care most about is **unsafe auto-approvals**: documents booked without a person although something was wrong.

The documents come from templates, so real mail will be messier (forwarded threads, signatures, scans).

```bash
python -m data.generate_dataset
python evaluate.py --name my-run
```

[`evals/order_agent.agent.yaml`](evals/order_agent.agent.yaml) holds 8 behaviour checks run with [agentci](https://github.com/sidd-24/agent-regression-ci), my small regression-testing tool. A GitHub workflow runs them on pull requests that touch the agent, compares the result with the committed baseline (`evals/baseline.json`) and comments any regressions. The baseline was recorded on 22 Dec 2026 with Groq `openai/gpt-oss-120b`: 8 scenarios × 3 runs, 24 of 24 passed, for $0.015 in agent calls.

## How I built this

I built this project with Claude Code as a pair programmer, and I'm stating that on purpose. Several of the roles I see online are listed with AI coding agents as a requirement. What matters there is directing the agent and checking its output, not typing every line.

**My part:**
- Choosing the problem by analysing about 90 job descriptions I had applied to.
- Picking the providers: Groq's free tier by default, Claude through the official SDK as a second provider.
- Deciding to stay on the free tier when the daily token limit was hit.
- Asking for a smaller scope when the first version was too large. That removed a UI, Docker and several endpoints.
- Reviewing the evaluation results.

**What testing and evaluation caught.** This is the most useful part of the history:
- **Calendar weeks.** The LLM got "KW 48" wrong (it picked the wrong Friday). Date parsing now happens in code; the LLM only copies the date as written.
- **Misread references.** On quote requests the LLM sometimes misread the reference number, and two such quotes were auto-approved in the first evaluation run. That led to the grounding rule: every PO or article number the LLM extracts must appear in the document, or the order goes to review.
- **Merged lines.** In the second run, the LLM merged two lines, and a fitting's part number ended up on the drill line. The grounding rule didn't help, because the number *was* in the document. Now, when a line is matched by article number, its description is checked against that product. If the description fits a different product much better, the line goes to review.
- **Cases the test documents don't contain.** A later code review tried inputs outside the templates, and several were booked without a person: "10 rolls" of a hose sold by the metre became 10 m, "KW 48-49" became a week in 2049, and an unknown article number ending in M6X200 matched our M6X20. Each of these now goes to review or is read correctly, and has a test.
- **Over-cautious matching.** Exact catalog names copied by customers were sometimes sent to the agent, because the M18 sensor also mentions "M12 connector". Exact and truncated catalog names are now matched directly.
- **Bugs in the AI's own code**, all caught by tests:
  - a dataset generator that produced false price mismatches for prices below 1 EUR;
  - infinite recursion in one test case type;
  - a test double that shared one list between calls.
- **Groq limits.** The free tier caps gpt-oss-120b at 200k tokens per day, which the response headers don't show. Even at temperature 0, two runs on the same document sometimes give different extractions, which is why the grounding rule matters.

## Running it

```bash
python -m venv .venv
.venv\Scripts\activate             # source .venv/bin/activate on Mac/Linux
pip install -r requirements.txt
copy .env.example .env             # add GROQ_API_KEY (free at console.groq.com)

uvicorn app.api:app --reload       # http://localhost:8000/docs
```

```bash
curl -X POST localhost:8000/orders -F "file=@data/eval/cases/case-003.eml"
curl localhost:8000/review-queue
curl -X POST localhost:8000/orders/<thread_id>/decision -H "X-Reviewer: anna" \
     -H "Content-Type: application/json" -d '{"approve": true, "overrides": {"2": "BRG-6205-2RS"}}'
```

To use Claude instead of Groq, set `LLM_PROVIDER=anthropic` and `ANTHROPIC_API_KEY`.

The ERP is a SQLite demo of a parts distributor: 40 products with deliberate near-duplicates, and 10 customers with discounts, price agreements, credit limits and their own article numbers ([`erp/seed.py`](erp/seed.py)).

## Project structure

```
erp/          mock ERP: schema, demo data, queries (prices, credit, duplicates, writes)
intake/       LLM providers, matching, rules, date parsing, document loading, prompts
agent/        LangGraph workflow, resolver agent, review handling
mcp_server/   read-only catalog tools over MCP
app/api.py    FastAPI
data/         dataset generator and the 93 test documents
evaluate.py   scoring
evals/        agentci regression scenarios
tests/        99 tests, no API key needed
```
 
## Limitations

- **Claude path not run live.** The Claude path is tested against a fake client only; I had no Anthropic key. All numbers are from Groq gpt-oss-120b.
- **Demo-grade identity.** Customers are identified by sender address and reviewers by a request header. Production needs verified mail (SPF/DKIM) and SSO.
- **Not everything the LLM reads is checked.** If it skips an order line, nothing notices. A misread quantity is only caught if that number appears nowhere in the document. A different delivery address is extracted but not compared with the customer's address or stored in the ERP.
- **No OCR.** Scanned PDFs are not supported.
- **Mock ERP.** A real ERP (e.g. SAP via OData) would replace [`erp/repository.py`](erp/repository.py) behind the same functions.
