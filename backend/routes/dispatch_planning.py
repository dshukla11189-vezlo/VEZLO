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
    default_variant: Optional[str] = ""
    default_mrp: Optional[float] = 0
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


async def _build_retailer_meta_map() -> dict:
    """Retailer id -> {name, category}. category is the business tier
    (Gold / Silver / Bronze / Platinum) - used by Dispatch Planning to lock
    minimum planned qty for premium tiers."""
    users = await db.users.find(
        {"role": "retailer"},
        {"_id": 0, "id": 1, "name": 1, "company_name": 1, "category": 1},
    ).to_list(2000)
    out = {}
    for u in users:
        out[u["id"]] = {
            "name": u.get("company_name") or u.get("name") or "Unknown",
            "category": u.get("category") or "",
        }
    return out


async def _build_retailer_name_map() -> dict:
    meta = await _build_retailer_meta_map()
    return {rid: m["name"] for rid, m in meta.items()}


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
    - Enriches product category from `products` collection so grouping works.
    - Returns available packaging variants + yesterday's recent variants
      per (product, retailer) for the variant autocomplete on the UI.
    """
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    # 1. Pull indents for the date
    indent_query = {"indent_date": {"$regex": f"^{date}"}}
    indents = await db.retailer_indents.find(indent_query, {"_id": 0}).to_list(10000)

    retailer_meta_map = await _build_retailer_meta_map()
    retailer_name_map = {rid: m["name"] for rid, m in retailer_meta_map.items()}
    retailer_category_map = {rid: m["category"] for rid, m in retailer_meta_map.items()}
    variant_name_map = await _build_variant_name_map()

    # Product -> {name, category, unit}. Indent items don't carry category, look
    # it up from `products` so the UI can group by Vegetables/Fruits/Leafy/...
    product_meta = {}
    products_docs = await db.products.find({}, {"_id": 0, "id": 1, "name": 1, "category": 1, "unit": 1}).to_list(5000)
    for pd in products_docs:
        product_meta[pd["id"]] = {
            "name": pd.get("name", ""),
            "category": pd.get("category") or "Other",
            "unit": pd.get("unit") or "Kg",
        }

    # Available packaging variants per product (unit-matched) for the variant dropdown
    all_pkgs = await db.qc_packaging.find({}, {"_id": 0}).to_list(1000)
    pkgs_by_unit = {}  # unit -> [ {id, name, size, unit} ]
    for pk in all_pkgs:
        unit = pk.get("unit") or "Kg"
        pkgs_by_unit.setdefault(unit, []).append({
            "id": pk.get("id"),
            "name": pk.get("name") or "",
            "size": pk.get("size"),
            "unit": unit,
        })

    # Yesterday's dispatch variants (recent) per (product, retailer) so UI can
    # push the last-used variant to the top of the suggestions. Also compute the
    # yesterday DEFAULT (most-used variant + most-common MRP) per product for
    # auto-populating the product-level Default Variant / Default MRP fields.
    from datetime import datetime as _dt, timedelta as _td
    try:
        yday = (_dt.fromisoformat(date) - _td(days=1)).strftime("%Y-%m-%d")
    except ValueError:
        yday = None

    recent_by_pr = {}    # (product_id, retailer_id) -> variant name
    recent_by_p = {}     # product_id -> [variant names] most-used first
    default_variant_by_p = {}  # product_id -> most-used variant yesterday
    default_mrp_by_p = {}      # product_id -> most-common MRP for that variant
    if yday:
        y_dispatches = await db.retailer_dispatches.find(
            {"dispatch_date": {"$regex": f"^{yday}"}},
            {"_id": 0, "retailer_id": 1, "items": 1},
        ).to_list(5000)
        variant_counter_by_p = {}
        mrp_counter_by_pv = {}  # (pid, variant_name) -> {mrp: count}
        for dsp in y_dispatches:
            rid = dsp.get("retailer_id")
            for it in dsp.get("items", []):
                pid = it.get("product_id")
                if not pid:
                    continue
                vname = it.get("variant_name") or variant_name_map.get(it.get("variant_id"), "")
                if not vname:
                    continue
                recent_by_pr[(pid, rid)] = vname
                variant_counter_by_p.setdefault(pid, {})
                variant_counter_by_p[pid][vname] = variant_counter_by_p[pid].get(vname, 0) + 1
                mrp = it.get("mrp") or 0
                if mrp:
                    key = (pid, vname)
                    mrp_counter_by_pv.setdefault(key, {})
                    mrp_counter_by_pv[key][mrp] = mrp_counter_by_pv[key].get(mrp, 0) + 1
        for pid, counts in variant_counter_by_p.items():
            ordered = [v for v, _ in sorted(counts.items(), key=lambda kv: -kv[1])]
            recent_by_p[pid] = ordered
            if ordered:
                default_variant_by_p[pid] = ordered[0]
                mrp_counts = mrp_counter_by_pv.get((pid, ordered[0]), {})
                if mrp_counts:
                    default_mrp_by_p[pid] = sorted(mrp_counts.items(), key=lambda kv: -kv[1])[0][0]

    # 2. Aggregate per product_id -> retailer_id -> indent_qty (+ variant_id observed)
    product_agg = {}
    for ind in indents:
        rid = ind.get("retailer_id")
        for item in ind.get("items", []):
            pid = item.get("product_id")
            if not pid:
                continue
            qty = float(item.get("quantity", item.get("indent_qty", 0)) or 0)
            variant_id = item.get("variant_id") or item.get("packaging_id") or ""
            meta = product_meta.get(pid) or {}
            if pid not in product_agg:
                product_agg[pid] = {
                    "product_name": item.get("product_name") or meta.get("name") or "",
                    "category": meta.get("category") or item.get("category") or "Other",
                    "unit": meta.get("unit") or item.get("unit") or "Kg",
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
        # Support MULTIPLE lines per retailer_id (add another variant feature)
        saved_lines_by_rid = {}
        for r in (saved.get("retailers") or []):
            saved_lines_by_rid.setdefault(r["retailer_id"], []).append(r)

        retailer_rows = []
        indent_total = 0
        for rid, r_slot in agg["retailers"].items():
            indent_qty = round(r_slot["indent_qty"], 3)
            indent_total += indent_qty
            saved_lines = saved_lines_by_rid.get(rid) or []

            if saved_lines:
                # Fan out saved lines - preserves add-another-variant edits
                for i, saved_r in enumerate(saved_lines):
                    variant_id = saved_r.get("variant_id") or ""
                    variant_name = saved_r.get("variant") or variant_name_map.get(variant_id, "")
                    mrp = saved_r.get("mrp")
                    if mrp is None:
                        mrp = await _get_mrp_for(pid, variant_id, date)
                    retailer_rows.append({
                        "line_id": f"{rid}-{i}",
                        "retailer_id": rid,
                        "retailer_name": r_slot.get("retailer_name") or retailer_name_map.get(rid, "Unknown"),
                        "retailer_category": retailer_category_map.get(rid, ""),
                        "indent_qty": indent_qty if i == 0 else 0,  # only first line carries indent qty
                        "is_primary": i == 0,
                        "planned_qty": round(float(saved_r.get("planned_qty") or 0), 3),
                        "variant_id": variant_id,
                        "variant": variant_name,
                        "mrp": round(float(mrp or 0), 2),
                    })
            else:
                variant_id = r_slot.get("variant_id") or ""
                variant_name = variant_name_map.get(variant_id, "")
                # Prefer yesterday's variant for this retailer+product if available
                if not variant_name:
                    variant_name = recent_by_pr.get((pid, rid), "")
                mrp = await _get_mrp_for(pid, variant_id, date)
                retailer_rows.append({
                    "line_id": f"{rid}-0",
                    "retailer_id": rid,
                    "retailer_name": r_slot.get("retailer_name") or retailer_name_map.get(rid, "Unknown"),
                    "retailer_category": retailer_category_map.get(rid, ""),
                    "indent_qty": indent_qty,
                    "is_primary": True,
                    "planned_qty": indent_qty,  # default = mirror the indent
                    "variant_id": variant_id,
                    "variant": variant_name,
                    "mrp": round(float(mrp or 0), 2),
                })

        # Sort retailers by name for stable UI (keep sub-lines together)
        retailer_rows.sort(key=lambda r: (r["retailer_name"] or "", r["line_id"]))

        planned_total_qty = saved.get("planned_total_qty")
        if planned_total_qty is None:
            planned_total_qty = indent_total  # default to indent total

        # Default variant + MRP at PRODUCT level: prefer explicitly saved value,
        # else yesterday's most-used variant + its most-common MRP. Cascades to
        # retailer sub-lines when unset.
        default_variant = saved.get("default_variant")
        if default_variant is None:
            default_variant = default_variant_by_p.get(pid, "")
        default_mrp = saved.get("default_mrp")
        if default_mrp is None:
            default_mrp = default_mrp_by_p.get(pid, 0)

        # Variant mix summary: "500g x 8, 1kg x 4"
        variant_counts = {}
        for r in retailer_rows:
            key = r["variant"] or "-"
            variant_counts[key] = variant_counts.get(key, 0) + r["planned_qty"]
        variant_mix = ", ".join(
            f"{v} x {int(cnt) if float(cnt).is_integer() else round(cnt, 2)}"
            for v, cnt in sorted(variant_counts.items(), key=lambda kv: -kv[1])
        )

        # Available packaging variants for this product's unit (dropdown source)
        unit = agg.get("unit") or "Kg"
        variant_options = pkgs_by_unit.get(unit, [])

        products.append({
            "product_id": pid,
            "product_name": agg["product_name"],
            "category": agg["category"],
            "unit": unit,
            "indent_total_qty": round(indent_total, 3),
            "planned_total_qty": round(float(planned_total_qty), 3),
            "default_variant": default_variant or "",
            "default_mrp": round(float(default_mrp or 0), 2),
            "variant_mix": variant_mix,
            "variant_options": variant_options,           # for autocomplete dropdown
            "recent_variants": recent_by_p.get(pid, []),  # yesterday's picks first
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
    """Upsert dispatch plan for each product on the given date.
    MRP is optional per line - staff can save partial plans and fill MRP later.
    Gold-tier retailers cannot have their planned qty reduced below their indent
    qty (business rule enforced server-side too)."""
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")

    # Gold-tier guardrail: sum(planned_qty) per (product, retailer) must be
    # >= indent_qty. Reject the save with the offending rows.
    retailer_meta_map = await _build_retailer_meta_map()
    violations = []
    for p in input.products:
        by_retailer = {}
        for r in (p.retailers or []):
            slot = by_retailer.setdefault(r.retailer_id, {"planned": 0.0, "indent": 0.0, "name": r.retailer_name})
            slot["planned"] += float(r.planned_qty or 0)
            # Primary sub-line carries indent_qty; secondary "add another variant"
            # lines have indent_qty = 0. Max() picks the primary value cleanly.
            slot["indent"] = max(slot["indent"], float(r.indent_qty or 0))
        for rid, agg in by_retailer.items():
            meta = retailer_meta_map.get(rid, {})
            if (meta.get("category") or "").lower() == "gold":
                if agg["planned"] + 1e-6 < agg["indent"]:
                    violations.append({
                        "product_name": p.product_name,
                        "retailer_name": agg["name"] or meta.get("name", ""),
                        "indent_qty": agg["indent"],
                        "planned_qty": round(agg["planned"], 3),
                    })
    if violations:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Gold-tier retailers must be planned at least at their indent qty",
                "violations": violations[:20],
                "violation_count": len(violations),
            },
        )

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
            "default_variant": p.default_variant or "",
            "default_mrp": float(p.default_mrp or 0),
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


@router.get("/dispatch-plans/retailer-categories")
async def get_retailer_categories(current_user: dict = Depends(get_current_user)):
    """Fresh map of retailer_id -> category (Gold, Silver, Bronze, Platinum).
    Dispatch Planning uses this to enforce Gold-tier floor with live data, so
    profile changes are reflected without re-loading the plan (which would
    discard the staff's in-progress edits)."""
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")
    meta = await _build_retailer_meta_map()
    return {rid: (m.get("category") or "") for rid, m in meta.items()}
