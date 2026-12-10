"""
User Management Routes
======================
Extracted from server.py for modular organization.
Handles user CRUD operations - Admin only (except employees endpoint).
"""
from fastapi import APIRouter, HTTPException, Depends
import re
import random
import string
import uuid
import logging
from datetime import datetime, timezone, timedelta

from dependencies import (
    db,
    get_current_user,
    hash_password,
)
from models import (
    User,
    RegisterRequest,
    UserUpdate,
)
from utils.retailers import (
    classify_retailer_lifecycle,
    recent_invoice_cutoff_iso,
    RETAILER_LIFECYCLE_CATEGORIES,
)


def _get_ist_today():
    """Today in IST — kept local to avoid a cross-module dependency."""
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist).date()

logger = logging.getLogger(__name__)

router = APIRouter(tags=["users"])


@router.get("/employees")
async def get_employees(current_user: dict = Depends(get_current_user)):
    """Get list of employees (staff and admin users) for dropdowns - accessible by all authenticated users"""
    users = await db.users.find(
        {"role": {"$in": ["staff", "admin"]}},
        {"_id": 0, "id": 1, "name": 1, "email": 1, "role": 1}
    ).to_list(1000)
    return users


@router.get("/users")
async def get_users(current_user: dict = Depends(get_current_user)):
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admins can manage users")
    
    users = await db.users.find({}, {"_id": 0, "password": 0}).to_list(1000)
    return users


@router.get("/users/retailers/export")
async def export_retailers_excel(current_user: dict = Depends(get_current_user)):
    """Admin-only: download an .xlsx of ALL retailers with the columns
    requested by the user:
      S no, Retailer name (Shop Name), Owner name, Locality, Zone, Status,
      Onboarding date, Address, Phone, Num of orders, First Payment Status.

    'Num of orders'  = count of retailer_invoices for the retailer.
    'First Payment Status' = 'Yes' if at least one `retailer_payments` row
       exists for that retailer, else 'No'. This matches the user's
       phrasing ("if even 1 payment has been made by the retailer against
       any invoice").
    """
    from fastapi.responses import StreamingResponse
    from io import BytesIO
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Only admins can export retailers")

    # 1. Pull all retailers.
    retailers = await db.users.find(
        {"role": "retailer"},
        {
            "_id": 0,
            "id": 1,
            "company_name": 1,
            "name": 1,
            "area": 1,
            "zone": 1,
            "status": 1,
            "created_at": 1,
            "address": 1,
            "contact": 1,
        },
    ).to_list(100000)

    if not retailers:
        retailer_ids = []
    else:
        retailer_ids = [r["id"] for r in retailers if r.get("id")]

    # 2. Per-retailer invoice counts, in one aggregation pass.
    invoice_count_by_retailer = {}
    if retailer_ids:
        async for row in db.retailer_invoices.aggregate([
            {"$match": {"retailer_id": {"$in": retailer_ids}}},
            {"$group": {"_id": "$retailer_id", "n": {"$sum": 1}}},
        ]):
            invoice_count_by_retailer[row["_id"]] = int(row.get("n") or 0)

    # 3. Which retailers have made at least one payment?
    paid_retailer_ids = set()
    if retailer_ids:
        async for row in db.retailer_payments.aggregate([
            {"$match": {"retailer_id": {"$in": retailer_ids}}},
            {"$group": {"_id": "$retailer_id"}},
        ]):
            paid_retailer_ids.add(row["_id"])

    # 4. Build workbook.
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Retailers"

    headers = [
        "S. No", "Retailer Name (Shop)", "Owner Name", "Locality", "Zone",
        "Status", "Onboarding Date", "Address", "Phone", "Num of Orders",
        "First Payment Status",
    ]
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="4F46E5")  # indigo-600
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for col_idx, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
    ws.row_dimensions[1].height = 30

    # Sort by onboarding date (newest first), fall back to name.
    def _sort_key(r):
        c = r.get("created_at") or ""
        return (c or "", (r.get("company_name") or "").lower())
    retailers.sort(key=_sort_key, reverse=True)

    for i, r in enumerate(retailers, start=1):
        rid = r.get("id")
        onboarding = (r.get("created_at") or "")
        # Keep ISO stripped to a date-only field. The format matches how
        # the UI displays retailer creation dates (YYYY-MM-DD).
        if isinstance(onboarding, str) and len(onboarding) >= 10:
            onboarding = onboarding[:10]
        orders_n = invoice_count_by_retailer.get(rid, 0)
        first_payment = "Yes" if rid in paid_retailer_ids else "No"
        row = [
            i,
            r.get("company_name") or "",
            r.get("name") or "",
            r.get("area") or "",
            r.get("zone") or "",
            r.get("status") or "",
            onboarding,
            r.get("address") or "",
            r.get("contact") or "",
            orders_n,
            first_payment,
        ]
        for col_idx, v in enumerate(row, 1):
            ws.cell(row=i + 1, column=col_idx, value=v)

    # Column widths
    widths = [6, 28, 22, 20, 20, 12, 14, 32, 14, 12, 18]
    for idx, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(idx)].width = w
    ws.freeze_panes = "A2"

    # Stream the xlsx.
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    filename = f"Retailers_{today}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/users")
async def create_user(input: RegisterRequest, current_user: dict = Depends(get_current_user)):
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admins can create users")
    
    # Case-insensitive email check (escape special characters)
    escaped_email = re.escape(input.email)
    existing = await db.users.find_one(
        {"email": {"$regex": f"^{escaped_email}$", "$options": "i"}}, 
        {"_id": 0}
    )
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    user_dict = input.model_dump()
    user_dict["password"] = hash_password(user_dict.pop("password"))
    
    # Normalize contact number - remove spaces, dashes, and +91/91 prefix
    if user_dict.get("contact"):
        contact = user_dict["contact"].replace(" ", "").replace("-", "").replace("+91", "")
        if contact.startswith("91") and len(contact) > 10:
            contact = contact[2:]
        user_dict["contact"] = contact
    
    # Store email in lowercase for consistent searching
    if user_dict.get("email"):
        user_dict["email"] = user_dict["email"].lower()
    
    # Generate 5-digit referral code for retailers
    if user_dict.get("role") == "retailer":
        referral_code = ''.join(random.choices(string.digits, k=5))
        # Ensure uniqueness
        while await db.users.find_one({"referral_code": referral_code}):
            referral_code = ''.join(random.choices(string.digits, k=5))
        user_dict["referral_code"] = referral_code
        
        # Initialize status and commission_history for retailers
        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        user_dict['status'] = input.status if hasattr(input, 'status') and input.status else 'active'
        user_dict['commission_history'] = [{
            'rate': user_dict.get('commission_percentage', 0.0),
            'effective_from': today,
            'effective_to': None
        }]
    
    # Validate delivery route planning fields for retailers.
    if user_dict.get("role") == "retailer":
        seq = user_dict.get("delivery_sequence_num")
        if seq == 0:
            user_dict["delivery_sequence_num"] = None
        elif seq is not None and (not isinstance(seq, int) or seq < 1 or seq > 100):
            raise HTTPException(status_code=400, detail="Delivery Route Sequence Num must be between 1 and 100.")
        raid = user_dict.get("delivery_after_retailer_id")
        if raid:
            raid = raid.strip()
            if raid:
                peer = await db.users.find_one({"id": raid, "role": "retailer"}, {"_id": 0, "id": 1})
                if not peer:
                    raise HTTPException(status_code=400, detail="Delivery-after retailer not found.")
                user_dict["delivery_after_retailer_id"] = raid
            else:
                user_dict["delivery_after_retailer_id"] = None
    
    user = User(**user_dict)
    
    doc = user.model_dump()
    doc['created_at'] = doc['created_at'].isoformat()
    
    await db.users.insert_one(doc)
    
    return {"id": user.id, "message": "User created successfully"}


@router.put("/users/{user_id}")
async def update_user(user_id: str, input: UserUpdate, current_user: dict = Depends(get_current_user)):
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admins can update users")
    
    existing = await db.users.find_one({"id": user_id})
    if not existing:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Build update data
    update_data = {}
    if input.name:
        update_data["name"] = input.name
    if input.email:
        # Check if email is already taken by another user (case-insensitive)
        escaped_email = re.escape(input.email)
        email_check = await db.users.find_one({
            "email": {"$regex": f"^{escaped_email}$", "$options": "i"}, 
            "id": {"$ne": user_id}
        })
        if email_check:
            raise HTTPException(status_code=400, detail="Email already in use")
        # Store email in lowercase
        update_data["email"] = input.email.lower()
    if input.password:
        update_data["password"] = hash_password(input.password)
        # Bump token_version so every existing JWT for this user stops
        # working on the next authenticated request — the frontend will
        # see 401 and auto-log the user out (user ask, Dec 2026).
        update_data["token_version"] = int(existing.get("token_version", 0) or 0) + 1
    if input.role:
        update_data["role"] = input.role
    if input.company_name is not None:
        update_data["company_name"] = input.company_name
        
        # Z2: When renaming a retailer, propagate the name change to all historical records
        # This prevents creating a "fork" where old records have old name and new records have new name
        if existing.get('role') == 'retailer':
            old_company_name = existing.get('company_name') or existing.get('name', '')
            new_company_name = input.company_name
            
            if old_company_name and new_company_name and old_company_name != new_company_name:
                logger.info(f"Retailer rename: {old_company_name} -> {new_company_name}. Propagating to historical records...")
                
                # Collections that store retailer_name
                collections_to_update = [
                    "retailer_dispatches",
                    "retailer_invoices",
                    "retailer_rejections",
                    "retailer_indents",
                    "retailer_payments",
                    "retailer_credit_notes",
                    "retailer_daily_requirements",
                    "retailer_daily_sales",
                    "retailer_grn"
                ]
                
                total_updated = 0
                for coll_name in collections_to_update:
                    coll = db[coll_name]
                    result = await coll.update_many(
                        {"retailer_id": user_id},
                        {"$set": {"retailer_name": new_company_name}}
                    )
                    if result.modified_count > 0:
                        total_updated += result.modified_count
                        logger.info(f"  Updated {result.modified_count} records in {coll_name}")
                
                if total_updated > 0:
                    logger.info(f"Total {total_updated} records updated with new retailer name")
    if input.contact is not None:
        # Normalize contact number
        contact = input.contact.replace(" ", "").replace("-", "").replace("+91", "")
        if contact.startswith("91") and len(contact) > 10:
            contact = contact[2:]
        update_data["contact"] = contact
    if input.address is not None:
        update_data["address"] = input.address
    if input.city is not None:
        update_data["city"] = input.city
    # Retailer-specific location fields
    if input.area is not None:
        update_data["area"] = input.area
    if input.state is not None:
        update_data["state"] = input.state
    if input.zone is not None:
        update_data["zone"] = input.zone
    if input.latitude is not None:
        update_data["latitude"] = input.latitude
    if input.longitude is not None:
        update_data["longitude"] = input.longitude
    # Delivery route planning hints (both optional, retailer-only). Empty
    # string / None clears the value so the admin can blank them again.
    if input.delivery_sequence_num is not None:
        seq = input.delivery_sequence_num
        if seq == 0:
            # Treat 0 as "clear".
            update_data["delivery_sequence_num"] = None
        else:
            if not isinstance(seq, int) or seq < 1 or seq > 100:
                raise HTTPException(status_code=400, detail="Delivery Route Sequence Num must be between 1 and 100.")
            update_data["delivery_sequence_num"] = seq
    if input.delivery_after_retailer_id is not None:
        raid = (input.delivery_after_retailer_id or "").strip()
        if not raid:
            update_data["delivery_after_retailer_id"] = None
        else:
            if raid == user_id:
                raise HTTPException(status_code=400, detail="A retailer cannot be delivered after themselves.")
            peer = await db.users.find_one({"id": raid, "role": "retailer"}, {"_id": 0, "id": 1})
            if not peer:
                raise HTTPException(status_code=400, detail="Delivery-after retailer not found.")
            update_data["delivery_after_retailer_id"] = raid
    # Retailer business fields
    if input.category is not None:
        update_data["category"] = input.category
    if input.shop_type is not None:
        update_data["shop_type"] = input.shop_type
    if input.shop_type_remark is not None:
        update_data["shop_type_remark"] = input.shop_type_remark
    if input.assigned_to is not None:
        update_data["assigned_to"] = input.assigned_to
    if input.commission_percentage is not None:
        update_data["commission_percentage"] = input.commission_percentage
        
        # Track commission history for retailers
        if existing.get('role') == 'retailer':
            old_commission = existing.get('commission_percentage', 0) or 0
            if old_commission != input.commission_percentage:
                today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
                hist = existing.get('commission_history') or []
                # Close the current open row
                if hist and hist[-1].get('effective_to') is None:
                    yesterday = (datetime.strptime(today, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')
                    hist[-1]['effective_to'] = yesterday
                # Append new open row with the new rate
                hist.append({
                    'rate': input.commission_percentage,
                    'effective_from': today,
                    'effective_to': None
                })
                update_data['commission_history'] = hist
                logger.info(f"Commission change: {existing.get('company_name', existing.get('name'))} changed from {old_commission}% to {input.commission_percentage}%")
    
    # Handle status changes for retailers (active / churned / old_leads)
    if input.status is not None:
        new_status = (input.status or "").lower()
        current_status = (existing.get('status') or 'active').lower()

        if new_status == 'churned' and current_status != 'churned':
            # (b) Churn remark is MANDATORY. Guard first so we don't even
            # check payments without a reason recorded.
            remark = (input.churn_remark or "").strip()
            if not remark:
                raise HTTPException(
                    status_code=400,
                    detail="Please add a remark before marking the retailer as churned.",
                )

            # (a) Block churn when any pending receivable is open.
            pending_invoices = await db.retailer_invoices.find(
                {
                    "retailer_id": user_id,
                    "$or": [
                        {"payment_status": {"$in": ["pending", "partial"]}},
                        {
                            "payment_status": {"$in": [None, ""]},
                            "$or": [
                                {"paid_amount": {"$in": [None, 0]}},
                                {"paid_amount": {"$exists": False}}
                            ]
                        }
                    ]
                },
                {"_id": 0, "invoice_number": 1, "net_receivable": 1, "paid_amount": 1}
            ).to_list(1000)

            # Calculate total pending amount
            total_pending = sum(
                (inv.get("net_receivable") or 0) - (inv.get("paid_amount") or 0)
                for inv in pending_invoices
            )

            if total_pending > 0:
                raise HTTPException(
                    status_code=400,
                    detail="Payment is pending. Can't mark as churn",
                )

            now_iso = datetime.now(timezone.utc).isoformat()
            update_data['status'] = 'churned'
            update_data['churned_at'] = now_iso
            # Save the remark on the user doc (latest reason) and append to
            # a churn_history list for a per-churn audit trail.
            update_data['churn_remark'] = remark
            history_entry = {
                "id": str(uuid.uuid4()),
                "action": "churned",
                "remark": remark,
                "at": now_iso,
                "by": current_user["user_id"],
                "by_name": current_user.get("name", "Admin"),
            }
            prev_history = existing.get('churn_history') or []
            update_data['churn_history'] = prev_history + [history_entry]
            logger.info(f"Retailer {existing.get('company_name', existing.get('name'))} marked as churned: {remark}")
        elif new_status == 'active' and current_status in ('churned', 'old_leads'):
            # Reactivation. Covers both the churned path (clears churned_at)
            # and the old_leads path (clears the auto flag so stats don't
            # instantly re-flip the retailer back on the next admin refresh).
            update_data['status'] = 'active'
            if current_status == 'churned':
                update_data['churned_at'] = None
            if current_status == 'old_leads':
                update_data['old_leads_reactivated_at'] = datetime.now(timezone.utc).isoformat()
            logger.info(
                f"Retailer {existing.get('company_name', existing.get('name'))} "
                f"reactivated from {current_status}"
            )
        elif new_status == 'old_leads' and current_status != 'old_leads':
            # Admin-initiated flip (rare — the usual path is the auto flag
            # from /retailer-stats). Marking the manual intervention so the
            # auto path doesn't double-run.
            update_data['status'] = 'old_leads'
            update_data['auto_old_leads_marked'] = True
            update_data['auto_old_leads_marked_at'] = datetime.now(timezone.utc).isoformat()
            logger.info(f"Retailer {existing.get('company_name', existing.get('name'))} marked as old_leads (manual)")
    
    # Track upfront percentage changes for retailers
    upfront_change_log = None
    if input.upfront_collection_percentage is not None:
        old_upfront = existing.get("upfront_collection_percentage", 0) or 0
        new_upfront = input.upfront_collection_percentage
        
        # If upfront percentage is changing, record the event
        if old_upfront != new_upfront:
            upfront_change_log = {
                "id": str(uuid.uuid4()),
                "retailer_id": user_id,
                "retailer_name": existing.get("company_name") or existing.get("name"),
                "old_upfront_percentage": old_upfront,
                "new_upfront_percentage": new_upfront,
                "changed_by": current_user["user_id"],
                "changed_by_name": current_user.get("name", "Admin"),
                "changed_at": datetime.now(timezone.utc).isoformat(),
                "reason": f"Admin changed upfront from {old_upfront}% to {new_upfront}%"
            }
            
            # Store the change log in a separate collection
            await db.retailer_upfront_changes.insert_one(upfront_change_log)
            
            # Log the change
            logger.info(f"Upfront percentage change: {existing.get('company_name', existing.get('name'))} changed from {old_upfront}% to {new_upfront}% by {current_user.get('name')}")
        
        update_data["upfront_collection_percentage"] = new_upfront
    
    # Handle model_changed_at (date when retailer switched to 100% upfront model)
    if input.model_changed_at is not None:
        update_data["model_changed_at"] = input.model_changed_at
        logger.info(f"Model changed at set to {input.model_changed_at} for {existing.get('company_name', existing.get('name'))}")
    
    if update_data:
        await db.users.update_one({"id": user_id}, {"$set": update_data})
    
    response = {"id": user_id, "message": "User updated successfully"}
    
    # Include info about upfront change if it occurred
    if upfront_change_log:
        response["upfront_change"] = {
            "old_percentage": upfront_change_log["old_upfront_percentage"],
            "new_percentage": upfront_change_log["new_upfront_percentage"],
            "message": f"Upfront collection changed from {upfront_change_log['old_upfront_percentage']}% to {upfront_change_log['new_upfront_percentage']}%. All future transactions will use the new model."
        }
    
    return response


@router.delete("/users/{user_id}")
async def delete_user(user_id: str, current_user: dict = Depends(get_current_user)):
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admins can delete users")
    
    # Prevent deleting self
    if user_id == current_user["user_id"]:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    
    result = await db.users.delete_one({"id": user_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="User not found")
    
    return {"message": "User deleted successfully"}


@router.post("/users/normalize-contacts")
async def normalize_user_contacts(current_user: dict = Depends(get_current_user)):
    """Admin-only endpoint to normalize all users' contact numbers and emails"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admins can run this")
    
    users = await db.users.find({}, {"_id": 0, "id": 1, "contact": 1, "email": 1}).to_list(10000)
    updated_count = 0
    
    for user in users:
        update_data = {}
        
        # Normalize contact number
        if user.get("contact"):
            contact = user["contact"].replace(" ", "").replace("-", "").replace("+91", "")
            if contact.startswith("91") and len(contact) > 10:
                contact = contact[2:]
            if contact != user["contact"]:
                update_data["contact"] = contact
        
        # Normalize email to lowercase
        if user.get("email") and user["email"] != user["email"].lower():
            update_data["email"] = user["email"].lower()
        
        if update_data:
            await db.users.update_one({"id": user["id"]}, {"$set": update_data})
            updated_count += 1
    
    return {"message": f"Normalized {updated_count} user records"}



@router.get("/users/{user_id}/upfront-history")
async def get_upfront_change_history(user_id: str, current_user: dict = Depends(get_current_user)):
    """Get the history of upfront percentage changes for a retailer"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can view upfront history")
    
    # Get change history
    history = await db.retailer_upfront_changes.find(
        {"retailer_id": user_id},
        {"_id": 0}
    ).sort("changed_at", -1).to_list(100)
    
    # Get current user info
    user = await db.users.find_one({"id": user_id}, {"_id": 0, "company_name": 1, "name": 1, "upfront_collection_percentage": 1})
    
    return {
        "retailer_id": user_id,
        "retailer_name": user.get("company_name") or user.get("name") if user else "Unknown",
        "current_upfront_percentage": user.get("upfront_collection_percentage", 0) if user else 0,
        "change_history": history
    }



@router.post("/users/migrate-retailer-status-and-commission-history")
async def migrate_retailer_status_and_commission_history(current_user: dict = Depends(get_current_user)):
    """
    One-shot migration endpoint to add status and commission_history to existing retailers.
    Run ONCE after deploying the schema changes.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admins can run this migration")
    
    retailers = await db.users.find({"role": "retailer"}, {"_id": 0}).to_list(10000)
    
    status_added = 0
    commission_history_added = 0
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    
    for retailer in retailers:
        update_data = {}
        
        # If status is missing, set to 'active'
        if not retailer.get('status'):
            update_data['status'] = 'active'
            status_added += 1
        
        # If commission_history is missing, initialize it
        if not retailer.get('commission_history'):
            created_date = retailer.get('created_at', '')[:10] if retailer.get('created_at') else today
            update_data['commission_history'] = [{
                'rate': retailer.get('commission_percentage', 0) or 0,
                'effective_from': created_date,
                'effective_to': None
            }]
            commission_history_added += 1
        
        if update_data:
            await db.users.update_one({"id": retailer["id"]}, {"$set": update_data})
            logger.info(f"Migrated retailer {retailer.get('company_name', retailer.get('name'))}: {list(update_data.keys())}")
    
    return {
        "message": "Migration completed",
        "total_retailers": len(retailers),
        "status_added": status_added,
        "commission_history_added": commission_history_added
    }



@router.get("/assignable-users")
async def get_assignable_users(current_user: dict = Depends(get_current_user)):
    """
    Get list of Staff and Field Team users for "Assigned To" dropdown.
    Returns users with id, name, role for selection.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    users = await db.users.find(
        {"role": {"$in": ["staff", "field_team"]}},
        {"_id": 0, "id": 1, "name": 1, "role": 1, "city": 1}
    ).to_list(1000)
    
    return users



@router.get("/retailer-stats")
async def get_retailer_stats(current_user: dict = Depends(get_current_user)):
    """
    Get retailer summary statistics for admin dashboard. Returns the full
    lifecycle breakdown:
      - total_onboarded
      - live_retailers           (active, delivered within last 15 days, onboarded >15d ago)
      - new_retailers            (active, delivered at least once, onboarded <=15d ago)
      - dormant_retailers        (active, delivered before, nothing in last 15 days, onboarded >15d ago)
      - onboarded_not_live       (active, zero deliveries ever) - also returned as active_retailers / pending_to_go_live for backwards compat
      - churned_retailers
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    retailers = await db.users.find(
        {"role": "retailer"},
        {"_id": 0, "id": 1, "status": 1, "created_at": 1, "auto_old_leads_marked": 1}
    ).to_list(10000)

    total_onboarded = len(retailers)
    retailer_ids = [r["id"] for r in retailers]

    today = _get_ist_today()
    cutoff_iso = recent_invoice_cutoff_iso(today)

    delivered_ever = set(await db.retailer_invoices.distinct(
        "retailer_id", {"retailer_id": {"$in": retailer_ids}}
    ))
    delivered_recent = set(await db.retailer_invoices.distinct(
        "retailer_id",
        {"retailer_id": {"$in": retailer_ids}, "invoice_date": {"$gte": cutoff_iso}}
    ))

    counts = {k: 0 for k in RETAILER_LIFECYCLE_CATEGORIES}
    tomorrow_counts = {k: 0 for k in RETAILER_LIFECYCLE_CATEGORIES}
    bucket_by_rid: dict = {}
    active_count = 0
    # Collect retailers whose bucket is `old_leads` but whose stored status
    # is still `active` and which haven't already been auto-flipped once.
    # We mark them so their portal login gets blocked (user ask, Nov 2026).
    # Admin can reactivate from the status dropdown; the flag stays set so
    # we never re-flip over an admin's decision.
    to_mark_old_leads = []
    for r in retailers:
        bucket = classify_retailer_lifecycle(
            r, today=today,
            delivered_ever=delivered_ever,
            delivered_recent=delivered_recent,
        )
        counts[bucket] = counts.get(bucket, 0) + 1
        bucket_by_rid[r["id"]] = bucket
        if bucket != "churned":
            active_count += 1
        if (
            bucket == "old_leads"
            and (r.get("status") or "active").lower() == "active"
            and not r.get("auto_old_leads_marked")
        ):
            to_mark_old_leads.append(r["id"])

    # ---- Tomorrow indent counts by lifecycle bucket ----
    # Admin cards + category modal zone headers show "X/Y indents for
    # tomorrow". We count retailers (not indents) with at least one
    # non-cancelled indent dated tomorrow.
    tomorrow_iso = (today + timedelta(days=1)).isoformat()
    tomorrow_rids = set(await db.retailer_indents.distinct(
        "retailer_id",
        {
            "retailer_id": {"$in": retailer_ids},
            "indent_date": tomorrow_iso,
            "status": {"$ne": "cancelled"},
        },
    ))
    for rid in tomorrow_rids:
        b = bucket_by_rid.get(rid)
        if b:
            tomorrow_counts[b] = tomorrow_counts.get(b, 0) + 1

    if to_mark_old_leads:
        await db.users.update_many(
            {"id": {"$in": to_mark_old_leads}},
            {"$set": {
                "status": "old_leads",
                "auto_old_leads_marked": True,
                "auto_old_leads_marked_at": datetime.now(timezone.utc).isoformat(),
            }},
        )
        logger.info(
            "Auto-marked %d retailer(s) as old_leads (no deliveries + onboarded >15d)",
            len(to_mark_old_leads),
        )

    return {
        "total_onboarded": total_onboarded,
        "live_retailers": counts["live"],
        "new_retailers": counts["new"],
        "dormant_retailers": counts["dormant"],
        "onboarded_not_live": counts["onboarded_not_live"],
        "old_leads": counts["old_leads"],
        "churned_retailers": counts["churned"],
        # Backwards-compat aliases kept so older UI consumers still render.
        "active_retailers": active_count,
        "pending_to_go_live": counts["onboarded_not_live"],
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
    }


@router.get("/retailer-lifecycle-map")
async def get_retailer_lifecycle_map(current_user: dict = Depends(get_current_user)):
    """
    Return a {retailer_id: {bucket, zone, name, is_churned}} map for every
    retailer. Used by the admin "Rejection Loss" modal so it can group its
    rows by lifecycle bucket (live / new / dormant / onboarded_not_live /
    churned) and then by zone without needing to compute everything on the
    client. Lightweight payload intended to be fetched once per modal open.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    retailers = await db.users.find(
        {"role": "retailer"},
        {
            "_id": 0,
            "id": 1,
            "name": 1,
            "company_name": 1,
            "zone": 1,
            "status": 1,
            "created_at": 1,
        },
    ).to_list(10000)

    today = _get_ist_today()
    retailer_ids = [r["id"] for r in retailers if r.get("id")]

    delivered_ever = set(await db.retailer_invoices.distinct(
        "retailer_id", {"retailer_id": {"$in": retailer_ids}}
    ))
    cutoff_iso = recent_invoice_cutoff_iso(today)
    delivered_recent = set(await db.retailer_invoices.distinct(
        "retailer_id",
        {"retailer_id": {"$in": retailer_ids}, "invoice_date": {"$gte": cutoff_iso}},
    ))

    out = {}
    for r in retailers:
        rid = r.get("id")
        if not rid:
            continue
        bucket = classify_retailer_lifecycle(
            r, today=today,
            delivered_ever=delivered_ever,
            delivered_recent=delivered_recent,
        )
        out[rid] = {
            "bucket": bucket,
            "zone": (r.get("zone") or "").strip() or "Unassigned",
            "name": r.get("company_name") or r.get("name") or "Unknown",
            "is_churned": (r.get("status") or "").lower() == "churned",
        }
    return out


@router.get("/retailers-by-category/{category}")
async def get_retailers_by_category(
    category: str,
    current_user: dict = Depends(get_current_user),
):
    """
    List retailers belonging to a lifecycle category. Admin/staff see all
    retailers; field team members see only those assigned to them. Each row
    carries the fields needed for the admin zone-grouped modal and the field
    team flat list.
    """
    if current_user["role"] not in ["admin", "staff", "field_team"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    if category not in RETAILER_LIFECYCLE_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid category. Must be one of {list(RETAILER_LIFECYCLE_CATEGORIES)}",
        )

    query: dict = {"role": "retailer"}
    if current_user["role"] == "field_team":
        query["assigned_to"] = current_user.get("user_id") or current_user.get("id")

    retailers = await db.users.find(
        query,
        {
            "_id": 0,
            "id": 1,
            "name": 1,
            "company_name": 1,
            "email": 1,
            "contact": 1,
            "city": 1,
            "area": 1,
            "zone": 1,
            "status": 1,
            "created_at": 1,
            "assigned_to": 1,
            "upfront_collection_percentage": 1,
            "commission_percentage": 1,
        },
    ).to_list(10000)

    retailer_ids = [r["id"] for r in retailers]
    today = _get_ist_today()
    cutoff_iso = recent_invoice_cutoff_iso(today)

    delivered_ever = set(await db.retailer_invoices.distinct(
        "retailer_id", {"retailer_id": {"$in": retailer_ids}}
    ))
    delivered_recent = set(await db.retailer_invoices.distinct(
        "retailer_id",
        {"retailer_id": {"$in": retailer_ids}, "invoice_date": {"$gte": cutoff_iso}}
    ))

    # For admin/staff responses, resolve assigned_to -> field team member name
    field_team_name_map: dict = {}
    if current_user["role"] in ["admin", "staff"]:
        fts = await db.users.find(
            {"role": "field_team"},
            {"_id": 0, "id": 1, "email": 1, "name": 1},
        ).to_list(1000)
        for ft in fts:
            display = ft.get("name") or ft.get("email", "")
            if ft.get("id"):
                field_team_name_map[ft["id"]] = display
            if ft.get("email"):
                field_team_name_map[ft["email"]] = display

    # Compute the next upcoming indent per retailer (date + creator display
    # name) so the admin / field team modal can segregate shops by "has an
    # indent for the next day" and show who created it:
    #   - Auto-forecasted by admin  -> "Auto Generated by Admin"
    #   - Auto-forecasted by a FT   -> "Auto Generated by <FT name>"
    #   - Retailer app              -> "Generated by Retailer" (no name)
    #   - Field team manual         -> "<FT name>"
    #   - Admin manual              -> "<admin name>"
    # Legacy admin-manual docs may not carry created_by so we fall back to
    # "Admin" rather than the previous blank "-".
    next_order_by_rid: dict = {}
    if retailer_ids:
        today_iso = today.isoformat()
        indents = await db.retailer_indents.find(
            {
                "retailer_id": {"$in": retailer_ids},
                "indent_date": {"$gte": today_iso},
                "status": {"$ne": "cancelled"},
            },
            {
                "_id": 0,
                "retailer_id": 1,
                "indent_date": 1,
                "created_by": 1,
                "created_by_role": 1,
                "created_by_retailer": 1,
                "created_by_field_team": 1,
                "created_at": 1,
                "is_auto_generated": 1,
                "generated_by": 1,
                "generated_by_name": 1,
            },
        ).to_list(10000)

        # Pre-resolve every creator id to a display name + role in one query.
        creator_ids = {
            i.get("created_by") for i in indents if i.get("created_by")
        }
        creator_info_map: dict = {}
        if creator_ids:
            creator_docs = await db.users.find(
                {"id": {"$in": list(creator_ids)}},
                {"_id": 0, "id": 1, "name": 1, "company_name": 1, "email": 1, "role": 1},
            ).to_list(len(creator_ids))
            for u in creator_docs:
                display = u.get("name") or u.get("company_name") or u.get("email") or u["id"]
                creator_info_map[u["id"]] = {
                    "name": display,
                    "role": (u.get("role") or "").lower(),
                }

        def _derive_creator_label(indent: dict) -> str:
            cb = indent.get("created_by")
            cinfo = creator_info_map.get(cb) if cb else None
            cb_role = (indent.get("created_by_role") or "").lower()
            # 1. Retailer-generated (either via retailer app or explicit role)
            if (
                indent.get("created_by_retailer")
                or cb_role == "retailer"
                or (cinfo and cinfo["role"] == "retailer")
            ):
                return "Generated by Retailer"
            # 2. Auto-generated (admin forecasting or FT auto-indent)
            if indent.get("is_auto_generated"):
                gen_by = (indent.get("generated_by") or "").strip().lower()
                gen_by_name = (indent.get("generated_by_name") or "").strip()
                if gen_by == "field team":
                    return f"Auto Generated by {gen_by_name or 'Field Team'}"
                return "Auto Generated by Admin"
            # 3. Explicit field-team manual create
            if indent.get("created_by_field_team") or cb_role == "field_team" or (
                cinfo and cinfo["role"] == "field_team"
            ):
                return (cinfo and cinfo["name"]) or "Field Team"
            # 4. Explicit admin / staff manual create
            if cb_role in ("admin", "staff") or (cinfo and cinfo["role"] in ("admin", "staff")):
                return (cinfo and cinfo["name"]) or "Admin"
            # 5. Fallback: creator user exists -> use their display name.
            if cinfo:
                return cinfo["name"]
            # 6. Legacy doc with no creator metadata at all -> treat as admin
            # manual (historical seed/manual inserts came from the admin side).
            return "Admin"

        for i in indents:
            rid = i.get("retailer_id")
            if not rid:
                continue
            idate = i.get("indent_date")
            if not idate:
                continue
            prev = next_order_by_rid.get(rid)
            key = (idate, i.get("created_at") or "")
            if prev is None or key < (prev["indent_date"], prev.get("created_at") or ""):
                next_order_by_rid[rid] = {
                    "indent_date": idate,
                    "created_at": i.get("created_at") or "",
                    "created_by_name": _derive_creator_label(i),
                }

    out = []
    for r in retailers:
        bucket = classify_retailer_lifecycle(
            r, today=today,
            delivered_ever=delivered_ever,
            delivered_recent=delivered_recent,
        )
        if bucket != category:
            continue

        assigned_raw = r.get("assigned_to") or ""
        if current_user["role"] in ["admin", "staff"]:
            if isinstance(assigned_raw, list):
                assigned_display = ", ".join(
                    [field_team_name_map.get(a, a) for a in assigned_raw if a]
                ) or "-"
            elif assigned_raw:
                assigned_display = field_team_name_map.get(assigned_raw, assigned_raw)
            else:
                assigned_display = "-"
        else:
            assigned_display = ""

        display_name = r.get("company_name") or r.get("name") or r.get("email") or r["id"]
        row = {
            "id": r["id"],
            "name": display_name,
            "email": r.get("email", ""),
            "contact": r.get("contact", ""),
            "city": r.get("city", ""),
            "area": r.get("area", ""),
            "zone": r.get("zone") or "Unassigned",
            "status": (r.get("status") or "active"),
            "created_at": r.get("created_at"),
            "upfront_percentage": r.get("upfront_collection_percentage", 50),
            "commission_percentage": r.get("commission_percentage", 0),
            "assigned_to": assigned_display,
        }
        # Attach next-order metadata to every row (admin modals + field
        # team modal both segregate by "has indent for the next day").
        info = next_order_by_rid.get(r["id"])
        row["next_order_date"] = info["indent_date"] if info else None
        row["next_order_created_by"] = info["created_by_name"] if info else None
        out.append(row)

    out.sort(key=lambda x: (x["zone"], (x["name"] or "").lower()))
    return {"category": category, "count": len(out), "retailers": out}


@router.get("/retailers-pending-to-go-live")
async def get_retailers_pending_to_go_live(current_user: dict = Depends(get_current_user)):
    """
    Get list of active retailers who don't have any invoice yet.
    These are retailers who are onboarded but haven't made their first order.
    """
    if current_user["role"] not in ["admin", "staff", "field_team"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Get all active retailers
    retailers = await db.users.find(
        {"role": "retailer", "status": {"$ne": "churned"}},
        {"_id": 0, "id": 1, "name": 1, "company_name": 1, "email": 1, "contact": 1, "city": 1, "area": 1, "zone": 1, "assigned_to": 1, "created_at": 1}
    ).to_list(10000)
    
    retailer_ids = [r["id"] for r in retailers]
    
    # Get retailers with at least 1 invoice
    retailers_with_invoices = await db.retailer_invoices.distinct(
        "retailer_id",
        {"retailer_id": {"$in": retailer_ids}}
    )
    retailers_with_invoices_set = set(retailers_with_invoices)
    
    # For admin/staff, resolve assigned_to to field team member names
    field_team_map = {}
    if current_user["role"] in ["admin", "staff"]:
        field_team_members = await db.users.find(
            {"role": "field_team"},
            {"_id": 0, "id": 1, "email": 1, "name": 1}
        ).to_list(1000)
        for ft in field_team_members:
            field_team_map[ft["id"]] = ft.get("name") or ft.get("email", "")
            field_team_map[ft.get("email", "")] = ft.get("name") or ft.get("email", "")
    
    # Filter to get only those WITHOUT invoices
    pending_retailers = []
    for r in retailers:
        if r["id"] not in retailers_with_invoices_set:
            assigned_to_raw = r.get("assigned_to", "")
            # Resolve assigned_to to actual name for admin/staff
            if current_user["role"] in ["admin", "staff"]:
                if isinstance(assigned_to_raw, list):
                    assigned_names = [field_team_map.get(a, a) for a in assigned_to_raw if a]
                    assigned_to_display = ", ".join(assigned_names) if assigned_names else ""
                else:
                    assigned_to_display = field_team_map.get(assigned_to_raw, assigned_to_raw) if assigned_to_raw else ""
            else:
                assigned_to_display = assigned_to_raw
            
            pending_retailers.append({
                "id": r["id"],
                "name": r.get("name", ""),
                "company_name": r.get("company_name", ""),
                "email": r.get("email", ""),
                "contact": r.get("contact", ""),
                "city": r.get("city", ""),
                "area": r.get("area", "") or "",
                "zone": r.get("zone", "") or "",
                "assigned_to": assigned_to_display,
                "created_at": r.get("created_at", "")
            })
    
    # Sort by created_at descending (newest first)
    pending_retailers.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    
    return {
        "count": len(pending_retailers),
        "retailers": pending_retailers
    }


@router.get("/retailers-recent-transitions")
async def get_retailers_recent_transitions(
    bucket: str,
    days: int = 7,
    current_user: dict = Depends(get_current_user),
):
    """
    Return retailers that moved into the given lifecycle bucket within the
    last `days` days. Supported buckets:
      - dormant   : moved on last_delivery_date + 15 days. Include if that
                    transition date is between today - days and today.
      - old_leads : moved on created_at + 15 days. Include if that transition
                    date is between today - days and today.

    `days` is clamped to [1, 60]; callers typically pass 7 or 15.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    if bucket not in ("dormant", "old_leads"):
        raise HTTPException(
            status_code=400,
            detail="bucket must be 'dormant' or 'old_leads'",
        )
    try:
        days = max(1, min(int(days), 60))
    except (TypeError, ValueError):
        days = 7

    today = _get_ist_today()
    cutoff_iso = recent_invoice_cutoff_iso(today)  # today - 15 days

    retailers = await db.users.find(
        {"role": "retailer", "status": {"$ne": "churned"}},
        {
            "_id": 0, "id": 1, "name": 1, "company_name": 1, "email": 1,
            "contact": 1, "city": 1, "area": 1, "zone": 1, "assigned_to": 1,
            "created_at": 1,
        },
    ).to_list(10000)

    retailer_ids = [r["id"] for r in retailers]
    # Current bucket membership — include only retailers currently in the bucket.
    delivered_ever = set(await db.retailer_invoices.distinct(
        "retailer_id", {"retailer_id": {"$in": retailer_ids}}
    ))
    delivered_recent = set(await db.retailer_invoices.distinct(
        "retailer_id",
        {"retailer_id": {"$in": retailer_ids}, "invoice_date": {"$gte": cutoff_iso}},
    ))

    # For dormant, we need the last invoice date per retailer.
    last_invoice_by_rid: dict = {}
    if bucket == "dormant":
        pipeline = [
            {"$match": {"retailer_id": {"$in": retailer_ids}}},
            {"$group": {"_id": "$retailer_id", "last_date": {"$max": "$invoice_date"}}},
        ]
        async for doc in db.retailer_invoices.aggregate(pipeline):
            if doc.get("_id"):
                last_invoice_by_rid[doc["_id"]] = (doc.get("last_date") or "")[:10]

    # Resolve assigned_to -> display name (admin / staff view).
    field_team_map: dict = {}
    fts = await db.users.find(
        {"role": "field_team"},
        {"_id": 0, "id": 1, "email": 1, "name": 1},
    ).to_list(1000)
    for ft in fts:
        disp = ft.get("name") or ft.get("email", "")
        if ft.get("id"):
            field_team_map[ft["id"]] = disp
        if ft.get("email"):
            field_team_map[ft["email"]] = disp

    window_start = today - timedelta(days=days)
    out = []
    for r in retailers:
        current_bucket = classify_retailer_lifecycle(
            r, today=today,
            delivered_ever=delivered_ever,
            delivered_recent=delivered_recent,
        )
        if current_bucket != bucket:
            continue

        if bucket == "dormant":
            last_iso = last_invoice_by_rid.get(r["id"])
            if not last_iso:
                continue
            try:
                last_date = datetime.fromisoformat(last_iso[:10]).date()
            except Exception:
                continue
            transition_date = last_date + timedelta(days=15)
        else:  # old_leads
            created_raw = r.get("created_at") or ""
            try:
                created_date = datetime.fromisoformat(str(created_raw)[:10]).date()
            except Exception:
                continue
            transition_date = created_date + timedelta(days=15)

        if transition_date < window_start or transition_date > today:
            continue

        assigned_raw = r.get("assigned_to") or ""
        if isinstance(assigned_raw, list):
            assigned_display = ", ".join(
                [field_team_map.get(a, a) for a in assigned_raw if a]
            ) or "-"
        elif assigned_raw:
            assigned_display = field_team_map.get(assigned_raw, assigned_raw)
        else:
            assigned_display = "-"

        out.append({
            "id": r["id"],
            "name": r.get("name") or "",
            "company_name": r.get("company_name") or "",
            "email": r.get("email") or "",
            "contact": r.get("contact") or "",
            "city": r.get("city") or "",
            "area": r.get("area") or "",
            "zone": r.get("zone") or "",
            "assigned_to": assigned_display,
            "created_at": r.get("created_at") or "",
            "transition_date": transition_date.isoformat(),
        })

    # Most-recent transition first.
    out.sort(key=lambda x: x["transition_date"], reverse=True)
    return {
        "bucket": bucket,
        "days": days,
        "count": len(out),
        "retailers": out,
    }


@router.get("/retailers-zero-orders-yesterday")
async def get_retailers_zero_orders_yesterday(current_user: dict = Depends(get_current_user)):
    """
    Get list of active retailers who did not place any order (indent) yesterday.
    Returns different data based on user role:
    - Admin/Staff: All retailers with area, zone, and assigned_to (field team name)
    - Field Team: Only their assigned retailers with area
    """
    if current_user["role"] not in ["admin", "staff", "field_team"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Calculate yesterday's date
    today = datetime.now(timezone.utc).date()
    yesterday = today - timedelta(days=1)
    yesterday_str = yesterday.strftime('%Y-%m-%d')
    
    # Build retailer query based on role
    retailer_query = {"role": "retailer", "status": {"$ne": "churned"}}
    
    if current_user["role"] == "field_team":
        # Field team only sees their assigned retailers
        retailer_query["assigned_to"] = {"$in": [current_user["user_id"], current_user.get("email", "")]}
    
    # Get all active retailers (or assigned retailers for field team)
    retailers = await db.users.find(
        retailer_query,
        {"_id": 0, "id": 1, "name": 1, "company_name": 1, "area": 1, "zone": 1, "assigned_to": 1}
    ).to_list(10000)
    
    retailer_ids = [r["id"] for r in retailers]
    
    # Get retailers who placed indents yesterday
    retailers_with_orders_yesterday = await db.retailer_indents.distinct(
        "retailer_id",
        {
            "retailer_id": {"$in": retailer_ids},
            "indent_date": {"$regex": f"^{yesterday_str}"}
        }
    )
    retailers_with_orders_set = set(retailers_with_orders_yesterday)
    
    # For admin/staff, we need to resolve assigned_to (user_id) to actual field team member name
    field_team_map = {}
    if current_user["role"] in ["admin", "staff"]:
        # Get all field team members
        field_team_members = await db.users.find(
            {"role": "field_team"},
            {"_id": 0, "id": 1, "email": 1, "name": 1}
        ).to_list(1000)
        for ft in field_team_members:
            field_team_map[ft["id"]] = ft.get("name") or ft.get("email", "")
            field_team_map[ft.get("email", "")] = ft.get("name") or ft.get("email", "")
    
    # Filter to get only those WITHOUT orders yesterday
    zero_order_retailers = []
    for r in retailers:
        if r["id"] not in retailers_with_orders_set:
            entry = {
                "id": r["id"],
                "name": r.get("company_name") or r.get("name", ""),
                "area": r.get("area", "") or "",
            }
            
            # For admin/staff, include zone and assigned_to (resolved name)
            if current_user["role"] in ["admin", "staff"]:
                entry["zone"] = r.get("zone", "") or ""
                assigned_to_raw = r.get("assigned_to", "")
                # Handle array assigned_to
                if isinstance(assigned_to_raw, list):
                    assigned_names = [field_team_map.get(a, a) for a in assigned_to_raw if a]
                    entry["assigned_to"] = ", ".join(assigned_names) if assigned_names else ""
                else:
                    entry["assigned_to"] = field_team_map.get(assigned_to_raw, assigned_to_raw) if assigned_to_raw else ""
            
            zero_order_retailers.append(entry)
    
    # Sort by zone priority: Pune East, Pune West, Pune South, Pune North, then others alphabetically
    zone_priority = {"Pune East": 0, "Pune West": 1, "Pune South": 2, "Pune North": 3}
    
    def get_sort_key(retailer):
        zone = retailer.get("zone", "") or ""
        zone_order = zone_priority.get(zone, 99)  # Unknown zones get 99
        name = retailer.get("name", "").lower()
        return (zone_order, zone.lower() if zone_order == 99 else "", name)
    
    zero_order_retailers.sort(key=get_sort_key)
    
    return {
        "count": len(zero_order_retailers),
        "date": yesterday_str,
        "retailers": zero_order_retailers
    }



@router.get("/retailers-pending-payments")
async def get_retailers_pending_payments(current_user: dict = Depends(get_current_user)):
    """
    Get list of retailers with more than 2 invoices in partial or pending status.
    Returns the count of pending invoices and total amount (excluding latest 2 invoices).
    """
    if current_user["role"] not in ["admin", "staff", "field_team"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Build retailer query based on role
    retailer_query = {"role": "retailer", "status": {"$ne": "churned"}}
    
    if current_user["role"] == "field_team":
        # Field team only sees their assigned retailers
        retailer_query["assigned_to"] = {"$in": [current_user["user_id"], current_user.get("email", "")]}
    
    # Get all retailers
    retailers = await db.users.find(
        retailer_query,
        {"_id": 0, "id": 1, "name": 1, "company_name": 1, "area": 1, "zone": 1, "assigned_to": 1}
    ).to_list(10000)
    
    retailer_ids = [r["id"] for r in retailers]
    retailer_map = {r["id"]: r for r in retailers}
    
    # Get all invoices for these retailers that have pending payments
    # An invoice has pending payment if: 
    # - payment_status is 'pending' or 'partial', OR
    # - payment_status is null/None AND paid_amount is 0/null (meaning not fully paid)
    pending_invoices = await db.retailer_invoices.find(
        {
            "retailer_id": {"$in": retailer_ids},
            "$or": [
                {"payment_status": {"$in": ["pending", "partial"]}},
                {
                    "payment_status": {"$in": [None, ""]},
                    "$or": [
                        {"paid_amount": {"$in": [None, 0]}},
                        {"paid_amount": {"$exists": False}}
                    ]
                }
            ]
        },
        {"_id": 0, "retailer_id": 1, "invoice_number": 1, "invoice_date": 1, "net_receivable": 1, "amount_payable": 1, "paid_amount": 1, "net_payable": 1, "final_payable": 1}
    ).sort("invoice_date", -1).to_list(50000)
    
    # Group invoices by retailer
    retailer_invoices = {}
    for inv in pending_invoices:
        rid = inv["retailer_id"]
        if rid not in retailer_invoices:
            retailer_invoices[rid] = []
        retailer_invoices[rid].append(inv)
    
    # For admin/staff, resolve assigned_to to field team member names
    field_team_map = {}
    if current_user["role"] in ["admin", "staff"]:
        field_team_members = await db.users.find(
            {"role": "field_team"},
            {"_id": 0, "id": 1, "email": 1, "name": 1}
        ).to_list(1000)
        for ft in field_team_members:
            field_team_map[ft["id"]] = ft.get("name") or ft.get("email", "")
            field_team_map[ft.get("email", "")] = ft.get("name") or ft.get("email", "")
    
    # Filter retailers with more than 2 pending invoices
    pending_payment_retailers = []
    for rid, invoices in retailer_invoices.items():
        if len(invoices) > 2:
            retailer = retailer_map.get(rid, {})
            
            # Calculate amount excluding latest 2 invoices
            # Invoices are already sorted by date descending, so skip first 2
            older_invoices = invoices[2:]
            total_pending_amount = sum(
                (inv.get("net_receivable") or inv.get("final_payable") or inv.get("net_payable") or inv.get("amount_payable") or 0) - (inv.get("paid_amount") or 0)
                for inv in older_invoices
            )
            
            # Resolve assigned_to for admin/staff
            assigned_to_raw = retailer.get("assigned_to", "")
            if current_user["role"] in ["admin", "staff"]:
                if isinstance(assigned_to_raw, list):
                    assigned_names = [field_team_map.get(a, a) for a in assigned_to_raw if a]
                    assigned_to_display = ", ".join(assigned_names) if assigned_names else ""
                    # Store first assigned_to for grouping
                    assigned_to_key = assigned_to_raw[0] if assigned_to_raw else ""
                else:
                    assigned_to_display = field_team_map.get(assigned_to_raw, assigned_to_raw) if assigned_to_raw else ""
                    assigned_to_key = assigned_to_raw or ""
            else:
                assigned_to_display = ""
                assigned_to_key = ""
            
            entry = {
                "id": rid,
                "name": retailer.get("company_name") or retailer.get("name", ""),
                "area": retailer.get("area", "") or "",
                "zone": retailer.get("zone", "") or "",
                "assigned_to": assigned_to_display,
                "assigned_to_key": assigned_to_key,  # For grouping
                "pending_invoices_count": len(invoices),
                "amount": round(total_pending_amount, 2)
            }
            pending_payment_retailers.append(entry)
    
    # Group retailers by field team member and calculate group totals
    from collections import defaultdict
    field_team_groups = defaultdict(lambda: {"retailers": [], "total": 0})
    
    for retailer in pending_payment_retailers:
        key = retailer.get("assigned_to", "") or "Unassigned"
        field_team_groups[key]["retailers"].append(retailer)
        field_team_groups[key]["total"] += retailer.get("amount", 0)
    
    # Sort groups by total amount descending
    sorted_groups = sorted(field_team_groups.items(), key=lambda x: x[1]["total"], reverse=True)
    
    # Build final sorted list with group info
    final_retailers = []
    groups_info = []
    
    for field_team_name, group_data in sorted_groups:
        # Sort retailers within group by amount descending
        group_data["retailers"].sort(key=lambda x: x.get("amount", 0), reverse=True)
        
        group_start_index = len(final_retailers)
        for retailer in group_data["retailers"]:
            # Remove internal key before sending to frontend
            retailer_copy = {k: v for k, v in retailer.items() if k != "assigned_to_key"}
            final_retailers.append(retailer_copy)
        
        groups_info.append({
            "field_team_name": field_team_name,
            "start_index": group_start_index,
            "count": len(group_data["retailers"]),
            "total": round(group_data["total"], 2)
        })
    
    return {
        "count": len(final_retailers),
        "retailers": final_retailers,
        "groups": groups_info
    }

