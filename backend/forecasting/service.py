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

    # --- Step 2: build indent items ---
    tier = forecasts[0].get("retailer_tier", "New")
    model_used = forecasts[0].get("model_used", "unknown")

    # Group by product_id: unify variants (per user's earlier design decision)
    by_product = {}
    dormant_products = 0
    filtered_infrequent = 0
    alert_counts = {}

    for f in forecasts:
        alert = f.get("alert_flag", ALERT_NONE)
        alert_counts[alert] = alert_counts.get(alert, 0) + 1

        # Skip DORMANT recommendations (retailer has 5+ zero-sale days for this product)
        if alert == ALERT_DORMANT:
            dormant_products += 1
            continue

        # Filter out ad-hoc items — variants dispatched too infrequently
        # (< threshold of days in the recent window) should not appear in a
        # daily auto-indent. They're occasional orders, not routine demand.
        frequency = f.get("dispatch_frequency")
        if frequency is not None and frequency < DISPATCH_FREQUENCY_MIN_THRESHOLD:
            filtered_infrequent += 1
            continue

        pid = f["product_id"]
        pname = f.get("product_name") or ""

        # Defensive: guard against NaN/None slipping through
        def _num(v, default=0.0):
            try:
                x = float(v)
                if x != x or x in (float("inf"), float("-inf")):
                    return default
                return x
            except (TypeError, ValueError):
                return default

        qty = _num(f.get("forecast_qty"))
        qty_buffered = qty * (1.0 + AUTO_INDENT_BUFFER_PCT)

        if pid not in by_product:
            by_product[pid] = {
                "product_id": pid,
                "product_name": pname,
                "qty_total": 0.0,
                "variant_id": f.get("variant_id", ""),
                "variant_name": f.get("variant_name", ""),
                "forecast_lower": 0.0,
                "forecast_upper": 0.0,
                "model_used": f.get("model_used", model_used),
                "alert_flag": alert,
            }
        by_product[pid]["qty_total"] += qty_buffered
        by_product[pid]["forecast_lower"] += _num(f.get("forecast_lower"))
        by_product[pid]["forecast_upper"] += _num(f.get("forecast_upper"))
        # Keep first non-empty product name
        if not by_product[pid]["product_name"]:
            by_product[pid]["product_name"] = pname

    # Build indent items
    indent_items = []
    for pid, data in by_product.items():
        recommended = int(round(data["qty_total"]))
        if recommended < AUTO_INDENT_MIN_QTY:
            continue
        indent_items.append({
            "product_id":     data["product_id"],
            "product_name":   data["product_name"],
            "variant_id":     "",
            "variant_name":   "",
            "quantity":       recommended,
            "status":         "pending",
            "forecast_lower": round(data["forecast_lower"], 2),
            "forecast_upper": round(data["forecast_upper"], 2),
            "model_used":     data["model_used"],
        })

    if not indent_items:
        return {
            "success": False,
            "message": (
                f"Statistical model produced no positive recommendations for {retailer_name}. "
                f"(Dormant products skipped: {dormant_products}, "
                f"infrequent variants filtered: {filtered_infrequent}). "
                "This retailer may need manual review."
            ),
        }

    indent_items.sort(key=lambda x: x["product_name"])

    # --- Step 3: compose remarks with model metadata ---
    remarks_parts = [
        f"Auto-generated (v2 statistical model, tier={tier}, engine={model_used})",
    ]
    if fallback_used:
        remarks_parts.append("on-demand fallback")
    if dormant_products:
        remarks_parts.append(f"{dormant_products} dormant products skipped")
    if filtered_infrequent:
        remarks_parts.append(f"{filtered_infrequent} infrequent variants filtered")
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
) -> dict:
    """
    Generate an auto-indent for a single retailer for target_date.
    Selects engine based on FORECAST_ENGINE env var.

    Args:
        db: motor async database handle (routes pass their own)
        retailer: retailer document (must have 'id')
        target_date: date for which to build the indent
        today: reference date for settlement calc (default: date.today())

    Returns:
        dict {success, message, ...}
    """
    today = today or date.today()

    if FORECAST_ENGINE == "v1_weekday_avg":
        # Legacy engine (kept for instant rollback)
        from .legacy_v1 import generate_auto_indent_v1
        return await generate_auto_indent_v1(db, retailer, target_date)

    # Default: v2 statistical
    return await _generate_auto_indent_v2(db, retailer, target_date, today)
