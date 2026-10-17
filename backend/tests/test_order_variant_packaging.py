"""Order Variant lines must land on a real pack size so auto-generated and
retailer-placed indents don't split into '250 gm' + '250+ gm' rows in
Stickers & MRP."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.order_variant_packaging import (  # noqa: E402
    pick_packaging_for_order_variant,
    remap_order_variant_lines,
)

PKGS = {
    "p250plus": {"id": "p250plus", "name": "250+ gm", "weight_gm": 250},
    "p250": {"id": "p250", "name": "250 gm", "weight_gm": 250},
    "p500plus": {"id": "p500plus", "name": "500+ gm", "weight_gm": 500},
    "p1000plus": {"id": "p1000plus", "name": "1000+ gm", "weight_gm": 1000},
    "dozen": {"id": "dozen", "name": "1 Dozen", "weight_gm": 1000},
    "half": {"id": "half", "name": "Half Dozen", "weight_gm": 500},
    "p100plus": {"id": "p100plus", "name": "100+ gm", "weight_gm": 100},
}


def test_ov_maps_to_catalogue_pack_size_same_weight():
    ov = {"id": "ov-carrot", "name": "250 gm", "weight_gm": 250}
    assert pick_packaging_for_order_variant(ov, {"variants": ["p250plus"]}, PKGS) == ("p250plus", "250+ gm")


def test_ov_picks_nearest_catalogue_weight():
    ov = {"id": "ov-onion", "name": "1 kg", "weight_gm": 1000}
    cat = {"variants": ["p500plus", "p1000plus"]}
    assert pick_packaging_for_order_variant(ov, cat, PKGS) == ("p1000plus", "1000+ gm")
    ov = {"id": "ov-banana", "name": "500 gm", "weight_gm": 500}
    assert pick_packaging_for_order_variant(ov, {"variants": ["dozen", "half"]}, PKGS) == ("half", "Half Dozen")


def test_far_catalogue_weight_prefers_history():
    ov = {"id": "ov", "name": "200 gm", "weight_gm": 200}
    history = [{"variant_id": "p250", "variant_name": "250 gm", "share": 0.9}]
    assert pick_packaging_for_order_variant(ov, {"variants": ["p100plus"]}, PKGS, history) == ("p250", "250 gm")
    # No history -> still lands on what the retailer can order.
    assert pick_packaging_for_order_variant(ov, {"variants": ["p100plus"]}, PKGS) == ("p100plus", "100+ gm")


def test_no_catalogue_no_history_leaves_line():
    ov = {"id": "ov", "name": "250 gm", "weight_gm": 250}
    assert pick_packaging_for_order_variant(ov, None, PKGS) is None


def test_remap_rewrites_and_merges():
    products = {"carrot": {"id": "carrot", "order_variants": [{"id": "ov-carrot", "name": "250 gm", "weight_gm": 250}]}}
    catalogue = {"carrot": {"variants": ["p250plus"]}}
    items = [
        {"product_id": "carrot", "variant_id": "ov-carrot", "variant_name": "250 gm", "quantity": 3,
         "forecast_lower": 1, "forecast_upper": 4},
        {"product_id": "carrot", "variant_id": "p250plus", "variant_name": "250+ gm", "quantity": 2,
         "forecast_lower": 1, "forecast_upper": 2},
        {"product_id": "other", "variant_id": "p500plus", "variant_name": "500+ gm", "quantity": 1},
    ]
    out = remap_order_variant_lines(items, products, catalogue, PKGS)
    assert len(out) == 2
    carrot = out[0]
    assert carrot["variant_id"] == "p250plus" and carrot["variant_name"] == "250+ gm"
    assert carrot["quantity"] == 5
    assert carrot["order_variant_id"] == "ov-carrot" and carrot["order_variant_name"] == "250 gm"
    assert out[1] == items[2]


def test_fresh_zero_line_absorbed_by_real_line():
    products = {"c": {"id": "c", "order_variants": [
        {"id": "ov1", "name": "250 gm", "weight_gm": 250},
        {"id": "ov2", "name": "260 gm", "weight_gm": 260},
    ]}}
    catalogue = {"c": {"variants": ["p250plus"]}}
    items = [
        {"product_id": "c", "variant_id": "ov1", "variant_name": "250 gm", "quantity": 4},
        {"product_id": "c", "variant_id": "ov2", "variant_name": "260 gm", "quantity": 0, "fresh_variant": True},
    ]
    out = remap_order_variant_lines(items, products, catalogue, PKGS)
    assert len(out) == 1 and out[0]["quantity"] == 4 and not out[0].get("fresh_variant")
