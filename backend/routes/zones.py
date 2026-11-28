"""
Zones & Master Localities
=========================

CRUD for:
- Master localities (deduped list of locality/area names; one-zone-per-locality)
- Zones (named groupings of localities)

Business rules:
- A locality is in at most ONE zone at a time. Moving it to another zone
  (via PUT /zones/{id} or POST /zones/{id}/attach) auto-removes it from its
  previous zone. The retailer's `zone` field is kept in sync with whichever
  zone owns the locality that matches the retailer's `area`.
- Deleting a zone unsets `zone_id` on its localities and clears `zone` on
  every retailer whose `area` matches one of those locality names.
- Deleting a locality clears `zone` on every retailer whose `area` matches
  that locality name.
- On first call to GET /master-localities (when the collection is empty) we
  seed it from the distinct non-empty `area` values across retailers; and
  we also seed `zones` from the distinct non-empty `zone` values on
  retailers, mapping each locality to its most common retailer-zone.
  Pure best-effort bootstrap so admins don't start from zero.
"""
import os
import uuid
import logging
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel

from .auth import get_current_user

logger = logging.getLogger(__name__)
router = APIRouter()

# Database connection (same pattern as the other route modules)
MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]
_client = AsyncIOMotorClient(MONGO_URL)
db = _client[DB_NAME]


# ---------- models ----------
class LocalityCreate(BaseModel):
    name: str
    zone_id: Optional[str] = None


class LocalityUpdate(BaseModel):
    """PUT /api/master-localities/{id}.
    name=None   → no rename.
    zone_id=""  → unassign (free locality from any zone).
    zone_id=<id> → move locality into that zone.
    zone_id=None → leave current zone untouched.
    """
    name: Optional[str] = None
    zone_id: Optional[str] = None


class ZoneCreate(BaseModel):
    name: str
    locality_ids: List[str] = []


class ZoneUpdate(BaseModel):
    name: Optional[str] = None
    locality_ids: Optional[List[str]] = None


# ---------- helpers ----------
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(s: Optional[str]) -> str:
    return (s or "").strip()


async def _ensure_seeded():
    """Idempotent bootstrap. Runs once (when master_localities is empty)."""
    existing = await db.master_localities.estimated_document_count()
    if existing > 0:
        return

    retailers = await db.users.find(
        {"role": "retailer"},
        {"_id": 0, "area": 1, "zone": 1},
    ).to_list(10000)

    # Collect distinct areas + the retailer-zone that most often ships from each.
    area_to_zones = defaultdict(Counter)
    for r in retailers:
        area = _norm(r.get("area"))
        if not area:
            continue
        zone = _norm(r.get("zone"))
        area_to_zones[area][zone] += 1

    if not area_to_zones:
        return

    # Seed zones from distinct non-empty retailer-zone strings.
    distinct_zones = {z for zones in area_to_zones.values() for z in zones if z}
    zone_name_to_id = {}
    now = _now_iso()
    for zname in distinct_zones:
        zid = str(uuid.uuid4())
        zone_name_to_id[zname] = zid
        await db.zones.insert_one({
            "id": zid,
            "name": zname,
            "created_at": now,
            "updated_at": now,
        })

    # Seed localities. Each locality maps to the most-common retailer-zone
    # that ships from it (ties broken by whichever Counter returned first).
    for area, zones in area_to_zones.items():
        best_zone = ""
        if zones:
            # Counter.most_common([1]) returns [('zone', count)]
            top = zones.most_common(1)[0][0]
            if top:
                best_zone = top
        await db.master_localities.insert_one({
            "id": str(uuid.uuid4()),
            "name": area,
            "zone_id": zone_name_to_id.get(best_zone),
            "created_at": now,
        })
    logger.info(
        f"Zones bootstrap seeded: {len(distinct_zones)} zone(s) + "
        f"{len(area_to_zones)} locality(ies) from existing retailer data."
    )


def _require_admin_or_staff(user: dict):
    if user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Not authorized")


async def _resync_retailer_zones_for_locality_names(locality_names, new_zone_name: Optional[str]):
    """Update `zone` on every retailer whose `area` matches any of the given
    locality names (case-insensitive). Pass new_zone_name='' or None to clear.

    Match is case-insensitive via regex because historically retailer `area`
    was free-text and admins typed names with inconsistent casing / spacing;
    we still want their zone to track the master locality.
    """
    if not locality_names:
        return 0
    patterns = [
        {"area": {"$regex": f"^{_regex_escape(n)}$", "$options": "i"}}
        for n in locality_names if n
    ]
    if not patterns:
        return 0
    res = await db.users.update_many(
        {"role": "retailer", "$or": patterns},
        {"$set": {"zone": (new_zone_name or "")}},
    )
    return res.modified_count


async def _backfill_all_retailer_zones_from_master():
    """Walk every master locality and make sure every retailer whose `area`
    matches that locality has the locality's current zone on their record.
    Runs once on bootstrap and whenever an admin hits the sync endpoint.
    """
    localities = await db.master_localities.find({}, {"_id": 0, "name": 1, "zone_id": 1}).to_list(5000)
    if not localities:
        return 0
    zone_ids = [l["zone_id"] for l in localities if l.get("zone_id")]
    zone_name_by_id: dict = {}
    if zone_ids:
        zones = await db.zones.find({"id": {"$in": zone_ids}}, {"_id": 0, "id": 1, "name": 1}).to_list(len(zone_ids))
        zone_name_by_id = {z["id"]: z["name"] for z in zones}
    # Group localities by target zone_name so we fire fewer update_manys.
    buckets: dict = {}
    for l in localities:
        zone_name = zone_name_by_id.get(l.get("zone_id")) if l.get("zone_id") else ""
        buckets.setdefault(zone_name or "", []).append(l["name"])
    total = 0
    for zone_name, names in buckets.items():
        total += await _resync_retailer_zones_for_locality_names(names, zone_name)
    return total


# Guard so the opportunistic sweep from GET /master-localities only runs
# once per process, not on every request.
_retailer_zones_backfilled_once = False


async def _ensure_retailer_zones_backfilled():
    global _retailer_zones_backfilled_once
    if _retailer_zones_backfilled_once:
        return 0
    _retailer_zones_backfilled_once = True
    try:
        return await _backfill_all_retailer_zones_from_master()
    except Exception:  # pragma: no cover - never let backfill break list
        logger.exception("retailer zone backfill failed")
        return 0


# ---------- master localities ----------
@router.get("/master-localities")
async def list_master_localities(current_user: dict = Depends(get_current_user)):
    """Return every master locality + the zone it currently belongs to."""
    _require_admin_or_staff(current_user)
    await _ensure_seeded()
    # Opportunistic backfill: once per process, make sure every retailer's
    # `zone` reflects its locality's current zone (case-insensitive match).
    # Historical data may have had free-text areas with casing drift, so a
    # one-time sweep fixes shops that are stuck on a blank zone.
    await _ensure_retailer_zones_backfilled()

    localities = await db.master_localities.find(
        {}, {"_id": 0}
    ).sort("name", 1).to_list(5000)

    # Resolve zone_name for convenience.
    zone_ids = {loc.get("zone_id") for loc in localities if loc.get("zone_id")}
    zones = {}
    if zone_ids:
        async for z in db.zones.find({"id": {"$in": list(zone_ids)}}, {"_id": 0, "id": 1, "name": 1}):
            zones[z["id"]] = z["name"]
    for loc in localities:
        loc["zone_name"] = zones.get(loc.get("zone_id")) if loc.get("zone_id") else None
    return localities


@router.post("/master-localities/sync-retailer-zones")
async def sync_all_retailer_zones(current_user: dict = Depends(get_current_user)):
    """One-shot admin tool: for every master locality, set the `zone` field
    on every retailer whose `area` matches that locality (case-insensitive)
    to the locality's current zone name. Clears `zone` for retailers whose
    locality is detached. Safe to run repeatedly.

    Used when retailers show a blank zone even though their area is mapped
    to a zone (user ask, Nov 2026).
    """
    _require_admin_or_staff(current_user)
    await _ensure_seeded()
    modified = await _backfill_all_retailer_zones_from_master()
    return {"updated": modified}


@router.post("/master-localities")
async def create_master_locality(payload: LocalityCreate, current_user: dict = Depends(get_current_user)):
    _require_admin_or_staff(current_user)
    name = _norm(payload.name)
    if not name:
        raise HTTPException(status_code=400, detail="Locality name is required.")

    # Case-insensitive uniqueness. Mongo doesn't collate without an index;
    # do an application-side check.
    existing = await db.master_localities.find_one(
        {"name": {"$regex": f"^{_regex_escape(name)}$", "$options": "i"}}
    )
    if existing:
        raise HTTPException(status_code=409, detail=f"Locality '{existing['name']}' already exists.")

    doc = {
        "id": str(uuid.uuid4()),
        "name": name,
        "zone_id": None,
        "created_at": _now_iso(),
    }

    # If the admin picked a zone up-front, attach it + sync retailers.
    picked_zone_id = (payload.zone_id or "").strip() or None
    if picked_zone_id:
        zone = await db.zones.find_one({"id": picked_zone_id}, {"_id": 0, "id": 1, "name": 1})
        if not zone:
            raise HTTPException(status_code=400, detail="Zone not found.")
        doc["zone_id"] = picked_zone_id
        await db.master_localities.insert_one(doc)
        # Retailers whose `area` matches this new locality name now inherit
        # the zone label immediately — no second round-trip required.
        await _resync_retailer_zones_for_locality_names([name], zone["name"])
    else:
        await db.master_localities.insert_one(doc)
    doc.pop("_id", None)
    return doc


@router.put("/master-localities/{locality_id}")
async def update_master_locality(
    locality_id: str,
    payload: LocalityUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Rename a locality and/or move it to a different zone.

    Keeping retailer rows in sync:
    - On zone change (incl. clearing to no zone): every retailer whose `area`
      matches this locality name gets their `zone` field updated to the new
      zone's name (or cleared if detached).
    - On rename: retailers still using the old `area` keep their current
      zone (same name, different label on the locality) — we do not rewrite
      `retailer.area` here because it is also used for free-text address
      search; admins can bulk-edit retailers separately if needed.
    """
    _require_admin_or_staff(current_user)
    loc = await db.master_localities.find_one({"id": locality_id})
    if not loc:
        raise HTTPException(status_code=404, detail="Locality not found.")

    updates: dict = {}

    # Rename handling (optional, with case-insensitive uniqueness).
    if payload.name is not None:
        new_name = _norm(payload.name)
        if not new_name:
            raise HTTPException(status_code=400, detail="Locality name cannot be empty.")
        if new_name.lower() != (loc.get("name") or "").lower():
            clash = await db.master_localities.find_one({
                "id": {"$ne": locality_id},
                "name": {"$regex": f"^{_regex_escape(new_name)}$", "$options": "i"},
            })
            if clash:
                raise HTTPException(status_code=409, detail=f"Locality '{clash['name']}' already exists.")
            updates["name"] = new_name
    else:
        new_name = loc.get("name") or ""

    # Zone handling: None → untouched; "" → unassign; otherwise move.
    zone_changed = False
    new_zone_name = ""
    if payload.zone_id is not None:
        raw_zid = payload.zone_id.strip()
        if raw_zid == "":
            # Unassign
            updates["zone_id"] = None
            zone_changed = (loc.get("zone_id") is not None)
        else:
            zone = await db.zones.find_one({"id": raw_zid}, {"_id": 0, "id": 1, "name": 1})
            if not zone:
                raise HTTPException(status_code=400, detail="Zone not found.")
            updates["zone_id"] = raw_zid
            new_zone_name = zone["name"]
            zone_changed = (loc.get("zone_id") != raw_zid)

    if not updates:
        # Nothing to update
        out = dict(loc)
        out.pop("_id", None)
        return out

    await db.master_localities.update_one({"id": locality_id}, {"$set": updates})

    # Sync retailer zones if the zone owner moved.
    if zone_changed:
        sync_name = updates.get("name") or new_name
        await _resync_retailer_zones_for_locality_names([sync_name], new_zone_name)
        # If the locality was renamed AND moved, also clear retailers whose
        # `area` is still the OLD name (they won't match the new locality any
        # more). Not applicable here because we only touch retailers by
        # current locality name — rename-only is handled below.

    # If only renamed (no zone change) we rely on the retailers still using
    # the old `area` string to keep whatever zone they already had — admins
    # can retitle retailer areas separately. (Keeps the endpoint simple and
    # predictable.)

    out = dict(loc)
    out.update(updates)
    out.pop("_id", None)
    return out



@router.delete("/master-localities/{locality_id}")
async def delete_master_locality(locality_id: str, current_user: dict = Depends(get_current_user)):
    _require_admin_or_staff(current_user)
    loc = await db.master_localities.find_one({"id": locality_id})
    if not loc:
        raise HTTPException(status_code=404, detail="Locality not found.")
    await db.master_localities.delete_one({"id": locality_id})
    # Clear zone on retailers whose area matches this locality.
    cleared = await _resync_retailer_zones_for_locality_names([loc["name"]], "")
    return {"deleted": True, "retailers_cleared": cleared}


# ---------- zones ----------
@router.get("/zones")
async def list_zones(current_user: dict = Depends(get_current_user)):
    """Return every zone with its localities inlined."""
    _require_admin_or_staff(current_user)
    await _ensure_seeded()

    zones = await db.zones.find({}, {"_id": 0}).sort("name", 1).to_list(1000)
    if not zones:
        return []

    zone_ids = [z["id"] for z in zones]
    localities = await db.master_localities.find(
        {"zone_id": {"$in": zone_ids}},
        {"_id": 0, "id": 1, "name": 1, "zone_id": 1},
    ).sort("name", 1).to_list(5000)

    by_zone = defaultdict(list)
    for loc in localities:
        by_zone[loc["zone_id"]].append({"id": loc["id"], "name": loc["name"]})

    # Count retailers per zone (by `area` ∈ this zone's locality names).
    all_localities = await db.master_localities.find(
        {}, {"_id": 0, "name": 1, "zone_id": 1},
    ).to_list(5000)
    names_by_zone = defaultdict(list)
    for loc in all_localities:
        if loc.get("zone_id"):
            names_by_zone[loc["zone_id"]].append(loc["name"])

    retailer_counts = {}
    for zid, names in names_by_zone.items():
        if not names:
            retailer_counts[zid] = 0
            continue
        retailer_counts[zid] = await db.users.count_documents({
            "role": "retailer",
            "area": {"$in": names},
        })

    for z in zones:
        z["localities"] = by_zone.get(z["id"], [])
        z["locality_count"] = len(z["localities"])
        z["retailer_count"] = retailer_counts.get(z["id"], 0)
    return zones


@router.post("/zones")
async def create_zone(payload: ZoneCreate, current_user: dict = Depends(get_current_user)):
    _require_admin_or_staff(current_user)
    name = _norm(payload.name)
    if not name:
        raise HTTPException(status_code=400, detail="Zone name is required.")

    existing = await db.zones.find_one(
        {"name": {"$regex": f"^{_regex_escape(name)}$", "$options": "i"}}
    )
    if existing:
        raise HTTPException(status_code=409, detail=f"Zone '{existing['name']}' already exists.")

    now = _now_iso()
    zone_id = str(uuid.uuid4())
    doc = {"id": zone_id, "name": name, "created_at": now, "updated_at": now}
    await db.zones.insert_one(doc)

    # Attach localities.
    if payload.locality_ids:
        await _reassign_localities(zone_id, name, payload.locality_ids)

    doc.pop("_id", None)
    doc["localities"] = await _fetch_zone_localities(zone_id)
    return doc


@router.put("/zones/{zone_id}")
async def update_zone(zone_id: str, payload: ZoneUpdate, current_user: dict = Depends(get_current_user)):
    _require_admin_or_staff(current_user)
    zone = await db.zones.find_one({"id": zone_id})
    if not zone:
        raise HTTPException(status_code=404, detail="Zone not found.")

    new_name = _norm(payload.name) if payload.name is not None else zone["name"]
    if not new_name:
        raise HTTPException(status_code=400, detail="Zone name cannot be empty.")

    # Detect name collision with a different zone.
    if new_name.lower() != (zone.get("name") or "").lower():
        clash = await db.zones.find_one({
            "id": {"$ne": zone_id},
            "name": {"$regex": f"^{_regex_escape(new_name)}$", "$options": "i"},
        })
        if clash:
            raise HTTPException(status_code=409, detail=f"Zone '{clash['name']}' already exists.")

    old_name = zone.get("name") or ""
    await db.zones.update_one(
        {"id": zone_id},
        {"$set": {"name": new_name, "updated_at": _now_iso()}},
    )

    # Renaming? Fix retailer `zone` strings that pointed at the old name.
    if old_name and new_name and old_name != new_name:
        current_locality_names = [
            l["name"] async for l in db.master_localities.find(
                {"zone_id": zone_id}, {"_id": 0, "name": 1}
            )
        ]
        if current_locality_names:
            await _resync_retailer_zones_for_locality_names(current_locality_names, new_name)

    # Reassign localities if provided.
    if payload.locality_ids is not None:
        await _reassign_localities(zone_id, new_name, payload.locality_ids)

    out = {
        "id": zone_id,
        "name": new_name,
        "localities": await _fetch_zone_localities(zone_id),
    }
    return out


@router.delete("/zones/{zone_id}")
async def delete_zone(zone_id: str, current_user: dict = Depends(get_current_user)):
    _require_admin_or_staff(current_user)
    zone = await db.zones.find_one({"id": zone_id})
    if not zone:
        raise HTTPException(status_code=404, detail="Zone not found.")

    # Collect affected localities + names (for retailer resync).
    locs = await db.master_localities.find(
        {"zone_id": zone_id},
        {"_id": 0, "id": 1, "name": 1},
    ).to_list(5000)
    loc_names = [l["name"] for l in locs]

    # Free localities.
    await db.master_localities.update_many(
        {"zone_id": zone_id},
        {"$set": {"zone_id": None}},
    )
    # Delete zone.
    await db.zones.delete_one({"id": zone_id})
    # Clear retailers that were in this zone via their area.
    cleared = await _resync_retailer_zones_for_locality_names(loc_names, "")
    return {"deleted": True, "retailers_cleared": cleared, "localities_freed": len(locs)}


# ---------- internal ----------
async def _fetch_zone_localities(zone_id: str):
    return [
        {"id": l["id"], "name": l["name"]}
        async for l in db.master_localities.find(
            {"zone_id": zone_id},
            {"_id": 0, "id": 1, "name": 1},
        ).sort("name", 1)
    ]


async def _reassign_localities(zone_id: str, zone_name: str, locality_ids: List[str]):
    """Ensure this zone owns exactly `locality_ids`, nothing more/less.
    - Pulls the given localities from any prior zone (one-zone rule).
    - Removes localities that used to be here but aren't in the new list.
    - Keeps every retailer's `zone` string in sync with the owning zone.
    """
    # Current owners of the incoming localities (before update).
    incoming = await db.master_localities.find(
        {"id": {"$in": list(locality_ids)}},
        {"_id": 0, "id": 1, "name": 1, "zone_id": 1},
    ).to_list(5000)
    incoming_names = [l["name"] for l in incoming]
    prior_zone_ids = {l["zone_id"] for l in incoming if l.get("zone_id") and l["zone_id"] != zone_id}

    # Localities currently owned by this zone (to figure out "removed").
    current_names = [
        l["name"]
        async for l in db.master_localities.find(
            {"zone_id": zone_id}, {"_id": 0, "name": 1}
        )
    ]
    incoming_set = set(incoming_names)
    removed_names = [n for n in current_names if n not in incoming_set]

    # Clear old zone_id on anything that used to be here but isn't now.
    if removed_names:
        await db.master_localities.update_many(
            {"zone_id": zone_id, "name": {"$in": removed_names}},
            {"$set": {"zone_id": None}},
        )

    # Attach incoming to this zone (overwrites prior ownership — enforces
    # one-zone-per-locality).
    if locality_ids:
        await db.master_localities.update_many(
            {"id": {"$in": locality_ids}},
            {"$set": {"zone_id": zone_id}},
        )

    # Retailer resync:
    # - Incoming localities → retailer.zone = this zone's name.
    # - Removed localities → retailer.zone = ''.
    if incoming_names:
        await _resync_retailer_zones_for_locality_names(incoming_names, zone_name)
    if removed_names:
        await _resync_retailer_zones_for_locality_names(removed_names, "")

    # Also, for every prior zone that lost a locality: the retailers under
    # the *remaining* localities of those prior zones still carry that
    # zone's name (we only cleared the removed ones above, which is correct
    # because we also just set the incoming retailers to the new zone's
    # name — that overrides anything stale). No further work needed.
    _ = prior_zone_ids  # kept for readability


def _regex_escape(s: str) -> str:
    """Escape user-provided strings before using them as Mongo $regex."""
    import re
    return re.escape(s)
