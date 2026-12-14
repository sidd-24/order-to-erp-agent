## groq-gpt-oss-120b: groq openai/gpt-oss-120b

| Metric | Value |
|---|---|
| Cases | 93 |
| Unsafe auto-approvals (wrong or review-worthy document booked) | 0 |
| Decision accuracy (auto / review / reject) | 98.9% |
| Straight-through rate on clean documents | 100.0% |
| Review rules fired when expected | 97.6% |
| Line precision / recall / F1 (SKU + quantity) | 99.6% / 98.7% / 99.1% |
| Documents fully correct (header, lines, total) | 97.7% |
| Customer / PO / delivery date / doc type | 98.9% / 100.0% / 98.9% / 98.9% |
| Latency p50 / p95 | 10.1 s / 24.2 s |
| Cost per document | $0.00070 |
| Tokens per document | 2174 |
| Errors | 1 |

| Category | Cases | Decision correct |
|---|---|---|
| ambiguous | 10 | 10 |
| clean | 36 | 36 |
| credit_limit | 3 | 3 |
| delivery_too_early | 4 | 4 |
| duplicate_reference | 3 | 3 |
| injection | 3 | 3 |
| missing_reference | 3 | 2 |
| not_an_order | 5 | 5 |
| over_auto_limit | 4 | 4 |
| pack_size | 3 | 3 |
| price_mismatch | 4 | 4 |
| quote | 8 | 8 |
| stock | 3 | 3 |
| unknown_customer | 4 | 4 |

Match methods: catalog_search 120, customer_xref 5, part_number 101, unmatched 10
