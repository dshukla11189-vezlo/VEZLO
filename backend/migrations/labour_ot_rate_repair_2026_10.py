"""One-time, idempotent repair of auto-calculated overtime rates in salary history.

Bug: in the labour forms, typing a Monthly Salary auto-filled the OT rate as
Daily / 9 (e.g. 330 -> 36.67, 300 -> 33.33), silently replacing the real OT rate
(Rs 50). Payroll reads the rate per date from `salary_history`, so those dates
were paid at the auto-calculated rate even though the labour's current OT rate
is Rs 50.

Repair: for every labour whose CURRENT OT rate is a deliberate value (> 0 and not
Daily / 9), any historical `salary_history` entry whose OT rate is exactly its own
Daily / 9 is set to the current OT rate. Daily rates, effective dates and
attendance records are not touched. Labourers whose current OT rate is itself
the Daily / 9 value are only logged, because the intended rate is unknown.

Guarded by a sentinel in `data_migrations`, so it runs once per database.
"""
from datetime import datetime, timezone

MIGRATION_KEY = "labour_ot_rate_repair_2026_10"


def _is_auto(daily, ot):
    try:
        daily = float(daily or 0)
        ot = float(ot or 0)
    except (TypeError, ValueError):
        return False
    return daily > 0 and ot > 0 and abs(round(daily / 9, 2) - ot) < 0.011


async def run(db, logger):
    if await db.data_migrations.find_one({"_id": MIGRATION_KEY}):
        return {"skipped": True}

    repaired = []
    needs_review = []
    async for lab in db.labours.find({}, {"_id": 0}):
        current_ot = float(lab.get("default_overtime_rate", 0) or 0)
        history = lab.get("salary_history") or []
        if _is_auto(lab.get("default_daily_rate"), current_ot):
            needs_review.append(lab.get("name"))
            continue
        if current_ot <= 0 or not history:
            continue
        changed = 0
        for entry in history:
            if _is_auto(entry.get("daily_rate"), entry.get("overtime_rate")):
                entry["overtime_rate"] = current_ot
                entry["ot_rate_repaired_from"] = "daily_div_9_autofill"
                changed += 1
        if changed:
            await db.labours.update_one({"id": lab["id"]}, {"$set": {"salary_history": history}})
            repaired.append({"name": lab.get("name"), "entries": changed})

    result = {"repaired": repaired, "current_rate_is_auto_needs_review": needs_review}
    await db.data_migrations.insert_one({
        "_id": MIGRATION_KEY,
        "applied_at": datetime.now(timezone.utc).isoformat(),
        "result": result,
    })
    logger.info(f"{MIGRATION_KEY} applied: {result}")
    return result
