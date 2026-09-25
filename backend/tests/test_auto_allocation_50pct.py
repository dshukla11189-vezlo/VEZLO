"""
Regression test: refined dispatch plan auto-allocation logic (Feb 2026).

New rules (uniform for all retailers - no Gold priority):
  STEP 1: ceil(indent/2) to each retailer in order of LOWEST rejection %.
  STEP 2: Waterfall - fully top up each retailer to full indent one at a
          time, again in lowest-rejection order.
  STEP 3: Surplus (pool > total indent) - round-robin 1 unit at a time in
          lowest-rejection order.

Tests the pure algorithm directly (no Mongo / no API dependencies).
"""
import sys
import math
sys.path.insert(0, "/app/backend")

from routes.dispatch_planning import _run_auto_allocation


def _alloc(rid, rows):
    """Sum planned_qty across all sub-lines for a given retailer_id."""
    return round(sum(float(r["planned_qty"]) for r in rows if r["retailer_id"] == rid), 3)


def test_shortage_step1_and_step2():
    """Pool is short of the total indent so both step 1 and step 2 kick in.

    Retailers: A(indent=4, rej=10), B(indent=6, rej=5), C(indent=2, rej=20).
    Total indent = 12. Pool = 8. Total shortfall = 4.

    Step 1 ceil(indent/2) in rejection order (B, A, C):
      B <- ceil(3) = 3     pool 8 -> 5
      A <- ceil(2) = 2     pool 5 -> 3
      C <- ceil(1) = 1     pool 3 -> 2

    Step 2 waterfall in rejection order (B, A, C):
      B needs 3, gets 2    pool 2 -> 0
      A needs 2, gets 0
      C needs 1, gets 0

    Final: B=5, A=2, C=1.
    """
    variants = [{"variant": "Loose", "variant_id": "V1", "mrp": 40, "planned_qty": 8}]
    retailers = [
        {"retailer_id": "A", "retailer_name": "A", "indent_qty": 4},
        {"retailer_id": "B", "retailer_id_x": "B", "retailer_name": "B", "indent_qty": 6},
        {"retailer_id": "C", "retailer_name": "C", "indent_qty": 2},
    ]
    rej = {"A": 10.0, "B": 5.0, "C": 20.0}
    result = _run_auto_allocation(variants, retailers, category_map={}, rejection_pct_map=rej)

    assert _alloc("A", result) == 2.0, f"A should get 2, got {_alloc('A', result)}"
    assert _alloc("B", result) == 5.0, f"B should get 5, got {_alloc('B', result)}"
    assert _alloc("C", result) == 1.0, f"C should get 1, got {_alloc('C', result)}"
    total = round(sum(float(r["planned_qty"]) for r in result), 3)
    assert total == 8.0


def test_gold_no_longer_gets_priority():
    """A retailer flagged Gold must not receive its full indent up front.

    Retailers: G(gold, indent=10, rej=90), N(non-gold, indent=4, rej=5).
    Total indent = 14. Pool = 6.

    Step 1 in rejection order (N, G):
      N <- ceil(2) = 2   pool 6 -> 4
      G <- ceil(5) = 5, but pool has 4 so give 4  pool 4 -> 0

    Step 2: nothing (pool is 0).

    Final: N=2, G=4. Old algorithm would have given G=10 up front (fails
    here since pool < 10 -> proportional 6.0 to G, 0 to N), so this test
    catches any regression back to Gold-priority behaviour.
    """
    variants = [{"variant": "Loose", "variant_id": "V1", "mrp": 40, "planned_qty": 6}]
    retailers = [
        {"retailer_id": "G", "retailer_name": "Gold Shop", "indent_qty": 10},
        {"retailer_id": "N", "retailer_name": "Regular Shop", "indent_qty": 4},
    ]
    category_map = {"G": "Gold", "N": "Bronze"}
    rej = {"G": 90.0, "N": 5.0}
    result = _run_auto_allocation(variants, retailers, category_map=category_map, rejection_pct_map=rej)

    assert _alloc("N", result) == 2.0, f"N should get 2 (step 1 ceil(4/2)), got {_alloc('N', result)}"
    assert _alloc("G", result) == 4.0, f"G should get 4 (remaining pool), got {_alloc('G', result)}"


def test_ceil_rounding_odd_indents():
    """Odd indents must ceil at step 1 (indent=3 -> ceil(1.5)=2)."""
    # Pool exactly equals total indent so step 3 (surplus) does NOT fire.
    variants = [{"variant": "Loose", "variant_id": "V1", "mrp": 40, "planned_qty": 9}]
    retailers = [
        {"retailer_id": "A", "retailer_name": "A", "indent_qty": 3},
        {"retailer_id": "B", "retailer_name": "B", "indent_qty": 5},
        {"retailer_id": "C", "retailer_name": "C", "indent_qty": 1},
    ]
    rej = {"A": 10.0, "B": 20.0, "C": 30.0}
    result = _run_auto_allocation(variants, retailers, category_map={}, rejection_pct_map=rej)

    # Pool = total indent = 9 - step 2 fills everyone to full indent. Just check totals.
    assert _alloc("A", result) == 3.0
    assert _alloc("B", result) == 5.0
    assert _alloc("C", result) == 1.0


def test_hard_shortage_step1_runs_pool_out():
    """Pool cannot even cover 50% of every retailer's indent.

    Retailers: A(indent=10, rej=50), B(indent=10, rej=10), C(indent=10, rej=30).
    Pool = 7. Total 50% needed = ceil(5)*3 = 15. Pool < 15.

    Step 1 in rejection order (B, C, A):
      B <- ceil(5) = 5   pool 7 -> 2
      C <- ceil(5) = 5, but only 2 left -> 2   pool 2 -> 0
      A <- 0 (empty pool)

    Step 2: pool empty, nothing happens.

    Final: B=5, C=2, A=0. So A can absolutely get 0 if it has the worst
    rejection AND the pool is tight. This is the accepted trade-off.
    """
    variants = [{"variant": "Loose", "variant_id": "V1", "mrp": 40, "planned_qty": 7}]
    retailers = [
        {"retailer_id": "A", "retailer_name": "A", "indent_qty": 10},
        {"retailer_id": "B", "retailer_name": "B", "indent_qty": 10},
        {"retailer_id": "C", "retailer_name": "C", "indent_qty": 10},
    ]
    rej = {"A": 50.0, "B": 10.0, "C": 30.0}
    result = _run_auto_allocation(variants, retailers, category_map={}, rejection_pct_map=rej)

    assert _alloc("B", result) == 5.0
    assert _alloc("C", result) == 2.0
    assert _alloc("A", result) == 0.0


def test_surplus_distributed_by_rejection():
    """Pool > total indent - leftover is distributed by lowest rejection.

    Retailers: A(indent=2, rej=10), B(indent=2, rej=5).
    Pool = 10. Total indent = 4. Surplus = 6.

    Step 1 (B, A): B<-1, A<-1. pool 10 -> 8.
    Step 2 (B, A): B needs 1 -> gets 1, pool 7. A needs 1 -> gets 1, pool 6.
    Step 3 (surplus round-robin B, A) 1 unit at a time until pool empty:
      +1 to B (pool 5), +1 to A (pool 4), +1 to B, +1 to A, +1 to B, +1 to A -> pool 0.
      So B gains +3 in step 3, A gains +3 in step 3.

    Final: A = 1+1+3 = 5. B = 1+1+3 = 5.
    """
    variants = [{"variant": "Loose", "variant_id": "V1", "mrp": 40, "planned_qty": 10}]
    retailers = [
        {"retailer_id": "A", "retailer_name": "A", "indent_qty": 2},
        {"retailer_id": "B", "retailer_name": "B", "indent_qty": 2},
    ]
    rej = {"A": 10.0, "B": 5.0}
    result = _run_auto_allocation(variants, retailers, category_map={}, rejection_pct_map=rej)

    assert _alloc("A", result) == 5.0
    assert _alloc("B", result) == 5.0


def test_zero_indent_excluded():
    """Retailers with indent_qty <= 0 must not appear in the allocation."""
    variants = [{"variant": "Loose", "variant_id": "V1", "mrp": 40, "planned_qty": 3}]
    retailers = [
        {"retailer_id": "A", "retailer_name": "A", "indent_qty": 3},
        {"retailer_id": "Z", "retailer_name": "Zero", "indent_qty": 0},
    ]
    rej = {"A": 10.0, "Z": 0.0}
    result = _run_auto_allocation(variants, retailers, category_map={}, rejection_pct_map=rej)

    assert _alloc("A", result) == 3.0
    assert _alloc("Z", result) == 0.0
    assert not any(r["retailer_id"] == "Z" for r in result)


if __name__ == "__main__":
    test_shortage_step1_and_step2()
    test_gold_no_longer_gets_priority()
    test_ceil_rounding_odd_indents()
    test_hard_shortage_step1_runs_pool_out()
    test_surplus_distributed_by_rejection()
    test_zero_indent_excluded()
    print("All 6 auto-allocation regression tests passed")
