"""
Regression test: variant-specific auto-allocation (Feb 2026).

When a retailer's indent covers multiple variants of the same product
(e.g. 10 pkts 500g + 15 pkts 1kg), _run_auto_allocation must split the
retailer's ALLOCATED qty across those variants proportionally to the
per-variant indent breakdown, instead of shoving everything into a
single variant.

Retailers who indent a single variant (or no variant hint at all) fall
back to the legacy single-variant assignment.
"""
import sys
sys.path.insert(0, "/app/backend")

from routes.dispatch_planning import _run_auto_allocation, _split_alloc_across_variants


def _rows_for(rid, result):
    """All allocation rows for a given retailer_id."""
    return [r for r in result if r["retailer_id"] == rid]


def _qty_for_variant(rid, variant_name, result):
    return round(sum(r["planned_qty"] for r in result
                     if r["retailer_id"] == rid and r["variant"] == variant_name), 3)


def test_multi_variant_indent_honored_when_pool_full():
    """Retailer indented 10x 500g + 15x 1kg. Pool has exactly matching
    variant stock (10 + 15). Retailer must receive 10 + 15 across those
    two variants (not lumped into a single variant)."""
    variants = [
        {"variant": "500g", "variant_id": "V500", "mrp": 20, "planned_qty": 10},
        {"variant": "1kg",  "variant_id": "V1000", "mrp": 40, "planned_qty": 15},
    ]
    retailers = [
        {
            "retailer_id": "A",
            "retailer_name": "Multi Variant Shop",
            "indent_qty": 25,
            "variant_indents": [
                {"variant_id": "V500", "variant_name": "500g", "qty": 10},
                {"variant_id": "V1000", "variant_name": "1kg", "qty": 15},
            ],
        },
    ]
    rej = {"A": 5.0}
    result = _run_auto_allocation(variants, retailers, category_map={}, rejection_pct_map=rej)

    assert _qty_for_variant("A", "500g", result) == 10.0, \
        f"Expected 10 of 500g, got {_qty_for_variant('A', '500g', result)}: {result}"
    assert _qty_for_variant("A", "1kg", result) == 15.0, \
        f"Expected 15 of 1kg, got {_qty_for_variant('A', '1kg', result)}: {result}"
    # Two rows for retailer A (one per variant)
    assert len(_rows_for("A", result)) == 2


def test_multi_variant_indent_scaled_down_under_shortage():
    """Retailer indented 10x 500g + 15x 1kg (total 25). Retailer gets
    allocated 10 units total (shortage). The split must be proportional:
    500g gets 10*10/25 = 4, 1kg gets 10*15/25 = 6."""
    # Only one retailer so allocation for A = full pool = 10
    variants = [
        {"variant": "500g", "variant_id": "V500", "mrp": 20, "planned_qty": 4},
        {"variant": "1kg",  "variant_id": "V1000", "mrp": 40, "planned_qty": 6},
    ]
    retailers = [
        {
            "retailer_id": "A",
            "retailer_name": "Multi Variant Shop",
            "indent_qty": 25,
            "variant_indents": [
                {"variant_id": "V500", "variant_name": "500g", "qty": 10},
                {"variant_id": "V1000", "variant_name": "1kg", "qty": 15},
            ],
        },
    ]
    rej = {"A": 5.0}
    result = _run_auto_allocation(variants, retailers, category_map={}, rejection_pct_map=rej)

    # A gets 10 total, split 4/6 by proportion, capped by stock (which
    # happens to match exactly here).
    assert _qty_for_variant("A", "500g", result) == 4.0
    assert _qty_for_variant("A", "1kg", result) == 6.0


def test_single_variant_retailers_use_legacy_behavior():
    """A retailer with a single-variant indent behaves like before -
    all their qty goes into that one variant if stock allows."""
    variants = [
        {"variant": "500g", "variant_id": "V500", "mrp": 20, "planned_qty": 5},
        {"variant": "1kg",  "variant_id": "V1000", "mrp": 40, "planned_qty": 0},
    ]
    retailers = [
        {
            "retailer_id": "B",
            "retailer_name": "500g Only",
            "indent_qty": 5,
            "variant_indents": [
                {"variant_id": "V500", "variant_name": "500g", "qty": 5},
            ],
        },
    ]
    rej = {"B": 5.0}
    result = _run_auto_allocation(variants, retailers, category_map={}, rejection_pct_map=rej)

    assert _qty_for_variant("B", "500g", result) == 5.0
    assert _qty_for_variant("B", "1kg", result) == 0.0


def test_no_variant_indents_falls_back_to_legacy():
    """Retailer without variant_indents falls back to the legacy path
    (one variant chosen from the pool)."""
    variants = [
        {"variant": "500g", "variant_id": "V500", "mrp": 20, "planned_qty": 5},
    ]
    retailers = [
        {
            "retailer_id": "C",
            "retailer_name": "No hint",
            "indent_qty": 5,
            # NO variant_indents at all
        },
    ]
    rej = {"C": 5.0}
    result = _run_auto_allocation(variants, retailers, category_map={}, rejection_pct_map=rej)

    assert _qty_for_variant("C", "500g", result) == 5.0


def test_variant_indent_mismatch_no_spillover():
    """Retailer indented 5x 500g but staff only planned 1kg stock. Under the
    Feb-2026 rewrite, Pass 1 (ordered-size) still refuses to spill - D's
    weight-locked line never matches 1kg. But Pass 2 now sweeps the leftover
    stock to retailers still below their full indent (D ordered this product,
    so they qualify), from any size. Result: D now receives all 5 of the
    1kg leftover instead of being stranded, with the MRP of the 1kg row."""
    variants = [
        {"variant": "1kg", "variant_id": "V1000", "mrp": 40, "planned_qty": 5},
    ]
    retailers = [
        {
            "retailer_id": "D",
            "retailer_name": "Preferred 500g",
            "indent_qty": 5,
            "variant_indents": [
                {"variant_id": "V500", "variant_name": "500g", "qty": 5},
            ],
        },
    ]
    rej = {"D": 5.0}
    result = _run_auto_allocation(variants, retailers, category_map={}, rejection_pct_map=rej)

    rows_d = _rows_for("D", result)
    # Pass 2 fills D from the only available size (1kg).
    assert len(rows_d) == 1, f"Expected 1 row for D, got {rows_d}"
    assert rows_d[0]["variant"] == "1kg"
    assert rows_d[0]["variant_id"] == "V1000"
    assert rows_d[0]["planned_qty"] == 5.0
    assert rows_d[0]["mrp"] == 40  # MRP of the size actually given
    # Still no phantom 500g row - that size has zero stock.
    assert _qty_for_variant("D", "500g", result) == 0


def test_multi_variant_shortage_with_competing_retailers():
    """Two retailers compete for a short pool. A wants 10x500g+15x1kg
    (multi-variant). B wants 5x500g (single-variant). Pool is short.
    A's alloc gets split across their two variants; B gets 500g only."""
    # Total indent = 25 (A) + 5 (B) = 30. Pool 15 = 50% shortfall.
    variants = [
        {"variant": "500g", "variant_id": "V500", "mrp": 20, "planned_qty": 8},
        {"variant": "1kg",  "variant_id": "V1000", "mrp": 40, "planned_qty": 7},
    ]
    retailers = [
        {
            "retailer_id": "A",
            "retailer_name": "Multi",
            "indent_qty": 25,
            "variant_indents": [
                {"variant_id": "V500", "variant_name": "500g", "qty": 10},
                {"variant_id": "V1000", "variant_name": "1kg", "qty": 15},
            ],
        },
        {
            "retailer_id": "B",
            "retailer_name": "Single",
            "indent_qty": 5,
            "variant_indents": [
                {"variant_id": "V500", "variant_name": "500g", "qty": 5},
            ],
        },
    ]
    # A has lower rejection so gets served first
    rej = {"A": 2.0, "B": 20.0}
    result = _run_auto_allocation(variants, retailers, category_map={}, rejection_pct_map=rej)

    # A gets step1 ceil(25/2)=13, step2 needs 12 but only 2 left (15-13), so A=15 total.
    # Wait: pool 15, step1 A=13 pool->2, step1 B=ceil(5/2)=3 but only 2 left so B=2, pool 0.
    # step2: pool 0 so nothing.
    # A total = 13, B total = 2.
    a_total = round(sum(r["planned_qty"] for r in _rows_for("A", result)), 3)
    b_total = round(sum(r["planned_qty"] for r in _rows_for("B", result)), 3)
    assert a_total == 13.0, f"A total should be 13, got {a_total}"
    assert b_total == 2.0, f"B total should be 2, got {b_total}"
    # A's 13 must be split across 500g and 1kg proportional to their 10/15 split.
    # 500g share = 13 * 10/25 = 5.2, 1kg share = 13 * 15/25 = 7.8.
    # Integer largest-remainder: floors=[5,7], remainder=1, fracs=[0.2, 0.8] -> +1 to 1kg.
    # Final: 500g=5, 1kg=8. But 1kg stock is 7 so cap at 7. Then 500g absorbs the leftover -> 500g=6, 1kg=7.
    a_500 = _qty_for_variant("A", "500g", result)
    a_1kg = _qty_for_variant("A", "1kg", result)
    assert a_500 + a_1kg == 13.0, f"A variants sum {a_500}+{a_1kg} != 13"
    assert a_1kg == 7.0, f"1kg stock is 7, A should get 7, got {a_1kg}"
    assert a_500 == 6.0, f"A 500g should absorb 6 (5 proportional + 1 spillover), got {a_500}"
    # B gets 2 of 500g
    assert _qty_for_variant("B", "500g", result) == 2.0


def test_split_helper_direct_integer_exact():
    """Direct helper: alloc 25 across 10+15 request -> 10 + 15."""
    stock = [
        {"variant": "500g", "variant_id": "V500", "mrp": 20, "remaining": 50},
        {"variant": "1kg",  "variant_id": "V1000", "mrp": 40, "remaining": 50},
    ]
    result = _split_alloc_across_variants(
        alloc_qty=25,
        variant_indents=[
            {"variant_id": "V500", "variant_name": "500g", "qty": 10},
            {"variant_id": "V1000", "variant_name": "1kg", "qty": 15},
        ],
        variant_stock=stock,
    )
    assert result is not None
    got = {r["variant"]: r["planned_qty"] for r in result}
    assert got.get("500g") == 10
    assert got.get("1kg") == 15
    assert stock[0]["remaining"] == 40
    assert stock[1]["remaining"] == 35


if __name__ == "__main__":
    test_multi_variant_indent_honored_when_pool_full()
    test_multi_variant_indent_scaled_down_under_shortage()
    test_single_variant_retailers_use_legacy_behavior()
    test_no_variant_indents_falls_back_to_legacy()
    test_variant_indent_mismatch_no_spillover()
    test_multi_variant_shortage_with_competing_retailers()
    test_split_helper_direct_integer_exact()
    print("All 7 variant-specific auto-allocation tests passed")
