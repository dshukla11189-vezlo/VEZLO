"""Map an Order Variant back to a real pack size (qc_packaging id).

Order Variants (``products.order_variants``) have their own ids that do not
exist in ``qc_packaging``. Everything downstream of an indent - Stickers &
MRP, daily MRP, dispatch, invoices - is keyed on the pack-size id, and
retailer-placed orders use the pack sizes from ``retailer_catalogue``. If an
auto-generated indent line carries the Order Variant id ('250 gm') while a
retailer-placed line carries the pack size ('250+ gm'), the same product
shows up twice in Stickers & MRP.

So indent lines are always written with a pack-size id; the Order Variant
is kept alongside as ``order_variant_id`` / ``order_variant_name``.

Pick order for an Order Variant's pack size:
  1. The product's retailer-catalogue pack sizes (what retailers see on the
     portal) - nearest real weight, if within 25% of the OV weight. Ties
     go to the size the retailer was actually dispatched most.
  2. The real pack size that historically rolled up into this OV (largest
     share).
  3. The nearest catalogue pack size regardless of distance, else the
     first catalogue pack size.
  4. ``None`` - caller keeps the line as it is.
"""
from typing import Any, Dict, List, Optional, Tuple

from utils.variant_weight import resolve_variant_weight

_MAX_REL_DIST = 0.25


def _pkg_weight(pkg_id: str, packagings_by_id: Dict[str, Dict[str, Any]]) -> Optional[float]:
    pkg = packagings_by_id.get(pkg_id) or {}
    w, _ = resolve_variant_weight(pkg.get("name") or "", pkg_id, packagings_by_id=packagings_by_id)
    return w


def pick_packaging_for_order_variant(
    ov: Dict[str, Any],
    catalogue_entry: Optional[Dict[str, Any]],
    packagings_by_id: Dict[str, Dict[str, Any]],
    history: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Tuple[str, str]]:
    """Return ``(packaging_id, packaging_name)`` for an Order Variant.

    ``history`` is a list of ``{variant_id, variant_name, share}`` real pack
    sizes that rolled up into this OV for the retailer (may be empty).
    """
    history = [h for h in (history or []) if (h.get("variant_id") or "") in packagings_by_id]
    history_share = {h["variant_id"]: float(h.get("share") or 0) for h in history}

    cat_ids = [
        vid for vid in ((catalogue_entry or {}).get("variants") or [])
        if vid in packagings_by_id
    ]

    ov_w = ov.get("weight_gm")
    try:
        ov_w = float(ov_w) if ov_w is not None else None
    except (TypeError, ValueError):
        ov_w = None

    nearest = None
    if cat_ids and ov_w and ov_w > 0:
        scored = []
        for idx, vid in enumerate(cat_ids):
            w = _pkg_weight(vid, packagings_by_id)
            if w is None:
                continue
            scored.append((abs(w - ov_w), -history_share.get(vid, 0.0), idx, vid))
        if scored:
            scored.sort()
            dist, _, _, nearest = scored[0]
            if dist <= ov_w * _MAX_REL_DIST:
                return nearest, packagings_by_id[nearest].get("name") or ""

    if history:
        best = max(history, key=lambda h: float(h.get("share") or 0))
        return best["variant_id"], packagings_by_id[best["variant_id"]].get("name") or best.get("variant_name") or ""

    if nearest:
        return nearest, packagings_by_id[nearest].get("name") or ""
    if cat_ids:
        return cat_ids[0], packagings_by_id[cat_ids[0]].get("name") or ""
    return None


def remap_order_variant_lines(
    items: List[Dict[str, Any]],
    products_by_id: Dict[str, Dict[str, Any]],
    catalogue_by_pid: Dict[str, Dict[str, Any]],
    packagings_by_id: Dict[str, Dict[str, Any]],
    ov_history: Optional[Dict[Tuple[str, str], List[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """Rewrite every line whose ``variant_id`` is one of its product's Order
    Variant ids onto a real pack size. Lines that end up on the same
    (product, pack size) are merged (quantities and forecast bounds summed;
    a 0-qty ``fresh_variant`` line is absorbed by a real line).
    """
    ov_history = ov_history or {}
    out: List[Dict[str, Any]] = []
    index: Dict[Tuple[str, str], int] = {}

    for it in items:
        pid = it.get("product_id") or ""
        vid = it.get("variant_id") or ""
        prod = products_by_id.get(pid) or {}
        ov = next((o for o in (prod.get("order_variants") or []) if o.get("id") == vid), None)
        if ov and vid not in packagings_by_id:
            pick = pick_packaging_for_order_variant(
                ov, catalogue_by_pid.get(pid), packagings_by_id, ov_history.get((pid, vid)),
            )
            if pick:
                it = {
                    **it,
                    "variant_id": pick[0],
                    "variant_name": pick[1],
                    "order_variant_id": ov.get("id"),
                    "order_variant_name": ov.get("name"),
                }

        key = (pid, it.get("variant_id") or "")
        if key not in index:
            index[key] = len(out)
            out.append(it)
            continue
        prev = out[index[key]]
        if it.get("fresh_variant") and not prev.get("fresh_variant"):
            continue
        if prev.get("fresh_variant") and not it.get("fresh_variant"):
            out[index[key]] = it
            continue
        merged = {**prev, "quantity": (prev.get("quantity") or 0) + (it.get("quantity") or 0)}
        for f in ("forecast_lower", "forecast_upper"):
            if f in prev or f in it:
                merged[f] = round(float(prev.get(f) or 0) + float(it.get(f) or 0), 2)
        out[index[key]] = merged

    return out


__all__ = ["pick_packaging_for_order_variant", "remap_order_variant_lines"]
