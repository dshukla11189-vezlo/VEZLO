"""
Vezlo Demand Forecasting Package (v2 - Statistical Model)

Provides tiered demand forecasting for retailer indent generation:
    - New retailers (0-21d)      -> Zone-Product Prior
    - Growing (22-60d)           -> Holt-Winters ETS
    - Established (61-120d)      -> Holt-Winters ETS
    - Mature (120+d)             -> LightGBM

The package is designed with a strategy pattern (see engines/) so future
upgrades (v3, v4, etc.) can be plugged in without touching the API layer.

Rollback: The FORECAST_ENGINE env var switches between engines.
    - "v1_weekday_avg"   -> legacy weekday average (safe fallback)
    - "v2_statistical"   -> this package (default)
"""
from .service import (
    generate_auto_indent_for_retailer,
    get_order_suggestions,
    run_daily_forecast_pipeline,
    get_forecast_engine,
)

__all__ = [
    "generate_auto_indent_for_retailer",
    "get_order_suggestions",
    "run_daily_forecast_pipeline",
    "get_forecast_engine",
]

__version__ = "2.0.0"
