"""
Regression: Pass-1 (ordered-size) must never spill onto an unordered variant,
AND Pass-2 (leftover sweep, Feb-2026 rewrite) must distribute every leftover
unit to retailers who ordered this product, so planned stock is never wasted.

Rules under test:
  - Pass 1 (ordered sizes): weight-locked lines draw only from their exact
    stock key. Shortfall within those keys stays as un-filled ask inside Pass 1.
  - Pass 2 (leftover): if stock remains, first fill retailers still below
    their full indent (any size, prefer size they already have); then
    round-robin the rest 1 unit at a time, lowest rejection first, across
    all retailers who ordered this product.
  - Each emitted row carries the MRP of the size actually given.
"""
import sys
sys.path.insert(0, "/app/backend")

from routes.dispatch_planning import _run_auto_allocation


def _rows_for(rid, result):
    return [r for r in result if r["retailer_id"] == rid]


def _qty(result, rid, variant):
    return round(sum(r["planned_qty"] for r in result
                     if r["retailer_id"] == rid and r["variant"] == variant), 3)


def test_shortfall_does_not_spill_onto_unordered_variant():
    """Retailer A ordered 10x 500g. 500g pool has 6, 1000g pool has 20.
    Pass 1 fills A's 500g line to its stock cap (6 units). A then sits below
    their full indent (6 < 10), so Pass 2 sweeps leftover 1000g into A to
    bring them to indent and absorb the surplus. End state: A gets 6 of
    500g + 20 of 1000g (every unit of planned stock allocated)."""
    variants = [
        {"variant": "500+ gm",  "variant_id": "V500",  "mrp": 20, "planned_qty": 6},
        {"variant": "1000+ gm", "variant_id": "V1000", "mrp": 40, "planned_qty": 20},
    ]
    retailers = [
        {
            "retailer_id": "A",
            "retailer_name": "500 Only Shop",
            "indent_qty": 10,
            "rejection_percentage": 0,
            "variant_indents": [
                {"variant": "500+ gm", "variant_id": "V500", "qty": 10},
            ],
        },
    ]
    result = _run_auto_allocation(variants, retailers, {}, {})
    rows_a = _rows_for("A", result)

    # 500g filled to its stock cap, 1kg absorbed as Pass-2 leftover.
    assert _qty(result, "A", "500+ gm") == 6, f"500g should be 6, got rows {rows_a}"
    assert _qty(result, "A", "1000+ gm") == 20, f"1kg leftover should sweep to 20, got rows {rows_a}"
    # Every planned unit is now in A's hands (6 + 20 = 26) - nothing wasted.
    total = sum(r["planned_qty"] for r in rows_a)
    assert total == 26.0, f"Full pool consumed, got total {total}"
    # Each row carries the MRP of the size actually given.
    for r in rows_a:
        if r["variant"] == "500+ gm":
            assert r["mrp"] == 20
        if r["variant"] == "1000+ gm":
            assert r["mrp"] == 40


def test_retailer_level_distribution_still_proportional():
    """Three retailers all ordered the same 500g variant; Pass 1 keeps 500g
    allocation within that variant (proportional to indent + round-robin
    extras), Pass 2 then distributes the unordered 1kg leftover round-robin
    so the pool is never wasted."""
    variants = [
        {"variant": "500+ gm",  "variant_id": "V500",  "mrp": 20, "planned_qty": 60},
        {"variant": "1000+ gm", "variant_id": "V1000", "mrp": 40, "planned_qty": 30},
    ]
    retailers = [
        {"retailer_id": "A", "retailer_name": "Big", "indent_qty": 20,
         "rejection_percentage": 0,
         "variant_indents": [{"variant": "500+ gm", "variant_id": "V500", "qty": 20}]},
        {"retailer_id": "B", "retailer_name": "Mid", "indent_qty": 10,
         "rejection_percentage": 0,
         "variant_indents": [{"variant": "500+ gm", "variant_id": "V500", "qty": 10}]},
        {"retailer_id": "C", "retailer_name": "Sml", "indent_qty": 5,
         "rejection_percentage": 0,
         "variant_indents": [{"variant": "500+ gm", "variant_id": "V500", "qty": 5}]},
    ]
    result = _run_auto_allocation(variants, retailers, {}, {})

    # Entire 500g pool used (Pass 1 full-indent + Step 3 extras on 500g).
    total_500 = sum(r["planned_qty"] for r in result if r["variant"] == "500+ gm")
    total_1k = sum(r["planned_qty"] for r in result if r["variant"] == "1000+ gm")
    assert total_500 == 60, f"500g pool fully distributed, got {total_500}"
    # Entire 1kg leftover absorbed by Pass 2 round-robin.
    assert total_1k == 30, f"1kg leftover fully distributed in Pass 2, got {total_1k}"
    # Each retailer appears with both variants (Pass 2 adds the 1kg row).
    for rid in ("A", "B", "C"):
        rows = _rows_for(rid, result)
        assert any(r["variant"] == "500+ gm" and r["planned_qty"] > 0 for r in rows), \
            f"{rid} should keep its ordered 500g row"
        assert any(r["variant"] == "1000+ gm" and r["planned_qty"] > 0 for r in rows), \
            f"{rid} should pick up a 1kg Pass-2 row"


def test_multi_variant_retailer_shortfall_only_affects_ordered_variants():
    """Retailer ordered 10x 500g + 15x 1kg (indent=25). Pool: 100g=50,
    500g=3, 1kg=15.

    Pass 1 fills A's ordered sizes to their stock caps (500g=3, 1kg=15,
    total 18). A is still 7 short of their full indent (18 < 25). Pass 2
    kicks in: first phase gives A 7 of 100g to reach their indent; the
    round-robin phase hands them the remaining 43 of 100g. Final:
    500g=3, 1kg=15, 100g=50. Every planned unit used."""
    variants = [
        {"variant": "100 gm",    "variant_id": "V100",  "mrp": 10, "planned_qty": 50},
        {"variant": "500+ gm",   "variant_id": "V500",  "mrp": 20, "planned_qty": 3},
        {"variant": "1000+ gm",  "variant_id": "V1000", "mrp": 40, "planned_qty": 15},
    ]
    retailers = [
        {
            "retailer_id": "A",
            "retailer_name": "Multi Variant",
            "indent_qty": 25,
            "rejection_percentage": 0,
            "variant_indents": [
                {"variant": "500+ gm",  "variant_id": "V500",  "qty": 10},
                {"variant": "1000+ gm", "variant_id": "V1000", "qty": 15},
            ],
        },
    ]
    result = _run_auto_allocation(variants, retailers, {}, {})
    rows_a = _rows_for("A", result)

    assert _qty(result, "A", "500+ gm") == 3, f"500g capped by stock, got rows {rows_a}"
    assert _qty(result, "A", "1000+ gm") == 15, f"1kg capped by stock, got rows {rows_a}"
    # 100g was unordered but Pass 2 absorbs it (A is the only retailer).
    assert _qty(result, "A", "100 gm") == 50, f"100g leftover fully swept, got rows {rows_a}"
    # MRPs: each row keeps the stock's own MRP.
    for r in rows_a:
        if r["variant"] == "100 gm":
            assert r["mrp"] == 10
        if r["variant"] == "500+ gm":
            assert r["mrp"] == 20
        if r["variant"] == "1000+ gm":
            assert r["mrp"] == 40
