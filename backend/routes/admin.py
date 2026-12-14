"""
Admin Utility Routes - Auto-indent generation, Hindi names, Referral codes, etc.

Auto-Indent Engine (v2 statistical model):
    The auto-indent business logic now lives in /app/backend/forecasting/.
    This route is a thin async wrapper that delegates to the forecasting service.

Rollback path:
    Set env var FORECAST_ENGINE=v1_weekday_avg to instantly revert to the
    original weekday-average logic (preserved verbatim in forecasting/legacy_v1.py).
"""
from fastapi import APIRouter, HTTPException, Depends
from fastapi.responses import FileResponse, StreamingResponse
import io
import os
from dependencies import db, get_current_user, HINDI_PRODUCT_NAMES
from datetime import datetime, timezone, timedelta
import uuid
import random
import string

from forecasting import (
    generate_auto_indent_for_retailer,
    get_order_suggestions,
    run_daily_forecast_pipeline,
    get_forecast_engine,
)
from forecasting.config import FORECAST_HORIZON_DAYS, COLLECTION_FORECAST_META

router = APIRouter(prefix="/api", tags=["admin"])


# -----------------------------------------------------------------------------
# Admin-only: downloadable Markdown document explaining the retailer demand-
# forecasting engine (/app/backend/docs/forecasting.md).  No business logic,
# just serves the file as an attachment so users can read it offline / share
# it with stakeholders.  (Dec 2026, requested by product.)
# -----------------------------------------------------------------------------
@router.get("/admin/download/forecasting-doc")
async def download_forecasting_doc(current_user: dict = Depends(get_current_user)):
    if (current_user or {}).get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    doc_path = os.path.join(os.path.dirname(__file__), "..", "docs", "forecasting.md")
    doc_path = os.path.abspath(doc_path)
    if not os.path.exists(doc_path):
        raise HTTPException(status_code=404, detail="Forecasting doc not found on server")
    return FileResponse(
        doc_path,
        media_type="text/markdown",
        filename="vezlo-forecasting.md",
    )


# -----------------------------------------------------------------------------
# Admin-only: full export of vf_forecasts joined with actual retailer
# dispatches (and rejections) for every (retailer × product × variant × day).
# Streams an .xlsx file so the response starts immediately and a 20 MB
# workbook doesn't balloon pod memory.  (Dec 2026, requested by product.)
# -----------------------------------------------------------------------------
@router.get("/admin/download/forecast-vs-dispatch-xlsx")
async def download_forecast_vs_dispatch_xlsx(
    from_date: str = "",
    to_date: str = "",
    current_user: dict = Depends(get_current_user),
):
    if (current_user or {}).get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")

    # --- 1. retailer master lookup (zone / area / shop name) ---
    retailer_map = {}
    async for r in db.users.find(
        {"role": "retailer"},
        {"id": 1, "name": 1, "company_name": 1, "zone": 1, "area": 1, "_id": 0},
    ):
        retailer_map[r.get("id")] = r

    # --- 2. flatten every dispatch into a (retailer, product, variant, date) key ---
    # Product-level fallback key (no variant) is needed because some forecast
    # rows aggregate variants (variant_id == "").
    dispatch_map = {}             # exact variant match
    dispatch_product_map = {}     # product-level fallback
    dispatch_inv_map = {}         # for storing dispatch id so we can also expose it
    async for d in db.retailer_dispatches.find(
        {}, {"_id": 0, "retailer_id": 1, "dispatch_date": 1, "items": 1, "id": 1}
    ):
        rid = d.get("retailer_id") or ""
        dd_raw = d.get("dispatch_date") or ""
        dd = dd_raw[:10] if isinstance(dd_raw, str) else dd_raw.strftime("%Y-%m-%d")
        disp_id = d.get("id") or ""
        for it in (d.get("items") or []):
            pid = it.get("product_id") or ""
            vid = it.get("variant_id") or ""
            qty = float(it.get("supplied_qty") or 0)
            if qty <= 0:
                continue
            key_variant = (rid, pid, vid, dd)
            dispatch_map[key_variant] = dispatch_map.get(key_variant, 0.0) + qty
            key_prod = (rid, pid, dd)
            dispatch_product_map[key_prod] = dispatch_product_map.get(key_prod, 0.0) + qty
            # Keep the first dispatch id as a reference per key (one is enough; multiple
            # dispatches on the same day for the same product are rare).
            dispatch_inv_map.setdefault(key_variant, disp_id)
            dispatch_inv_map.setdefault(key_prod, disp_id)

    # --- 3. flatten rejections the same way ---
    rejection_map = {}             # variant-level qty
    rejection_prod_map = {}        # product-level fallback qty
    async for r in db.retailer_rejections.find(
        {},
        {
            "_id": 0,
            "retailer_id": 1,
            "rejection_date": 1,
            "product_id": 1,
            "variant_id": 1,
            "quantity": 1,
        },
    ):
        rid = r.get("retailer_id") or ""
        rd_raw = r.get("rejection_date") or ""
        rd = rd_raw[:10] if isinstance(rd_raw, str) else rd_raw.strftime("%Y-%m-%d")
        pid = r.get("product_id") or ""
        vid = r.get("variant_id") or ""
        qty = float(r.get("quantity") or 0)
        if qty <= 0:
            continue
        key_v = (rid, pid, vid, rd)
        rejection_map[key_v] = rejection_map.get(key_v, 0.0) + qty
        key_p = (rid, pid, rd)
        rejection_prod_map[key_p] = rejection_prod_map.get(key_p, 0.0) + qty

    # --- 4. build the workbook (xlsxwriter, constant_memory streaming) ---
    import xlsxwriter

    buf = io.BytesIO()
    # `nan_inf_to_errors` keeps NaN/Inf from blowing up the stream — the
    # forecast engine occasionally writes them for brand-new (retailer,
    # product) combos with zero history. (Dec 2026.)
    workbook = xlsxwriter.Workbook(buf, {
        "constant_memory": True,
        "in_memory": True,
        "nan_inf_to_errors": True,
    })
    header_fmt = workbook.add_format({"bold": True, "bg_color": "#059669", "font_color": "white", "border": 1})
    num_fmt    = workbook.add_format({"num_format": "0.00"})
    int_fmt    = workbook.add_format({"num_format": "0"})
    date_fmt   = workbook.add_format({"num_format": "yyyy-mm-dd"})
    text_fmt   = workbook.add_format({})

    sheet = workbook.add_worksheet("Forecast vs Dispatch")
    sheet.freeze_panes(1, 0)

    headers = [
        "Forecast Date", "Retailer", "Shop / Company", "Zone", "Area / Locality",
        "Retailer Tier", "Product", "Variant",
        "Forecast Qty", "Forecast Lower", "Forecast Upper",
        "Model Used", "Alert", "Zone Median",
        "Days Dispatched (last 7)", "Dispatch Frequency",
        "Rejection Rate 7d", "Pending Exposure",
        "Actual Dispatched Qty", "Rejected Qty", "Net Delivered Qty",
        "Qty Delta (Actual − Forecast)", "Last Dispatch Id",
        "Generated At",
    ]
    for col_idx, h in enumerate(headers):
        sheet.write(0, col_idx, h, header_fmt)
    col_widths = [12, 32, 32, 22, 22, 11, 28, 14, 10, 10, 10, 12, 20, 11, 20, 14, 14, 12, 16, 10, 14, 20, 32, 20]
    for col_idx, w in enumerate(col_widths):
        sheet.set_column(col_idx, col_idx, w)

    # --- 5. stream the forecast collection and write rows ---
    def _safe_float(v):
        """Coerce v to a finite float, defaulting to 0 for None/NaN/Inf."""
        try:
            f = float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0
        if f != f or f in (float("inf"), float("-inf")):
            return 0.0
        return f

    query = {}
    if from_date:
        query.setdefault("forecast_date", {})["$gte"] = from_date
    if to_date:
        query.setdefault("forecast_date", {})["$lte"] = to_date
    cursor = db.vf_forecasts.find(query, {"_id": 0}).sort([("forecast_date", -1), ("retailer_id", 1)])
    row_idx = 1
    async for f in cursor:
        rid = f.get("retailer_id") or ""
        pid = f.get("product_id") or ""
        vid = f.get("variant_id") or ""
        fdate = f.get("forecast_date") or ""
        retailer_doc = retailer_map.get(rid) or {}

        # Actual dispatch — prefer exact variant; fall back to product-level sum
        # when the forecast row aggregates variants (variant_id == "").
        actual = dispatch_map.get((rid, pid, vid, fdate))
        if actual is None and not vid:
            actual = dispatch_product_map.get((rid, pid, fdate))
        rejected = rejection_map.get((rid, pid, vid, fdate))
        if rejected is None and not vid:
            rejected = rejection_prod_map.get((rid, pid, fdate))
        disp_id = dispatch_inv_map.get((rid, pid, vid, fdate)) or dispatch_inv_map.get((rid, pid, fdate)) or ""

        forecast_qty = _safe_float(f.get("forecast_qty"))
        actual_qty_display = actual if actual is not None else None
        rejected_qty_display = rejected if rejected is not None else None
        net_delivered = None
        delta = None
        if actual_qty_display is not None:
            net_delivered = actual_qty_display - (rejected_qty_display or 0)
            delta = actual_qty_display - forecast_qty

        row = [
            (0, fdate, text_fmt),
            (1, retailer_doc.get("name") or f.get("retailer_name", ""), text_fmt),
            (2, retailer_doc.get("company_name") or "", text_fmt),
            (3, retailer_doc.get("zone") or f.get("zone", ""), text_fmt),
            (4, retailer_doc.get("area") or "", text_fmt),
            (5, f.get("retailer_tier") or "", text_fmt),
            (6, f.get("product_name") or "", text_fmt),
            (7, f.get("variant_name") or "", text_fmt),
            (8, forecast_qty, num_fmt),
            (9, _safe_float(f.get("forecast_lower")), num_fmt),
            (10, _safe_float(f.get("forecast_upper")), num_fmt),
            (11, f.get("model_used") or "", text_fmt),
            (12, f.get("alert_flag") or "", text_fmt),
            (13, _safe_float(f.get("zone_median")), num_fmt),
            (14, int(_safe_float(f.get("days_dispatched_last_7"))), int_fmt),
            (15, _safe_float(f.get("dispatch_frequency")), num_fmt),
            (16, _safe_float(f.get("rejection_rate_7d")), num_fmt),
            (17, _safe_float(f.get("pending_exposure")), num_fmt),
            (18, actual_qty_display if actual_qty_display is not None else "", num_fmt if actual_qty_display is not None else text_fmt),
            (19, rejected_qty_display if rejected_qty_display is not None else "", num_fmt if rejected_qty_display is not None else text_fmt),
            (20, net_delivered if net_delivered is not None else "", num_fmt if net_delivered is not None else text_fmt),
            (21, delta if delta is not None else "", num_fmt if delta is not None else text_fmt),
            (22, disp_id, text_fmt),
            (23, f.get("generated_at") or "", text_fmt),
        ]
        for col_idx, val, fmt in row:
            if val == "" or val is None:
                sheet.write_blank(row_idx, col_idx, None)
            else:
                sheet.write(row_idx, col_idx, val, fmt)
        row_idx += 1

    workbook.close()
    buf.seek(0)
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    filename = f"vezlo-forecast-vs-dispatch-{today_str}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/admin/generate-auto-indent")
async def generate_single_auto_indent(
    request: dict,
    current_user: dict = Depends(get_current_user)
):
    """
    Generate an auto-indent for a single retailer for a specific date.

    Uses the currently-active forecast engine (see FORECAST_ENGINE env var).
    """
    if current_user["role"] not in ["admin", "staff", "field_team"]:
        raise HTTPException(status_code=403, detail="Only admin, staff, or field team can generate auto indents")

    retailer_id = request.get("retailer_id")
    target_date_str = request.get("target_date")
    adjust_closing = bool(request.get("adjust_closing") or False)
    try:
        extra_buffer_pct = float(request.get("buffer_pct") or 0)
    except (TypeError, ValueError):
        extra_buffer_pct = 0.0

    if not retailer_id:
        raise HTTPException(status_code=400, detail="retailer_id is required")

    try:
        # Parse target date
        if target_date_str:
            target_date = datetime.strptime(target_date_str, "%Y-%m-%d").date()
        else:
            target_date = (datetime.now(timezone.utc) + timedelta(days=1)).date()

        # Field-team restriction: max 2 days out
        if current_user["role"] == "field_team":
            today_ref = datetime.now(timezone.utc).date()
            max_ft_date = today_ref + timedelta(days=2)
            if target_date > max_ft_date or target_date < today_ref:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Field-team auto-indent is restricted to today "
                        f"({today_ref}) up to {max_ft_date}. Requested: {target_date}."
                    ),
                )

        # Get retailer info
        retailer = await db.users.find_one({"id": retailer_id, "role": "retailer"}, {"_id": 0})
        if not retailer:
            raise HTTPException(status_code=404, detail="Retailer not found")

        retailer_name = retailer.get("company_name") or retailer.get("name", "Unknown")

        # Guard against duplicate auto-generated indent
        existing_indent = await db.retailer_indents.find_one({
            "retailer_id": retailer_id,
            "indent_date": target_date.isoformat(),
            "is_auto_generated": True,
        })
        if existing_indent:
            return {
                "success": False,
                "message": f"An auto-generated indent already exists for {retailer_name} on {target_date.isoformat()}. Delete it first to regenerate.",
            }

        # Delegate to forecasting service (engine-aware)
        result = await generate_auto_indent_for_retailer(
            db=db,
            retailer=retailer,
            target_date=target_date,
            extra_buffer_pct=extra_buffer_pct,
            adjust_closing=adjust_closing,
        )
        return result

    except HTTPException:
        raise
    except Exception as e:
        print(f"Error generating auto indent: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# Forecast pipeline admin endpoints (manual trigger + status)
# ============================================================================
# ============================================================================
# Order Suggestions (v2 model, no side effects)
#
# Powers the "pre-populated Create Order" UX in the Retailer and Field Team
# portals. Returns the same items that would be in an auto-indent, but does
# NOT insert into retailer_indents.
# ============================================================================
@router.get("/order-suggestions/{retailer_id}")
async def get_retailer_order_suggestions(
    retailer_id: str,
    target_date: str = None,
    buffer_pct: float = 0.0,
    current_user: dict = Depends(get_current_user),
):
    """
    Return v2 statistical model suggestions for a retailer on a given date.

    Auth:
        - Retailer role -> can only fetch for themselves
        - Admin / Staff / Field Team -> can fetch for any retailer
    """
    # --- Authorization ---
    role = current_user.get("role")
    if role == "retailer":
        if current_user.get("user_id") != retailer_id:
            raise HTTPException(status_code=403, detail="Retailers can only fetch their own suggestions")
    elif role not in ("admin", "staff", "field_team"):
        raise HTTPException(status_code=403, detail="Access denied")

    # --- Parse date ---
    try:
        if target_date:
            tgt = datetime.strptime(target_date, "%Y-%m-%d").date()
        else:
            tgt = (datetime.now(timezone.utc) + timedelta(days=1)).date()
    except ValueError:
        raise HTTPException(status_code=400, detail="target_date must be YYYY-MM-DD")

    # --- Fetch retailer ---
    retailer = await db.users.find_one({"id": retailer_id, "role": "retailer"}, {"_id": 0})
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found")

    try:
        result = await get_order_suggestions(
            db=db,
            retailer=retailer,
            target_date=tgt,
            extra_buffer_pct=buffer_pct,
        )
        # ------------------------------------------------------------------
        # Historical-average fallback
        # ------------------------------------------------------------------
        # The v2 statistical model deliberately filters out dormant, infrequent
        # and below-min products - which means retailers who add such products
        # manually get no "Suggested Qty" hint. To fill that gap we compute a
        # simple rolling-average per (product_id, variant_id) over this
        # retailer's last 30 days of indents and expose it as `historical_items`.
        # The frontend prefers the AI forecast first and falls back to this
        # bucket for anything the AI didn't cover.
        historical_items: list = []
        try:
            # Skip the retailer's own indent for the same target_date so the
            # suggestion isn't just a copy of what they're editing right now.
            window_end = tgt
            window_start = window_end - timedelta(days=30)
            past_docs = await db.retailer_indents.find(
                {
                    "retailer_id": retailer_id,
                    "indent_date": {
                        "$gte": window_start.isoformat(),
                        "$lt": window_end.isoformat() + "T23:59:59",
                    },
                },
                {"_id": 0, "indent_date": 1, "items": 1},
            ).to_list(500)

            # (product_id, variant_id) -> list of qtys observed (>0 only)
            hist_qtys: dict = {}
            hist_meta: dict = {}
            for doc in past_docs:
                # Ignore any indent whose date column matches target_date - that
                # would leak the row we're comparing against back into its own
                # suggestion.
                if str(doc.get("indent_date", ""))[:10] == tgt.isoformat():
                    continue
                for it in (doc.get("items") or []):
                    pid = it.get("product_id") or ""
                    if not pid:
                        continue
                    vid = it.get("variant_id") or ""
                    key = (pid, vid)
                    q = it.get("quantity") or 0
                    try:
                        qf = float(q)
                    except (TypeError, ValueError):
                        qf = 0.0
                    if qf <= 0:
                        continue
                    hist_qtys.setdefault(key, []).append(qf)
                    # Remember metadata for the response payload
                    if key not in hist_meta:
                        hist_meta[key] = {
                            "product_id": pid,
                            "product_name": it.get("product_name", ""),
                            "variant_id": vid,
                            "variant_name": it.get("variant_name", ""),
                        }

            # Any (product, variant) already covered by the AI forecast keeps
            # the AI number - do NOT overwrite it. `historical_items` only
            # carries products the AI didn't emit.
            ai_keys = {
                (it.get("product_id") or "", it.get("variant_id") or "")
                for it in (result.get("items") or [])
            }
            for key, qtys in hist_qtys.items():
                if key in ai_keys or not qtys:
                    continue
                avg = round(sum(qtys) / len(qtys))
                if avg <= 0:
                    continue
                meta = hist_meta.get(key, {})
                historical_items.append({
                    **meta,
                    "quantity": avg,
                    "source": "historical_avg",
                    "sample_size": len(qtys),
                })
        except Exception as _hist_err:
            # Historical fallback is a best-effort convenience; never fail the
            # main endpoint over it.
            import logging as _logging
            _logging.getLogger(__name__).warning(
                f"Historical fallback failed for retailer {retailer_id}: {_hist_err}"
            )
            historical_items = []

        return {
            "retailer_id": retailer_id,
            "retailer_name": retailer.get("company_name") or retailer.get("name", ""),
            "target_date": tgt.isoformat(),
            "engine": get_forecast_engine(),
            "historical_items": historical_items,
            **result,
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/admin/forecast-diagnostics")
async def forecast_diagnostics(
    query: str = None,
    target_date: str = None,
    current_user: dict = Depends(get_current_user),
):
    """
    Diagnose WHY a retailer isn't getting demand-forecast suggestions.

    Usage:
        GET /api/admin/forecast-diagnostics?query=jai%20bhawani
        GET /api/admin/forecast-diagnostics?query=<retailer_id>
        GET /api/admin/forecast-diagnostics?query=welcome%20super

    Returns a per-retailer JSON breakdown so admin can pinpoint the failure
    (missing user, no dispatch history, all products filtered as dormant/
    infrequent/below-min, forecast pipeline error, etc.).
    """
    from forecasting.config import (
        COLLECTION_FORECASTS,
        DISPATCH_FREQUENCY_MIN_THRESHOLD,
        RECENT_ACTIVITY_MIN_DAYS,
        AUTO_INDENT_BUFFER_PCT,
        AUTO_INDENT_MIN_QTY,
    )

    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Admin/staff only")
    if not query:
        raise HTTPException(status_code=400, detail="query required (retailer name or id)")

    try:
        if target_date:
            tgt = datetime.strptime(target_date, "%Y-%m-%d").date()
        else:
            tgt = (datetime.now(timezone.utc) + timedelta(days=1)).date()
    except ValueError:
        raise HTTPException(status_code=400, detail="target_date must be YYYY-MM-DD")

    # Find candidate retailers (fuzzy match on business_name / company_name / name / email / id)
    q = (query or "").strip()
    candidate_ids = set()

    # Exact id match
    async for r in db.retailers.find({"id": q}, {"id": 1}):
        candidate_ids.add(r["id"])
    async for u in db.users.find({"id": q, "role": "retailer"}, {"id": 1}):
        candidate_ids.add(u["id"])

    # Fuzzy match by name
    async for r in db.retailers.find({"$or": [
        {"business_name": {"$regex": q, "$options": "i"}},
        {"name":          {"$regex": q, "$options": "i"}},
        {"shop_name":     {"$regex": q, "$options": "i"}},
    ]}, {"id": 1}):
        candidate_ids.add(r["id"])
    async for u in db.users.find({"role": "retailer", "$or": [
        {"company_name": {"$regex": q, "$options": "i"}},
        {"name":         {"$regex": q, "$options": "i"}},
        {"email":        {"$regex": q, "$options": "i"}},
    ]}, {"id": 1}):
        candidate_ids.add(u["id"])

    if not candidate_ids:
        return {
            "query": q,
            "target_date": tgt.isoformat(),
            "candidates": [],
            "message": "No retailer matched query. Try full/partial business_name, email, or the retailer id."
        }

    thresholds = {
        "DISPATCH_FREQUENCY_MIN_THRESHOLD": DISPATCH_FREQUENCY_MIN_THRESHOLD,
        "RECENT_ACTIVITY_MIN_DAYS": RECENT_ACTIVITY_MIN_DAYS,
        "AUTO_INDENT_BUFFER_PCT": AUTO_INDENT_BUFFER_PCT,
        "AUTO_INDENT_MIN_QTY": AUTO_INDENT_MIN_QTY,
    }

    now = datetime.now(timezone.utc)
    tgt_iso = tgt.isoformat()
    thirty_ago = (tgt - timedelta(days=30)).isoformat()
    seven_ago = (tgt - timedelta(days=7)).isoformat()

    report = []
    for rid in candidate_ids:
        r_doc = await db.retailers.find_one({"id": rid}, {"_id": 0}) or {}
        u_doc = await db.users.find_one({"id": rid, "role": "retailer"}, {"_id": 0, "password": 0}) or {}

        # Dispatch history in last 30 days (qc_grns items that were dispatched to this retailer)
        # Look through retailer_indents to gauge activity
        indents_30 = await db.retailer_indents.count_documents({
            "retailer_id": rid,
            "indent_date": {"$gte": thirty_ago, "$lt": tgt_iso + "T23:59:59"},
        })
        indents_7 = await db.retailer_indents.count_documents({
            "retailer_id": rid,
            "indent_date": {"$gte": seven_ago, "$lt": tgt_iso + "T23:59:59"},
        })
        invoices_30 = await db.retailer_invoices.count_documents({
            "retailer_id": rid,
            "invoice_date": {"$gte": thirty_ago, "$lt": tgt_iso + "T23:59:59"},
        })

        # Forecasts already stored for target_date
        forecasts_stored = await db[COLLECTION_FORECASTS].count_documents({
            "retailer_id": rid,
            "forecast_date": tgt_iso,
        })

        # Try running suggestions with the actual computation path
        suggestion_result = None
        error_msg = None
        try:
            merged_retailer = {**(r_doc or {}), **(u_doc or {}), "id": rid}
            suggestion_result = await get_order_suggestions(
                db=db, retailer=merged_retailer, target_date=tgt, extra_buffer_pct=0.0,
            )
        except Exception as e:
            error_msg = f"{type(e).__name__}: {e}"

        # Historical fallback size (matches /order-suggestions/ fallback logic)
        historical_pids = set()
        past_docs = await db.retailer_indents.find(
            {
                "retailer_id": rid,
                "indent_date": {
                    "$gte": (tgt - timedelta(days=30)).isoformat(),
                    "$lt": tgt.isoformat() + "T23:59:59",
                },
            },
            {"_id": 0, "indent_date": 1, "items": 1},
        ).to_list(500)
        for d in past_docs:
            if str(d.get("indent_date", ""))[:10] == tgt_iso:
                continue
            for it in (d.get("items") or []):
                pid = it.get("product_id")
                try:
                    if pid and float(it.get("quantity") or 0) > 0:
                        historical_pids.add(pid)
                except (TypeError, ValueError):
                    pass

        # Summarize filtered products
        s = suggestion_result or {}
        summary = s.get("filtered_products_summary", {}) or {}
        first_filtered_examples = (s.get("filtered_products") or [])[:5]

        # DIAGNOSIS - text-based root cause
        diagnosis = []
        if not u_doc:
            diagnosis.append("USER_MISSING: no row in `users` collection with role=retailer for this id. Fix by seeding user record.")
        if not r_doc:
            diagnosis.append("RETAILER_MISSING: no row in `retailers` collection for this id.")
        if not s.get("success"):
            diagnosis.append(f"FORECAST_FAILED: {s.get('message','unknown')}")
        elif not s.get("items"):
            counts = summary
            if counts.get("dormant_count", 0) or counts.get("infrequent_count", 0) or counts.get("below_min_count", 0):
                diagnosis.append(
                    "ALL_FILTERED: forecast produced rows but every product was filtered out — "
                    f"{counts.get('dormant_count',0)} dormant, "
                    f"{counts.get('infrequent_count',0)} infrequent (dispatched <15% of days AND 0 last 7 days), "
                    f"{counts.get('below_min_count',0)} below-min-qty. Retailer probably has sparse or old dispatch history."
                )
            else:
                diagnosis.append("FORECAST_EMPTY: forecast succeeded but produced zero product rows. Likely no dispatch history at all.")
        else:
            diagnosis.append(f"OK: {len(s['items'])} AI suggestions ready.")
        if error_msg:
            diagnosis.append(f"EXCEPTION: {error_msg}")

        report.append({
            "retailer_id": rid,
            "in_retailers_collection": bool(r_doc),
            "in_users_collection_as_retailer": bool(u_doc),
            "business_name": r_doc.get("business_name") or u_doc.get("company_name") or u_doc.get("name"),
            "email": u_doc.get("email") or r_doc.get("email"),
            "is_active": r_doc.get("is_active", u_doc.get("is_active", "?")),
            "target_date": tgt_iso,
            "activity": {
                "indents_last_30_days": indents_30,
                "indents_last_7_days": indents_7,
                "invoices_last_30_days": invoices_30,
                "historical_products_last_30_days": len(historical_pids),
            },
            "forecast": {
                "stored_rows_for_target_date": forecasts_stored,
                "tier": s.get("tier"),
                "model_used": s.get("model_used"),
                "fallback_used": s.get("fallback_used"),
                "success": s.get("success"),
                "items_count": len(s.get("items", []) or []),
                "filtered_summary": summary,
                "first_filtered_examples": first_filtered_examples,
                "top_level_message": s.get("message"),
            },
            "diagnosis": diagnosis,
        })

    return {
        "query": q,
        "target_date": tgt_iso,
        "thresholds": thresholds,
        "candidates_found": len(report),
        "results": report,
    }


@router.post("/admin/rebuild-forecasts")
async def rebuild_forecasts(current_user: dict = Depends(get_current_user)):
    """
    Manually trigger the full nightly forecast pipeline (feature table + models).
    Runs synchronously - can take 10-60s depending on data volume.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin or staff can rebuild forecasts")

    try:
        result = await run_daily_forecast_pipeline()
        return {
            "success": True,
            "engine": get_forecast_engine(),
            "message": "Forecast pipeline completed",
            "details": result,
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/admin/cleanup-disabled-from-oct12")
async def cleanup_disabled_from_oct12(
    apply_changes: bool = False,
    current_user: dict = Depends(get_current_user),
):
    """One-time cleanup endpoint: strip catalogue-disabled products (e.g. the
    hidden flower SKUs) from the 2026-10-12 indents that were created before
    the shared `filter_disabled_catalogue_items` safety net was in place.

    Call with `?apply_changes=true` to actually mutate. Without it, returns a
    dry-run summary so the admin can preview what will change. Idempotent -
    safe to re-run.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")

    from datetime import datetime, timezone
    from utils.catalogue import get_disabled_catalogue_product_ids

    disabled = await get_disabled_catalogue_product_ids(db)

    indents = await db.retailer_indents.find(
        {"indent_date": {"$regex": "^2026-10-12"}},
        {"_id": 0, "id": 1, "retailer_name": 1, "items": 1, "revision_history": 1},
    ).to_list(5000)

    affected = []
    for ind in indents:
        bad = [it for it in (ind.get("items") or []) if it.get("product_id") in disabled]
        if bad:
            affected.append((ind, bad))

    summary = {
        "disabled_product_count": len(disabled),
        "oct12_indent_count": len(indents),
        "indents_with_disabled_items": len(affected),
        "preview": [
            {
                "indent_id": ind.get("id"),
                "retailer_name": ind.get("retailer_name"),
                "items_before": len(ind.get("items") or []),
                "to_remove": sorted({it.get("product_name") or "?" for it in bad}),
            }
            for ind, bad in affected[:50]
        ],
    }

    if not apply_changes or not affected:
        summary["applied"] = False
        return summary

    now_iso = datetime.now(timezone.utc).isoformat()
    cleaned = 0
    for ind, bad in affected:
        kept = [it for it in (ind.get("items") or []) if it.get("product_id") not in disabled]
        rev = list(ind.get("revision_history") or [])
        rev.append({
            "revised_at": now_iso,
            "revised_by": current_user.get("user_id") or "system",
            "revised_by_role": "admin",
            "revised_by_name": current_user.get("name") or "admin cleanup endpoint",
            "previous_item_count": len(ind.get("items") or []),
            "new_item_count": len(kept),
            "removed_product_ids": [it.get("product_id") for it in bad],
            "removed_product_names": sorted({it.get("product_name") or "?" for it in bad}),
            "reason": "catalogue_disabled_cleanup",
        })
        await db.retailer_indents.update_one(
            {"id": ind["id"]},
            {"$set": {"items": kept, "revision_history": rev}},
        )
        cleaned += 1

    summary["applied"] = True
    summary["cleaned"] = cleaned
    return summary


@router.get("/admin/forecast-status")
async def forecast_status(current_user: dict = Depends(get_current_user)):
    """
    Get status of the forecasting engine: active engine, last run details,
    forecast row counts, and tier breakdown.
    """
    if current_user["role"] not in ["admin", "staff", "field_team"]:
        raise HTTPException(status_code=403, detail="Access denied")

    try:
        # Last run
        last_run = await db[COLLECTION_FORECAST_META].find_one(
            {}, {"_id": 0}, sort=[("started_at", -1)]
        )

        # Forecast counts for tomorrow
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()
        forecast_count = await db.vf_forecasts.count_documents({"forecast_date": tomorrow})

        # Tier breakdown
        pipe = [
            {"$match": {"forecast_date": tomorrow}},
            {"$group": {"_id": "$retailer_tier", "count": {"$sum": 1}}},
        ]
        tier_breakdown = {}
        async for row in db.vf_forecasts.aggregate(pipe):
            tier_breakdown[row["_id"] or "Unknown"] = row["count"]

        # Alert breakdown
        pipe2 = [
            {"$match": {"forecast_date": tomorrow}},
            {"$group": {"_id": "$alert_flag", "count": {"$sum": 1}}},
        ]
        alert_breakdown = {}
        async for row in db.vf_forecasts.aggregate(pipe2):
            alert_breakdown[row["_id"] or "Unknown"] = row["count"]

        return {
            "engine": get_forecast_engine(),
            "horizon_days": FORECAST_HORIZON_DAYS,
            "last_run": last_run,
            "tomorrow_forecast_date": tomorrow,
            "tomorrow_forecast_rows": forecast_count,
            "tier_breakdown": tier_breakdown,
            "alert_breakdown": alert_breakdown,
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/admin/populate-hindi-names")
async def populate_hindi_product_names(current_user: dict = Depends(get_current_user)):
    """Populate Hindi names for all products in the database"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can populate Hindi names")
    
    try:
        products = await db.products.find({}).to_list(1000)
        updated_count = 0
        missing = []
        
        for product in products:
            name = product.get("name", "")
            product_id = product.get("id")
            
            if name in HINDI_PRODUCT_NAMES:
                hindi_name = HINDI_PRODUCT_NAMES[name]
                result = await db.products.update_one(
                    {"id": product_id},
                    {"$set": {"name_hi": hindi_name}}
                )
                if result.modified_count > 0:
                    updated_count += 1
            else:
                missing.append(name)
        
        return {
            "success": True,
            "updated_count": updated_count,
            "total_products": len(products),
            "missing_translations": missing[:10] if missing else [],
            "message": f"Updated {updated_count} products with Hindi names"
        }
    except Exception as e:
        print(f"Error populating Hindi names: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/admin/populate-referral-codes")
async def populate_retailer_referral_codes(current_user: dict = Depends(get_current_user)):
    """Populate referral codes for all retailers that don't have one"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can populate referral codes")
    
    try:
        # Find all retailers without referral codes
        retailers = await db.users.find({
            "role": "retailer",
            "$or": [
                {"referral_code": {"$exists": False}},
                {"referral_code": None},
                {"referral_code": ""}
            ]
        }).to_list(1000)
        
        updated_count = 0
        
        for retailer in retailers:
            # Generate unique 5-digit referral code
            referral_code = ''.join(random.choices(string.digits, k=5))
            
            # Make sure it's unique
            while await db.users.find_one({"referral_code": referral_code}):
                referral_code = ''.join(random.choices(string.digits, k=5))
            
            result = await db.users.update_one(
                {"id": retailer["id"]},
                {"$set": {"referral_code": referral_code}}
            )
            
            if result.modified_count > 0:
                updated_count += 1
        
        # Count total retailers
        total_retailers = await db.users.count_documents({"role": "retailer"})
        
        return {
            "success": True,
            "updated_count": updated_count,
            "total_retailers": total_retailers,
            "message": f"Generated referral codes for {updated_count} retailers"
        }
    except Exception as e:
        print(f"Error populating referral codes: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/admin/reset-all-referral-codes")
async def reset_all_retailer_referral_codes(current_user: dict = Depends(get_current_user)):
    """Reset ALL retailer referral codes to 5-digit format"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can reset referral codes")
    
    try:
        # Find ALL retailers
        retailers = await db.users.find({"role": "retailer"}).to_list(1000)
        
        updated_count = 0
        used_codes = set()
        
        for retailer in retailers:
            # Generate unique 5-digit referral code
            referral_code = ''.join(random.choices(string.digits, k=5))
            
            # Make sure it's unique (check both DB and already-assigned in this batch)
            while referral_code in used_codes or await db.users.find_one({"referral_code": referral_code, "id": {"$ne": retailer["id"]}}):
                referral_code = ''.join(random.choices(string.digits, k=5))
            
            used_codes.add(referral_code)
            
            result = await db.users.update_one(
                {"id": retailer["id"]},
                {"$set": {"referral_code": referral_code}}
            )
            
            if result.modified_count > 0:
                updated_count += 1
        
        return {
            "success": True,
            "updated_count": updated_count,
            "total_retailers": len(retailers),
            "message": f"Reset referral codes for {updated_count} retailers to 5-digit format"
        }
    except Exception as e:
        print(f"Error resetting referral codes: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# Z1: FIX RETAILER ID COLLISIONS - One-time data migration
# ============================================================================

@router.post("/admin/fix-retailer-id-collisions")
async def fix_retailer_id_collisions(
    request: dict,
    current_user: dict = Depends(get_current_user)
):
    """
    Z1: One-time migration to fix retailer_id collisions where multiple retailer_names
    share the same retailer_id. This is idempotent and safe to run multiple times.
    
    Args:
        request.dry_run: If True (default), returns planned remaps without writing.
                        Set to False to actually execute the migration.
    
    Returns:
        Detailed report of collisions found and remaps planned/executed.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can run this migration")
    
    dry_run = request.get("dry_run", True)
    
    # Collections that store retailer_id
    COLLECTIONS_WITH_RETAILER_ID = [
        "retailer_dispatches",
        "retailer_invoices", 
        "retailer_rejections",
        "retailer_indents",
        "retailer_payments",
        "retailer_credit_notes",
        "retailer_closing_inventory",
        "retailer_daily_requirements",
        "retailer_daily_sales",
        "retailer_grn",
        "retailer_inventory"
    ]
    
    from collections import defaultdict
    
    try:
        # Step 1: Scan retailer_dispatches to find collisions (has most data)
        all_docs = []
        for coll_name in ["retailer_dispatches", "retailer_invoices"]:
            coll = db[coll_name]
            docs = await coll.find({}, {"_id": 0, "retailer_id": 1, "retailer_name": 1}).to_list(50000)
            all_docs.extend(docs)
        
        # Group by retailer_id -> set of retailer_names
        id_to_names = defaultdict(lambda: defaultdict(int))
        for doc in all_docs:
            rid = doc.get("retailer_id", "")
            rname = doc.get("retailer_name", "")
            if rid and rname:
                id_to_names[rid][rname] += 1
        
        # Find collisions (retailer_id mapping to more than one name)
        collisions = {}
        for rid, names_dict in id_to_names.items():
            if len(names_dict) > 1:
                collisions[rid] = names_dict
        
        if not collisions:
            return {
                "success": True,
                "dry_run": dry_run,
                "message": "No collisions found. All retailer_ids map to unique names.",
                "collisions_found": 0,
                "remaps": []
            }
        
        # Step 2: Plan remaps - keep the name with most records on existing id
        remaps = []
        for old_id, names_dict in collisions.items():
            sorted_names = sorted(names_dict.items(), key=lambda x: -x[1])  # Descending by count
            keep_name, keep_count = sorted_names[0]
            
            for remap_name, remap_count in sorted_names[1:]:
                new_id = str(uuid.uuid4())
                remaps.append({
                    "old_retailer_id": old_id,
                    "retailer_name": remap_name,
                    "new_retailer_id": new_id,
                    "record_count": remap_count,
                    "keeping_on_old_id": keep_name
                })
        
        # Step 3: Count affected rows per collection for each remap
        remap_details = []
        for remap in remaps:
            old_id = remap["old_retailer_id"]
            rname = remap["retailer_name"]
            new_id = remap["new_retailer_id"]
            
            collection_counts = {}
            for coll_name in COLLECTIONS_WITH_RETAILER_ID:
                coll = db[coll_name]
                count = await coll.count_documents({
                    "retailer_id": old_id,
                    "retailer_name": rname
                })
                if count > 0:
                    collection_counts[coll_name] = count
            
            remap_details.append({
                **remap,
                "collections_affected": collection_counts,
                "total_rows": sum(collection_counts.values())
            })
        
        # Step 4: If not dry_run, execute the migration
        if not dry_run:
            migration_results = []
            
            for remap in remap_details:
                old_id = remap["old_retailer_id"]
                rname = remap["retailer_name"]
                new_id = remap["new_retailer_id"]
                
                result_entry = {
                    "retailer_name": rname,
                    "old_id": old_id,
                    "new_id": new_id,
                    "updates": {}
                }
                
                # Update all collections
                for coll_name in COLLECTIONS_WITH_RETAILER_ID:
                    coll = db[coll_name]
                    update_result = await coll.update_many(
                        {"retailer_id": old_id, "retailer_name": rname},
                        {"$set": {"retailer_id": new_id}}
                    )
                    if update_result.modified_count > 0:
                        result_entry["updates"][coll_name] = update_result.modified_count
                
                # Check if user master already has this retailer
                existing_user = await db.users.find_one({
                    "role": "retailer",
                    "$or": [
                        {"company_name": rname},
                        {"name": rname}
                    ]
                }, {"_id": 0})
                
                if existing_user:
                    # Update the existing user's id to the new one
                    await db.users.update_one(
                        {"id": existing_user["id"]},
                        {"$set": {"id": new_id}}
                    )
                    result_entry["user_master"] = f"Updated existing user {existing_user['id']} to {new_id}"
                else:
                    # Create a new user record
                    new_user = {
                        "id": new_id,
                        "email": f"{rname.lower().replace(' ', '_')}@placeholder.com",
                        "name": rname,
                        "company_name": rname,
                        "role": "retailer",
                        "status": "active",
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "password": "",  # No password - needs to be set
                        "commission_percentage": 0.0
                    }
                    await db.users.insert_one(new_user)
                    result_entry["user_master"] = f"Created new user with id {new_id}"
                
                migration_results.append(result_entry)
            
            return {
                "success": True,
                "dry_run": False,
                "message": f"Migration completed. Fixed {len(remaps)} retailer_id collisions.",
                "collisions_found": len(collisions),
                "remaps_executed": migration_results
            }
        
        # Dry run - just return the plan
        return {
            "success": True,
            "dry_run": True,
            "message": f"Found {len(collisions)} collisions affecting {len(remaps)} retailer names. Set dry_run=false to execute.",
            "collisions_found": len(collisions),
            "remaps_planned": remap_details,
            "collision_details": {
                rid[:8]: {name: count for name, count in names.items()}
                for rid, names in collisions.items()
            }
        }
    
    except Exception as e:
        import traceback
        print(f"Error in fix-retailer-id-collisions: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================================
# Actual Cashflow (bank-hit based, not obligation based)
# =============================================================================
@router.get("/cashflow/actual")
async def get_actual_cashflow(
    from_date: str,
    to_date: str,
    current_user: dict = Depends(get_current_user),
):
    """
    Real cash-based cashflow: sums of amounts that actually moved through the
    bank account within [from_date, to_date] inclusive.

    Inflows are dated by the payment_date on the payment record, not the
    invoice_date - so an invoice from last month that got settled today lands
    in today's inflow bucket.

    Outflows are dated the same way. Reimbursements to employees are the
    ONLY outflow booked for expenses that an employee paid out-of-pocket -
    the underlying procurement / variable-expense record itself is skipped
    to avoid double-counting (money hasn't left the company bank yet).

    Response shape is stable across the Dashboard's cashflow box and the
    Cashflow page's cash-basis row.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can view cashflow")

    # Normalise dates. We store payment_date as either a "YYYY-MM-DD" string
    # or a full ISO timestamp - handle both by comparing on the first 10 chars.
    def _in_range(d: str, lo: str, hi: str) -> bool:
        if not d:
            return False
        try:
            return lo <= str(d)[:10] <= hi
        except Exception:
            return False

    # ------------------------------------------------------------------
    # INFLOWS
    # ------------------------------------------------------------------
    retail_inflow_total = 0.0
    retail_inflow_count = 0
    async for rp in db.retailer_payments.find(
        {},
        {"_id": 0, "payment_date": 1, "amount": 1, "total_settled": 1, "retailer_name": 1, "invoice_number": 1},
    ):
        if not _in_range(rp.get("payment_date"), from_date, to_date):
            continue
        # `total_settled` covers credit adjustments + cash; fall back to `amount`
        # when it's missing on older rows.
        amt = float(rp.get("total_settled") or rp.get("amount") or 0)
        retail_inflow_total += amt
        retail_inflow_count += 1

    # QC (Ninjacart / Amazon) inflows. QC payments are tracked at the item
    # level inside each qc_grns doc via `items[].payment_received` + a
    # `items[].payment_date` (the date the payment actually hit the bank).
    qc_inflow_total = 0.0
    qc_inflow_count = 0
    async for grn in db.qc_grns.find(
        {"items.payment_received": True},
        {"_id": 0, "items": 1},
    ):
        for it in (grn.get("items") or []):
            if not it.get("payment_received"):
                continue
            if not _in_range(it.get("payment_date"), from_date, to_date):
                continue
            qc_inflow_total += float(it.get("amount") or 0)
            qc_inflow_count += 1

    inflows_total = retail_inflow_total + qc_inflow_total
    inflows_count = retail_inflow_count + qc_inflow_count

    # ------------------------------------------------------------------
    # OUTFLOWS
    # ------------------------------------------------------------------
    # 1) Procurement paid directly by the company (money leaves bank on payment_date)
    proc_company_total = 0.0
    proc_company_count = 0
    async for pp in db.procurement_payments.find(
        {},
        {"_id": 0, "payment_date": 1, "amount": 1, "paid_by_type": 1, "settlement_status": 1, "vendor_name": 1},
    ):
        if (pp.get("paid_by_type") or "").lower() != "company":
            continue
        if not _in_range(pp.get("payment_date"), from_date, to_date):
            continue
        proc_company_total += float(pp.get("amount") or 0)
        proc_company_count += 1

    # 2) Variable expenses paid by the company
    var_exp_total = 0.0
    var_exp_count = 0
    async for ve in db.variable_expenses.find(
        {},
        {"_id": 0, "payment_date": 1, "amount": 1, "paid_by_type": 1, "payment_status": 1, "settlement_status": 1, "settlement_date": 1, "category": 1},
    ):
        pbt = (ve.get("paid_by_type") or "").lower()
        pstatus = (ve.get("payment_status") or "").lower()
        # Treat missing paid_by_type as "company" (legacy rows) to stay
        # consistent with the obligation view.
        if pbt and pbt != "company":
            continue
        if pstatus != "paid":
            continue
        if not _in_range(ve.get("payment_date"), from_date, to_date):
            continue
        var_exp_total += float(ve.get("amount") or 0)
        var_exp_count += 1

    # 3) Fixed expenses paid by the company
    fix_exp_total = 0.0
    fix_exp_count = 0
    async for fe in db.fixed_expenses.find(
        {},
        {"_id": 0, "payment_date": 1, "amount": 1, "paid_by_type": 1, "status": 1, "settlement_status": 1, "settlement_date": 1, "category": 1},
    ):
        pbt = (fe.get("paid_by_type") or "").lower()
        st = (fe.get("status") or "").lower()
        if pbt and pbt != "company":
            continue
        if st != "paid":
            continue
        if not _in_range(fe.get("payment_date"), from_date, to_date):
            continue
        fix_exp_total += float(fe.get("amount") or 0)
        fix_exp_count += 1

    # 4) Labour payments
    labour_total = 0.0
    labour_count = 0
    async for lp in db.labour_payments.find(
        {},
        {"_id": 0, "payment_date": 1, "amount": 1, "labour_name": 1},
    ):
        if not _in_range(lp.get("payment_date"), from_date, to_date):
            continue
        labour_total += float(lp.get("amount") or 0)
        labour_count += 1

    # 5) Reimbursements to employees (employee paid vendor, company later
    #    reimbursed - THAT reimbursement is when money leaves the bank).
    reimb_total = 0.0
    reimb_count = 0
    reimb_var = 0.0
    reimb_fix = 0.0
    reimb_proc = 0.0

    async for ve in db.variable_expenses.find(
        {"paid_by_type": "employee"},
        {"_id": 0, "settlement_date": 1, "settlement_status": 1, "amount": 1, "paid_by": 1},
    ):
        if (ve.get("settlement_status") or "").lower() != "settled":
            continue
        if not _in_range(ve.get("settlement_date"), from_date, to_date):
            continue
        amt = float(ve.get("amount") or 0)
        reimb_var += amt
        reimb_total += amt
        reimb_count += 1

    async for fe in db.fixed_expenses.find(
        {"paid_by_type": "employee"},
        {"_id": 0, "settlement_date": 1, "settlement_status": 1, "amount": 1, "paid_by": 1},
    ):
        if (fe.get("settlement_status") or "").lower() != "settled":
            continue
        if not _in_range(fe.get("settlement_date"), from_date, to_date):
            continue
        amt = float(fe.get("amount") or 0)
        reimb_fix += amt
        reimb_total += amt
        reimb_count += 1

    # Procurement reimbursements: procurement_payments doesn't (currently)
    # carry a settlement_date, so we fall back to updated_at whenever the row
    # is marked as settled by an employee.
    async for pp in db.procurement_payments.find(
        {"paid_by_type": "employee"},
        {"_id": 0, "settlement_status": 1, "amount": 1, "settlement_date": 1, "updated_at": 1},
    ):
        if (pp.get("settlement_status") or "").lower() != "settled":
            continue
        d = pp.get("settlement_date") or pp.get("updated_at")
        if not _in_range(d, from_date, to_date):
            continue
        amt = float(pp.get("amount") or 0)
        reimb_proc += amt
        reimb_total += amt
        reimb_count += 1

    outflows_total = proc_company_total + var_exp_total + fix_exp_total + labour_total + reimb_total
    outflows_count = proc_company_count + var_exp_count + fix_exp_count + labour_count + reimb_count

    return {
        "from_date": from_date,
        "to_date": to_date,
        "inflows": {
            "total": round(inflows_total, 2),
            "retail_payments": round(retail_inflow_total, 2),
            "qc_payments": round(qc_inflow_total, 2),
            "count": inflows_count,
        },
        "outflows": {
            "total": round(outflows_total, 2),
            "procurement": round(proc_company_total, 2),
            "variable_expenses": round(var_exp_total, 2),
            "fixed_expenses": round(fix_exp_total, 2),
            "labour": round(labour_total, 2),
            "reimbursements": round(reimb_total, 2),
            "reimbursement_breakdown": {
                "variable_expenses": round(reimb_var, 2),
                "fixed_expenses": round(reimb_fix, 2),
                "procurement": round(reimb_proc, 2),
            },
            "count": outflows_count,
        },
        "net": round(inflows_total - outflows_total, 2),
    }


@router.post("/admin/rehome-dispatch")
async def rehome_dispatch_to_own_date_indent(request: dict, current_user: dict = Depends(get_current_user)):
    """
    One-time data fix: move a dispatch that was booked against an order of a DIFFERENT date
    onto a new order of its own date, so the two dispatches stop sharing one order.

    - Admin only. DRY RUN BY DEFAULT: pass {"dry_run": false} to apply.
    - Touches ONLY: a new indent (created), the dispatch's indent_id (+ rehomed_* markers) and
      the OLD indent's status. Never touches invoices, dispatch items/dates/amounts, stock, or
      the old indent's items/marked_done flags. No stock recalculation is triggered.
    - Refuses when anything is unexpected, and refuses a second run (idempotent).
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    dispatch_id = request.get("dispatch_id")
    dry_run = request.get("dry_run", True) is not False
    if not dispatch_id:
        raise HTTPException(status_code=400, detail="dispatch_id is required")

    dispatch = await db.retailer_dispatches.find_one({"id": dispatch_id}, {"_id": 0})
    if not dispatch:
        raise HTTPException(status_code=404, detail="Dispatch not found")
    if dispatch.get("rehomed_at"):
        raise HTTPException(status_code=409, detail=f"Already re-homed at {dispatch['rehomed_at']}; refusing to run twice")

    old_indent = await db.retailer_indents.find_one({"id": dispatch.get("indent_id")}, {"_id": 0})
    if not old_indent:
        raise HTTPException(status_code=404, detail="The dispatch's current indent was not found")

    day = str(dispatch.get("dispatch_date", ""))[:10]
    if not day:
        raise HTTPException(status_code=400, detail="Dispatch has no date")
    if str(old_indent.get("indent_date", ""))[:10] == day:
        raise HTTPException(status_code=400, detail="Dispatch is already on an indent of its own date; nothing to do")
    others = await db.retailer_dispatches.find(
        {"indent_id": old_indent["id"], "id": {"$ne": dispatch_id}}, {"_id": 0}
    ).to_list(100)
    if not others:
        raise HTTPException(status_code=400, detail="This is the only dispatch on its indent; refusing (not the shared-indent case)")
    clash = await db.retailer_indents.find_one({"retailer_id": dispatch["retailer_id"], "indent_date": day}, {"_id": 0, "id": 1})
    if clash:
        raise HTTPException(status_code=409, detail=f"An indent already exists for this retailer on {day} ({clash['id']}); refusing to guess")

    now = datetime.now(timezone.utc).isoformat()
    new_items = [
        {
            "product_id": it.get("product_id"),
            "product_name": it.get("product_name"),
            "variant_id": it.get("variant_id"),
            "variant_name": it.get("variant_name"),
            "quantity": it.get("supplied_qty", 0),
            "status": "dispatched",
        }
        for it in dispatch.get("items", []) if (it.get("supplied_qty") or 0) > 0
    ]
    new_indent = {
        "id": str(uuid.uuid4()),
        "retailer_id": dispatch["retailer_id"],
        "retailer_name": dispatch.get("retailer_name"),
        "indent_date": day,
        "items": new_items,
        "total_qty": sum(i["quantity"] for i in new_items),
        "status": "dispatched",
        "created_by": current_user.get("user_id"),
        "created_by_role": "admin",
        "remarks": f"Created by re-home of dispatch {dispatch_id} from indent {old_indent['id']}",
        "is_auto_generated": False,
        "created_at": now,
        "updated_at": now,
        "rehomed_from_indent_id": old_indent["id"],
    }

    # Old indent status recomputed from its REMAINING dispatches (same rule as dispatch delete)
    dispatched = {}
    for d in others:
        for it in d.get("items", []):
            dispatched[it.get("product_id")] = dispatched.get(it.get("product_id"), 0) + (it.get("supplied_qty") or 0)
    fully = all(dispatched.get(i.get("product_id"), 0) >= (i.get("quantity") or 0) for i in old_indent.get("items", []))
    old_new_status = "dispatched" if fully else "partial"

    plan = {
        "dry_run": dry_run,
        "new_indent": {"retailer": dispatch.get("retailer_name"), "indent_date": day, "status": "dispatched", "n_items": len(new_items), "total_qty": new_indent["total_qty"]},
        "dispatch": {"id": dispatch_id, "dispatch_date": day, "invoice_number": dispatch.get("invoice_number"), "indent_id_before": old_indent["id"], "indent_id_after": "(new indent)" if dry_run else new_indent["id"]},
        "old_indent": {"id": old_indent["id"], "indent_date": old_indent.get("indent_date"), "status_before": old_indent.get("status"), "status_after": old_new_status, "dispatches_remaining": [str(d.get("dispatch_date"))[:10] for d in others]},
        "untouched": ["invoices", "dispatch items/dates/amounts", "stock (no recalculation)", "old indent items and marked_done flags"],
    }
    if dry_run:
        return plan

    await db.retailer_indents.insert_one(dict(new_indent))
    try:
        await db.retailer_dispatches.update_one(
            {"id": dispatch_id, "indent_id": old_indent["id"]},
            {"$set": {"indent_id": new_indent["id"], "rehomed_at": now, "rehomed_by": current_user.get("user_id"), "rehomed_from_indent_id": old_indent["id"]}},
        )
        await db.retailer_indents.update_one({"id": old_indent["id"]}, {"$set": {"status": old_new_status}})
    except Exception:
        await db.retailer_indents.delete_one({"id": new_indent["id"]})
        raise
    plan["new_indent"]["id"] = new_indent["id"]
    return plan
