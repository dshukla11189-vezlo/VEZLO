"""
Expenses Routes (Variable & Fixed)
==================================
Extracted from server.py for modular organization.
Handles variable expenses, fixed expenses, and expense categories.
"""
from fastapi import APIRouter, HTTPException, Depends
from datetime import datetime, timezone, timedelta
from typing import Optional
import uuid

from dependencies import (
    db,
    get_current_user,
)
from utils.retailers import get_active_retailers_on_date

router = APIRouter(tags=["expenses"])

# SECTION: VARIABLE EXPENSES ROUTES (Lines ~3104-3210)
# ============================================================================

@router.get("/expenses/variable")
async def get_variable_expenses(
    from_date: str = None,
    to_date: str = None,
    category: str = None,
    settled: str = None,
    paid_by: str = None,
    paid_to: str = None,
    current_user: dict = Depends(get_current_user)
):
    """Get variable expenses with optional filters.
    
    If no date filter is provided, defaults to last 90 days to prevent
    unbounded result sets. Use explicit from_date/to_date for different ranges.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    query = {}
    
    # Apply default date filter (last 90 days) if no date filter provided
    if not from_date and not to_date:
        default_from = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")
        query["date"] = {"$gte": default_from}
    else:
        if from_date:
            query["date"] = {"$gte": from_date}
        if to_date:
            if "date" in query:
                query["date"]["$lte"] = to_date + "T23:59:59"
            else:
                query["date"] = {"$lte": to_date + "T23:59:59"}
    
    if category:
        query["category"] = category
    if settled:
        query["is_settled"] = settled.lower() == "true"
    if paid_by:
        query["paid_by"] = paid_by
    if paid_to:
        # Case-insensitive partial match for paid_to (vendor name)
        query["paid_to"] = {"$regex": paid_to, "$options": "i"}
    
    # Increased limit from 500 to 2000 for date-bounded queries
    expenses = await db.variable_expenses.find(query, {"_id": 0}).sort("date", -1).to_list(2000)
    return expenses

@router.post("/expenses/variable")
async def create_variable_expense(expense: dict, current_user: dict = Depends(get_current_user)):
    """Create a new variable expense"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    expense["id"] = str(uuid.uuid4())
    expense["created_at"] = datetime.now(timezone.utc).isoformat()
    expense["created_by"] = current_user["email"]
    # New expenses opt IN to the payment-history flow: their status, paid_amount
    # and pending_amount are recomputed from the variable_expense_payments
    # collection. Legacy rows carry `payment_status_locked=True` so their
    # displayed status is never auto-changed.
    expense.setdefault("payment_status_locked", False)
    
    # Set settlement_status based on paid_by and payment_status
    is_employee_paid = expense.get("paid_by_type") == "employee" or \
        (expense.get("paid_by") and expense.get("paid_by") != "Company" and \
         "company" not in expense.get("paid_by", "").lower() and \
         expense.get("paid_by") != "Vendor")
    
    if is_employee_paid and expense.get("payment_status") == "pending":
        expense["settlement_status"] = "pending_reimbursement"
        expense["is_settled"] = False
    elif expense.get("payment_status") == "paid":
        expense["settlement_status"] = "settled"
        expense["is_settled"] = True
    
    await db.variable_expenses.insert_one(expense.copy())
    if "_id" in expense:
        del expense["_id"]
    
    return expense

@router.put("/expenses/variable/{expense_id}")
async def update_variable_expense(expense_id: str, updates: dict, current_user: dict = Depends(get_current_user)):
    """Update a variable expense"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    updates["updated_by"] = current_user["email"]
    
    # If payment_status is being changed to 'pending', check if employee-paid and reset settlement_status
    if updates.get("payment_status") == "pending":
        # Fetch the existing expense to check paid_by_type
        existing = await db.variable_expenses.find_one({"id": expense_id})
        if existing:
            is_employee_paid = existing.get("paid_by_type") == "employee" or \
                (existing.get("paid_by") and existing.get("paid_by") != "Company" and \
                 "company" not in existing.get("paid_by", "").lower())
            
            if is_employee_paid:
                # Reset settlement status for employee-paid expenses when changing to pending
                updates["settlement_status"] = "pending_reimbursement"
                updates["is_settled"] = False
    
    result = await db.variable_expenses.update_one(
        {"id": expense_id},
        {"$set": updates}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Expense not found")
    
    return {"message": "Expense updated"}

@router.delete("/expenses/variable/{expense_id}")
async def delete_variable_expense(expense_id: str, current_user: dict = Depends(get_current_user)):
    """Delete a variable expense (cascade-deletes its payment history)."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    result = await db.variable_expenses.delete_one({"id": expense_id})
    
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Expense not found")

    # Cascade: remove the payment-history rows for this expense so we don't
    # orphan records in variable_expense_payments.
    await db.variable_expense_payments.delete_many({"expense_id": expense_id})

    return {"message": "Expense deleted"}

@router.post("/expenses/variable/bulk-settle")
async def bulk_settle_variable_expenses(data: dict, current_user: dict = Depends(get_current_user)):
    """Bulk settle employee expenses"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    expense_ids = data.get("expense_ids", [])
    settlement_date = data.get("settlement_date", datetime.now(timezone.utc).strftime('%Y-%m-%d'))
    settlement_remarks = data.get("settlement_remarks", "")
    
    result = await db.variable_expenses.update_many(
        {"id": {"$in": expense_ids}},
        {"$set": {
            "is_settled": True,
            "payment_status": "paid",  # Update new payment_status field
            "settlement_date": settlement_date,
            "settlement_remarks": settlement_remarks,
            "settled_by": current_user["email"],
            "settled_at": datetime.now(timezone.utc).isoformat()
        }}
    )
    
    return {"message": f"Settled {result.modified_count} expenses", "count": result.modified_count}

@router.post("/expenses/variable/migrate-paid-by-type")
async def migrate_variable_expenses_paid_by_type(current_user: dict = Depends(get_current_user)):
    """One-time migration to add paid_by_type field to variable expenses based on paid_by value"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    
    # Update expenses where paid_by is 'Company' or 'Vendor' -> paid_by_type = 'company'
    company_result = await db.variable_expenses.update_many(
        {"paid_by_type": {"$exists": False}, "paid_by": {"$in": ["Company", "Vendor", None, ""]}},
        {"$set": {"paid_by_type": "company", "settlement_status": "settled"}}
    )
    
    # Update expenses where paid_by is an employee name -> paid_by_type = 'employee'
    employee_result = await db.variable_expenses.update_many(
        {"paid_by_type": {"$exists": False}, "paid_by": {"$nin": ["Company", "Vendor", None, ""]}},
        {"$set": {"paid_by_type": "employee", "settlement_status": "settled", "is_settled": True}}
    )
    
    return {
        "message": "Migration completed",
        "company_expenses_updated": company_result.modified_count,
        "employee_expenses_updated": employee_result.modified_count
    }


@router.post("/expenses/variable/fix-settlement-status")
async def fix_settlement_status_for_pending(current_user: dict = Depends(get_current_user)):
    """Fix settlement_status for employee-paid expenses that have payment_status=pending but settlement_status=settled"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    
    # Find and fix employee-paid expenses where:
    # - payment_status is 'pending'
    # - settlement_status is 'settled' (which is wrong - should be pending_reimbursement)
    result = await db.variable_expenses.update_many(
        {
            "payment_status": "pending",
            "settlement_status": "settled",
            "$or": [
                {"paid_by_type": "employee"},
                {"paid_by": {"$nin": ["Company", "Vendor", None, ""]}}
            ]
        },
        {
            "$set": {
                "settlement_status": "pending_reimbursement",
                "is_settled": False
            }
        }
    )
    
    return {
        "message": f"Fixed {result.modified_count} expenses (settlement_status: settled -> pending_reimbursement)",
        "fixed_count": result.modified_count
    }

# ============================================================================
# SECTION: VARIABLE EXPENSE PAYMENTS (Procurement-style payment history)
# ============================================================================
# Each variable expense can carry multiple payment events in the
# `variable_expense_payments` collection. These endpoints mirror the
# Procurement payment pattern so the UX stays consistent.
#
# Status preservation (CRITICAL):
#   Every expense created before this feature was shipped is flagged with
#   `payment_status_locked=True`. When locked, the parent expense's
#   payment_status / paid_amount / pending_amount are NEVER recomputed from
#   the payment records. Staff can retro-record payment details for audit
#   purposes without disturbing the displayed status. Only expenses created
#   AFTER this feature (which carry `payment_status_locked=False`) have
#   their status derived from the payment records.


def _recompute_expense_totals_from_payments(payment_records: list, expense: dict) -> dict:
    """Return the fields to $set on a variable expense based on its payment
    records. For locked expenses only the display-level 'last payment'
    helper fields are returned - payment_status / paid_amount / pending_amount
    are left untouched so historical rows keep their displayed status.
    """
    latest = max(payment_records, key=lambda p: p.get("created_at", "")) if payment_records else None

    updates = {}
    # For LOCKED expenses, do NOT overwrite the original payment_date/mode/
    # reference fields - those reflect the historical state and some reports
    # key off them. Only update the `last_payment_*` helper fields so the UI
    # can still surface the most recent retro entry.
    is_locked = bool(expense.get("payment_status_locked"))

    if latest:
        if not is_locked:
            updates["payment_date"] = latest.get("payment_date")
            updates["payment_mode"] = latest.get("payment_mode")
            updates["payment_reference"] = latest.get("reference_number")
        updates["last_payment_date"] = latest.get("payment_date")
        updates["last_payment_amount"] = latest.get("amount")
        updates["last_payment_mode"] = latest.get("payment_mode")
        updates["last_payment_reference"] = latest.get("reference_number")

    if is_locked:
        # Historical row - never touch the headline status or amounts.
        return updates

    # Unlocked (new) expense -> recompute from payments.
    total_paid = round(sum(p.get("amount", 0) for p in payment_records), 2)
    amount = expense.get("amount", 0)
    pending = round(amount - total_paid, 2)

    if total_paid >= amount and amount > 0:
        new_status = "paid"
    elif total_paid > 0:
        new_status = "partially_paid"
    else:
        new_status = "pending"

    updates["paid_amount"] = total_paid
    updates["pending_amount"] = pending
    updates["payment_status"] = new_status

    # Keep is_settled in sync for company-paid expenses so legacy consumers
    # of that field don't drift.
    paid_by_type = expense.get("paid_by_type", "company")
    if paid_by_type == "company":
        updates["is_settled"] = new_status == "paid"
    return updates


@router.post("/expenses/variable/lock-legacy-payment-status")
async def lock_legacy_variable_expense_payment_status(current_user: dict = Depends(get_current_user)):
    """One-shot migration: lock payment_status on every variable expense that
    doesn't yet have the lock flag. Safe to run repeatedly; only touches docs
    without the flag. Use this in production right after deploying the
    payment-history feature.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")

    result = await db.variable_expenses.update_many(
        {"payment_status_locked": {"$exists": False}},
        {"$set": {"payment_status_locked": True}}
    )
    return {
        "message": f"Locked payment_status on {result.modified_count} legacy expenses",
        "locked_count": result.modified_count
    }


@router.get("/expenses/variable/{expense_id}/payments")
async def list_variable_expense_payments(expense_id: str, current_user: dict = Depends(get_current_user)):
    """List all payment events recorded for a variable expense."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    payments = await db.variable_expense_payments.find(
        {"expense_id": expense_id},
        {"_id": 0}
    ).sort("created_at", -1).to_list(200)
    return payments


@router.post("/expenses/variable/{expense_id}/payments")
async def create_variable_expense_payment(
    expense_id: str,
    payment_data: dict,
    current_user: dict = Depends(get_current_user),
):
    """Record a new payment event for a variable expense."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    expense = await db.variable_expenses.find_one({"id": expense_id}, {"_id": 0})
    if not expense:
        raise HTTPException(status_code=404, detail="Expense not found")

    try:
        amount = float(payment_data.get("amount", 0))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Amount must be a number")
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Payment amount must be positive")

    payment_mode = payment_data.get("payment_mode", "Cash")
    reference_number = (payment_data.get("reference_number") or "").strip()
    if payment_mode.lower() != "cash" and not reference_number:
        raise HTTPException(
            status_code=400,
            detail="Transaction reference is required for non-cash payments",
        )

    # Resolve paid_by for employee-paid events
    paid_by_type = payment_data.get("paid_by_type", "company")
    paid_by_employee_id = payment_data.get("paid_by_employee_id")
    paid_by = payment_data.get("paid_by", "Company")
    if paid_by_type == "employee" and paid_by_employee_id:
        user = await db.users.find_one({"id": paid_by_employee_id}, {"_id": 0})
        if user:
            paid_by = user.get("name") or user.get("email") or paid_by

    payment_id = str(uuid.uuid4())
    payment_doc = {
        "id": payment_id,
        "expense_id": expense_id,
        "amount": round(amount, 2),
        "payment_date": payment_data.get("payment_date")
            or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "payment_mode": payment_mode,
        "reference_number": reference_number,
        "remarks": payment_data.get("remarks", ""),
        "paid_by_type": paid_by_type,
        "paid_by": paid_by,
        "paid_by_employee_id": paid_by_employee_id,
        "settlement_status": "pending_reimbursement" if paid_by_type == "employee" else "settled",
        "recorded_by": current_user.get("user_id") or current_user.get("email"),
        "recorded_by_name": current_user.get("name") or current_user.get("email"),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": None,
    }
    await db.variable_expense_payments.insert_one(payment_doc.copy())
    if "_id" in payment_doc:
        del payment_doc["_id"]

    all_payments = await db.variable_expense_payments.find(
        {"expense_id": expense_id}, {"_id": 0}
    ).to_list(200)
    updates = _recompute_expense_totals_from_payments(all_payments, expense)
    if updates:
        await db.variable_expenses.update_one({"id": expense_id}, {"$set": updates})

    return {"id": payment_id, "message": "Payment recorded", "payment": payment_doc}


@router.put("/expenses/variable-payments/{payment_id}")
async def update_variable_expense_payment(
    payment_id: str,
    payment_data: dict,
    current_user: dict = Depends(get_current_user),
):
    """Edit an existing variable expense payment."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    original = await db.variable_expense_payments.find_one({"id": payment_id}, {"_id": 0})
    if not original:
        raise HTTPException(status_code=404, detail="Payment not found")

    expense = await db.variable_expenses.find_one({"id": original["expense_id"]}, {"_id": 0})
    if not expense:
        raise HTTPException(status_code=404, detail="Parent expense not found")

    updates: dict = {}
    if "amount" in payment_data:
        try:
            amt = float(payment_data["amount"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Amount must be a number")
        if amt <= 0:
            raise HTTPException(status_code=400, detail="Amount must be positive")
        updates["amount"] = round(amt, 2)

    for field in ("payment_date", "payment_mode", "remarks"):
        if field in payment_data:
            updates[field] = payment_data[field]

    if "reference_number" in payment_data:
        updates["reference_number"] = (payment_data.get("reference_number") or "").strip()

    new_mode = updates.get("payment_mode", original.get("payment_mode", "Cash"))
    new_ref = updates.get("reference_number", original.get("reference_number", "") or "")
    if new_mode.lower() != "cash" and not new_ref:
        raise HTTPException(
            status_code=400,
            detail="Transaction reference is required for non-cash payments",
        )

    if "paid_by_type" in payment_data:
        updates["paid_by_type"] = payment_data["paid_by_type"]
    if "paid_by_employee_id" in payment_data:
        updates["paid_by_employee_id"] = payment_data["paid_by_employee_id"]
        if payment_data.get("paid_by_type") == "employee" and payment_data["paid_by_employee_id"]:
            user = await db.users.find_one({"id": payment_data["paid_by_employee_id"]}, {"_id": 0})
            if user:
                updates["paid_by"] = user.get("name") or user.get("email")
        elif payment_data.get("paid_by_type") == "company":
            updates["paid_by"] = "Company"

    updates["updated_at"] = datetime.now(timezone.utc).isoformat()

    await db.variable_expense_payments.update_one({"id": payment_id}, {"$set": updates})

    all_payments = await db.variable_expense_payments.find(
        {"expense_id": original["expense_id"]}, {"_id": 0}
    ).to_list(200)
    exp_updates = _recompute_expense_totals_from_payments(all_payments, expense)
    if exp_updates:
        await db.variable_expenses.update_one({"id": original["expense_id"]}, {"$set": exp_updates})

    return {"id": payment_id, "message": "Payment updated"}


@router.delete("/expenses/variable-payments/{payment_id}")
async def delete_variable_expense_payment(
    payment_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Delete a variable expense payment and recompute the parent expense."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    original = await db.variable_expense_payments.find_one({"id": payment_id}, {"_id": 0})
    if not original:
        raise HTTPException(status_code=404, detail="Payment not found")

    expense = await db.variable_expenses.find_one({"id": original["expense_id"]}, {"_id": 0})

    await db.variable_expense_payments.delete_one({"id": payment_id})

    if expense:
        all_payments = await db.variable_expense_payments.find(
            {"expense_id": original["expense_id"]}, {"_id": 0}
        ).to_list(200)
        exp_updates = _recompute_expense_totals_from_payments(all_payments, expense)
        if not all_payments:
            # No payments left - clear the `last_payment_*` helpers for both
            # locked and unlocked expenses so stale per-payment values don't
            # keep hanging around.
            exp_updates.update({
                "last_payment_date": None,
                "last_payment_amount": None,
                "last_payment_mode": None,
                "last_payment_reference": None,
            })
            if not expense.get("payment_status_locked"):
                # Unlocked expense with no payments left - reset to pending.
                exp_updates.update({
                    "paid_amount": 0,
                    "pending_amount": expense.get("amount", 0),
                    "payment_status": "pending",
                    "payment_date": None,
                    "payment_mode": None,
                    "payment_reference": None,
                    "is_settled": False,
                })
        if exp_updates:
            await db.variable_expenses.update_one(
                {"id": original["expense_id"]}, {"$set": exp_updates}
            )

    return {"id": payment_id, "message": "Payment deleted"}


@router.get("/expenses/variable-payments")
async def list_all_variable_expense_payments(
    from_date: str = None,
    to_date: str = None,
    current_user: dict = Depends(get_current_user),
):
    """Return every variable-expense payment whose PARENT expense sits in the
    given date range. Used by the Excel export so we can build a Payments
    sheet without N+1 round trips.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    expense_query = {}
    if from_date:
        expense_query.setdefault("date", {})["$gte"] = from_date
    if to_date:
        expense_query.setdefault("date", {})["$lte"] = to_date

    expense_ids = [
        e["id"] async for e in db.variable_expenses.find(expense_query, {"id": 1, "_id": 0})
    ]
    if not expense_ids:
        return []

    payments = await db.variable_expense_payments.find(
        {"expense_id": {"$in": expense_ids}}, {"_id": 0}
    ).sort("created_at", -1).to_list(5000)
    return payments


# ============================================================================
# SECTION: FIXED EXPENSES ROUTES (Lines ~3208-3370)
# ============================================================================

@router.get("/expenses/fixed")
async def get_fixed_expenses(
    month: int = None,
    year: int = None,
    from_date: str = None,
    to_date: str = None,
    category: str = None,
    status: str = None,
    current_user: dict = Depends(get_current_user)
):
    """Get fixed expenses with optional filters.
    
    Supports two filter modes:
    1. Month/Year mode: Uses month and year params (legacy)
    2. Date Range mode: Uses from_date and to_date params (new)
    
    If date range params are provided, they take priority over month/year.
    If no filters provided, defaults to current month and year.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    query = {}
    
    # Date range mode takes priority
    if from_date or to_date:
        # Use $or to match records with either:
        # 1. A 'date' field within the range, OR
        # 2. A month/year combination that falls within the range (for records without 'date')
        date_conditions = []
        
        # Condition 1: Records with 'date' field
        date_query = {}
        if from_date:
            date_query["$gte"] = from_date
        if to_date:
            date_query["$lte"] = to_date + "T23:59:59"
        if date_query:
            date_conditions.append({"date": date_query})
        
        # Condition 2: Records with month/year but no date field (or date is null)
        # Parse from_date and to_date to get year/month ranges
        if from_date and to_date:
            try:
                from_year = int(from_date[:4])
                from_month = int(from_date[5:7])
                to_year = int(to_date[:4])
                to_month = int(to_date[5:7])
                
                # Build month/year conditions for records without date field
                month_year_conditions = []
                current_year = from_year
                current_month = from_month
                while (current_year < to_year) or (current_year == to_year and current_month <= to_month):
                    month_year_conditions.append({"month": current_month, "year": current_year})
                    current_month += 1
                    if current_month > 12:
                        current_month = 1
                        current_year += 1
                
                # Only add records without a date field (or null date) that match month/year
                if month_year_conditions:
                    date_conditions.append({
                        "$and": [
                            {"$or": [{"date": {"$exists": False}}, {"date": None}]},
                            {"$or": month_year_conditions}
                        ]
                    })
            except (ValueError, IndexError):
                pass  # If date parsing fails, just use the date field query
        
        if date_conditions:
            query["$or"] = date_conditions
    # Fall back to month/year mode
    elif month is None and year is None:
        # Default to current month/year if no filters provided
        now = datetime.now(timezone.utc)
        query["month"] = now.month
        query["year"] = now.year
    else:
        if month is not None:
            query["month"] = month
        if year is not None:
            query["year"] = year
    
    if category:
        query["category"] = category
    if status:
        query["status"] = status
    
    # Increased limit from 500 to 2000 for filtered queries
    expenses = await db.fixed_expenses.find(query, {"_id": 0}).sort([("date", -1), ("due_date", 1)]).to_list(2000)
    return expenses

@router.post("/expenses/fixed")
async def create_fixed_expense(expense: dict, current_user: dict = Depends(get_current_user)):
    """Create a new fixed expense"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    expense["id"] = str(uuid.uuid4())
    expense["created_at"] = datetime.now(timezone.utc).isoformat()
    expense["created_by"] = current_user["email"]
    # Payment-history flow: new rows opt in to auto-recompute from payment
    # records. Legacy rows are locked via the admin migration.
    expense.setdefault("payment_status_locked", False)
    
    await db.fixed_expenses.insert_one(expense.copy())
    if "_id" in expense:
        del expense["_id"]
    
    return expense

@router.put("/expenses/fixed/{expense_id}")
async def update_fixed_expense(expense_id: str, updates: dict, current_user: dict = Depends(get_current_user)):
    """Update a fixed expense"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    updates["updated_by"] = current_user["email"]
    
    result = await db.fixed_expenses.update_one(
        {"id": expense_id},
        {"$set": updates}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Expense not found")
    
    return {"message": "Expense updated"}

@router.delete("/expenses/fixed/{expense_id}")
async def delete_fixed_expense(expense_id: str, current_user: dict = Depends(get_current_user)):
    """Delete a fixed expense (cascade-deletes its payment history)."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    result = await db.fixed_expenses.delete_one({"id": expense_id})
    
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Expense not found")

    await db.fixed_expense_payments.delete_many({"expense_id": expense_id})
    
    return {"message": "Expense deleted"}


# ============================================================================
# SECTION: FIXED EXPENSE PAYMENTS (mirror of variable payment history)
# ============================================================================
# Same lock-aware recompute pattern as variable_expense_payments. Legacy
# fixed_expenses rows carry `payment_status_locked=True` after the admin
# migration below, so their displayed status is never auto-changed.


def _recompute_fixed_expense_totals_from_payments(payment_records: list, expense: dict) -> dict:
    """Return the fields to $set on a fixed expense based on its payment
    records. For locked expenses only the display-level 'last payment'
    helpers are returned - status / payment_status / paid_amount /
    pending_amount / payment_date / payment_mode / payment_reference stay
    frozen so historical rows keep their displayed state.
    """
    latest = max(payment_records, key=lambda p: p.get("created_at", "")) if payment_records else None

    updates = {}
    is_locked = bool(expense.get("payment_status_locked"))

    if latest:
        if not is_locked:
            updates["payment_date"] = latest.get("payment_date")
            updates["payment_mode"] = latest.get("payment_mode")
            updates["payment_reference"] = latest.get("reference_number")
        updates["last_payment_date"] = latest.get("payment_date")
        updates["last_payment_amount"] = latest.get("amount")
        updates["last_payment_mode"] = latest.get("payment_mode")
        updates["last_payment_reference"] = latest.get("reference_number")

    if is_locked:
        return updates

    total_paid = round(sum(p.get("amount", 0) for p in payment_records), 2)
    amount = expense.get("amount", 0)
    pending = round(amount - total_paid, 2)

    if total_paid >= amount and amount > 0:
        new_status = "paid"
        legacy_status = "Paid"
    elif total_paid > 0:
        new_status = "partially_paid"
        legacy_status = "Partially Paid"
    else:
        new_status = "pending"
        legacy_status = "Pending"

    updates["paid_amount"] = total_paid
    updates["pending_amount"] = pending
    updates["payment_status"] = new_status
    # Keep the legacy capitalised `status` field in sync so existing UI/export
    # consumers that key off `status` continue to work.
    updates["status"] = legacy_status

    paid_by_type = expense.get("paid_by_type", "company")
    if paid_by_type == "company":
        updates["is_settled"] = new_status == "paid"
    return updates


@router.post("/expenses/fixed/lock-legacy-payment-status")
async def lock_legacy_fixed_expense_payment_status(current_user: dict = Depends(get_current_user)):
    """One-shot migration: lock payment_status on every fixed expense that
    doesn't yet have the lock flag. Idempotent.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")

    result = await db.fixed_expenses.update_many(
        {"payment_status_locked": {"$exists": False}},
        {"$set": {"payment_status_locked": True}}
    )
    return {
        "message": f"Locked payment_status on {result.modified_count} legacy fixed expenses",
        "locked_count": result.modified_count
    }


@router.get("/expenses/fixed/{expense_id}/payments")
async def list_fixed_expense_payments(expense_id: str, current_user: dict = Depends(get_current_user)):
    """List all payment events recorded for a fixed expense."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    payments = await db.fixed_expense_payments.find(
        {"expense_id": expense_id}, {"_id": 0}
    ).sort("created_at", -1).to_list(200)
    return payments


@router.post("/expenses/fixed/{expense_id}/payments")
async def create_fixed_expense_payment(
    expense_id: str,
    payment_data: dict,
    current_user: dict = Depends(get_current_user),
):
    """Record a new payment event for a fixed expense."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    expense = await db.fixed_expenses.find_one({"id": expense_id}, {"_id": 0})
    if not expense:
        raise HTTPException(status_code=404, detail="Expense not found")

    try:
        amount = float(payment_data.get("amount", 0))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Amount must be a number")
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Payment amount must be positive")

    payment_mode = payment_data.get("payment_mode", "Cash")
    reference_number = (payment_data.get("reference_number") or "").strip()
    if payment_mode.lower() != "cash" and not reference_number:
        raise HTTPException(
            status_code=400,
            detail="Transaction reference is required for non-cash payments",
        )

    paid_by_type = payment_data.get("paid_by_type", "company")
    paid_by_employee_id = payment_data.get("paid_by_employee_id")
    paid_by = payment_data.get("paid_by", "Company")
    if paid_by_type == "employee" and paid_by_employee_id:
        user = await db.users.find_one({"id": paid_by_employee_id}, {"_id": 0})
        if user:
            paid_by = user.get("name") or user.get("email") or paid_by

    payment_id = str(uuid.uuid4())
    payment_doc = {
        "id": payment_id,
        "expense_id": expense_id,
        "amount": round(amount, 2),
        "payment_date": payment_data.get("payment_date")
            or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "payment_mode": payment_mode,
        "reference_number": reference_number,
        "remarks": payment_data.get("remarks", ""),
        "paid_by_type": paid_by_type,
        "paid_by": paid_by,
        "paid_by_employee_id": paid_by_employee_id,
        "settlement_status": "pending_reimbursement" if paid_by_type == "employee" else "settled",
        "recorded_by": current_user.get("user_id") or current_user.get("email"),
        "recorded_by_name": current_user.get("name") or current_user.get("email"),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": None,
    }
    await db.fixed_expense_payments.insert_one(payment_doc.copy())
    if "_id" in payment_doc:
        del payment_doc["_id"]

    all_payments = await db.fixed_expense_payments.find(
        {"expense_id": expense_id}, {"_id": 0}
    ).to_list(200)
    updates = _recompute_fixed_expense_totals_from_payments(all_payments, expense)
    if updates:
        await db.fixed_expenses.update_one({"id": expense_id}, {"$set": updates})

    return {"id": payment_id, "message": "Payment recorded", "payment": payment_doc}


@router.put("/expenses/fixed-payments/{payment_id}")
async def update_fixed_expense_payment(
    payment_id: str,
    payment_data: dict,
    current_user: dict = Depends(get_current_user),
):
    """Edit an existing fixed expense payment."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    original = await db.fixed_expense_payments.find_one({"id": payment_id}, {"_id": 0})
    if not original:
        raise HTTPException(status_code=404, detail="Payment not found")

    expense = await db.fixed_expenses.find_one({"id": original["expense_id"]}, {"_id": 0})
    if not expense:
        raise HTTPException(status_code=404, detail="Parent expense not found")

    updates: dict = {}
    if "amount" in payment_data:
        try:
            amt = float(payment_data["amount"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Amount must be a number")
        if amt <= 0:
            raise HTTPException(status_code=400, detail="Amount must be positive")
        updates["amount"] = round(amt, 2)

    for field in ("payment_date", "payment_mode", "remarks"):
        if field in payment_data:
            updates[field] = payment_data[field]

    if "reference_number" in payment_data:
        updates["reference_number"] = (payment_data.get("reference_number") or "").strip()

    new_mode = updates.get("payment_mode", original.get("payment_mode", "Cash"))
    new_ref = updates.get("reference_number", original.get("reference_number", "") or "")
    if new_mode.lower() != "cash" and not new_ref:
        raise HTTPException(
            status_code=400,
            detail="Transaction reference is required for non-cash payments",
        )

    updates["updated_at"] = datetime.now(timezone.utc).isoformat()

    await db.fixed_expense_payments.update_one({"id": payment_id}, {"$set": updates})

    all_payments = await db.fixed_expense_payments.find(
        {"expense_id": original["expense_id"]}, {"_id": 0}
    ).to_list(200)
    exp_updates = _recompute_fixed_expense_totals_from_payments(all_payments, expense)
    if exp_updates:
        await db.fixed_expenses.update_one({"id": original["expense_id"]}, {"$set": exp_updates})

    return {"id": payment_id, "message": "Payment updated"}


@router.delete("/expenses/fixed-payments/{payment_id}")
async def delete_fixed_expense_payment(
    payment_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Delete a fixed expense payment and recompute the parent expense."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    original = await db.fixed_expense_payments.find_one({"id": payment_id}, {"_id": 0})
    if not original:
        raise HTTPException(status_code=404, detail="Payment not found")

    expense = await db.fixed_expenses.find_one({"id": original["expense_id"]}, {"_id": 0})

    await db.fixed_expense_payments.delete_one({"id": payment_id})

    if expense:
        all_payments = await db.fixed_expense_payments.find(
            {"expense_id": original["expense_id"]}, {"_id": 0}
        ).to_list(200)
        exp_updates = _recompute_fixed_expense_totals_from_payments(all_payments, expense)
        if not all_payments:
            exp_updates.update({
                "last_payment_date": None,
                "last_payment_amount": None,
                "last_payment_mode": None,
                "last_payment_reference": None,
            })
            if not expense.get("payment_status_locked"):
                exp_updates.update({
                    "paid_amount": 0,
                    "pending_amount": expense.get("amount", 0),
                    "payment_status": "pending",
                    "status": "Pending",
                    "payment_date": None,
                    "payment_mode": None,
                    "payment_reference": None,
                    "is_settled": False,
                })
        if exp_updates:
            await db.fixed_expenses.update_one(
                {"id": original["expense_id"]}, {"$set": exp_updates}
            )

    return {"id": payment_id, "message": "Payment deleted"}


@router.get("/expenses/fixed-payments")
async def list_all_fixed_expense_payments(
    from_date: str = None,
    to_date: str = None,
    current_user: dict = Depends(get_current_user),
):
    """Return every fixed-expense payment whose PARENT expense sits in the
    given date range. Used by the Excel export.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    expense_query = {}
    if from_date:
        expense_query.setdefault("date", {})["$gte"] = from_date
    if to_date:
        expense_query.setdefault("date", {})["$lte"] = to_date

    expense_ids = [
        e["id"] async for e in db.fixed_expenses.find(expense_query, {"id": 1, "_id": 0})
    ]
    if not expense_ids:
        return []

    payments = await db.fixed_expense_payments.find(
        {"expense_id": {"$in": expense_ids}}, {"_id": 0}
    ).sort("created_at", -1).to_list(5000)
    return payments

@router.post("/expenses/fixed/generate-recurring")
async def generate_recurring_expenses(data: dict, current_user: dict = Depends(get_current_user)):
    """Generate recurring expenses for a given month based on:
    1. Previous month's recurring entries
    2. Active recurring expense templates
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    target_month = data.get("month", datetime.now().month)
    target_year = data.get("year", datetime.now().year)
    
    # Calculate previous month (months are 1-12)
    if target_month == 1:
        prev_month = 12
        prev_year = target_year - 1
    else:
        prev_month = target_month - 1
        prev_year = target_year
    
    # Get recurring expenses from previous month
    prev_expenses = await db.fixed_expenses.find({
        "month": prev_month,
        "year": prev_year,
        "is_recurring": True
    }, {"_id": 0}).to_list(100)
    
    # Get active recurring expense templates
    templates = await db.recurring_expense_templates.find({
        "is_active": {"$ne": False}
    }, {"_id": 0}).to_list(500)
    
    # Check which ones already exist for target month
    existing = await db.fixed_expenses.find({
        "month": target_month,
        "year": target_year
    }, {"_id": 0, "category": 1, "description": 1, "template_id": 1}).to_list(500)
    
    existing_keys = set((e.get("category", "") + e.get("description", "")) for e in existing)
    existing_template_ids = set(e.get("template_id") for e in existing if e.get("template_id"))
    
    # Calculate target date for the expense record
    target_date = f"{target_year}-{str(target_month).zfill(2)}-01"
    
    created_count = 0
    from_templates = 0
    from_prev_month = 0
    
    # 1. Generate from templates first
    for tmpl in templates:
        if tmpl.get("id") in existing_template_ids:
            continue  # Already generated from this template
        
        key = tmpl.get("category", "") + tmpl.get("description", "")
        if key in existing_keys:
            continue  # Similar expense already exists
        
        new_expense = {
            "id": str(uuid.uuid4()),
            "template_id": tmpl.get("id"),  # Link back to template
            "date": target_date,
            "month": target_month,
            "year": target_year,
            "category": tmpl.get("category"),
            "description": tmpl.get("description"),
            "amount": tmpl.get("amount"),
            "due_date": tmpl.get("due_date", 1),
            "vendor": tmpl.get("vendor", ""),
            "invoice_number": tmpl.get("invoice_number", ""),
            "linked_employee_id": tmpl.get("linked_employee_id"),
            "linked_employee_name": tmpl.get("linked_employee_name", ""),
            "expense_type": tmpl.get("expense_type", "general"),
            "is_recurring": True,
            "status": "Pending",
            "paid_by": "Company",
            "paid_by_type": "company",
            "is_settled": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_by": current_user["email"],
            "generated_from": "template"
        }
        await db.fixed_expenses.insert_one(new_expense.copy())
        existing_keys.add(key)
        created_count += 1
        from_templates += 1
    
    # 2. Generate from previous month's recurring entries
    for exp in prev_expenses:
        key = exp.get("category", "") + exp.get("description", "")
        if key not in existing_keys:
            new_expense = {
                "id": str(uuid.uuid4()),
                "date": target_date,
                "month": target_month,
                "year": target_year,
                "category": exp.get("category"),
                "description": exp.get("description"),
                "amount": exp.get("amount"),
                "due_date": exp.get("due_date"),
                "vendor": exp.get("vendor", ""),
                "invoice_number": exp.get("invoice_number", ""),
                "is_recurring": True,
                "status": "Pending",
                "paid_by": "Company",
                "paid_by_type": "company",
                "is_settled": False,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "created_by": current_user["email"],
                "generated_from": "previous_month"
            }
            await db.fixed_expenses.insert_one(new_expense.copy())
            existing_keys.add(key)
            created_count += 1
            from_prev_month += 1
    
    return {
        "message": f"Generated {created_count} recurring entries ({from_templates} from templates, {from_prev_month} from previous month)",
        "count": created_count,
        "from_templates": from_templates,
        "from_prev_month": from_prev_month
    }

@router.post("/expenses/fixed/bulk-settle")
async def bulk_settle_fixed_expenses(data: dict, current_user: dict = Depends(get_current_user)):
    """Bulk settle employee expenses"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    expense_ids = data.get("expense_ids", [])
    settlement_date = data.get("settlement_date", datetime.now(timezone.utc).strftime('%Y-%m-%d'))
    settlement_remarks = data.get("settlement_remarks", "")
    
    result = await db.fixed_expenses.update_many(
        {"id": {"$in": expense_ids}},
        {"$set": {
            "is_settled": True,
            "settlement_date": settlement_date,
            "settlement_remarks": settlement_remarks,
            "settled_by": current_user["email"],
            "settled_at": datetime.now(timezone.utc).isoformat()
        }}
    )
    
    return {"message": f"Settled {result.modified_count} expenses", "count": result.modified_count}

# ============================================================================
# SECTION: CORPORATE EMPLOYEES (For recurring expense templates)
# ============================================================================

@router.get("/corporate-employees")
async def get_corporate_employees(current_user: dict = Depends(get_current_user)):
    """Get all corporate employees for expense management"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    employees = await db.corporate_employees.find({"is_active": {"$ne": False}}, {"_id": 0}).sort("name", 1).to_list(500)
    return employees

@router.post("/corporate-employees")
async def create_corporate_employee(data: dict, current_user: dict = Depends(get_current_user)):
    """Create a corporate employee for expense tracking"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can manage corporate employees")
    
    if not data.get("name"):
        raise HTTPException(status_code=400, detail="Employee name is required")
    
    employee = {
        "id": str(uuid.uuid4()),
        "name": data.get("name"),
        "role": data.get("role", ""),
        "department": data.get("department", ""),
        "monthly_allowances": data.get("monthly_allowances", []),  # [{type: "Travel", amount: 5000}, ...]
        "notes": data.get("notes", ""),
        "is_active": True,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "created_by": current_user["email"]
    }
    
    await db.corporate_employees.insert_one(employee.copy())
    if "_id" in employee:
        del employee["_id"]
    
    return employee

@router.put("/corporate-employees/{employee_id}")
async def update_corporate_employee(employee_id: str, data: dict, current_user: dict = Depends(get_current_user)):
    """Update a corporate employee"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can manage corporate employees")
    
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    data["updated_by"] = current_user["email"]
    
    # Remove id from update data if present
    if "id" in data:
        del data["id"]
    
    result = await db.corporate_employees.update_one(
        {"id": employee_id},
        {"$set": data}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Employee not found")
    
    return {"message": "Employee updated"}

@router.delete("/corporate-employees/{employee_id}")
async def delete_corporate_employee(employee_id: str, current_user: dict = Depends(get_current_user)):
    """Soft-delete a corporate employee"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can manage corporate employees")
    
    result = await db.corporate_employees.update_one(
        {"id": employee_id},
        {"$set": {"is_active": False, "deleted_at": datetime.now(timezone.utc).isoformat()}}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Employee not found")
    
    return {"message": "Employee deactivated"}

# ============================================================================
# SECTION: RECURRING EXPENSE TEMPLATES (For auto-generating fixed expenses)
# ============================================================================

@router.get("/recurring-expense-templates")
async def get_recurring_expense_templates(current_user: dict = Depends(get_current_user)):
    """Get all recurring expense templates"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    templates = await db.recurring_expense_templates.find({"is_active": {"$ne": False}}, {"_id": 0}).sort("category", 1).to_list(500)
    return templates

@router.post("/recurring-expense-templates")
async def create_recurring_expense_template(data: dict, current_user: dict = Depends(get_current_user)):
    """Create a recurring expense template"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can manage templates")
    
    if not data.get("category") or not data.get("amount"):
        raise HTTPException(status_code=400, detail="Category and amount are required")
    
    template = {
        "id": str(uuid.uuid4()),
        "category": data.get("category"),
        "description": data.get("description", ""),
        "amount": float(data.get("amount", 0)),
        "due_date": int(data.get("due_date", 1)),  # Day of month (1-31)
        "vendor": data.get("vendor", ""),
        "invoice_number": data.get("invoice_number", ""),
        "linked_employee_id": data.get("linked_employee_id"),  # For allowances tied to employees
        "linked_employee_name": data.get("linked_employee_name", ""),
        "expense_type": data.get("expense_type", "general"),  # 'general', 'allowance', 'asset_emi', 'subscription'
        "notes": data.get("notes", ""),
        "is_active": True,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "created_by": current_user["email"]
    }
    
    await db.recurring_expense_templates.insert_one(template.copy())
    if "_id" in template:
        del template["_id"]
    
    return template

@router.put("/recurring-expense-templates/{template_id}")
async def update_recurring_expense_template(template_id: str, data: dict, current_user: dict = Depends(get_current_user)):
    """Update a recurring expense template"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can manage templates")
    
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    data["updated_by"] = current_user["email"]
    
    if "id" in data:
        del data["id"]
    
    result = await db.recurring_expense_templates.update_one(
        {"id": template_id},
        {"$set": data}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Template not found")
    
    return {"message": "Template updated"}

@router.delete("/recurring-expense-templates/{template_id}")
async def delete_recurring_expense_template(template_id: str, current_user: dict = Depends(get_current_user)):
    """Soft-delete a recurring expense template"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can manage templates")
    
    result = await db.recurring_expense_templates.update_one(
        {"id": template_id},
        {"$set": {"is_active": False, "deleted_at": datetime.now(timezone.utc).isoformat()}}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Template not found")
    
    return {"message": "Template deactivated"}

# ==================== VARIABLE EXPENSE BY RETAILER BREAKDOWN ====================

@router.get("/expenses/variable/by-retailer/{retailer_id}")
async def get_variable_expenses_by_retailer(
    retailer_id: str,
    from_date: str = None,
    to_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get variable expense breakdown for a specific retailer.
    Returns VE shares based on split_type: all_equal, selected, proportional.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    query = {"vertical": "retail"}
    if from_date:
        query["date"] = {"$gte": from_date}
    if to_date:
        if "date" in query:
            query["date"]["$lte"] = to_date + "T23:59:59"
        else:
            query["date"] = {"$lte": to_date + "T23:59:59"}
    
    expenses = await db.variable_expenses.find(query, {"_id": 0}).sort("date", -1).to_list(1000)
    
    # Fetch all retailers for "all_equal" split type
    all_retailers = await db.users.find({"role": "retailer"}, {"_id": 0}).to_list(500)
    
    # Fetch first dispatch date for each retailer using aggregation (more efficient)
    first_dispatch_pipeline = [
        {"$group": {
            "_id": "$retailer_id",
            "first_dispatch_date": {"$min": "$date"}
        }}
    ]
    first_dispatch_results = await db.retailer_dispatches.aggregate(first_dispatch_pipeline).to_list(500)
    retailer_first_dispatch = {
        r["_id"]: str(r["first_dispatch_date"])[:10] if r.get("first_dispatch_date") else None
        for r in first_dispatch_results
    }
    
    # Enrich retailers with first_dispatch_date
    for r in all_retailers:
        rid = r.get("id")
        if rid and rid in retailer_first_dispatch:
            r["first_dispatch_date"] = retailer_first_dispatch[rid]
    
    # Note: get_active_retailers_on_date is imported from utils.retailers
    
    # Build retailer shares
    retailer_shares = []
    total_share = 0
    
    for exp in expenses:
        exp_date = exp.get("date", "")[:10]
        amount = exp.get("amount", 0) or 0
        split_type = exp.get("split_type", "proportional")
        selected_retailer_ids = exp.get("retailer_ids", []) or []
        
        share = 0
        included = False
        retailers_count = 0
        
        # First check: Is the retailer active on the expense date?
        active_ids = get_active_retailers_on_date(all_retailers, exp_date)
        retailer_was_active = retailer_id in active_ids
        
        if split_type == "selected":
            # Only selected retailers - but also must be active on that date
            if retailer_id in selected_retailer_ids and retailer_was_active:
                # Filter selected_retailer_ids to only those active on that date
                active_selected = [rid for rid in selected_retailer_ids if rid in active_ids]
                if active_selected:
                    share = round(amount / len(active_selected), 2)
                    included = True
                    retailers_count = len(active_selected)
        elif split_type == "all_equal":
            # All active retailers on expense date
            if retailer_was_active:
                share = round(amount / len(active_ids), 2) if active_ids else 0
                included = True
                retailers_count = len(active_ids)
        else:
            # proportional - this retailer's share depends on sales proportion
            # BUT only include if retailer was active on the expense date
            if retailer_was_active:
                included = True
                share = 0  # Will be calculated based on sales proportion
                retailers_count = -1  # Indicates proportional
        
        if included:
            total_share += share
            retailer_shares.append({
                "expense_id": exp.get("id"),
                "date": exp_date,
                "category": exp.get("category", "Other"),
                "description": exp.get("description", ""),
                "original_amount": amount,
                "split_type": split_type,
                "retailers_included": retailers_count,
                "retailer_share": round(share, 2),
                "paid_to": exp.get("paid_to", "")
            })
    
    return {
        "retailer_id": retailer_id,
        "total_share": round(total_share, 2),
        "expenses": retailer_shares
    }


# ==================== RETAILER PORTAL APIs ====================


# ==================== VENDOR MANAGEMENT ====================

@router.get("/vendors")
async def get_vendors(current_user: dict = Depends(get_current_user)):
    """Get all vendors"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    vendors = await db.vendors.find({}, {"_id": 0}).sort("name", 1).to_list(500)
    return vendors

@router.post("/vendors")
async def create_vendor(vendor: dict, current_user: dict = Depends(get_current_user)):
    """Create a new vendor"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Validate required fields
    if not vendor.get("name"):
        raise HTTPException(status_code=400, detail="Vendor name is required")
    
    # Check for duplicate name (case-insensitive)
    existing = await db.vendors.find_one({"name": {"$regex": f"^{vendor.get('name')}$", "$options": "i"}})
    if existing:
        raise HTTPException(status_code=400, detail="Vendor with this name already exists")
    
    vendor["id"] = str(uuid.uuid4())
    vendor["created_at"] = datetime.now(timezone.utc).isoformat()
    vendor["created_by"] = current_user["email"]
    vendor["is_active"] = True
    
    await db.vendors.insert_one(vendor.copy())
    if "_id" in vendor:
        del vendor["_id"]
    
    return vendor

@router.put("/vendors/{vendor_id}")
async def update_vendor(vendor_id: str, updates: dict, current_user: dict = Depends(get_current_user)):
    """Update a vendor"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Check for duplicate name if name is being updated
    if updates.get("name"):
        existing = await db.vendors.find_one({
            "name": {"$regex": f"^{updates.get('name')}$", "$options": "i"},
            "id": {"$ne": vendor_id}
        })
        if existing:
            raise HTTPException(status_code=400, detail="Vendor with this name already exists")
    
    updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    updates["updated_by"] = current_user["email"]
    
    result = await db.vendors.update_one(
        {"id": vendor_id},
        {"$set": updates}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Vendor not found")
    
    return {"message": "Vendor updated"}

@router.delete("/vendors/{vendor_id}")
async def delete_vendor(vendor_id: str, current_user: dict = Depends(get_current_user)):
    """Delete a vendor"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Check if vendor is used in any expenses
    expense_with_vendor = await db.variable_expenses.find_one({"vendor_id": vendor_id})
    if expense_with_vendor:
        # Soft delete - mark as inactive
        result = await db.vendors.update_one(
            {"id": vendor_id},
            {"$set": {"is_active": False, "updated_at": datetime.now(timezone.utc).isoformat()}}
        )
        if result.matched_count == 0:
            raise HTTPException(status_code=404, detail="Vendor not found")
        return {"message": "Vendor deactivated (has associated expenses)"}
    
    result = await db.vendors.delete_one({"id": vendor_id})
    
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Vendor not found")
    
    return {"message": "Vendor deleted"}

@router.post("/vendors/migrate-from-expenses")
async def migrate_vendors_from_expenses(current_user: dict = Depends(get_current_user)):
    """One-time migration to create vendors from existing expense paid_to values"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    
    # Get all unique paid_to values from variable_expenses
    pipeline = [
        {"$match": {"paid_to": {"$exists": True, "$nin": [None, ""]}}},
        {"$group": {"_id": "$paid_to"}},
        {"$sort": {"_id": 1}}
    ]
    paid_to_values = await db.variable_expenses.aggregate(pipeline).to_list(1000)
    
    created_count = 0
    for item in paid_to_values:
        vendor_name = item["_id"]
        if not vendor_name or not vendor_name.strip():
            continue
        
        # Check if vendor already exists
        existing = await db.vendors.find_one({"name": {"$regex": f"^{vendor_name}$", "$options": "i"}})
        if not existing:
            new_vendor = {
                "id": str(uuid.uuid4()),
                "name": vendor_name.strip(),
                "created_at": datetime.now(timezone.utc).isoformat(),
                "created_by": current_user["email"],
                "is_active": True,
                "migrated": True
            }
            await db.vendors.insert_one(new_vendor)
            created_count += 1
    
    return {"message": f"Created {created_count} vendors from existing expenses"}

