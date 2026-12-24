"""
Business rules that decide whether an order may be written to the ERP without a person.
Plain Python, unit-tested, no LLM. The policy is conservative: a document is only
auto-approved if every line was matched deterministically and no rule fired.
"""
import re
import sqlite3
from collections import Counter
from datetime import date, timedelta

from erp import repository
from intake.matching import base_quantity, compact, description_conflict, unit_fits
from intake.models import ExtractedOrder, Issue, MatchedLine, Proposal

PRICE_TOLERANCE = 0.02      # requested price may differ 2 % from our net price


def price_lines(connection: sqlite3.Connection, customer_id: str | None, lines: list[MatchedLine]) -> list[MatchedLine]:
    priced = []
    for line in lines:
        if line.sku and line.quantity is not None:
            unit_price = repository.net_price(connection, customer_id, line.sku)
            line = line.model_copy(update={"unit_price": unit_price, "line_total": round(unit_price * line.quantity, 2)})
        priced.append(line)
    return priced


def _line_issues(connection: sqlite3.Connection, line: MatchedLine, doc_type: str, ordered: Counter) -> list[Issue]:
    n = line.line_no
    if line.sku is None:
        detail = line.agent_reason or "no catalog product matched"
        return [Issue(code="line_unmatched", severity="review", line_no=n, message=f"Line {n}: {detail}")]
    issues = []
    product = repository.get_product(connection, line.sku)
    if line.method == "agent":
        issues.append(Issue(code="agent_matched", severity="review", line_no=n,
                            message=f"Line {n}: {line.sku} was proposed by the agent ({line.agent_reason}); confirm"))
    base = line.quantity or 0
    exact = base_quantity(line.ordered_quantity, line.ordered_unit, product)
    if not unit_fits(line.ordered_unit, product):
        issues.append(Issue(code="unit_mismatch", severity="review", line_no=n,
                            message=f"Line {n}: ordered in '{line.ordered_unit}', but {line.sku} is sold per {product['unit']}"))
    if line.ordered_quantity <= 0:
        issues.append(Issue(code="quantity_invalid", severity="review", line_no=n, message=f"Line {n}: quantity must be positive"))
    elif abs(exact - base) > 1e-6:
        issues.append(Issue(code="quantity_invalid", severity="review", line_no=n,
                            message=f"Line {n}: {exact:g} {product['unit']} is not a whole number; it would be booked as {base}"))
    elif base % product["pack_size"]:
        issues.append(Issue(code="pack_size", severity="review", line_no=n,
                            message=f"Line {n}: {base} {product['unit']} is not a multiple of the pack size {product['pack_size']}"))
    if 0 < base < product["moq"]:
        issues.append(Issue(code="below_moq", severity="review", line_no=n,
                            message=f"Line {n}: {base} is below the minimum order quantity {product['moq']}"))
    if doc_type == "order" and ordered[line.sku] > product["stock"]:
        issues.append(Issue(code="insufficient_stock", severity="review", line_no=n,
                            message=f"Line {n}: {ordered[line.sku]} ordered in total, {product['stock']} in stock"))
    if line.requested_unit_price is not None and line.unit_price:
        if abs(line.requested_unit_price - line.unit_price) > PRICE_TOLERANCE * line.unit_price:
            issues.append(Issue(code="price_mismatch", severity="review", line_no=n,
                                message=f"Line {n}: customer expects {line.requested_unit_price:.2f}, net price is {line.unit_price:.2f}"))
    return issues


def conflict_issues(connection: sqlite3.Connection, lines: list[MatchedLine]) -> list[Issue]:
    """A line whose article number and description point to different products."""
    products = repository.products(connection)
    issues = []
    for line in lines:
        if other := description_conflict(line, products):
            issues.append(Issue(code="description_conflict", severity="review", line_no=line.line_no,
                                message=f"Line {line.line_no}: number points to {line.sku}, but '{line.description}' "
                                        f"fits {other.sku} ({other.name})"))
    return issues


def _numbers(text: str) -> set[float]:
    """Every number in the text, read both the German (1.000,5) and the English way (1,000.5)."""
    numbers = set()
    for token in re.findall(r"\d+(?:[.,]\d+)*", text):
        for plain in (token.replace(".", "").replace(",", "."), token.replace(",", "")):
            try:
                numbers.add(float(plain))
            except ValueError:      # a date such as 20.11.2026
                pass
    return numbers


def grounding_issues(extracted: ExtractedOrder, lines: list[MatchedLine], source_text: str) -> list[Issue]:
    """
    Every identifier and quantity the LLM extracted must appear in the document. One that is not
    in the source was misread or invented, and nothing downstream would notice.
    """
    source = compact(source_text)
    numbers = _numbers(source_text)
    issues = []
    if extracted.customer_reference and compact(extracted.customer_reference) not in source:
        issues.append(Issue(code="reference_not_in_document", severity="review",
                            message=f"Reference '{extracted.customer_reference}' does not appear in the document"))
    for line in lines:
        if line.ordered_quantity not in numbers:
            issues.append(Issue(code="quantity_not_in_document", severity="review", line_no=line.line_no,
                                message=f"Line {line.line_no}: quantity {line.ordered_quantity:g} does not appear in the document"))
        if line.method in ("customer_xref", "part_number"):
            missing = [r for r in line.references if compact(r) not in source]
            if missing:
                issues.append(Issue(code="identifier_not_in_document", severity="review", line_no=line.line_no,
                                    message=f"Line {line.line_no}: {', '.join(missing)} does not appear in the document"))
    return issues


def evaluate(
    connection: sqlite3.Connection, extracted: ExtractedOrder, customer: dict | None, lines: list[MatchedLine],
    today: date, source_text: str | None = None, sender_known: bool = True,
) -> Proposal:
    doc_type = "quote" if extracted.document_type == "quote_request" else "order"
    customer_id = customer["customer_id"] if customer else None
    lines = price_lines(connection, customer_id, lines)
    total = round(sum(line.line_total or 0 for line in lines), 2)
    issues: list[Issue] = []

    if extracted.document_type == "other" or not lines:
        issues.append(Issue(code="not_an_order", severity="block", message="The document contains no order or quote request"))
        return Proposal(doc_type=doc_type, customer_id=customer_id, customer_name=customer["name"] if customer else extracted.customer_name,
                        customer_reference=extracted.customer_reference, requested_delivery_date=extracted.requested_delivery_date,
                        lines=lines, total=total, issues=issues, decision="reject")

    if customer is None:
        issues.append(Issue(code="customer_unknown", severity="review",
                            message=f"Sender is not a known customer (document names '{extracted.customer_name}')"))
    elif not sender_known:
        issues.append(Issue(code="customer_not_verified", severity="review",
                            message=f"No sender address: {customer['name']} is only named in the document"))
    ordered = Counter()     # per product, because the same product can be on several lines
    for line in lines:
        ordered[line.sku] += line.quantity or 0
    for line in lines:
        issues.extend(_line_issues(connection, line, doc_type, ordered))
    issues.extend(conflict_issues(connection, lines))
    if source_text is not None:
        issues.extend(grounding_issues(extracted, lines, source_text))

    if doc_type == "order":
        if not extracted.customer_reference:
            issues.append(Issue(code="missing_reference", severity="review", message="Order has no customer PO number"))
        elif customer and (existing := repository.order_with_reference(connection, customer_id, extracted.customer_reference)):
            issues.append(Issue(code="duplicate_reference", severity="block",
                                message=f"PO {extracted.customer_reference} already booked as {existing}"))
        if customer:
            if total > customer["auto_approve_limit"]:
                issues.append(Issue(code="over_auto_limit", severity="review",
                                    message=f"Total {total:.2f} EUR exceeds the auto-approval limit {customer['auto_approve_limit']:.0f} EUR"))
            exposure = repository.credit_exposure(connection, customer_id)
            if exposure + total > customer["credit_limit"]:
                issues.append(Issue(code="credit_limit", severity="block",
                                    message=f"Exposure {exposure:.2f} + {total:.2f} EUR exceeds credit limit {customer['credit_limit']:.0f} EUR"))

    if extracted.requested_delivery_date:
        try:
            requested = date.fromisoformat(extracted.requested_delivery_date)
            lead = max((repository.get_product(connection, l.sku)["lead_time_days"] for l in lines if l.sku), default=0)
            if requested < today + timedelta(days=lead):
                issues.append(Issue(code="delivery_too_early", severity="review",
                                    message=f"Requested {requested}, earliest possible {today + timedelta(days=lead)}"))
        except ValueError:
            issues.append(Issue(code="delivery_date_invalid", severity="review",
                                message=f"Unreadable delivery date '{extracted.requested_delivery_date}'"))

    decision = "auto_approve" if not issues else "human_review"
    return Proposal(doc_type=doc_type, customer_id=customer_id, customer_name=customer["name"] if customer else extracted.customer_name,
                    customer_reference=extracted.customer_reference, requested_delivery_date=extracted.requested_delivery_date,
                    lines=lines, total=total, issues=issues, decision=decision)
