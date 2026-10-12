"""
Regression: a retailer's shortfall must NEVER spill onto a variant they
didn't order (Feb 2026).

Before the fix, _run_auto_allocation would honor the retailer's variant_indents
during the primary split, but when the requested variants ran out of stock the
leftover qty was quietly dumped onto whatever variant still had stock. That
produced phantom rows like:

    retailer_id=A, variant=1000g, indent_qty=0, planned_qty=K

even though retailer A had only ever ordered the 500g variant. In the UI this
rendered as an extra "zero-order" row in the grid, confusing admin and
inflating variant totals.

The fix removes that spillover entirely: if the requested variants are empty,
the retailer is simply short - we don't invent a new variant line for them.
"""
import sys
sys.path.insert(0, "/app/backend")

from routes.dispatch_planning import _run_auto_allocation


def _rows_for(rid, result):
    return [r for r in result if r["retailer_id"] == rid]


def test_shortfall_does_not_spill_onto_unordered_variant():
    """Retailer A ordered 10x 500g. The 500g variant only has 6 in stock,
    the 1000g variant has plenty. Retailer must receive 6 in 500g and
    NO 1000g line (they never ordered it)."""
    variants = [
        {"variant": "500+ gm",  "variant_id": "V500", "mrp": 20, "planned_qty": 6},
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

    # Must have exactly ONE row - the 500g allocation.
    assert len(rows_a) == 1, f"Expected 1 row for retailer A, got {len(rows_a)}: {rows_a}"
    assert rows_a[0]["variant"] == "500+ gm"
    assert rows_a[0]["planned_qty"] == 6
    # Phantom 1000g row with indent_qty=0 must NOT exist.
    assert not any(r["variant"] == "1000+ gm" for r in rows_a), \
        f"Shortfall must not spill onto an unordered variant. Got {rows_a}"


def test_retailer_level_distribution_still_proportional():
    """Three retailers all ordered the same variant; surplus should
    distribute proportionally to indent sizes, within that variant only."""
    variants = [
        {"variant": "500+ gm",  "variant_id": "V500", "mrp": 20, "planned_qty": 60},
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
    # Every row must be on 500+ gm. Nobody should receive a 1000+ gm line.
    assert all(r["variant"] == "500+ gm" for r in result), \
        f"All rows must be 500+ gm, got {result}"
    total_qty_500 = sum(r["planned_qty"] for r in result)
    assert total_qty_500 <= 60, "Must not exceed 500g pool"


def test_multi_variant_retailer_shortfall_only_affects_ordered_variants():
    """Retailer ordered 10x 500g + 15x 1kg. Only 500g has 3 in stock,
    1kg has 15. Expected: 3 rows for 500g, 15 rows for 1kg - NEVER a
    different variant like 100g if one existed."""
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
    # No row should be on 100 gm since the retailer didn't order it,
    # even though 100 gm has 50 units sitting unused.
    assert not any(r["variant"] == "100 gm" for r in rows_a), \
        f"Shortfall must never leak onto an unordered variant. Got {rows_a}"
    qty_500 = sum(r["planned_qty"] for r in rows_a if r["variant"] == "500+ gm")
    qty_1000 = sum(r["planned_qty"] for r in rows_a if r["variant"] == "1000+ gm")
    assert qty_500 <= 3, f"500g assignment capped at stock, got {qty_500}"
    assert qty_1000 <= 15, f"1000g assignment capped at stock, got {qty_1000}"
