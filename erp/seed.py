"""
Demo ERP data for "Nordhafen Industriebedarf GmbH", a fictional industrial parts
distributor in northern Germany. The catalog contains deliberate near-neighbours
(6205-2RS vs 6205-ZZ, M8x40 stainless vs zinc, O-ring NBR vs FKM) because that is
where order entry goes wrong in practice.

Run:  python -m erp.seed
"""
import json
import sqlite3
from datetime import date, datetime, timedelta

from erp.db import connect, create_schema, database_path

# sku, name, manufacturer_part, category, unit, pack_size, moq, list_price, stock, lead_time_days, aliases
PRODUCTS = [
    ("BRG-6204-2RS", "Deep groove ball bearing 6204-2RS, 20x47x14 mm", "SKF 6204-2RSH", "Bearings", "pc", 1, 1, 6.40, 380, 2,
     "Rillenkugellager 6204 2RS;6204 2RS bearing"),
    ("BRG-6205-2RS", "Deep groove ball bearing 6205-2RS, 25x52x15 mm", "SKF 6205-2RSH", "Bearings", "pc", 1, 1, 7.90, 420, 2,
     "Rillenkugellager 6205 2RS;6205 2RS bearing"),
    ("BRG-6205-ZZ", "Deep groove ball bearing 6205-ZZ (metal shields), 25x52x15 mm", "SKF 6205-2Z", "Bearings", "pc", 1, 1, 7.20, 150, 2,
     "Rillenkugellager 6205 ZZ;Rillenkugellager 6205 2Z;6205 ZZ bearing"),
    ("BRG-6206-2RS", "Deep groove ball bearing 6206-2RS, 30x62x16 mm", "SKF 6206-2RSH", "Bearings", "pc", 1, 1, 9.80, 260, 2,
     "Rillenkugellager 6206 2RS"),
    ("BRG-6305-2RS", "Deep groove ball bearing 6305-2RS, 25x62x17 mm", "SKF 6305-2RSH", "Bearings", "pc", 1, 1, 12.50, 90, 3,
     "Rillenkugellager 6305 2RS"),
    ("BRG-UCP205", "Pillow block bearing unit UCP205, 25 mm bore", "FYH UCP205", "Bearings", "pc", 1, 1, 18.90, 60, 3,
     "Stehlagereinheit UCP205;Stehlager UCP 205"),
    ("BRG-22210-E", "Spherical roller bearing 22210 E, 50x90x23 mm", "SKF 22210 E", "Bearings", "pc", 1, 1, 64.00, 24, 5,
     "Pendelrollenlager 22210 E"),

    ("FST-M8X40-A2", "Hex head bolt ISO 4017 M8x40, stainless A2-70", None, "Fasteners", "pc", 100, 100, 0.21, 6000, 2,
     "Sechskantschraube M8x40 A2;Sechskantschraube DIN 933 M8x40 VA;hex bolt M8x40 stainless"),
    ("FST-M8X50-A2", "Hex head bolt ISO 4017 M8x50, stainless A2-70", None, "Fasteners", "pc", 100, 100, 0.24, 4200, 2,
     "Sechskantschraube M8x50 A2;Sechskantschraube DIN 933 M8x50 VA;hex bolt M8x50 stainless"),
    ("FST-M10X40-A2", "Hex head bolt ISO 4017 M10x40, stainless A2-70", None, "Fasteners", "pc", 100, 100, 0.33, 3800, 2,
     "Sechskantschraube M10x40 A2;Sechskantschraube DIN 933 M10x40 VA"),
    ("FST-M8X40-88Z", "Hex head bolt ISO 4017 M8x40, steel 8.8 zinc plated", None, "Fasteners", "pc", 100, 100, 0.09, 9000, 2,
     "Sechskantschraube M8x40 8.8 verzinkt;hex bolt M8x40 zinc plated"),
    ("FST-NUT-M8-A2", "Hex nut ISO 4032 M8, stainless A2", None, "Fasteners", "pc", 200, 200, 0.07, 15000, 2,
     "Sechskantmutter M8 A2;Mutter M8 VA"),
    ("FST-WSH-M8-A2", "Flat washer ISO 7089 8.4 mm for M8, stainless A2", None, "Fasteners", "pc", 200, 200, 0.04, 20000, 2,
     "Unterlegscheibe M8 A2;Scheibe 8,4 VA"),
    ("FST-SHCS-M6X20", "Socket head cap screw ISO 4762 M6x20, 12.9 black", None, "Fasteners", "pc", 100, 100, 0.12, 8000, 2,
     "Zylinderschraube M6x20 12.9;Innensechskantschraube M6x20"),

    ("HYD-HOSE-2SN-DN12", "Hydraulic hose 2SN DN12 (1/2 inch), 400 bar", None, "Hydraulics", "m", 1, 5, 6.80, 900, 3,
     "Hydraulikschlauch 2SN DN12;Hydraulikschlauch 1/2 Zoll"),
    ("HYD-HOSE-2SN-DN10", "Hydraulic hose 2SN DN10 (3/8 inch), 330 bar", None, "Hydraulics", "m", 1, 5, 5.90, 700, 3,
     "Hydraulikschlauch 2SN DN10;Hydraulikschlauch 3/8 Zoll"),
    ("HYD-ADP-G12-G38", "Reducing adapter BSP G1/2 male to G3/8 female, zinc plated steel", None, "Hydraulics", "pc", 1, 1, 3.40, 500, 2,
     "Reduzieradapter G1/2 auf G3/8;Adapter 1/2 auf 3/8 BSP"),
    ("HYD-FIT-DKOL-12L", "Hose fitting DKOL 12L straight, for DN10 hose", None, "Hydraulics", "pc", 1, 1, 4.10, 350, 3,
     "Pressarmatur DKOL 12L;Schlaucharmatur 12L"),
    ("HYD-BALLV-G12", "Hydraulic ball valve G1/2, 2-way, 500 bar", "Hydac KHB-G1/2", "Hydraulics", "pc", 1, 1, 39.00, 40, 5,
     "Kugelhahn G1/2 Hydraulik"),

    ("SEA-OR-NBR-20X2", "O-ring 20x2 mm, NBR 70 Shore A", None, "Seals", "pc", 50, 50, 0.09, 10000, 2,
     "O-Ring 20x2 NBR;Dichtring 20x2 NBR70"),
    ("SEA-OR-FKM-20X2", "O-ring 20x2 mm, FKM 75 Shore A (Viton)", None, "Seals", "pc", 50, 50, 0.38, 3000, 2,
     "O-Ring 20x2 FKM;O-Ring 20x2 Viton"),
    ("SEA-OR-NBR-25X3", "O-ring 25x3 mm, NBR 70 Shore A", None, "Seals", "pc", 50, 50, 0.12, 6000, 2,
     "O-Ring 25x3 NBR"),
    ("SEA-RWDR-35X52X7", "Radial shaft seal 35x52x7 BASL, NBR", None, "Seals", "pc", 1, 1, 1.95, 800, 2,
     "Wellendichtring 35x52x7;Simmerring 35x52x7"),

    ("PNE-CYL-32X100", "Pneumatic cylinder ISO 15552, bore 32 mm, stroke 100 mm", "Festo DSBC-32-100-PPVA-N3", "Pneumatics", "pc", 1, 1, 74.00, 18, 4,
     "Pneumatikzylinder 32x100;Normzylinder 32/100"),
    ("PNE-CYL-40X200", "Pneumatic cylinder ISO 15552, bore 40 mm, stroke 200 mm", "Festo DSBC-40-200-PPVA-N3", "Pneumatics", "pc", 1, 1, 92.00, 10, 4,
     "Pneumatikzylinder 40x200;Normzylinder 40/200"),
    ("PNE-QS-G14-8", "Push-in fitting straight, 8 mm tube, G1/4", "Festo QS-G1/4-8", "Pneumatics", "pc", 10, 10, 1.65, 2000, 2,
     "Steckverschraubung 8 mm G1/4;Steckanschluss QS 8"),
    ("PNE-TUBE-PU-8", "Polyurethane tubing 8x5.5 mm, blue, sold in 25 m rolls", None, "Pneumatics", "m", 25, 25, 0.85, 3000, 2,
     "PU-Schlauch 8 mm blau;Pneumatikschlauch 8x5,5"),
    ("PNE-VALVE-52-G14", "Solenoid valve 5/2, G1/4, 24 V DC", "Festo VUVG-L14-M52", "Pneumatics", "pc", 1, 1, 68.00, 25, 5,
     "Magnetventil 5/2 G1/4 24V"),

    ("CUT-DRL-HSSE-8.5", "Twist drill HSS-E DIN 338, diameter 8.5 mm", None, "Cutting tools", "pc", 10, 10, 1.90, 1500, 2,
     "Spiralbohrer HSS-E 8,5 mm;Bohrer 8,5 HSSE"),
    ("CUT-DRL-HSSE-6.8", "Twist drill HSS-E DIN 338, diameter 6.8 mm", None, "Cutting tools", "pc", 10, 10, 1.40, 1200, 2,
     "Spiralbohrer HSS-E 6,8 mm;Bohrer 6,8 HSSE"),
    ("CUT-TAP-M10", "Machine tap M10, HSS-E, form C", None, "Cutting tools", "pc", 1, 1, 14.50, 200, 3,
     "Maschinengewindebohrer M10;Gewindebohrer M10"),
    ("CUT-DISC-125", "Cutting disc 125x1.0 mm for stainless steel", None, "Cutting tools", "pc", 25, 25, 0.95, 5000, 2,
     "Trennscheibe 125x1 Inox"),

    ("SAF-GLV-C-9", "Cut-resistant gloves level C (EN 388), size 9", None, "Safety", "pair", 12, 12, 3.20, 1400, 2,
     "Schnittschutzhandschuhe Gr. 9;Schnittschutzhandschuh Groesse 9"),
    ("SAF-GLV-C-10", "Cut-resistant gloves level C (EN 388), size 10", None, "Safety", "pair", 12, 12, 3.20, 1100, 2,
     "Schnittschutzhandschuhe Gr. 10;Schnittschutzhandschuh Groesse 10"),
    ("SAF-GLASS-CLR", "Safety glasses EN 166, clear lens", None, "Safety", "pc", 10, 10, 2.90, 900, 2,
     "Schutzbrille klar"),
    ("SAF-EARPLUG-200", "Ear plugs SNR 37 dB, dispenser box of 200 pairs", None, "Safety", "pc", 1, 1, 24.00, 300, 2,
     "Gehoerschutzstoepsel Spenderbox 200"),

    ("LUB-GREASE-LI2", "Lithium grease NLGI 2, 400 g cartridge", None, "Lubricants", "pc", 12, 12, 4.60, 1200, 2,
     "Mehrzweckfett Kartusche 400 g;Lithiumfett NLGI 2"),
    ("ELE-SENS-M12", "Inductive proximity sensor M12, PNP NO, 4 mm range, M12 connector", "ifm IFS204", "Electrical", "pc", 1, 1, 29.00, 140, 3,
     "Induktiver Sensor M12 PNP;Naeherungsschalter M12"),
    ("ELE-SENS-M18", "Inductive proximity sensor M18, PNP NO, 8 mm range, M12 connector", "ifm IGS204", "Electrical", "pc", 1, 1, 33.00, 80, 3,
     "Induktiver Sensor M18 PNP;Naeherungsschalter M18"),
    ("ELE-CABLE-M12-5M", "Sensor cable M12 4-pin, straight, 5 m PUR", None, "Electrical", "pc", 1, 1, 8.40, 400, 2,
     "Sensorkabel M12 5 m;Anschlussleitung M12 5m"),
]

# customer_id, name, email_domain, delivery_address, credit_limit, open_balance, auto_approve_limit, category_discount
CUSTOMERS = [
    ("C001", "Kranbau Weser GmbH", "kranbau-weser.de", "Hafenstrasse 12, 28217 Bremen", 50000, 12000, 5000, 8),
    ("C002", "Brandt Lebensmitteltechnik GmbH", "brandt-lt.de", "Industriestrasse 4, 26135 Oldenburg", 30000, 4000, 3000, 5),
    ("C003", "Hansa Agrar Service KG", "hansa-agrar.de", "Am Speicher 7, 27283 Verden", 15000, 13800, 2000, 3),
    ("C004", "Petersen Verpackungsmaschinen GmbH", "petersen-vm.de", "Werftstrasse 30, 24148 Kiel", 80000, 20000, 10000, 10),
    ("C005", "Stahlwerk Ems Instandhaltung GmbH", "stahlwerk-ems.de", "Huettenweg 1, 26871 Papenburg", 120000, 30000, 15000, 12),
    ("C006", "Fischer Foerdertechnik GmbH & Co. KG", "fischer-foerdertechnik.de", "Gewerbering 18, 21079 Hamburg", 40000, 0, 4000, 6),
    ("C007", "Lindner Windservice GmbH", "lindner-wind.de", "Deichweg 3, 25813 Husum", 60000, 8000, 6000, 7),
    ("C008", "Meyer Metallbau e.K.", "meyer-metallbau.de", "Schmiedegasse 2, 27749 Delmenhorst", 8000, 1500, 1500, 0),
    ("C009", "Aquatec Pumpen GmbH", "aquatec-pumpen.de", "Pumpenring 9, 49074 Osnabrueck", 45000, 9000, 5000, 5),
    ("C010", "Rhein-Ruhr Logistik Center GmbH", "rrlc-logistik.de", "Hafenallee 55, 47119 Duisburg", 25000, 2000, 2500, 4),
]

CONTACTS = [
    ("einkauf@kranbau-weser.de", "C001", "Einkauf Kranbau Weser"),
    ("j.hoffmann@kranbau-weser.de", "C001", "Jana Hoffmann"),
    ("purchasing@brandt-lt.de", "C002", "Purchasing Brandt"),
    ("m.koch@hansa-agrar.de", "C003", "Malte Koch"),
    ("einkauf@petersen-vm.de", "C004", "Einkauf Petersen"),
    ("instandhaltung@stahlwerk-ems.de", "C005", "Instandhaltung Stahlwerk Ems"),
    ("t.wagner@stahlwerk-ems.de", "C005", "Tobias Wagner"),
    ("bestellung@fischer-foerdertechnik.de", "C006", "Bestellung Fischer"),
    ("service@lindner-wind.de", "C007", "Service Lindner"),
    ("info@meyer-metallbau.de", "C008", "Uwe Meyer"),
    ("procurement@aquatec-pumpen.de", "C009", "Procurement Aquatec"),
    ("dispo@rrlc-logistik.de", "C010", "Disposition RRLC"),
]

# The customer's own article numbers (customer_id, customer_sku, our sku)
CUSTOMER_PART_XREF = [
    ("C001", "KW-100234", "BRG-6205-2RS"), ("C001", "KW-100235", "BRG-6206-2RS"), ("C001", "KW-200118", "FST-M8X40-A2"),
    ("C001", "KW-200119", "FST-NUT-M8-A2"), ("C001", "KW-300410", "HYD-HOSE-2SN-DN12"), ("C001", "KW-300415", "HYD-ADP-G12-G38"),
    ("C004", "PVM-48811", "PNE-CYL-32X100"), ("C004", "PVM-48812", "PNE-QS-G14-8"), ("C004", "PVM-48820", "PNE-TUBE-PU-8"),
    ("C004", "PVM-48830", "PNE-VALVE-52-G14"), ("C004", "PVM-51002", "ELE-SENS-M12"), ("C004", "PVM-51010", "ELE-CABLE-M12-5M"),
    ("C005", "SWE-0007731", "BRG-22210-E"), ("C005", "SWE-0007740", "BRG-UCP205"), ("C005", "SWE-0009120", "LUB-GREASE-LI2"),
    ("C005", "SWE-0011003", "SAF-GLV-C-10"), ("C005", "SWE-0011004", "SAF-GLV-C-9"), ("C005", "SWE-0012500", "CUT-DISC-125"),
    ("C009", "AQ-SEAL-35", "SEA-RWDR-35X52X7"), ("C009", "AQ-OR-2020", "SEA-OR-NBR-20X2"), ("C009", "AQ-OR-2020V", "SEA-OR-FKM-20X2"),
    ("C009", "AQ-BRG-6305", "BRG-6305-2RS"), ("C009", "AQ-BRG-6204", "BRG-6204-2RS"),
]

# Negotiated net prices (customer_id, sku, net EUR per base unit)
PRICE_AGREEMENTS = [
    ("C001", "FST-M8X40-A2", 0.17),
    ("C004", "PNE-CYL-32X100", 62.00),
    ("C005", "BRG-6205-2RS", 6.50),
    ("C005", "BRG-22210-E", 52.00),
    ("C009", "SEA-RWDR-35X52X7", 1.60),
]

# Orders already in the ERP, so duplicate customer references can be detected
EXISTING_ORDERS = [
    # doc_id, customer_id, customer_reference, days_ago, [(sku, qty)]
    ("SO-2026-00412", "C001", "4500018832", 9, [("BRG-6205-2RS", 20), ("FST-M8X40-A2", 500)]),
    ("SO-2026-00415", "C005", "PO-77120", 4, [("BRG-UCP205", 6)]),
    ("SO-2026-00419", "C009", "AQ-2026-0311", 2, [("SEA-RWDR-35X52X7", 100)]),
]


def net_price(customer: tuple, product: tuple, agreements: dict) -> float:
    """Price rule shared by seeding and the repository: agreement price, else list minus customer discount."""
    sku, list_price = product[0], product[7]
    if (customer[0], sku) in agreements:
        return agreements[(customer[0], sku)]
    return round(list_price * (1 - customer[7] / 100), 4)


def build(connection: sqlite3.Connection, today: date | None = None) -> None:
    today = today or date.today()
    create_schema(connection)
    for table in ("audit_log", "sales_lines", "sales_documents", "price_agreements", "customer_part_xref",
                  "contacts", "customers", "products"):
        connection.execute(f"DELETE FROM {table}")
    connection.executemany("INSERT INTO products VALUES (?,?,?,?,?,?,?,?,?,?,?)", PRODUCTS)
    connection.executemany("INSERT INTO customers VALUES (?,?,?,?,?,?,?,?)", CUSTOMERS)
    connection.executemany("INSERT INTO contacts VALUES (?,?,?)", CONTACTS)
    connection.executemany("INSERT INTO customer_part_xref VALUES (?,?,?)", CUSTOMER_PART_XREF)
    connection.executemany("INSERT INTO price_agreements VALUES (?,?,?)", PRICE_AGREEMENTS)

    products = {p[0]: p for p in PRODUCTS}
    customers = {c[0]: c for c in CUSTOMERS}
    agreements = {(a[0], a[1]): a[2] for a in PRICE_AGREEMENTS}
    for doc_id, customer_id, reference, days_ago, lines in EXISTING_ORDERS:
        created = datetime.combine(today - timedelta(days=days_ago), datetime.min.time()).isoformat()
        priced = [(sku, qty, net_price(customers[customer_id], products[sku], agreements)) for sku, qty in lines]
        total = round(sum(qty * price for _, qty, price in priced), 2)
        connection.execute(
            "INSERT INTO sales_documents VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (doc_id, "order", customer_id, reference, None, "confirmed", total, "human", "seed", "seed", created),
        )
        for line_no, (sku, qty, price) in enumerate(priced, start=1):
            connection.execute("INSERT INTO sales_lines VALUES (?,?,?,?,?,?)",
                               (doc_id, line_no, sku, qty, price, round(qty * price, 2)))
        connection.execute(
            "INSERT INTO audit_log (timestamp, actor, action, doc_id, details) VALUES (?,?,?,?,?)",
            (created, "seed", "order_confirmed", doc_id, json.dumps({"source": "seed"})),
        )
    connection.commit()


if __name__ == "__main__":
    path = database_path()
    with connect(path) as conn:
        build(conn)
    print(f"Seeded {len(PRODUCTS)} products, {len(CUSTOMERS)} customers and {len(EXISTING_ORDERS)} orders into {path}")
