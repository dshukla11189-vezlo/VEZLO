"""
Field Team Routes
=================
Handles Field Team dashboard, assigned retailers,
aggregate views, and order placement on behalf of retailers.
"""
from fastapi import APIRouter, HTTPException, Depends, Query
from datetime import datetime, timezone, timedelta
from typing import Optional, List
from collections import defaultdict
import uuid

from dependencies import (
    db,
    get_current_user,
    logger,
)
from models import RetailerIndentCreate, RetailerIndentItem
from routes.retailer_portal import compute_retailer_payment_details, compute_retailer_payment_summary, attach_credit_notes_to_rejections, overlay_canonical_variant_names
from utils.retailers import (
    classify_retailer_lifecycle,
    recent_invoice_cutoff_iso,
    RETAILER_LIFECYCLE_CATEGORIES,
)

router = APIRouter(tags=["field_team"])


async def _overlay_canonical_variant_names(dispatches: list) -> list:
    """Thin wrapper around the shared retailer_portal helper so field team
    dispatches also get canonical variant names overlaid before returning
    to the Record Rejection dropdown."""
    return await overlay_canonical_variant_names(dispatches)


def get_ist_today():
    """Get today's date in IST"""
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist).date()


async def get_field_team_assigned_retailer_ids(field_team_id: str) -> List[str]:
    """
    Get list of retailer IDs assigned to a field team member.
    Retailers have 'assigned_to' field pointing to the field team user's ID.
    """
    # Find all retailers where assigned_to equals the field team user's ID
    retailers = await db.users.find(
        {"role": "retailer", "assigned_to": field_team_id},
        {"_id": 0, "id": 1}
    ).to_list(500)
    
    return [r["id"] for r in retailers]


async def verify_retailer_assigned_to_field_team(retailer_id: str, field_team_id: str) -> dict:
    """
    Verify a retailer is assigned to the field team member and return the retailer doc.
    Raises HTTPException if not found or not assigned.
    """
    # Query retailer directly - check both ID and assigned_to
    retailer = await db.users.find_one(
        {"id": retailer_id, "role": "retailer", "assigned_to": field_team_id},
        {"_id": 0, "password": 0}
    )
    
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found or not assigned to you")
    
    return retailer


@router.get("/field-team/assigned-retailers")
async def get_assigned_retailers(current_user: dict = Depends(get_current_user)):
    """
    Get list of retailers assigned to the current Field Team member.
    Returns basic retailer info for dropdown selection.
    
    Note: Retailers have 'assigned_to' field pointing to the field team user's ID.
    """
    if current_user.get("role") != "field_team":
        raise HTTPException(status_code=403, detail="Only field team members can access this endpoint")
    
    field_team_id = current_user.get("user_id")
    
    # Find all retailers assigned to this field team member
    retailers = await db.users.find(
        {"role": "retailer", "assigned_to": field_team_id},
        {"_id": 0, "password": 0}
    ).to_list(500)
    
    return {
        "field_team_id": field_team_id,
        "assigned_count": len(retailers),
        "retailers": retailers
    }


@router.get("/field-team/portfolio-summary")
async def get_field_team_portfolio_summary(
    current_user: dict = Depends(get_current_user)
):
    """
    Get aggregated portfolio summary for Field Team member.
    Shows cumulative metrics across all assigned retailers.
    
    Note: Retailers have 'assigned_to' field pointing to the field team user's ID.
    """
    if current_user.get("role") != "field_team":
        raise HTTPException(status_code=403, detail="Only field team members can access this endpoint")
    
    field_team_id = current_user.get("user_id")
    today = get_ist_today()
    
    # Get all retailers assigned to this field team member
    retailers = await db.users.find(
        {"role": "retailer", "assigned_to": field_team_id},
        {"_id": 0, "id": 1, "name": 1, "company_name": 1, "upfront_collection_percentage": 1, "commission_percentage": 1, "status": 1, "created_at": 1, "zone": 1}
    ).to_list(500)
    
    if not retailers:
        return {
            "field_team_id": field_team_id,
            "total_retailers": 0,
            "active_retailers": 0,
            "churned_retailers": 0,
            "live_retailers": 0,
            "new_retailers": 0,
            "dormant_retailers": 0,
            "onboarded_not_live": 0,
            "old_leads": 0,
            "pending_to_go_live": 0,
            "tomorrow_indents_by_bucket": {
                "live": 0, "new": 0, "dormant": 0,
                "onboarded_not_live": 0, "old_leads": 0, "churned": 0, "total": 0,
            },
            "summary": {
                "total_outstanding": 0,
                "immediately_payable": 0,
                "overdue": 0,
                "pending_indents": 0,
                "today_dispatches": 0,
                "today_dispatch_value": 0
            },
            "retailer_summaries": []
        }
    
    retailer_ids = [r["id"] for r in retailers]
    retailer_map = {r["id"]: r for r in retailers}
    
    # Get upfront percentage for each retailer
    retailer_upfront_map = {r["id"]: r.get("upfront_collection_percentage", 50) for r in retailers}
    
    # Fetch pending/partial invoices for all assigned retailers
    invoices = await db.retailer_invoices.find(
        {"retailer_id": {"$in": retailer_ids}, "status": {"$in": ["pending", "partial"]}},
        {"_id": 0}
    ).to_list(10000)
    
    # Fetch pending indents for today onwards
    today_str = today.isoformat()
    pending_indents = await db.retailer_indents.find(
        {
            "retailer_id": {"$in": retailer_ids},
            "status": "pending",
            "indent_date": {"$gte": today_str}
        },
        {"_id": 0, "retailer_id": 1, "id": 1}
    ).to_list(1000)
    
    # Fetch today's dispatches
    today_dispatches = await db.retailer_dispatches.find(
        {
            "retailer_id": {"$in": retailer_ids},
            "dispatch_date": {"$gte": today_str, "$lte": today_str + "T23:59:59"}
        },
        {"_id": 0, "retailer_id": 1, "total_mrp_value": 1}
    ).to_list(1000)
    
    # Aggregate by retailer
    retailer_summaries = []
    total_outstanding = 0
    total_immediately_payable = 0
    total_overdue = 0
    
    # Group invoices by retailer
    invoices_by_retailer = defaultdict(list)
    for inv in invoices:
        invoices_by_retailer[inv.get("retailer_id")].append(inv)
    
    # Group indents by retailer
    indents_by_retailer = defaultdict(int)
    for indent in pending_indents:
        indents_by_retailer[indent.get("retailer_id")] += 1
    
    # Group dispatches by retailer
    dispatches_by_retailer = defaultdict(lambda: {"count": 0, "value": 0})
    for disp in today_dispatches:
        rid = disp.get("retailer_id")
        dispatches_by_retailer[rid]["count"] += 1
        dispatches_by_retailer[rid]["value"] += disp.get("total_mrp_value", 0) or 0
    
    for retailer in retailers:
        rid = retailer["id"]
        shop_name = retailer.get("company_name") or retailer.get("name", "Unknown")
        upfront_pct = retailer_upfront_map.get(rid, 50)
        is_full_upfront = upfront_pct == 100
        
        # Calculate outstanding and immediately payable for this retailer
        retailer_outstanding = 0
        retailer_immediately_payable = 0
        retailer_overdue = 0
        # Collect per-invoice pending so we can compute the new
        # "Payable Now (excluding latest)" + "Total Overdue" numbers that
        # the field-team cards on mobile now show (user ask, Dec 2026).
        # Each entry: (date_obj, pending_amount).
        pending_invoice_rows = []
        
        for inv in invoices_by_retailer.get(rid, []):
            # Parse invoice date
            inv_date = inv.get("invoice_date")
            if isinstance(inv_date, str):
                inv_date_obj = datetime.fromisoformat(inv_date[:10]).date()
            elif isinstance(inv_date, datetime):
                inv_date_obj = inv_date.date()
            else:
                continue
            
            # Calculate pending amount
            gross_value = inv.get("gross_value", 0) or inv.get("total_mrp_value", 0) or 0
            rejection_amount = inv.get("rejection_amount", 0) or 0
            commission_amount = inv.get("commission_amount", 0) or 0
            paid_amount = inv.get("paid_amount", 0) or 0
            total_credit_adjusted = inv.get("total_credit_adjusted", 0) or 0
            
            net_payable = inv.get("net_payable", 0) or 0
            if net_payable <= 0:
                net_payable = gross_value - rejection_amount - commission_amount
            
            final_payable = net_payable - total_credit_adjusted
            pending_amount = max(0, final_payable - paid_amount)
            
            if pending_amount <= 0:
                continue
            
            retailer_outstanding += pending_amount
            pending_invoice_rows.append((inv_date_obj, pending_amount))
            
            # Calculate days since invoice
            days_since = (today - inv_date_obj).days
            
            if is_full_upfront:
                # 100% upfront: all pending is immediately payable
                retailer_immediately_payable += pending_amount
                if days_since > 0:
                    retailer_overdue += pending_amount
            else:
                # Standard logic
                upfront_portion = final_payable * (upfront_pct / 100)
                unpaid_upfront = max(0, upfront_portion - paid_amount)
                
                if days_since == 0:
                    # Today's invoice: upfront portion due
                    retailer_immediately_payable += min(upfront_portion, pending_amount)
                elif days_since >= 1 and days_since <= 4:
                    # 1-4 days: unpaid upfront is due
                    if unpaid_upfront > 0:
                        retailer_immediately_payable += unpaid_upfront
                elif days_since >= 5:
                    # 5+ days: full pending is due and overdue
                    retailer_immediately_payable += pending_amount
                    retailer_overdue += pending_amount
        
        total_outstanding += retailer_outstanding
        total_immediately_payable += retailer_immediately_payable
        total_overdue += retailer_overdue

        # New card-level numbers for the field-team retailer card:
        #   Total Overdue = sum + count of ALL pending invoices
        #   Payable Now   = sum + count of all pending invoices EXCEPT the
        #                   most recent one (latest invoice is still "fresh"
        #                   and should not be chased yet).
        total_overdue_amount = round(sum(p for _, p in pending_invoice_rows), 2)
        total_overdue_count = len(pending_invoice_rows)
        if total_overdue_count > 0:
            # Sort by date desc; the first row is the "latest" invoice.
            pending_invoice_rows.sort(key=lambda r: r[0], reverse=True)
            payable_rows = pending_invoice_rows[1:]
            payable_now_amount = round(sum(p for _, p in payable_rows), 2)
            payable_now_count = len(payable_rows)
        else:
            payable_now_amount = 0.0
            payable_now_count = 0
        
        retailer_summaries.append({
            "retailer_id": rid,
            "retailer_name": shop_name,
            "status": retailer.get("status", "active"),
            "upfront_percentage": upfront_pct,
            "commission_percentage": retailer.get("commission_percentage", 0),
            "outstanding": round(retailer_outstanding, 2),
            "immediately_payable": round(retailer_immediately_payable, 2),
            "overdue": round(retailer_overdue, 2),
            # New per-card fields (sum + count).
            "payable_now_amount": payable_now_amount,
            "payable_now_count": payable_now_count,
            "total_overdue_amount": total_overdue_amount,
            "total_overdue_count": total_overdue_count,
            "pending_indents": indents_by_retailer.get(rid, 0),
            "today_dispatches": dispatches_by_retailer.get(rid, {}).get("count", 0),
            "today_dispatch_value": round(dispatches_by_retailer.get(rid, {}).get("value", 0), 2),
            "created_at": retailer.get("created_at"),
            "zone": retailer.get("zone") or "Unassigned",
        })
    
    # Sort by outstanding (descending)
    retailer_summaries.sort(key=lambda x: x["outstanding"], reverse=True)
    
    # ---- Lifecycle classification (New / Dormant / Live / Onboarded-not-Live / Churned) ----
    # Fetch invoice sets once and reuse. "Delivery" = retailer_invoices row.
    today_ist = get_ist_today()
    cutoff_iso = recent_invoice_cutoff_iso(today_ist)
    delivered_ever = set(await db.retailer_invoices.distinct(
        "retailer_id", {"retailer_id": {"$in": retailer_ids}}
    ))
    delivered_recent = set(await db.retailer_invoices.distinct(
        "retailer_id",
        {"retailer_id": {"$in": retailer_ids}, "invoice_date": {"$gte": cutoff_iso}},
    ))

    lifecycle_counts = {k: 0 for k in RETAILER_LIFECYCLE_CATEGORIES}
    bucket_by_rid: dict = {}
    for r in retailers:
        bucket = classify_retailer_lifecycle(
            r, today=today_ist,
            delivered_ever=delivered_ever,
            delivered_recent=delivered_recent,
        )
        lifecycle_counts[bucket] += 1
        bucket_by_rid[r["id"]] = bucket

    # Attach bucket to each retailer_summary row so the UI can group / collapse by it.
    for row in retailer_summaries:
        row["bucket"] = bucket_by_rid.get(row["retailer_id"], "onboarded_not_live")

    # Tomorrow indent counts per bucket so the FT cards + bottom list + side
    # menu can show "X/Y indents for tomorrow" (user ask, Nov 2026).
    tomorrow_iso = (today_ist + timedelta(days=1)).isoformat()
    tomorrow_rids = set(await db.retailer_indents.distinct(
        "retailer_id",
        {
            "retailer_id": {"$in": retailer_ids},
            "indent_date": tomorrow_iso,
            "status": {"$ne": "cancelled"},
        },
    ))
    tomorrow_counts = {k: 0 for k in RETAILER_LIFECYCLE_CATEGORIES}
    for rid in tomorrow_rids:
        b = bucket_by_rid.get(rid)
        if b:
            tomorrow_counts[b] += 1
    # Flag each retailer summary with has_tomorrow_indent so the bottom list
    # and side menu can show a "✓" per retailer when expanded.
    for row in retailer_summaries:
        row["has_tomorrow_indent"] = row["retailer_id"] in tomorrow_rids

    active_count = sum(1 for r in retailers if (r.get("status") or "active").lower() != "churned")
    churned_count = len(retailers) - active_count
    pending_to_go_live = lifecycle_counts["onboarded_not_live"]
    
    return {
        "field_team_id": field_team_id,
        "total_retailers": len(retailers),
        "active_retailers": active_count,
        "live_retailers": lifecycle_counts["live"],
        "new_retailers": lifecycle_counts["new"],
        "dormant_retailers": lifecycle_counts["dormant"],
        "onboarded_not_live": lifecycle_counts["onboarded_not_live"],
        "old_leads": lifecycle_counts["old_leads"],
        "churned_retailers": churned_count,
        "pending_to_go_live": pending_to_go_live,
        # "X/Y indents for tomorrow" per bucket (user ask, Nov 2026).
        "tomorrow_indents_by_bucket": {
            "live": tomorrow_counts["live"],
            "new": tomorrow_counts["new"],
            "dormant": tomorrow_counts["dormant"],
            "onboarded_not_live": tomorrow_counts["onboarded_not_live"],
            "old_leads": tomorrow_counts["old_leads"],
            "churned": tomorrow_counts["churned"],
            "total": sum(tomorrow_counts.values()),
        },
        "summary": {
            "total_outstanding": round(total_outstanding, 2),
            "immediately_payable": round(total_immediately_payable, 2),
            "overdue": round(total_overdue, 2),
            "pending_indents": sum(indents_by_retailer.values()),
            "today_dispatches": sum(d["count"] for d in dispatches_by_retailer.values()),
            "today_dispatch_value": round(sum(d["value"] for d in dispatches_by_retailer.values()), 2)
        },
        "retailer_summaries": retailer_summaries
    }


@router.get("/field-team/pending-to-go-live")
async def get_field_team_pending_to_go_live(current_user: dict = Depends(get_current_user)):
    """
    Get list of assigned retailers who are active but don't have any invoice yet.
    These are retailers assigned to this field team member who haven't made their first order.
    """
    if current_user.get("role") != "field_team":
        raise HTTPException(status_code=403, detail="Only field team members can access this endpoint")
    
    field_team_id = current_user.get("user_id")
    
    # Get retailers assigned to this field team member (active only)
    retailers = await db.users.find(
        {"role": "retailer", "assigned_to": field_team_id, "status": {"$ne": "churned"}},
        {"_id": 0, "id": 1, "name": 1, "company_name": 1, "email": 1, "contact": 1, "city": 1, "created_at": 1}
    ).to_list(500)
    
    retailer_ids = [r["id"] for r in retailers]
    
    # Get retailers with at least 1 invoice
    retailers_with_invoices = await db.retailer_invoices.distinct(
        "retailer_id",
        {"retailer_id": {"$in": retailer_ids}}
    )
    retailers_with_invoices_set = set(retailers_with_invoices)
    
    # Filter to get only those WITHOUT invoices
    pending_retailers = [
        {
            "id": r["id"],
            "name": r.get("name", ""),
            "company_name": r.get("company_name", ""),
            "email": r.get("email", ""),
            "contact": r.get("contact", ""),
            "city": r.get("city", ""),
            "created_at": r.get("created_at", "")
        }
        for r in retailers
        if r["id"] not in retailers_with_invoices_set
    ]
    
    # Sort by created_at descending (newest first)
    pending_retailers.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    
    return {
        "count": len(pending_retailers),
        "retailers": pending_retailers
    }


@router.get("/field-team/retailer/{retailer_id}/dashboard")
async def get_retailer_dashboard_for_field_team(
    retailer_id: str,
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get full dashboard data for a specific retailer (for Field Team view).
    This mimics the retailer portal's dashboard endpoint but for field team access.
    """
    if current_user.get("role") != "field_team":
        raise HTTPException(status_code=403, detail="Only field team members can access this endpoint")
    
    field_team_id = current_user.get("user_id")
    
    # Verify this retailer is assigned to the field team member
    retailer = await verify_retailer_assigned_to_field_team(retailer_id, field_team_id)
    
    today = get_ist_today()
    today_str = today.isoformat()
    
    # Default date range: last 30 days
    if not start_date:
        start_date = (today - timedelta(days=30)).isoformat()
    if not end_date:
        end_date = today_str
    
    # Fetch all relevant data for this retailer
    # Indents
    indents = await db.retailer_indents.find(
        {"retailer_id": retailer_id},
        {"_id": 0}
    ).sort("indent_date", -1).to_list(500)
    
    # Dispatches
    dispatches = await db.retailer_dispatches.find(
        {"retailer_id": retailer_id},
        {"_id": 0}
    ).sort("dispatch_date", -1).to_list(500)
    
    # Invoices
    invoices = await db.retailer_invoices.find(
        {"retailer_id": retailer_id},
        {"_id": 0}
    ).sort("invoice_date", -1).to_list(500)
    
    # Rejections
    rejections = await db.retailer_rejections.find(
        {"retailer_id": retailer_id},
        {"_id": 0}
    ).sort("rejection_date", -1).to_list(1000)
    
    # Payments
    payments = await db.retailer_payments.find(
        {"retailer_id": retailer_id},
        {"_id": 0}
    ).sort("payment_date", -1).to_list(500)
    
    # Credit Notes
    credit_notes = await db.retailer_credit_notes.find(
        {"retailer_id": retailer_id, "status": {"$nin": ["voided", "void", "cancelled"]}},
        {"_id": 0}
    ).sort("created_at", -1).to_list(200)
    
    # Calculate summary metrics
    upfront_pct = retailer.get("upfront_collection_percentage", 50)
    is_full_upfront = upfront_pct == 100
    
    total_outstanding = 0
    immediately_payable = 0
    overdue = 0
    
    for inv in invoices:
        if inv.get("status") not in ["pending", "partial"]:
            continue
            
        inv_date = inv.get("invoice_date")
        if isinstance(inv_date, str):
            inv_date_obj = datetime.fromisoformat(inv_date[:10]).date()
        elif isinstance(inv_date, datetime):
            inv_date_obj = inv_date.date()
        else:
            continue
        
        gross_value = inv.get("gross_value", 0) or inv.get("total_mrp_value", 0) or 0
        rejection_amount = inv.get("rejection_amount", 0) or 0
        commission_amount = inv.get("commission_amount", 0) or 0
        paid_amount = inv.get("paid_amount", 0) or 0
        total_credit_adjusted = inv.get("total_credit_adjusted", 0) or 0
        
        net_payable = inv.get("net_payable", 0) or 0
        if net_payable <= 0:
            net_payable = gross_value - rejection_amount - commission_amount
        
        final_payable = net_payable - total_credit_adjusted
        pending_amount = max(0, final_payable - paid_amount)
        
        if pending_amount <= 0:
            continue
        
        total_outstanding += pending_amount
        days_since = (today - inv_date_obj).days
        
        if is_full_upfront:
            immediately_payable += pending_amount
            if days_since > 0:
                overdue += pending_amount
        else:
            upfront_portion = final_payable * (upfront_pct / 100)
            unpaid_upfront = max(0, upfront_portion - paid_amount)
            
            if days_since == 0:
                immediately_payable += min(upfront_portion, pending_amount)
            elif days_since >= 1 and days_since <= 4:
                if unpaid_upfront > 0:
                    immediately_payable += unpaid_upfront
            elif days_since >= 5:
                immediately_payable += pending_amount
                overdue += pending_amount
    
    # Calculate total sales (from dispatches in date range)
    total_sales = 0
    total_rejection_value = 0
    
    for disp in dispatches:
        disp_date = disp.get("dispatch_date", "")[:10]
        if start_date and disp_date < start_date:
            continue
        if end_date and disp_date > end_date:
            continue
        total_sales += disp.get("total_mrp_value", 0) or 0
    
    for rej in rejections:
        rej_date = rej.get("rejection_date", "")[:10]
        if start_date and rej_date < start_date:
            continue
        if end_date and rej_date > end_date:
            continue
        total_rejection_value += rej.get("rejection_value", 0) or 0
    
    net_sales = total_sales - total_rejection_value
    rejection_pct = (total_rejection_value / total_sales * 100) if total_sales > 0 else 0
    
    return {
        "retailer": retailer,
        "date_range": {
            "start": start_date,
            "end": end_date
        },
        "summary": {
            "total_outstanding": round(total_outstanding, 2),
            "immediately_payable": round(immediately_payable, 2),
            "overdue": round(overdue, 2),
            "total_sales": round(total_sales, 2),
            "total_rejection_value": round(total_rejection_value, 2),
            "net_sales": round(net_sales, 2),
            "rejection_percentage": round(rejection_pct, 2)
        },
        "counts": {
            "indents": len(indents),
            "dispatches": len(dispatches),
            "invoices": len(invoices),
            "rejections": len(rejections),
            "payments": len(payments),
            "credit_notes": len(credit_notes)
        },
        "indents": indents[:50],  # Limit for performance
        "dispatches": dispatches[:50],
        "invoices": invoices[:50],
        "rejections": rejections[:100],
        "payments": payments[:50],
        "credit_notes": credit_notes[:50]
    }


@router.post("/field-team/retailer/{retailer_id}/indent")
async def create_indent_for_retailer(
    retailer_id: str,
    input: RetailerIndentCreate,
    current_user: dict = Depends(get_current_user)
):
    """
    Create an indent on behalf of a retailer (Field Team functionality).
    """
    if current_user.get("role") != "field_team":
        raise HTTPException(status_code=403, detail="Only field team members can access this endpoint")
    
    field_team_id = current_user.get("user_id")
    
    # Verify this retailer is assigned to the field team member
    retailer = await verify_retailer_assigned_to_field_team(retailer_id, field_team_id)
    
    # Get packagings for variant lookup
    all_packagings = await db.qc_packaging.find({}, {"_id": 0}).to_list(200)
    packaging_map = {p.get("name", "").strip().lower(): p.get("id", "") for p in all_packagings}
    
    # Resolve variant IDs
    resolved_items = []
    for item in input.items:
        item_dict = item.model_dump()
        variant_id = item_dict.get("variant_id") or ""
        variant_name = item_dict.get("variant_name") or ""
        
        if not variant_id and variant_name:
            variant_name_lower = variant_name.strip().lower()
            variant_id = packaging_map.get(variant_name_lower, "")
            if variant_id:
                item_dict["variant_id"] = variant_id
        
        if not item_dict.get("variant_id"):
            item_dict["variant_id"] = ""
            if not item_dict.get("variant_name"):
                item_dict["variant_name"] = "Kg"
        
        resolved_items.append(item_dict)

    # Drop any item whose product is catalogue-disabled (show_on_portal=False).
    # Mirrors the same safety net used by the sales-based auto-indent engine so
    # a hidden product can never slip into an indent via the field team path.
    from utils.catalogue import filter_disabled_catalogue_items
    resolved_items = await filter_disabled_catalogue_items(db, resolved_items)
    
    from models import RetailerIndent
    
    # Normalize indent_date to YYYY-MM-DD once
    if isinstance(input.indent_date, datetime):
        indent_date_str = input.indent_date.strftime("%Y-%m-%d")
    else:
        indent_date_str = str(input.indent_date)[:10]

    # -------------------------------------------------------------------
    # DE-DUP: one indent per (retailer, date). Task B.2 (Feb 2026):
    #   * status locked (partial/dispatched/invoiced/completed) -> 409
    #   * any other existing indent -> 409 existing_indents_warning
    #       (unless conflict_resolution is 'separate' or 'append').
    #   * no existing -> insert new.
    # -------------------------------------------------------------------
    existing_docs = await db.retailer_indents.find({
        "retailer_id": retailer_id,
        "indent_date": indent_date_str,
    }, {"_id": 0}).to_list(50)
    locked_statuses = {"partial", "dispatched", "invoiced", "completed"}
    for existing in existing_docs:
        if (existing.get("status") or "").lower() in locked_statuses:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Order already dispatched for the selected date "
                    f"({indent_date_str}). Select a new date and create order."
                ),
            )

    resolution = (getattr(input, "conflict_resolution", None) or "").lower().strip() or None

    if existing_docs and not resolution:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "existing_indents_warning",
                "message": (
                    f"{retailer.get('company_name') or retailer.get('name') or 'This retailer'} "
                    f"already has {len(existing_docs)} indent(s) for {indent_date_str}. "
                    "Pick 'Create separate indent', 'Add to existing' or Cancel."
                ),
                "existing_indents": [
                    {
                        "id": ex.get("id"),
                        "status": ex.get("status"),
                        "item_count": len(ex.get("items") or []),
                        "total_qty": sum(float(i.get("quantity") or 0) for i in (ex.get("items") or [])),
                        "created_at": ex.get("created_at"),
                    }
                    for ex in existing_docs
                ],
            },
        )

    if existing_docs and resolution == "append":
        target = existing_docs[0]
        prev_items = list(target.get("items") or [])
        merged_items = prev_items + resolved_items
        # Snapshot previous items for audit.
        try:
            import uuid as _uuid
            await db.indent_revisions.insert_one({
                "id": str(_uuid.uuid4()),
                "indent_id": target["id"],
                "revised_at": datetime.now(timezone.utc).isoformat(),
                "revised_by": field_team_id,
                "revised_by_role": "field_team",
                "revised_by_name": current_user.get("name") or current_user.get("email") or field_team_id,
                "previous_items": prev_items,
                "new_items": merged_items,
                "previous_item_count": len(prev_items),
                "new_item_count": len(merged_items),
                "reason": "append_from_field_team",
            })
        except Exception:
            logger.exception("field_team indent revision save failed")
        rev_history = list(target.get("revision_history") or [])
        rev_history.append({
            "revised_at": datetime.now(timezone.utc).isoformat(),
            "revised_by": field_team_id,
            "revised_by_role": "field_team",
            "revised_by_name": current_user.get("name") or current_user.get("email") or field_team_id,
            "previous_item_count": len(prev_items),
            "new_item_count": len(merged_items),
            "reason": "append_from_field_team",
        })
        await db.retailer_indents.update_one(
            {"id": target["id"]},
            {"$set": {
                "items": merged_items,
                "remarks": input.remarks or target.get("remarks", ""),
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "updated_by": field_team_id,
                "updated_by_role": "field_team",
                "is_revised": True,
                "last_revised_on": datetime.now(timezone.utc).isoformat(),
                "last_revised_by": field_team_id,
                "last_revised_by_role": "field_team",
                "last_revised_by_name": current_user.get("name") or current_user.get("email") or field_team_id,
                "revision_history": rev_history,
                "last_modified_at": datetime.now(timezone.utc).isoformat(),
                "last_modified_by_id": current_user.get("user_id") or field_team_id,
                "last_modified_by_role": "field_team",
                "last_modified_by_role_label": "Field Team",
                "last_modified_by_name": current_user.get("name") or current_user.get("email") or field_team_id,
            }},
        )
        logger.info(f"Field team {field_team_id} APPENDED to existing indent {target['id']} for retailer {retailer_id}")
        return {
            "id": target["id"],
            "wasAppend": True,
            "message": f"Appended {len(resolved_items)} item(s) to existing indent.",
        }

    # resolution == 'separate' OR no existing docs -> insert a fresh record.
    indent = RetailerIndent(
        retailer_id=retailer_id,
        retailer_name=retailer.get("company_name") or retailer.get("name", "Unknown"),
        indent_date=input.indent_date,
        items=[RetailerIndentItem(**item) for item in resolved_items],
        remarks=input.remarks,
        created_by=current_user["user_id"],
        created_by_role="field_team"
    )
    
    doc = indent.model_dump()
    doc["indent_date"] = indent_date_str
    doc["created_at"] = doc["created_at"].isoformat()
    doc["created_by_field_team"] = True
    doc["field_team_id"] = field_team_id
    
    await db.retailer_indents.insert_one(doc)
    
    logger.info(f"Field team {field_team_id} created indent {indent.id} for retailer {retailer_id}")
    
    return {"id": indent.id, "wasUpdate": False, "message": "Indent created successfully on behalf of retailer"}


@router.get("/field-team/retailer/{retailer_id}/payment-details")
async def get_retailer_payment_details_for_field_team(
    retailer_id: str,
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get payment details for a specific retailer (for Field Team view).
    Uses the shared compute_retailer_payment_details function to ensure
    consistency with the retailer portal view.
    """
    if current_user.get("role") != "field_team":
        raise HTTPException(status_code=403, detail="Only field team members can access this endpoint")
    
    field_team_id = current_user.get("user_id")
    
    # Verify this retailer is assigned to the field team member
    retailer = await verify_retailer_assigned_to_field_team(retailer_id, field_team_id)
    
    # Use the shared computation function - same as retailer portal
    result = await compute_retailer_payment_details(retailer_id, start_date, end_date)
    
    # Add retailer info to the response for Field Team context
    result["retailer_id"] = retailer_id
    result["retailer_name"] = retailer.get("company_name") or retailer.get("name")
    result["date_range"] = {"start": start_date, "end": end_date}
    
    return result


@router.get("/field-team/retailer/{retailer_id}/payment-ledger")
async def get_retailer_payment_ledger_for_field_team(
    retailer_id: str,
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get payment ledger for a specific retailer (for Field Team view).
    Shows all payments received date-wise with invoice adjustments.
    """
    retailer = await verify_field_team_retailer_access(current_user, retailer_id)
    
    # Build query for payments
    query = {"retailer_id": retailer_id}
    
    # Date filtering on payment_date
    if start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = start_date
        if end_date:
            date_query["$lte"] = end_date + "T23:59:59"
        query["payment_date"] = date_query
    
    # Fetch all payments for this retailer
    payments = await db.retailer_payments.find(query, {"_id": 0}).sort("payment_date", -1).to_list(1000)
    
    # Also fetch credit note adjustments
    credit_notes = await db.retailer_credit_notes.find(
        {"retailer_id": retailer_id, "status": {"$in": ["adjusted", "partial"]}},
        {"_id": 0}
    ).to_list(500)
    
    # Fetch all invoices for this retailer to get invoice numbers
    invoices = await db.retailer_invoices.find(
        {"retailer_id": retailer_id},
        {"_id": 0, "id": 1, "invoice_number": 1, "invoice_date": 1, "net_payable": 1}
    ).to_list(1000)
    invoice_map = {inv["id"]: inv for inv in invoices}
    
    # Group payments by date and then by reference number
    date_groups = {}
    
    for payment in payments:
        payment_date = payment.get("payment_date", "")[:10] if payment.get("payment_date") else "Unknown"
        ref_num = payment.get("reference_number") or payment.get("remarks") or "No Reference"
        
        if payment_date not in date_groups:
            date_groups[payment_date] = {
                "date": payment_date,
                "total_amount": 0,
                "payment_groups": {},
                "credit_notes": []
            }
        
        # Group by reference number
        if ref_num not in date_groups[payment_date]["payment_groups"]:
            date_groups[payment_date]["payment_groups"][ref_num] = {
                "reference_number": ref_num,
                "payment_mode": payment.get("payment_mode", ""),
                "total_amount": 0,
                "payments": [],
                "invoice_adjustments": []
            }
        
        group = date_groups[payment_date]["payment_groups"][ref_num]
        group["total_amount"] += payment.get("amount", 0)
        date_groups[payment_date]["total_amount"] += payment.get("amount", 0)
        
        # Add invoice adjustment info
        adjusted_invoices = payment.get("adjusted_invoices", [])
        for adj in adjusted_invoices:
            inv_id = adj.get("invoice_id")
            inv_info = invoice_map.get(inv_id, {})
            group["invoice_adjustments"].append({
                "invoice_id": inv_id,
                "invoice_number": inv_info.get("invoice_number", ""),
                "invoice_date": inv_info.get("invoice_date", ""),
                "amount": adj.get("amount", 0)
            })
    
    # Convert to list format
    result = []
    for date_key in sorted(date_groups.keys(), reverse=True):
        date_data = date_groups[date_key]
        payment_list = list(date_data["payment_groups"].values())
        result.append({
            "date": date_data["date"],
            "total_amount": round(date_data["total_amount"], 2),
            "payments": payment_list
        })
    
    return {
        "retailer_id": retailer_id,
        "retailer_name": retailer.get("company_name") or retailer.get("name"),
        "date_range": {"start": start_date, "end": end_date},
        "entries": result,
        "total_payments": round(sum(p.get("amount", 0) for p in payments), 2)
    }



# ============================================================
# PROXY ENDPOINTS FOR FIELD TEAM TO ACCESS RETAILER DATA
# These endpoints allow field team to access retailer-specific 
# data as if they were the retailer (for viewing retailer portal)
# ============================================================

async def verify_field_team_retailer_access(current_user: dict, retailer_id: str):
    """Helper to verify field team has access to the specified retailer"""
    if current_user.get("role") != "field_team":
        raise HTTPException(status_code=403, detail="Only field team members can access this endpoint")
    
    field_team_id = current_user.get("user_id")
    
    # Verify this retailer is assigned to the field team member
    retailer = await verify_retailer_assigned_to_field_team(retailer_id, field_team_id)
    
    return retailer


@router.get("/field-team/retailer/{retailer_id}/dashboard-data")
async def get_retailer_dashboard_data_for_field_team(
    retailer_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Get dashboard data for a specific retailer (mimics /api/retailer-dashboard)"""
    retailer = await verify_field_team_retailer_access(current_user, retailer_id)
    
    # Return dashboard data in the same format as retailer-dashboard endpoint
    return {
        "retailer": retailer,
        "summary": {
            "total_orders": 0,
            "pending_orders": 0,
            "total_spent": 0
        }
    }


@router.get("/field-team/retailer/{retailer_id}-indents")
async def get_retailer_indents_for_field_team(
    retailer_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Get indents for a specific retailer"""
    await verify_field_team_retailer_access(current_user, retailer_id)
    
    indents = await db.retailer_indents.find(
        {"retailer_id": retailer_id},
        {"_id": 0}
    ).sort("indent_date", -1).to_list(1000)
    
    return indents


@router.get("/field-team/retailer/{retailer_id}-dispatches")
async def get_retailer_dispatches_for_field_team(
    retailer_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Get dispatches for a specific retailer"""
    await verify_field_team_retailer_access(current_user, retailer_id)
    
    dispatches = await db.retailer_dispatches.find(
        {"retailer_id": retailer_id},
        {"_id": 0}
    ).sort("dispatch_date", -1).to_list(1000)

    # Overlay canonical variant_name from qc_packaging so the field-team
    # Record Rejection dropdown labels stay in sync with master data even
    # if a dispatch snapshot has a stale variant_name (e.g. Dispatch
    # Planning auto-fill pushed the Stickers & MRP default label onto an
    # already-existing variant_id).
    await _overlay_canonical_variant_names(dispatches)

    return dispatches


@router.get("/field-team/retailer/{retailer_id}-invoices")
async def get_retailer_invoices_for_field_team(
    retailer_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Get invoices for a specific retailer"""
    await verify_field_team_retailer_access(current_user, retailer_id)
    
    invoices = await db.retailer_invoices.find(
        {"retailer_id": retailer_id},
        {"_id": 0}
    ).sort("invoice_date", -1).to_list(1000)
    
    return invoices


@router.get("/field-team/retailer/{retailer_id}-rejections")
async def get_retailer_rejections_for_field_team(
    retailer_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Get rejections for a specific retailer with credit note info attached"""
    await verify_field_team_retailer_access(current_user, retailer_id)
    
    rejections = await db.retailer_rejections.find(
        {"retailer_id": retailer_id},
        {"_id": 0}
    ).sort("rejection_date", -1).to_list(5000)
    
    # Attach credit note info using shared helper
    await attach_credit_notes_to_rejections(rejections)
    
    return rejections


@router.get("/field-team/retailer/{retailer_id}-grn")
async def get_retailer_grn_for_field_team(
    retailer_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Get GRN records for a specific retailer"""
    await verify_field_team_retailer_access(current_user, retailer_id)
    
    grns = await db.retailer_grn.find(
        {"retailer_id": retailer_id},
        {"_id": 0}
    ).sort("created_at", -1).to_list(500)
    
    return grns


@router.get("/field-team/retailer/{retailer_id}-payments")
async def get_retailer_payments_for_field_team(
    retailer_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Get payments for a specific retailer"""
    await verify_field_team_retailer_access(current_user, retailer_id)
    
    payments = await db.retailer_payments.find(
        {"retailer_id": retailer_id},
        {"_id": 0}
    ).sort("payment_date", -1).to_list(500)
    
    return payments


@router.get("/field-team/retailer/{retailer_id}/immediately-payable")
async def get_retailer_immediately_payable_for_field_team(
    retailer_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Get immediately payable amount for a specific retailer"""
    retailer = await verify_field_team_retailer_access(current_user, retailer_id)
    
    today = get_ist_today()
    upfront_pct = retailer.get("upfront_collection_percentage", 50)
    is_full_upfront = upfront_pct == 100
    
    # Fetch pending/partial invoices
    invoices = await db.retailer_invoices.find(
        {"retailer_id": retailer_id, "status": {"$in": ["pending", "partial"]}},
        {"_id": 0}
    ).to_list(500)
    
    immediately_payable = 0
    total_outstanding = 0
    
    for inv in invoices:
        inv_date = inv.get("invoice_date")
        if isinstance(inv_date, str):
            inv_date_obj = datetime.fromisoformat(inv_date[:10]).date()
        elif isinstance(inv_date, datetime):
            inv_date_obj = inv_date.date()
        else:
            continue
        
        gross_value = inv.get("gross_value", 0) or inv.get("total_mrp_value", 0) or 0
        rejection_amount = inv.get("rejection_amount", 0) or 0
        commission_amount = inv.get("commission_amount", 0) or 0
        paid_amount = inv.get("paid_amount", 0) or 0
        total_credit_adjusted = inv.get("total_credit_adjusted", 0) or 0
        
        net_payable = inv.get("net_payable", 0) or 0
        if net_payable <= 0:
            net_payable = gross_value - rejection_amount - commission_amount
        
        final_payable = net_payable - total_credit_adjusted
        pending_amount = max(0, final_payable - paid_amount)
        
        if pending_amount <= 0:
            continue
        
        total_outstanding += pending_amount
        days_since = (today - inv_date_obj).days
        
        if is_full_upfront:
            immediately_payable += pending_amount
        else:
            upfront_portion = final_payable * (upfront_pct / 100)
            unpaid_upfront = max(0, upfront_portion - paid_amount)
            
            if days_since == 0:
                immediately_payable += min(upfront_portion, pending_amount)
            elif days_since >= 1 and days_since <= 4:
                if unpaid_upfront > 0:
                    immediately_payable += unpaid_upfront
            elif days_since >= 5:
                immediately_payable += pending_amount
    
    return {
        "immediately_payable": round(immediately_payable, 2),
        "total_outstanding": round(total_outstanding, 2),
        "upfront_percentage": upfront_pct
    }



@router.get("/field-team/retailer/{retailer_id}/payment-summary")
async def get_retailer_payment_summary_for_field_team(
    retailer_id: str,
    start_date: str = None,
    end_date: str = None,
    unpaid_only: bool = False,
    current_user: dict = Depends(get_current_user)
):
    """
    Get payment summary for a specific retailer (for Field Team view).
    Uses the shared compute_retailer_payment_summary function to ensure
    consistency with the retailer portal view.
    """
    retailer = await verify_field_team_retailer_access(current_user, retailer_id)
    
    # Use the shared computation function - same as retailer portal
    result = await compute_retailer_payment_summary(retailer_id, start_date, end_date, unpaid_only=unpaid_only)
    
    # Add retailer info to the response for Field Team context
    result["retailer_name"] = retailer.get("company_name") or retailer.get("name")
    result["upfront_percentage"] = retailer.get("upfront_collection_percentage", 50)
    result["commission_percentage"] = retailer.get("commission_percentage", 0)
    result["date_range"] = {"start": start_date, "end": end_date}
    
    return result


# ============================================================================
# CLOSING INVENTORY - FIELD TEAM (product-only combined view)
# ============================================================================
# The field-team view collapses genuinely multi-size products (Onion 500 gm +
# Onion 1000 gm) into ONE product line for display + entry. Underneath, the
# `retailer_closing_inventory` collection still keeps per-variant records so
# existing opening-qty math, dispatch linkage and per-variant reports keep
# working.
#
# Reuse rules (confirmed with user):
#  - GET summary calls the existing /api/retailer-closing-inventory/summary
#    handler, so opening/received/timing logic is not re-implemented.
#  - Product set = products supplied to this retailer in the last 30 days,
#    read directly from retailer_dispatches (the /last-supply endpoint is
#    broken - it reads db.dispatches instead of db.retailer_dispatches).
#  - POST writes PER-VARIANT closing records via the existing POST flow and
#    reuses compute_and_upsert_daily_sales as-is.


def _get_ist_today_str() -> str:
    """Return today's date (IST) as YYYY-MM-DD, matching the convention used
    in the admin UI and the existing today-summary endpoint. The server runs
    in UTC so we offset by +5:30h."""
    now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    return now_ist.strftime("%Y-%m-%d")


@router.get("/field-team/retailer/{retailer_id}/closing-summary")
async def get_field_team_closing_summary(
    retailer_id: str,
    date: str,
    current_user: dict = Depends(get_current_user),
):
    """Product-only combined closing summary for the field-team UI.

    Flow:
      1. role=field_team + verify_retailer_assigned_to_field_team guard.
      2. Delegates to the existing get_retailer_closing_summary route
         handler for the per-variant rows (opening, received, rejection,
         closing). Zero re-implementation of the timing/opening logic.
      3. Collapses rows by product_id and keeps only products that were
         SUPPLIED in the last 30 days (reads retailer_dispatches directly).

    Each returned row:
        product_id, product_name,
        opening_qty, received_qty, rejection_qty, closing_qty (combined),
        has_closing (bool), variants: [{variant_id, variant_name, opening,
        received, closing, last_dispatch_date}, ...]
    """
    if current_user.get("role") != "field_team":
        raise HTTPException(status_code=403, detail="Only field team members can access this endpoint")

    field_team_id = current_user.get("user_id")
    await verify_retailer_assigned_to_field_team(retailer_id, field_team_id)

    # 1. Pull per-variant summary via the existing server-side handler.
    # Lazy import avoids the circular dependency (server.py mounts this
    # router at startup).
    from server import get_retailer_closing_summary
    per_variant = await get_retailer_closing_summary(
        retailer_id=retailer_id,
        date=date,
        filter_inactive=False,
        current_user=current_user,
    )

    # 2. Build the "supplied in last 30 days" product allow-list.
    try:
        cutoff_date_obj = datetime.strptime(date, "%Y-%m-%d") - timedelta(days=30)
        cutoff_str = cutoff_date_obj.strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid date; expected YYYY-MM-DD")

    recent_dispatches = await db.retailer_dispatches.find(
        {
            "retailer_id": retailer_id,
            "dispatch_date": {"$gte": cutoff_str},
        },
        {"_id": 0, "dispatch_date": 1, "items.product_id": 1, "items.variant_id": 1},
    ).to_list(5000)

    supplied_product_ids: set = set()
    # Per-(product_id, variant_id) latest dispatch date -> used later to
    # pick the "anchor" variant (most recently dispatched) when the save
    # path needs it.
    latest_variant_dispatch: dict = {}
    for d in recent_dispatches:
        dd = str(d.get("dispatch_date", ""))[:10]
        for it in d.get("items", []) or []:
            pid = it.get("product_id")
            if not pid:
                continue
            supplied_product_ids.add(pid)
            vid = it.get("variant_id") or ""
            key = f"{pid}_{vid}"
            if dd > latest_variant_dispatch.get(key, ""):
                latest_variant_dispatch[key] = dd

    # 3. Collapse per_variant rows by product_id, keeping only products in
    # the supplied allow-list. Products with zero history but with current
    # per-variant rows are also skipped (we only surface products the FT
    # has actually been handling).
    #
    # Important: get_retailer_closing_summary SEEDS every known product with
    # a placeholder {variant_id: None, variant_name: "Kg"} row that carries
    # the product-level opening fallback but NO received_qty. When the same
    # product also has real per-variant rows, that placeholder double-counts
    # opening_qty and must be dropped. Rule: if a product has >= 1 row with
    # a non-empty variant_id, drop the row whose variant_id is empty.
    by_product_rows: dict = {}
    for row in per_variant.get("items", []):
        pid = row.get("product_id")
        if pid not in supplied_product_ids:
            continue
        by_product_rows.setdefault(pid, []).append(row)

    by_product: dict = {}
    for pid, rows in by_product_rows.items():
        has_real_variant = any((r.get("variant_id") or "") for r in rows)
        for row in rows:
            vid = row.get("variant_id") or ""
            # Skip the server's "Kg" placeholder when real variants exist.
            if has_real_variant and not vid:
                continue
            bucket = by_product.setdefault(pid, {
                "product_id": pid,
                "product_name": row.get("product_name") or "",
                "opening_qty": 0.0,
                "received_qty": 0.0,
                "rejection_qty": 0.0,
                "closing_qty": 0.0,
                "has_closing": False,
                "variants": [],
            })
            bucket["opening_qty"] += float(row.get("opening_qty") or 0)
            bucket["received_qty"] += float(row.get("received_qty") or 0)
            # Rejection is stored per-product (not per-variant); only count once.
            if not bucket["variants"]:
                bucket["rejection_qty"] = float(row.get("rejection_qty") or 0)
            c = row.get("closing_qty")
            if c is not None:
                bucket["closing_qty"] += float(c)
                bucket["has_closing"] = True
            bucket["variants"].append({
                "variant_id": vid,
                "variant_name": row.get("variant_name") or "",
                "opening_qty": float(row.get("opening_qty") or 0),
                "received_qty": float(row.get("received_qty") or 0),
                "closing_qty": c,
                "last_dispatch_date": latest_variant_dispatch.get(f"{pid}_{vid}", ""),
            })

    products_out = []
    for b in by_product.values():
        # Collapse_qty displayed to the user: round to 2dp for clean entry
        # back into the editable field; raw sums kept inside variants[].
        b["opening_qty"] = round(b["opening_qty"], 2)
        b["received_qty"] = round(b["received_qty"], 2)
        b["rejection_qty"] = round(b["rejection_qty"], 2)
        b["closing_qty"] = round(b["closing_qty"], 2) if b["has_closing"] else None
        products_out.append(b)

    # Attach product category so the FT UI can group rows by category and
    # sort alphabetically within each group. One batch fetch for all pids.
    if products_out:
        pid_list = [p["product_id"] for p in products_out]
        cat_rows = await db.products.find(
            {"id": {"$in": pid_list}},
            {"_id": 0, "id": 1, "category": 1},
        ).to_list(len(pid_list))
        cat_map = {r["id"]: (r.get("category") or "Others") for r in cat_rows}
        for p in products_out:
            p["category"] = cat_map.get(p["product_id"], "Others")

    products_out.sort(key=lambda x: (x["product_name"] or "").lower())

    return {
        "retailer_id": retailer_id,
        "closing_date": date,
        "products": products_out,
    }


@router.post("/field-team/retailer/{retailer_id}/record-closing")
async def record_field_team_closing(
    retailer_id: str,
    data: dict,
    current_user: dict = Depends(get_current_user),
):
    """Record a product-level combined closing from the field-team UI and
    split it back into per-variant retailer_closing_inventory records.

    Payload:
        {
          "closing_date": "YYYY-MM-DD",  # must be today for field_team role
          "products": [
            {
              "product_id": "...",
              "product_name": "...",
              "closing_qty": 12.5     # combined across variants, may be null to skip
            },
            ...
          ]
        }

    Split rule (confirmed with user, "proportional to inflow"):
        For each product with variants [v1, v2, ...]:
          inflow_v = opening_v + received_v
          inflow_total = sum(inflow_v)
          if inflow_total > 0:
              close_v = C_total * (inflow_v / inflow_total)
          else:
              close_v = C_total on the anchor variant, 0 on the rest
          Rounding residual (|sum(close_v) - C_total| < 0.01) is added to
          the anchor variant so the per-variant records sum exactly to
          C_total.
        The anchor variant = the one with the most recent dispatch date in
        the last 30 days.
    """
    if current_user.get("role") != "field_team":
        raise HTTPException(status_code=403, detail="Only field team members can record closing here")

    field_team_id = current_user.get("user_id")
    retailer = await verify_retailer_assigned_to_field_team(retailer_id, field_team_id)
    retailer_name = retailer.get("company_name") or retailer.get("name") or "Unknown"

    closing_date = data.get("closing_date")
    products = data.get("products") or []
    if not closing_date or not isinstance(products, list):
        raise HTTPException(status_code=400, detail="closing_date and products[] are required")

    # Today-only guard for field_team.
    today_str = _get_ist_today_str()
    if closing_date != today_str:
        raise HTTPException(
            status_code=403,
            detail=f"Field team can only record closing for today ({today_str}).",
        )

    # Pull the current per-variant inflow (opening + received) via the same
    # handler the GET summary uses, so we never diverge from the admin view.
    from server import get_retailer_closing_summary, compute_and_upsert_daily_sales
    per_variant_summary = await get_retailer_closing_summary(
        retailer_id=retailer_id,
        date=closing_date,
        filter_inactive=False,
        current_user=current_user,
    )
    inflow_by_product: dict = {}
    rows_by_product_tmp: dict = {}
    for row in per_variant_summary.get("items", []):
        pid = row.get("product_id")
        if not pid:
            continue
        rows_by_product_tmp.setdefault(pid, []).append(row)
    for pid, rows in rows_by_product_tmp.items():
        has_real_variant = any((r.get("variant_id") or "") for r in rows)
        for row in rows:
            vid = row.get("variant_id") or ""
            # Drop the server's placeholder "Kg" row when real variants exist.
            if has_real_variant and not vid:
                continue
            inflow_by_product.setdefault(pid, []).append({
                "variant_id": vid,
                "variant_name": row.get("variant_name") or "",
                "opening_qty": float(row.get("opening_qty") or 0),
                "received_qty": float(row.get("received_qty") or 0),
                "product_name": row.get("product_name") or "",
            })

    # Pull latest dispatch date per (product, variant) for the anchor pick.
    try:
        cutoff_date_obj = datetime.strptime(closing_date, "%Y-%m-%d") - timedelta(days=30)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid closing_date")
    cutoff_str = cutoff_date_obj.strftime("%Y-%m-%d")
    recent_dispatches = await db.retailer_dispatches.find(
        {"retailer_id": retailer_id, "dispatch_date": {"$gte": cutoff_str}},
        {"_id": 0, "dispatch_date": 1, "items.product_id": 1, "items.variant_id": 1},
    ).to_list(5000)
    latest_variant_dispatch: dict = {}
    for d in recent_dispatches:
        dd = str(d.get("dispatch_date", ""))[:10]
        for it in d.get("items", []) or []:
            pid = it.get("product_id")
            if not pid:
                continue
            vid = it.get("variant_id") or ""
            key = f"{pid}_{vid}"
            if dd > latest_variant_dispatch.get(key, ""):
                latest_variant_dispatch[key] = dd

    def pick_anchor(variants_list: list) -> int:
        """Index of the anchor variant: most recently dispatched. Ties
        break on first-seen. Returns 0 if none have a dispatch record."""
        best_idx = 0
        best_date = ""
        for i, v in enumerate(variants_list):
            key = f"{v.get('_pid', '')}_{v.get('variant_id', '')}"
            d = latest_variant_dispatch.get(key, "")
            if d > best_date:
                best_date = d
                best_idx = i
        return best_idx

    # Build the per-variant items[] list and save in one shot. The existing
    # saved_items[] shape expected by compute_and_upsert_daily_sales is:
    #   {product_id, product_name, variant_id, variant_name, closing_qty}
    # Partial-save safe: delete ONLY the product_ids being saved in this
    # payload. Products not included in `products[]` keep their existing
    # today's closings untouched.
    product_ids_in_payload = [
        p.get("product_id") for p in products if p.get("product_id")
    ]
    if product_ids_in_payload:
        await db.retailer_closing_inventory.delete_many({
            "retailer_id": retailer_id,
            "closing_date": closing_date,
            "product_id": {"$in": product_ids_in_payload},
        })

    saved_items: list = []
    skipped: list = []
    now_iso = datetime.now(timezone.utc).isoformat()

    for prod_input in products:
        pid = prod_input.get("product_id")
        if not pid:
            continue
        c_total = prod_input.get("closing_qty")
        # null / blank -> treat as "not entered" and skip (keeps parity with
        # the existing POST which silently skips blank items).
        if c_total is None or c_total == "":
            skipped.append({"product_id": pid, "reason": "blank"})
            continue
        try:
            c_total = float(c_total)
        except (ValueError, TypeError):
            skipped.append({"product_id": pid, "reason": "non_numeric"})
            continue
        if c_total < 0:
            skipped.append({"product_id": pid, "reason": "negative"})
            continue

        variants = inflow_by_product.get(pid) or []
        for v in variants:
            v["_pid"] = pid
        if not variants:
            # Product has no history row (first time ever and never
            # supplied). Store a single product-level record with empty
            # variant_id so the current opening/sales math still has
            # something to key off next day.
            record = {
                "id": uuid.uuid4().hex,
                "retailer_id": retailer_id,
                "retailer_name": retailer_name,
                "closing_date": closing_date,
                "product_id": pid,
                "product_name": prod_input.get("product_name") or "",
                "variant_id": "",
                "variant_name": "Kg",
                "closing_qty": round(c_total, 2),
                "created_at": now_iso,
                "created_by": field_team_id,
                "created_by_role": "field_team",
                "entry_mode": "field_team_combined",
            }
            await db.retailer_closing_inventory.insert_one(record)
            saved_items.append({
                "product_id": pid,
                "product_name": record["product_name"],
                "variant_id": "",
                "variant_name": "Kg",
                "closing_qty": record["closing_qty"],
            })
            continue

        # Compute per-variant split.
        inflow = [max(0.0, v["opening_qty"] + v["received_qty"]) for v in variants]
        inflow_total = sum(inflow)
        anchor_idx = pick_anchor(variants)
        if inflow_total > 0:
            per_variant_close = [round(c_total * (inflow[i] / inflow_total), 2) for i in range(len(variants))]
        else:
            per_variant_close = [0.0] * len(variants)
            per_variant_close[anchor_idx] = round(c_total, 2)
        # Fix rounding drift so the per-variant values add up exactly to
        # the combined C_total; residual goes to the anchor variant.
        residual = round(c_total - sum(per_variant_close), 2)
        if abs(residual) >= 0.01:
            per_variant_close[anchor_idx] = round(per_variant_close[anchor_idx] + residual, 2)

        for v, close_v in zip(variants, per_variant_close):
            record = {
                "id": uuid.uuid4().hex,
                "retailer_id": retailer_id,
                "retailer_name": retailer_name,
                "closing_date": closing_date,
                "product_id": pid,
                "product_name": v.get("product_name") or prod_input.get("product_name") or "",
                "variant_id": v["variant_id"],
                "variant_name": v["variant_name"] or "Kg",
                "closing_qty": close_v,
                "created_at": now_iso,
                "created_by": field_team_id,
                "created_by_role": "field_team",
                "entry_mode": "field_team_combined",
                "split_inflow_total": round(inflow_total, 2),
                "split_combined_closing": round(c_total, 2),
            }
            await db.retailer_closing_inventory.insert_one(record)
            saved_items.append({
                "product_id": pid,
                "product_name": record["product_name"],
                "variant_id": v["variant_id"],
                "variant_name": record["variant_name"],
                "closing_qty": close_v,
            })

    # Reuse the existing daily sales computation + next-day cascade.
    await compute_and_upsert_daily_sales(
        db, retailer_id, retailer_name, closing_date, saved_items
    )

    # Cascade: if a next-day closing already exists, recompute its sales
    # against the (now updated) opening. Mirrors the existing POST handler.
    try:
        next_date = (datetime.strptime(closing_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        next_day_records = await db.retailer_daily_sales.find(
            {"retailer_id": retailer_id, "date": next_date}, {"_id": 0}
        ).to_list(1000)
        if next_day_records:
            next_day_items: list = []
            for rec in next_day_records:
                nc = await db.retailer_closing_inventory.find_one({
                    "retailer_id": retailer_id,
                    "closing_date": next_date,
                    "product_id": rec.get("product_id"),
                    "variant_id": rec.get("variant_id"),
                }, {"_id": 0})
                if nc:
                    next_day_items.append({
                        "product_id": rec.get("product_id"),
                        "product_name": rec.get("product_name"),
                        "variant_id": rec.get("variant_id"),
                        "variant_name": rec.get("variant_name", "Kg"),
                        "closing_qty": nc.get("closing_qty", 0),
                    })
            if next_day_items:
                await compute_and_upsert_daily_sales(
                    db, retailer_id, retailer_name, next_date, next_day_items
                )
    except Exception as cascade_err:
        logger.warning(f"[FT closing] next-day cascade failed: {cascade_err}")

    return {
        "message": f"Recorded combined closing for {closing_date}",
        "products_saved": len(set(i["product_id"] for i in saved_items)),
        "variant_rows_written": len(saved_items),
        "skipped": skipped,
    }


@router.get("/field-team/org-indents-summary")
async def get_org_indents_summary(
    date: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    """Org-wide indents for the field-team dashboard "All Zones" cards
    (user ask, Dec 2026). A field-team user's own top-3 cards still only
    include their assigned retailers; these new cards need to span every
    zone, so this endpoint is role-gated to field_team / staff / admin and
    returns rows pre-enriched with the retailer's zone, area and the
    "created by" badge the admin panel shows.

    Query: `date` (single day, IST) OR `start_date` + `end_date`.
    """
    if current_user.get("role") not in ("admin", "staff", "field_team"):
        raise HTTPException(status_code=403, detail="Field team / staff / admin only")

    if date and not (start_date or end_date):
        start_date = date
        end_date = date
    if not start_date or not end_date:
        raise HTTPException(status_code=400, detail="date or (start_date & end_date) required")

    query = {
        "indent_date": {
            "$gte": start_date[:10],
            "$lte": end_date[:10] + "T23:59:59.999999",
        }
    }
    indents = await db.retailer_indents.find(query, {"_id": 0}).sort("indent_date", -1).to_list(5000)

    # Enrich each indent with zone / area / shop name and a compact
    # qty total. One users lookup for all retailer_ids in the result.
    retailer_ids = list({i.get("retailer_id") for i in indents if i.get("retailer_id")})
    users_map = {}
    if retailer_ids:
        async for u in db.users.find(
            {"id": {"$in": retailer_ids}},
            {"_id": 0, "id": 1, "name": 1, "company_name": 1, "zone": 1, "area": 1},
        ):
            users_map[u["id"]] = u

    rows = []
    for ind in indents:
        rid = ind.get("retailer_id")
        u = users_map.get(rid, {}) or {}
        items = ind.get("items") or []
        total_qty = sum(float(it.get("quantity") or it.get("indent_qty") or 0) for it in items)
        rows.append({
            "id": ind.get("id"),
            "retailer_id": rid,
            "retailer_name": u.get("company_name") or ind.get("retailer_name") or u.get("name") or "",
            "zone": (u.get("zone") or "").strip() or "Unassigned",
            "area": u.get("area") or "",
            "indent_date": ind.get("indent_date"),
            "status": ind.get("status"),
            "items_count": len(items),
            "total_qty": round(total_qty, 2),
            # Same shape the admin panel uses so the frontend can reuse the
            # existing badge rendering without a second schema.
            "created_by_role": ind.get("created_by_role"),
            "created_by_retailer": bool(ind.get("created_by_retailer")),
            "created_by_field_team": bool(ind.get("created_by_field_team")),
            "is_auto_generated": bool(ind.get("is_auto_generated")),
            "generated_by": ind.get("generated_by"),
            "generated_by_name": ind.get("generated_by_name"),
            "generation_basis": ind.get("generation_basis"),
        })

    # Group by zone for a quick summary header in the response, retailers
    # count inside each zone (unique retailer_id), qty total.
    by_zone: dict[str, dict] = {}
    for r in rows:
        z = r["zone"]
        g = by_zone.setdefault(z, {"zone": z, "indent_count": 0, "total_qty": 0.0, "retailer_ids": set()})
        g["indent_count"] += 1
        g["total_qty"] += r["total_qty"]
        g["retailer_ids"].add(r["retailer_id"])
    zone_summary = []
    for g in by_zone.values():
        n_ret = len(g["retailer_ids"]) or 1
        zone_summary.append({
            "zone": g["zone"],
            "indent_count": g["indent_count"],
            "total_qty": round(g["total_qty"], 2),
            "retailer_count": len(g["retailer_ids"]),
            "avg_qty_per_retailer": round(g["total_qty"] / n_ret, 2),
        })
    zone_summary.sort(key=lambda x: (x["zone"] == "Unassigned", x["zone"]))

    return {
        "start_date": start_date,
        "end_date": end_date,
        "total_indents": len(rows),
        "total_qty": round(sum(r["total_qty"] for r in rows), 2),
        "unique_retailers": len({r["retailer_id"] for r in rows}),
        "zone_summary": zone_summary,
        "indents": rows,
    }
