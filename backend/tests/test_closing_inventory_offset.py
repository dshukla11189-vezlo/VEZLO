"""
Unit tests for the closing-inventory offset applied to auto-indent forecasts.

Scenarios covered:
  * Pure split logic (sync) across 1 / 2 / 3+ variants, odd/even remainders,
    weightless rows, and known edge cases.
  * End-to-end async offset over a mocked db context so we also prove that
    quantities floor at 0 and that products without a closing record are
    left untouched.
"""
import asyncio
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from forecasting.service import (
    _split_closing_across_variants,
    _apply_closing_inventory_offset,
)


# ---------------------------------------------------------------------------
# _split_closing_across_variants
# ---------------------------------------------------------------------------
def _v(name):
    return {"variant_name": name}


def test_split_single_variant_takes_all():
    assert _split_closing_across_variants(7, [_v("500 gm Packet")]) == [7]


def test_split_zero_closing_returns_zeros():
    assert _split_closing_across_variants(0, [_v("500 gm"), _v("1 kg")]) == [0, 0]


def test_split_even_divides_cleanly():
    # closing = 6 across {500gm, 1000gm} => 3 and 3
    assert _split_closing_across_variants(6, [_v("500 gm"), _v("1 kg")]) == [3, 3]


def test_split_odd_gives_bonus_to_smaller_pack_user_spec():
    """Explicit user spec: 7 across {500gm, 1000gm} => 4 to 500gm, 3 to 1000gm."""
    assert _split_closing_across_variants(7, [_v("500 gm"), _v("1 kg")]) == [4, 3]


def test_split_odd_input_order_independent():
    # Larger pack listed first in input -- bonus still lands on smaller pack.
    assert _split_closing_across_variants(7, [_v("1 kg"), _v("500 gm")]) == [3, 4]


def test_split_three_variants_remainder_two():
    # closing = 7 across {250g, 500g, 1000g} -> base=2, remainder=1
    # Smallest (250g) gets +1 -> [3, 2, 2]
    out = _split_closing_across_variants(
        7, [_v("250 gm"), _v("500 gm"), _v("1 kg")]
    )
    assert out == [3, 2, 2]


def test_split_three_variants_remainder_two_two_smallest_share():
    # closing = 8 across {250g, 500g, 1000g} -> base=2, remainder=2
    # Two smallest get +1 -> [3, 3, 2]
    out = _split_closing_across_variants(
        8, [_v("250 gm"), _v("500 gm"), _v("1 kg")]
    )
    assert out == [3, 3, 2]


def test_split_weightless_variant_sinks_to_end():
    # Weightless row never receives the +1 bonus even if it comes first.
    out = _split_closing_across_variants(
        5, [_v("1 Piece"), _v("500 gm")]
    )
    # base = 2, remainder = 1 -> smaller real pack (500gm) gets +1
    # 1 Piece gets base only
    assert out == [2, 3]


def test_split_range_label_averaged():
    # "240-260 gm" averages to 250g; smaller than "1 kg".
    out = _split_closing_across_variants(
        3, [_v("240-260 gm Packet"), _v("1 kg Pack")]
    )
    # base=1, remainder=1 -> 240-260gm (smaller) gets +1
    assert out == [2, 1]


# ---------------------------------------------------------------------------
# _apply_closing_inventory_offset
# ---------------------------------------------------------------------------
def _mock_db(closing_rows):
    """Build a MagicMock db whose retailer_closing_inventory.find(...) returns closing_rows."""
    db = MagicMock()
    cursor = MagicMock()
    cursor.to_list = AsyncMock(return_value=closing_rows)
    db.retailer_closing_inventory = MagicMock()
    db.retailer_closing_inventory.find = MagicMock(return_value=cursor)
    return db


@pytest.mark.asyncio
async def test_offset_no_closing_rows_is_noop():
    items = [
        {"product_id": "p1", "variant_name": "500 gm", "quantity": 5},
    ]
    db = _mock_db([])
    summary = await _apply_closing_inventory_offset(db, "r1", date(2026, 10, 3), items)
    assert summary["applied"] is False
    assert items[0]["quantity"] == 5


@pytest.mark.asyncio
async def test_offset_single_variant_subtraction():
    items = [{"product_id": "onion", "variant_name": "1 kg", "quantity": 10}]
    db = _mock_db([{"product_id": "onion", "closing_qty": 4}])
    summary = await _apply_closing_inventory_offset(db, "r1", date(2026, 10, 3), items)
    assert summary["applied"] is True
    assert summary["offset_products"] == 1
    assert summary["offset_qty"] == 4
    assert items[0]["quantity"] == 6
    assert items[0]["closing_offset_applied"] == 4
    assert items[0]["pre_offset_quantity"] == 10


@pytest.mark.asyncio
async def test_offset_splits_across_two_variants_odd_user_spec():
    # Forecast: 500gm Onion = 5, 1kg Onion = 7
    # Closing (per spec): 7 total
    # Split: 4 from 500gm, 3 from 1kg
    # Result: 500gm = 5 - 4 = 1, 1kg = 7 - 3 = 4
    items = [
        {"product_id": "onion", "variant_name": "500 gm", "quantity": 5},
        {"product_id": "onion", "variant_name": "1 kg",   "quantity": 7},
    ]
    db = _mock_db([
        # closing stored as per-variant rows but we treat sum as the combined number
        {"product_id": "onion", "closing_qty": 3},
        {"product_id": "onion", "closing_qty": 4},
    ])
    summary = await _apply_closing_inventory_offset(db, "r1", date(2026, 10, 3), items)
    assert summary["offset_qty"] == 7
    assert items[0]["quantity"] == 1  # 500gm 5 - 4
    assert items[1]["quantity"] == 4  # 1kg   7 - 3


@pytest.mark.asyncio
async def test_offset_floors_at_zero_never_negative():
    # Forecast says 3 but retailer has 10 in closing. Must NOT go negative.
    items = [{"product_id": "tomato", "variant_name": "1 kg", "quantity": 3}]
    db = _mock_db([{"product_id": "tomato", "closing_qty": 10}])
    summary = await _apply_closing_inventory_offset(db, "r1", date(2026, 10, 3), items)
    assert items[0]["quantity"] == 0
    # offset_qty tracks what was actually consumed, not the raw closing number
    assert summary["offset_qty"] == 3


@pytest.mark.asyncio
async def test_offset_untouched_when_no_closing_for_that_product():
    items = [
        {"product_id": "onion",  "variant_name": "500 gm", "quantity": 5},
        {"product_id": "tomato", "variant_name": "1 kg",   "quantity": 4},
    ]
    db = _mock_db([{"product_id": "onion", "closing_qty": 2}])
    await _apply_closing_inventory_offset(db, "r1", date(2026, 10, 3), items)
    assert items[0]["quantity"] == 3  # onion offset
    assert items[1]["quantity"] == 4  # tomato untouched


@pytest.mark.asyncio
async def test_offset_fractional_closing_floors_down():
    # 0.5kg leaf veg closing floors to 0 so we don't under-supply.
    items = [{"product_id": "coriander", "variant_name": "100 gm", "quantity": 5}]
    db = _mock_db([{"product_id": "coriander", "closing_qty": 0.5}])
    summary = await _apply_closing_inventory_offset(db, "r1", date(2026, 10, 3), items)
    assert items[0]["quantity"] == 5
    # offset counted as 0 since closing < 1 whole unit
    assert summary["offset_qty"] == 0


@pytest.mark.asyncio
async def test_offset_queries_previous_date():
    items = [{"product_id": "onion", "variant_name": "1 kg", "quantity": 5}]
    db = _mock_db([])
    await _apply_closing_inventory_offset(db, "r1", date(2026, 10, 3), items)
    # Assert the find() query was called with closing_date = D-1
    args, kwargs = db.retailer_closing_inventory.find.call_args
    query = args[0]
    assert query["closing_date"] == "2026-10-02"
    assert query["retailer_id"] == "r1"
