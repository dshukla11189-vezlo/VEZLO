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
    AUTO_INDENT_VARIANT_SPLIT_LOOKBACK_DAYS,
    AUTO_INDENT_VARIANT_SPLIT_MIN_SHARE,
)
from .db import get_db
from .weight_utils import extract_weight_from_variant, weight_grouping_key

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


# Placeholder pseudo-variants used when a dispatch is recorded in unit-count
# (Pieces / Packets) instead of the real weight variant. These are NOT real
# SKUs - they are aliases for the product itself, so we must merge them with
# their real weight-variant sibling when both appear on the same auto-indent.
_PSEUDO_UNIT_VARIANT_IDS = {"unit_piece", "unit_packet"}


def _dedupe_pseudo_variant_items(items: list, variants_map: dict) -> list:
    """Merge duplicate indent lines for the SAME product when at least one line
    has a pseudo unit variant (unit_piece / unit_packet).

    Real weight-variant duplicates (e.g. "500+ gm" + "1000+ gm" of Tomato)
    stay as separate lines - only pseudo-variant siblings get collapsed.

    When merging:
      * quantity = sum of the group
      * variant = first non-pseudo variant in the group (real weight variant),
                  falling back to variants_map[product_id] if all pseudo,
                  falling back to the first item's variant otherwise
      * flags (is_seasonal_pick / is_historical_fallback) are OR'd across group
    """
    if not items:
        return items

    # Group items in order of first appearance
    from collections import OrderedDict
    grouped = OrderedDict()
    for it in items:
        pid = it.get("product_id") or ""
        grouped.setdefault(pid, []).append(it)

    out = []
    for pid, group in grouped.items():
        if len(group) <= 1:
            out.extend(group)
            continue

        has_pseudo = any((it.get("variant_id") or "") in _PSEUDO_UNIT_VARIANT_IDS for it in group)
        if not has_pseudo:
            # Legitimate multi-variant case (e.g., 500+gm + 1000+gm) -> keep separate
            out.extend(group)
            continue

        # Merge: sum qty, pick canonical variant
        real_variants = [it for it in group if (it.get("variant_id") or "") not in _PSEUDO_UNIT_VARIANT_IDS]
        if real_variants:
            canonical = real_variants[0]
        else:
            # All pseudo - fall back to the current variant from variants_map, else first pseudo
            cur = (variants_map or {}).get(pid) or {}
            if cur.get("variant_id") and cur["variant_id"] not in _PSEUDO_UNIT_VARIANT_IDS:
                canonical = {**group[0], "variant_id": cur["variant_id"], "variant_name": cur.get("variant_name", "")}
            else:
                canonical = group[0]

        merged = {
            **canonical,
            "quantity": sum(int(it.get("quantity") or 0) for it in group),
            "is_seasonal_pick": any(bool(it.get("is_seasonal_pick")) for it in group),
        }
        if any(it.get("is_historical_fallback") for it in group):
            merged["is_historical_fallback"] = True
        out.append(merged)

    return out



async def _load_packaging_lookup(db) -> tuple:
    """Return (id -> name, normalized name -> [ids]) from qc_packaging."""
    docs = await db.qc_packaging.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(2000)
    id_to_name: dict = {}
    name_to_ids: dict = {}
    for d in docs:
        pid, name = d.get("id"), (d.get("name") or "").strip()
        if not pid or not name:
            continue
        id_to_name[pid] = name
        name_to_ids.setdefault(name.lower(), []).append(pid)
    return id_to_name, name_to_ids


def _consistent_variant(vid: str, vname: str, lookup: tuple) -> tuple:
    """
    Make a dispatch line's (variant_id, variant_name) agree with each other.

    Since 2026-09-25 some dispatch lines were saved with the right label and
    price but the pack code of a sibling pack (e.g. "1 Dozen" @65 stored under
    the Half Dozen id). The label is the reliable half, so when the id's own
    pack name means a different pack than the label, re-point the id to the
    single qc_packaging entry carrying that label. Lines whose id and label
    already mean the same pack (incl. "500 gm" vs "500+ gm") are left alone.
    """
    if not vname or vid in _PSEUDO_UNIT_VARIANT_IDS:
        return vid, vname
    id_to_name, name_to_ids = lookup
    id_name = id_to_name.get(vid, "")
    if id_name:
        if id_name.strip().lower() == vname.strip().lower():
            return vid, vname
        w_id, w_lbl = extract_weight_from_variant(id_name), extract_weight_from_variant(vname)
        if w_id and w_id == w_lbl:
            return vid, vname
    matches = name_to_ids.get(vname.strip().lower(), [])
    if len(matches) == 1:
        return matches[0], vname
    return vid, vname


async def _remap_order_variant_lines(
    db, items: list, products_by_id: Optional[dict] = None,
    packagings_by_id: Optional[dict] = None, ov_history: Optional[dict] = None,
) -> list:
    """Move lines keyed on an Order Variant id onto the real pack size
    (see utils/order_variant_packaging.py)."""
    from utils.order_variant_packaging import remap_order_variant_lines
    if packagings_by_id is None:
        pkgs = await db.qc_packaging.find({}, {"_id": 0}).to_list(5000)
        packagings_by_id = {p["id"]: p for p in pkgs if p.get("id")}
    if products_by_id is None:
        products_by_id = {
            p["id"]: p
            for p in await db.products.find(
                {"order_variants.0": {"$exists": True}},
                {"_id": 0, "id": 1, "order_variants": 1},
            ).to_list(5000)
            if p.get("id")
        }
    catalogue_by_pid = {
        c["product_id"]: c
        for c in await db.retailer_catalogue.find(
            {}, {"_id": 0, "product_id": 1, "variants": 1}
        ).to_list(5000)
        if c.get("product_id")
    }
    return remap_order_variant_lines(
        items, products_by_id, catalogue_by_pid, packagings_by_id, ov_history,
    )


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
    lookup = await _load_packaging_lookup(db)
    out = {}
    for d in docs:
        vid, vname = _consistent_variant(d.get("variant_id") or "", d.get("variant_name") or "", lookup)
        out[d["_id"]] = {"variant_id": vid, "variant_name": vname}
    return out


def _merge_close_weight_clusters(wgroups: dict, max_gap_gm: int = 300) -> dict:
    """
    Collapse weight clusters that sit close together (e.g. a product recorded
    as 200g/250g/300-350g on different days is one real pack size with a
    drifting label) into a single cluster, using the same max_gap_gm rule as
    merge_close_weight_variants (routes/retailer_portal.py, plan-based
    indent) so both code paths agree on "how close counts as the same SKU".
    Clusters with no extractable weight (novariant:<id> keys, piece/packet
    style products) are left untouched here.
    """
    weighted = []
    unweighted = []
    for wkey, c in wgroups.items():
        if wkey.startswith("novariant:"):
            unweighted.append((wkey, c))
            continue
        grams = int(wkey[:-1])  # "500g" -> 500
        weighted.append((grams, wkey, c))
    weighted.sort(key=lambda t: t[0])

    merged: dict = {}
    cluster_acc: list = []

    def _flush():
        if not cluster_acc:
            return
        total_qty = sum(c["qty"] for _, _, c in cluster_acc)
        # Representative label = the sub-cluster dispatched most recently.
        rep = max(cluster_acc, key=lambda t: t[2]["last_date"])
        merged[rep[1]] = {
            "qty": total_qty,
            "variant_id": rep[2]["variant_id"],
            "variant_name": rep[2]["variant_name"],
            "last_date": rep[2]["last_date"],
        }

    for grams, wkey, c in weighted:
        if not cluster_acc:
            cluster_acc = [(grams, wkey, c)]
            continue
        prev_grams = cluster_acc[-1][0]
        if grams - prev_grams <= max_gap_gm:
            cluster_acc.append((grams, wkey, c))
        else:
            _flush()
            cluster_acc = [(grams, wkey, c)]
    _flush()

    for wkey, c in unweighted:
        merged[wkey] = c
    return merged


async def _get_active_variant_splits(db, retailer_id: str, today: date) -> dict:
    """
    For each product, cluster the retailer's recent real dispatches by
    normalized pack weight and return each cluster's share of recent qty.

    Auto-indent forecasts run at PRODUCT level (AGGREGATE_AT_PRODUCT_LEVEL,
    see pipeline_feature_table._collapse_to_product_level) to avoid variant
    fragmentation in the model. But a retailer who genuinely orders two
    distinct pack sizes of the same product (e.g. Onion 500g AND 1000g,
    both dispatched regularly) still needs two indent lines. This looks at
    real dispatches in the last AUTO_INDENT_VARIANT_SPLIT_LOOKBACK_DAYS days
    to recover which pack sizes are actually in use and in what proportion,
    so the caller can split a single product-level forecast_qty back across
    them. A product with only one real pack size returns a single 100%-share
    cluster (no line-count change for the common case).
    """
    since_iso = (today - timedelta(days=AUTO_INDENT_VARIANT_SPLIT_LOOKBACK_DAYS)).isoformat()
    pipeline = [
        {"$match": {"retailer_id": retailer_id, "dispatch_date": {"$gte": since_iso}}},
        {"$unwind": "$items"},
        {"$project": {
            "_id": 0,
            "product_id":   "$items.product_id",
            "variant_id":   {"$ifNull": ["$items.variant_id", ""]},
            "variant_name": {"$ifNull": ["$items.variant_name", ""]},
            "qty":          {"$ifNull": ["$items.supplied_qty", "$items.indent_qty"]},
            "dispatch_date": "$dispatch_date",
        }},
    ]
    docs = await db.retailer_dispatches.aggregate(pipeline).to_list(20000)
    lookup = await _load_packaging_lookup(db)

    # product_id -> weight_key -> {qty, variant_id, variant_name, last_date}
    clusters: dict = {}
    for d in docs:
        pid = d.get("product_id") or ""
        if not pid:
            continue
        try:
            qty = float(d.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0.0
        if qty <= 0:
            continue
        vid, vname = _consistent_variant(d.get("variant_id") or "", d.get("variant_name") or "", lookup)
        wkey = extract_weight_from_variant(vname) or f"novariant:{vid}"
        dd = str(d.get("dispatch_date") or "")
        bucket = clusters.setdefault(pid, {})
        c = bucket.setdefault(wkey, {"qty": 0.0, "variant_id": vid, "variant_name": vname, "last_date": dd})
        c["qty"] += qty
        if dd >= c["last_date"]:
            c["last_date"] = dd
            c["variant_id"] = vid
            c["variant_name"] = vname

    result: dict = {}
    for pid, wgroups in clusters.items():
        wgroups = _merge_close_weight_clusters(wgroups)
        total = sum(c["qty"] for c in wgroups.values())
        if total <= 0:
            continue
        splits = [
            {
                "variant_id": c["variant_id"],
                "variant_name": c["variant_name"],
                "share": c["qty"] / total,
            }
            for c in wgroups.values()
        ]
        splits.sort(key=lambda s: s["share"], reverse=True)
        result[pid] = splits
    return result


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
# Suggestions helper (used by both auto-indent creation and order-suggestions endpoint)
# =============================================================================
async def _compute_order_suggestions(
    db,
    retailer: dict,
    target_date: date,
    today: date,
    extra_buffer_pct: float = 0.0,
) -> dict:
    """
    Compute the forecast-based product suggestions for a retailer on target_date.

    This is a READ-ONLY helper — it does NOT create an indent. Used both by:
      * Auto-Indent creation flow (which then inserts a retailer_indents doc)
      * Retailer/FT "Create Order" pre-population (returns suggestions to UI)

    Returns:
        {
          success: bool,
          items: [ {product_id, product_name, variant_id, variant_name,
                    quantity, forecast_lower, forecast_upper, model_used,
                    dispatch_frequency, days_dispatched_7d, is_seasonal_pick} ],
          filtered_products: [ ... ],
          filtered_products_summary: { ... },
          tier: str,
          model_used: str,
          fallback_used: bool,
          alert_counts: dict,
          message: str (only on failure),
        }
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
        log.info(f"[SUGGESTIONS] No pre-computed forecast for {retailer_name} on {target_iso}. Running on-demand.")
        await _run_on_demand(retailer_id, target_date, today)
        forecasts = await db[COLLECTION_FORECASTS].find({
            "retailer_id": retailer_id,
            "forecast_date": target_iso,
        }).to_list(500)
        fallback_used = True

    if not forecasts:
        # Distinguish "genuinely no dispatch history" from "pipeline errored
        # for this retailer". Both surface as an empty forecasts collection,
        # but the actionable diagnosis is very different.
        # Signal we look for: any settled qc_grn dispatch OR retailer_indent
        # in the last 30 days. If either exists, this is a compute failure.
        has_dispatch_signal = False
        try:
            window_start_iso = (target_date - timedelta(days=30)).isoformat()
            indent_hint = await db.retailer_indents.find_one(
                {
                    "retailer_id": retailer_id,
                    "indent_date": {
                        "$gte": window_start_iso,
                        "$lt": target_iso + "T23:59:59",
                    },
                },
                {"_id": 0, "id": 1},
            )
            if indent_hint:
                has_dispatch_signal = True
            else:
                grn_hint = await db.qc_grns.find_one(
                    {"items.retailer_id": retailer_id},
                    {"_id": 0, "id": 1},
                )
                has_dispatch_signal = bool(grn_hint)
        except Exception:
            has_dispatch_signal = False

        if has_dispatch_signal:
            message = (
                f"Forecast pipeline produced no rows for {retailer_name} on {target_iso}, "
                "but recent dispatch/indent activity was found. This usually means the model "
                "raised an error for every product group for this retailer — check backend "
                "logs for lines starting with '[FORECAST] Group failed retailer=...'. "
                "A historical-average fallback will be attempted downstream."
            )
        else:
            message = (
                f"No forecast could be generated for {retailer_name} on {target_iso}. "
                "This retailer has no dispatch or indent history in the last 30 days."
            )

        log.info(f"[SUGGESTIONS] Empty forecast for {retailer_name}: "
                 f"has_dispatch_signal={has_dispatch_signal}")

        return {
            "success": False,
            "message": message,
            "items": [],
            "filtered_products": [],
            "filtered_products_summary": {},
            "tier": "Unknown",
            "model_used": "none",
            "fallback_used": fallback_used,
            "compute_error_suspected": has_dispatch_signal,
        }

    # Map product_id -> currently-in-use variant (for downstream dispatch/invoice)
    variants_map = await _get_current_variants_map(db, retailer_id)
    # Map product_id -> [{variant_id, variant_name, share}] so a product that
    # is genuinely ordered in more than one real pack size gets split back
    # into separate lines instead of collapsing to whichever was dispatched
    # most recently (see _get_active_variant_splits docstring).
    variant_splits_map = await _get_active_variant_splits(db, retailer_id, today)

    # Order Variant rollup (Feb 2026): roll every actual-variant split up
    # to the product's Order Variant(s). Auto-indent lines are keyed on
    # the Order Variant, not the actual weight grade.
    from utils.order_variant_rollup import rollup_to_order_variant
    pkgs = await db.qc_packaging.find({}, {"_id": 0}).to_list(5000)
    packagings_by_id = {p["id"]: p for p in pkgs if p.get("id")}
    products_cursor = db.products.find(
        {},
        {"_id": 0, "id": 1, "order_variants": 1, "order_variant_rollup_overrides": 1},
    )
    products_by_id = {}
    async for prod in products_cursor:
        if prod.get("id"):
            products_by_id[prod["id"]] = prod

    # Roll each product's actual-variant splits up to its Order Variants.
    # Multiple actual variants that roll up to the same OV collapse into one
    # line. Products without configured order_variants fall through to the
    # legacy actual-variant lines (back-compat).
    order_variant_splits_map: dict = {}
    # (pid, order_variant_id) -> real pack-size splits that rolled into it,
    # used to map the OV line back to a pack size before it is emitted.
    ov_history: dict = {}
    for pid, splits in variant_splits_map.items():
        prod = products_by_id.get(pid)
        if not prod or not prod.get("order_variants"):
            order_variant_splits_map[pid] = splits
            continue
        rolled: dict = {}
        for s in splits:
            r = rollup_to_order_variant(
                s.get("variant_id") or "",
                s.get("variant_name") or "",
                prod,
                packagings_by_id=packagings_by_id,
            )
            if not r:
                # Fallback to actual variant (shouldn't happen when prod has order_variants).
                ov_id, ov_name = s.get("variant_id") or "", s.get("variant_name") or ""
            else:
                ov_id, ov_name, _ = r
                ov_history.setdefault((pid, ov_id), []).append(s)
            agg = rolled.setdefault(ov_id, {
                "variant_id": ov_id,
                "variant_name": ov_name,
                "share": 0.0,
            })
            agg["share"] += float(s.get("share") or 0)
        total = sum(a["share"] for a in rolled.values()) or 1.0
        order_variant_splits_map[pid] = sorted(
            [{"variant_id": a["variant_id"], "variant_name": a["variant_name"],
              "share": a["share"] / total}
             for a in rolled.values()],
            key=lambda s: s["share"], reverse=True,
        )

    # Also force a baseline Order Variant line for every product that has
    # an order_variants list but no dispatch history yet (so a product set
    # up today with 0 dispatches still appears as 1 line in Auto Indent).
    # Additionally track MANUAL Order Variants added within the last 7 days
    # on products that DO have history for other OVs - these need a
    # separate 0-qty line appended after normal emission (so they don't
    # get squashed by the significance cutoff).
    #
    # pid -> list of {variant_id, variant_name} that need forced fresh rows.
    forced_fresh_ov_lines: dict = {}
    for pid, prod in products_by_id.items():
        ovs = prod.get("order_variants") or []
        if not ovs:
            continue
        if pid not in order_variant_splits_map:
            n = len(ovs)
            order_variant_splits_map[pid] = [
                {"variant_id": ov["id"], "variant_name": ov["name"], "share": 1.0 / n}
                for ov in ovs
            ]
            continue
        present = {s["variant_id"] for s in order_variant_splits_map[pid]}
        for ov in ovs:
            if ov["id"] in present:
                continue
            if ov.get("source") == "manual":
                forced_fresh_ov_lines.setdefault(pid, []).append(
                    {"variant_id": ov["id"], "variant_name": ov["name"]}
                )

    tier = forecasts[0].get("retailer_tier", "New")
    model_used = forecasts[0].get("model_used", "unknown")

    alert_counts = {}
    items = []
    filtered_products = []

    def _num(v, default=0.0):
        try:
            x = float(v)
            if x != x or x in (float("inf"), float("-inf")):
                return default
            return x
        except (TypeError, ValueError):
            return default

    try:
        extra_frac = max(0.0, float(extra_buffer_pct)) / 100.0
    except (TypeError, ValueError):
        extra_frac = 0.0

    for f in forecasts:
        alert = f.get("alert_flag", ALERT_NONE)
        alert_counts[alert] = alert_counts.get(alert, 0) + 1

        pname = f.get("product_name") or ""
        pid = f["product_id"]
        frequency = f.get("dispatch_frequency") or 0
        days_recent = int(f.get("days_dispatched_recent") or 0)
        days_last_7 = int(f.get("days_dispatched_last_7") or 0)
        qty_raw = _num(f.get("forecast_qty"))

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

        qty_buffered = qty_raw * (1.0 + AUTO_INDENT_BUFFER_PCT) * (1.0 + extra_frac)
        recommended = int(round(qty_buffered))
        if recommended < AUTO_INDENT_MIN_QTY:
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

        is_seasonal = keep_seasonal and not keep_routine
        forecast_lower = round(_num(f.get("forecast_lower")), 2)
        forecast_upper = round(_num(f.get("forecast_upper")), 2)

        def _base_item(variant_id, variant_name, quantity, lower, upper):
            return {
                "product_id":     pid,
                "product_name":   pname,
                "variant_id":     variant_id,
                "variant_name":   variant_name,
                "quantity":       quantity,
                "status":         "pending",
                "forecast_lower": lower,
                "forecast_upper": upper,
                "model_used":     f.get("model_used", model_used),
                "dispatch_frequency": round(frequency, 3),
                "days_dispatched_7d": days_last_7,
                "is_seasonal_pick": is_seasonal,
            }

        all_splits = order_variant_splits_map.get(pid, [])
        significant = [s for s in all_splits if s["share"] >= AUTO_INDENT_VARIANT_SPLIT_MIN_SHARE]

        # 7-day rule for newly-added Order Variants. An Order Variant whose
        # ``created_at`` sits within the last 7 days (manually added, not
        # backfilled) emits a 0-qty line with ``fresh_variant: True`` so
        # the admin sees it on the Auto Indent screen but isn't auto-dosed
        # a quantity before it has a week of its own history.
        prod_doc = products_by_id.get(pid, {}) or {}
        fresh_ov_ids = set()
        for ov in (prod_doc.get("order_variants") or []):
            created = ov.get("created_at")
            if not created or ov.get("source") == "backfill":
                continue
            try:
                age_days = (datetime.now(timezone.utc) - created).days if isinstance(created, datetime) \
                    else (datetime.now(timezone.utc) - datetime.fromisoformat(str(created).replace("Z", "+00:00"))).days
            except Exception:
                age_days = 999
            if age_days < 7:
                fresh_ov_ids.add(ov["id"])

        if len(significant) < 2:
            # Common case: one real pack size (or no dispatch history to
            # cluster) -> exactly the single line this always produced.
            if significant:
                v_id, v_name = significant[0]["variant_id"], significant[0]["variant_name"]
            else:
                cv = variants_map.get(pid, {"variant_id": "", "variant_name": ""})
                v_id, v_name = cv["variant_id"], cv["variant_name"]
            if v_id in fresh_ov_ids:
                item = _base_item(v_id, v_name, 0, 0, 0)
                item["fresh_variant"] = True
                items.append(item)
            else:
                items.append(_base_item(v_id, v_name, recommended, forecast_lower, forecast_upper))
        else:
            # Retailer actively orders 2+ distinct real pack sizes of this
            # product -> split the product-level forecast back across them,
            # weighted by each size's recent share, instead of silently
            # dropping to whichever was dispatched most recently.
            norm_total = sum(s["share"] for s in significant)
            line_qtys = [int(round(recommended * (s["share"] / norm_total))) for s in significant]
            # Rounding remainder goes to the dominant (largest-share) line so
            # the split sums back to the original recommended qty.
            remainder = recommended - sum(line_qtys)
            if line_qtys:
                line_qtys[0] += remainder

            lines_added = 0
            for s, q in zip(significant, line_qtys):
                is_fresh = s["variant_id"] in fresh_ov_ids
                if is_fresh:
                    item = _base_item(s["variant_id"], s["variant_name"], 0, 0, 0)
                    item["fresh_variant"] = True
                    items.append(item)
                    lines_added += 1
                    continue
                if q < AUTO_INDENT_MIN_QTY:
                    continue
                items.append(_base_item(
                    s["variant_id"], s["variant_name"], q,
                    round(forecast_lower * s["share"], 2),
                    round(forecast_upper * s["share"], 2),
                ))
                lines_added += 1
            if lines_added == 0:
                # Degenerate rounding (e.g. recommended=1 split 3 ways) —
                # don't silently drop the product, keep the dominant size.
                dominant = significant[0]
                if dominant["variant_id"] in fresh_ov_ids:
                    item = _base_item(dominant["variant_id"], dominant["variant_name"], 0, 0, 0)
                    item["fresh_variant"] = True
                    items.append(item)
                else:
                    items.append(_base_item(
                        dominant["variant_id"], dominant["variant_name"],
                        recommended, forecast_lower, forecast_upper,
                    ))

    items.sort(key=lambda x: x["product_name"])

    # Append forced-fresh Order Variant lines (manually-added OVs that are
    # missing from the forecasted splits because they have no history yet).
    # These always appear with qty=0 + fresh_variant=True so the admin sees
    # them in the Auto Indent screen.
    for pid, ov_lines in forced_fresh_ov_lines.items():
        prod_name = (products_by_id.get(pid, {}) or {}).get("name", "")
        if not prod_name:
            # Backfill from any emitted item for the same product.
            match = next((it for it in items if it["product_id"] == pid), None)
            prod_name = match["product_name"] if match else ""
        for ov_line in ov_lines:
            items.append({
                "product_id":     pid,
                "product_name":   prod_name,
                "variant_id":     ov_line["variant_id"],
                "variant_name":   ov_line["variant_name"],
                "quantity":       0,
                "status":         "pending",
                "forecast_lower": 0,
                "forecast_upper": 0,
                "model_used":     "fresh_order_variant",
                "dispatch_frequency": 0,
                "days_dispatched_7d": 0,
                "is_seasonal_pick": False,
                "fresh_variant":  True,
            })
    items.sort(key=lambda x: (x["product_name"], not bool(x.get("fresh_variant"))))

    # Order Variant ids are not pack sizes. Write every line under the real
    # pack size (the one retailers order on the portal) so auto-generated
    # and retailer-placed indents line up in Stickers & MRP, daily MRP and
    # dispatch. The OV is kept on the line as order_variant_id/name.
    items = await _remap_order_variant_lines(
        db, items, products_by_id=products_by_id,
        packagings_by_id=packagings_by_id, ov_history=ov_history,
    )

    # Collapse pseudo unit-variant duplicates (unit_piece / unit_packet) into
    # their real weight-variant sibling. Real weight-variant multiples stay
    # separate lines per business rule.
    items = _dedupe_pseudo_variant_items(items, variants_map)

    dormant_list    = [p for p in filtered_products if p["reason"] == "dormant"]
    infrequent_list = [p for p in filtered_products if p["reason"] == "infrequent"]
    below_min_list  = [p for p in filtered_products if p["reason"] == "below_min_qty"]
    seasonal_picks  = [it for it in items if it.get("is_seasonal_pick")]

    return {
        "success": True,
        "items": items,
        "filtered_products": filtered_products,
        "filtered_products_summary": {
            "dormant_count":    len(dormant_list),
            "infrequent_count": len(infrequent_list),
            "below_min_count":  len(below_min_list),
            "seasonal_picks":   len(seasonal_picks),
        },
        "tier": tier,
        "model_used": model_used,
        "fallback_used": fallback_used,
        "alert_counts": alert_counts,
    }


async def get_order_suggestions(
    db,
    retailer: dict,
    target_date: date,
    today: Optional[date] = None,
    extra_buffer_pct: float = 0.0,
) -> dict:
    """Public entrypoint: compute order suggestions (no side effects)."""
    today = today or date.today()
    return await _compute_order_suggestions(db, retailer, target_date, today, extra_buffer_pct)


# =============================================================================
# Auto-Indent generation (v2 engine)
# =============================================================================
# NOTE: this used to carry its own copy of _get_disabled_catalogue_product_ids.
# The logic has been promoted to `utils.catalogue.get_disabled_catalogue_product_ids`
# so every indent-creation entry point (sales-based forecasting, field team,
# plan-based generation, auto-plan generation) shares the same source of truth.
# This local alias is kept so existing callers inside this module continue to
# work without any surface-level change.
from utils.catalogue import get_disabled_catalogue_product_ids as _get_disabled_catalogue_product_ids


def _split_closing_across_variants(closing_qty: int, variants: list) -> list:
    """
    Allocate a single product-level closing-inventory number across the
    forecasted variants of that product.

    Rules (from product spec):
      * Divide the closing quantity as evenly as possible across N variants.
      * When the quantity does NOT divide evenly, give the extra +1 units to
        the SMALLER packs first. Example: closing=7 across {500gm, 1000gm}
        -> 4 goes to 500gm, 3 goes to 1000gm.
      * Variants with no parseable weight sort last (receive the base share
        but never the +1 bonus) so weight-less piece/packet SKUs don't
        accidentally steal the bonus from a legitimate smaller pack.

    Returns a list of ints in the SAME ORDER as the input `variants`.
    """
    n = len(variants)
    if n <= 0 or closing_qty <= 0:
        return [0] * n
    if n == 1:
        return [int(closing_qty)]
    weights = []
    for v in variants:
        label = (v.get("variant_name") or "")
        w = extract_weight_from_variant(label)
        try:
            grams = int(w.replace("g", "")) if w else 0
        except ValueError:
            grams = 0
        weights.append(grams)
    base = closing_qty // n
    remainder = closing_qty % n
    # Order indices by (has_weight asc, weight asc) so weightless rows sink
    # to the end and the smallest real pack picks up the +1 first.
    order = sorted(range(n), key=lambda i: (weights[i] <= 0, weights[i]))
    alloc = [base] * n
    for k in range(remainder):
        alloc[order[k]] += 1
    return alloc


async def _apply_closing_inventory_offset(
    db,
    retailer_id: str,
    target_date: date,
    items: list,
) -> dict:
    """
    Subtract the previous day's recorded closing inventory from the freshly
    forecasted quantities for `retailer_id` on `target_date`.

    The closing inventory table stores one row per (retailer, product,
    variant, date), but the business concept is "one combined number per
    product per day" (set via the field-team UI or admin's matrix). We sum
    those rows back to a product-level number here and split that number
    across the forecasted variants using `_split_closing_across_variants`.

    Items whose product has no closing recorded on D-1 are left untouched.
    Items whose quantity is driven to <= 0 are set to 0 (callers must drop
    them from the final indent).

    Mutates `items` in place. Returns a summary dict for logging/remarks.
    """
    prev_iso = (target_date - timedelta(days=1)).isoformat()
    closings = await db.retailer_closing_inventory.find(
        {"retailer_id": retailer_id, "closing_date": prev_iso},
        {"_id": 0, "product_id": 1, "closing_qty": 1},
    ).to_list(10000)
    if not closings:
        return {"applied": False, "offset_products": 0, "offset_qty": 0, "prev_date": prev_iso}

    # Sum per product_id (variant rows roll back up to the combined number
    # the user originally entered).
    closing_by_product: dict = {}
    for c in closings:
        pid = c.get("product_id")
        q = c.get("closing_qty")
        if not pid or q is None:
            continue
        try:
            qf = float(q)
        except (TypeError, ValueError):
            qf = 0.0
        if qf <= 0:
            continue
        closing_by_product[pid] = closing_by_product.get(pid, 0.0) + qf

    if not closing_by_product:
        return {"applied": False, "offset_products": 0, "offset_qty": 0, "prev_date": prev_iso}

    # Group items by product_id so a product that was split into multiple
    # pack sizes is adjusted as one unit.
    items_by_product: dict = {}
    for it in items:
        pid = it.get("product_id")
        if not pid:
            continue
        items_by_product.setdefault(pid, []).append(it)

    offset_products = 0
    offset_qty_applied = 0

    for pid, pid_items in items_by_product.items():
        closing_raw = closing_by_product.get(pid, 0.0)
        # Spec treats closing qty as an integer count ("onion = 7 qty").
        # Fractional closings (e.g. 0.5 kg leaf veg) floor to the nearest
        # whole unit so we never UNDER-supply because of rounding.
        closing_int = int(closing_raw)
        if closing_int <= 0:
            continue
        alloc = _split_closing_across_variants(closing_int, pid_items)
        for it, a in zip(pid_items, alloc):
            if a <= 0:
                continue
            qty_before_raw = it.get("quantity") or 0
            try:
                qty_before = int(qty_before_raw)
            except (TypeError, ValueError):
                qty_before = 0
            new_qty = qty_before - a
            if new_qty < 0:
                new_qty = 0
            if new_qty != qty_before:
                it["quantity"] = new_qty
                it["closing_offset_applied"] = int(a)
                it["pre_offset_quantity"] = qty_before
                offset_qty_applied += min(a, qty_before)
        offset_products += 1

    return {
        "applied": True,
        "offset_products": offset_products,
        "offset_qty": int(offset_qty_applied),
        "prev_date": prev_iso,
    }


async def _generate_auto_indent_v2(
    db,
    retailer: dict,
    target_date: date,
    today: date,
    extra_buffer_pct: float = 0.0,
    adjust_closing: bool = False,
) -> dict:
    """
    Build an indent for a retailer on target_date using the v2 statistical model.
    Delegates suggestion computation to _compute_order_suggestions(), then
    inserts the resulting items as a retailer_indents document.

    `adjust_closing` controls whether the previous day's closing inventory is
    subtracted from the forecasted quantities. Default False (admin opts in
    via the "Adjust Closing" checkbox on the Auto Indent Creation modal).
    """
    retailer_id = retailer["id"]
    retailer_name = retailer.get("company_name") or retailer.get("name", "Unknown")
    target_iso = target_date.isoformat()

    async def _build_historical_fallback_items() -> list:
        """30-day rolling-average indent items for retailers with no live forecast."""
        window_end = target_date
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
        ).sort("indent_date", -1).to_list(500)
        hist_qtys: dict = {}
        hist_meta: dict = {}
        for doc in past_docs:
            if str(doc.get("indent_date", ""))[:10] == target_iso:
                continue
            for it in (doc.get("items") or []):
                pid = it.get("product_id") or ""
                if not pid:
                    continue
                vid = it.get("variant_id") or ""
                vname = it.get("variant_name", "")
                # Group by normalized pack weight, not raw variant_id/label, so
                # the same real SKU recorded under drifted labels on different
                # days (e.g. "200 gm Packet" vs "200+ gm") merges into one
                # line, while genuinely different pack sizes (500g vs 1000g)
                # stay separate. Items with no extractable weight (piece/packet
                # style products) still group by their raw variant_id.
                key = weight_grouping_key(pid, vname, vid)
                q = it.get("quantity") or 0
                try:
                    qf = float(q)
                except (TypeError, ValueError):
                    qf = 0.0
                if qf <= 0:
                    continue
                hist_qtys.setdefault(key, []).append(qf)
                if key not in hist_meta:
                    # past_docs is sorted most-recent-first, so the first
                    # occurrence of a key carries the most recent label.
                    hist_meta[key] = {
                        "product_id": pid,
                        "product_name": it.get("product_name", ""),
                        "variant_id": vid,
                        "variant_name": vname,
                    }
        out = []
        for key, qtys in hist_qtys.items():
            if not qtys:
                continue
            avg = sum(qtys) / len(qtys)
            recommended = int(round(avg))
            if recommended < 1:
                recommended = 1
            m = hist_meta[key]
            out.append({
                "product_id":     m["product_id"],
                "product_name":   m["product_name"],
                "variant_id":     m["variant_id"],
                "variant_name":   m["variant_name"],
                "quantity":       recommended,
                "status":         "pending",
                "forecast_lower": 0,
                "forecast_upper": 0,
                "model_used":     "historical_avg",
                "dispatch_frequency": round(len(qtys) / 30.0, 3),
                "days_dispatched_7d": 0,
                "is_seasonal_pick": False,
                "is_historical_fallback": True,
            })
        out.sort(key=lambda x: x["product_name"])
        # Past auto-indents may carry Order Variant ids - put them back on pack sizes.
        out = await _remap_order_variant_lines(db, out)
        # Collapse pseudo unit-variant duplicates here too (historical fallback path)
        _fb_variants_map = await _get_current_variants_map(db, retailer_id)
        out = _dedupe_pseudo_variant_items(out, _fb_variants_map)
        return out

    result = await _compute_order_suggestions(db, retailer, target_date, today, extra_buffer_pct)
    if not result.get("success"):
        # No forecasts at all — try historical fallback for retailers with past indents
        hist_items = await _build_historical_fallback_items()
        if hist_items:
            log.info(
                f"[AUTO_INDENT] {retailer_name}: forecast pipeline empty, "
                f"falling back to 30-day historical average ({len(hist_items)} products)"
            )
            items = hist_items
            filtered_products = []
            filtered_products_summary = {"dormant_count": 0, "infrequent_count": 0, "below_min_count": 0, "seasonal_picks": 0}
            tier = "Unknown"
            model_used = "historical_avg"
            fallback_used = True
            alert_counts = {}
        else:
            return {
                "success": False,
                "message": result.get("message"),
                "filtered_products": result.get("filtered_products", []),
            }
    else:
        items = result["items"]
        filtered_products = result["filtered_products"]
        filtered_products_summary = result["filtered_products_summary"]
        tier = result["tier"]
        model_used = result["model_used"]
        fallback_used = result["fallback_used"]
        alert_counts = result["alert_counts"]

    if not items:
        # Forecast succeeded but every product was filtered — same historical fallback
        hist_items = await _build_historical_fallback_items()
        if hist_items:
            log.info(
                f"[AUTO_INDENT] {retailer_name}: statistical model empty after filters, "
                f"falling back to 30-day historical average ({len(hist_items)} products)"
            )
            items = hist_items
            model_used = "historical_avg"
        else:
            return {
                "success": False,
                "message": (
                    f"Statistical model produced no positive recommendations for {retailer_name}. "
                    f"(Dormant: {filtered_products_summary['dormant_count']}, "
                    f"infrequent: {filtered_products_summary['infrequent_count']}, "
                    f"below-min-qty: {filtered_products_summary['below_min_count']}). "
                    "No historical indents to fall back on either — this retailer may need manual review."
                ),
                "filtered_products": filtered_products,
            }

    # Drop products that admin has disabled from the Retailer Catalogue
    # (show_on_portal=False). These must never appear on an auto-indent
    # because the retailer cannot see them on the portal.
    disabled_pids = await _get_disabled_catalogue_product_ids(db)
    if disabled_pids:
        pre_count = len(items)
        skipped_names = [it.get("product_name", "") for it in items if it.get("product_id") in disabled_pids]
        items = [it for it in items if it.get("product_id") not in disabled_pids]
        if len(items) < pre_count:
            skipped = pre_count - len(items)
            log.info(
                f"[AUTO_INDENT] {retailer_name}: dropped {skipped} product(s) "
                f"disabled from Retailer Catalogue ({', '.join(n for n in skipped_names if n)})"
            )
            # Record them in filtered_products so the summary is honest.
            for it in list(filtered_products):
                pass  # existing entries preserved
            for pid in disabled_pids:
                name = next((n for n in skipped_names if n), "")
                # Skip if the product was already in filtered_products for
                # a different reason (dormant/infrequent) - the disabled
                # rule wins semantically but we don't want duplicates.
                if any(fp.get("product_id") == pid for fp in filtered_products):
                    continue
                filtered_products.append({
                    "product_id":   pid,
                    "product_name": name,
                    "reason":       "disabled_on_portal",
                    "reason_label": "Disabled from Retailer Catalogue",
                    "days_dispatched_30d": 0,
                    "days_dispatched_7d":  0,
                    "forecast_qty": 0,
                    "alert_flag":   ALERT_NONE,
                })

    if not items:
        # After portal-disabled filter, nothing left to indent.
        return {
            "success": False,
            "message": (
                f"All forecast products for {retailer_name} are currently "
                "disabled from the Retailer Catalogue. Enable at least one "
                "product from Products -> Retailer Catalogue to auto-indent."
            ),
            "filtered_products": filtered_products,
        }

    # --- Subtract previous day's closing inventory (opt-in) ---
    # Only runs when `adjust_closing=True` (admin ticks "Adjust Closing" on
    # the auto-indent modal). When off, the forecast is returned as-is - no
    # closing lookup, no items dropped. The audit summary carries the
    # opt-in flag so stored indents can be traced back to the choice.
    if adjust_closing:
        closing_offset_summary = await _apply_closing_inventory_offset(
            db, retailer_id, target_date, items
        )
        if closing_offset_summary.get("applied") and closing_offset_summary.get("offset_products"):
            log.info(
                f"[AUTO_INDENT] {retailer_name}: closing-inventory offset -"
                f"{closing_offset_summary['offset_qty']} units across "
                f"{closing_offset_summary['offset_products']} products "
                f"(from {closing_offset_summary['prev_date']})"
            )
        # Drop any item whose quantity dropped to 0 after the offset.
        items = [it for it in items if int(it.get("quantity") or 0) > 0]

        if not items:
            return {
                "success": False,
                "message": (
                    f"After subtracting {retailer_name}'s closing inventory from "
                    f"{closing_offset_summary.get('prev_date')}, nothing remains "
                    "to indent today - the retailer already has sufficient stock."
                ),
                "filtered_products": filtered_products,
            }
    else:
        closing_offset_summary = {
            "applied": False,
            "requested": False,
            "offset_products": 0,
            "offset_qty": 0,
        }

    # --- Compose remarks with model metadata ---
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
    if filtered_products_summary["dormant_count"]:
        remarks_parts.append(f"{filtered_products_summary['dormant_count']} dormant products skipped")
    if filtered_products_summary["infrequent_count"]:
        remarks_parts.append(f"{filtered_products_summary['infrequent_count']} infrequent products filtered")
    if filtered_products_summary["seasonal_picks"]:
        remarks_parts.append(f"{filtered_products_summary['seasonal_picks']} seasonal picks included")
    if closing_offset_summary.get("applied") and closing_offset_summary.get("offset_qty"):
        remarks_parts.append(
            f"closing offset -{closing_offset_summary['offset_qty']} units "
            f"across {closing_offset_summary['offset_products']} products "
            f"(from {closing_offset_summary['prev_date']})"
        )
    alert_summary = ", ".join(f"{k}:{v}" for k, v in alert_counts.items() if k != ALERT_NONE)
    if alert_summary:
        remarks_parts.append(f"alerts=[{alert_summary}]")

    new_indent = {
        "id": str(uuid.uuid4()),
        "retailer_id": retailer_id,
        "retailer_name": retailer_name,
        "indent_date": target_iso,
        "items": items,
        "total_qty": sum(it["quantity"] for it in items),
        "status": "pending",
        "remarks": " | ".join(remarks_parts),
        "is_auto_generated": True,
        "auto_indent_engine": "v2_statistical",
        "auto_indent_model": model_used,
        "auto_indent_tier": tier,
        "closing_offset_summary": closing_offset_summary,
        # Full transparency: filtered products with reasons
        "filtered_products": filtered_products,
        "filtered_products_summary": filtered_products_summary,
        # Audit trail: admin-side auto-indent cron is effectively an
        # Admin action - makes the "Modification History" popup render
        # "Created by Admin (Auto-generated)" instead of "by Unknown".
        "created_by_role": "admin",
        "created_by_name": "Auto-generated",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.retailer_indents.insert_one(new_indent)

    return {
        "success": True,
        "message": (
            f"Auto indent created for {retailer_name} with {len(items)} products "
            f"(tier={tier}, model={model_used})"
        ),
        "retailer_name": retailer_name,
        "indent_id": new_indent["id"],
        "products_count": len(items),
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
    adjust_closing: bool = False,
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
        adjust_closing: when True, subtract the retailer's recorded closing
            inventory for (target_date - 1) from the forecasted qty. Opt-in
            so cron/background runs don't silently trim indents. Default False.

    Returns:
        dict {success, message, ...}
    """
    today = today or date.today()

    if FORECAST_ENGINE == "v1_weekday_avg":
        # Legacy engine (kept for instant rollback)
        from .legacy_v1 import generate_auto_indent_v1
        return await generate_auto_indent_v1(db, retailer, target_date)

    # Default: v2 statistical
    return await _generate_auto_indent_v2(
        db,
        retailer,
        target_date,
        today,
        extra_buffer_pct=extra_buffer_pct,
        adjust_closing=adjust_closing,
    )
