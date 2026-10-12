"""
Regression: variant resolution must match on actual *weight* (resolved via
qc_packaging / retailer_catalogue), not on the free-text label. The same
weight expressed in different ways MUST collapse, but genuinely different
weights (500g vs 1000g) MUST NEVER collide.

See:
- backend/utils/variant_weight.py :: resolve_variant_weight
- routes/dispatch_planning.py :: _match_variant_in_stock (weight-aware)
"""
import sys
sys.path.insert(0, "/app/backend")

from utils.variant_weight import resolve_variant_weight, _parse_weight_from_name
from routes.dispatch_planning import _match_variant_in_stock


# Fixture packagings keyed by id.
PKGS = {
    "P500":  {"id": "P500",  "name": "500 gm",   "weight_gm": 500},
    "P500B": {"id": "P500B", "name": "500+ gm",  "weight_gm": 500},  # drifted dup
    "P1000": {"id": "P1000", "name": "1000 gm",  "weight_gm": 1000},
    "P1KG":  {"id": "P1KG",  "name": "1 Kg",     "weight_gm": 1000}, # same weight, label format diff
    "P250":  {"id": "P250",  "name": "250 gm",   "weight_gm": 250},
}


# ---------------- resolver cascade ----------------

def test_variant_id_direct_hit():
    w, src = resolve_variant_weight("", "P500", packagings_by_id=PKGS)
    assert w == 500 and src == "variant_id"


def test_normalised_name_hit():
    # "Pieces of 500+ gm" normalises to "500gm" which matches P500's name.
    w, src = resolve_variant_weight("Pieces of 500+ gm", "", packagings_by_id=PKGS)
    assert w == 500 and src == "name_normalized"


def test_parsed_from_name_last_resort():
    # No packaging matches, but '1500 gm' can be parsed directly.
    w, src = resolve_variant_weight("1500 gm", "", packagings_by_id={})
    assert w == 1500 and src == "parsed_name"


def test_unit_variant_resolves_via_catalogue():
    cat = {"purchase_weight_variant": "P500"}
    w, src = resolve_variant_weight("Pieces", "unit_piece", packagings_by_id=PKGS, retailer_catalogue_entry=cat)
    assert w == 500 and src == "catalogue"


def test_unit_variant_falls_back_to_first_purchase_weight():
    cat = {"purchase_weight_variant": "", "purchase_weights": ["P1KG", "P500"]}
    w, src = resolve_variant_weight("Packets", "unit_packet", packagings_by_id=PKGS, retailer_catalogue_entry=cat)
    assert w == 1000 and src == "catalogue"


def test_unit_variant_without_catalogue_is_unresolved():
    # No catalogue entry means we cannot know what size a "Piece" means.
    w, src = resolve_variant_weight("Pieces", "unit_piece", packagings_by_id=PKGS, retailer_catalogue_entry=None)
    assert w is None and src == "unresolved"


def test_blank_variant_is_unresolved():
    w, src = resolve_variant_weight("", "", packagings_by_id=PKGS)
    assert w is None and src == "unresolved"


def test_truly_random_label_is_unresolved():
    w, src = resolve_variant_weight("Loose", "", packagings_by_id=PKGS)
    assert w is None and src == "unresolved"


# ---------------- weight-parsing helpers ----------------

def test_parse_weight_handles_plus_and_prefix():
    assert _parse_weight_from_name("500+ gm") == 500
    assert _parse_weight_from_name("Pack of 500 gm") == 500
    assert _parse_weight_from_name("Pieces of 500+ gm") == 500


def test_parse_weight_kg_and_ml_and_l():
    assert _parse_weight_from_name("1 kg") == 1000
    assert _parse_weight_from_name("1.5 Kg") == 1500
    assert _parse_weight_from_name("500 ml") == 500
    assert _parse_weight_from_name("1 l") == 1000


def test_parse_weight_returns_none_on_pure_text():
    assert _parse_weight_from_name("Loose") is None
    assert _parse_weight_from_name("") is None
    assert _parse_weight_from_name(None) is None


# ---------------- 500 vs 1000 must never collide ----------------

def test_500gm_never_matches_1kg_in_stock():
    """Pool only has 1 kg stock. Retailer indented 500 gm. The match MUST
    return None - we never silently cross-size allocate."""
    pool = [{"variant": "1 kg", "variant_id": "P1KG", "mrp": 40, "remaining": 10}]
    indent = {"variant_name": "500 gm", "variant_id": "P500", "qty": 5, "product_id": "X"}
    m = _match_variant_in_stock(indent, pool, packagings_by_id=PKGS)
    assert m is None


def test_500gm_matches_pool_500_plus_gm_via_weight():
    """Pool uses the drifted '500+ gm' entry (weight_gm=500). Retailer
    indented '500 gm' (weight_gm=500). They must match by weight."""
    pool = [{"variant": "500+ gm", "variant_id": "P500B", "mrp": 20, "remaining": 10}]
    indent = {"variant_name": "500 gm", "variant_id": "P500", "qty": 5, "product_id": "X"}
    m = _match_variant_in_stock(indent, pool, packagings_by_id=PKGS)
    assert m is not None and m["variant_id"] == "P500B"


def test_unit_variant_pieces_matches_500gm_pool_when_catalogue_maps_500():
    """Pool has '500 gm'. Retailer indented 'Pieces' (variant_id='unit_piece').
    Retailer catalogue maps this product's Pieces to P500 (500g). Match
    must succeed via the catalogue+weight path."""
    pool = [{"variant": "500 gm", "variant_id": "P500", "mrp": 20, "remaining": 10}]
    indent = {"variant_name": "Pieces", "variant_id": "unit_piece", "qty": 5, "product_id": "X"}
    cat = {"purchase_weight_variant": "P500"}
    m = _match_variant_in_stock(indent, pool, packagings_by_id=PKGS, retailer_catalogue_entry=cat)
    assert m is not None and m["variant_id"] == "P500"


def test_unit_variant_pieces_does_not_match_1kg_pool_when_catalogue_maps_500():
    """Same as above but pool is 1 kg. Retailer's catalogue says Pieces=500g,
    so Pieces must NOT match 1kg - weights differ (500 vs 1000)."""
    pool = [{"variant": "1 kg", "variant_id": "P1KG", "mrp": 40, "remaining": 10}]
    indent = {"variant_name": "Pieces", "variant_id": "unit_piece", "qty": 5, "product_id": "X"}
    cat = {"purchase_weight_variant": "P500"}
    m = _match_variant_in_stock(indent, pool, packagings_by_id=PKGS, retailer_catalogue_entry=cat)
    assert m is None


def test_exact_id_match_still_wins():
    """Even when a weight match would also succeed, the exact variant_id
    must be the primary path (fastest, most explicit)."""
    pool = [
        {"variant": "500 gm", "variant_id": "P500", "mrp": 20, "remaining": 10},
        {"variant": "500+ gm", "variant_id": "P500B", "mrp": 20, "remaining": 10},
    ]
    indent = {"variant_name": "500+ gm", "variant_id": "P500B", "qty": 5, "product_id": "X"}
    m = _match_variant_in_stock(indent, pool, packagings_by_id=PKGS)
    assert m["variant_id"] == "P500B"
