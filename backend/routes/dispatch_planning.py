"""Dispatch Planning: Pre-plan dispatch quantities per product/retailer before
actual dispatch creation. Staff enters a target total qty at the product level,
tweaks the per-retailer allocation, variants and MRP, and saves. When the actual
dispatch form opens for a retailer, planned values pre-fill the dispatch line
items so staff only editss deltas.

Collection: `dispatch_plans` -- one doc per (plan_date, product_id).
"""
from datetime import datetime, timezone
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from dependencies import get_current_user, db

router = APIRouter()


# ================= Models =================

class RetailerAllocation(BaseModel):
    retailer_id: str
    retailer_name: Optional[str] = None
    indent_qty: float = 0
    planned_qty: float = 0
    variant: Optional[str] = ""       # variant NAME shown to staff, e.g. "500g"
    variant_id: Optional[str] = ""    # optional canonical variant id
    mrp: Optional[float] = 0


class DispatchPlanProduct(BaseModel):
    product_id: str
    product_name: Optional[str] = None
    category: Optional[str] = None
    unit: Optional[str] = "Kg"
    planned_total_qty: float = 0
    retailers: List[RetailerAllocation] = []


class SaveDispatchPlanRequest(BaseModel):
    date: str  # YYYY-MM-DD
    products: List[DispatchPlanProduct]


# ================= Helpers =================

async def _get_mrp_for(product_id: str, variant_id: str, plan_date: str) -> float:
    """Look up MRP for product+variant on the given date, falling back to
    the most recent daily_mrp entry for that pair, then to sticker_mrp_overrides.
    Returns 0 when nothing found."""
    if not product_id:
        return 0
    # 1. Exact match on plan_date
    doc = None
    if variant_id:
        doc = await db.daily_mrp.find_one(
            {"product_id": product_id, "variant_id": variant_id, "date": plan_date},
            {"_id": 0, "mrp": 1},
        )
    if not doc:
        # 2. Most recent daily_mrp for product+variant
        query = {"product_id": product_id}
        if variant_id:
            query["variant_id"] = variant_id
        cursor = db.daily_mrp.find(query, {"_id": 0, "mrp": 1, "date": 1}).sort("date", -1).limit(1)
        docs = await cursor.to_list(1)
        doc = docs[0] if docs else None
    if not doc:
        # 3. Sticker override
        override_query = {"product_id": product_id}
        if variant_id:
            override_query["variant_id"] = variant_id
        doc = await db.sticker_mrp_overrides.find_one(override_query, {"_id": 0, "mrp": 1})
    return float(doc.get("mrp", 0)) if doc else 0


async def _build_retailer_name_map() -> dict:
    users = await db.users.find({"role": "retailer"}, {"_id": 0, "id": 1, "name": 1, "company_name": 1}).to_list(2000)
    out = {}
    for u in users:
        out[u["id"]] = u.get("company_name") or u.get("name") or "Unknown"
    return out


async def _build_variant_name_map() -> dict:
    pkgs = await db.qc_packaging.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(1000)
    return {p["id"]: p.get("name", "") for p in pkgs}


# ================= Endpoints =================

@router.get("/dispatch-plans")
async def get_dispatch_plan(date: str, current_user: dict = Depends(get_current_user)):
    """Return per-product plan for the given date.

    - Aggregates indents for the date -> product_id -> per-retailer indent_qty.
    - Overlays saved dispatch_plans docs (if any) to persist staff edits.
    - Auto-populates retailer variant + MRP defaults when no plan exists yet.
    """
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    # 1. Pull indents for the date
    indent_query = {"indent_date": {"$regex": f"^{date}"}}
    indents = await db.retailer_indents.find(indent_query, {"_id": 0}).to_list(10000)

    retailer_name_map = await _build_retailer_name_map()
    variant_name_map = await _build_variant_name_map()

    # 2. Aggregate per product_id -> retailer_id -> indent_qty (+ variant_id observed)
    product_agg = {}  # pid -> {name, category, retailers: {rid: {indent_qty, variant_id}}}
    for ind in indents:
        rid = ind.get("retailer_id")
        for item in ind.get("items", []):
            pid = item.get("product_id")
            if not pid:
                continue
            qty = float(item.get("quantity", item.get("indent_qty", 0)) or 0)
            variant_id = item.get("variant_id") or item.get("packaging_id") or ""
            if pid not in product_agg:
                product_agg[pid] = {
                    "product_name": item.get("product_name", ""),
                    "category": item.get("category", "Other"),
                    "unit": item.get("unit", "Kg"),
                    "retailers": {},
                }
            r_slot = product_agg[pid]["retailers"].setdefault(
                rid, {"indent_qty": 0, "variant_id": variant_id, "retailer_name": retailer_name_map.get(rid) or ind.get("retailer_name", "Unknown")}
            )
            r_slot["indent_qty"] += qty
            if not r_slot.get("variant_id") and variant_id:
                r_slot["variant_id"] = variant_id

    # 3. Load saved dispatch_plans for the date and overlay
    saved_plans = await db.dispatch_plans.find({"plan_date": date}, {"_id": 0}).to_list(5000)
    saved_by_product = {sp["product_id"]: sp for sp in saved_plans}

    # 4. Build response products list
    products = []
    for pid, agg in product_agg.items():
        saved = saved_by_product.get(pid) or {}
        saved_retailers = {r["retailer_id"]: r for r in (saved.get("retailers") or [])}

        retailer_rows = []
        indent_total = 0
        for rid, r_slot in agg["retailers"].items():
            indent_qty = round(r_slot["indent_qty"], 3)
            indent_total += indent_qty
            saved_r = saved_retailers.get(rid) or {}
            variant_id = saved_r.get("variant_id") or r_slot.get("variant_id") or ""
            variant_name = saved_r.get("variant") or variant_name_map.get(variant_id, "")
            mrp = saved_r.get("mrp")
            if mrp is None:
                mrp = await _get_mrp_for(pid, variant_id, date)
            planned_qty = saved_r.get("planned_qty")
            if planned_qty is None:
                planned_qty = indent_qty  # sensible default = mirror the indent
            retailer_rows.append({
                "retailer_id": rid,
                "retailer_name": r_slot.get("retailer_name") or retailer_name_map.get(rid, "Unknown"),
                "indent_qty": indent_qty,
                "planned_qty": round(float(planned_qty), 3),
                "variant_id": variant_id,
                "variant": variant_name,
                "mrp": round(float(mrp or 0), 2),
            })

        # Sort retailers by name for stable UI
        retailer_rows.sort(key=lambda r: r["retailer_name"] or "")

        planned_total_qty = saved.get("planned_total_qty")
        if planned_total_qty is None:
            planned_total_qty = indent_total  # default to indent total

        # Variant mix summary: "500g x 8, 1kg x 4"
        variant_counts = {}
        for r in retailer_rows:
            key = r["variant"] or "-"
            variant_counts[key] = variant_counts.get(key, 0) + r["planned_qty"]
        variant_mix = ", ".join(
            f"{v} x {int(cnt) if float(cnt).is_integer() else round(cnt, 2)}"
            for v, cnt in sorted(variant_counts.items(), key=lambda kv: -kv[1])
        )

        products.append({
            "product_id": pid,
            "product_name": agg["product_name"],
            "category": agg["category"],
            "unit": agg["unit"],
            "indent_total_qty": round(indent_total, 3),
            "planned_total_qty": round(float(planned_total_qty), 3),
            "variant_mix": variant_mix,
            "surplus_deficit": round(float(planned_total_qty) - sum(r["planned_qty"] for r in retailer_rows), 3),
            "retailers": retailer_rows,
        })

    # Sort by category order then product name
    category_order = {"Fruits": 1, "Vegetables": 2, "Leafy": 3, "Exotic": 4, "Other": 5, "Sprouts": 6}
    products.sort(key=lambda p: (category_order.get(p.get("category") or "Other", 99), (p.get("product_name") or "").lower()))

    return {
        "date": date,
        "products": products,
        "product_count": len(products),
    }


@router.post("/dispatch-plans/save")
async def save_dispatch_plan(input: SaveDispatchPlanRequest, current_user: dict = Depends(get_current_user)):
    """Upsert dispatch plan for each product on the given date."""
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    now = datetime.now(timezone.utc).isoformat()
    saved = 0
    for p in input.products:
        retailers = [r.model_dump() for r in (p.retailers or [])]
        doc = {
            "plan_date": input.date,
            "product_id": p.product_id,
            "product_name": p.product_name,
            "category": p.category,
            "unit": p.unit,
            "planned_total_qty": float(p.planned_total_qty or 0),
            "retailers": retailers,
            "updated_at": now,
            "updated_by": current_user.get("user_id"),
        }
        result = await db.dispatch_plans.update_one(
            {"plan_date": input.date, "product_id": p.product_id},
            {"$set": doc, "$setOnInsert": {"created_at": now, "created_by": current_user.get("user_id")}},
            upsert=True,
        )
        saved += 1 if (result.upserted_id or result.modified_count) else 0

    return {"success": True, "saved": saved, "total": len(input.products)}


@router.get("/dispatch-plans/for-retailer")
async def get_plan_for_retailer(date: str, retailer_id: str, current_user: dict = Depends(get_current_user)):
    """Return a flat list of {product_id, variant_id, variant, planned_qty, mrp}
    for the given (date, retailer). Used by the dispatch form to auto-fill line items.
    Falls back to an empty list when no plan is saved."""
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    plans = await db.dispatch_plans.find({"plan_date": date}, {"_id": 0}).to_list(5000)
    lines = []
    for p in plans:
        for r in (p.get("retailers") or []):
            if r.get("retailer_id") != retailer_id:
                continue
            if float(r.get("planned_qty") or 0) <= 0:
                continue
            lines.append({
                "product_id": p.get("product_id"),
                "product_name": p.get("product_name"),
                "variant_id": r.get("variant_id"),
                "variant": r.get("variant"),
                "planned_qty": float(r.get("planned_qty") or 0),
                "mrp": float(r.get("mrp") or 0),
            })
    return {"date": date, "retailer_id": retailer_id, "lines": lines, "line_count": len(lines)}
