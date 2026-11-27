"""
Retailer utility functions for filtering and validation.
"""
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Any, Set


# ---------------------------------------------------------------------------
# Lifecycle classification (used by admin retailer-stats + field team portfolio)
# ---------------------------------------------------------------------------
# Mutually-exclusive buckets so every retailer falls into exactly one of these:
#   churned             - status == 'churned'
#   onboarded_not_live  - status active, zero deliveries ever, onboarded <= 15 days ago
#   old_leads           - status active, zero deliveries ever, onboarded >  15 days ago
#   new                 - status active, onboarded <= 15 days ago AND >= 1 delivery
#   dormant             - status active, onboarded > 15 days ago, delivered before but
#                         zero deliveries in the last 15 days
#   live                - status active, onboarded > 15 days ago, >= 1 delivery in the
#                         last 15 days
# "Delivery" is defined as an issued retailer_invoice (per PO call).
RETAILER_LIFECYCLE_CATEGORIES = (
    "live",
    "new",
    "onboarded_not_live",
    "dormant",
    "old_leads",
    "churned",
)

# Window used for the "new" and "dormant" definitions (in days)
LIFECYCLE_WINDOW_DAYS = 15


def _as_date(value) -> date | None:
    """Coerce a Mongo-stored date-ish value (datetime | ISO string) into a date."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except Exception:
        return None


def classify_retailer_lifecycle(
    retailer: Dict[str, Any],
    *,
    today: date,
    delivered_ever: Set[str],
    delivered_recent: Set[str],
    window_days: int = LIFECYCLE_WINDOW_DAYS,
) -> str:
    """
    Return the lifecycle bucket for a single retailer.

    delivered_ever   -> set of retailer ids that have at least one invoice all-time
    delivered_recent -> set of retailer ids with an invoice in the last `window_days`
    """
    status = (retailer.get("status") or "active").lower()
    if status == "churned":
        return "churned"
    # Retailers that were already auto-flipped (or admin-flipped) to
    # old_leads stay in that bucket until an admin reactivates them.
    if status == "old_leads":
        return "old_leads"

    rid = retailer.get("id")
    has_delivered = rid in delivered_ever
    has_recent = rid in delivered_recent

    created = _as_date(retailer.get("created_at")) or today
    is_new_window = (today - created).days <= window_days

    if not has_delivered:
        # Split zero-delivery retailers by onboarding age so the admin can
        # tell apart genuinely new shops from aged leads that never ordered.
        return "onboarded_not_live" if is_new_window else "old_leads"

    if is_new_window:
        return "new"
    if has_recent:
        return "live"
    return "dormant"


def recent_invoice_cutoff_iso(today: date, window_days: int = LIFECYCLE_WINDOW_DAYS) -> str:
    """ISO date string that marks the start of the recent-delivery window."""
    return (today - timedelta(days=window_days)).isoformat()


def get_active_retailers_on_date(all_retailers: List[Dict[str, Any]], expense_date_str: str) -> List[str]:
    """
    Returns list of retailer IDs that were active on the given date.
    
    A retailer is considered active on a date if:
    - The expense date is >= retailer's first_dispatch_date (or created_at if no dispatch)
    - AND (status is 'active' OR status is 'churned' but churned_at date is ON OR AFTER the expense_date)
    
    Args:
        all_retailers: List of retailer dicts with 'id', 'status', 'churned_at', 'first_dispatch_date' fields
        expense_date_str: Date string in YYYY-MM-DD format
        
    Returns:
        List of retailer IDs that were active on the given date
    """
    active_ids = []
    for r in all_retailers:
        status = r.get("status", "active")
        churned_at = r.get("churned_at", "")
        
        # Check if retailer started before or on the expense date
        # Use first_dispatch_date if available, otherwise fall back to created_at
        first_dispatch_date = r.get("first_dispatch_date", "")
        created_at = r.get("created_at", "")
        
        # Determine retailer's start date
        retailer_start_date = None
        if first_dispatch_date:
            retailer_start_date = str(first_dispatch_date)[:10]
        elif created_at:
            retailer_start_date = str(created_at)[:10]
        
        # If we have a start date and expense is before it, skip this retailer
        if retailer_start_date and expense_date_str < retailer_start_date:
            continue
        
        # Check churn status
        if status == "churned" and churned_at:
            # If churned before expense_date, skip (retailer was not active on that date)
            if churned_at[:10] < expense_date_str:
                continue
        elif status == "churned":
            # Churned with no date means currently churned - skip
            continue
            
        active_ids.append(r.get("id"))
    
    return active_ids


def alloc_residual_to_first(shares_dict: Dict[str, float], total_amount: float, first_key: str) -> Dict[str, float]:
    """
    Allocate any residual cents to the first key to ensure amounts sum exactly.
    
    This handles rounding errors when dividing amounts equally among retailers.
    
    Args:
        shares_dict: Dictionary mapping retailer_id to their allocated share
        total_amount: The original total amount that should be distributed
        first_key: The retailer_id that should receive any residual cents
        
    Returns:
        Updated shares_dict with residual allocated to first_key
    """
    if not shares_dict or not first_key:
        return shares_dict
        
    allocated = sum(shares_dict.values())
    residual = round(total_amount - allocated, 2)
    
    if residual != 0 and first_key in shares_dict:
        shares_dict[first_key] = round(shares_dict[first_key] + residual, 2)
        
    return shares_dict
