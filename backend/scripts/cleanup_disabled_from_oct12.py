"""
One-time cleanup: strip catalogue-disabled items from Oct 12, 2026 indents.

Context
-------
Before the shared `filter_disabled_catalogue_items` helper was in place, the
field team path and the plan-based / auto-plan generation paths did not drop
catalogue-disabled products. On Oct 12 2026 that let the hidden flower SKUs
leak into several indents. This script surgically removes them from the
Oct 12 indents only, preserving everything else and appending a
`revision_history` entry so the audit trail stays honest.

Usage
-----
Dry run (default - prints what would change, does not write):
    python3 /app/backend/scripts/cleanup_disabled_from_oct12.py

Apply (actually mutates documents):
    python3 /app/backend/scripts/cleanup_disabled_from_oct12.py --apply

Safe to re-run: idempotent. If the disabled items are already gone the script
reports 0 changes and exits.
"""

import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

# Allow running from anywhere by adding the backend root to sys.path.
_BACKEND_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

load_dotenv(os.path.join(_BACKEND_ROOT, ".env"))

TARGET_DATE_PREFIX = "2026-10-12"


async def run(apply_changes: bool):
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]

    # 1. Build the disabled product set
    disabled_ids = set()
    disabled_names = {}
    async for doc in db.retailer_catalogue.find(
        {"show_on_portal": False}, {"_id": 0, "product_id": 1, "product_name": 1}
    ):
        pid = doc.get("product_id")
        if pid:
            disabled_ids.add(pid)
            disabled_names[pid] = doc.get("product_name")

    print(f"Catalogue-disabled products: {len(disabled_ids)}")

    # 2. Find Oct 12 indents containing any disabled product
    indents = await db.retailer_indents.find(
        {"indent_date": {"$regex": f"^{TARGET_DATE_PREFIX}"}},
        {"_id": 0, "id": 1, "retailer_name": 1, "items": 1, "revision_history": 1},
    ).to_list(5000)

    print(f"Oct 12 indents total: {len(indents)}")

    affected = []
    for ind in indents:
        bad_items = [
            it for it in (ind.get("items") or []) if it.get("product_id") in disabled_ids
        ]
        if bad_items:
            affected.append((ind, bad_items))

    print(f"Indents containing disabled items: {len(affected)}")

    if not affected:
        print("Nothing to clean up. Exiting.")
        return

    for ind, bad_items in affected[:20]:
        bad_names = sorted({it.get("product_name") or "?" for it in bad_items})
        print(
            f"  {ind.get('id')[:8]}... {ind.get('retailer_name') or '-'}: "
            f"{len(bad_items)}/{len(ind.get('items') or [])} to drop -> {bad_names}"
        )
    if len(affected) > 20:
        print(f"  ... and {len(affected) - 20} more")

    if not apply_changes:
        print("\nDry run mode - no documents modified. Re-run with --apply to persist.")
        return

    # 3. Apply the cleanup
    print("\nApplying cleanup ...")
    now_iso = datetime.now(timezone.utc).isoformat()
    cleaned = 0
    for ind, bad_items in affected:
        kept = [
            it for it in (ind.get("items") or []) if it.get("product_id") not in disabled_ids
        ]
        rev = list(ind.get("revision_history") or [])
        rev.append(
            {
                "revised_at": now_iso,
                "revised_by": "system",
                "revised_by_role": "system",
                "revised_by_name": "cleanup_disabled_from_oct12.py",
                "previous_item_count": len(ind.get("items") or []),
                "new_item_count": len(kept),
                "removed_product_ids": [it.get("product_id") for it in bad_items],
                "removed_product_names": sorted(
                    {it.get("product_name") or "?" for it in bad_items}
                ),
                "reason": "catalogue_disabled_cleanup",
            }
        )
        await db.retailer_indents.update_one(
            {"id": ind["id"]},
            {"$set": {"items": kept, "revision_history": rev}},
        )
        cleaned += 1

    print(f"Done. Updated {cleaned} indent documents.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually write changes. Without this flag the script runs in dry mode.",
    )
    args = parser.parse_args()
    asyncio.run(run(args.apply))
