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
    """Pool uses '500+ gm'. Retailer ordered 'Pieces of 500 gm'. The
    normalised match wires that order to the 500+ gm pool entry. Pass 1
    fully consumes V500 (fill + Step-3 round-robin on their ordered size);
    Pass 2 then absorbs the 1000gm leftover round-robin."""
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
                # Different wording than the pool but same semantic size.
                {"variant_name": "Pieces of 500 gm", "variant_id": "", "qty": 5},
            ],
        },
    ]
    result = _run_auto_allocation(variants, retailers, {}, {})
    rows_a = [r for r in result if r["retailer_id"] == "A"]
    # Two rows now: V500 fully consumed in Pass 1, V1000 swept by Pass 2.
    assert len(rows_a) == 2, f"Expected 2 rows for A, got {rows_a}"
    q500 = sum(r["planned_qty"] for r in rows_a if r["variant_id"] == "V500")
    q1000 = sum(r["planned_qty"] for r in rows_a if r["variant_id"] == "V1000")
    assert q500 == 10, f"V500 pool fully consumed, got {q500}"
    assert q1000 == 10, f"V1000 leftover fully swept by Pass 2, got {q1000}"
    # Each row carries the MRP of its own stock variant.
    for r in rows_a:
        if r["variant_id"] == "V500":
            assert r["mrp"] == 20
        if r["variant_id"] == "V1000":
            assert r["mrp"] == 40


def test_auto_allocation_still_strands_truly_unmatchable_variants():
    """If a retailer orders a size the pool genuinely doesn't have,
    Pass 1 still refuses to spill (weight-locked line, no match). But
    the Feb-2026 Pass 2 sweep gives them the 500gm leftover anyway so
    planned stock is never wasted - they end up with the full 20 units
    across one 500gm row."""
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
    # Pass 2 absorbs the full 500gm leftover into B (the sole retailer).
    assert len(rows_b) == 1, f"Expected 1 row for B, got {rows_b}"
    assert rows_b[0]["variant"] == "500 gm"
    assert rows_b[0]["planned_qty"] == 20
    assert rows_b[0]["mrp"] == 20
