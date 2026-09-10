"""
Rate Change Notifications
=========================
Compares admin-entered daily MRPs day-over-day and lets admin/staff publish
selected changes to retailers.

Data source: `daily_mrp` collection (per product_id + variant_id + date).
Per-kg rate is derived from packaging weight_gm (from qc_packaging).

Admin flow:
    GET  /api/dpr/rate-changes?date=YYYY-MM-DD
        → list of (product, variant) rows with old_mrp, new_mrp, direction,
          change_pct, and whether it's already published for this date.
    POST /api/dpr/rate-changes/publish
        → body: {date, items: [{product_id, variant_id}]}
          upserts a rate_change_publications record per selected row.
    POST /api/dpr/rate-changes/unpublish
        → same body — removes the publication.

Retailer flow:
    GET /api/rate-changes/today
        → returns rows published for today (IST). Empty list means the
          retailer portal should show "No rate changes today".
"""
from fastapi import APIRouter, HTTPException, Depends
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from pydantic import BaseModel
import uuid
import re

router = APIRouter(prefix="/api", tags=["Rate Changes"])

# Dependency
async def get_db():
    from server import db
    return db

from dependencies import get_current_user


# ---------- helpers ----------
def _weight_gm_from_variant(variant_name: str, packaging_map: dict) -> float:
    """Resolve a variant's weight in grams. First try qc_packaging map,
    then fall back to regex extraction from the variant name.
    Ranges like '400 - 500 gm' use midpoint. Bunch defaults to 100g.
    Returns 0 if not derivable."""
    if not variant_name:
        return 0.0
    key = variant_name.strip().lower()
    w = packaging_map.get(key, 0) or 0
    if w:
        return float(w)
    low = key
    m_range = re.search(r"(\d+)\s*-\s*(\d+)\s*(?:gm|g)\b", low)
    if m_range:
        return (int(m_range.group(1)) + int(m_range.group(2))) / 2
    m = re.search(r"(\d+)\+?\s*(?:gm|g)\b", low)
    if m:
        return float(m.group(1))
    m_kg = re.search(r"(\d+(?:\.\d+)?)\s*kg\b", low)
    if m_kg:
        return float(m_kg.group(1)) * 1000
    if "half dozen" in low or "half-dozen" in low:
        return 500.0
    if "dozen" in low:
        return 1000.0
    if "bunch" in low:
        return 100.0
    return 0.0


async def _get_packaging_map(db) -> dict:
    rows = await db.qc_packaging.find(
        {}, {"_id": 0, "name": 1, "weight_gm": 1}
    ).to_list(500)
    return {(r.get("name") or "").strip().lower(): r.get("weight_gm") or 0 for r in rows}


async def _mrp_rows_for_date(db, target_date: str, packaging_map: dict) -> dict:
    """Return {(product_id, variant_id): {mrp, mrp_per_kg, product_name,
    variant_name, category, weight_gm}} for a single date, keeping the
    LAST written entry per (product, variant)."""
    rows = await db.daily_mrp.find(
        {"date": target_date, "mrp": {"$gt": 0}}, {"_id": 0}
    ).sort("updated_at", 1).to_list(5000)
    out = {}
    for r in rows:
        pid = r.get("product_id") or ""
        vid = r.get("variant_id") or ""
        if not pid:
            continue
        mrp = float(r.get("mrp") or 0)
        if mrp <= 0:
            continue
        weight_gm = _weight_gm_from_variant(r.get("variant_name") or "", packaging_map)
        mrp_per_kg = round(mrp / (weight_gm / 1000), 2) if weight_gm > 0 else None
        out[(pid, vid)] = {
            "product_id": pid,
            "product_name": r.get("product_name") or "",
            "category": r.get("category") or "",
            "variant_id": vid,
            "variant_name": r.get("variant_name") or "",
            "mrp": mrp,
            "mrp_per_kg": mrp_per_kg,
            "weight_gm": weight_gm,
        }
    return out


async def _find_last_mrp_before(db, before_date: str, packaging_map: dict,
                                  lookback_days: int = 60) -> dict:
    """Return the most recent MRP per (product, variant) STRICTLY before
    `before_date`, walking up to `lookback_days` back. Merges two sources
    so historical rates flow through even when daily_mrp has no prior row:
      1. `daily_mrp`  (admin-entered per date)
      2. `retailer_dispatches.items[].mrp` (actual per-dispatch rate)
    The most recent date wins per (product_id, variant_id)."""
    try:
        anchor = datetime.strptime(before_date, "%Y-%m-%d")
    except Exception:
        return {}
    from_date = (anchor - timedelta(days=max(1, lookback_days))).strftime("%Y-%m-%d")

    # --- (1) daily_mrp source ---------------------------------------------
    mrp_pipeline = [
        {"$match": {
            "date": {"$gte": from_date, "$lt": before_date},
            "mrp": {"$gt": 0},
        }},
        {"$sort": {"date": -1, "updated_at": -1}},
        {"$group": {
            "_id": {"product_id": "$product_id", "variant_id": {"$ifNull": ["$variant_id", ""]}},
            "mrp": {"$first": "$mrp"},
            "product_name": {"$first": "$product_name"},
            "variant_name": {"$first": "$variant_name"},
            "category": {"$first": "$category"},
            "source_date": {"$first": "$date"},
        }},
    ]
    mrp_rows = await db.daily_mrp.aggregate(mrp_pipeline).to_list(5000)
    combined = {}
    for r in mrp_rows:
        key = (r["_id"]["product_id"], r["_id"]["variant_id"])
        combined[key] = {
            "product_id": key[0],
            "variant_id": key[1],
            "variant_name": r.get("variant_name") or "",
            "product_name": r.get("product_name") or "",
            "category": r.get("category") or "",
            "mrp": float(r.get("mrp") or 0),
            "source_date": r.get("source_date") or "",
            "source": "daily_mrp",
        }

    # --- (2) retailer_dispatches source -----------------------------------
    # Group by (product_id, variant_id) and pick the MOST RECENT dispatch
    # date with mrp > 0. We aggregate in Python rather than a heavy Mongo
    # pipeline because items live in an array with mixed shapes and
    # dispatch_date can be datetime or string. Exclude Wholesale (matches
    # COGS Snapshot's retail SP calc).
    disp_rows = await db.retailer_dispatches.find(
        {"dispatch_date": {"$exists": True}, "retailer_name": {"$ne": "Wholesale"}},
        {"_id": 0, "dispatch_date": 1, "items": 1},
    ).to_list(20000)
    latest_from_disp: dict = {}  # {(pid, vid): {mrp, source_date, product_name, variant_name}}
    for d in disp_rows:
        ddate = str(d.get("dispatch_date") or "")[:10]
        if not ddate or ddate >= before_date or ddate < from_date:
            continue
        for it in d.get("items") or []:
            pid = it.get("product_id") or ""
            vid = it.get("variant_id") or ""
            if not pid:
                continue
            mrp = float(it.get("mrp") or 0)
            if mrp <= 0:
                continue
            k = (pid, vid)
            prev = latest_from_disp.get(k)
            if not prev or ddate > prev["source_date"]:
                latest_from_disp[k] = {
                    "mrp": mrp,
                    "source_date": ddate,
                    "product_name": it.get("product_name") or "",
                    "variant_name": it.get("variant_name") or it.get("packaging_name") or "",
                    "category": it.get("category") or "",
                }
    # Merge: retailer_dispatches wins ONLY if it's more recent than daily_mrp.
    for k, row in latest_from_disp.items():
        existing = combined.get(k)
        if not existing or row["source_date"] > existing.get("source_date", ""):
            combined[k] = {
                "product_id": k[0],
                "variant_id": k[1],
                "variant_name": row["variant_name"],
                "product_name": row["product_name"],
                "category": row.get("category") or (existing.get("category") if existing else ""),
                "mrp": row["mrp"],
                "source_date": row["source_date"],
                "source": "retailer_dispatch",
            }

    # Finalize: compute mrp_per_kg for each row using packaging_map / variant name.
    out = {}
    for k, r in combined.items():
        vname = r.get("variant_name") or ""
        weight_gm = _weight_gm_from_variant(vname, packaging_map)
        mrp = float(r.get("mrp") or 0)
        mrp_per_kg = round(mrp / (weight_gm / 1000), 2) if weight_gm > 0 else None
        out[k] = {
            **r,
            "mrp_per_kg": mrp_per_kg,
            "weight_gm": weight_gm,
        }
    return out


# ---------- Admin: list ----------
@router.get("/dpr/rate-changes")
async def list_rate_changes(
    date: str,
    include_unchanged: bool = False,
    current_user: dict = Depends(get_current_user),
):
    """List product-level rate changes for `date` vs the last date on
    which each variant had a recorded MRP. Rows are aggregated PER
    PRODUCT (one row per product), and each row carries a `variants`
    array with per-variant deltas so the UI can show pack-level pricing.
    Set include_unchanged=true to also include products whose primary
    variant kept the same rate."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except Exception:
        raise HTTPException(status_code=400, detail="date must be yyyy-mm-dd")

    from server import db
    packaging_map = await _get_packaging_map(db)

    today = await _mrp_rows_for_date(db, date, packaging_map)
    prev = await _find_last_mrp_before(db, date, packaging_map, lookback_days=60)

    # Build published set for this date
    pub_rows = await db.rate_change_publications.find(
        {"date": date}, {"_id": 0, "product_id": 1, "variant_id": 1}
    ).to_list(2000)
    published_keys = {(p["product_id"], p.get("variant_id") or "") for p in pub_rows}

    # Group by product_id.
    by_product: dict = {}
    for key, curr in today.items():
        pid, vid = key
        prev_row = prev.get(key)
        old_mrp = prev_row["mrp"] if prev_row else 0
        old_mrp_per_kg = prev_row["mrp_per_kg"] if prev_row else None
        old_source_date = prev_row["source_date"] if prev_row else ""
        new_mrp = curr["mrp"]
        new_mrp_per_kg = curr["mrp_per_kg"]

        if old_mrp > 0:
            delta = round(new_mrp - old_mrp, 2)
            change_pct = round((delta / old_mrp) * 100, 2) if old_mrp else 0
            direction = "up" if delta > 0 else ("down" if delta < 0 else "same")
        else:
            delta = None
            change_pct = None
            direction = "new"

        if old_mrp_per_kg and new_mrp_per_kg:
            delta_per_kg = round(new_mrp_per_kg - old_mrp_per_kg, 2)
            change_pct_per_kg = round((delta_per_kg / old_mrp_per_kg) * 100, 2) if old_mrp_per_kg else 0
        else:
            delta_per_kg = None
            change_pct_per_kg = None

        variant_row = {
            "variant_id": vid,
            "variant_name": curr["variant_name"],
            "weight_gm": curr["weight_gm"],
            "old_mrp": old_mrp,
            "new_mrp": new_mrp,
            "old_mrp_per_kg": old_mrp_per_kg,
            "new_mrp_per_kg": new_mrp_per_kg,
            "old_source_date": old_source_date,
            "delta": delta,
            "change_pct": change_pct,
            "delta_per_kg": delta_per_kg,
            "change_pct_per_kg": change_pct_per_kg,
            "direction": direction,
            "published": (pid, vid) in published_keys,
        }
        slot = by_product.setdefault(pid, {
            "product_id": pid,
            "product_name": curr["product_name"],
            "category": curr["category"],
            "variants": [],
        })
        slot["variants"].append(variant_row)

    # Compact each product into a single row: pick the most impactful
    # variant as the "primary" (largest abs per-kg change; new variants
    # come after up/down since they lack a delta). Roll up direction:
    # if any variant changed, product.direction reflects the primary.
    changes = []
    for pid, slot in by_product.items():
        variants = slot["variants"]
        # Sort variants: bigger abs per-kg first; those with a value ahead
        # of "new/none".
        def _sortkey(v):
            has = v.get("delta_per_kg") is not None
            return (0 if has else 1, -abs(v.get("delta_per_kg") or 0), v.get("variant_name") or "")
        variants.sort(key=_sortkey)
        primary = variants[0]

        # Skip products where every variant is "same" (unless include_unchanged)
        changed_variants = [v for v in variants if v["direction"] != "same"]
        if not include_unchanged and not changed_variants:
            continue

        # Product-level direction: prefer changed variant direction; if all
        # variants are "new", direction is new.
        primary_for_dir = changed_variants[0] if changed_variants else primary
        product_direction = primary_for_dir["direction"]

        # Product-level "published" = ANY variant already published
        any_published = any(v["published"] for v in variants)

        changes.append({
            "product_id": pid,
            "product_name": slot["product_name"],
            "category": slot["category"],
            "direction": product_direction,
            "primary_variant_id": primary_for_dir.get("variant_id"),
            "primary_variant_name": primary_for_dir.get("variant_name"),
            "primary_old_mrp": primary_for_dir.get("old_mrp"),
            "primary_new_mrp": primary_for_dir.get("new_mrp"),
            "primary_old_mrp_per_kg": primary_for_dir.get("old_mrp_per_kg"),
            "primary_new_mrp_per_kg": primary_for_dir.get("new_mrp_per_kg"),
            "primary_delta": primary_for_dir.get("delta"),
            "primary_change_pct": primary_for_dir.get("change_pct"),
            "primary_delta_per_kg": primary_for_dir.get("delta_per_kg"),
            "primary_change_pct_per_kg": primary_for_dir.get("change_pct_per_kg"),
            "published": any_published,
            "variants": variants,
        })

    # Sort: biggest absolute per-kg move first, then by product name
    changes.sort(
        key=lambda r: (
            -abs(r.get("primary_delta_per_kg") or r.get("primary_delta") or 0),
            r.get("product_name") or "",
        )
    )
    return {"date": date, "count": len(changes), "changes": changes}


# ---------- Admin: publish / unpublish ----------
class RateChangeItem(BaseModel):
    product_id: str
    # Optional. If omitted, the server picks the product's most-impactful
    # variant on the given date (the same "primary variant" surfaced in
    # the admin list). Keeps the frontend simple — admin ticks a product,
    # server figures out which variant's MRP to snapshot.
    variant_id: Optional[str] = ""


class RateChangePublish(BaseModel):
    date: str
    items: List[RateChangeItem]


def _pick_primary_variant(today_rows: dict, prev_rows: dict, product_id: str) -> tuple:
    """Given the two per-(pid, vid) MRP maps, pick the variant that
    represents the biggest MRP move for the product. Falls back to the
    variant that exists today if only one is available. Returns
    (variant_id, curr_row, prev_row) or (None, None, None)."""
    candidates = [
        (vid, curr) for (pid, vid), curr in today_rows.items() if pid == product_id
    ]
    if not candidates:
        return None, None, None
    scored = []
    for vid, curr in candidates:
        prev_row = prev_rows.get((product_id, vid))
        old_mrp = prev_row["mrp"] if prev_row else 0
        delta_kg = None
        if prev_row and prev_row.get("mrp_per_kg") and curr.get("mrp_per_kg"):
            delta_kg = curr["mrp_per_kg"] - prev_row["mrp_per_kg"]
        elif old_mrp > 0:
            delta_kg = curr["mrp"] - old_mrp
        # Sort key: variants with a real delta ahead of "new"; larger abs first.
        has = delta_kg is not None
        scored.append(((0 if has else 1, -abs(delta_kg or 0)), vid, curr, prev_row))
    scored.sort(key=lambda x: x[0])
    _, vid, curr, prev_row = scored[0]
    return vid, curr, prev_row


@router.post("/dpr/rate-changes/publish")
async def publish_rate_changes(
    payload: RateChangePublish,
    current_user: dict = Depends(get_current_user),
):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    try:
        datetime.strptime(payload.date, "%Y-%m-%d")
    except Exception:
        raise HTTPException(status_code=400, detail="date must be yyyy-mm-dd")

    from server import db
    if not payload.items:
        return {"published": 0}

    packaging_map = await _get_packaging_map(db)
    today = await _mrp_rows_for_date(db, payload.date, packaging_map)
    prev = await _find_last_mrp_before(db, payload.date, packaging_map, lookback_days=60)

    now_iso = datetime.now(timezone.utc).isoformat()
    published = 0
    for it in payload.items:
        # If the caller didn't pin a variant, pick the product's most
        # impactful variant on this date (matches admin table primary).
        vid = it.variant_id or ""
        if vid:
            curr = today.get((it.product_id, vid))
            prev_row = prev.get((it.product_id, vid))
        else:
            vid, curr, prev_row = _pick_primary_variant(today, prev, it.product_id)
        if not curr:
            continue  # nothing to publish
        old_mrp = prev_row["mrp"] if prev_row else 0
        new_mrp = curr["mrp"]
        old_pk = prev_row["mrp_per_kg"] if prev_row else None
        new_pk = curr["mrp_per_kg"]
        if old_mrp > 0:
            delta = round(new_mrp - old_mrp, 2)
            change_pct = round((delta / old_mrp) * 100, 2)
            direction = "up" if delta > 0 else ("down" if delta < 0 else "same")
        else:
            delta = None
            change_pct = None
            direction = "new"
        doc = {
            "date": payload.date,
            "product_id": it.product_id,
            "variant_id": vid or "",
            "product_name": curr["product_name"],
            "category": curr["category"],
            "variant_name": curr["variant_name"],
            "weight_gm": curr["weight_gm"],
            "old_mrp": old_mrp,
            "new_mrp": new_mrp,
            "old_mrp_per_kg": old_pk,
            "new_mrp_per_kg": new_pk,
            "delta": delta,
            "change_pct": change_pct,
            "direction": direction,
            "published_by": current_user["user_id"],
            "published_by_name": current_user.get("name") or current_user.get("email") or "",
            "published_at": now_iso,
        }
        # ONE publication per (date, product) — even if variants change we
        # always overwrite so the retailer sees the latest primary variant.
        await db.rate_change_publications.update_one(
            {"date": payload.date, "product_id": it.product_id},
            {"$set": doc, "$setOnInsert": {"id": str(uuid.uuid4())}},
            upsert=True,
        )
        published += 1
    return {"published": published, "date": payload.date}


@router.post("/dpr/rate-changes/unpublish")
async def unpublish_rate_changes(
    payload: RateChangePublish,
    current_user: dict = Depends(get_current_user),
):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    from server import db
    removed = 0
    for it in payload.items:
        # Product-level unpublish — remove any publication row for this
        # (date, product) regardless of which variant was snapshotted.
        res = await db.rate_change_publications.delete_one({
            "date": payload.date,
            "product_id": it.product_id,
        })
        removed += res.deleted_count
    return {"removed": removed}


# ---------- Retailer view ----------
@router.get("/rate-changes/today")
async def get_todays_rate_changes(
    current_user: dict = Depends(get_current_user),
):
    """Returns published rate changes for today (India timezone). Retailers
    call this — admins/staff also allowed for preview."""
    from server import db
    # Use IST (UTC+5:30) so the date matches what the admin sees.
    ist_now = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    today_ist = ist_now.strftime("%Y-%m-%d")
    rows = await db.rate_change_publications.find(
        {"date": today_ist}, {"_id": 0}
    ).sort([("category", 1), ("product_name", 1)]).to_list(1000)
    return {"date": today_ist, "count": len(rows), "changes": rows}
