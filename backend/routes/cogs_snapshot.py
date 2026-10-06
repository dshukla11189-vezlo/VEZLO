"""
COGS Snapshot API
Provides a daily snapshot of Purchase Price (PP/kg), QC Selling Price, and Retail Selling Price
for all products on a given date, with carry-forward logic for missing data.
"""

from fastapi import APIRouter, HTTPException, Depends, Query
from motor.motor_asyncio import AsyncIOMotorDatabase
from datetime import datetime, timedelta
from typing import Optional
import logging

router = APIRouter(prefix="/api/cogs", tags=["COGS Snapshot"])

# Dependency to get database
async def get_db():
    from server import db
    return db

# Import get_current_user for auth
from dependencies import get_current_user


@router.get("/snapshot")
async def get_cogs_snapshot(
    date: str = Query(..., description="Date in YYYY-MM-DD format"),
    current_user: dict = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db)
):
    """
    Get COGS snapshot for all products on a given date.
    
    Returns:
    - product_name: Name of the product
    - pp_per_kg: Purchase Price per kg from daily_cogs (with carry-forward)
    - qc_sp_per_kg: QC Selling Price per kg from qc_grns (weighted avg, with carry-forward)
    - retail_sp_per_kg: Retail Selling Price per kg from retailer_dispatches (weighted avg, with carry-forward)
    - unit: Product unit
    - last_updated: Most recent update timestamp
    - pp_change: Change in PP vs previous day (positive = increase, negative = decrease)
    """
    
    # Verify admin access (same as backfill endpoint)
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    try:
        target_date = datetime.strptime(date, "%Y-%m-%d")
        target_date_str = date
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    
    # Get previous day for delta calculation
    prev_date = (target_date - timedelta(days=1)).strftime("%Y-%m-%d")
    
    # Get all products
    products = await db.products.find(
        {},
        {"_id": 0, "id": 1, "name": 1, "unit": 1, "is_combo": 1, "components": 1, "min_wholesale_qty": 1}
    ).to_list(500)
    product_map = {
        p["name"]: {
            "id": p.get("id"),
            "unit": p.get("unit", "Kg"),
            # min_wholesale_qty: minimum qty (kg) below which this product
            # is considered a non-viable retail sale when SP/CP margin is
            # thin. 15 kg is the business default; stored per-product in
            # the products collection.
            "min_wholesale_qty": p.get("min_wholesale_qty", 15),
        }
        for p in products
    }
    # Look-up for combo products so we can synthesize PP/kg from components
    # (combo products have no direct procurement so daily_cogs is 0 for them).
    combo_products = {
        p["name"]: p for p in products
        if p.get("is_combo") and p.get("components")
    }
    
    # Also get product names from daily_cogs that might not be in products collection
    cogs_products = await db.daily_cogs.distinct("product_name")
    for pname in cogs_products:
        if pname not in product_map:
            product_map[pname] = {"id": None, "unit": "Kg"}
    
    # Get PP/kg from daily_cogs for target date and previous dates (for carry-forward)
    # We look back up to 30 days
    start_lookback = (target_date - timedelta(days=30)).strftime("%Y-%m-%d")
    
    cogs_records = await db.daily_cogs.find(
        {"date": {"$gte": start_lookback, "$lte": target_date_str}},
        {"_id": 0, "product_name": 1, "date": 1, "daily_cogs": 1, "updated_at": 1}
    ).sort("date", -1).to_list(10000)
    
    # Build PP map with carry-forward
    pp_by_product = {}  # {product_name: {"value": pp, "date": date, "updated_at": ts}}
    pp_prev_by_product = {}  # Previous day's PP for delta calculation
    
    for cogs in cogs_records:
        pname = cogs.get("product_name")
        cogs_date = cogs.get("date", "")
        pp = cogs.get("daily_cogs", 0) or 0
        updated = cogs.get("updated_at", "")

        if pp <= 0:
            continue

        # For target date or earlier (carry-forward)
        if cogs_date <= target_date_str and pname not in pp_by_product:
            pp_by_product[pname] = {"value": pp, "date": cogs_date, "updated_at": updated}

        # For previous day PP (for delta)
        if cogs_date <= prev_date and pname not in pp_prev_by_product:
            pp_prev_by_product[pname] = pp

    # Purchase qty: sum procurement quantities for target_date, converted
    # to kg. We read `procurements` directly because `daily_cogs.today_qty`
    # is only populated for dates covered by the one-shot backfill job and
    # stays 0 for current days. Each procurement has `products: [{ quantity,
    # unit, unit_size }]` where unit_size is grams per unit for non-kg units.
    procurements_today = await db.procurements.find(
        {"date": {"$regex": f"^{target_date_str}"}},
        {"_id": 0, "products": 1}
    ).to_list(5000)
    purchase_qty_by_product = {}
    for proc in procurements_today:
        for item in (proc.get("products") or []):
            pname = item.get("product_name")
            qty = float(item.get("quantity") or 0)
            unit = (item.get("unit") or "").strip().lower()
            if not pname or qty <= 0:
                continue
            if "kg" in unit:
                qty_kg = qty
            else:
                try:
                    unit_size_g = float(item.get("unit_size") or 0)
                except (TypeError, ValueError):
                    unit_size_g = 0
                qty_kg = qty * (unit_size_g / 1000.0) if unit_size_g > 0 else qty
            purchase_qty_by_product[pname] = (purchase_qty_by_product.get(pname, 0) or 0) + qty_kg

    # -----------------------------------------------------------------
    # COMBO PRODUCTS: Compute PP/kg from components (weighted average).
    # Combo products have no direct procurement, so their daily_cogs is
    # always 0. We synthesize PP/kg from each component's PP/kg × its
    # weight_gm, then divide by total_weight_gm.
    #   pp_per_kg(combo) = Σ(weight_gm_i × pp_per_kg_i) / total_weight_gm
    # Components missing PP/kg are skipped from the sum but STILL count
    # toward total_weight_gm, so partial data produces a partial (lower)
    # cost rather than a wildly high one. If ZERO components have PP,
    # we leave the combo blank (matches current behaviour).
    # -----------------------------------------------------------------
    def _pp_for_prev(pname: str) -> float:
        # Resolve component PP for delta calculation.
        return pp_prev_by_product.get(pname, 0) or 0

    for combo_name, combo_prod in combo_products.items():
        components = combo_prod.get("components") or []
        if not components:
            continue
        total_weight = sum(float(c.get("weight_gm") or 0) for c in components)
        if total_weight <= 0:
            continue

        weighted_sum = 0.0
        weighted_sum_prev = 0.0
        latest_dep_date = ""
        latest_dep_updated = ""
        matched = False
        for c in components:
            w = float(c.get("weight_gm") or 0)
            if w <= 0:
                continue
            # Look up component by name first, fall back to product_id.
            comp_name = c.get("product_name")
            comp_pp_data = pp_by_product.get(comp_name) if comp_name else None
            if not comp_pp_data and c.get("product_id"):
                # Reverse lookup by product_id (rare fallback).
                for pn, pinfo in product_map.items():
                    if pinfo.get("id") == c.get("product_id"):
                        comp_pp_data = pp_by_product.get(pn)
                        comp_name = pn
                        break
            comp_pp = (comp_pp_data or {}).get("value", 0) or 0
            if comp_pp > 0:
                weighted_sum += w * comp_pp
                matched = True
                cdate = (comp_pp_data or {}).get("date", "")
                cupd = (comp_pp_data or {}).get("updated_at", "")
                if cdate > latest_dep_date:
                    latest_dep_date = cdate
                if cupd > latest_dep_updated:
                    latest_dep_updated = cupd
            weighted_sum_prev += w * _pp_for_prev(comp_name)

        if not matched:
            continue

        combo_pp = round(weighted_sum / total_weight, 2)
        combo_pp_prev = round(weighted_sum_prev / total_weight, 2) if weighted_sum_prev > 0 else 0

        # Only fill if the combo's own daily_cogs is empty/zero. If a
        # future flow ever writes a real number for the combo, we honour it.
        existing = pp_by_product.get(combo_name)
        if not existing or (existing.get("value", 0) or 0) <= 0:
            pp_by_product[combo_name] = {
                "value": combo_pp,
                "date": latest_dep_date or target_date_str,
                "updated_at": latest_dep_updated,
                "source": "combo_components",
            }
        if combo_name not in pp_prev_by_product and combo_pp_prev > 0:
            pp_prev_by_product[combo_name] = combo_pp_prev
    
    # Get QC Selling Price from qc_grns
    # We need weighted average of rate_per_kg for the product on the date
    qc_grns = await db.qc_grns.find(
        {},
        {"_id": 0, "items": 1}
    ).to_list(5000)
    
    # Build QC SP map with carry-forward
    qc_sp_by_product_date = {}  # {(product_name, date): {"total_value": x, "total_qty": y}}
    qc_qty_by_product = {}  # Track total QC dispatch qty for target date
    
    for grn in qc_grns:
        for item in grn.get("items", []):
            pname = item.get("product_name")
            dispatch_date = (item.get("dispatch_date") or "")[:10]
            rate_per_kg = item.get("rate_per_kg", 0) or 0
            qty_kg = item.get("grn_qty_kg", 0) or 0
            
            if not pname or not dispatch_date or rate_per_kg <= 0 or qty_kg <= 0:
                continue
            
            key = (pname, dispatch_date)
            if key not in qc_sp_by_product_date:
                qc_sp_by_product_date[key] = {"total_value": 0, "total_qty": 0}
            qc_sp_by_product_date[key]["total_value"] += rate_per_kg * qty_kg
            qc_sp_by_product_date[key]["total_qty"] += qty_kg
            
            # Track dispatch qty for target date
            if dispatch_date == target_date_str:
                if pname not in qc_qty_by_product:
                    qc_qty_by_product[pname] = 0
                qc_qty_by_product[pname] += qty_kg
    
    # Find QC SP for each product with carry-forward
    qc_sp_by_product = {}
    all_qc_dates = sorted(set(d for (_, d) in qc_sp_by_product_date.keys()), reverse=True)
    
    for pname in product_map.keys():
        # Find most recent date <= target_date with QC data
        for d in all_qc_dates:
            if d <= target_date_str:
                key = (pname, d)
                if key in qc_sp_by_product_date:
                    data = qc_sp_by_product_date[key]
                    if data["total_qty"] > 0:
                        qc_sp_by_product[pname] = {
                            "value": round(data["total_value"] / data["total_qty"], 2),
                            "date": d
                        }
                        break
    
    # Get Retail Selling Price from retailer_dispatches
    # We need weighted average of sell price per kg
    retail_dispatches = await db.retailer_dispatches.find(
        {"dispatch_date": {"$lte": target_date_str + "T23:59:59"}},
        {"_id": 0, "dispatch_date": 1, "retailer_name": 1, "items": 1}
    ).to_list(5000)
    
    # Get packaging weights for kg conversion
    packagings = await db.qc_packaging.find({}, {"_id": 0, "name": 1, "weight_gm": 1}).to_list(500)
    packaging_weights = {p["name"].lower().strip(): p.get("weight_gm", 0) for p in packagings}
    
    # Build Retail SP map
    retail_sp_by_product_date = {}  # {(product_name, date): {"total_value": x, "total_qty_kg": y}}
    retail_qty_by_product = {}  # Track total retail dispatch qty for target date
    
    for dispatch in retail_dispatches:
        # Bug1-fix: permanently exclude Wholesale from Retail SP (customer's explicit exclusion ask)
        if dispatch.get("retailer_name") == "Wholesale":
            continue
        dispatch_date = (dispatch.get("dispatch_date") or "")[:10]
        if not dispatch_date:
            continue
            
        for item in dispatch.get("items", []):
            pname = item.get("product_name")
            mrp = item.get("mrp", 0) or 0
            qty = item.get("supplied_qty", 0) or 0
            variant_name = (item.get("variant_name") or "").lower().strip()
            
            if not pname or mrp <= 0 or qty <= 0:
                continue
            
            # Convert to kg
            weight_gm = packaging_weights.get(variant_name, 0)
            if weight_gm <= 0:
                # Try to extract from variant name
                import re
                match = re.search(r'(\d+)\s*(?:gm|g|gram)', variant_name, re.IGNORECASE)
                if match:
                    weight_gm = int(match.group(1))
                else:
                    weight_gm = 1000  # Default to 1 kg
            
            qty_kg = (qty * weight_gm) / 1000
            total_value = item.get("total_value", 0) or (mrp * qty)
            
            key = (pname, dispatch_date)
            if key not in retail_sp_by_product_date:
                retail_sp_by_product_date[key] = {"total_value": 0, "total_qty_kg": 0}
            retail_sp_by_product_date[key]["total_value"] += total_value
            retail_sp_by_product_date[key]["total_qty_kg"] += qty_kg
            
            # Track dispatch qty for target date
            if dispatch_date == target_date_str:
                if pname not in retail_qty_by_product:
                    retail_qty_by_product[pname] = 0
                retail_qty_by_product[pname] += qty_kg
    
    # Find Retail SP for each product with carry-forward
    retail_sp_by_product = {}
    all_retail_dates = sorted(set(d for (_, d) in retail_sp_by_product_date.keys()), reverse=True)
    
    for pname in product_map.keys():
        for d in all_retail_dates:
            if d <= target_date_str:
                key = (pname, d)
                if key in retail_sp_by_product_date:
                    data = retail_sp_by_product_date[key]
                    if data["total_qty_kg"] > 0:
                        retail_sp_by_product[pname] = {
                            "value": round(data["total_value"] / data["total_qty_kg"], 2),
                            "date": d
                        }
                        break
    
    # ====================================================================
    # AA-backend: Get Retail Invoice Date from retailer_invoices
    # This is used by frontend's Retail sub-tab to filter "sold today" by invoice date
    # Keep retail_sp_date (dispatch-based) intact for other consumers
    # ====================================================================
    retail_invoices = await db.retailer_invoices.find(
        {"invoice_date": {"$regex": f"^{target_date_str}"}},
        {"_id": 0, "invoice_date": 1, "retailer_name": 1, "items": 1}
    ).to_list(length=None)
    
    # Build Retail Invoice SP map (same weighted-average pattern as dispatches)
    retail_invoice_sp_by_product = {}  # {product_name: {"total_value": x, "total_qty_kg": y}}
    retail_invoice_date_by_product = {}  # {product_name: invoice_date}
    
    for invoice in retail_invoices:
        # Bug1-fix: permanently exclude Wholesale from invoice-based Retail SP too (symmetric with dispatch loop)
        if invoice.get("retailer_name") == "Wholesale":
            continue
        invoice_date = (invoice.get("invoice_date") or "")[:10]
        if not invoice_date:
            continue
        
        for item in invoice.get("items", []):
            pname = item.get("product_name")
            # Use item's value fields - try multiple field names for compatibility
            mrp = item.get("mrp", 0) or item.get("rate", 0) or 0
            qty = item.get("supplied_qty", 0) or item.get("quantity", 0) or 0
            variant_name = (item.get("variant_name") or item.get("packaging_name") or "").lower().strip()
            
            if not pname or mrp <= 0 or qty <= 0:
                continue
            
            # Convert to kg using same logic as dispatches
            weight_gm = packaging_weights.get(variant_name, 0)
            if weight_gm <= 0:
                # Try to extract from variant name
                import re
                match = re.search(r'(\d+)\s*(?:gm|g|gram)', variant_name, re.IGNORECASE)
                if match:
                    weight_gm = int(match.group(1))
                else:
                    weight_gm = 1000  # Default to 1 kg
            
            qty_kg = (qty * weight_gm) / 1000
            total_value = item.get("total_value", 0) or item.get("amount", 0) or (mrp * qty)
            
            if pname not in retail_invoice_sp_by_product:
                retail_invoice_sp_by_product[pname] = {"total_value": 0, "total_qty_kg": 0}
            retail_invoice_sp_by_product[pname]["total_value"] += total_value
            retail_invoice_sp_by_product[pname]["total_qty_kg"] += qty_kg
            
            # Track the invoice date for this product
            retail_invoice_date_by_product[pname] = invoice_date
    
    # Build result
    result = []
    
    for pname, pinfo in sorted(product_map.items()):
        pp_data = pp_by_product.get(pname, {})
        qc_data = qc_sp_by_product.get(pname, {})
        # AA-fix: prefer invoice-based Retail SP (what the customer actually wants); fall back to dispatch-based
        _inv = retail_invoice_sp_by_product.get(pname, {})
        if _inv.get("total_qty_kg", 0) > 0:
            retail_data = {
                "value": round(_inv["total_value"] / _inv["total_qty_kg"], 2),
                "date": retail_invoice_date_by_product.get(pname),
            }
        else:
            retail_data = retail_sp_by_product.get(pname, {})
        
        pp_value = pp_data.get("value", 0)
        pp_prev = pp_prev_by_product.get(pname, 0)
        pp_change = round(pp_value - pp_prev, 2) if pp_value > 0 and pp_prev > 0 else None
        
        # Determine last updated (most recent of all sources)
        dates = []
        if pp_data.get("date"):
            dates.append(pp_data["date"])
        if qc_data.get("date"):
            dates.append(qc_data["date"])
        if retail_data.get("date"):
            dates.append(retail_data["date"])
        
        last_updated = max(dates) if dates else None
        
        # Only include products that have at least one data point
        if pp_value > 0 or qc_data.get("value", 0) > 0 or retail_data.get("value", 0) > 0:
            # Get dispatch quantities for target date
            qc_dispatch_qty = round(qc_qty_by_product.get(pname, 0), 2)
            retail_dispatch_qty = round(retail_qty_by_product.get(pname, 0), 2)
            purchase_qty = round(purchase_qty_by_product.get(pname, 0) or 0, 2)
            
            result.append({
                "product_name": pname,
                "product_id": pinfo.get("id"),
                "unit": pinfo.get("unit", "Kg"),
                "min_wholesale_qty": pinfo.get("min_wholesale_qty", 15),
                "pp_per_kg": round(pp_value, 2) if pp_value > 0 else None,
                "pp_date": pp_data.get("date"),
                "pp_change": pp_change,
                "purchase_qty": purchase_qty if purchase_qty > 0 else None,
                "qc_sp_per_kg": qc_data.get("value"),
                "qc_sp_date": qc_data.get("date"),
                "qc_dispatch_qty": qc_dispatch_qty if qc_dispatch_qty > 0 else None,
                "retail_sp_per_kg": retail_data.get("value"),
                "retail_sp_date": retail_data.get("date"),
                "retail_dispatch_qty": retail_dispatch_qty if retail_dispatch_qty > 0 else None,
                "retail_invoice_date": retail_invoice_date_by_product.get(pname),  # AA-backend: invoice-based date for Retail tab
                "last_updated": last_updated
            })
    
    # Sort by product name
    result.sort(key=lambda x: x["product_name"])
    
    return {
        "date": target_date_str,
        "products": result,
        "total_products": len(result)
    }
