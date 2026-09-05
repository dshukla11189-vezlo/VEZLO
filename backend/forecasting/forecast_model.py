"""
forecast_model.py - Vezlo Demand Forecasting v2

The core forecasting engine. Iterates over every (retailer, product, variant)
group and generates forecasts using the tier-appropriate strategy.

Tier -> Model:
    New (0-21d)              -> Zone-Product Prior
    Growing (22-60d)         -> Holt-Winters ETS
    Established (61-120d)    -> Holt-Winters ETS
    Mature (120+d)           -> LightGBM (trained on all mature data)

Post-processing (every forecast):
    1. Rejection dampener  (cut if recent rejection rate > threshold)
    2. Lifecycle bias      (perishable -10%, durable +5%)
    3. Zone sanity cap     (clip at 1.5x zone median)
"""
import os
import pickle
import logging
import warnings
from datetime import date, timedelta, datetime, timezone

import numpy as np
import pandas as pd
from pymongo import UpdateOne
from statsmodels.tsa.holtwinters import ExponentialSmoothing
import lightgbm as lgb
from sklearn.model_selection import train_test_split
from sklearn.metrics import mean_absolute_error

warnings.filterwarnings("ignore")

from .config import (
    COLLECTION_FEATURE_TABLE, COLLECTION_FORECASTS,
    FORECAST_HORIZON_DAYS,
    TIER_NEW, TIER_GROWING, TIER_ESTABLISHED, TIER_MATURE,
    TIER_NEW_MAX,
    REJECTION_HIGH_THRESHOLD, REJECTION_MODERATE_THRESHOLD,
    CONSECUTIVE_HIGH_REJECTION_DAYS,
    ZONE_CAP_MULTIPLIER, ZONE_FLAG_HIGH, ZONE_FLAG_LOW,
    LIFECYCLE_SUPPLY_BIAS,
    LGBM_PARAMS, LGBM_MIN_TRAINING_ROWS, MODEL_DIR, MODEL_SAVE_PATH,
    ALERT_OVERSUPPLY, ALERT_ZONE_OUTLIER, ALERT_ZONE_LOW, ALERT_NONE,
    ALERT_DORMANT,
    DISPATCH_FREQUENCY_MIN_THRESHOLD,
)
from .db import get_db

log = logging.getLogger(__name__)


# =============================================================================
# LightGBM feature columns (kept in a single place so upgrades are easy)
# =============================================================================
LGBM_FEATURES = [
    "day_of_week",
    "retailer_age_days",
    "retailer_category_enc",
    "lifecycle_enc",
    "product_type_enc",
    "rolling_7d_sales",
    "rolling_14d_sales",
    "rolling_7d_rejection_rate",
    "sales_trend_slope",
    "supply_fill_rate",
    "zone_median_sales",
    "zone_rejection_rate",
    "retailer_vs_zone_ratio",
    "network_product_avg",
    "consecutive_zero_days",
    "pending_exposure",
]
TARGET = "settled_net_sales"


# =============================================================================
# Data loading
# =============================================================================
def _load_feature_table(db, retailer_ids=None) -> pd.DataFrame:
    query = {}
    if retailer_ids:
        query["retailer_id"] = {"$in": list(retailer_ids)}
    docs = list(db[COLLECTION_FEATURE_TABLE].find(query, {"_id": 0}))
    if not docs:
        return pd.DataFrame()
    df = pd.DataFrame(docs)
    df["dispatch_date"] = pd.to_datetime(df["dispatch_date"], errors="coerce")
    df = df.sort_values(["retailer_id", "product_id", "variant_id", "dispatch_date"])
    return df


# =============================================================================
# LightGBM training
# =============================================================================
def _train_lgbm(df: pd.DataFrame):
    mature = df[(df["retailer_tier"] == TIER_MATURE) & (df["is_settled"] == True)].copy()
    mature = mature.dropna(subset=LGBM_FEATURES + [TARGET])
    if len(mature) < LGBM_MIN_TRAINING_ROWS:
        log.warning(f"[LGBM] Only {len(mature)} settled mature rows — need {LGBM_MIN_TRAINING_ROWS}. Skipping training.")
        return None

    X = mature[LGBM_FEATURES].fillna(0)
    y = mature[TARGET]
    X_train, X_val, y_train, y_val = train_test_split(X, y, test_size=0.15, random_state=42)

    model = lgb.LGBMRegressor(**LGBM_PARAMS)
    model.fit(
        X_train, y_train,
        eval_set=[(X_val, y_val)],
        callbacks=[lgb.early_stopping(50, verbose=False), lgb.log_evaluation(period=-1)],
    )
    preds = model.predict(X_val)
    mae = mean_absolute_error(y_val, preds)
    log.info(f"[LGBM] Trained on {len(mature)} rows, val MAE = {mae:.3f}")

    os.makedirs(MODEL_DIR, exist_ok=True)
    with open(MODEL_SAVE_PATH, "wb") as f:
        pickle.dump({"model": model, "trained_at": datetime.now(timezone.utc).isoformat(),
                     "rows": len(mature), "val_mae": float(mae)}, f)
    return model


def _load_lgbm():
    if os.path.exists(MODEL_SAVE_PATH):
        with open(MODEL_SAVE_PATH, "rb") as f:
            payload = pickle.load(f)
            return payload.get("model")
    return None


# =============================================================================
# Forecast strategies
# =============================================================================
def _forecast_ets(series: pd.Series, horizon: int, weekdays: list = None,
                  series_weekdays: list = None):
    """
    Forecast using Holt-Winters ETS with weekly seasonality.
    Falls back to a ROBUST weekday-median approach when data is sparse.

    HARDENED: any internal math error is swallowed and the function always
    returns three finite non-negative arrays of length `horizon`.

    Args:
        series: settled_net_sales values (chronological order).
        horizon: number of days to forecast.
        weekdays: list of weekday numbers (0=Mon..6=Sun) for each forecast day.
        series_weekdays: list of weekday numbers for each observed data point.
    """
    def _zeros():
        z = np.zeros(horizon, dtype=float)
        return z, z.copy(), z.copy()

    def _finite(a, minval=None):
        """Guarantee a finite numeric numpy array; optional per-cell floor."""
        a = np.asarray(a, dtype=float)
        a = np.nan_to_num(a, nan=0.0, posinf=0.0, neginf=0.0)
        if minval is not None:
            a = np.maximum(a, minval)
        return a

    try:
        series = pd.to_numeric(series, errors="coerce").dropna().reset_index(drop=True)
    except Exception:
        return _zeros()

    n = len(series)
    if n >= 14:
        try:
            model = ExponentialSmoothing(
                series, trend="add", seasonal="add",
                seasonal_periods=7, initialization_method="estimated",
            )
            fit = model.fit(optimized=True, use_brute=False)
            point = np.asarray(fit.forecast(horizon), dtype=float)
            try:
                resid_arr = np.asarray(fit.resid, dtype=float)
                resid_arr = resid_arr[np.isfinite(resid_arr)]
                resid_std = float(np.std(resid_arr)) if resid_arr.size > 0 else 0.0
            except Exception:
                resid_std = 0.0
            if not np.isfinite(resid_std):
                resid_std = 0.0
            lower = point - 1.28 * resid_std
            upper = point + 1.28 * resid_std
            return _finite(point, minval=0.0), _finite(lower, minval=0.0), _finite(upper, minval=0.0)
        except Exception as e:
            log.debug(f"[ETS] Failed, falling back to robust median: {e}")

    # --- Sparse-data fallback: robust weekday-median ---
    if n == 0:
        return _zeros()

    try:
        overall_median = float(series.median())
        if not np.isfinite(overall_median):
            overall_median = 0.0
        overall_std = float(series.std()) if n > 1 else abs(overall_median * 0.25)
        if not np.isfinite(overall_std):
            overall_std = abs(overall_median * 0.25)

        point = np.zeros(horizon, dtype=float)
        lower = np.zeros(horizon, dtype=float)
        upper = np.zeros(horizon, dtype=float)

        for i in range(horizon):
            weekday_vals = None
            if weekdays is not None and series_weekdays is not None and len(series_weekdays) == n:
                target_wd = weekdays[i]
                weekday_vals = [
                    float(v) for v, wd in zip(series, series_weekdays)
                    if wd == target_wd and pd.notna(v) and np.isfinite(v)
                ]

            if weekday_vals and len(weekday_vals) >= 2:
                recent = weekday_vals[-6:]
                try:
                    median_val = float(np.median(recent))
                    std_val = float(np.std(recent)) if len(recent) > 1 else abs(median_val * 0.25)
                except Exception:
                    median_val = overall_median
                    std_val = overall_std
            else:
                recent_all = series.tail(14).tolist()
                try:
                    median_val = float(np.median(recent_all)) if recent_all else 0.0
                except Exception:
                    median_val = overall_median
                std_val = overall_std

            if not np.isfinite(median_val):
                median_val = 0.0
            if not np.isfinite(std_val):
                std_val = 0.0

            point[i] = max(median_val, 0.0)
            lower[i] = max(median_val - 1.28 * std_val, 0.0)
            upper[i] = median_val + 1.28 * std_val

        return _finite(point, minval=0.0), _finite(lower, minval=0.0), _finite(upper, minval=0.0)
    except Exception as e:
        log.debug(f"[ETS] Sparse fallback failed: {e}")
        return _zeros()


def _forecast_zone_prior(retailer_age: int, own_history: pd.DataFrame,
                         zone_stats: dict, horizon: int):
    w_own = min(max(retailer_age, 0) / max(TIER_NEW_MAX, 1), 1.0)
    w_zone = 1.0 - w_own

    def _safe_float(v, default=0.0):
        try:
            f = float(v)
            return default if np.isnan(f) or np.isinf(f) else f
        except (TypeError, ValueError):
            return default

    zone_median = _safe_float(zone_stats.get("zone_median_sales"), 0.0)
    zone_std    = _safe_float(zone_stats.get("zone_std_sales"), zone_median * 0.2)

    if own_history.empty:
        own_avg = 0.0
    else:
        own_settled = own_history["settled_net_sales"].dropna()
        if own_settled.empty:
            own_avg = 0.0
        else:
            own_avg = _safe_float(own_settled.ewm(alpha=0.4, adjust=False).mean().iloc[-1], 0.0)

    point_val = w_own * own_avg + w_zone * zone_median
    point = np.full(horizon, max(point_val, 0.0))
    return point, np.maximum(point - 1.28 * zone_std, 0), point + 1.28 * zone_std


# =============================================================================
# Post-processing
# =============================================================================
def _apply_rejection_dampener(point, lower, upper, recent_rej_rate, recent_data):
    """HARDENED: any internal error returns inputs unchanged with ALERT_NONE."""
    alert = ALERT_NONE
    try:
        point = np.nan_to_num(np.asarray(point, dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
        lower = np.nan_to_num(np.asarray(lower, dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
        upper = np.nan_to_num(np.asarray(upper, dtype=float), nan=0.0, posinf=0.0, neginf=0.0)

        try:
            rej_rate_f = float(recent_rej_rate) if recent_rej_rate is not None else 0.0
            if not np.isfinite(rej_rate_f):
                rej_rate_f = 0.0
        except (TypeError, ValueError):
            rej_rate_f = 0.0

        # Sustained-high-rejection dampener
        if (
            recent_data is not None
            and hasattr(recent_data, "tail")
            and "rejection_rate" in getattr(recent_data, "columns", [])
            and len(recent_data) >= CONSECUTIVE_HIGH_REJECTION_DAYS
        ):
            last_n = pd.to_numeric(
                recent_data.tail(CONSECUTIVE_HIGH_REJECTION_DAYS)["rejection_rate"],
                errors="coerce",
            ).dropna()
            if (
                len(last_n) >= CONSECUTIVE_HIGH_REJECTION_DAYS
                and (last_n > REJECTION_HIGH_THRESHOLD).all()
            ):
                dampen = max(1.0 - rej_rate_f * 0.8, 0.1)
                point = point * dampen
                lower = lower * dampen
                upper = upper * dampen
                alert = ALERT_OVERSUPPLY
                return np.maximum(point, 0), np.maximum(lower, 0), upper, alert

        # Moderate-rejection dampener
        if rej_rate_f > REJECTION_MODERATE_THRESHOLD:
            dampen = max(1.0 - rej_rate_f * 0.4, 0.5)
            point = point * dampen
            lower = lower * dampen
            upper = upper * dampen

        return np.maximum(point, 0), np.maximum(lower, 0), upper, alert
    except Exception as e:
        log.debug(f"[REJECTION_DAMPENER] Skipped due to error: {e}")
        try:
            point = np.nan_to_num(np.asarray(point, dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
            lower = np.nan_to_num(np.asarray(lower, dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
            upper = np.nan_to_num(np.asarray(upper, dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
            return np.maximum(point, 0), np.maximum(lower, 0), upper, ALERT_NONE
        except Exception:
            z = np.zeros(len(point) if hasattr(point, "__len__") else 1, dtype=float)
            return z, z.copy(), z.copy(), ALERT_NONE


def _apply_lifecycle_bias(point, lower, upper, lifecycle_duration: str):
    bias = LIFECYCLE_SUPPLY_BIAS.get(lifecycle_duration, 0.0)
    factor = 1.0 + bias
    return point * factor, lower * factor, upper * factor


def _apply_zone_cap(point, zone_median: float, retailer_own_median: float = 0.0):
    """
    Sanity-cap the forecast so a bad model prediction cannot produce absurd
    quantities.

    Effective cap = MAX(zone_median * ZONE_CAP_MULTIPLIER,
                        retailer_own_recent_median * 1.2)

    This respects high-volume retailers (whose own history exceeds zone
    median) while still preventing outlier explosions.

    HARDENED: any internal error returns inputs unchanged with ALERT_NONE.
    """
    alert = ALERT_NONE
    try:
        point = np.nan_to_num(np.asarray(point, dtype=float), nan=0.0, posinf=0.0, neginf=0.0)

        try:
            zone_median_f = float(zone_median) if zone_median is not None else 0.0
            if not np.isfinite(zone_median_f):
                zone_median_f = 0.0
        except (TypeError, ValueError):
            zone_median_f = 0.0

        try:
            retailer_own_f = float(retailer_own_median) if retailer_own_median is not None else 0.0
            if not np.isfinite(retailer_own_f):
                retailer_own_f = 0.0
        except (TypeError, ValueError):
            retailer_own_f = 0.0

        if zone_median_f <= 0:
            return point, alert

        zone_cap = zone_median_f * ZONE_CAP_MULTIPLIER
        retailer_cap = retailer_own_f * 1.2
        effective_cap = max(zone_cap, retailer_cap)

        if effective_cap > 0 and (point > effective_cap).any():
            if (point > zone_median_f * ZONE_FLAG_HIGH).any() and retailer_own_f <= zone_median_f * 1.2:
                alert = ALERT_ZONE_OUTLIER
            point = np.minimum(point, effective_cap)

        if point.size > 0 and (point < zone_median_f * ZONE_FLAG_LOW).all() and float(point.mean()) > 0:
            alert = ALERT_ZONE_LOW
        return point, alert
    except Exception as e:
        log.debug(f"[ZONE_CAP] Skipped due to error: {e}")
        try:
            return np.nan_to_num(np.asarray(point, dtype=float), nan=0.0, posinf=0.0, neginf=0.0), ALERT_NONE
        except Exception:
            return np.zeros(len(point) if hasattr(point, "__len__") else 1, dtype=float), ALERT_NONE


# =============================================================================
# Main forecast generator
# =============================================================================
def _forecast_group(grp: pd.DataFrame, lgbm_model, forecast_dates: list) -> list:
    """Generate forecasts for one (retailer, product, variant) group."""
    grp = grp.sort_values("dispatch_date")
    settled_grp = grp[grp["is_settled"] == True]
    net_sales_series = settled_grp["settled_net_sales"].dropna().reset_index(drop=True)

    latest_settled = settled_grp.iloc[-1] if not settled_grp.empty else grp.iloc[-1]
    latest = grp.iloc[-1]

    tier            = latest.get("retailer_tier", TIER_NEW)
    retailer_age    = int(latest.get("retailer_age_days", 0) or 0)
    lifecycle_dur   = latest.get("lifecycle_duration", "medium") or "medium"
    zone            = latest.get("zone", "") or ""
    recent_rej_rate = float(latest_settled.get("rolling_7d_rejection_rate", 0) or 0)
    zone_median     = float(latest_settled.get("zone_median_sales", 0) or 0)
    pending_exposure = float(latest.get("pending_exposure", 0) or 0)
    is_dormant_flag = bool(latest_settled.get("is_dormant", False))
    # Dispatch frequency: fraction of days in recent window this variant
    # was actually dispatched. Used to scale from "avg when dispatched"
    # to "avg per calendar day" and to filter ad-hoc items downstream.
    dispatch_frequency = float(latest.get("dispatch_frequency", 0) or 0)
    days_dispatched_recent = int(latest.get("days_dispatched_recent", 0) or 0)
    # Short-term activity: days dispatched in last 7d (seasonality signal)
    days_dispatched_last_7 = int(latest.get("days_dispatched_last_7", 0) or 0)

    horizon = len(forecast_dates)

    # ---- Choose strategy ----
    if tier == TIER_NEW:
        zone_stats = {
            "zone_median_sales": zone_median,
            "zone_std_sales": latest_settled.get("zone_std_sales", zone_median * 0.2),
        }
        point, lower, upper = _forecast_zone_prior(retailer_age, settled_grp, zone_stats, horizon)
        model_used = "zone_prior"
    elif tier in (TIER_GROWING, TIER_ESTABLISHED):
        # Provide weekday info so the sparse-data fallback can use
        # same-weekday medians (much more stable than EWM).
        settled_weekdays = pd.to_datetime(settled_grp["dispatch_date"]).dt.dayofweek.tolist()
        forecast_weekdays = [fd.weekday() for fd in forecast_dates]
        point, lower, upper = _forecast_ets(
            net_sales_series, horizon,
            weekdays=forecast_weekdays,
            series_weekdays=settled_weekdays,
        )
        model_used = "ets"
    elif tier == TIER_MATURE and lgbm_model is not None:
        feature_rows = []
        for fd in forecast_dates:
            feature_rows.append({
                "day_of_week":            fd.weekday(),
                "retailer_age_days":      retailer_age,
                "retailer_category_enc":  latest_settled.get("retailer_category_enc", 1),
                "lifecycle_enc":          latest_settled.get("lifecycle_enc", 2),
                "product_type_enc":       latest_settled.get("product_type_enc", 2),
                "rolling_7d_sales":       latest_settled.get("rolling_7d_sales", 0),
                "rolling_14d_sales":      latest_settled.get("rolling_14d_sales", 0),
                "rolling_7d_rejection_rate": recent_rej_rate,
                "sales_trend_slope":      latest_settled.get("sales_trend_slope", 0),
                "supply_fill_rate":       latest_settled.get("supply_fill_rate", 1),
                "zone_median_sales":      zone_median,
                "zone_rejection_rate":    latest_settled.get("zone_rejection_rate", 0),
                "retailer_vs_zone_ratio": latest_settled.get("retailer_vs_zone_ratio", 1),
                "network_product_avg":    latest_settled.get("network_product_avg", 0),
                "consecutive_zero_days":  latest_settled.get("consecutive_zero_days", 0),
                "pending_exposure":       pending_exposure,
            })
        X_pred = pd.DataFrame(feature_rows)[LGBM_FEATURES].fillna(0)
        point = np.maximum(lgbm_model.predict(X_pred), 0)
        try:
            if len(net_sales_series) > 1:
                std_approx = float(net_sales_series.std())
                if not np.isfinite(std_approx):
                    std_approx = float(np.nan_to_num(point, nan=0.0).mean()) * 0.15
            else:
                std_approx = float(np.nan_to_num(point, nan=0.0).mean()) * 0.15
            if not np.isfinite(std_approx):
                std_approx = 0.0
        except Exception:
            std_approx = 0.0
        lower = np.maximum(point - 1.28 * std_approx, 0)
        upper = point + 1.28 * std_approx
        model_used = "lgbm"
    else:
        settled_weekdays = pd.to_datetime(settled_grp["dispatch_date"]).dt.dayofweek.tolist() if not settled_grp.empty else []
        forecast_weekdays = [fd.weekday() for fd in forecast_dates]
        point, lower, upper = _forecast_ets(
            net_sales_series, horizon,
            weekdays=forecast_weekdays,
            series_weekdays=settled_weekdays,
        )
        model_used = "ets_fallback"

    # ---- Post-processing ----
    point, lower, upper, rej_alert = _apply_rejection_dampener(point, lower, upper, recent_rej_rate, grp)
    point, lower, upper = _apply_lifecycle_bias(point, lower, upper, lifecycle_dur)

    # Compute retailer's own recent median from settled history so the zone
    # cap doesn't unfairly pull down high-volume retailers.
    retailer_own_median = 0.0
    try:
        if not settled_grp.empty:
            settled_qtys = pd.to_numeric(
                settled_grp["settled_net_sales"], errors="coerce"
            ).dropna()
            if not settled_qtys.empty:
                med = float(settled_qtys.median())
                if np.isfinite(med):
                    retailer_own_median = med
    except Exception as e:
        log.debug(f"[FORECAST_GROUP] retailer_own_median calc failed: {e}")
        retailer_own_median = 0.0
    point, zone_alert = _apply_zone_cap(point, zone_median, retailer_own_median)

    # NOTE: We do NOT scale by dispatch_frequency here.
    # An auto-indent is asking "how much to send WHEN we dispatch on this day",
    # so we want per-dispatch qty (which is what the model predicts).
    # Frequency is only used downstream as a filter to drop products that are
    # rarely ordered by this retailer.

    if is_dormant_flag:
        primary_alert = ALERT_DORMANT
    elif rej_alert != ALERT_NONE:
        primary_alert = rej_alert
    else:
        primary_alert = zone_alert

    # ---- Final sanitization: convert NaN/Inf to 0 (defensive) ----
    def _sanitize(arr):
        arr = np.asarray(arr, dtype=float)
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
        return np.maximum(arr, 0.0)

    point = _sanitize(point)
    lower = _sanitize(lower)
    upper = _sanitize(upper)

    # ---- Build rows ----
    rid, pid, vid = latest["retailer_id"], latest["product_id"], latest.get("variant_id", "")
    pname = latest.get("product_name", "")
    vname = latest.get("variant_name", "")

    rows = []
    for j, fd in enumerate(forecast_dates):
        rows.append({
            "retailer_id":       rid,
            "product_id":        pid,
            "variant_id":        vid,
            "product_name":      pname,
            "variant_name":      vname,
            "forecast_date":     str(fd),
            "forecast_qty":      round(float(point[j]), 2),
            "forecast_lower":    round(float(lower[j]), 2),
            "forecast_upper":    round(float(upper[j]), 2),
            "retailer_tier":     tier,
            "zone":              zone,
            "model_used":        model_used,
            "rejection_rate_7d": round(recent_rej_rate, 4),
            "zone_median":       round(zone_median, 2),
            "pending_exposure":  round(pending_exposure, 2),
            "dispatch_frequency":     round(dispatch_frequency, 4),
            "days_dispatched_recent": days_dispatched_recent,
            "days_dispatched_last_7": days_dispatched_last_7,
            "alert_flag":        primary_alert,
            "generated_at":      datetime.now(timezone.utc).isoformat(),
        })
    return rows


def _write_forecasts(db, results: list, target_dates: list = None):
    """Upsert forecast rows. If target_dates given, wipe those dates first for these retailers."""
    if not results:
        return 0
    ops = [
        UpdateOne(
            {
                "retailer_id":   r["retailer_id"],
                "product_id":    r["product_id"],
                "variant_id":    r.get("variant_id", ""),
                "forecast_date": r["forecast_date"],
            },
            {"$set": r}, upsert=True,
        ) for r in results
    ]
    res = db[COLLECTION_FORECASTS].bulk_write(ops, ordered=False)
    return res.upserted_count + res.modified_count


# =============================================================================
# Public entrypoints
# =============================================================================
def run_forecast(retailer_ids=None, today: date = None,
                 horizon: int = FORECAST_HORIZON_DAYS,
                 train_lgbm: bool = True) -> dict:
    """
    Generate forecasts.

    Args:
        retailer_ids: If provided, only forecast for these retailers.
        today: reference date (default: date.today()).
        horizon: how many days ahead to forecast.
        train_lgbm: if True, retrain LGBM from scratch; if False, load from disk.

    Returns:
        dict with counts.
    """
    today = today or date.today()
    db = get_db()

    log.info(f"[FORECAST] Running for today={today}, retailer_ids={'ALL' if not retailer_ids else len(retailer_ids)}, horizon={horizon}")

    df = _load_feature_table(db, retailer_ids)
    if df.empty:
        log.error("[FORECAST] Feature table empty. Run build_feature_table first.")
        return {"status": "no_data", "forecasts": 0}

    # LGBM: train on FULL network dataset (not just the requested retailers)
    if train_lgbm:
        # Load full dataset for training to preserve cross-retailer learning
        full_df = _load_feature_table(db, None) if retailer_ids else df
        model = _train_lgbm(full_df)
        if model is None:
            model = _load_lgbm()
    else:
        model = _load_lgbm()

    if model is None:
        log.warning("[FORECAST] No LightGBM available - Mature tier will use ETS fallback.")

    forecast_dates = [today + timedelta(days=i + 1) for i in range(horizon)]

    all_rows = []
    failed_groups = []
    groups = df.groupby(["retailer_id", "product_id", "variant_id"])
    total = len(groups)
    for i, ((rid, pid, vid), grp) in enumerate(groups):
        if i and i % 500 == 0:
            log.info(f"[FORECAST] Progress: {i}/{total}")
        try:
            rows = _forecast_group(grp, model, forecast_dates)
            all_rows.extend(rows)
        except Exception:
            # Enrich the log with retailer/product/tier context so silent
            # per-group failures are debuggable from production logs alone.
            try:
                latest = grp.iloc[-1]
                r_name = latest.get("retailer_name") or latest.get("company_name") or "?"
                p_name = latest.get("product_name") or "?"
                tier = latest.get("retailer_tier") or "?"
                n_rows = len(grp)
            except Exception:
                r_name, p_name, tier, n_rows = "?", "?", "?", -1
            log.exception(
                "[FORECAST] Group failed retailer=%r(id=%s) product=%r(id=%s) variant=%s tier=%s rows=%d",
                r_name, rid, p_name, pid, vid, tier, n_rows,
            )
            failed_groups.append({
                "retailer_id": rid, "retailer_name": r_name,
                "product_id": pid, "product_name": p_name,
                "variant_id": vid, "tier": tier,
            })

    written = _write_forecasts(db, all_rows)
    if failed_groups:
        log.warning(
            "[FORECAST] %d group(s) failed out of %d — see stack traces above. "
            "Downstream historical-average fallback will cover affected retailers.",
            len(failed_groups), total,
        )
    log.info(f"[FORECAST] Wrote {written} rows across {total} groups.")

    # Model-usage breakdown for audit
    breakdown = {}
    for r in all_rows:
        m = r["model_used"]
        breakdown[m] = breakdown.get(m, 0) + 1

    return {
        "status": "ok",
        "forecasts": len(all_rows),
        "groups": total,
        "written": written,
        "failed_groups": len(failed_groups),
        "failed_group_examples": failed_groups[:10],
        "model_breakdown": breakdown,
    }
