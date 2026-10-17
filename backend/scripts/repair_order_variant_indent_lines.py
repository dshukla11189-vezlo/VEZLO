"""Move retailer-indent lines that were saved under an Order Variant id onto
the real pack size, so they line up with retailer-placed lines in
Stickers & MRP / daily MRP / dispatch.

Only ``items[].variant_id`` / ``variant_name`` change; the Order Variant is
kept on the line as ``order_variant_id`` / ``order_variant_name``.
Quantities, prices and everything else are untouched.

Usage (from /app/backend):
    python scripts/repair_order_variant_indent_lines.py                 # dry run, pending indents
    python scripts/repair_order_variant_indent_lines.py --apply
    python scripts/repair_order_variant_indent_lines.py --since 2026-10-17 --all-statuses
"""
import argparse
import asyncio
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

from utils.order_variant_packaging import pick_packaging_for_order_variant  # noqa: E402


def repair_items(items, products_by_id, catalogue_by_pid, packagings_by_id):
    """Return (new_items, changes) where changes is a list of (product, from, to)."""
    out, changes = [], []
    for it in items or []:
        pid = it.get("product_id") or ""
        vid = it.get("variant_id") or ""
        ov = next(
            (o for o in (products_by_id.get(pid, {}).get("order_variants") or []) if o.get("id") == vid),
            None,
        )
        if ov and vid not in packagings_by_id:
            pick = pick_packaging_for_order_variant(ov, catalogue_by_pid.get(pid), packagings_by_id)
            if pick:
                changes.append((it.get("product_name"), it.get("variant_name"), pick[1]))
                it = {
                    **it,
                    "variant_id": pick[0],
                    "variant_name": pick[1],
                    "order_variant_id": ov.get("id"),
                    "order_variant_name": ov.get("name"),
                }
        out.append(it)
    return out, changes


async def main(apply: bool, since: str, all_statuses: bool):
    load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]

    packagings_by_id = {p["id"]: p for p in await db.qc_packaging.find({}, {"_id": 0}).to_list(5000) if p.get("id")}
    products_by_id = {
        p["id"]: p for p in await db.products.find(
            {"order_variants.0": {"$exists": True}}, {"_id": 0, "id": 1, "order_variants": 1},
        ).to_list(5000)
    }
    catalogue_by_pid = {
        c["product_id"]: c for c in await db.retailer_catalogue.find(
            {}, {"_id": 0, "product_id": 1, "variants": 1},
        ).to_list(5000) if c.get("product_id")
    }
    ov_ids = [o["id"] for p in products_by_id.values() for o in p["order_variants"] if o.get("id")]

    query = {"items.variant_id": {"$in": ov_ids}}
    if since:
        query["indent_date"] = {"$gte": since}
    if not all_statuses:
        query["status"] = "pending"

    n_indents = n_lines = 0
    summary = Counter()
    async for ind in db.retailer_indents.find(query, {"_id": 0}):
        new_items, changes = repair_items(ind.get("items"), products_by_id, catalogue_by_pid, packagings_by_id)
        if not changes:
            continue
        n_indents += 1
        n_lines += len(changes)
        for c in changes:
            summary[c] += 1
        print(f"{ind.get('indent_date', '')[:10]}  {ind.get('retailer_name', ind.get('retailer_id'))}: {len(changes)} line(s)")
        if apply:
            await db.retailer_indents.update_one({"id": ind["id"]}, {"$set": {"items": new_items}})

    print("\nLine changes (product, from -> to): count")
    for (prod, frm, to), n in sorted(summary.items(), key=lambda x: str(x[0])):
        print(f"  {prod}: {frm} -> {to}  x{n}")
    print(f"\n{'APPLIED' if apply else 'DRY RUN'}: {n_lines} line(s) in {n_indents} indent(s)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--since", default="", help="only indents with indent_date >= YYYY-MM-DD")
    ap.add_argument("--all-statuses", action="store_true", help="include non-pending indents")
    a = ap.parse_args()
    asyncio.run(main(a.apply, a.since, a.all_statuses))
