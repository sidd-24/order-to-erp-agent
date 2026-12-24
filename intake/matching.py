"""
Deterministic product matching. Most lines are matched here without any LLM:

1. the customer's own article number via the cross-reference table,
2. our SKU or the manufacturer part number found in the line,
3. our catalog name or alias copied exactly (or cut off, as ERP exports do),
4. fuzzy catalog search with spec checks.

The spec checks are what keep fuzzy search safe: a size in the query that the product
does not have (M8x50 vs M8x40, size 9 vs 10) or a conflicting material (NBR vs FKM,
stainless vs zinc plated, sealed 2RS vs shielded ZZ) pushes the score down, so a
near-neighbour never wins by a small margin. Lines that stay ambiguous go to the
resolver agent and then to a human.
"""
import re

from rapidfuzz import fuzz, utils

from intake.models import Candidate, ExtractedLine, MatchedLine

ACCEPT_SCORE = 85.0      # minimum fuzzy score to accept without the agent
ACCEPT_MARGIN = 8.0      # and the runner-up must be at least this far behind
PREFIX_MIN_CHARS = 25    # a truncated catalog name must be at least this long to count
MISSING_SPEC_PENALTY = 20.0
CONFLICT_PENALTY = 30.0

# Each family lists variants that exclude each other
CONFLICT_FAMILIES = [
    {"stainless": {"a2", "a4", "va", "v2a", "inox", "stainless", "edelstahl", "rostfrei"},
     "zinc": {"verzinkt", "zinc", "galvanized", "galvanised", "8.8"}},
    {"nbr": {"nbr"}, "fkm": {"fkm", "viton"}},
    {"sealed": {"2rs", "2rsh", "rs"}, "shielded": {"zz", "2z"}},
]

PACK_UNITS = {"box", "boxes", "pack", "packs", "pkg", "package", "packages", "ve", "vpe", "karton", "kartons",
              "packung", "packungen", "carton", "cartons", "roll", "rolls", "rolle", "rollen", "pak"}

# How customers write our base units (compacted, so "Stück" is "stck")
BASE_UNITS = {
    "pc": {"pc", "pcs", "piece", "pieces", "ea", "each", "unit", "units", "st", "stk", "stck", "stcke", "stueck", "stuecke"},
    "m": {"m", "mtr", "meter", "meters", "metre", "metres", "lfm"},
    "pair": {"pair", "pairs", "pr", "prs", "paar", "paare"},
}


def normalize(text: str) -> str:
    text = text.lower().replace("×", "x").replace("ø", " ")
    text = re.sub(r"(\d),(\d)", r"\1.\2", text)                       # 8,5 -> 8.5
    text = re.sub(r"(\d)\s*[x*]\s*(\d)", r"\1x\2", text)              # 8 x 40 -> 8x40
    text = re.sub(r"\b(size|gr\.?|größe|groesse|grösse)\s*(\d+)", r"size\2", text)
    text = re.sub(r"\b(iso|din|en)\s*\d+", " ", text)                 # standard numbers are not specs
    return text


def spec_tokens(text: str) -> set[str]:
    """Size and type tokens such as m8x40, 6205, 2rs, dn12, g1/2, 8.5, size9."""
    tokens = set()
    for token in re.findall(r"[a-z]*\d+(?:[./]\d+)?(?:x\d+(?:\.\d+)?)*[a-z]*", normalize(text)):
        spec_like = ("x" in token and re.search(r"\dx\d", token)) or re.search(r"[a-z]", token) \
            or len(token) >= 4 or "." in token or "/" in token
        if spec_like:
            tokens.add(token)
            if re.fullmatch(r"m\d.*", token):
                tokens.add(token[1:])                                  # m8x40 also matches 8x40
    return tokens


def contains_article_number(text: str, key: str) -> bool:
    """
    Whether text contains the compacted article number, whatever separators it is written with.
    It must end there: FST-SHCS-M6X20 is not part of FST-SHCS-M6X200.
    """
    pattern = "[^a-z0-9]*".join(map(re.escape, key))
    return re.search(rf"(?<![a-z0-9]){pattern}(?![a-z0-9]|[.,]\d)", text.lower()) is not None


def words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9.]+", normalize(text)))


def compact(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def product_texts(product: dict) -> list[str]:
    aliases = [a for a in product["aliases"].split(";") if a]
    return [product["name"], *aliases, *(p for p in [product["manufacturer_part"]] if p)]


def score(query: str, product: dict) -> float:
    texts = product_texts(product)
    base = max(fuzz.token_set_ratio(query, t, processor=utils.default_process) for t in texts)
    product_specs = set().union(*(spec_tokens(t) for t in texts))
    missing = [t for t in spec_tokens(query) if t not in product_specs]
    penalty = MISSING_SPEC_PENALTY * len(missing)

    query_words = words(query)
    product_words = set().union(*(words(t) for t in texts)) | {product["sku"].lower()}
    for family in CONFLICT_FAMILIES:
        query_variants = {name for name, vocab in family.items() if query_words & vocab}
        product_variants = {name for name, vocab in family.items() if product_words & vocab}
        if query_variants and product_variants and not (query_variants & product_variants):
            penalty += CONFLICT_PENALTY
    return max(0.0, base - penalty)


def rank(query: str, products: list[dict], limit: int = 5) -> list[Candidate]:
    scored = sorted(((score(query, p), p) for p in products), key=lambda sp: sp[0], reverse=True)
    return [Candidate(sku=p["sku"], name=p["name"], score=round(s, 1)) for s, p in scored[:limit]]


CONFLICT_MIN_SCORE = 85.0   # the description must fit another product this well...
CONFLICT_MARGIN = 30.0      # ...and this much better than the product its article number points to


def description_conflict(line: MatchedLine, products: list[dict]) -> Candidate | None:
    """
    For a line matched by article number: the other product its description fits clearly
    better, if there is one. That happens when the LLM merges two lines and a part number
    lands on the wrong description. Generic descriptions ("Kugellager") fit nothing well
    and never conflict.
    """
    if line.method not in ("customer_xref", "part_number") or not line.description.strip():
        return None
    by_sku = {p["sku"]: p for p in products}
    best = rank(line.description, products, 1)[0]
    if best.sku == line.sku:
        return None
    own = score(line.description, by_sku[line.sku])
    if best.score >= CONFLICT_MIN_SCORE and best.score - own >= CONFLICT_MARGIN:
        return best
    return None


def base_quantity(quantity: float, unit: str | None, product: dict) -> float:
    """Converts '3 boxes' into pieces when the product is sold in packs."""
    if unit and compact(unit) in PACK_UNITS and product["pack_size"] > 1:
        return quantity * product["pack_size"]
    return quantity


def unit_fits(unit: str | None, product: dict) -> bool:
    """False when the ordered unit cannot be converted, e.g. rolls of a hose that is sold by the metre."""
    if not unit:
        return True
    return compact(unit) in BASE_UNITS[product["unit"]] or (compact(unit) in PACK_UNITS and product["pack_size"] > 1)


def match_line(line: ExtractedLine, products: list[dict], xref: dict[str, str]) -> MatchedLine:
    """
    xref maps the customer's article numbers (compacted) to our SKUs.
    Returns the line with sku/method/confidence set, or with candidates when unsure.
    """
    by_sku = {p["sku"]: p for p in products}
    result = MatchedLine(line_no=line.line_no, description=line.description, ordered_quantity=line.quantity,
                         ordered_unit=line.unit, requested_unit_price=line.requested_unit_price,
                         references=[r for r in (line.customer_sku, line.manufacturer_part) if r])

    def accept(sku: str, method: str, confidence: float, candidates: list[Candidate] | None = None) -> MatchedLine:
        product = by_sku[sku]
        quantity = base_quantity(line.quantity, line.unit, product)
        return result.model_copy(update={
            "sku": sku, "product_name": product["name"], "method": method, "confidence": confidence,
            "quantity": round(quantity), "candidates": candidates or [],
        })

    # 1. Customer article number
    for reference in (line.customer_sku, line.manufacturer_part):
        if reference and compact(reference) in xref:
            return accept(xref[compact(reference)], "customer_xref", 1.0)

    # 2. Our SKU or the manufacturer part number, as a field or inside the description
    haystack = " ".join(filter(None, [line.customer_sku, line.manufacturer_part, line.description]))
    fields = {compact(line.customer_sku), compact(line.manufacturer_part)} - {""}
    for product in products:
        for key in (compact(product["sku"]), compact(product["manufacturer_part"])):
            if key and (key in fields or (len(key) >= 8 and contains_article_number(haystack, key))):
                return accept(product["sku"], "part_number", 0.98)

    # 3. The customer copied our catalog text: an exact name or alias, or a unique prefix of
    #    the name (ERP exports often cut descriptions at 40-60 characters)
    key = utils.default_process(line.description or "")
    if key:
        exact = [p for p in products if key in {utils.default_process(t) for t in product_texts(p)}]
        if len(exact) == 1:
            return accept(exact[0]["sku"], "catalog_search", 1.0)
        if len(key) >= PREFIX_MIN_CHARS:
            prefixed = [p for p in products if utils.default_process(p["name"]).startswith(key)]
            if len(prefixed) == 1:
                return accept(prefixed[0]["sku"], "catalog_search", 0.95)

    # 4. Fuzzy catalog search
    query = " ".join(filter(None, [line.description, line.manufacturer_part]))
    candidates = rank(query, products)
    top = candidates[0]
    runner_up = candidates[1].score if len(candidates) > 1 else 0.0
    if top.score >= ACCEPT_SCORE and top.score - runner_up >= ACCEPT_MARGIN:
        return accept(top.sku, "catalog_search", round(top.score / 100, 2), candidates[:3])
    return result.model_copy(update={"candidates": candidates, "confidence": round(top.score / 100, 2)})
