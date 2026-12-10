"""
Rate Change Notifications (v3 - simple)
========================================
For each product, find the most-frequently-dispatched variant in the
recent past (last ~30 days). Compare that variant's MRP today (from
retailer_dispatches OR daily_mrp) with its MRP on the most recent PRIOR
dispatch. Show pack-level Rs old to Rs new.

Both admin table and retailer modal use the same simple row shape.

Admin:
    GET  /api/dpr/rate-changes?date=YYYY-MM-DD
        → list of { product_id, product_name, category,
                    variant_name, old_mrp, new_mrp, old_date,
                    direction, change_pct, published }
    POST /api/dpr/rate-changes/publish     -> { date, items: [{product_id}] }
    POST /api/dpr/rate-changes/unpublish   -> same body

Retailer:
    GET /api/rate-changes/today
        → published rows for today (IST). Empty => "No Rate Changes today".
"""
from fastapi import APIRouter, HTTPException, Depends
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from pydantic import BaseModel
import uuid

router = APIRouter(prefix="/api", tags=["Rate Changes"])

from dependencies import get_current_user


def _norm(s: str) -> str:
    return (s or "").strip().lower()


async def _compute_rate_changes(db, target_date: str, lookback_days: int = 30, recent_supply_days: int = 15) -> list:
    """For each product, pick the most-frequent variant in the last
    `lookback_days` and return a row with today's rate vs the prior rate.

    Products whose most-recent dispatch is more than `recent_supply_days`
    ago are hidden entirely — admins asked to only see products supplied
    in the last fortnight so stale items (e.g. Sweet Lime last sold 26
    days back) don't pollute the Rate Changes list (user ask, Dec 2026).

    Data sources for MRP on a given date, in order:
      1. retailer_dispatches on THAT date (exact variant, Wholesale excluded)
      2. daily_mrp on THAT date (admin-entered)
    """
    try:
        anchor = datetime.strptime(target_date, "%Y-%m-%d")
    except Exception:
        raise HTTPException(status_code=400, detail="date must be yyyy-mm-dd")
    from_date = (anchor - timedelta(days=max(1, lookback_days))).strftime("%Y-%m-%d")
    # Cutoff for the "recently supplied" filter. Rows whose primary variant
    # was last seen strictly BEFORE this are dropped at emit time. We keep
    # the MRP history window wider (`lookback_days`) so the "old price"
    # comparison baseline doesn't disappear for a product that was supplied
    # 14 days ago at a price last changed 20 days ago.
    recent_cutoff = (anchor - timedelta(days=max(1, recent_supply_days))).strftime("%Y-%m-%d")

    # Pull recent retailer_dispatches once (last N days including target).
    disp_rows = await db.retailer_dispatches.find(
        {"dispatch_date": {"$exists": True}, "retailer_name": {"$ne": "Wholesale"}},
        {"_id": 0, "dispatch_date": 1, "items": 1},
    ).to_list(30000)

    # Also pull all daily_mrp within window.
    mrp_rows = await db.daily_mrp.find(
        {"date": {"$gte": from_date, "$lte": target_date}, "mrp": {"$gt": 0}},
        {"_id": 0},
    ).sort("updated_at", 1).to_list(10000)

    # Build per-product per-variant qty ranking (last N days).
    # variant_stats[product_key][variant_key] = { qty_sum, last_seen_date, product_id, product_name, variant_name, category }
    variant_stats: dict = {}
    # mrp_history[product_key][variant_key] = sorted list of (date, mrp)
    mrp_history: dict = {}

    def _push_mrp(pkey, vkey, date_str, mrp, pid, pname, vname, category):
        h = mrp_history.setdefault(pkey, {}).setdefault(vkey, [])
        h.append({
            "date": date_str,
            "mrp": mrp,
            "product_id": pid,
            "product_name": pname,
            "variant_name": vname,
            "category": category,
        })

    for d in disp_rows:
        ddate = str(d.get("dispatch_date") or "")[:10]
        if not ddate or ddate < from_date or ddate > target_date:
            continue
        for it in d.get("items") or []:
            pname = it.get("product_name") or ""
            vname = it.get("variant_name") or it.get("packaging_name") or ""
            if not pname or not vname:
                continue
            pkey = _norm(pname)
            vkey = _norm(vname)
            qty = float(it.get("qty") or it.get("quantity") or 0)
            mrp = float(it.get("mrp") or 0)
            # Rank by dispatch count (each line = one occurrence, weighted by qty).
            slot = variant_stats.setdefault(pkey, {}).setdefault(vkey, {
                "qty_sum": 0.0,
                "count": 0,
                "last_seen_date": "",
                "product_id": "",
                "product_name": pname.strip(),
                "variant_name": vname.strip(),
                "category": it.get("category") or "",
            })
            slot["qty_sum"] += qty
            slot["count"] += 1
            if ddate > slot["last_seen_date"]:
                slot["last_seen_date"] = ddate
            if mrp > 0:
                _push_mrp(pkey, vkey, ddate, mrp,
                          slot["product_id"] or it.get("product_id") or "",
                          pname.strip(), vname.strip(), it.get("category") or "")

    # Overlay daily_mrp so admin-entered rates also feed the history and,
    # crucially, we know the STABLE product_id for the primary-variant.
    stable_pid_by_pkey: dict = {}
    for r in mrp_rows:
        pname = r.get("product_name") or ""
        vname = r.get("variant_name") or ""
        pid = r.get("product_id") or ""
        if not pname or not vname or not pid:
            continue
        pkey = _norm(pname)
        vkey = _norm(vname)
        stable_pid_by_pkey[pkey] = pid
        mrp = float(r.get("mrp") or 0)
        if mrp > 0:
            _push_mrp(pkey, vkey, r.get("date"), mrp, pid,
                      pname.strip(), vname.strip(), r.get("category") or "")

    changes = []
    for pkey, variants in variant_stats.items():
        if not variants:
            continue
        # Pick the most-used variant: highest dispatch count, then qty_sum,
        # then most-recently-seen (breaks ties toward "currently relevant").
        best = max(
            variants.values(),
            key=lambda s: (s["count"], s["qty_sum"], s["last_seen_date"]),
        )
        # User ask (Dec 2026): hide products that weren't supplied in the
        # last 15 days so admins don't waste time ticking stale items.
        if not best.get("last_seen_date") or best["last_seen_date"] < recent_cutoff:
            continue
        vkey = _norm(best["variant_name"])
        pid = stable_pid_by_pkey.get(pkey) or best.get("product_id") or ""
        if not pid:
            continue

        history = sorted(
            mrp_history.get(pkey, {}).get(vkey, []),
            key=lambda x: x["date"],
        )
        if not history:
            continue

        # New MRP = latest entry with date <= target_date
        # Old MRP = most recent entry BEFORE new_entry.date (and, if that
        # entry shares the same date, we still pick a strictly earlier one).
        new_entry = None
        for e in reversed(history):
            if e["date"] <= target_date:
                new_entry = e
                break
        if not new_entry:
            continue
        old_entry = None
        for e in reversed(history):
            if e["date"] < new_entry["date"] and e["mrp"] != new_entry["mrp"]:
                old_entry = e
                break
        if not old_entry:
            # Same value earlier, or no prior entry — still return the row
            # so admin can see the current rate. Direction becomes "same"
            # or "new" depending on whether any prior date existed.
            for e in reversed(history):
                if e["date"] < new_entry["date"]:
                    old_entry = e
                    break

        new_mrp = float(new_entry["mrp"])
        old_mrp = float(old_entry["mrp"]) if old_entry else 0
        if old_mrp > 0:
            delta = round(new_mrp - old_mrp, 2)
            change_pct = round((delta / old_mrp) * 100, 2)
            direction = "up" if delta > 0.5 else ("down" if delta < -0.5 else "same")
        else:
            delta = None
            change_pct = None
            direction = "new"

        changes.append({
            "product_id": pid,
            "product_name": new_entry["product_name"],
            "category": new_entry["category"] or best.get("category", ""),
            "variant_name": new_entry["variant_name"],
            "old_mrp": old_mrp,
            "new_mrp": new_mrp,
            "old_date": old_entry["date"] if old_entry else "",
            "new_date": new_entry["date"],
            "delta": delta,
            "change_pct": change_pct,
            "direction": direction,
            "dispatch_count": best["count"],
            "qty_sum": round(best["qty_sum"], 2),
        })
    return changes


# ---------- Admin: list ----------
@router.get("/dpr/rate-changes")
async def list_rate_changes(
    date: str,
    include_unchanged: bool = False,
    current_user: dict = Depends(get_current_user),
):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    from server import db
    rows = await _compute_rate_changes(db, date)

    # Build published set for this date
    pub = await db.rate_change_publications.find(
        {"date": date}, {"_id": 0, "product_id": 1}
    ).to_list(2000)
    published_pids = {p["product_id"] for p in pub}
    for r in rows:
        r["published"] = r["product_id"] in published_pids

    if not include_unchanged:
        rows = [r for r in rows if r["direction"] != "same"]

    rows.sort(
        key=lambda r: (
            -abs(r.get("delta") or 0),
            r.get("product_name") or "",
        )
    )
    return {"date": date, "count": len(rows), "changes": rows}


# ---------- Admin: publish / unpublish ----------
class RateChangeItem(BaseModel):
    product_id: str


class RateChangePublish(BaseModel):
    date: str
    items: List[RateChangeItem]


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

    all_rows = await _compute_rate_changes(db, payload.date)
    by_pid = {r["product_id"]: r for r in all_rows}

    now_iso = datetime.now(timezone.utc).isoformat()
    published = 0
    for it in payload.items:
        row = by_pid.get(it.product_id)
        if not row:
            continue
        doc = {
            "date": payload.date,
            "product_id": it.product_id,
            "product_name": row["product_name"],
            "category": row.get("category") or "",
            "variant_name": row["variant_name"],
            "old_mrp": row["old_mrp"],
            "new_mrp": row["new_mrp"],
            "old_date": row.get("old_date") or "",
            "new_date": row.get("new_date") or payload.date,
            "delta": row.get("delta"),
            "change_pct": row.get("change_pct"),
            "direction": row["direction"],
            "published_by": current_user["user_id"],
            "published_by_name": current_user.get("name") or current_user.get("email") or "",
            "published_at": now_iso,
        }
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
    """Returns published rate changes for today (IST). Retailers/staff/admins
    can call this. Empty list => 'No Rate Changes today'.

    Enriches each row with Hindi/Marathi product names from
    `products.name_hi` / `products.name_mr` so the retailer-side modal can
    render the same list in English, Hindi or Marathi (user ask, Dec 2026).
    """
    from server import db
    ist_now = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    today_ist = ist_now.strftime("%Y-%m-%d")
    rows = await db.rate_change_publications.find(
        {"date": today_ist}, {"_id": 0}
    ).sort([("category", 1), ("product_name", 1)]).to_list(1000)
    if rows:
        pids = list({r["product_id"] for r in rows if r.get("product_id")})
        name_map = {}
        async for p in db.products.find(
            {"id": {"$in": pids}},
            {"_id": 0, "id": 1, "name_hi": 1, "name_mr": 1},
        ):
            name_map[p["id"]] = {
                "product_name_hi": p.get("name_hi") or "",
                "product_name_mr": p.get("name_mr") or "",
            }
        for r in rows:
            r.update(name_map.get(r.get("product_id"), {"product_name_hi": "", "product_name_mr": ""}))
    return {"date": today_ist, "count": len(rows), "changes": rows}
