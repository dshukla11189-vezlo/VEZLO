"""
pipeline_feature_table.py - Vezlo Demand Forecasting v2

Builds the vf_feature_table collection from raw dispatches + rejections.

Rejection linkage:
    rejection.rejection_date = ORIGINAL DISPATCH DATE of that product
    rejection.created_at     = when the rejection was physically recorded

Join key: retailer_id + product_id + variant_id + rejection_date = dispatch_date

Settlement:
    A dispatch line is "settled" when
        today - dispatch_date > REJECTION_WINDOW_DAYS[lifecycle_duration]
    Only settled rows train the models. Pending rows track field exposure.

This module is SYNCHRONOUS (pymongo + pandas) so it can be executed in a
threadpool from the async FastAPI event loop.
"""
import logging
from datetime import date, timedelta
import pandas as pd
import numpy as np
from pymongo import UpdateOne

from .config import (
    COLLECTION_DISPATCHES, COLLECTION_REJECTIONS,
    COLLECTION_RETAILERS, COLLECTION_PRODUCTS,
    COLLECTION_FEATURE_TABLE,
    ROLLING_SHORT_WINDOW, ROLLING_LONG_WINDOW,
    TIER_NEW_MAX, TIER_GROWING_MAX, TIER_ESTABLISHED_MAX,
    TIER_NEW, TIER_GROWING, TIER_ESTABLISHED, TIER_MATURE,
    PRODUCT_TYPE_ENCODING, LIFECYCLE_ENCODING, RETAILER_CATEGORY_ENCODING,
    CONSECUTIVE_ZERO_DAYS_DORMANCY,
    REJECTION_WINDOW_DAYS, REJECTION_WINDOW_DEFAULT,
    DISPATCH_FREQUENCY_WINDOW_DAYS,
    RECENT_ACTIVITY_WINDOW_DAYS,
    AGGREGATE_AT_PRODUCT_LEVEL,
    OUTLIER_CAP_PERCENTILE, OUTLIER_CAP_MEDIAN_MULT, OUTLIER_MIN_POINTS,
)
from .db import get_db

log = logging.getLogger(__name__)


def _assign_tier(age_days: int) -> str:
    if age_days <= TIER_NEW_MAX:            return TIER_NEW
    if age_days <= TIER_GROWING_MAX:        return TIER_GROWING
    if age_days <= TIER_ESTABLISHED_MAX:    return TIER_ESTABLISHED
    return TIER_MATURE


# =============================================================================
# 1. Load dispatches (one row per line item)
# =============================================================================
def _load_dispatches(db, retailer_ids=None) -> pd.DataFrame:
    match_stage = {}
    if retailer_ids:
        match_stage = {"$match": {"retailer_id": {"$in": list(retailer_ids)}}}

    pipeline = []
    if match_stage:
        pipeline.append(match_stage)
    pipeline += [
        {"$unwind": "$items"},
        {"$project": {
            "_id": 0,
            "dispatch_id":   "$id",
            "retailer_id":   "$retailer_id",
            "retailer_name": "$retailer_name",
            "dispatch_date": "$dispatch_date",
            "product_id":    "$items.product_id",
            "product_name":  "$items.product_name",
            "variant_id":    {"$ifNull": ["$items.variant_id", ""]},
            "variant_name":  {"$ifNull": ["$items.variant_name", ""]},
            "indent_qty":    "$items.indent_qty",
            "supplied_qty":  "$items.supplied_qty",
            "mrp":           "$items.mrp",
        }},
    ]
    docs = list(db[COLLECTION_DISPATCHES].aggregate(pipeline, allowDiskUse=True))
    if not docs:
        return pd.DataFrame()

    df = pd.DataFrame(docs)
    # dispatch_date can be datetime or ISO string
    df["dispatch_date"] = pd.to_datetime(df["dispatch_date"], utc=True, errors="coerce").dt.date
    df = df.dropna(subset=["dispatch_date", "product_id", "retailer_id"])
    df["supplied_qty"] = pd.to_numeric(df["supplied_qty"], errors="coerce").fillna(0)
    df["indent_qty"]   = pd.to_numeric(df["indent_qty"],   errors="coerce").fillna(0)
    df["variant_id"]   = df["variant_id"].fillna("").astype(str)
    return df


# =============================================================================
# 2. Load rejections (aggregated by source dispatch date)
# =============================================================================
def _load_rejections(db, retailer_ids=None) -> pd.DataFrame:
    match = {}
    if retailer_ids:
        match["retailer_id"] = {"$in": list(retailer_ids)}

    pipeline = []
    if match:
        pipeline.append({"$match": match})
    pipeline += [
        {"$project": {
            "_id": 0,
            "retailer_id":  "$retailer_id",
            "product_id":   "$product_id",
            "variant_id":   {"$ifNull": ["$variant_id", ""]},
            "rejection_date": "$rejection_date",
            "quantity":     "$quantity",
        }},
        {"$group": {
            "_id": {
                "retailer_id": "$retailer_id",
                "product_id":  "$product_id",
                "variant_id":  "$variant_id",
                "rejection_date": "$rejection_date",
            },
            "total_rejected_qty": {"$sum": "$quantity"},
        }},
        {"$project": {
            "_id": 0,
            "retailer_id":         "$_id.retailer_id",
            "product_id":          "$_id.product_id",
            "variant_id":          "$_id.variant_id",
            "source_dispatch_date":"$_id.rejection_date",
            "total_rejected_qty":  "$total_rejected_qty",
        }},
    ]
    docs = list(db[COLLECTION_REJECTIONS].aggregate(pipeline, allowDiskUse=True))
    if not docs:
        return pd.DataFrame(columns=[
            "retailer_id", "product_id", "variant_id",
            "source_dispatch_date", "total_rejected_qty",
        ])
    df = pd.DataFrame(docs)
    df["source_dispatch_date"] = pd.to_datetime(df["source_dispatch_date"], utc=True, errors="coerce").dt.date
    df = df.dropna(subset=["source_dispatch_date"])
    df["total_rejected_qty"] = pd.to_numeric(df["total_rejected_qty"], errors="coerce").fillna(0)
    df["variant_id"] = df["variant_id"].fillna("").astype(str)
    return df


# =============================================================================
# 2b. (Optional) Collapse variants into product-level rows
# =============================================================================
def _collapse_to_product_level(dispatches: pd.DataFrame,
                               rejections: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Sum quantities across ALL variants of the same (retailer, product, day)
    so the downstream pipeline forecasts at product level.

    This solves the variant-fragmentation problem: when a retailer switches
    between weight packs ("190-210 gm" -> "100+ gm"), the per-variant time
    series becomes sparse and the model produces bad predictions. At the
    product level, the demand signal is stable regardless of pack size.
    """
    if dispatches.empty:
        return dispatches, rejections

    log.info("[FEATURE_TABLE] Collapsing variants into product-level rows...")

    # Dispatches: sum indent_qty, supplied_qty per (retailer, product, date)
    disp_agg = (
        dispatches.groupby(["retailer_id", "product_id", "dispatch_date"], as_index=False)
        .agg({
            "indent_qty":    "sum",
            "supplied_qty":  "sum",
            "mrp":           "mean",
            "product_name":  "first",
            "retailer_name": "first",
            "dispatch_id":   "first",
        })
    )
    disp_agg["variant_id"] = ""
    disp_agg["variant_name"] = ""

    # Rejections: sum total_rejected_qty per (retailer, product, source_dispatch_date)
    if rejections is None or rejections.empty:
        rej_agg = rejections
    else:
        rej_agg = (
            rejections.groupby(["retailer_id", "product_id", "source_dispatch_date"], as_index=False)
            .agg({"total_rejected_qty": "sum"})
        )
        rej_agg["variant_id"] = ""

    log.info(f"  Dispatches after collapse: {len(disp_agg)} rows (was {len(dispatches)})")
    return disp_agg, rej_agg


# =============================================================================
# 3. Load retailer + product masters
# =============================================================================
def _load_retailers(db) -> pd.DataFrame:
    docs = list(db[COLLECTION_RETAILERS].find(
        {"role": "retailer"},
        {"_id": 0, "id": 1, "zone": 1, "area": 1, "category": 1,
         "shop_type": 1, "status": 1, "created_at": 1}
    ))
    df = pd.DataFrame(docs)
    if df.empty:
        return df
    df.rename(columns={"id": "retailer_id"}, inplace=True)
    df["created_at"] = pd.to_datetime(df["created_at"], utc=True, errors="coerce")
    df["zone"] = df.get("zone", "").fillna("Unassigned")
    df["area"] = df.get("area", "").fillna("")
    df["category"] = df.get("category", "").fillna("")
    return df


def _load_products(db) -> pd.DataFrame:
    docs = list(db[COLLECTION_PRODUCTS].find(
        {},
        {"_id": 0, "id": 1, "name": 1, "category": 1,
         "lifecycle_duration": 1, "product_type": 1}
    ))
    df = pd.DataFrame(docs)
    if df.empty:
        return df
    df.rename(columns={
        "id": "product_id",
        "name": "product_name_master",
        "category": "product_category",
    }, inplace=True)
    # Default missing lifecycle / type
    df["lifecycle_duration"] = df["lifecycle_duration"].fillna("medium").replace("", "medium")
    df["product_type"] = df["product_type"].fillna("Semi Hard").replace("", "Semi Hard")
    return df


# =============================================================================
# 4. Join + enrich + compute settlement / net sales
# =============================================================================
def _join_and_enrich(dispatches: pd.DataFrame,
                     rejections: pd.DataFrame,
                     retailers: pd.DataFrame,
                     products: pd.DataFrame,
                     today: date) -> pd.DataFrame:
    df = dispatches.merge(
        rejections[[
            "retailer_id", "product_id", "variant_id",
            "source_dispatch_date", "total_rejected_qty",
        ]],
        left_on=["retailer_id", "product_id", "variant_id", "dispatch_date"],
        right_on=["retailer_id", "product_id", "variant_id", "source_dispatch_date"],
        how="left",
    )
    df.drop(columns=["source_dispatch_date"], inplace=True, errors="ignore")
    df["total_rejected_qty"] = df["total_rejected_qty"].fillna(0)

    # --- Retailer enrichment ---
    if not retailers.empty:
        r = retailers.copy()
        # created_at might be tz-naive; ensure tz aware
        today_ts = pd.Timestamp(today, tz="UTC")
        r["retailer_age_days"] = (today_ts - r["created_at"]).dt.days.fillna(0).astype(int)
        r["retailer_tier"]     = r["retailer_age_days"].apply(_assign_tier)
        r["retailer_category_enc"] = r["category"].map(RETAILER_CATEGORY_ENCODING).fillna(1).astype(int)
        df = df.merge(
            r[["retailer_id", "zone", "area", "category", "shop_type",
               "retailer_age_days", "retailer_tier", "retailer_category_enc", "status"]],
            on="retailer_id", how="left",
        )
    else:
        df["zone"] = "Unassigned"
        df["retailer_age_days"] = 0
        df["retailer_tier"] = TIER_NEW
        df["retailer_category_enc"] = 1

    # --- Product enrichment ---
    if not products.empty:
        p = products.copy()
        p["lifecycle_enc"]    = p["lifecycle_duration"].map(LIFECYCLE_ENCODING).fillna(2).astype(int)
        p["product_type_enc"] = p["product_type"].map(PRODUCT_TYPE_ENCODING).fillna(2).astype(int)
        df = df.merge(
            p[["product_id", "product_category", "lifecycle_duration",
               "lifecycle_enc", "product_type", "product_type_enc"]],
            on="product_id", how="left",
        )
    df["lifecycle_duration"] = df.get("lifecycle_duration", "medium").fillna("medium")
    df["lifecycle_enc"]      = df.get("lifecycle_enc", 2).fillna(2).astype(int)
    df["product_type"]       = df.get("product_type", "Semi Hard").fillna("Semi Hard")
    df["product_type_enc"]   = df.get("product_type_enc", 2).fillna(2).astype(int)

    # --- Settlement ---
    df["rejection_window_days"] = (
        df["lifecycle_duration"].map(REJECTION_WINDOW_DAYS)
        .fillna(REJECTION_WINDOW_DEFAULT).astype(int)
    )
    df["days_since_dispatch"] = df["dispatch_date"].apply(lambda d: (today - d).days)
    df["is_settled"] = df["days_since_dispatch"] > df["rejection_window_days"]

    # --- Net sales ---
    df["provisional_net_sales"] = (df["supplied_qty"] - df["total_rejected_qty"]).clip(lower=0)
    df["settled_net_sales"] = np.where(df["is_settled"], df["provisional_net_sales"], np.nan)
    # np.where can return object dtype when the inputs are mixed types (a
    # single stray string qty in the raw data poisons the whole column).
    # Force numeric so downstream groupby/quantile/rolling work cleanly.
    df["settled_net_sales"] = pd.to_numeric(df["settled_net_sales"], errors="coerce")
    df["provisional_net_sales"] = pd.to_numeric(df["provisional_net_sales"], errors="coerce")

    # --- Outlier taming (Winsorization at 1.5x group median) ---
    # Historical spikes (festival stock-ups, wholesale orders) skew ETS/LGBM.
    # We keep the raw values in settled_net_sales_raw for audit, then cap
    # settled_net_sales at OUTLIER_CAP_MULTIPLIER * per-group median.
    df["settled_net_sales_raw"] = df["settled_net_sales"]

    settled_mask = df["settled_net_sales"].notna()
    group_cols = ["retailer_id", "product_id", "variant_id"]
    # Per-group cap = MAX(90th percentile, 2.0 * median).
    # Preserves natural variability, clips true outliers.
    grp_median = (
        df.loc[settled_mask]
        .groupby(group_cols)["settled_net_sales"]
        .median()
        .rename("_grp_median")
    )
    grp_pct = (
        df.loc[settled_mask]
        .groupby(group_cols)["settled_net_sales"]
        .quantile(OUTLIER_CAP_PERCENTILE)
        .rename("_grp_pct")
    )
    grp_count = (
        df.loc[settled_mask]
        .groupby(group_cols)["settled_net_sales"]
        .count()
        .rename("_grp_count")
    )
    df = df.merge(grp_median, on=group_cols, how="left")
    df = df.merge(grp_pct, on=group_cols, how="left")
    df = df.merge(grp_count, on=group_cols, how="left")

    # Effective cap = max(percentile, median * multiplier)
    df["_grp_cap"] = np.maximum(
        df["_grp_pct"].fillna(0),
        df["_grp_median"].fillna(0) * OUTLIER_CAP_MEDIAN_MULT,
    )

    winsor_mask = (
        settled_mask
        & (df["_grp_count"] >= OUTLIER_MIN_POINTS)
        & (df["_grp_cap"] > 0)
        & (df["settled_net_sales"] > df["_grp_cap"])
    )
    df.loc[winsor_mask, "settled_net_sales"] = df.loc[winsor_mask, "_grp_cap"]
    df.drop(columns=["_grp_median", "_grp_pct", "_grp_count", "_grp_cap"], inplace=True)

    # --- Rejection rate (settled only) ---
    df["rejection_rate"] = np.where(
        df["is_settled"] & (df["supplied_qty"] > 0),
        df["total_rejected_qty"] / df["supplied_qty"].replace(0, np.nan),
        np.nan,
    )

    # --- Supply fill rate ---
    df["supply_fill_rate"] = np.where(
        df["indent_qty"] > 0,
        df["supplied_qty"] / df["indent_qty"].replace(0, np.nan),
        1.0,
    )
    df["day_of_week"] = pd.to_datetime(df["dispatch_date"]).dt.dayofweek

    return df


# =============================================================================
# 5. Rolling features (settled only) + pending exposure
# =============================================================================
def _add_rolling_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.sort_values(["retailer_id", "product_id", "variant_id", "dispatch_date"])

    settled = df[df["is_settled"]].copy()
    if settled.empty:
        for col in [
            f"rolling_{ROLLING_SHORT_WINDOW}d_sales",
            f"rolling_{ROLLING_LONG_WINDOW}d_sales",
            f"rolling_{ROLLING_SHORT_WINDOW}d_rejection_rate",
            "sales_trend_slope", "consecutive_zero_days", "is_dormant",
        ]:
            df[col] = 0.0 if col != "is_dormant" else False
    else:
        grp = settled.groupby(["retailer_id", "product_id", "variant_id"])

        settled[f"rolling_{ROLLING_SHORT_WINDOW}d_sales"] = grp["settled_net_sales"].transform(
            lambda x: x.rolling(ROLLING_SHORT_WINDOW, min_periods=1).mean()
        )
        settled[f"rolling_{ROLLING_LONG_WINDOW}d_sales"] = grp["settled_net_sales"].transform(
            lambda x: x.rolling(ROLLING_LONG_WINDOW, min_periods=1).mean()
        )
        settled[f"rolling_{ROLLING_SHORT_WINDOW}d_rejection_rate"] = grp["rejection_rate"].transform(
            lambda x: x.rolling(ROLLING_SHORT_WINDOW, min_periods=1).mean()
        )

        def _slope(series):
            vals = series.values.astype(float)
            slopes = []
            for i in range(len(vals)):
                window = vals[max(0, i - ROLLING_LONG_WINDOW + 1): i + 1]
                window = window[~np.isnan(window)]
                if len(window) < 3:
                    slopes.append(0.0)
                else:
                    x = np.arange(len(window))
                    slopes.append(float(np.polyfit(x, window, 1)[0]))
            return slopes

        settled["sales_trend_slope"] = grp["settled_net_sales"].transform(_slope)

        def _consec_zeros(series):
            result, count = [], 0
            for v in series:
                if v == 0 or v is None or (isinstance(v, float) and np.isnan(v)):
                    count += 1
                else:
                    count = 0
                result.append(count)
            return result

        settled["consecutive_zero_days"] = grp["settled_net_sales"].transform(_consec_zeros)
        settled["is_dormant"] = settled["consecutive_zero_days"] >= CONSECUTIVE_ZERO_DAYS_DORMANCY

        rolling_cols = [
            f"rolling_{ROLLING_SHORT_WINDOW}d_sales",
            f"rolling_{ROLLING_LONG_WINDOW}d_sales",
            f"rolling_{ROLLING_SHORT_WINDOW}d_rejection_rate",
            "sales_trend_slope", "consecutive_zero_days", "is_dormant",
        ]
        df = df.merge(
            settled[["retailer_id", "product_id", "variant_id", "dispatch_date"] + rolling_cols],
            on=["retailer_id", "product_id", "variant_id", "dispatch_date"],
            how="left",
        )

    # --- Pending exposure (total qty still in field, not settled yet) ---
    pending = df[~df["is_settled"]].groupby(
        ["retailer_id", "product_id", "variant_id"]
    ).agg(
        pending_supply_qty=("supplied_qty", "sum"),
        pending_rejected_so_far=("total_rejected_qty", "sum"),
    ).reset_index()
    if not pending.empty:
        pending["pending_exposure"] = (
            pending["pending_supply_qty"] - pending["pending_rejected_so_far"]
        ).clip(lower=0)
        df = df.merge(
            pending[["retailer_id", "product_id", "variant_id", "pending_exposure"]],
            on=["retailer_id", "product_id", "variant_id"], how="left",
        )
    df["pending_exposure"] = df.get("pending_exposure", 0).fillna(0)

    # --- Dispatch frequency in recent window (fixes zero-inflation) ---
    # For each (retailer, product, variant), count how many DISTINCT dispatch
    # days occurred in the last DISPATCH_FREQUENCY_WINDOW_DAYS days.
    # frequency = days_dispatched / window_days  →  a fraction in [0, 1].
    # This is used to scale forecast_qty from "avg when dispatched" to
    # "avg per calendar day".
    today = pd.to_datetime(df["dispatch_date"]).max().date() \
        if not df.empty else None
    if today is not None:
        cutoff = today - timedelta(days=DISPATCH_FREQUENCY_WINDOW_DAYS)
        recent = df[df["dispatch_date"] >= cutoff]
        freq = (
            recent.groupby(["retailer_id", "product_id", "variant_id"])["dispatch_date"]
            .nunique()
            .reset_index()
            .rename(columns={"dispatch_date": "days_dispatched_recent"})
        )
        freq["dispatch_frequency"] = (
            freq["days_dispatched_recent"] / DISPATCH_FREQUENCY_WINDOW_DAYS
        ).clip(upper=1.0)
        df = df.merge(
            freq[["retailer_id", "product_id", "variant_id",
                  "days_dispatched_recent", "dispatch_frequency"]],
            on=["retailer_id", "product_id", "variant_id"], how="left",
        )
    df["days_dispatched_recent"] = df.get("days_dispatched_recent", 0).fillna(0).astype(int)
    df["dispatch_frequency"] = df.get("dispatch_frequency", 0.0).fillna(0.0)

    # --- Short-term recent activity (captures seasonality) ---
    # For each (retailer, product, variant), count DISTINCT dispatch days in
    # the last RECENT_ACTIVITY_WINDOW_DAYS days. Nonzero -> currently active
    # (seasonal spike, new item, or just resumed).
    if today is not None:
        recent_cutoff = today - timedelta(days=RECENT_ACTIVITY_WINDOW_DAYS)
        recent_short = df[df["dispatch_date"] >= recent_cutoff]
        recent_freq = (
            recent_short.groupby(["retailer_id", "product_id", "variant_id"])["dispatch_date"]
            .nunique()
            .reset_index()
            .rename(columns={"dispatch_date": "days_dispatched_last_7"})
        )
        df = df.merge(
            recent_freq[["retailer_id", "product_id", "variant_id", "days_dispatched_last_7"]],
            on=["retailer_id", "product_id", "variant_id"], how="left",
        )
    df["days_dispatched_last_7"] = df.get("days_dispatched_last_7", 0).fillna(0).astype(int)
    return df


# =============================================================================
# 6. Zone-level features
# =============================================================================
def _add_zone_features(df: pd.DataFrame) -> pd.DataFrame:
    settled = df[df["is_settled"]].copy()
    if settled.empty:
        for col in ["zone_median_sales", "zone_mean_sales", "zone_std_sales",
                    "zone_rejection_rate", "retailer_vs_zone_ratio", "network_product_avg"]:
            df[col] = 0.0
        df["retailer_vs_zone_ratio"] = 1.0
        return df

    zone_stats = (
        settled.groupby(["zone", "product_id", "variant_id", "day_of_week"])["settled_net_sales"]
        .agg(zone_median_sales="median", zone_mean_sales="mean", zone_std_sales="std")
        .reset_index()
    )
    df = df.merge(zone_stats, on=["zone", "product_id", "variant_id", "day_of_week"], how="left")

    zone_rej = (
        settled.groupby(["zone", "product_id", "variant_id"])["rejection_rate"]
        .mean().reset_index().rename(columns={"rejection_rate": "zone_rejection_rate"})
    )
    df = df.merge(zone_rej, on=["zone", "product_id", "variant_id"], how="left")

    df["retailer_vs_zone_ratio"] = np.where(
        df["zone_median_sales"].fillna(0) > 0,
        df["provisional_net_sales"] / df["zone_median_sales"].replace(0, np.nan),
        1.0,
    )

    net_avg = (
        settled.groupby(["product_id", "variant_id", "day_of_week"])["settled_net_sales"]
        .mean().reset_index().rename(columns={"settled_net_sales": "network_product_avg"})
    )
    df = df.merge(net_avg, on=["product_id", "variant_id", "day_of_week"], how="left")
    return df


# =============================================================================
# 7. Persist to Mongo
# =============================================================================
def _write_feature_table(db, df: pd.DataFrame, replace_all: bool):
    """Upsert feature rows. Set replace_all=True to wipe collection first."""
    if replace_all:
        db[COLLECTION_FEATURE_TABLE].delete_many({})

    if df.empty:
        return 0

    records = df.copy()
    records["dispatch_date"] = records["dispatch_date"].astype(str)
    records = records.where(pd.notnull(records), None)

    # cast numpy scalars for Mongo
    for col in ["is_settled", "is_dormant"]:
        if col in records.columns:
            records[col] = records[col].apply(lambda x: bool(x) if x is not None else None)

    docs = records.to_dict(orient="records")
    ops = [
        UpdateOne(
            {
                "retailer_id":   d["retailer_id"],
                "product_id":    d["product_id"],
                "variant_id":    d.get("variant_id", ""),
                "dispatch_date": d["dispatch_date"],
            },
            {"$set": d}, upsert=True,
        ) for d in docs
    ]
    if ops:
        result = db[COLLECTION_FEATURE_TABLE].bulk_write(ops, ordered=False)
        return result.upserted_count + result.modified_count
    return 0


# =============================================================================
# Public entrypoint
# =============================================================================
def build_feature_table(retailer_ids=None, today: date = None, replace_all: bool = False) -> dict:
    """
    Build (or refresh) the feature table.

    Args:
        retailer_ids: If provided, only rebuild for these retailers (on-demand path).
                      If None, rebuild for the whole network (nightly batch).
        today: reference date for settlement calc (default: date.today()).
        replace_all: if True, wipe vf_feature_table before writing (full rebuild).

    Returns:
        dict with counts and status.
    """
    today = today or date.today()
    db = get_db()

    log.info(f"[FEATURE_TABLE] Building for today={today}, retailer_ids={'ALL' if not retailer_ids else len(retailer_ids)}")

    dispatches = _load_dispatches(db, retailer_ids)
    if dispatches.empty:
        log.warning("[FEATURE_TABLE] No dispatches found.")
        return {"status": "no_data", "rows": 0}

    rejections = _load_rejections(db, retailer_ids)
    retailers  = _load_retailers(db)
    products   = _load_products(db)

    # Optionally collapse variants into product-level rows (recommended default).
    # See config.AGGREGATE_AT_PRODUCT_LEVEL for the rationale.
    if AGGREGATE_AT_PRODUCT_LEVEL:
        dispatches, rejections = _collapse_to_product_level(dispatches, rejections)

    df = _join_and_enrich(dispatches, rejections, retailers, products, today)
    df = _add_rolling_features(df)
    df = _add_zone_features(df)

    written = _write_feature_table(db, df, replace_all=replace_all)
    settled_count = int(df["is_settled"].sum())
    pending_count = int((~df["is_settled"]).sum())

    log.info(f"[FEATURE_TABLE] Done. rows={len(df)}, settled={settled_count}, pending={pending_count}")
    return {
        "status": "ok",
        "rows": len(df),
        "settled": settled_count,
        "pending": pending_count,
        "written": written,
    }
