"""Dry-run backfill of ``products.order_variants``.

For every active product with no ``order_variants`` set, this script
inspects ALL retailer_dispatches to figure out the most-ordered actual
variant and proposes a single Order Variant seeded from it.

Rules (confirmed Feb 2026):
  * Scope: all-time dispatches.
  * Packet detection: if ANY past dispatch for the product carries the
    word 'packet' / 'pkt' in its variant_name, the proposed Order Variant
    is flagged ``is_packet=True`` (and may lack a weight_gm).
  * Weight: inherit from the dominant variant's qc_packaging entry when
    available, else parse the dominant variant name directly.
  * Name: canonical form derived from the resolved weight, falling back
    to the dominant variant's own name verbatim.
  * Dry-run only - prints a proposal per product. Pass ``--apply`` on
    the CLI to persist. Products that already have at least one
    ``order_variants`` entry are left ALONE.

Usage::

    cd /app/backend && python scripts/backfill_order_variants.py          # dry-run
    cd /app/backend && python scripts/backfill_order_variants.py --apply  # persist
"""
import asyncio
import os
import re
import sys
import uuid
from collections import defaultdict
from datetime import datetime, timezone

sys.path.insert(0, "/app/backend")

from dotenv import load_dotenv
load_dotenv()

from motor.motor_asyncio import AsyncIOMotorClient

from utils.variant_weight import resolve_variant_weight, _parse_weight_from_name


def _canonical_name_for_weight(weight_gm: float, is_packet: bool = False) -> str:
    if is_packet and (weight_gm is None or weight_gm <= 0):
        return "1 Packet"
    if weight_gm is None or weight_gm <= 0:
        return ""
    if weight_gm >= 1000 and abs(weight_gm - round(weight_gm / 1000) * 1000) < 1e-6:
        return f"{int(round(weight_gm / 1000))} kg"
    if weight_gm >= 1000:
        return f"{weight_gm / 1000:g} kg"
    if abs(weight_gm - round(weight_gm)) < 1e-6:
        return f"{int(round(weight_gm))} gm"
    return f"{weight_gm:g} gm"


async def main(apply: bool):
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]

    # Build packagings_by_id once for weight resolution.
    pkgs = await db.qc_packaging.find({}, {"_id": 0}).to_list(5000)
    packagings_by_id = {p["id"]: p for p in pkgs if p.get("id")}

    # Count dispatches per (product_id, variant_id, variant_name).
    pipeline = [
        {"$unwind": "$items"},
        {"$project": {
            "_id": 0,
            "product_id":   "$items.product_id",
            "variant_id":   {"$ifNull": ["$items.variant_id", ""]},
            "variant_name": {"$ifNull": ["$items.variant_name", ""]},
            "supplied":     {"$ifNull": ["$items.supplied_qty", 0]},
        }},
        {"$group": {
            "_id": {"pid": "$product_id", "vid": "$variant_id", "vname": "$variant_name"},
            "count": {"$sum": 1},
            "qty":   {"$sum": "$supplied"},
        }},
    ]
    rows = await db.retailer_dispatches.aggregate(pipeline).to_list(100000)

    # Group variants by product_id.
    per_product: dict = defaultdict(list)
    for r in rows:
        _id = r["_id"]
        pid = _id.get("pid") or ""
        if not pid:
            continue
        per_product[pid].append({
            "vid": _id.get("vid") or "",
            "vname": _id.get("vname") or "",
            "count": r.get("count") or 0,
            "qty":   r.get("qty") or 0,
        })

    products = await db.products.find({}, {"_id": 0}).to_list(5000)

    skipped_has_ov = 0
    skipped_no_history = 0
    proposals = []

    for p in products:
        if p.get("order_variants"):
            skipped_has_ov += 1
            continue
        pid = p.get("id")
        rows_for_p = per_product.get(pid, [])
        if not rows_for_p:
            skipped_no_history += 1
            continue
        # Dominant variant = largest total supplied qty (fall back to count
        # when every supplied is zero / missing).
        dominant = sorted(
            rows_for_p,
            key=lambda r: (float(r["qty"] or 0), int(r["count"] or 0)),
            reverse=True,
        )[0]
        # Packet detection = ANY past dispatch had 'packet'/'pkt' in name.
        has_packet = any(
            re.search(r"\bpackets?\b|\bpkt\b", (r["vname"] or ""), re.IGNORECASE)
            for r in rows_for_p
        )
        # Resolve dominant weight.
        weight, src = resolve_variant_weight(
            dominant["vname"], dominant["vid"],
            product_id=pid, packagings_by_id=packagings_by_id,
        )
        if weight is None:
            weight = _parse_weight_from_name(dominant["vname"])
        # Decide name + flags.
        if weight and weight > 0:
            name = _canonical_name_for_weight(weight, is_packet=has_packet)
            is_packet = has_packet
            weight_gm = float(weight)
        elif has_packet:
            name = "1 Packet"
            is_packet = True
            weight_gm = None
        else:
            # Last resort: use the dominant variant's own name verbatim.
            name = dominant["vname"] or "Default"
            is_packet = False
            weight_gm = None

        proposals.append({
            "product_id": pid,
            "product_name": p.get("name", ""),
            "dominant_variant": f'{dominant["vname"]!r} (vid={dominant["vid"]!r})',
            "dominant_count": dominant["count"],
            "dominant_qty": round(float(dominant["qty"] or 0), 2),
            "proposed_name": name,
            "proposed_weight_gm": weight_gm,
            "proposed_is_packet": is_packet,
            "all_variants_seen": [(r["vname"], r["count"]) for r in rows_for_p],
        })

    print(f"Scanned {len(products)} products.")
    print(f"  {skipped_has_ov} already have order_variants (skipped).")
    print(f"  {skipped_no_history} have no dispatch history (skipped).")
    print(f"  {len(proposals)} will be seeded.\n")

    for p in proposals[:200]:  # cap output
        print(
            f"- [{p['product_name']}] -> name={p['proposed_name']!r} "
            f"weight_gm={p['proposed_weight_gm']} is_packet={p['proposed_is_packet']} "
            f"(dominant {p['dominant_variant']}, count={p['dominant_count']}, qty={p['dominant_qty']})"
        )
        if len(p["all_variants_seen"]) > 1:
            others = [v for v in p["all_variants_seen"] if v[0] != p["dominant_variant"].split("'")[1]]
            print(f"    other variants seen: {others[:5]}")

    if len(proposals) > 200:
        print(f"... (and {len(proposals) - 200} more)")

    if not apply:
        print("\nDRY-RUN only. Re-run with --apply to persist.")
        return

    # Apply.
    now = datetime.now(timezone.utc)
    applied = 0
    for p in proposals:
        ov = {
            "id": str(uuid.uuid4()),
            "name": p["proposed_name"],
            "weight_gm": p["proposed_weight_gm"],
            "is_packet": p["proposed_is_packet"],
            "created_at": now,
            "source": "backfill",
        }
        res = await db.products.update_one(
            {"id": p["product_id"], "$or": [
                {"order_variants": {"$exists": False}},
                {"order_variants": None},
                {"order_variants": []},
            ]},
            {"$set": {
                "order_variants": [ov],
                "order_variant_rollup_overrides": {},
            }},
        )
        if res.modified_count:
            applied += 1
    print(f"\nAPPLIED order_variants to {applied} products.")


if __name__ == "__main__":
    apply = "--apply" in sys.argv
    asyncio.run(main(apply))
