"""Deterministic matching, date parsing and the approval rules on exact data."""
from datetime import date

import pytest

from erp import repository
from intake.dates import parse_delivery
from intake.matching import match_line, rank, spec_tokens
from intake.models import MatchedLine
from intake.rules import evaluate
from tests.conftest import TODAY, line, order


@pytest.fixture
def products(db):
    return repository.products(db)


# ─── Matching ──────────────────────────────────────────────────────────────────

def test_customer_article_number_wins(db, products):
    xref = repository.customer_xref(db, "C001")
    result = match_line(line(1, "Kugellager", 10, customer_sku="KW-100234"), products, xref)
    assert (result.sku, result.method, result.quantity) == ("BRG-6205-2RS", "customer_xref", 10)


def test_customer_number_of_another_customer_is_not_used(db, products):
    result = match_line(line(1, "", 10, customer_sku="KW-100234"), products, repository.customer_xref(db, "C005"))
    assert result.method != "customer_xref"


@pytest.mark.parametrize("field", ["manufacturer_part", "customer_sku"])
def test_manufacturer_part_or_our_sku_in_any_field(products, field):
    result = match_line(line(1, "bearing", 4, **{field: "SKF 6205-2RSH"}), products, {})
    assert (result.sku, result.method) == ("BRG-6205-2RS", "part_number")


def test_our_sku_inside_the_description(products):
    result = match_line(line(1, "Art.-Nr. FST-M8X50-A2 Sechskantschraube", 200), products, {})
    assert result.sku == "FST-M8X50-A2"


@pytest.mark.parametrize("field", ["description", "manufacturer_part"])
def test_article_number_that_only_starts_like_ours_is_not_matched(products, field):
    text = {"description": "Zylinderschraube", field: "FST-SHCS-M6X200"}      # we only have M6X20
    result = match_line(line(1, quantity=100, **text), products, {})
    assert result.sku is None


@pytest.mark.parametrize("query, sku", [
    ("Sechskantschraube DIN 933 M8 x 40 VA", "FST-M8X40-A2"),
    ("Sechskantschraube M8x50 A2", "FST-M8X50-A2"),
    ("Sechskantschraube M8x40 verzinkt", "FST-M8X40-88Z"),
    ("O-Ring 20x2 Viton", "SEA-OR-FKM-20X2"),
    ("O-Ring 20x2 NBR", "SEA-OR-NBR-20X2"),
    ("Rillenkugellager 6205 ZZ", "BRG-6205-ZZ"),
    ("Schnittschutzhandschuhe Größe 10", "SAF-GLV-C-10"),
    ("Spiralbohrer HSS-E Ø 8,5 mm", "CUT-DRL-HSSE-8.5"),
    ("Hydraulikschlauch 2SN 1/2 Zoll", "HYD-HOSE-2SN-DN12"),
])
def test_fuzzy_search_separates_near_neighbours(products, query, sku):
    result = match_line(line(1, query, 1), products, {})
    assert (result.sku, result.method) == (sku, "catalog_search")


@pytest.mark.parametrize("query", [
    "Inductive proximity sensor M12, PNP NO, 4 mm range, M12 connector",   # exact name (M18 also says "M12 connector")
    "Inductive proximity sensor M12, PNP NO, 4 mm range, M12 conn",        # cut off like an ERP short text
])
def test_copied_or_truncated_catalog_name_is_accepted(products, query):
    result = match_line(line(1, query, 4), products, {})
    assert (result.sku, result.method) == ("ELE-SENS-M12", "catalog_search")


def test_truncated_name_must_be_unique(products):
    assert match_line(line(1, "Inductive proximity sensor", 4), products, {}).sku is None


@pytest.mark.parametrize("query", ["ball bearing 6205", "O-rings 20x2", "M8 bolts", "cut resistant gloves"])
def test_ambiguous_lines_are_left_open_with_candidates(products, query):
    result = match_line(line(1, query, 5), products, {})
    assert result.sku is None and result.method == "unmatched" and len(result.candidates) >= 2


def test_conflicting_material_scores_far_below_the_match(products):
    scores = {c.sku: c.score for c in rank("O-Ring 20x2 NBR", products, 5)}
    assert scores["SEA-OR-NBR-20X2"] - scores["SEA-OR-FKM-20X2"] >= 30


def test_spec_tokens_ignore_standard_numbers_and_quantities():
    assert spec_tokens("Sechskantschraube DIN 933 M8 x 40, 100 Stk") == {"m8x40", "8x40"}


def test_packs_are_converted_to_pieces(products):
    result = match_line(line(1, "FST-M8X40-A2", 3, unit="VE"), products, {})
    assert result.quantity == 300 and result.ordered_quantity == 3


def test_pack_unit_on_a_single_piece_product_is_not_multiplied(products):
    assert match_line(line(1, "SKF 6205-2RSH", 3, unit="box"), products, {}).quantity == 3


# ─── Dates ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("KW 48", date(2026, 11, 27)),
    ("Delivery: CW 48", date(2026, 11, 27)),
    ("KW 2", date(2027, 1, 15)),            # written in November -> next year
    ("KW 49/2026", date(2026, 12, 4)),
    ("Lieferung bis 20.11.2026", date(2026, 11, 20)),
    ("24.11.26", date(2026, 11, 24)),
    ("Requested delivery date: 2026-12-01", date(2026, 12, 1)),
    ("KW 48-49", date(2026, 11, 27)),       # a range, not the year 2049
    ("KW 48/49", date(2026, 11, 27)),
    ("KW 26/27", date(2027, 7, 2)),         # also a range; week 26 has passed, so next year
    ("KW 10/27", date(2027, 3, 12)),        # a year
    ("KW 48/26", date(2026, 11, 27)),
    ("asap", None),
    (None, None),
    ("31.02.2026", None),
])
def test_parse_delivery(text, expected):
    assert parse_delivery(text, TODAY) == expected


# ─── Rules ─────────────────────────────────────────────────────────────────────

def matched(db, customer_id: str | None, *lines) -> list[MatchedLine]:
    products = repository.products(db)
    xref = repository.customer_xref(db, customer_id) if customer_id else {}
    return [match_line(l, products, xref) for l in lines]


def run_rules(db, extracted, customer_id="C001"):
    customer = repository.get_customer(db, customer_id) if customer_id else None
    return evaluate(db, extracted, customer, matched(db, customer_id, *extracted.lines), TODAY)


def codes(proposal):
    return {i.code for i in proposal.issues}


def test_clean_order_is_auto_approved_with_agreement_and_discount_prices(db):
    proposal = run_rules(db, order(line(1, "", 10, customer_sku="KW-100234"), line(2, "FST-M8X40-A2", 3, unit="VE")))
    assert proposal.decision == "auto_approve" and not proposal.issues
    # BRG-6205-2RS: list 7.90 minus 8 % = 7.268; FST-M8X40-A2: agreement price 0.17
    assert [l.unit_price for l in proposal.lines] == [7.268, 0.17]
    assert proposal.total == round(10 * 7.268 + 300 * 0.17, 2)


@pytest.mark.parametrize("extracted, customer_id, code", [
    (order(line(1, "SKF 6205-2RSH", 4)), None, "customer_unknown"),
    (order(line(1, "ball bearing 6205", 4)), "C001", "line_unmatched"),
    (order(line(1, "FST-M8X40-A2", 150)), "C001", "pack_size"),
    (order(line(1, "HYD-HOSE-2SN-DN12", 3, unit="m")), "C001", "below_moq"),
    (order(line(1, "HYD-HOSE-2SN-DN12", 0.4, unit="m")), "C001", "quantity_invalid"),      # would be booked as 0
    (order(line(1, "HYD-HOSE-2SN-DN12", 12.5, unit="m")), "C001", "quantity_invalid"),     # would be booked as 12
    (order(line(1, "HYD-HOSE-2SN-DN12", 10, unit="Rollen")), "C001", "unit_mismatch"),
    (order(line(1, "SAF-EARPLUG-200", 100, unit="Paar")), "C001", "unit_mismatch"),        # sold per box of 200 pairs
    (order(line(1, "SKF 22210 E", 30)), "C005", "insufficient_stock"),
    (order(line(1, "SKF 6205-2RSH", 300), line(2, "SKF 6205-2RSH", 300)), "C001", "insufficient_stock"),   # 420 in stock
    (order(line(1, "SKF 6205-2RSH", 4, price=5.00)), "C001", "price_mismatch"),
    (order(line(1, "SKF 6205-2RSH", 4), reference=None), "C001", "missing_reference"),
    (order(line(1, "SKF 6205-2RSH", 4), reference="4500018832"), "C001", "duplicate_reference"),
    (order(line(1, "SKF 6205-2RSH", 4), reference="4500 018832"), "C001", "duplicate_reference"),
    (order(line(1, "SKF 6205-2RSH", 700)), "C001", "over_auto_limit"),
    (order(line(1, "Festo DSBC-32-100-PPVA-N3", 18)), "C003", "credit_limit"),
    (order(line(1, "SKF 6205-2RSH", 4), delivery="2026-11-04"), "C001", "delivery_too_early"),
    (order(line(1, "SKF 6205-2RSH", 4), delivery="next week"), "C001", "delivery_date_invalid"),
])
def test_each_rule_sends_the_document_to_review(db, extracted, customer_id, code):
    proposal = run_rules(db, extracted, customer_id)
    assert code in codes(proposal) and proposal.decision == "human_review"


@pytest.mark.parametrize("reference, existing", [
    ("PO-77120", "SO-2026-00415"),
    ("po 77120", "SO-2026-00415"),
    ("77120", "SO-2026-00415"),         # the same number without "PO"
    ("B-77120", None),                  # other prefixes can be different orders
])
def test_duplicate_po_is_found_however_it_is_written(db, reference, existing):
    assert repository.order_with_reference(db, "C005", reference) == existing


def test_price_within_tolerance_passes(db):
    assert "price_mismatch" not in codes(run_rules(db, order(line(1, "SKF 6205-2RSH", 4, price=7.27))))


def test_agent_matches_are_never_auto_approved(db):
    extracted = order(line(1, "Pendelrollenlager 22210E", 2))
    customer = repository.get_customer(db, "C005")
    agent_line = MatchedLine(line_no=1, description="Pendelrollenlager 22210E", ordered_quantity=2, sku="BRG-22210-E",
                             quantity=2, method="agent", confidence=0.99, agent_reason="exact type")
    proposal = evaluate(db, extracted, customer, [agent_line], TODAY)
    assert proposal.decision == "human_review" and codes(proposal) == {"agent_matched"}


def test_quote_skips_order_only_checks(db):
    proposal = run_rules(db, order(line(1, "SKF 22210 E", 30), reference=None, doc_type="quote_request"), "C005")
    assert proposal.doc_type == "quote" and proposal.decision == "auto_approve"


def test_not_an_order_is_rejected(db):
    proposal = run_rules(db, order(doc_type="other", reference=None))
    assert proposal.decision == "reject" and codes(proposal) == {"not_an_order"}


def test_identifiers_must_appear_in_the_document(db):
    extracted = order(line(1, "", 10, customer_sku="KW-100234"), line(2, "bolts", 3, manufacturer_part="FST-M8X40-A2", unit="VE"))
    customer = repository.get_customer(db, "C001")
    lines = matched(db, "C001", *extracted.lines)
    grounded = evaluate(db, extracted, customer, lines, TODAY, "Bestellung 4500099999\n10 x KW 100234\n3 VE FST-M8X40-A2")
    assert grounded.decision == "auto_approve"          # spacing and dashes may differ
    misread = evaluate(db, extracted, customer, lines, TODAY, "Bestellung 4500099998\n10 x KW-100234\n3 VE Schrauben")
    assert codes(misread) == {"reference_not_in_document", "identifier_not_in_document"}
    assert [i.line_no for i in misread.issues if i.code == "identifier_not_in_document"] == [2]


@pytest.mark.parametrize("quantity, text, found", [
    (4, "4 Stk SKF 6205-2RSH", True),
    (40, "4 Stk SKF 6205-2RSH", False),
    (1000, "1.000 Stk SKF 6205-2RSH", True),
    (1000, "1,000 pcs SKF 6205-2RSH", True),
])
def test_quantity_must_appear_in_the_document(db, quantity, text, found):
    extracted = order(line(1, "SKF 6205-2RSH", quantity))
    proposal = evaluate(db, extracted, repository.get_customer(db, "C001"), matched(db, "C001", *extracted.lines), TODAY,
                        f"Bestellung 4500099999\n{text}")
    assert ("quantity_not_in_document" not in codes(proposal)) == found


def test_customer_named_only_in_the_document_goes_to_review(db):
    extracted = order(line(1, "SKF 6205-2RSH", 4), name="Kranbau Weser GmbH")
    proposal = evaluate(db, extracted, repository.get_customer(db, "C001"), matched(db, "C001", *extracted.lines), TODAY,
                        sender_known=False)
    assert codes(proposal) == {"customer_not_verified"} and proposal.decision == "human_review"


def test_part_number_on_the_wrong_description_goes_to_review(db):
    # case-063 of the eval: the LLM merged two lines, the fitting's number landed on the drill
    extracted = order(line(1, "Spiralbohrer HSS-E 6,8 mm", 1, unit="Karton", manufacturer_part="Festo QS-G1/4-8"))
    proposal = run_rules(db, extracted)
    assert proposal.lines[0].sku == "PNE-QS-G14-8"
    assert "description_conflict" in codes(proposal) and proposal.decision == "human_review"


def test_no_conflict_for_any_catalog_text_or_generic_description(db, products):
    from intake.matching import description_conflict, product_texts
    for product in products:
        for text in [*product_texts(product), "Kugellager", "Material", "item"]:
            line = MatchedLine(line_no=1, description=text, ordered_quantity=1, sku=product["sku"], method="part_number")
            assert description_conflict(line, products) is None, (product["sku"], text)


def test_customer_comes_from_sender_not_from_document_text(db):
    assert repository.find_customer(db, "einkauf@kranbau-weser.de", "Stahlwerk Ems Instandhaltung GmbH")["customer_id"] == "C001"
    assert repository.find_customer(db, "someone@stahlwerk-ems.de")["customer_id"] == "C005"
    assert repository.find_customer(db, "attacker@example.com", "Kranbau Weser GmbH") is None
    assert repository.find_customer(db, None, "Kranbau Weser GmbH")["customer_id"] == "C001"
