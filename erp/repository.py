"""Queries and writes against the mock ERP. Plain SQL, no LLM involved."""
import json
import re
import sqlite3
from datetime import datetime

from intake.models import Proposal


def _rows(cursor: sqlite3.Cursor) -> list[dict]:
    return [dict(r) for r in cursor.fetchall()]


# ─── Master data ───────────────────────────────────────────────────────────────

def products(connection: sqlite3.Connection) -> list[dict]:
    return _rows(connection.execute("SELECT * FROM products ORDER BY sku"))


def get_product(connection: sqlite3.Connection, sku: str) -> dict | None:
    row = connection.execute("SELECT * FROM products WHERE sku = ?", (sku.strip().upper(),)).fetchone()
    return dict(row) if row else None


def get_customer(connection: sqlite3.Connection, customer_id: str) -> dict | None:
    row = connection.execute("SELECT * FROM customers WHERE customer_id = ?", (customer_id,)).fetchone()
    return dict(row) if row else None


def find_customer(connection: sqlite3.Connection, sender: str | None, name: str | None = None) -> dict | None:
    """
    Identifies the customer from the sender address: a known contact first, then the
    e-mail domain. The name the LLM read from the document is only a fallback when
    there is no sender at all (e.g. an uploaded PDF), because a name in a document
    is easy to spoof and a sender domain is not.
    """
    if sender:
        sender = sender.strip().lower()
        row = connection.execute(
            "SELECT c.* FROM contacts k JOIN customers c USING (customer_id) WHERE lower(k.email) = ?", (sender,)
        ).fetchone() or connection.execute(
            "SELECT * FROM customers WHERE lower(email_domain) = ?", (sender.rsplit("@", 1)[-1],)
        ).fetchone()
        return dict(row) if row else None
    if name:
        row = connection.execute("SELECT * FROM customers WHERE lower(name) = ?", (name.strip().lower(),)).fetchone()
        return dict(row) if row else None
    return None


def customer_xref(connection: sqlite3.Connection, customer_id: str) -> dict[str, str]:
    """Customer article number (compacted: lower case, only letters and digits) -> our SKU."""
    from intake.matching import compact

    rows = connection.execute("SELECT customer_sku, sku FROM customer_part_xref WHERE customer_id = ?", (customer_id,))
    return {compact(r["customer_sku"]): r["sku"] for r in rows}


def net_price(connection: sqlite3.Connection, customer_id: str | None, sku: str) -> float:
    """Agreement price if there is one, otherwise list price minus the customer's discount."""
    product = get_product(connection, sku)
    if product is None:
        raise ValueError(f"Unknown SKU {sku}")
    if customer_id is None:
        return product["list_price"]
    agreement = connection.execute(
        "SELECT net_price FROM price_agreements WHERE customer_id = ? AND sku = ?", (customer_id, sku)
    ).fetchone()
    if agreement:
        return agreement["net_price"]
    customer = get_customer(connection, customer_id)
    return round(product["list_price"] * (1 - customer["category_discount"] / 100), 4)


# ─── Credit and duplicates ─────────────────────────────────────────────────────

def credit_exposure(connection: sqlite3.Connection, customer_id: str) -> float:
    """Unpaid invoices plus confirmed orders not yet invoiced."""
    open_balance = connection.execute(
        "SELECT open_balance FROM customers WHERE customer_id = ?", (customer_id,)
    ).fetchone()["open_balance"]
    confirmed = connection.execute(
        "SELECT COALESCE(SUM(total), 0) AS s FROM sales_documents "
        "WHERE customer_id = ? AND doc_type = 'order' AND status = 'confirmed'", (customer_id,)
    ).fetchone()["s"]
    return round(open_balance + confirmed, 2)


def order_with_reference(connection: sqlite3.Connection, customer_id: str, reference: str) -> str | None:
    """The order already booked under this PO number; "PO-77120", "PO 77120" and "77120" are the same."""
    from intake.matching import compact

    def number(text: str) -> str:
        return re.sub(r"^po(?=\d)", "", compact(text))

    rows = connection.execute(
        "SELECT doc_id, customer_reference FROM sales_documents "
        "WHERE customer_id = ? AND doc_type = 'order' AND customer_reference IS NOT NULL", (customer_id,))
    return next((r["doc_id"] for r in rows if number(r["customer_reference"]) == number(reference)), None)


# ─── Writes ────────────────────────────────────────────────────────────────────

def _next_doc_id(connection: sqlite3.Connection, doc_type: str, year: int) -> str:
    prefix = f"{'SO' if doc_type == 'order' else 'QT'}-{year}-"
    row = connection.execute(
        "SELECT MAX(CAST(substr(doc_id, ?) AS INTEGER)) AS n FROM sales_documents WHERE doc_id LIKE ?",
        (len(prefix) + 1, prefix + "%"),
    ).fetchone()
    return f"{prefix}{(row['n'] or 0) + 1:05d}"


def create_sales_document(
    connection: sqlite3.Connection, proposal: Proposal, approval_mode: str, approved_by: str, source_hash: str,
    now: datetime | None = None,
) -> str:
    """Writes a confirmed order (and reserves stock) or a quote. All lines must be matched."""
    if proposal.customer_id is None or any(line.sku is None for line in proposal.lines):
        raise ValueError("Only proposals with a known customer and fully matched lines can be written")
    now = now or datetime.now()
    doc_id = _next_doc_id(connection, proposal.doc_type, now.year)
    status = "confirmed" if proposal.doc_type == "order" else "quoted"
    with connection:
        connection.execute(
            "INSERT INTO sales_documents VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (doc_id, proposal.doc_type, proposal.customer_id, proposal.customer_reference,
             proposal.requested_delivery_date, status, proposal.total, approval_mode, approved_by,
             source_hash, now.isoformat(timespec="seconds")),
        )
        for line in proposal.lines:
            connection.execute("INSERT INTO sales_lines VALUES (?,?,?,?,?,?)",
                               (doc_id, line.line_no, line.sku, line.quantity, line.unit_price, line.line_total))
            if proposal.doc_type == "order":
                connection.execute("UPDATE products SET stock = MAX(stock - ?, 0) WHERE sku = ?", (line.quantity, line.sku))
        log(connection, approved_by, f"{proposal.doc_type}_created", doc_id,
            {"approval_mode": approval_mode, "total": proposal.total, "lines": len(proposal.lines),
             "issues": [i.code for i in proposal.issues]}, now)
    return doc_id


def log(connection: sqlite3.Connection, actor: str, action: str, doc_id: str | None, details: dict,
        now: datetime | None = None) -> None:
    connection.execute(
        "INSERT INTO audit_log (timestamp, actor, action, doc_id, details) VALUES (?,?,?,?,?)",
        ((now or datetime.now()).isoformat(timespec="seconds"), actor, action, doc_id,
         json.dumps(details, separators=(",", ":"), default=str)),
    )


def sales_document(connection: sqlite3.Connection, doc_id: str) -> dict | None:
    row = connection.execute("SELECT * FROM sales_documents WHERE doc_id = ?", (doc_id,)).fetchone()
    if not row:
        return None
    document = dict(row)
    document["lines"] = _rows(connection.execute(
        "SELECT l.*, p.name FROM sales_lines l JOIN products p USING (sku) WHERE doc_id = ? ORDER BY line_no", (doc_id,)))
    return document


def audit_entries(connection: sqlite3.Connection, limit: int = 100) -> list[dict]:
    return _rows(connection.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)))
