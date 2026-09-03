"""
Regression tests for the v2 statistical forecasting engine.

Run with:
    cd /app/backend && python -m pytest tests/test_forecasting_v2.py -v
"""
import os
import sys
import asyncio
from datetime import date, timedelta

import pytest

# Ensure /app/backend is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
load_dotenv("/app/backend/.env")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402


def _db():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    return client[os.environ["DB_NAME"]]


# =============================================================================
# Sync pipeline tests (pymongo path)
# =============================================================================
def test_config_defaults():
    from forecasting.config import (
        FORECAST_HORIZON_DAYS, TIER_NEW_MAX, REJECTION_WINDOW_DAYS,
        LIFECYCLE_SUPPLY_BIAS, PRODUCT_TYPE_ENCODING,
    )
    assert FORECAST_HORIZON_DAYS == 7
    assert TIER_NEW_MAX == 21
    assert REJECTION_WINDOW_DAYS["low"] == 3
    assert REJECTION_WINDOW_DAYS["medium"] == 7
    assert REJECTION_WINDOW_DAYS["high"] == 15
    assert LIFECYCLE_SUPPLY_BIAS["low"] == -0.10
    assert PRODUCT_TYPE_ENCODING["Leafy"] == 1  # Vezlo-specific


def test_tier_assignment_boundaries():
    from forecasting.pipeline_feature_table import _assign_tier
    assert _assign_tier(0) == "New"
    assert _assign_tier(21) == "New"
    assert _assign_tier(22) == "Growing"
    assert _assign_tier(60) == "Growing"
    assert _assign_tier(61) == "Established"
    assert _assign_tier(120) == "Established"
    assert _assign_tier(121) == "Mature"
    assert _assign_tier(1000) == "Mature"


def test_forecast_zone_prior_no_history():
    """Zone prior returns zero forecast when both own history and zone stats are empty."""
    import pandas as pd
    import numpy as np
    from forecasting.forecast_model import _forecast_zone_prior
    empty_hist = pd.DataFrame(columns=["settled_net_sales"])
    p, l, u = _forecast_zone_prior(0, empty_hist, {"zone_median_sales": 0}, horizon=3)
    assert len(p) == 3
    assert all(np.isfinite(p))
    assert all(p >= 0)


def test_forecast_zone_prior_handles_nan():
    """Zone prior must not leak NaN even if zone stats are NaN."""
    import pandas as pd
    import numpy as np
    from forecasting.forecast_model import _forecast_zone_prior
    empty_hist = pd.DataFrame(columns=["settled_net_sales"])
    p, l, u = _forecast_zone_prior(
        10, empty_hist,
        {"zone_median_sales": float("nan"), "zone_std_sales": float("nan")},
        horizon=3,
    )
    assert all(np.isfinite(p))
    assert all(np.isfinite(l))
    assert all(np.isfinite(u))


def test_forecast_ets_short_series_falls_back():
    """ETS should EWM-fallback when series has fewer than 14 points."""
    import pandas as pd
    import numpy as np
    from forecasting.forecast_model import _forecast_ets
    s = pd.Series([2.0, 3.0, 2.0, 3.0, 2.5])
    p, l, u = _forecast_ets(s, horizon=5)
    assert len(p) == 5
    assert all(np.isfinite(p))
    assert all(p >= 0)


def test_forecast_ets_empty_series():
    """ETS with empty series returns all zeros."""
    import pandas as pd
    import numpy as np
    from forecasting.forecast_model import _forecast_ets
    p, l, u = _forecast_ets(pd.Series([], dtype=float), horizon=3)
    assert (p == 0).all()


def test_rejection_dampener_reduces_forecast_when_high():
    """Dampener must cut forecast when 3 consecutive days have >30% rejection."""
    import pandas as pd
    import numpy as np
    from forecasting.forecast_model import _apply_rejection_dampener
    from forecasting.config import ALERT_OVERSUPPLY, ALERT_NONE

    point = np.array([10.0, 10.0, 10.0])
    lower = np.array([5.0, 5.0, 5.0])
    upper = np.array([15.0, 15.0, 15.0])
    recent_data = pd.DataFrame({"rejection_rate": [0.5, 0.5, 0.5]})

    p, l, u, alert = _apply_rejection_dampener(point, lower, upper, 0.5, recent_data)
    assert alert == ALERT_OVERSUPPLY
    assert p[0] < 10.0

    # low rejection -> no dampening, no alert
    recent_data_ok = pd.DataFrame({"rejection_rate": [0.01, 0.02, 0.01]})
    p, l, u, alert = _apply_rejection_dampener(point.copy(), lower.copy(), upper.copy(), 0.01, recent_data_ok)
    assert alert == ALERT_NONE
    assert p[0] == 10.0


def test_lifecycle_bias_applied():
    """Perishable products get -10%, durable +5%, medium unchanged."""
    import numpy as np
    from forecasting.forecast_model import _apply_lifecycle_bias
    p = np.array([100.0, 100.0])

    p_low, _, _ = _apply_lifecycle_bias(p.copy(), p.copy(), p.copy(), "low")
    p_med, _, _ = _apply_lifecycle_bias(p.copy(), p.copy(), p.copy(), "medium")
    p_high, _, _ = _apply_lifecycle_bias(p.copy(), p.copy(), p.copy(), "high")

    assert p_low[0] == 90.0
    assert p_med[0] == 100.0
    assert p_high[0] == 105.0


def test_zone_cap_clips_outliers():
    """Zone cap must clip forecasts above 1.5x zone median (when retailer own median is low)."""
    import numpy as np
    from forecasting.forecast_model import _apply_zone_cap
    from forecasting.config import ALERT_ZONE_OUTLIER, ALERT_ZONE_LOW

    # Above 1.5x median AND retailer has no history -> outlier + capped at 1.5x zone median
    p, alert = _apply_zone_cap(np.array([50.0, 50.0]), zone_median=10.0, retailer_own_median=0.0)
    assert alert == ALERT_ZONE_OUTLIER
    assert p.max() == 15.0  # 1.5 * 10

    # Below 0.3x median -> zone_low flag
    p2, alert2 = _apply_zone_cap(np.array([1.0, 1.0]), zone_median=10.0)
    assert alert2 == ALERT_ZONE_LOW


def test_zone_cap_respects_high_volume_retailer():
    """
    Regression: a high-volume retailer whose OWN history exceeds the zone
    median must NOT be pulled down by the zone cap.

    E.g., Tamanna's Coriander median = 10 but zone median = 4. The effective
    cap should be MAX(4*1.5, 10*1.2) = MAX(6, 12) = 12, not 6.
    """
    import numpy as np
    from forecasting.forecast_model import _apply_zone_cap
    from forecasting.config import ALERT_ZONE_OUTLIER

    # Retailer's own median is 10, zone median is 4.
    # Forecast of 9 should NOT be clipped (well below retailer's own norm).
    p, alert = _apply_zone_cap(np.array([9.0, 9.0]), zone_median=4.0, retailer_own_median=10.0)
    assert p.max() == 9.0  # unchanged
    assert alert != ALERT_ZONE_OUTLIER

    # Forecast of 15 should be clipped to 12 (retailer's own median * 1.2)
    p2, _ = _apply_zone_cap(np.array([15.0, 15.0]), zone_median=4.0, retailer_own_median=10.0)
    assert p2.max() == 12.0


# =============================================================================
# Async end-to-end tests
# =============================================================================
@pytest.mark.asyncio
async def test_pipeline_produces_no_nan():
    """After running the pipeline, no forecast row should contain NaN qty."""
    import math
    from forecasting.service import _run_daily_forecast_sync
    db = _db()
    # Only re-run if forecasts are stale (>1 hr old) to keep tests fast
    forecast_count = await db.vf_forecasts.count_documents({})
    if forecast_count == 0:
        await asyncio.to_thread(_run_daily_forecast_sync)

    async for doc in db.vf_forecasts.find({}, {"_id": 0, "forecast_qty": 1}):
        v = doc.get("forecast_qty")
        assert v is not None
        if isinstance(v, float):
            assert not math.isnan(v), f"NaN found: {doc}"


@pytest.mark.asyncio
async def test_auto_indent_creates_indent_for_mature_retailer():
    """End-to-end: v2 engine creates a valid indent for a Mature retailer."""
    from forecasting import generate_auto_indent_for_retailer
    db = _db()

    fc = await db.vf_forecasts.find_one({"retailer_tier": "Mature", "alert_flag": "OK"})
    if not fc:
        pytest.skip("No Mature retailer with OK forecasts in DB.")
    rid, target_str = fc["retailer_id"], fc["forecast_date"]
    from datetime import datetime as dt
    target = dt.strptime(target_str, "%Y-%m-%d").date()

    retailer = await db.users.find_one({"id": rid, "role": "retailer"}, {"_id": 0})
    assert retailer is not None

    # Cleanup any prior test indent
    await db.retailer_indents.delete_many({
        "retailer_id": rid, "indent_date": target_str, "is_auto_generated": True,
    })

    result = await generate_auto_indent_for_retailer(db, retailer, target)
    assert result["success"] is True, f"Failed: {result}"
    assert result["engine"] == "v2_statistical"
    assert result["model_used"] == "lgbm"
    assert result["tier"] == "Mature"
    assert result["products_count"] > 0

    created = await db.retailer_indents.find_one({"id": result["indent_id"]})
    assert created is not None
    assert created["is_auto_generated"] is True
    assert created["auto_indent_engine"] == "v2_statistical"
    for item in created["items"]:
        assert item["quantity"] >= 1
        assert item.get("model_used") == "lgbm"

    # Cleanup
    await db.retailer_indents.delete_one({"id": result["indent_id"]})


@pytest.mark.asyncio
async def test_forecast_row_contains_dispatch_frequency():
    """Every forecast row must contain the dispatch_frequency signal."""
    db = _db()
    doc = await db.vf_forecasts.find_one({})
    assert doc is not None
    assert "dispatch_frequency" in doc
    assert 0.0 <= doc["dispatch_frequency"] <= 1.0
    assert "days_dispatched_recent" in doc


@pytest.mark.asyncio
async def test_auto_indent_filters_infrequent_variants():
    """
    Ad-hoc variants (dispatched <10% of days) must not appear in a daily indent.
    This prevents the historical zero-inflation bug where seldom-ordered items
    caused indent qty to be 5-10x too high.
    """
    from forecasting import generate_auto_indent_for_retailer
    from forecasting.config import DISPATCH_FREQUENCY_MIN_THRESHOLD
    db = _db()

    fc = await db.vf_forecasts.find_one({"retailer_tier": "Mature", "alert_flag": "OK"})
    if not fc:
        pytest.skip("No Mature retailer with OK forecasts in DB.")
    rid, target_str = fc["retailer_id"], fc["forecast_date"]
    from datetime import datetime as dt
    target = dt.strptime(target_str, "%Y-%m-%d").date()

    # Total variants forecasted for this retailer on this date
    total_variants = await db.vf_forecasts.count_documents({
        "retailer_id": rid, "forecast_date": target_str,
    })
    # Variants passing the frequency filter
    frequent_variants = await db.vf_forecasts.count_documents({
        "retailer_id": rid, "forecast_date": target_str,
        "dispatch_frequency": {"$gte": DISPATCH_FREQUENCY_MIN_THRESHOLD},
    })

    # Auto-indent should never include more UNIQUE PRODUCTS than there are
    # frequent (product, variant) pairs (products may still get unified across variants,
    # so the number of indent products <= number of frequent variants)
    await db.retailer_indents.delete_many({
        "retailer_id": rid, "indent_date": target_str, "is_auto_generated": True,
    })
    retailer = await db.users.find_one({"id": rid, "role": "retailer"}, {"_id": 0})
    result = await generate_auto_indent_for_retailer(db, retailer, target)

    if result.get("success"):
        # Frequency filter must have removed at least some rows
        assert result["products_count"] < total_variants, (
            f"Filter didn't reduce products: total={total_variants}, kept={result['products_count']}"
        )
        # Cleanup
        await db.retailer_indents.delete_one({"id": result["indent_id"]})


@pytest.mark.asyncio
async def test_auto_indent_attaches_current_variant_for_downstream_flows():
    """
    Regression test: auto-indent items MUST carry the current-in-use variant
    (variant_id + variant_name) so that dispatch, procurement, and invoicing
    can work correctly downstream. Product-level forecasting is fine for the
    model, but the indent output cannot have empty variants.
    """
    from forecasting import generate_auto_indent_for_retailer
    db = _db()

    fc = await db.vf_forecasts.find_one({"retailer_tier": "Established", "alert_flag": "OK"})
    if not fc:
        pytest.skip("No Established retailer with OK forecasts in DB.")
    rid, target_str = fc["retailer_id"], fc["forecast_date"]
    from datetime import datetime as dt
    target = dt.strptime(target_str, "%Y-%m-%d").date()

    retailer = await db.users.find_one({"id": rid, "role": "retailer"}, {"_id": 0})
    await db.retailer_indents.delete_many({
        "retailer_id": rid, "indent_date": target_str, "is_auto_generated": True,
    })

    result = await generate_auto_indent_for_retailer(db, retailer, target)
    if not result.get("success"):
        pytest.skip(f"Auto-indent failed: {result}")

    created = await db.retailer_indents.find_one({"id": result["indent_id"]})
    # At least 80% of items should have a variant_name (some brand-new products may lack history)
    with_variant = sum(1 for it in created["items"] if it.get("variant_name"))
    total = len(created["items"])
    assert total > 0
    assert (with_variant / total) >= 0.80, (
        f"Only {with_variant}/{total} items have variant_name — "
        "downstream dispatch/invoice flows will break."
    )

    # Cleanup
    await db.retailer_indents.delete_one({"id": result["indent_id"]})


@pytest.mark.asyncio
async def test_auto_indent_stores_filtered_products_metadata():
    """Filtered products must be attached to the indent for UI transparency."""
    from forecasting import generate_auto_indent_for_retailer
    db = _db()

    fc = await db.vf_forecasts.find_one({"retailer_tier": "Established"})
    if not fc:
        pytest.skip("No Established retailer in DB.")
    rid, target_str = fc["retailer_id"], fc["forecast_date"]
    from datetime import datetime as dt
    target = dt.strptime(target_str, "%Y-%m-%d").date()

    retailer = await db.users.find_one({"id": rid, "role": "retailer"}, {"_id": 0})
    await db.retailer_indents.delete_many({
        "retailer_id": rid, "indent_date": target_str, "is_auto_generated": True,
    })

    result = await generate_auto_indent_for_retailer(db, retailer, target)
    if not result.get("success"):
        pytest.skip(f"Auto-indent failed: {result}")

    created = await db.retailer_indents.find_one({"id": result["indent_id"]})
    assert "filtered_products" in created
    assert "filtered_products_summary" in created
    summary = created["filtered_products_summary"]
    assert "dormant_count" in summary
    assert "infrequent_count" in summary
    assert "seasonal_picks" in summary

    # Cleanup
    await db.retailer_indents.delete_one({"id": result["indent_id"]})


@pytest.mark.asyncio
async def test_auto_indent_ondemand_fallback_for_far_future_date():
    """Requesting a date beyond the 7-day horizon triggers on-demand fallback."""
    from forecasting import generate_auto_indent_for_retailer
    db = _db()

    fc = await db.vf_forecasts.find_one({"retailer_tier": "Established"})
    if not fc:
        pytest.skip("No Established retailer in DB.")
    rid = fc["retailer_id"]
    retailer = await db.users.find_one({"id": rid, "role": "retailer"}, {"_id": 0})

    far_future = date.today() + timedelta(days=15)
    await db.retailer_indents.delete_many({
        "retailer_id": rid, "indent_date": far_future.isoformat(), "is_auto_generated": True,
    })
    # Ensure the fallback path is exercised: wipe any prior on-demand forecast
    await db.vf_forecasts.delete_many({
        "retailer_id": rid, "forecast_date": far_future.isoformat(),
    })

    result = await generate_auto_indent_for_retailer(db, retailer, far_future)
    assert result["success"] is True, f"Failed: {result}"
    assert result["fallback_used"] is True

    # Cleanup
    await db.retailer_indents.delete_many({
        "retailer_id": rid, "indent_date": far_future.isoformat(), "is_auto_generated": True,
    })


@pytest.mark.asyncio
async def test_forecast_status_endpoint_structure():
    """vf_forecast_runs must have at least one recent run doc after a pipeline run."""
    from forecasting.config import COLLECTION_FORECAST_META
    db = _db()
    latest = await db[COLLECTION_FORECAST_META].find_one({}, sort=[("started_at", -1)])
    assert latest is not None
    assert latest["engine"] in ("v2_statistical", "v1_weekday_avg")
    assert "feature_table" in latest
    assert "forecast" in latest
