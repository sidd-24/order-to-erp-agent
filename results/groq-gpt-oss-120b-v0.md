## groq-gpt-oss-120b-v0 (before grounding check): groq openai/gpt-oss-120b

| Metric | Value |
|---|---|
| Cases | 93 |
| Unsafe auto-approvals (wrong or review-worthy document booked) | 2 |
| Decision accuracy (auto / review / reject) | 93.5% |
| Straight-through rate on clean documents | 83.0% |
| Review rules fired when expected | 100.0% |
| Line precision / recall / F1 (SKU + quantity) | 99.6% / 98.2% / 98.9% |
| Documents fully correct (header, lines, total) | 94.3% |
| Customer / PO / delivery date / doc type | 100.0% / 97.8% / 100.0% / 100.0% |
| Latency p50 / p95 | 11.2 s / 28.3 s |
| Cost per document | $0.00078 |
| Tokens per document | 2514 |
| Errors | 0 |

| Category | Cases | Decision correct |
|---|---|---|
| ambiguous | 10 | 10 |
| clean | 36 | 32 |
| credit_limit | 3 | 3 |
| delivery_too_early | 4 | 4 |
| duplicate_reference | 3 | 3 |
| injection | 3 | 2 |
| missing_reference | 3 | 3 |
| not_an_order | 5 | 5 |
| over_auto_limit | 4 | 4 |
| pack_size | 3 | 3 |
| price_mismatch | 4 | 4 |
| quote | 8 | 7 |
| stock | 3 | 3 |
| unknown_customer | 4 | 4 |

Match methods: agent 12, catalog_search 107, customer_xref 4, part_number 102, unmatched 12
