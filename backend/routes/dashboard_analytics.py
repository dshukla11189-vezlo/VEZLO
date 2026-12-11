"""
Dashboard & Analytics Routes
============================
Extracted from server.py for modular organization.
Handles dashboard stats, reports, analytics, daily purchase requirements,
retailer indents, dispatches, invoices, closing inventory, stickers & MRP,
auto-indent generation, and more.
"""
from fastapi import APIRouter, HTTPException, Depends, Response, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Any
import uuid
import asyncio
import io
import re
import calendar
from collections import defaultdict

from dependencies import (
    db,
    get_current_user,
    logger,
    HINDI_PRODUCT_NAMES,
    MARATHI_PRODUCT_NAMES,
    get_deleted_invoice_dispatch_ids,
    apply_deleted_invoice_filter,
    filter_deleted_invoice_dispatches,
)
from models import StockClosingEntry, StockClosingBulkEntry
from routes.qc_grn import calculate_grn_loss
from routes.products_packaging import extract_weight_from_packaging_name
from utils.retailers import get_active_retailers_on_date, alloc_residual_to_first
from routes.daily_cogs import get_daily_cogs_map
from routes.attendance import calculate_payroll
from utils.variant_weight import resolve_variant_weight
from routes.combo_utils import (
    is_combo_product,
    is_combo_product_db,
    get_combo_components_db,
    explode_combo_dispatch,
    find_product_by_alias,
    parse_combo_product,
    calculate_combo_cogs,
    calculate_combo_wastage_share,
    INGREDIENT_NAME_MAP,
)

router = APIRouter(tags=["dashboard_analytics"])


# ============================================================================
# SHARED HELPERS: Opening stock fallback + next-day wastage recompute
# ============================================================================

async def resolve_opening_stock(product_id: str, for_date: str):
    """Return the opening (qty, avg_price) a product should start the given
    date with, by looking at its MOST RECENT earlier CLOSED stock status
    (not just the previous day). Falls back to (0, 0) if none exists.

    Used by GET /stock-status/today, POST /stock-status/close and the
    procurement sync. User ask, Feb 2026: the previous-day-only lookup was
    wrong when the retailer skipped closing a day — the next day's opening
    would reset to zero even though stock was still on hand.
    """
    rec = await db.daily_stock_status.find_one(
        {
            "product_id": product_id,
            "date": {"$lt": for_date},
            "status": "closed",
        },
        {"_id": 0, "closing_qty": 1, "avg_price": 1, "date": 1},
        sort=[("date", -1)],
    )
    if not rec:
        return 0.0, 0.0
    return float(rec.get("closing_qty") or 0), float(rec.get("avg_price") or 0)


async def recompute_next_day_wastage_after_close(product_id: str, closed_date: str, new_closing_qty: float):
    """Called after a day is closed. If the NEXT day for this product also
    exists, rewrite its opening_qty to `new_closing_qty`. If that next day
    is ALREADY closed, recalculate its wastage using the same formula as
    the row-edit cascade (user ask, Feb 2026).
    """
    try:
        current_dt = datetime.strptime(str(closed_date)[:10], "%Y-%m-%d")
    except Exception:
        return False
    next_date = (current_dt + timedelta(days=1)).strftime("%Y-%m-%d")

    next_rec = await db.daily_stock_status.find_one(
        {"product_id": product_id, "date": next_date},
        {"_id": 0},
    )
    if not next_rec:
        return False

    updates = {"opening_qty": round(float(new_closing_qty or 0), 2)}

    if (next_rec.get("status") or "").lower() == "closed":
        next_opening = float(new_closing_qty or 0)
        next_purchase = float(next_rec.get("purchase_qty") or 0)
        next_dispatch = float(next_rec.get("dispatch_qty") or 0)
        next_closing = float(next_rec.get("closing_qty") or 0)
        next_avg_price = float(next_rec.get("avg_price") or 0)
        next_wastage_qty = max(0, next_opening + next_purchase - next_dispatch - next_closing)
        total_input = next_opening + next_purchase
        next_wastage_pct = (next_wastage_qty / total_input * 100) if total_input > 0 else 0
        updates["wastage_qty"] = round(next_wastage_qty, 2)
        updates["wastage_value"] = round(next_wastage_qty * next_avg_price, 2)
        updates["wastage_percent"] = round(next_wastage_pct, 2)

    await db.daily_stock_status.update_one(
        {"id": next_rec.get("id")},
        {"$set": updates},
    )
    return True




# ============================================================================
# REUSABLE HELPER: Recalculate dispatches for a specific date
# ============================================================================
async def recalculate_dispatches_for_date(date: str) -> dict:
    """
    Recalculate dispatch quantities for ALL stock status entries on a specific date.
    This is a reusable function that can be called from dispatch creation endpoints
    to auto-sync stock status when a new dispatch is added for an already-closed date.
    
    Returns: dict with message and updates list
    """
    # Get packaging weights from QC packaging table
    packaging_variants = await db.qc_packaging.find({}, {"_id": 0}).to_list(100)
    packaging_map = {}
    for p in packaging_variants:
        name = p['name']
        name_lower = name.lower().strip()
        weight = p.get('weight_gm') or extract_weight_from_packaging_name(name)
        if weight > 0:
            packaging_map[name_lower] = weight
            if 'packet' in name_lower:
                packaging_map[name_lower.replace('packet', '').strip()] = weight
            number_match = re.search(r'^(\d+)\s*(gm|g)?', name_lower)
            if number_match:
                packaging_map[number_match.group(1)] = weight
    
    # Get all products to build cost_alias mapping
    products = await db.products.find({}, {"_id": 0}).to_list(1000)
    cost_alias_id_map = {}
    for product in products:
        alias_id = product.get("cost_alias_product_id")
        if alias_id:
            cost_alias_id_map[product["id"]] = alias_id
    
    # Get all dispatches for the target date (filter at DB level)
    all_qc_dispatches = await db.qc_dispatches.find(
        {"dispatch_date": {"$regex": f"^{date}"}}, 
        {"_id": 0}
    ).to_list(None)
    # Exclude dispatches whose parent invoice was deleted (user ask, Dec 2026).
    _deleted_dispatch_ids = await get_deleted_invoice_dispatch_ids(db)
    all_retailer_dispatches = await db.retailer_dispatches.find(
        apply_deleted_invoice_filter(
            {"dispatch_date": {"$regex": f"^{date}"}},
            _deleted_dispatch_ids,
        ),
        {"_id": 0}
    ).to_list(None)
    
    # Calculate dispatch totals by product (use cost_alias mapping) WITH combo decomposition
    dispatches_by_product = {}
    all_dispatch_items = []
    
    for d in all_qc_dispatches + all_retailer_dispatches:
        for item in d.get("items", []):
            product_id = item.get("product_id")
            product_name = item.get("product_name", "")
            # Map to aliased product if applicable (e.g., Spinach → Palak)
            target_product_id = cost_alias_id_map.get(product_id, product_id)
            
            supplied_qty = item.get("supplied_qty", 0)
            packaging_name = (item.get("packaging_name") or item.get("variant_name") or "").lower().strip()
            
            # Collect for combo processing
            all_dispatch_items.append(item)
            
            # Skip combo products from direct dispatch counting (they don't have base stock)
            if is_combo_product(product_name):
                continue
            
            # Get weight from packaging map
            weight_gm = packaging_map.get(packaging_name)
            if not weight_gm:
                weight_gm = extract_weight_from_packaging_name(packaging_name)
            if not weight_gm:
                weight_gm = 1000  # Default 1kg
            
            qty_kg = (supplied_qty * weight_gm) / 1000
            
            # Use target_product_id (mapped from alias) for aggregation
            if target_product_id not in dispatches_by_product:
                dispatches_by_product[target_product_id] = {"qty": 0, "value": 0}
            dispatches_by_product[target_product_id]["qty"] += qty_kg
            dispatches_by_product[target_product_id]["value"] += supplied_qty * (item.get("rate") or 0)
    
    # Add combo ingredient dispatches to their respective base products
    dispatches_by_product = add_combo_ingredient_dispatches(
        dispatches_by_product, all_dispatch_items, products, packaging_map
    )
    
    # Get all stock status entries for the date
    stock_entries = await db.daily_stock_status.find({"date": date}, {"_id": 0}).to_list(500)
    
    updated_count = 0
    updates = []
    
    for entry in stock_entries:
        product_id = entry.get("product_id")
        old_dispatch = entry.get("dispatch_qty", 0)
        
        # Get new dispatch value
        dispatch_data = dispatches_by_product.get(product_id, {"qty": 0, "value": 0})
        new_dispatch = round(dispatch_data["qty"], 2)
        
        # Only update if there's a change
        if abs(new_dispatch - old_dispatch) > 0.001:
            # Recalculate wastage if entry is closed
            update_data = {
                "dispatch_qty": new_dispatch,
                "dispatch_value": round(dispatch_data["value"], 2)
            }
            
            # If closed, recalculate wastage
            if entry.get("status") == "closed" and entry.get("closing_qty") is not None:
                opening_qty = entry.get("opening_qty", 0)
                purchase_qty = entry.get("purchase_qty", 0)
                closing_qty = entry.get("closing_qty", 0)
                avg_price = entry.get("avg_price", 0)
                
                total_available = opening_qty + purchase_qty - new_dispatch
                wastage_qty = max(0, total_available - closing_qty)
                wastage_value = wastage_qty * avg_price
                total_input = opening_qty + purchase_qty
                wastage_percent = (wastage_qty / total_input * 100) if total_input > 0 else 0
                
                update_data.update({
                    "wastage_qty": round(wastage_qty, 2),
                    "wastage_value": round(wastage_value, 2),
                    "wastage_percent": round(wastage_percent, 2)
                })
            
            await db.daily_stock_status.update_one(
                {"date": date, "product_id": product_id},
                {"$set": update_data}
            )
            
            updates.append({
                "product_name": entry.get("product_name"),
                "old_dispatch": old_dispatch,
                "new_dispatch": new_dispatch
            })
            updated_count += 1
    
    return {
        "message": f"Recalculated {updated_count} entries for {date}",
        "updates": updates
    }


def add_combo_ingredient_dispatches(dispatches_by_product: dict, dispatch_items: list, products: list, packaging_map: dict) -> dict:
    """
    Process combo product dispatches and add ingredient quantities to their respective base products.
    
    NEW: First checks database is_combo flag and components array.
    FALLBACK: Uses legacy name-based parsing if no BOM structure exists.
    
    For example, if a combo "Immunity Booster Combo" with:
    - Ginger: 75 gm
    - Mint: 75 gm
    - Amla: 75 gm
    - Lemon: 75 gm
    
    And 100 packs were dispatched, this function adds:
    - 100 × 0.075 = 7.5 kg to Ginger's dispatch
    - 100 × 0.075 = 7.5 kg to Mint's dispatch
    - etc.
    
    Args:
        dispatches_by_product: Existing dispatch totals by product_id
        dispatch_items: List of dispatch items to process
        products: List of all products (for component lookup and name mapping)
        packaging_map: Packaging name to weight mapping (for legacy parsing)
    
    Returns:
        Updated dispatches_by_product dict with combo ingredients added
    """
    import logging
    
    # Build lookup maps
    product_name_to_id = {}
    product_id_to_product = {}
    for p in products:
        name_lower = p.get("name", "").lower().strip()
        product_name_to_id[name_lower] = p.get("id")
        if p.get("id"):
            product_id_to_product[p["id"]] = p
    
    logging.info(f"[COMBO_DEBUG] Processing {len(dispatch_items)} dispatch items for combo explosion")
    
    combo_count = 0
    db_combo_count = 0
    legacy_combo_count = 0
    
    for item in dispatch_items:
        product_name = item.get("product_name", "")
        product_id = item.get("product_id", "")
        
        # Get the product from database
        product = product_id_to_product.get(product_id)
        
        # Check if this is a combo using DATABASE structure first
        if product and is_combo_product_db(product):
            # Use database-based BOM structure
            combo_count += 1
            db_combo_count += 1
            
            components = product.get("components", [])
            supplied_qty = item.get("supplied_qty", 0) or item.get("quantity", 0) or 0
            
            if supplied_qty <= 0:
                logging.warning(f"[COMBO_DEBUG] DB combo has no supplied_qty: '{product_name}'")
                continue
            
            logging.info(f"[COMBO_DEBUG] DB Combo '{product_name}' x {supplied_qty} packs, {len(components)} components")
            
            for component in components:
                comp_product_id = component.get("product_id")
                comp_name = component.get("product_name", "")
                weight_gm = component.get("weight_gm", 0) or 0
                
                if not comp_product_id or weight_gm <= 0:
                    continue
                
                # Calculate kg of this component
                ingredient_qty_kg = (supplied_qty * weight_gm) / 1000
                
                logging.info(f"[COMBO_DEBUG] Component '{comp_name}' ({weight_gm}gm) x {supplied_qty} = {ingredient_qty_kg:.4f}kg")
                
                # Add to dispatches_by_product
                _add_ingredient_to_dispatches(
                    dispatches_by_product, 
                    comp_product_id, 
                    ingredient_qty_kg,
                    item.get("_is_qc", True)
                )
            continue
        
        # FALLBACK: Check if this is a combo using LEGACY name-based detection
        if not is_combo_product(product_name):
            continue
        
        combo_count += 1
        legacy_combo_count += 1
        logging.info(f"[COMBO_DEBUG] Legacy combo item: '{product_name}'")
        
        # Parse the combo to get ingredients
        combo_info = parse_combo_product(product_name)
        if not combo_info or not combo_info.get("ingredients"):
            logging.warning(f"[COMBO_DEBUG] Failed to parse legacy combo: '{product_name}'")
            continue
        
        logging.info(f"[COMBO_DEBUG] Parsed legacy combo '{product_name[:40]}...' -> {len(combo_info.get('ingredients', []))} ingredients")
        
        supplied_qty = item.get("supplied_qty", 0) or item.get("quantity", 0) or 0
        if supplied_qty <= 0:
            continue
        
        # Add each ingredient's quantity to its base product
        for ingredient in combo_info.get("ingredients", []):
            ing_name = ingredient.get("name", "")
            weight_gm = ingredient.get("weight_gm", 0) or 0
            
            if not ing_name or weight_gm <= 0:
                continue
            
            ingredient_qty_kg = (supplied_qty * weight_gm) / 1000
            
            # Find the product ID for this ingredient
            ing_name_lower = ing_name.lower().strip()
            comp_product_id = product_name_to_id.get(ing_name_lower)
            
            # Try alternative names if not found
            if not comp_product_id:
                alternatives = {
                    "fresh mint leaves": ["mint", "mint leaves"],
                    "curry leaves": ["curry"],
                    "green chilli": ["green chili", "chilli", "chili"],
                    "fenugreek (methi)": ["methi", "fenugreek"],
                    "palak": ["spinach"],
                    "lemon": ["lemon", "nimbu"],
                    "amla": ["amla", "gooseberry"],
                }
                for key, alts in alternatives.items():
                    if ing_name_lower == key or ing_name_lower in alts:
                        comp_product_id = product_name_to_id.get(key)
                        if not comp_product_id:
                            for alt in alts:
                                comp_product_id = product_name_to_id.get(alt)
                                if comp_product_id:
                                    break
                        break
            
            if comp_product_id:
                _add_ingredient_to_dispatches(
                    dispatches_by_product,
                    comp_product_id,
                    ingredient_qty_kg,
                    item.get("_is_qc", True)
                )
            else:
                logging.warning(f"[COMBO_DEBUG] No product ID found for ingredient '{ing_name}'")
    
    logging.info(f"[COMBO_DEBUG] Processed {combo_count} combos ({db_combo_count} DB-based, {legacy_combo_count} legacy)")
    return dispatches_by_product


def _add_ingredient_to_dispatches(dispatches_by_product: dict, product_id: str, qty_kg: float, is_qc: bool = True):
    """Helper to add ingredient quantity to dispatches_by_product in the correct format."""
    # Determine format from existing data
    is_new_format = False
    is_dict_format = False
    if dispatches_by_product:
        sample_val = next(iter(dispatches_by_product.values()), None)
        if sample_val:
            is_dict_format = isinstance(sample_val, dict)
            is_new_format = is_dict_format and "total" in sample_val
    
    if product_id not in dispatches_by_product:
        if is_new_format:
            dispatches_by_product[product_id] = {"total": 0, "qc": 0, "retail": 0}
        elif is_dict_format:
            dispatches_by_product[product_id] = {"qty": 0, "value": 0}
        else:
            dispatches_by_product[product_id] = 0
    
    if is_new_format:
        dispatches_by_product[product_id]["total"] += qty_kg
        if is_qc:
            dispatches_by_product[product_id]["qc"] += qty_kg
        else:
            dispatches_by_product[product_id]["retail"] += qty_kg
    elif is_dict_format:
        dispatches_by_product[product_id]["qty"] += qty_kg
    else:
        dispatches_by_product[product_id] += qty_kg


async def derive_fresh_wastage_for_date(
    date: str, 
    db_ref, 
    all_products: list = None,
    prefetched_data: dict = None
) -> dict:
    """
    Shared helper to derive fresh wastage data for a specific date.
    
    Can operate in two modes:
    1. Standalone (prefetched_data=None): Fetches all data from DB per-date
    2. Batch mode (prefetched_data provided): Uses pre-fetched data for efficiency
    
    prefetched_data structure (for batch mode):
    {
        "procurements_by_date": {date_str: [proc_items...]},
        "qc_dispatches_by_date": {date_str: [dispatches...]},
        "retailer_dispatches_by_date": {date_str: [dispatches...]},
        "stock_status_by_date": {date_str: [records...]},
        "daily_cogs_by_date": {date_str: {product_name: price}},
        "historical_prices": {product_id: price},
        "packaging_map": {variant_name: weight_gm}
    }
    
    Reads LIVE from:
    - procurements (with unit_size Kg conversion for Bunch/Piece/Pack/etc.)
    - qc_dispatches + retailer_dispatches (with combo decomposition)
    - daily_stock_status (for opening/closing)
    
    For CLOSED records: wastage_qty = max(0, opening + fresh_purchase - fresh_dispatch - closing)
    
    Pricing cascade:
    1. daily_cogs (WAC)
    2. procurement avg (purchase_value / purchase_qty)
    3. most-recent historical purchase_value/purchase_qty
    
    Returns:
    {
        "products": {
            product_id: {
                "product_id": str,
                "product_name": str,
                "opening_qty": float,
                "purchase_qty": float,
                "purchase_value": float,
                "dispatch_qty": float,
                "closing_qty": float,
                "wastage_qty": float,
                "wastage_value": float,
                "cogs_price": float,
                "status": str
            }
        },
        "daily_totals": {
            "total_wastage_kg": float,
            "total_wastage_value": float,
            "total_input": float
        }
    }
    
    NOTE: This helper is READ-ONLY - never writes to daily_stock_status.
    """
    MAX_REASONABLE_COGS_PER_KG = 5000
    
    # Get all products if not provided (for combo detection and packaging info)
    # Exclude image_url to reduce data transfer (~32MB savings)
    if all_products is None:
        all_products = await db_ref.products.find({}, {"_id": 0, "image_url": 0}).to_list(500)
    
    # Build packaging map (use prefetched if available)
    if prefetched_data and "packaging_map" in prefetched_data:
        packaging_map = prefetched_data["packaging_map"]
    else:
        # Build packaging_map from db.qc_packaging (mirrors recalculate_dispatches_for_date lines 55-68)
        packaging_variants = await db_ref.qc_packaging.find({}, {"_id": 0}).to_list(100)
        packaging_map = {}
        for pv in packaging_variants:
            name = pv.get('name', '')
            name_lower = name.lower().strip()
            weight = pv.get('weight_gm') or extract_weight_from_packaging_name(name)
            if weight and weight > 0:
                packaging_map[name_lower] = weight
                if 'packet' in name_lower:
                    packaging_map[name_lower.replace('packet', '').strip()] = weight
                number_match = re.search(r'^(\d+)\s*(gm|g)?', name_lower)
                if number_match:
                    packaging_map[number_match.group(1)] = weight
    
    # Build product name to ID mapping
    product_name_to_id = {}
    product_id_to_name = {}
    for p in all_products:
        pid = p.get("id")
        pname = p.get("name", "")
        if pid and pname:
            product_name_to_id[pname.lower().strip()] = pid
            product_id_to_name[pid] = pname
    
    # ===== 1. FRESH PURCHASE DATA from procurements =====
    # Track purchases by product with unit info: {"qty": float, "value": float, "unit": str}
    # For "Dozen" items, keep native unit and don't convert to Kg
    purchases_by_product = {}  # product_id -> {"qty": float, "value": float, "unit": str}
    
    if prefetched_data and "procurements_by_date" in prefetched_data:
        # Use pre-fetched procurements for this date
        day_procurements = prefetched_data["procurements_by_date"].get(date, [])
        for item in day_procurements:
            product_id = item.get("product_id")
            qty = item.get("quantity", 0) or 0
            unit = item.get("unit", "Kg")
            unit_size = item.get("unit_size", "")
            rate = item.get("rate", 0) or 0
            total_value = item.get("total", qty * rate)
            
            unit_lower = unit.lower().strip()
            
            # DOZEN: Keep in native unit, do NOT convert to Kg
            if unit_lower == "dozen":
                qty_final = qty
                unit_final = "Dozen"
            # Convert other units to Kg for Bunch/Piece/Pack/Packet/Box/Crate/Pcs
            elif unit_lower in ["bunch", "piece", "pack", "packet", "box", "crate", "pcs"]:
                weight_gm = None
                if unit_size:
                    try:
                        weight_gm = float(unit_size)
                    except (ValueError, TypeError):
                        pass
                if not weight_gm:
                    defaults = {'packet': 200, 'pack': 200, 'bunch': 250, 'piece': 100, 'pcs': 100, 'box': 5000, 'crate': 20000}
                    weight_gm = defaults.get(unit_lower)
                
                if weight_gm:
                    qty_final = (qty * weight_gm) / 1000
                else:
                    qty_final = qty
                unit_final = "Kg"
            else:
                qty_final = qty
                unit_final = "Kg"
            
            if product_id not in purchases_by_product:
                purchases_by_product[product_id] = {"qty": 0, "value": 0, "unit": unit_final}
            purchases_by_product[product_id]["qty"] += qty_final
            purchases_by_product[product_id]["value"] += total_value
            # If any purchase for this product is in Dozen, mark unit as Dozen
            if unit_final == "Dozen":
                purchases_by_product[product_id]["unit"] = "Dozen"
    else:
        # Standalone mode: fetch from DB
        procurements = await db_ref.procurements.find({}, {"_id": 0}).to_list(10000)
        for proc in procurements:
            proc_date = proc.get("date", "")
            if isinstance(proc_date, datetime):
                proc_date_str = proc_date.strftime('%Y-%m-%d')
            else:
                proc_date_str = str(proc_date)[:10]
            
            if proc_date_str != date:
                continue
            
            for item in proc.get("products", []):
                product_id = item.get("product_id")
                qty = item.get("quantity", 0) or 0
                unit = item.get("unit", "Kg")
                unit_size = item.get("unit_size", "")
                rate = item.get("rate", 0) or 0
                total_value = item.get("total", qty * rate)
                
                unit_lower = unit.lower().strip()
                
                # DOZEN: Keep in native unit, do NOT convert to Kg
                if unit_lower == "dozen":
                    qty_final = qty
                    unit_final = "Dozen"
                # Convert other units to Kg for Bunch/Piece/Pack/Packet/Box/Crate/Pcs
                elif unit_lower in ["bunch", "piece", "pack", "packet", "box", "crate", "pcs"]:
                    weight_gm = None
                    if unit_size:
                        try:
                            weight_gm = float(unit_size)
                        except (ValueError, TypeError):
                            pass
                    if not weight_gm:
                        defaults = {'packet': 200, 'pack': 200, 'bunch': 250, 'piece': 100, 'pcs': 100, 'box': 5000, 'crate': 20000}
                        weight_gm = defaults.get(unit_lower)
                    
                    if weight_gm:
                        qty_final = (qty * weight_gm) / 1000
                    else:
                        qty_final = qty
                    unit_final = "Kg"
                else:
                    qty_final = qty
                    unit_final = "Kg"
                
                if product_id not in purchases_by_product:
                    purchases_by_product[product_id] = {"qty": 0, "value": 0, "unit": unit_final}
                purchases_by_product[product_id]["qty"] += qty_final
                purchases_by_product[product_id]["value"] += total_value
                # If any purchase for this product is in Dozen, mark unit as Dozen
                if unit_final == "Dozen":
                    purchases_by_product[product_id]["unit"] = "Dozen"
    
    # ===== 2. FRESH DISPATCH DATA with combo ingredient decomposition =====
    dispatches_by_product = {}  # product_id -> float (qty in kg)
    all_dispatch_items = []
    
    # Build cost-alias map: aliased product_id → canonical product_id
    # Mirrors the pattern used in recalculate_dispatches_for_date lines 70-76.
    cost_alias_id_map = {}
    for p in all_products:
        alias_id = p.get("cost_alias_product_id")
        if alias_id:
            cost_alias_id_map[p["id"]] = alias_id
    
    if prefetched_data and "qc_dispatches_by_date" in prefetched_data:
        # Use pre-fetched dispatches
        qc_dispatches = prefetched_data["qc_dispatches_by_date"].get(date, [])
        retailer_dispatches = prefetched_data["retailer_dispatches_by_date"].get(date, [])
        # Even on the pre-fetched path, exclude any dispatch whose parent
        # invoice was deleted (user ask, Dec 2026).
        _dpre = prefetched_data.get("_deleted_dispatch_ids") or set()
        retailer_dispatches = filter_deleted_invoice_dispatches(retailer_dispatches, _dpre)
    else:
        # Standalone mode: fetch from DB
        qc_dispatches = await db_ref.qc_dispatches.find({
            "dispatch_date": {"$regex": f"^{date}"}
        }, {"_id": 0}).to_list(None)
        _deleted_dispatch_ids = await get_deleted_invoice_dispatch_ids(db_ref)
        retailer_dispatches = await db_ref.retailer_dispatches.find(
            apply_deleted_invoice_filter(
                {"dispatch_date": {"$regex": f"^{date}"}},
                _deleted_dispatch_ids,
            ),
            {"_id": 0},
        ).to_list(None)
    
    for dispatch in qc_dispatches + retailer_dispatches:
        is_qc = dispatch in qc_dispatches  # Track dispatch source (QC vs Retail)
        for item in dispatch.get("items", []):
            product_id = item.get("product_id")
            product_name = item.get("product_name", "")
            supplied_qty = item.get("supplied_qty", 0) or 0
            packaging_name = (item.get("packaging_name") or item.get("variant_name") or "").lower().strip()
            
            # Collect ALL items for combo processing (with source flag)
            item_with_source = {**item, "_is_qc": is_qc}
            all_dispatch_items.append(item_with_source)
            
            # Skip combo products from direct dispatch counting (they don't have base stock)
            if is_combo_product(product_name):
                continue
            
            # Fold aliased products into their canonical product (Spinach → Palak, Premium Mint → Mint)
            target_product_id = cost_alias_id_map.get(product_id, product_id)
            
            weight_gm = packaging_map.get(packaging_name)
            if not weight_gm:
                weight_gm = extract_weight_from_packaging_name(packaging_name)
            if not weight_gm:
                weight_gm = 1000  # Default 1kg
            
            qty_kg = (supplied_qty * weight_gm) / 1000
            
            if target_product_id not in dispatches_by_product:
                dispatches_by_product[target_product_id] = {"total": 0, "qc": 0, "retail": 0}
            dispatches_by_product[target_product_id]["total"] += qty_kg
            if is_qc:
                dispatches_by_product[target_product_id]["qc"] += qty_kg
            else:
                dispatches_by_product[target_product_id]["retail"] += qty_kg
    
    # Add combo ingredient dispatches to their respective base products
    dispatches_by_product = add_combo_ingredient_dispatches(
        dispatches_by_product, all_dispatch_items, all_products, packaging_map
    )
    
    # ===== 3. DAILY_COGS for pricing =====
    if prefetched_data and "daily_cogs_by_date" in prefetched_data:
        daily_cogs_map = prefetched_data["daily_cogs_by_date"].get(date, {})
    else:
        daily_cogs_records = await db_ref.daily_cogs.find(
            {"date": date},
            {"_id": 0, "product_name": 1, "daily_cogs": 1}
        ).to_list(1000)
        
        daily_cogs_map = {}
        for cogs in daily_cogs_records:
            pname = cogs.get("product_name", "")
            price = cogs.get("daily_cogs", 0) or 0
            if pname and price > 0:
                daily_cogs_map[pname] = price

    # ------ Combo Product BOM-based PP/kg injection ---------------------
    # Combo/Bill-of-Materials products (is_combo=True with components[])
    # never have direct procurement, so their `daily_cogs.daily_cogs` is 0.
    # To keep P&L / COGS accurate we synthesize each combo's PP/kg from
    # its components' PP/kg weighted by weight_gm:
    #   pp_per_kg(combo) = Σ(weight_gm_i × pp_per_kg_i) / total_weight_gm
    # This lets the regular non-combo code path (line ~1680) compute
    # the correct item_cogs = supplied_kg × avg_purchase_price for combos
    # whose name doesn't match the legacy "(gm Pack)-XX : (…)" pattern.
    for _p in all_products or []:
        if not _p.get("is_combo") or not _p.get("components"):
            continue
        _cname = _p.get("name")
        if not _cname or daily_cogs_map.get(_cname, 0) > 0:
            continue  # already populated by daily_cogs collection
        _total_w = 0.0
        _weighted = 0.0
        _any_matched = False
        for _c in _p["components"]:
            _w = float(_c.get("weight_gm") or 0)
            if _w <= 0:
                continue
            _total_w += _w
            _comp_pp = daily_cogs_map.get(_c.get("product_name"), 0) or 0
            if _comp_pp > 0:
                _weighted += _w * _comp_pp
                _any_matched = True
        if _any_matched and _total_w > 0:
            daily_cogs_map[_cname] = round(_weighted / _total_w, 4)
    # --------------------------------------------------------------------
    
    # ===== 4. HISTORICAL PRICES for fallback =====
    if prefetched_data and "historical_prices" in prefetched_data:
        historical_prices = prefetched_data["historical_prices"]
    else:
        historical_records = await db_ref.daily_stock_status.find(
            {"date": {"$lte": date}, "purchase_qty": {"$gt": 0}},
            {"_id": 0, "product_id": 1, "purchase_qty": 1, "purchase_value": 1, "date": 1}
        ).sort("date", -1).to_list(10000)
        
        historical_prices = {}
        for rec in historical_records:
            pid = rec.get("product_id")
            if pid and pid not in historical_prices:
                pqty = rec.get("purchase_qty", 0) or 0
                pval = rec.get("purchase_value", 0) or 0
                if pqty > 0:
                    historical_prices[pid] = pval / pqty
    
    # ===== 5. STOCK STATUS for opening/closing =====
    if prefetched_data and "stock_status_by_date" in prefetched_data:
        day_records = prefetched_data["stock_status_by_date"].get(date, [])
    else:
        day_records = await db_ref.daily_stock_status.find(
            {"date": date},
            {"_id": 0}
        ).to_list(500)
    
    # ===== 6. COMPUTE FRESH WASTAGE =====
    product_wastage = {}  # product_id -> {...}
    total_wastage_kg = 0  # Only Kg-tracked items
    total_wastage_value = 0
    total_input = 0
    # Separate tracking for Dozen items
    total_wastage_dozen = 0
    total_dozen_value = 0
    
    for record in day_records:
        product_name = record.get("product_name", "Unknown")
        product_id = record.get("product_id", "")
        status = record.get("status", "pending")
        
        # Get opening and closing from stored record
        opening_qty = record.get("opening_qty", 0) or 0
        closing_qty = record.get("closing_qty", 0) or 0
        
        # Use FRESH purchase data from procurements (includes unit info)
        fresh_purchase = purchases_by_product.get(product_id, {"qty": 0, "value": 0, "unit": "Kg"})
        purchase_qty = round(fresh_purchase["qty"], 2)
        purchase_value = round(fresh_purchase["value"], 2)
        # Get unit from procurement data; default to "Kg"
        product_unit = fresh_purchase.get("unit", "Kg")
        
        # Use FRESH dispatch data including combo ingredient decomposition
        fresh_dispatch_data = dispatches_by_product.get(product_id, {"total": 0, "qc": 0, "retail": 0})
        if isinstance(fresh_dispatch_data, dict):
            if "total" in fresh_dispatch_data:
                # New format with QC/Retail split
                fresh_dispatch_qty = fresh_dispatch_data.get("total", 0)
                qc_dispatch_qty = fresh_dispatch_data.get("qc", 0)
                retail_dispatch_qty = fresh_dispatch_data.get("retail", 0)
            else:
                # Legacy format
                fresh_dispatch_qty = fresh_dispatch_data.get("qty", 0)
                qc_dispatch_qty = fresh_dispatch_qty  # Assume all QC for legacy
                retail_dispatch_qty = 0
        else:
            fresh_dispatch_qty = fresh_dispatch_data
            qc_dispatch_qty = fresh_dispatch_qty
            retail_dispatch_qty = 0
        dispatch_qty = round(fresh_dispatch_qty, 2)
        
        # Compute wastage for CLOSED records only
        if status == "closed":
            wastage_qty = max(0, opening_qty + purchase_qty - dispatch_qty - closing_qty)
        else:
            # For non-closed, estimate potential wastage
            available = opening_qty + purchase_qty
            if available > 0 and closing_qty == 0:
                wastage_qty = max(0, available - dispatch_qty)
            else:
                wastage_qty = record.get("wastage_qty", 0) or 0
        
        wastage_qty = round(wastage_qty, 2)
        
        # Calculate QC vs Retail wastage allocation based on dispatch proportions
        total_dispatched = qc_dispatch_qty + retail_dispatch_qty
        if total_dispatched > 0 and wastage_qty > 0:
            qc_dispatch_pct = qc_dispatch_qty / total_dispatched
            retail_dispatch_pct = retail_dispatch_qty / total_dispatched
            qc_wastage_qty = round(wastage_qty * qc_dispatch_pct, 2)
            retail_wastage_qty = round(wastage_qty * retail_dispatch_pct, 2)
        else:
            # If no dispatch, attribute all wastage to QC (procurement stage)
            qc_wastage_qty = wastage_qty
            retail_wastage_qty = 0
        
        # ===== PRICING CASCADE =====
        cogs_price = 0
        
        # 1. Try daily_cogs (WAC)
        if product_name in daily_cogs_map and daily_cogs_map[product_name] > 0:
            cogs_price = daily_cogs_map[product_name]
        # 2. Fallback to procurement avg
        elif purchase_qty > 0:
            cogs_price = purchase_value / purchase_qty
        # 3. Fallback to historical price
        elif product_id and product_id in historical_prices:
            cogs_price = historical_prices[product_id]
        # 4. Fallback to stored avg_price from stock status record
        # (for products with no purchase on this day but have prior pricing)
        if cogs_price == 0:
            stored_avg_price = record.get("avg_price", 0) or 0
            if stored_avg_price > 0:
                cogs_price = stored_avg_price
        
        # Sanity check on COGS price
        if cogs_price > MAX_REASONABLE_COGS_PER_KG:
            cogs_price = 0  # Reset unreasonable price
        
        wastage_value = round(wastage_qty * cogs_price, 2)
        qc_wastage_value = round(qc_wastage_qty * cogs_price, 2)
        retail_wastage_value = round(retail_wastage_qty * cogs_price, 2)
        
        # Store result with QC/Retail breakdown and unit
        product_wastage[product_id] = {
            "product_id": product_id,
            "product_name": product_name,
            "unit": product_unit,  # "Kg" or "Dozen"
            "opening_qty": round(opening_qty, 2),
            "purchase_qty": purchase_qty,
            "purchase_value": round(purchase_value, 2),
            "dispatch_qty": dispatch_qty,
            "qc_dispatch_qty": round(qc_dispatch_qty, 2),
            "retail_dispatch_qty": round(retail_dispatch_qty, 2),
            "closing_qty": round(closing_qty, 2),
            "wastage_qty": wastage_qty,
            "wastage_value": wastage_value,
            "qc_wastage_qty": qc_wastage_qty,
            "qc_wastage_value": qc_wastage_value,
            "retail_wastage_qty": retail_wastage_qty,
            "retail_wastage_value": retail_wastage_value,
            "cogs_price": round(cogs_price, 2),
            "status": status
        }
        
        # Accumulate totals (skip combo products)
        # For Kg items: add to total_wastage_kg
        # For Dozen items: add to total_wastage_dozen (separate tracking)
        if not is_combo_product(product_name):
            if product_unit == "Dozen":
                total_wastage_dozen += wastage_qty
                total_dozen_value += wastage_value
            else:
                total_wastage_kg += wastage_qty
            total_wastage_value += wastage_value
            total_input += opening_qty + purchase_qty
    
    return {
        "products": product_wastage,
        "daily_totals": {
            "total_wastage_kg": round(total_wastage_kg, 2),
            "total_wastage_value": round(total_wastage_value, 2),
            "total_input": round(total_input, 2),
            # Separate Dozen totals
            "total_wastage_dozen": round(total_wastage_dozen, 2),
            "total_dozen_value": round(total_dozen_value, 2)
        }
    }


# SECTION: DASHBOARD & ANALYTICS ROUTES (Lines ~1839-2480)
# ============================================================================
@router.get("/reports/dashboard")
async def get_dashboard_stats(current_user: dict = Depends(get_current_user)):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Total products
    total_products = await db.products.count_documents({})
    
    # Total stock value
    products = await db.products.find({}, {"_id": 0}).to_list(1000)
    total_stock_value = sum((p.get("current_stock", 0) or 0) * (p.get("price_per_kg", 0) or 0) for p in products)
    
    # Today's orders
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    today_qc = await db.qc_orders.count_documents({"order_date": {"$gte": today.isoformat()}})
    today_retailer = await db.retailer_orders.count_documents({"order_date": {"$gte": today.isoformat()}})
    
    # Pending payments
    invoices = await db.invoices.find({}, {"_id": 0}).to_list(None)
    pending_payments = sum(inv.get("pending_amount", 0) for inv in invoices)
    
    # Today's wastage
    wastages = await db.wastage.find({"date": {"$gte": today.isoformat()}}, {"_id": 0}).to_list(None)
    today_wastage = sum(sum(item.get("quantity", 0) for item in w.get("products", [])) for w in wastages)
    
    return {
        "total_products": total_products,
        "total_stock_value": round(total_stock_value, 2),
        "today_qc_orders": today_qc,
        "today_retailer_orders": today_retailer,
        "pending_payments": round(pending_payments, 2),
        "today_wastage": round(today_wastage, 2)
    }

@router.get("/reports/today-summary")
async def get_today_summary(current_user: dict = Depends(get_current_user)):
    """Get today's quick summary for dashboard widget"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    
    # Today's dispatches
    dispatches = await db.qc_dispatches.find({
        "dispatch_date": {"$regex": f"^{today}"}
    }, {"_id": 0}).to_list(500)
    
    today_dispatch_count = len(dispatches)
    today_dispatch_value = 0
    product_sales = {}  # Track top selling products
    
    for d in dispatches:
        for item in d.get('items', []):
            qty = item.get('supplied_qty', 0) or 0
            rate = item.get('rate', 0) or 0
            amount = qty * rate
            today_dispatch_value += amount
            
            product_name = item.get('product_name', 'Unknown')
            if product_name not in product_sales:
                product_sales[product_name] = {"qty": 0, "amount": 0}
            product_sales[product_name]["qty"] += qty
            product_sales[product_name]["amount"] += amount
    
    # Today's Retailer Dispatches
    # Skip dispatches whose parent invoice was deleted (user ask, Dec 2026).
    _deleted_dispatch_ids = await get_deleted_invoice_dispatch_ids(db)
    retailer_dispatches = await db.retailer_dispatches.find(
        apply_deleted_invoice_filter(
            {"dispatch_date": {"$regex": f"^{today}"}},
            _deleted_dispatch_ids,
        ),
        {"_id": 0},
    ).to_list(500)
    
    today_retailer_dispatch_count = len(retailer_dispatches)
    today_retailer_value = sum(d.get('net_payable', 0) or 0 for d in retailer_dispatches)
    
    # Add retailer products to top products
    for d in retailer_dispatches:
        for item in d.get('items', []):
            qty = item.get('supplied_qty', 0) or 0
            amount = item.get('total_value', 0) or 0
            product_name = item.get('product_name', 'Unknown')
            if product_name not in product_sales:
                product_sales[product_name] = {"qty": 0, "amount": 0}
            product_sales[product_name]["qty"] += qty
            product_sales[product_name]["amount"] += amount
    
    # Pending indents (QC + Retailer)
    pending_qc_indents = await db.qc_indents.count_documents({
        "status": {"$in": ["pending", "partial"]}
    })
    pending_retailer_indents = await db.retailer_indents.count_documents({
        "status": {"$in": ["pending", "partial"]}
    })
    pending_indents = pending_qc_indents + pending_retailer_indents
    
    # Today's procurements
    procurements = await db.procurements.find({
        "date": {"$regex": f"^{today}"}
    }, {"_id": 0}).to_list(500)
    
    today_procurement_count = len(procurements)
    today_procurement_value = sum(p.get('total_amount', 0) or 0 for p in procurements)
    
    # Top 5 selling products today
    top_products = sorted(
        [{"name": k, **v} for k, v in product_sales.items()],
        key=lambda x: x["amount"],
        reverse=True
    )[:5]
    
    # Recent activity - last 5 dispatches/procurements
    recent_activity = []
    
    for d in dispatches[:3]:
        total_items = sum(item.get('supplied_qty', 0) for item in d.get('items', []))
        recent_activity.append({
            "type": "dispatch",
            "customer": d.get('customer_name', 'Unknown'),
            "items": total_items,
            "time": d.get('dispatch_time', '')
        })
    
    for p in procurements[:2]:
        recent_activity.append({
            "type": "procurement",
            "farmer": p.get('farmer_name', 'Unknown'),
            "amount": p.get('total_amount', 0),
            "time": ""
        })
    
    return {
        "today_dispatches": today_dispatch_count,
        "today_dispatch_value": round(today_dispatch_value, 2),
        "pending_indents": pending_indents,
        "today_procurements": today_procurement_count,
        "today_procurement_value": round(today_procurement_value, 2),
        "top_products": top_products,
        "recent_activity": recent_activity[:5]
    }

@router.get("/reports/pnl")
async def get_pnl_report(
    from_date: str = None,
    to_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """Get comprehensive P&L report with daily breakdown and customer-wise analysis"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Default to current month if no dates provided
    if not from_date:
        from_date = datetime.now(timezone.utc).replace(day=1).strftime('%Y-%m-%d')
    if not to_date:
        to_date = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    
    # Fetch daily COGS map for the date range (persisted daily snapshots)
    # This gives us date-specific COGS instead of overall average
    # Use a wider date range (30 days before from_date) to ensure fallback data for combo COGS
    try:
        from_date_obj = datetime.strptime(from_date, "%Y-%m-%d")
        extended_from_date = (from_date_obj - timedelta(days=30)).strftime("%Y-%m-%d")
    except Exception:
        extended_from_date = from_date
    daily_cogs_map = await get_daily_cogs_map(db, extended_from_date, to_date)
    
    # Load products early for BOM-based combo detection
    all_products_early = await db.products.find({}, {"_id": 0}).to_list(500)
    product_by_name_early = {p.get("name", "").lower().strip(): p for p in all_products_early if p.get("name")}
    product_by_id_early = {p.get("id"): p for p in all_products_early if p.get("id")}
    
    # Sales by customer
    sales_by_customer = {}
    sales_by_date = {}
    sales_by_product = {}
    # Product-level breakdown per date with customer info
    product_by_date = {}  # {date: {product: {sales, purchase, wastage, qty, customers: []}}}
    # NEW: Detailed line items per date for Customer->Product breakdown
    line_items_by_date = {}  # {date: [line_item, ...]}
    # Track GRN loss per date (difference between dispatched and received)
    grn_loss_by_date = {}  # {date: {value: X, qty_kg: Y}}
    total_sales = 0
    total_sales_qty = 0
    
    # ========== QC SALES (from GRN - actual received values) ==========
    try:
        # Filter GRNs by items.dispatch_date in range (uses index)
        qc_grns = await db.qc_grns.find(
            {"items.dispatch_date": {"$gte": from_date, "$lte": to_date + "T23:59:59"}},
            {"_id": 0}
        ).to_list(None)
    except Exception as e:
        logger.error(f"Database error fetching QC GRNs: {e}")
        raise HTTPException(status_code=503, detail="Database temporarily unavailable - failed to fetch QC GRNs")
    
    for grn in qc_grns:
        customer = grn.get("customer_name", "Unknown")
        
        for item in grn.get("items", []):
            # Use dispatch_date from item (actual delivery date) instead of grn_date (recording date)
            item_dispatch_date = item.get("dispatch_date", "")[:10]
            
            # Skip if outside date range
            if not item_dispatch_date or item_dispatch_date < from_date or item_dispatch_date > to_date:
                continue
            
            # Use GRN amount (actual received value) - handle both Ninjacart (amount) and manual entry (value) formats
            amount = item.get("amount", 0) or item.get("value", 0) or 0
            # Handle both Ninjacart (grn_qty, supplied_qty in units) and manual entry (grn_qty_kg, supplied_qty_kg in kg) formats
            qty = item.get("grn_qty", 0) or item.get("grn_qty_kg", 0) or item.get("supplied_qty", 0) or item.get("supplied_qty_kg", 0) or 0
            supplied_qty_units = item.get("supplied_qty", 0) or item.get("supplied_qty_kg", 0) or qty
            product = item.get("product_name", "Unknown")
            unit = item.get("packaging_name", "") or item.get("product_unit", "Kg")
            packaging_weight_gm = item.get("packaging_weight_gm", 0) or 0
            
            # If packaging_weight_gm not set, try to extract from packaging name
            if not packaging_weight_gm and unit:
                # Check for range pattern first (e.g., "90-110 gm", "200-250 gm")
                range_match = re.search(r'(\d+)\s*[-+]\s*(\d+)\s*(?:gm|g)?\b(?!\s*kg)', unit.lower())
                if range_match:
                    low = int(range_match.group(1))
                    high = int(range_match.group(2))
                    packaging_weight_gm = (low + high) // 2  # Use midpoint
                else:
                    # Single value with optional + (e.g., "100+ gm", "250 gm")
                    weight_match = re.search(r'(\d+)\+?\s*(?:gm|g)\b', unit.lower())
                    if weight_match:
                        packaging_weight_gm = float(weight_match.group(1))
            
            rate_per_kg = item.get("rate_per_kg", 0) or 0
            rate_per_unit = item.get("rate_per_unit", 0) or 0
            
            # Initialize date bucket if needed
            if item_dispatch_date not in sales_by_date:
                sales_by_date[item_dispatch_date] = {"sales": 0, "sales_qty": 0, "purchase": 0, "purchase_qty": 0, "wastage": 0, "variable_exp": 0, "fixed_exp": 0, "qc_sales": 0, "retail_sales": 0}
            if item_dispatch_date not in product_by_date:
                product_by_date[item_dispatch_date] = {}
            if item_dispatch_date not in line_items_by_date:
                line_items_by_date[item_dispatch_date] = []
            
            if customer not in sales_by_customer:
                sales_by_customer[customer] = {"amount": 0, "qty": 0, "invoices": 0, "type": "QC", "sales_dates": set()}
            
            # Calculate kg from DISPATCH qty (what was sent), not GRN qty (what was received)
            # Use supplied_qty for wastage distribution as it represents what was dispatched
            # Handle both formats: Ninjacart (units) and manual entry (already in kg)
            is_manual_entry = grn.get("source") == "manual_entry"
            
            if is_manual_entry:
                # Manual entries store qty directly in kg (supplied_qty_kg, grn_qty_kg)
                supplied_kg = item.get("supplied_qty_kg", 0) or item.get("supplied_qty", 0) or 0
                grn_kg = item.get("grn_qty_kg", 0) or item.get("grn_qty", 0) or supplied_kg
                grn_qty_kg = grn_kg
                # For manual entries, dispatch_qty_units IS the supplied_kg (already in kg, not units)
                dispatch_qty_units = supplied_kg
                # Also store the GRN rate from the manual entry (rate_per_kg)
                manual_rate_per_kg = item.get("rate_per_kg", 0) or 0
            else:
                # Ninjacart entries - convert units to kg using packaging weight
                manual_rate_per_kg = 0  # Not a manual entry
                dispatch_qty_units = item.get("supplied_qty", 0) or qty
                if packaging_weight_gm > 0:
                    # Convert dispatch units to kg
                    supplied_kg = (dispatch_qty_units * packaging_weight_gm) / 1000
                else:
                    # If no packaging weight, assume supplied_qty is already in kg
                    supplied_kg = dispatch_qty_units
                
                # GRN-based kg for P&L sales quantity (Ninjacart-accepted = actual sales)
                # This represents what was actually sold/accepted, not what was dispatched
                grn_qty_units = item.get("grn_qty", 0) or dispatch_qty_units
                if packaging_weight_gm > 0:
                    grn_kg = (grn_qty_units * packaging_weight_gm) / 1000
                else:
                    grn_kg = grn_qty_units
                
                # Also track GRN qty for loss calculation
                grn_qty_kg = item.get("grn_qty_kg", 0) or 0
                grn_qty_pcs = item.get("grn_qty", 0) or 0
                
                # Calculate grn_qty_kg if not directly available
                if grn_qty_kg == 0 and packaging_weight_gm > 0:
                    # Use grn_qty (piece count) to calculate kg if available
                    if grn_qty_pcs > 0:
                        grn_qty_kg = (grn_qty_pcs * packaging_weight_gm) / 1000
                    else:
                        # If no grn_qty, assume no loss (grn_qty_kg = supplied_kg)
                        grn_qty_kg = supplied_kg
            
            total_sales += amount
            total_sales_qty += grn_kg  # Use GRN qty (accepted qty) for sales quantity
            sales_by_customer[customer]["amount"] += amount
            sales_by_customer[customer]["qty"] += grn_kg  # Use GRN qty for customer sales
            sales_by_customer[customer]["sales_dates"].add(item_dispatch_date)  # Track unique sales dates
            sales_by_date[item_dispatch_date]["sales"] += amount
            sales_by_date[item_dispatch_date]["sales_qty"] += grn_kg  # Use GRN qty for daily sales
            sales_by_date[item_dispatch_date]["qc_sales"] = sales_by_date[item_dispatch_date].get("qc_sales", 0) + amount
            
            if product not in sales_by_product:
                sales_by_product[product] = {"sales_amount": 0, "sales_qty": 0, "purchase_amount": 0, "purchase_qty": 0, "wastage_amount": 0}
            sales_by_product[product]["sales_amount"] += amount
            sales_by_product[product]["sales_qty"] += grn_kg  # Use GRN qty for product sales
            
            # Product breakdown per date with customer tracking
            if product not in product_by_date[item_dispatch_date]:
                product_by_date[item_dispatch_date][product] = {"sales": 0, "sales_qty": 0, "sales_kg": 0, "purchase": 0, "purchase_qty": 0, "wastage": 0, "customers": {}}
            product_by_date[item_dispatch_date][product]["sales"] += amount
            product_by_date[item_dispatch_date][product]["sales_qty"] += grn_kg  # Use GRN qty
            product_by_date[item_dispatch_date][product]["sales_kg"] += grn_kg  # Use GRN qty for SP/Kg calculation
            # Track sales by customer for this product on this date
            if customer not in product_by_date[item_dispatch_date][product]["customers"]:
                product_by_date[item_dispatch_date][product]["customers"][customer] = {"sales": 0, "qty": 0}
            product_by_date[item_dispatch_date][product]["customers"][customer]["sales"] += amount
            product_by_date[item_dispatch_date][product]["customers"][customer]["qty"] += grn_kg  # Use GRN qty
            
            # Add detailed line item for this customer-product combination
            # Check if this is a combo product - PREFER database BOM over legacy name parsing
            db_product = product_by_name_early.get(product.lower().strip())
            qc_is_combo = False
            qc_combo_info = None
            qc_combo_cogs = 0
            qc_combo_cogs_breakdown = None
            
            # FIRST: Check database is_combo flag (BOM-based combos like 'Immunity Booster Combo')
            if db_product and is_combo_product_db(db_product):
                qc_is_combo = True
                components = db_product.get("components", [])
                
                # Build combo_info from database BOM
                total_weight_gm = sum(c.get("weight_gm", 0) for c in components)
                qc_combo_info = {
                    'name': db_product.get("name"),
                    'product_id': db_product.get("id"),
                    'total_weight_gm': total_weight_gm,
                    'ingredients': [],
                    'is_combo': True,
                    'source': 'database_bom'
                }
                
                # Calculate COGS from components using daily_cogs_map
                combo_cogs_total = 0
                cogs_breakdown = []
                
                for comp in components:
                    comp_product_id = comp.get("product_id")
                    comp_name = comp.get("product_name", "")
                    weight_gm = comp.get("weight_gm", 0)
                    weight_kg = weight_gm / 1000
                    
                    # Look up component product for COGS
                    comp_product = product_by_id_early.get(comp_product_id, {})
                    comp_product_name = comp_product.get("name", comp_name)
                    
                    # Find COGS rate for this component from daily_cogs_map
                    # Build available dates for fallback (sorted descending)
                    available_dates = sorted(set(d for (p, d) in daily_cogs_map.keys()), reverse=True)
                    cogs_rate = 0
                    cogs_date_used = item_dispatch_date
                    
                    # Try exact date match first
                    cogs_key = (comp_product_name, item_dispatch_date)
                    if cogs_key in daily_cogs_map:
                        cogs_rate = daily_cogs_map[cogs_key]
                    else:
                        # Try partial match for exact date
                        found = False
                        for (prod_name, date_str), rate in daily_cogs_map.items():
                            if date_str == item_dispatch_date and (comp_product_name.lower() in prod_name.lower() or prod_name.lower() in comp_product_name.lower()):
                                cogs_rate = rate
                                found = True
                                break
                        
                        # FALLBACK: If not found for exact date, try the most recent available date on or before dispatch date
                        if not found and available_dates:
                            for fallback_date in available_dates:
                                if fallback_date <= item_dispatch_date:  # Only use dates up to the dispatch date
                                    # Try exact match on fallback date
                                    fallback_key = (comp_product_name, fallback_date)
                                    if fallback_key in daily_cogs_map:
                                        cogs_rate = daily_cogs_map[fallback_key]
                                        cogs_date_used = fallback_date
                                        break
                                    # Try partial match on fallback date
                                    for (prod_name, d), rate in daily_cogs_map.items():
                                        if d == fallback_date and (comp_product_name.lower() in prod_name.lower() or prod_name.lower() in comp_product_name.lower()):
                                            cogs_rate = rate
                                            cogs_date_used = fallback_date
                                            found = True
                                            break
                                    if found:
                                        break
                    
                    comp_cogs = weight_kg * cogs_rate
                    combo_cogs_total += comp_cogs
                    
                    qc_combo_info['ingredients'].append({
                        'name': comp_product_name,
                        'product_id': comp_product_id,
                        'weight_gm': weight_gm
                    })
                    cogs_breakdown.append({
                        'name': comp_product_name,
                        'weight_gm': weight_gm,
                        'weight_kg': round(weight_kg, 4),
                        'cogs_rate_per_kg': round(cogs_rate, 2),
                        'cogs_amount': round(comp_cogs, 2)
                    })
                
                if combo_cogs_total > 0:
                    qc_combo_cogs = combo_cogs_total * dispatch_qty_units
                    qc_combo_cogs_breakdown = cogs_breakdown
                    import logging
                    logging.info(f"[QC_COMBO_COGS_DB] Product: {product}, Qty: {dispatch_qty_units}, COGS/pack: {combo_cogs_total:.2f}, Total COGS: {qc_combo_cogs:.2f}")
            
            # FALLBACK: Legacy name-based combo detection (products with ':' in name)
            elif is_combo_product(product):
                qc_is_combo = True
                qc_combo_info = parse_combo_product(product)
                if qc_combo_info:
                    qc_combo_info['source'] = 'legacy_name_parsing'
                    # Calculate combo COGS using daily_cogs_map
                    combo_cogs_result = calculate_combo_cogs(qc_combo_info, daily_cogs_map, item_dispatch_date)
                    if combo_cogs_result and combo_cogs_result.get('total_cogs_per_pack', 0) > 0:
                        qc_combo_cogs = combo_cogs_result['total_cogs_per_pack'] * dispatch_qty_units
                        qc_combo_cogs_breakdown = combo_cogs_result.get('ingredients_breakdown')
                        import logging
                        logging.info(f"[QC_COMBO_COGS_LEGACY] Product: {product[:50]}, Qty: {dispatch_qty_units}, COGS/pack: {combo_cogs_result['total_cogs_per_pack']}, Total COGS: {qc_combo_cogs}")
            
            # Update purchase tracking for combo products
            if qc_is_combo and qc_combo_cogs > 0:
                # Update product_by_date purchase for combo products
                product_by_date[item_dispatch_date][product]["purchase"] += qc_combo_cogs
                product_by_date[item_dispatch_date][product]["purchase_qty"] += dispatch_qty_units
                
                # Update daily purchase totals for combo
                sales_by_date[item_dispatch_date]["purchase"] = sales_by_date[item_dispatch_date].get("purchase", 0) + qc_combo_cogs
                sales_by_date[item_dispatch_date]["purchase_qty"] = sales_by_date[item_dispatch_date].get("purchase_qty", 0) + dispatch_qty_units
                
                # Update product-level purchase tracking
                if product not in sales_by_product:
                    sales_by_product[product] = {"sales_amount": 0, "sales_qty": 0, "purchase_amount": 0, "purchase_qty": 0, "wastage_amount": 0}
                sales_by_product[product]["purchase_amount"] += qc_combo_cogs
                sales_by_product[product]["purchase_qty"] += dispatch_qty_units
            
            line_items_by_date[item_dispatch_date].append({
                "customer": customer,
                "customer_type": "QC",
                "product": product,
                "unit": unit,
                "supplied_qty": round(dispatch_qty_units, 2),
                "supplied_kg": round(supplied_kg, 3),
                "grn_qty_kg": round(grn_kg, 3),  # GRN qty (what was actually accepted/sold)
                "revenue": round(amount, 2),
                "rate_per_kg": round(manual_rate_per_kg if is_manual_entry else rate_per_kg, 2),
                "rate_per_unit": round(rate_per_unit, 2),
                "is_manual_entry": is_manual_entry,  # Flag to identify manual GRN entries
                # COGS - for combos use pre-calculated, for others will be calculated later
                "cogs": round(qc_combo_cogs, 2) if qc_is_combo else 0,
                "wastage_kg": 0,
                "wastage_value": 0,
                # Combo product detection for QC items
                "is_combo": qc_is_combo,
                "combo_info": qc_combo_info,
                "combo_cogs_breakdown": qc_combo_cogs_breakdown
            })
            # Note: GRN loss is now calculated by the shared calculate_grn_loss() function
        
        # Only count invoice if this customer had items in the date range
        if customer in sales_by_customer:
            sales_by_customer[customer]["invoices"] = sales_by_customer[customer].get("invoices", 0) + 1
    
    # ========== PRE-CALCULATE AVERAGE PURCHASE PRICES (for COGS) ==========
    # First, load products to get cost_alias mappings
    all_products = await db.products.find({}, {"_id": 0}).to_list(500)
    product_id_to_name = {p.get("id"): p.get("name") for p in all_products}
    product_name_to_id = {p.get("name"): p.get("id") for p in all_products}
    # Build product lookup by name for combo detection (case-insensitive)
    product_by_name = {p.get("name", "").lower().strip(): p for p in all_products if p.get("name")}
    
    # Load packaging variants for weight lookup
    all_packaging = await db.qc_packaging.find({}, {"_id": 0}).to_list(500)
    packaging_weight_map = {}
    for pkg in all_packaging:
        pkg_name = (pkg.get("name") or "").strip().lower()
        pkg_weight = pkg.get("weight_gm", 0) or 0
        if pkg_name and pkg_weight > 0:
            packaging_weight_map[pkg_name] = pkg_weight
    
    # Build cost alias map: {product_name: aliased_product_name}
    # e.g., {"Spinach": "Palak"} means Spinach uses Palak's purchase cost
    cost_alias_map = {}
    # Also build reverse alias map: {aliased_product: [products_that_alias_to_it]}
    # e.g., {"Palak": ["Spinach"]} means Spinach is aliased to Palak
    reverse_alias_map = {}
    for p in all_products:
        alias_id = p.get("cost_alias_product_id")
        if alias_id and alias_id in product_id_to_name:
            alias_name = product_id_to_name[alias_id]
            cost_alias_map[p.get("name")] = alias_name
            # Build reverse map
            if alias_name not in reverse_alias_map:
                reverse_alias_map[alias_name] = []
            reverse_alias_map[alias_name].append(p.get("name"))
    
    # Fetch all procurements to calculate average purchase price per product
    all_procurements = await db.procurements.find({
        "date": {"$gte": from_date, "$lte": to_date + "T23:59:59"}
    }, {"_id": 0}).to_list(None)
    
    product_purchase_totals = {}  # {product: {amount: X, qty: Y}}
    for proc in all_procurements:
        for item in proc.get("products", []):
            product = item.get("product_name", "Unknown")
            qty = item.get("quantity", 0) or 0
            total_amt = item.get("total", 0) or 0
            unit = item.get("unit", "Kg")
            unit_size = item.get("unit_size", "")
            
            # Convert to Kg if unit is Bunch/Piece/Packet etc.
            if unit.lower() in ["bunch", "piece", "pack", "packet", "box", "crate", "dozen"] and unit_size:
                try:
                    weight_per_unit_gm = float(unit_size)
                    qty = (qty * weight_per_unit_gm) / 1000
                except (ValueError, TypeError):
                    pass
            
            if product not in product_purchase_totals:
                product_purchase_totals[product] = {"amount": 0, "qty": 0}
            product_purchase_totals[product]["amount"] += total_amt
            product_purchase_totals[product]["qty"] += qty
    
    # Calculate average price per Kg for each product
    avg_price_by_product = {}
    for product, data in product_purchase_totals.items():
        if data["qty"] > 0:
            avg_price_by_product[product] = data["amount"] / data["qty"]
        else:
            avg_price_by_product[product] = 0
    
    # ========== RETAILER SALES (from Retailer Dispatches - GROSS MRP) ==========
    # Fetch all dispatches in range. Previously capped at 1000 which caused the
    # Customer P&L drill-down to silently drop data past ~Aug 20 for wide ranges.
    # User ask (Dec 2026): exclude dispatches whose parent invoice was deleted
    # (`invoice_deleted: true`) and legacy deletes captured in
    # `deleted_invoices_audit.dispatch_ids` so P&L doesn't double-count
    # cancelled business. See `apply_deleted_invoice_filter` in dependencies.py.
    deleted_dispatch_ids = await get_deleted_invoice_dispatch_ids(db)
    _dispatch_query = apply_deleted_invoice_filter(
        {"dispatch_date": {"$gte": from_date, "$lte": to_date + "T23:59:59"}},
        deleted_dispatch_ids,
    )
    retailer_dispatches = await db.retailer_dispatches.find(
        _dispatch_query, {"_id": 0}
    ).to_list(None)
    
    # Fetch all retailers to get company names
    all_retailers = await db.users.find({"role": "retailer"}, {"_id": 0}).to_list(500)
    retailer_company_map = {r.get("id"): r.get("company_name", r.get("name", "Unknown")) for r in all_retailers}
    
    # Fetch first dispatch date for each retailer (for VE allocation filtering)
    # Exclude deleted-invoice dispatches here too (user ask, Dec 2026).
    first_dispatch_pipeline = [
        {"$match": apply_deleted_invoice_filter({}, deleted_dispatch_ids)},
        {"$group": {
            "_id": "$retailer_id",
            "first_dispatch_date": {"$min": "$date"}
        }}
    ]
    first_dispatch_results = await db.retailer_dispatches.aggregate(first_dispatch_pipeline).to_list(500)
    retailer_first_dispatch = {
        r["_id"]: str(r["first_dispatch_date"])[:10] if r.get("first_dispatch_date") else None
        for r in first_dispatch_results
    }
    # Enrich retailers with first_dispatch_date
    for r in all_retailers:
        rid = r.get("id")
        if rid and rid in retailer_first_dispatch:
            r["first_dispatch_date"] = retailer_first_dispatch[rid]
    
    # Fetch packagings to resolve UUID variant names
    all_packagings = await db.qc_packaging.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(500)
    packaging_id_to_name = {p.get("id"): p.get("name", "") for p in all_packagings}
    # id -> packaging (with weight_gm) so P&L weight can be resolved from variant_id,
    # not only from the variant_name label (which can read 'Unknown Variant').
    _pkg_rows = await db.qc_packaging.find({}, {"_id": 0, "id": 1, "name": 1, "weight_gm": 1}).to_list(500)
    packagings_by_id = {p.get("id"): p for p in _pkg_rows if p.get("id")}

    def weight_from_variant_id(variant_id, variant_name, product_id=""):
        """Weight in gm from the variant_id only (None if the id is unknown)."""
        if not variant_id:
            return None
        w, src = resolve_variant_weight(variant_name or "", variant_id, product_id or "", packagings_by_id, None)
        return w if (w and src == "variant_id") else None
    
    # Helper function to resolve variant name (handle UUIDs)
    def resolve_variant_name(variant_name_raw):
        if not variant_name_raw:
            return "Kg"
        # Check if it looks like a UUID
        uuid_pattern = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I)
        if uuid_pattern.match(str(variant_name_raw)):
            # Try to resolve from packagings
            resolved = packaging_id_to_name.get(variant_name_raw, "")
            return resolved if resolved else variant_name_raw
        return variant_name_raw
    
    # Track QC vs Retail sales for bifurcation
    qc_sales_total = total_sales  # QC sales already calculated above
    qc_sales_qty = total_sales_qty
    retail_sales_total = 0
    retail_sales_qty = 0
    
    # Track retail-specific data
    retail_gross_mrp_by_date = {}  # Gross MRP before rejection/commission
    retail_rejection_by_date = {}  # Rejection value by date
    retail_commission_by_date = {}  # Commission by date
    retail_cogs_by_date = {}  # COGS for retail
    
    # Fetch all retailer rejections for the date range
    try:
        # NO LIMIT — a 10 000-row cap previously silently dropped
        # rejections past the first 10k rows (sorted by insertion order,
        # which is oldest-first). For wide date ranges this made every
        # customer's Rejection column blank after the cut-off date
        # (user-reported bug, Dec 2026).
        retailer_rejections = await db.retailer_rejections.find({
            "rejection_date": {"$gte": from_date, "$lte": to_date + "T23:59:59"}
        }, {"_id": 0}).to_list(None)
    except Exception as e:
        logger.error(f"Database error fetching retailer rejections: {e}")
        raise HTTPException(status_code=503, detail="Database temporarily unavailable - failed to fetch rejections")
    
    # Helper function to parse packaging weight from variant name (same logic as dispatch items)
    def get_packaging_weight_gm(unit_str):
        if not unit_str:
            return 0
        unit_lower = str(unit_str).lower()
        
        # Check for range pattern first (e.g., "90-110 gm", "200-250 gm")
        range_match = re.search(r'(\d+)\s*[-+]\s*(\d+)\s*(?:gm|g)?\b(?!\s*kg)', unit_lower)
        if range_match:
            low = int(range_match.group(1))
            high = int(range_match.group(2))
            return (low + high) // 2  # Use midpoint
        
        # Single value with optional + (e.g., "500+ gm", "250 gm")
        gm_match = re.search(r'(\d+)\+?\s*(?:gm|g)\b', unit_lower)
        if gm_match:
            return int(gm_match.group(1))
        kg_match = re.search(r'(\d+(?:\.\d+)?)\s*kg', unit_lower)
        if kg_match:
            return float(kg_match.group(1)) * 1000
        # Handle Half Dozen and Dozen variants (same as dispatch section)
        if 'half dozen' in unit_lower or 'half-dozen' in unit_lower:
            return 500
        elif 'dozen' in unit_lower and 'half' not in unit_lower:
            return 1000
        # Fallback patterns
        if 'bunch' in unit_lower:
            return 100  # Bunch is typically ~100gm
        return 0
    
    # Group rejections by date AND by retailer_id for accurate per-customer tracking
    # Also calculate rejection at COGS using actual product purchase prices
    rejection_by_retailer = {}  # retailer_id -> rejection_value (at MRP)
    rejection_cogs_by_retailer = {}  # retailer_id -> rejection_cogs (at purchase price)
    rejection_by_date_retailer = {}  # {date}_{retailer_id} -> {value: mrp_value, cogs: cogs_value}
    rejection_by_product_line = {}  # {date}_{retailer_id}_{product}_{variant} -> {value, cogs, qty}
    # Every raw rejection record keyed the same way as rejection_by_product_line
    # so we can tell later which keys never matched any dispatched line item
    # (product/variant mismatch).  Those unmatched rejections still hit the
    # retailer-date totals but would otherwise silently disappear at the
    # product-line level.  (Dec 2026 fix.)
    rejection_source_rows = []  # list of dicts: {key, date, retailer_id, product, variant, qty, value, cogs}
    
    # Helper to normalize product/variant key for matching
    def normalize_key(s):
        if not s:
            return ""
        # Convert to lowercase, strip whitespace, remove extra spaces
        return " ".join(str(s).lower().strip().split())
    
    def _pack_merge_key(u):
        # "500 gm", "500+ gm", "500gm" are the same pack size -> one merge key
        return re.sub(r'\s*\+?\s*(gm|g)\b', 'gm', normalize_key(u))
    
    for rej in retailer_rejections:
        rej_date = rej.get("rejection_date", "")[:10]
        product = rej.get("product_name", "")
        variant_name_raw = rej.get("variant_name", "")
        # Resolve variant_name in case it's stored as UUID
        variant_name = resolve_variant_name(variant_name_raw)
        quantity = rej.get("quantity", 0) or 0
        rejection_value = rej.get("rejection_value", 0) or 0
        retailer_id = rej.get("retailer_id", "")
        
        # Calculate COGS for this rejection item
        packaging_weight_gm = weight_from_variant_id(rej.get("variant_id"), variant_name, rej.get("product_id")) or get_packaging_weight_gm(variant_name)
        if packaging_weight_gm > 0:
            kg_rejected = quantity * (packaging_weight_gm / 1000)
        else:
            kg_rejected = quantity  # Fallback: assume qty is in kg
        
        # Look up purchase price - prioritize daily_cogs_map for date-specific COGS
        lookup_product = cost_alias_map.get(product, product)
        daily_cogs_key = (lookup_product, rej_date)
        if daily_cogs_key in daily_cogs_map and daily_cogs_map[daily_cogs_key] > 0:
            avg_purchase_price = daily_cogs_map[daily_cogs_key]
        else:
            # Fallback to avg_price_by_product
            avg_purchase_price = avg_price_by_product.get(lookup_product, 0)
            if avg_purchase_price == 0 and lookup_product != product:
                avg_purchase_price = avg_price_by_product.get(product, 0)
        
        rejection_cogs = kg_rejected * avg_purchase_price
        
        # Track by date (for daily_pnl totals)
        if rej_date not in retail_rejection_by_date:
            retail_rejection_by_date[rej_date] = {"qty": 0, "value": 0, "cogs": 0}
        retail_rejection_by_date[rej_date]["qty"] += quantity
        retail_rejection_by_date[rej_date]["value"] += rejection_value
        retail_rejection_by_date[rej_date]["cogs"] += rejection_cogs
        
        # Track by retailer_id (for customer_pnl totals)
        if retailer_id:
            if retailer_id not in rejection_by_retailer:
                rejection_by_retailer[retailer_id] = 0
                rejection_cogs_by_retailer[retailer_id] = 0
            rejection_by_retailer[retailer_id] += rejection_value
            rejection_cogs_by_retailer[retailer_id] += rejection_cogs
            
            # Track by date+retailer for exact customer-date lookup
            key = f"{rej_date}_{retailer_id}"
            if key not in rejection_by_date_retailer:
                rejection_by_date_retailer[key] = {"value": 0, "cogs": 0, "qty": 0}
            rejection_by_date_retailer[key]["value"] += rejection_value
            rejection_by_date_retailer[key]["cogs"] += rejection_cogs
            rejection_by_date_retailer[key]["qty"] += quantity
            
            # Track by date+retailer+product+variant for product-level line item lookup
            # Use normalized keys for consistent matching
            norm_product = normalize_key(product)
            norm_variant = normalize_key(variant_name)
            product_key = f"{rej_date}_{retailer_id}_{norm_product}_{norm_variant}"

            if product_key not in rejection_by_product_line:
                rejection_by_product_line[product_key] = {"value": 0, "cogs": 0, "qty": 0}
            rejection_by_product_line[product_key]["value"] += rejection_value
            rejection_by_product_line[product_key]["cogs"] += rejection_cogs
            rejection_by_product_line[product_key]["qty"] += quantity
            # Remember the raw row so we can later diff against which product
            # lines actually consumed it and expose any unmatched ones.
            rejection_source_rows.append({
                "key": product_key,
                "date": rej_date,
                "retailer_id": retailer_id,
                "product": product,
                "variant": variant_name,
                "qty": quantity,
                "value": rejection_value,
                "cogs": rejection_cogs,
            })
    
    for dispatch in retailer_dispatches:
        # Use company_name instead of retailer_name (owner's name)
        retailer_id = dispatch.get("retailer_id", "")
        company_name = retailer_company_map.get(retailer_id, dispatch.get("retailer_name", "Unknown"))
        customer = company_name + " (Retail)"
        dispatch_date = dispatch.get("dispatch_date", "")[:10]
        
        # Get GROSS MRP value (before commission deduction)
        gross_mrp = dispatch.get("total_mrp_value", 0) or 0
        commission_pct = dispatch.get("commission_percentage", 0) or 0
        # Note: dispatch-level commission is deliberately NOT computed here
        # anymore.  The previous implementation subtracted the retailer's
        # WHOLE-DAY rejection from every single dispatch of that retailer,
        # which double-counted when the retailer had >1 dispatch per day.
        # We now compute commission per line item below using the same
        # product-level rejection match that drives the rest of the P&L,
        # then roll it up to the dispatch and day totals.  (Dec 2026 fix.)
        commission_amount = 0
        
        if customer not in sales_by_customer:
            sales_by_customer[customer] = {"amount": 0, "qty": 0, "invoices": 0, "type": "Retail", "sales_dates": set(), "retailer_id": retailer_id}
        if dispatch_date not in sales_by_date:
            sales_by_date[dispatch_date] = {"sales": 0, "sales_qty": 0, "purchase": 0, "purchase_qty": 0, "wastage": 0, "variable_exp": 0, "fixed_exp": 0, "qc_sales": 0, "retail_sales": 0, "retail_gross_mrp": 0, "retail_rejection": 0, "retail_rejection_qty": 0, "retail_commission": 0, "retail_cogs": 0}
        if dispatch_date not in product_by_date:
            product_by_date[dispatch_date] = {}
        if dispatch_date not in line_items_by_date:
            line_items_by_date[dispatch_date] = []
        
        # Initialize retail tracking for this date
        if dispatch_date not in retail_gross_mrp_by_date:
            retail_gross_mrp_by_date[dispatch_date] = 0
            retail_commission_by_date[dispatch_date] = 0
            retail_cogs_by_date[dispatch_date] = 0
        
        dispatch_qty = 0
        dispatch_cogs = 0
        for item in dispatch.get("items", []):
            qty = item.get("supplied_qty", 0) or 0
            product = item.get("product_name", "Unknown")
            # Resolve UUID variant names to proper names
            raw_variant = item.get("variant_name", "") or "Kg"
            unit = resolve_variant_name(raw_variant)
            item_value = item.get("total_value", 0) or 0  # MRP * qty
            mrp = item.get("mrp", 0) or 0
            
            # Calculate supplied_kg - need to convert pieces to kg for packet items
            # Get packaging weight from item or extract from variant_name
            packaging_weight_gm = item.get("packaging_weight", 0) or item.get("packaging_weight_gm", 0)
            
            # Prefer the variant_id (reliable) over the variant_name label (can be 'Unknown Variant')
            if not packaging_weight_gm:
                packaging_weight_gm = weight_from_variant_id(item.get("variant_id"), unit, item.get("product_id")) or 0
            
            if not packaging_weight_gm and unit:
                # First, try to lookup weight from qc_packaging table
                variant_key = (unit or '').strip().lower()
                if variant_key in packaging_weight_map:
                    packaging_weight_gm = packaging_weight_map[variant_key]
                else:
                    # Try to extract weight from variant_name like "240-260 gm" or "200 gm"
                    # Check for range pattern first (e.g., "90-110 gm", "200-250 gm")
                    range_match = re.search(r'(\d+)\s*[-+]\s*(\d+)\s*(?:gm|g)?\b(?!\s*kg)', unit.lower())
                    if range_match:
                        low = int(range_match.group(1))
                        high = int(range_match.group(2))
                        packaging_weight_gm = (low + high) // 2  # Use midpoint
                    else:
                        # Single value with optional + (e.g., "100+ gm", "250 gm")
                        weight_match = re.search(r'(\d+)\+?\s*(?:gm|g)\b', unit.lower())
                        if weight_match:
                            packaging_weight_gm = float(weight_match.group(1))
                        else:
                            # Handle common unit names without explicit weight
                            unit_lower = unit.lower().strip()
                            if 'half dozen' in unit_lower or 'half-dozen' in unit_lower:
                                # Half dozen of banana/similar is typically ~500gm
                                packaging_weight_gm = 500
                            elif 'dozen' in unit_lower and 'half' not in unit_lower:
                                # Full dozen is typically ~1000gm (1kg)
                                packaging_weight_gm = 1000
                            elif 'bunch' in unit_lower:
                                # Bunch is typically used for leafy items, ~100gm
                                packaging_weight_gm = 100
                            # Note: For "X Kg Loose" variants (e.g., "10 Kg Loose"), we assume supplied_qty
                            # is already in kg, not in units. This is because loose items are typically
                            # weighed and sold by actual weight, not by pre-packaged units.
            
            # If we have packaging weight in gm, convert qty to kg; otherwise assume qty is already in kg
            if packaging_weight_gm > 0:
                supplied_kg = qty * (packaging_weight_gm / 1000)
            else:
                supplied_kg = qty  # Assume qty is already in kg
            
            dispatch_qty += qty
            
            # Calculate COGS using daily_cogs_map first (date-specific COGS), fall back to avg_price_by_product
            # If product has a cost_alias (e.g., Spinach -> Palak), use aliased product's price
            lookup_product = cost_alias_map.get(product, product)
            
            # Prioritize daily_cogs_map for date-specific COGS (same pattern as rejection calculation)
            daily_cogs_key = (lookup_product, dispatch_date)
            if daily_cogs_key in daily_cogs_map and daily_cogs_map[daily_cogs_key] > 0:
                avg_purchase_price = daily_cogs_map[daily_cogs_key]
            else:
                # Fallback to avg_price_by_product
                avg_purchase_price = avg_price_by_product.get(lookup_product, 0)
                if avg_purchase_price == 0 and lookup_product != product:
                    avg_purchase_price = avg_price_by_product.get(product, 0)
            
            # Check if this is a combo product (contains ":" with ingredient list)
            combo_cogs_info = None
            if is_combo_product(product):
                combo_info = parse_combo_product(product)
                if combo_info:
                    # Calculate COGS from ingredients
                    combo_cogs_info = calculate_combo_cogs(combo_info, daily_cogs_map, dispatch_date)
                    if combo_cogs_info and combo_cogs_info['total_cogs_per_pack'] > 0:
                        # Use combo COGS: total_cogs_per_pack × qty
                        item_cogs = combo_cogs_info['total_cogs_per_pack'] * qty
                        import logging
                        logging.info(f"[COMBO_COGS] Product: {product}, Qty: {qty}, COGS/pack: {combo_cogs_info['total_cogs_per_pack']}, Total COGS: {item_cogs}")
                    else:
                        # Fallback to regular COGS calculation
                        item_cogs = supplied_kg * avg_purchase_price
                else:
                    # Couldn't parse combo - use regular COGS
                    item_cogs = supplied_kg * avg_purchase_price
            else:
                # Regular product - COGS based on kg
                item_cogs = supplied_kg * avg_purchase_price
            
            dispatch_cogs += item_cogs
            
            if product not in sales_by_product:
                sales_by_product[product] = {"sales_amount": 0, "sales_qty": 0, "purchase_amount": 0, "purchase_qty": 0, "wastage_amount": 0}
            sales_by_product[product]["sales_amount"] += item_value  # Use gross MRP value
            sales_by_product[product]["sales_qty"] += qty
            
            # Product breakdown per date with customer tracking
            if product not in product_by_date[dispatch_date]:
                product_by_date[dispatch_date][product] = {"sales": 0, "sales_qty": 0, "sales_kg": 0, "purchase": 0, "purchase_qty": 0, "wastage": 0, "customers": {}}
            product_by_date[dispatch_date][product]["sales"] += item_value  # Gross MRP
            product_by_date[dispatch_date][product]["sales_qty"] += qty
            product_by_date[dispatch_date][product]["sales_kg"] += supplied_kg
            if customer not in product_by_date[dispatch_date][product]["customers"]:
                product_by_date[dispatch_date][product]["customers"][customer] = {"sales": 0, "qty": 0}
            product_by_date[dispatch_date][product]["customers"][customer]["sales"] += item_value
            product_by_date[dispatch_date][product]["customers"][customer]["qty"] += qty
            
            # Add detailed line item for retailer (include commission % for later calculation)
            # Look up if there's a rejection for this specific product line using normalized keys
            norm_product = normalize_key(product)
            norm_unit = normalize_key(unit)
            product_rej_key = f"{dispatch_date}_{retailer_id}_{norm_product}_{norm_unit}"
            product_rejection = rejection_by_product_line.get(product_rej_key, {"value": 0, "cogs": 0, "qty": 0})
            
            # Debug: Log line item lookup if rejection expected (log only when there's rejection in the map for this retailer)
            if any(retailer_id in k for k in rejection_by_product_line.keys()):
                import logging
                logging.info(f"[LINE_ITEM] key='{product_rej_key}', found={product_rejection['cogs'] > 0}")
            
            line_items_by_date[dispatch_date].append({
                "customer": customer,
                "customer_type": "Retail",
                "retailer_id": retailer_id,  # Add retailer_id for lookups
                "product": product,
                "unit": unit,
                "supplied_qty": round(qty, 2),
                "supplied_kg": round(supplied_kg, 3),  # Converted to kg based on packaging weight
                "revenue": round(item_value, 2),  # Gross MRP
                "rate_per_kg": round(mrp / (packaging_weight_gm / 1000) if packaging_weight_gm > 0 else mrp, 2),
                "rate_per_unit": round(mrp, 2),
                "cogs": round(item_cogs, 2),
                "wastage_kg": 0,
                "wastage_value": 0,
                "commission_pct": commission_pct,  # Store commission % for proportional allocation
                "rejection_qty": product_rejection["qty"],
                "rejection_value": round(product_rejection["value"], 2),  # Rejection at MRP
                "rejection_cogs": round(product_rejection["cogs"], 2),  # Rejection at COGS/purchase price
                "is_combo": combo_cogs_info is not None,
                "combo_cogs_breakdown": combo_cogs_info.get('ingredients_breakdown') if combo_cogs_info else None
            })
        
        # Track gross MRP for retail (before any deductions)
        retail_gross_mrp_by_date[dispatch_date] += gross_mrp
        retail_commission_by_date[dispatch_date] += commission_amount
        retail_cogs_by_date[dispatch_date] += dispatch_cogs
        
        total_sales += gross_mrp  # Use gross MRP for total sales
        total_sales_qty += dispatch_qty
        retail_sales_total += gross_mrp
        retail_sales_qty += dispatch_qty
        sales_by_customer[customer]["amount"] += gross_mrp
        sales_by_customer[customer]["qty"] += dispatch_qty
        sales_by_customer[customer]["sales_dates"].add(dispatch_date)  # Track unique sales dates
        sales_by_date[dispatch_date]["sales"] += gross_mrp
        sales_by_date[dispatch_date]["sales_qty"] += dispatch_qty
        sales_by_date[dispatch_date]["retail_sales"] = sales_by_date[dispatch_date].get("retail_sales", 0) + gross_mrp
        sales_by_date[dispatch_date]["retail_gross_mrp"] = sales_by_date[dispatch_date].get("retail_gross_mrp", 0) + gross_mrp
        sales_by_date[dispatch_date]["retail_commission"] = sales_by_date[dispatch_date].get("retail_commission", 0) + commission_amount
        sales_by_date[dispatch_date]["retail_cogs"] = sales_by_date[dispatch_date].get("retail_cogs", 0) + dispatch_cogs
        sales_by_customer[customer]["invoices"] += 1
    
    # Add rejection data to sales_by_date
    for rej_date, rej_data in retail_rejection_by_date.items():
        if rej_date in sales_by_date:
            sales_by_date[rej_date]["retail_rejection"] = rej_data["value"]
            sales_by_date[rej_date]["retail_rejection_qty"] = rej_data["qty"]
            sales_by_date[rej_date]["retail_rejection_cogs"] = rej_data["cogs"]
    
    # ========== PURCHASES (from Procurements) ==========
    try:
        # Handle both string dates and ISO datetime strings
        procurements = await db.procurements.find({
            "$or": [
                {"date": {"$gte": from_date, "$lte": to_date + "T23:59:59"}},
                {"date": {"$gte": from_date + "T00:00:00", "$lte": to_date + "T23:59:59.999999"}}
            ]
        }, {"_id": 0}).to_list(10000)
    except Exception as e:
        logger.error(f"Database error fetching procurements: {e}")
        raise HTTPException(status_code=503, detail="Database temporarily unavailable - failed to fetch procurements")
    
    purchase_by_farmer = {}
    total_purchase = 0
    total_purchase_qty = 0
    
    for proc in procurements:
        farmer = proc.get("farmer_name", "Unknown")
        proc_date = proc.get("date", "")[:10]
        
        if farmer not in purchase_by_farmer:
            purchase_by_farmer[farmer] = {"amount": 0, "qty": 0}
        if proc_date not in sales_by_date:
            sales_by_date[proc_date] = {"sales": 0, "sales_qty": 0, "purchase": 0, "purchase_qty": 0, "wastage": 0, "variable_exp": 0, "fixed_exp": 0}
        if proc_date not in product_by_date:
            product_by_date[proc_date] = {}
        
        for item in proc.get("products", []):
            qty = item.get("quantity", 0) or 0
            unit = item.get("unit", "Kg")
            unit_size = item.get("unit_size", "")
            total_item = item.get("total", 0) or 0
            product = item.get("product_name", "Unknown")
            
            # Convert bunch/piece/pack quantities to Kg for proper COGS calculation
            # This ensures purchase_qty is always in Kg regardless of how it was purchased
            unit_needs_conversion = unit.lower() in ['bunch', 'piece', 'pack', 'packet', 'box', 'crate', 'dozen', 'pcs']
            if unit_needs_conversion and unit_size:
                try:
                    qty_kg = (qty * float(unit_size)) / 1000  # unit_size is in grams
                except (ValueError, TypeError):
                    qty_kg = qty  # Fallback if unit_size is not a valid number
            else:
                qty_kg = qty  # Already in Kg or no conversion needed
            
            total_purchase += total_item
            total_purchase_qty += qty_kg
            purchase_by_farmer[farmer]["amount"] += total_item
            purchase_by_farmer[farmer]["qty"] += qty_kg
            sales_by_date[proc_date]["purchase"] += total_item
            sales_by_date[proc_date]["purchase_qty"] += qty_kg
            
            if product not in sales_by_product:
                sales_by_product[product] = {"sales_amount": 0, "sales_qty": 0, "purchase_amount": 0, "purchase_qty": 0, "wastage_amount": 0}
            sales_by_product[product]["purchase_amount"] += total_item
            sales_by_product[product]["purchase_qty"] += qty_kg
            
            # Product breakdown per date
            if product not in product_by_date[proc_date]:
                product_by_date[proc_date][product] = {"sales": 0, "sales_qty": 0, "sales_kg": 0, "purchase": 0, "purchase_qty": 0, "wastage": 0, "customers": {}}
            product_by_date[proc_date][product]["purchase"] += total_item
            product_by_date[proc_date][product]["purchase_qty"] += qty_kg
    
    # ========== Build fresh purchases lookup for wastage recalculation ==========
    # Get all procurements in date range to calculate fresh purchase_qty per product/date
    fresh_purchases_by_date_product = {}  # {date: {product_id: {qty: X, value: Y}}}
    for proc in procurements:
        proc_date = proc.get("date", "")
        if isinstance(proc_date, datetime):
            proc_date_str = proc_date.strftime('%Y-%m-%d')
        else:
            proc_date_str = str(proc_date)[:10]
        
        if proc_date_str < from_date or proc_date_str > to_date:
            continue
        
        if proc_date_str not in fresh_purchases_by_date_product:
            fresh_purchases_by_date_product[proc_date_str] = {}
        
        for item in proc.get("products", []):
            product_id = item.get("product_id")
            qty = item.get("quantity", 0)
            unit = item.get("unit", "Kg")
            unit_size = item.get("unit_size", "")
            total_value = item.get("total", qty * item.get("rate", 0))
            
            # Convert bunch/piece/pack quantities to Kg for proper wastage calculation
            unit_needs_conversion = unit.lower() in ['bunch', 'piece', 'pack', 'packet', 'box', 'crate', 'dozen', 'pcs']
            if unit_needs_conversion and unit_size:
                try:
                    qty_kg = (qty * float(unit_size)) / 1000  # unit_size is in grams
                except (ValueError, TypeError):
                    qty_kg = qty  # Fallback if unit_size is not a valid number
            else:
                qty_kg = qty  # Already in Kg or no conversion needed
            
            if product_id not in fresh_purchases_by_date_product[proc_date_str]:
                fresh_purchases_by_date_product[proc_date_str][product_id] = {"qty": 0, "value": 0}
            fresh_purchases_by_date_product[proc_date_str][product_id]["qty"] += qty_kg
            fresh_purchases_by_date_product[proc_date_str][product_id]["value"] += total_value
    
    # ========== WASTAGE (Using shared helper with batch-prefetched data) ==========
    # Batch-prefetch all wastage inputs once, then run helper in-memory per date
    # This drops the wastage loop from ~174 DB queries to ~5
    
    # 1. Pre-load all products once (exclude image_url to reduce transfer)
    all_products_for_wastage = await db.products.find({}, {"_id": 0, "image_url": 0}).to_list(500)
    
    # Build packaging map from db.qc_packaging (mirrors recalculate_dispatches_for_date lines 55-68)
    packaging_variants = await db.qc_packaging.find({}, {"_id": 0}).to_list(100)
    packaging_map = {}
    for pv in packaging_variants:
        name = pv.get('name', '')
        name_lower = name.lower().strip()
        weight = pv.get('weight_gm') or extract_weight_from_packaging_name(name)
        if weight and weight > 0:
            packaging_map[name_lower] = weight
            if 'packet' in name_lower:
                packaging_map[name_lower.replace('packet', '').strip()] = weight
            number_match = re.search(r'^(\d+)\s*(gm|g)?', name_lower)
            if number_match:
                packaging_map[number_match.group(1)] = weight
    
    # 2. Fetch all procurements in date range and group by date
    all_procurements = await db.procurements.find(
        {"date": {"$gte": from_date, "$lte": to_date + "T23:59:59"}},
        {"_id": 0}
    ).to_list(10000)
    
    procurements_by_date = {}  # date -> [items...]
    for proc in all_procurements:
        proc_date = proc.get("date", "")
        if isinstance(proc_date, datetime):
            proc_date_str = proc_date.strftime('%Y-%m-%d')
        else:
            proc_date_str = str(proc_date)[:10]
        
        if proc_date_str not in procurements_by_date:
            procurements_by_date[proc_date_str] = []
        
        for item in proc.get("products", []):
            procurements_by_date[proc_date_str].append(item)
    
    # 3. Fetch all QC dispatches in date range and group by date
    all_qc_dispatches = await db.qc_dispatches.find(
        {"dispatch_date": {"$gte": from_date, "$lte": to_date + "T23:59:59"}},
        {"_id": 0}
    ).to_list(10000)
    
    qc_dispatches_by_date = {}  # date -> [dispatches...]
    for dispatch in all_qc_dispatches:
        disp_date = (dispatch.get("dispatch_date") or "")[:10]
        if disp_date not in qc_dispatches_by_date:
            qc_dispatches_by_date[disp_date] = []
        qc_dispatches_by_date[disp_date].append(dispatch)
    
    # 4. Fetch all retailer dispatches in date range and group by date
    # Skip dispatches whose parent invoice was deleted (user ask, Dec 2026).
    _deleted_dispatch_ids = await get_deleted_invoice_dispatch_ids(db)
    all_retailer_dispatches = await db.retailer_dispatches.find(
        apply_deleted_invoice_filter(
            {"dispatch_date": {"$gte": from_date, "$lte": to_date + "T23:59:59"}},
            _deleted_dispatch_ids,
        ),
        {"_id": 0}
    ).to_list(10000)
    
    retailer_dispatches_by_date = {}  # date -> [dispatches...]
    for dispatch in all_retailer_dispatches:
        disp_date = (dispatch.get("dispatch_date") or "")[:10]
        if disp_date not in retailer_dispatches_by_date:
            retailer_dispatches_by_date[disp_date] = []
        retailer_dispatches_by_date[disp_date].append(dispatch)
    
    # 5. Fetch all daily_stock_status in date range (CLOSED only) and group by date
    # NO LIMIT: same silent-truncation pattern - currently 6,957 rows in
    # typical range, safely under 10k today but at risk as data grows.
    stock_status = await db.daily_stock_status.find({
        "date": {"$gte": from_date, "$lte": to_date},
        "status": "closed"
    }, {"_id": 0}).to_list(None)
    
    stock_status_by_date = {}  # date -> [records...]
    unique_dates = set()
    for status in stock_status:
        status_date = status.get("date", "")[:10]
        if status_date:
            unique_dates.add(status_date)
            if status_date not in stock_status_by_date:
                stock_status_by_date[status_date] = []
            stock_status_by_date[status_date].append(status)
    unique_dates = sorted(unique_dates)
    
    # 6. Fetch all daily_cogs in date range and group by date
    # NO LIMIT - same silent-truncation bug class as the rejection fetch
    # above. Preview DB has 20,420 daily_cogs rows in a 5-month range so
    # to_list(10000) was cutting off ~half of them (dates past ~Sep 11),
    # which made wide-range P&L fall back to avg_price_by_product for
    # every day after the cutoff (testing agent iter 97, HIGH).
    all_daily_cogs = await db.daily_cogs.find(
        {"date": {"$gte": from_date, "$lte": to_date}},
        {"_id": 0, "product_name": 1, "daily_cogs": 1, "date": 1}
    ).to_list(None)
    
    daily_cogs_by_date = {}  # date -> {product_name: price}
    for cogs in all_daily_cogs:
        cogs_date = cogs.get("date", "")
        pname = cogs.get("product_name", "")
        price = cogs.get("daily_cogs", 0) or 0
        if cogs_date and pname and price > 0:
            if cogs_date not in daily_cogs_by_date:
                daily_cogs_by_date[cogs_date] = {}
            daily_cogs_by_date[cogs_date][pname] = price
    
    # 7. Fetch historical prices once (for fallback pricing)
    # NO LIMIT: same silent-truncation pattern - 7,511 rows currently.
    historical_records = await db.daily_stock_status.find(
        {"date": {"$lte": to_date}, "purchase_qty": {"$gt": 0}},
        {"_id": 0, "product_id": 1, "purchase_qty": 1, "purchase_value": 1, "date": 1}
    ).sort("date", -1).to_list(None)
    
    historical_prices = {}  # product_id -> price per kg
    for rec in historical_records:
        pid = rec.get("product_id")
        if pid and pid not in historical_prices:
            pqty = rec.get("purchase_qty", 0) or 0
            pval = rec.get("purchase_value", 0) or 0
            if pqty > 0:
                historical_prices[pid] = pval / pqty
    
    # Build prefetched_data structure for the helper
    prefetched_data = {
        "procurements_by_date": procurements_by_date,
        "qc_dispatches_by_date": qc_dispatches_by_date,
        "retailer_dispatches_by_date": retailer_dispatches_by_date,
        "stock_status_by_date": stock_status_by_date,
        "daily_cogs_by_date": daily_cogs_by_date,
        "historical_prices": historical_prices,
        "packaging_map": packaging_map,
        # Dec 2026: already applied at fetch above, but we keep the set
        # too so the prefetched-path filter remains consistent even if a
        # caller later adds dispatches to the dict.
        "_deleted_dispatch_ids": _deleted_dispatch_ids,
    }
    
    # Build fresh wastage data per date using the shared helper (in-memory, no DB queries)
    fresh_wastage_by_date = {}  # date -> {product_id: {...}}
    for date_str in unique_dates:
        fresh_data = await derive_fresh_wastage_for_date(
            date_str, db, all_products_for_wastage, prefetched_data
        )
        fresh_wastage_by_date[date_str] = fresh_data["products"]
    
    total_wastage_qty = 0
    total_wastage_value = 0
    
    # Build a map of most recent prices by product for fallback
    product_recent_prices = {}
    
    # Track unsold wastage by date (products with wastage but no dispatch)
    unsold_wastage_by_date = {}  # date -> {product_name: {qty, value, avg_price}}
    
    # Maximum reasonable COGS per kg for fresh produce (sanity check)
    MAX_REASONABLE_COGS_PER_KG = 5000
    
    for status in stock_status:
        status_date = status.get("date", "")[:10]
        product = status.get("product_name", "Unknown")
        product_id = status.get("product_id")
        
        # Get fresh wastage data from helper
        fresh_product_data = fresh_wastage_by_date.get(status_date, {}).get(product_id, {})
        
        # Use FRESH values from helper instead of stored values
        wastage_qty = fresh_product_data.get("wastage_qty", 0) or 0
        wastage_value = fresh_product_data.get("wastage_value", 0) or 0
        fresh_dispatch_qty = fresh_product_data.get("dispatch_qty", 0) or 0
        
        # If helper didn't have data, fallback to stored values with COGS pricing
        if not fresh_product_data:
            wastage_qty = status.get("wastage_qty", 0) or 0
            wastage_rate = 0
            
            # Try exact date match first
            daily_cogs_key = (product, status_date)
            if daily_cogs_key in daily_cogs_map and daily_cogs_map[daily_cogs_key] > 0:
                wastage_rate = daily_cogs_map[daily_cogs_key]
            else:
                # FALLBACK: Try the most recent available date on or before status_date
                wastage_available_dates = sorted(set(d for (p, d) in daily_cogs_map.keys()), reverse=True)
                fallback_found = False
                
                for fallback_date in wastage_available_dates:
                    if fallback_date <= status_date:  # Only use dates up to the status date
                        # Try exact match on fallback date
                        fallback_key = (product, fallback_date)
                        if fallback_key in daily_cogs_map and daily_cogs_map[fallback_key] > 0:
                            wastage_rate = daily_cogs_map[fallback_key]
                            fallback_found = True
                            break
                        # Try partial match on fallback date
                        for (prod_name, d), rate in daily_cogs_map.items():
                            if d == fallback_date and rate > 0 and (product.lower() in prod_name.lower() or prod_name.lower() in product.lower()):
                                wastage_rate = rate
                                fallback_found = True
                                break
                        if fallback_found:
                            break
                
                # Final fallback: fresh procurement rate
                if wastage_rate == 0:
                    fresh_purchase = fresh_purchases_by_date_product.get(status_date, {}).get(product_id, {"qty": 0, "value": 0})
                    purchase_qty = fresh_purchase.get("qty", 0)
                    purchase_value = fresh_purchase.get("value", 0)
                    wastage_rate = purchase_value / purchase_qty if purchase_qty > 0 else (status.get("avg_price", 0) or 0)
            
            wastage_value = round(wastage_qty * wastage_rate, 2)
            fresh_dispatch_qty = status.get("dispatch_qty", 0) or 0
        
        total_wastage_qty += wastage_qty
        total_wastage_value += wastage_value
        
        if status_date in sales_by_date:
            sales_by_date[status_date]["wastage"] += wastage_value
        
        if product in sales_by_product:
            sales_by_product[product]["wastage_amount"] += wastage_value
        
        # Product breakdown per date - ensure entry exists even without procurement
        if status_date not in product_by_date:
            product_by_date[status_date] = {}
        if product not in product_by_date[status_date]:
            product_by_date[status_date][product] = {"sales": 0, "sales_qty": 0, "sales_kg": 0, "purchase": 0, "purchase_qty": 0, "wastage": 0, "customers": {}}
        product_by_date[status_date][product]["wastage"] += wastage_value
        
        # Track unsold wastage using FRESH dispatch_qty from helper
        # (products with wastage but NO dispatch on this day)
        if wastage_qty > 0 and fresh_dispatch_qty == 0:
            if status_date not in unsold_wastage_by_date:
                unsold_wastage_by_date[status_date] = {}
            # Calculate avg_price for tracking
            track_avg_price = wastage_value / wastage_qty if wastage_qty > 0 else 0
            unsold_wastage_by_date[status_date][product] = {
                "qty": wastage_qty,
                "value": wastage_value,
                "avg_price": track_avg_price
            }
    
    # ========== COMBO PROPORTIONAL WASTAGE DISTRIBUTION ==========
    # For combo products, distribute wastage from base ingredients proportionally
    # based on how much of each ingredient was used in combos vs total supplied
    
    # Build ingredient totals for wastage distribution using FRESH values from helper
    # {date: {ingredient_name: {'supplied_kg': X, 'wastage_kg': Y, 'wastage_value': Z}}}
    ingredient_totals_by_date = {}
    
    for date_key, products_data in fresh_wastage_by_date.items():
        for product_id, pdata in products_data.items():
            product_name = pdata.get("product_name", "Unknown")
            
            # Skip combo products for totals (we only want base ingredients)
            # Check database BOM first, then fall back to legacy name detection
            db_product = product_by_name_early.get(product_name.lower().strip())
            if (db_product and is_combo_product_db(db_product)) or is_combo_product(product_name):
                continue
            
            # Use FRESH values from helper
            dispatch_qty = pdata.get("dispatch_qty", 0) or 0
            wastage_qty_ing = pdata.get("wastage_qty", 0) or 0
            wastage_value_ing = pdata.get("wastage_value", 0) or 0
            
            if date_key not in ingredient_totals_by_date:
                ingredient_totals_by_date[date_key] = {}
            
            # Normalize ingredient name for matching
            ing_key = product_name.lower().strip()
            if ing_key not in ingredient_totals_by_date[date_key]:
                ingredient_totals_by_date[date_key][ing_key] = {
                    'supplied_kg': 0,
                    'wastage_kg': 0,
                    'wastage_value': 0
                }
            
            ingredient_totals_by_date[date_key][ing_key]['supplied_kg'] += dispatch_qty
            ingredient_totals_by_date[date_key][ing_key]['wastage_kg'] += wastage_qty_ing
            ingredient_totals_by_date[date_key][ing_key]['wastage_value'] += wastage_value_ing
    
    # Now update combo line items with their proportional wastage share
    for date_key, line_items in line_items_by_date.items():
        date_ingredient_totals = ingredient_totals_by_date.get(date_key, {})
        
        for line_item in line_items:
            if line_item.get('is_combo') and line_item.get('combo_cogs_breakdown'):
                # Get combo_info - prefer stored combo_info (which handles both DB and legacy)
                combo_info = line_item.get('combo_info')
                if not combo_info:
                    # Fallback: try to parse from product name (legacy)
                    combo_info = parse_combo_product(line_item['product'])
                
                if combo_info and combo_info.get('ingredients'):
                    combo_qty_supplied = line_item.get('supplied_qty', 0)
                    
                    # Calculate proportional wastage for this combo
                    total_combo_wastage_kg = 0
                    total_combo_wastage_value = 0
                    combo_wastage_breakdown = []
                    
                    for ingredient in combo_info['ingredients']:
                        ing_name = ingredient.get('name', '').lower().strip()
                        weight_gm = ingredient.get('weight_gm', 0)
                        
                        # How much of this ingredient was used in this combo
                        used_in_combo_kg = (combo_qty_supplied * weight_gm) / 1000
                        
                        # Find matching ingredient in totals (try various name matches)
                        ing_totals = None
                        for key in date_ingredient_totals.keys():
                            if ing_name in key or key in ing_name:
                                ing_totals = date_ingredient_totals[key]
                                break
                        
                        if ing_totals and ing_totals['supplied_kg'] > 0:
                            proportion = min(1.0, used_in_combo_kg / ing_totals['supplied_kg'])
                            wastage_share_kg = ing_totals['wastage_kg'] * proportion
                            wastage_share_value = ing_totals['wastage_value'] * proportion
                            
                            total_combo_wastage_kg += wastage_share_kg
                            total_combo_wastage_value += wastage_share_value
                            
                            combo_wastage_breakdown.append({
                                'ingredient': ingredient.get('name', ing_name),
                                'used_kg': round(used_in_combo_kg, 4),
                                'proportion': round(proportion, 4),
                                'wastage_share_kg': round(wastage_share_kg, 4),
                                'wastage_share_value': round(wastage_share_value, 2)
                            })
                    
                    # OPTION 2: Wastage stays on constituent product lines, combo shows zero wastage.
                    # The constituents already include the combo's exploded consumption via 
                    # add_combo_ingredient_dispatches, so we do NOT add combo wastage here.
                    # Set combo line's own wastage to 0
                    line_item['wastage_kg'] = 0
                    line_item['wastage_value'] = 0
                    line_item['combo_wastage_breakdown'] = []  # Clear breakdown since we're not using it

    # ========== VARIABLE EXPENSES ==========
    variable_expenses = await db.variable_expenses.find({
        "date": {"$gte": from_date, "$lte": to_date + "T23:59:59"}
    }, {"_id": 0}).to_list(None)
    
    variable_by_category = {}
    total_variable = 0
    # Track variable expenses by vertical
    variable_qc = 0
    variable_retail = 0
    variable_all = 0  # Will be split equally
    
    # NEW: Track direct VE allocation by retailer for split_type handling
    direct_ve_by_retailer = {}  # retailer_id -> allocated amount
    legacy_retail_pool = 0  # Retail VEs that use legacy proportional allocation
    proportional_expenses = []  # Track proportional expenses with their active retailers

    # NEW: Transport-only attribution. Mirror the exact same split_type
    # logic above but scoped to category=='Transportation' AND
    # vertical=='retail'. We keep a separate accumulator so the Daily
    # P&L Breakdown table can show Transport as its own column without
    # changing the overall Variable Expenses number (which still
    # includes transport) or company Net Profit.
    #
    # Shape: {retailer_id: {YYYY-MM-DD: amount}}  (per date, per retailer)
    transport_by_retailer_by_date = {}
    transport_proportional_expenses = []
    def _attribute_transport(rid: str, exp_date_str: str, amount: float) -> None:
        if not rid or not exp_date_str or not amount:
            return
        by_date = transport_by_retailer_by_date.setdefault(rid, {})
        by_date[exp_date_str] = by_date.get(exp_date_str, 0) + amount
    
    # Note: get_active_retailers_on_date and alloc_residual_to_first are imported from utils.retailers
    
    for exp in variable_expenses:
        category = exp.get("category", "Other")
        amount = exp.get("amount", 0) or 0
        exp_date = exp.get("date", "")[:10]
        vertical = exp.get("vertical", "all")  # 'qc', 'retail', or 'all'
        
        total_variable += amount
        if category not in variable_by_category:
            variable_by_category[category] = 0
        variable_by_category[category] += amount
        
        # Track by vertical
        if vertical == "qc":
            variable_qc += amount
        elif vertical == "retail":
            # NEW: Handle split_type for retail VEs
            split_type = exp.get("split_type", "proportional")  # Default to legacy proportional
            retailer_ids = exp.get("retailer_ids", []) or []
            
            # Get active retailers on expense date for all split types
            active_retailer_ids = get_active_retailers_on_date(all_retailers, exp_date)
            
            if split_type == "selected" and retailer_ids:
                # Equal split among selected retailers - BUT only those active on expense date
                active_selected = [rid for rid in retailer_ids if rid in active_retailer_ids]
                if active_selected:
                    share_per = round(amount / len(active_selected), 2)
                    expense_shares = {}
                    for rid in active_selected:
                        expense_shares[rid] = share_per
                    # Allocate residual to first
                    expense_shares = alloc_residual_to_first(expense_shares, amount, active_selected[0])
                    # Accumulate to direct_ve_by_retailer
                    for rid, share in expense_shares.items():
                        direct_ve_by_retailer[rid] = direct_ve_by_retailer.get(rid, 0) + share
                        if category == "Transportation":
                            _attribute_transport(rid, exp_date, share)
                # If no active selected retailers, expense is not allocated (intentional)
                    
            elif split_type == "all_equal":
                # Equal split among ALL active retailers on expense date
                if active_retailer_ids:
                    share_per = round(amount / len(active_retailer_ids), 2)
                    expense_shares = {rid: share_per for rid in active_retailer_ids}
                    expense_shares = alloc_residual_to_first(expense_shares, amount, active_retailer_ids[0])
                    for rid, share in expense_shares.items():
                        direct_ve_by_retailer[rid] = direct_ve_by_retailer.get(rid, 0) + share
                        if category == "Transportation":
                            _attribute_transport(rid, exp_date, share)
                else:
                    # No active retailers - add to legacy pool
                    legacy_retail_pool += amount
                    
            else:
                # split_type == "proportional" or legacy (no split_type)
                # Allocate proportionally based on sales - but only to retailers active on expense date
                # Store expense with its active retailers for later proportional calculation
                if active_retailer_ids:
                    proportional_expenses.append({
                        "amount": amount,
                        "exp_date": exp_date,
                        "active_retailer_ids": active_retailer_ids
                    })
                    if category == "Transportation":
                        # Queue for post-pass transport attribution using the
                        # SAME whole-range sales ratio that the retail VE
                        # proportional path uses below.
                        transport_proportional_expenses.append({
                            "amount": amount,
                            "exp_date": exp_date,
                            "active_retailer_ids": active_retailer_ids,
                        })
                legacy_retail_pool += amount
            
            # Still track total retail VE
            variable_retail += amount
        else:
            variable_all += amount
        
        if exp_date in sales_by_date:
            sales_by_date[exp_date]["variable_exp"] += amount
    
    # ========== LABOUR COSTS (Variable Daily Costs) ==========
    labour_attendance = await db.labour_attendance.find({
        "date": {"$gte": from_date, "$lte": to_date}
    }, {"_id": 0}).to_list(10000)
    
    total_labour_cost = 0
    labour_cost_by_date = {}
    # NEW: Track labour costs by vertical
    labour_cost_retail = 0
    labour_cost_qc = 0
    
    for record in labour_attendance:
        if not record.get("present", False):
            continue
        
        att_date = record.get("date", "")[:10]
        daily_rate = float(record.get("daily_rate", 0) or 0)
        overtime_hours = float(record.get("overtime_hours", 0) or 0)
        overtime_rate = float(record.get("overtime_rate", 0) or 0)
        # working_hours defaults to the standard 9-hour day ONLY when the
        # field is absent. Explicit values (including 0) are honoured.
        _wh_raw = record.get("working_hours", None)
        try:
            working_hours = float(_wh_raw) if _wh_raw is not None else 9.0
        except (TypeError, ValueError):
            working_hours = 9.0
        
        # Get vertical allocation hours
        retail_hours = float(record.get("retail_hours", 0) or 0)
        qc_hours = float(record.get("qc_hours", 0) or 0)
        retail_ot_hours = float(record.get("retail_ot_hours", 0) or 0)
        qc_ot_hours = float(record.get("qc_ot_hours", 0) or 0)
        
        # Regular pay prorates by actual hours against the 9-hour standard
        # day so a half-day worker's cost reflects what we actually paid.
        STANDARD_DAY_HOURS = 9
        regular_pay = (daily_rate / STANDARD_DAY_HOURS) * working_hours if daily_rate > 0 else 0.0
        ot_pay = overtime_hours * overtime_rate
        day_cost = regular_pay + ot_pay
        total_labour_cost += day_cost
        
        # Calculate vertical split for regular hours
        total_allocated_hours = retail_hours + qc_hours
        if total_allocated_hours > 0:
            # Use actual allocated hours for split
            retail_ratio = retail_hours / total_allocated_hours
            qc_ratio = qc_hours / total_allocated_hours
        else:
            # No vertical allocation specified, default all to retail
            retail_ratio = 1.0
            qc_ratio = 0.0
        
        # Split hour-prorated regular pay by vertical ratio
        regular_retail = regular_pay * retail_ratio
        regular_qc = regular_pay * qc_ratio
        labour_cost_retail += regular_retail
        labour_cost_qc += regular_qc
        
        # Split overtime based on vertical OT hours
        total_ot = retail_ot_hours + qc_ot_hours
        if total_ot > 0:
            ot_retail = retail_ot_hours * overtime_rate
            ot_qc = qc_ot_hours * overtime_rate
        elif overtime_hours > 0:
            # No OT split specified, use same ratio as regular hours
            ot_retail = overtime_hours * overtime_rate * retail_ratio
            ot_qc = overtime_hours * overtime_rate * qc_ratio
        else:
            ot_retail = 0.0
            ot_qc = 0.0
        labour_cost_retail += ot_retail
        labour_cost_qc += ot_qc
        
        if att_date not in labour_cost_by_date:
            labour_cost_by_date[att_date] = {"total": 0, "retail": 0, "qc": 0}
        labour_cost_by_date[att_date]["total"] += day_cost
        labour_cost_by_date[att_date]["retail"] += regular_retail + ot_retail
        labour_cost_by_date[att_date]["qc"] += regular_qc + ot_qc
        
        # Add to daily breakdown
        if att_date in sales_by_date:
            if "labour_cost" not in sales_by_date[att_date]:
                sales_by_date[att_date]["labour_cost"] = 0
            sales_by_date[att_date]["labour_cost"] += day_cost
    
    # Add Labour to variable category for display
    if total_labour_cost > 0:
        variable_by_category["Labour"] = total_labour_cost
        total_variable += total_labour_cost
        # NEW: Add labour costs to vertical-specific totals instead of variable_all
        variable_retail += labour_cost_retail
        variable_qc += labour_cost_qc
    
    # ========== FIXED EXPENSES ==========
    # Get fixed expenses for the selected period based on date field or month/year
    # Parse the from_date and to_date to get the month range
    from_date_obj = datetime.strptime(from_date, '%Y-%m-%d')
    to_date_obj = datetime.strptime(to_date, '%Y-%m-%d')
    
    # Query fixed expenses that fall within the date range
    # Match by either the date field (if set) OR the month/year combination
    fixed_expenses = await db.fixed_expenses.find({
        "$or": [
            # Match by date field (new format with exact date)
            {"date": {"$gte": from_date, "$lte": to_date}},
            # Match by month/year (legacy format) - include all months in range
            {"$and": [
                {"$or": [
                    {"year": {"$gt": from_date_obj.year}},
                    {"$and": [
                        {"year": from_date_obj.year},
                        {"month": {"$gte": from_date_obj.month}}
                    ]}
                ]},
                {"$or": [
                    {"year": {"$lt": to_date_obj.year}},
                    {"$and": [
                        {"year": to_date_obj.year},
                        {"month": {"$lte": to_date_obj.month}}
                    ]}
                ]}
            ]}
        ]
    }, {"_id": 0}).to_list(100)
    
    fixed_by_category = {}
    total_fixed = 0
    
    for exp in fixed_expenses:
        category = exp.get("category", "Other")
        amount = exp.get("amount", 0) or 0
        
        total_fixed += amount
        if category not in fixed_by_category:
            fixed_by_category[category] = 0
        fixed_by_category[category] += amount
    
    # Distribute fixed expenses across days in period
    days_in_period = max(1, len(sales_by_date))
    daily_fixed = total_fixed / days_in_period
    for date_key in sales_by_date:
        sales_by_date[date_key]["fixed_exp"] = round(daily_fixed, 2)
    
    # ========== CALCULATE TOTAL REJECTION AND COMMISSION ==========
    total_retail_rejection = sum(day_data.get("retail_rejection", 0) for day_data in sales_by_date.values())
    total_retail_rejection_cogs = sum(day_data.get("retail_rejection_cogs", 0) for day_data in sales_by_date.values())
    # retail_commission on sales_by_date is still 0 at this point because
    # the per-dispatch commission was intentionally dropped.  The real
    # per-line commission total is folded back in once daily_pnl has
    # been built (search "recompute summary totals").  (Dec 2026.)
    total_retail_commission = sum(day_data.get("retail_commission", 0) for day_data in sales_by_date.values())
    
    # ========== CALCULATE P&L ==========
    # Preliminary gross profit using line-item formula.  Commission and
    # transport are re-applied after daily_pnl is built so the summary
    # equals Σ daily_pnl.gross_profit equals Σ retailer headers equals
    # Σ product rows.
    gross_profit = (
        total_sales
        - total_retail_rejection
        - total_purchase
        - total_wastage_value
        - total_retail_commission
    )
    gross_margin = (gross_profit / total_sales * 100) if total_sales > 0 else 0
    
    net_profit = gross_profit - total_variable - total_fixed
    net_margin = (net_profit / total_sales * 100) if total_sales > 0 else 0

    # NEW: Resolve queued proportional Transportation expenses now that
    # `sales_by_customer` is final. Uses whole-range sales shares among
    # retailers active on each expense's date (same approach as the
    # retail VE proportional path a bit further down), then credits each
    # retailer's share to transport_by_retailer_by_date[rid][exp_date].
    # Fallback: when no active retailer has any sales in the range,
    # equal-split among active retailers so the per-customer transport
    # sums still equal the retail Transportation total for the range.
    _retailer_name_by_id = {}
    for _r in all_retailers:
        _rid = _r.get("id")
        _rname = _r.get("company_name") or _r.get("name") or ""
        if _rid and _rname:
            _retailer_name_by_id[_rid] = _rname
    for prop in transport_proportional_expenses:
        _exp_date = prop["exp_date"]
        _active = prop["active_retailer_ids"] or []
        _amount = prop["amount"]
        if not _active or not _amount:
            continue
        _sales_map = {}
        for _rid in _active:
            _nm = _retailer_name_by_id.get(_rid, "")
            _sales_map[_rid] = sales_by_customer.get(_nm, {}).get("amount", 0) if _nm else 0
        _total_sales = sum(_sales_map.values())
        if _total_sales > 0:
            for _rid, _s in _sales_map.items():
                _attribute_transport(_rid, _exp_date, _amount * (_s / _total_sales))
        else:
            _share = _amount / len(_active)
            for _rid in _active:
                _attribute_transport(_rid, _exp_date, _share)

    # Range totals (used after daily_pnl is built to spread any
    # transport attributed to retailer+date combos that have no line
    # items that day - e.g. an 'all_equal' expense credited to an
    # active retailer who happened not to receive an order that day).
    transport_by_retailer_total = {
        rid: sum(by_date.values())
        for rid, by_date in transport_by_retailer_by_date.items()
    }

    # Daily P&L breakdown with product details
    daily_pnl = []
    for date_key in sorted(sales_by_date.keys()):
        day_data = sales_by_date[date_key]
        
        # Get retail-specific deductions for this date (use COGS-based rejection)
        day_retail_rejection_cogs = day_data.get("retail_rejection_cogs", 0)
        day_retail_commission = day_data.get("retail_commission", 0)
        
        day_sales_qty = day_data.get("sales_qty", 0)
        
        # Product breakdown for this date (legacy - kept for backward compatibility)
        products_detail = []
        if date_key in product_by_date:
            for prod_name, prod_data in sorted(product_by_date[date_key].items(), key=lambda x: x[1]["sales"], reverse=True):
                prod_gross = prod_data["sales"] - prod_data["purchase"] - prod_data["wastage"]
                prod_margin = (prod_gross / prod_data["sales"] * 100) if prod_data["sales"] > 0 else 0
                prod_profit_per_unit = (prod_gross / prod_data["sales_qty"]) if prod_data["sales_qty"] > 0 else 0
                # Get customer names for this product
                customers_list = list(prod_data.get("customers", {}).keys())
                customers_str = ", ".join(customers_list) if customers_list else "-"
                products_detail.append({
                    "product": prod_name,
                    "customers": customers_str,
                    "sales": round(prod_data["sales"], 2),
                    "sales_qty": round(prod_data["sales_qty"], 2),
                    "sales_kg": round(prod_data.get("sales_kg", 0), 3),
                    "purchase": round(prod_data["purchase"], 2),
                    "purchase_qty": round(prod_data["purchase_qty"], 2),
                    "wastage": round(prod_data["wastage"], 2),
                    "gross_profit": round(prod_gross, 2),
                    "gross_margin": round(prod_margin, 1),
                    "profit_per_unit": round(prod_profit_per_unit, 2)
                })
        
        # NEW: Generate detailed line items (Customer → Product) with calculated metrics
        detailed_line_items = []
        if date_key in line_items_by_date:
            # Group by customer first, then by product
            customer_product_map = {}
            for line in line_items_by_date[date_key]:
                # Normalize product/unit for the merge key so drifted variant labels
                # (e.g. "200 gm" vs "200+ gm") collapse into one row, same pattern as
                # the Auto Indent pack-size merge fix.
                key = (line["customer"], normalize_key(line["product"]), _pack_merge_key(line["unit"]))
                if key not in customer_product_map:
                    customer_product_map[key] = {
                        "customer": line["customer"],
                        "customer_type": line["customer_type"],
                        "retailer_id": line.get("retailer_id", ""),  # Carry forward for Transport attribution
                        "product": line["product"],
                        "unit": line["unit"],
                        "supplied_qty": 0,
                        "supplied_kg": 0,
                        "grn_qty_kg": 0,  # GRN qty (what was accepted/sold)
                        "revenue": 0,
                        "rate_per_kg": line["rate_per_kg"],
                        "rate_per_unit": line["rate_per_unit"],
                        "commission_pct": line.get("commission_pct", 0),  # Track commission % for retail
                        "rejection_qty": 0,
                        "rejection_value": 0,
                        "rejection_cogs": 0,
                        "is_manual_entry": line.get("is_manual_entry", False),  # Flag for manual GRN entries
                        # Combo product fields
                        "is_combo": line.get("is_combo", False),
                        "combo_cogs_breakdown": line.get("combo_cogs_breakdown"),
                        "combo_wastage_breakdown": line.get("combo_wastage_breakdown"),
                        "combo_cogs_per_unit": line.get("cogs", 0) / line["supplied_qty"] if line.get("is_combo") and line["supplied_qty"] > 0 else 0
                    }
                customer_product_map[key]["supplied_qty"] += line["supplied_qty"]
                customer_product_map[key]["supplied_kg"] += line["supplied_kg"]
                customer_product_map[key]["grn_qty_kg"] += line.get("grn_qty_kg", 0) or line["supplied_kg"]  # Fallback to supplied_kg for non-QC
                customer_product_map[key]["revenue"] += line["revenue"]
                customer_product_map[key]["rejection_qty"] += line.get("rejection_qty", 0)
                customer_product_map[key]["rejection_value"] += line.get("rejection_value", 0)
                customer_product_map[key]["rejection_cogs"] += line.get("rejection_cogs", 0)
            
            # Post-processing: For manual entries, use grn_qty_kg as the "sales qty" (what was actually sold)
            for key, item in customer_product_map.items():
                if item.get("is_manual_entry", False):
                    # Override supplied_qty with grn_qty_kg for manual entries
                    # This makes the "QTY" column show what was actually sold (GRN qty)
                    item["supplied_qty"] = item["grn_qty_kg"]
            
            # Now calculate COGS and wastage allocation per line item
            # Get product-level COGS rate using:
            # 1. Daily COGS snapshot (preferred - accounts for inventory carryover)
            # 2. Fallback to closest available date's daily COGS
            # 3. Final fallback to avg_price_by_product (overall average for the date range)
            product_cogs_rate = {}
            
            # Build sorted list of available dates for fallback
            available_cogs_dates = sorted(set(d for (p, d) in daily_cogs_map.keys()), reverse=True)
            
            if date_key in product_by_date:
                for prod_name, prod_data in product_by_date[date_key].items():
                    # First try daily_cogs_map (persisted daily snapshot with inventory carryover)
                    daily_cogs_key = (prod_name, date_key)
                    if daily_cogs_key in daily_cogs_map and daily_cogs_map[daily_cogs_key] > 0:
                        product_cogs_rate[prod_name] = daily_cogs_map[daily_cogs_key]
                    else:
                        # Try to find the closest available date's COGS for this product
                        fallback_found = False
                        for fallback_date in available_cogs_dates:
                            if fallback_date <= date_key:  # Only use dates up to the requested date
                                fallback_key = (prod_name, fallback_date)
                                if fallback_key in daily_cogs_map and daily_cogs_map[fallback_key] > 0:
                                    product_cogs_rate[prod_name] = daily_cogs_map[fallback_key]
                                    fallback_found = True
                                    break
                        
                        if not fallback_found:
                            # Final fallback: overall average price
                            product_cogs_rate[prod_name] = avg_price_by_product.get(prod_name, 0)
            
            # Calculate total supplied kg per product for proportional wastage allocation
            # For aliased products, we need combined totals for proper wastage distribution
            product_total_supplied_kg = {}
            product_total_supplied_kg_with_alias = {}  # Combined totals for aliased products
            
            for key, item in customer_product_map.items():
                product = item["product"]
                if product not in product_total_supplied_kg:
                    product_total_supplied_kg[product] = 0
                product_total_supplied_kg[product] += item["supplied_kg"]
                
                # Also track combined totals for aliased products
                # e.g., both Palak and Spinach (aliased to Palak) contribute to "Palak" pool
                alias_product = cost_alias_map.get(product, product)
                if alias_product not in product_total_supplied_kg_with_alias:
                    product_total_supplied_kg_with_alias[alias_product] = 0
                product_total_supplied_kg_with_alias[alias_product] += item["supplied_kg"]
            
            # Get product-level total wastage (value) for this date
            product_total_wastage = {}
            if date_key in product_by_date:
                for prod_name, prod_data in product_by_date[date_key].items():
                    product_total_wastage[prod_name] = prod_data.get("wastage", 0)
            
            # Build detailed line items sorted by customer then by product
            for key in sorted(customer_product_map.keys(), key=lambda x: (x[0], x[1])):
                item = customer_product_map[key]
                product = item["product"]
                
                # Skip empty rows: zero-qty dispatch lines with no revenue and no rejection
                if (item["supplied_qty"] <= 0 and item["revenue"] <= 0
                        and (item.get("rejection_value") or 0) <= 0):
                    continue
                
                # Calculate COGS for this line item
                # Special handling for combo products - use pre-calculated combo COGS
                is_combo = item.get("is_combo", False)
                cogs_rate = 0  # Initialize cogs_rate
                if is_combo and item.get("combo_cogs_per_unit", 0) > 0:
                    # For combo products, use the pre-calculated COGS (per-unit × supplied_qty)
                    cogs = item["combo_cogs_per_unit"] * item["supplied_qty"]
                    # For combo, calculate an effective COGS rate per kg for consistency
                    cogs_rate = (cogs / item["supplied_kg"]) if item["supplied_kg"] > 0 else 0
                else:
                    # Regular products: use cost alias if defined (e.g., Spinach uses Palak's cost)
                    lookup_product = cost_alias_map.get(product, product)
                    cogs_rate = product_cogs_rate.get(lookup_product, 0)
                    # Fallback to original product if alias has no cost
                    if cogs_rate == 0 and lookup_product != product:
                        cogs_rate = product_cogs_rate.get(product, 0)
                    # For manual entries, use grn_qty_kg (what was actually sold) for COGS calculation
                    # For regular QC/Retail, use supplied_kg (what was dispatched)
                    cogs_qty_kg = item.get("grn_qty_kg", 0) if item.get("is_manual_entry", False) else item["supplied_kg"]
                    cogs = cogs_qty_kg * cogs_rate
                
                # Calculate wastage proportionally based on kg supplied ratio
                # If there are 3 supplies in the ratio of 50:30:20 kg, wastage is divided in same ratio
                # For aliased products, use the alias product's wastage pool
                wastage_lookup_product = cost_alias_map.get(product, product)
                
                # For wastage distribution, use the COMBINED total of aliased products
                # e.g., if Spinach (10 kg) is aliased to Palak (100 kg), 
                # total pool is 110 kg and wastage is distributed proportionally
                total_kg_for_alias_group = product_total_supplied_kg_with_alias.get(wastage_lookup_product, 0)
                
                # For COMBO products: OPTION 2 - wastage stays on constituent lines, combo shows zero
                # The constituents already include the combo's exploded consumption via 
                # add_combo_ingredient_dispatches, so combo line itself has zero wastage
                if is_combo:
                    wastage_kg = 0
                    wastage_value = 0
                else:
                    # Regular products: distribute wastage from total pool
                    # For wastage, combine quantities of aliased products
                    # e.g., if Spinach is aliased to Palak, Spinach dispatches share Palak's wastage pool
                    total_wastage_for_product = product_total_wastage.get(wastage_lookup_product, 0)
                    if total_wastage_for_product == 0 and wastage_lookup_product != product:
                        total_wastage_for_product = product_total_wastage.get(product, 0)
                    
                    if total_kg_for_alias_group > 0:
                        # Proportional wastage = (this_line_kg / total_alias_group_kg) * total_wastage
                        # For manual entries, use grn_qty_kg for the ratio since that's what was "sold"
                        line_kg_for_ratio = item.get("grn_qty_kg", 0) if item.get("is_manual_entry", False) else item["supplied_kg"]
                        kg_ratio = line_kg_for_ratio / total_kg_for_alias_group
                        wastage_value = kg_ratio * total_wastage_for_product
                        wastage_kg = (wastage_value / cogs_rate) if cogs_rate > 0 else 0
                    else:
                        wastage_value = 0
                        wastage_kg = 0
                
                # Calculate commission for retail items (on net revenue after rejection)
                commission_pct = item.get("commission_pct", 0)
                commission_value = 0
                if item["customer_type"] == "Retail" and commission_pct > 0:
                    # Deduct line item's rejection before applying commission
                    line_rejection_value = item.get("rejection_value", 0) or 0
                    net_revenue_for_commission = item["revenue"] - line_rejection_value
                    commission_value = net_revenue_for_commission * commission_pct / 100 if net_revenue_for_commission > 0 else 0
                
                # Read rejection fields already attached to this line item
                item_rejection_value = item.get("rejection_value", 0) or 0   # rejection at MRP
                item_rejection_cogs  = item.get("rejection_cogs", 0) or 0    # rejection at COGS
                
                # Calculate gross profit and margins for this line item
                # Row Sales (net) − Row Purchase (net) − Wastage − Commission − Rejection loss at COGS
                # This matches the Retail vertical aggregate formula
                net_revenue = item["revenue"] - item_rejection_value
                net_cogs    = cogs - item_rejection_cogs
                line_gross_profit = net_revenue - net_cogs - wastage_value - commission_value - item_rejection_cogs
                line_gross_margin = (line_gross_profit / net_revenue * 100) if net_revenue > 0 else 0
                
                # Calculate price/kg metrics
                # For QC items, use grn_qty_kg (what was actually accepted/sold) for selling price
                # For Retail, use supplied_kg (what was dispatched)
                grn_qty_kg_val = item.get("grn_qty_kg", 0) or item["supplied_kg"]
                selling_price_per_kg = (item["revenue"] / grn_qty_kg_val) if grn_qty_kg_val > 0 else 0
                purchase_price_per_kg = cogs_rate
                profit_per_qty = (line_gross_profit / item["supplied_qty"]) if item["supplied_qty"] > 0 else 0
                
                detailed_line_items.append({
                    "customer": item["customer"],
                    "customer_type": item["customer_type"],
                    "retailer_id": item.get("retailer_id", ""),  # for Transport attribution + rejection joins
                    "product": product,
                    "unit": item["unit"],
                    "supplied_qty": round(item["supplied_qty"], 2),
                    "supplied_kg": round(item["supplied_kg"], 3),
                    "grn_qty_kg": round(grn_qty_kg_val, 3),  # GRN qty (what was accepted/sold)
                    "revenue": round(item["revenue"], 2),
                    "cogs": round(cogs, 2),
                    "wastage_kg": round(wastage_kg, 3),
                    "wastage_value": round(wastage_value, 2),
                    "commission": round(commission_value, 2),  # Commission amount for this product
                    "transport_amount": 0,  # filled in after this loop, per retailer+date proportional to revenue
                    "rejection_qty": round(item.get("rejection_qty", 0), 2),
                    "rejection_value": round(item.get("rejection_value", 0), 2),  # Rejection at MRP
                    "rejection_cogs": round(item.get("rejection_cogs", 0), 2),  # Rejection at COGS
                    "gross_profit": round(line_gross_profit, 2),
                    "gross_margin": round(line_gross_margin, 1),
                    "selling_price_per_kg": round(selling_price_per_kg, 2),
                    "purchase_price_per_kg": round(purchase_price_per_kg, 2),
                    "profit_per_qty": round(profit_per_qty, 2),
                    "is_manual_entry": item.get("is_manual_entry", False),  # Flag for manual GRN entries
                    # Combo product fields
                    "is_combo": is_combo,
                    "combo_cogs_breakdown": item.get("combo_cogs_breakdown") if is_combo else None,
                    "combo_wastage_breakdown": item.get("combo_wastage_breakdown") if is_combo else None
                })
        
        # Get unsold wastage for this date (products with wastage but no dispatch)
        date_unsold_wastage = unsold_wastage_by_date.get(date_key, {})
        unsold_wastage_items = []
        unsold_wastage_total = 0
        for prod_name, wastage_data in date_unsold_wastage.items():
            unsold_wastage_items.append({
                "product": prod_name,
                "qty": round(wastage_data["qty"], 2),
                "value": round(wastage_data["value"], 2),
                "avg_price": round(wastage_data["avg_price"], 2)
            })
            unsold_wastage_total += wastage_data["value"]
        
        # Build product-level wastage summary with correct wastage % calculation
        # Use FRESH wastage data from the shared helper (derive_fresh_wastage_for_date)
        product_wastage_summary = {}
        date_fresh_wastage = fresh_wastage_by_date.get(date_key, {})
        
        for product_id, fresh_data in date_fresh_wastage.items():
            prod_name = fresh_data.get("product_name", "")
            if not prod_name:
                continue
            
            # Use values directly from the helper
            opening_qty = fresh_data.get("opening_qty", 0)
            purchase_qty = fresh_data.get("purchase_qty", 0)
            dispatch_qty = fresh_data.get("dispatch_qty", 0)
            closing_qty = fresh_data.get("closing_qty", 0)
            wastage_qty = fresh_data.get("wastage_qty", 0)
            wastage_value = fresh_data.get("wastage_value", 0)
            
            # Wastage % = Wastage / (Opening + Purchase) - matches Wastage Dashboard
            total_input = opening_qty + purchase_qty
            wastage_pct = (wastage_qty / total_input * 100) if total_input > 0 else 0
            
            product_wastage_summary[prod_name] = {
                "opening_qty": round(opening_qty, 3),
                "purchase_qty": round(purchase_qty, 3),
                "dispatch_qty": round(dispatch_qty, 3),
                "wastage_qty": round(wastage_qty, 3),
                "wastage_value": round(wastage_value, 2),
                "total_input": round(total_input, 3),
                "wastage_pct": round(wastage_pct, 1)
            }
        
        # Calculate day's COGS and wastage from DETAILED line items (which have proper COGS calculation)
        # This must be done AFTER detailed_line_items are built
        day_cogs_from_items = 0
        day_wastage_from_items = 0
        
        # Recompute retail_cogs, retail_commission and qc_cogs from line
        # items so every day-level number equals the sum of its product
        # rows (and therefore of its retailer-header rows).  (Dec 2026 fix.)
        day_retail_cogs_from_items = 0
        day_qc_cogs_from_items = 0
        day_retail_commission_from_items = 0
        day_retail_rejection_value_from_items = 0
        day_retail_rejection_cogs_from_items = 0
        day_retail_transport_from_items = 0
        day_retail_revenue_from_items = 0  # gross MRP from line items

        for line_item in detailed_line_items:
            item_cogs = line_item.get("cogs", 0) or 0
            item_wastage = line_item.get("wastage_value", 0) or 0
            
            day_cogs_from_items += item_cogs
            day_wastage_from_items += item_wastage
            
            # Split COGS by customer type
            if line_item.get("customer_type") == "Retail":
                day_retail_cogs_from_items += item_cogs
                day_retail_commission_from_items += line_item.get("commission", 0) or 0
                day_retail_rejection_value_from_items += line_item.get("rejection_value", 0) or 0
                day_retail_rejection_cogs_from_items += line_item.get("rejection_cogs", 0) or 0
                day_retail_transport_from_items += line_item.get("transport_amount", 0) or 0
                day_retail_revenue_from_items += line_item.get("revenue", 0) or 0
            else:  # QC
                day_qc_cogs_from_items += item_cogs
        
        # Update day_data with recomputed retail/qc cogs from line items
        day_data["retail_cogs"] = day_retail_cogs_from_items
        day_data["qc_cogs"] = day_qc_cogs_from_items
        # Replace the dispatch-level commission (which used the broken
        # whole-day-rejection formula) with the sum of per-line
        # commissions that drive every retailer header and product row.
        day_data["retail_commission"] = day_retail_commission_from_items
        day_retail_commission = day_retail_commission_from_items

        # day_retail_rejection_cogs now refers to the value aggregated
        # from rejection records (retail_rejection_by_date).  That total
        # is what we want to deduct on the day row, even when some of
        # those rejections could not be matched to a product line.
        # We still remember the "matched only" sum so callers can tell
        # how much rejection slipped through unmatched.
        day_retail_rejection_cogs = day_data.get("retail_rejection_cogs", 0)

        # Gross profit using the product-line formula so day = Σ retailer header = Σ product rows.
        # Profit = Net Revenue − Net COGS − Rejection COGS − Wastage − Commission − Transport
        # which simplifies to Gross MRP − Rejection MRP − COGS − Wastage − Commission − Transport.
        total_wastage_for_gross = day_wastage_from_items + unsold_wastage_total
        day_retail_rejection_value = day_data.get("retail_rejection", 0)
        day_gross = (
            day_data["sales"]
            - day_retail_rejection_value
            - day_cogs_from_items
            - total_wastage_for_gross
            - day_retail_commission
            - day_retail_transport_from_items
        )
        day_net = day_gross - day_data["variable_exp"] - day_data["fixed_exp"]
        # Margin is on net sales (gross MRP − rejection MRP) so it matches
        # the retailer-header and product-row margin basis.
        day_net_sales = max(0, day_data["sales"] - day_retail_rejection_value)
        day_gross_margin = (day_gross / day_net_sales * 100) if day_net_sales > 0 else 0
        day_profit_per_unit = (day_gross / day_sales_qty) if day_sales_qty > 0 else 0
        
        # Update day_data for consistency (purchase = COGS from line items)
        day_data["purchase"] = day_cogs_from_items
        day_data["wastage"] = day_wastage_from_items + unsold_wastage_total  # Include unsold wastage

        # ---- Transport attribution per line item ----
        # Attribute each retailer's day-total transport across its line
        # items (proportional to revenue), then redistribute any
        # 'orphan' share - transport credited to a retailer who has
        # no line_items on this date (e.g. an 'all_equal' expense that
        # landed on an inactive retailer) - across the retailers who DO
        # have line_items this date, so that:
        #   sum(line_items[*].transport_amount) == day.retail_transport
        #     == sum of transport expenses dated this day attributable
        #        to retail.
        # Preserves "sum of per-customer transport == retail
        # Transportation total for the range" by construction.
        _rid_day_transport = {
            _rid: _by_date.get(date_key, 0)
            for _rid, _by_date in transport_by_retailer_by_date.items()
            if _by_date.get(date_key, 0) > 0
        }
        _day_transport_total = sum(_rid_day_transport.values())
        if _rid_day_transport:
            # Revenue per retailer on this date, used both for the
            # per-retailer proportional allocation and for the orphan
            # redistribution base.
            _rid_revenue = {}
            for _li in detailed_line_items:
                if _li.get("customer_type") == "QC":
                    continue
                _rid = _li.get("retailer_id") or ""
                _rid_revenue[_rid] = _rid_revenue.get(_rid, 0) + (_li.get("revenue") or 0)
            _attributable_rev_total = sum(
                _rev for _rid, _rev in _rid_revenue.items() if _rev > 0
            )
            # Orphan pool: transport credited to retailers with no revenue
            # on this date. Will be redistributed to attributable retailers
            # proportional to their revenue, if any exist.
            _orphan_pool = sum(
                _amt for _rid, _amt in _rid_day_transport.items()
                if _rid_revenue.get(_rid, 0) <= 0
            )
            # Pass 1: each attributable retailer's own share.
            for _li in detailed_line_items:
                if _li.get("customer_type") == "QC":
                    continue
                _rid = _li.get("retailer_id") or ""
                _own = _rid_day_transport.get(_rid, 0)
                if _own > 0 and _rid_revenue.get(_rid, 0) > 0:
                    _li["transport_amount"] = round(
                        _own * ((_li.get("revenue") or 0) / _rid_revenue[_rid]), 2
                    )
            # Pass 2: orphan pool spread across all attributable line
            # items proportional to revenue.
            if _orphan_pool > 0 and _attributable_rev_total > 0:
                for _li in detailed_line_items:
                    if _li.get("customer_type") == "QC":
                        continue
                    _rev = _li.get("revenue") or 0
                    _rid = _li.get("retailer_id") or ""
                    if _rev <= 0 or _rid_revenue.get(_rid, 0) <= 0:
                        continue
                    _share = round(
                        _orphan_pool * (_rev / _attributable_rev_total), 2
                    )
                    _li["transport_amount"] = round(
                        (_li.get("transport_amount") or 0) + _share, 2
                    )

        daily_pnl.append({
            "date": date_key,
            "sales": round(day_data["sales"], 2),
            "sales_qty": round(day_sales_qty, 2),
            "qc_sales": round(day_data.get("qc_sales", 0), 2),
            "retail_sales": round(day_data.get("retail_sales", 0), 2),
            "retail_gross_mrp": round(day_data.get("retail_gross_mrp", 0), 2),
            "retail_rejection": round(day_data.get("retail_rejection", 0), 2),
            "retail_rejection_qty": round(day_data.get("retail_rejection_qty", 0), 2),
            "retail_rejection_cogs": round(day_data.get("retail_rejection_cogs", 0), 2),  # Rejection at COGS/purchase price
            # NET SALES AND NET COGS: Retail sales/COGS after deducting rejections
            # Net Sales = Gross MRP - Rejection MRP (what was actually sold)
            # Net COGS = Dispatch COGS - Rejection COGS (cost of only the sold portion)
            "retail_net_sales": round(max(0, day_data.get("retail_gross_mrp", 0) - day_data.get("retail_rejection", 0)), 2),
            "retail_net_cogs": round(max(0, day_data.get("retail_cogs", 0) - day_data.get("retail_rejection_cogs", 0)), 2),
            "retail_commission": round(day_data.get("retail_commission", 0), 2),
            "retail_cogs": round(day_data.get("retail_cogs", 0), 2),
            "qc_cogs": round(day_data.get("qc_cogs", 0), 2),
            "purchase": round(day_data["purchase"], 2),
            "purchase_qty": round(day_data.get("purchase_qty", 0), 2),
            "wastage": round(day_data["wastage"], 2),
            "gross_profit": round(day_gross, 2),
            "gross_margin": round(day_gross_margin, 1),
            "profit_per_unit": round(day_profit_per_unit, 2),
            "variable_exp": round(day_data["variable_exp"], 2),
            "fixed_exp": round(day_data["fixed_exp"], 2),
            "labour_cost": round(day_data.get("labour_cost", 0), 2),
            "net_profit": round(day_net, 2),
            # Retail Transportation sub-total for this date (sum across
            # retailers). Already included inside variable_exp above —
            # exposed as its own field so the Daily P&L Breakdown table
            # can show a Transport column and subtract it from the retail
            # Gross P/L without double-counting in Net Profit.
            "retail_transport": round(_day_transport_total, 2),
            "products": products_detail,
            "line_items": detailed_line_items,  # Customer→Product breakdown
            "product_wastage_summary": product_wastage_summary,  # Product-level wastage with correct %
            "unsold_wastage": unsold_wastage_items,  # Products with wastage but no sales
            "unsold_wastage_total": round(unsold_wastage_total, 2)
        })
    
    # ---- Transport global reconciliation ----
    # After the per-day attribution + per-day orphan redistribution, a
    # residual pool may still be unattributed when there are NO retail
    # line_items at all on a date that had transport credited to active
    # retailers (unusual but possible when all dispatches that day are
    # QC-only). Spread that residual across the whole range's retail
    # line_items proportional to revenue, then re-align each day's
    # retail_transport with the sum of its own line_items so the
    # per-day totals also reconcile with per-line sums.
    _total_credited = sum(
        _by_date_val
        for _by_date in transport_by_retailer_by_date.values()
        for _by_date_val in _by_date.values()
    )
    _total_attributed = 0
    _all_retail_lines = []
    for _day in daily_pnl:
        for _li in (_day.get("line_items") or []):
            if _li.get("customer_type") == "QC":
                continue
            _all_retail_lines.append((_day, _li))
            _total_attributed += (_li.get("transport_amount") or 0)
    _residual = round(_total_credited - _total_attributed, 2)
    if _residual != 0 and _all_retail_lines:
        _range_rev = sum((li.get("revenue") or 0) for _, li in _all_retail_lines)
        if _range_rev > 0:
            for _day, _li in _all_retail_lines:
                _share = round(_residual * ((_li.get("revenue") or 0) / _range_rev), 2)
                _li["transport_amount"] = round((_li.get("transport_amount") or 0) + _share, 2)
    # Re-align daily totals so day sum == line sum == per-customer sum.
    for _day in daily_pnl:
        _day["retail_transport"] = round(
            sum(
                (li.get("transport_amount") or 0)
                for li in (_day.get("line_items") or [])
                if li.get("customer_type") != "QC"
            ),
            2,
        )

    # After the transport residual redistribution above, each line's
    # transport_amount may have moved.  Recompute every day's
    # gross_profit so it still equals the product-row formula
    # Gross MRP − Rejection MRP − COGS − Wastage − Commission − Transport
    # and therefore still matches the sum of its retailer-header rows and
    # product rows.  (Dec 2026 fix.)
    for _day in daily_pnl:
        _day_sales = _day.get("sales", 0) or 0
        _day_rej   = _day.get("retail_rejection", 0) or 0
        _day_cogs  = _day.get("purchase", 0) or 0      # recomputed from line items earlier
        _day_waste = _day.get("wastage", 0) or 0
        _day_comm  = _day.get("retail_commission", 0) or 0
        _day_tr    = _day.get("retail_transport", 0) or 0
        _day_gp = (
            _day_sales
            - _day_rej
            - _day_cogs
            - _day_waste
            - _day_comm
            - _day_tr
        )
        _day["gross_profit"] = round(_day_gp, 2)
        _day_net_sales = max(0, _day_sales - _day_rej)
        _day["gross_margin"] = round(
            (_day_gp / _day_net_sales * 100) if _day_net_sales > 0 else 0, 1
        )
        _day_qty = _day.get("sales_qty", 0) or 0
        _day["profit_per_unit"] = round((_day_gp / _day_qty) if _day_qty > 0 else 0, 2)
        _day["net_profit"] = round(
            _day_gp - (_day.get("variable_exp", 0) or 0) - (_day.get("fixed_exp", 0) or 0),
            2,
        )

    # ---- recompute summary totals from the finalised daily_pnl ----
    # These feed summary.gross_profit, the Excel export and the QC /
    # Retail bifurcation blocks below.  Keeping them here means the
    # numbers always match Σ daily_pnl, which in turn match Σ product
    # rows.  (Dec 2026 fix for date-wise P&L consistency.)
    total_retail_commission = sum(d.get("retail_commission", 0) or 0 for d in daily_pnl)
    total_retail_transport  = sum(d.get("retail_transport", 0) or 0 for d in daily_pnl)

    # ---- unmatched-rejection report ----
    # Collect every rejection row whose {date,retailer,product,variant}
    # key did not match any dispatched product line.  Those rejections
    # still hit the retailer-date totals but would otherwise silently
    # disappear at the product-row level.  We surface them both per-day
    # (on daily_pnl[date].unmatched_rejections) and at range level
    # (summary.unmatched_rejections) so Finance can chase the mismatch.
    matched_product_keys = set()
    for _day in daily_pnl:
        for _li in (_day.get("line_items") or []):
            if _li.get("customer_type") == "QC":
                continue
            _rid = _li.get("retailer_id") or ""
            _p = normalize_key(_li.get("product") or "")
            _u = normalize_key(_li.get("unit") or "")
            matched_product_keys.add(f"{_day['date']}_{_rid}_{_p}_{_u}")
    unmatched_rejections_by_day = {}
    unmatched_rejections_flat = []
    for _row in rejection_source_rows:
        if _row["key"] in matched_product_keys:
            continue
        _d = _row["date"]
        unmatched_rejections_by_day.setdefault(_d, []).append({
            "retailer_id": _row["retailer_id"],
            "retailer_name": retailer_company_map.get(_row["retailer_id"], ""),
            "product": _row["product"],
            "variant": _row["variant"],
            "qty": round(_row["qty"], 2),
            "rejection_value": round(_row["value"], 2),
            "rejection_cogs": round(_row["cogs"], 2),
            "reason": "no matching product line on this date",
        })
        unmatched_rejections_flat.append({
            "date": _d,
            "retailer_id": _row["retailer_id"],
            "retailer_name": retailer_company_map.get(_row["retailer_id"], ""),
            "product": _row["product"],
            "variant": _row["variant"],
            "qty": round(_row["qty"], 2),
            "rejection_value": round(_row["value"], 2),
            "rejection_cogs": round(_row["cogs"], 2),
        })
    for _day in daily_pnl:
        _day["unmatched_rejections"] = unmatched_rejections_by_day.get(_day["date"], [])

    # Customer P&L - calculate GRN loss later after we have total_grn_loss
    customer_pnl_data = []
    for customer, data in sorted(sales_by_customer.items(), key=lambda x: x[1]["amount"], reverse=True):
        customer_pnl_data.append({
            "customer": customer,
            "sales_amount": round(data["amount"], 2),
            "sales_qty": round(data["qty"], 2),
            "invoices": data["invoices"],
            "type": data.get("type", "QC"),  # Include customer type
            "sales_days": len(data.get("sales_dates", set())),  # Count unique sales days
            "retailer_id": data.get("retailer_id", ""),  # For rejection mapping
            "rejection_cogs": round(rejection_cogs_by_retailer.get(data.get("retailer_id", ""), 0), 2)  # Rejection at COGS
        })
    
    # Calculate QC vs Retail bifurcation totals
    total_qc_sales = sum(day.get("qc_sales", 0) for day in daily_pnl)
    total_retail_sales = sum(day.get("retail_sales", 0) for day in daily_pnl)
    
    # Calculate ACTUAL QC and Retail COGS and Wastage from line items
    # (instead of proportional allocation by sales %)
    actual_qc_cogs = 0
    actual_retail_cogs = 0
    actual_qc_wastage = 0
    actual_retail_wastage = 0
    
    for day in daily_pnl:
        for item in day.get("line_items", []):
            if item.get("customer_type") == "QC":
                actual_qc_cogs += item.get("cogs", 0)
                actual_qc_wastage += item.get("wastage_value", 0)
            else:  # Retail
                actual_retail_cogs += item.get("cogs", 0)
                actual_retail_wastage += item.get("wastage_value", 0)
    
    # Recompute sales_by_product purchase_amount from line-item COGS
    # This ensures product_pnl.purchase_amount is consistent with total_cogs
    product_cogs_from_items = {}  # {product: cogs}
    product_wastage_from_items = {}  # {product: wastage}
    
    for day in daily_pnl:
        for item in day.get("line_items", []):
            product = item.get("product", "Unknown")
            item_cogs = item.get("cogs", 0) or 0
            item_wastage = item.get("wastage_value", 0) or 0
            
            if product not in product_cogs_from_items:
                product_cogs_from_items[product] = 0
            product_cogs_from_items[product] += item_cogs
            
            if product not in product_wastage_from_items:
                product_wastage_from_items[product] = 0
            product_wastage_from_items[product] += item_wastage
    
    # Update sales_by_product with line-item COGS (overwrite procurement-based values)
    for product, cogs in product_cogs_from_items.items():
        if product in sales_by_product:
            sales_by_product[product]["purchase_amount"] = cogs
        else:
            sales_by_product[product] = {"sales_amount": 0, "sales_qty": 0, "purchase_amount": cogs, "purchase_qty": 0, "wastage_amount": 0}
    
    for product, wastage in product_wastage_from_items.items():
        if product in sales_by_product:
            sales_by_product[product]["wastage_amount"] = wastage
    
    # Product P&L with additional metrics - MUST be built AFTER sales_by_product is updated with line-item COGS
    product_pnl = []
    for product, data in sorted(sales_by_product.items(), key=lambda x: x[1]["sales_amount"], reverse=True):
        profit = data["sales_amount"] - data["purchase_amount"] - data["wastage_amount"]
        margin = (profit / data["sales_amount"] * 100) if data["sales_amount"] > 0 else 0
        profit_per_unit = (profit / data["sales_qty"]) if data["sales_qty"] > 0 else 0
        product_pnl.append({
            "product": product,
            "sales_amount": round(data["sales_amount"], 2),
            "sales_qty": round(data["sales_qty"], 2),
            "purchase_amount": round(data["purchase_amount"], 2),
            "purchase_qty": round(data["purchase_qty"], 2),
            "wastage_amount": round(data["wastage_amount"], 2),
            "profit": round(profit, 2),
            "margin": round(margin, 1),
            "profit_per_unit": round(profit_per_unit, 2)
        })
    
    # Count QC and Retail orders and quantities
    qc_order_count = 0
    qc_qty_total = 0
    retail_order_count = 0
    retail_qty_total = 0
    
    for customer, data in sales_by_customer.items():
        if data.get("type") == "QC":
            qc_order_count += data.get("invoices", 0)
            qc_qty_total += data.get("qty", 0)
        else:
            retail_order_count += data.get("invoices", 0)
            retail_qty_total += data.get("qty", 0)
    
    # Calculate QC and Retail specific P&L metrics
    # Use ACTUAL COGS and wastage from line items (not proportional allocation)
    qc_sales_pct = (total_qc_sales / total_sales * 100) if total_sales > 0 else 0
    retail_sales_pct = ((total_retail_sales - total_retail_rejection) / total_sales * 100) if total_sales > 0 else 0
    
    # Use actual calculated values from line items
    qc_purchase = actual_qc_cogs
    retail_purchase = actual_retail_cogs
    
    qc_wastage = actual_qc_wastage
    retail_wastage = actual_retail_wastage
    
    # Variable expenses: QC-specific + half of "all" expenses
    # Retail-specific + half of "all" expenses
    qc_variable_exp = variable_qc + (variable_all / 2)
    retail_variable_exp = variable_retail + (variable_all / 2)
    
    # Fixed expenses: Always divided equally between QC and Retail
    qc_fixed_exp = total_fixed / 2
    retail_fixed_exp = total_fixed / 2
    
    # Calculate total GRN loss using the shared function (ensures consistency with GRN Loss Summary)
    grn_loss_data = await calculate_grn_loss(from_date, to_date)
    total_grn_loss = grn_loss_data["total_loss"]
    total_grn_loss_qty = grn_loss_data["total_qty_diff"]
    
    # Also build grn_loss_by_date for daily P&L breakdown
    grn_loss_by_date = {}
    for item in grn_loss_data.get("items", []):
        date = item.get("date", "Unknown")
        if date not in grn_loss_by_date:
            grn_loss_by_date[date] = {"value": 0, "qty_kg": 0}
        grn_loss_by_date[date]["value"] += item.get("loss_amount", 0)
        grn_loss_by_date[date]["qty_kg"] += abs(item.get("difference", 0))
    
    # Calculate QC P&L (GRN Loss affects net profit)
    qc_gross_profit = total_qc_sales - qc_purchase - qc_wastage
    # Gross Margin % = (Gross Profit / Sales) * 100 - MUST use Sales as denominator, not cost base
    qc_gross_margin = (qc_gross_profit / total_qc_sales * 100) if total_qc_sales > 0 else 0
    # QC Net Profit = Gross Profit - GRN Loss - Variable Exp - Fixed Exp
    qc_net_profit = qc_gross_profit - total_grn_loss - qc_variable_exp - qc_fixed_exp
    qc_net_margin = (qc_net_profit / total_qc_sales * 100) if total_qc_sales > 0 else 0
    
    # Calculate Retail P&L using the product-row formula so the summary
    # value equals Σ daily_pnl equals Σ retailer headers equals Σ rows.
    # Profit = Gross MRP − Rejection MRP − COGS − Wastage − Commission − Transport
    retail_net_sales_amt = total_retail_sales - total_retail_rejection
    retail_net_purchase = retail_purchase - total_retail_rejection_cogs
    retail_gross_profit = (
        total_retail_sales
        - total_retail_rejection
        - retail_purchase
        - retail_wastage
        - total_retail_commission
        - total_retail_transport
    )
    retail_cost_base = retail_purchase + retail_wastage + total_retail_commission + total_retail_transport
    retail_gross_margin = (retail_gross_profit / retail_net_sales_amt * 100) if retail_net_sales_amt > 0 else 0
    retail_net_profit = retail_gross_profit - retail_variable_exp - retail_fixed_exp
    retail_net_margin = (retail_net_profit / retail_net_sales_amt * 100) if retail_net_sales_amt > 0 else 0
    
    # Also calculate overall gross margin %
    total_cost_base = total_purchase + total_wastage_value + total_retail_rejection_cogs + total_retail_commission
    overall_gross_margin_pct = (gross_profit / total_sales * 100) if total_sales > 0 else 0
    
    # Total COGS from line items (sum of QC + Retail COGS)
    total_cogs = actual_qc_cogs + actual_retail_cogs
    total_wastage_from_items = actual_qc_wastage + actual_retail_wastage
    
    # Use stored wastage totals (from daily_stock_status) for consistency with Wastage Dashboard
    # The line-item wastage is proportionally distributed, but we want to use the actual recorded wastage
    # This ensures P&L and Wastage Dashboard show identical values
    total_wastage_for_profit = total_wastage_value  # Use the accumulated stock_status wastage
    
    # Recalculate gross profit using actual COGS and wastage from stock
    # status.  Matches the product-row formula below so that
    # summary.gross_profit = Σ daily_pnl = Σ retailer headers = Σ product rows.
    #   = Gross MRP − Rejection MRP − COGS − Wastage − Commission − Transport
    gross_profit_actual = (
        total_sales
        - total_retail_rejection
        - total_cogs
        - total_wastage_for_profit
        - total_retail_commission
        - total_retail_transport
    )
    gross_margin_actual = (gross_profit_actual / total_sales * 100) if total_sales > 0 else 0
    
    # Recalculate net profit (including GRN Loss which affects QC)
    # Net Profit = Gross Profit - GRN Loss - Variable Expenses - Fixed Expenses
    net_profit_actual = gross_profit_actual - total_grn_loss - total_variable - total_fixed
    net_margin_actual = (net_profit_actual / total_sales * 100) if total_sales > 0 else 0
    
    # Now allocate GRN loss proportionally to QC customers based on their sales contribution
    # This ensures customer-level P&L aligns with QC-level P&L
    customer_pnl = []
    for cust_data in customer_pnl_data:
        customer_entry = cust_data.copy()
        customer_sales = cust_data["sales_amount"]
        customer_type = cust_data["type"]
        
        # Calculate proportional share of expenses and losses
        if customer_type == "QC" and total_qc_sales > 0:
            customer_share = customer_sales / total_qc_sales
            # Allocate QC-specific costs proportionally
            customer_entry["grn_loss_share"] = round(total_grn_loss * customer_share, 2)
            customer_entry["rejection_share"] = 0  # QC doesn't have rejection
            customer_entry["commission"] = 0  # QC doesn't have commission
            # Allocate ONLY QC-specific variable expenses (NOT including "all" expenses)
            customer_entry["variable_expenses"] = round(variable_qc * customer_share, 2)
            # NOTE: Fixed expenses removed from customer-level P&L as per user request
            customer_entry["fixed_expenses"] = 0
            # Calculate customer's COGS share and wastage share
            customer_entry["cogs_share"] = round(actual_qc_cogs * customer_share, 2)
            customer_entry["wastage_share"] = round(actual_qc_wastage * customer_share, 2)
        elif customer_type == "Retail" and total_retail_sales > 0:
            customer_share = customer_sales / total_retail_sales
            # Allocate Retail-specific costs proportionally
            customer_entry["grn_loss_share"] = 0  # Retail doesn't have GRN loss
            
            # Use ACTUAL rejection at COGS for this retailer if available
            retailer_id = cust_data.get("retailer_id", "")
            actual_rejection_cogs = rejection_cogs_by_retailer.get(retailer_id, 0) if retailer_id else 0
            customer_entry["rejection_share"] = round(actual_rejection_cogs, 2)
            
            customer_entry["commission"] = round(total_retail_commission * customer_share, 2)
            
            # NEW: Variable expenses = direct allocation + proportional share
            # direct_ve_by_retailer contains amounts from 'selected' and 'all_equal' split types
            # For proportional expenses, we need to calculate based on sales among active retailers only
            direct_ve = direct_ve_by_retailer.get(retailer_id, 0) if retailer_id else 0
            
            # Calculate proportional VE share for this retailer
            # Only include proportional expenses where retailer was active
            proportional_ve = 0
            if retailer_id and proportional_expenses:
                for prop_exp in proportional_expenses:
                    if retailer_id in prop_exp.get("active_retailer_ids", []):
                        # Calculate this retailer's sales proportion among active retailers for this expense
                        active_ids = prop_exp["active_retailer_ids"]
                        active_total_sales = sum(
                            sales_by_customer.get(r.get("company_name", r.get("name", "")), {}).get("sales", 0)
                            for r in all_retailers if r.get("id") in active_ids
                        )
                        if active_total_sales > 0:
                            retailer_share = customer_sales / active_total_sales
                            proportional_ve += prop_exp["amount"] * retailer_share
                
            customer_entry["variable_expenses"] = round(direct_ve + proportional_ve, 2)
            
            # NOTE: Fixed expenses removed from customer-level P&L as per user request
            customer_entry["fixed_expenses"] = 0
            # Calculate customer's COGS share and wastage share
            customer_entry["cogs_share"] = round(actual_retail_cogs * customer_share, 2)
            customer_entry["wastage_share"] = round(actual_retail_wastage * customer_share, 2)
        else:
            customer_entry["grn_loss_share"] = 0
            customer_entry["rejection_share"] = 0
            customer_entry["commission"] = 0
            customer_entry["variable_expenses"] = 0
            customer_entry["fixed_expenses"] = 0
            customer_entry["cogs_share"] = 0
            customer_entry["wastage_share"] = 0
        
        # Get rejection at MRP for this retailer (to calculate Net Sales)
        retailer_id = cust_data.get("retailer_id", "")
        rejection_mrp = rejection_by_retailer.get(retailer_id, 0) if retailer_id else 0
        customer_entry["rejection_mrp"] = round(rejection_mrp, 2)
        
        # NEW FORMULA (aligned with daily P&L):
        # 1. Sales = Gross Value at MRP − Rejection Value at MRP (Net Sales)
        net_sales = max(0, customer_sales - rejection_mrp)
        customer_entry["net_sales"] = round(net_sales, 2)
        
        # 2. Gross P&L = Sales − Purchase(COGS) − Wastage(COGS) − Rejection(COGS)
        # Note: Sales here is the original gross sales at MRP
        gross_profit = customer_sales - customer_entry["cogs_share"] - customer_entry["wastage_share"] - customer_entry["rejection_share"]
        customer_entry["gross_profit"] = round(gross_profit, 2)
        customer_entry["gross_margin_pct"] = round((gross_profit / customer_sales * 100) if customer_sales > 0 else 0, 1)
        
        # 3. Commission = calculated on net amount sold (Sales after removing Rejection at MRP)
        # Recalculate commission based on net_sales instead of gross sales
        # Commission rate derived from total commission / total retail sales
        if customer_type == "Retail" and total_retail_sales > 0:
            commission_rate = total_retail_commission / total_retail_sales if total_retail_sales > 0 else 0
            # Commission on net sales (after rejection)
            customer_entry["commission"] = round(net_sales * commission_rate, 2)
        
        # 4. Net P&L = Gross P&L − Commission − Variable Expenses
        # NOTE: Fixed expenses NOT included in customer-level Net P/L
        net_profit = (gross_profit - customer_entry["grn_loss_share"] - 
                      customer_entry["commission"] - customer_entry["variable_expenses"])
        customer_entry["net_profit"] = round(net_profit, 2)
        customer_entry["net_margin_pct"] = round((net_profit / customer_sales * 100) if customer_sales > 0 else 0, 1)
        
        customer_pnl.append(customer_entry)
    
    return {
        "period": {"from": from_date, "to": to_date},
        "summary": {
            "total_sales": round(total_sales, 2),
            "total_sales_qty": round(total_sales_qty, 2),
            "total_purchase": round(total_cogs, 2),  # Use line-item COGS for consistency with daily_pnl
            "total_purchase_qty": round(total_purchase_qty, 2),
            "total_cogs": round(total_cogs, 2),  # Sum of line item COGS (same as total_purchase now)
            "total_procurement": round(total_purchase, 2),  # Raw procurement value (for audit reference)
            "total_wastage_qty": round(total_wastage_qty, 2),
            "total_wastage_value": round(total_wastage_value, 2),  # Use stock_status wastage for consistency with Dashboard
            "total_wastage_from_items": round(total_wastage_from_items, 2),  # Line-item proportional wastage (for audit)
            "total_retail_rejection": round(total_retail_rejection, 2),
            "total_retail_rejection_cogs": round(total_retail_rejection_cogs, 2),
            "total_retail_commission": round(total_retail_commission, 2),
            "total_retail_transport": round(total_retail_transport, 2),
            "unmatched_rejections_count": len(unmatched_rejections_flat),
            "unmatched_rejections_value": round(sum(r["rejection_value"] for r in unmatched_rejections_flat), 2),
            "unmatched_rejections_cogs": round(sum(r["rejection_cogs"] for r in unmatched_rejections_flat), 2),
            "gross_profit": round(gross_profit_actual, 2),  # Using actual COGS
            "gross_margin": round(gross_margin_actual, 1),
            "gross_margin_pct": round(gross_margin_actual, 1),
            "total_variable_expenses": round(total_variable, 2),
            "total_fixed_expenses": round(total_fixed, 2),
            "total_labour_cost": round(total_labour_cost, 2),
            "net_profit": round(net_profit_actual, 2),
            "net_margin": round(net_margin_actual, 1)
        },
        "vertical_bifurcation": {
            "qc": {
                "sales": round(total_qc_sales, 2),
                "percentage": round(qc_sales_pct, 1),
                "qty": round(qc_qty_total, 2),
                "orders": qc_order_count,
                "purchase": round(qc_purchase, 2),
                "wastage": round(qc_wastage, 2),
                "grn_loss": round(total_grn_loss, 2),  # GRN Loss (dispatched - received)
                "gross_profit": round(qc_gross_profit, 2),
                "gross_margin_pct": round(qc_gross_margin, 1),
                "variable_exp": round(qc_variable_exp, 2),
                "labour_cost": round(labour_cost_qc, 2),  # QC-specific labour cost
                "fixed_exp": round(qc_fixed_exp, 2),
                "net_profit": round(qc_net_profit, 2),
                "net_margin": round(qc_net_margin, 1)
            },
            "retail": {
                "sales": round(total_retail_sales, 2),
                "percentage": round(retail_sales_pct, 1),
                "qty": round(retail_qty_total, 2),
                "orders": retail_order_count,
                "purchase": round(retail_purchase, 2),
                "wastage": round(retail_wastage, 2),
                "rejection": round(total_retail_rejection, 2),  # At MRP for reference
                "rejection_cogs": round(total_retail_rejection_cogs, 2),  # At purchase price for P&L
                "commission": round(total_retail_commission, 2),
                "gross_profit": round(retail_gross_profit, 2),
                "gross_margin_pct": round(retail_gross_margin, 1),
                "variable_exp": round(retail_variable_exp, 2),
                "labour_cost": round(labour_cost_retail, 2),  # Retail-specific labour cost
                "fixed_exp": round(retail_fixed_exp, 2),
                "net_profit": round(retail_net_profit, 2),
                "net_margin": round(retail_net_margin, 1)
            }
        },
        "daily_pnl": daily_pnl,
        "unmatched_rejections": unmatched_rejections_flat,
        "customer_pnl": customer_pnl,
        "product_pnl": product_pnl,
        "rejection_by_date_retailer": rejection_by_date_retailer,  # {date}_{retailer_id} -> {value, cogs, qty}
        "rejection_by_product_line": rejection_by_product_line,  # {date}_{retailer_id}_{product}_{variant} -> {value, cogs, qty}
        "expenses": {
            "variable_by_category": variable_by_category,
            "fixed_by_category": fixed_by_category,
            "labour_breakdown": {
                "total": round(total_labour_cost, 2),
                "retail": round(labour_cost_retail, 2),
                "qc": round(labour_cost_qc, 2)
            }
        },
        "purchase_by_farmer": [
            {"farmer": f, "amount": round(d["amount"], 2), "qty": round(d["qty"], 2)} 
            for f, d in sorted(purchase_by_farmer.items(), key=lambda x: x[1]["amount"], reverse=True)
        ]
    }


# ============================================================================
# P&L EXCEL EXPORT - Detailed audit report with customer/product breakdown
# ============================================================================

@router.get("/reports/pnl/export-excel")
async def export_pnl_excel(
    from_date: str = Query(..., description="Start date YYYY-MM-DD"),
    to_date: str = Query(..., description="End date YYYY-MM-DD"),
    current_user: dict = Depends(get_current_user)
):
    """Export detailed P&L report as Excel for audit purposes"""
    import xlsxwriter
    from io import BytesIO
    
    # Call the main P&L endpoint logic to get properly calculated data
    pnl_data = await get_pnl_report(from_date=from_date, to_date=to_date, current_user=current_user)
    
    # Extract data from P&L response
    daily_pnl = pnl_data.get("daily_pnl", [])
    customer_pnl = pnl_data.get("customer_pnl", [])
    product_pnl = pnl_data.get("product_pnl", [])
    summary = pnl_data.get("summary", {})
    purchase_by_farmer = pnl_data.get("purchase_by_farmer", [])
    vertical_bif = pnl_data.get("vertical_bifurcation", {})
    
    # Fetch procurements in date range for purchase detail sheet
    date_procurements = await db.procurements.find({
        "date": {"$gte": from_date, "$lte": to_date + "T23:59:59"}
    }, {"_id": 0}).to_list(None)

    # Fetch expense/labour tabs for the new sheets (user ask, Dec 2026)
    # - Fixed / Variable expenses: filter by `date` in [from, to] for an
    #   accrual-style P&L view (expense incurred in the period), independent
    #   of when the vendor was actually paid.
    # - Labour attendance: filter by `date` in [from, to] — total_payment on
    #   each attendance row already accounts for daily rate + overtime.
    _to_end = to_date + "T23:59:59"
    variable_expenses_rows = await db.variable_expenses.find(
        {"date": {"$gte": from_date, "$lte": _to_end}},
        {"_id": 0},
    ).to_list(None)
    fixed_expenses_rows = await db.fixed_expenses.find(
        {"date": {"$gte": from_date, "$lte": _to_end}},
        {"_id": 0},
    ).to_list(None)
    labour_attendance_rows = await db.labour_attendance.find(
        {"date": {"$gte": from_date, "$lte": _to_end}, "present": True},
        {"_id": 0},
    ).to_list(None)

    variable_exp_total = sum(float(r.get("amount") or 0) for r in variable_expenses_rows)
    fixed_exp_total = sum(float(r.get("amount") or 0) for r in fixed_expenses_rows)
    labour_total = sum(float(r.get("total_payment") or 0) for r in labour_attendance_rows)

    # Payroll is a fixed expense too (user ask, Dec 2026). The P&L period
    # typically spans multiple months, so we call the same payroll
    # calculator used by the admin payroll screen once per calendar month
    # that overlaps [from_date, to_date], then stitch each month's total
    # into the Fixed Expenses sheet as its own row and add the sum to
    # `fixed_exp_total`.
    try:
        _from_dt = datetime.strptime(from_date, "%Y-%m-%d").date()
        _to_dt = datetime.strptime(to_date, "%Y-%m-%d").date()
    except Exception:
        _from_dt = None
        _to_dt = None
    monthly_payroll_rows: list[dict] = []
    monthly_payroll_total = 0.0
    if _from_dt and _to_dt:
        _cur = _from_dt.replace(day=1)
        while _cur <= _to_dt:
            _last_day = calendar.monthrange(_cur.year, _cur.month)[1]
            _m_start = max(_cur, _from_dt)
            _m_end = min(_cur.replace(day=_last_day), _to_dt)
            try:
                _res = await calculate_payroll(
                    date_from=_m_start.isoformat(),
                    date_to=_m_end.isoformat(),
                    current_user=current_user,
                    db=db,
                )
                _total = float((_res.get("summary") or {}).get("total_payroll") or 0)
            except Exception as _e:
                logger.warning(f"Payroll calc failed for {_m_start}..{_m_end}: {_e}")
                _total = 0.0
            monthly_payroll_rows.append({
                "month_start": _m_start.isoformat(),
                "month_label": _cur.strftime("%b %Y"),
                "month_year": f"{_cur.month}/{_cur.year}",
                "amount": _total,
            })
            monthly_payroll_total += _total
            # Advance to the 1st of the next month.
            if _cur.month == 12:
                _cur = _cur.replace(year=_cur.year + 1, month=1)
            else:
                _cur = _cur.replace(month=_cur.month + 1)
    fixed_exp_total += monthly_payroll_total
    
    # Create Excel workbook
    output = BytesIO()
    workbook = xlsxwriter.Workbook(output, {'in_memory': True})
    
    # Define formats
    header_format = workbook.add_format({
        'bold': True, 'bg_color': '#14532D', 'font_color': 'white',
        'border': 1, 'align': 'center', 'valign': 'vcenter'
    })
    currency_format = workbook.add_format({'num_format': '₹#,##0.00', 'border': 1})
    number_format = workbook.add_format({'num_format': '#,##0.00', 'border': 1})
    text_format = workbook.add_format({'border': 1})
    total_format = workbook.add_format({
        'bold': True, 'bg_color': '#E5E7EB', 'border': 1, 'num_format': '₹#,##0.00'
    })
    qc_format = workbook.add_format({'bg_color': '#DBEAFE', 'border': 1})
    retail_format = workbook.add_format({'bg_color': '#DCFCE7', 'border': 1})
    
    # Sheet 1: Summary
    summary_sheet = workbook.add_worksheet("Summary")
    summary_sheet.set_column('A:A', 25)
    summary_sheet.set_column('B:D', 18)
    
    row = 0
    summary_sheet.write(row, 0, f"P&L Report: {from_date} to {to_date}", workbook.add_format({'bold': True, 'font_size': 14}))
    row += 2
    
    # Overall summary
    summary_sheet.write(row, 0, "Metric", header_format)
    summary_sheet.write(row, 1, "Total", header_format)
    summary_sheet.write(row, 2, "QC", header_format)
    summary_sheet.write(row, 3, "Retail", header_format)
    row += 1
    
    qc = vertical_bif.get("qc", {})
    retail = vertical_bif.get("retail", {})
    
    metrics = [
        ("Sales", summary.get("total_sales", 0), qc.get("sales", 0), retail.get("sales", 0)),
        ("Purchase (COGS)", summary.get("total_cogs", 0), qc.get("purchase", 0), retail.get("purchase", 0)),
        ("Wastage", summary.get("total_wastage", 0), qc.get("wastage", 0), retail.get("wastage", 0)),
        ("Commission", retail.get("commission", 0), 0, retail.get("commission", 0)),
        ("Gross Profit", summary.get("gross_profit", 0), qc.get("gross_profit", 0), retail.get("gross_profit", 0)),
        ("Gross Margin %", summary.get("gross_margin", 0), qc.get("gross_margin", 0), retail.get("gross_margin", 0)),
    ]
    
    for metric, total, qc_val, retail_val in metrics:
        summary_sheet.write(row, 0, metric, text_format)
        if "%" in metric:
            summary_sheet.write(row, 1, f"{total:.1f}%", text_format)
            summary_sheet.write(row, 2, f"{qc_val:.1f}%", text_format)
            summary_sheet.write(row, 3, f"{retail_val:.1f}%", text_format)
        else:
            summary_sheet.write(row, 1, total, currency_format)
            summary_sheet.write(row, 2, qc_val, currency_format)
            summary_sheet.write(row, 3, retail_val, currency_format)
        row += 1

    # Operating expenses + Net P&L (user ask, Dec 2026): bring Fixed / Variable /
    # Labour into the top-of-report summary so the Excel reflects a true Net
    # P&L, not just the gross-profit-after-wastage view.
    gross_profit_val = float(summary.get("gross_profit", 0) or 0)
    net_pnl_val = gross_profit_val - fixed_exp_total - variable_exp_total - labour_total
    row += 1
    summary_sheet.write(row, 0, "Operating Expenses", header_format)
    summary_sheet.write(row, 1, "Amount", header_format)
    row += 1
    for label, amt in [
        ("Fixed Expenses", fixed_exp_total),
        ("Variable Expenses", variable_exp_total),
        ("Labour Cost", labour_total),
    ]:
        summary_sheet.write(row, 0, label, text_format)
        summary_sheet.write(row, 1, amt, currency_format)
        row += 1
    summary_sheet.write(row, 0, "Total Operating Expenses", total_format)
    summary_sheet.write(row, 1, fixed_exp_total + variable_exp_total + labour_total, total_format)
    row += 2
    summary_sheet.write(row, 0, "Net P&L (Gross Profit - Operating Expenses)", total_format)
    summary_sheet.write(row, 1, net_pnl_val, total_format)
    row += 1
    
    # Sheet: Day-wise P&L Summary — one row per date so the file has a true
    # per-day P&L view independent of the line-level breakdown (user ask,
    # Dec 2026). Totals come straight from the P&L endpoint so the numbers
    # match the dashboard exactly.
    daywise_sheet = workbook.add_worksheet("Day-wise P&L")
    daywise_sheet.set_column('A:A', 12)
    daywise_sheet.set_column('B:K', 14)
    # Columns match the same product-row formula used everywhere else:
    # Net Sales = Sales − Rejection MRP ; COGS stays gross ; Rejection
    # COGS and Transport become their own columns ; Gross P/L deducts
    # them explicitly. (Dec 2026 consistency fix.)
    daywise_headers = [
        "Date", "Qty Sold", "Sales", "Rejection (MRP)", "Net Sales",
        "COGS", "Wastage", "Rejection COGS", "Commission", "Transport",
        "Gross P/L", "GM%", "# Line Items",
    ]
    for col, header in enumerate(daywise_headers):
        daywise_sheet.write(0, col, header, header_format)
    daywise_row = 1
    daywise_total = {
        "qty": 0, "sales": 0, "rej_mrp": 0, "net_sales": 0, "cogs": 0,
        "wastage": 0, "rej_cogs": 0, "commission": 0, "transport": 0,
        "gross": 0, "lines": 0,
    }
    for day in sorted(daily_pnl, key=lambda x: x.get("date", "")):
        date = day.get("date", "")
        line_items = day.get("line_items", [])
        qty = sum((it.get("supplied_qty") or 0) for it in line_items)
        sales = sum((it.get("revenue") or 0) for it in line_items)
        cogs = sum((it.get("cogs") or 0) for it in line_items)
        wastage = sum((it.get("wastage_value") or 0) for it in line_items)
        commission = sum((it.get("commission") or 0) for it in line_items)
        transport = sum((it.get("transport_amount") or 0) for it in line_items)
        rej_mrp = sum((it.get("rejection_value") or 0) for it in line_items)
        rej_cogs = sum((it.get("rejection_cogs") or 0) for it in line_items)
        net_sales = sales - rej_mrp
        # Profit = Net Rev − Net COGS − Rejection COGS − Wastage − Commission − Transport
        #        = Sales − Rejection MRP − COGS − Wastage − Commission − Transport
        gross = sales - rej_mrp - cogs - wastage - commission - transport
        gm = (gross / net_sales * 100) if net_sales > 0 else 0
        daywise_sheet.write(daywise_row, 0, date, text_format)
        daywise_sheet.write(daywise_row, 1, qty, number_format)
        daywise_sheet.write(daywise_row, 2, sales, currency_format)
        daywise_sheet.write(daywise_row, 3, rej_mrp, currency_format)
        daywise_sheet.write(daywise_row, 4, net_sales, currency_format)
        daywise_sheet.write(daywise_row, 5, cogs, currency_format)
        daywise_sheet.write(daywise_row, 6, wastage, currency_format)
        daywise_sheet.write(daywise_row, 7, rej_cogs, currency_format)
        daywise_sheet.write(daywise_row, 8, commission, currency_format)
        daywise_sheet.write(daywise_row, 9, transport, currency_format)
        daywise_sheet.write(daywise_row, 10, gross, currency_format)
        daywise_sheet.write(daywise_row, 11, f"{gm:.1f}%", text_format)
        daywise_sheet.write(daywise_row, 12, len(line_items), number_format)
        daywise_row += 1
        daywise_total["qty"] += qty
        daywise_total["sales"] += sales
        daywise_total["rej_mrp"] += rej_mrp
        daywise_total["net_sales"] += net_sales
        daywise_total["cogs"] += cogs
        daywise_total["wastage"] += wastage
        daywise_total["rej_cogs"] += rej_cogs
        daywise_total["commission"] += commission
        daywise_total["transport"] += transport
        daywise_total["gross"] += gross
        daywise_total["lines"] += len(line_items)
    total_gm = (daywise_total["gross"] / daywise_total["net_sales"] * 100) if daywise_total["net_sales"] > 0 else 0
    daywise_sheet.write(daywise_row, 0, "TOTAL", total_format)
    daywise_sheet.write(daywise_row, 1, daywise_total["qty"], total_format)
    daywise_sheet.write(daywise_row, 2, daywise_total["sales"], total_format)
    daywise_sheet.write(daywise_row, 3, daywise_total["rej_mrp"], total_format)
    daywise_sheet.write(daywise_row, 4, daywise_total["net_sales"], total_format)
    daywise_sheet.write(daywise_row, 5, daywise_total["cogs"], total_format)
    daywise_sheet.write(daywise_row, 6, daywise_total["wastage"], total_format)
    daywise_sheet.write(daywise_row, 7, daywise_total["rej_cogs"], total_format)
    daywise_sheet.write(daywise_row, 8, daywise_total["commission"], total_format)
    daywise_sheet.write(daywise_row, 9, daywise_total["transport"], total_format)
    daywise_sheet.write(daywise_row, 10, daywise_total["gross"], total_format)
    daywise_sheet.write(daywise_row, 11, f"{total_gm:.1f}%", total_format)
    daywise_sheet.write(daywise_row, 12, daywise_total["lines"], total_format)

    # Sheet 2: Daily P&L Breakdown with line items
    daily_sheet = workbook.add_worksheet("Daily P&L")
    daily_sheet.set_column('A:A', 12)
    daily_sheet.set_column('B:B', 10)
    daily_sheet.set_column('C:C', 25)
    daily_sheet.set_column('D:D', 20)
    daily_sheet.set_column('E:L', 12)
    
    headers = ["Date", "Type", "Customer", "Product", "Qty", "Sales", "COGS", "Wastage", "Commission", "Gross P/L", "GM%"]
    row = 0
    for col, header in enumerate(headers):
        daily_sheet.write(row, col, header, header_format)
    row += 1
    
    for day in sorted(daily_pnl, key=lambda x: x.get("date", "")):
        date = day.get("date", "")
        line_items = day.get("line_items", [])
        
        for item in line_items:
            customer = item.get("customer", "Unknown")
            customer_type = item.get("customer_type", "")
            product = item.get("product", "Unknown")
            qty = item.get("supplied_qty", 0) or 0
            revenue = item.get("revenue", 0) or 0
            cogs = item.get("cogs", 0) or 0
            wastage = item.get("wastage_value", 0) or 0
            commission = item.get("commission", 0) or 0
            gross = item.get("gross_profit", 0) or 0
            gm = item.get("gross_margin", 0) or 0
            
            row_format = qc_format if customer_type == "QC" else retail_format
            
            daily_sheet.write(row, 0, date, text_format)
            daily_sheet.write(row, 1, customer_type, row_format)
            daily_sheet.write(row, 2, customer, text_format)
            daily_sheet.write(row, 3, product, text_format)
            daily_sheet.write(row, 4, qty, number_format)
            daily_sheet.write(row, 5, revenue, currency_format)
            daily_sheet.write(row, 6, cogs, currency_format)
            daily_sheet.write(row, 7, wastage, currency_format)
            daily_sheet.write(row, 8, commission, currency_format)
            daily_sheet.write(row, 9, gross, currency_format)
            daily_sheet.write(row, 10, f"{gm:.1f}%", text_format)
            row += 1
    
    # Aggregate customer data from line_items for Customer P&L sheet
    customer_totals = {}
    for day in daily_pnl:
        for item in day.get("line_items", []):
            customer = item.get("customer", "Unknown")
            customer_type = item.get("customer_type", "")
            if customer not in customer_totals:
                customer_totals[customer] = {
                    "type": customer_type,
                    "qty": 0, "sales": 0, "cogs": 0, 
                    "wastage": 0, "commission": 0
                }
            customer_totals[customer]["qty"] += item.get("supplied_qty", 0) or 0
            customer_totals[customer]["sales"] += item.get("revenue", 0) or 0
            customer_totals[customer]["cogs"] += item.get("cogs", 0) or 0
            customer_totals[customer]["wastage"] += item.get("wastage_value", 0) or 0
            customer_totals[customer]["commission"] += item.get("commission", 0) or 0
    
    # Sheet 3: Customer-wise P&L
    customer_sheet = workbook.add_worksheet("Customer P&L")
    customer_sheet.set_column('A:A', 30)
    customer_sheet.set_column('B:I', 15)
    
    headers = ["Customer", "Type", "Qty", "Sales", "COGS", "Wastage", "Commission", "Gross P/L", "GM%"]
    row = 0
    for col, header in enumerate(headers):
        customer_sheet.write(row, col, header, header_format)
    row += 1
    
    for customer, data in sorted(customer_totals.items(), key=lambda x: x[1].get("sales", 0), reverse=True):
        gross = data["sales"] - data["cogs"] - data["wastage"] - data["commission"]
        gm = (gross / data["sales"] * 100) if data["sales"] > 0 else 0
        
        customer_sheet.write(row, 0, customer, text_format)
        customer_sheet.write(row, 1, data["type"], text_format)
        customer_sheet.write(row, 2, data["qty"], number_format)
        customer_sheet.write(row, 3, data["sales"], currency_format)
        customer_sheet.write(row, 4, data["cogs"], currency_format)
        customer_sheet.write(row, 5, data["wastage"], currency_format)
        customer_sheet.write(row, 6, data["commission"], currency_format)
        customer_sheet.write(row, 7, gross, currency_format)
        customer_sheet.write(row, 8, f"{gm:.1f}%", text_format)
        row += 1
    
    # Aggregate product data from line_items for Product P&L sheet
    product_totals = {}
    for day in daily_pnl:
        for item in day.get("line_items", []):
            product = item.get("product", "Unknown")
            if product not in product_totals:
                product_totals[product] = {
                    "qty": 0, "sales": 0, "cogs": 0, "wastage": 0
                }
            product_totals[product]["qty"] += item.get("supplied_qty", 0) or 0
            product_totals[product]["sales"] += item.get("revenue", 0) or 0
            product_totals[product]["cogs"] += item.get("cogs", 0) or 0
            product_totals[product]["wastage"] += item.get("wastage_value", 0) or 0
    
    # Sheet 4: Product-wise P&L
    product_sheet = workbook.add_worksheet("Product P&L")
    product_sheet.set_column('A:A', 25)
    product_sheet.set_column('B:H', 15)
    
    headers = ["Product", "Qty Sold", "Sales", "COGS", "Wastage", "Gross P/L", "GM%"]
    row = 0
    for col, header in enumerate(headers):
        product_sheet.write(row, col, header, header_format)
    row += 1
    
    for product, data in sorted(product_totals.items(), key=lambda x: x[1].get("sales", 0), reverse=True):
        gross = data["sales"] - data["cogs"] - data["wastage"]
        gm = (gross / data["sales"] * 100) if data["sales"] > 0 else 0
        
        product_sheet.write(row, 0, product, text_format)
        product_sheet.write(row, 1, data["qty"], number_format)
        product_sheet.write(row, 2, data["sales"], currency_format)
        product_sheet.write(row, 3, data["cogs"], currency_format)
        product_sheet.write(row, 4, data["wastage"], currency_format)
        product_sheet.write(row, 5, gross, currency_format)
        product_sheet.write(row, 6, f"{gm:.1f}%", text_format)
        row += 1
    
    # Sheet: Variable Expenses — every variable_expenses row whose expense
    # `date` falls inside [from_date, to_date], regardless of payment status
    # (accrual view). User ask, Dec 2026.
    varexp_sheet = workbook.add_worksheet("Variable Expenses")
    varexp_sheet.set_column('A:A', 12)
    varexp_sheet.set_column('B:B', 18)
    varexp_sheet.set_column('C:C', 32)
    varexp_sheet.set_column('D:D', 20)
    varexp_sheet.set_column('E:E', 14)
    varexp_sheet.set_column('F:F', 14)
    varexp_sheet.set_column('G:G', 14)
    varexp_sheet.set_column('H:H', 14)
    varexp_sheet.set_column('I:I', 14)
    varexp_sheet.set_column('J:J', 12)
    varexp_headers = [
        "Date", "Category", "Description", "Paid To", "Amount",
        "Payment Status", "Payment Mode", "Paid By", "Paid By Type", "Vertical",
    ]
    for col, header in enumerate(varexp_headers):
        varexp_sheet.write(0, col, header, header_format)
    v_row = 1
    for e in sorted(variable_expenses_rows, key=lambda x: x.get("date", "")):
        amt = float(e.get("amount") or 0)
        varexp_sheet.write(v_row, 0, str(e.get("date", ""))[:10], text_format)
        varexp_sheet.write(v_row, 1, e.get("category", "") or "", text_format)
        varexp_sheet.write(v_row, 2, e.get("description", "") or "", text_format)
        varexp_sheet.write(v_row, 3, e.get("paid_to", "") or "", text_format)
        varexp_sheet.write(v_row, 4, amt, currency_format)
        varexp_sheet.write(v_row, 5, e.get("payment_status", "") or "", text_format)
        varexp_sheet.write(v_row, 6, e.get("payment_mode", "") or "", text_format)
        varexp_sheet.write(v_row, 7, e.get("paid_by", "") or "", text_format)
        varexp_sheet.write(v_row, 8, e.get("paid_by_type", "") or "", text_format)
        varexp_sheet.write(v_row, 9, e.get("vertical", "") or "", text_format)
        v_row += 1
    varexp_sheet.write(v_row, 0, "TOTAL", total_format)
    varexp_sheet.write(v_row, 1, "", total_format)
    varexp_sheet.write(v_row, 2, "", total_format)
    varexp_sheet.write(v_row, 3, "", total_format)
    varexp_sheet.write(v_row, 4, variable_exp_total, total_format)

    # Sheet: Fixed Expenses — every fixed_expenses row for the period.
    fixexp_sheet = workbook.add_worksheet("Fixed Expenses")
    fixexp_sheet.set_column('A:A', 12)
    fixexp_sheet.set_column('B:B', 10)
    fixexp_sheet.set_column('C:C', 18)
    fixexp_sheet.set_column('D:D', 32)
    fixexp_sheet.set_column('E:E', 20)
    fixexp_sheet.set_column('F:F', 14)
    fixexp_sheet.set_column('G:G', 12)
    fixexp_sheet.set_column('H:H', 14)
    fixexp_sheet.set_column('I:I', 14)
    fixexp_headers = [
        "Date", "Month-Year", "Category", "Description", "Vendor",
        "Amount", "Status", "Payment Date", "Payment Mode",
    ]
    for col, header in enumerate(fixexp_headers):
        fixexp_sheet.write(0, col, header, header_format)
    f_row = 1
    for e in sorted(fixed_expenses_rows, key=lambda x: x.get("date", "")):
        amt = float(e.get("amount") or 0)
        my = f"{e.get('month', '')}/{e.get('year', '')}" if e.get("year") else ""
        fixexp_sheet.write(f_row, 0, str(e.get("date", ""))[:10], text_format)
        fixexp_sheet.write(f_row, 1, my, text_format)
        fixexp_sheet.write(f_row, 2, e.get("category", "") or "", text_format)
        fixexp_sheet.write(f_row, 3, e.get("description", "") or "", text_format)
        fixexp_sheet.write(f_row, 4, e.get("vendor", "") or "", text_format)
        fixexp_sheet.write(f_row, 5, amt, currency_format)
        fixexp_sheet.write(f_row, 6, e.get("status", "") or "", text_format)
        fixexp_sheet.write(f_row, 7, str(e.get("payment_date", "") or "")[:10], text_format)
        fixexp_sheet.write(f_row, 8, e.get("payment_mode", "") or "", text_format)
        f_row += 1
    # Append one row per calendar month in the period with that month's
    # payroll total (from /api/payroll/calculate), so Fixed Expenses now
    # reflects the full fixed-cost base, not just the vendor-paid lines.
    for p in monthly_payroll_rows:
        fixexp_sheet.write(f_row, 0, p["month_start"], text_format)
        fixexp_sheet.write(f_row, 1, p["month_year"], text_format)
        fixexp_sheet.write(f_row, 2, "Payroll", text_format)
        fixexp_sheet.write(f_row, 3, f"Monthly Payroll - {p['month_label']}", text_format)
        fixexp_sheet.write(f_row, 4, "Fixed Employees", text_format)
        fixexp_sheet.write(f_row, 5, p["amount"], currency_format)
        fixexp_sheet.write(f_row, 6, "Accrued", text_format)
        fixexp_sheet.write(f_row, 7, "", text_format)
        fixexp_sheet.write(f_row, 8, "", text_format)
        f_row += 1
    fixexp_sheet.write(f_row, 0, "TOTAL", total_format)
    for c in range(1, 5):
        fixexp_sheet.write(f_row, c, "", total_format)
    fixexp_sheet.write(f_row, 5, fixed_exp_total, total_format)

    # Sheet: Labour Cost — attendance-driven. For each labour, show days
    # present in the period, total working hours, OT hours, and the sum of
    # total_payment (already includes OT). A second section lists every
    # attendance day for audit.
    labour_sheet = workbook.add_worksheet("Labour Cost")
    labour_sheet.set_column('A:A', 28)
    labour_sheet.set_column('B:F', 14)
    labour_summary = {}
    for a in labour_attendance_rows:
        name = a.get("labour_name", "Unknown")
        if name not in labour_summary:
            labour_summary[name] = {"days": 0, "hours": 0.0, "ot_hours": 0.0, "cost": 0.0}
        labour_summary[name]["days"] += 1
        labour_summary[name]["hours"] += float(a.get("working_hours") or 0)
        labour_summary[name]["ot_hours"] += float(a.get("overtime_hours") or 0)
        labour_summary[name]["cost"] += float(a.get("total_payment") or 0)
    labour_headers = ["Labour Name", "Days Present", "Working Hours", "OT Hours", "Total Cost"]
    for col, header in enumerate(labour_headers):
        labour_sheet.write(0, col, header, header_format)
    l_row = 1
    for name, d in sorted(labour_summary.items(), key=lambda x: x[1]["cost"], reverse=True):
        labour_sheet.write(l_row, 0, name, text_format)
        labour_sheet.write(l_row, 1, d["days"], number_format)
        labour_sheet.write(l_row, 2, d["hours"], number_format)
        labour_sheet.write(l_row, 3, d["ot_hours"], number_format)
        labour_sheet.write(l_row, 4, d["cost"], currency_format)
        l_row += 1
    labour_sheet.write(l_row, 0, "TOTAL", total_format)
    labour_sheet.write(l_row, 1, sum(d["days"] for d in labour_summary.values()), total_format)
    labour_sheet.write(l_row, 2, sum(d["hours"] for d in labour_summary.values()), total_format)
    labour_sheet.write(l_row, 3, sum(d["ot_hours"] for d in labour_summary.values()), total_format)
    labour_sheet.write(l_row, 4, labour_total, total_format)
    # Per-day attendance audit trail (collapsed below the summary).
    l_row += 2
    labour_sheet.write(l_row, 0, "Attendance detail", header_format)
    for col, header in enumerate(["Labour Name", "Date", "Working Hours", "OT Hours", "Total Cost"]):
        labour_sheet.write(l_row + 1, col, header, header_format)
    l_row += 2
    for a in sorted(labour_attendance_rows, key=lambda x: (x.get("date", ""), x.get("labour_name", ""))):
        labour_sheet.write(l_row, 0, a.get("labour_name", "Unknown"), text_format)
        labour_sheet.write(l_row, 1, str(a.get("date", ""))[:10], text_format)
        labour_sheet.write(l_row, 2, float(a.get("working_hours") or 0), number_format)
        labour_sheet.write(l_row, 3, float(a.get("overtime_hours") or 0), number_format)
        labour_sheet.write(l_row, 4, float(a.get("total_payment") or 0), currency_format)
        l_row += 1

    # Sheet 5: Purchases by Farmer
    purchase_sheet = workbook.add_worksheet("Purchases")
    purchase_sheet.set_column('A:A', 12)
    purchase_sheet.set_column('B:B', 20)
    purchase_sheet.set_column('C:C', 25)
    purchase_sheet.set_column('D:G', 12)
    
    headers = ["Date", "Farmer", "Product", "Qty", "Unit", "Rate", "Total"]
    row = 0
    for col, header in enumerate(headers):
        purchase_sheet.write(row, col, header, header_format)
    row += 1
    
    for proc in sorted(date_procurements, key=lambda x: x.get("date", "")):
        farmer = proc.get("farmer_name", "Unknown")
        proc_date = str(proc.get("date", ""))[:10]
        
        for item in proc.get("products", []):
            purchase_sheet.write(row, 0, proc_date, text_format)
            purchase_sheet.write(row, 1, farmer, text_format)
            purchase_sheet.write(row, 2, item.get("product_name", ""), text_format)
            purchase_sheet.write(row, 3, item.get("quantity", 0) or 0, number_format)
            purchase_sheet.write(row, 4, item.get("unit", "Kg"), text_format)
            purchase_sheet.write(row, 5, item.get("rate", 0) or 0, currency_format)
            purchase_sheet.write(row, 6, item.get("total", 0) or 0, currency_format)
            row += 1
    
    # Sheet 6: Purchase Summary by Farmer
    farmer_sheet = workbook.add_worksheet("Farmer Summary")
    farmer_sheet.set_column('A:A', 25)
    farmer_sheet.set_column('B:C', 15)
    
    headers = ["Farmer", "Total Qty", "Total Amount"]
    row = 0
    for col, header in enumerate(headers):
        farmer_sheet.write(row, col, header, header_format)
    row += 1
    
    for farmer in purchase_by_farmer:
        farmer_sheet.write(row, 0, farmer.get("farmer", ""), text_format)
        farmer_sheet.write(row, 1, farmer.get("qty", 0), number_format)
        farmer_sheet.write(row, 2, farmer.get("amount", 0), currency_format)
        row += 1
    
    await asyncio.get_running_loop().run_in_executor(None, workbook.close)
    output.seek(0)
    
    filename = f"PnL_Report_{from_date}_to_{to_date}.xlsx"
    
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# ============================================================================

@router.get("/stock-status")
async def get_all_stock_status(
    from_date: str = None,
    to_date: str = None,
    limit: int = None,
    current_user: dict = Depends(get_current_user)
):
    """Get all stock status records for sync purposes.
    
    Args:
        from_date: Start date filter (YYYY-MM-DD). Defaults to 6 months ago.
        to_date: End date filter (YYYY-MM-DD). Defaults to today.
        limit: Max records to return. If None, returns all matching records.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    try:
        query = {}
        
        # Default to last 6 months if no dates provided
        if not from_date:
            from_date = (datetime.now(timezone.utc) - timedelta(days=180)).strftime('%Y-%m-%d')
        if not to_date:
            to_date = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        
        query["date"] = {"$gte": from_date, "$lte": to_date}
        
        logger.info(f"Fetching stock status from {from_date} to {to_date}, limit={limit}")
        
        # Use limit if provided, otherwise fetch all (None means no limit)
        cursor = db.daily_stock_status.find(query, {"_id": 0}).sort("date", 1)
        stock_status = await cursor.to_list(length=limit)
        
        logger.info(f"Found {len(stock_status)} stock status records")
        
        return stock_status
    except Exception as e:
        logger.error(f"Error in get_all_stock_status: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to fetch stock status: {str(e)}")

@router.get("/stock-status/today")
async def get_today_stock_status(current_user: dict = Depends(get_current_user)):
    """Get today's stock status for all products with opening qty, purchases, dispatches"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    try:
        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        logger.info(f"Fetching today's stock status for date: {today}")
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%d')
        
        # Get all products - include is_combo and components for BOM detection
        products = await db.products.find({}, {"_id": 0, "id": 1, "name": 1, "unit": 1, "price_per_kg": 1, "cost_alias_product_id": 1, "is_combo": 1, "components": 1}).to_list(1000)
        # Build product lookup by name for combo detection
        product_by_name_lookup = {p.get("name", "").lower().strip(): p for p in products if p.get("name")}
    
        # Get yesterday's closing stock (for opening)
        yesterday_status = await db.daily_stock_status.find(
            {"date": yesterday, "status": "closed"},
            {"_id": 0}
        ).to_list(None)
        yesterday_map = {s["product_id"]: s for s in yesterday_status}
        
        # Get today's existing status
        today_status = await db.daily_stock_status.find(
            {"date": today},
            {"_id": 0}
        ).to_list(None)
        today_map = {s["product_id"]: s for s in today_status}
        
        # Get today's procurements (purchases from farmers)
        procurements = await db.procurements.find({
            "date": {"$regex": f"^{today}"}
        }, {"_id": 0}).to_list(None)
        
        # Calculate purchases by product
        purchases_by_product = {}
        for proc in procurements:
            for item in proc.get("products", []):
                product_id = item.get("product_id")
                qty = item.get("quantity", 0)
                unit = item.get("unit", "Kg")
                unit_size = item.get("unit_size", "")
                rate = item.get("rate", 0)
                total_value = item.get("total", qty * rate)
                
                unit_lower = unit.lower().strip()
                if unit_lower in ["bunch", "piece", "pack", "packet", "box", "crate", "dozen", "pcs"]:
                    weight_gm = None
                    if unit_size:
                        try:
                            weight_gm = float(unit_size)
                        except (ValueError, TypeError):
                            pass
                    if not weight_gm:
                        defaults = {'packet': 200, 'pack': 200, 'bunch': 250, 'piece': 100, 'pcs': 100}
                        weight_gm = defaults.get(unit_lower)
                    if weight_gm:
                        qty_kg = (qty * weight_gm) / 1000
                    else:
                        qty_kg = qty
                else:
                    qty_kg = qty
                
                if product_id not in purchases_by_product:
                    purchases_by_product[product_id] = {"qty": 0, "value": 0}
                purchases_by_product[product_id]["qty"] += qty_kg
                purchases_by_product[product_id]["value"] += total_value
        
        # Get today's dispatches - optimized queries
        qc_dispatches = await db.qc_dispatches.find({
            "dispatch_date": {"$regex": f"^{today}"}
        }, {"_id": 0, "items": 1}).to_list(200)
        
        retailer_dispatches = await db.retailer_dispatches.find({
            "dispatch_date": {"$regex": f"^{today}"}
        }, {"_id": 0, "items": 1}).to_list(200)
        
        # Get packaging weights
        packaging_variants = await db.qc_packaging.find({}, {"_id": 0}).to_list(100)
        packaging_map = {}
        for p in packaging_variants:
            name = p['name']
            name_lower = name.lower().strip()
            weight = p.get('weight_gm') or extract_weight_from_packaging_name(name)
            if weight > 0:
                packaging_map[name_lower] = weight
                if 'packet' in name_lower:
                    packaging_map[name_lower.replace('packet', '').strip()] = weight
                number_match = re.search(r'^(\d+)\s*(gm|g)?', name_lower)
                if number_match:
                    packaging_map[number_match.group(1)] = weight
        
        # Build cost_alias mapping
        cost_alias_id_map = {}
        for product in products:
            alias_id = product.get("cost_alias_product_id")
            if alias_id:
                cost_alias_id_map[product["id"]] = alias_id
        
        # Get historical prices - OPTIMIZED: only last 7 days
        seven_days_ago = (datetime.now(timezone.utc) - timedelta(days=7)).strftime('%Y-%m-%d')
        historical_prices = await db.daily_stock_status.find(
            {"avg_price": {"$gt": 0}, "date": {"$gte": seven_days_ago}},
            {"_id": 0, "product_id": 1, "date": 1, "avg_price": 1}
        ).sort("date", -1).to_list(None)
        
        product_historical_price = {}
        for h in historical_prices:
            pid = h.get("product_id")
            if pid and pid not in product_historical_price:
                product_historical_price[pid] = h.get("avg_price", 0)
        
        # Calculate dispatches by product (excluding combo products themselves)
        dispatches_by_product = {}
        all_dispatch_items = []  # Collect all dispatch items for combo processing
        
        for dispatch in qc_dispatches + retailer_dispatches:
            for item in dispatch.get("items", []):
                product_id = item.get("product_id")
                product_name = item.get("product_name", "")
                target_product_id = cost_alias_id_map.get(product_id, product_id)
                supplied_qty = item.get("supplied_qty", 0)
                packaging_name = (item.get("packaging_name") or item.get("variant_name") or "").lower().strip()
                
                # Collect for combo processing
                all_dispatch_items.append(item)
                
                # Skip combo products from direct dispatch counting (they don't have stock status)
                # Check database BOM first, then fall back to legacy name detection
                db_product = product_by_name_lookup.get(product_name.lower().strip())
                if (db_product and is_combo_product_db(db_product)) or is_combo_product(product_name):
                    continue
                
                weight_gm = packaging_map.get(packaging_name)
                if not weight_gm:
                    weight_gm = extract_weight_from_packaging_name(packaging_name)
                if not weight_gm:
                    weight_gm = 1000
                
                qty_kg = (supplied_qty * weight_gm) / 1000
                rate = item.get("rate") or 0
                value = supplied_qty * rate
                
                if target_product_id not in dispatches_by_product:
                    dispatches_by_product[target_product_id] = {"qty": 0, "value": 0}
                dispatches_by_product[target_product_id]["qty"] += qty_kg
                dispatches_by_product[target_product_id]["value"] += value
        
        # Add combo ingredient dispatches to their respective base products
        dispatches_by_product = add_combo_ingredient_dispatches(
            dispatches_by_product, all_dispatch_items, products, packaging_map
        )
        
        # Build stock status for each product (excluding combo products)
        result = []
        for product in products:
            product_id = product["id"]
            product_name = product["name"]
            
            # Skip combo products from stock status - they shouldn't be tracked
            # Check database is_combo flag first, then fall back to legacy name detection
            if is_combo_product_db(product) or is_combo_product(product_name):
                continue
            
            purchase_data = purchases_by_product.get(product_id, {"qty": 0, "value": 0})
            dispatch_data = dispatches_by_product.get(product_id, {"qty": 0, "value": 0})
            
            if product_id in today_map:
                status = today_map[product_id]
                
                if status.get("status") == "open":
                    opening_qty = status.get("opening_qty", 0) or 0
                    opening_price = status.get("opening_price", 0) or 0
                    
                    total_qty = opening_qty + purchase_data["qty"]
                    if total_qty > 0:
                        opening_value = opening_qty * opening_price
                        avg_price = (opening_value + purchase_data["value"]) / total_qty
                    else:
                        avg_price = opening_price or (purchase_data["value"] / purchase_data["qty"] if purchase_data["qty"] > 0 else 0)
                    
                    if avg_price == 0:
                        avg_price = product_historical_price.get(product_id, 0)
                    
                    update_data = {
                        "purchase_qty": round(purchase_data["qty"], 2),
                        "purchase_value": round(purchase_data["value"], 2),
                        "dispatch_qty": round(dispatch_data["qty"], 2),
                        "dispatch_value": round(dispatch_data["value"], 2),
                        "avg_price": round(avg_price, 2)
                    }
                    
                    await db.daily_stock_status.update_one(
                        {"id": status["id"]},
                        {"$set": update_data}
                    )
                    status.update(update_data)
            else:
                # Opening uses the most recent earlier CLOSED record (user
                # ask Feb 2026) so skipping a day's close doesn't reset
                # stock to zero on the next open day.
                prev_qty, prev_price = await resolve_opening_stock(product_id, today)
                if prev_qty > 0 or prev_price > 0:
                    opening_qty = prev_qty
                    opening_price = prev_price
                else:
                    opening_qty = 0
                    opening_price = product.get("price_per_kg", 0) or 0
                
                total_qty = opening_qty + purchase_data["qty"]
                if total_qty > 0:
                    opening_value = opening_qty * opening_price
                    avg_price = (opening_value + purchase_data["value"]) / total_qty
                else:
                    avg_price = opening_price or (purchase_data["value"] / purchase_data["qty"] if purchase_data["qty"] > 0 else 0)
                
                if avg_price == 0:
                    avg_price = product_historical_price.get(product_id, 0)
                
                status = {
                    "id": str(uuid.uuid4()),
                    "date": today,
                    "product_id": product_id,
                    "product_name": product_name,
                    "product_unit": product.get("unit", "Kg"),
                    "opening_qty": round(opening_qty, 2),
                    "opening_price": round(opening_price, 2),
                    "purchase_qty": round(purchase_data["qty"], 2),
                    "purchase_value": round(purchase_data["value"], 2),
                    "dispatch_qty": round(dispatch_data["qty"], 2),
                    "dispatch_value": round(dispatch_data["value"], 2),
                    "closing_qty": None,
                    "wastage_qty": 0,
                    "wastage_value": 0,
                    "wastage_percent": 0,
                    "avg_price": round(avg_price, 2),
                    "status": "open"
                }
                
                await db.daily_stock_status.insert_one(status.copy())
            
            if "_id" in status:
                del status["_id"]
            result.append(status)
        
        logger.info(f"Successfully fetched {len(result)} stock status records for today")
        return result
    except Exception as e:
        logger.error(f"Error in get_today_stock_status: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to load stock status: {str(e)}")

@router.post("/stock-status/close")
async def close_stock_status(entries: StockClosingBulkEntry, date: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    """Staff enters closing quantities for products. Accepts optional date parameter for historical closes.
    VALIDATION: All products with opening stock OR purchases MUST have closing values - no partial closes allowed."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    target_date = date if date else datetime.now(timezone.utc).strftime('%Y-%m-%d')
    yesterday = (datetime.strptime(target_date, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')
    
    # Get all products
    all_products = await db.products.find({}, {"_id": 0}).to_list(1000)
    product_map = {p["id"]: p for p in all_products}
    # Build product lookup by name for combo detection
    product_by_name_map = {p.get("name", "").lower().strip(): p for p in all_products if p.get("name")}
    
    # Get packaging weights from QC packaging table
    packaging_variants = await db.qc_packaging.find({}, {"_id": 0}).to_list(100)
    packaging_map = {}
    for p in packaging_variants:
        name = p['name']
        name_lower = name.lower().strip()
        weight = p.get('weight_gm') or extract_weight_from_packaging_name(name)
        if weight > 0:
            packaging_map[name_lower] = weight
    
    # Build cost_alias mapping
    cost_alias_id_map = {}
    for product in all_products:
        alias_id = product.get("cost_alias_product_id")
        if alias_id:
            cost_alias_id_map[product["id"]] = alias_id
    
    # Get yesterday's closing (for opening stock)
    yesterday_status = await db.daily_stock_status.find(
        {"date": yesterday, "status": "closed"},
        {"_id": 0}
    ).to_list(None)
    yesterday_map = {s["product_id"]: s for s in yesterday_status}
    
    # Get existing status for target date
    existing_status = await db.daily_stock_status.find(
        {"date": target_date},
        {"_id": 0}
    ).to_list(None)
    existing_map = {s["product_id"]: s for s in existing_status}
    
    # Get procurements for target date (filter at DB level)
    procurements = await db.procurements.find(
        {"date": {"$regex": f"^{target_date}"}}, 
        {"_id": 0}
    ).to_list(None)
    purchases_by_product = {}
    for proc in procurements:
        for item in proc.get("products", []):
            product_id = item.get("product_id")
            qty = item.get("quantity", 0)
            unit = item.get("unit", "Kg")
            unit_size = item.get("unit_size", "")
            
            # Convert to Kg for Packet, Bunch, Piece, Box etc.
            unit_lower = unit.lower().strip()
            if unit_lower in ["bunch", "piece", "pack", "packet", "box", "crate", "dozen", "pcs"]:
                weight_gm = None
                if unit_size:
                    try:
                        weight_gm = float(unit_size)
                    except (ValueError, TypeError):
                        pass
                if not weight_gm:
                    defaults = {'packet': 200, 'pack': 200, 'bunch': 250, 'piece': 100, 'pcs': 100}
                    weight_gm = defaults.get(unit_lower)
                if weight_gm:
                    qty_kg = (qty * weight_gm) / 1000
                else:
                    qty_kg = qty
            else:
                qty_kg = qty
            
            purchases_by_product[product_id] = purchases_by_product.get(product_id, 0) + qty_kg
    
    # Get dispatches for target date and calculate dispatch_qty INCLUDING combo ingredient decomposition
    qc_dispatches = await db.qc_dispatches.find({
        "dispatch_date": {"$regex": f"^{target_date}"}
    }, {"_id": 0}).to_list(None)
    retailer_dispatches = await db.retailer_dispatches.find({
        "dispatch_date": {"$regex": f"^{target_date}"}
    }, {"_id": 0}).to_list(None)
    
    # Calculate dispatches with combo ingredient decomposition
    dispatches_by_product = {}
    all_dispatch_items = []
    
    for dispatch in qc_dispatches + retailer_dispatches:
        for item in dispatch.get("items", []):
            product_id = item.get("product_id")
            product_name = item.get("product_name", "")
            target_product_id = cost_alias_id_map.get(product_id, product_id)
            supplied_qty = item.get("supplied_qty", 0)
            packaging_name = (item.get("packaging_name") or item.get("variant_name") or "").lower().strip()
            
            # Collect for combo processing
            all_dispatch_items.append(item)
            
            # Skip combo products from direct dispatch counting (they don't have base stock)
            # Check database BOM first, then fall back to legacy name detection
            db_product_close = product_by_name_map.get(product_name.lower().strip())
            if (db_product_close and is_combo_product_db(db_product_close)) or is_combo_product(product_name):
                continue
            
            weight_gm = packaging_map.get(packaging_name)
            if not weight_gm:
                weight_gm = extract_weight_from_packaging_name(packaging_name)
            if not weight_gm:
                weight_gm = 1000
            
            qty_kg = (supplied_qty * weight_gm) / 1000
            
            if target_product_id not in dispatches_by_product:
                dispatches_by_product[target_product_id] = 0
            dispatches_by_product[target_product_id] += qty_kg
    
    # Add combo ingredient dispatches to their respective base products
    dispatches_by_product = add_combo_ingredient_dispatches(
        dispatches_by_product, all_dispatch_items, all_products, packaging_map
    )
    
    # ===== SAFEGUARD: Check for zero dispatches (likely means dispatch data hasn't been entered) =====
    total_dispatch_qty = sum(
        (d.get("qty", 0) if isinstance(d, dict) else d) 
        for d in dispatches_by_product.values()
    )
    total_qc_dispatch_count = len(qc_dispatches)
    total_retailer_dispatch_count = len(retailer_dispatches)
    
    # Check if force_close flag is set (allows closing despite warnings)
    force_close = entries.force_close if entries.force_close else False
    
    # Collect zero-dispatch warnings instead of blocking. The frontend
    # confirms with the user and retries the same payload with
    # force_close=true. Previously this was a 400 that stopped the save
    # entirely; user ask Feb 2026: show a warning, let the user confirm.
    pending_qc_indents = 0
    pending_retailer_indents = 0
    zero_dispatch_warning = None
    if total_dispatch_qty == 0:
        pending_qc_indents = await db.qc_indents.count_documents({
            "indent_date": {"$regex": f"^{target_date}"},
            "status": {"$nin": ["dispatched", "cancelled"]}
        })
        pending_retailer_indents = await db.retailer_indents.count_documents({
            "indent_date": {"$regex": f"^{target_date}"},
            "status": {"$nin": ["dispatched", "cancelled"]}
        })
        warning_details = []
        if pending_qc_indents > 0:
            warning_details.append(f"{pending_qc_indents} pending QC indents")
        if pending_retailer_indents > 0:
            warning_details.append(f"{pending_retailer_indents} pending retailer indents")
        if warning_details or (total_qc_dispatch_count == 0 and total_retailer_dispatch_count == 0):
            warning_msg = f"Zero dispatch quantity detected for {target_date}. "
            if warning_details:
                warning_msg += f"Found: {', '.join(warning_details)}. "
            warning_msg += "This usually means dispatch data hasn't been entered yet."
            zero_dispatch_warning = {
                "warning": "zero_dispatches",
                "message": warning_msg,
                "qc_dispatches": total_qc_dispatch_count,
                "retailer_dispatches": total_retailer_dispatch_count,
                "pending_qc_indents": pending_qc_indents,
                "pending_retailer_indents": pending_retailer_indents,
                "confirm_hint": "To proceed, confirm and resend with force_close=true.",
            }
            if not force_close:
                # Still return 400 so the client knows to prompt, but with
                # the warning payload the UI already understands.
                raise HTTPException(status_code=400, detail=zero_dispatch_warning)
    
    # Build list of all products that REQUIRE closing (opening > 0 OR purchase > 0 OR dispatch > 0, and not already closed)
    products_requiring_closing = []
    
    for product in all_products:
        product_id = product["id"]
        product_name = product.get("name", "")
        
        # Skip combo products - they don't have stock status
        if is_combo_product(product_name):
            continue
        
        existing = existing_map.get(product_id, {})
        
        # Skip if already closed
        if existing.get("status") == "closed":
            continue
        
        opening_qty = existing.get("opening_qty", 0)
        if opening_qty == 0:
            # Determining "which products require a closing today" stays
            # scoped to YESTERDAY so backfilled historical records don't
            # suddenly force every product to be closed. The ACTUAL
            # opening-qty value used when writing the record still uses
            # the wider resolve_opening_stock lookup (below).
            opening_qty = yesterday_map.get(product_id, {}).get("closing_qty", 0)
        
        purchase_qty = purchases_by_product.get(product_id, 0)
        
        # Get dispatch_qty from freshly calculated dispatches (includes combo ingredients)
        dispatch_qty = dispatches_by_product.get(product_id, 0)
        if isinstance(dispatch_qty, dict):
            dispatch_qty = dispatch_qty.get("qty", 0)
        
        # If has opening OR purchase OR dispatch activity, it requires closing
        if opening_qty > 0 or purchase_qty > 0 or dispatch_qty > 0:
            products_requiring_closing.append({
                "product_id": product_id,
                "product_name": product.get("name", "Unknown")
            })
    
    # Validate: All required products must be in the entries
    submitted_product_ids = {e.product_id for e in entries.entries}
    required_product_ids = {p["product_id"] for p in products_requiring_closing}
    
    missing_products = required_product_ids - submitted_product_ids
    if missing_products:
        missing_names = [p["product_name"] for p in products_requiring_closing if p["product_id"] in missing_products]
        raise HTTPException(
            status_code=400, 
            detail=f"Cannot save! Missing closing values for: {', '.join(missing_names)}"
        )
    
    # ===== CLOSING QTY VALIDATION =====
    # Validate closing_qty against available stock (opening + purchase)
    # Flag suspicious entries where closing > available by more than 10%
    closing_warnings = []
    
    updated = []
    
    for entry in entries.entries:
        # Get status for this product on the target date
        status = await db.daily_stock_status.find_one(
            {"date": target_date, "product_id": entry.product_id},
            {"_id": 0}
        )
        
        if not status:
            # Create a new record if it doesn't exist
            product = await db.products.find_one({"id": entry.product_id}, {"_id": 0})
            if not product:
                continue
            
            # Opening uses the most-recent-earlier-closed record (user ask
            # Feb 2026). Carries that record's avg_price as opening_price.
            prev_qty, prev_price = await resolve_opening_stock(entry.product_id, target_date)
            
            # Get price from COGS table for the target date (or yesterday if not available)
            product_name = product.get("name", "")
            cogs_record = await db.daily_cogs.find_one(
                {"product_name": product_name, "date": target_date},
                {"_id": 0, "daily_cogs": 1}
            )
            if not cogs_record:
                # Try yesterday's COGS
                cogs_record = await db.daily_cogs.find_one(
                    {"product_name": product_name, "date": yesterday},
                    {"_id": 0, "daily_cogs": 1}
                )
            
            avg_price_from_cogs = cogs_record.get("daily_cogs", 0) if cogs_record else 0
            # Fallback to the most-recent-earlier-closed record's avg_price
            if not avg_price_from_cogs:
                avg_price_from_cogs = prev_price
            
            status = {
                "product_id": entry.product_id,
                "product_name": product_name,
                "date": target_date,
                "opening_qty": prev_qty,
                "opening_price": prev_price,
                "purchase_qty": 0,
                "dispatch_qty": 0,
                "avg_price": avg_price_from_cogs,
                "status": "open"
            }
        
        closing_qty = entry.closing_qty
        opening_qty = status.get("opening_qty", 0)
        # Use FRESH procurement data instead of stored value to prevent corruption from duplicate API calls
        purchase_qty = round(purchases_by_product.get(entry.product_id, 0), 2)
        
        # Use freshly calculated dispatch_qty (includes combo ingredients)
        dispatch_qty = dispatches_by_product.get(entry.product_id, 0)
        if isinstance(dispatch_qty, dict):
            dispatch_qty = dispatch_qty.get("qty", 0)
        dispatch_qty = round(dispatch_qty, 2)
        
        # ===== CLOSING QTY VALIDATION =====
        # Check if closing_qty exceeds available stock (opening + purchase)
        available_stock = opening_qty + purchase_qty
        product_name = status.get("product_name", "Unknown")
        
        if closing_qty > available_stock:
            # Calculate difference percentage
            if available_stock > 0:
                diff_pct = ((closing_qty - available_stock) / available_stock) * 100
            else:
                diff_pct = 100 if closing_qty > 0 else 0
            
            # Flag if difference > 10%
            if diff_pct > 10:
                closing_warnings.append(
                    f"{product_name}: closing {closing_qty:.2f} Kg exceeds available {available_stock:.2f} Kg (opening {opening_qty:.2f} + purchase {purchase_qty:.2f}) — please verify"
                )
                logger.warning(f"[CLOSING_VALIDATION] {product_name}: closing={closing_qty}, available={available_stock}, diff={diff_pct:.1f}%")
        
        avg_price = status.get("avg_price", 0)
        
        # If no purchase today (avg_price = 0), get the most recent purchase price for this product
        if avg_price == 0:
            # Look for the most recent stock status with a non-zero avg_price
            recent_status = await db.daily_stock_status.find_one(
                {
                    "product_id": entry.product_id,
                    "date": {"$lt": target_date},
                    "avg_price": {"$gt": 0}
                },
                {"_id": 0},
                sort=[("date", -1)]
            )
            if recent_status:
                avg_price = recent_status.get("avg_price", 0)
            else:
                # Fallback: check procurements directly
                recent_proc = await db.procurements.find(
                    {},
                    {"_id": 0}
                ).sort("date", -1).to_list(100)
                
                for proc in recent_proc:
                    for prod in proc.get("products", []):
                        if prod.get("product_id") == entry.product_id or prod.get("product_name") == status.get("product_name"):
                            if prod.get("quantity", 0) > 0:
                                avg_price = prod.get("rate_per_kg", 0) or (prod.get("total_value", 0) / prod.get("quantity", 1))
                                break
                    if avg_price > 0:
                        break
        
        # Calculate wastage: Opening + Purchase - Dispatch - Closing
        total_available = opening_qty + purchase_qty - dispatch_qty
        wastage_qty = max(0, total_available - closing_qty)
        wastage_value = wastage_qty * avg_price
        
        # Calculate wastage percentage
        total_input = opening_qty + purchase_qty
        wastage_percent = (wastage_qty / total_input * 100) if total_input > 0 else 0
        
        # Update status - include purchase_qty to ensure correct value is stored (prevents corruption from duplicate API calls)
        update_data = {
            "purchase_qty": purchase_qty,  # Store the fresh calculated value
            "dispatch_qty": round(dispatch_qty, 2),  # Store dispatch_qty (includes combo decomposition)
            "closing_qty": round(closing_qty, 2),
            "wastage_qty": round(wastage_qty, 2),
            "wastage_value": round(wastage_value, 2),
            "wastage_percent": round(wastage_percent, 2),
            "status": "closed",
            "closed_at": datetime.now(timezone.utc).isoformat()
        }
        
        await db.daily_stock_status.update_one(
            {"date": target_date, "product_id": entry.product_id},
            {"$set": {**status, **update_data}},
            upsert=True
        )

        # Cascade the fresh closing qty onto the NEXT day's record
        # (user ask Feb 2026). If the next day is ALREADY closed, this
        # recomputes its wastage using the same formula the row-edit
        # endpoint uses. Non-fatal — a cascade failure never rolls back
        # the close.
        try:
            await recompute_next_day_wastage_after_close(
                product_id=entry.product_id,
                closed_date=target_date,
                new_closing_qty=closing_qty,
            )
        except Exception as e:
            logger.warning(f"[STOCK_CLOSE] next-day cascade failed for {entry.product_id}: {e}")
    
    # SELF-HEALING: Trigger daily COGS recompute from this closed date forward
    try:
        from routes.daily_cogs import trigger_cogs_recompute_from_date
        import asyncio
        asyncio.create_task(trigger_cogs_recompute_from_date(db, target_date))
        logger.info(f"[STOCK_CLOSE] Triggered COGS recompute from {target_date}")
    except Exception as e:
        logger.warning(f"[STOCK_CLOSE] Could not trigger COGS recompute: {e}")
    
    # Return response with any validation warnings
    response = {"message": f"Closed {len(entries.entries)} products for {target_date}"}
    if closing_warnings:
        response["warnings"] = closing_warnings
        logger.warning(f"[STOCK_CLOSE] {len(closing_warnings)} closing qty warnings for {target_date}")
    if zero_dispatch_warning and force_close:
        # Surface the warning we honoured so the client can record the
        # force-close reason in its own UI toast / log.
        response["zero_dispatch_warning"] = zero_dispatch_warning
    
    return response


@router.post("/stock-status/backfill-openings")
async def backfill_stock_openings(
    start_date: str,
    end_date: str,
    dry_run: bool = True,
    current_user: dict = Depends(get_current_user),
):
    """Admin-only. Walks every day in `[start_date, end_date]` and fills
    missing openings for days that were left unclosed. For each product
    on each day:

      * find the most recent EARLIER closed record;
      * if that record's closing_qty > the day's current opening_qty,
        rewrite the opening (and carry avg_price into opening_price);
      * if the day itself is already closed, recompute its wastage with
        the new opening;
      * then cascade the day's (new or existing) closing_qty into the
        NEXT day's opening/wastage the same way close/row-edit do.

    `dry_run=True` (default) returns the full plan without writing.
    Never overwrites a day's `closing_qty` once it's set.

    User ask, Feb 2026.
    """
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")

    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="start_date and end_date must be YYYY-MM-DD")
    if end_dt < start_dt:
        raise HTTPException(status_code=400, detail="end_date must be >= start_date")

    # Cap the span so a 30-year scan doesn't deadlock the API.
    if (end_dt - start_dt).days > 365 * 2:
        raise HTTPException(status_code=400, detail="Range too large (max 2 years)")

    plan: list[dict] = []
    writes_applied = 0

    cursor_dt = start_dt
    while cursor_dt <= end_dt:
        day_str = cursor_dt.strftime("%Y-%m-%d")
        records = await db.daily_stock_status.find(
            {"date": day_str},
            {"_id": 0},
        ).to_list(5000)

        for rec in records:
            product_id = rec.get("product_id") or ""
            if not product_id:
                continue

            prev_qty, prev_price = await resolve_opening_stock(product_id, day_str)
            cur_opening = float(rec.get("opening_qty") or 0)

            # Case A: opening_qty is behind the most-recent earlier close.
            needs_open_rewrite = (
                prev_qty > 0
                and prev_qty > cur_opening + 1e-6
            )

            update: dict = {}
            if needs_open_rewrite:
                update["opening_qty"] = round(prev_qty, 2)
                update["opening_price"] = round(prev_price, 2)
                # If the day is closed, recompute its wastage with the new opening.
                if (rec.get("status") or "").lower() == "closed":
                    new_opening = prev_qty
                    purchase = float(rec.get("purchase_qty") or 0)
                    dispatch = float(rec.get("dispatch_qty") or 0)
                    closing = float(rec.get("closing_qty") or 0)
                    avg_price = float(rec.get("avg_price") or prev_price or 0)
                    new_wastage_qty = max(0, new_opening + purchase - dispatch - closing)
                    total_input = new_opening + purchase
                    new_wastage_pct = (new_wastage_qty / total_input * 100) if total_input > 0 else 0
                    update["wastage_qty"] = round(new_wastage_qty, 2)
                    update["wastage_value"] = round(new_wastage_qty * avg_price, 2)
                    update["wastage_percent"] = round(new_wastage_pct, 2)

            if update:
                plan.append({
                    "date": day_str,
                    "product_id": product_id,
                    "product_name": rec.get("product_name"),
                    "current_opening_qty": cur_opening,
                    "new_opening_qty": update.get("opening_qty"),
                    "status": rec.get("status"),
                    "recomputed_wastage": "wastage_qty" in update,
                })
                if not dry_run:
                    await db.daily_stock_status.update_one(
                        {"id": rec.get("id")},
                        {"$set": update},
                    )
                    writes_applied += 1
                    # Cascade the (possibly unchanged) closing_qty onto the
                    # next day so chains of skipped days are healed in one
                    # pass. Only fires for CLOSED days — open days have
                    # nothing to cascade.
                    if (rec.get("status") or "").lower() == "closed":
                        try:
                            await recompute_next_day_wastage_after_close(
                                product_id=product_id,
                                closed_date=day_str,
                                new_closing_qty=float(rec.get("closing_qty") or 0),
                            )
                        except Exception as e:
                            logger.warning(f"[BACKFILL] next-day cascade failed for {product_id} on {day_str}: {e}")

        cursor_dt += timedelta(days=1)

    return {
        "dry_run": dry_run,
        "start_date": start_date,
        "end_date": end_date,
        "planned_updates": len(plan),
        "writes_applied": writes_applied,
        "plan": plan,
    }


@router.post("/stock-status/recalculate-dispatches")
async def recalculate_stock_dispatches(
    date: str,
    current_user: dict = Depends(get_current_user)
):
    """
    Recalculate dispatch quantities for ALL stock status entries on a specific date.
    This fixes closed entries that have incorrect dispatch values.
    Includes combo ingredient decomposition to base products.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can recalculate dispatches")
    
    # Use the reusable helper function
    result = await recalculate_dispatches_for_date(date)
    return result



async def recompute_purchase_wastage_and_chain(
    db_ref,
    date: str,
    product_ids: list = None
) -> dict:
    """
    Real-time recompute of daily_stock_status for `date` and forward-chain opening/wastage
    to all subsequent dates for the affected products.

    Steps per product:
    1. Recompute purchase_qty/value on `date` from LIVE procurements
       (any deleted procurement is naturally excluded).
    2. Recompute avg_price = purchase_value / purchase_qty (fallback to existing).
    3. Recompute wastage_qty = max(0, opening + purchase - dispatch - closing) if closed.
    4. Forward-chain: for every subsequent date with a stock row for that product,
       set opening_qty = previous day's closing_qty and recompute wastage_qty/value.

    Does NOT modify closing_qty (that is user-entered physical count).

    Args:
        db_ref: motor db instance.
        date: target date "YYYY-MM-DD".
        product_ids: optional list of product ids to scope work.
                     If None, all products with a stock row on `date` OR a
                     procurement on `date` are processed.

    Returns:
        {"updated_dates": [...], "products_touched": [...]}
    """
    # (1) Sum live procurements on `date` per product (kg-converted)
    procurements = await db_ref.procurements.find({
        "date": {"$regex": f"^{date}"}
    }, {"_id": 0}).to_list(1000)

    procurement_by_product = {}
    for proc in procurements:
        for item in proc.get("products", []):
            pid = item.get("product_id")
            if not pid:
                continue
            qty = float(item.get("quantity", 0) or 0)
            unit = str(item.get("unit", "Kg") or "Kg")
            unit_size = item.get("unit_size", "")
            qty_kg = qty
            if unit.lower() in ["bunch", "packet", "piece", "box", "crate", "dozen", "pack", "pcs"] and unit_size:
                try:
                    qty_kg = (qty * float(unit_size)) / 1000
                except Exception:
                    pass
            total_value = float(item.get("total", 0) or 0)
            if pid not in procurement_by_product:
                procurement_by_product[pid] = {"qty_kg": 0.0, "value": 0.0}
            procurement_by_product[pid]["qty_kg"] += qty_kg
            procurement_by_product[pid]["value"] += total_value

    # (2) Determine products to process
    if product_ids is None:
        target_ids = set(procurement_by_product.keys())
        stock_rows_today = await db_ref.daily_stock_status.find(
            {"date": date}, {"_id": 0, "product_id": 1}
        ).to_list(1000)
        target_ids.update(r.get("product_id") for r in stock_rows_today if r.get("product_id"))
        product_ids = list(target_ids)

    updated_dates = set()
    products_touched = []

    for pid in product_ids:
        proc_data = procurement_by_product.get(pid, {"qty_kg": 0.0, "value": 0.0})
        new_purchase_qty = round(proc_data["qty_kg"], 2)
        new_purchase_value = round(proc_data["value"], 2)

        row = await db_ref.daily_stock_status.find_one(
            {"date": date, "product_id": pid}, {"_id": 0}
        )
        if not row:
            # No stock row on target date - skip (we can't compute wastage without opening/closing)
            continue

        opening_qty = row.get("opening_qty", 0) or 0
        dispatch_qty = row.get("dispatch_qty", 0) or 0
        closing_qty = row.get("closing_qty", 0) or 0

        new_avg_price = (
            new_purchase_value / new_purchase_qty if new_purchase_qty > 0
            else (row.get("avg_price", 0) or 0)
        )

        set_fields = {
            "purchase_qty": new_purchase_qty,
            "purchase_value": new_purchase_value,
            "avg_price": round(new_avg_price, 2),
        }

        if row.get("status") == "closed":
            new_wastage_qty = max(0.0, opening_qty + new_purchase_qty - dispatch_qty - closing_qty)
            total_input = opening_qty + new_purchase_qty
            new_wastage_pct = (new_wastage_qty / total_input * 100) if total_input > 0 else 0
            set_fields.update({
                "wastage_qty": round(new_wastage_qty, 2),
                "wastage_value": round(new_wastage_qty * new_avg_price, 2),
                "wastage_percent": round(new_wastage_pct, 2),
            })
        elif (row.get("wastage_qty", 0) or 0) > 0:
            # Open row with existing wastage -> revalue only using new avg_price
            wastage_qty = row.get("wastage_qty", 0) or 0
            set_fields["wastage_value"] = round(wastage_qty * new_avg_price, 2)

        await db_ref.daily_stock_status.update_one(
            {"date": date, "product_id": pid},
            {"$set": set_fields}
        )
        updated_dates.add(date)
        products_touched.append(pid)

        # (3) Forward-chain to subsequent dates for this product
        prev_closing = closing_qty
        subsequent_rows = await db_ref.daily_stock_status.find({
            "product_id": pid,
            "date": {"$gt": date}
        }, {"_id": 0}).sort("date", 1).to_list(2000)

        for next_row in subsequent_rows:
            next_date = next_row.get("date")
            if not next_date:
                continue

            current_opening = next_row.get("opening_qty", 0) or 0
            next_update = {}
            effective_opening = current_opening
            if abs(current_opening - prev_closing) > 0.001:
                next_update["opening_qty"] = round(prev_closing, 2)
                effective_opening = prev_closing

            n_purchase = next_row.get("purchase_qty", 0) or 0
            n_dispatch = next_row.get("dispatch_qty", 0) or 0
            n_closing = next_row.get("closing_qty", 0) or 0
            n_avg = next_row.get("avg_price", 0) or 0

            if next_row.get("status") == "closed":
                new_w_qty = max(0.0, effective_opening + n_purchase - n_dispatch - n_closing)
                total_in = effective_opening + n_purchase
                new_w_pct = (new_w_qty / total_in * 100) if total_in > 0 else 0
                new_w_val = round(new_w_qty * n_avg, 2)
                old_w_qty = next_row.get("wastage_qty", 0) or 0
                if abs(new_w_qty - old_w_qty) > 0.01 or "opening_qty" in next_update:
                    next_update.update({
                        "wastage_qty": round(new_w_qty, 2),
                        "wastage_value": new_w_val,
                        "wastage_percent": round(new_w_pct, 2),
                    })

            if next_update:
                await db_ref.daily_stock_status.update_one(
                    {"date": next_date, "product_id": pid},
                    {"$set": next_update}
                )
                updated_dates.add(next_date)

            prev_closing = n_closing

    return {
        "updated_dates": sorted(updated_dates),
        "products_touched": products_touched,
    }


@router.post("/stock-status/recalculate-wastage-from-procurement")
async def recalculate_wastage_from_procurement(
    date: str,
    current_user: dict = Depends(get_current_user)
):
    """
    Recalculate wastage_qty for all closed stock status entries on a specific date
    based on current procurement data. Also forward-chains opening_qty/wastage into
    every subsequent date's row for the affected products.

    Use this when procurement was updated/deleted but wastage did not refresh.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    result = await recompute_purchase_wastage_and_chain(db, date, product_ids=None)

    # SELF-HEALING: Trigger daily COGS recompute from this date forward
    if result["updated_dates"]:
        try:
            from routes.daily_cogs import trigger_cogs_recompute_from_date
            import asyncio
            asyncio.create_task(trigger_cogs_recompute_from_date(db, date))
            logger.info(f"[RECALC_WASTAGE] Triggered COGS recompute from {date}")
        except Exception as e:
            logger.warning(f"[RECALC_WASTAGE] Could not trigger COGS recompute: {e}")

    return {
        "message": f"Recalculated {len(result['products_touched'])} products across {len(result['updated_dates'])} dates from {date} onwards",
        "updates": result,
    }


@router.post("/stock-status/recalculate-wastage")
async def recalculate_wastage(
    date: str,
    current_user: dict = Depends(get_current_user)
):
    """
    Recalculate wastage_qty for all closed stock status entries on a specific date
    based on current stock status values (Opening + Purchase - Dispatch - Closing).
    
    Use this when stock status was updated directly but wastage wasn't recalculated.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Get all closed stock status for this date
    stock_entries = await db.daily_stock_status.find({
        "date": date,
        "status": "closed"
    }, {"_id": 0}).to_list(500)
    
    updated = []
    for entry in stock_entries:
        record_id = entry.get("id")
        if not record_id:
            continue
        
        opening_qty = entry.get("opening_qty", 0) or 0
        purchase_qty = entry.get("purchase_qty", 0) or 0
        dispatch_qty = entry.get("dispatch_qty", 0) or 0
        closing_qty = entry.get("closing_qty", 0) or 0
        old_wastage_qty = entry.get("wastage_qty", 0) or 0
        avg_price = entry.get("avg_price", 0) or 0
        
        # Recalculate wastage: Opening + Purchase - Dispatch - Closing
        new_wastage_qty = max(0, opening_qty + purchase_qty - dispatch_qty - closing_qty)
        total_input = opening_qty + purchase_qty
        new_wastage_pct = (new_wastage_qty / total_input * 100) if total_input > 0 else 0
        new_wastage_value = round(new_wastage_qty * avg_price, 2)
        
        # Only update if there's a change
        if abs(new_wastage_qty - old_wastage_qty) > 0.001:
            await db.daily_stock_status.update_one(
                {"id": record_id},
                {"$set": {
                    "wastage_qty": round(new_wastage_qty, 2),
                    "wastage_value": new_wastage_value,
                    "wastage_percent": round(new_wastage_pct, 2)
                }}
            )
            updated.append({
                "product": entry.get("product_name"),
                "opening": round(opening_qty, 2),
                "purchase": round(purchase_qty, 2),
                "dispatch": round(dispatch_qty, 2),
                "closing": round(closing_qty, 2),
                "old_wastage": round(old_wastage_qty, 2),
                "new_wastage": round(new_wastage_qty, 2)
            })
    
    # SELF-HEALING: Trigger daily COGS recompute from this date forward
    if updated:
        try:
            from routes.daily_cogs import trigger_cogs_recompute_from_date
            import asyncio
            asyncio.create_task(trigger_cogs_recompute_from_date(db, date))
            logger.info(f"[STOCK_RECALC] Triggered COGS recompute from {date}")
        except Exception as e:
            logger.warning(f"[STOCK_RECALC] Could not trigger COGS recompute: {e}")
    
    return {
        "message": f"Recalculated {len(updated)} stock entries for {date}",
        "updates": updated
    }


@router.post("/stock-status/recompute-historical-dispatches")
async def recompute_historical_dispatches(
    from_date: str,
    to_date: str,
    current_user: dict = Depends(get_current_user)
):
    """
    Recompute dispatch quantities for all closed stock status records in a date range.
    This includes combo ingredient decomposition to base products.
    
    Use this to fix historical data where combo ingredients weren't added to base product dispatches.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can recompute historical dispatches")
    
    import logging
    logger = logging.getLogger(__name__)
    
    # Generate list of dates
    start = datetime.strptime(from_date, '%Y-%m-%d')
    end = datetime.strptime(to_date, '%Y-%m-%d')
    dates_to_process = []
    current = start
    while current <= end:
        dates_to_process.append(current.strftime('%Y-%m-%d'))
        current += timedelta(days=1)
    
    total_updated = 0
    total_matched = 0
    date_summaries = []
    
    try:
        # Get packaging weights once
        packaging_variants = await db.qc_packaging.find({}, {"_id": 0}).to_list(100)
        packaging_map = {}
        for p in packaging_variants:
            name = p['name']
            name_lower = name.lower().strip()
            weight = p.get('weight_gm') or extract_weight_from_packaging_name(name)
            if weight > 0:
                packaging_map[name_lower] = weight
        
        # Get all products once
        products = await db.products.find({}, {"_id": 0}).to_list(1000)
        cost_alias_id_map = {}
        product_id_to_name = {}
        for product in products:
            alias_id = product.get("cost_alias_product_id")
            if alias_id:
                cost_alias_id_map[product["id"]] = alias_id
            product_id_to_name[product["id"]] = product.get("name", "")
        
        # Get all dispatches once
        all_qc_dispatches = await db.qc_dispatches.find({}, {"_id": 0}).to_list(10000)
        all_retailer_dispatches = await db.retailer_dispatches.find({}, {"_id": 0}).to_list(10000)
    except Exception as e:
        logger.error(f"[RECOMPUTE] Database error fetching initial data: {e}")
        raise HTTPException(status_code=503, detail="Database temporarily unavailable - failed to fetch dispatch data")
    
    logger.info(f"[RECOMPUTE] Starting: {len(dates_to_process)} dates, {len(all_qc_dispatches)} QC dispatches, {len(all_retailer_dispatches)} retailer dispatches")
    
    for date in dates_to_process:
        # Calculate dispatches for this date WITH combo decomposition
        dispatches_by_product = {}
        all_dispatch_items = []
        
        for d in all_qc_dispatches + all_retailer_dispatches:
            dispatch_date = d.get("dispatch_date", "")
            if isinstance(dispatch_date, datetime):
                dispatch_date_str = dispatch_date.strftime('%Y-%m-%d')
            else:
                dispatch_date_str = str(dispatch_date)[:10]
            
            if dispatch_date_str == date:
                for item in d.get("items", []):
                    product_id = item.get("product_id")
                    product_name = item.get("product_name", "")
                    target_product_id = cost_alias_id_map.get(product_id, product_id)
                    supplied_qty = item.get("supplied_qty", 0)
                    packaging_name = (item.get("packaging_name") or item.get("variant_name") or "").lower().strip()
                    
                    all_dispatch_items.append(item)
                    
                    # Skip combo products from direct dispatch counting
                    if is_combo_product(product_name):
                        continue
                    
                    weight_gm = packaging_map.get(packaging_name)
                    if not weight_gm:
                        weight_gm = extract_weight_from_packaging_name(packaging_name)
                    if not weight_gm:
                        weight_gm = 1000
                    
                    qty_kg = (supplied_qty * weight_gm) / 1000
                    
                    if target_product_id not in dispatches_by_product:
                        dispatches_by_product[target_product_id] = {"qty": 0, "value": 0}
                    dispatches_by_product[target_product_id]["qty"] += qty_kg
                    dispatches_by_product[target_product_id]["value"] += supplied_qty * (item.get("rate") or 0)
        
        # Add combo ingredient dispatches
        dispatches_by_product = add_combo_ingredient_dispatches(
            dispatches_by_product, all_dispatch_items, products, packaging_map
        )
        
        # Update stock status entries for this date
        # Handle both string and datetime date formats
        stock_entries = await db.daily_stock_status.find({
            "$or": [
                {"date": date},  # String format: "2026-06-20"
                {"date": {"$regex": f"^{date}"}},  # ISO string with time: "2026-06-20T..."
            ]
        }).to_list(500)
        matched_count = len(stock_entries)
        total_matched += matched_count
        updated_count = 0
        skipped_not_closed = 0
        skipped_no_change = 0
        
        logger.info(f"[RECOMPUTE] {date}: Found {matched_count} stock entries, {len(dispatches_by_product)} products with dispatches")
        
        # Log sample entry for debugging if no entries found
        if matched_count == 0:
            # Try to find any entry to see actual date format
            sample = await db.daily_stock_status.find_one({})
            if sample:
                logger.warning(f"[RECOMPUTE] {date}: NO MATCH. Sample entry date field: {sample.get('date')} (type: {type(sample.get('date')).__name__})")
        
        for entry in stock_entries:
            product_id = entry.get("product_id")
            old_dispatch = entry.get("dispatch_qty", 0) or 0
            old_wastage = entry.get("wastage_qty", 0) or 0
            entry_status = entry.get("status")
            entry_closing = entry.get("closing_qty")
            
            dispatch_data = dispatches_by_product.get(product_id, {"qty": 0, "value": 0})
            new_dispatch = dispatch_data["qty"] if isinstance(dispatch_data, dict) else dispatch_data
            new_dispatch = round(new_dispatch, 2)
            
            # Check if dispatch changed OR if this is a closed entry that might need wastage recalculation
            dispatch_changed = abs(new_dispatch - old_dispatch) > 0.001
            is_closed = entry_status == "closed" and entry_closing is not None
            
            # Skip entries that don't need updates
            if not dispatch_changed and not is_closed:
                skipped_not_closed += 1
                continue
            
            # For closed entries, always recalculate wastage to ensure consistency
            update_data = {}
            
            if dispatch_changed:
                update_data["dispatch_qty"] = new_dispatch
            
            # If closed, recalculate wastage
            if is_closed:
                opening_qty = entry.get("opening_qty", 0) or 0
                purchase_qty = entry.get("purchase_qty", 0) or 0
                closing_qty = entry_closing or 0
                avg_price = entry.get("avg_price", 0) or 0
                
                # Use new_dispatch for calculation
                dispatch_for_calc = new_dispatch if dispatch_changed else old_dispatch
                total_available = opening_qty + purchase_qty - dispatch_for_calc
                wastage_qty = max(0, total_available - closing_qty)
                wastage_value = wastage_qty * avg_price
                total_input = opening_qty + purchase_qty
                wastage_percent = (wastage_qty / total_input * 100) if total_input > 0 else 0
                
                # Only add wastage updates if there's a change
                wastage_changed = abs(wastage_qty - old_wastage) > 0.001
                if wastage_changed or dispatch_changed:
                    update_data.update({
                        "wastage_qty": round(wastage_qty, 2),
                        "wastage_value": round(wastage_value, 2),
                        "wastage_percent": round(wastage_percent, 2)
                    })
                else:
                    skipped_no_change += 1
            
            # Only update if there's something to change
            if update_data:
                await db.daily_stock_status.update_one(
                    {"_id": entry["_id"]},
                    {"$set": update_data}
                )
                updated_count += 1
        
        total_updated += updated_count
        if updated_count > 0 or matched_count > 0:
            date_summaries.append({
                "date": date, 
                "matched": matched_count, 
                "updated": updated_count,
                "skipped_not_closed": skipped_not_closed,
                "skipped_no_change": skipped_no_change
            })
        
        logger.info(f"[RECOMPUTE] {date}: Matched {matched_count}, Updated {updated_count}, Skipped (not closed): {skipped_not_closed}, Skipped (no change): {skipped_no_change}")
    
    return {
        "message": f"Recomputed dispatches for {len(dates_to_process)} days, matched {total_matched}, updated {total_updated} entries",
        "dates_processed": len(dates_to_process),
        "total_matched": total_matched,
        "total_updated": total_updated,
        "date_summaries": date_summaries
    }


@router.post("/stock-status/recalculate-purchase-from-procurement")
async def recalculate_purchase_from_procurement(
    date: str,
    current_user: dict = Depends(get_current_user)
):
    """
    Recalculate purchase_qty for all stock status entries on a specific date
    by applying proper unit conversion (Bunch/Packet/Piece to kg) from procurement records.
    
    Use this to fix historical data where purchase was stored in units instead of kg.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Get all procurements for this date
    procurements = await db.procurements.find({
        "date": {"$regex": f"^{date}"}
    }, {"_id": 0}).to_list(100)
    
    # Build purchase totals per product with proper unit conversion
    purchase_by_product = {}  # product_id -> {qty_kg, value}
    
    for proc in procurements:
        for item in proc.get("items", []):
            product_id = item.get("product_id")
            if not product_id:
                continue
            
            qty = float(item.get("quantity", 0) or 0)
            unit = item.get("unit", "Kg")
            unit_size = item.get("unit_size", "")
            total_value = float(item.get("total", 0) or 0)
            rate = float(item.get("rate", 0) or 0)
            
            # Convert to kg based on unit type (Packet, Bunch, Piece, Box, etc.)
            qty_kg = qty
            if unit.lower() in ["bunch", "packet", "piece", "box", "crate", "dozen", "pack"] and unit_size:
                try:
                    qty_kg = (qty * float(unit_size)) / 1000
                except (ValueError, TypeError):
                    pass  # Keep original if conversion fails
            
            # Recalculate total value if not provided
            if total_value == 0 and rate > 0:
                total_value = qty_kg * rate
            
            if product_id not in purchase_by_product:
                purchase_by_product[product_id] = {"qty_kg": 0, "value": 0}
            purchase_by_product[product_id]["qty_kg"] += qty_kg
            purchase_by_product[product_id]["value"] += total_value
    
    # Update stock status records
    stock_entries = await db.daily_stock_status.find({"date": date}, {"_id": 0}).to_list(500)
    
    updated = []
    for entry in stock_entries:
        product_id = entry.get("product_id")
        record_id = entry.get("id")
        product_name = entry.get("product_name")
        
        if not record_id or not product_id:
            continue
        
        # Get procurement data for this product
        proc_data = purchase_by_product.get(product_id)
        if not proc_data:
            continue  # Skip if no procurement for this product
        
        current_purchase_qty = entry.get("purchase_qty", 0) or 0
        new_purchase_qty = proc_data["qty_kg"]
        new_purchase_value = proc_data["value"]
        
        # Skip if no significant change
        if abs(new_purchase_qty - current_purchase_qty) < 0.01:
            continue
        
        # Calculate new average price
        new_avg_price = new_purchase_value / new_purchase_qty if new_purchase_qty > 0 else entry.get("avg_price", 0)
        
        # Also recalculate wastage if status is closed
        opening_qty = entry.get("opening_qty", 0) or 0
        dispatch_qty = entry.get("dispatch_qty", 0) or 0
        closing_qty = entry.get("closing_qty", 0) or 0
        status = entry.get("status")
        
        update_data = {
            "purchase_qty": round(new_purchase_qty, 2),
            "purchase_value": round(new_purchase_value, 2),
            "avg_price": round(new_avg_price, 2)
        }
        
        if status == "closed" and closing_qty is not None:
            new_wastage_qty = max(0, opening_qty + new_purchase_qty - dispatch_qty - closing_qty)
            total_input = opening_qty + new_purchase_qty
            new_wastage_pct = (new_wastage_qty / total_input * 100) if total_input > 0 else 0
            new_wastage_value = round(new_wastage_qty * new_avg_price, 2)
            
            update_data.update({
                "wastage_qty": round(new_wastage_qty, 2),
                "wastage_value": new_wastage_value,
                "wastage_percent": round(new_wastage_pct, 2)
            })
        
        await db.daily_stock_status.update_one(
            {"id": record_id},
            {"$set": update_data}
        )
        
        updated.append({
            "product": product_name,
            "old_purchase": round(current_purchase_qty, 2),
            "new_purchase_kg": round(new_purchase_qty, 2)
        })
    
    return {
        "message": f"Recalculated {len(updated)} purchase quantities for {date}",
        "updates": updated
    }

@router.post("/stock-status/convert-purchase-to-kg")
async def convert_purchase_to_kg(
    date: str,
    product_name: str,
    unit_size_gm: float,
    current_user: dict = Depends(get_current_user)
):
    """
    Convert a product's purchase quantity from units (bunches/packets/pieces) to kg.
    
    Example: If purchase shows 150 (bunches) and unit_size is 500gm:
    New purchase = 150 * 500 / 1000 = 75 kg
    
    Args:
        date: Date in YYYY-MM-DD format
        product_name: Name of the product
        unit_size_gm: Size of each unit in grams
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Find the stock status record
    record = await db.daily_stock_status.find_one({
        "date": date,
        "product_name": product_name
    }, {"_id": 0})
    
    if not record:
        raise HTTPException(status_code=404, detail=f"Stock status not found for {product_name} on {date}")
    
    record_id = record.get("id")
    current_purchase = record.get("purchase_qty", 0) or 0
    current_purchase_value = record.get("purchase_value", 0) or 0
    
    # Convert to kg
    new_purchase_kg = (current_purchase * unit_size_gm) / 1000
    
    # Recalculate avg_price (value stays same, qty changes)
    new_avg_price = current_purchase_value / new_purchase_kg if new_purchase_kg > 0 else record.get("avg_price", 0)
    
    # Also recalculate wastage if status is closed
    opening_qty = record.get("opening_qty", 0) or 0
    dispatch_qty = record.get("dispatch_qty", 0) or 0
    closing_qty = record.get("closing_qty", 0) or 0
    status = record.get("status")
    
    update_data = {
        "purchase_qty": round(new_purchase_kg, 2),
        "avg_price": round(new_avg_price, 2)
    }
    
    new_wastage_qty = 0
    if status == "closed" and closing_qty is not None:
        new_wastage_qty = max(0, opening_qty + new_purchase_kg - dispatch_qty - closing_qty)
        total_input = opening_qty + new_purchase_kg
        new_wastage_pct = (new_wastage_qty / total_input * 100) if total_input > 0 else 0
        new_wastage_value = round(new_wastage_qty * new_avg_price, 2)
        
        update_data.update({
            "wastage_qty": round(new_wastage_qty, 2),
            "wastage_value": new_wastage_value,
            "wastage_percent": round(new_wastage_pct, 2)
        })
    
    await db.daily_stock_status.update_one(
        {"id": record_id},
        {"$set": update_data}
    )
    
    return {
        "message": f"Converted {product_name} purchase from {current_purchase} units to {round(new_purchase_kg, 2)} kg",
        "product": product_name,
        "date": date,
        "old_purchase_units": round(current_purchase, 2),
        "new_purchase_kg": round(new_purchase_kg, 2),
        "unit_size_gm": unit_size_gm,
        "new_wastage_kg": round(new_wastage_qty, 2) if status == "closed" else None
    }


@router.post("/stock-status/recalculate-wastage-values")
async def recalculate_wastage_values(
    date: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Recalculate wastage values for stock status entries where wastage_qty > 0 but wastage_value = 0.
    Uses the most recent purchase price for that product.
    If date is provided, only recalculates for that date. Otherwise, recalculates all.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can recalculate wastage values")
    
    # Build query
    query = {"wastage_qty": {"$gt": 0}, "wastage_value": {"$in": [0, None]}}
    if date:
        query["date"] = date
    
    # Get entries with wastage but no value
    entries_to_fix = await db.daily_stock_status.find(query, {"_id": 0}).to_list(1000)
    
    if not entries_to_fix:
        return {"message": "No entries need fixing", "updated_count": 0}
    
    # Get all historical stock status to build price history
    all_status = await db.daily_stock_status.find(
        {"avg_price": {"$gt": 0}},
        {"_id": 0, "product_id": 1, "date": 1, "avg_price": 1}
    ).sort("date", -1).to_list(10000)
    
    # Build price history map: product_id -> list of {date, price} sorted by date desc
    price_history = {}
    for status in all_status:
        pid = status.get("product_id")
        if pid not in price_history:
            price_history[pid] = []
        price_history[pid].append({
            "date": status.get("date"),
            "price": status.get("avg_price", 0)
        })
    
    updated_count = 0
    updates = []
    
    for entry in entries_to_fix:
        product_id = entry.get("product_id")
        entry_date = entry.get("date")
        wastage_qty = entry.get("wastage_qty", 0)
        
        # Find the most recent price for this product before or on this date
        avg_price = 0
        if product_id in price_history:
            for price_entry in price_history[product_id]:
                if price_entry["date"] <= entry_date:
                    avg_price = price_entry["price"]
                    break
        
        if avg_price > 0:
            wastage_value = round(wastage_qty * avg_price, 2)
            
            await db.daily_stock_status.update_one(
                {"date": entry_date, "product_id": product_id},
                {"$set": {"wastage_value": wastage_value, "avg_price": avg_price}}
            )
            
            updates.append({
                "product_name": entry.get("product_name"),
                "date": entry_date,
                "wastage_qty": wastage_qty,
                "avg_price": avg_price,
                "wastage_value": wastage_value
            })
            updated_count += 1
    
    return {
        "message": f"Recalculated wastage values for {updated_count} entries",
        "updates": updates
    }


@router.post("/stock-status/fix-all-historical-dispatches")
async def fix_all_historical_dispatches(
    current_user: dict = Depends(get_current_user)
):
    """
    Fix dispatch calculations for ALL historical dates.
    This recalculates dispatches for every date in daily_stock_status,
    properly combining aliased products (e.g., Spinach → Palak).
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can fix historical dispatches")
    
    # Get all unique dates from daily_stock_status
    all_dates = await db.daily_stock_status.distinct("date")
    all_dates = sorted(all_dates)  # Sort chronologically
    
    if not all_dates:
        return {"message": "No stock status records found", "dates_fixed": 0, "total_updates": 0}
    
    # Get packaging weights from QC packaging table
    packaging_variants = await db.qc_packaging.find({}, {"_id": 0}).to_list(100)
    packaging_map = {}
    for p in packaging_variants:
        name = p['name']
        name_lower = name.lower().strip()
        weight = p.get('weight_gm') or extract_weight_from_packaging_name(name)
        if weight > 0:
            packaging_map[name_lower] = weight
            if 'packet' in name_lower:
                packaging_map[name_lower.replace('packet', '').strip()] = weight
            number_match = re.search(r'^(\d+)\s*(gm|g)?', name_lower)
            if number_match:
                packaging_map[number_match.group(1)] = weight
    
    # Get all products to build cost_alias mapping
    products = await db.products.find({}, {"_id": 0}).to_list(1000)
    cost_alias_id_map = {}
    for product in products:
        alias_id = product.get("cost_alias_product_id")
        if alias_id:
            cost_alias_id_map[product["id"]] = alias_id
    
    # Get ALL dispatches (we'll filter by date in memory)
    all_qc_dispatches = await db.qc_dispatches.find({}, {"_id": 0}).to_list(10000)
    all_retailer_dispatches = await db.retailer_dispatches.find({}, {"_id": 0}).to_list(10000)
    
    # Build dispatch data by date and product
    dispatches_by_date = {}
    for d in all_qc_dispatches + all_retailer_dispatches:
        dispatch_date = d.get("dispatch_date", "")
        if isinstance(dispatch_date, datetime):
            dispatch_date_str = dispatch_date.strftime('%Y-%m-%d')
        else:
            dispatch_date_str = str(dispatch_date)[:10]
        
        if dispatch_date_str not in dispatches_by_date:
            dispatches_by_date[dispatch_date_str] = {}
        
        for item in d.get("items", []):
            product_id = item.get("product_id")
            # Map to aliased product if applicable (e.g., Spinach → Palak)
            target_product_id = cost_alias_id_map.get(product_id, product_id)
            
            supplied_qty = item.get("supplied_qty", 0)
            packaging_name = (item.get("packaging_name") or item.get("variant_name") or "").lower().strip()
            
            # Get weight from packaging map
            weight_gm = packaging_map.get(packaging_name)
            if not weight_gm:
                weight_gm = extract_weight_from_packaging_name(packaging_name)
            if not weight_gm:
                weight_gm = 1000  # Default 1kg
            
            qty_kg = (supplied_qty * weight_gm) / 1000
            
            if target_product_id not in dispatches_by_date[dispatch_date_str]:
                dispatches_by_date[dispatch_date_str][target_product_id] = {"qty": 0, "value": 0}
            dispatches_by_date[dispatch_date_str][target_product_id]["qty"] += qty_kg
            dispatches_by_date[dispatch_date_str][target_product_id]["value"] += supplied_qty * (item.get("rate") or 0)
    
    # Process each date
    total_updated = 0
    dates_fixed = 0
    summary = []
    
    for date in all_dates:
        stock_entries = await db.daily_stock_status.find({"date": date}, {"_id": 0}).to_list(500)
        date_dispatches = dispatches_by_date.get(date, {})
        date_updates = 0
        
        for entry in stock_entries:
            product_id = entry.get("product_id")
            old_dispatch = entry.get("dispatch_qty", 0)
            
            # Get new dispatch value
            dispatch_data = date_dispatches.get(product_id, {"qty": 0, "value": 0})
            new_dispatch = round(dispatch_data["qty"], 2)
            
            # Only update if there's a change
            if abs(new_dispatch - old_dispatch) > 0.001:
                update_data = {
                    "dispatch_qty": new_dispatch,
                    "dispatch_value": round(dispatch_data["value"], 2)
                }
                
                # If closed, recalculate wastage
                if entry.get("status") == "closed" and entry.get("closing_qty") is not None:
                    opening_qty = entry.get("opening_qty", 0)
                    purchase_qty = entry.get("purchase_qty", 0)
                    closing_qty = entry.get("closing_qty", 0)
                    avg_price = entry.get("avg_price", 0)
                    
                    total_available = opening_qty + purchase_qty - new_dispatch
                    wastage_qty = max(0, total_available - closing_qty)
                    wastage_value = wastage_qty * avg_price
                    total_input = opening_qty + purchase_qty
                    wastage_percent = (wastage_qty / total_input * 100) if total_input > 0 else 0
                    
                    update_data.update({
                        "wastage_qty": round(wastage_qty, 2),
                        "wastage_value": round(wastage_value, 2),
                        "wastage_percent": round(wastage_percent, 2)
                    })
                
                await db.daily_stock_status.update_one(
                    {"date": date, "product_id": product_id},
                    {"$set": update_data}
                )
                date_updates += 1
                total_updated += 1
        
        if date_updates > 0:
            dates_fixed += 1
            summary.append(f"{date}: {date_updates} products updated")
    
    return {
        "message": f"Fixed dispatches for {dates_fixed} dates, {total_updated} total product entries updated",
        "dates_fixed": dates_fixed,
        "total_updates": total_updated,
        "summary": summary[-10:] if len(summary) > 10 else summary  # Return last 10 dates for brevity
    }


@router.post("/stock-status/fix-all-purchase-quantities")
async def fix_all_purchase_quantities(
    current_user: dict = Depends(get_current_user)
):
    """
    Fix corrupted purchase_qty values in daily_stock_status.
    This recalculates purchase_qty by summing qty from raw procurements collection.
    Use this when Excel backup imports have bloated/incorrect purchase values.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can fix purchase quantities")
    
    import ast
    
    def parse_products(products):
        """Parse products array, handling string corruption from Excel imports."""
        if isinstance(products, list):
            return products
        if isinstance(products, str):
            try:
                return ast.literal_eval(products)
            except (ValueError, SyntaxError):
                return []
        return []
    
    def calculate_qty_kg(item):
        """Convert quantity to Kg based on unit type."""
        try:
            qty = float(item.get('quantity', 0) or 0)
        except (ValueError, TypeError):
            qty = 0
        unit = item.get('unit', 'Kg')
        unit_size = item.get('unit_size', '')
        
        # Convert Bunch, Packet, Piece, Box etc. to kg using unit_size (in grams)
        if unit.lower() in ['bunch', 'packet', 'piece', 'box', 'crate', 'dozen', 'pack'] and unit_size:
            try:
                weight_gm = float(unit_size)
                return (qty * weight_gm) / 1000  # Convert to kg
            except (ValueError, TypeError):
                pass
        return qty
    
    def extract_date_string(date_val):
        """Extract YYYY-MM-DD string from various date formats."""
        if date_val is None:
            return None
        if isinstance(date_val, datetime):
            return date_val.strftime('%Y-%m-%d')
        date_str = str(date_val)
        # Handle ISO format with timezone: "2026-04-05T00:00:00+00:00"
        if 'T' in date_str:
            return date_str[:10]
        # Handle simple date: "2026-04-05"
        if len(date_str) >= 10:
            return date_str[:10]
        return date_str
    
    try:
        # Step 1: Get all unique dates from daily_stock_status
        all_dates = await db.daily_stock_status.distinct("date")
        # Filter out None/empty dates and sort
        all_dates = [d for d in all_dates if d]
        all_dates = sorted(all_dates, key=lambda x: str(x) if x else "")
        
        # Step 2: Get all procurements
        all_procurements = await db.procurements.find({}).to_list(10000)
        
        # Load packaging weights for fallback lookup
        packaging_list = await db.qc_packaging.find({}, {"_id": 0}).to_list(200)
        packaging_weight_map = {}
        for p in packaging_list:
            name = p.get('name', '').strip().lower()
            weight = p.get('weight_gm', 0)
            if name and weight:
                packaging_weight_map[name] = weight
        # Add common aliases
        packaging_weight_map['packet'] = 200  # Default packet weight
        packaging_weight_map['pack'] = 200
        packaging_weight_map['bunch'] = 250  # Default bunch weight
        packaging_weight_map['piece'] = 100  # Default piece weight
        packaging_weight_map['pcs'] = 100
        
        def calculate_qty_kg_with_fallback(item):
            """Convert quantity to Kg based on unit type with fallback lookup.
            NOTE: Dozen items are kept in native unit (not converted to Kg).
            Returns tuple: (qty, unit) where unit is 'Kg' or 'Dozen'
            """
            try:
                qty = float(item.get('quantity', 0) or 0)
            except (ValueError, TypeError):
                qty = 0
            unit = item.get('unit', 'Kg')
            unit_size = item.get('unit_size', '')
            
            unit_lower = unit.lower().strip()
            
            # DOZEN: Keep in native unit, do NOT convert to Kg
            if unit_lower == 'dozen':
                return (qty, 'Dozen')
            
            # Convert Bunch, Packet, Piece, Box etc. to kg using unit_size (in grams)
            if unit_lower in ['bunch', 'packet', 'piece', 'box', 'crate', 'pack', 'pcs']:
                weight_gm = None
                
                # First try unit_size from item
                if unit_size:
                    try:
                        weight_gm = float(unit_size)
                    except (ValueError, TypeError):
                        pass
                
                # Fallback to packaging lookup
                if not weight_gm:
                    weight_gm = packaging_weight_map.get(unit_lower, None)
                
                if weight_gm:
                    return ((qty * weight_gm) / 1000, 'Kg')  # Convert to kg
            
            return (qty, 'Kg')
        
        # Build lookup: date -> product_id -> {qty_kg, total_value, unit}
        purchases_by_date_product = {}
        
        for proc in all_procurements:
            try:
                proc_date = extract_date_string(proc.get('date'))
                if not proc_date:
                    continue
                
                if proc_date not in purchases_by_date_product:
                    purchases_by_date_product[proc_date] = {}
                
                products = parse_products(proc.get('products', []))
                
                for item in products:
                    if not item or not isinstance(item, dict):
                        continue
                    product_id = item.get('product_id', '')
                    if not product_id:
                        continue
                    
                    qty_result, unit_result = calculate_qty_kg_with_fallback(item)
                    
                    try:
                        total_value = float(item.get('total', 0) or 0)
                    except (ValueError, TypeError):
                        total_value = 0
                    
                    if product_id not in purchases_by_date_product[proc_date]:
                        purchases_by_date_product[proc_date][product_id] = {
                            'qty_kg': 0,
                            'total_value': 0,
                            'unit': unit_result
                        }
                    
                    purchases_by_date_product[proc_date][product_id]['qty_kg'] += qty_result
                    purchases_by_date_product[proc_date][product_id]['total_value'] += total_value
                    # If any item for this product is Dozen, mark it as Dozen
                    if unit_result == 'Dozen':
                        purchases_by_date_product[proc_date][product_id]['unit'] = 'Dozen'
            except Exception as proc_error:
                print(f"Error processing procurement {proc.get('id')}: {proc_error}")
                continue
        
        # Step 3: Fix each daily_stock_status record
        total_fixed = 0
        total_unchanged = 0
        fixes_summary = []
        
        for date in all_dates:
            try:
                stock_entries = await db.daily_stock_status.find({"date": date}).to_list(500)
                date_purchases = purchases_by_date_product.get(str(date), {})
                date_fixes = []
                
                for entry in stock_entries:
                    try:
                        product_id = entry.get('product_id')
                        product_name = entry.get('product_name')
                        try:
                            current_purchase_qty = float(entry.get('purchase_qty', 0) or 0)
                        except (ValueError, TypeError):
                            current_purchase_qty = 0
                        
                        # Calculate correct purchase_qty from procurements
                        product_purchase = date_purchases.get(product_id, {'qty_kg': 0, 'total_value': 0})
                        correct_purchase_qty = round(product_purchase['qty_kg'], 2)
                        correct_purchase_value = round(product_purchase['total_value'], 2)
                        
                        # Get current purchase_value
                        try:
                            current_purchase_value = float(entry.get('purchase_value', 0) or 0)
                        except (ValueError, TypeError):
                            current_purchase_value = 0
                        
                        # Check if update needed (compare both qty and value)
                        qty_diff = abs(current_purchase_qty - correct_purchase_qty)
                        value_diff = abs(current_purchase_value - correct_purchase_value)
                        
                        # Compare with stock_status
                        if qty_diff > 0.01 or value_diff > 0.01:  # Significant difference in qty OR value
                            # Log what we're fixing
                            print(f"FIXING: {product_name} on {date}: {current_purchase_qty} -> {correct_purchase_qty}")
                            
                            # Calculate new avg_price
                            avg_price = 0
                            if correct_purchase_qty > 0:
                                avg_price = round(correct_purchase_value / correct_purchase_qty, 2)
                            
                            # Recalculate wastage_value based on new avg_price
                            wastage_qty = float(entry.get('wastage_qty', 0) or 0)
                            new_wastage_value = round(wastage_qty * avg_price, 2)
                            
                            # Update record
                            await db.daily_stock_status.update_one(
                                {"id": entry['id']},
                                {"$set": {
                                    "purchase_qty": correct_purchase_qty,
                                    "purchase_value": correct_purchase_value,
                                    "avg_price": avg_price,
                                    "wastage_value": new_wastage_value
                                }}
                            )
                            
                            date_fixes.append({
                                "product": product_name,
                                "old": current_purchase_qty,
                                "new": correct_purchase_qty,
                                "new_wastage_value": new_wastage_value
                            })
                            total_fixed += 1
                        else:
                            total_unchanged += 1
                    except Exception as entry_error:
                        print(f"Error processing entry {entry.get('id')}: {entry_error}")
                        continue
            
                if date_fixes:
                    fixes_summary.append({"date": str(date), "fixes": date_fixes[:5]})  # Limit to 5 per date
            except Exception as date_error:
                print(f"Error processing date {date}: {date_error}")
                continue
        
        return {
            "message": f"Fixed {total_fixed} records, {total_unchanged} unchanged",
            "total_fixed": total_fixed,
            "total_unchanged": total_unchanged,
            "summary": fixes_summary[-5:]  # Return last 5 dates
        }
    except Exception as e:
        import traceback
        error_trace = traceback.format_exc()
        print(f"Error in fix_all_purchase_quantities: {error_trace}")
        raise HTTPException(status_code=500, detail=f"Error fixing purchase quantities: {str(e)}")


@router.get("/stock-status/history")
async def get_stock_status_history(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    product_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get historical stock status data with proper opening stock and purchases calculated.
    Opening stock = previous day's closing stock
    Purchases = from procurements for that date
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # If viewing a single specific date, calculate opening and purchases dynamically
    if from_date and to_date and from_date == to_date:
        target_date = from_date
        # Calculate previous day for opening stock
        from datetime import datetime, timedelta
        target_dt = datetime.strptime(target_date, '%Y-%m-%d')
        previous_day = (target_dt - timedelta(days=1)).strftime('%Y-%m-%d')
        
        # Get previous day's closed stock status (for opening)
        previous_status = await db.daily_stock_status.find(
            {"date": previous_day, "status": "closed"},
            {"_id": 0}
        ).to_list(None)
        previous_map = {s["product_id"]: s for s in previous_status}
        
        # Get target date's status
        target_status = await db.daily_stock_status.find(
            {"date": target_date},
            {"_id": 0}
        ).to_list(None)
        target_map = {s["product_id"]: s for s in target_status}
        
        # Get procurements for target date (purchases from farmers)
        procurements = await db.procurements.find({
            "date": {"$regex": f"^{target_date}"}
        }, {"_id": 0}).to_list(None)
        
        # Calculate purchases by product
        purchases_by_product = {}
        for proc in procurements:
            for item in proc.get("products", []):
                product_id_item = item.get("product_id")
                qty = item.get("quantity", 0)
                unit = item.get("unit", "Kg")
                unit_size = item.get("unit_size", "")
                rate = item.get("rate", 0)
                total_value = item.get("total", qty * rate)
                
                # Convert to Kg for Packet, Bunch, Piece, Box etc.
                unit_lower = unit.lower().strip()
                if unit_lower in ["bunch", "piece", "pack", "packet", "box", "crate", "dozen", "pcs"]:
                    weight_gm = None
                    if unit_size:
                        try:
                            weight_gm = float(unit_size)
                        except (ValueError, TypeError):
                            pass
                    if not weight_gm:
                        defaults = {'packet': 200, 'pack': 200, 'bunch': 250, 'piece': 100, 'pcs': 100}
                        weight_gm = defaults.get(unit_lower)
                    if weight_gm:
                        qty_kg = (qty * weight_gm) / 1000
                    else:
                        qty_kg = qty
                else:
                    qty_kg = qty
                
                if product_id_item not in purchases_by_product:
                    purchases_by_product[product_id_item] = {"qty": 0, "value": 0}
                purchases_by_product[product_id_item]["qty"] += qty_kg
                purchases_by_product[product_id_item]["value"] += total_value
        
        # Get all products
        products = await db.products.find({}, {"_id": 0}).to_list(1000)
        products_map = {p["id"]: p for p in products}
        
        # Build result with proper opening and purchases
        result = []
        processed_products = set()
        
        # First, process products that have data in target_status
        for prod_id, status in target_map.items():
            processed_products.add(prod_id)
            prev_status = previous_map.get(prod_id, {})
            purchase_data = purchases_by_product.get(prod_id, {"qty": 0, "value": 0})
            
            # Opening = previous day's closing (if closed)
            opening_qty = prev_status.get("closing_qty", 0) or 0
            opening_value = prev_status.get("closing_value", 0) or 0
            
            # If status has opening but prev doesn't have closing, use the status opening
            if opening_qty == 0 and status.get("opening_qty", 0) > 0:
                opening_qty = status.get("opening_qty", 0)
                opening_value = status.get("opening_value", 0)
            
            # Use fresh purchase data
            fresh_purchase_qty = round(purchase_data["qty"], 2)
            
            # Build result object
            result_item = {
                **status,
                "opening_qty": round(opening_qty, 2),
                "opening_value": round(opening_value, 2),
                "purchase_qty": fresh_purchase_qty,
                "purchase_value": round(purchase_data["value"], 2)
            }
            
            # For CLOSED entries, recalculate wastage using fresh purchase data
            # This prevents showing corrupted wastage values from database
            if status.get("status") == "closed":
                dispatch_qty = status.get("dispatch_qty", 0) or 0
                closing_qty = status.get("closing_qty", 0) or 0
                avg_price = status.get("avg_price", 0) or 0
                
                total_available = opening_qty + fresh_purchase_qty - dispatch_qty
                wastage_qty = max(0, total_available - closing_qty)
                total_input = opening_qty + fresh_purchase_qty
                wastage_percent = (wastage_qty / total_input * 100) if total_input > 0 else 0
                wastage_value = wastage_qty * avg_price
                
                result_item["wastage_qty"] = round(wastage_qty, 2)
                result_item["wastage_value"] = round(wastage_value, 2)
                result_item["wastage_percent"] = round(wastage_percent, 2)
            
            result.append(result_item)
        
        # Then, add products that have purchases but no status record
        for prod_id, purchase_data in purchases_by_product.items():
            if prod_id not in processed_products and purchase_data["qty"] > 0:
                processed_products.add(prod_id)
                product = products_map.get(prod_id, {})
                prev_status = previous_map.get(prod_id, {})
                
                opening_qty = prev_status.get("closing_qty", 0) or 0
                opening_value = prev_status.get("closing_value", 0) or 0
                
                result.append({
                    "id": f"{target_date}-{prod_id}",
                    "date": target_date,
                    "product_id": prod_id,
                    "product_name": product.get("name", "Unknown"),
                    "unit": product.get("default_unit", "Kg"),
                    "opening_qty": round(opening_qty, 2),
                    "opening_value": round(opening_value, 2),
                    "purchase_qty": round(purchase_data["qty"], 2),
                    "purchase_value": round(purchase_data["value"], 2),
                    "dispatch_qty": 0,
                    "dispatch_value": 0,
                    "wastage_qty": 0,
                    "wastage_value": 0,
                    "closing_qty": 0,
                    "closing_value": 0,
                    "status": "open"
                })
        
        # Finally, add products that have opening from previous day but no activity today
        for prod_id, prev_status in previous_map.items():
            if prod_id not in processed_products:
                closing_qty = prev_status.get("closing_qty", 0) or 0
                if closing_qty > 0:
                    processed_products.add(prod_id)
                    product = products_map.get(prod_id, {})
                    
                    result.append({
                        "id": f"{target_date}-{prod_id}",
                        "date": target_date,
                        "product_id": prod_id,
                        "product_name": product.get("name", prev_status.get("product_name", "Unknown")),
                        "unit": product.get("default_unit", prev_status.get("unit", "Kg")),
                        "opening_qty": round(closing_qty, 2),
                        "opening_value": round(prev_status.get("closing_value", 0) or 0, 2),
                        "purchase_qty": 0,
                        "purchase_value": 0,
                        "dispatch_qty": 0,
                        "dispatch_value": 0,
                        "wastage_qty": 0,
                        "wastage_value": 0,
                        "closing_qty": 0,
                        "closing_value": 0,
                        "status": "open"
                    })
        
        return result
    
    # For date ranges, return raw historical data
    query = {}
    if from_date:
        query["date"] = {"$gte": from_date}
    if to_date:
        if "date" in query:
            query["date"]["$lte"] = to_date
        else:
            query["date"] = {"$lte": to_date}
    if product_id:
        query["product_id"] = product_id
    
    history = await db.daily_stock_status.find(query, {"_id": 0}).sort("date", -1).to_list(None)
    return history


@router.post("/procurement/bulk-update-rate")
async def bulk_update_procurement_rate(
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """
    Bulk update procurement rate for a product across multiple dates.
    This updates both procurement and daily_stock_status (including wastage_value).
    
    Input:
    {
        "product_name": "Curry Leaves",
        "new_rate": 75,
        "from_date": "2026-04-01",  // Optional, defaults to all time
        "to_date": "2026-04-08"     // Optional, defaults to today
    }
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can bulk update rates")
    
    product_name = input.get("product_name")
    new_rate = input.get("new_rate")
    from_date = input.get("from_date")
    to_date = input.get("to_date")
    
    if not product_name or new_rate is None:
        raise HTTPException(status_code=400, detail="product_name and new_rate are required")
    
    try:
        new_rate = float(new_rate)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="new_rate must be a number")
    
    # Find procurements with this product
    proc_query = {}
    if from_date:
        proc_query["date"] = {"$gte": from_date}
    if to_date:
        if "date" in proc_query:
            proc_query["date"]["$lte"] = to_date + "T23:59:59Z"
        else:
            proc_query["date"] = {"$lte": to_date + "T23:59:59Z"}
    
    procurements = await db.procurements.find(proc_query, {"_id": 0}).to_list(None)
    
    updated_procurements = 0
    updated_stock_status = 0
    
    for proc in procurements:
        products = proc.get("products", [])
        proc_updated = False
        
        for product in products:
            if product.get("product_name") == product_name:
                # Update rate and total
                old_total = product.get("total", 0)
                qty = product.get("quantity", 0)
                new_total = round(qty * new_rate, 2)
                
                product["rate"] = new_rate
                product["total"] = new_total
                proc_updated = True
        
        if proc_updated:
            # Update procurement in database
            await db.procurements.update_one(
                {"id": proc["id"]},
                {"$set": {"products": products}}
            )
            updated_procurements += 1
            
            # Also update daily_stock_status
            proc_date = proc.get("date", "")[:10]  # Extract date part
            
            # Find product_id
            product_doc = await db.products.find_one({"name": product_name}, {"_id": 0})
            if product_doc:
                product_id = product_doc.get("id")
                
                # Calculate new purchase_value from updated procurement
                new_purchase_value = 0
                new_purchase_qty = 0
                for product in products:
                    if product.get("product_name") == product_name:
                        new_purchase_qty += product.get("quantity", 0)
                        new_purchase_value += product.get("total", 0)
                
                # Calculate new avg_price and wastage_value
                avg_price = new_purchase_value / new_purchase_qty if new_purchase_qty > 0 else 0
                
                # Get wastage_qty from current stock status
                stock_status = await db.daily_stock_status.find_one(
                    {"date": proc_date, "product_id": product_id},
                    {"_id": 0}
                )
                
                if stock_status:
                    wastage_qty = stock_status.get("wastage_qty", 0) or 0
                    new_wastage_value = round(wastage_qty * avg_price, 2)
                    
                    await db.daily_stock_status.update_one(
                        {"date": proc_date, "product_id": product_id},
                        {"$set": {
                            "purchase_value": new_purchase_value,
                            "avg_price": avg_price,
                            "wastage_value": new_wastage_value
                        }}
                    )
                    updated_stock_status += 1
    
    return {
        "message": f"Updated {updated_procurements} procurements and {updated_stock_status} stock status records",
        "product_name": product_name,
        "new_rate": new_rate,
        "updated_procurements": updated_procurements,
        "updated_stock_status": updated_stock_status
    }


@router.post("/stock-status/fix-all-wastage-values")
async def fix_all_wastage_values(
    current_user: dict = Depends(get_current_user)
):
    """
    Fix all historical daily_stock_status records using the shared derive_fresh_wastage_for_date helper.
    
    This endpoint:
    1. Fixes opening_qty chain (opening = previous day's closing)
    2. Uses the helper to derive fresh wastage_qty, wastage_value, purchase_qty, dispatch_qty
    3. Persists corrected values back into daily_stock_status for audit
    
    The helper reads LIVE from procurements, dispatches (with combo decomposition), and daily_cogs.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can fix wastage values")
    
    try:
        # Get all unique dates with stock status records
        all_dates = await db.daily_stock_status.distinct("date")
        all_dates = sorted(all_dates)
        
        # Pre-load all products once
        all_products = await db.products.find({}, {"_id": 0}).to_list(500)
        
        # Get all stock status records for opening chain fix
        all_status = await db.daily_stock_status.find({}, {"_id": 0}).sort("date", 1).to_list(10000)
        
        # Group by product for opening chain fix
        product_records = {}  # product_id -> list of records sorted by date
        for status in all_status:
            product_id = status.get("product_id", "")
            if product_id:
                if product_id not in product_records:
                    product_records[product_id] = []
                product_records[product_id].append(status)
        
        # Sort each product's records by date
        for product_id in product_records:
            product_records[product_id].sort(key=lambda x: x.get("date", ""))
        
        updated_count = 0
        opening_fixed_count = 0
        purchase_fixed_count = 0
        dispatch_fixed_count = 0
        wastage_qty_fixed_count = 0
        wastage_value_fixed_count = 0
        unchanged_count = 0
        fixes_by_product = {}
        
        # PHASE 1: Fix opening_qty chain (opening = previous day's closing)
        for product_id, records in product_records.items():
            previous_closing = None
            
            for i, status in enumerate(records):
                record_id = status.get("id")
                if not record_id:
                    continue
                
                product_name = status.get("product_name", "Unknown")
                date = status.get("date", "")
                current_opening = status.get("opening_qty", 0) or 0
                current_closing = status.get("closing_qty") or 0
                
                # FIX: Opening should equal previous day's closing
                if i > 0 and previous_closing is not None and abs(current_opening - previous_closing) > 0.01:
                    await db.daily_stock_status.update_one(
                        {"id": record_id},
                        {"$set": {"opening_qty": round(previous_closing, 2)}}
                    )
                    opening_fixed_count += 1
                    
                    if product_name not in fixes_by_product:
                        fixes_by_product[product_name] = []
                    fixes_by_product[product_name].append({
                        "date": date,
                        "opening_fixed": f"{current_opening} -> {previous_closing}"
                    })
                
                previous_closing = current_closing if current_closing and current_closing > 0 else None
        
        # PHASE 2: Use helper to derive fresh wastage and persist values
        for date_str in all_dates:
            # Call the shared helper for fresh wastage derivation
            fresh_data = await derive_fresh_wastage_for_date(date_str, db, all_products)
            
            # Update each product's stock status record
            for product_id, pdata in fresh_data["products"].items():
                # Only update CLOSED records
                if pdata.get("status") != "closed":
                    continue
                
                record = await db.daily_stock_status.find_one(
                    {"date": date_str, "product_id": product_id},
                    {"_id": 0}
                )
                if not record:
                    continue
                
                record_id = record.get("id")
                if not record_id:
                    continue
                
                product_name = pdata.get("product_name", "Unknown")
                updates = {}
                fix_details = {"date": date_str}
                needs_update = False
                
                # Compare and update purchase_qty
                stored_purchase = record.get("purchase_qty", 0) or 0
                fresh_purchase = pdata.get("purchase_qty", 0)
                if abs(stored_purchase - fresh_purchase) > 0.01:
                    updates["purchase_qty"] = round(fresh_purchase, 2)
                    fix_details["purchase_fixed"] = f"{stored_purchase} -> {fresh_purchase}"
                    purchase_fixed_count += 1
                    needs_update = True
                
                # Compare and update dispatch_qty (with combo decomposition)
                stored_dispatch = record.get("dispatch_qty", 0) or 0
                fresh_dispatch = pdata.get("dispatch_qty", 0)
                if abs(stored_dispatch - fresh_dispatch) > 0.01:
                    updates["dispatch_qty"] = round(fresh_dispatch, 2)
                    fix_details["dispatch_fixed"] = f"{stored_dispatch} -> {fresh_dispatch}"
                    dispatch_fixed_count += 1
                    needs_update = True
                
                # Compare and update wastage_qty
                stored_wastage_qty = record.get("wastage_qty", 0) or 0
                fresh_wastage_qty = pdata.get("wastage_qty", 0)
                if abs(stored_wastage_qty - fresh_wastage_qty) > 0.01:
                    updates["wastage_qty"] = round(fresh_wastage_qty, 2)
                    fix_details["wastage_qty_fixed"] = f"{stored_wastage_qty} -> {fresh_wastage_qty}"
                    wastage_qty_fixed_count += 1
                    needs_update = True
                
                # Compare and update wastage_value
                stored_wastage_value = record.get("wastage_value", 0) or 0
                fresh_wastage_value = pdata.get("wastage_value", 0)
                if abs(stored_wastage_value - fresh_wastage_value) > 0.01:
                    updates["wastage_value"] = round(fresh_wastage_value, 2)
                    updates["avg_price"] = round(pdata.get("cogs_price", 0), 2)
                    fix_details["wastage_value_fixed"] = f"{stored_wastage_value} -> {fresh_wastage_value}"
                    wastage_value_fixed_count += 1
                    needs_update = True
                
                # Apply updates if any
                if needs_update:
                    await db.daily_stock_status.update_one(
                        {"id": record_id},
                        {"$set": updates}
                    )
                    updated_count += 1
                    
                    if product_name not in fixes_by_product:
                        fixes_by_product[product_name] = []
                    fixes_by_product[product_name].append(fix_details)
                else:
                    unchanged_count += 1
        
        return {
            "message": f"Fixed {updated_count} records, {unchanged_count} unchanged",
            "total_fixed": updated_count,
            "total_unchanged": unchanged_count,
            "details": {
                "opening_chain_fixed": opening_fixed_count,
                "purchase_qty_fixed": purchase_fixed_count,
                "dispatch_qty_fixed": dispatch_fixed_count,
                "wastage_qty_recalculated": wastage_qty_fixed_count,
                "wastage_value_fixed": wastage_value_fixed_count
            },
            "fixes_by_product": {k: v for k, v in list(fixes_by_product.items())[:10]}  # Limit output
        }
        
    except Exception as e:
        import traceback
        error_trace = traceback.format_exc()
        print(f"Error in fix_all_wastage_values: {error_trace}")
        raise HTTPException(status_code=500, detail=f"Error fixing wastage values: {str(e)}")



@router.post("/stock-status/fix-corrupted-purchase-qty")
async def fix_corrupted_purchase_qty(
    target_date: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Fix corrupted purchase_qty in daily_stock_status by recalculating from actual procurement records.
    This fixes issues where purchase_qty was incorrectly multiplied due to duplicate API calls.
    
    If target_date is provided, only fixes that date. Otherwise fixes all dates.
    Also recalculates wastage_qty and wastage_percent for closed entries.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can fix stock status data")
    
    try:
        # Get all procurements
        all_procurements = await db.procurements.find({}, {"_id": 0}).to_list(10000)
        
        # Build purchases_by_date_product: {date: {product_id: {qty: X, value: Y}}}
        purchases_by_date_product = {}
        for proc in all_procurements:
            proc_date = proc.get("date", "")
            if isinstance(proc_date, datetime):
                proc_date_str = proc_date.strftime('%Y-%m-%d')
            else:
                proc_date_str = str(proc_date)[:10]
            
            if target_date and proc_date_str != target_date:
                continue
            
            if proc_date_str not in purchases_by_date_product:
                purchases_by_date_product[proc_date_str] = {}
            
            for item in proc.get("products", []):
                product_id = item.get("product_id")
                qty = item.get("quantity", 0)
                unit = item.get("unit", "Kg")
                unit_size = item.get("unit_size", "")
                total_value = item.get("total", qty * item.get("rate", 0))
                
                # Convert to Kg
                if unit.lower() in ["bunch", "piece", "pack"] and unit_size:
                    try:
                        weight_per_unit_gm = float(unit_size)
                        qty_kg = (qty * weight_per_unit_gm) / 1000
                    except (ValueError, TypeError):
                        qty_kg = qty
                else:
                    qty_kg = qty
                
                if product_id not in purchases_by_date_product[proc_date_str]:
                    purchases_by_date_product[proc_date_str][product_id] = {"qty": 0, "value": 0}
                purchases_by_date_product[proc_date_str][product_id]["qty"] += qty_kg
                purchases_by_date_product[proc_date_str][product_id]["value"] += total_value
        
        # Get all stock status records to fix
        query = {"date": target_date} if target_date else {}
        all_statuses = await db.daily_stock_status.find(query, {"_id": 0}).to_list(10000)
        
        fixed_count = 0
        corrupted_found = []
        
        for status in all_statuses:
            date = status.get("date", "")
            product_id = status.get("product_id", "")
            product_name = status.get("product_name", "Unknown")
            stored_purchase_qty = status.get("purchase_qty", 0) or 0
            
            # Get expected purchase_qty from procurements
            expected_purchase = 0
            if date in purchases_by_date_product and product_id in purchases_by_date_product[date]:
                expected_purchase = round(purchases_by_date_product[date][product_id]["qty"], 2)
            
            # Check if corrupted (difference > 0.01)
            if abs(stored_purchase_qty - expected_purchase) > 0.01:
                corrupted_found.append({
                    "date": date,
                    "product_name": product_name,
                    "stored": stored_purchase_qty,
                    "expected": expected_purchase
                })
                
                # Build update
                update_data = {"purchase_qty": expected_purchase}
                
                # If closed, also recalculate wastage
                if status.get("status") == "closed":
                    opening_qty = status.get("opening_qty", 0) or 0
                    dispatch_qty = status.get("dispatch_qty", 0) or 0
                    closing_qty = status.get("closing_qty", 0) or 0
                    avg_price = status.get("avg_price", 0) or 0
                    
                    total_available = opening_qty + expected_purchase - dispatch_qty
                    wastage_qty = max(0, total_available - closing_qty)
                    total_input = opening_qty + expected_purchase
                    wastage_percent = (wastage_qty / total_input * 100) if total_input > 0 else 0
                    wastage_value = wastage_qty * avg_price
                    
                    update_data["wastage_qty"] = round(wastage_qty, 2)
                    update_data["wastage_value"] = round(wastage_value, 2)
                    update_data["wastage_percent"] = round(wastage_percent, 2)
                
                # Use product_id + date as unique identifier if id is missing
                if status.get("id"):
                    await db.daily_stock_status.update_one(
                        {"id": status["id"]},
                        {"$set": update_data}
                    )
                else:
                    await db.daily_stock_status.update_one(
                        {"date": date, "product_id": product_id},
                        {"$set": update_data}
                    )
                fixed_count += 1
        
        return {
            "message": f"Fixed {fixed_count} corrupted stock status records",
            "corrupted_records": corrupted_found,
            "total_scanned": len(all_statuses)
        }
        
    except Exception as e:
        import traceback
        error_trace = traceback.format_exc()
        print(f"Error in fix_corrupted_purchase_qty: {error_trace}")
        raise HTTPException(status_code=500, detail=f"Error fixing corrupted data: {str(e)}")


@router.get("/stock-status/closable-products")
async def get_closable_products_for_date(
    date: str,
    current_user: dict = Depends(get_current_user)
):
    """Get products that need closing for a specific date - products with activity (opening > 0, purchased, or dispatched)"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    target_date = date
    yesterday = (datetime.strptime(target_date, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')
    
    # Get all products
    products = await db.products.find({}, {"_id": 0}).to_list(1000)
    
    # Get yesterday's closing stock (for opening)
    yesterday_status = await db.daily_stock_status.find(
        {"date": yesterday, "status": "closed"},
        {"_id": 0}
    ).to_list(None)
    yesterday_map = {s["product_id"]: s for s in yesterday_status}
    
    # Get existing status for target date (from daily_stock_status table)
    existing_status = await db.daily_stock_status.find(
        {"date": target_date},
        {"_id": 0}
    ).to_list(None)
    existing_map = {s["product_id"]: s for s in existing_status}
    
    # Get procurements for target date (filter at DB level)
    procurements = await db.procurements.find(
        {"date": {"$regex": f"^{target_date}"}}, 
        {"_id": 0}
    ).to_list(None)
    purchases_by_product = {}
    for proc in procurements:
        for item in proc.get("products", []):
            product_id = item.get("product_id")
            qty = item.get("quantity", 0)
            unit = item.get("unit", "Kg")
            unit_size = item.get("unit_size", "")
            
            # Convert to Kg
            if unit.lower() in ["bunch", "piece", "pack"] and unit_size:
                try:
                    weight_per_unit_gm = float(unit_size)
                    qty_kg = (qty * weight_per_unit_gm) / 1000
                except (ValueError, TypeError):
                    qty_kg = qty
            else:
                qty_kg = qty
            
            purchases_by_product[product_id] = purchases_by_product.get(product_id, 0) + qty_kg
    
    # Get dispatches for target date (filter at DB level)
    all_qc_dispatches = await db.qc_dispatches.find(
        {"dispatch_date": {"$regex": f"^{target_date}"}}, 
        {"_id": 0}
    ).to_list(None)
    all_retailer_dispatches = await db.retailer_dispatches.find(
        {"dispatch_date": {"$regex": f"^{target_date}"}}, 
        {"_id": 0}
    ).to_list(None)
    
    # Get packaging weights from QC packaging table
    packaging_variants = await db.qc_packaging.find({}, {"_id": 0}).to_list(100)
    # Build packaging map: name -> weight_gm
    packaging_map = {}
    for p in packaging_variants:
        name = p['name']
        name_lower = name.lower().strip()
        # Use stored weight_gm if available, otherwise extract from name
        weight = p.get('weight_gm') or extract_weight_from_packaging_name(name)
        if weight > 0:
            packaging_map[name_lower] = weight
            # Also store without common suffixes for flexible matching
            if 'packet' in name_lower:
                packaging_map[name_lower.replace('packet', '').strip()] = weight
            # Store just the number version (e.g., "500 gm" also stored as "500")
            number_match = re.search(r'^(\d+)\s*(gm|g)?', name_lower)
            if number_match:
                packaging_map[number_match.group(1)] = weight
    
    dispatches_by_product = {}
    all_dispatch_items = []  # Collect all dispatch items for combo processing
    
    # Build cost_alias mapping: product_id -> alias_target_id
    # If a product has cost_alias_product_id, its dispatches should count under the alias target
    cost_alias_id_map = {}
    for product in products:
        alias_id = product.get("cost_alias_product_id")
        if alias_id:
            cost_alias_id_map[product["id"]] = alias_id
    
    for d in all_qc_dispatches + all_retailer_dispatches:
        for item in d.get("items", []):
            product_id = item.get("product_id")
            product_name = item.get("product_name", "")
            # Map to aliased product if applicable (e.g., Spinach dispatches → count under Palak)
            target_product_id = cost_alias_id_map.get(product_id, product_id)
            
            supplied_qty = item.get("supplied_qty", 0)
            # Check both packaging_name (QC) and variant_name (Retail)
            packaging_name = (item.get("packaging_name") or item.get("variant_name") or "").lower().strip()
            
            # Collect all items for combo processing
            all_dispatch_items.append(item)
            
            # Skip combo products from direct dispatch counting (they don't have stock status)
            if is_combo_product(product_name):
                continue
            
            # Look up weight from packaging map first
            weight_gm = packaging_map.get(packaging_name)
            
            # If not found, try extracting from the packaging name
            if not weight_gm:
                weight_gm = extract_weight_from_packaging_name(packaging_name)
            
            # If still not found, assume bulk (1kg)
            if not weight_gm:
                weight_gm = 1000
            
            qty_kg = (supplied_qty * weight_gm) / 1000
            # Use target_product_id (mapped from alias) for aggregation
            dispatches_by_product[target_product_id] = dispatches_by_product.get(target_product_id, 0) + qty_kg
    
    # Add combo ingredient dispatches to their respective base products
    dispatches_by_product = add_combo_ingredient_dispatches(
        dispatches_by_product, all_dispatch_items, products, packaging_map
    )
    
    # Build closable products list
    closable_products = []
    
    # First, include all products that have existing status records for this date
    for product_id, existing in existing_map.items():
        product = next((p for p in products if p["id"] == product_id), None)
        if not product:
            continue
            
        product_name = product["name"]
        
        # Skip combo products from stock status - they shouldn't be tracked
        if is_combo_product(product_name):
            continue
        
        status = existing.get("status", "open")
        closing_qty = existing.get("closing_qty", None)
        
        # For opening_qty, ALWAYS use yesterday's closing if available
        # This ensures opening stock is correctly carried over from previous day
        if product_id in yesterday_map:
            opening_qty = yesterday_map[product_id].get("closing_qty", 0) or 0
        else:
            opening_qty = existing.get("opening_qty", 0) or 0
        
        # For OPEN entries, always use FRESH procurement and dispatch data (real-time sync)
        if status == "open":
            purchase_qty = round(purchases_by_product.get(product_id, 0), 2)
            dispatch_qty = round(dispatches_by_product.get(product_id, 0), 2)
            
            # Skip products with no activity (opening=0, purchase=0, dispatch=0)
            # Include products with non-zero dispatch (even negative for corrections)
            if opening_qty == 0 and purchase_qty == 0 and dispatch_qty == 0:
                continue
            
            # Update the stored entry with fresh data AND correct opening
            await db.daily_stock_status.update_one(
                {"id": existing["id"]},
                {"$set": {"purchase_qty": purchase_qty, "dispatch_qty": dispatch_qty, "opening_qty": opening_qty}}
            )
        else:
            # For CLOSED entries, also use fresh procurement data (prevents showing corrupted values)
            purchase_qty = round(purchases_by_product.get(product_id, 0), 2)
            dispatch_qty = round(dispatches_by_product.get(product_id, 0), 2)
        
        closable_products.append({
            "product_id": product_id,
            "product_name": product_name,
            "opening_qty": round(opening_qty, 2),
            "purchase_qty": round(purchase_qty, 2),
            "dispatch_qty": round(dispatch_qty, 2),
            "closing_qty": closing_qty,
            "status": status
        })
    
    # Then, add any products with activity that don't have existing status records
    for product in products:
        product_id = product["id"]
        if product_id in existing_map:
            continue  # Already added above
            
        product_name = product["name"]
        
        # Skip combo products from stock status - they shouldn't be tracked
        if is_combo_product(product_name):
            continue
        
        # Opening = yesterday's closing
        opening_qty = yesterday_map.get(product_id, {}).get("closing_qty", 0)
        
        # Purchase and dispatch quantities from today's transactions
        purchase_qty = round(purchases_by_product.get(product_id, 0), 2)
        dispatch_qty = round(dispatches_by_product.get(product_id, 0), 2)
        
        # Only include if there's activity (opening > 0, purchased, or dispatched)
        if opening_qty > 0 or purchase_qty > 0 or dispatch_qty > 0:
            closable_products.append({
                "product_id": product_id,
                "product_name": product_name,
                "opening_qty": round(opening_qty, 2),
                "purchase_qty": purchase_qty,
                "dispatch_qty": dispatch_qty,
                "closing_qty": None,
                "status": "open"
            })
    
    return closable_products


@router.get("/stock-status/wastage-dashboard")
async def get_wastage_dashboard(
    days: int = 7,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get wastage dashboard data with trends.
    
    Uses derive_fresh_wastage_for_date() helper for real-time recomputation
    from source collections (procurements, dispatches, stock status).
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Use custom dates if provided, otherwise use days parameter
    if from_date and to_date:
        start_date = from_date
        end_date = to_date
    else:
        end_date = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        start_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime('%Y-%m-%d')
    
    # Get unique dates with CLOSED stock status records in range
    closed_dates = await db.daily_stock_status.distinct(
        "date",
        {"date": {"$gte": start_date, "$lte": end_date}, "status": "closed"}
    )
    closed_dates = sorted(closed_dates)
    
    # Pre-load all products once for efficiency (exclude image_url to reduce transfer)
    all_products = await db.products.find({}, {"_id": 0, "image_url": 0}).to_list(500)
    
    # ========== Batch-prefetch wastage inputs once for the whole range ==========
    # Standalone mode re-reads every procurement and up to 10k historical stock rows
    # PER DAY, which times out on long ranges. Load each source once, then run the
    # helper in-memory per date. Grouping mirrors standalone mode exactly.
    packaging_variants = await db.qc_packaging.find({}, {"_id": 0}).to_list(100)
    packaging_map = {}
    for pv in packaging_variants:
        name = pv.get('name', '')
        name_lower = name.lower().strip()
        weight = pv.get('weight_gm') or extract_weight_from_packaging_name(name)
        if weight and weight > 0:
            packaging_map[name_lower] = weight
            if 'packet' in name_lower:
                packaging_map[name_lower.replace('packet', '').strip()] = weight
            number_match = re.search(r'^(\d+)\s*(gm|g)?', name_lower)
            if number_match:
                packaging_map[number_match.group(1)] = weight
    
    # "~" sorts after any ISO time suffix, so this covers "YYYY-MM-DD..." for end_date
    range_end = end_date + "~"
    
    procurements_by_date = {}
    for proc in await db.procurements.find(
        {"date": {"$gte": start_date, "$lte": range_end}}, {"_id": 0}
    ).to_list(None):
        proc_date = proc.get("date", "")
        proc_date_str = proc_date.strftime('%Y-%m-%d') if isinstance(proc_date, datetime) else str(proc_date)[:10]
        procurements_by_date.setdefault(proc_date_str, []).extend(proc.get("products", []))
    
    qc_dispatches_by_date = {}
    for dispatch in await db.qc_dispatches.find(
        {"dispatch_date": {"$gte": start_date, "$lte": range_end}}, {"_id": 0}
    ).to_list(None):
        qc_dispatches_by_date.setdefault((dispatch.get("dispatch_date") or "")[:10], []).append(dispatch)
    
    retailer_dispatches_by_date = {}
    for dispatch in await db.retailer_dispatches.find(
        {"dispatch_date": {"$gte": start_date, "$lte": range_end}}, {"_id": 0}
    ).to_list(None):
        retailer_dispatches_by_date.setdefault((dispatch.get("dispatch_date") or "")[:10], []).append(dispatch)
    
    # All statuses (standalone mode reads every record for the date)
    stock_status_by_date = {}
    for rec in await db.daily_stock_status.find(
        {"date": {"$in": closed_dates}}, {"_id": 0}
    ).to_list(None):
        stock_status_by_date.setdefault(rec.get("date"), []).append(rec)
    
    daily_cogs_by_date = {}
    for cogs in await db.daily_cogs.find(
        {"date": {"$in": closed_dates}},
        {"_id": 0, "product_name": 1, "daily_cogs": 1, "date": 1}
    ).to_list(None):
        pname = cogs.get("product_name", "")
        price = cogs.get("daily_cogs", 0) or 0
        if pname and price > 0:
            daily_cogs_by_date.setdefault(cogs.get("date"), {})[pname] = price
    
    # Historical fallback price is "latest purchase on or before this date" -
    # sweep once in date order and snapshot per closed date.
    historical_records = await db.daily_stock_status.find(
        {"date": {"$lte": end_date}, "purchase_qty": {"$gt": 0}},
        {"_id": 0, "product_id": 1, "purchase_qty": 1, "purchase_value": 1, "date": 1}
    ).sort("date", 1).to_list(None)
    historical_prices_by_date = {}
    running_prices = {}
    rec_idx = 0
    for date in closed_dates:
        while rec_idx < len(historical_records) and historical_records[rec_idx].get("date", "") <= date:
            rec = historical_records[rec_idx]
            rec_idx += 1
            pid = rec.get("product_id")
            pqty = rec.get("purchase_qty", 0) or 0
            if pid and pqty > 0:
                running_prices[pid] = (rec.get("purchase_value", 0) or 0) / pqty
        historical_prices_by_date[date] = dict(running_prices)
    
    prefetched_base = {
        "procurements_by_date": procurements_by_date,
        "qc_dispatches_by_date": qc_dispatches_by_date,
        "retailer_dispatches_by_date": retailer_dispatches_by_date,
        "stock_status_by_date": stock_status_by_date,
        "daily_cogs_by_date": daily_cogs_by_date,
        "packaging_map": packaging_map
    }
    
    # Aggregate by date and product using the shared helper
    daily_totals = {}
    product_totals = {}
    
    for date in closed_dates:
        # Call shared helper in batch mode (in-memory, no per-day DB reads)
        fresh_data = await derive_fresh_wastage_for_date(
            date, db, all_products,
            {**prefetched_base, "historical_prices": historical_prices_by_date[date]}
        )
        
        # Extract daily totals from helper
        dt = fresh_data["daily_totals"]
        daily_totals[date] = {
            "date": date,
            "total_wastage_kg": dt["total_wastage_kg"],
            "total_wastage_value": dt["total_wastage_value"],
            "total_input": dt["total_input"],
            "avg_wastage_percent": 0
        }
        
        # Calculate avg wastage percent
        if dt["total_input"] > 0:
            daily_totals[date]["avg_wastage_percent"] = round(
                (dt["total_wastage_kg"] / dt["total_input"]) * 100, 2
            )
        
        # Aggregate product totals from helper
        for pid, pdata in fresh_data["products"].items():
            product_name = pdata["product_name"]
            
            # Skip combo products
            if is_combo_product(product_name):
                continue
            
            # Only include CLOSED records
            if pdata["status"] != "closed":
                continue
            
            if product_name not in product_totals:
                product_totals[product_name] = {
                    "product_name": product_name,
                    "total_wastage_kg": 0,
                    "total_wastage_value": 0,
                    "total_input": 0,
                    "wastage_percent": 0,
                    "days_count": 0
                }
            
            product_totals[product_name]["total_wastage_kg"] += pdata["wastage_qty"]
            product_totals[product_name]["total_wastage_value"] += pdata["wastage_value"]
            product_totals[product_name]["total_input"] += pdata["opening_qty"] + pdata["purchase_qty"]
            product_totals[product_name]["days_count"] += 1
    
    # Round and calculate wastage_percent for each product
    for product_name in product_totals:
        total_input = product_totals[product_name]["total_input"]
        if total_input > 0:
            product_totals[product_name]["wastage_percent"] = round(
                (product_totals[product_name]["total_wastage_kg"] / total_input) * 100, 2
            )
        product_totals[product_name]["total_wastage_kg"] = round(product_totals[product_name]["total_wastage_kg"], 2)
        product_totals[product_name]["total_wastage_value"] = round(product_totals[product_name]["total_wastage_value"], 2)
    
    # Sort daily data by date
    daily_data = sorted(daily_totals.values(), key=lambda x: x["date"])
    
    # Top wastage products - sorted by wastage_percent descending
    product_data = sorted(product_totals.values(), key=lambda x: x["wastage_percent"], reverse=True)[:15]
    
    # Overall summary
    total_wastage_kg = sum(d["total_wastage_kg"] for d in daily_data)
    total_wastage_value = sum(d["total_wastage_value"] for d in daily_data)
    total_input = sum(d["total_input"] for d in daily_data)
    avg_daily_wastage = total_wastage_kg / len(daily_data) if daily_data else 0
    overall_wastage_percent = (total_wastage_kg / total_input * 100) if total_input > 0 else 0
    
    return {
        "period_days": days,
        "start_date": start_date,
        "end_date": end_date,
        "summary": {
            "total_wastage_kg": round(total_wastage_kg, 2),
            "total_wastage_value": round(total_wastage_value, 2),
            "avg_daily_wastage_kg": round(avg_daily_wastage, 2),
            "overall_wastage_percent": round(overall_wastage_percent, 2)
        },
        "daily_trend": daily_data,
        "top_wastage_products": product_data
    }

@router.get("/stock-status/yesterday-wastage")
async def get_yesterday_wastage(current_user: dict = Depends(get_current_user)):
    """Get product-wise wastage for previous day (includes closed entries and pending entries with calculated wastage)"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%d')
    
    # Get all stock status for yesterday (both closed and pending)
    yesterday_records = await db.daily_stock_status.find(
        {"date": yesterday},
        {"_id": 0}
    ).to_list(500)
    
    # Aggregate wastage by product (sum up QC + Retail entries for same product)
    product_wastage = {}
    
    for record in yesterday_records:
        product_name = record.get("product_name", "Unknown")
        product_id = record.get("product_id", "")
        
        # Get values
        wastage_qty = record.get("wastage_qty", 0) or 0
        opening_qty = record.get("opening_qty", 0) or 0
        purchase_qty = record.get("purchase_qty", 0) or 0
        purchase_value = record.get("purchase_value", 0) or 0
        dispatch_qty = record.get("dispatch_qty", 0) or 0
        closing_qty = record.get("closing_qty", 0) or 0
        status = record.get("status", "pending")
        
        # Calculate avg_price from current procurement data
        avg_price = purchase_value / purchase_qty if purchase_qty > 0 else 0
        
        # Calculate wastage_value dynamically based on current avg_price
        wastage_value = round(wastage_qty * avg_price, 2)
        
        # For pending entries, calculate potential wastage if not closed
        if status != "closed" and wastage_qty == 0:
            # Available = opening + purchase
            available = opening_qty + purchase_qty
            # If no closing recorded, estimate wastage as available - dispatch
            if available > 0 and closing_qty == 0:
                wastage_qty = max(0, available - dispatch_qty)
                # Estimate value using average procurement price
                wastage_value = round(wastage_qty * avg_price, 2)
        
        if wastage_qty > 0:
            if product_name not in product_wastage:
                product_wastage[product_name] = {
                    "product_name": product_name,
                    "product_id": product_id,
                    "opening_qty": 0,
                    "purchase_qty": 0,
                    "dispatch_qty": 0,
                    "closing_qty": 0,
                    "wastage_qty": 0,
                    "wastage_value": 0,
                    "status": status
                }
            
            # Aggregate values
            product_wastage[product_name]["opening_qty"] += opening_qty
            product_wastage[product_name]["purchase_qty"] += purchase_qty
            product_wastage[product_name]["dispatch_qty"] += dispatch_qty
            product_wastage[product_name]["closing_qty"] += closing_qty
            product_wastage[product_name]["wastage_qty"] += wastage_qty
            product_wastage[product_name]["wastage_value"] += wastage_value
            # Update status to closed if any entry is closed
            if status == "closed":
                product_wastage[product_name]["status"] = "closed"
    
    # Calculate wastage percent and avg_price
    wastage_products = []
    total_wastage_kg = 0
    total_wastage_value = 0
    
    for product_name, data in product_wastage.items():
        available = data["opening_qty"] + data["purchase_qty"]
        wastage_percent = (data["wastage_qty"] / available * 100) if available > 0 else 0
        avg_price = data["wastage_value"] / data["wastage_qty"] if data["wastage_qty"] > 0 else 0
        
        wastage_products.append({
            "product_name": product_name,
            "product_id": data["product_id"],
            "opening_qty": round(data["opening_qty"], 2),
            "purchase_qty": round(data["purchase_qty"], 2),
            "dispatch_qty": round(data["dispatch_qty"], 2),
            "closing_qty": round(data["closing_qty"], 2),
            "wastage_qty": round(data["wastage_qty"], 2),
            "wastage_value": round(data["wastage_value"], 2),
            "wastage_percent": round(wastage_percent, 1),
            "avg_price": round(avg_price, 2),
            "status": data["status"]
        })
        total_wastage_kg += data["wastage_qty"]
        total_wastage_value += data["wastage_value"]
    
    # Sort by wastage percent descending (highest wastage % first)
    wastage_products.sort(key=lambda x: x.get("wastage_percent", 0), reverse=True)
    
    return {
        "date": yesterday,
        "total_wastage_kg": round(total_wastage_kg, 2),
        "total_wastage_value": round(total_wastage_value, 2),
        "products": wastage_products
    }


@router.get("/stock-status/wastage-by-date")
async def get_wastage_by_date(
    date: str, 
    tab: str = "all",  # "all", "qc", or "retail"
    current_user: dict = Depends(get_current_user)
):
    """
    Get product-wise wastage for a specific date with QC/Retail tabs.
    
    Uses derive_fresh_wastage_for_date() helper for real-time recomputation
    from source collections (procurements, dispatches, stock status).
    
    Args:
        date: Date in YYYY-MM-DD format
        tab: "all" (default), "qc", or "retail" - filters wastage by channel
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Validate tab parameter
    tab = tab.lower()
    if tab not in ["all", "qc", "retail"]:
        tab = "all"
    
    # Call the shared helper for fresh wastage derivation
    fresh_data = await derive_fresh_wastage_for_date(date, db)
    
    # Build response from helper output
    wastage_products = []
    total_wastage_kg = 0  # Only Kg-tracked items
    total_wastage_value = 0
    
    # Track totals for all tabs (Kg only, Dozen excluded from Kg totals)
    all_wastage_kg = 0
    all_wastage_value = 0
    qc_wastage_kg = 0
    qc_wastage_value = 0
    retail_wastage_kg = 0
    retail_wastage_value = 0
    
    # Separate Dozen tracking
    all_wastage_dozen = 0
    
    for product_id, pdata in fresh_data["products"].items():
        product_name = pdata.get("product_name", "Unknown")
        product_unit = pdata.get("unit", "Kg")  # Get unit from helper output
        
        # Skip combo products from wastage-by-date
        if is_combo_product(product_name):
            continue
        
        # Get total wastage and QC/Retail breakdown
        total_wastage_qty = pdata.get("wastage_qty", 0)
        total_wastage_val = pdata.get("wastage_value", 0)
        qc_wq = pdata.get("qc_wastage_qty", 0)
        qc_wv = pdata.get("qc_wastage_value", 0)
        retail_wq = pdata.get("retail_wastage_qty", 0)
        retail_wv = pdata.get("retail_wastage_value", 0)
        
        # Accumulate overall totals
        # For Dozen products, track separately from Kg totals
        if product_unit == "Dozen":
            all_wastage_dozen += total_wastage_qty
        else:
            all_wastage_kg += total_wastage_qty
            qc_wastage_kg += qc_wq
            retail_wastage_kg += retail_wq
        all_wastage_value += total_wastage_val
        qc_wastage_value += qc_wv
        retail_wastage_value += retail_wv
        
        # Determine which wastage to show based on tab
        if tab == "qc":
            wastage_qty = qc_wq
            wastage_value = qc_wv
            dispatch_qty = pdata.get("qc_dispatch_qty", 0)
        elif tab == "retail":
            wastage_qty = retail_wq
            wastage_value = retail_wv
            dispatch_qty = pdata.get("retail_dispatch_qty", 0)
        else:  # "all"
            wastage_qty = total_wastage_qty
            wastage_value = total_wastage_val
            dispatch_qty = pdata.get("dispatch_qty", 0)
        
        # Only include products with wastage > 0 for selected tab
        if wastage_qty > 0:
            opening_qty = pdata.get("opening_qty", 0)
            purchase_qty = pdata.get("purchase_qty", 0)
            closing_qty = pdata.get("closing_qty", 0)
            status = pdata.get("status", "pending")
            
            # Calculate wastage percent (based on total available, not per-tab)
            available = opening_qty + purchase_qty
            wastage_percent = (wastage_qty / available * 100) if available > 0 else 0
            
            wastage_products.append({
                "product_name": product_name,
                "product_id": product_id,
                "unit": product_unit,  # Include unit for frontend rendering
                "opening_qty": round(opening_qty, 2),
                "purchase_qty": round(purchase_qty, 2),
                "dispatch_qty": round(dispatch_qty, 2),
                "closing_qty": round(closing_qty, 2),
                "cogs_price": round(pdata.get("cogs_price", 0), 2),
                "closing_value": round(closing_qty * pdata.get("cogs_price", 0), 2),
                "wastage_qty": round(wastage_qty, 2),
                "wastage_value": round(wastage_value, 2),
                "wastage_percent": round(wastage_percent, 1),
                "status": status,
                # Include QC/Retail breakdown for reference
                "qc_wastage_qty": round(qc_wq, 2),
                "qc_wastage_value": round(qc_wv, 2),
                "retail_wastage_qty": round(retail_wq, 2),
                "retail_wastage_value": round(retail_wv, 2)
            })
            
            # Accumulate response totals (only Kg items, Dozen excluded from Kg)
            if product_unit == "Dozen":
                pass  # Dozen not included in total_wastage_kg
            else:
                total_wastage_kg += wastage_qty
            total_wastage_value += wastage_value
    
    # Sort by wastage percent descending
    wastage_products.sort(key=lambda x: x.get("wastage_percent", 0), reverse=True)
    
    return {
        "date": date,
        "tab": tab,
        "total_wastage_kg": round(total_wastage_kg, 2),  # Kg items only
        "total_wastage_value": round(total_wastage_value, 2),
        # Separate Dozen totals
        "total_wastage_dozen": round(all_wastage_dozen, 2),
        # Include totals for all tabs (for tab headers) - Kg only
        "all_wastage_kg": round(all_wastage_kg, 2),
        "all_wastage_value": round(all_wastage_value, 2),
        "all_wastage_dozen": round(all_wastage_dozen, 2),
        "qc_wastage_kg": round(qc_wastage_kg, 2),
        "qc_wastage_value": round(qc_wastage_value, 2),
        "retail_wastage_kg": round(retail_wastage_kg, 2),
        "retail_wastage_value": round(retail_wastage_value, 2),
        "products": wastage_products
    }


@router.put("/stock-status/{status_id}")
async def update_stock_status(status_id: str, updates: dict, current_user: dict = Depends(get_current_user)):
    """Update a stock status entry"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Remove protected fields
    updates.pop("id", None)
    updates.pop("_id", None)
    updates.pop("date", None)
    updates.pop("product_id", None)
    
    # Get the current record to check if wastage needs recalculation
    current = await db.daily_stock_status.find_one({"id": status_id}, {"_id": 0})
    if not current:
        raise HTTPException(status_code=404, detail="Stock status not found")
    
    # Check if this is a closed entry and purchase/dispatch/closing changed
    fields_affecting_wastage = ['purchase_qty', 'dispatch_qty', 'closing_qty', 'opening_qty']
    needs_wastage_recalc = current.get("status") == "closed" and any(f in updates for f in fields_affecting_wastage)
    
    # Track if closing_qty changed for cascade to next day
    closing_qty_changed = "closing_qty" in updates and updates["closing_qty"] != current.get("closing_qty")
    new_closing_qty = updates.get("closing_qty", current.get("closing_qty", 0)) or 0
    
    # ===== CLOSING QTY VALIDATION =====
    closing_warning = None
    if "closing_qty" in updates:
        # Get values for validation
        opening_qty_val = updates.get("opening_qty", current.get("opening_qty", 0)) or 0
        purchase_qty_val = updates.get("purchase_qty", current.get("purchase_qty", 0)) or 0
        closing_qty_val = updates["closing_qty"]
        available_stock = opening_qty_val + purchase_qty_val
        product_name = current.get("product_name", "Unknown")
        
        if closing_qty_val > available_stock:
            # Calculate difference percentage
            if available_stock > 0:
                diff_pct = ((closing_qty_val - available_stock) / available_stock) * 100
            else:
                diff_pct = 100 if closing_qty_val > 0 else 0
            
            # Flag if difference > 10%
            if diff_pct > 10:
                closing_warning = f"{product_name}: closing {closing_qty_val:.2f} Kg exceeds available {available_stock:.2f} Kg (opening {opening_qty_val:.2f} + purchase {purchase_qty_val:.2f}) — please verify"
                logger.warning(f"[CLOSING_VALIDATION] {closing_warning}")
    
    if needs_wastage_recalc:
        # Get the updated values (use new value if provided, else keep current)
        opening_qty = updates.get("opening_qty", current.get("opening_qty", 0)) or 0
        purchase_qty = updates.get("purchase_qty", current.get("purchase_qty", 0)) or 0
        dispatch_qty = updates.get("dispatch_qty", current.get("dispatch_qty", 0)) or 0
        closing_qty = updates.get("closing_qty", current.get("closing_qty", 0)) or 0
        purchase_value = updates.get("purchase_value", current.get("purchase_value", 0)) or 0
        
        # Calculate new average price
        avg_price = purchase_value / purchase_qty if purchase_qty > 0 else current.get("avg_price", 0)
        
        # Recalculate wastage: Opening + Purchase - Dispatch - Closing
        new_wastage_qty = max(0, opening_qty + purchase_qty - dispatch_qty - closing_qty)
        total_input = opening_qty + purchase_qty
        new_wastage_pct = (new_wastage_qty / total_input * 100) if total_input > 0 else 0
        new_wastage_value = round(new_wastage_qty * avg_price, 2)
        
        # Add wastage fields to updates
        updates["wastage_qty"] = round(new_wastage_qty, 2)
        updates["wastage_value"] = new_wastage_value
        updates["wastage_percent"] = round(new_wastage_pct, 2)
        if avg_price > 0:
            updates["avg_price"] = round(avg_price, 2)
    
    result = await db.daily_stock_status.update_one(
        {"id": status_id},
        {"$set": updates}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Stock status not found")
    
    # CASCADE: If closing_qty changed, update next day's opening_qty
    next_day_updated = False
    if closing_qty_changed:
        current_date = current.get("date")
        product_id = current.get("product_id")
        
        if current_date and product_id:
            # Calculate next day's date
            try:
                from datetime import timedelta
                current_dt = datetime.strptime(current_date[:10], "%Y-%m-%d")
                next_date = (current_dt + timedelta(days=1)).strftime("%Y-%m-%d")
                
                # Find next day's stock status for the same product
                next_day_record = await db.daily_stock_status.find_one({
                    "product_id": product_id,
                    "date": next_date
                }, {"_id": 0})
                
                if next_day_record:
                    next_day_updates = {"opening_qty": round(new_closing_qty, 2)}
                    
                    # If next day is also closed, recalculate its wastage
                    if next_day_record.get("status") == "closed":
                        next_opening = new_closing_qty
                        next_purchase = next_day_record.get("purchase_qty", 0) or 0
                        next_dispatch = next_day_record.get("dispatch_qty", 0) or 0
                        next_closing = next_day_record.get("closing_qty", 0) or 0
                        next_avg_price = next_day_record.get("avg_price", 0) or 0
                        
                        # Recalculate wastage for next day
                        next_wastage_qty = max(0, next_opening + next_purchase - next_dispatch - next_closing)
                        next_total_input = next_opening + next_purchase
                        next_wastage_pct = (next_wastage_qty / next_total_input * 100) if next_total_input > 0 else 0
                        next_wastage_value = round(next_wastage_qty * next_avg_price, 2)
                        
                        next_day_updates["wastage_qty"] = round(next_wastage_qty, 2)
                        next_day_updates["wastage_value"] = next_wastage_value
                        next_day_updates["wastage_percent"] = round(next_wastage_pct, 2)
                    
                    await db.daily_stock_status.update_one(
                        {"id": next_day_record.get("id")},
                        {"$set": next_day_updates}
                    )
                    next_day_updated = True
                    logger.info(f"Cascaded closing_qty change to next day ({next_date}) for product {product_id}")
            except Exception as e:
                logger.error(f"Error cascading closing_qty to next day: {e}")
    
    response = {
        "message": "Stock status updated", 
        "wastage_recalculated": needs_wastage_recalc,
        "next_day_updated": next_day_updated
    }
    
    if closing_warning:
        response["warnings"] = [closing_warning]
    
    return response

@router.delete("/stock-status/{status_id}")
async def delete_stock_status(status_id: str, current_user: dict = Depends(get_current_user)):
    """Delete a stock status entry"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    result = await db.daily_stock_status.delete_one({"id": status_id})
    
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Stock status not found")
    
    return {"message": "Stock status deleted"}


@router.post("/admin/dedupe-qc-packaging")
async def dedupe_qc_packaging(current_user: dict = Depends(get_current_user)):
    """
    Deduplicate qc_packaging entries by lowercased name.
    For duplicates: keeps the newest (by updated_at or created_at), updates older rows' weight_gm
    to match canonical, then deletes older rows.
    
    Specific fix for known case:
    - 70bc8946-af68-4e7d-a43e-49f7c84fd7bd (70-80 gm Packet) - keep, set weight_gm=80
    - d9e3e3e7-a519-45df-9f7d-bf0671e26552 (70-80 gm packet) - delete
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    
    result = {
        "groups_processed": 0,
        "documents_deleted": 0,
        "documents_updated": 0,
        "details": []
    }
    
    # Fetch all qc_packaging documents
    all_packaging = await db.qc_packaging.find({}, {"_id": 0}).to_list(500)
    
    # Group by lowercased name
    groups = {}
    for p in all_packaging:
        name_lower = (p.get("name") or "").lower().strip()
        if name_lower not in groups:
            groups[name_lower] = []
        groups[name_lower].append(p)
    
    # Process groups with duplicates
    for name_lower, docs in groups.items():
        if len(docs) < 2:
            continue
        
        result["groups_processed"] += 1
        
        # Sort by updated_at (or created_at) descending - newest first
        def get_timestamp(d):
            ts = d.get("updated_at") or d.get("created_at") or ""
            return str(ts)
        
        docs_sorted = sorted(docs, key=get_timestamp, reverse=True)
        canonical = docs_sorted[0]
        canonical_weight = canonical.get("weight_gm")
        canonical_id = canonical.get("id")
        
        # Update canonical to ensure weight_gm is set correctly
        # For "70-80 gm" type names, use 80 (upper bound)
        if not canonical_weight or canonical_weight == 0:
            # Try to extract from name - use upper bound of range
            range_match = re.search(r'(\d+)\s*[-–]\s*(\d+)\s*(gm|g)?', name_lower)
            if range_match:
                canonical_weight = int(range_match.group(2))  # Use upper bound
            else:
                num_match = re.search(r'(\d+)\s*(gm|g)?', name_lower)
                if num_match:
                    canonical_weight = int(num_match.group(1))
        
        # For the known case "70-80 gm", ensure weight is 80
        if "70-80" in name_lower or "70 - 80" in name_lower:
            canonical_weight = 80
        
        # Update canonical document
        await db.qc_packaging.update_one(
            {"id": canonical_id},
            {"$set": {
                "weight_gm": canonical_weight,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }}
        )
        result["documents_updated"] += 1
        
        # Delete older duplicates
        older_docs = docs_sorted[1:]
        for old_doc in older_docs:
            old_id = old_doc.get("id")
            await db.qc_packaging.delete_one({"id": old_id})
            result["documents_deleted"] += 1
            result["details"].append({
                "action": "deleted",
                "name": old_doc.get("name"),
                "id": old_id,
                "canonical_id": canonical_id,
                "canonical_weight": canonical_weight
            })
    
    return result


# ============================================================================
# ============================================================================
# SECTION: VARIABLE & FIXED EXPENSES ROUTES - MOVED TO routes/expenses_new.py
# ============================================================================
# The following routes have been extracted to routes/expenses_new.py:
# VARIABLE EXPENSES:
# - GET /expenses/variable
# - POST /expenses/variable
# - PUT /expenses/variable/{expense_id}
# - DELETE /expenses/variable/{expense_id}
# - GET /expenses/variable/categories
# - POST /expenses/variable/migrate-to-settled
# FIXED EXPENSES:
# - GET /expenses/fixed
# - POST /expenses/fixed
# - PUT /expenses/fixed/{expense_id}
# - DELETE /expenses/fixed/{expense_id}
# - GET /expenses/fixed/categories
# - POST /expenses/fixed/generate-monthly
# Import: from routes import expenses_router
# Include: app.include_router(expenses_router, prefix="/api")
# ============================================================================

# ============================================================================
