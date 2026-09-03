"""
service.py - Vezlo Demand Forecasting v2

Public API surface consumed by FastAPI routes. All heavy pipeline work is
executed in a threadpool (via asyncio.to_thread) so the async event loop
stays responsive.

Strategy pattern: `FORECAST_ENGINE` env var selects between:
    - "v2_statistical" -> new ML pipeline (this module)
    - "v1_weekday_avg" -> legacy weekday-average logic (for rollback)

To upgrade to a v3 engine in future, add a new engine module and register it
here without touching the API layer.
"""
import asyncio
import logging
import uuid
from datetime import date, datetime, timezone, timedelta
from typing import Optional

from .config import (
    FORECAST_ENGINE, FORECAST_HORIZON_DAYS,
    COLLECTION_FORECASTS, COLLECTION_FORECAST_META,
    AUTO_INDENT_BUFFER_PCT, AUTO_INDENT_MIN_QTY,
    ALERT_DORMANT, ALERT_NONE,
    DISPATCH_FREQUENCY_MIN_THRESHOLD,
    RECENT_ACTIVITY_MIN_DAYS,
)
from .db import get_db

log = logging.getLogger(__name__)


def get_forecast_engine() -> str:
    """Return the currently-active engine identifier."""
    return FORECAST_ENGINE


# =============================================================================
# Batch pipeline (nightly cron)
# =============================================================================
def _run_daily_forecast_sync(today: Optional[date] = None) -> dict:
    """Full nightly pipeline (feature table + forecast generation)."""
    from .pipeline_feature_table import build_feature_table
    from .forecast_model import run_forecast

    today = today or date.today()
    started_at = datetime.now(timezone.utc)

    result_ft = build_feature_table(retailer_ids=None, today=today, replace_all=False)
    result_fc = run_forecast(retailer_ids=None, today=today, train_lgbm=True)

    finished_at = datetime.now(timezone.utc)
    duration = (finished_at - started_at).total_seconds()

    # Record run history for audit / rollback visibility
    db = get_db()
    run_doc = {
        "id": str(uuid.uuid4()),
        "run_type": "daily_full",
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "duration_sec": round(duration, 2),
        "today": str(today),
        "engine": FORECAST_ENGINE,
        "feature_table": result_ft,
        "forecast": result_fc,
    }
    db[COLLECTION_FORECAST_META].insert_one(run_doc)

    log.info(f"[DAILY_FORECAST] Completed in {duration:.1f}s. FT={result_ft}, FC={result_fc}")
    return {"feature_table": result_ft, "forecast": result_fc, "duration_sec": duration}


async def run_daily_forecast_pipeline(today: Optional[date] = None) -> dict:
    """Async wrapper for the nightly pipeline (offloads to threadpool)."""
    return await asyncio.to_thread(_run_daily_forecast_sync, today)


# =============================================================================
# On-demand forecast for a single retailer (fallback path)
# =============================================================================
async def _get_current_variants_map(db, retailer_id: str) -> dict:
    """
    For a given retailer, return a map of product_id -> {variant_id, variant_name}
    representing the MOST RECENTLY DISPATCHED variant per product.

    Auto-indent forecasts run at product level (to avoid variant fragmentation),
    but downstream flows (dispatch, procurement, invoicing) need the specific
    variant. So we attach the current-in-use variant to each indent item.

    If no dispatch exists for a product, returns empty strings for that entry.
    """
    pipeline = [
        {"$match": {"retailer_id": retailer_id}},
        {"$unwind": "$items"},
        {"$project": {
            "_id": 0,
            "product_id":   "$items.product_id",
            "variant_id":   {"$ifNull": ["$items.variant_id", ""]},
            "variant_name": {"$ifNull": ["$items.variant_name", ""]},
            "dispatch_date": "$dispatch_date",
        }},
        {"$sort": {"dispatch_date": -1}},
        {"$group": {
            "_id": "$product_id",
            "variant_id":   {"$first": "$variant_id"},
            "variant_name": {"$first": "$variant_name"},
            "last_dispatch_date": {"$first": "$dispatch_date"},
        }},
    ]
    docs = await db.retailer_dispatches.aggregate(pipeline).to_list(2000)
    return {
        d["_id"]: {
            "variant_id": d.get("variant_id") or "",
            "variant_name": d.get("variant_name") or "",
        }
        for d in docs
    }


def _run_on_demand_sync(retailer_id: str, target_date: date, today: date) -> dict:
    """
    On-demand forecast for a single retailer for a specific target_date.
    Extends the horizon dynamically if target_date is farther than 7 days.
    """
    from .pipeline_feature_table import build_feature_table
    from .forecast_model import run_forecast

    # Horizon needs to cover from tomorrow up to target_date
    days_ahead = max(FORECAST_HORIZON_DAYS, (target_date - today).days)
    days_ahead = max(days_ahead, 1)

    build_feature_table(retailer_ids=[retailer_id], today=today, replace_all=False)
    run_forecast(retailer_ids=[retailer_id], today=today, horizon=days_ahead, train_lgbm=False)
    return {"status": "ok", "horizon": days_ahead}


async def _run_on_demand(retailer_id: str, target_date: date, today: date) -> dict:
    return await asyncio.to_thread(_run_on_demand_sync, retailer_id, target_date, today)


# =============================================================================
# Auto-Indent generation (v2 engine)
# =============================================================================
async def _generate_auto_indent_v2(
    db,
    retailer: dict,
    target_date: date,
    today: date,
    extra_buffer_pct: float = 0.0,
) -> dict:
    """
    Build an indent for a retailer on target_date using the v2 statistical model.

    Flow:
        1. Look up vf_forecasts for (retailer_id, target_date).
        2. If missing/empty -> trigger on-demand pipeline for this retailer.
        3. Build indent items from forecast_qty, filtered by alert_flag rules.
    """
    retailer_id = retailer["id"]
    retailer_name = retailer.get("company_name") or retailer.get("name", "Unknown")

    target_iso = target_date.isoformat()

    # --- Step 1: try to read pre-computed forecasts ---
    forecasts = await db[COLLECTION_FORECASTS].find({
        "retailer_id": retailer_id,
        "forecast_date": target_iso,
    }).to_list(500)

    fallback_used = False
    if not forecasts:
        log.info(f"[AUTO_INDENT_V2] No pre-computed forecast for {retailer_name} on {target_iso}. Running on-demand.")
        await _run_on_demand(retailer_id, target_date, today)
        forecasts = await db[COLLECTION_FORECASTS].find({
            "retailer_id": retailer_id,
            "forecast_date": target_iso,
        }).to_list(500)
        fallback_used = True

    if not forecasts:
        return {
            "success": False,
            "message": (
                f"No forecast could be generated for {retailer_name} on {target_iso}. "
                "This retailer may have no dispatch history yet."
            ),
        }

    # Map product_id -> currently-in-use variant (for downstream dispatch/invoice)
    variants_map = await _get_current_variants_map(db, retailer_id)

    # --- Step 2: build indent items ---
    # NOTE: forecasts are now at PRODUCT LEVEL (variants collapsed in pipeline).
    # So each forecast row represents one product for one date.
    tier = forecasts[0].get("retailer_tier", "New")
    model_used = forecasts[0].get("model_used", "unknown")

    alert_counts = {}
    indent_items = []
    # Track filtered products (with reasons) so the UI can display them
    # in an expandable section for operator review.
    filtered_products = []   # each: {product_name, product_id, reason, ...}

    def _num(v, default=0.0):
        try:
            x = float(v)
            if x != x or x in (float("inf"), float("-inf")):
                return default
            return x
        except (TypeError, ValueError):
            return default

    for f in forecasts:
        alert = f.get("alert_flag", ALERT_NONE)
        alert_counts[alert] = alert_counts.get(alert, 0) + 1

        pname = f.get("product_name") or ""
        pid = f["product_id"]
        frequency = f.get("dispatch_frequency") or 0
        days_recent = int(f.get("days_dispatched_recent") or 0)
        days_last_7 = int(f.get("days_dispatched_last_7") or 0)
        qty_raw = _num(f.get("forecast_qty"))

        # --- DORMANT: skip completely (5+ consecutive settled zero-sale days) ---
        if alert == ALERT_DORMANT:
            filtered_products.append({
                "product_id":   pid,
                "product_name": pname,
                "reason":       "dormant",
                "reason_label": "Dormant (5+ zero-sale days)",
                "days_dispatched_30d": days_recent,
                "days_dispatched_7d":  days_last_7,
                "forecast_qty": round(qty_raw, 2),
                "alert_flag":   alert,
            })
            continue

        # --- Frequency filter with seasonality override ---
        # Include if EITHER:
        #   (a) 30-day frequency meets the routine threshold, OR
        #   (b) product was dispatched at least once in the last 7 days
        #       (recent activity => seasonal / newly active)
        keep_routine  = frequency >= DISPATCH_FREQUENCY_MIN_THRESHOLD
        keep_seasonal = days_last_7 >= RECENT_ACTIVITY_MIN_DAYS
        if not (keep_routine or keep_seasonal):
            filtered_products.append({
                "product_id":   pid,
                "product_name": pname,
                "reason":       "infrequent",
                "reason_label": (
                    f"Dispatched only {days_recent}/30 days "
                    f"and 0 in last 7 days"
                ),
                "days_dispatched_30d": days_recent,
                "days_dispatched_7d":  days_last_7,
                "forecast_qty": round(qty_raw, 2),
                "alert_flag":   alert,
            })
            continue

        # Compose total buffer: default safety margin + user-requested increase.
        # extra_buffer_pct is in percent (e.g. 10 => 10%).
        try:
            extra_frac = max(0.0, float(extra_buffer_pct)) / 100.0
        except (TypeError, ValueError):
            extra_frac = 0.0
        qty_buffered = qty_raw * (1.0 + AUTO_INDENT_BUFFER_PCT) * (1.0 + extra_frac)
        recommended = int(round(qty_buffered))
        if recommended < AUTO_INDENT_MIN_QTY:
            # Also record these — model predicted below min qty
            filtered_products.append({
                "product_id":   pid,
                "product_name": pname,
                "reason":       "below_min_qty",
                "reason_label": f"Forecast qty {qty_raw:.2f} rounds below minimum",
                "days_dispatched_30d": days_recent,
                "days_dispatched_7d":  days_last_7,
                "forecast_qty": round(qty_raw, 2),
                "alert_flag":   alert,
            })
            continue

        # Was this product kept via the seasonal override? Tag it in the item.
        is_seasonal = keep_seasonal and not keep_routine

        # Attach current-in-use variant so downstream flows (dispatch, procurement,
        # invoicing) work correctly. Forecast is product-level; variant is taken
        # from the retailer's most recent dispatch of this product.
        current_variant = variants_map.get(pid, {"variant_id": "", "variant_name": ""})

        indent_items.append({
            "product_id":     pid,
            "product_name":   pname,
            "variant_id":     current_variant["variant_id"],
            "variant_name":   current_variant["variant_name"],
            "quantity":       recommended,
            "status":         "pending",
            "forecast_lower": round(_num(f.get("forecast_lower")), 2),
            "forecast_upper": round(_num(f.get("forecast_upper")), 2),
            "model_used":     f.get("model_used", model_used),
            "dispatch_frequency": round(frequency, 3),
            "days_dispatched_7d": days_last_7,
            "is_seasonal_pick": is_seasonal,
        })

    # Build indent items
    # (items list is built in the loop above, no additional aggregation needed)

    # Split filtered_products by reason for the response / storage
    dormant_list    = [p for p in filtered_products if p["reason"] == "dormant"]
    infrequent_list = [p for p in filtered_products if p["reason"] == "infrequent"]
    below_min_list  = [p for p in filtered_products if p["reason"] == "below_min_qty"]
    seasonal_picks  = [it for it in indent_items if it.get("is_seasonal_pick")]

    if not indent_items:
        return {
            "success": False,
            "message": (
                f"Statistical model produced no positive recommendations for {retailer_name}. "
                f"(Dormant products skipped: {len(dormant_list)}, "
                f"infrequent products filtered: {len(infrequent_list)}, "
                f"below-min-qty: {len(below_min_list)}). "
                "This retailer may need manual review."
            ),
            "filtered_products": filtered_products,
        }

    indent_items.sort(key=lambda x: x["product_name"])

    # --- Step 3: compose remarks with model metadata ---
    remarks_parts = [
        f"Auto-generated (v2 statistical model, tier={tier}, engine={model_used})",
    ]
    if fallback_used:
        remarks_parts.append("on-demand fallback")
    try:
        _ebp = float(extra_buffer_pct or 0)
    except (TypeError, ValueError):
        _ebp = 0.0
    if _ebp > 0:
        remarks_parts.append(f"user buffer +{_ebp:.0f}%")
    if dormant_list:
        remarks_parts.append(f"{len(dormant_list)} dormant products skipped")
    if infrequent_list:
        remarks_parts.append(f"{len(infrequent_list)} infrequent products filtered")
    if seasonal_picks:
        remarks_parts.append(f"{len(seasonal_picks)} seasonal picks included")
    alert_summary = ", ".join(f"{k}:{v}" for k, v in alert_counts.items() if k != ALERT_NONE)
    if alert_summary:
        remarks_parts.append(f"alerts=[{alert_summary}]")

    new_indent = {
        "id": str(uuid.uuid4()),
        "retailer_id": retailer_id,
        "retailer_name": retailer_name,
        "indent_date": target_iso,
        "items": indent_items,
        "total_qty": sum(it["quantity"] for it in indent_items),
        "status": "pending",
        "remarks": " | ".join(remarks_parts),
        "is_auto_generated": True,
        "auto_indent_engine": "v2_statistical",
        "auto_indent_model": model_used,
        "auto_indent_tier": tier,
        # Full transparency: filtered products with reasons
        "filtered_products": filtered_products,
        "filtered_products_summary": {
            "dormant_count":    len(dormant_list),
            "infrequent_count": len(infrequent_list),
            "below_min_count":  len(below_min_list),
            "seasonal_picks":   len(seasonal_picks),
        },
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.retailer_indents.insert_one(new_indent)

    return {
        "success": True,
        "message": (
            f"Auto indent created for {retailer_name} with {len(indent_items)} products "
            f"(tier={tier}, model={model_used})"
        ),
        "retailer_name": retailer_name,
        "indent_id": new_indent["id"],
        "products_count": len(indent_items),
        "total_qty": new_indent["total_qty"],
        "engine": "v2_statistical",
        "model_used": model_used,
        "tier": tier,
        "fallback_used": fallback_used,
    }


# =============================================================================
# Public entrypoint (async)
# =============================================================================
async def generate_auto_indent_for_retailer(
    db,
    retailer: dict,
    target_date: date,
    today: Optional[date] = None,
    extra_buffer_pct: float = 0.0,
) -> dict:
    """
    Generate an auto-indent for a single retailer for target_date.
    Selects engine based on FORECAST_ENGINE env var.

    Args:
        db: motor async database handle (routes pass their own)
        retailer: retailer document (must have 'id')
        target_date: date for which to build the indent
        today: reference date for settlement calc (default: date.today())
        extra_buffer_pct: user-selected additional safety buffer on top of
            the default AUTO_INDENT_BUFFER_PCT (e.g. 10 => +10%).

    Returns:
        dict {success, message, ...}
    """
    today = today or date.today()

    if FORECAST_ENGINE == "v1_weekday_avg":
        # Legacy engine (kept for instant rollback)
        from .legacy_v1 import generate_auto_indent_v1
        return await generate_auto_indent_v1(db, retailer, target_date)

    # Default: v2 statistical
    return await _generate_auto_indent_v2(db, retailer, target_date, today,
                                          extra_buffer_pct=extra_buffer_pct)
