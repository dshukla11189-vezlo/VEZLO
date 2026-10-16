"""Order Variant rollup: map an actual (procured/dispatched) weight variant
to the product's canonical Order Variant for forecasting / order-screen
display. Separate from dispatch/procurement logic - those still use the
real weight grade.

User requirement (Feb 2026): decouple what retailers order ('500 gm') from
the actual weight grade bought/shipped ('400-450 gm', '450-500 gm', ...).
Each product has 0..N ``order_variants``. Rollup rule:

  1. If the product has NO order_variants defined, this helper returns
     ``None`` (callers should fall back to legacy variant-text behaviour).
  2. If ``order_variant_rollup_overrides`` has a manual entry for this
     actual variant_id -> use that order_variant_id.
  3. Otherwise match by nearest ``weight_gm`` using ``resolve_variant_weight``
     to get the actual variant's real weight. Smallest absolute distance
     wins. Weight-less order variants (``weight_gm is None``) are skipped
     during nearest-weight matching so they only win when no weighted
     candidates exist.
  4. If the actual variant has no resolvable weight (e.g. unit variant
     without a catalogue entry): return the FIRST order_variant whose
     ``is_packet`` matches the actual variant's "packet-ness" (name
     contains 'packet'); else the first order_variant period.

This never raises - a missing / badly-shaped product doc just produces
``None`` so the caller keeps legacy behaviour.
"""
from typing import Optional, Dict, Any, List, Tuple

from utils.variant_weight import resolve_variant_weight


def _name_is_packet(variant_name: str) -> bool:
    nm = (variant_name or "").strip().lower()
    return "packet" in nm or "pkt" in nm


def rollup_to_order_variant(
    variant_id: str,
    variant_name: str,
    product: Optional[Dict[str, Any]],
    packagings_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[Tuple[str, str, Optional[float]]]:
    """Return ``(order_variant_id, order_variant_name, order_variant_weight_gm)``
    for the given actual variant, or ``None`` when the product has no
    order_variants configured (callers then fall back to legacy behaviour).
    """
    if not product:
        return None
    order_variants: List[Dict[str, Any]] = product.get("order_variants") or []
    if not order_variants:
        return None

    overrides: Dict[str, str] = product.get("order_variant_rollup_overrides") or {}
    if variant_id and variant_id in overrides:
        target_id = overrides[variant_id]
        for ov in order_variants:
            if ov.get("id") == target_id:
                return (ov["id"], ov["name"], ov.get("weight_gm"))

    # Resolve actual variant weight. Weight is the only reliable match
    # dimension - names drift ('500 gm' vs '500+ gm' vs 'Pieces of 500 gm').
    actual_weight = None
    if packagings_by_id is not None:
        actual_weight, _ = resolve_variant_weight(
            variant_name, variant_id,
            product_id=product.get("id") or "",
            packagings_by_id=packagings_by_id,
            retailer_catalogue_entry=None,
        )
    if actual_weight is None:
        # Try parsing straight from the label as a soft fallback.
        from utils.variant_weight import _parse_weight_from_name
        actual_weight = _parse_weight_from_name(variant_name)

    if actual_weight is not None and actual_weight > 0:
        best = None
        best_dist = float("inf")
        for ov in order_variants:
            ov_w = ov.get("weight_gm")
            if ov_w is None:
                continue
            dist = abs(float(ov_w) - float(actual_weight))
            if dist < best_dist:
                best_dist = dist
                best = ov
        if best is not None:
            return (best["id"], best["name"], best.get("weight_gm"))

    # No weight match - fall back on packet-ness of the actual variant.
    is_packet = _name_is_packet(variant_name)
    packet_candidates = [ov for ov in order_variants if bool(ov.get("is_packet")) == is_packet]
    pick = (packet_candidates or order_variants)[0]
    return (pick["id"], pick["name"], pick.get("weight_gm"))


__all__ = ["rollup_to_order_variant"]
