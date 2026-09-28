"""
weight_utils.py - shared pack-weight normalization helpers.

Single source of truth for turning a free-text variant/pack-size label
(e.g. "500+ gm", "1 Kg", "200 gm Packet") into a comparable weight key.

Previously this logic lived only in routes/retailer_portal.py (used by the
plan-based indent) and was hand-copied into tests/test_auto_indent_weight_grouping.py.
Both the forecasting sales-basis engine (service.py) and the plan-based
indent (retailer_portal.py) now import it from here so there is exactly one
implementation to fix when packaging label formats change.
"""
import re


def extract_weight_from_variant(variant_name: str) -> str:
    """
    Extract normalized weight from variant name for grouping.
    Handles formats like: '1kg', '1 kg', '500g', '500 gm', '1 Kg', '500 GM', '250gm', '2.5kg', '500+ gm'
    Also handles range formats: '240-260 gm' (uses average), '300-350gm'
    Returns a normalized weight string like '1000g', '500g', etc.
    If no weight found, returns empty string.
    """
    if not variant_name:
        return ""

    variant_lower = variant_name.lower().strip()

    # First, try to match range format: "240-260 gm", "300-350gm", "190-210 gm Packet"
    range_pattern = r'(\d+)\s*[-–]\s*(\d+)\s*\+?\s*(kg|kgs|g|gm|gms|gram|grams)'
    range_match = re.search(range_pattern, variant_lower)
    if range_match:
        low = float(range_match.group(1))
        high = float(range_match.group(2))
        unit = range_match.group(3)
        # Use average of range
        avg = (low + high) / 2
        if unit in ('kg', 'kgs'):
            grams = int(avg * 1000)
        else:
            grams = int(avg)
        return f"{grams}g"

    # Pattern to match single weight: number (with optional decimal) followed by optional + and unit
    # Handles: 1kg, 1 kg, 500g, 500gm, 500 gm, 2.5kg, 500+ gm, etc.
    weight_pattern = r'(\d+(?:\.\d+)?)\s*\+?\s*(kg|kgs|kilogram|kilograms|g|gm|gms|gram|grams)'

    match = re.search(weight_pattern, variant_lower)
    if not match:
        return ""

    number = float(match.group(1))
    unit = match.group(2)

    # Normalize to grams
    if unit in ('kg', 'kgs', 'kilogram', 'kilograms'):
        grams = int(number * 1000)
    else:  # g, gm, gms, gram, grams
        grams = int(number)

    return f"{grams}g"


def normalize_weight_to_bucket(weight_gm: float) -> int:
    """
    Normalize weight to a standard bucket for grouping similar weights.
    This groups weights that are close to each other into the same bucket.

    Standard buckets are chosen based on common produce packaging sizes.
    The algorithm finds the closest bucket to the given weight.

    Examples:
    - 475g, 450g, 500g → 500g bucket (all ~500g category)
    - 325g, 350g, 300g → 300g bucket (all ~300g category)
    - 1000g → 1000g bucket
    """
    if weight_gm <= 0:
        return 0

    # Define standard weight buckets (in grams) based on common produce packaging
    # These represent typical weight categories used in retail
    standard_buckets = [
        50, 75, 100, 150, 200, 250, 300, 400, 500,
        700, 750, 1000, 1500, 2000, 2500, 3000, 5000
    ]

    # Find the closest bucket
    closest_bucket = standard_buckets[0]
    min_distance = abs(weight_gm - closest_bucket)

    for bucket in standard_buckets:
        distance = abs(weight_gm - bucket)
        if distance < min_distance:
            min_distance = distance
            closest_bucket = bucket

    return closest_bucket


def weight_grouping_key(product_id: str, variant_name: str, variant_id: str = "") -> tuple:
    """
    Grouping key for "is this the same real SKU as that other line".

    Two items with an extractable, equal normalized weight (e.g. both
    "500g") group together regardless of label text ("500+ gm" vs
    "Packets of 500 gm"). Items with no extractable weight (piece/packet
    style products) fall back to grouping by their raw variant_id so we
    never silently merge genuinely different pseudo-unit products.
    """
    weight = extract_weight_from_variant(variant_name)
    if weight:
        return (product_id, "w", weight)
    return (product_id, "v", variant_id or "")
