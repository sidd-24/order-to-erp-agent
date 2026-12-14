-- Mock ERP of a mid-sized industrial parts distributor (MRO: bearings, fasteners,
-- hydraulics, seals, pneumatics, tools, safety gear).

CREATE TABLE IF NOT EXISTS products (
    sku               TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    manufacturer_part TEXT,
    category          TEXT NOT NULL,
    unit              TEXT NOT NULL,              -- pc, m, pair
    pack_size         INTEGER NOT NULL DEFAULT 1, -- order quantity must be a multiple of this
    moq               INTEGER NOT NULL DEFAULT 1, -- minimum order quantity in base units
    list_price        REAL NOT NULL,              -- EUR per base unit
    stock             INTEGER NOT NULL,
    lead_time_days    INTEGER NOT NULL,           -- days until delivery when in stock
    aliases           TEXT NOT NULL DEFAULT ''    -- ';'-separated alternative names (incl. German)
);

CREATE TABLE IF NOT EXISTS customers (
    customer_id         TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    email_domain        TEXT NOT NULL,
    delivery_address    TEXT NOT NULL,
    credit_limit        REAL NOT NULL,
    open_balance        REAL NOT NULL,           -- invoiced but unpaid
    auto_approve_limit  REAL NOT NULL,           -- orders above this always need a human
    category_discount   REAL NOT NULL DEFAULT 0  -- % off list price
);

CREATE TABLE IF NOT EXISTS contacts (
    email       TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(customer_id),
    name        TEXT NOT NULL
);

-- Customer's own article numbers for our products
CREATE TABLE IF NOT EXISTS customer_part_xref (
    customer_id  TEXT NOT NULL REFERENCES customers(customer_id),
    customer_sku TEXT NOT NULL,
    sku          TEXT NOT NULL REFERENCES products(sku),
    PRIMARY KEY (customer_id, customer_sku)
);

-- Negotiated net prices that override list price minus discount
CREATE TABLE IF NOT EXISTS price_agreements (
    customer_id TEXT NOT NULL REFERENCES customers(customer_id),
    sku         TEXT NOT NULL REFERENCES products(sku),
    net_price   REAL NOT NULL,
    PRIMARY KEY (customer_id, sku)
);

CREATE TABLE IF NOT EXISTS sales_documents (
    doc_id                  TEXT PRIMARY KEY,
    doc_type                TEXT NOT NULL CHECK (doc_type IN ('order', 'quote')),
    customer_id             TEXT NOT NULL REFERENCES customers(customer_id),
    customer_reference      TEXT,
    requested_delivery_date TEXT,
    status                  TEXT NOT NULL,      -- confirmed, quoted
    total                   REAL NOT NULL,
    approval_mode           TEXT NOT NULL CHECK (approval_mode IN ('auto', 'human')),
    approved_by             TEXT NOT NULL,
    source_hash             TEXT NOT NULL,
    created_at              TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_order_reference
    ON sales_documents (customer_id, customer_reference)
    WHERE doc_type = 'order' AND customer_reference IS NOT NULL;

CREATE TABLE IF NOT EXISTS sales_lines (
    doc_id     TEXT NOT NULL REFERENCES sales_documents(doc_id),
    line_no    INTEGER NOT NULL,
    sku        TEXT NOT NULL REFERENCES products(sku),
    quantity   INTEGER NOT NULL,
    unit_price REAL NOT NULL,
    line_total REAL NOT NULL,
    PRIMARY KEY (doc_id, line_no)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    actor     TEXT NOT NULL,     -- agent, reviewer name, or mcp:<tool>
    action    TEXT NOT NULL,
    doc_id    TEXT,
    details   TEXT NOT NULL      -- JSON
);
