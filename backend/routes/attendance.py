"""
Attendance Management Routes
============================
Handles daily attendance tracking for fixed employees:
- Mark attendance (present/absent)
- Track working hours, retail hours, QC hours
- Overtime tracking
- Paid leave management
- Copy attendance to multiple dates
"""

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from datetime import datetime, timezone, date, timedelta
from typing import Optional, List
import uuid

from dependencies import get_current_user, get_db

router = APIRouter(prefix="/api", tags=["Attendance"])


# --- Pydantic Models ---

class AttendanceRecord(BaseModel):
    employee_id: str
    date: str  # YYYY-MM-DD
    status: str = "absent"  # present, absent, half_day, paid_leave
    # working_hours: None means "not supplied" and defaults to 9 when status is
    # present. An explicit 0 for a Present employee is invalid - saving is blocked.
    working_hours: Optional[float] = None
    retail_hours: float = 0
    qc_hours: float = 0
    ot_total: float = 0
    retail_ot: float = 0
    qc_ot: float = 0
    paid_leave: bool = False


class BulkAttendanceUpdate(BaseModel):
    date: str
    records: List[AttendanceRecord]


class CopyAttendanceRequest(BaseModel):
    source_date: str
    target_dates: List[str]


# --- Routes ---

@router.get("/attendance/{date_str}")
async def get_attendance(
    date_str: str,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Get attendance records for a specific date with all employees"""
    try:
        # Get all active fixed employees
        employees = await db.fixed_employees.find(
            {"status": {"$ne": "deleted"}},
            {"_id": 0}
        ).sort("name", 1).to_list(500)
        
        # Get existing attendance records for the date
        existing_records = await db.attendance.find(
            {"date": date_str},
            {"_id": 0}
        ).to_list(500)
        
        # Create a map of employee_id to attendance record
        attendance_map = {r["employee_id"]: r for r in existing_records}
        
        # Build response with all employees
        result = []
        for emp in employees:
            emp_id = emp.get("id") or emp.get("employee_id")
            if emp_id in attendance_map:
                record = attendance_map[emp_id]
            else:
                # Default attendance record (absent)
                record = {
                    "employee_id": emp_id,
                    "employee_name": emp.get("name"),
                    "date": date_str,
                    "status": "absent",
                    "working_hours": 0,
                    "retail_hours": 0,
                    "qc_hours": 0,
                    "ot_total": 0,
                    "retail_ot": 0,
                    "qc_ot": 0,
                    "paid_leave": False
                }
            
            # Add employee details
            record["employee_name"] = emp.get("name")
            record["department"] = emp.get("department")
            record["vertical"] = emp.get("vertical")
            result.append(record)
        
        # Calculate summary
        summary = {
            "total_employees": len(employees),
            "present": sum(1 for r in result if r.get("status") == "present"),
            "absent": sum(1 for r in result if r.get("status") == "absent"),
            "half_day": sum(1 for r in result if r.get("status") == "half_day"),
            "paid_leave": sum(1 for r in result if r.get("paid_leave")),
            "total_working_hours": sum(r.get("working_hours", 0) for r in result),
            "total_retail_hours": sum(r.get("retail_hours", 0) for r in result),
            "total_qc_hours": sum(r.get("qc_hours", 0) for r in result),
            "total_ot": sum(r.get("ot_total", 0) for r in result),
            "total_retail_ot": sum(r.get("retail_ot", 0) for r in result),
            "total_qc_ot": sum(r.get("qc_ot", 0) for r in result)
        }
        
        return {
            "date": date_str,
            "records": result,
            "summary": summary
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/attendance/save")
async def save_attendance(
    data: BulkAttendanceUpdate,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Save attendance records for a date (bulk upsert)

    Validation: a record marked ``status=='present'`` must have working_hours > 0.
    - blank / null -> defaults to 9
    - explicit 0  -> HTTP 400 so the user has to correct the row or change status
    """
    try:
        # Pre-validate the whole batch before writing anything so a single bad
        # row doesn't leave the batch half saved.
        invalid = []
        for record in data.records:
            if record.status == "present":
                if record.working_hours is None:
                    continue  # will be coerced to 9 below
                if float(record.working_hours) <= 0:
                    invalid.append(record.employee_id)
        if invalid:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Present employees must have working hours > 0. "
                    "Set hours to a value greater than 0 (blank defaults to 9) or change status. "
                    f"Invalid employees: {', '.join(invalid)}"
                ),
            )

        now = datetime.now(timezone.utc).isoformat()
        saved_count = 0

        for record in data.records:
            # Default blank working_hours to 9 only for Present rows; keep 0
            # for Absent/paid-leave rows.
            if record.status == "present":
                working_hours = 9.0 if record.working_hours is None else float(record.working_hours)
            else:
                working_hours = float(record.working_hours or 0)

            attendance_data = {
                "employee_id": record.employee_id,
                "date": data.date,
                "status": record.status,
                "working_hours": working_hours,
                "retail_hours": record.retail_hours,
                "qc_hours": record.qc_hours,
                "ot_total": record.ot_total,
                "retail_ot": record.retail_ot,
                "qc_ot": record.qc_ot,
                "paid_leave": record.paid_leave,
                "updated_at": now,
                "updated_by": current_user.get("id")
            }
            
            # Upsert - update if exists, insert if not
            result = await db.attendance.update_one(
                {"employee_id": record.employee_id, "date": data.date},
                {
                    "$set": attendance_data,
                    "$setOnInsert": {
                        "id": str(uuid.uuid4()),
                        "created_at": now
                    }
                },
                upsert=True
            )
            saved_count += 1
        
        return {
            "success": True,
            "message": f"Saved {saved_count} attendance records for {data.date}",
            "saved_count": saved_count
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/attendance/mark-all")
async def mark_all_attendance(
    date_str: str,
    status: str,  # present or absent
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Mark all employees as present or absent for a date"""
    try:
        if status not in ["present", "absent"]:
            raise HTTPException(status_code=400, detail="Status must be 'present' or 'absent'")
        
        # Get all active employees with their vertical info
        employees = await db.fixed_employees.find(
            {"status": {"$ne": "deleted"}},
            {"_id": 0, "id": 1, "vertical": 1}
        ).to_list(500)
        
        now = datetime.now(timezone.utc).isoformat()
        updated_count = 0
        
        for emp in employees:
            emp_id = emp.get("id")
            if not emp_id:
                continue
            
            vertical = emp.get("vertical", "Central")
            
            if status == "present":
                # Default 9 hours, allocated based on vertical
                working_hours = 9
                if vertical == "Retail":
                    retail_hours = 9
                    qc_hours = 0
                elif vertical == "QC":
                    retail_hours = 0
                    qc_hours = 9
                else:
                    # Central - split equally
                    retail_hours = 4.5
                    qc_hours = 4.5
            else:
                working_hours = 0
                retail_hours = 0
                qc_hours = 0
            
            await db.attendance.update_one(
                {"employee_id": emp_id, "date": date_str},
                {
                    "$set": {
                        "status": status,
                        "working_hours": working_hours,
                        "retail_hours": retail_hours,
                        "qc_hours": qc_hours,
                        "updated_at": now,
                        "updated_by": current_user.get("id")
                    },
                    "$setOnInsert": {
                        "id": str(uuid.uuid4()),
                        "employee_id": emp_id,
                        "date": date_str,
                        "ot_total": 0,
                        "retail_ot": 0,
                        "qc_ot": 0,
                        "paid_leave": False,
                        "created_at": now
                    }
                },
                upsert=True
            )
            updated_count += 1
        
        return {
            "success": True,
            "message": f"Marked {updated_count} employees as {status}",
            "updated_count": updated_count
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/attendance/copy")
async def copy_attendance(
    data: CopyAttendanceRequest,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Copy attendance from one date to multiple target dates"""
    try:
        # Get source attendance records
        source_records = await db.attendance.find(
            {"date": data.source_date},
            {"_id": 0}
        ).to_list(500)
        
        if not source_records:
            raise HTTPException(status_code=404, detail=f"No attendance records found for {data.source_date}")
        
        now = datetime.now(timezone.utc).isoformat()
        copied_count = 0
        
        for target_date in data.target_dates:
            for record in source_records:
                new_record = {
                    "id": str(uuid.uuid4()),
                    "employee_id": record["employee_id"],
                    "date": target_date,
                    "status": record.get("status", "absent"),
                    "working_hours": record.get("working_hours", 0),
                    "retail_hours": record.get("retail_hours", 0),
                    "qc_hours": record.get("qc_hours", 0),
                    "ot_total": record.get("ot_total", 0),
                    "retail_ot": record.get("retail_ot", 0),
                    "qc_ot": record.get("qc_ot", 0),
                    "paid_leave": record.get("paid_leave", False),
                    "created_at": now,
                    "updated_at": now,
                    "copied_from": data.source_date,
                    "updated_by": current_user.get("id")
                }
                
                # Upsert
                await db.attendance.update_one(
                    {"employee_id": record["employee_id"], "date": target_date},
                    {"$set": new_record},
                    upsert=True
                )
                copied_count += 1
        
        return {
            "success": True,
            "message": f"Copied attendance to {len(data.target_dates)} dates ({copied_count} records)",
            "copied_count": copied_count
        }
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/attendance/summary/{year}/{month}")
async def get_monthly_summary(
    year: int,
    month: int,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Get monthly attendance summary for all employees"""
    try:
        # Build date range
        start_date = f"{year}-{month:02d}-01"
        if month == 12:
            end_date = f"{year + 1}-01-01"
        else:
            end_date = f"{year}-{month + 1:02d}-01"
        
        # Aggregate attendance by employee
        pipeline = [
            {
                "$match": {
                    "date": {"$gte": start_date, "$lt": end_date}
                }
            },
            {
                "$group": {
                    "_id": "$employee_id",
                    "present_days": {"$sum": {"$cond": [{"$eq": ["$status", "present"]}, 1, 0]}},
                    "absent_days": {"$sum": {"$cond": [{"$eq": ["$status", "absent"]}, 1, 0]}},
                    "half_days": {"$sum": {"$cond": [{"$eq": ["$status", "half_day"]}, 1, 0]}},
                    "paid_leave_days": {"$sum": {"$cond": ["$paid_leave", 1, 0]}},
                    "total_working_hours": {"$sum": "$working_hours"},
                    "total_retail_hours": {"$sum": "$retail_hours"},
                    "total_qc_hours": {"$sum": "$qc_hours"},
                    "total_ot": {"$sum": "$ot_total"}
                }
            }
        ]
        
        results = await db.attendance.aggregate(pipeline).to_list(500)
        
        # Get employee details
        employees = await db.fixed_employees.find(
            {"status": {"$ne": "deleted"}},
            {"_id": 0}
        ).to_list(500)
        
        emp_map = {emp.get("id"): emp for emp in employees}
        
        summary = []
        for r in results:
            emp = emp_map.get(r["_id"], {})
            summary.append({
                "employee_id": r["_id"],
                "employee_name": emp.get("name", "Unknown"),
                "department": emp.get("department"),
                "present_days": r["present_days"],
                "absent_days": r["absent_days"],
                "half_days": r["half_days"],
                "paid_leave_days": r["paid_leave_days"],
                "total_working_hours": r["total_working_hours"],
                "total_retail_hours": r["total_retail_hours"],
                "total_qc_hours": r["total_qc_hours"],
                "total_ot": r["total_ot"]
            })
        
        return {
            "year": year,
            "month": month,
            "summary": summary
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/payroll/calculate")
async def calculate_payroll(
    date_from: str,
    date_to: str,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Calculate payroll for a date range based on attendance and CTC.

    Rules:
    - date_from and date_to must be in the same calendar month.
    - Only count days inside [max(doj, date_from), min(lwd or ∞, date_to)].
    - For "missing days" (days with no attendance record), additionally cap the
      upper bound at yesterday — today and future dates are never counted missing.
    - A day with status='absent' AND paid_leave=true is paid and not deducted.
    - Missing days (no record) are treated as unpaid absent and deducted at the
      daily rate.
    - Saved attendance records are never modified.
    """
    try:
        import calendar

        # Parse dates
        try:
            d1 = datetime.strptime(date_from, "%Y-%m-%d").date()
            d2 = datetime.strptime(date_to, "%Y-%m-%d").date()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")

        if d1 > d2:
            raise HTTPException(status_code=400, detail="date_from must be on or before date_to")

        # Validate: both dates must fall in the same calendar month
        if d1.year != d2.year or d1.month != d2.month:
            raise HTTPException(status_code=400, detail="Payroll range must be within one calendar month")

        today = datetime.now(timezone.utc).date()
        yesterday = today - timedelta(days=1)

        # Get all active fixed employees
        employees = await db.fixed_employees.find(
            {"status": {"$ne": "deleted"}},
            {"_id": 0}
        ).to_list(500)

        # Fetch all raw attendance records for the range in one query — we filter
        # per-employee by DOJ/LWD in Python so that records outside an employee's
        # employment window are ignored.
        raw_records = await db.attendance.find(
            {"date": {"$gte": date_from, "$lte": date_to}},
            {"_id": 0}
        ).to_list(100000)

        records_by_emp = {}
        for rec in raw_records:
            records_by_emp.setdefault(rec.get("employee_id"), []).append(rec)

        # Get payments for employees in date range (period-based)
        payments_pipeline = [
            {
                "$match": {
                    "period_from": date_from,
                    "period_to": date_to,
                    "payment_type": "salary"
                }
            },
            {
                "$group": {
                    "_id": "$employee_id",
                    "total_paid": {"$sum": "$amount"}
                }
            }
        ]
        payment_results = await db.employee_payments.aggregate(payments_pipeline).to_list(500)
        payment_map = {r["_id"]: r.get("total_paid", 0) for r in payment_results}

        # Calculate days in the month for salary / daily rate calculation
        days_in_month = calendar.monthrange(d1.year, d1.month)[1]

        # Get incentives summary for the date range
        incentives_pipeline = [
            {"$match": {"date": {"$gte": date_from, "$lte": date_to}}},
            {
                "$group": {
                    "_id": "$employee_id",
                    "total_incentives": {
                        "$sum": {"$cond": [{"$eq": ["$type", "incentive"]}, "$amount", 0]}
                    },
                    "total_allowances": {
                        "$sum": {"$cond": [{"$eq": ["$type", "allowance"]}, "$amount", 0]}
                    }
                }
            }
        ]
        incentives_result = await db.employee_incentives.aggregate(incentives_pipeline).to_list(500)
        incentives_map = {item["_id"]: item for item in incentives_result}

        # Build payroll breakdown
        payroll_breakdown = []
        summary = {
            "total_payroll": 0,
            "total_paid": 0,
            "net_payable": 0,
            "employee_count": 0,
            "total_paid_leaves": 0,
            "total_days_missing": 0,
            "total_man_days": 0,
            "total_ot_hours": 0,
            "total_incentives": 0,
            "total_allowances": 0,
        }

        def _parse_date(s):
            if not s:
                return None
            try:
                return datetime.strptime(s, "%Y-%m-%d").date()
            except Exception:
                return None

        for emp in employees:
            emp_id = emp.get("id")
            emp_name = emp.get("name", "Unknown")
            ctc = emp.get("ctc", 0) or 0

            # Monthly / daily salary
            monthly_salary = ctc / 12 if ctc > 0 else 0
            daily_rate = monthly_salary / days_in_month if days_in_month > 0 else 0

            # Employment window
            emp_doj = _parse_date(emp.get("doj"))
            emp_lwd = _parse_date(emp.get("lwd"))

            # If the employee's Last Working Day is strictly before this
            # payroll month's start, drop them entirely so they do not
            # show up in next month's (or any later month's) payroll
            # list (user ask, Dec 2026). LWDs inside the queried month
            # still appear with pro-rated days via the agg_end cap below.
            if emp_lwd is not None and emp_lwd < d1:
                continue

            # Effective record window for aggregation: [max(d1, doj), min(d2, lwd)]
            agg_start = d1 if emp_doj is None else max(d1, emp_doj)
            agg_end = d2 if emp_lwd is None else min(d2, emp_lwd)

            # Effective window for counting missing days: additionally cap at yesterday
            miss_end = min(agg_end, yesterday)
            miss_start = agg_start

            # Filter records to employment window — ignore anything outside
            emp_records = []
            for r in records_by_emp.get(emp_id, []):
                rec_date = _parse_date(r.get("date"))
                if rec_date is None:
                    continue
                if rec_date < agg_start or rec_date > agg_end:
                    continue
                emp_records.append((rec_date, r))

            # Aggregate attendance from filtered records
            days_present = 0
            half_days = 0
            days_absent_total = 0  # all status='absent'
            days_absent_unpaid = 0  # status='absent' AND NOT paid_leave
            paid_leave_days = 0  # status='absent' AND paid_leave=true
            total_ot = 0.0
            recorded_dates_in_miss_window = set()

            for rec_date, r in emp_records:
                status = r.get("status", "absent")
                paid_leave = bool(r.get("paid_leave", False))

                if status == "present":
                    days_present += 1
                elif status == "half_day":
                    half_days += 1
                elif status == "absent":
                    days_absent_total += 1
                    if paid_leave:
                        paid_leave_days += 1
                    else:
                        days_absent_unpaid += 1

                total_ot += float(r.get("ot_total", 0) or 0)

                if miss_start <= rec_date <= miss_end:
                    recorded_dates_in_miss_window.add(rec_date)

            # Days missing = days in [miss_start, miss_end] with no stored record
            days_missing = 0
            if miss_start <= miss_end:
                total_days_in_miss_window = (miss_end - miss_start).days + 1
                days_missing = max(0, total_days_in_miss_window - len(recorded_dates_in_miss_window))

            # Deduction: unpaid absent + missing + half_days*0.5
            unpaid_absent_days = days_absent_unpaid + days_missing + (half_days * 0.5)
            absence_deduction = daily_rate * unpaid_absent_days

            # Base salary after deductions
            regular_salary = max(0, monthly_salary - absence_deduction)

            # OT
            ot_rate = daily_rate / 8  # Hourly OT rate
            ot_amount = total_ot * ot_rate

            # Incentives / allowances
            emp_incentives = incentives_map.get(emp_id, {})
            incentive_amount = emp_incentives.get("total_incentives", 0) or 0
            allowance_amount = emp_incentives.get("total_allowances", 0) or 0

            total_amount = regular_salary + ot_amount + incentive_amount + allowance_amount

            payable_days = days_present + paid_leave_days + (half_days * 0.5)

            total_paid = payment_map.get(emp_id, 0)
            net_payable = total_amount - total_paid

            payroll_breakdown.append({
                "employee_id": emp_id,
                "employee_name": emp_name,
                "department": emp.get("department"),
                "vertical": emp.get("vertical"),
                "bank_account": emp.get("bank_account_number", ""),
                "bank_name": emp.get("bank_name", ""),
                "ifsc": emp.get("ifsc_code", ""),
                "aadhar_number": emp.get("aadhar_number", ""),
                "doj": emp.get("doj", ""),
                "lwd": emp.get("lwd", ""),
                "ctc": ctc,
                "monthly_salary": round(monthly_salary, 2),
                "daily_rate": round(daily_rate, 2),
                "days_in_month": days_in_month,
                "days_present": days_present,
                "days_absent": days_absent_total,
                "half_days": half_days,
                "paid_leave_days": paid_leave_days,
                "days_missing": days_missing,
                "unpaid_absent_days": round(unpaid_absent_days, 1),
                "absence_deduction": round(absence_deduction, 2),
                "payable_days": payable_days,
                "ot_hours": total_ot,
                "regular_salary": round(regular_salary, 2),
                "ot_amount": round(ot_amount, 2),
                "incentive_amount": round(incentive_amount, 2),
                "allowance_amount": round(allowance_amount, 2),
                "total_amount": round(total_amount, 2),
                "total_paid": round(total_paid, 2),
                "net_payable": round(net_payable, 2),
            })

            summary["total_payroll"] += total_amount
            summary["total_paid"] += total_paid
            summary["total_paid_leaves"] += paid_leave_days
            summary["total_days_missing"] += days_missing
            summary["total_man_days"] += payable_days
            summary["total_ot_hours"] += total_ot
            summary["total_incentives"] += incentive_amount
            summary["total_allowances"] += allowance_amount
            summary["employee_count"] += 1

        summary["net_payable"] = summary["total_payroll"] - summary["total_paid"]

        for key in ["total_payroll", "total_paid", "net_payable", "total_incentives", "total_allowances"]:
            summary[key] = round(summary[key], 2)

        return {
            "date_from": date_from,
            "date_to": date_to,
            "summary": summary,
            "breakdown": payroll_breakdown
        }

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/employee-payments")
async def record_employee_payment(
    data: dict,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Record a salary payment for an employee"""
    try:
        now = datetime.now(timezone.utc).isoformat()
        
        payment_data = {
            "id": str(uuid.uuid4()),
            "employee_id": data.get("employee_id"),
            "amount": float(data.get("amount", 0)),
            "payment_date": data.get("payment_date", now.split("T")[0]),
            "payment_type": data.get("payment_type", "salary"),
            "payment_mode": data.get("payment_mode", "bank_transfer"),
            "reference": data.get("reference", ""),
            "notes": data.get("notes", ""),
            "period_from": data.get("period_from"),
            "period_to": data.get("period_to"),
            "created_at": now,
            "created_by": current_user.get("id")
        }
        
        await db.employee_payments.insert_one(payment_data)
        payment_data.pop("_id", None)
        
        return payment_data
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/employee-payments/{employee_id}")
async def get_employee_payments(
    employee_id: str,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Get payment history for an employee"""
    try:
        payments = await db.employee_payments.find(
            {"employee_id": employee_id},
            {"_id": 0}
        ).sort("payment_date", -1).to_list(100)
        
        return payments
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



# ==================== INCENTIVES & ALLOWANCES ====================

class IncentiveAllowanceRecord(BaseModel):
    employee_id: str
    employee_name: Optional[str] = None
    date: str  # YYYY-MM-DD
    type: str  # 'incentive' or 'allowance'
    category: str  # 'daily_incentive', 'monthly_incentive', 'travel_allowance', 'other'
    amount: float
    description: Optional[str] = None


@router.get("/incentives")
async def get_incentives(
    date_from: str = None,
    date_to: str = None,
    employee_id: str = None,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Get incentives and allowances for a date range"""
    try:
        query = {}
        
        if date_from and date_to:
            query["date"] = {"$gte": date_from, "$lte": date_to}
        elif date_from:
            query["date"] = {"$gte": date_from}
        elif date_to:
            query["date"] = {"$lte": date_to}
            
        if employee_id:
            query["employee_id"] = employee_id
            
        incentives = await db.employee_incentives.find(
            query,
            {"_id": 0}
        ).sort([("date", -1), ("created_at", -1)]).to_list(1000)
        
        return incentives
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/incentives")
async def add_incentive(
    record: IncentiveAllowanceRecord,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Add an incentive or allowance record"""
    try:
        # Get employee name if not provided
        if not record.employee_name:
            employee = await db.fixed_employees.find_one(
                {"id": record.employee_id},
                {"_id": 0, "name": 1}
            )
            if employee:
                record.employee_name = employee.get("name")
        
        incentive_data = {
            "id": str(uuid.uuid4()),
            "employee_id": record.employee_id,
            "employee_name": record.employee_name,
            "date": record.date,
            "type": record.type,
            "category": record.category,
            "amount": record.amount,
            "description": record.description,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_by": current_user.get("id")
        }
        
        await db.employee_incentives.insert_one(incentive_data.copy())
        
        return {"message": "Incentive/Allowance added successfully", "data": incentive_data}
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/incentives/{incentive_id}")
async def update_incentive(
    incentive_id: str,
    record: IncentiveAllowanceRecord,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Update an incentive or allowance record"""
    try:
        update_data = {
            "employee_id": record.employee_id,
            "employee_name": record.employee_name,
            "date": record.date,
            "type": record.type,
            "category": record.category,
            "amount": record.amount,
            "description": record.description,
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        
        result = await db.employee_incentives.update_one(
            {"id": incentive_id},
            {"$set": update_data}
        )
        
        if result.modified_count == 0:
            raise HTTPException(status_code=404, detail="Incentive not found")
            
        return {"message": "Incentive/Allowance updated successfully"}
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/incentives/{incentive_id}")
async def delete_incentive(
    incentive_id: str,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Delete an incentive or allowance record"""
    try:
        result = await db.employee_incentives.delete_one({"id": incentive_id})
        
        if result.deleted_count == 0:
            raise HTTPException(status_code=404, detail="Incentive not found")
            
        return {"message": "Incentive/Allowance deleted successfully"}
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/incentives/summary")
async def get_incentives_summary(
    date_from: str,
    date_to: str,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_db)
):
    """Get incentives summary by employee for a date range"""
    try:
        pipeline = [
            {
                "$match": {
                    "date": {"$gte": date_from, "$lte": date_to}
                }
            },
            {
                "$group": {
                    "_id": "$employee_id",
                    "employee_name": {"$first": "$employee_name"},
                    "total_incentives": {
                        "$sum": {
                            "$cond": [{"$eq": ["$type", "incentive"]}, "$amount", 0]
                        }
                    },
                    "total_allowances": {
                        "$sum": {
                            "$cond": [{"$eq": ["$type", "allowance"]}, "$amount", 0]
                        }
                    },
                    "total_amount": {"$sum": "$amount"},
                    "count": {"$sum": 1}
                }
            }
        ]
        
        result = await db.employee_incentives.aggregate(pipeline).to_list(500)
        
        # Convert to dict by employee_id for easy lookup
        summary = {}
        total_incentives = 0
        total_allowances = 0
        
        for item in result:
            summary[item["_id"]] = {
                "employee_name": item["employee_name"],
                "incentives": item["total_incentives"],
                "allowances": item["total_allowances"],
                "total": item["total_amount"],
                "count": item["count"]
            }
            total_incentives += item["total_incentives"]
            total_allowances += item["total_allowances"]
        
        return {
            "by_employee": summary,
            "totals": {
                "incentives": total_incentives,
                "allowances": total_allowances,
                "total": total_incentives + total_allowances
            }
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
