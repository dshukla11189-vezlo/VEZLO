"""
Idempotent, in-process `order_variants` backfill.

The original one-shot script at `scripts/backfill_order_variants.py` was a CLI
tool run by hand. After a `Sync from Production` wiped the preview DB the
backfill was lost until an admin remembered to re-run it, so the user asked
for the backfill to run **automatically**:

  * on backend startup
  * at the end of every production-sync endpoint
  * at the end of every retailer-catalogue republish

This module is the single implementation shared by all those call sites.
It only touches products that currently have NO `order_variants` entry; any
product the admin has curated is left ALONE.

Returns a `{seeded_count, skipped_has_ov, skipped_no_history}` dict so the
caller can log a one-line summary.
"""
from __future__ import annotations

import logging
import re
import uuid
from collections import defaultdict
from datetime import datetime, timezone

from utils.variant_weight import resolve_variant_weight, _parse_weight_from_name

logger = logging.getLogger(__name__)


def _canonical_name_for_weight(weight_gm: float | None, is_packet: bool = False) -> str:
    """Mirror of scripts/backfill_order_variants.py:_canonical_name_for_weight."""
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


async def backfill_missing_order_variants(db, *, source_tag: str = "auto-backfill") -> dict:
    """
    Seed one `order_variants` entry for every product that currently has
    none, derived from the dominant actual-variant across ALL retailer_dispatches.

    Safe to call repeatedly: products with existing `order_variants` are
    untouched. Products with no dispatch history are skipped (no basis for
    a proposal).
    """
    # 1. Packaging weight lookup.
    packagings_by_id = {
        p["id"]: p
        for p in await db.qc_packaging.find({}, {"_id": 0}).to_list(5000)
        if p.get("id")
    }

    # 2. Dispatch-based dominant variant per product (all time).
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

    per_product: dict = defaultdict(list)
    for r in rows:
        _id = r["_id"]
        pid = _id.get("pid") or ""
        if not pid:
            continue
        per_product[pid].append({
            "vid":   _id.get("vid") or "",
            "vname": _id.get("vname") or "",
            "count": r.get("count") or 0,
            "qty":   r.get("qty") or 0,
        })

    # 3. Walk every product; seed a single OV where missing.
    products = await db.products.find(
        {}, {"_id": 0, "id": 1, "name": 1, "order_variants": 1},
    ).to_list(5000)

    seeded = 0
    skipped_has_ov = 0
    skipped_no_history = 0
    now = datetime.now(timezone.utc)

    for p in products:
        if p.get("order_variants"):
            skipped_has_ov += 1
            continue
        pid = p.get("id")
        if not pid:
            continue
        rows_for_p = per_product.get(pid, [])
        if not rows_for_p:
            skipped_no_history += 1
            continue

        dominant = sorted(
            rows_for_p,
            key=lambda r: (float(r["qty"] or 0), int(r["count"] or 0)),
            reverse=True,
        )[0]
        has_packet = any(
            re.search(r"\bpackets?\b|\bpkt\b", (r["vname"] or ""), re.IGNORECASE)
            for r in rows_for_p
        )
        weight, _ = resolve_variant_weight(
            dominant["vname"], dominant["vid"],
            product_id=pid, packagings_by_id=packagings_by_id,
        )
        if weight is None:
            weight = _parse_weight_from_name(dominant["vname"])

        if weight and weight > 0:
            name = _canonical_name_for_weight(weight, is_packet=has_packet)
            is_packet = has_packet
            weight_gm: float | None = float(weight)
        elif has_packet:
            name = "1 Packet"
            is_packet = True
            weight_gm = None
        else:
            name = dominant["vname"] or "Default"
            is_packet = False
            weight_gm = None

        ov = {
            "id":         str(uuid.uuid4()),
            "name":       name,
            "weight_gm":  weight_gm,
            "is_packet":  is_packet,
            "created_at": now,
            "source":     source_tag,
        }
        # Guarded update: only write when the product STILL has no OVs
        # (protects against a concurrent writer that beat us to it).
        res = await db.products.update_one(
            {
                "id": pid,
                "$or": [
                    {"order_variants": {"$exists": False}},
                    {"order_variants": None},
                    {"order_variants": []},
                ],
            },
            {"$set": {
                "order_variants": [ov],
                "order_variant_rollup_overrides": {},
            }},
        )
        if res.modified_count:
            seeded += 1

    summary = {
        "seeded_count": seeded,
        "skipped_has_ov": skipped_has_ov,
        "skipped_no_history": skipped_no_history,
        "source_tag": source_tag,
    }
    logger.info(
        "order_variants backfill (%s): seeded=%d, had_ov=%d, no_history=%d",
        source_tag, seeded, skipped_has_ov, skipped_no_history,
    )
    return summary
