"""Resolve a variant to its *actual* weight in grams.

User requirement (Feb 2026): when the dispatch pop-up / auto-allocation
reconciles a retailer's indent line to a pool stock line, match on the
real size - the `weight_gm` stored on `qc_packaging` - not on the free
text label. Only truly SAME sizes should merge; 500gm and 1000gm must
never collide, even when their label text drifts.

Resolution cascade (first hit wins):
  1. `variant_id` is a known packaging id -> use its `weight_gm`.
  2. The variant represents a UNIT type ('Pieces', 'Packets',
     'unit_piece', 'unit_packet') AND a `retailer_catalogue_entry` is
     provided -> use `purchase_weight_variant` (or the first
     `purchase_weights` entry) to find the packaging id, then its
     `weight_gm`.
  3. Normalise the variant name (via `normalize_variant_key`) and scan
     every packaging for a name-key match -> use its `weight_gm`.
  4. Parse a trailing `<number> <unit>` out of the name itself (so
     '500+ gm', '1000gm', 'Pack of 500 gm' still produce 500 / 1000).
  5. Return None - the variant could not be resolved to a weight.

Resolution never GUESSES across sizes - it only collapses equivalent
spellings of the SAME number.
"""
import re
from typing import Optional, Tuple, Dict, Any

from utils.variant_key import normalize_variant_key


# Unit-type variants that need catalogue lookup to resolve to a weight.
_UNIT_VARIANT_IDS = {"unit_piece", "unit_packet"}
_UNIT_VARIANT_NAMES = {"pieces", "piece", "packets", "packet", "pcs", "pkts", "pc", "pkt"}


def _is_unit_variant(variant_id: str, variant_name: str) -> bool:
    vid = (variant_id or "").strip().lower()
    nm = (variant_name or "").strip().lower()
    return vid in _UNIT_VARIANT_IDS or nm in _UNIT_VARIANT_NAMES


# Trailing "<number> <unit>" matcher. Captures 500 gm, 500gm, 500+gm, 1 kg,
# 500 ml, 1 l, etc. Non-digit prefixes (like "Pack of ") are stripped by
# normalize_variant_key before we try to parse here.
_WEIGHT_PARSE_RE = re.compile(
    r"(?P<num>\d+(?:\.\d+)?)\s*\+?\s*(?P<unit>kg|kgs|kilograms?|gm|gms|grams?|g|ml|mls|millilitres?|milliliters?|l|ltrs?|litres?|liters?)\b",
    re.IGNORECASE,
)


def _parse_weight_from_name(name: str) -> Optional[float]:
    """Last-resort: pull a number+unit out of free text. 'Pack of 500 gm',
    '500+ gm', '1 kg' all return their gram equivalent. Returns None when
    no number+unit pair is detectable."""
    if not name:
        return None
    s = str(name).strip().lower()
    m = _WEIGHT_PARSE_RE.search(s)
    if not m:
        return None
    num = float(m.group("num"))
    unit = m.group("unit").lower()
    if unit.startswith("kg") or unit.startswith("kilogram") or unit.startswith("kilo"):
        return num * 1000.0
    if unit in ("ml", "mls") or unit.startswith("millilitre") or unit.startswith("milliliter"):
        return num  # 1 ml ~= 1 g for the purpose of matching
    if unit in ("l", "ltr", "ltrs") or unit.startswith("litre") or unit.startswith("liter"):
        return num * 1000.0
    # Default: grams (gm, gms, g, grams)
    return num


def resolve_variant_weight(
    variant_name: str,
    variant_id: str,
    product_id: str = "",
    packagings_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
    retailer_catalogue_entry: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[float], str]:
    """Resolve a variant to its weight in grams.

    Returns ``(weight_gm, source)``. ``weight_gm`` is ``None`` when no
    cascade step produces a result. ``source`` is one of:
      - "variant_id"       : hit via `variant_id` -> packagings_by_id
      - "catalogue"        : unit variant -> retailer_catalogue
      - "name_normalized"  : variant_name matched a packaging via normaliser
      - "parsed_name"      : parsed number+unit directly from variant_name
      - "unresolved"       : nothing worked
    """
    packagings_by_id = packagings_by_id or {}

    # 1. variant_id -> packaging
    if variant_id and variant_id in packagings_by_id:
        pkg = packagings_by_id[variant_id]
        try:
            w = float(pkg.get("weight_gm") or 0)
        except (TypeError, ValueError):
            w = 0.0
        if w > 0:
            return (w, "variant_id")

    # 2. Unit-type variant -> catalogue
    if _is_unit_variant(variant_id, variant_name) and retailer_catalogue_entry:
        pw_id = retailer_catalogue_entry.get("purchase_weight_variant") or ""
        if not pw_id:
            pw_list = retailer_catalogue_entry.get("purchase_weights") or []
            if pw_list:
                pw_id = pw_list[0]
        if pw_id and pw_id in packagings_by_id:
            try:
                w = float(packagings_by_id[pw_id].get("weight_gm") or 0)
            except (TypeError, ValueError):
                w = 0.0
            if w > 0:
                return (w, "catalogue")

    # 3. Normalised name -> packaging
    nkey = normalize_variant_key(variant_name)
    if nkey:
        for pkg in packagings_by_id.values():
            if normalize_variant_key(pkg.get("name") or "") == nkey:
                try:
                    w = float(pkg.get("weight_gm") or 0)
                except (TypeError, ValueError):
                    w = 0.0
                if w > 0:
                    return (w, "name_normalized")

    # 4. Parse number+unit directly from name text.
    parsed = _parse_weight_from_name(variant_name)
    if parsed and parsed > 0:
        return (parsed, "parsed_name")

    return (None, "unresolved")


__all__ = ["resolve_variant_weight"]
