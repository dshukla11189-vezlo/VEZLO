"""
In-process variant of `scripts/repair_order_variant_indent_lines.py`.

Why: that script moves retailer-indent lines that were saved under an
Order Variant id onto the real pack size so they line up with
retailer-placed lines in Stickers & MRP / daily MRP / dispatch. It was
only runnable by hand. The user asked for the same self-healing pattern
as the order_variants backfill: run automatically on backend startup,
scoped to pending indents.

Call signature mirrors `backfill_missing_order_variants`:
`repair_pending_indent_lines(db, source_tag="startup")` → summary dict.
Only `items[].variant_id` / `variant_name` change; the Order Variant is
kept on the line as `order_variant_id` / `order_variant_name`.
Quantities, prices and everything else are untouched.
"""
from __future__ import annotations

import logging
from collections import Counter

from utils.order_variant_packaging import pick_packaging_for_order_variant

logger = logging.getLogger(__name__)


def _repair_items(items, products_by_id, catalogue_by_pid, packagings_by_id):
    """Return (new_items, changes). Shared with the CLI script's `repair_items`
    but inlined here so this module has zero dependency on scripts/."""
    out, changes = [], []
    for it in items or []:
        pid = it.get("product_id") or ""
        vid = it.get("variant_id") or ""
        ov = next(
            (
                o for o in (products_by_id.get(pid, {}).get("order_variants") or [])
                if o.get("id") == vid
            ),
            None,
        )
        if ov and vid not in packagings_by_id:
            pick = pick_packaging_for_order_variant(
                ov, catalogue_by_pid.get(pid), packagings_by_id,
            )
            if pick:
                changes.append((it.get("product_name"), it.get("variant_name"), pick[1]))
                it = {
                    **it,
                    "variant_id":        pick[0],
                    "variant_name":      pick[1],
                    "order_variant_id":  ov.get("id"),
                    "order_variant_name": ov.get("name"),
                }
        out.append(it)
    return out, changes


async def repair_pending_indent_lines(db, *, source_tag: str = "auto-repair") -> dict:
    """Apply the OV→pack-size repair to every PENDING retailer indent.

    Idempotent and safe to call repeatedly: lines that already carry a
    live pack-size `variant_id` are skipped because the lookup `ov =
    next(...)` returns None for them. Only pending indents are touched
    (per user requirement).
    """
    packagings_by_id = {
        p["id"]: p
        for p in await db.qc_packaging.find({}, {"_id": 0}).to_list(5000)
        if p.get("id")
    }
    products_by_id = {
        p["id"]: p
        for p in await db.products.find(
            {"order_variants.0": {"$exists": True}},
            {"_id": 0, "id": 1, "order_variants": 1},
        ).to_list(5000)
    }
    catalogue_by_pid = {
        c["product_id"]: c
        for c in await db.retailer_catalogue.find(
            {}, {"_id": 0, "product_id": 1, "variants": 1},
        ).to_list(5000)
        if c.get("product_id")
    }
    ov_ids = [
        o["id"]
        for p in products_by_id.values()
        for o in p["order_variants"]
        if o.get("id")
    ]
    if not ov_ids:
        return {
            "indents_repaired": 0,
            "lines_repaired":   0,
            "source_tag":       source_tag,
        }

    query = {
        "status":            "pending",
        "items.variant_id":  {"$in": ov_ids},
    }

    n_indents = 0
    n_lines = 0
    summary: Counter = Counter()
    async for ind in db.retailer_indents.find(query, {"_id": 0, "id": 1, "items": 1}):
        new_items, changes = _repair_items(
            ind.get("items"), products_by_id, catalogue_by_pid, packagings_by_id,
        )
        if not changes:
            continue
        n_indents += 1
        n_lines += len(changes)
        for c in changes:
            summary[c] += 1
        await db.retailer_indents.update_one(
            {"id": ind["id"]}, {"$set": {"items": new_items}},
        )

    out = {
        "indents_repaired": n_indents,
        "lines_repaired":   n_lines,
        "source_tag":       source_tag,
    }
    logger.info(
        "retailer-indent OV→pack-size repair (%s): %d line(s) in %d pending indent(s)",
        source_tag, n_lines, n_indents,
    )
    return out
