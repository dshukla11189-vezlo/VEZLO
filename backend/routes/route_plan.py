"""
Route Plan Routes
=================
Handles daily route planning for delivery operations.
Allows grouping retailers by zone, reordering, and vehicle assignment.
"""
from fastapi import APIRouter, HTTPException, Depends
from datetime import datetime, timezone
from typing import List, Optional
from pydantic import BaseModel
import uuid
import math

from dependencies import db, get_current_user, logger

router = APIRouter(tags=["route-plan"])


# ============================================================================
# MODELS
# ============================================================================
class RetailerInRoute(BaseModel):
    retailer_id: str
    retailer_name: str
    area: str
    qty: float
    crate_count: Optional[int] = None
    assigned_to: Optional[str] = None
    assigned_to_name: Optional[str] = None
    order: int


class ZoneData(BaseModel):
    zone_name: str
    vehicle_type: str  # "Auto" or "Tempo"
    total_qty: float
    total_crates: int
    retailers: List[RetailerInRoute]


class RoutePlanSave(BaseModel):
    date: str
    zones: List[ZoneData]


# ============================================================================
# HELPERS
# ============================================================================
def calculate_crate_count(qty: float) -> int:
    """Default crate count for a freshly generated route plan.

    Users enter crate counts manually per retailer, so a brand-new plan has
    no crate data. Historical/saved plans keep whatever value was saved.
    """
    return 0


def suggest_vehicle(total_crates: int) -> str:
    """Suggest vehicle type based on crate count. < 9 = Auto, >= 9 = Tempo"""
    return "Auto" if total_crates < 9 else "Tempo"


async def get_field_team_name(user_id: str) -> str:
    """Get field team member's name from user ID."""
    if not user_id:
        return "Unassigned"
    user = await db.users.find_one({"id": user_id}, {"_id": 0, "name": 1})
    return user.get("name", "Unknown") if user else "Unknown"


# ============================================================================
# ROUTES
# ============================================================================
@router.get("/route-plan")
async def get_route_plan(
    date: str,
    regenerate: bool = False,
    current_user: dict = Depends(get_current_user)
):
    """
    Get route plan for a specific date.
    If saved plan exists, return it. Otherwise, generate from indent data.
    
    Args:
        date: Date in YYYY-MM-DD format
        regenerate: If True, ignore saved plan and regenerate from fresh data
    
    Returns:
        Route plan with zones, retailers, vehicle assignments
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can access route plan")
    
    # Check if saved plan exists (unless regenerate is requested)
    if not regenerate:
        saved_plan = await db.route_plans.find_one(
            {"date": date},
            {"_id": 0}
        )
        
        if saved_plan:
            # Enrich every saved row with the latest route fields so
            # Sequence #, phone, and the red "missing sequence" chip stay
            # up to date even if the plan was saved before those fields
            # existed (user ask, Nov 2026).
            saved_rids = []
            for zone in saved_plan.get("zones", []):
                for r in zone.get("retailers", []):
                    if r.get("retailer_id"):
                        saved_rids.append(r["retailer_id"])
            retailer_detail_map: dict = {}
            if saved_rids:
                live_retailers = await db.users.find(
                    {"id": {"$in": list(set(saved_rids))}, "role": "retailer"},
                    {
                        "_id": 0,
                        "id": 1,
                        "delivery_sequence_num": 1,
                        "delivery_after_retailer_id": 1,
                        "contact": 1,
                    }
                ).to_list(len(saved_rids))
                retailer_detail_map = {r["id"]: r for r in live_retailers}

            # Return saved plan with field team names populated
            for zone in saved_plan.get("zones", []):
                for retailer in zone.get("retailers", []):
                    if retailer.get("assigned_to") and not retailer.get("assigned_to_name"):
                        retailer["assigned_to_name"] = await get_field_team_name(retailer["assigned_to"])
                    live = retailer_detail_map.get(retailer.get("retailer_id")) or {}
                    retailer["delivery_sequence_num"] = live.get("delivery_sequence_num")
                    retailer["delivery_after_retailer_id"] = live.get("delivery_after_retailer_id")
                    retailer["contact"] = live.get("contact") or retailer.get("contact") or ""
                # Apply the same ordering rules to saved plans so they stay
                # in sync with the latest delivery_sequence_num / anchors the
                # admin set in User Management after the plan was first
                # saved (user ask, Nov 2026). Admin can still drag to
                # override and re-save.
                zone["retailers"] = _order_zone_retailers(zone.get("retailers", []))
                for i, r in enumerate(zone["retailers"], start=1):
                    r["order"] = i
            return saved_plan
    else:
        # Delete old saved plan if regenerating
        await db.route_plans.delete_one({"date": date})
        logger.info(f"Regenerating route plan for {date} - deleted old saved plan")
    
    # Generate plan from indent data
    return await generate_route_plan_from_indents(date)


def _order_zone_retailers(retailers: list) -> list:
    """Order retailers within a zone for the Route Plan tab.

    Rules (user ask, Nov 2026):
    1. Retailers with a `delivery_sequence_num` go first, sorted ascending.
       Sequence number wins over any conflicting "delivery after" link.
    2. Retailers with no seq_num but a `delivery_after_retailer_id` get
       slotted into the ordered list right after the referenced anchor.
       If several share the same anchor, they keep their insertion order.
       If the anchor is itself seq-less and after-less, both end up in
       the trailing block preserving insertion order.
    3. Everything else (no seq_num, no anchor) is appended, preserving
       insertion order so the admin's historical order isn't scrambled.
    """
    if not retailers:
        return retailers

    def _seq_of(r):
        v = r.get("delivery_sequence_num")
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    with_seq = [r for r in retailers if _seq_of(r) is not None]
    with_seq.sort(key=_seq_of)

    seqless = [r for r in retailers if _seq_of(r) is None]
    # Partition seqless by whether they have an anchor.
    pending = [r for r in seqless if (r.get("delivery_after_retailer_id") or "").strip()]
    trailing = [r for r in seqless if not (r.get("delivery_after_retailer_id") or "").strip()]

    ordered = list(with_seq) + list(trailing)

    # Insert each pending row after its anchor; defer rows whose anchor is
    # still pending until the next pass. Give up after N passes to avoid
    # chains that never resolve (e.g. circular references).
    for _ in range(len(pending) + 1):
        if not pending:
            break
        placed = []
        unplaced = []
        id_pos = {r["retailer_id"]: i for i, r in enumerate(ordered)}
        for row in pending:
            anchor = row.get("delivery_after_retailer_id")
            pos = id_pos.get(anchor)
            if pos is None:
                unplaced.append(row)
                continue
            ordered.insert(pos + 1, row)
            # Rebuild id_pos because insertion shifted indices.
            id_pos = {r["retailer_id"]: i for i, r in enumerate(ordered)}
            placed.append(row)
        if not placed:
            # No progress — anchors point outside the zone or cycle.
            break
        pending = unplaced

    # Any still-pending rows (anchor not in this zone / cycle): append at
    # the end so they still get a slot.
    ordered.extend(pending)
    return ordered


async def generate_route_plan_from_indents(date: str) -> dict:
    """
    Generate a fresh route plan from retailer indents for the given date.
    Groups retailers by zone and calculates crate counts.
    Falls back to dispatch data if indent qty is 0.
    """
    # Get all retailer indents for the date
    indents = await db.retailer_indents.find(
        {"indent_date": {"$regex": f"^{date}"}},
        {"_id": 0, "retailer_id": 1, "retailer_name": 1, "items": 1}
    ).to_list(1000)
    
    # Also get dispatch data as fallback (indent qty might be 0 in some environments)
    dispatches = await db.retailer_dispatches.find(
        {"dispatch_date": {"$regex": f"^{date}"}},
        {"_id": 0, "retailer_id": 1, "retailer_name": 1, "items": 1}
    ).to_list(1000)
    
    # Build a map of dispatch qty by retailer
    dispatch_qty_map = {}
    for dispatch in dispatches:
        retailer_id = dispatch["retailer_id"]
        total_qty = sum(
            float(item.get("indent_qty", 0) or item.get("supplied_qty", 0) or item.get("quantity", 0) or 0)
            for item in dispatch.get("items", [])
        )
        dispatch_qty_map[retailer_id] = total_qty
    
    # Combine indent retailers with dispatch retailers
    all_retailer_ids = set()
    retailer_data_map = {}  # retailer_id -> {name, qty}
    
    for indent in indents:
        retailer_id = indent["retailer_id"]
        all_retailer_ids.add(retailer_id)
        # Check for indent_qty (dispatched indents) or quantity (pending indents)
        total_qty = sum(
            float(item.get("indent_qty", 0) or item.get("quantity", 0) or 0)
            for item in indent.get("items", [])
        )
        # Use dispatch qty if indent qty is 0
        if total_qty == 0:
            total_qty = dispatch_qty_map.get(retailer_id, 0)
        retailer_data_map[retailer_id] = {
            "name": indent.get("retailer_name"),
            "qty": total_qty
        }
    
    # Add dispatches that might not be in indents
    for dispatch in dispatches:
        retailer_id = dispatch["retailer_id"]
        if retailer_id not in retailer_data_map:
            all_retailer_ids.add(retailer_id)
            total_qty = sum(
                float(item.get("indent_qty", 0) or item.get("supplied_qty", 0) or item.get("quantity", 0) or 0)
                for item in dispatch.get("items", [])
            )
            retailer_data_map[retailer_id] = {
                "name": dispatch.get("retailer_name"),
                "qty": total_qty
            }
    
    if not all_retailer_ids:
        return {
            "date": date,
            "zones": [],
            "is_saved": False,
            "message": "No indents or dispatches found for this date"
        }
    
    # Get retailer details (zone, area, assigned_to, sequence, phone,
    # and the "deliver after" anchor so we can order the zone's rows).
    retailers = await db.users.find(
        {"id": {"$in": list(all_retailer_ids)}, "role": "retailer"},
        {
            "_id": 0,
            "id": 1,
            "company_name": 1,
            "zone": 1,
            "area": 1,
            "assigned_to": 1,
            "delivery_sequence_num": 1,
            "delivery_after_retailer_id": 1,
            "contact": 1,
        }
    ).to_list(1000)
    
    retailer_map = {r["id"]: r for r in retailers}
    
    # Get field team member names
    field_team_ids = list(set(r.get("assigned_to") for r in retailers if r.get("assigned_to")))
    field_team_users = await db.users.find(
        {"id": {"$in": field_team_ids}},
        {"_id": 0, "id": 1, "name": 1}
    ).to_list(100)
    field_team_map = {u["id"]: u.get("name", "Unknown") for u in field_team_users}
    
    # Group by zone
    zones_data = {}
    
    for retailer_id in all_retailer_ids:
        retailer_info = retailer_map.get(retailer_id, {})
        data = retailer_data_map.get(retailer_id, {})
        
        zone_name = retailer_info.get("zone") or "Unassigned"
        area = retailer_info.get("area") or ""
        assigned_to = retailer_info.get("assigned_to")
        assigned_to_name = field_team_map.get(assigned_to, "Unassigned") if assigned_to else "Unassigned"
        
        total_qty = data.get("qty", 0)
        
        if total_qty <= 0:
            continue  # Skip retailers with no qty
        
        crate_count = calculate_crate_count(total_qty)

        if zone_name not in zones_data:
            zones_data[zone_name] = {
                "zone_name": zone_name,
                "retailers": [],
                "total_qty": 0,
                "total_crates": 0
            }

        zones_data[zone_name]["retailers"].append({
            "retailer_id": retailer_id,
            "retailer_name": data.get("name") or retailer_info.get("company_name", "Unknown"),
            "area": area,
            "qty": total_qty,
            # None = user hasn't entered a crate count yet (blank). We
            # explicitly distinguish this from 0 so the Print guard can
            # block when any row is still blank.
            "crate_count": None,
            "assigned_to": assigned_to,
            "assigned_to_name": assigned_to_name,
            "order": len(zones_data[zone_name]["retailers"]) + 1,
            # Route-planning fields (user ask, Nov 2026): rows are sorted
            # by delivery_sequence_num asc; rows without seq_num anchor to
            # `delivery_after_retailer_id` if present; everything else goes
            # last. UI shows phone + red "seq missing" chip on nulls.
            "delivery_sequence_num": retailer_info.get("delivery_sequence_num"),
            "delivery_after_retailer_id": retailer_info.get("delivery_after_retailer_id"),
            "contact": retailer_info.get("contact") or "",
        })

        zones_data[zone_name]["total_qty"] += total_qty
        zones_data[zone_name]["total_crates"] += crate_count
    
    # Convert to list and add vehicle suggestions
    zones_list = []
    for zone_name in sorted(zones_data.keys()):
        zone = zones_data[zone_name]
        # Default delivery order per zone: ascending route_sequence_num,
        # then "after X" anchors, then everything else in insertion order.
        zone["retailers"] = _order_zone_retailers(zone["retailers"])
        # Re-stamp the display order so saved plans + UI stay in sync.
        for i, r in enumerate(zone["retailers"], start=1):
            r["order"] = i
        zone["vehicle_type"] = suggest_vehicle(zone["total_crates"])
        zones_list.append(zone)
    
    return {
        "date": date,
        "zones": zones_list,
        "is_saved": False
    }


@router.post("/route-plan")
async def save_route_plan(
    plan: RoutePlanSave,
    current_user: dict = Depends(get_current_user)
):
    """
    Save a route plan with user modifications (order changes, zone moves, vehicle types).
    
    Args:
        plan: Route plan data with zones and retailers
    
    Returns:
        Success message with plan ID
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can save route plan")
    
    # Check if this is a historical date (non-admin can't modify)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if plan.date < today and current_user["role"] != "admin":
        raise HTTPException(
            status_code=403, 
            detail="Only admin can modify historical route plans"
        )
    
    # Prepare document
    plan_doc = {
        "date": plan.date,
        "zones": [zone.model_dump() for zone in plan.zones],
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "updated_by": current_user["user_id"]
    }
    
    # Check if plan exists
    existing = await db.route_plans.find_one({"date": plan.date})
    
    if existing:
        # Update existing plan
        await db.route_plans.update_one(
            {"date": plan.date},
            {"$set": plan_doc}
        )
        logger.info(f"Route plan updated for {plan.date} by {current_user['email']}")
        return {"message": "Route plan updated successfully", "date": plan.date}
    else:
        # Create new plan
        plan_doc["id"] = str(uuid.uuid4())
        plan_doc["created_at"] = datetime.now(timezone.utc).isoformat()
        plan_doc["created_by"] = current_user["user_id"]
        
        await db.route_plans.insert_one(plan_doc)
        logger.info(f"Route plan created for {plan.date} by {current_user['email']}")
        return {"message": "Route plan saved successfully", "id": plan_doc["id"], "date": plan.date}


@router.get("/route-plan/history")
async def get_route_plan_history(
    limit: int = 30,
    current_user: dict = Depends(get_current_user)
):
    """
    Get list of dates that have saved route plans.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can access route plan history")
    
    plans = await db.route_plans.find(
        {},
        {"_id": 0, "date": 1, "updated_at": 1, "zones": 1}
    ).sort("date", -1).limit(limit).to_list(limit)
    
    # Add summary info
    for plan in plans:
        zones = plan.get("zones", [])
        plan["total_retailers"] = sum(len(z.get("retailers", [])) for z in zones)
        plan["total_zones"] = len(zones)
        del plan["zones"]  # Remove full zone data for list view
    
    return plans
