# VEZLO — Retailer Demand Forecasting (v2 statistical)

_Living document — generated from the live source tree under
`/app/backend/forecasting/`.  Everything below reflects the code that is
currently deployed; update this file whenever that code changes._

---

## 1. One-line summary

Every night, for **every retailer × product** currently active in Vezlo,
we run a tier-appropriate statistical model, apply three guard-rails
(rejection dampener, lifecycle bias, zone sanity cap), and write the next
**7 days** of recommended dispatch quantity to the `vf_forecasts` Mongo
collection.  The auto-indent engine, the admin suggestions screen and
the Retailer "Order for Tomorrow" sheet all read from that collection.

---

## 2. Which model runs when (the maturity tiers)

Picked by `retailer_age_days = today − users.created_at`, defined in
`forecasting/config.py`:

| Tier          | Age range  | Model used                   |
|---------------|------------|------------------------------|
| **New**         | 0 – 21 d   | Zone-Product prior (blend own history with zone median; weight shifts to own history as the retailer ages) |
| **Growing**     | 22 – 60 d  | Holt-Winters ETS (additive trend + weekly seasonality).  Falls back to weekday-median when < 14 settled points. |
| **Established** | 61 – 120 d | Holt-Winters ETS, same as Growing |
| **Mature**      | 120 + d    | LightGBM regressor trained on all mature retailers in one shot |

The thresholds live in `config.py` and are the only knob to move all
retailers between tiers at once:

```python
TIER_NEW_MAX         = 21
TIER_GROWING_MAX     = 60
TIER_ESTABLISHED_MAX = 120
```

---

## 3. What exactly is being forecast

The target variable is
`settled_net_sales = dispatched_qty − rejected_qty` per
`(retailer_id, product_id, variant_id, dispatch_date)` row.

A row is considered **settled** only once the rejection window for that
product's lifecycle has elapsed:

```python
REJECTION_WINDOW_DAYS = {
    "low":    3,   # highly perishable (spinach, coriander)
    "medium": 7,   # standard (tomato, brinjal)
    "high":   15,  # durable (potato, onion, apple)
}
```

Only settled rows train the model; pending rows are tracked separately as
`pending_exposure`.

Per-variant time series are summed to **product level** when
`AGGREGATE_AT_PRODUCT_LEVEL = True` (the default) — variants are then
split back at indent-generation time using recent-dispatch share
(`AUTO_INDENT_VARIANT_SPLIT_LOOKBACK_DAYS = 14`).  This fixes the earlier
problem of a retailer switching pack sizes creating two sparse,
under-predicting series.

---

## 4. Nightly pipeline — what runs and in what order

Schedule: `v2_forecast_pipeline` runs daily at **22:00 IST** (see
`backend/server.py`, scheduler block).

```text
┌──────────────────────────────────────────────────┐
│ 1.  pipeline_feature_table.build_feature_table()  │
│     → reads retailer_dispatches + retailer_rejections │
│     → joins retailers (zone, tier, lifecycle)         │
│     → joins products   (type, lifecycle, order variant)│
│     → writes vf_feature_table (one row per RPDV-day)   │
└──────────────────────────────────────────────────┘
                     │
                     ▼
┌──────────────────────────────────────────────────┐
│ 2.  forecast_model.run_forecast()                 │
│     → iterates RPDV groups                        │
│     → chooses tier strategy (see table above)     │
│     → applies rejection dampener                  │
│     → applies lifecycle bias                      │
│     → applies zone sanity cap                     │
│     → writes vf_forecasts (7 rows per RPDV)       │
└──────────────────────────────────────────────────┘
                     │
                     ▼
┌──────────────────────────────────────────────────┐
│ 3.  Audit row appended to vf_forecast_runs        │
└──────────────────────────────────────────────────┘
```

The pipeline is synchronous (`pymongo` + `pandas`) and runs in a
`threadpool` from the async event loop — look at
`backend/server.py`:

```python
scheduler.add_job(
    _run_forecast_pipeline_wrapper,
    'cron', hour=22, minute=30, id='v2_forecast_pipeline',
)
```

---

## 5. Feature table — what the model sees

Built once per night by
`forecasting/pipeline_feature_table.py → build_feature_table()`.
The columns actually used by LightGBM are the `LGBM_FEATURES` list in
`forecast_model.py`:

| Column | Meaning |
|---|---|
| `day_of_week` | 0 = Monday, 6 = Sunday |
| `retailer_age_days` | days since `users.created_at` |
| `retailer_category_enc` | Bronze = 1, Silver = 2, Gold = 3 |
| `lifecycle_enc` | low = 1, medium = 2, high = 3 (product shelf life) |
| `product_type_enc` | Soft / Leafy = 1, Semi Hard = 2, Hard = 3 |
| `rolling_7d_sales` | 7-day moving average of `settled_net_sales` |
| `rolling_14d_sales` | 14-day moving average of `settled_net_sales` |
| `rolling_7d_rejection_rate` | rejected_qty / dispatched_qty over last 7 d |
| `sales_trend_slope` | linear-regression slope over last 14 days |
| `supply_fill_rate` | settled_net_sales / indent_qty (how much of the asked qty actually landed) |
| `zone_median_sales` | median `settled_net_sales` for the same product in the same zone |
| `zone_rejection_rate` | rejection rate for the same product in the zone |
| `retailer_vs_zone_ratio` | retailer median / zone median — "is this retailer bigger or smaller than the zone average?" |
| `network_product_avg` | network-wide average for this product |
| `consecutive_zero_days` | days with 0 dispatch — feeds dormancy flag |
| `pending_exposure` | unsettled qty currently on the field |

Winsorization (outlier cap) is applied per
`(retailer, product)` series before features are rolled:

```python
OUTLIER_CAP_PERCENTILE  = 0.90
OUTLIER_CAP_MEDIAN_MULT = 2.0
OUTLIER_MIN_POINTS      = 6
```

→ each series is capped at `max(90th-pct, 2 × median)`.  Only applied
when the group has ≥ 6 settled points so new retailers aren't over-cut.

---

## 6. Forecast strategies

### 6.1 New retailers — zone-product prior
```python
w_own  = min(age / 21, 1.0)
w_zone = 1.0 − w_own
own_avg = EWM(net_sales, α = 0.4).last       # own history if any
point   = w_own × own_avg + w_zone × zone_median
```
A day-0 retailer gets a pure zone estimate; by day 21 it's fully on its
own history and ready to graduate to ETS.

### 6.2 Growing / Established — Holt-Winters ETS
```python
ExponentialSmoothing(
    series,
    trend         = "add",
    seasonal      = "add",
    seasonal_periods = 7,          # weekly
    initialization_method = "estimated",
).fit(optimized=True)
```
Needs ≥ 14 settled points.  Below that threshold we fall back to a
**robust weekday-median** (median of same-weekday points in the last 14
days, plus a std-based 80 % confidence band).

### 6.3 Mature — LightGBM
Single model, `LightGBMRegressor`, trained once per night on **all**
mature-retailer data (`LGBM_MIN_TRAINING_ROWS = 100`):

```python
LGBM_PARAMS = {
    "objective":         "regression",
    "metric":            "mae",
    "n_estimators":      500,
    "learning_rate":     0.05,
    "num_leaves":        31,
    "min_child_samples": 10,
    "subsample":         0.8,
    "colsample_bytree":  0.8,
}
```
Persisted to `forecasting/models/lgbm_model.pkl`.  If training is
skipped (too few rows) the previous pickle is loaded and used.

---

## 7. Post-processing (applied to every forecast)

### 7.1 Rejection dampener
```python
if last_3_days all have rejection_rate > 30 %:
    dampen = max(1 − rej_rate × 0.8, 0.1)
    point *= dampen
    alert = OVERSUPPLY_RISK
elif rej_rate > 15 %:
    dampen = max(1 − rej_rate × 0.4, 0.5)
    point *= dampen
```

### 7.2 Lifecycle bias
```python
LIFECYCLE_SUPPLY_BIAS = {
    "low":    -0.10,   # perishable → 10 % conservative
    "medium":  0.00,
    "high":   +0.05,   # durable      → 5 % extra buffer
}
point *= 1 + bias
```

### 7.3 Zone sanity cap
```python
effective_cap = max(zone_median × 1.5, retailer_own_median × 1.2)
point = min(point, effective_cap)

if point > zone_median × 1.5 and retailer_own_median ≤ zone_median × 1.2:
    alert = ZONE_OUTLIER_HIGH
if all(point < zone_median × 0.3) and mean(point) > 0:
    alert = ZONE_OUTLIER_LOW
```
The `max(zone × 1.5, retailer × 1.2)` form keeps genuinely
high-volume retailers from being pulled down to their zone's median.

---

## 8. From forecast to auto-indent (what actually becomes an order)

The auto-indent generator lives in `forecasting/service.py`:
`generate_auto_indent_for_retailer(retailer_id, for_date)`.

Pipeline, in order:

1. Read today's `vf_forecasts` rows for the retailer.
2. **Dispatch-frequency filter** — drop products dispatched on
   < 15 % of days in the last 30 d
   (`DISPATCH_FREQUENCY_MIN_THRESHOLD`).
3. **Recent-activity override** — bring back any product that WAS
   dispatched in the last 7 d, even if its 30-day frequency is low
   (catches seasonal items, new SKUs, festival stock).
4. **Safety buffer** — add 5 % on top (`AUTO_INDENT_BUFFER_PCT`).
5. **Variant split-back** — if the retailer has been actively dispatched
   on more than one real pack size in the last 14 d, split the
   product-level forecast across those pack sizes weighted by their
   recent share (pack sizes below 12 % share are treated as noise and
   folded into the dominant size).
6. **Min quantity gate** — drop anything < 1 unit
   (`AUTO_INDENT_MIN_QTY`).
7. Write the resulting rows as a draft indent.

Alerts carried from the forecast row (`OVERSUPPLY_RISK`, `DORMANT`,
`ZONE_OUTLIER_HIGH/LOW`) are preserved so the admin and field-team
screens can colour-code the generated lines.

---

## 9. Mongo collections touched

| Collection              | Read / Written | Shape |
|-------------------------|----------------|-------|
| `retailer_dispatches`   | read           | source of truth for dispatched qty |
| `retailer_rejections`   | read           | one row per rejection (linked back by `rejection_date = dispatch_date`) |
| `users`                 | read           | retailer master (`zone`, `category`, `created_at`) |
| `products`              | read           | `type`, `lifecycle`, canonical order variant |
| `vf_feature_table`      | written        | one row per (retailer, product, variant, day) |
| `vf_forecasts`          | written        | one row per (retailer, product, variant, forecast_date) × horizon |
| `vf_forecast_runs`      | written        | audit log of each pipeline run (started/finished, rows written, model_used counts) |

Rollback switch:

```bash
export FORECAST_ENGINE=v1_weekday_avg    # to revert to legacy
# or
export FORECAST_ENGINE=v2_statistical    # default (current)
```

`v1_weekday_avg` lives verbatim in `forecasting/legacy_v1.py` — same
API surface, so flipping the env var at runtime instantly disables all of
Sections 3 – 7 above.

---

## 10. Where each thing lives in the repo

```
backend/forecasting/
├── __init__.py                 # public facade — re-exports the four callables
├── config.py                   # EVERY tunable knob
├── db.py                       # Mongo connection for the sync pipeline
├── pipeline_feature_table.py   # Section 5 — builds vf_feature_table
├── forecast_model.py           # Section 6 + 7 — runs the model + post-processing
├── service.py                  # Section 2 + 8 — tier router, nightly pipeline, auto-indent generator
├── legacy_v1.py                # Section 9 — v1 rollback engine
├── weight_utils.py             # pack-size normalisation used by the variant split-back
└── models/
    └── lgbm_model.pkl          # persisted LightGBM model (regenerated nightly)
```

Backend routes that consume the forecasts:

| Route | File | What it does |
|-------|------|--------------|
| `POST /api/admin/generate-auto-indents` | `routes/admin.py` | Nightly cron + manual "regenerate" button |
| `POST /api/admin/rebuild-forecasts` | `routes/admin.py` | Rebuilds the forecast collection on demand |
| `GET /api/admin/forecast-status` | `routes/admin.py` | Last run time, rows written, engine in use |
| `GET /api/admin/forecast-diagnostics` | `routes/admin.py` | Per-retailer explain view — tier, model_used, alerts |
| `POST /api/retailer/auto-indent` | `routes/retailer_portal.py` | Retailer "Order for Tomorrow" pulls today's forecast |

---

## 11. Changelog highlights

- **Sep 2026** — v2 statistical engine replaces the legacy weekday-average
  (`legacy_v1.py` kept as rollback).
- **Nov 2026** — Variant split-back rewritten to use recent dispatch
  share instead of static pack-size rules; noise pack sizes (< 12 %
  share) are folded into the dominant size.
- **Nov 2026** — Dispatch-frequency filter changed from "scale by
  frequency" to "filter only": fixes under-prediction for high-frequency
  but daily-variable products (e.g. Coriander).
- **Nov 2026** — Zone cap changed from pure `zone_median × 1.5` to
  `max(zone × 1.5, retailer_own_median × 1.2)` — stops high-volume
  retailers being pulled down to the zone mean.
- **Sep 2026** — Outlier winsorization added; prevents one-off festival
  stock-ups skewing the ETS/LGBM training.

---

_Last regenerated: 2026-12-14.  Source files: `/app/backend/forecasting/`._
