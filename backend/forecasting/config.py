"""
config.py - Vezlo Demand Forecasting v2

All tunable knobs live here. Change values here to adjust behaviour globally.

FUTURE UPGRADE NOTE: When introducing v3 model logic, do NOT modify these
values - instead create /app/backend/forecasting/v3_config.py and select
it via the FORECAST_ENGINE env var.
"""
import os

# =============================================================================
# MongoDB Collection Names (must match existing collections in Vezlo DB)
# =============================================================================
COLLECTION_DISPATCHES    = "retailer_dispatches"
COLLECTION_REJECTIONS    = "retailer_rejections"
COLLECTION_RETAILERS     = "users"
COLLECTION_PRODUCTS      = "products"

# Output collections written by the pipeline
COLLECTION_FEATURE_TABLE = "vf_feature_table"
COLLECTION_FORECASTS     = "vf_forecasts"
COLLECTION_FORECAST_META = "vf_forecast_runs"   # run history / audit trail

# =============================================================================
# Feature Flag - which engine to use
# =============================================================================
# Values: "v2_statistical" (default) | "v1_weekday_avg" (legacy rollback)
FORECAST_ENGINE = os.environ.get("FORECAST_ENGINE", "v2_statistical")

# =============================================================================
# Retailer Maturity Tiers (days since users.created_at)
# =============================================================================
TIER_NEW_MAX         = 21
TIER_GROWING_MAX     = 60
TIER_ESTABLISHED_MAX = 120

TIER_NEW         = "New"
TIER_GROWING     = "Growing"
TIER_ESTABLISHED = "Established"
TIER_MATURE      = "Mature"

# =============================================================================
# Forecasting Horizon
# =============================================================================
FORECAST_HORIZON_DAYS = 7
ROLLING_SHORT_WINDOW  = 7
ROLLING_LONG_WINDOW   = 14

# =============================================================================
# Rejection Rate Thresholds
# =============================================================================
REJECTION_HIGH_THRESHOLD     = 0.30
REJECTION_MODERATE_THRESHOLD = 0.15
REJECTION_LOW_THRESHOLD      = 0.05

FILL_RATE_UNDERSTOCKING          = 0.85
CONSECUTIVE_HIGH_REJECTION_DAYS  = 3
CONSECUTIVE_ZERO_DAYS_DORMANCY   = 5

# =============================================================================
# Zone Sanity Bounds
# =============================================================================
ZONE_CAP_MULTIPLIER = 1.5
ZONE_FLAG_HIGH      = 1.5   # forecast above 1.5x zone median => outlier flag + clip
ZONE_FLAG_LOW       = 0.3

# =============================================================================
# Outlier taming (Winsorization)
#
# Historical spikes (festival stock-ups, wholesale orders) skew ETS and LGBM
# predictions. We cap each (retailer, product) settled_net_sales series at
# MAX(90th_percentile, 2.0x median). This preserves natural weekly variation
# while clipping true outliers.
#
# Example: Onion series [1, 4, 5, 6, 10, 10, 10, 12, 13, 15, 19, 30]
#   median = 10, 2x median = 20, 90th pct = 19.9  -> cap = 20
#   -> 30 becomes 20, 19 stays.  Preserves normal variation.
# =============================================================================
OUTLIER_CAP_PERCENTILE      = 0.90   # 90th percentile
OUTLIER_CAP_MEDIAN_MULT     = 2.0    # floor: at least 2x median
OUTLIER_MIN_POINTS          = 6      # only apply if group has >= 6 settled points

# =============================================================================
# Rejection Settlement Window (days after dispatch_date)
# =============================================================================
REJECTION_WINDOW_DAYS = {
    "low":    3,   # Highly perishable (spinach, coriander)
    "medium": 7,   # Standard (tomato, brinjal)
    "high":   15,  # Durable (potato, onion, apple)
}
REJECTION_WINDOW_DEFAULT = 7

# =============================================================================
# Product Lifecycle -> Supply Bias
# =============================================================================
LIFECYCLE_SUPPLY_BIAS = {
    "low":    -0.10,   # perishable -> 10% conservative
    "medium":  0.00,
    "high":   +0.05,
}

# =============================================================================
# Encodings (for LightGBM features)
# =============================================================================
PRODUCT_TYPE_ENCODING = {
    "Soft":      1,
    "Leafy":     1,   # Vezlo-specific: leafy = highly perishable, similar to Soft
    "Semi Hard": 2,
    "Hard":      3,
}

LIFECYCLE_ENCODING = {
    "low":    1,
    "medium": 2,
    "high":   3,
}

RETAILER_CATEGORY_ENCODING = {
    "Bronze": 1,
    "Silver": 2,
    "Gold":   3,
}

# =============================================================================
# LightGBM Parameters
# =============================================================================
LGBM_PARAMS = {
    "objective":         "regression",
    "metric":            "mae",
    "n_estimators":      500,
    "learning_rate":     0.05,
    "num_leaves":        31,
    "min_child_samples": 10,
    "subsample":         0.8,
    "colsample_bytree":  0.8,
    "random_state":      42,
    "verbose":          -1,
}
LGBM_MIN_TRAINING_ROWS = 100

# Model persistence
MODEL_DIR = "/app/backend/forecasting/models"
MODEL_SAVE_PATH = os.path.join(MODEL_DIR, "lgbm_model.pkl")

# =============================================================================
# Alert Flag Labels
# =============================================================================
ALERT_OVERSUPPLY   = "OVERSUPPLY_RISK"
ALERT_UNDERSUPPLY  = "UNDERSUPPLY_RISK"
ALERT_CHURN_RISK   = "CHURN_RISK"
ALERT_DORMANT      = "DORMANT"
ALERT_ZONE_OUTLIER = "ZONE_OUTLIER_HIGH"
ALERT_ZONE_LOW     = "ZONE_OUTLIER_LOW"
ALERT_NONE         = "OK"

# =============================================================================
# Auto-Indent generation
# =============================================================================
# When creating an indent from a forecast row, add this small buffer (as a
# safety margin on top of the model's recommendation). Perishable products
# are already dampened by LIFECYCLE_SUPPLY_BIAS so this stays small.
AUTO_INDENT_BUFFER_PCT = 0.05  # +5%

# Minimum recommended qty to include in an indent (drop tiny fractions)
AUTO_INDENT_MIN_QTY = 1

# =============================================================================
# Product-level aggregation (fixes variant fragmentation)
#
# Variants (weight packs like "190-210 gm", "100+ gm", "With Roots") change
# over time. The forecast model treats each as a separate time series, which
# leads to sparse data and bad predictions when a retailer switches variants.
#
# When AGGREGATE_AT_PRODUCT_LEVEL=True (recommended), the pipeline sums qty
# across ALL variants of the same product per (retailer, product, day) and
# forecasts at the PRODUCT level. Variants are unified — this is what a
# routine daily indent actually needs.
# =============================================================================
AGGREGATE_AT_PRODUCT_LEVEL = True

# =============================================================================
# Pack-size (variant) split-back for auto-indent line items
#
# The forecast above is intentionally product-level (AGGREGATE_AT_PRODUCT_LEVEL).
# But a retailer that actively orders TWO real pack sizes of the same product
# (e.g. Onion 500g AND 1000g, both dispatched regularly) still needs TWO
# indent lines, not one. At indent-generation time we look at recent real
# dispatches, cluster them by normalized pack weight, and split the single
# product-level forecast_qty back across the pack sizes actually in use,
# weighted by each size's share of recent quantity.
#
# A pack size below AUTO_INDENT_VARIANT_SPLIT_MIN_SHARE is treated as noise
# (a one-off dispatch) and folded back into the dominant size, so a product
# with one real pack size still produces exactly one line, unchanged.
# =============================================================================
AUTO_INDENT_VARIANT_SPLIT_LOOKBACK_DAYS = 14
AUTO_INDENT_VARIANT_SPLIT_MIN_SHARE     = 0.12  # below this share, fold into dominant size

# =============================================================================
# Dispatch-frequency filtering (drops ad-hoc / occasional products)
#
# For each (retailer, product), compute the fraction of days in the recent
# window where the product was dispatched. Products dispatched below the
# threshold are treated as ad-hoc orders and skipped from the auto-indent
# UNLESS there's a recent-activity override (see below).
#
# NOTE: We no longer SCALE forecast_qty by this frequency — that was the
# earlier bug that made "high-frequency but daily-variable" products (like
# Coriander) come out too low. We only use frequency as a filter now.
# =============================================================================
DISPATCH_FREQUENCY_WINDOW_DAYS = 30      # look back window for frequency calc
DISPATCH_FREQUENCY_MIN_THRESHOLD = 0.15  # drop products dispatched <15% (<~5/30 days)

# =============================================================================
# Recent-activity override (captures seasonality / new items)
#
# A product that was dispatched in the last 7 days is treated as "currently
# active" even if its 30-day frequency is low. This catches:
#   * Seasonal spikes (Pooja flowers, festival items)
#   * Newly introduced products (new SKUs)
#   * Seasonal fruits (mango season, guava season, etc.)
# =============================================================================
RECENT_ACTIVITY_WINDOW_DAYS = 7          # how far back "recent" means
RECENT_ACTIVITY_MIN_DAYS    = 1          # >= this many days => keep it in indent
