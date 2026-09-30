"""One-time, idempotent qc_packaging alignment (support ticket #265853).

- "450-500" (450 g) disagreed with "450-500 gm" (475 g) for the same pack size.
  Align it to the 475 g midpoint, only if it is still at the old 450 value.
- "400+ 450" (12 Brinjal Bharta dispatch lines) had no entry, so its weight came
  out as 0 and the quantity was treated as kg. Add it at the 425 g midpoint.

Guarded by a sentinel in `data_migrations`, so it runs once per database.
"""
import uuid
from datetime import datetime, timezone

MIGRATION_KEY = "pack_weight_alignment_2026_09"


async def run(db, logger):
    if await db.data_migrations.find_one({"_id": MIGRATION_KEY}):
        return {"skipped": True}

    result = {"updated_450_500": 0, "added_400_450": 0}

    upd = await db.qc_packaging.update_one(
        {"name": "450-500", "weight_gm": 450},
        {"$set": {"weight_gm": 475}},
    )
    result["updated_450_500"] = upd.modified_count

    if not await db.qc_packaging.find_one({"name": "400+ 450"}):
        await db.qc_packaging.insert_one({
            "id": str(uuid.uuid4()),
            "name": "400+ 450",
            "weight_gm": 425,
        })
        result["added_400_450"] = 1

    await db.data_migrations.insert_one({
        "_id": MIGRATION_KEY,
        "applied_at": datetime.now(timezone.utc).isoformat(),
        "result": result,
    })
    logger.info(f"{MIGRATION_KEY} applied: {result}")
    return result
