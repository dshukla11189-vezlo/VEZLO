"""
Regression: variant / packaging names that differ only in whitespace, case,
unit spelling, free-text prefixes ("Pieces of", "Packets of") or a trailing
"+" must resolve to the same pool entry during dispatch auto-allocation,
and must be rejected (soft-warn) when an admin tries to create another one
in qc_packaging.

See:
- backend/utils/variant_key.py
- routes/dispatch_planning.py :: _match_variant_in_stock
- routes/products_packaging.py :: create_qc_packaging (force=False path)
"""
import sys
sys.path.insert(0, "/app/backend")

from utils.variant_key import normalize_variant_key as n
from routes.dispatch_planning import _match_variant_in_stock, _run_auto_allocation


# ---------------- normalizer unit tests ----------------

def test_same_key_cluster_for_500gm():
    cluster = ["500 gm", "500+ gm", "500gm", "500+gm", "500 Grams", "500GM",
               "Pieces of 500+ gm", "Packets of 500 gm", "Pack of 500 gm",
               "Box of 500 gm", "  500   GM  ", "500 gm packet"]
    keys = {n(x) for x in cluster}
    assert keys == {"500gm"}, f"Expected single key '500gm', got {keys}"


def test_same_key_cluster_for_250gm():
    cluster = ["250 gm", "250+ gm", "250gm", "Pieces of 250+ gm", "Packets of 250 gm"]
    assert {n(x) for x in cluster} == {"250gm"}


def test_same_key_cluster_for_100gm():
    cluster = ["100 gm", "100+ gm", "100gm", "Pieces of 100+ gm", "Packets of 100+ gm"]
    assert {n(x) for x in cluster} == {"100gm"}


def test_kg_and_litre_cluster():
    assert n("1 kg") == n("1kg") == n("1 Kilogram") == n("Pack of 1 Kg") == "1kg"
    assert n("1 litre") == n("1 L") == n("1l") == "1l"


def test_different_sizes_stay_distinct():
    assert n("500 gm") != n("1 kg")
    assert n("500 gm") != n("100 gm")
    assert n("250 gm") != n("500 gm")


def test_empty_and_none_safe():
    assert n("") == ""
    assert n(None) == ""


def test_range_sizes_preserved():
    # Ranges like 240-260 gm should preserve the range (not collapse to 240gm).
    assert n("240-260 gm") == "240-260gm"
    assert n("250-260 gm") == "250-260gm"


# ---------------- _match_variant_in_stock integration ----------------

def test_match_falls_back_to_normalised_key():
    """Retailer order says 'Pieces of 500+ gm' but pool entry is '500 gm'.
    Match must succeed through the normalised-key fallback."""
    pool = [
        {"variant": "500 gm",  "variant_id": "V500", "mrp": 20, "remaining": 10},
        {"variant": "1000 gm", "variant_id": "V1000", "mrp": 40, "remaining": 10},
    ]
    vi = {"variant_name": "Pieces of 500+ gm", "variant_id": "", "qty": 5}
    m = _match_variant_in_stock(vi, pool)
    assert m is not None and m["variant_id"] == "V500"


def test_match_prefers_exact_id_over_name_drift():
    """Exact variant_id match wins even when names are drifting."""
    pool = [
        {"variant": "500 gm",  "variant_id": "V500", "mrp": 20, "remaining": 10},
        {"variant": "500+ gm", "variant_id": "V500B", "mrp": 20, "remaining": 10},
    ]
    vi = {"variant_name": "500+ gm", "variant_id": "V500B", "qty": 5}
    m = _match_variant_in_stock(vi, pool)
    assert m["variant_id"] == "V500B"


def test_match_case_whitespace_tolerant():
    pool = [{"variant": "500 Gm", "variant_id": "", "mrp": 20, "remaining": 10}]
    vi = {"variant_name": "  500GM ", "variant_id": "", "qty": 5}
    assert _match_variant_in_stock(vi, pool) is not None


def test_match_returns_none_when_truly_different():
    pool = [{"variant": "500 gm", "variant_id": "V500", "mrp": 20, "remaining": 10}]
    vi = {"variant_name": "1 kg", "variant_id": "", "qty": 5}
    assert _match_variant_in_stock(vi, pool) is None


# ---------------- _run_auto_allocation end-to-end ----------------

def test_auto_allocation_matches_near_identical_variant_names():
    """Pool uses '500+ gm'. Retailer ordered 'Pieces of 500 gm'. The retailer
    MUST receive their allocation on the matched variant - previously this
    would silently drop to zero because exact-key match failed."""
    variants = [
        {"variant": "500+ gm", "variant_id": "V500", "mrp": 20, "planned_qty": 10},
        {"variant": "1000 gm", "variant_id": "V1000", "mrp": 40, "planned_qty": 10},
    ]
    retailers = [
        {
            "retailer_id": "A",
            "retailer_name": "Normalizer Test Shop",
            "indent_qty": 5,
            "rejection_percentage": 0,
            "variant_indents": [
                # Note: different wording than the pool but same semantic size.
                {"variant_name": "Pieces of 500 gm", "variant_id": "", "qty": 5},
            ],
        },
    ]
    result = _run_auto_allocation(variants, retailers, {}, {})
    rows_a = [r for r in result if r["retailer_id"] == "A"]
    # Must be exactly ONE row, matched to the 500g pool entry (not spilled to 1000g).
    # Qty may be >= indent because this retailer is the only one competing, so
    # waterfall + surplus can roll extra onto them - that's expected and fine.
    assert len(rows_a) == 1, f"Expected 1 row for A, got {len(rows_a)}: {rows_a}"
    assert rows_a[0]["planned_qty"] >= 5
    assert rows_a[0]["variant_id"] == "V500"
    # Must NOT have been placed on the 1000g pool entry
    assert "1000" not in rows_a[0]["variant"]


def test_auto_allocation_still_strands_truly_unmatchable_variants():
    """If a retailer orders a size the pool genuinely doesn't have, the
    normalization must NOT invent a match. They stay stranded (no rows)."""
    variants = [
        {"variant": "500 gm", "variant_id": "V500", "mrp": 20, "planned_qty": 20},
    ]
    retailers = [
        {
            "retailer_id": "B",
            "retailer_name": "KG Only",
            "indent_qty": 5,
            "rejection_percentage": 0,
            "variant_indents": [
                {"variant_name": "1 kg", "variant_id": "", "qty": 5},
            ],
        },
    ]
    result = _run_auto_allocation(variants, retailers, {}, {})
    rows_b = [r for r in result if r["retailer_id"] == "B"]
    # Retailer B stays stranded - no 1kg stock, we never spill onto 500gm.
    assert rows_b == [], f"Expected no rows for stranded retailer, got {rows_b}"
