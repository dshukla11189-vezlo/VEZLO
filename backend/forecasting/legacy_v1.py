"""
legacy_v1.py - Legacy Auto-Indent (weekday-average) engine.

This is the ORIGINAL logic that lived in routes/admin.py before v2 statistical
model was introduced. It's preserved verbatim (logic-wise) so we can roll back
instantly by setting FORECAST_ENGINE=v1_weekday_avg.

Logic:
    - Fetch last 7 occurrences of target_date's weekday from retailer_closing
    - Fetch last 7 occurrences of the NEXT day's weekday
    - Average items_sold across those records
    - Sum both averages, apply +10% buffer -> recommended qty
"""
import uuid
from datetime import datetime, timezone


async def generate_auto_indent_v1(db, retailer: dict, target_date) -> dict:
    retailer_id = retailer["id"]
    retailer_name = retailer.get("company_name") or retailer.get("name", "Unknown")

    target_weekday = target_date.weekday()
    next_day_weekday = (target_weekday + 1) % 7
    weekday_names = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']

    closing_records = await db.retailer_closing.find({
        "retailer_id": retailer_id
    }).sort("closing_date", -1).to_list(200)

    def filter_by_weekday(records, weekday, before_date, max_count=7):
        filtered = []
        for record in records:
            try:
                raw = record.get("closing_date")
                if isinstance(raw, datetime):
                    rd = raw.date()
                elif isinstance(raw, str):
                    rd = datetime.strptime(raw[:10], "%Y-%m-%d").date()
                else:
                    continue
                if rd.weekday() == weekday and rd < before_date:
                    filtered.append(record)
                    if len(filtered) >= max_count:
                        break
            except Exception:
                continue
        return filtered

    target_day_records = filter_by_weekday(closing_records, target_weekday, target_date, 7)
    next_day_records   = filter_by_weekday(closing_records, next_day_weekday, target_date, 7)

    if len(target_day_records) == 0 and len(next_day_records) == 0:
        return {
            "success": False,
            "message": (
                f"No historical data found for {retailer_name}. "
                f"Needs closing records for {weekday_names[target_weekday]} or {weekday_names[next_day_weekday]}."
            ),
        }

    def averages(records):
        totals = {}
        for r in records:
            for item in r.get("items", []):
                pid = item.get("product_id")
                pname = item.get("product_name", "")
                sold = item.get("items_sold", 0) or 0
                if pid and sold > 0:
                    key = f"{pid}|{pname.strip()}"
                    if key not in totals:
                        totals[key] = {"product_id": pid, "product_name": pname, "total": 0, "count": 0}
                    totals[key]["total"] += sold
                    totals[key]["count"] += 1
        return {k: {"product_id": v["product_id"], "product_name": v["product_name"],
                    "avg_sold": v["total"] / v["count"]} for k, v in totals.items()}

    tgt = averages(target_day_records)
    nxt = averages(next_day_records)

    combined = {}
    for k, d in tgt.items():
        combined[k] = {"product_id": d["product_id"], "product_name": d["product_name"],
                       "target_day_avg": d["avg_sold"], "next_day_avg": 0}
    for k, d in nxt.items():
        if k in combined:
            combined[k]["next_day_avg"] = d["avg_sold"]
        else:
            combined[k] = {"product_id": d["product_id"], "product_name": d["product_name"],
                           "target_day_avg": 0, "next_day_avg": d["avg_sold"]}

    if not combined:
        return {"success": False, "message": f"No sales data found for {retailer_name}"}

    indent_items = []
    for _, d in combined.items():
        total_avg = d["target_day_avg"] + d["next_day_avg"]
        qty = round(total_avg * 1.1)
        if qty > 0:
            indent_items.append({
                "product_id": d["product_id"],
                "product_name": d["product_name"],
                "variant_id": "",
                "variant_name": "",
                "quantity": qty,
                "status": "pending",
            })

    if not indent_items:
        return {"success": False, "message": f"No products with positive sales for {retailer_name}"}

    # Drop products that admin has disabled from the Retailer Catalogue.
    from .service import _get_disabled_catalogue_product_ids
    disabled_pids = await _get_disabled_catalogue_product_ids(db)
    if disabled_pids:
        indent_items = [it for it in indent_items if it.get("product_id") not in disabled_pids]
        if not indent_items:
            return {
                "success": False,
                "message": (
                    f"All forecast products for {retailer_name} are currently "
                    "disabled from the Retailer Catalogue."
                ),
            }

    indent_items.sort(key=lambda x: x["product_name"])

    remarks_parts = []
    if target_day_records:
        remarks_parts.append(f"{len(target_day_records)} {weekday_names[target_weekday]}s")
    if next_day_records:
        remarks_parts.append(f"{len(next_day_records)} {weekday_names[next_day_weekday]}s")

    new_indent = {
        "id": str(uuid.uuid4()),
        "retailer_id": retailer_id,
        "retailer_name": retailer_name,
        "indent_date": target_date.isoformat(),
        "items": indent_items,
        "total_qty": sum(it["quantity"] for it in indent_items),
        "status": "pending",
        "remarks": f"Auto-generated (v1 weekday-avg) based on {' + '.join(remarks_parts)}",
        "is_auto_generated": True,
        "auto_indent_engine": "v1_weekday_avg",
        # Audit: admin-side auto-indent cron is effectively an Admin action.
        "created_by_role": "admin",
        "created_by_name": "Auto-generated",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.retailer_indents.insert_one(new_indent)

    return {
        "success": True,
        "message": f"Auto indent created for {retailer_name} with {len(indent_items)} products (v1)",
        "retailer_name": retailer_name,
        "indent_id": new_indent["id"],
        "products_count": len(indent_items),
        "total_qty": new_indent["total_qty"],
        "engine": "v1_weekday_avg",
    }
