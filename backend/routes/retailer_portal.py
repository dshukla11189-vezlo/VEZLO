"""
Retailer Portal Routes
======================
Extracted from server.py for modular organization.
Handles retailer management, retailer indents, dispatches, GRN, 
rejections, payments, invoices, catalogue, and related operations.
"""
from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Query, Response, BackgroundTasks, Header
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Any
import uuid
import asyncio
import io
import re
import csv
import os
import random
import string
import math
import pytz
from collections import defaultdict

from dependencies import (
    db,
    get_current_user,
    logger,
    HINDI_PRODUCT_NAMES,
    MARATHI_PRODUCT_NAMES,
    get_deleted_invoice_dispatch_ids,
    apply_deleted_invoice_filter,
)
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from utils.retailer_catalogue_cleanup import scrub_catalogue_payload
from models import (
    RetailerIndent,
    RetailerIndentCreate,
    RetailerIndentItem,
    RetailerDispatch,
    RetailerDispatchCreate,
    RetailerDispatchItem,
    RetailerInvoice,
    RetailerInvoiceCreate,
    RetailerInvoiceItem,
    RetailerGRN,
    RetailerGRNCreate,
    RetailerRejection,
    RetailerRejectionCreate,
    RetailerPayment,
    RetailerPaymentCreate,
    RetailerCreditNote,
    StockClosingEntry,
    StockClosingBulkEntry,
)

router = APIRouter(tags=["retailer_portal"])


# ============================================================================
# BACKDATED INVOICE EDIT PERMISSION
# ============================================================================
# Admins can always edit/delete/regenerate backdated invoices. In addition,
# specific staff users can be granted the same permission by adding their
# email here. Keep the list tight - it bypasses the same-day restriction
# that otherwise applies to non-admin roles.
BACKDATED_INVOICE_STAFF_EMAILS = {
    "samrathsalunke2@gmail.com",
    "vanitachopade99@gmail.com",
    "usha@gmail.com",
}


def _can_edit_backdated_invoice(current_user: dict) -> bool:
    """Admins always can; specific staff emails are allow-listed."""
    if (current_user or {}).get("role") == "admin":
        return True
    email = ((current_user or {}).get("email") or "").strip().lower()
    return email in BACKDATED_INVOICE_STAFF_EMAILS


async def overlay_canonical_variant_names(dispatches: list) -> list:
    """Rewrite each dispatch item's `variant_name` to the CURRENT canonical
    name from `qc_packaging` (by variant_id) when it drifts from the stored
    snapshot.

    Why: dispatches store the variant_name AT TIME OF DISPATCH. When admins
    rename a packaging variant, or when Dispatch Planning auto-fill writes
    the Stickers & MRP default variant name onto a retailer's line, the
    stored snapshot can drift from the underlying variant_id. That breaks
    the field-team Record Rejection dropdown and the admin rejection modal
    which both dedupe by variant_id and display variant_name.

    Items dispatched with a free-text variant (no variant_id) keep their
    original label as a fallback.
    """
    if not dispatches:
        return dispatches
    variant_ids = set()
    for disp in dispatches:
        for item in (disp.get("items") or []):
            vid = item.get("variant_id")
            if vid:
                variant_ids.add(vid)
    if not variant_ids:
        return dispatches
    canonical = {}
    async for pkg in db.qc_packaging.find(
        {"id": {"$in": list(variant_ids)}},
        {"_id": 0, "id": 1, "name": 1},
    ):
        pid = pkg.get("id")
        name = pkg.get("name")
        if pid and name:
            canonical[pid] = name
    for disp in dispatches:
        for item in (disp.get("items") or []):
            vid = item.get("variant_id")
            if vid and vid in canonical:
                item["variant_name"] = canonical[vid]
    return dispatches


# ============================================================================
# ATOMIC CREDIT NOTE NUMBER GENERATOR
# ============================================================================
# Pre-existing CNs (created by the legacy count_documents+1 path in
# server.py) are NOT reflected in the `counters` collection, so a brand
# new counter would start at 1 and collide with CN-XYZ-0001 that already
# exists. We seed the counter per prefix once per process by scanning
# existing CNs for the max numeric suffix, then carrying out the normal
# atomic $inc. Seeding uses $max so repeated calls are idempotent and
# race-safe (if two workers seed concurrently, only the higher value
# sticks).
_CN_PREFIX_SEEDED: set = set()


async def _seed_cn_counter_from_existing(db_instance, retailer_prefix: str) -> None:
    """Ensure counters.credit_note:<prefix>.seq >= max existing suffix.

    Idempotent per-process via `_CN_PREFIX_SEEDED`. The $max update keeps
    the counter monotonic even if a legacy count+1 write lands between
    this seed and the next $inc.
    """
    if retailer_prefix in _CN_PREFIX_SEEDED:
        return
    max_seq = 0
    pattern = f"^CN-{retailer_prefix}-(\\d+)$"
    async for doc in db_instance.retailer_credit_notes.find(
        {"credit_note_number": {"$regex": pattern}},
        {"_id": 0, "credit_note_number": 1},
    ):
        num = (doc.get("credit_note_number") or "").split("-")[-1]
        try:
            seq = int(num)
            if seq > max_seq:
                max_seq = seq
        except (TypeError, ValueError):
            continue
    if max_seq > 0:
        await db_instance.counters.update_one(
            {"_id": f"credit_note:{retailer_prefix}"},
            {"$max": {"seq": max_seq}},
            upsert=True,
        )
    _CN_PREFIX_SEEDED.add(retailer_prefix)


async def get_next_credit_note_number(db_instance, retailer_prefix: str) -> str:
    """
    Generate the next credit note number atomically using a counter collection.
    This prevents duplicate credit note numbers when multiple requests are processed concurrently.

    Also seeds the counter against existing CNs on first call per prefix so
    we never collide with legacy count+1 numbers from server.py.
    """
    await _seed_cn_counter_from_existing(db_instance, retailer_prefix)
    result = await db_instance.counters.find_one_and_update(
        {"_id": f"credit_note:{retailer_prefix}"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return f"CN-{retailer_prefix}-{str(result['seq']).zfill(4)}"


# ============================================================================
# SHARED EXCESS-CREDIT-NOTE HELPER
# ============================================================================
# Both the payment and the regenerate code paths produce at most one
# "excess" credit note per invoice (user ask, Nov 2026). A single invoice
# cannot have two CNs that come from `excess_payment` or
# `overpayment_on_regeneration`; if one already exists we UPDATE its amount
# (preserving the adjustment history) instead of inserting a duplicate.
EXCESS_CN_EPSILON = 0.50  # treat anything <= ₹0.50 as rounding noise


def _rejection_matches_invoice_item(rejection: dict, item: dict) -> bool:
    """Case-insensitive match of (product, variant) between a rejection row
    and an invoice line. Falls back to product-only match when the rejection
    has no variant info."""
    def _norm(s):
        return (s or "").strip().lower() if isinstance(s, str) else s

    rpid = rejection.get("product_id")
    ipid = item.get("product_id")
    rvid = rejection.get("variant_id")
    ivid = item.get("variant_id")
    rpn = _norm(rejection.get("product_name"))
    ipn = _norm(item.get("product_name"))
    rvn = _norm(rejection.get("variant_name"))
    ivn = _norm(item.get("variant_name"))

    product_match = (
        (rpid and ipid and rpid == ipid)
        or (rpn and ipn and rpn == ipn)
    )
    if not product_match:
        return False
    # If the rejection carries no variant info, product-only match is enough
    # (keeps backfill forgiving for legacy single-variant products).
    if not rvid and not rvn:
        return True
    variant_match = (
        (rvid and ivid and rvid == ivid)
        or (rvn and ivn and rvn == ivn)
        # rejection carries variant_name under variant_id in old data
        or (rvid and ivn and _norm(rvid) == ivn)
    )
    return bool(variant_match)


def _is_rejection_already_deducted_on_invoice(invoice: Optional[dict], rejection: dict) -> bool:
    """Return True if the admin already deducted this rejection on the bill
    (rejected_qty > 0 on a matching invoice line). Used to block auto-CN
    creation that would double-compensate the retailer (user ask, Nov 2026).
    """
    if not invoice or not rejection:
        return False
    if (invoice.get("rejection_amount", 0) or 0) <= 0:
        return False
    for item in (invoice.get("items") or []):
        rejected_qty = item.get("rejected_qty", 0) or item.get("rejection_qty", 0) or 0
        if rejected_qty <= 0:
            continue
        if _rejection_matches_invoice_item(rejection, item):
            return True
    return False

async def ensure_excess_credit_note(
    invoice: dict,
    retailer: Optional[dict],
    excess_amount: float,
    *,
    source: str,
    created_by: Optional[str] = None,
    remarks: str = "Excess Payment",
    revision_number: Optional[int] = None,
) -> Optional[dict]:
    """Make the excess credit note for `invoice` reflect `excess_amount`.

    Returns the resulting CN doc, or None when `excess_amount` is within
    the EXCESS_CN_EPSILON rounding window.

    Idempotent: one CN per invoice. If we find an existing CN with source
    in (excess_payment, overpayment_on_regeneration), we update its
    `amount`, recompute `pending_amount = amount - adjusted_amount`, and
    bump status (`pending`/`partial`/`adjusted`). Adjustments already made
    against the CN are preserved. If `excess_amount` is less than or
    equal to EXCESS_CN_EPSILON we leave any existing CN alone (never
    delete - the admin can hard-delete manually if needed).

    Also writes `has_excess_credit_note` / `excess_credit_note_id` /
    `excess_credit_note_amount` on the invoice so the admin UI can
    deep-link to it (both for new and for updated CNs).
    """
    if excess_amount is None:
        return None
    rounded = round(float(excess_amount), 2)
    if rounded <= EXCESS_CN_EPSILON:
        return None

    invoice_id = invoice.get("id")
    retailer_id = invoice.get("retailer_id") or (retailer or {}).get("id")

    existing = await db.retailer_credit_notes.find_one(
        {
            "original_invoice_id": invoice_id,
            "source": {"$in": ["excess_payment", "overpayment_on_regeneration"]},
        },
        {"_id": 0},
    )

    now_iso = datetime.now(timezone.utc).isoformat()

    if existing is not None:
        adjusted_amount = float(existing.get("adjusted_amount", 0) or 0)
        # If the new credit is smaller than what's already been drawn down,
        # pin pending at 0 and mark the CN adjusted - the historic
        # adjustments remain untouched.
        new_pending = max(0.0, rounded - adjusted_amount)
        if new_pending <= 0.01:
            new_status = "adjusted"
        elif adjusted_amount > 0:
            new_status = "partial"
        else:
            new_status = "pending"

        cn_update = {
            "amount": rounded,
            "pending_amount": round(new_pending, 2),
            "status": new_status,
            "updated_at": now_iso,
        }
        # Keep remarks as "Excess Payment" when the admin left it default;
        # don't stomp a human-edited remark.
        if (existing.get("remarks") or "") in ("", "Excess Payment"):
            cn_update["remarks"] = remarks or "Excess Payment"

        await db.retailer_credit_notes.update_one(
            {"id": existing["id"]},
            {"$set": cn_update},
        )

        await db.retailer_invoices.update_one(
            {"id": invoice_id},
            {"$set": {
                "has_excess_credit_note": True,
                "excess_credit_note_id": existing["id"],
                "excess_credit_note_amount": rounded,
                "updated_at": now_iso,
            }},
        )

        merged = dict(existing)
        merged.update(cn_update)
        return merged

    # No excess CN yet — create one.
    retailer_doc = retailer
    if retailer_doc is None and retailer_id:
        retailer_doc = await db.users.find_one({"id": retailer_id}, {"_id": 0}) or {}
    retailer_doc = retailer_doc or {}
    retailer_name = (
        retailer_doc.get("company_name")
        or retailer_doc.get("name")
        or "Unknown"
    )
    retailer_prefix = ''.join(c for c in retailer_name.upper() if c.isalpha())[:3] or "RET"
    credit_note_number = await get_next_credit_note_number(db, retailer_prefix)
    cn_id = str(uuid.uuid4())

    doc = {
        "id": cn_id,
        "credit_note_number": credit_note_number,
        "retailer_id": retailer_id,
        "retailer_name": retailer_name,
        "original_invoice_id": invoice_id,
        "original_invoice_number": invoice.get("invoice_number"),
        "source": source,
        "rejection_id": None,
        "rejection_date": None,
        "rejection_value": 0,
        "commission_percentage": 0,
        "commission_deducted": 0,
        "amount": rounded,
        "rejection_details": [],
        "status": "pending",
        "adjusted_amount": 0,
        "pending_amount": rounded,
        "adjusted_against_invoices": [],
        "remarks": remarks or "Excess Payment",
        "created_by": created_by,
        "created_at": now_iso,
    }
    if revision_number is not None:
        doc["revision_number"] = revision_number

    await db.retailer_credit_notes.insert_one(doc)
    await db.retailer_invoices.update_one(
        {"id": invoice_id},
        {"$set": {
            "has_excess_credit_note": True,
            "excess_credit_note_id": cn_id,
            "excess_credit_note_amount": rounded,
            "updated_at": now_iso,
        }},
    )
    logger.info(
        f"[EXCESS_CN] source={source} invoice={invoice.get('invoice_number')} "
        f"amount=₹{rounded} cn={credit_note_number}"
    )
    return doc


# ============================================================================
# ATOMIC INVOICE NUMBER GENERATOR
# ============================================================================
async def get_next_invoice_number(db_instance, prefix: str, date_token: str) -> str:
    """
    Generate the next invoice number atomically using a counter collection.

    Format: {PREFIX}-INV-{DDMMMYYYY}-{NNN}.

    A single counter key is used per (prefix, date_token). On first use, the
    counter is seeded from the highest existing sequence in retailer_invoices
    for that (prefix, date) pair via a $max update, so legacy data is never
    overwritten.

    This replaces the max-seq-scan + while-loop pattern, which was prone to
    duplicate numbers under concurrent regenerate/create requests.
    """
    counter_id = f"invoice_seq:{prefix}:{date_token}"
    date_pattern = f"^{re.escape(prefix)}-INV-{re.escape(date_token)}-"

    # Seed if the counter does not yet exist. $max is idempotent so it is safe
    # for two concurrent seeders to both run it.
    existing = await db_instance.counters.find_one({"_id": counter_id}, {"seq": 1})
    if existing is None:
        max_seq = 0
        async for row in db_instance.retailer_invoices.find(
            {"invoice_number": {"$regex": date_pattern}},
            {"_id": 0, "invoice_number": 1},
        ):
            try:
                max_seq = max(max_seq, int(str(row.get("invoice_number", "")).rsplit("-", 1)[-1]))
            except (ValueError, TypeError):
                continue
        await db_instance.counters.update_one(
            {"_id": counter_id},
            {"$max": {"seq": max_seq}},
            upsert=True,
        )

    result = await db_instance.counters.find_one_and_update(
        {"_id": counter_id},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    seq = int(result["seq"])
    return f"{prefix}-INV-{date_token}-{str(seq).zfill(3)}"


# ============================================================================
# DUPLICATE INVOICE REPORT (read-only; makes NO writes)
# ============================================================================
def find_same_order_rapid_invoice_pairs(invoices, dispatch_indent, window_seconds=60):
    """Pairs of invoices of the SAME retailer, created less than `window_seconds` apart, with the
    SAME invoice date, whose dispatches belong to the SAME order (indent). These are the signature of a double submit of
    "Create Dispatch & Generate Invoice": different invoice numbers, so the number-based check
    cannot see them. `dispatch_indent` maps dispatch id -> indent id. Pure function, read-only."""
    def _ts(v):
        try:
            t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except Exception:
            return None
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)

    by_retailer = defaultdict(list)
    for inv in invoices:
        t = _ts(inv.get("created_at"))
        if t is not None:
            by_retailer[inv.get("retailer_id")].append((t, inv))

    def _slim(inv):
        return {
            "id": inv.get("id"),
            "invoice_number": inv.get("invoice_number"),
            "created_at": inv.get("created_at"),
            "invoice_date": str(inv.get("invoice_date") or "")[:10],
            "net_payable": inv.get("net_payable", 0) or 0,
            "final_payable": inv.get("final_payable", 0) or 0,
            "paid_amount": inv.get("paid_amount", 0) or 0,
            "status": inv.get("status"),
            "dispatch_ids": inv.get("dispatch_ids") or [],
        }

    pairs = []
    for rid, rows in by_retailer.items():
        rows.sort(key=lambda r: r[0])
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                gap = (rows[j][0] - rows[i][0]).total_seconds()
                if gap >= window_seconds:
                    break
                a, b = rows[i][1], rows[j][1]
                # a double click gives both invoices the same invoice date; a bulk back-dated
                # entry (different invoice dates) is not a double submit
                if str(a.get("invoice_date") or "")[:10] != str(b.get("invoice_date") or "")[:10]:
                    continue
                ia = {dispatch_indent.get(d) for d in (a.get("dispatch_ids") or [])} - {None}
                ib = {dispatch_indent.get(d) for d in (b.get("dispatch_ids") or [])} - {None}
                shared = ia & ib
                if shared:
                    pairs.append({
                        "retailer_id": rid,
                        "retailer_name": a.get("retailer_name") or b.get("retailer_name"),
                        "indent_id": sorted(shared)[0],
                        "gap_seconds": round(gap, 3),
                        "invoices": [_slim(a), _slim(b)],
                    })
    pairs.sort(key=lambda p: p["invoices"][0].get("created_at") or "", reverse=True)
    return pairs


@router.get("/admin/duplicate-invoices-report")
async def duplicate_invoices_report(current_user: dict = Depends(get_current_user)):
    """Return every (``retailer_id``, ``invoice_number``) pair in
    ``retailer_invoices`` that appears more than once. Grouping by
    ``retailer_id + invoice_number`` is correct because two different
    retailers happening to share an invoice_number are a number clash, not
    a true duplicate.

    For each group the response includes a classification derived from the
    distinct ``dispatch_ids`` present across the copies:

      * ``true_duplicate`` - every copy points at the same (non-empty)
        dispatch_ids set. These are the rows produced by the delete+insert
        regenerate bug.
      * ``number_clash`` - the copies point at different dispatches, so the
        invoice_number was reused across unrelated shipments.

    Per-copy fields (``payments``, ``credit_notes_created_from``) are
    filtered strictly by ``invoice_id`` so one copy's data never leaks onto
    another copy. ``last_revised_on`` and ``revision_number`` are read
    directly from the invoice document.

    READ-ONLY. No inserts, updates or deletes are performed.
    """
    if not _can_edit_backdated_invoice(current_user):
        raise HTTPException(status_code=403, detail="Admin only")

    pipeline = [
        {"$match": {"invoice_number": {"$ne": None}}},
        {"$group": {
            "_id": {"invoice_number": "$invoice_number", "retailer_id": "$retailer_id"},
            "count": {"$sum": 1},
            "ids": {"$push": "$id"},
        }},
        {"$match": {"count": {"$gt": 1}}},
        {"$sort": {"_id.invoice_number": 1}},
    ]
    dup_rows = await db.retailer_invoices.aggregate(pipeline).to_list(None)

    groups = []
    total_true_duplicates = 0
    total_number_clashes = 0

    for dup in dup_rows:
        inv_num = dup["_id"]["invoice_number"]
        retailer_id = dup["_id"].get("retailer_id")
        inv_ids = dup.get("ids", []) or []

        copies = []
        for inv_id in inv_ids:
            inv = await db.retailer_invoices.find_one({"id": inv_id}, {"_id": 0})
            if not inv:
                continue

            dispatch_ids = inv.get("dispatch_ids") or []
            dispatches = await db.retailer_dispatches.find(
                {"id": {"$in": dispatch_ids}},
                {"_id": 0, "id": 1, "invoice_number": 1, "invoice_id": 1, "dispatch_date": 1},
            ).to_list(None) if dispatch_ids else []

            # Payments: STRICT - only payments that actually point at this
            # copy's id. Payments matching by invoice_number alone would
            # over-attribute across copies.
            payments = await db.retailer_payments.find(
                {"invoice_id": inv_id},
                {"_id": 0, "id": 1, "amount": 1, "payment_date": 1,
                 "invoice_id": 1, "invoice_number": 1, "needs_relinking": 1},
            ).to_list(None)

            # Credit notes created FROM this copy - strict by id, not number.
            cns_created_from = await db.retailer_credit_notes.find(
                {"original_invoice_id": inv_id},
                {"_id": 0, "id": 1, "credit_note_number": 1, "amount": 1,
                 "status": 1, "source": 1, "revision_number": 1,
                 "adjusted_amount": 1, "pending_amount": 1, "created_at": 1},
            ).to_list(None)

            # Credit notes adjusted INTO this copy - already specific to id.
            cns_adjusted_in = await db.retailer_credit_notes.find(
                {"adjusted_in_invoices.invoice_id": inv_id},
                {"_id": 0, "id": 1, "credit_note_number": 1, "amount": 1,
                 "status": 1, "adjusted_in_invoices": 1},
            ).to_list(None)

            copies.append({
                "id": inv_id,
                "retailer_id": inv.get("retailer_id"),
                "retailer_name": inv.get("retailer_name"),
                "invoice_date": (inv.get("invoice_date") or "")[:10],
                "created_at": inv.get("created_at"),
                "last_revised_on": inv.get("last_revised_on"),
                "last_revised_by_name": inv.get("last_revised_by_name"),
                "net_payable": inv.get("net_payable", 0) or 0,
                "final_payable": inv.get("final_payable", 0) or 0,
                "paid_amount": inv.get("paid_amount", 0) or 0,
                "status": inv.get("status"),
                "is_revised": bool(inv.get("is_revised", False)),
                "revision_number": inv.get("revision_number", 0) or 0,
                "dispatch_ids": dispatch_ids,
                "dispatches": dispatches,
                "payments": payments,
                "credit_notes_created_from": cns_created_from,
                "credit_notes_adjusted_in": cns_adjusted_in,
            })

        if not copies:
            continue

        # Classify: identical non-empty dispatch_ids across every copy =>
        # "true duplicate"; everything else => "number clash".
        dispatch_sets = [frozenset(c.get("dispatch_ids") or []) for c in copies]
        unique_dispatch_sets = {s for s in dispatch_sets}
        distinct_dispatch_ids = set().union(*dispatch_sets) if dispatch_sets else set()
        all_same = len(unique_dispatch_sets) == 1 and len(dispatch_sets[0]) > 0

        if all_same:
            classification = "true_duplicate"
            classification_label = "True duplicate (same dispatch)"
            total_true_duplicates += 1
        else:
            classification = "number_clash"
            classification_label = "Number clash (different dispatches)"
            total_number_clashes += 1

        groups.append({
            "invoice_number": inv_num,
            "retailer_id": retailer_id,
            "count": dup.get("count", 0),
            "distinct_dispatch_count": len(distinct_dispatch_ids),
            "classification": classification,
            "classification_label": classification_label,
            "copies": copies,
        })

    # Same order, invoices created within 60 s of each other (different numbers, so not in `groups`)
    all_invoices = await db.retailer_invoices.find(
        {"created_at": {"$ne": None}},
        {"_id": 0, "id": 1, "retailer_id": 1, "retailer_name": 1, "invoice_number": 1, "created_at": 1,
         "invoice_date": 1, "dispatch_ids": 1, "net_payable": 1, "final_payable": 1, "paid_amount": 1,
         "status": 1},
    ).to_list(None)
    dispatch_indent = {
        d["id"]: d.get("indent_id")
        async for d in db.retailer_dispatches.find({}, {"_id": 0, "id": 1, "indent_id": 1})
    }
    rapid_pairs = find_same_order_rapid_invoice_pairs(all_invoices, dispatch_indent, 60)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "same_order_rapid_pairs": rapid_pairs,
        "total_same_order_rapid_pairs": len(rapid_pairs),
        "total_duplicate_groups": len(groups),
        "total_true_duplicates": total_true_duplicates,
        "total_number_clashes": total_number_clashes,
        "groups": groups,
    }


def normalize_dispatch_ids(dispatch_ids) -> list:
    """
    Normalize dispatch_ids to always be a proper list.
    Handles cases where it's stored as a stringified list like "['id1','id2']".
    
    Args:
        dispatch_ids: Could be a list, string, or None
        
    Returns:
        A proper list of dispatch IDs (empty list if invalid)
    """
    if dispatch_ids is None:
        return []
    
    if isinstance(dispatch_ids, list):
        return dispatch_ids
    
    if isinstance(dispatch_ids, str):
        # Check if it looks like a stringified list
        stripped = dispatch_ids.strip()
        if stripped.startswith('[') and stripped.endswith(']'):
            try:
                import ast
                parsed = ast.literal_eval(stripped)
                if isinstance(parsed, list):
                    return parsed
            except (ValueError, SyntaxError):
                pass
        # Single dispatch_id string
        if stripped:
            return [stripped]
    
    return []


def compute_invoice_payment_buckets(
    invoice: dict,
    today_date,
    upfront_pct: float = 50,
    retailer_upfront_map: dict = None
) -> dict:
    """
    Shared helper to compute invoice payment buckets with overdue-aware logic.
    
    Used by both retailer portal and admin endpoints for consistent payment calculations.
    
    Args:
        invoice: Invoice document from retailer_invoices
        today_date: Today's date (date object)
        upfront_pct: Retailer's upfront collection percentage (default 50)
        retailer_upfront_map: Optional map of retailer_id -> upfront_pct for admin endpoints
    
    Returns:
        {
            "upfront_due": float,      # Amount due in upfront bucket
            "final_due": float,        # Amount due in final/credit bucket  
            "paid": float,             # Total paid amount
            "outstanding": float,      # Total outstanding (pending_amount)
            "pending_amount": float,   # Same as outstanding (alias)
            "days_since": int,         # Days since invoice
            "is_overdue": bool,        # True if days_since >= 5
            "upfront_portion": float,  # Calculated upfront portion of final_payable
            "final_payable": float,    # Net payable after credit adjustment
            "is_all_clear": bool       # True if no outstanding amount
        }
    """
    # Parse invoice date
    inv_date = invoice.get("invoice_date")
    if isinstance(inv_date, str):
        inv_date_obj = datetime.fromisoformat(inv_date[:10]).date()
    elif isinstance(inv_date, datetime):
        inv_date_obj = inv_date.date()
    else:
        # Default to today if date invalid
        inv_date_obj = today_date
    
    # Get retailer-specific upfront percentage if map provided
    if retailer_upfront_map:
        retailer_id = invoice.get("retailer_id")
        upfront_pct = retailer_upfront_map.get(retailer_id, upfront_pct)
    
    is_full_upfront = upfront_pct == 100
    
    # Get invoice values
    gross_value = invoice.get("gross_value", 0) or invoice.get("total_mrp_value", 0) or 0
    rejection_amount = invoice.get("rejection_amount", 0) or 0
    commission_pct = invoice.get("commission_percentage", 0) or 0
    commission_amount = invoice.get("commission_amount", 0) or 0
    paid_amount = invoice.get("paid_amount", 0) or 0
    # Derive total_credit_adjusted from the credit_note_adjustments array at
    # read time so a stale stored value can never drive final_payable /
    # remaining_amount out of sync with the underlying CN records. This
    # mirrors the reconcile endpoint (~lines 4474-4520) and payment-delete
    # path (~lines 2636-2662). If the array is empty we fall back to the
    # stored total for backwards-compat with legacy invoices that only
    # have the aggregate.
    _adjustments = invoice.get("credit_note_adjustments") or []
    _derived_credit = sum(
        (a.get("adjusted_amount", a.get("amount", 0)) or 0)
        for a in _adjustments
        if isinstance(a, dict)
    )
    if _derived_credit > 0:
        total_credit_adjusted = _derived_credit
    else:
        total_credit_adjusted = invoice.get("total_credit_adjusted", 0) or 0
    
    # Calculate net_payable based on retailer model
    if is_full_upfront:
        # 100% upfront: net_payable = gross - commission (rejections handled via Credit Notes)
        net_payable = gross_value - (gross_value * commission_pct / 100)
    else:
        # Standard: use stored net_payable or calculate with rejection
        net_payable = invoice.get("net_payable", 0) or 0
        if net_payable <= 0:
            net_payable = gross_value - rejection_amount - commission_amount
    
    # (a) Subtract total_credit_adjusted from net_payable BEFORE computing pending_amount
    final_payable = net_payable - total_credit_adjusted
    
    # Pending amount = final payable - paid
    pending_amount = max(0, final_payable - paid_amount)
    is_all_clear = pending_amount <= 0
    
    # Calculate days since invoice
    days_since = (today_date - inv_date_obj).days
    
    # Upfront portion based on credit-adjusted final_payable
    upfront_portion = final_payable * (upfront_pct / 100)
    
    # (b) Overdue-aware split logic
    upfront_due = 0
    final_due = 0
    
    if not is_all_clear:
        if is_full_upfront:
            # 100% upfront: ALL pending amount is due immediately
            upfront_due = pending_amount
        else:
            # Calculate unpaid upfront portion
            unpaid_upfront = max(0, upfront_portion - paid_amount)
            
            if days_since == 0:
                # Today's invoice: upfront portion due, remainder in final bucket
                upfront_due = min(unpaid_upfront, pending_amount)
                final_due = max(0, pending_amount - upfront_due)
            elif days_since >= 1 and days_since <= 4:
                # 1-4 days ago: split into upfront and final buckets
                # This ensures grand_total = upfront_due + final_due = total_pending
                if unpaid_upfront > 0:
                    upfront_due = unpaid_upfront
                    final_due = max(0, pending_amount - unpaid_upfront)
                else:
                    # Upfront was fully paid, all remaining goes to final
                    final_due = pending_amount
            elif days_since >= 5:
                # 5+ days (overdue): split unpaid_upfront into upfront bucket,
                # put only the remainder into final bucket
                if unpaid_upfront > 0:
                    upfront_due = unpaid_upfront
                    # Remaining after upfront goes to final
                    remaining = pending_amount - unpaid_upfront
                    if remaining > 0:
                        final_due = remaining
                else:
                    # Upfront was paid, full pending is final/overdue
                    final_due = pending_amount
    
    return {
        "upfront_due": round(upfront_due, 2),
        "final_due": round(final_due, 2),
        "paid": round(paid_amount, 2),
        "outstanding": round(pending_amount, 2),
        "pending_amount": round(pending_amount, 2),
        "days_since": days_since,
        "is_overdue": days_since >= 5,
        "upfront_portion": round(upfront_portion, 2),
        "final_payable": round(final_payable, 2),
        "is_all_clear": is_all_clear
    }


async def attach_credit_notes_to_rejections(rejections: list) -> list:
    """
    Shared helper to attach credit note info to a list of rejections.
    
    Used by both retailer portal and field team endpoints for consistent credit note display.
    
    Args:
        rejections: List of rejection documents from retailer_rejections
    
    Returns:
        The same list with credit note fields added:
        - credit_note_id: ID of the credit note
        - credit_note_number: Human-readable credit note number
        - credit_note_amount: Amount of the credit note
        - credit_note_status: Status ('pending', 'partial', or 'adjusted')
        - adjusted_against_invoices: Array of {invoice_id, invoice_number, amount, date} for each adjustment
    """
    if not rejections:
        return rejections
    
    rejection_ids = [r.get("id") for r in rejections if r.get("id")]
    if not rejection_ids:
        return rejections
    
    # Bulk lookup credit notes for these rejections - include adjusted_in_invoices array
    credit_notes = await db.retailer_credit_notes.find(
        {"rejection_id": {"$in": rejection_ids}},
        {"_id": 0, "rejection_id": 1, "id": 1, "credit_note_number": 1, "amount": 1, "status": 1, "adjusted_in_invoices": 1, "adjusted_against_invoices": 1}
    ).to_list(len(rejection_ids))
    
    # Create a map of rejection_id -> credit note info
    cn_map = {}
    for cn in credit_notes:
        rej_id = cn.get("rejection_id")
        if not rej_id:
            continue
        
        # Get the invoice numbers from adjusted_in_invoices (primary) or adjusted_against_invoices (fallback).
        # Defensively ignore legacy string entries that drifted into this list; only dict rows carry invoice_number.
        adjusted_invoices = cn.get("adjusted_in_invoices") or cn.get("adjusted_against_invoices", [])
        invoice_numbers = [
            adj.get("invoice_number")
            for adj in adjusted_invoices
            if isinstance(adj, dict) and adj.get("invoice_number")
        ]
        
        cn_map[rej_id] = {
            "credit_note_id": cn.get("id"),
            "credit_note_number": cn.get("credit_note_number"),
            "credit_note_amount": cn.get("amount"),
            "credit_note_status": cn.get("status", "pending"),
            "adjusted_against_invoices": adjusted_invoices,
            # For display: join all invoice numbers with comma
            "adjusted_invoice_numbers": ", ".join(invoice_numbers) if invoice_numbers else None
        }
    
    # Attach credit note info to rejections
    for rejection in rejections:
        rej_id = rejection.get("id")
        if rej_id and rej_id in cn_map:
            rejection.update(cn_map[rej_id])
    
    return rejections


# SECTION: RETAILER PORTAL ROUTES (Lines ~3368-4100)
# Includes: Retailers, Indents, Dispatches, GRN, Rejections, Payments, Invoices
# ============================================================================

# Get all retailers (for dropdowns)
@router.get("/retailers")
async def get_retailers(
    include_churned: bool = False,
    current_user: dict = Depends(get_current_user)
):
    """Get all retailers. By default excludes churned retailers."""
    query = {"role": "retailer"}
    if not include_churned:
        query["status"] = {"$ne": "churned"}
    retailers = await db.users.find(query, {"_id": 0, "password": 0}).to_list(500)
    return retailers

# ------------ RETAILER INDENTS ------------
@router.get("/retailer-indents")
async def get_retailer_indents(
    response: Response,
    retailer_id: str = None,
    start_date: str = None,
    end_date: str = None,
    limit: int = 200,
    page: int = 1,
    page_size: Optional[int] = None,
    current_user: dict = Depends(get_current_user)
):
    query = {}
    # If retailer, only show their own indents
    if current_user["role"] == "retailer":
        query["retailer_id"] = current_user["user_id"]
    elif retailer_id:
        query["retailer_id"] = retailer_id
    
    # Date filtering for performance
    if start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = start_date
        if end_date:
            date_query["$lte"] = end_date + "T23:59:59"
        query["indent_date"] = date_query
    
    # Server-side pagination. page_size (when set) wins over limit; both are
    # capped at 50000 so a rogue caller can't ship back a truly unbounded
    # dataset while still supporting legitimate full-collection callers
    # (e.g. the nightly production→preview backup).
    effective_page_size = min(page_size if page_size is not None else limit, 50000)
    effective_page = max(page, 1)
    skip = (effective_page - 1) * effective_page_size
    
    total = await db.retailer_indents.count_documents(query)
    response.headers["X-Total-Count"] = str(total)
    response.headers["X-Page"] = str(effective_page)
    response.headers["X-Page-Size"] = str(effective_page_size)
    
    indents = await db.retailer_indents.find(query, {"_id": 0}).sort(
        "indent_date", -1
    ).skip(skip).limit(effective_page_size).to_list(effective_page_size)
    
    # Get ALL dispatch dates for all indents (one indent can have multiple partial dispatches)
    indent_ids = [i["id"] for i in indents]
    dispatches = await db.retailer_dispatches.find(
        {"indent_id": {"$in": indent_ids}},
        {"_id": 0, "indent_id": 1, "dispatch_date": 1, "id": 1, "items": 1}
    ).sort("dispatch_date", -1).to_list(50000)
    
    # Create a map of indent_id -> list of dispatch info (date + items)
    dispatch_map = {}
    for d in dispatches:
        iid = d["indent_id"]
        if iid not in dispatch_map:
            dispatch_map[iid] = []
        
        dispatch_date = d.get("dispatch_date")
        if dispatch_date:
            if isinstance(dispatch_date, str) and "T" in dispatch_date:
                formatted_date = dispatch_date.split("T")[0]
            else:
                formatted_date = str(dispatch_date)[:10] if dispatch_date else None
        else:
            formatted_date = None
        
        # Store dispatch info with items for product-wise tracking
        dispatch_info = {
            "dispatch_id": d.get("id"),
            "dispatch_date": formatted_date,
            "items": d.get("items", [])
        }
        dispatch_map[iid].append(dispatch_info)
    
    # Add dispatch info to each indent
    for indent in indents:
        dispatch_list = dispatch_map.get(indent["id"], [])
        if dispatch_list:
            # Get unique dispatch dates (sorted descending - most recent first)
            unique_dates = sorted(list(set(d["dispatch_date"] for d in dispatch_list if d["dispatch_date"])), reverse=True)
            indent["dispatch_date"] = unique_dates[0] if unique_dates else None  # Most recent for display
            indent["all_dispatch_dates"] = unique_dates  # All dates for reference
            indent["dispatch_info"] = dispatch_list  # Full dispatch info with items
        else:
            indent["dispatch_date"] = None
            indent["all_dispatch_dates"] = []
            indent["dispatch_info"] = []
    
    return indents


async def _save_indent_revision(
    indent_id: str,
    previous_items: list,
    new_items: list,
    current_user: dict,
    reason: str,
):
    """Persist a snapshot of an indent's items BEFORE they get replaced.
    One row per revision in `indent_revisions`. Non-fatal: a failure to log
    must never block the indent write. Task B.4 (Feb 2026)."""
    try:
        await db.indent_revisions.insert_one({
            "id": str(uuid.uuid4()),
            "indent_id": indent_id,
            "revised_at": datetime.now(timezone.utc).isoformat(),
            "revised_by": current_user.get("user_id"),
            "revised_by_role": current_user.get("role"),
            "revised_by_name": current_user.get("name") or current_user.get("email") or current_user.get("user_id"),
            "previous_items": previous_items,
            "new_items": new_items,
            "previous_item_count": len(previous_items),
            "new_item_count": len(new_items),
            "previous_total_qty": sum(float(i.get("quantity") or 0) for i in previous_items),
            "new_total_qty": sum(float(i.get("quantity") or 0) for i in new_items),
            "reason": reason,
        })
    except Exception:
        import logging as _lg
        _lg.exception("indent revision save failed for %s", indent_id)


@router.post("/retailer-indents")
async def create_retailer_indent(input: RetailerIndentCreate, current_user: dict = Depends(get_current_user)):
    # Get packagings for variant lookup
    all_packagings = await db.qc_packaging.find({}, {"_id": 0}).to_list(200)
    packaging_map = {p.get("name", "").strip().lower(): p.get("id", "") for p in all_packagings}
    
    # Validate and resolve variant_ids from variant_names if needed
    resolved_items = []
    for item in input.items:
        item_dict = item.model_dump()
        variant_id = item_dict.get("variant_id") or ""
        variant_name = item_dict.get("variant_name") or ""
        
        # If no variant_id but have variant_name, try to look it up
        if not variant_id and variant_name:
            variant_name_lower = variant_name.strip().lower()
            variant_id = packaging_map.get(variant_name_lower, "")
            if variant_id:
                item_dict["variant_id"] = variant_id
        
        # If still no variant_id, set a default or leave empty (don't block indent creation)
        # This allows indents to be created even without specific packaging
        if not item_dict.get("variant_id"):
            item_dict["variant_id"] = ""  # Allow empty variant
            if not item_dict.get("variant_name"):
                item_dict["variant_name"] = "Kg"  # Default to Kg
        
        resolved_items.append(item_dict)
    
    # Get retailer info
    if current_user["role"] == "retailer":
        retailer_id = current_user["user_id"]
    else:
        retailer_id = input.retailer_id
    
    retailer = await db.users.find_one({"id": retailer_id, "role": "retailer"}, {"_id": 0})
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found")

    # Normalize indent_date to YYYY-MM-DD once - used by both dedup lookup and insert.
    if isinstance(input.indent_date, datetime):
        indent_date_str = input.indent_date.strftime("%Y-%m-%d")
    else:
        indent_date_str = str(input.indent_date)[:10]

    # -------------------------------------------------------------------
    # DE-DUP: One indent per (retailer, date) — but no more silent replace.
    # Task B.2 (Feb 2026):
    #   * status in {"partial","dispatched","invoiced","completed"} ->
    #       409 (hard block, unchanged).
    #   * any other existing indent -> 409 "existing_indents_warning" and
    #       the staff must retry with conflict_resolution:
    #         "separate" -> insert a NEW indent alongside the existing
    #         "append"   -> extend the existing indent's items, no replace
    #   * If the retailer re-submits their own pending indent AND no
    #     resolution was supplied, we still upsert (keeps mobile portal
    #     flow unchanged). Admins/staff always get the warning so a double
    #     click never wipes an earlier draft.
    # -------------------------------------------------------------------
    existing_docs = await db.retailer_indents.find({
        "retailer_id": retailer_id,
        "indent_date": indent_date_str,
    }, {"_id": 0}).to_list(50)
    # Locked statuses block ALL paths including append/separate.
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

    resolution = (input.conflict_resolution or "").lower().strip() or None

    if existing_docs:
        # Retailer re-submitting their own pending indent: keep the legacy
        # upsert behaviour so the retailer app's "save draft" flow still
        # works. Everyone else must pick a resolution.
        is_retailer_self_resubmit = (
            current_user["role"] == "retailer"
            and len(existing_docs) == 1
            and (existing_docs[0].get("status") or "").lower() == "pending"
            and not resolution
        )

        if not is_retailer_self_resubmit and not resolution:
            # Surface the conflict so the UI can prompt the staff.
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

        if resolution == "append":
            # Append-only: extend the FIRST existing indent's items with
            # the new ones. Previous items are preserved in-place and
            # also saved as an indent_revisions row.
            target = existing_docs[0]
            prev_items = list(target.get("items") or [])
            merged_items = prev_items + resolved_items
            await _save_indent_revision(
                indent_id=target["id"],
                previous_items=prev_items,
                new_items=merged_items,
                current_user=current_user,
                reason="append_from_same_day",
            )
            rev_history = list(target.get("revision_history") or [])
            rev_history.append({
                "revised_at": datetime.now(timezone.utc).isoformat(),
                "revised_by": current_user["user_id"],
                "revised_by_role": current_user["role"],
                "revised_by_name": current_user.get("name") or current_user.get("email") or current_user["user_id"],
                "previous_item_count": len(prev_items),
                "new_item_count": len(merged_items),
                "reason": "append_from_same_day",
            })
            update_set = {
                "items": merged_items,
                "remarks": input.remarks or target.get("remarks", ""),
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "updated_by": current_user["user_id"],
                "updated_by_role": current_user["role"],
                "is_revised": True,
                "last_revised_on": datetime.now(timezone.utc).isoformat(),
                "last_revised_by": current_user["user_id"],
                "last_revised_by_role": current_user["role"],
                "last_revised_by_name": (
                    current_user.get("name") or current_user.get("email") or current_user["user_id"]
                ),
                "revision_history": rev_history,
            }
            from dependencies import build_modified_marker
            update_set.update(await build_modified_marker(current_user))
            await db.retailer_indents.update_one({"id": target["id"]}, {"$set": update_set})
            return {
                "id": target["id"],
                "wasAppend": True,
                "message": f"Appended {len(resolved_items)} item(s) to existing indent.",
            }

        if resolution == "separate":
            # Fall through to INSERT below - a brand-new indent alongside
            # the existing one. Multiple indents per (retailer, date) is
            # now a supported state.
            pass
        elif is_retailer_self_resubmit:
            # Retailer app upsert - legacy behaviour preserved. Save the
            # previous items to revision history before overwriting.
            existing = existing_docs[0]
            prev_items = list(existing.get("items") or [])
            await _save_indent_revision(
                indent_id=existing["id"],
                previous_items=prev_items,
                new_items=resolved_items,
                current_user=current_user,
                reason="retailer_resubmit",
            )
            rev_history = list(existing.get("revision_history") or [])
            rev_history.append({
                "revised_at": datetime.now(timezone.utc).isoformat(),
                "revised_by": current_user["user_id"],
                "revised_by_role": current_user["role"],
                "revised_by_name": current_user.get("name") or current_user.get("email") or current_user["user_id"],
                "previous_item_count": len(prev_items),
                "new_item_count": len(resolved_items),
                "previous_total_qty": sum(float(i.get("quantity") or 0) for i in prev_items),
                "new_total_qty": sum(float(i.get("quantity") or 0) for i in resolved_items),
                "reason": "retailer_resubmit",
            })
            update_set = {
                "items": resolved_items,
                "remarks": input.remarks or existing.get("remarks", ""),
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "updated_by": current_user["user_id"],
                "updated_by_role": current_user["role"],
                "is_revised": True,
                "last_revised_on": datetime.now(timezone.utc).isoformat(),
                "last_revised_by": current_user["user_id"],
                "last_revised_by_role": current_user["role"],
                "last_revised_by_name": (
                    current_user.get("name") or current_user.get("email") or current_user["user_id"]
                ),
                "revision_history": rev_history,
                "created_by_retailer": True,
                "created_by_role": "retailer",
                "is_auto_generated": False,
            }
            from dependencies import build_modified_marker
            update_set.update(await build_modified_marker(current_user))
            await db.retailer_indents.update_one({"id": existing["id"]}, {"$set": update_set})
            return {
                "id": existing["id"],
                "wasUpdate": True,
                "previous_status": existing.get("status", "pending"),
                "message": "Existing indent updated for this date.",
            }

    # No existing indent OR resolution='separate' - INSERT a new row.
    indent = RetailerIndent(
        retailer_id=retailer_id,
        retailer_name=retailer.get("company_name") or retailer.get("name", "Unknown"),
        indent_date=input.indent_date,
        items=[RetailerIndentItem(**item) for item in resolved_items],
        remarks=input.remarks,
        created_by=current_user["user_id"],
        created_by_role=current_user["role"]
    )
    
    doc = indent.model_dump()
    # Store indent_date as YYYY-MM-DD string for consistent date matching
    # This avoids timezone issues where IST dates become different UTC dates
    doc["indent_date"] = indent_date_str
    doc["created_at"] = doc["created_at"].isoformat()
    
    # Mark if created by retailer
    doc["created_by_retailer"] = current_user["role"] == "retailer"
    
    await db.retailer_indents.insert_one(doc)
    return {"id": indent.id, "wasUpdate": False, "message": "Indent created successfully"}

@router.put("/retailer-indents/{indent_id}")
async def update_retailer_indent(indent_id: str, input: RetailerIndentCreate, current_user: dict = Depends(get_current_user)):
    existing = await db.retailer_indents.find_one({"id": indent_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Indent not found")
    
    # Get packagings for variant lookup
    all_packagings = await db.qc_packaging.find({}, {"_id": 0}).to_list(200)
    packaging_map = {p.get("name", "").strip().lower(): p.get("id", "") for p in all_packagings}
    
    # Validate and resolve variant_ids from variant_names if needed
    resolved_items = []
    for item in input.items:
        item_dict = item.model_dump()
        variant_id = item_dict.get("variant_id") or ""
        variant_name = item_dict.get("variant_name") or ""
        
        # If no variant_id but have variant_name, try to look it up
        if not variant_id and variant_name:
            variant_name_lower = variant_name.strip().lower()
            variant_id = packaging_map.get(variant_name_lower, "")
            if variant_id:
                item_dict["variant_id"] = variant_id
        
        # If still no variant_id, set a default (don't block update)
        if not item_dict.get("variant_id"):
            item_dict["variant_id"] = ""
            if not item_dict.get("variant_name"):
                item_dict["variant_name"] = "Kg"
        
        resolved_items.append(item_dict)
    
    # Retailers can only update their own pending indents
    if current_user["role"] == "retailer":
        if existing["retailer_id"] != current_user["user_id"]:
            raise HTTPException(status_code=403, detail="Not authorized")
        if existing["status"] != "pending":
            raise HTTPException(status_code=400, detail="Cannot edit non-pending indent")
        # Note: Time restriction removed - retailers can edit anytime while status is pending
    
    # Get all dispatches for this indent to recalculate status
    all_dispatches = await db.retailer_dispatches.find({"indent_id": indent_id}, {"_id": 0}).to_list(100)
    
    # Calculate total dispatched per product+variant
    total_dispatched = {}
    for d in all_dispatches:
        for item in d.get('items', []):
            key = f"{item.get('product_id', '')}|{item.get('variant_id', '')}"
            total_dispatched[key] = total_dispatched.get(key, 0) + item.get('supplied_qty', 0)
    
    # Check if all new items are fully dispatched
    new_items = resolved_items  # Use resolved items with variant_ids looked up
    fully_dispatched = True
    has_any_dispatch = len(all_dispatches) > 0
    
    for item in new_items:
        key = f"{item.get('product_id', '')}|{item.get('variant_id', '')}"
        dispatched = total_dispatched.get(key, 0)
        if dispatched < item.get('quantity', 0):
            fully_dispatched = False
            break
    
    # Determine new status
    if not has_any_dispatch:
        new_status = "pending"
    elif fully_dispatched:
        new_status = "dispatched"
    else:
        new_status = "partial"
    
    # Get the new retailer info if retailer_id changed
    new_retailer_id = input.retailer_id
    new_retailer_name = existing.get("retailer_name", "Unknown")
    
    if new_retailer_id and new_retailer_id != existing.get("retailer_id"):
        # Retailer is being changed - get new retailer name
        new_retailer = await db.users.find_one({"id": new_retailer_id, "role": "retailer"}, {"_id": 0})
        if not new_retailer:
            raise HTTPException(status_code=404, detail="New retailer not found")
        new_retailer_name = new_retailer.get("company_name") or new_retailer.get("name") or "Unknown"
    else:
        new_retailer_id = existing.get("retailer_id")
    
    update_data = {
        "retailer_id": new_retailer_id,
        "retailer_name": new_retailer_name,
        "indent_date": input.indent_date.strftime("%Y-%m-%d") if isinstance(input.indent_date, datetime) else str(input.indent_date)[:10],
        "items": new_items,
        "remarks": input.remarks,
        "status": new_status  # Update status based on dispatch completeness
    }
    # Stamp the "last modified by" marker so admin/staff can see who touched it
    from dependencies import build_modified_marker
    update_data.update(await build_modified_marker(current_user))

    # Append to revision_history so the admin "Modification History" popup
    # renders EVERY intermediate edit, not only the first-created +
    # last-modified pair (Nov 2026 bug: retailer edit followed by admin
    # edit was collapsing to just the admin edit because this endpoint
    # only stamped last_modified_* and never grew revision_history).
    prev_items = list(existing.get("items") or [])
    rev_history = list(existing.get("revision_history") or [])
    rev_history.append({
        "revised_at": datetime.now(timezone.utc).isoformat(),
        "revised_by": current_user.get("user_id"),
        "revised_by_role": current_user.get("role"),
        "revised_by_name": (
            current_user.get("name")
            or current_user.get("email")
            or current_user.get("user_id")
        ),
        "previous_item_count": len(prev_items),
        "new_item_count": len(new_items),
        "previous_total_qty": sum(float(i.get("quantity") or 0) for i in prev_items),
        "new_total_qty": sum(float(i.get("quantity") or 0) for i in new_items),
        "reason": "put_endpoint_edit",
    })
    update_data["revision_history"] = rev_history

    # Task B.4 (Feb 2026): before overwriting items, snapshot the previous
    # items into indent_revisions so a wrong edit can be audited / rolled
    # back. Non-fatal.
    await _save_indent_revision(
        indent_id=indent_id,
        previous_items=prev_items,
        new_items=new_items,
        current_user=current_user,
        reason="update_endpoint",
    )

    await db.retailer_indents.update_one({"id": indent_id}, {"$set": update_data})

    # ORDER MATTERS: move plan entries owned by the OLD retailer over to
    # the NEW retailer FIRST, otherwise the sync pass below would see
    # stale lines under the old retailer (whose indents just moved away)
    # and drop them before they could migrate. Feb 2026.
    try:
        old_rid = existing.get("retailer_id")
        if old_rid and new_retailer_id and old_rid != new_retailer_id:
            plan_date = update_data["indent_date"]
            await _reassign_plan_lines_on_retailer_change(
                plan_date=plan_date,
                old_retailer_id=old_rid,
                new_retailer_id=new_retailer_id,
                new_retailer_name=new_retailer_name,
            )
    except Exception:
        import logging as _lg
        _lg.exception("plan-line reassignment on indent retailer change failed")

    # Reconcile dispatch_plans retailer entries with the retailer's current
    # indent items so the Bulk Invoice "please enter quantity" check only
    # flags plan lines that still match an active indent.
    try:
        await _sync_plan_lines_to_indent(
            plan_date=update_data["indent_date"],
            retailer_id=new_retailer_id,
        )
        if existing.get("retailer_id") and existing["retailer_id"] != new_retailer_id:
            await _sync_plan_lines_to_indent(
                plan_date=update_data["indent_date"],
                retailer_id=existing["retailer_id"],
            )
    except Exception:
        import logging as _lg
        _lg.exception("plan-line sync on indent update failed")

    return {"id": indent_id, "message": "Indent updated successfully", "new_status": new_status}


@router.post("/retailer-indents/{indent_id}/mark-items-done")
async def mark_indent_items_done(indent_id: str, input: dict, current_user: dict = Depends(get_current_user)):
    """Mark specific indent items as 'done' (supply complete, even if partial)
    
    Input format:
    {
        "done_items": [
            {"product_id": "xxx", "variant_id": "yyy"},
            ...
        ]
    }
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    existing = await db.retailer_indents.find_one({"id": indent_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Indent not found")
    
    done_items = input.get("done_items", [])
    if not done_items:
        return {"message": "No items to mark as done"}
    
    # Create a set of done item keys for quick lookup
    done_keys = {f"{item['product_id']}|{item.get('variant_id', '')}" for item in done_items}
    
    # Update items in the indent
    updated_items = []
    for item in existing.get("items", []):
        key = f"{item.get('product_id', '')}|{item.get('variant_id', '')}"
        item_copy = dict(item)
        if key in done_keys:
            item_copy["marked_done"] = True
        updated_items.append(item_copy)
    
    await db.retailer_indents.update_one(
        {"id": indent_id},
        {"$set": {"items": updated_items}}
    )
    
    return {"message": f"Marked {len(done_keys)} item(s) as done", "indent_id": indent_id}


@router.delete("/retailer-indents/{indent_id}")
async def delete_retailer_indent(indent_id: str, current_user: dict = Depends(get_current_user)):
    existing = await db.retailer_indents.find_one({"id": indent_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Indent not found")
    
    role = current_user.get("role")
    user_id = current_user.get("user_id")
    retailer_id = existing.get("retailer_id")
    
    # Retailers can only delete their own indents
    if role == "retailer" and retailer_id != user_id:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Delete permission rules for retailer-generated indents:
    #   - admin                    : allowed (all indents)
    #   - retailer (owner)         : allowed (checked above)
    #   - field_team (assigned FT) : allowed (verified via retailer.assigned_to)
    #   - staff, unassigned FT     : blocked
    is_retailer_generated = (
        existing.get("created_by_retailer") is True
        or existing.get("created_by_role") == "retailer"
    )
    if is_retailer_generated and role not in ("admin", "retailer"):
        allowed = False
        if role == "field_team" and retailer_id:
            # Verify this field team member is assigned to the indent's retailer
            assigned = await db.users.find_one(
                {"id": retailer_id, "role": "retailer", "assigned_to": user_id},
                {"_id": 0, "id": 1}
            )
            allowed = bool(assigned)
        if not allowed:
            raise HTTPException(
                status_code=403,
                detail="Only the retailer, their assigned field team member, or an admin can delete this indent."
            )
    
    # Check if there are any dispatches for this indent
    dispatches = await db.retailer_dispatches.find({"indent_id": indent_id}, {"_id": 0}).to_list(100)
    if len(dispatches) > 0:
        raise HTTPException(status_code=400, detail="Cannot delete indent with existing dispatches. Delete dispatches first.")

    # Soft-delete: snapshot the full doc into `deleted_indents` so an admin
    # or staff user can recover it from the 'Recently deleted' panel. The
    # id is preserved; `deleted_at` is stored as an aware UTC datetime so
    # the restore list query can scope to today/yesterday IST. The source
    # row is then removed from `retailer_indents` so it stops showing up
    # in indent listings, exports and operational joins.
    snapshot = {k: v for k, v in existing.items() if k != "_id"}
    snapshot["deleted_at"] = datetime.now(timezone.utc)
    # Look up the deleting user's name from `users` so the Recently Deleted
    # panel shows a human-readable name instead of the login email. Falls
    # back to the JWT's name/email if the lookup fails.
    deleter_name = current_user.get("name") or current_user.get("email")
    if user_id:
        _u = await db.users.find_one({"id": user_id}, {"_id": 0, "name": 1, "email": 1})
        if _u:
            deleter_name = _u.get("name") or _u.get("email") or deleter_name
    snapshot["deleted_by"] = {
        "user_id": user_id,
        "role": role,
        "name": deleter_name,
    }
    # Upsert on id so re-deleting a restored indent overwrites the old
    # snapshot cleanly (no duplicates in deleted_indents).
    await db.deleted_indents.replace_one({"id": indent_id}, snapshot, upsert=True)
    await db.retailer_indents.delete_one({"id": indent_id})

    # After the indent is gone, reconcile dispatch_plans so lines that no
    # longer have a matching indent item don't block Bulk Invoice. Feb 2026.
    try:
        plan_date = str(existing.get("indent_date") or "")[:10]
        if plan_date and retailer_id:
            await _sync_plan_lines_to_indent(plan_date=plan_date, retailer_id=retailer_id)
    except Exception:
        import logging as _lg
        _lg.exception("plan-line sync on indent delete failed")

    return {"message": "Indent deleted successfully", "soft_deleted": True}


@router.get("/retailer-indents/deleted-recent")
async def get_recently_deleted_retailer_indents(current_user: dict = Depends(get_current_user)):
    """
    Return the last 3 deleted indents from today or yesterday (IST), by
    `deleted_at` descending. Used by the admin/staff 'Recently deleted'
    panel on the indent page.

    Scope: admin and staff only. Field-team / retailer users cannot see
    other retailers' deleted indents.
    """
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Only admin or staff can view recently deleted indents")

    # Window = yesterday 00:00 IST → now, converted to UTC for Mongo.
    IST = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(IST)
    start_ist = (now_ist - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = start_ist.astimezone(timezone.utc)

    cursor = db.deleted_indents.find(
        {"deleted_at": {"$gte": start_utc}},
        {"_id": 0},
    ).sort("deleted_at", -1).limit(3)
    items = await cursor.to_list(3)
    # Motor returns BSON datetimes as tz-naive Python datetimes even though
    # they are UTC on the wire. Attach tz=UTC so the ISO string carries a
    # 'Z' / '+00:00' - without it, the browser interprets the naive string
    # as local time and the Recently Deleted panel shows the wrong IST
    # time for users not already in UTC.
    for it in items:
        da = it.get("deleted_at")
        if isinstance(da, datetime):
            if da.tzinfo is None:
                da = da.replace(tzinfo=timezone.utc)
            it["deleted_at"] = da.isoformat()
    return {"items": items}


@router.post("/retailer-indents/{indent_id}/restore")
async def restore_deleted_retailer_indent(indent_id: str, current_user: dict = Depends(get_current_user)):
    """
    Put a previously soft-deleted indent back into `retailer_indents`.

    Guard rails:
      * admin + staff only.
      * If an indent already exists in `retailer_indents` for the same
        retailer_id + indent_date, the restore is blocked with a 409 so
        we never create a duplicate operational row.
      * Each line's variant_id is re-checked against the current
        catalogue (`retailer_catalogue.variants` / `qc_packaging`); lines
        whose variant no longer resolves are flagged on the restored
        indent (`items[].unresolved_variant = true`) and the response
        lists them so the operator can clean up.
    """
    if current_user.get("role") not in ("admin", "staff"):
        raise HTTPException(status_code=403, detail="Only admin or staff can restore deleted indents")

    deleted = await db.deleted_indents.find_one({"id": indent_id}, {"_id": 0})
    if not deleted:
        raise HTTPException(status_code=404, detail="Deleted indent not found")

    retailer_id = deleted.get("retailer_id")
    indent_date = deleted.get("indent_date")

    # Duplicate guard — never shadow an existing row for the same
    # retailer + date.
    if retailer_id and indent_date:
        clash = await db.retailer_indents.find_one(
            {"retailer_id": retailer_id, "indent_date": indent_date},
            {"_id": 0, "id": 1, "indent_date": 1, "status": 1},
        )
        if clash:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": (
                        f"An indent already exists for this retailer on "
                        f"{indent_date} (status: {clash.get('status')}). "
                        "Restore blocked to prevent a duplicate."
                    ),
                    "existing_indent_id": clash.get("id"),
                    "retailer_id": retailer_id,
                    "indent_date": indent_date,
                },
            )

    # Re-check every item's variant against the current catalogue so
    # ghost pack sizes become visible instead of silently rolling into
    # DPR as 'Unknown Variant'.
    live_pkg_ids = {
        p["id"]
        for p in await db.qc_packaging.find({}, {"_id": 0, "id": 1}).to_list(5000)
        if p.get("id")
    }
    catalogue_by_pid = {
        c["product_id"]: c
        for c in await db.retailer_catalogue.find(
            {}, {"_id": 0, "product_id": 1, "variants": 1},
        ).to_list(5000) if c.get("product_id")
    }
    SYNTHETIC = {"unit_piece", "unit_packet"}

    unresolved_items = []
    new_items = []
    for item in deleted.get("items") or []:
        it = {**item}
        pid = it.get("product_id")
        vid = it.get("variant_id") or ""
        vname = (it.get("variant_name") or "").strip()
        cat = catalogue_by_pid.get(pid) or {}
        cat_variants = set(cat.get("variants") or [])
        # Lines created without an explicit pack size default to variant
        # name 'Kg' and an empty variant_id - the retailer order flow
        # accepts them. Treat those as resolved so the restore flag does
        # not fire a false positive.
        is_default_kg_line = (not vid) and vname.lower() == "kg"
        is_resolved = bool(
            is_default_kg_line
            or (
                vid and (
                    vid in SYNTHETIC
                    or (vid in live_pkg_ids and (not cat_variants or vid in cat_variants))
                )
            )
        )
        it["unresolved_variant"] = not is_resolved
        if not is_resolved:
            unresolved_items.append({
                "product_id": pid,
                "product_name": it.get("product_name"),
                "variant_id": vid,
                "variant_name": it.get("variant_name"),
                "quantity": it.get("quantity"),
            })
        new_items.append(it)

    # Build the row we re-insert — strip the deleted-metadata; preserve
    # everything else (status, timestamps, mrp, etc).
    restored = {k: v for k, v in deleted.items() if k not in ("deleted_at", "deleted_by")}
    restored["items"] = new_items
    restored["restored_at"] = datetime.now(timezone.utc).isoformat()
    restored["restored_by"] = current_user.get("user_id")

    await db.retailer_indents.insert_one(restored)
    await db.deleted_indents.delete_one({"id": indent_id})

    return {
        "message": "Indent restored",
        "indent_id": indent_id,
        "unresolved_items": unresolved_items,
    }

@router.get("/retailer-indents/previous/{retailer_id}")
async def get_previous_retailer_indent(retailer_id: str, current_user: dict = Depends(get_current_user)):
    """Get the most recent indent for a retailer to use as template"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Find the most recent indent for this retailer
    indent = await db.retailer_indents.find_one(
        {"retailer_id": retailer_id},
        {"_id": 0},
        sort=[("indent_date", -1), ("created_at", -1)]
    )
    
    if not indent:
        return {"indent": None, "message": "No previous indent found"}
    
    return {"indent": indent, "message": "Previous indent found"}

# ------------ RETAILER DISPATCHES ------------
@router.get("/retailer-dispatches")
async def get_retailer_dispatches(
    response: Response,
    retailer_id: str = None,
    start_date: str = None,
    end_date: str = None,
    limit: int = 200,
    page: int = 1,
    page_size: Optional[int] = None,
    exclude_deleted_invoice: bool = False,
    current_user: dict = Depends(get_current_user)
):
    query = {}
    if current_user["role"] == "retailer":
        query["retailer_id"] = current_user["user_id"]
    elif retailer_id:
        query["retailer_id"] = retailer_id
    
    # Date filtering for performance
    if start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = start_date
        if end_date:
            date_query["$lte"] = end_date + "T23:59:59"
        query["dispatch_date"] = date_query
    
    # User ask (Dec 2026): retailer-facing views must hide deleted-invoice
    # dispatches so their own charts (Weekly Orders / Earnings) don't
    # include cancelled business. Admin/staff listing still returns the
    # full set so operational re-invoicing flows still work, unless the
    # caller explicitly opts in via `exclude_deleted_invoice=true`.
    if current_user["role"] == "retailer" or exclude_deleted_invoice:
        deleted_dispatch_ids = await get_deleted_invoice_dispatch_ids(db)
        query = apply_deleted_invoice_filter(query, deleted_dispatch_ids)
    
    # Server-side pagination. page_size (when set) wins over limit; capped at 50000
    # to allow backup exports while preventing unbounded requests.
    effective_page_size = min(page_size if page_size is not None else limit, 50000)
    effective_page = max(page, 1)
    skip = (effective_page - 1) * effective_page_size
    
    total = await db.retailer_dispatches.count_documents(query)
    response.headers["X-Total-Count"] = str(total)
    response.headers["X-Page"] = str(effective_page)
    response.headers["X-Page-Size"] = str(effective_page_size)
    
    dispatches = await db.retailer_dispatches.find(query, {"_id": 0}).sort(
        "dispatch_date", -1
    ).skip(skip).limit(effective_page_size).to_list(effective_page_size)
    # Overlay canonical variant_name from qc_packaging so callers (admin
    # rejection modal, field team rejection dropdown) don't have to trust
    # stale snapshots pushed by Dispatch Planning auto-fill.
    await overlay_canonical_variant_names(dispatches)
    return dispatches

# ---- Double-submit protection for dispatch creation (support ticket #307976) ----------------
# A fast double click on "Create Dispatch & Generate Invoice" used to create two dispatches and
# two invoices for the same order. Three layers now stop that:
#   1. the page disables the buttons while a save runs (frontend);
#   2. every request carries an Idempotency-Key; a repeat of the same key replays the first
#      response (or gets 409 while the first is still running) instead of creating a second row;
#   3. even without a key, an IDENTICAL dispatch (same order, same lines and quantities) created
#      within DISPATCH_DEDUP_WINDOW_SECONDS of an existing one is refused with 409.
# Quantities above the ordered quantity are NOT blocked: staff legitimately supply extra.
DISPATCH_DEDUP_WINDOW_SECONDS = 120
_DISPATCH_INDENT_LOCKS = defaultdict(asyncio.Lock)


def _dispatch_item_signature(items) -> tuple:
    """Order-independent fingerprint of a dispatch: (product_id, variant_id, supplied_qty) per line."""
    sig = []
    for it in items or []:
        vid = it.get("variant_id") or it.get("indent_variant_id") or ""
        sig.append((str(it.get("product_id") or ""), str(vid), float(it.get("supplied_qty") or 0)))
    return tuple(sorted(sig))


async def _reject_recent_identical_dispatch(input: RetailerDispatchCreate):
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=DISPATCH_DEDUP_WINDOW_SECONDS)).isoformat()
    recent = await db.retailer_dispatches.find(
        {"indent_id": input.indent_id, "created_at": {"$gte": cutoff}},
        {"_id": 0, "id": 1, "items": 1},
    ).to_list(20)
    if not recent:
        return
    new_sig = _dispatch_item_signature([i.model_dump() for i in input.items])
    for d in recent:
        if _dispatch_item_signature(d.get("items")) == new_sig:
            raise HTTPException(
                status_code=409,
                detail=(
                    "An identical dispatch for this order was created a moment ago, so this one was not "
                    "saved again. Please check the Dispatches tab. If you really need a second identical "
                    "dispatch, wait two minutes and try again."
                ),
            )


# ---- Follow-up dispatches may only send what is still short (support ticket #309758) ---------
# A first dispatch can include extra quantity and substitutions, as before. Once an order has a
# dispatch, any later dispatch ("Dispatch Remaining") may only contain products that are still
# short, and no more than the remaining quantity. The check is per PRODUCT (ordered minus all
# supplied so far, in any variant), so variant substitutions in the first dispatch still count.
# Without this check, saving a form pre-filled with the day's full Dispatch Plan quantity re-sent
# items that had already gone out (Bagwan, 12 Nov).
_QTY_EPS = 1e-6


def _order_remaining_by_product_variant(indent: dict, dispatches: list) -> dict:
    """Return per-(product, variant) ordered / dispatched / remaining.

    The follow-up dispatch cap used to roll qty up per product so a staff
    could substitute 500g for 1kg on the second dispatch. The new policy
    (Feb 2026) locks the cap to the exact (product_id, variant_id) pair:
    if the indent asks for 10kg of 500g and 5kg of 1kg, the second dispatch
    can only top up each variant's own shortage. Items added from an
    uninvoiced plan line are handled separately in the caller and bypass
    this map entirely.
    """
    prods = {}
    for it in indent.get("items", []) or []:
        pid = it.get("product_id")
        if not pid:
            continue
        vid = it.get("variant_id") or ""
        key = (pid, vid)
        p = prods.setdefault(key, {
            "product_id": pid,
            "variant_id": vid,
            "product_name": it.get("product_name") or "",
            "variant_name": it.get("variant_name") or "",
            "ordered": 0.0, "open_ordered": 0.0, "dispatched": 0.0,
        })
        qty = float(it.get("quantity") or 0)
        p["ordered"] += qty
        if not it.get("marked_done"):
            p["open_ordered"] += qty
    for d in dispatches:
        for it in d.get("items", []) or []:
            pid = it.get("product_id")
            vid = it.get("variant_id") or ""
            key = (pid, vid)
            if key in prods:
                prods[key]["dispatched"] += float(it.get("supplied_qty") or 0)
    for p in prods.values():
        p["remaining"] = max(0.0, min(p["ordered"] - p["dispatched"], p["open_ordered"]))
    return prods


def _order_remaining_by_product(indent: dict, dispatches: list) -> dict:
    prods = {}
    for it in indent.get("items", []) or []:
        pid = it.get("product_id")
        if not pid:
            continue
        p = prods.setdefault(pid, {"product_id": pid, "product_name": it.get("product_name") or "",
                                   "ordered": 0.0, "open_ordered": 0.0, "dispatched": 0.0})
        qty = float(it.get("quantity") or 0)
        p["ordered"] += qty
        if not it.get("marked_done"):
            p["open_ordered"] += qty
    for d in dispatches:
        for it in d.get("items", []) or []:
            pid = it.get("product_id")
            if pid in prods:
                prods[pid]["dispatched"] += float(it.get("supplied_qty") or 0)
    for p in prods.values():
        p["remaining"] = max(0.0, min(p["ordered"] - p["dispatched"], p["open_ordered"]))
    return prods


async def _enforce_followup_dispatch_limits(input: RetailerDispatchCreate):
    existing = await db.retailer_dispatches.find({"indent_id": input.indent_id}, {"_id": 0}).to_list(200)
    if not existing:
        return  # first dispatch: unchanged rules (extra qty and substitutions allowed)
    indent = await db.retailer_indents.find_one({"id": input.indent_id}, {"_id": 0})
    if not indent:
        return  # the normal 404 happens later

    # Items that came from an uninvoiced plan line bypass the per-(product,
    # variant) indent cap and are checked against their plan's remaining qty
    # in `_enforce_plan_line_caps` instead. Everything else goes through the
    # strict per-(product, variant) check below.
    plan_items = [it for it in input.items if getattr(it, "from_plan_line", False)]
    normal_items = [it for it in input.items if not getattr(it, "from_plan_line", False)]

    await _enforce_plan_line_caps(input, plan_items)

    if not normal_items:
        return

    prods = _order_remaining_by_product_variant(indent, existing)
    new_totals, names = {}, {}
    for it in normal_items:
        q = float(it.supplied_qty or 0)
        if q <= 0:
            continue
        key = (it.product_id, it.variant_id or "")
        new_totals[key] = new_totals.get(key, 0.0) + q
        names[key] = (it.product_name, it.variant_name or "")
    problems = []
    for key, q in new_totals.items():
        p = prods.get(key)
        pname, vname = names.get(key, ("", ""))
        label = f"{pname}" + (f" ({vname})" if vname else "")
        if p is None:
            problems.append(f"{label}: not on this order")
        elif p["remaining"] <= _QTY_EPS:
            problems.append(f"{label}: already fully supplied")
        elif q > p["remaining"] + _QTY_EPS:
            rem = round(p["remaining"], 2)
            problems.append(f"{label}: only {rem:g} remaining, you entered {round(q, 2):g}")
    if problems:
        shown = "; ".join(problems[:8]) + (f"; and {len(problems) - 8} more" if len(problems) > 8 else "")
        raise HTTPException(
            status_code=409,
            detail=(
                "This order already has a dispatch. A later dispatch can only include items that are "
                "still short, up to the remaining quantity for each product + variant, so nothing is "
                f"sent twice. Please correct: {shown}."
            ),
        )


async def _enforce_plan_line_caps(input: RetailerDispatchCreate, plan_items: list):
    """Items added via 'Add uninvoiced item' bypass the indent cap but must
    still not exceed the plan's remaining qty for that (date, retailer,
    product, variant). The plan's `planned_qty` minus everything already
    supplied today (any dispatch) for that retailer + variant is the ceiling.
    Feb 2026."""
    if not plan_items:
        return
    indent = await db.retailer_indents.find_one({"id": input.indent_id}, {"_id": 0})
    if not indent:
        return
    plan_date = str(indent.get("indent_date") or "")[:10]
    if not plan_date:
        return

    # Group requested qty per (source_retailer_id, product_id, variant_id)
    wanted: dict = {}
    labels: dict = {}
    for it in plan_items:
        src_rid = it.source_plan_retailer_id or indent.get("retailer_id")
        key = (src_rid, it.product_id, it.variant_id or it.source_plan_variant_id or "")
        wanted[key] = wanted.get(key, 0.0) + float(it.supplied_qty or 0)
        labels[key] = (it.product_name or "", it.variant_name or it.source_plan_variant_name or "")

    problems = []
    for (src_rid, pid, vid), req_qty in wanted.items():
        plan_doc = await db.dispatch_plans.find_one(
            {"plan_date": plan_date, "product_id": pid}, {"_id": 0, "retailers": 1},
        )
        if not plan_doc:
            pname, vname = labels[(src_rid, pid, vid)]
            problems.append(f"{pname} ({vname}): no plan found for this date")
            continue
        planned = 0.0
        for r in (plan_doc.get("retailers") or []):
            if r.get("retailer_id") != src_rid:
                continue
            if (r.get("variant_id") or "") != vid and (r.get("variant") or "") != labels[(src_rid, pid, vid)][1]:
                continue
            planned += float(r.get("planned_qty") or 0)

        # Already supplied against this plan line = sum of supplied_qty for
        # the same (date, source retailer, product, variant) across ALL
        # dispatches for THAT retailer today, plus any plan-line items on
        # OTHER dispatches that point back to this source retailer.
        already = 0.0
        day_dispatches = await db.retailer_dispatches.find(
            {"dispatch_date": {"$regex": f"^{plan_date}"}},
            {"_id": 0, "retailer_id": 1, "items": 1},
        ).to_list(5000)
        for d in day_dispatches:
            for di in d.get("items", []) or []:
                if di.get("product_id") != pid:
                    continue
                if (di.get("variant_id") or "") != vid:
                    continue
                # Either a direct supply by the source retailer, or a plan-
                # line move from the source retailer to someone else.
                if d.get("retailer_id") == src_rid and not di.get("from_plan_line"):
                    already += float(di.get("supplied_qty") or 0)
                elif di.get("from_plan_line") and di.get("source_plan_retailer_id") == src_rid:
                    already += float(di.get("supplied_qty") or 0)

        remaining = planned - already
        pname, vname = labels[(src_rid, pid, vid)]
        label = f"{pname}" + (f" ({vname})" if vname else "")
        if remaining <= _QTY_EPS:
            problems.append(f"{label}: no uninvoiced qty left on the plan")
        elif req_qty > remaining + _QTY_EPS:
            problems.append(f"{label}: only {round(remaining, 2):g} left on the plan, you entered {round(req_qty, 2):g}")

    if problems:
        shown = "; ".join(problems[:8]) + (f"; and {len(problems) - 8} more" if len(problems) > 8 else "")
        raise HTTPException(
            status_code=409,
            detail=f"Plan-line additions are over the remaining planned qty. Please correct: {shown}.",
        )


async def _reassign_plan_lines_to_receiving_retailer(input: RetailerDispatchCreate, receiving_retailer_id: str, plan_date: str):
    """When an 'Add uninvoiced item' line is actually dispatched, move the
    matching retailer entry in dispatch_plans from the source retailer to
    the receiving retailer so the plan reflects reality going forward.

    Idempotent: the same source entry is moved once per (plan_date, product,
    variant). The MRP and planned_qty are preserved; indent_qty is zeroed on
    the destination side because the receiving indent doesn't have a line
    for this variant. Feb 2026."""
    moves = {}
    for it in input.items:
        if not getattr(it, "from_plan_line", False):
            continue
        src_rid = it.source_plan_retailer_id
        if not src_rid or src_rid == receiving_retailer_id:
            continue
        key = (it.product_id, it.variant_id or it.source_plan_variant_id or "")
        moves[key] = {
            "src_rid": src_rid,
            "variant_name": it.variant_name or it.source_plan_variant_name or "",
            "mrp": float(it.mrp or 0),
            "qty": float(it.supplied_qty or 0),
        }

    for (pid, vid), info in moves.items():
        plan_doc = await db.dispatch_plans.find_one(
            {"plan_date": plan_date, "product_id": pid}, {"_id": 0, "id": 1, "retailers": 1},
        )
        if not plan_doc:
            continue
        retailers = list(plan_doc.get("retailers") or [])
        src_entry = None
        src_idx = None
        for idx, r in enumerate(retailers):
            if r.get("retailer_id") != info["src_rid"]:
                continue
            if (r.get("variant_id") or "") == vid or (r.get("variant") or "") == info["variant_name"]:
                src_entry = r
                src_idx = idx
                break
        if src_entry is None:
            continue

        # Look up the receiving retailer's display name.
        recv = await db.users.find_one({"id": receiving_retailer_id}, {"_id": 0, "name": 1, "company_name": 1})
        recv_name = (recv.get("company_name") if recv else None) or (recv.get("name") if recv else None) or "Unknown"

        new_entry = dict(src_entry)
        new_entry["retailer_id"] = receiving_retailer_id
        new_entry["retailer_name"] = recv_name
        new_entry["indent_qty"] = 0
        # Drop the per-variant indent breakdown from the source entry; the
        # moved line is a fresh allocation under the receiving retailer.
        new_entry["variant_indents"] = None

        # Remove the source entry and append the new one. If a matching
        # destination entry already exists (receiving retailer + variant),
        # merge the planned qty instead of inserting a duplicate.
        del retailers[src_idx]
        merged = False
        for r in retailers:
            if r.get("retailer_id") != receiving_retailer_id:
                continue
            if (r.get("variant_id") or "") == vid or (r.get("variant") or "") == info["variant_name"]:
                r["planned_qty"] = float(r.get("planned_qty") or 0) + float(new_entry.get("planned_qty") or 0)
                merged = True
                break
        if not merged:
            retailers.append(new_entry)

        await db.dispatch_plans.update_one(
            {"plan_date": plan_date, "product_id": pid},
            {"$set": {"retailers": retailers, "updated_at": datetime.now(timezone.utc).isoformat()}},
        )


async def _sync_plan_lines_to_indent(plan_date: str, retailer_id: str):
    """Reconcile dispatch_plans retailer entries with the retailer's active
    indent items on a given date. Called after an indent is edited or
    deleted so stale plan lines don't block Bulk Invoice.

    Rule (Feb 2026 fix):
      * Match on (retailer_id, product_id) ONLY, variant_id is ignored.
        The indent's variant (ordered size, e.g. "Packets") and the plan
        row's variant (allocated pack size, e.g. "200 gm Packet") are
        two different fields — comparing them wiped valid Auto-Allocated
        plan rows. We now keep the plan row as long as the retailer has
        ANY active indent item for that product on that date.
      * Plan docs that lose all retailers stay in place; the save endpoint
        runs an orphan cleanup pass.

    Non-fatal: a reconcile failure must never block the indent write.
    """
    active_pids: set = set()
    async for idnt in db.retailer_indents.find(
        {"retailer_id": retailer_id, "indent_date": plan_date},
        {"_id": 0, "items": 1},
    ):
        for it in (idnt.get("items") or []):
            pid = it.get("product_id") or ""
            if not pid:
                continue
            qty = float(it.get("quantity") or 0)
            if qty <= 0:
                continue
            active_pids.add(pid)

    plans = await db.dispatch_plans.find(
        {"plan_date": plan_date},
        {"_id": 0, "id": 1, "product_id": 1, "retailers": 1},
    ).to_list(5000)
    now = datetime.now(timezone.utc).isoformat()
    for p in plans:
        pid = p.get("product_id") or ""
        retailers = list(p.get("retailers") or [])
        keep = []
        changed = False
        for r in retailers:
            if r.get("retailer_id") != retailer_id:
                keep.append(r)
                continue
            # Variant-agnostic: keep the row when the retailer still has
            # this product on an active indent for the date, regardless
            # of which pack size the plan allocated.
            if pid in active_pids:
                keep.append(r)
            else:
                changed = True
        if changed:
            await db.dispatch_plans.update_one(
                {"plan_date": plan_date, "product_id": pid},
                {"$set": {"retailers": keep, "updated_at": now}},
            )




async def _reassign_plan_lines_on_retailer_change(plan_date: str, old_retailer_id: str, new_retailer_id: str, new_retailer_name: str):
    """Walk every dispatch_plan doc on `plan_date` and move any retailer
    entry owned by `old_retailer_id` to `new_retailer_id`. Rows for other
    retailers are untouched. If the destination retailer already has a
    matching (variant) row, their planned_qty is added. Idempotent.
    Feb 2026."""
    plan_docs = await db.dispatch_plans.find({"plan_date": plan_date}, {"_id": 0}).to_list(5000)
    for doc in plan_docs:
        retailers = list(doc.get("retailers") or [])
        to_move = [r for r in retailers if r.get("retailer_id") == old_retailer_id]
        if not to_move:
            continue
        kept = [r for r in retailers if r.get("retailer_id") != old_retailer_id]
        for src in to_move:
            new_entry = dict(src)
            new_entry["retailer_id"] = new_retailer_id
            new_entry["retailer_name"] = new_retailer_name
            vid = src.get("variant_id") or ""
            vname = src.get("variant") or ""
            # Merge into an existing destination entry when the variant matches.
            merged = False
            for r in kept:
                if r.get("retailer_id") != new_retailer_id:
                    continue
                if (r.get("variant_id") or "") == vid or (r.get("variant") or "") == vname:
                    r["planned_qty"] = float(r.get("planned_qty") or 0) + float(new_entry.get("planned_qty") or 0)
                    merged = True
                    break
            if not merged:
                kept.append(new_entry)
        await db.dispatch_plans.update_one(
            {"plan_date": plan_date, "product_id": doc.get("product_id")},
            {"$set": {"retailers": kept, "updated_at": datetime.now(timezone.utc).isoformat()}},
        )


@router.get("/retailer-indents/{indent_id}/remaining")
async def get_retailer_indent_remaining(indent_id: str, current_user: dict = Depends(get_current_user)):
    """Per-product ordered / dispatched / remaining for an order (used by Dispatch Remaining)."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can view this")
    indent = await db.retailer_indents.find_one({"id": indent_id}, {"_id": 0})
    if not indent:
        raise HTTPException(status_code=404, detail="Indent not found")
    existing = await db.retailer_dispatches.find({"indent_id": indent_id}, {"_id": 0}).to_list(200)
    prods = _order_remaining_by_product(indent, existing)
    return {
        "indent_id": indent_id,
        "has_dispatches": bool(existing),
        "products": [
            {"product_id": p["product_id"], "product_name": p["product_name"],
             "ordered": p["ordered"], "dispatched": p["dispatched"], "remaining": p["remaining"]}
            for p in prods.values()
        ],
    }


@router.post("/retailer-dispatches")
async def create_retailer_dispatch(
    input: RetailerDispatchCreate,
    current_user: dict = Depends(get_current_user),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can create dispatches")

    claim_id = None
    if idempotency_key:
        claim_id = f"{current_user.get('user_id')}:{idempotency_key}"[:200]
        try:
            await db.dispatch_idempotency.insert_one(
                {"_id": claim_id, "status": "in_progress", "created_at": datetime.now(timezone.utc)}
            )
        except DuplicateKeyError:
            cached = await db.dispatch_idempotency.find_one({"_id": claim_id})
            if cached and cached.get("response"):
                return cached["response"]  # same click repeated: replay the first answer
            raise HTTPException(
                status_code=409,
                detail="This dispatch is already being saved. Please wait a moment and check the Dispatches tab.",
            )

    try:
        async with _DISPATCH_INDENT_LOCKS[input.indent_id]:
            await _reject_recent_identical_dispatch(input)  # friendly message for a double click
            await _enforce_followup_dispatch_limits(input)  # later dispatches: only what is still short
            result = await _create_retailer_dispatch_impl(input, current_user)
            # After the dispatch is persisted, move any plan lines that were
            # borrowed from another retailer over to the receiving retailer
            # so the Dispatch Planning view stays truthful. Non-fatal: a
            # move failure must never roll back the dispatch itself. Feb 2026.
            try:
                indent_doc = await db.retailer_indents.find_one({"id": input.indent_id}, {"_id": 0, "retailer_id": 1, "indent_date": 1})
                if indent_doc:
                    await _reassign_plan_lines_to_receiving_retailer(
                        input,
                        indent_doc["retailer_id"],
                        str(indent_doc.get("indent_date") or "")[:10],
                    )
            except Exception:
                import logging as _lg
                _lg.exception("plan-line reassignment after dispatch failed")
    except BaseException:
        if claim_id:
            await db.dispatch_idempotency.delete_one({"_id": claim_id})  # a failed save may be retried
        raise
    if claim_id:
        await db.dispatch_idempotency.update_one(
            {"_id": claim_id}, {"$set": {"status": "done", "response": result}}
        )
    return result


async def _create_retailer_dispatch_impl(input: RetailerDispatchCreate, current_user: dict):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can create dispatches")
    
    # Get indent
    indent = await db.retailer_indents.find_one({"id": input.indent_id})
    if not indent:
        raise HTTPException(status_code=404, detail="Indent not found")

    # GUARD: a dispatch dated differently from its order silently uses up that order's
    # items (remaining quantities are counted across ALL dispatches of an indent), hiding
    # them from the order's own dispatch day. Require an explicit confirmation.
    _indent_day = str(indent.get("indent_date", ""))[:10]
    _dispatch_day = (input.dispatch_date.isoformat() if hasattr(input.dispatch_date, "isoformat") else str(input.dispatch_date))[:10]
    if _indent_day and _dispatch_day != _indent_day and not input.allow_date_mismatch:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Dispatch date {_dispatch_day} differs from the order date {_indent_day}. "
                f"Saving it would use up that order's items. Create an order for {_dispatch_day} "
                f"first, or confirm to continue."
            ),
        )
    
    # Get retailer info for commission
    retailer = await db.users.find_one({"id": indent["retailer_id"]}, {"_id": 0})
    commission = retailer.get("commission_percentage", 0) if retailer else 0
    
    # Calculate totals
    total_mrp_value = 0
    items_with_totals = []
    for item in input.items:
        item_dict = item.model_dump()
        item_dict["total_value"] = item.supplied_qty * item.mrp
        total_mrp_value += item_dict["total_value"]
        items_with_totals.append(item_dict)
    
    net_payable = total_mrp_value * (1 - commission / 100)
    
    dispatch = RetailerDispatch(
        indent_id=input.indent_id,
        retailer_id=indent["retailer_id"],
        retailer_name=indent["retailer_name"],
        dispatch_date=input.dispatch_date,
        items=items_with_totals,
        total_mrp_value=round(total_mrp_value, 2),
        commission_percentage=commission,
        net_payable=round(net_payable, 2),
        transport_charges=input.transport_charges or 0,
        dispatched_by=current_user["user_id"],
        invoice_number=None,  # Invoice created separately
        remarks=input.remarks
    )
    
    doc = dispatch.model_dump()
    dispatch_date_str = doc["dispatch_date"].isoformat() if hasattr(doc["dispatch_date"], 'isoformat') else str(doc["dispatch_date"])
    doc["dispatch_date"] = dispatch_date_str
    doc["created_at"] = doc["created_at"].isoformat()
    
    await db.retailer_dispatches.insert_one(doc)
    
    # Update indent status based on dispatch completeness
    # Get all dispatches for this indent
    all_dispatches = await db.retailer_dispatches.find({"indent_id": input.indent_id}, {"_id": 0}).to_list(100)
    
    # Calculate total dispatched per product using product_id + variant_id for precise matching
    total_dispatched_precise = {}  # key: product_id_variant_id
    total_dispatched_product = {}  # key: product_id only (fallback)
    for d in all_dispatches:
        for item in d.get('items', []):
            product_id = item.get('product_id', '')
            variant_id = item.get('variant_id') or item.get('indent_variant_id') or ''
            # Precise key
            precise_key = f"{product_id}_{variant_id}"
            total_dispatched_precise[precise_key] = total_dispatched_precise.get(precise_key, 0) + item.get('supplied_qty', 0)
            # Fallback key
            total_dispatched_product[product_id] = total_dispatched_product.get(product_id, 0) + item.get('supplied_qty', 0)
    
    # Check if fully dispatched - use precise matching
    fully_dispatched = True
    for item in indent.get('items', []):
        product_id = item.get('product_id', '')
        variant_id = item.get('variant_id', '')
        precise_key = f"{product_id}_{variant_id}"
        # Try precise key first, fallback to product-only
        dispatched = total_dispatched_precise.get(precise_key, total_dispatched_product.get(product_id, 0))
        if dispatched < item.get('quantity', 0):
            fully_dispatched = False
            break
    
    new_status = "dispatched" if fully_dispatched else "partial"
    await db.retailer_indents.update_one(
        {"id": input.indent_id},
        {"$set": {"status": new_status}}
    )
    
    # AUTO-SYNC: If stock is already closed for this date, recalculate dispatches
    dispatch_date_only = dispatch_date_str[:10]
    closed_status_exists = await db.daily_stock_status.find_one({
        "date": dispatch_date_only,
        "status": "closed"
    })
    
    stock_synced = False
    if closed_status_exists:
        try:
            # Import and call the recalculate function
            from routes.dashboard_analytics import recalculate_dispatches_for_date
            result = await recalculate_dispatches_for_date(dispatch_date_only)
            stock_synced = True
            logger.info(f"Auto-synced stock status for {dispatch_date_only} after retailer dispatch creation")
        except Exception as e:
            logger.error(f"Failed to auto-sync stock status for {dispatch_date_only}: {e}")
    
    return {"id": dispatch.id, "message": "Dispatch created successfully", "stock_synced": stock_synced}


# ============================================================================
# BULK DISPATCH + INVOICE for a zone (user request Msg 579, refined Msg 585)
# ============================================================================
# One-shot shortcut: for every selected indent in the Zone header, create a
# dispatch + invoice for ONLY the quantities planned in `dispatch_plans` for
# that retailer on the dispatch_date. MRP is taken from the plan row (falling
# back to today's daily_mrp, then the latest-known MRP) so staff never lose
# the prices they tuned in Dispatch Planning.
#
# Matching rule (confirmed with the user): plan line `retailers[].retailer_id`
# must equal the indent's retailer_id, and the plan row's product_id +
# `retailers[].variant` must also appear on the indent. Plan products that
# aren't on the indent are silently skipped so a stale plan can't push a
# "not on this order" 409 through the followup-dispatch limits.
#
# Partial + subsequent invoicing:
#   remaining_to_dispatch = planned_qty  -  already_invoiced_qty_today
# capped by the indent's own remaining (indent_qty - already_dispatched for
# this indent) so we never double-dispatch. If `remaining_to_dispatch <= 0`
# the indent is reported as "skipped" with a readable reason. Rows that were
# already partially dispatched/invoiced are therefore eligible again as soon
# as the plan is topped up.
class BulkDispatchInvoiceInput(BaseModel):
    indent_ids: List[str]
    dispatch_date: datetime


async def _append_dispatch_to_invoice(
    existing_inv: dict,
    new_dispatch_id: str,
    new_items: list,
    retailer_id: str,
) -> dict:
    """Append `new_items` (from a just-created dispatch) to an invoice that
    already exists for this (retailer, date). Keeps the invoice_number,
    extends dispatch_ids, merges items, re-computes gross/commission/net
    totals using the retailer's current commission %. Returns a dict
    matching the shape `create_retailer_invoice` returns so the bulk loop
    can treat both code paths identically. Feb 2026.
    """
    existing_items = list(existing_inv.get("items") or [])
    merged_items = existing_items + list(new_items or [])
    gross_value = round(sum(float(it.get("total_value") or 0) for it in merged_items), 2)

    retailer = await db.users.find_one({"id": retailer_id}, {"_id": 0, "commission_percentage": 1})
    commission_pct = float((retailer or {}).get("commission_percentage") or existing_inv.get("commission_percentage") or 0)
    commission_amount = round(gross_value * commission_pct / 100.0, 2)
    net_payable = round(gross_value - commission_amount, 2)

    dispatch_ids = list(existing_inv.get("dispatch_ids") or [])
    if new_dispatch_id and new_dispatch_id not in dispatch_ids:
        dispatch_ids.append(new_dispatch_id)

    update_set = {
        "items": merged_items,
        "dispatch_ids": dispatch_ids,
        "total_mrp_value": gross_value,
        "gross_value": gross_value,
        "commission_percentage": commission_pct,
        "commission_amount": commission_amount,
        "net_payable": net_payable,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "has_bulk_append": True,
    }
    await db.retailer_invoices.update_one({"id": existing_inv["id"]}, {"$set": update_set})
    return {
        "id": existing_inv["id"],
        "invoice_number": existing_inv.get("invoice_number"),
        "net_payable": net_payable,
        "final_payable": net_payable,
        "appended": True,
    }



@router.post("/retailer-indents/bulk-dispatch-invoice")
async def bulk_dispatch_and_invoice(
    input: BulkDispatchInvoiceInput,
    current_user: dict = Depends(get_current_user),
):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can bulk dispatch")

    if not input.indent_ids:
        raise HTTPException(status_code=400, detail="At least one indent is required")

    dispatch_date_str = (
        input.dispatch_date.isoformat() if hasattr(input.dispatch_date, "isoformat") else str(input.dispatch_date)
    )
    dispatch_day = dispatch_date_str[:10]

    # Pre-load MRP fallbacks (same source as the single-dispatch modal):
    # 1) exact-day map  2) latest-known any-date map (products not priced today).
    today_mrp = {}
    async for e in db.daily_mrp.find({"date": dispatch_day}, {"_id": 0, "product_id": 1, "variant_id": 1, "mrp": 1}):
        today_mrp[f"{e.get('product_id')}_{e.get('variant_id') or ''}"] = float(e.get("mrp") or 0)

    latest_mrp_pipeline = [
        {"$sort": {"date": -1}},
        {"$group": {
            "_id": {"pid": "$product_id", "vid": {"$ifNull": ["$variant_id", ""]}},
            "mrp": {"$first": "$mrp"},
        }},
    ]
    latest_mrp = {}
    async for row in db.daily_mrp.aggregate(latest_mrp_pipeline):
        k = f"{row['_id']['pid']}_{row['_id']['vid']}"
        latest_mrp[k] = float(row.get("mrp") or 0)

    def _lookup_mrp(product_id: str, variant_id: str) -> float:
        key = f"{product_id}_{variant_id or ''}"
        return today_mrp.get(key) or latest_mrp.get(key) or 0.0

    # Pre-load every dispatch_plan doc for this day once. Each doc holds its
    # `retailers` list; we slice per-retailer below so the plan collection is
    # only touched once per bulk request.
    plans_today = await db.dispatch_plans.find({"plan_date": dispatch_day}, {"_id": 0}).to_list(5000)

    # Pre-build the set of (retailer_id, product_id) pairs coming from
    # active indents in THIS bulk request. The "please enter quantity"
    # check and the per-retailer plan loop both use this to ignore stale
    # plan lines whose retailer no longer has the product on an active
    # indent for the date. Feb 2026.
    requested_indents: list[dict] = await db.retailer_indents.find(
        {"id": {"$in": list(input.indent_ids)}, "indent_date": dispatch_day},
        {"_id": 0, "id": 1, "retailer_id": 1, "items": 1},
    ).to_list(5000)
    # (retailer_id, product_id) with qty > 0 in an active indent in the request.
    active_rid_pid: set[tuple[str, str]] = set()
    indent_products_by_retailer: dict[str, set[str]] = {}
    request_products: set[str] = set()
    for idnt in requested_indents:
        rid = idnt.get("retailer_id") or ""
        if not rid:
            continue
        for it in (idnt.get("items") or []):
            pid = it.get("product_id") or ""
            if not pid:
                continue
            qty = float(it.get("quantity") or 0)
            if qty <= 0:
                continue
            active_rid_pid.add((rid, pid))
            indent_products_by_retailer.setdefault(rid, set()).add(pid)
            request_products.add(pid)

    # Hard-block guard: only check products that appear (quantity > 0) in
    # ACTIVE indents for the retailers included in this bulk request.
    # A plan doc with 0 qty for a product nobody has on their indent today
    # no longer blocks Bulk Invoice; a product that IS on an indent but
    # whose plan line has 0 qty (and isn't marked "Not available") still
    # does. User ask, Feb 2026.
    unresolved_products: list[str] = []
    for p in plans_today:
        pid = p.get("product_id") or ""
        if not pid or pid not in request_products:
            continue  # product not on any active indent in this bulk run
        if p.get("not_available"):
            continue
        variants = p.get("variants") or []
        planned_total = sum(float(v.get("planned_qty") or 0) for v in variants) if variants \
            else float(p.get("planned_total_qty") or 0)
        if planned_total <= 0:
            unresolved_products.append(p.get("product_name") or pid or "?")
    if unresolved_products:
        # De-dupe while preserving order so the error is stable.
        seen = set()
        unique_names = []
        for n in unresolved_products:
            if n not in seen:
                seen.add(n)
                unique_names.append(n)
        preview = ", ".join(unique_names[:5])
        extra = f" and {len(unique_names) - 5} more" if len(unique_names) > 5 else ""
        raise HTTPException(
            status_code=400,
            detail=(
                "Please enter quantity in Dispatch Planning or tick \"Not available\" for: "
                f"{preview}{extra}. Then retry Bulk Invoice."
            ),
        )

    results = []
    for indent_id in input.indent_ids:
        indent = await db.retailer_indents.find_one({"id": indent_id}, {"_id": 0})
        if not indent:
            results.append({
                "indent_id": indent_id, "retailer_id": None, "retailer_name": None,
                "status": "failed", "dispatch_id": None, "invoice_number": None,
                "error": "Indent not found",
            })
            continue

        retailer_id = indent.get("retailer_id")
        retailer_name = indent.get("retailer_name")

        # 0) Per-indent duplicate guard (Task B.5, Feb 2026).
        #    We used to skip the whole indent when ANY invoice existed for
        #    this retailer on the dispatch day. That dropped a second
        #    same-day indent on the floor. The new rule is per-indent: if
        #    THIS indent already has a dispatch, skip; otherwise proceed.
        #    A second same-day indent therefore still gets its own
        #    dispatch + invoice, so staff can split one retailer's order
        #    across two indent records on the same day.
        existing_dispatch_for_indent = await db.retailer_dispatches.find_one(
            {"indent_id": indent_id},
            {"_id": 0, "id": 1, "invoice_number": 1},
        )
        if existing_dispatch_for_indent:
            results.append({
                "indent_id": indent_id, "retailer_id": retailer_id, "retailer_name": retailer_name,
                "status": "skipped",
                "dispatch_id": existing_dispatch_for_indent.get("id"),
                "invoice_id": None,
                "invoice_number": existing_dispatch_for_indent.get("invoice_number"),
                "net_payable": None,
                "final_payable": None,
                "error": (
                    f"Indent already has a dispatch "
                    f"({existing_dispatch_for_indent.get('invoice_number') or existing_dispatch_for_indent.get('id')[:8]}). Skipped."
                ),
            })
            continue

        # 1) Collect every plan row for THIS retailer today. Rows stay keyed
        #    by their plan variant (so we can honour the planner's per-variant
        #    MRP), but all the "how much is still due" aggregates are keyed by
        #    product_id ONLY. The planner's Auto-Allocate assigns the pool
        #    variant (e.g. "500+ gm"), which often differs from the indent's
        #    variant ("Pieces", "Packets", "50 gm Packet", multi-variant
        #    indents), so matching by variant_name would silently drop valid
        #    plan rows (iteration_91 HIGH bug).
        #
        # We ALSO skip plan entries whose product isn't on this retailer's
        # active indent on this date — those lines are now considered
        # stale (the indent was edited/deleted). Feb 2026 user ask.
        plan_entries: list[dict] = []
        retailer_indent_pids = indent_products_by_retailer.get(retailer_id, set())
        for p in plans_today:
            if p.get("not_available"):
                continue
            pid = p.get("product_id") or ""
            if not pid:
                continue
            if pid not in retailer_indent_pids:
                continue  # stale plan line, no longer on this retailer's indent
            for r in (p.get("retailers") or []):
                if r.get("retailer_id") != retailer_id:
                    continue
                qty = float(r.get("planned_qty") or 0)
                if qty <= 0:
                    continue
                plan_entries.append({
                    "product_id": pid,
                    "product_name": p.get("product_name") or "",
                    "variant_id": r.get("variant_id") or None,
                    "variant_name": r.get("variant"),
                    "planned_qty": qty,
                    "plan_mrp": float(r.get("mrp") or 0),
                })

        if not plan_entries:
            results.append({
                "indent_id": indent_id, "retailer_id": retailer_id, "retailer_name": retailer_name,
                "status": "skipped", "dispatch_id": None, "invoice_number": None,
                "error": f"No dispatch plan found for this retailer on {dispatch_day}",
            })
            continue

        # Total planned qty per product_id (plan can carry multi-variant lines).
        planned_total_by_pid: dict[str, float] = {}
        for pe in plan_entries:
            planned_total_by_pid[pe["product_id"]] = planned_total_by_pid.get(pe["product_id"], 0.0) + pe["planned_qty"]

        # 2) Indent qty per product_id, plus the first indent item we saw for
        #    each product (used for indent_variant_id / product_name on the
        #    dispatch line so down-stream variant tracking stays intact).
        indent_qty_by_pid: dict[str, float] = {}
        indent_item_by_pid: dict[str, dict] = {}
        for it in (indent.get("items") or []):
            pid = it.get("product_id") or ""
            if not pid:
                continue
            indent_qty_by_pid[pid] = indent_qty_by_pid.get(pid, 0.0) + float(it.get("quantity") or 0)
            if pid not in indent_item_by_pid:
                indent_item_by_pid[pid] = it

        # 3) Already-invoiced qty for this retailer on this day, keyed by
        #    product_id (variant-agnostic so variant swaps don't double-count).
        invoiced_by_pid: dict[str, float] = {}
        async for inv in db.retailer_invoices.find(
            {"retailer_id": retailer_id},
            {"_id": 0, "invoice_date": 1, "items": 1, "status": 1},
        ):
            inv_day = str(inv.get("invoice_date") or "")[:10]
            if inv_day != dispatch_day:
                continue
            for it in (inv.get("items") or []):
                pid = it.get("product_id") or ""
                if not pid:
                    continue
                raw = it.get("supplied_qty") if it.get("supplied_qty") is not None else it.get("quantity")
                invoiced_by_pid[pid] = invoiced_by_pid.get(pid, 0.0) + float(raw or 0)

        # (Prior iteration also fetched `retailer_dispatches` to cap by
        # `indent_qty - dispatched`, but the plan-driven rule means we no
        # longer need that cap, so that extra Mongo roundtrip was removed.)

        # 5) Compute the dispatch budget per product_id — **plan-driven**.
        #    budget = planned_total − already-invoiced for this (retailer, day,
        #    product). The indent quantity is intentionally NOT a cap here:
        #    the user ask is that the invoice honours whatever qty the
        #    planner entered in Dispatch Planning, even when it exceeds the
        #    retailer's original indent (over-supply / partial-supply are the
        #    planner's prerogative).
        budget_by_pid: dict[str, float] = {}
        pids_not_on_indent: list[str] = []
        for pid, planned_total in planned_total_by_pid.items():
            if pid not in indent_qty_by_pid:
                pids_not_on_indent.append(pid)
                continue
            remaining_plan = planned_total - invoiced_by_pid.get(pid, 0.0)
            if remaining_plan > _QTY_EPS:
                budget_by_pid[pid] = remaining_plan

        # 6) Build dispatch lines. One line per plan entry; the qty is
        #    exactly what the planner entered for that variant, bounded by
        #    whatever is left of the product's plan-driven budget.  We
        #    decrement the running budget per variant so the planner's
        #    per-variant qtys are preserved instead of being proportionally
        #    re-distributed (iteration-after-iteration-91 BUG: 1 + 1 plan
        #    on a 2-unit indent used to invoice 0.5 + 0.5 due to the
        #    `share * budget` rounding).
        remaining_budget_by_pid: dict[str, float] = dict(budget_by_pid)
        dispatch_items: list[RetailerDispatchItem] = []
        missing_mrp_names: list[str] = []
        for pe in plan_entries:
            pid = pe["product_id"]
            remaining_budget = remaining_budget_by_pid.get(pid, 0.0)
            if remaining_budget <= _QTY_EPS:
                continue
            qty_to_dispatch = min(pe["planned_qty"], remaining_budget)
            if qty_to_dispatch <= _QTY_EPS:
                continue
            remaining_budget_by_pid[pid] = remaining_budget - qty_to_dispatch
            mrp = pe["plan_mrp"] or _lookup_mrp(pid, pe["variant_id"] or "")
            if mrp <= 0:
                missing_mrp_names.append(pe["product_name"] or pid)
                continue
            indent_it = indent_item_by_pid.get(pid, {})
            dispatch_items.append(RetailerDispatchItem(
                product_id=pid,
                product_name=pe["product_name"] or indent_it.get("product_name") or "",
                variant_id=pe["variant_id"] or None,                             # plan variant (planner's intent)
                variant_name=pe["variant_name"],
                indent_variant_id=indent_it.get("variant_id") or None,           # keep link to indent variant
                indent_qty=indent_qty_by_pid[pid],
                supplied_qty=qty_to_dispatch,
                mrp=mrp,
                total_value=qty_to_dispatch * mrp,
            ))
            budget_by_pid[pid] = max(0.0, remaining_budget - qty_to_dispatch)

        if missing_mrp_names:
            results.append({
                "indent_id": indent_id, "retailer_id": retailer_id, "retailer_name": retailer_name,
                "status": "failed", "dispatch_id": None, "invoice_number": None,
                "error": f"No MRP for: {', '.join(missing_mrp_names[:5])}"
                         + (f" (+{len(missing_mrp_names) - 5} more)" if len(missing_mrp_names) > 5 else ""),
            })
            continue

        if not dispatch_items:
            # Distinguish "plan products aren't on this indent" from
            # "plan fully invoiced" so staff can tell what happened.
            if pids_not_on_indent and not any(pid in indent_qty_by_pid for pid in planned_total_by_pid):
                err_msg = "Dispatch plan has no products matching this indent"
            else:
                err_msg = "All planned qty already invoiced"
            results.append({
                "indent_id": indent_id, "retailer_id": retailer_id, "retailer_name": retailer_name,
                "status": "skipped", "dispatch_id": None, "invoice_number": None,
                "error": err_msg,
            })
            continue

        # Step 1: create dispatch (reuse the single-dispatch impl so idempotent-key handling,
        # indent-status recompute, stock-sync etc. all fire the same way).
        try:
            dispatch_input = RetailerDispatchCreate(
                indent_id=indent_id,
                dispatch_date=input.dispatch_date,
                items=dispatch_items,
                remarks="Bulk dispatch via Zone Bulk Invoice",
                transport_charges=0,
                allow_date_mismatch=True,  # bulk is explicit, no per-indent prompt
            )
            async with _DISPATCH_INDENT_LOCKS[indent_id]:
                dispatch_res = await _create_retailer_dispatch_impl(dispatch_input, current_user)
            dispatch_id = dispatch_res.get("id")
        except HTTPException as e:
            results.append({
                "indent_id": indent_id, "retailer_id": retailer_id, "retailer_name": retailer_name,
                "status": "failed", "dispatch_id": None, "invoice_number": None,
                "error": f"Dispatch error: {e.detail}",
            })
            continue
        except Exception as e:
            logger.exception(f"[BULK] dispatch failed for indent {indent_id}: {e}")
            results.append({
                "indent_id": indent_id, "retailer_id": retailer_id, "retailer_name": retailer_name,
                "status": "failed", "dispatch_id": None, "invoice_number": None,
                "error": f"Dispatch error: {str(e)}",
            })
            continue

        # Step 2: create invoice referencing that dispatch (reuse the real endpoint
        # as a plain async call; it owns CN auto-adjust, atomic invoice# counter,
        # the dispatch -> invoice claim, and the fully-paid-by-CN logic).
        try:
            invoice_items = []
            for idx, di in enumerate(dispatch_items):
                qty = float(di.supplied_qty)
                invoice_items.append({
                    "dispatch_id": dispatch_id,
                    "item_index": idx,
                    "product_id": di.product_id,
                    "product_name": di.product_name,
                    "variant_name": di.variant_name,
                    "indent_qty": float(di.indent_qty),
                    "supplied_qty": qty,
                    "rejected_qty": 0,
                    "rejections": [],
                    "net_qty": qty,
                    "quantity": qty,
                    "mrp": float(di.mrp),
                    "total_value": qty * float(di.mrp),
                })
            invoice_input = RetailerInvoiceCreate(
                retailer_id=retailer_id,
                invoice_date=input.dispatch_date,
                dispatch_ids=[dispatch_id],
                selected_items=invoice_items,
                remarks="Bulk invoice via Zone Bulk Invoice",
            )
            # One-invoice-per-retailer-per-date (Feb 2026, user ask stays
            # unchanged). If this retailer already has an invoice for
            # `dispatch_day`, we APPEND the new dispatch's items to it and
            # re-stamp the totals instead of creating a second invoice.
            # Lets the second same-day indent land on the same invoice.
            # Invoice_date is stored as an ISO datetime string, so we match
            # by prefix to catch both plain YYYY-MM-DD and full timestamp.
            existing_inv = await db.retailer_invoices.find_one(
                {"retailer_id": retailer_id, "invoice_date": {"$regex": f"^{dispatch_day}"}},
                {"_id": 0},
            )
            if existing_inv:
                invoice_res = await _append_dispatch_to_invoice(
                    existing_inv, dispatch_id, invoice_items, retailer_id,
                )
            else:
                invoice_res = await create_retailer_invoice(invoice_input, current_user)
            results.append({
                "indent_id": indent_id, "retailer_id": retailer_id, "retailer_name": retailer_name,
                "status": "success",
                "dispatch_id": dispatch_id,
                "invoice_id": invoice_res.get("id"),
                "invoice_number": invoice_res.get("invoice_number"),
                "net_payable": invoice_res.get("net_payable"),
                "final_payable": invoice_res.get("final_payable"),
                "error": None,
            })
        except HTTPException as e:
            results.append({
                "indent_id": indent_id, "retailer_id": retailer_id, "retailer_name": retailer_name,
                "status": "failed", "dispatch_id": dispatch_id, "invoice_number": None,
                "error": f"Invoice error (dispatch created): {e.detail}",
            })
        except Exception as e:
            logger.exception(f"[BULK] invoice failed for indent {indent_id}: {e}")
            results.append({
                "indent_id": indent_id, "retailer_id": retailer_id, "retailer_name": retailer_name,
                "status": "failed", "dispatch_id": dispatch_id, "invoice_number": None,
                "error": f"Invoice error (dispatch created): {str(e)}",
            })

    summary = {
        "total": len(results),
        "succeeded": sum(1 for r in results if r["status"] == "success"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
    }
    return {"results": results, "summary": summary}


# Edit Retailer Dispatch
@router.put("/retailer-dispatches/{dispatch_id}")
async def update_retailer_dispatch(dispatch_id: str, input: RetailerDispatchCreate, current_user: dict = Depends(get_current_user)):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can update dispatches")
    
    existing = await db.retailer_dispatches.find_one({"id": dispatch_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Dispatch not found")
    
    indent_id = existing.get("indent_id")
    
    # Capture old dispatch date for sync
    old_dispatch_date = str(existing.get("dispatch_date", ""))[:10]
    
    # Track items that existed before the edit (for done status management)
    old_item_keys = {f"{item.get('product_id')}|{item.get('variant_id', '')}" for item in existing.get("items", [])}
    new_item_keys = {f"{item.product_id}|{item.variant_id or ''}" for item in input.items}
    removed_item_keys = old_item_keys - new_item_keys
    
    # Get retailer info for commission
    retailer = await db.users.find_one({"id": existing["retailer_id"]}, {"_id": 0})
    commission = retailer.get("commission_percentage", 0) if retailer else 0
    
    # Calculate totals
    total_mrp_value = 0
    items_with_totals = []
    for item in input.items:
        item_dict = item.model_dump()
        item_dict["total_value"] = item.supplied_qty * item.mrp
        total_mrp_value += item_dict["total_value"]
        items_with_totals.append(item_dict)
    
    net_payable = total_mrp_value * (1 - commission / 100)
    
    dispatch_date_str = input.dispatch_date.isoformat() if hasattr(input.dispatch_date, 'isoformat') else str(input.dispatch_date)
    new_dispatch_date = dispatch_date_str[:10]
    
    update_data = {
        "dispatch_date": dispatch_date_str,
        "items": items_with_totals,
        "total_mrp_value": round(total_mrp_value, 2),
        "commission_percentage": commission,
        "net_payable": round(net_payable, 2),
        "transport_charges": input.transport_charges or 0,
        "remarks": input.remarks
    }
    
    await db.retailer_dispatches.update_one({"id": dispatch_id}, {"$set": update_data})
    
    # If items were removed, check if they should be unmarked as "Done"
    if removed_item_keys and indent_id:
        # Get all OTHER dispatches for this indent (excluding current one)
        other_dispatches = await db.retailer_dispatches.find(
            {"indent_id": indent_id, "id": {"$ne": dispatch_id}}, 
            {"_id": 0, "items": 1}
        ).to_list(100)
        
        # Build set of product+variant keys that have dispatches in OTHER dispatches
        other_dispatch_keys = set()
        for d in other_dispatches:
            for item in d.get("items", []):
                key = f"{item.get('product_id')}|{item.get('variant_id', '')}"
                other_dispatch_keys.add(key)
        
        # Find removed items that have NO other dispatches
        items_to_unmark = removed_item_keys - other_dispatch_keys
        
        if items_to_unmark:
            # Get the indent and unmark those items as done
            indent = await db.retailer_indents.find_one({"id": indent_id})
            if indent:
                updated_items = []
                for item in indent.get("items", []):
                    item_key = f"{item.get('product_id')}|{item.get('variant_id', '')}"
                    item_copy = dict(item)
                    if item_key in items_to_unmark:
                        # Remove marked_done flag so it appears in future dispatches
                        item_copy.pop("marked_done", None)
                    updated_items.append(item_copy)
                
                await db.retailer_indents.update_one(
                    {"id": indent_id},
                    {"$set": {"items": updated_items}}
                )
    
    # AUTO-SYNC: If stock is already closed for either date, recalculate dispatches
    stock_synced = []
    dates_to_sync = set([old_dispatch_date, new_dispatch_date])
    
    for sync_date in dates_to_sync:
        if sync_date:
            closed_status_exists = await db.daily_stock_status.find_one({
                "date": sync_date,
                "status": "closed"
            })
            
            if closed_status_exists:
                try:
                    from routes.dashboard_analytics import recalculate_dispatches_for_date
                    await recalculate_dispatches_for_date(sync_date)
                    stock_synced.append(sync_date)
                    logger.info(f"Auto-synced stock status for {sync_date} after retailer dispatch update")
                except Exception as e:
                    logger.error(f"Failed to auto-sync stock status for {sync_date}: {e}")
    
    return {"id": dispatch_id, "message": "Dispatch updated successfully", "stock_synced": stock_synced}

# Delete Retailer Dispatch
@router.delete("/retailer-dispatches/{dispatch_id}")
async def delete_retailer_dispatch(dispatch_id: str, current_user: dict = Depends(get_current_user)):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can delete dispatches")
    
    existing = await db.retailer_dispatches.find_one({"id": dispatch_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Dispatch not found")
    
    # Check if dispatch is part of an invoice
    invoice = await db.retailer_invoices.find_one({"dispatch_ids": dispatch_id})
    if invoice:
        raise HTTPException(status_code=400, detail="Cannot delete dispatch that is part of an invoice")
    
    indent_id = existing.get("indent_id")
    
    # Track items that were in this dispatch (for unmarking done status)
    deleted_item_keys = {f"{item.get('product_id')}|{item.get('variant_id', '')}" for item in existing.get("items", [])}
    
    await db.retailer_dispatches.delete_one({"id": dispatch_id})
    
    # Recalculate indent status based on remaining dispatches
    if indent_id:
        remaining_dispatches = await db.retailer_dispatches.find({"indent_id": indent_id}, {"_id": 0}).to_list(100)
        
        # Build set of product+variant keys that still have dispatches
        remaining_dispatch_keys = set()
        for d in remaining_dispatches:
            for item in d.get("items", []):
                key = f"{item.get('product_id')}|{item.get('variant_id', '')}"
                remaining_dispatch_keys.add(key)
        
        # Find deleted items that now have NO dispatches
        items_to_unmark = deleted_item_keys - remaining_dispatch_keys
        
        if len(remaining_dispatches) == 0:
            # No dispatches left - set back to pending and unmark all done items
            indent = await db.retailer_indents.find_one({"id": indent_id})
            if indent:
                updated_items = []
                for item in indent.get("items", []):
                    item_copy = dict(item)
                    item_copy.pop("marked_done", None)  # Remove done flag
                    updated_items.append(item_copy)
                
                await db.retailer_indents.update_one(
                    {"id": indent_id},
                    {"$set": {"status": "pending", "items": updated_items}}
                )
        else:
            # Check if partially or fully dispatched
            indent = await db.retailer_indents.find_one({"id": indent_id})
            if indent:
                total_dispatched = {}
                for d in remaining_dispatches:
                    for item in d.get('items', []):
                        key = item.get('product_id', '')
                        total_dispatched[key] = total_dispatched.get(key, 0) + item.get('supplied_qty', 0)
                
                fully_dispatched = True
                for item in indent.get('items', []):
                    dispatched = total_dispatched.get(item.get('product_id', ''), 0)
                    if dispatched < item.get('quantity', 0):
                        fully_dispatched = False
                        break
                
                new_status = "dispatched" if fully_dispatched else "partial"
                
                # Also unmark items that no longer have dispatches
                updated_items = []
                for item in indent.get("items", []):
                    item_key = f"{item.get('product_id')}|{item.get('variant_id', '')}"
                    item_copy = dict(item)
                    if item_key in items_to_unmark:
                        item_copy.pop("marked_done", None)
                    updated_items.append(item_copy)
                
                await db.retailer_indents.update_one(
                    {"id": indent_id},
                    {"$set": {"status": new_status, "items": updated_items}}
                )
    
    # AUTO-SYNC: If stock is already closed for this date, recalculate dispatches
    dispatch_date_str = str(existing.get("dispatch_date", ""))[:10]
    stock_synced = False
    
    if dispatch_date_str:
        closed_status_exists = await db.daily_stock_status.find_one({
            "date": dispatch_date_str,
            "status": "closed"
        })
        
        if closed_status_exists:
            try:
                from routes.dashboard_analytics import recalculate_dispatches_for_date
                await recalculate_dispatches_for_date(dispatch_date_str)
                stock_synced = True
                logger.info(f"Auto-synced stock status for {dispatch_date_str} after retailer dispatch deletion")
            except Exception as e:
                logger.error(f"Failed to auto-sync stock status for {dispatch_date_str}: {e}")
    
    return {"message": "Dispatch deleted successfully", "stock_synced": stock_synced}

@router.get("/retailer-dispatches/yesterday-mrp")
async def get_yesterday_mrp(current_user: dict = Depends(get_current_user)):
    """Get yesterday's MRP for all products by variant from retailer dispatches.
    PRIORITY: sticker_mrp_overrides > yesterday's dispatch MRP
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # First, get all sticker MRP overrides (these take priority)
    overrides = await db.sticker_mrp_overrides.find({}, {"_id": 0}).to_list(1000)
    override_map = {}
    for ov in overrides:
        key = f"{ov.get('product_id', '')}|{ov.get('variant_id', '')}"
        override_map[key] = {
            "product_id": ov.get("product_id", ""),
            "variant_id": ov.get("variant_id", ""),
            "variant_name": ov.get("variant_name", ""),
            "mrp": ov.get("mrp", 0),
            "source": "override"
        }
    
    # Get yesterday's date range
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_start = today - timedelta(days=1)
    yesterday_end = today
    
    # Get dispatches from yesterday
    dispatches = await db.retailer_dispatches.find({
        "dispatch_date": {"$gte": yesterday_start.isoformat(), "$lt": yesterday_end.isoformat()}
    }, {"_id": 0}).to_list(1000)
    
    # Build MRP map: product_id + variant_id -> mrp
    # Start with overrides, then fill in from dispatches where no override exists
    mrp_map = dict(override_map)
    
    for dispatch in dispatches:
        for item in dispatch.get('items', []):
            product_id = item.get('product_id', '')
            variant_id = item.get('variant_id', '')
            mrp = item.get('mrp', 0)
            
            if product_id and mrp > 0:
                key = f"{product_id}|{variant_id or ''}"
                # Only add from dispatch if no override exists for this product+variant
                if key not in mrp_map:
                    mrp_map[key] = {
                        "product_id": product_id,
                        "variant_id": variant_id,
                        "variant_name": item.get('variant_name', ''),
                        "mrp": mrp,
                        "source": "dispatch"
                    }
    
    return list(mrp_map.values())

# ------------ STICKER MRP OVERRIDES ------------
@router.get("/sticker-mrp-overrides")
async def get_sticker_mrp_overrides(current_user: dict = Depends(get_current_user)):
    """Get all sticker MRP overrides"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    overrides = await db.sticker_mrp_overrides.find({}, {"_id": 0}).to_list(1000)
    return overrides

@router.post("/sticker-mrp-overrides")
async def create_sticker_mrp_override(data: dict, current_user: dict = Depends(get_current_user)):
    """Create or update a sticker MRP override for a product+variant"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    product_id = data.get("product_id")
    variant_id = data.get("variant_id", "")
    variant_name = data.get("variant_name", "")
    mrp = data.get("mrp", 0)
    product_name = data.get("product_name", "")
    
    if not product_id:
        raise HTTPException(status_code=400, detail="product_id is required")
    
    try:
        mrp = float(mrp) if mrp else 0
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid MRP value")
    
    # Check if override already exists for this product+variant
    existing = await db.sticker_mrp_overrides.find_one({
        "product_id": product_id,
        "variant_id": variant_id
    })
    
    if existing:
        # Update existing override
        await db.sticker_mrp_overrides.update_one(
            {"product_id": product_id, "variant_id": variant_id},
            {"$set": {
                "mrp": mrp,
                "variant_name": variant_name,
                "product_name": product_name,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "updated_by": current_user.get("user_id")
            }}
        )
        return {"message": "Override updated", "id": existing.get("id")}
    else:
        # Create new override
        override_id = str(uuid.uuid4())
        override = {
            "id": override_id,
            "product_id": product_id,
            "product_name": product_name,
            "variant_id": variant_id,
            "variant_name": variant_name,
            "mrp": mrp,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_by": current_user.get("user_id"),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "updated_by": current_user.get("user_id")
        }
        await db.sticker_mrp_overrides.insert_one(override)
        return {"message": "Override created", "id": override_id}

@router.put("/sticker-mrp-overrides/{override_id}")
async def update_sticker_mrp_override(override_id: str, data: dict, current_user: dict = Depends(get_current_user)):
    """Update a specific sticker MRP override"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    existing = await db.sticker_mrp_overrides.find_one({"id": override_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Override not found")
    
    update_data = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "updated_by": current_user.get("user_id")
    }
    
    if "mrp" in data:
        try:
            update_data["mrp"] = float(data["mrp"]) if data["mrp"] else 0
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Invalid MRP value")
    
    if "variant_id" in data:
        update_data["variant_id"] = data["variant_id"]
    if "variant_name" in data:
        update_data["variant_name"] = data["variant_name"]
    if "product_name" in data:
        update_data["product_name"] = data["product_name"]
    
    await db.sticker_mrp_overrides.update_one(
        {"id": override_id},
        {"$set": update_data}
    )
    
    return {"message": "Override updated"}

@router.delete("/sticker-mrp-overrides/{override_id}")
async def delete_sticker_mrp_override(override_id: str, current_user: dict = Depends(get_current_user)):
    """Delete a sticker MRP override"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    result = await db.sticker_mrp_overrides.delete_one({"id": override_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Override not found")
    
    return {"message": "Override deleted"}

# ------------ RETAILER GRN ------------
@router.get("/retailer-grn")
async def get_retailer_grn(
    retailer_id: str = None,
    dispatch_id: str = None,
    current_user: dict = Depends(get_current_user)
):
    query = {}
    if current_user["role"] == "retailer":
        query["retailer_id"] = current_user["user_id"]
    elif retailer_id:
        query["retailer_id"] = retailer_id
    if dispatch_id:
        query["dispatch_id"] = dispatch_id
    
    grns = await db.retailer_grn.find(query, {"_id": 0}).sort("grn_date", -1).to_list(1000)
    return grns

@router.post("/retailer-grn")
async def create_retailer_grn(input: RetailerGRNCreate, current_user: dict = Depends(get_current_user)):
    # Get dispatch
    dispatch = await db.retailer_dispatches.find_one({"id": input.dispatch_id})
    if not dispatch:
        raise HTTPException(status_code=404, detail="Dispatch not found")
    
    # Retailers can only create GRN for their own dispatches
    if current_user["role"] == "retailer" and dispatch["retailer_id"] != current_user["user_id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Check if GRN already exists
    existing = await db.retailer_grn.find_one({"dispatch_id": input.dispatch_id})
    if existing:
        raise HTTPException(status_code=400, detail="GRN already exists for this dispatch")
    
    # Calculate differences
    items_with_diff = []
    for item in input.items:
        item_dict = item.model_dump()
        item_dict["difference"] = item.received_qty - item.supplied_qty
        items_with_diff.append(item_dict)
    
    grn = RetailerGRN(
        dispatch_id=input.dispatch_id,
        retailer_id=dispatch["retailer_id"],
        retailer_name=dispatch["retailer_name"],
        grn_date=datetime.now(timezone.utc),
        items=items_with_diff,
        confirmed_by=current_user["user_id"],
        remarks=input.remarks
    )
    
    doc = grn.model_dump()
    doc["grn_date"] = doc["grn_date"].isoformat()
    doc["created_at"] = doc["created_at"].isoformat()
    
    await db.retailer_grn.insert_one(doc)
    
    # Update indent status to received
    await db.retailer_indents.update_one(
        {"id": dispatch["indent_id"]},
        {"$set": {"status": "received"}}
    )
    
    return {"id": grn.id, "message": "GRN confirmed successfully"}

# ------------ RETAILER REJECTIONS ------------
@router.get("/retailer-rejections")
async def get_retailer_rejections(
    retailer_id: str = None,
    start_date: str = None,
    end_date: str = None,
    recorded_date: str = None,  # NEW: Filter by when rejection was RECORDED (created_at)
    limit: int = 50000,
    current_user: dict = Depends(get_current_user)
):
    query = {}
    if current_user["role"] == "retailer":
        query["retailer_id"] = current_user["user_id"]
    elif retailer_id:
        query["retailer_id"] = retailer_id
    
    # Date filtering for performance - by rejection_date (invoice/dispatch date)
    if start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = start_date
        if end_date:
            date_query["$lte"] = end_date + "T23:59:59"
        query["rejection_date"] = date_query
    
    # NEW: Filter by recorded_date (when rejection was CREATED/RECORDED)
    # This is different from rejection_date which is the invoice/dispatch date
    if recorded_date:
        query["created_at"] = {
            "$gte": recorded_date + "T00:00:00",
            "$lte": recorded_date + "T23:59:59"
        }
    
    rejections = await db.retailer_rejections.find(query, {"_id": 0}).sort("rejection_date", -1).to_list(limit)
    
    # Attach credit note info using shared helper
    await attach_credit_notes_to_rejections(rejections)
        
    # Calculate COGS for each rejection using daily_cogs collection
    # This mirrors the pattern in dashboard_analytics.py
    if rejections:
        
        # Helper function to extract packaging weight
        def get_packaging_weight_gm(unit_str):
            if not unit_str:
                return 0
            unit_lower = str(unit_str).lower()
            import re
            
            # Check for range pattern first (e.g., "90-110 gm", "200-250 gm")
            range_match = re.search(r'(\d+)\s*-\s*(\d+)\s*(?:gm|g)\b', unit_lower)
            if range_match:
                low = int(range_match.group(1))
                high = int(range_match.group(2))
                return (low + high) // 2  # Use midpoint
            
            # Single value with optional + (e.g., "500+ gm", "250 gm")
            gm_match = re.search(r'(\d+)\+?\s*(?:gm|g)\b', unit_lower)
            if gm_match:
                return int(gm_match.group(1))
            kg_match = re.search(r'(\d+(?:\.\d+)?)\s*kg', unit_lower)
            if kg_match:
                return float(kg_match.group(1)) * 1000
            # Handle Half Dozen and Dozen variants
            if 'half dozen' in unit_lower or 'half-dozen' in unit_lower:
                return 500
            elif 'dozen' in unit_lower and 'half' not in unit_lower:
                return 1000
            # Fallback patterns
            if 'bunch' in unit_lower:
                return 100  # Bunch is typically ~100gm
            return 0
        
        # Build cost_alias_map for product name normalization
        cost_alias_map = {}
        products_list = await db.products.find({}, {"_id": 0, "name": 1, "cost_alias": 1}).to_list(500)
        for p in products_list:
            alias_name = p.get("cost_alias")
            if alias_name:
                cost_alias_map[p.get("name")] = alias_name
        
        # Get unique rejection dates and prefetch daily_cogs for those dates
        rejection_dates = list(set(r.get("rejection_date", "")[:10] for r in rejections if r.get("rejection_date")))
        
        # Build daily_cogs_map: (product_name, date) -> cogs_price
        # Also build a latest_cogs_map for carry-forward: product_name -> (cogs_price, date)
        daily_cogs_map = {}
        latest_cogs_map = {}  # product_name -> {"cogs": value, "date": date}
        
        if rejection_dates:
            # Get COGS for exact dates
            daily_cogs_docs = await db.daily_cogs.find(
                {"date": {"$in": rejection_dates}},
                {"_id": 0, "product_name": 1, "date": 1, "daily_cogs": 1}
            ).to_list(10000)
            for doc in daily_cogs_docs:
                key = (doc.get("product_name", ""), doc.get("date", ""))
                daily_cogs_map[key] = doc.get("daily_cogs", 0) or 0
            
            # Get latest COGS for each product (for carry-forward when exact date not available)
            # Get the most recent COGS per product from all dates up to max rejection date
            max_rej_date = max(rejection_dates)
            latest_cogs_pipeline = [
                {"$match": {"date": {"$lte": max_rej_date}}},
                {"$sort": {"date": -1}},
                {"$group": {
                    "_id": "$product_name",
                    "latest_cogs": {"$first": "$daily_cogs"},
                    "latest_date": {"$first": "$date"}
                }}
            ]
            latest_cogs_docs = await db.daily_cogs.aggregate(latest_cogs_pipeline).to_list(1000)
            for doc in latest_cogs_docs:
                latest_cogs_map[doc.get("_id", "")] = {
                    "cogs": doc.get("latest_cogs", 0) or 0,
                    "date": doc.get("latest_date", "")
                }
        
        # Calculate rejection_cogs for each rejection
        for rejection in rejections:
            qty = rejection.get("quantity", 0) or 0
            product_name = rejection.get("product_name", "")
            variant_name = rejection.get("variant_name", "")
            rej_date = rejection.get("rejection_date", "")[:10]
            
            # Get packaging weight to convert qty to kg
            packaging_weight_gm = get_packaging_weight_gm(variant_name)
            if packaging_weight_gm > 0:
                kg_rejected = qty * (packaging_weight_gm / 1000)
            else:
                kg_rejected = qty  # Fallback: assume qty is in kg
            
            # Look up COGS price from daily_cogs collection
            lookup_product = cost_alias_map.get(product_name, product_name)
            daily_cogs_key = (lookup_product, rej_date)
            cogs_price_per_kg = daily_cogs_map.get(daily_cogs_key, 0)
            
            # If not found with alias, try original product name
            if cogs_price_per_kg == 0 and lookup_product != product_name:
                daily_cogs_key = (product_name, rej_date)
                cogs_price_per_kg = daily_cogs_map.get(daily_cogs_key, 0)
            
            # CARRY-FORWARD: If no exact date match, use the most recent COGS for this product
            if cogs_price_per_kg == 0:
                # Try with lookup_product first
                if lookup_product in latest_cogs_map:
                    cogs_price_per_kg = latest_cogs_map[lookup_product].get("cogs", 0)
                # Try original product name
                elif product_name in latest_cogs_map:
                    cogs_price_per_kg = latest_cogs_map[product_name].get("cogs", 0)
            
            # Calculate COGS value
            rejection["rejection_cogs"] = round(kg_rejected * cogs_price_per_kg, 2)
    
    return rejections

@router.post("/retailer-rejections")
async def create_retailer_rejection(input: RetailerRejectionCreate, current_user: dict = Depends(get_current_user)):
    # Admin, staff, and field_team can create rejections
    if current_user["role"] not in ["admin", "staff", "field_team"]:
        raise HTTPException(status_code=403, detail="Only admin/staff/field_team can record rejections")
    
    # Get retailer info
    retailer = await db.users.find_one({"id": input.retailer_id, "role": "retailer"}, {"_id": 0})
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found")
    
    # CRITICAL VALIDATION: Ensure rejection qty doesn't exceed supplied qty
    rejection_date_str = input.rejection_date.strftime("%Y-%m-%d") if isinstance(input.rejection_date, datetime) else str(input.rejection_date)[:10]
    
    # Find dispatches for this retailer and date to get supplied quantity
    dispatches = await db.retailer_dispatches.find({
        "retailer_id": input.retailer_id,
        "dispatch_date": {"$regex": f"^{rejection_date_str}"}
    }, {"_id": 0, "items": 1}).to_list(100)
    
    # Find supplied quantity for this specific product + variant
    supplied_qty = 0
    for dispatch in dispatches:
        for item in (dispatch.get("items") or []):
            # Match by product_id
            if item.get("product_id") == input.product_id:
                # Also match by variant_id if specified
                if input.variant_id:
                    if item.get("variant_id") == input.variant_id:
                        supplied_qty += float(item.get("supplied_qty", 0) or 0)
                else:
                    # No variant specified, just match by product
                    supplied_qty += float(item.get("supplied_qty", 0) or 0)
    
    # Get existing rejections for this product+variant on this date
    existing_query = {
        "retailer_id": input.retailer_id,
        "product_id": input.product_id,
        "rejection_date": {"$regex": f"^{rejection_date_str}"}
    }
    if input.variant_id:
        existing_query["variant_id"] = input.variant_id
    
    existing_rejections = await db.retailer_rejections.find(existing_query, {"_id": 0, "quantity": 1}).to_list(500)
    already_rejected_qty = sum(r.get("quantity", 0) or 0 for r in existing_rejections)
    
    # Validate: new rejection + already rejected cannot exceed supplied
    max_allowed = supplied_qty - already_rejected_qty
    if input.quantity > max_allowed:
        raise HTTPException(
            status_code=400, 
            detail=f"Rejection qty ({input.quantity}) exceeds maximum allowed ({max_allowed}). Supplied: {supplied_qty}, Already rejected: {already_rejected_qty}"
        )
    
    rejection_value = input.quantity * input.mrp
    
    rejection = RetailerRejection(
        retailer_id=input.retailer_id,
        retailer_name=retailer.get("company_name") or retailer.get("name", "Unknown"),
        rejection_date=input.rejection_date,
        product_id=input.product_id,
        product_name=input.product_name,
        variant_id=input.variant_id,
        variant_name=input.variant_name,
        quantity=input.quantity,
        reason=input.reason,
        dispatch_id=input.dispatch_id,
        recorded_by=current_user["user_id"],
        mrp=input.mrp,
        rejection_value=round(rejection_value, 2),
        remarks=input.remarks
    )
    
    doc = rejection.model_dump()
    doc["rejection_date"] = doc["rejection_date"].isoformat()
    doc["created_at"] = doc["created_at"].isoformat()
    
    await db.retailer_rejections.insert_one(doc)
    
    # Get retailer to check payment model
    retailer = await db.users.find_one({"id": input.retailer_id}, {"_id": 0})
    
    # Determine if this rejection falls under the 100% upfront model
    # If model_changed_at is set, only treat as 100% upfront if rejection date >= model_changed_at
    is_100_upfront = retailer and retailer.get("upfront_collection_percentage") == 100
    model_changed_at = retailer.get("model_changed_at") if retailer else None
    
    # Sync rejection to invoice ONLY for non-100% upfront retailers
    # For 100% upfront model: Invoice amounts remain fixed once created. Rejections create credit notes instead.
    rejection_date_str = input.rejection_date.strftime("%Y-%m-%d") if isinstance(input.rejection_date, datetime) else str(input.rejection_date)[:10]
    
    # Check if rejection falls under 100% upfront rules based on model_changed_at
    rejection_is_100_upfront = is_100_upfront
    if is_100_upfront and model_changed_at:
        # Only apply 100% upfront rules if rejection date >= model_changed_at
        rejection_is_100_upfront = rejection_date_str >= model_changed_at
        if not rejection_is_100_upfront:
            logger.info(f"Rejection date {rejection_date_str} is before model_changed_at {model_changed_at} - using 50% rules")
    
    # For 50% upfront retailers, we need to decide BEFORE syncing whether to:
    # 1. Reduce the invoice payable (if not fully paid yet) - sync_invoice_rejection_amount
    # 2. Create a credit note (if already fully paid) - refund via credit
    # This prevents double-compensation (reducing payable AND issuing credit note)
    
    # Pre-fetch invoice and payment status BEFORE any sync for 50% model
    original_net_payable = None
    original_total_paid = None
    pre_sync_invoice = None
    
    if not rejection_is_100_upfront and rejection_value > 0:
        # Find the invoice BEFORE sync to capture original values
        if input.dispatch_id:
            pre_sync_invoice = await db.retailer_invoices.find_one({
                "retailer_id": input.retailer_id,
                "dispatch_ids": input.dispatch_id
            }, {"_id": 0})
            
            if not pre_sync_invoice:
                potential_invoices = await db.retailer_invoices.find({
                    "retailer_id": input.retailer_id
                }, {"_id": 0}).to_list(500)
                
                for inv in potential_invoices:
                    raw_dispatch_ids = inv.get("dispatch_ids")
                    normalized = normalize_dispatch_ids(raw_dispatch_ids)
                    if input.dispatch_id in normalized:
                        pre_sync_invoice = inv
                        break
        
        if not pre_sync_invoice:
            pre_sync_invoice = await db.retailer_invoices.find_one({
                "retailer_id": input.retailer_id,
                "invoice_date": {"$regex": f"^{rejection_date_str}"}
            }, {"_id": 0})
        
        if pre_sync_invoice:
            original_net_payable = pre_sync_invoice.get("net_payable", 0) or 0
            invoice_id = pre_sync_invoice.get("id")
            
            # Calculate total paid BEFORE sync
            payments = await db.retailer_payments.find(
                {"invoice_id": invoice_id},
                {"_id": 0, "amount": 1}
            ).to_list(100)
            original_total_paid = sum(p.get("amount", 0) or 0 for p in payments)
            
            logger.info(f"Pre-sync check: paid={original_total_paid}, payable={original_net_payable}")
    
    # For 50% upfront retailers: Only sync if NOT already fully paid
    # If already fully paid, we'll create a credit note instead (no sync needed)
    if not rejection_is_100_upfront:
        # Determine if we should sync or create credit note
        should_sync = True
        if original_net_payable is not None and original_total_paid is not None:
            if original_total_paid >= original_net_payable and original_net_payable > 0:
                # Already fully paid - don't sync, will create credit note instead
                should_sync = False
                logger.info(f"Skipping sync - already fully paid. Will create credit note instead.")
        
        if should_sync:
            await sync_invoice_rejection_amount(input.retailer_id, rejection_date_str)
    
    # AUTO-CREATE CREDIT NOTE for 100% upfront retailers
    auto_credit_note = None
    
    # Credit note logic:
    # - For 100% upfront (rejection date >= model_changed_at): ALWAYS create credit note
    # - For 50% model (or rejection date < model_changed_at): Only if paid >= payable
    
    if rejection_value > 0:
        # Find the invoice for this rejection
        # For 50% model, we already have pre_sync_invoice from earlier
        # For 100% upfront, we need to fetch it now
        invoice = pre_sync_invoice  # May be None for 100% upfront
        
        if invoice is None:
            # Need to find invoice (100% upfront case or pre_sync didn't find one)
            if input.dispatch_id:
                # First, try standard array query
                invoice = await db.retailer_invoices.find_one({
                    "retailer_id": input.retailer_id,
                    "dispatch_ids": input.dispatch_id
                }, {"_id": 0})
                
                # If not found, search for stringified dispatch_ids (legacy data issue)
                if not invoice:
                    # Find all invoices for this retailer and check if dispatch_id is in stringified array
                    potential_invoices = await db.retailer_invoices.find({
                        "retailer_id": input.retailer_id
                    }, {"_id": 0}).to_list(500)
                    
                    for inv in potential_invoices:
                        raw_dispatch_ids = inv.get("dispatch_ids")
                        normalized = normalize_dispatch_ids(raw_dispatch_ids)
                        if input.dispatch_id in normalized:
                            invoice = inv
                            logger.info(f"Found invoice {inv.get('invoice_number')} via normalized dispatch_ids lookup")
                            break
                
                if invoice:
                    logger.info(f"Found invoice {invoice.get('invoice_number')} via dispatch_id {input.dispatch_id}")
            
            if not invoice:
                # Fallback: Find invoice by rejection date (legacy behavior for backward compatibility)
                invoice = await db.retailer_invoices.find_one({
                    "retailer_id": input.retailer_id,
                    "invoice_date": {"$regex": f"^{rejection_date_str}"}
                }, {"_id": 0})
                if invoice:
                    logger.info(f"Found invoice {invoice.get('invoice_number')} via date match {rejection_date_str}")
        
        should_create_credit_note = False
        
        if invoice:
            invoice_id = invoice.get("id")
            
            # For 50% model: Use pre-captured values (BEFORE sync)
            # For 100% upfront: Fetch current values (no sync was done)
            if not rejection_is_100_upfront and original_net_payable is not None:
                # Use pre-sync values to avoid double-compensation
                net_payable = original_net_payable
                total_paid = original_total_paid
                logger.info(f"Using pre-sync values: paid={total_paid}, payable={net_payable}")
            else:
                # Fetch current values (100% upfront case)
                net_payable = invoice.get("net_payable", 0) or 0
                payments = await db.retailer_payments.find(
                    {"invoice_id": invoice_id},
                    {"_id": 0, "amount": 1}
                ).to_list(100)
                total_paid = sum(p.get("amount", 0) or 0 for p in payments)
            
            # For 100% upfront retailers (rejection date >= model_changed_at): ALWAYS create credit note
            # (Payment happens at delivery time, so rejections always need credit notes)
            if rejection_is_100_upfront:
                should_create_credit_note = True
                logger.info(f"Creating credit note for 100% upfront retailer (rejection date {rejection_date_str} >= model_changed_at {model_changed_at or 'N/A'})")
            # For other retailers (50% model): Only create credit note if ALREADY fully paid BEFORE sync
            # If not fully paid, sync already reduced the payable - no credit note needed
            elif total_paid >= net_payable and net_payable > 0:
                should_create_credit_note = True
                logger.info(f"Creating credit note - paid ({total_paid}) >= original payable ({net_payable}). Already fully paid, refund via credit.")
            else:
                # Paid < Payable: No credit note needed for non-100% upfront
                # Sync already reduced the payable, retailer pays the reduced amount
                logger.info(f"Skipping credit note - paid ({total_paid}) < original payable ({net_payable}). Invoice payable reduced instead.")
        elif rejection_is_100_upfront:
            # For 100% upfront retailers: Create CN even if invoice not found yet
            # The CN will be created with pending linkage status
            should_create_credit_note = True
            logger.info(f"Creating credit note for 100% upfront retailer without invoice match - will be linked later")
        
        if should_create_credit_note:
            # Nov 2026: skip auto-CN when the admin already ticked this
            # rejection on the invoice itself. For retailers with upfront
            # > 0 (chiefly the Tamanna Mart cohort that this ask is scoped
            # to), that means the rejection has already been netted off
            # the bill and a CN would double-credit them.
            upfront_pct = retailer.get("upfront_collection_percentage", 0) or 0
            dummy_rejection = {
                "product_id": input.product_id,
                "variant_id": input.variant_id,
                "product_name": input.product_name,
                "variant_name": input.variant_name,
            }
            if upfront_pct > 0 and _is_rejection_already_deducted_on_invoice(invoice, dummy_rejection):
                should_create_credit_note = False
                logger.info(
                    f"Skipping CN for {retailer.get('company_name')} rejection "
                    f"(already deducted on invoice {invoice.get('invoice_number')})"
                )

        if should_create_credit_note:
            retailer_name = retailer.get("company_name", retailer.get("name", ""))
            retailer_prefix = ''.join(c for c in retailer_name.upper() if c.isalpha())[:3] or "RET"
            credit_note_number = await get_next_credit_note_number(db, retailer_prefix)
            
            # Calculate credit amount after deducting commission
            # Credit = Rejection Value × (1 - Commission%)
            # Because retailer was paying (100% - commission%) of MRP
            commission_pct = retailer.get("commission_percentage", 0) or 0
            credit_amount = rejection_value * (1 - commission_pct / 100)
            
            # Determine if invoice is linked or pending linkage
            has_invoice = invoice is not None
            
            credit_note = {
                "id": str(uuid.uuid4()),
                "credit_note_number": credit_note_number,
                "retailer_id": input.retailer_id,
                "retailer_name": retailer.get("company_name", retailer.get("name", "")),
                "original_invoice_id": invoice.get("id") if has_invoice else None,
                "original_invoice_number": invoice.get("invoice_number") if has_invoice else None,
                "rejection_id": rejection.id,
                "rejection_date": doc["rejection_date"],
                "rejection_value": round(rejection_value, 2),  # Original MRP value
                "commission_percentage": commission_pct,
                "commission_deducted": round(rejection_value * commission_pct / 100, 2),
                "amount": round(credit_amount, 2),  # Net credit after commission
                "rejection_details": [{
                    "product_name": input.product_name,
                    "variant_name": input.variant_name,
                    "quantity": input.quantity,
                    "mrp": input.mrp,
                    "value": round(rejection_value, 2),
                    "reason": input.reason
                }],
                "status": "pending",
                "adjusted_amount": 0,
                "pending_amount": round(credit_amount, 2),
                "adjusted_against_invoices": [],
                "remarks": f"Auto-generated: Rejection on {rejection_date_str}" + (" - pending invoice linkage" if not has_invoice else " after invoice was fully paid"),
                "created_by": current_user["user_id"],
                "created_at": datetime.now(timezone.utc).isoformat(),
                "auto_generated": True,
                "invoice_linked": has_invoice  # Track if invoice was linked at creation time
            }
            
            await db.retailer_credit_notes.insert_one(credit_note)
            auto_credit_note = {
                "id": credit_note["id"],
                "credit_note_number": credit_note_number,
                "amount": credit_note["amount"],
                "invoice_linked": has_invoice
            }
            logger.info(f"Auto-created credit note {credit_note_number} for retailer {retailer.get('company_name', retailer.get('name'))} - Rejection: {rejection_value}, Commission: {commission_pct}%, Credit: {credit_amount}, Invoice linked: {has_invoice}")
    
    response = {"id": rejection.id, "message": "Rejection recorded successfully"}
    if auto_credit_note:
        response["auto_credit_note"] = auto_credit_note
        response["message"] = f"Rejection recorded and Credit Note {auto_credit_note['credit_note_number']} auto-generated"
    
    return response

async def sync_invoice_rejection_amount(retailer_id: str, date_str: str):
    """
    Sync rejection amounts from retailer_rejections to the corresponding invoice.
    This ensures Payment Summary shows correct rejection values AND item-level rejections.
    
    NOTE: For 100% upfront retailers, rejections should NOT modify the invoice.
    Instead, they only generate credit notes.
    """
    try:
        # First check if this is a 100% upfront retailer - if so, skip syncing
        retailer = await db.users.find_one({"id": retailer_id}, {"_id": 0})
        if retailer and retailer.get("upfront_collection_percentage") == 100:
            logger.info(f"Skipping invoice rejection sync for 100% upfront retailer {retailer.get('company_name', retailer.get('name'))}")
            return
        
        # Get all rejections for this retailer and date
        rejections = await db.retailer_rejections.find({
            "retailer_id": retailer_id,
            "rejection_date": {"$regex": f"^{date_str}"}
        }, {"_id": 0}).to_list(500)
        
        total_rejection_value = sum(r.get("rejection_value", 0) or 0 for r in rejections)
        
        # Group rejections by MULTIPLE keys for flexible matching
        # Key 1: product_id + variant_id (exact match)
        # Key 2: product_id + variant_name (fallback)
        rejection_by_exact = {}  # product_id + variant_id
        rejection_by_name = {}   # product_id + variant_name
        
        for rej in rejections:
            product_id = rej.get('product_id', '') or ''
            variant_id = rej.get('variant_id', '') or ''
            variant_name = rej.get('variant_name', '') or ''
            
            rej_data = {"qty": rej.get("quantity", 0) or 0, "value": rej.get("rejection_value", 0) or 0}
            
            # Store by exact variant_id if it's a valid ID
            if variant_id and variant_id not in ['N/A', 'None', 'null', '', 'undefined']:
                exact_key = f"{product_id}_{variant_id}"
                if exact_key not in rejection_by_exact:
                    rejection_by_exact[exact_key] = {"qty": 0, "value": 0}
                rejection_by_exact[exact_key]["qty"] += rej_data["qty"]
                rejection_by_exact[exact_key]["value"] += rej_data["value"]
            
            # Also store by variant_name for fallback matching
            if variant_name:
                name_key = f"{product_id}_{variant_name}"
                if name_key not in rejection_by_name:
                    rejection_by_name[name_key] = {"qty": 0, "value": 0}
                rejection_by_name[name_key]["qty"] += rej_data["qty"]
                rejection_by_name[name_key]["value"] += rej_data["value"]
        
        # Find the invoice for this date and retailer
        invoice = await db.retailer_invoices.find_one({
            "retailer_id": retailer_id,
            "invoice_date": {"$regex": f"^{date_str}"}
        }, {"_id": 0})
        
        if invoice:
            gross_value = invoice.get("gross_value", 0) or 0
            commission_pct = invoice.get("commission_percentage", 0) or 0
            
            # Recalculate: net_mrp = gross - rejections, then apply commission
            net_mrp_value = gross_value - total_rejection_value
            commission_amount = net_mrp_value * (commission_pct / 100)
            net_payable = net_mrp_value - commission_amount
            
            # Account for credit note adjustments (mirrors payment-delete and
            # reconcile paths). Without this, final_payable would go stale and
            # the Payment Summary would still show the pre-rejection value.
            total_credit_adjusted = sum(
                (adj.get("amount", 0) or 0)
                for adj in (invoice.get("credit_note_adjustments") or [])
            )
            final_payable = net_payable - total_credit_adjusted
            
            # Refresh payment status against the recomputed final_payable so
            # partially/fully-paid invoices are re-evaluated when rejections
            # change the amount due.
            paid_amount = float(invoice.get("paid_amount", 0) or 0)
            remaining_amount = max(0, final_payable - paid_amount)
            if final_payable <= 0.01 or paid_amount >= final_payable - 0.01:
                new_status = "paid"
            elif paid_amount > 0 or total_credit_adjusted > 0:
                new_status = "partial"
            else:
                new_status = "pending"
            
            # Update item-level rejections in the invoice
            updated_items = []
            for item in invoice.get("items", []):
                item_product_id = item.get('product_id', '') or ''
                item_variant_id = item.get('variant_id', '') or ''
                item_variant_name = item.get('variant_name', '') or ''
                
                rej_data = {"qty": 0, "value": 0}
                
                # Try to match by exact variant_id first (if invoice item has valid variant_id)
                if item_variant_id and item_variant_id not in ['N/A', 'None', 'null', '', 'undefined']:
                    exact_key = f"{item_product_id}_{item_variant_id}"
                    if exact_key in rejection_by_exact:
                        rej_data = rejection_by_exact[exact_key]
                
                # If no match by variant_id, try matching by variant_name
                if rej_data["qty"] == 0 and item_variant_name:
                    name_key = f"{item_product_id}_{item_variant_name}"
                    if name_key in rejection_by_name:
                        rej_data = rejection_by_name[name_key]
                
                # Update rejection_qty and recalculate billable_qty
                supplied_qty = item.get("supplied_qty", item.get("quantity", 0)) or 0
                rejection_qty = rej_data["qty"]
                billable_qty = max(0, supplied_qty - rejection_qty)
                mrp = item.get("mrp", 0) or 0
                amount = billable_qty * mrp
                
                updated_item = {
                    **item,
                    "rejected_qty": rejection_qty,  # Use consistent field name
                    "rejection_qty": rejection_qty,  # Keep both for backwards compatibility
                    "billable_qty": billable_qty,
                    "amount": round(amount, 2)
                }
                updated_items.append(updated_item)
            
            # Update the invoice with both totals and item-level rejections
            await db.retailer_invoices.update_one(
                {"id": invoice["id"]},
                {"$set": {
                    "rejection_amount": round(total_rejection_value, 2),
                    "total_mrp_value": round(net_mrp_value, 2),
                    "commission_amount": round(commission_amount, 2),
                    "net_payable": round(net_payable, 2),
                    "final_payable": round(final_payable, 2),
                    "remaining_amount": round(remaining_amount, 2),
                    "status": new_status,
                    "payment_status": new_status,
                    "items": updated_items
                }}
            )
            logger.info(
                f"Synced rejection amount ₹{total_rejection_value}, final_payable=₹{round(final_payable, 2)}, "
                f"status={new_status}, and {len(updated_items)} item rejections to invoice {invoice.get('invoice_number')}"
            )
    except Exception as e:
        logger.error(f"Failed to sync invoice rejection amount: {e}")

@router.post("/admin/sync-invoice-rejections")
async def sync_all_invoice_rejections(
    retailer_id: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Sync all rejection amounts from retailer_rejections to corresponding invoices.
    This fixes invoices that have rejection_amount=0 but should have rejection values.
    Also syncs item-level rejection data.
    """
    if current_user.get("role") not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Get all rejections grouped by retailer_id and date
    query = {}
    if retailer_id:
        query["retailer_id"] = retailer_id
    
    rejections = await db.retailer_rejections.find(query, {"_id": 0}).to_list(10000)
    
    # Group rejections by (retailer_id, date)
    rejection_keys = set()
    for rej in rejections:
        rej_date = rej.get("rejection_date", "")[:10]
        ret_id = rej.get("retailer_id")
        if ret_id and rej_date:
            rejection_keys.add((ret_id, rej_date))
    
    # Call the proper sync function for each retailer+date combination
    # This does both totals AND item-level sync
    updated_count = 0
    for (ret_id, date_str) in rejection_keys:
        try:
            await sync_invoice_rejection_amount(ret_id, date_str)
            updated_count += 1
        except Exception as e:
            logger.error(f"Failed to sync for retailer {ret_id} date {date_str}: {e}")
    
    return {
        "message": f"Synced rejection amounts to {updated_count} invoices",
        "updated_count": updated_count,
        "total_rejection_entries": len(rejection_keys)
    }

@router.delete("/retailer-rejections/{rejection_id}")
async def delete_retailer_rejection(rejection_id: str, current_user: dict = Depends(get_current_user)):
    """
    Delete a rejection with the following rules:
    - Field team (field_team/staff): Can only delete current day's rejections if CN is not adjusted
    - Admin: Can delete any date's rejections if CN is not adjusted
    - If CN is adjusted, deletion is blocked with appropriate error message
    - Deleting rejection also deletes the corresponding CN
    """
    if current_user["role"] not in ["admin", "staff", "field_team"]:
        raise HTTPException(status_code=403, detail="Only admin/field team can delete rejections")
    
    # Get the rejection first
    rejection = await db.retailer_rejections.find_one({"id": rejection_id}, {"_id": 0})
    if not rejection:
        raise HTTPException(status_code=404, detail="Rejection not found")
    
    # Get today's date in IST
    ist_tz = pytz.timezone('Asia/Kolkata')
    today_ist = datetime.now(ist_tz).strftime('%Y-%m-%d')
    
    # Use created_at (when rejection was RECORDED), not rejection_date (which is invoice/dispatch date)
    created_at = (rejection.get("created_at") or "")[:10]
    
    # Field team (staff or field_team) can only delete rejections RECORDED today
    if current_user["role"] in ["staff", "field_team"]:
        if created_at != today_ist:
            raise HTTPException(
                status_code=403, 
                detail="You can only delete rejections recorded today. For older rejections, please contact Admin."
            )
    
    # Find the credit note linked to this rejection
    credit_note = await db.retailer_credit_notes.find_one({"rejection_id": rejection_id}, {"_id": 0})
    
    if credit_note:
        adjusted_amount = credit_note.get("adjusted_amount", 0)
        adjusted_invoices = credit_note.get("adjusted_against_invoices", [])
        
        # Check if CN has been adjusted against any invoice
        if adjusted_amount > 0 or len(adjusted_invoices) > 0:
            # Get invoice numbers for error message
            invoice_numbers = [adj.get("invoice_number", adj.get("invoice_id", "Unknown")) for adj in adjusted_invoices]
            invoice_list = ", ".join(invoice_numbers) if invoice_numbers else "unknown invoice(s)"
            
            if current_user["role"] in ["staff", "field_team"]:
                # Field team gets a simple message
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot delete this rejection. The corresponding Credit Note ({credit_note.get('credit_note_number')}) has been adjusted. Please contact Admin."
                )
            else:
                # Admin gets detailed message with invoice numbers
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot delete this rejection. Credit Note {credit_note.get('credit_note_number')} is adjusted against invoice(s): {invoice_list}. Please delete or modify the invoice(s) first."
                )
        
        # CN is not adjusted - safe to delete
        await db.retailer_credit_notes.delete_one({"id": credit_note["id"]})
        logger.info(f"Deleted credit note {credit_note.get('credit_note_number')} linked to rejection {rejection_id}")
    
    # Delete the rejection
    result = await db.retailer_rejections.delete_one({"id": rejection_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Rejection not found")
    
    # Re-sync the invoice for this rejection's date/retailer (ONLY for non-100% upfront retailers)
    retailer_id = rejection.get("retailer_id")
    rejection_date = (rejection.get("rejection_date") or "")[:10]  # Get the rejection_date (invoice date) for syncing
    if rejection_date and retailer_id:
        retailer = await db.users.find_one({"id": retailer_id}, {"_id": 0})
        is_100_upfront = retailer and retailer.get("upfront_collection_percentage") == 100
        if not is_100_upfront:
            await sync_invoice_rejection_amount(retailer_id, rejection_date)
    
    message = "Rejection deleted successfully"
    if credit_note:
        message += f". Credit note {credit_note.get('credit_note_number')} also deleted."
    
    logger.info(f"Rejection {rejection_id} deleted by {current_user['email']} (role: {current_user['role']})")
    
    return {"message": message, "credit_note_deleted": bool(credit_note)}


@router.get("/retailer-rejections/daily-summary")
async def get_rejection_daily_summary(
    retailer_id: str = None,
    date: str = None,
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get daily rejection summary grouped by the date rejections were RECORDED (created_at).
    
    This is different from the existing view which shows rejections against invoice dates.
    This view answers: "On June 12, what products were rejected and what was the total amount?"
    
    Query params:
    - retailer_id: Filter by retailer (required for admin, auto-filled for retailer role)
    - date: Single date to filter (YYYY-MM-DD)
    - start_date, end_date: Date range filter (YYYY-MM-DD)
    
    Returns daily breakdown with:
    - Date (when rejection was recorded)
    - Per retailer: list of products rejected with qty, value, reason
    - Daily totals
    """
    if current_user["role"] not in ["admin", "staff", "retailer", "field_team"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Build query
    query = {}
    
    # Handle retailer filtering
    if current_user["role"] == "retailer":
        query["retailer_id"] = current_user["user_id"]
    elif retailer_id:
        query["retailer_id"] = retailer_id
    
    # Date filtering on created_at (when rejection was recorded)
    if date:
        # Single date
        query["created_at"] = {"$regex": f"^{date}"}
    elif start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = start_date
        if end_date:
            date_query["$lte"] = end_date + "T23:59:59"
        query["created_at"] = date_query
    
    # Fetch rejections sorted by created_at
    rejections = await db.retailer_rejections.find(query, {"_id": 0}).sort("created_at", -1).to_list(1000)
    
    # Attach credit note info to rejections
    await attach_credit_notes_to_rejections(rejections)
    
    # Get unique retailer IDs and fetch their company names
    retailer_ids = list(set(r.get("retailer_id") for r in rejections if r.get("retailer_id")))
    retailers_data = await db.users.find(
        {"id": {"$in": retailer_ids}}, 
        {"_id": 0, "id": 1, "company_name": 1, "name": 1}
    ).to_list(500)
    retailer_company_map = {
        r["id"]: r.get("company_name") or r.get("name") or "Unknown" 
        for r in retailers_data
    }
    
    # Group by date (from created_at)
    daily_summary = {}
    
    for rej in rejections:
        created_at = rej.get("created_at", "")
        if isinstance(created_at, str):
            record_date = created_at[:10]  # Extract YYYY-MM-DD
        else:
            record_date = created_at.strftime("%Y-%m-%d") if created_at else "Unknown"
        
        if record_date not in daily_summary:
            daily_summary[record_date] = {
                "date": record_date,
                "retailers": {},
                "total_qty": 0,
                "total_value": 0,
                "rejection_count": 0
            }
        
        # Group by retailer within each date
        ret_id = rej.get("retailer_id")
        # Use company_name from lookup, fallback to stored name
        ret_name = retailer_company_map.get(ret_id) or rej.get("retailer_name", "Unknown")
        
        if ret_id not in daily_summary[record_date]["retailers"]:
            daily_summary[record_date]["retailers"][ret_id] = {
                "retailer_id": ret_id,
                "retailer_name": ret_name,
                "items": [],
                "total_qty": 0,
                "total_value": 0
            }
        
        # Add item to retailer's list
        qty = rej.get("quantity", 0) or 0
        value = rej.get("rejection_value", 0) or 0
        
        daily_summary[record_date]["retailers"][ret_id]["items"].append({
            "id": rej.get("id"),
            "product_id": rej.get("product_id"),
            "product_name": rej.get("product_name"),
            "variant_name": rej.get("variant_name"),
            "quantity": qty,
            "rejection_value": value,
            "reason": rej.get("reason", ""),
            "mrp": rej.get("mrp", 0),
            "invoice_date": rej.get("rejection_date", "")[:10] if rej.get("rejection_date") else "",
            "recorded_by": rej.get("recorded_by"),
            # Credit note info (attached by helper)
            "credit_note_id": rej.get("credit_note_id"),
            "credit_note_number": rej.get("credit_note_number"),
            "credit_note_amount": rej.get("credit_note_amount"),
            "credit_note_status": rej.get("credit_note_status"),
            "adjusted_against_invoices": rej.get("adjusted_against_invoices"),
            "adjusted_invoice_numbers": rej.get("adjusted_invoice_numbers")
        })
        
        # Update retailer totals
        daily_summary[record_date]["retailers"][ret_id]["total_qty"] += qty
        daily_summary[record_date]["retailers"][ret_id]["total_value"] += value
        
        # Update daily totals
        daily_summary[record_date]["total_qty"] += qty
        daily_summary[record_date]["total_value"] += value
        daily_summary[record_date]["rejection_count"] += 1
    
    # Convert to list and sort by date descending
    result = []
    for date_key in sorted(daily_summary.keys(), reverse=True):
        day_data = daily_summary[date_key]
        # Convert retailers dict to list
        day_data["retailers"] = list(day_data["retailers"].values())
        # Round totals
        day_data["total_value"] = round(day_data["total_value"], 2)
        for ret in day_data["retailers"]:
            ret["total_value"] = round(ret["total_value"], 2)
        result.append(day_data)
    
    # Calculate grand totals
    grand_total_qty = sum(d["total_qty"] for d in result)
    grand_total_value = sum(d["total_value"] for d in result)
    
    return {
        "daily_summary": result,
        "grand_totals": {
            "total_qty": round(grand_total_qty, 2),
            "total_value": round(grand_total_value, 2),
            "total_rejection_count": sum(d["rejection_count"] for d in result),
            "days_with_rejections": len(result)
        }
    }


@router.get("/retailer-rejections/history")
async def get_rejection_history(
    dispatch_id: str = None,
    product_id: str = None,
    retailer_id: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get rejection history for a specific dispatch/product/retailer combination.
    Returns all previous rejections with dates to show cumulative history.
    NOTE: dispatch_id is IGNORED to fetch all rejections for this product/retailer
    regardless of which dispatch date the rejection was originally recorded against.
    """
    if current_user["role"] not in ["admin", "staff", "retailer", "field_team"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    query = {}
    # IMPORTANT: Do NOT filter by dispatch_id - we want ALL rejections for this product/retailer
    # to show proper history even if rejections were recorded against different dispatch dates
    if product_id:
        query["product_id"] = product_id
    if retailer_id:
        query["retailer_id"] = retailer_id
    
    # Get all rejections matching the criteria, sorted by date
    rejections = await db.retailer_rejections.find(query, {"_id": 0}).sort("rejection_date", 1).to_list(100)
    
    # Calculate total rejection
    total_qty = sum(r.get("quantity", 0) for r in rejections)
    total_value = sum(r.get("rejection_value", 0) for r in rejections)
    
    return {
        "rejections": rejections,
        "total_quantity": round(total_qty, 2),
        "total_value": round(total_value, 2),
        "count": len(rejections)
    }


@router.post("/retailer-rejections/history-batch")
async def get_rejection_history_batch(
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """
    Get rejection history for multiple products at once (batch API).
    This is much faster than making separate calls for each product.
    
    Input: { 
        "retailer_id": "...", 
        "product_ids": ["prod1", "prod2", ...],
        "variant_ids": ["var1", "var2", ...],  # Optional - for variant-level tracking
        "rejection_date": "YYYY-MM-DD" (optional - if provided, filters to only this date)
    }
    
    Returns: {
        "history": {
            "product_id_1": { "rejections": [...], "total_quantity": 0, "total_value": 0 },
            "product_id_1|variant_id_1": { "rejections": [...], "total_quantity": 0, "total_value": 0 },
            ...
        }
    }
    
    Note: Returns BOTH product-level and product+variant level aggregations.
    Frontend should prefer the more specific product+variant key when available.
    """
    if current_user["role"] not in ["admin", "staff", "retailer", "field_team"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    retailer_id = input.get("retailer_id")
    product_ids = input.get("product_ids", [])
    variant_ids = input.get("variant_ids", [])  # NEW: variant IDs for precise tracking
    rejection_date = input.get("rejection_date")  # The dispatch date we're recording rejections for
    
    if not retailer_id or not product_ids:
        return {"history": {}}
    
    # Build query - filter by retailer and products
    query = {
        "retailer_id": retailer_id,
        "product_id": {"$in": product_ids}
    }
    
    # IMPORTANT: Filter by rejection_date to only show rejections for THIS SPECIFIC DATE
    # This ensures "Previous Rej." only shows rejections already recorded for this dispatch date
    if rejection_date:
        # Match rejection_date that starts with the given date (handles ISO datetime strings)
        query["rejection_date"] = {"$regex": f"^{rejection_date}"}
    
    all_rejections = await db.retailer_rejections.find(query, {"_id": 0}).sort("created_at", 1).to_list(500)
    
    # Initialize history - both product-level and product+variant level
    history = {}
    
    # Initialize product-level entries
    for product_id in product_ids:
        history[product_id] = {
            "rejections": [],
            "total_quantity": 0,
            "total_value": 0
        }
    
    # Process rejections and group by BOTH product_id AND product_id+variant_id
    for rej in all_rejections:
        pid = rej.get("product_id")
        vid = rej.get("variant_id") or ""
        qty = rej.get("quantity", 0) or 0
        val = rej.get("rejection_value", 0) or 0
        
        # Add to product-level aggregation
        if pid in history:
            history[pid]["rejections"].append(rej)
            history[pid]["total_quantity"] += qty
            history[pid]["total_value"] += val
        
        # Also add to product+variant-level aggregation (more specific key)
        composite_key = f"{pid}|{vid}" if vid else pid
        if composite_key not in history:
            history[composite_key] = {
                "rejections": [],
                "total_quantity": 0,
                "total_value": 0
            }
        history[composite_key]["rejections"].append(rej)
        history[composite_key]["total_quantity"] += qty
        history[composite_key]["total_value"] += val
    
    # Round the totals
    for key in history:
        history[key]["total_quantity"] = round(history[key]["total_quantity"], 2)
        history[key]["total_value"] = round(history[key]["total_value"], 2)
    
    return {"history": history}




@router.put("/retailer-rejections/{rejection_id}")
async def update_retailer_rejection(rejection_id: str, rejection: RetailerRejection, current_user: dict = Depends(get_current_user)):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can update rejections")
    
    # Check if rejection exists
    existing = await db.retailer_rejections.find_one({"id": rejection_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Rejection not found")
    
    # Update the rejection
    update_data = {
        "retailer_id": rejection.retailer_id,
        "rejection_date": rejection.rejection_date,
        "product_id": rejection.product_id,
        "product_name": rejection.product_name,
        "variant_id": rejection.variant_id,
        "variant_name": rejection.variant_name,
        "quantity": rejection.quantity,
        "mrp": rejection.mrp,
        "reason": rejection.reason,
        "remarks": rejection.remarks,
        "updated_at": datetime.now(timezone.utc).isoformat()
    }
    
    await db.retailer_rejections.update_one(
        {"id": rejection_id},
        {"$set": update_data}
    )
    
    # Re-sync the invoice for both old and new dates (ONLY for non-100% upfront retailers)
    old_date = existing.get("rejection_date", "")[:10]
    old_retailer = existing.get("retailer_id")
    new_date = rejection.rejection_date[:10] if rejection.rejection_date else ""
    new_retailer = rejection.retailer_id
    
    # Check if old retailer is 100% upfront
    if old_date and old_retailer:
        old_retailer_data = await db.users.find_one({"id": old_retailer}, {"_id": 0})
        old_is_100_upfront = old_retailer_data and old_retailer_data.get("upfront_collection_percentage") == 100
        if not old_is_100_upfront:
            await sync_invoice_rejection_amount(old_retailer, old_date)
    
    # Check if new retailer is 100% upfront (if different from old)
    if new_date and new_retailer and (new_date != old_date or new_retailer != old_retailer):
        new_retailer_data = await db.users.find_one({"id": new_retailer}, {"_id": 0})
        new_is_100_upfront = new_retailer_data and new_retailer_data.get("upfront_collection_percentage") == 100
        if not new_is_100_upfront:
            await sync_invoice_rejection_amount(new_retailer, new_date)
    
    return {"id": rejection_id, "message": "Rejection updated successfully"}


# ------------ RETAILER PAYMENTS ------------
@router.get("/retailer-payments")
async def get_retailer_payments(
    retailer_id: str = None,
    start_date: str = None,
    end_date: str = None,
    limit: int = 500,
    current_user: dict = Depends(get_current_user)
):
    query = {}
    if current_user["role"] == "retailer":
        query["retailer_id"] = current_user["user_id"]
    elif retailer_id:
        query["retailer_id"] = retailer_id
    
    # Date filtering for performance
    if start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = start_date
        if end_date:
            date_query["$lte"] = end_date + "T23:59:59"
        query["payment_date"] = date_query
    
    payments = await db.retailer_payments.find(query, {"_id": 0}).sort("payment_date", -1).to_list(limit)
    return payments

@router.post("/retailer-payments")
async def create_retailer_payment(input: RetailerPaymentCreate, current_user: dict = Depends(get_current_user)):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can record payments")
    
    # Get retailer info
    retailer = await db.users.find_one({"id": input.retailer_id, "role": "retailer"}, {"_id": 0})
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found")
    
    payment = RetailerPayment(
        retailer_id=input.retailer_id,
        retailer_name=retailer.get("company_name") or retailer.get("name", "Unknown"),
        payment_date=input.payment_date,
        amount=input.amount,
        payment_mode=input.payment_mode,
        reference_number=input.reference_number,
        recorded_by=current_user["user_id"],
        remarks=input.remarks
    )
    
    doc = payment.model_dump()
    doc["payment_date"] = doc["payment_date"].isoformat()
    doc["created_at"] = doc["created_at"].isoformat()
    
    await db.retailer_payments.insert_one(doc)
    return {"id": payment.id, "message": "Payment recorded successfully"}

@router.put("/retailer-payments/{payment_id}")
async def update_retailer_payment(payment_id: str, payment_data: dict, current_user: dict = Depends(get_current_user)):
    """Update an existing payment"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can update payments")
    
    # Get the original payment
    original_payment = await db.retailer_payments.find_one({"id": payment_id})
    if not original_payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    
    invoice_id = original_payment.get("invoice_id")
    old_amount = original_payment.get("amount", 0)
    new_amount = payment_data.get("amount", old_amount)
    
    # Validate new amount
    if new_amount <= 0:
        raise HTTPException(status_code=400, detail="Payment amount must be positive")
    
    # Update the payment
    update_data = {
        "amount": round(new_amount, 2),
        "payment_mode": payment_data.get("payment_mode", original_payment.get("payment_mode")),
        "reference_number": payment_data.get("reference_number", original_payment.get("reference_number")),
        "remarks": payment_data.get("remarks", original_payment.get("remarks")),
        "payment_date": payment_data.get("payment_date", original_payment.get("payment_date")),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "updated_by": current_user["user_id"]
    }
    
    await db.retailer_payments.update_one(
        {"id": payment_id},
        {"$set": update_data}
    )
    
    # If payment was linked to an invoice, recalculate invoice paid_amount and status
    if invoice_id:
        invoice = await db.retailer_invoices.find_one({"id": invoice_id})
        if invoice:
            # Recalculate total paid from all payments
            all_payments = await db.retailer_payments.find({"invoice_id": invoice_id}).to_list(100)
            new_paid_amount = sum(p.get("amount", 0) for p in all_payments)
            net_payable = invoice.get("net_payable", 0)
            
            # Determine new status (use tolerance for floating point comparison)
            if new_paid_amount >= net_payable - 0.01:
                new_status = "paid"
            elif new_paid_amount > 0:
                new_status = "partial"
            else:
                new_status = "pending"
            
            # Update invoice
            await db.retailer_invoices.update_one(
                {"id": invoice_id},
                {"$set": {"paid_amount": round(new_paid_amount, 2), "status": new_status}}
            )
    
    return {"message": "Payment updated successfully"}


# ============================================================================
# SECTION: Bulk retailer payments + retailer advances
# ============================================================================
# One bulk event:
#   1. Fetch pending/partial invoices for the retailer, oldest first.
#   2. Allocate the bulk amount across them.
#   3. Create one `retailer_payments` row per invoice with a shared
#      `bulk_payment_id` + is_bulk=true so UI can badge them and users can
#      still edit/delete each row individually.
#   4. Any amount left over becomes a `retailer_advances` row (overflow). The
#      same thing happens when the user later deletes a single allocation and
#      picks "convert to advance".


async def _create_retailer_advance(
    *,
    retailer_id: str,
    retailer_name: str,
    amount: float,
    source: str,            # 'bulk_payment_overflow' | 'allocation_deleted' | 'manual'
    source_ref: str = None, # bulk_payment_id OR original payment_id
    payment_date: str = None,
    payment_mode: str = None,
    reference_number: str = None,
    remarks: str = None,
    user: dict = None,
):
    """Insert a retailer_advances row. Returns the new advance id."""
    adv_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    doc = {
        "id": adv_id,
        "retailer_id": retailer_id,
        "retailer_name": retailer_name,
        "amount": round(amount, 2),
        "remaining_amount": round(amount, 2),
        "status": "available",
        "source": source,
        "source_ref": source_ref,
        "payment_date": payment_date or now_iso.split("T")[0],
        "payment_mode": payment_mode,
        "reference_number": reference_number,
        "remarks": remarks or "",
        "recorded_by": (user or {}).get("user_id") or (user or {}).get("email"),
        "recorded_by_name": (user or {}).get("name") or (user or {}).get("email"),
        "created_at": now_iso,
        "updated_at": None,
    }
    await db.retailer_advances.insert_one(doc)
    return adv_id


def _get_effective_net_payable(invoice: dict, retailer: dict) -> float:
    """Mirror of frontend getEffectiveNetPayable (RetailerOrders.js:11170).
    For 100%-upfront retailers on post-changeover invoices, use
    gross - gross*commission%/100 (ignoring any stored rejection deduction on
    net_payable, since rejections are settled via credit notes instead).
    Otherwise use the stored net_payable.
    """
    gross_value = float(invoice.get("gross_value") or invoice.get("total_mrp_value") or 0)
    commission_pct = float(invoice.get("commission_percentage") or 0)
    retailer = retailer or {}
    upfront100 = (retailer.get("upfront_collection_percentage") == 100)
    model_changed_at = (retailer.get("model_changed_at") or "")[:10]
    invoice_date = (invoice.get("invoice_date") or "")[:10]
    is_pre_changeover = bool(model_changed_at and invoice_date and invoice_date < model_changed_at)
    if upfront100 and not is_pre_changeover:
        return gross_value - (gross_value * commission_pct / 100.0)
    return float(invoice.get("net_payable") or 0)


def _invoice_credit_adjusted(invoice: dict) -> float:
    """Return the canonical credit-adjusted amount for an invoice.
    Prefers the sum of `credit_note_adjustments` entries (authoritative),
    falls back to `total_credit_adjusted` for legacy rows.
    """
    entries = invoice.get("credit_note_adjustments") or []
    if isinstance(entries, list) and entries:
        total = 0.0
        for e in entries:
            if isinstance(e, dict):
                total += float(e.get("adjusted_amount") or e.get("amount") or 0)
        return total
    return float(invoice.get("total_credit_adjusted") or 0)


def _compute_invoice_excess(invoice: dict, retailer: dict = None) -> float:
    """Single source of truth for 'how much did the retailer overpay on this
    invoice' (user ask, Nov 2026).

    Formula (matches the regenerate STEP 9b and the frontend invoice screen):
        payable = effective_net_payable(invoice, retailer) - credit_adjusted
        excess  = paid - payable

    Credit is NOT added back on top, because the stored `final_payable`
    already nets credit out. For 100%-upfront retailers we use
    `_get_effective_net_payable` so an upfront payment that matches the
    invoice-screen receivable is NOT treated as excess.
    """
    payable_raw = _get_effective_net_payable(invoice, retailer or {})
    credit_adjusted = _invoice_credit_adjusted(invoice)
    payable = max(0.0, payable_raw - credit_adjusted)
    paid = float(invoice.get("paid_amount") or 0)
    return round(paid - payable, 2)


async def _compute_bulk_allocation(retailer_id: str, amount: float) -> dict:
    """Pure computation: what would a bulk payment of `amount` look like for
    this retailer right now? Returns the oldest-first allocation plan plus
    the overflow that would land in advances. Does NOT touch the DB.

    Receivable formula matches the UI's `getEffectiveNetPayable - CN - paid`
    so bulk commits never disagree with the Invoices tab's Paid/Pending.
    """
    import math as _math
    if amount is None or not _math.isfinite(amount):
        raise HTTPException(status_code=400, detail="amount must be a finite number")

    # Load retailer once for the effective-net rule
    retailer = await db.users.find_one(
        {"id": retailer_id, "role": "retailer"},
        {"_id": 0, "upfront_collection_percentage": 1, "model_changed_at": 1,
         "company_name": 1, "name": 1},
    )

    cursor = db.retailer_invoices.find(
        {
            "retailer_id": retailer_id,
            "status": {"$in": ["pending", "partial"]},
        },
        {"_id": 0, "id": 1, "invoice_number": 1, "invoice_date": 1,
         "gross_value": 1, "total_mrp_value": 1, "commission_percentage": 1,
         "net_payable": 1, "final_payable": 1, "paid_amount": 1,
         "total_credit_adjusted": 1, "credit_note_adjustments": 1,
         "created_at": 1}
    ).sort([("invoice_date", 1), ("created_at", 1)])
    invoices = await cursor.to_list(1000)

    total_pending = 0.0
    allocations = []
    remaining = max(float(amount or 0), 0)
    for inv in invoices:
        effective_net = _get_effective_net_payable(inv, retailer)
        # total_credit_adjusted may drift on legacy rows - prefer the sum of
        # credit_note_adjustments entries when present.
        cn_entries = inv.get("credit_note_adjustments") or []
        if isinstance(cn_entries, list) and cn_entries:
            cn_sum = 0.0
            for e in cn_entries:
                if isinstance(e, dict):
                    cn_sum += float(e.get("adjusted_amount") or e.get("amount") or 0)
            credit_adj = cn_sum
        else:
            credit_adj = float(inv.get("total_credit_adjusted") or 0)
        already_paid = float(inv.get("paid_amount") or 0)
        # Effective cap = what the UI considers the invoice's total receivable
        effective_cap = round(max(effective_net - credit_adj, 0), 2)
        pending_due = round(max(effective_cap - already_paid, 0), 2)
        if pending_due <= 0.009:
            continue
        total_pending += pending_due
        allocated = round(min(remaining, pending_due), 2) if remaining > 0.009 else 0
        new_paid = round(min(already_paid + allocated, effective_cap), 2)
        new_status = "paid" if new_paid >= effective_cap - 0.01 else ("partial" if new_paid > 0 else "pending")
        allocations.append({
            "invoice_id": inv["id"],
            "invoice_number": inv.get("invoice_number"),
            "invoice_date": (inv.get("invoice_date") or "")[:10],
            "final_payable": round(effective_cap, 2),
            "previously_paid": round(already_paid, 2),
            "pending_due": pending_due,
            "allocated": allocated,
            "new_paid": new_paid,
            "new_status": new_status,
        })
        remaining = round(remaining - allocated, 2)

    overflow = round(max(remaining, 0), 2) if amount and amount > 0 else 0
    total_allocated = round(max((amount or 0) - overflow, 0), 2)
    allocations_nonzero = [a for a in allocations if a["allocated"] > 0.009]
    return {
        "allocations": allocations_nonzero,
        "total_allocated": total_allocated,
        "overflow": overflow,
        "total_pending": round(total_pending, 2),
        "pending_invoice_count": len(allocations),
    }


@router.post("/retailer-payments/bulk-preview")
async def preview_bulk_retailer_payment(
    payload: dict,
    current_user: dict = Depends(get_current_user),
):
    """Dry-run the bulk allocation; shows which invoices would receive what."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can record payments")

    retailer_id = payload.get("retailer_id")
    try:
        amount = float(payload.get("amount") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="amount must be a number")
    if not retailer_id:
        raise HTTPException(status_code=400, detail="retailer_id is required")

    plan = await _compute_bulk_allocation(retailer_id, amount)
    return plan


@router.post("/retailer-payments/bulk")
async def create_bulk_retailer_payment(
    payload: dict,
    current_user: dict = Depends(get_current_user),
):
    """Commit a bulk payment: create one retailer_payments row per allocated
    invoice (shared bulk_payment_id) and, if overflow > 0, create a
    retailer_advances row for the rest.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can record payments")

    retailer_id = payload.get("retailer_id")
    try:
        amount = float(payload.get("amount") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="amount must be a number")
    if not retailer_id or amount <= 0:
        raise HTTPException(status_code=400, detail="retailer_id and positive amount are required")

    payment_date = payload.get("payment_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    payment_mode = (payload.get("payment_mode") or "cash").strip()
    reference_number = (payload.get("reference_number") or "").strip()
    remarks = (payload.get("remarks") or "").strip()
    if payment_mode.lower() != "cash" and not reference_number:
        raise HTTPException(
            status_code=400,
            detail="Transaction reference is required for non-cash payments",
        )

    retailer = await db.users.find_one({"id": retailer_id, "role": "retailer"}, {"_id": 0})
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found")
    retailer_name = retailer.get("company_name") or retailer.get("name", "Unknown")

    plan = await _compute_bulk_allocation(retailer_id, amount)
    bulk_payment_id = str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()

    created_payments = []
    for alloc in plan["allocations"]:
        pay_id = str(uuid.uuid4())
        pay_doc = {
            "id": pay_id,
            "retailer_id": retailer_id,
            "retailer_name": retailer_name,
            "invoice_id": alloc["invoice_id"],
            "invoice_number": alloc["invoice_number"],
            "payment_date": payment_date,
            "amount": alloc["allocated"],
            "credit_applied": 0,
            "total_settled": alloc["allocated"],
            "credit_adjustments": [],
            "payment_mode": payment_mode,
            "reference_number": reference_number,
            "remarks": remarks,
            "received_by": current_user.get("user_id") or current_user.get("email"),
            "received_by_name": current_user.get("name") or current_user.get("email"),
            "recorded_by": current_user.get("user_id") or current_user.get("email"),
            "created_at": now_iso,
            # Bulk markers
            "bulk_payment_id": bulk_payment_id,
            "is_bulk": True,
        }
        await db.retailer_payments.insert_one(pay_doc)
        # Update parent invoice
        await db.retailer_invoices.update_one(
            {"id": alloc["invoice_id"]},
            {"$set": {
                "paid_amount": alloc["new_paid"],
                "remaining_amount": round(alloc["final_payable"] - alloc["new_paid"], 2),
                "status": alloc["new_status"],
                "payment_status": alloc["new_status"],
            }},
        )
        # ------------------------------------------------------------
        # Defensive excess-CN check (user ask, Nov 2026).
        # `_compute_bulk_allocation` caps per-invoice allocation at
        # `pending_due` so it NORMALLY cannot overshoot `final_payable`.
        # However, stored `final_payable` can drift on legacy rows, and
        # the user asked for symmetry with the single-payment flow:
        # every path that writes to `paid_amount` must call the shared
        # helper so each invoice has AT MOST one excess CN. Uses the
        # same `_compute_invoice_excess` so 100%-upfront retailers see
        # the invoice-screen payable (not the stored net_payable).
        # ------------------------------------------------------------
        try:
            fresh_inv = await db.retailer_invoices.find_one(
                {"id": alloc["invoice_id"]}, {"_id": 0}
            )
            if fresh_inv:
                excess_now = _compute_invoice_excess(fresh_inv, retailer)
                if excess_now > EXCESS_CN_EPSILON:
                    await ensure_excess_credit_note(
                        fresh_inv,
                        retailer,
                        excess_now,
                        source="excess_payment",
                        created_by=current_user.get("user_id"),
                        remarks="Excess Payment",
                    )
        except Exception as _bulk_cn_err:  # pragma: no cover - non-fatal
            logger.exception(
                f"[EXCESS_CN] bulk payment helper failed for "
                f"invoice {alloc.get('invoice_number')}: {_bulk_cn_err}"
            )
        created_payments.append({"id": pay_id, **alloc})

    advance_id = None
    if plan["overflow"] > 0.009:
        advance_id = await _create_retailer_advance(
            retailer_id=retailer_id,
            retailer_name=retailer_name,
            amount=plan["overflow"],
            source="bulk_payment_overflow",
            source_ref=bulk_payment_id,
            payment_date=payment_date,
            payment_mode=payment_mode,
            reference_number=reference_number,
            remarks=(remarks + " | Bulk payment overflow").strip(" |"),
            user=current_user,
        )

    return {
        "bulk_payment_id": bulk_payment_id,
        "total_allocated": plan["total_allocated"],
        "overflow": plan["overflow"],
        "advance_id": advance_id,
        "allocations": created_payments,
        "message": f"Allocated ₹{plan['total_allocated']} across {len(created_payments)} invoices"
            + (f"; ₹{plan['overflow']} recorded as advance" if plan['overflow'] > 0 else ""),
    }


@router.get("/retailer-advances")
async def list_retailer_advances(
    retailer_id: str = None,
    status: str = None,
    current_user: dict = Depends(get_current_user),
):
    """List advance credits held for one retailer or all retailers."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    query = {}
    if retailer_id:
        query["retailer_id"] = retailer_id
    if status:
        query["status"] = status
    rows = await db.retailer_advances.find(query, {"_id": 0}).sort("created_at", -1).to_list(2000)
    return rows


@router.delete("/retailer-advances/{advance_id}")
async def delete_retailer_advance(advance_id: str, current_user: dict = Depends(get_current_user)):
    """Admin-only: remove a mis-created advance credit."""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    adv = await db.retailer_advances.find_one({"id": advance_id})
    if not adv:
        raise HTTPException(status_code=404, detail="Advance not found")
    if (adv.get("remaining_amount") or 0) != (adv.get("amount") or 0):
        raise HTTPException(status_code=400, detail="Cannot delete an advance that has already been partially used")
    await db.retailer_advances.delete_one({"id": advance_id})
    return {"message": "Advance deleted"}


@router.delete("/retailer-payments/{payment_id}")
async def delete_retailer_payment(
    payment_id: str,
    convert_to_advance: bool = False,
    current_user: dict = Depends(get_current_user),
):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can delete payments")
    
    # Get the payment first to know which invoice to update
    payment = await db.retailer_payments.find_one({"id": payment_id})
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    
    invoice_id = payment.get("invoice_id")
    payment_amount = payment.get("amount", 0)
    retailer_id_for_adv = payment.get("retailer_id")
    retailer_name_for_adv = payment.get("retailer_name")
    bulk_ref = payment.get("bulk_payment_id")
    
    # Delete the payment
    result = await db.retailer_payments.delete_one({"id": payment_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Payment not found")
    
    # If payment was linked to an invoice, fully recalculate invoice totals
    if invoice_id:
        invoice = await db.retailer_invoices.find_one({"id": invoice_id})
        if invoice:
            retailer_id = invoice.get("retailer_id")
            
            # Recalculate total paid from remaining payments
            remaining_payments = await db.retailer_payments.find({"invoice_id": invoice_id}).to_list(100)
            new_paid_amount = sum(p.get("amount", 0) for p in remaining_payments)
            
            # Get rejection amount for this invoice
            dispatch_ids = invoice.get("dispatch_ids", [])
            if isinstance(dispatch_ids, str):
                try:
                    import ast
                    dispatch_ids = ast.literal_eval(dispatch_ids)
                except Exception:
                    dispatch_ids = []
            
            total_rejection_value = 0
            if dispatch_ids and retailer_id:
                dispatches = await db.retailer_dispatches.find(
                    {"id": {"$in": dispatch_ids}},
                    {"_id": 0, "dispatch_date": 1}
                ).to_list(100)
                dispatch_dates = list(set([d.get("dispatch_date", "")[:10] for d in dispatches if d.get("dispatch_date")]))
                
                if dispatch_dates:
                    rejection_query = {
                        "retailer_id": retailer_id,
                        "rejection_date": {"$regex": f"^({'|'.join(dispatch_dates)})"}
                    }
                    rejections = await db.retailer_rejections.find(rejection_query, {"_id": 0}).to_list(500)
                    total_rejection_value = sum(r.get("rejection_value", 0) or 0 for r in rejections)
            
            # Recalculate net values
            gross_value = float(invoice.get("gross_value", 0) or 0)
            if gross_value == 0:
                # Calculate from items if not stored
                items = invoice.get("items", [])
                gross_value = sum(
                    (item.get("supplied_qty", item.get("quantity", 0)) or 0) * (item.get("mrp", 0) or 0)
                    for item in items
                )
            
            net_mrp_value = gross_value - total_rejection_value
            commission_pct = float(invoice.get("commission_percentage", 0) or 0)
            commission_amount = net_mrp_value * (commission_pct / 100)
            net_payable = net_mrp_value - commission_amount
            
            # Account for credit note adjustments
            total_credit_adjusted = sum(
                adj.get("amount", 0) for adj in invoice.get("credit_note_adjustments", [])
            )
            final_payable = net_payable - total_credit_adjusted
            remaining_amount = max(0, final_payable - new_paid_amount)
            
            # Determine new status
            if final_payable <= 0.01 or new_paid_amount >= final_payable - 0.01:
                new_status = "paid"
            elif new_paid_amount > 0 or total_credit_adjusted > 0:
                new_status = "partial"
            else:
                new_status = "pending"
            
            # Update invoice with all recalculated values
            await db.retailer_invoices.update_one(
                {"id": invoice_id},
                {"$set": {
                    "paid_amount": round(new_paid_amount, 2),
                    "remaining_amount": round(remaining_amount, 2),
                    "status": new_status,
                    "payment_status": new_status,
                    "total_mrp_value": round(net_mrp_value, 2),  # Net after rejections
                    "rejection_amount": round(total_rejection_value, 2),
                    "commission_amount": round(commission_amount, 2),
                    "net_payable": round(net_payable, 2),
                    "final_payable": round(final_payable, 2)
                }}
            )
            
            logger.info(f"Deleted payment {payment_id}, recalculated invoice {invoice.get('invoice_number')}: paid={new_paid_amount}, rejection={total_rejection_value}, net_payable={net_payable}, status={new_status}")
    
    advance_id = None
    if convert_to_advance and payment_amount > 0 and retailer_id_for_adv:
        # Reclassify the deleted payment as an advance credit for the retailer.
        advance_id = await _create_retailer_advance(
            retailer_id=retailer_id_for_adv,
            retailer_name=retailer_name_for_adv,
            amount=payment_amount,
            source="allocation_deleted",
            source_ref=payment_id,
            payment_date=payment.get("payment_date"),
            payment_mode=payment.get("payment_mode"),
            reference_number=payment.get("reference_number"),
            remarks=f"Converted from deleted allocation (bulk ref: {bulk_ref})" if bulk_ref else "Converted from deleted payment allocation",
            user=current_user,
        )
    
    return {"message": "Payment deleted successfully", "advance_id": advance_id}


@router.get("/retailer-payments/orphans")
async def get_orphan_payments(current_user: dict = Depends(get_current_user)):
    """Find payments that are not linked to any existing invoice or need relinking"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can view orphan payments")
    
    # Get all payments
    all_payments = await db.retailer_payments.find({}, {"_id": 0}).to_list(10000)
    
    # Get all invoice IDs and numbers
    all_invoices = await db.retailer_invoices.find({}, {"_id": 0, "id": 1, "invoice_number": 1}).to_list(10000)
    invoice_numbers = {inv["invoice_number"] for inv in all_invoices if inv.get("invoice_number")}
    invoice_ids = {inv["id"] for inv in all_invoices if inv.get("id")}
    
    # Find orphan payments and payments needing relinking
    orphan_payments = []
    needs_relinking = []
    
    for payment in all_payments:
        # Check for payments explicitly marked as needing relinking (from invoice deletion)
        if payment.get("needs_relinking"):
            needs_relinking.append(payment)
            continue
        
        # Check for orphaned payments (linked to non-existent invoice)
        invoice_num = payment.get("invoice_number")
        invoice_id = payment.get("invoice_id")
        
        if invoice_num and invoice_num not in invoice_numbers:
            orphan_payments.append(payment)
        elif invoice_id and invoice_id not in invoice_ids:
            orphan_payments.append(payment)
    
    return {
        "total_payments": len(all_payments),
        "orphan_count": len(orphan_payments),
        "orphan_payments": orphan_payments,
        "needs_relinking_count": len(needs_relinking),
        "needs_relinking": needs_relinking
    }


@router.get("/retailer-payments/detailed/{retailer_id}")
async def get_retailer_payments_detailed(retailer_id: str, current_user: dict = Depends(get_current_user)):
    """Get ALL payments for a specific retailer with full details - for debugging"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can view detailed payments")
    
    # Get retailer info
    retailer = await db.users.find_one({"id": retailer_id}, {"_id": 0, "name": 1, "email": 1})
    
    # Get all payments for this retailer
    payments = await db.retailer_payments.find({"retailer_id": retailer_id}, {"_id": 0}).sort("payment_date", -1).to_list(1000)
    
    # Get all invoices for this retailer to cross-reference
    invoices = await db.retailer_invoices.find({"retailer_id": retailer_id}, {"_id": 0, "id": 1, "invoice_number": 1, "net_payable": 1, "paid_amount": 1, "status": 1}).to_list(1000)
    invoice_map = {inv["id"]: inv for inv in invoices}
    
    # Enrich payments with invoice info and identify orphans
    enriched_payments = []
    total_amount = 0
    for payment in payments:
        invoice_id = payment.get("invoice_id")
        invoice_info = invoice_map.get(invoice_id) if invoice_id else None
        
        enriched_payments.append({
            **payment,
            "linked_invoice": invoice_info,
            "is_orphan": invoice_id and not invoice_info
        })
        total_amount += payment.get("amount", 0)
    
    return {
        "retailer": retailer,
        "retailer_id": retailer_id,
        "total_payments_count": len(payments),
        "total_amount": round(total_amount, 2),
        "payments": enriched_payments
    }


@router.post("/retailer-payments/{payment_id}/relink")
async def relink_payment_to_invoice(payment_id: str, input: dict, current_user: dict = Depends(get_current_user)):
    """
    Manually relink an orphaned/unlinked payment to a new invoice.
    
    Used after invoice deletion and regeneration if automatic relinking didn't work.
    
    Input:
    {
        "invoice_id": "new-invoice-id",
        "invoice_number": "NEW-INV-123" (optional, will be fetched if not provided)
    }
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can relink payments")
    
    # Get the payment
    payment = await db.retailer_payments.find_one({"id": payment_id}, {"_id": 0})
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    
    new_invoice_id = input.get("invoice_id")
    if not new_invoice_id:
        raise HTTPException(status_code=400, detail="invoice_id is required")
    
    # Get the target invoice
    target_invoice = await db.retailer_invoices.find_one({"id": new_invoice_id}, {"_id": 0})
    if not target_invoice:
        raise HTTPException(status_code=404, detail="Target invoice not found")
    
    # Verify retailer match
    if payment.get("retailer_id") != target_invoice.get("retailer_id"):
        raise HTTPException(status_code=400, detail="Payment and invoice must belong to the same retailer")
    
    payment_amount = payment.get("amount", 0) or 0
    
    # Update the payment to link to the new invoice
    await db.retailer_payments.update_one(
        {"id": payment_id},
        {"$set": {
            "invoice_id": new_invoice_id,
            "invoice_number": target_invoice.get("invoice_number"),
            "relinked_at": datetime.now(timezone.utc).isoformat(),
            "relinked_by": current_user.get("user_id"),
            "relinked_from_invoice": payment.get("original_invoice_id") or payment.get("invoice_id")
        },
        "$unset": {
            "needs_relinking": "",
            "unlinked_at": "",
            "unlinked_reason": ""
        }}
    )
    
    # Update the invoice's paid_amount
    current_paid = target_invoice.get("paid_amount", 0) or 0
    new_paid = current_paid + payment_amount
    final_payable = target_invoice.get("final_payable", target_invoice.get("net_payable", 0)) or 0
    
    # Determine new status
    if new_paid >= final_payable - 0.01:
        new_status = "paid"
    elif new_paid > 0:
        new_status = "partial"
    else:
        new_status = "pending"
    
    await db.retailer_invoices.update_one(
        {"id": new_invoice_id},
        {"$set": {
            "paid_amount": round(new_paid, 2),
            "status": new_status
        }}
    )
    
    logger.info(f"Relinked payment {payment_id} (₹{payment_amount}) to invoice {target_invoice.get('invoice_number')} - new paid_amount: {new_paid}")
    
    return {
        "message": f"Payment ₹{payment_amount} relinked to invoice {target_invoice.get('invoice_number')}",
        "payment_id": payment_id,
        "invoice_id": new_invoice_id,
        "invoice_number": target_invoice.get("invoice_number"),
        "new_paid_amount": round(new_paid, 2),
        "new_status": new_status
    }


# ------------ RETAILER CREDIT NOTES ------------

@router.get("/retailer-credit-notes")
async def get_retailer_credit_notes(
    response: Response,
    retailer_id: str = None,
    status: str = None,
    original_invoice_id: str = None,
    adjusted_against_invoice: str = None,
    start_date: str = None,
    end_date: str = None,
    invoice_date_from: str = None,
    invoice_date_to: str = None,
    limit: int = 200,
    page: int = 1,
    page_size: Optional[int] = None,
    current_user: dict = Depends(get_current_user)
):
    """Get all credit notes, optionally filtered by retailer, status, date range, or invoice.

    Date filters:
      * `start_date` / `end_date` → recorded date (CN `created_at`).
      * `invoice_date_from` / `invoice_date_to` → the invoice the CN was raised from
        (`original_invoice_id` -> `retailer_invoices.invoice_date`).
    """
    query = {}
    if current_user["role"] == "retailer":
        query["retailer_id"] = current_user["user_id"]
    elif retailer_id:
        query["retailer_id"] = retailer_id
    
    if status:
        query["status"] = status
    
    # Date filtering on created_at (recorded date)
    if start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = start_date
        if end_date:
            date_query["$lte"] = end_date + "T23:59:59"
        query["created_at"] = date_query

    # Invoice-date filter: resolves the CN's original_invoice_id to the
    # invoice's invoice_date. Done via a lookup query since CNs do not
    # carry invoice_date themselves.
    if invoice_date_from or invoice_date_to:
        inv_date_q = {}
        if invoice_date_from:
            inv_date_q["$gte"] = invoice_date_from
        if invoice_date_to:
            inv_date_q["$lte"] = invoice_date_to + "T23:59:59"
        matching_invs = await db.retailer_invoices.find(
            {"invoice_date": inv_date_q}, {"_id": 0, "id": 1}
        ).to_list(50000)
        matching_ids = [i["id"] for i in matching_invs if i.get("id")]
        if matching_ids:
            if "original_invoice_id" in query and isinstance(query["original_invoice_id"], str):
                # already filtered - intersect
                if query["original_invoice_id"] not in matching_ids:
                    matching_ids = []
                query["original_invoice_id"] = {"$in": [query["original_invoice_id"]]} if matching_ids else {"$in": []}
            else:
                query["original_invoice_id"] = {"$in": matching_ids}
        else:
            # no invoices in that range -> force empty result set
            query["original_invoice_id"] = {"$in": []}
    
    # Filter by original invoice (credit notes CREATED FROM this invoice)
    if original_invoice_id and "original_invoice_id" not in query:
        query["original_invoice_id"] = original_invoice_id
    
    # Filter by adjusted against invoice (credit notes APPLIED TO this invoice)
    if adjusted_against_invoice:
        query["adjusted_against_invoices.invoice_id"] = adjusted_against_invoice
    
    # Server-side pagination. page_size (when set) wins over limit; capped at 50000
    # to allow backup exports while preventing unbounded requests.
    effective_page_size = min(page_size if page_size is not None else limit, 50000)
    effective_page = max(page, 1)
    skip = (effective_page - 1) * effective_page_size
    
    total = await db.retailer_credit_notes.count_documents(query)
    response.headers["X-Total-Count"] = str(total)
    response.headers["X-Page"] = str(effective_page)
    response.headers["X-Page-Size"] = str(effective_page_size)
    
    credit_notes = await db.retailer_credit_notes.find(query, {"_id": 0}).sort(
        "created_at", -1
    ).skip(skip).limit(effective_page_size).to_list(effective_page_size)
    return credit_notes

@router.get("/retailer-credit-notes/pending/{retailer_id}")
async def get_pending_credit_notes(retailer_id: str, current_user: dict = Depends(get_current_user)):
    """Credit notes with a residual > 0 for payment collection.

    Live-derived: residual = amount - adjusted_amount. Filtered by residual
    only, NOT by the stored `status` field (which can go stale when
    adjustments are made outside the main adjust-against-invoice flow). This
    mirrors the summary endpoint used by the Retailer Portal so admin and
    retailer views agree.
    """
    cns = await db.retailer_credit_notes.find(
        {"retailer_id": retailer_id, "status": {"$nin": ["voided", "void", "cancelled"]}},
        {"_id": 0}
    ).sort("created_at", 1).to_list(10000)

    outstanding = []
    total_pending = 0.0
    for cn in cns:
        amt = cn.get("amount", 0) or 0
        adj = cn.get("adjusted_amount", 0) or 0
        residual = amt - adj
        if residual > 0:
            # Overlay the live residual onto `pending_amount` so UI code
            # that already reads this field keeps working with no change.
            cn_out = dict(cn)
            cn_out["pending_amount"] = round(residual, 2)
            outstanding.append(cn_out)
            total_pending += residual

    return {
        "credit_notes": outstanding,
        "total_pending_credit": round(total_pending, 2),
        "count": len(outstanding)
    }


@router.get("/retailer-credit-notes/my-summary")
async def get_my_credit_notes_summary(current_user: dict = Depends(get_current_user)):
    """Get credit notes summary for the logged-in retailer grouped by INVOICE (supply date)"""
    if current_user["role"] != "retailer":
        raise HTTPException(status_code=403, detail="Only retailers can access this endpoint")
    
    retailer_id = current_user["user_id"]
    
    # Fetch all credit notes for this retailer
    credit_notes = await db.retailer_credit_notes.find(
        {"retailer_id": retailer_id, "status": {"$nin": ["voided", "void", "cancelled"]}},
        {"_id": 0}
    ).sort("created_at", -1).to_list(500)
    
    # Calculate summary totals
    total_issued = sum(cn.get("amount", 0) or 0 for cn in credit_notes)
    total_adjusted = sum(cn.get("adjusted_amount", 0) or 0 for cn in credit_notes)
    # Calculate pending properly: amount - adjusted_amount (not using stored pending_amount which may be stale)
    total_pending = sum((cn.get("amount", 0) or 0) - (cn.get("adjusted_amount", 0) or 0) for cn in credit_notes)
    
    # Group credit notes by INVOICE (original_invoice_number)
    # This shows all rejections for a particular supply/invoice together
    # from collections import defaultdict  # already imported at top
    invoice_groups = defaultdict(lambda: {"credit_notes": [], "total_credit": 0, "invoice_date": None})
    
    for cn in credit_notes:
        invoice_num = cn.get("original_invoice_number") or "Unknown Invoice"
        invoice_groups[invoice_num]["credit_notes"].append(cn)
        invoice_groups[invoice_num]["total_credit"] += cn.get("amount", 0)
        
        # Extract invoice date from invoice number (format: XXX-INV-DDMMMYYYY-NNN)
        # e.g., SAV-INV-01JUN2026-001 -> 2026-06-01
        if not invoice_groups[invoice_num]["invoice_date"]:
            try:
                # Try to extract date from invoice number
                parts = invoice_num.split('-')
                if len(parts) >= 3:
                    date_part = parts[2]  # e.g., "01JUN2026"
                    if len(date_part) >= 9:
                        day = date_part[:2]
                        month_str = date_part[2:5].upper()
                        year = date_part[5:9]
                        month_map = {'JAN': '01', 'FEB': '02', 'MAR': '03', 'APR': '04', 
                                     'MAY': '05', 'JUN': '06', 'JUL': '07', 'AUG': '08',
                                     'SEP': '09', 'OCT': '10', 'NOV': '11', 'DEC': '12'}
                        month = month_map.get(month_str, '01')
                        invoice_groups[invoice_num]["invoice_date"] = f"{year}-{month}-{day}"
            except Exception:
                pass
    
    # Convert to sorted list (newest invoice first)
    invoices_list = []
    for invoice_num, group in sorted(invoice_groups.items(), key=lambda x: x[1].get("invoice_date") or "0000-00-00", reverse=True):
        # Enhance each credit note with calculated pending amount
        enhanced_credit_notes = []
        for cn in group["credit_notes"]:
            # Calculate actual pending amount
            cn_amount = cn.get("amount", 0) or 0
            cn_adjusted = cn.get("adjusted_amount", 0) or 0
            cn_pending = cn_amount - cn_adjusted
            
            # Add calculated pending to the CN data
            enhanced_cn = dict(cn)
            enhanced_cn["pending_amount"] = round(cn_pending, 2)
            enhanced_cn["is_fully_adjusted"] = cn_pending <= 0
            enhanced_credit_notes.append(enhanced_cn)
        
        invoices_list.append({
            "invoice_number": invoice_num,
            "invoice_date": group["invoice_date"],
            "credit_amount": round(group["total_credit"], 2),
            "credit_note_count": len(group["credit_notes"]),
            "credit_notes": enhanced_credit_notes
        })
    
    return {
        "summary": {
            "total_issued": round(total_issued, 2),
            "total_adjusted": round(total_adjusted, 2),
            "total_pending": round(max(0, total_pending), 2),
            "total_count": len(credit_notes)
        },
        "invoices": invoices_list
    }


@router.post("/retailer-credit-notes")
async def create_retailer_credit_note(
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """Create a credit note from a rejection"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can create credit notes")
    
    # Get the original invoice
    original_invoice = await db.retailer_invoices.find_one({"id": input.get("original_invoice_id")})
    if not original_invoice:
        raise HTTPException(status_code=404, detail="Original invoice not found")
    
    # Get retailer info
    retailer = await db.users.find_one({"id": input.get("retailer_id")})
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found")
    
    # Generate credit note number with retailer prefix (e.g., CN-TAM-0001)
    retailer_name = retailer.get("company_name", retailer.get("name", ""))
    retailer_prefix = ''.join(c for c in retailer_name.upper() if c.isalpha())[:3] or "RET"
    credit_note_number = await get_next_credit_note_number(db, retailer_prefix)
    
    # Calculate credit amount after deducting commission
    # Credit = Rejection Value × (1 - Commission%)
    rejection_value = input.get("amount", 0)
    commission_pct = retailer.get("commission_percentage", 0) or 0
    credit_amount = rejection_value * (1 - commission_pct / 100)
    
    # Create credit note
    credit_note = {
        "id": str(uuid.uuid4()),
        "credit_note_number": credit_note_number,
        "retailer_id": input.get("retailer_id"),
        "retailer_name": retailer.get("company_name") or retailer.get("name", "Unknown"),
        "original_invoice_id": input.get("original_invoice_id"),
        "original_invoice_number": original_invoice.get("invoice_number", ""),
        "rejection_id": input.get("rejection_id"),
        "rejection_date": datetime.now(timezone.utc).isoformat(),
        "rejection_value": round(rejection_value, 2),  # Original MRP value
        "commission_percentage": commission_pct,
        "commission_deducted": round(rejection_value * commission_pct / 100, 2),
        "amount": round(credit_amount, 2),  # Net credit after commission
        "rejection_details": input.get("rejection_details", []),
        "status": "pending",
        "adjusted_amount": 0,
        "pending_amount": round(credit_amount, 2),
        "adjusted_against_invoices": [],
        "remarks": input.get("remarks"),
        "created_by": current_user["user_id"],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    
    await db.retailer_credit_notes.insert_one(credit_note)
    
    # Update the original invoice to mark it has a credit note
    await db.retailer_invoices.update_one(
        {"id": input.get("original_invoice_id")},
        {
            "$set": {
                "has_credit_note": True,
                "credit_note_amount": round(credit_amount, 2),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        }
    )
    
    return {
        "message": "Credit note created successfully",
        "credit_note": {k: v for k, v in credit_note.items() if k != "_id"}
    }

@router.post("/retailer-credit-notes/from-excess")
async def create_credit_note_from_excess(
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """Create a credit note from excess payment on an invoice"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can create credit notes")
    
    invoice_id = input.get("invoice_id")
    excess_amount = input.get("excess_amount", 0)
    remarks = input.get("remarks", "")
    
    if excess_amount <= 0:
        raise HTTPException(status_code=400, detail="Excess amount must be greater than 0")
    
    # Get the invoice
    invoice = await db.retailer_invoices.find_one({"id": invoice_id})
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    
    retailer_id = invoice.get("retailer_id")
    
    # Get retailer info
    retailer = await db.users.find_one({"id": retailer_id})
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found")
    
    # Hard block when any excess/overpayment credit note already exists for
    # this invoice. We no longer allow multiple CNs for the same excess on
    # the same invoice: either the earlier CN is still pending (and should
    # be adjusted) or it has already been fully adjusted - in either case,
    # a new CN would be a duplicate. Sources we treat as "excess" today:
    # - `excess_payment`: manually created via this endpoint
    # - `overpayment_on_regeneration`: auto-created on invoice regeneration
    existing_cn = await db.retailer_credit_notes.find_one({
        "original_invoice_id": invoice_id,
        "source": {"$in": ["excess_payment", "overpayment_on_regeneration"]},
    })
    if existing_cn:
        created_at = existing_cn.get("created_at")
        if hasattr(created_at, "isoformat"):
            created_at_str = created_at.isoformat()
        else:
            created_at_str = created_at
        raise HTTPException(
            status_code=409,
            detail={
                "message": "An excess-payment credit note already exists for this invoice.",
                "credit_note_number": existing_cn.get("credit_note_number"),
                "amount": existing_cn.get("amount"),
                "created_at": created_at_str,
                "original_invoice_number": existing_cn.get("original_invoice_number"),
            },
        )
    
    # Generate credit note number
    retailer_name = retailer.get("company_name", retailer.get("name", ""))
    retailer_prefix = ''.join(c for c in retailer_name.upper() if c.isalpha())[:3] or "RET"
    credit_note_number = await get_next_credit_note_number(db, retailer_prefix)
    
    # Create credit note - no commission deduction for excess payments (already collected)
    credit_note = {
        "id": str(uuid.uuid4()),
        "credit_note_number": credit_note_number,
        "retailer_id": retailer_id,
        "retailer_name": retailer.get("company_name") or retailer.get("name", "Unknown"),
        "original_invoice_id": invoice_id,
        "original_invoice_number": invoice.get("invoice_number", ""),
        "source": "excess_payment",  # Mark as excess payment credit note
        "rejection_id": None,
        "rejection_date": None,
        "rejection_value": 0,  # No rejection value - this is from excess payment
        "commission_percentage": 0,  # No commission deduction
        "commission_deducted": 0,
        "amount": round(excess_amount, 2),  # Full excess amount as credit
        "rejection_details": [],
        "status": "pending",
        "adjusted_amount": 0,
        "pending_amount": round(excess_amount, 2),
        "adjusted_against_invoices": [],
        "remarks": remarks or "Excess Payment",
        "created_by": current_user["user_id"],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    
    await db.retailer_credit_notes.insert_one(credit_note)
    
    # Update the invoice to mark it has excess credit note
    await db.retailer_invoices.update_one(
        {"id": invoice_id},
        {
            "$set": {
                "has_excess_credit_note": True,
                "excess_credit_note_id": credit_note["id"],
                "excess_credit_note_amount": round(excess_amount, 2),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        }
    )
    
    logger.info(f"Created excess payment credit note {credit_note_number} for {retailer_name} - Amount: {excess_amount}")
    
    return {
        "message": f"Credit note {credit_note_number} created for excess amount ₹{excess_amount}",
        "credit_note": {k: v for k, v in credit_note.items() if k != "_id"}
    }


@router.get("/retailer-credit-notes/excess-backfill")
async def list_excess_backfill_candidates(
    since: str = "2026-11-17",
    current_user: dict = Depends(get_current_user),
):
    """List invoices that owe an excess-payment credit note but don't have one.

    Returns every invoice dated >= `since` (default 17-Nov-2026) where
    `paid_amount + total_credit_adjusted - final_payable > ₹0.50` and no
    excess-type credit note (source IN {excess_payment,
    overpayment_on_regeneration}) exists yet. Admin picks which ones to
    actually fix via the POST counterpart (user ask, Nov 2026).
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can run excess-CN backfill")

    invoices = await db.retailer_invoices.find(
        {"invoice_date": {"$gte": since}},
        {
            "_id": 0,
            "id": 1,
            "invoice_number": 1,
            "invoice_date": 1,
            "retailer_id": 1,
            "retailer_name": 1,
            "gross_value": 1,
            "total_mrp_value": 1,
            "commission_percentage": 1,
            "net_payable": 1,
            "final_payable": 1,
            "total_credit_adjusted": 1,
            "credit_note_adjustments": 1,
            "paid_amount": 1,
            "has_excess_credit_note": 1,
            "excess_credit_note_id": 1,
        },
    ).to_list(50000)

    # Which invoices already have an excess CN? Query once for the whole set.
    invoice_ids = [inv["id"] for inv in invoices if inv.get("id")]
    cn_cursor = db.retailer_credit_notes.find(
        {
            "original_invoice_id": {"$in": invoice_ids},
            "source": {"$in": ["excess_payment", "overpayment_on_regeneration"]},
        },
        {"_id": 0, "id": 1, "credit_note_number": 1, "amount": 1, "original_invoice_id": 1},
    )
    existing_cn_by_invoice = {}
    async for cn in cn_cursor:
        existing_cn_by_invoice.setdefault(cn["original_invoice_id"], cn)

    candidates = []
    # Pull retailer upfront% + model_changed_at once so (a) the admin
    # screen can decide whether to pre-tick a row and (b) the excess
    # calculation uses the invoice-screen payable for upfront retailers
    # (user ask: upfront retailers unticked by default; no CN when
    # upfront collection exactly matches the invoice-screen payable).
    retailer_ids_needed = list({inv.get("retailer_id") for inv in invoices if inv.get("retailer_id")})
    retailer_by_id = {}
    if retailer_ids_needed:
        async for rdoc in db.users.find(
            {"id": {"$in": retailer_ids_needed}},
            {"_id": 0, "id": 1, "upfront_collection_percentage": 1, "model_changed_at": 1},
        ):
            retailer_by_id[rdoc["id"]] = rdoc

    for inv in invoices:
        if inv["id"] in existing_cn_by_invoice:
            continue
        retailer_doc = retailer_by_id.get(inv.get("retailer_id"), {})
        # Single source of truth: shared helper. Honours upfront screen
        # payable and avoids the credit-twice bug (final_payable already
        # has credit netted out).
        excess = _compute_invoice_excess(inv, retailer_doc)
        if excess > EXCESS_CN_EPSILON:
            payable_raw = _get_effective_net_payable(inv, retailer_doc)
            credit_adjusted = _invoice_credit_adjusted(inv)
            final_payable = round(max(0.0, payable_raw - credit_adjusted), 2)
            candidates.append({
                "invoice_id": inv["id"],
                "invoice_number": inv.get("invoice_number"),
                "invoice_date": inv.get("invoice_date"),
                "retailer_id": inv.get("retailer_id"),
                "retailer_name": inv.get("retailer_name"),
                "upfront_collection_percentage": float(
                    retailer_doc.get("upfront_collection_percentage") or 0
                ),
                "paid_amount": round(float(inv.get("paid_amount", 0) or 0), 2),
                "total_credit_adjusted": round(credit_adjusted, 2),
                "final_payable": final_payable,
                "excess_amount": excess,
            })

    candidates.sort(key=lambda c: c.get("invoice_date") or "")
    return {
        "dry_run": True,
        "since": since,
        "count": len(candidates),
        "candidates": candidates,
    }


@router.post("/retailer-credit-notes/excess-backfill")
async def run_excess_backfill(input: dict, current_user: dict = Depends(get_current_user)):
    """Create excess-payment credit notes for the admin-selected invoices.

    Body: {"invoice_ids": [...]}  — invoices to actually fix now.

    Returns a per-invoice result. Idempotent: if an invoice already has
    an excess CN, nothing new is created (the helper updates amount if
    different).
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can run excess-CN backfill")

    invoice_ids = input.get("invoice_ids") or []
    if not isinstance(invoice_ids, list) or not invoice_ids:
        raise HTTPException(status_code=400, detail="invoice_ids (non-empty list) is required")

    results = []
    for inv_id in invoice_ids:
        invoice = await db.retailer_invoices.find_one({"id": inv_id}, {"_id": 0})
        if not invoice:
            results.append({"invoice_id": inv_id, "status": "not_found"})
            continue

        retailer = await db.users.find_one({"id": invoice.get("retailer_id")}, {"_id": 0})
        # Did an excess CN already exist before this call? If so, the
        # helper will UPDATE it and we report `status="updated"`.
        existing_cn = await db.retailer_credit_notes.find_one(
            {
                "original_invoice_id": inv_id,
                "source": {"$in": ["excess_payment", "overpayment_on_regeneration"]},
            },
            {"_id": 0, "id": 1},
        )

        # Shared helper: honours upfront screen payable + credit-netted
        # final_payable so there's no double-count.
        excess = _compute_invoice_excess(invoice, retailer)
        if excess <= EXCESS_CN_EPSILON:
            results.append({
                "invoice_id": inv_id,
                "invoice_number": invoice.get("invoice_number"),
                "status": "skipped_no_excess",
                "excess_amount": excess,
            })
            continue

        cn = await ensure_excess_credit_note(
            invoice,
            retailer,
            excess,
            source="excess_payment",
            created_by=current_user.get("user_id"),
            remarks="Excess Payment",
        )
        if cn is None:
            status_out = "skipped"
        elif existing_cn is not None:
            status_out = "updated"
        else:
            status_out = "created"
        results.append({
            "invoice_id": inv_id,
            "invoice_number": invoice.get("invoice_number"),
            "status": status_out,
            "excess_amount": excess,
            "credit_note_number": cn.get("credit_note_number") if cn else None,
            "credit_note_id": cn.get("id") if cn else None,
        })
    return {"count": len(results), "results": results}


@router.post("/retailer-credit-notes/adjust")
async def adjust_credit_note(
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """Adjust credit note(s) against an invoice during payment collection"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can adjust credit notes")
    
    invoice_id = input.get("invoice_id")
    adjustments = input.get("adjustments", [])  # [{credit_note_id, amount}]
    
    # Get the invoice
    invoice = await db.retailer_invoices.find_one({"id": invoice_id})
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    
    total_adjusted = 0
    adjustment_records = []
    new_invoice_adjustments = []  # Canonical format for retailer_invoices.credit_note_adjustments
    
    for adj in adjustments:
        cn_id = adj.get("credit_note_id")
        adj_amount = adj.get("amount", 0)
        
        credit_note = await db.retailer_credit_notes.find_one({"id": cn_id})
        if not credit_note:
            continue
        
        pending = credit_note.get("pending_amount", credit_note.get("amount", 0))
        actual_adj = min(adj_amount, pending)
        
        if actual_adj <= 0:
            continue
        
        # Update credit note
        new_adjusted = credit_note.get("adjusted_amount", 0) + actual_adj
        new_pending = credit_note.get("amount", 0) - new_adjusted
        new_status = "adjusted" if new_pending <= 0 else "partial"
        
        adjustment_record = {
            "invoice_id": invoice_id,
            "invoice_number": invoice.get("invoice_number", ""),
            "amount": actual_adj,
            "date": datetime.now(timezone.utc).isoformat()
        }
        
        await db.retailer_credit_notes.update_one(
            {"id": cn_id},
            {
                "$set": {
                    "adjusted_amount": round(new_adjusted, 2),
                    "pending_amount": round(max(0, new_pending), 2),
                    "status": new_status,
                    "updated_at": datetime.now(timezone.utc)
                },
                "$push": {
                    "adjusted_against_invoices": adjustment_record
                }
            }
        )
        
        total_adjusted += actual_adj
        adjustment_records.append({
            "credit_note_id": cn_id,
            "credit_note_number": credit_note.get("credit_note_number"),
            "amount_adjusted": actual_adj
        })
        # Canonical shape used by reconcile / read paths
        new_invoice_adjustments.append({
            "credit_note_id": cn_id,
            "credit_note_number": credit_note.get("credit_note_number"),
            "adjusted_amount": round(actual_adj, 2),
            "date": adjustment_record["date"]
        })
    
    # Update invoice with credit adjustment info.
    # Mirrors reconcile endpoint (~lines 4474-4520) and payment-delete
    # path (~lines 2636-2662): merge into canonical `credit_note_adjustments`,
    # recompute total_credit_adjusted, final_payable, remaining_amount, and
    # refresh payment_status so Payment Summary can never drift.
    if total_adjusted > 0:
        existing_adjustments = invoice.get("credit_note_adjustments", []) or []
        # Normalise existing entries to dict form (drop any legacy strings)
        normalised_existing = [a for a in existing_adjustments if isinstance(a, dict)]
        merged_adjustments = normalised_existing + new_invoice_adjustments
        
        recomputed_total_credit_adjusted = sum(
            (a.get("adjusted_amount", a.get("amount", 0)) or 0)
            for a in merged_adjustments
            if isinstance(a, dict)
        )
        net_payable = float(invoice.get("net_payable", 0) or 0)
        paid_amount = float(invoice.get("paid_amount", 0) or 0)
        recomputed_final_payable = net_payable - recomputed_total_credit_adjusted
        remaining_amount = max(0, recomputed_final_payable - paid_amount)
        
        if recomputed_final_payable <= 0.01 or paid_amount >= recomputed_final_payable - 0.01:
            new_payment_status = "paid"
        elif paid_amount > 0 or recomputed_total_credit_adjusted > 0:
            new_payment_status = "partial"
        else:
            new_payment_status = "pending"
        
        await db.retailer_invoices.update_one(
            {"id": invoice_id},
            {
                "$set": {
                    "credit_note_adjustments": merged_adjustments,
                    "total_credit_adjusted": round(recomputed_total_credit_adjusted, 2),
                    "final_payable": round(recomputed_final_payable, 2),
                    "remaining_amount": round(remaining_amount, 2),
                    "status": new_payment_status,
                    "payment_status": new_payment_status,
                    # Legacy fields kept for backwards-compat with existing UI
                    "credit_adjusted": True,
                    "credit_adjustment_amount": round(recomputed_total_credit_adjusted, 2),
                    "credit_adjustments": adjustment_records,
                    "updated_at": datetime.now(timezone.utc)
                }
            }
        )
    
    return {
        "message": f"Credit adjustment of ₹{total_adjusted} applied successfully",
        "total_adjusted": round(total_adjusted, 2),
        "adjustments": adjustment_records
    }

@router.delete("/retailer-credit-notes/{credit_note_id}")
async def delete_credit_note(credit_note_id: str, current_user: dict = Depends(get_current_user)):
    """Delete a credit note.
    
    Allowed only when the credit note is still fully pending — i.e. its
    status is `pending` AND nothing has been adjusted yet. For excess /
    overpayment-on-regeneration CNs we additionally unset the invoice's
    excess-CN flags so the invoice row no longer deep-links to a deleted CN.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can delete credit notes")
    
    credit_note = await db.retailer_credit_notes.find_one({"id": credit_note_id})
    if not credit_note:
        raise HTTPException(status_code=404, detail="Credit note not found")
    
    if credit_note.get("status") != "pending":
        raise HTTPException(
            status_code=400,
            detail="Cannot delete a credit note that is partial or adjusted."
        )
    adjusted_amount = float(credit_note.get("adjusted_amount") or 0)
    if adjusted_amount > 0.001:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot delete: ₹{round(adjusted_amount, 2)} has already been "
                "adjusted against another invoice."
            ),
        )
    
    # Remove credit note
    await db.retailer_credit_notes.delete_one({"id": credit_note_id})
    
    # Clear the matching flags on the original invoice. Excess/overpayment
    # CNs live under `has_excess_credit_note`; rejection-sourced CNs live
    # under `has_credit_note`. We clear whichever bucket this CN belongs to.
    original_invoice_id = credit_note.get("original_invoice_id")
    source = credit_note.get("source")
    if original_invoice_id:
        if source in ("excess_payment", "overpayment_on_regeneration"):
            await db.retailer_invoices.update_one(
                {"id": original_invoice_id},
                {
                    "$set": {
                        "has_excess_credit_note": False,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    },
                    "$unset": {
                        "excess_credit_note_id": "",
                        "excess_credit_note_amount": "",
                    },
                },
            )
        else:
            await db.retailer_invoices.update_one(
                {"id": original_invoice_id},
                {
                    "$set": {
                        "has_credit_note": False,
                        "credit_note_amount": 0,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                },
            )
    
    return {"message": "Credit note deleted successfully"}

@router.put("/retailer-credit-notes/{credit_note_id}")
async def update_credit_note(credit_note_id: str, input: dict, current_user: dict = Depends(get_current_user)):
    """Update a credit note (only if pending or partial - not fully adjusted)"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can update credit notes")
    
    credit_note = await db.retailer_credit_notes.find_one({"id": credit_note_id}, {"_id": 0})
    if not credit_note:
        raise HTTPException(status_code=404, detail="Credit note not found")
    
    # Don't allow editing fully adjusted credit notes
    if credit_note.get("status") == "adjusted":
        raise HTTPException(status_code=400, detail="Cannot edit fully adjusted credit notes")
    
    update_data = {}
    
    # Updatable fields
    if "amount" in input:
        new_amount = float(input["amount"])
        adjusted_amount = credit_note.get("adjusted_amount", 0)
        
        # New amount must be >= already adjusted amount
        if new_amount < adjusted_amount:
            raise HTTPException(
                status_code=400, 
                detail=f"New amount (₹{new_amount}) cannot be less than already adjusted amount (₹{adjusted_amount})"
            )
        
        update_data["amount"] = round(new_amount, 2)
        update_data["pending_amount"] = round(new_amount - adjusted_amount, 2)
        
        # Update status if needed
        if update_data["pending_amount"] <= 0.01:
            update_data["status"] = "adjusted"
        elif adjusted_amount > 0:
            update_data["status"] = "partial"
        else:
            update_data["status"] = "pending"
    
    if "remarks" in input:
        update_data["remarks"] = input["remarks"]
    
    if "rejection_details" in input:
        update_data["rejection_details"] = input["rejection_details"]
    
    if not update_data:
        return {"message": "No changes to update", "credit_note": credit_note}
    
    update_data["updated_at"] = datetime.now(timezone.utc).isoformat()
    
    await db.retailer_credit_notes.update_one(
        {"id": credit_note_id},
        {"$set": update_data}
    )
    
    # Update invoice credit_note_amount if amount changed
    if "amount" in input:
        await db.retailer_invoices.update_one(
            {"id": credit_note.get("original_invoice_id")},
            {"$set": {"credit_note_amount": update_data["amount"]}}
        )
    
    # Fetch updated credit note
    updated_cn = await db.retailer_credit_notes.find_one({"id": credit_note_id}, {"_id": 0})
    
    return {"message": "Credit note updated successfully", "credit_note": updated_cn}

@router.get("/retailer-credit-notes/summary/{retailer_id}")
async def get_retailer_credit_summary(retailer_id: str, current_user: dict = Depends(get_current_user)):
    """Get credit note summary for a retailer grouped by INVOICE (supply date)
    Returns the same structure as /retailer-credit-notes/my-summary for parity.
    """
    role = current_user.get("role")
    # Retailers can call this endpoint for their own id; admin/staff/
    # field_team can call it for any retailer (used by field-team mode
    # and the admin credit note tab).
    if role == "retailer":
        if current_user.get("user_id") != retailer_id:
            raise HTTPException(status_code=403, detail="Not authorized")
    elif role not in ["admin", "staff", "field_team"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Fetch all credit notes for this retailer
    credit_notes = await db.retailer_credit_notes.find(
        {"retailer_id": retailer_id, "status": {"$nin": ["voided", "void", "cancelled"]}},
        {"_id": 0}
    ).sort("created_at", -1).to_list(500)
    
    # Calculate summary totals
    total_issued = sum(cn.get("amount", 0) or 0 for cn in credit_notes)
    total_adjusted = sum(cn.get("adjusted_amount", 0) or 0 for cn in credit_notes)
    # Calculate pending properly: amount - adjusted_amount (not using stored pending_amount which may be stale)
    total_pending = sum((cn.get("amount", 0) or 0) - (cn.get("adjusted_amount", 0) or 0) for cn in credit_notes)
    
    # Group credit notes by INVOICE (original_invoice_number)
    # This shows all rejections for a particular supply/invoice together
    # from collections import defaultdict  # already imported at top
    invoice_groups = defaultdict(lambda: {"credit_notes": [], "total_credit": 0, "invoice_date": None})
    
    for cn in credit_notes:
        invoice_num = cn.get("original_invoice_number") or "Unknown Invoice"
        invoice_groups[invoice_num]["credit_notes"].append(cn)
        invoice_groups[invoice_num]["total_credit"] += cn.get("amount", 0)
        
        # Extract invoice date from invoice number (format: XXX-INV-DDMMMYYYY-NNN)
        # e.g., SAV-INV-01JUN2026-001 -> 2026-06-01
        if not invoice_groups[invoice_num]["invoice_date"]:
            try:
                # Try to extract date from invoice number
                parts = invoice_num.split('-')
                if len(parts) >= 3:
                    date_part = parts[2]  # e.g., "01JUN2026"
                    if len(date_part) >= 9:
                        day = date_part[:2]
                        month_str = date_part[2:5].upper()
                        year = date_part[5:9]
                        month_map = {'JAN': '01', 'FEB': '02', 'MAR': '03', 'APR': '04', 
                                     'MAY': '05', 'JUN': '06', 'JUL': '07', 'AUG': '08',
                                     'SEP': '09', 'OCT': '10', 'NOV': '11', 'DEC': '12'}
                        month = month_map.get(month_str, '01')
                        invoice_groups[invoice_num]["invoice_date"] = f"{year}-{month}-{day}"
            except Exception:
                pass
    
    # Convert to sorted list (newest invoice first)
    invoices_list = []
    for invoice_num, group in sorted(invoice_groups.items(), key=lambda x: x[1].get("invoice_date") or "0000-00-00", reverse=True):
        # Enhance each credit note with calculated pending amount
        enhanced_credit_notes = []
        for cn in group["credit_notes"]:
            # Calculate actual pending amount
            cn_amount = cn.get("amount", 0) or 0
            cn_adjusted = cn.get("adjusted_amount", 0) or 0
            cn_pending = cn_amount - cn_adjusted
            
            # Add calculated pending to the CN data
            enhanced_cn = dict(cn)
            enhanced_cn["pending_amount"] = round(cn_pending, 2)
            enhanced_cn["is_fully_adjusted"] = cn_pending <= 0
            enhanced_credit_notes.append(enhanced_cn)
        
        invoices_list.append({
            "invoice_number": invoice_num,
            "invoice_date": group["invoice_date"],
            "credit_amount": round(group["total_credit"], 2),
            "credit_note_count": len(group["credit_notes"]),
            "credit_notes": enhanced_credit_notes
        })
    
    return {
        "summary": {
            "total_issued": round(total_issued, 2),
            "total_adjusted": round(total_adjusted, 2),
            "total_pending": round(max(0, total_pending), 2),
            "total_count": len(credit_notes)
        },
        "invoices": invoices_list
    }


@router.post("/retailer-credit-notes/backfill-missing")
async def backfill_missing_credit_notes(
    retailer_id: str = None,
    dry_run: bool = True,
    current_user: dict = Depends(get_current_user)
):
    """
    Find rejections that don't have credit notes and create them.

    Nov 2026 refinements:
    - `dry_run` defaults to **True**: returns the list of candidates (and
      what would be skipped) WITHOUT writing anything. Admin must pass
      `dry_run=false` to actually insert.
    - Rejections already deducted on the matched invoice (i.e. the admin
      ticked rejected_qty on an invoice line that matches product/variant
      and the invoice carries a rejection_amount) are SKIPPED to avoid
      double-compensating upfront retailers.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can backfill credit notes")
    
    # Build query - ONLY process rejections CREATED from June 15, 2026 onwards
    # Earlier rejections were already adjusted through other means
    # Filter by created_at (when rejection was entered), not rejection_date (invoice date)
    cutoff_date = "2026-06-15"
    
    query = {
        "$or": [
            {"created_at": {"$gte": cutoff_date}},  # Simple date string comparison
            {"created_at": {"$regex": "^2026-06-1[5-9]"}},  # June 15-19
            {"created_at": {"$regex": "^2026-06-2"}},  # June 20-29
            {"created_at": {"$regex": "^2026-06-3"}},  # June 30
            {"created_at": {"$regex": "^2026-0[7-9]"}},  # July onwards
            {"created_at": {"$regex": "^2026-1"}},  # Oct-Dec
            {"created_at": {"$regex": "^202[7-9]"}},  # 2027+
        ]
    }
    if retailer_id:
        query["retailer_id"] = retailer_id
    
    # Get rejections created from June 15 onwards only
    rejections = await db.retailer_rejections.find(query, {"_id": 0}).to_list(10000)
    logger.info(f"Found {len(rejections)} rejections created from {cutoff_date} onwards to check")
    
    created_count = 0
    skipped_already_exists = 0
    skipped_no_invoice = 0
    skipped_not_fully_paid = 0
    skipped_already_deducted = 0
    skipped_already_deducted_details = []
    errors = []
    created_details = []
    would_create_details = []  # dry-run preview
    
    for rejection in rejections:
        rejection_id = rejection.get("id")
        retailer_id_rej = rejection.get("retailer_id")
        
        # Check if credit note already exists for this rejection
        existing_cn = await db.retailer_credit_notes.find_one({"rejection_id": rejection_id})
        if existing_cn:
            skipped_already_exists += 1
            continue
        
        # Get rejection value
        rejection_value = rejection.get("rejection_value", 0)
        if not rejection_value:
            rejection_value = rejection.get("quantity", 0) * rejection.get("mrp", 0)
        
        if rejection_value <= 0:
            continue
        
        # Get retailer info
        retailer = await db.users.find_one({"id": retailer_id_rej}, {"_id": 0})
        if not retailer:
            errors.append(f"Retailer not found for rejection {rejection_id}")
            continue
        
        # Find the correct invoice for this rejection
        invoice = None
        rejection_date_str = str(rejection.get("rejection_date", ""))[:10]
        
        # Strategy 1: Find invoice via dispatch_id
        dispatch_id = rejection.get("dispatch_id")
        if dispatch_id:
            # First try standard array query
            invoice = await db.retailer_invoices.find_one({
                "retailer_id": retailer_id_rej,
                "dispatch_ids": dispatch_id
            }, {"_id": 0})
            
            # If not found, search for stringified dispatch_ids (legacy data issue)
            if not invoice:
                potential_invoices = await db.retailer_invoices.find({
                    "retailer_id": retailer_id_rej
                }, {"_id": 0}).to_list(500)
                
                for inv in potential_invoices:
                    raw_dispatch_ids = inv.get("dispatch_ids")
                    normalized = normalize_dispatch_ids(raw_dispatch_ids)
                    if dispatch_id in normalized:
                        invoice = inv
                        break
        
        # Strategy 2: Find invoice by date match (rejection date = invoice date)
        if not invoice:
            invoice = await db.retailer_invoices.find_one({
                "retailer_id": retailer_id_rej,
                "invoice_date": {"$regex": f"^{rejection_date_str}"}
            }, {"_id": 0})
        
        # Strategy 3: Try to find invoice that contains matching product/variant
        if not invoice:
            product_id = rejection.get("product_id")
            variant_id = rejection.get("variant_id")
            
            # Find invoices for this retailer and look for matching items
            potential_invoices = await db.retailer_invoices.find(
                {"retailer_id": retailer_id_rej},
                {"_id": 0}
            ).sort("invoice_date", -1).to_list(50)
            
            for inv in potential_invoices:
                items = inv.get("items", [])
                for item in items:
                    if item.get("product_id") == product_id:
                        if not variant_id or item.get("variant_id") == variant_id:
                            invoice = inv
                            break
                if invoice:
                    break
        
        if not invoice:
            skipped_no_invoice += 1
            continue
        
        # Check if invoice is fully paid (credit note only makes sense for settled invoices)
        invoice_id = invoice.get("id")
        net_payable = invoice.get("net_payable", 0) or 0
        
        payments = await db.retailer_payments.find(
            {"invoice_id": invoice_id},
            {"_id": 0, "amount": 1}
        ).to_list(100)
        total_paid = sum(p.get("amount", 0) or 0 for p in payments)
        
        # For 100% upfront retailers, invoice is considered paid by default (they pay before delivery)
        # For other retailers, check if invoice is fully paid
        upfront_pct = retailer.get("upfront_collection_percentage", 0) or 0
        is_upfront_retailer = upfront_pct >= 100
        
        if not is_upfront_retailer and total_paid < net_payable and net_payable > 0:
            skipped_not_fully_paid += 1
            continue

        # Nov 2026: skip rejections already ticked on the invoice (admin
        # already deducted them, so a backfill CN would double-credit).
        # Strict for upfront > 0, which is the Tamanna Mart cohort that
        # kicked off this change.
        if upfront_pct > 0 and _is_rejection_already_deducted_on_invoice(invoice, rejection):
            skipped_already_deducted += 1
            skipped_already_deducted_details.append({
                "rejection_id": rejection_id,
                "retailer": retailer.get("company_name") or retailer.get("name"),
                "invoice_number": invoice.get("invoice_number"),
                "product": rejection.get("product_name"),
                "variant": rejection.get("variant_name"),
                "rejection_value": round(rejection_value, 2),
            })
            continue

        # Generate credit note number
        retailer_name = retailer.get("company_name", retailer.get("name", ""))
        retailer_prefix = ''.join(c for c in retailer_name.upper() if c.isalpha())[:3] or "RET"

        # Calculate credit amount after deducting commission
        commission_pct = retailer.get("commission_percentage", 0) or 0
        credit_amount = rejection_value * (1 - commission_pct / 100)

        # Dry-run: collect the candidate without inserting.
        if dry_run:
            would_create_details.append({
                "rejection_id": rejection_id,
                "retailer": retailer_name,
                "invoice": invoice.get("invoice_number"),
                "rejection_value": round(rejection_value, 2),
                "credit_amount": round(credit_amount, 2),
                "product": rejection.get("product_name"),
                "variant": rejection.get("variant_name"),
            })
            continue

        credit_note_number = await get_next_credit_note_number(db, retailer_prefix)
        
        # Create credit note
        credit_note = {
            "id": str(uuid.uuid4()),
            "credit_note_number": credit_note_number,
            "retailer_id": retailer_id_rej,
            "retailer_name": retailer.get("company_name", retailer.get("name", "")),
            "original_invoice_id": invoice.get("id"),
            "original_invoice_number": invoice.get("invoice_number"),
            "rejection_id": rejection_id,
            "rejection_date": rejection.get("rejection_date"),
            "rejection_value": round(rejection_value, 2),
            "commission_percentage": commission_pct,
            "commission_deducted": round(rejection_value * commission_pct / 100, 2),
            "amount": round(credit_amount, 2),
            "rejection_details": [{
                "product_name": rejection.get("product_name"),
                "variant_name": rejection.get("variant_name"),
                "quantity": rejection.get("quantity"),
                "mrp": rejection.get("mrp"),
                "value": round(rejection_value, 2),
                "reason": rejection.get("reason")
            }],
            "status": "pending",
            "adjusted_amount": 0,
            "pending_amount": round(credit_amount, 2),
            "adjusted_against_invoices": [],
            "remarks": f"Backfill: Auto-generated for rejection on {rejection_date_str}",
            "created_by": current_user["user_id"],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "auto_generated": True,
            "backfilled": True
        }
        
        await db.retailer_credit_notes.insert_one(credit_note)
        created_count += 1
        
        created_details.append({
            "credit_note_number": credit_note_number,
            "retailer": retailer_name,
            "invoice": invoice.get("invoice_number"),
            "rejection_value": round(rejection_value, 2),
            "credit_amount": round(credit_amount, 2),
            "product": rejection.get("product_name"),
            "variant": rejection.get("variant_name")
        })
        
        logger.info(f"Backfill: Created credit note {credit_note_number} for rejection {rejection_id} - Amount: ₹{credit_amount}")
    
    total_would_amount = round(sum(c["credit_amount"] for c in would_create_details), 2)
    return {
        "dry_run": dry_run,
        "message": (
            f"Dry-run: {len(would_create_details)} credit notes would be created "
            f"(total ₹{total_would_amount}). Pass dry_run=false to create."
            if dry_run else
            f"Backfill complete. Created {created_count} credit notes."
        ),
        "summary": {
            "total_rejections_checked": len(rejections),
            "credit_notes_created": created_count,
            "would_create_count": len(would_create_details),
            "would_create_total": total_would_amount,
            "skipped_already_has_cn": skipped_already_exists,
            "skipped_no_invoice_found": skipped_no_invoice,
            "skipped_invoice_not_fully_paid": skipped_not_fully_paid,
            "skipped_already_deducted_on_invoice": skipped_already_deducted,
        },
        "would_create": would_create_details,
        "skipped_already_deducted": skipped_already_deducted_details,
        "created": created_details,
        "errors": errors[:10]  # Limit errors shown
    }


@router.post("/retailer-credit-notes/void-backfilled")
async def void_backfilled_credit_notes(
    body: dict,
    current_user: dict = Depends(get_current_user),
):
    """One-shot admin action: VOID the Nov 29, 2026 Tamanna Mart backfill
    credit notes that were created in error (rejections had already been
    deducted on the invoice itself, so the CNs would double-credit).

    Body:
      { "confirm": false }  → dry-run. Returns count, total, full records
                              (for backup) and the mismatch list (CNs whose
                              product/pack-size don't match any rejected
                              line on their invoice).
      { "confirm": true  }  → voids the CNs. Never deletes.

    Scope (fixed, per user ask Nov 2026):
      - backfilled = true
      - retailer_name = "Tamanna Mart"
      - status = "pending"
      - adjusted_amount = 0
      - created_at on 2026-11-29 between 18:40 and 18:50 UTC
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can void backfilled credit notes")

    confirm = bool(body.get("confirm"))

    match: dict = {
        "backfilled": True,
        "status": "pending",
        "adjusted_amount": 0,
        "retailer_name": {"$regex": r"^tamanna\s*mart$", "$options": "i"},
        # Window: 2026-11-29 18:40 - 18:50 UTC. created_at is an ISO
        # string so a string range filter works.
        "created_at": {
            "$gte": "2026-11-29T18:40:00",
            "$lt":  "2026-11-29T18:50:00",
        },
    }

    cns = await db.retailer_credit_notes.find(match, {"_id": 0}).to_list(10000)
    total_amount = round(sum(float(c.get("amount") or 0) for c in cns), 2)

    # Mismatch audit: flag CNs whose product/pack-size doesn't match any
    # rejected line (rejected_qty > 0) on the invoice they claim to be
    # against. These are the clearest "wrong CN" cases.
    mismatches = []
    invoice_cache: dict = {}
    for cn in cns:
        inv_id = cn.get("original_invoice_id")
        if not inv_id:
            continue
        if inv_id not in invoice_cache:
            invoice_cache[inv_id] = await db.retailer_invoices.find_one({"id": inv_id}, {"_id": 0})
        invoice = invoice_cache[inv_id]
        if not invoice:
            continue
        # Each backfill CN has rejection_details (list of items).
        for det in (cn.get("rejection_details") or []):
            dummy_rej = {
                "product_id": det.get("product_id"),
                "variant_id": det.get("variant_id") or det.get("variant_name"),
                "product_name": det.get("product_name"),
                "variant_name": det.get("variant_name"),
            }
            matched = False
            for item in (invoice.get("items") or []):
                if (item.get("rejected_qty", 0) or item.get("rejection_qty", 0) or 0) <= 0:
                    continue
                if _rejection_matches_invoice_item(dummy_rej, item):
                    matched = True
                    break
            if not matched:
                mismatches.append({
                    "credit_note_number": cn.get("credit_note_number"),
                    "invoice_number": cn.get("original_invoice_number"),
                    "product": det.get("product_name"),
                    "pack_size": det.get("variant_name"),
                    "amount": round(float(cn.get("amount") or 0), 2),
                })

    if not confirm:
        return {
            "dry_run": True,
            "count": len(cns),
            "total_amount": total_amount,
            "mismatch_count": len(mismatches),
            "mismatches": mismatches,
            # Full backup payload. Admin UI can offer "Download JSON".
            "credit_notes_backup": cns,
        }

    # Confirm path: void every matched CN.
    now_iso = datetime.now(timezone.utc).isoformat()
    voided_reason = "Backfill error – rejection already deducted in invoice (upfront retailer)"
    ids_to_void = [c.get("id") for c in cns if c.get("id")]
    result = await db.retailer_credit_notes.update_many(
        {"id": {"$in": ids_to_void}},
        {"$set": {
            "status": "void",
            "voided_at": now_iso,
            "voided_reason": voided_reason,
            # Belt-and-braces: zero the pending so any sum-based reports
            # that don't filter by status still exclude these.
            "pending_amount": 0,
            "updated_at": now_iso,
        }},
    )
    logger.info(
        f"[VOID_BACKFILL_CN] admin={current_user.get('user_id')} "
        f"voided={result.modified_count} total=₹{total_amount}"
    )
    return {
        "dry_run": False,
        "voided_count": result.modified_count,
        "total_amount_voided": total_amount,
        "voided_reason": voided_reason,
    }



async def reconcile_100_upfront_credit_notes(
    retailer_id: Optional[str] = None,
    dry_run: bool = True,
    current_user: dict = Depends(get_current_user)
):
    """
    Find all rejections for 100% upfront retailers that don't have credit notes
    and create them. Unlike the regular backfill, this creates CNs even if
    no invoice is found (with pending linkage status).
    
    Query params:
        dry_run=true (default): Preview mode - shows what WOULD be created without creating
        dry_run=false: Actually creates the credit notes
    
    This is the manual trigger for the daily scheduled reconciliation job.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can run reconciliation")
    
    # Get all 100% upfront retailers
    retailer_query = {
        "role": "retailer",
        "upfront_collection_percentage": 100
    }
    if retailer_id:
        retailer_query["id"] = retailer_id
    
    upfront_retailers = await db.users.find(retailer_query, {"_id": 0, "id": 1, "company_name": 1, "name": 1, "commission_percentage": 1, "model_changed_at": 1}).to_list(None)
    
    if not upfront_retailers:
        return {"message": "No 100% upfront retailers found", "would_create": 0, "dry_run": dry_run}
    
    retailer_ids = [r.get("id") for r in upfront_retailers]
    retailer_map = {r.get("id"): r for r in upfront_retailers}
    
    # Get all rejections for these retailers
    rejections = await db.retailer_rejections.find({
        "retailer_id": {"$in": retailer_ids}
    }, {"_id": 0}).to_list(None)
    
    # Get all credit notes (to check which rejections already have CNs)
    credit_notes = await db.retailer_credit_notes.find({
        "retailer_id": {"$in": retailer_ids}
    }, {"_id": 0, "rejection_id": 1}).to_list(None)
    
    rejection_ids_with_cn = set(cn.get("rejection_id") for cn in credit_notes if cn.get("rejection_id"))
    
    # Find rejections without credit notes
    rejections_without_cn = [r for r in rejections if r.get("id") not in rejection_ids_with_cn]
    
    # First pass: collect all CNs that would be created (for both dry_run and actual run)
    cns_to_create = []
    skipped_before_model_change = 0
    skipped_zero_value = 0
    per_retailer_counts = {}  # retailer_name -> count
    
    for rejection in rejections_without_cn:
        ret_id = rejection.get("retailer_id")
        retailer = retailer_map.get(ret_id)
        
        if not retailer:
            continue
        
        rej_id = rejection.get("id")
        rejection_date = rejection.get("rejection_date", "")
        rejection_date_str = str(rejection_date)[:10]
        dispatch_id = rejection.get("dispatch_id")
        rejection_value = rejection.get("rejection_value", 0) or 0
        
        if rejection_value <= 0:
            skipped_zero_value += 1
            continue
        
        # Check if rejection falls under 100% upfront rules based on model_changed_at
        model_changed_at = retailer.get("model_changed_at")
        if model_changed_at and rejection_date_str < model_changed_at:
            # Rejection is before model change - use 50% rule (needs invoice + fully paid check)
            skipped_before_model_change += 1
            continue
        
        retailer_name = retailer.get("company_name", retailer.get("name", ""))
        commission_pct = retailer.get("commission_percentage", 0) or 0
        credit_amount = rejection_value * (1 - commission_pct / 100)
        
        # Track per-retailer counts
        if retailer_name not in per_retailer_counts:
            per_retailer_counts[retailer_name] = 0
        per_retailer_counts[retailer_name] += 1
        
        cns_to_create.append({
            "retailer_id": ret_id,
            "retailer": retailer,
            "rejection": rejection,
            "dispatch_id": dispatch_id,
            "rejection_date_str": rejection_date_str,
            "rejection_value": rejection_value,
            "credit_amount": credit_amount
        })
    
    # If dry_run, return preview without creating
    if dry_run:
        return {
            "dry_run": True,
            "message": f"Would create {len(cns_to_create)} credit notes",
            "would_create": len(cns_to_create),
            "per_retailer": per_retailer_counts,
            "summary": {
                "retailers_checked": len(upfront_retailers),
                "total_rejections": len(rejections),
                "rejections_without_cn": len(rejections_without_cn),
                "would_create": len(cns_to_create),
                "skipped_before_model_change": skipped_before_model_change,
                "skipped_zero_value": skipped_zero_value
            }
        }
    
    # Actually create the credit notes
    created_count = 0
    linked_count = 0
    unlinked_count = 0
    created_details = []
    
    for cn_data in cns_to_create:
        ret_id = cn_data["retailer_id"]
        retailer = cn_data["retailer"]
        rejection = cn_data["rejection"]
        dispatch_id = cn_data["dispatch_id"]
        rejection_date_str = cn_data["rejection_date_str"]
        rejection_value = cn_data["rejection_value"]
        credit_amount = cn_data["credit_amount"]
        
        rej_id = rejection.get("id")
        rejection_date = rejection.get("rejection_date", "")
        
        # Try to find matching invoice
        invoice = None
        
        if dispatch_id:
            # First try standard array query
            invoice = await db.retailer_invoices.find_one({
                "retailer_id": ret_id,
                "dispatch_ids": dispatch_id
            }, {"_id": 0})
            
            # If not found, try normalized lookup
            if not invoice:
                potential_invoices = await db.retailer_invoices.find({
                    "retailer_id": ret_id
                }, {"_id": 0}).to_list(500)
                
                for inv in potential_invoices:
                    raw_dispatch_ids = inv.get("dispatch_ids")
                    normalized = normalize_dispatch_ids(raw_dispatch_ids)
                    if dispatch_id in normalized:
                        invoice = inv
                        break
        
        # Fallback: find by date
        if not invoice:
            invoice = await db.retailer_invoices.find_one({
                "retailer_id": ret_id,
                "invoice_date": {"$regex": f"^{rejection_date_str}"}
            }, {"_id": 0})
        
        # Generate credit note
        retailer_name = retailer.get("company_name", retailer.get("name", ""))
        retailer_prefix = ''.join(c for c in retailer_name.upper() if c.isalpha())[:3] or "RET"
        credit_note_number = await get_next_credit_note_number(db, retailer_prefix)
        
        commission_pct = retailer.get("commission_percentage", 0) or 0
        
        has_invoice = invoice is not None
        
        credit_note = {
            "id": str(uuid.uuid4()),
            "credit_note_number": credit_note_number,
            "retailer_id": ret_id,
            "retailer_name": retailer_name,
            "original_invoice_id": invoice.get("id") if has_invoice else None,
            "original_invoice_number": invoice.get("invoice_number") if has_invoice else None,
            "rejection_id": rej_id,
            "rejection_date": rejection_date,
            "rejection_value": round(rejection_value, 2),
            "commission_percentage": commission_pct,
            "commission_deducted": round(rejection_value * commission_pct / 100, 2),
            "amount": round(credit_amount, 2),
            "rejection_details": [{
                "product_name": rejection.get("product_name"),
                "variant_name": rejection.get("variant_name"),
                "quantity": rejection.get("quantity"),
                "mrp": rejection.get("mrp"),
                "value": round(rejection_value, 2),
                "reason": rejection.get("reason")
            }],
            "status": "pending",
            "adjusted_amount": 0,
            "pending_amount": round(credit_amount, 2),
            "adjusted_against_invoices": [],
            "remarks": f"Reconciliation: Rejection on {rejection_date_str}" + (" - pending invoice linkage" if not has_invoice else ""),
            "created_by": current_user["user_id"],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "auto_generated": True,
            "invoice_linked": has_invoice
        }
        
        await db.retailer_credit_notes.insert_one(credit_note)
        created_count += 1
        if has_invoice:
            linked_count += 1
        else:
            unlinked_count += 1
        
        created_details.append({
            "credit_note_number": credit_note_number,
            "retailer": retailer_name,
            "invoice": invoice.get("invoice_number") if has_invoice else "PENDING LINKAGE",
            "rejection_value": round(rejection_value, 2),
            "credit_amount": round(credit_amount, 2),
            "product": rejection.get("product_name")
        })
    
    return {
        "dry_run": False,
        "message": f"Reconciliation complete. Created {created_count} credit notes.",
        "created_count": created_count,
        "per_retailer": per_retailer_counts,
        "summary": {
            "retailers_checked": len(upfront_retailers),
            "total_rejections": len(rejections),
            "rejections_without_cn": len(rejections_without_cn),
            "credit_notes_created": created_count,
            "with_invoice_linkage": linked_count,
            "pending_invoice_linkage": unlinked_count,
            "skipped_before_model_change": skipped_before_model_change
        },
        "created": created_details[:50]  # Limit to first 50
    }


@router.post("/admin/set-model-change-dates")
async def set_model_change_dates(
    current_user: dict = Depends(get_current_user)
):
    """
    ONE-TIME SETUP: Set model_changed_at date for Jai Bhawani and Savtamali.
    
    These retailers switched from 50% to 100% upfront model on June 18, 2026.
    This endpoint sets the model_changed_at field so the system knows to use:
    - 50% rule (reduce invoice) for rejections BEFORE June 18
    - 100% rule (instant credit note) for rejections ON or AFTER June 18
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can set model change dates")
    
    # The two retailers and their switch date
    retailers_to_update = [
        {"id": "f77940fb-3852-4155-9ad1-d90e5d7120ab", "name": "Jai Bhawani Traders Mundhwa"},
        {"id": "d36a4f17-bed0-4d8e-bb35-3e83825a0ce8", "name": "Savtamali"}
    ]
    model_change_date = "2026-06-18"
    
    results = []
    
    for retailer in retailers_to_update:
        # Update the retailer
        result = await db.users.update_one(
            {"id": retailer["id"]},
            {"$set": {"model_changed_at": model_change_date}}
        )
        
        # Verify the update
        updated_user = await db.users.find_one(
            {"id": retailer["id"]},
            {"_id": 0, "id": 1, "name": 1, "company_name": 1, "model_changed_at": 1, "upfront_collection_percentage": 1}
        )
        
        results.append({
            "retailer_id": retailer["id"],
            "retailer_name": retailer.get("company_name") or retailer.get("name", "Unknown"),
            "matched": result.matched_count,
            "modified": result.modified_count,
            "current_model_changed_at": updated_user.get("model_changed_at") if updated_user else None,
            "upfront_percentage": updated_user.get("upfront_collection_percentage") if updated_user else None
        })
    
    all_success = all(r["modified"] == 1 or r["current_model_changed_at"] == model_change_date for r in results)
    
    return {
        "success": all_success,
        "message": f"Set model_changed_at to {model_change_date} for Jai Bhawani and Savtamali",
        "model_change_date": model_change_date,
        "results": results
    }


@router.post("/retailer-credit-notes/fix-orphaned")
async def fix_orphaned_credit_notes(
    input: dict = {},
    current_user: dict = Depends(get_current_user)
):
    """
    Fix credit notes that are marked as 'adjusted' but reference deleted invoices.
    This resets them to 'pending' status so they can be adjusted against new invoices.
    
    Use this after deleting invoices that had credit notes adjusted against them.
    
    Body (optional): {"retailer_id": "xxx"} to fix only for a specific retailer
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can fix orphaned credit notes")
    
    retailer_id = input.get("retailer_id") if input else None
    
    # Build query for credit notes that are adjusted
    query = {"status": {"$in": ["adjusted", "partial"]}}
    if retailer_id:
        query["retailer_id"] = retailer_id
    
    credit_notes = await db.retailer_credit_notes.find(query, {"_id": 0}).to_list(1000)
    
    fixed_count = 0
    fixed_details = []
    
    for cn in credit_notes:
        adjusted_in_invoices = cn.get("adjusted_in_invoices", [])
        if not adjusted_in_invoices:
            continue
        
        # Check if any of the invoices the CN was adjusted against still exist
        orphaned_adjustments = []
        valid_adjustments = []
        total_orphaned_amount = 0
        
        for adj in adjusted_in_invoices:
            invoice_id = adj.get("invoice_id")
            invoice_number = adj.get("invoice_number")
            adj_amount = adj.get("adjusted_amount", adj.get("amount", 0))
            
            # Check if invoice exists
            invoice = await db.retailer_invoices.find_one({"id": invoice_id})
            if invoice:
                valid_adjustments.append(adj)
            else:
                orphaned_adjustments.append(adj)
                total_orphaned_amount += adj_amount
                logger.info(f"Found orphaned adjustment: CN {cn.get('credit_note_number')} -> deleted invoice {invoice_number}")
        
        if orphaned_adjustments:
            # Recalculate amounts
            total_amount = cn.get("amount", 0) or 0
            current_adjusted = cn.get("adjusted_amount", 0) or 0
            new_adjusted = max(0, current_adjusted - total_orphaned_amount)
            new_pending = total_amount - new_adjusted
            
            # Determine new status
            if new_adjusted <= 0:
                new_status = "pending"
            elif new_adjusted >= total_amount:
                new_status = "adjusted"
            else:
                new_status = "partial"
            
            # Update credit note
            await db.retailer_credit_notes.update_one(
                {"id": cn.get("id")},
                {"$set": {
                    "adjusted_amount": round(new_adjusted, 2),
                    "pending_amount": round(new_pending, 2),
                    "status": new_status,
                    "adjusted_in_invoices": valid_adjustments,
                    "updated_at": datetime.now(timezone.utc).isoformat()
                }}
            )
            
            fixed_count += 1
            fixed_details.append({
                "credit_note_number": cn.get("credit_note_number"),
                "retailer": cn.get("retailer_name"),
                "old_status": cn.get("status"),
                "new_status": new_status,
                "amount_freed": round(total_orphaned_amount, 2),
                "new_pending": round(new_pending, 2),
                "orphaned_invoices": [a.get("invoice_number") for a in orphaned_adjustments]
            })
    
    return {
        "message": f"Fixed {fixed_count} orphaned credit notes.",
        "fixed_count": fixed_count,
        "fixed_details": fixed_details
    }


@router.get("/retailer-credit-notes/diagnose-sync-issues")
async def diagnose_cn_invoice_sync_issues(
    retailer_id: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Diagnose credit notes that show as 'adjusted' but the corresponding invoice
    doesn't have the adjustment recorded (total_credit_adjusted / credit_note_adjustments).
    
    This finds data mismatches where:
    - CN has adjusted_in_invoices or adjusted_against_invoices pointing to an invoice
    - But the invoice's credit_note_adjustments doesn't include this CN
    - Or invoice's total_credit_adjusted doesn't match sum of CN adjustments
    
    Returns list of mismatches that need fixing.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can diagnose sync issues")
    
    # Find credit notes that have adjustments
    query = {
        "$or": [
            {"adjusted_in_invoices": {"$exists": True, "$ne": []}},
            {"adjusted_against_invoices": {"$exists": True, "$ne": []}}
        ]
    }
    if retailer_id:
        query["retailer_id"] = retailer_id
    
    credit_notes = await db.retailer_credit_notes.find(query, {"_id": 0}).to_list(10000)
    
    mismatches = []
    invoices_checked = set()
    
    for cn in credit_notes:
        cn_id = cn.get("id")
        cn_number = cn.get("credit_note_number")
        cn_amount = cn.get("amount", 0)
        
        # Get all adjustments (from both field names). Some legacy CN docs
        # have these fields stored as a string instead of a list; coerce
        # to list before concatenating or the endpoint 500s on first bad row.
        adj_a = cn.get("adjusted_in_invoices", [])
        adj_b = cn.get("adjusted_against_invoices", [])
        if not isinstance(adj_a, list):
            adj_a = []
        if not isinstance(adj_b, list):
            adj_b = []
        adjustments = adj_a + adj_b
        
        for adj in adjustments:
            invoice_id = adj.get("invoice_id")
            invoice_number = adj.get("invoice_number", "")
            adjusted_amount = adj.get("adjusted_amount", adj.get("amount", 0))
            
            if not invoice_id:
                continue
            
            # Get the invoice - try by id first, then by invoice_number
            invoice = await db.retailer_invoices.find_one({"id": invoice_id}, {"_id": 0})
            
            # If not found by id, try by invoice_number
            if not invoice and invoice_number:
                invoice = await db.retailer_invoices.find_one({"invoice_number": invoice_number}, {"_id": 0})
            
            if not invoice:
                # Invoice doesn't exist - this is an orphan (handled by fix-orphaned)
                mismatches.append({
                    "type": "INVOICE_NOT_FOUND",
                    "credit_note_id": cn_id,
                    "credit_note_number": cn_number,
                    "invoice_id": invoice_id,
                    "invoice_number": invoice_number,
                    "adjusted_amount": adjusted_amount,
                    "retailer": cn.get("retailer_name"),
                    "issue": f"Invoice {invoice_number} not found in database"
                })
                continue
            
            # Check if invoice has this CN in credit_note_adjustments
            inv_cn_adjustments = invoice.get("credit_note_adjustments", [])
            inv_credit_adjustments = invoice.get("credit_adjustments", [])  # Alternative field name
            
            cn_found_in_invoice = False
            cn_amount_in_invoice = 0
            
            # Check credit_note_adjustments (primary field)
            for inv_adj in inv_cn_adjustments:
                # Handle both dict and string formats
                if isinstance(inv_adj, dict):
                    if inv_adj.get("credit_note_id") == cn_id or inv_adj.get("credit_note_number") == cn_number:
                        cn_found_in_invoice = True
                        cn_amount_in_invoice = inv_adj.get("adjusted_amount", inv_adj.get("amount", 0))
                        break
                elif isinstance(inv_adj, str) and (inv_adj == cn_id or inv_adj == cn_number):
                    cn_found_in_invoice = True
                    # Amount unknown when stored as string
                    break
            
            # Check credit_adjustments (alternative field)
            if not cn_found_in_invoice:
                for inv_adj in inv_credit_adjustments:
                    if isinstance(inv_adj, dict):
                        if inv_adj.get("credit_note_id") == cn_id or inv_adj.get("credit_note_number") == cn_number:
                            cn_found_in_invoice = True
                            cn_amount_in_invoice = inv_adj.get("amount_adjusted", inv_adj.get("amount", 0))
                            break
                    elif isinstance(inv_adj, str) and (inv_adj == cn_id or inv_adj == cn_number):
                        cn_found_in_invoice = True
                        break
            
            if not cn_found_in_invoice:
                # CN says adjusted against invoice, but invoice doesn't have this CN
                mismatches.append({
                    "type": "CN_NOT_IN_INVOICE",
                    "credit_note_id": cn_id,
                    "credit_note_number": cn_number,
                    "invoice_id": invoice_id,
                    "invoice_number": invoice.get("invoice_number"),
                    "adjusted_amount": adjusted_amount,
                    "retailer": cn.get("retailer_name"),
                    "invoice_total_credit_adjusted": invoice.get("total_credit_adjusted", 0),
                    "invoice_credit_note_adjustments": len(inv_cn_adjustments),
                    "issue": f"CN {cn_number} claims adjustment of ₹{adjusted_amount} against {invoice.get('invoice_number')}, but invoice doesn't have this CN recorded"
                })
            elif abs(cn_amount_in_invoice - adjusted_amount) > 0.01:
                # Amount mismatch
                mismatches.append({
                    "type": "AMOUNT_MISMATCH",
                    "credit_note_id": cn_id,
                    "credit_note_number": cn_number,
                    "invoice_id": invoice_id,
                    "invoice_number": invoice.get("invoice_number"),
                    "cn_says_adjusted": adjusted_amount,
                    "invoice_says_adjusted": cn_amount_in_invoice,
                    "retailer": cn.get("retailer_name"),
                    "issue": f"Amount mismatch: CN says ₹{adjusted_amount}, invoice says ₹{cn_amount_in_invoice}"
                })
            
            # Track invoice for total check
            invoices_checked.add(invoice_id)
    
    # Also check invoices where total_credit_adjusted doesn't match sum of credit_note_adjustments
    total_mismatch_count = 0
    for inv_id in invoices_checked:
        invoice = await db.retailer_invoices.find_one({"id": inv_id}, {"_id": 0})
        if not invoice:
            continue
        
        stored_total = invoice.get("total_credit_adjusted", 0) or 0
        adjustments = invoice.get("credit_note_adjustments", [])
        calculated_total = sum(
            (adj.get("adjusted_amount", adj.get("amount", 0)) or 0) if isinstance(adj, dict) else 0
            for adj in adjustments
        )
        
        if abs(stored_total - calculated_total) > 0.01:
            total_mismatch_count += 1
            mismatches.append({
                "type": "TOTAL_MISMATCH",
                "invoice_id": inv_id,
                "invoice_number": invoice.get("invoice_number"),
                "retailer": invoice.get("retailer_name"),
                "stored_total_credit_adjusted": stored_total,
                "calculated_from_adjustments": calculated_total,
                "issue": f"Invoice total_credit_adjusted (₹{stored_total}) doesn't match sum of adjustments (₹{calculated_total})"
            })
    
    # Summary by type
    summary = {
        "total_mismatches": len(mismatches),
        "by_type": {
            "CN_NOT_IN_INVOICE": len([m for m in mismatches if m["type"] == "CN_NOT_IN_INVOICE"]),
            "INVOICE_NOT_FOUND": len([m for m in mismatches if m["type"] == "INVOICE_NOT_FOUND"]),
            "AMOUNT_MISMATCH": len([m for m in mismatches if m["type"] == "AMOUNT_MISMATCH"]),
            "TOTAL_MISMATCH": len([m for m in mismatches if m["type"] == "TOTAL_MISMATCH"])
        },
        "credit_notes_checked": len(credit_notes),
        "invoices_checked": len(invoices_checked)
    }
    
    return {
        "message": f"Found {len(mismatches)} sync issues",
        "summary": summary,
        "mismatches": mismatches
    }


@router.post("/retailer-credit-notes/fix-sync-issues")
async def fix_cn_invoice_sync_issues(
    input: dict = {},
    current_user: dict = Depends(get_current_user)
):
    """
    Fix credit note / invoice sync issues found by diagnose-sync-issues.
    
    This updates invoices to include credit note adjustments that are missing.
    It ensures that if a CN says it's adjusted against an invoice, the invoice
    also has the corresponding credit_note_adjustments and total_credit_adjusted.
    
    Body (optional): 
    - {"retailer_id": "xxx"} to fix only for a specific retailer
    - {"dry_run": true} to see what would be fixed without making changes
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can fix sync issues")
    
    retailer_id = input.get("retailer_id") if input else None
    dry_run = input.get("dry_run", False) if input else False
    
    # Find credit notes that have adjustments
    query = {
        "$or": [
            {"adjusted_in_invoices": {"$exists": True, "$ne": []}},
            {"adjusted_against_invoices": {"$exists": True, "$ne": []}}
        ]
    }
    if retailer_id:
        query["retailer_id"] = retailer_id
    
    credit_notes = await db.retailer_credit_notes.find(query, {"_id": 0}).to_list(10000)
    
    # Build a map of invoice_id -> list of CN adjustments that should be on it
    invoice_cn_map = {}  # invoice_id -> [{cn_id, cn_number, adjusted_amount, cn_data...}]
    
    for cn in credit_notes:
        cn_id = cn.get("id")
        cn_number = cn.get("credit_note_number")
        
        # Get all adjustments (from both field names). Some legacy CN docs
        # have these fields stored as a string instead of a list; coerce
        # to list before concatenating or the endpoint 500s on first bad row.
        adj_a = cn.get("adjusted_in_invoices", [])
        adj_b = cn.get("adjusted_against_invoices", [])
        if not isinstance(adj_a, list):
            adj_a = []
        if not isinstance(adj_b, list):
            adj_b = []
        adjustments = adj_a + adj_b
        
        for adj in adjustments:
            invoice_id = adj.get("invoice_id")
            invoice_number = adj.get("invoice_number", "")
            if not invoice_id:
                continue
            
            adjusted_amount = adj.get("adjusted_amount", adj.get("amount", 0))
            adjusted_at = adj.get("adjusted_at", adj.get("date", ""))
            
            # Use a composite key to track both id and number for later lookup
            map_key = f"{invoice_id}|{invoice_number}"
            if map_key not in invoice_cn_map:
                invoice_cn_map[map_key] = {
                    "invoice_id": invoice_id,
                    "invoice_number": invoice_number,
                    "adjustments": []
                }
            
            invoice_cn_map[map_key]["adjustments"].append({
                "credit_note_id": cn_id,
                "credit_note_number": cn_number,
                "credit_note_date": cn.get("created_at", ""),
                "original_invoice_id": cn.get("original_invoice_id", ""),
                "original_invoice_number": cn.get("original_invoice_number", ""),
                "original_amount": cn.get("amount", 0),
                "adjusted_amount": adjusted_amount,
                "rejection_details": cn.get("rejection_details", []),
                "rejection_id": cn.get("rejection_id"),
                "rejection_date": cn.get("rejection_date", ""),
                "source": cn.get("source", "rejection"),
                "adjusted_at": adjusted_at
            })
    
    fixed_count = 0
    fixed_details = []
    skipped_not_found = 0
    skipped_already_correct = 0
    stale_totals_fixed = 0  # Sub-count: invoices where CN entries were present but totals were stale
    
    for map_key, data in invoice_cn_map.items():
        invoice_id = data["invoice_id"]
        invoice_number = data["invoice_number"]
        cn_adjustments = data["adjustments"]
        
        # Get the invoice - try by id first, then by invoice_number
        invoice = await db.retailer_invoices.find_one({"id": invoice_id}, {"_id": 0})
        
        # If not found by id, try by invoice_number
        if not invoice and invoice_number:
            invoice = await db.retailer_invoices.find_one({"invoice_number": invoice_number}, {"_id": 0})
        
        if not invoice:
            skipped_not_found += 1
            continue
        
        # Get existing adjustments on the invoice
        existing_adjustments = invoice.get("credit_note_adjustments", [])
        # Handle both dict and string formats in existing adjustments
        existing_cn_ids = set()
        for adj in existing_adjustments:
            if isinstance(adj, dict):
                cn_id_val = adj.get("credit_note_id")
                if cn_id_val:
                    existing_cn_ids.add(cn_id_val)
            elif isinstance(adj, str):
                existing_cn_ids.add(adj)
        
        # Find CN adjustments that are missing from the invoice
        missing_adjustments = []
        for cn_adj in cn_adjustments:
            if cn_adj["credit_note_id"] not in existing_cn_ids:
                missing_adjustments.append(cn_adj)
        
        # Merge existing + missing adjustments (missing_adjustments may be [])
        # First, normalize existing_adjustments to dict format if they're strings
        normalized_existing = []
        for adj in existing_adjustments:
            if isinstance(adj, dict):
                normalized_existing.append(adj)
            # Skip string entries - they'll be replaced by the missing_adjustments with proper data
        
        merged_adjustments = normalized_existing + missing_adjustments
        
        # Calculate new total from the canonical adjustments array
        new_total_credit_adjusted = sum(
            (adj.get("adjusted_amount", adj.get("amount", 0)) or 0) if isinstance(adj, dict) else 0
            for adj in merged_adjustments
        )
        
        # Calculate new final_payable
        net_payable = invoice.get("net_payable", 0) or 0
        paid_amount = invoice.get("paid_amount", 0) or 0
        new_final_payable = net_payable - new_total_credit_adjusted
        remaining_amount = max(0, new_final_payable - paid_amount)
        
        # Determine new payment status
        old_status = invoice.get("payment_status", "pending")
        if new_final_payable <= 0.01 or paid_amount >= new_final_payable - 0.01:
            new_payment_status = "paid"
        elif paid_amount > 0 or new_total_credit_adjusted > 0:
            new_payment_status = "partial"
        else:
            new_payment_status = "pending"
        
        # Detect stale rolled-up totals even when CN entries are all present.
        # This is the "total mismatch" case that the endpoint used to skip.
        stored_total = invoice.get("total_credit_adjusted", 0) or 0
        stored_final = invoice.get("final_payable")
        if stored_final is None:
            stored_final = net_payable
        totals_stale = (
            abs(stored_total - new_total_credit_adjusted) > 0.01
            or abs((stored_final or 0) - new_final_payable) > 0.01
            or old_status != new_payment_status
        )
        
        # Nothing missing AND nothing stale → truly already correct
        if not missing_adjustments and not totals_stale:
            skipped_already_correct += 1
            continue
        
        fix_detail = {
            "invoice_id": invoice.get("id"),  # Use the actual found invoice's id
            "invoice_number": invoice.get("invoice_number"),
            "retailer": invoice.get("retailer_name"),
            "missing_cn_count": len(missing_adjustments),
            "missing_cns": [adj["credit_note_number"] for adj in missing_adjustments],
            "missing_amount": sum(adj["adjusted_amount"] for adj in missing_adjustments),
            "old_total_credit_adjusted": invoice.get("total_credit_adjusted", 0),
            "new_total_credit_adjusted": round(new_total_credit_adjusted, 2),
            "old_final_payable": invoice.get("final_payable", net_payable),
            "new_final_payable": round(new_final_payable, 2),
            "old_payment_status": old_status,
            "new_payment_status": new_payment_status,
            "fix_type": "missing_cn_entries" if missing_adjustments else "stale_totals_only",
        }
        
        if not missing_adjustments:
            stale_totals_fixed += 1
        
        if not dry_run:
            # Update the invoice using its actual id from the found document
            actual_invoice_id = invoice.get("id")
            update_result = await db.retailer_invoices.update_one(
                {"id": actual_invoice_id},
                {"$set": {
                    "credit_note_adjustments": merged_adjustments,
                    "total_credit_adjusted": round(new_total_credit_adjusted, 2),
                    "final_payable": round(new_final_payable, 2),
                    "remaining_amount": round(remaining_amount, 2),
                    "status": new_payment_status,
                    "payment_status": new_payment_status,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "cn_sync_fixed_at": datetime.now(timezone.utc).isoformat()
                }}
            )
            fix_detail["update_matched"] = update_result.matched_count
            fix_detail["update_modified"] = update_result.modified_count
        
        fixed_count += 1
        fixed_details.append(fix_detail)

    # --- Second pass: realign retailer_credit_notes.pending_amount + status ---
    # The pending endpoint and the admin credit-total are now live-derived
    # (amount - adjusted_amount, no status filter), so stored pending_amount
    # and status on retailer_credit_notes must mirror that same formula or
    # legacy readers will diverge. This loop walks every CN (or every CN
    # for a specific retailer when retailer_id is scoped) and rewrites the
    # stored values when they differ from the live residual.
    cn_scope: dict = {}
    if retailer_id:
        cn_scope["retailer_id"] = retailer_id
    all_cns_for_sync = await db.retailer_credit_notes.find(
        cn_scope, {"_id": 0}
    ).to_list(50000)
    cn_realigned = 0
    cn_realigned_details = []
    now_iso = datetime.now(timezone.utc).isoformat()
    for cn in all_cns_for_sync:
        # Preserve terminal/manually-set statuses. "voided", "cancelled",
        # "refunded" are not derivable from residual - they're explicit
        # admin states that must survive the realignment.
        current_status = cn.get("status")
        if current_status in ("void", "voided", "cancelled", "refunded"):
            continue
        amt = cn.get("amount", 0) or 0
        adj = cn.get("adjusted_amount", 0) or 0
        residual = round(amt - adj, 2)
        if residual < 0:
            residual = 0.0
        # Derive status from the same residual so admin/UI never see a
        # "pending" CN that has no residual left.
        if residual <= 0.01:
            new_cn_status = "adjusted"
        elif adj > 0:
            new_cn_status = "partial"
        else:
            new_cn_status = "pending"
        stored_pending = cn.get("pending_amount")
        stored_status = cn.get("status")
        needs_pending = stored_pending is None or abs((stored_pending or 0) - residual) > 0.01
        needs_status = stored_status != new_cn_status
        if not (needs_pending or needs_status):
            continue
        if not dry_run:
            await db.retailer_credit_notes.update_one(
                {"id": cn.get("id")},
                {"$set": {
                    "pending_amount": residual,
                    "status": new_cn_status,
                    "cn_realigned_at": now_iso,
                }},
            )
        cn_realigned += 1
        if len(cn_realigned_details) < 500:  # cap payload size
            cn_realigned_details.append({
                "credit_note_id": cn.get("id"),
                "credit_note_number": cn.get("credit_note_number"),
                "retailer_id": cn.get("retailer_id"),
                "amount": amt,
                "adjusted_amount": adj,
                "old_pending": stored_pending,
                "new_pending": residual,
                "old_status": stored_status,
                "new_status": new_cn_status,
            })

    action = "Would fix" if dry_run else "Fixed"
    return {
        "message": f"{action} {fixed_count} invoices with CN sync issues; realigned {cn_realigned} credit notes",
        "dry_run": dry_run,
        "summary": {
            "invoices_fixed": fixed_count,
            "invoices_fixed_missing_cn_entries": fixed_count - stale_totals_fixed,
            "invoices_fixed_stale_totals_only": stale_totals_fixed,
            "invoices_not_found": skipped_not_found,
            "invoices_already_correct": skipped_already_correct,
            "total_invoices_checked": len(invoice_cn_map),
            "credit_notes_realigned": cn_realigned,
            "total_credit_notes_checked": len(all_cns_for_sync),
        },
        "fixed_details": fixed_details,
        "cn_realigned_details": cn_realigned_details,
    }


@router.post("/retailer-invoices/fix-rejection-data")
async def fix_invoice_rejection_data(
    input: dict = {},
    current_user: dict = Depends(get_current_user)
):
    """
    Fix invoices that have incorrect rejection_amount stored.
    This recalculates rejection_amount from actual retailer_rejections records.
    
    GUARD: Skips 100% upfront retailers - their rejections are handled via Credit Notes, not invoice deductions.
    
    Body (optional): {"retailer_id": "xxx", "invoice_id": "yyy"} to fix specific retailer/invoice
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can fix invoice rejection data")
    
    retailer_id = input.get("retailer_id") if input else None
    invoice_id = input.get("invoice_id") if input else None
    
    # Build query
    query = {}
    if retailer_id:
        query["retailer_id"] = retailer_id
    if invoice_id:
        query["id"] = invoice_id
    
    invoices = await db.retailer_invoices.find(query, {"_id": 0}).to_list(500)
    
    # Pre-fetch all retailer data for upfront percentage check
    retailer_ids = list(set(inv.get("retailer_id") for inv in invoices if inv.get("retailer_id")))
    retailers_data = {}
    for rid in retailer_ids:
        retailer = await db.users.find_one({"id": rid}, {"_id": 0, "id": 1, "upfront_collection_percentage": 1, "company_name": 1})
        if retailer:
            retailers_data[rid] = retailer
    
    fixed_count = 0
    skipped_100_upfront = 0
    fixed_details = []
    
    for inv in invoices:
        inv_id = inv.get("id")
        inv_retailer_id = inv.get("retailer_id")
        dispatch_ids = inv.get("dispatch_ids", [])
        old_rejection = inv.get("rejection_amount", 0) or 0
        old_gross = inv.get("gross_value", 0) or 0
        old_total_mrp = inv.get("total_mrp_value", 0) or 0
        
        # GUARD: Skip 100% upfront retailers - their rejections are handled via Credit Notes
        retailer_data = retailers_data.get(inv_retailer_id, {})
        is_100_upfront = (retailer_data.get("upfront_collection_percentage", 0) or 0) == 100
        if is_100_upfront:
            skipped_100_upfront += 1
            continue
        
        # Calculate actual rejection from retailer_rejections that match this invoice's dispatches
        actual_rejection = 0
        rejection_details = []
        
        for dispatch_id in dispatch_ids:
            # Find rejections that reference this dispatch
            rejections = await db.retailer_rejections.find({
                "dispatch_id": dispatch_id
            }, {"_id": 0}).to_list(100)
            
            for rej in rejections:
                for item in rej.get("items", []):
                    item_value = item.get("value", 0) or (item.get("quantity", 0) * item.get("mrp", 0))
                    actual_rejection += item_value
                    rejection_details.append({
                        "product": item.get("product_name"),
                        "qty": item.get("quantity"),
                        "value": item_value
                    })
        
        # Check if there's a mismatch
        if abs(old_rejection - actual_rejection) > 0.01:
            # Recalculate total_mrp_value
            new_total_mrp = old_gross - actual_rejection
            
            # Update the invoice
            await db.retailer_invoices.update_one(
                {"id": inv_id},
                {"$set": {
                    "rejection_amount": round(actual_rejection, 2),
                    "total_mrp_value": round(new_total_mrp, 2),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "rejection_data_fixed": True,
                    "rejection_fix_details": {
                        "old_rejection": old_rejection,
                        "new_rejection": actual_rejection,
                        "fixed_at": datetime.now(timezone.utc).isoformat(),
                        "fixed_by": current_user["user_id"]
                    }
                }}
            )
            
            fixed_count += 1
            fixed_details.append({
                "invoice_number": inv.get("invoice_number"),
                "retailer": inv.get("retailer_name"),
                "old_rejection": old_rejection,
                "new_rejection": round(actual_rejection, 2),
                "difference": round(old_rejection - actual_rejection, 2),
                "rejection_items": rejection_details[:5]  # Show first 5 items
            })
    
    return {
        "message": f"Fixed {fixed_count} invoices with incorrect rejection data. Skipped {skipped_100_upfront} invoices for 100% upfront retailers (handled via Credit Notes).",
        "fixed_count": fixed_count,
        "skipped_100_upfront": skipped_100_upfront,
        "fixed_details": fixed_details
    }



@router.post("/retailer-invoices/cleanup-100-upfront-rejections")
async def cleanup_100_upfront_rejections(
    current_user: dict = Depends(get_current_user)
):
    """
    One-time cleanup endpoint: Finds all invoices for 100% upfront retailers that have
    rejection_amount > 0, and resets them to:
      - rejection_amount = 0
      - total_mrp_value = gross_value
      - Recalculates commission_amount and net_payable
    
    For 100% upfront retailers, rejections are handled via Credit Notes, not invoice deductions.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can run this cleanup")
    
    # Find all 100% upfront retailers
    upfront_retailers = await db.users.find(
        {"role": "retailer", "upfront_collection_percentage": 100},
        {"_id": 0, "id": 1, "company_name": 1, "name": 1, "commission_percentage": 1}
    ).to_list(100)
    
    upfront_retailer_ids = [r["id"] for r in upfront_retailers]
    retailer_commission_map = {r["id"]: r.get("commission_percentage", 0) or 0 for r in upfront_retailers}
    retailer_name_map = {r["id"]: r.get("company_name") or r.get("name", "Unknown") for r in upfront_retailers}
    
    if not upfront_retailer_ids:
        return {
            "message": "No 100% upfront retailers found.",
            "fixed_count": 0,
            "fixed_details": []
        }
    
    # Find invoices for these retailers with rejection_amount > 0
    invoices_to_fix = await db.retailer_invoices.find({
        "retailer_id": {"$in": upfront_retailer_ids},
        "rejection_amount": {"$gt": 0}
    }, {"_id": 0}).to_list(500)
    
    fixed_count = 0
    fixed_details = []
    
    for inv in invoices_to_fix:
        inv_id = inv.get("id")
        retailer_id = inv.get("retailer_id")
        retailer_name = retailer_name_map.get(retailer_id, inv.get("retailer_name", "Unknown"))
        
        old_rejection = inv.get("rejection_amount", 0) or 0
        gross_value = inv.get("gross_value", 0) or 0
        old_total_mrp = inv.get("total_mrp_value", 0) or 0
        old_commission = inv.get("commission_amount", 0) or 0
        old_net_payable = inv.get("net_payable", 0) or 0
        
        # Recalculate with rejection_amount = 0
        new_total_mrp = gross_value  # No rejection deducted
        commission_pct = retailer_commission_map.get(retailer_id, inv.get("commission_percentage", 0) or 0)
        new_commission = round(gross_value * commission_pct / 100, 2)
        new_net_payable = round(gross_value - new_commission, 2)
        
        # Update the invoice
        await db.retailer_invoices.update_one(
            {"id": inv_id},
            {"$set": {
                "rejection_amount": 0,
                "total_mrp_value": round(new_total_mrp, 2),
                "commission_amount": new_commission,
                "net_payable": new_net_payable,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "upfront_rejection_cleanup": {
                    "cleaned_at": datetime.now(timezone.utc).isoformat(),
                    "cleaned_by": current_user["user_id"],
                    "old_rejection": old_rejection,
                    "old_total_mrp": old_total_mrp,
                    "old_commission": old_commission,
                    "old_net_payable": old_net_payable
                }
            }}
        )
        
        fixed_count += 1
        fixed_details.append({
            "invoice_number": inv.get("invoice_number"),
            "retailer": retailer_name,
            "invoice_date": inv.get("invoice_date", "")[:10],
            "old_rejection": old_rejection,
            "gross_value": gross_value,
            "old_total_mrp": old_total_mrp,
            "new_total_mrp": new_total_mrp,
            "old_commission": old_commission,
            "new_commission": new_commission,
            "old_net_payable": old_net_payable,
            "new_net_payable": new_net_payable
        })
        
        logger.info(f"[100% UPFRONT CLEANUP] Invoice {inv.get('invoice_number')}: rejection ₹{old_rejection} -> ₹0, net_payable ₹{old_net_payable} -> ₹{new_net_payable}")
    
    return {
        "message": f"Cleaned up {fixed_count} invoices for 100% upfront retailers. Rejection amounts reset to 0, values recalculated.",
        "fixed_count": fixed_count,
        "upfront_retailers_count": len(upfront_retailer_ids),
        "fixed_details": fixed_details
    }


class RemoveCreditAdjustmentInput(BaseModel):
    invoice_id: str

@router.post("/retailer-credit-notes/backfill-rejection-details")
async def backfill_credit_note_rejection_details(current_user: dict = Depends(get_current_user)):
    """Backfill rejection_details for credit notes that have linked rejections but missing details"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Not authorized")
    
    updated_count = 0
    skipped_count = 0
    no_rejection_link = 0
    
    # Find all credit notes
    credit_notes = await db.retailer_credit_notes.find({}, {"_id": 0}).to_list(1000)
    
    for cn in credit_notes:
        # Check if rejection_details are complete
        existing_details = cn.get("rejection_details", [])
        first_detail = existing_details[0] if existing_details else {}
        
        # If details are already complete, skip
        qty = first_detail.get("quantity") or first_detail.get("rejected_qty")
        rate = first_detail.get("mrp") or first_detail.get("rate")
        if qty and rate:
            skipped_count += 1
            continue
        
        # Try to find the linked rejection
        rejection_id = cn.get("rejection_id")
        if not rejection_id:
            no_rejection_link += 1
            continue
        
        rejection = await db.retailer_rejections.find_one({"id": rejection_id}, {"_id": 0})
        if not rejection:
            no_rejection_link += 1
            continue
        
        # Build proper rejection_details from the rejection record
        new_details = [{
            "product_id": rejection.get("product_id"),
            "product_name": rejection.get("product_name"),
            "variant_id": rejection.get("variant_id"),
            "variant_name": rejection.get("variant_name"),
            "rejected_qty": rejection.get("quantity"),
            "quantity": rejection.get("quantity"),
            "rate": rejection.get("mrp"),
            "mrp": rejection.get("mrp"),
            "rejected_amount": rejection.get("quantity", 0) * (rejection.get("mrp") or 0),
            "value": rejection.get("quantity", 0) * (rejection.get("mrp") or 0),
            "reason": rejection.get("reason")
        }]
        
        # Update the credit note
        await db.retailer_credit_notes.update_one(
            {"id": cn.get("id")},
            {"$set": {"rejection_details": new_details}}
        )
        updated_count += 1
    
    return {
        "message": f"Backfill completed. Updated: {updated_count}, Skipped (complete): {skipped_count}, No rejection link: {no_rejection_link}",
        "updated_count": updated_count,
        "skipped_count": skipped_count,
        "no_rejection_link": no_rejection_link
    }

@router.post("/retailer-credit-notes/{credit_note_id}/remove-adjustment")
async def remove_credit_adjustment(
    credit_note_id: str,
    input: RemoveCreditAdjustmentInput,
    current_user: dict = Depends(get_current_user)
):
    """Remove a credit note adjustment from an invoice and restore the credit"""
    credit_note = await db.retailer_credit_notes.find_one({"id": credit_note_id}, {"_id": 0})
    if not credit_note:
        raise HTTPException(status_code=404, detail="Credit note not found")
    
    # Find the adjustment record for this invoice
    adjustments = credit_note.get("adjusted_against_invoices", [])
    adjustment = next((adj for adj in adjustments if adj.get("invoice_id") == input.invoice_id), None)
    
    if not adjustment:
        raise HTTPException(status_code=404, detail="No adjustment found for this invoice")
    
    adj_amount = adjustment.get("amount", 0)
    
    # Get the invoice
    invoice = await db.retailer_invoices.find_one({"id": input.invoice_id}, {"_id": 0})
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    
    # Remove the adjustment from credit note and restore pending amount
    new_adjustments = [adj for adj in adjustments if adj.get("invoice_id") != input.invoice_id]
    new_adjusted_amount = max(0, (credit_note.get("adjusted_amount", 0) or 0) - adj_amount)
    new_pending = (credit_note.get("amount", 0) or 0) - new_adjusted_amount
    
    # Determine new status
    if new_adjusted_amount <= 0.01:
        new_status = "pending"
    elif new_pending <= 0.01:
        new_status = "adjusted"
    else:
        new_status = "partial"
    
    await db.retailer_credit_notes.update_one(
        {"id": credit_note_id},
        {
            "$set": {
                "adjusted_against_invoices": new_adjustments,
                "adjusted_amount": round(new_adjusted_amount, 2),
                "pending_amount": round(new_pending, 2),
                "status": new_status,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }
        }
    )
    
    # Update the invoice paid_amount (reduce by the credit amount that was removed)
    new_paid = max(0, (invoice.get("paid_amount", 0) or 0) - adj_amount)
    net_payable = invoice.get("net_payable", 0) or 0
    
    # Determine new invoice payment status
    if new_paid >= net_payable - 0.01:
        inv_status = "paid"
    elif new_paid > 0:
        inv_status = "partial"
    else:
        inv_status = "pending"
    
    await db.retailer_invoices.update_one(
        {"id": input.invoice_id},
        {
            "$set": {
                "paid_amount": round(new_paid, 2),
                "payment_status": inv_status,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }
        }
    )
    
    return {
        "message": "Credit adjustment removed successfully",
        "restored_amount": adj_amount,
        "credit_note_pending": round(new_pending, 2),
        "invoice_paid_amount": round(new_paid, 2),
        "invoice_status": inv_status
    }


# ------------ RETAILER INVOICES ------------
@router.get("/retailer-invoices")
async def get_retailer_invoices(
    response: Response,
    retailer_id: str = None,
    start_date: str = None,
    end_date: str = None,
    limit: int = 200,
    page: int = 1,
    page_size: Optional[int] = None,
    current_user: dict = Depends(get_current_user)
):
    query = {}
    if current_user["role"] == "retailer":
        query["retailer_id"] = current_user["user_id"]
    elif retailer_id:
        query["retailer_id"] = retailer_id
    
    # Date filtering for performance
    if start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = start_date
        if end_date:
            date_query["$lte"] = end_date + "T23:59:59"
        query["invoice_date"] = date_query
    
    # Server-side pagination. page_size (when set) wins over limit; capped at 50000
    # to allow backup exports while preventing unbounded requests.
    effective_page_size = min(page_size if page_size is not None else limit, 50000)
    effective_page = max(page, 1)
    skip = (effective_page - 1) * effective_page_size
    
    total = await db.retailer_invoices.count_documents(query)
    response.headers["X-Total-Count"] = str(total)
    response.headers["X-Page"] = str(effective_page)
    response.headers["X-Page-Size"] = str(effective_page_size)
    
    invoices = await db.retailer_invoices.find(query, {"_id": 0}).sort(
        "invoice_date", -1
    ).skip(skip).limit(effective_page_size).to_list(effective_page_size)
    
    # PERFORMANCE: Check if items need enrichment with rejected_qty
    # An invoice needs enrichment if:
    # 1. It has rejection_amount but items don't have rejected_qty, OR
    # 2. It doesn't have rejection_amount but has dispatch_ids (old invoice)
    def needs_item_enrichment(inv):
        items = inv.get("items", [])
        has_rejection_amount = (inv.get("rejection_amount") or 0) > 0
        has_item_rejections = any(item.get("rejected_qty", 0) > 0 for item in items)
        has_dispatch_ids = bool(inv.get("dispatch_ids"))
        
        # If has rejection amount but no item-level rejections, needs enrichment
        if has_rejection_amount and not has_item_rejections and has_dispatch_ids:
            return True
        # If no rejection amount but has dispatch_ids, might need enrichment (old invoice)
        if not has_rejection_amount and has_dispatch_ids:
            return True
        return False
    
    invoices_needing_enrichment = [inv for inv in invoices if needs_item_enrichment(inv)]
    
    # Limit enrichment to only 10 invoices per request to avoid timeout
    if len(invoices_needing_enrichment) > 10:
        invoices_needing_enrichment = invoices_needing_enrichment[:10]
    
    # Enrich invoices with rejection data if not already present
    # This handles older invoices that don't have rejection_amount or rejected_qty in items
    for invoice in invoices_needing_enrichment:
        # Get all dispatch_ids for this invoice
        dispatch_ids = invoice.get("dispatch_ids", [])
        
        # Handle case where dispatch_ids is stored as a string (e.g., "['id1', 'id2']")
        if isinstance(dispatch_ids, str):
            try:
                import ast
                dispatch_ids = ast.literal_eval(dispatch_ids)
            except Exception:
                dispatch_ids = []
        
        if not dispatch_ids or not isinstance(dispatch_ids, list) or len(dispatch_ids) == 0:
            continue
        
        # Get dispatches to find the dispatch dates and retailer
        try:
            dispatches = await db.retailer_dispatches.find(
                {"id": {"$in": dispatch_ids}},
                {"_id": 0, "dispatch_date": 1, "retailer_id": 1}
            ).to_list(100)
        except Exception:
            continue
        
        if not dispatches:
            continue
        
        retailer_id = invoice.get("retailer_id") or dispatches[0].get("retailer_id")
        dispatch_dates = list(set([d.get("dispatch_date", "")[:10] for d in dispatches if d.get("dispatch_date")]))
        
        if not dispatch_dates:
            continue
        
        # Fetch rejections for these dispatch dates and retailer
        rejection_query = {
            "retailer_id": retailer_id,
            "rejection_date": {"$regex": f"^({'|'.join(dispatch_dates)})"}
        }
        rejections = await db.retailer_rejections.find(rejection_query, {"_id": 0}).to_list(500)
        
        # Group rejections by product AND date (key = product_id_date) to avoid cross-date summing
        rejections_by_product_date = {}
        for rej in rejections:
            product_id = rej.get("product_id")
            product_name = rej.get("product_name", "").strip()
            rejection_date = rej.get("rejection_date", "")[:10]  # YYYY-MM-DD
            key = f"{product_id or product_name}_{rejection_date}"
            if key not in rejections_by_product_date:
                rejections_by_product_date[key] = {"qty": 0, "value": 0}
            rejections_by_product_date[key]["qty"] += rej.get("quantity", 0) or 0
            rejections_by_product_date[key]["value"] += rej.get("rejection_value", 0) or 0
        
        # Build dispatch_id to date mapping from the dispatches we fetched
        dispatch_id_to_date = {}
        for d in dispatches:
            dispatch_id_to_date[d.get("id")] = d.get("dispatch_date", "")[:10]
        
        # Also need to get the full dispatch data to know which items came from which dispatch
        full_dispatches = await db.retailer_dispatches.find(
            {"id": {"$in": dispatch_ids}},
            {"_id": 0}
        ).to_list(100)
        
        # Build a map of dispatch items by dispatch_id for matching
        dispatch_items_map = {}
        for d in full_dispatches:
            dispatch_items_map[d.get("id")] = {
                "date": d.get("dispatch_date", "")[:10],
                "items": d.get("items", [])
            }
        
        # Update invoice items with rejected_qty - match by product AND dispatch date
        total_rejection_value = 0
        for item in invoice.get("items", []):
            product_id = item.get("product_id")
            product_name = item.get("product_name", "").strip()
            product_key = product_id or product_name
            
            # Find which dispatch this item came from (via dispatch_id if stored, or by matching)
            item_dispatch_date = None
            item_dispatch_id = item.get("dispatch_id")
            if item_dispatch_id and item_dispatch_id in dispatch_id_to_date:
                item_dispatch_date = dispatch_id_to_date[item_dispatch_id]
            else:
                # Fallback: use the first dispatch date (may not be accurate for multi-dispatch invoices)
                if dispatch_dates:
                    item_dispatch_date = dispatch_dates[0]
            
            # Look up rejection by product + date
            if item_dispatch_date:
                lookup_key = f"{product_key}_{item_dispatch_date}"
                if lookup_key in rejections_by_product_date:
                    item["rejected_qty"] = rejections_by_product_date[lookup_key]["qty"]
                    item["rejection_value"] = rejections_by_product_date[lookup_key]["value"]
                    total_rejection_value += rejections_by_product_date[lookup_key]["value"]
        
        # Update invoice-level rejection amount
        if total_rejection_value > 0:
            invoice["rejection_amount"] = round(total_rejection_value, 2)
            # Recalculate gross_value (if needed)
            if invoice.get("gross_value", 0) == 0:
                invoice["gross_value"] = round((invoice.get("total_mrp_value", 0) or 0) + total_rejection_value, 2)
            
            # IMPORTANT: Recalculate net_payable to account for rejection
            # net_payable = gross_value - rejection_amount - commission_amount
            gross_value = invoice.get("gross_value", 0) or invoice.get("total_mrp_value", 0) or 0
            commission_percentage = invoice.get("commission_percentage", 0) or 0
            
            # Net MRP after rejections
            net_mrp_value = gross_value - total_rejection_value
            commission_amount = net_mrp_value * (commission_percentage / 100)
            new_net_payable = net_mrp_value - commission_amount
            
            # Update the invoice fields
            invoice["total_mrp_value"] = round(net_mrp_value, 2)
            invoice["commission_amount"] = round(commission_amount, 2)
            invoice["net_payable"] = round(new_net_payable, 2)
    
    # Calculate total_credit_adjusted for each invoice
    invoice_ids = [inv.get("id") for inv in invoices if inv.get("id")]
    if invoice_ids:
        # Get all credit notes that have been adjusted against these invoices
        credit_notes = await db.retailer_credit_notes.find({
            "adjusted_in_invoices.invoice_id": {"$in": invoice_ids}
        }, {"_id": 0, "adjusted_in_invoices": 1}).to_list(1000)
        
        # Build a map of invoice_id -> total_credit_adjusted
        credit_by_invoice = {}
        for cn in credit_notes:
            for adj in cn.get("adjusted_in_invoices", []):
                inv_id = adj.get("invoice_id")
                if inv_id and inv_id in invoice_ids:
                    adj_amount = adj.get("adjusted_amount", adj.get("amount", 0)) or 0
                    credit_by_invoice[inv_id] = credit_by_invoice.get(inv_id, 0) + adj_amount
        
        # Update each invoice with total_credit_adjusted
        for invoice in invoices:
            inv_id = invoice.get("id")
            if inv_id:
                # Use stored value if present, otherwise use calculated value
                stored_credit = invoice.get("total_credit_adjusted", 0) or 0
                calculated_credit = credit_by_invoice.get(inv_id, 0)
                invoice["total_credit_adjusted"] = round(max(stored_credit, calculated_credit), 2)
    
    return invoices

# Final Summary API - shows complete reconciliation view (MUST be before /{invoice_id} route)
@router.get("/retailer-invoices/summary")
async def get_retailer_invoices_summary(
    retailer_id: str = None,
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Lightweight aggregate for the Retailer Orders top cards:
      - total_invoiced   (sum of invoice.net_payable)
      - total_paid       (sum of invoice.paid_amount)
      - pending_amount   (net_payable - paid_amount - total_credit_adjusted, for pending/partial)
      - invoice_count / pending_invoice_count

    Filters:
      - retailer_id (optional)
      - start_date, end_date (invoice_date range, ISO yyyy-mm-dd)

    Aggregation is done in Mongo so we don't ship the full invoice list to
    the browser just to sum a few numbers. Called on every retailer/date
    change from the Retailer Orders page.
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    match: dict = {}
    if retailer_id:
        match["retailer_id"] = retailer_id
    if start_date or end_date:
        date_q: dict = {}
        if start_date:
            date_q["$gte"] = f"{start_date}T00:00:00.000Z"
        if end_date:
            date_q["$lte"] = f"{end_date}T23:59:59.999Z"
        match["invoice_date"] = date_q

    pipeline = [
        {"$match": match},
        {"$group": {
            "_id": None,
            "total_invoiced": {"$sum": {"$ifNull": ["$net_payable", 0]}},
            "total_paid": {"$sum": {"$ifNull": ["$paid_amount", 0]}},
            "invoice_count": {"$sum": 1},
            "pending_amount": {"$sum": {
                "$cond": [
                    {"$in": [{"$ifNull": ["$status", "pending"]}, ["pending", "partial"]]},
                    {"$max": [
                        0,
                        {"$subtract": [
                            {"$subtract": [
                                {"$ifNull": ["$net_payable", 0]},
                                {"$ifNull": ["$paid_amount", 0]},
                            ]},
                            {"$ifNull": ["$total_credit_adjusted", 0]},
                        ]}
                    ]},
                    0,
                ]
            }},
            "pending_invoice_count": {"$sum": {
                "$cond": [
                    {"$in": [{"$ifNull": ["$status", "pending"]}, ["pending", "partial"]]},
                    1, 0,
                ]
            }},
        }},
    ]

    result = await db.retailer_invoices.aggregate(pipeline).to_list(1)
    if not result:
        return {
            "total_invoiced": 0.0,
            "total_paid": 0.0,
            "pending_amount": 0.0,
            "invoice_count": 0,
            "pending_invoice_count": 0,
        }
    r = result[0]
    return {
        "total_invoiced": round(float(r.get("total_invoiced", 0) or 0), 2),
        "total_paid": round(float(r.get("total_paid", 0) or 0), 2),
        "pending_amount": round(float(r.get("pending_amount", 0) or 0), 2),
        "invoice_count": int(r.get("invoice_count", 0) or 0),
        "pending_invoice_count": int(r.get("pending_invoice_count", 0) or 0),
    }

@router.get("/retailer-invoices/pending-breakdown")
async def get_retailer_invoices_pending_breakdown(
    retailer_id: str = None,
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Per-retailer pending amount for the Payments card "Pending" popup.
    Returns each retailer's outstanding pending amount along with their
    zone so the frontend can group by zone in the modal.

    Honours the same filters as /retailer-invoices/summary (retailer_id,
    start_date, end_date on invoice_date).
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    match: dict = {"status": {"$in": ["pending", "partial"]}}
    if retailer_id:
        match["retailer_id"] = retailer_id
    if start_date or end_date:
        date_q: dict = {}
        if start_date:
            date_q["$gte"] = f"{start_date}T00:00:00.000Z"
        if end_date:
            date_q["$lte"] = f"{end_date}T23:59:59.999Z"
        match["invoice_date"] = date_q

    pipeline = [
        {"$match": match},
        # Compute per-invoice remaining once, then aggregate. This keeps the
        # count in sync with the amount: an invoice that is fully covered by
        # payments + credit-note adjustments (remaining <= 0) but still
        # carries a stale `status: pending/partial` MUST NOT be counted.
        {"$addFields": {
            "_remaining": {
                "$max": [
                    0,
                    {"$subtract": [
                        {"$subtract": [
                            {"$ifNull": ["$net_payable", 0]},
                            {"$ifNull": ["$paid_amount", 0]},
                        ]},
                        {"$ifNull": ["$total_credit_adjusted", 0]},
                    ]}
                ]
            }
        }},
        # Drop rounding fuzz at the invoice level so both amount and count
        # exclude the same set of docs.
        {"$match": {"_remaining": {"$gt": 0.5}}},
        {"$group": {
            "_id": "$retailer_id",
            "retailer_name": {"$first": "$retailer_name"},
            "pending_amount": {"$sum": "$_remaining"},
            "pending_invoice_count": {"$sum": 1},
        }},
        {"$sort": {"pending_amount": -1}},
    ]

    rows = await db.retailer_invoices.aggregate(pipeline).to_list(500)

    # Fetch zone + fallback name in ONE batch query.
    ids = [r["_id"] for r in rows if r.get("_id")]
    users_by_id: dict = {}
    if ids:
        async for u in db.users.find(
            {"id": {"$in": ids}},
            {"_id": 0, "id": 1, "name": 1, "company_name": 1, "zone": 1},
        ):
            users_by_id[u["id"]] = u

    out = []
    for r in rows:
        rid = r.get("_id")
        u = users_by_id.get(rid) or {}
        out.append({
            "retailer_id": rid,
            "retailer_name": u.get("company_name") or u.get("name") or r.get("retailer_name") or "Unknown",
            "zone": u.get("zone") or "Unassigned",
            "pending_amount": round(float(r.get("pending_amount", 0) or 0), 2),
            "pending_invoice_count": int(r.get("pending_invoice_count", 0) or 0),
        })
    return out


@router.get("/retailer-invoices/final-summary")
async def get_invoice_final_summary(
    retailer_id: str = None,
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get detailed invoice summary with rejections, credit notes reconciliation.
    Uses invoice's stored rejection data for accurate linking.
    Includes item-level details for expandable rows showing supply vs rejection.
    """
    if current_user["role"] not in ["admin", "staff", "retailer", "field_team"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # For retailer role, restrict to own data
    if current_user["role"] == "retailer":
        retailer_id = current_user["user_id"]
    
    # Default date range
    # If not provided AND we have a retailer_id, use retailer's very first invoice
    # date as start_date so "Your Earnings" total aligns with lifetime data.
    if not end_date:
        end_date = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    if not start_date:
        earliest_doc = None
        if retailer_id:
            earliest_doc = await db.retailer_invoices.find_one(
                {"retailer_id": retailer_id},
                {"_id": 0, "invoice_date": 1},
                sort=[("invoice_date", 1)],
            )
        if earliest_doc and earliest_doc.get("invoice_date"):
            start_date = str(earliest_doc["invoice_date"])[:10]
        else:
            start_date = (datetime.now(timezone.utc) - timedelta(days=30)).strftime('%Y-%m-%d')
    
    query = {"invoice_date": {"$gte": start_date, "$lte": end_date + "T23:59:59"}}
    if retailer_id:
        query["retailer_id"] = retailer_id
    
    invoices = await db.retailer_invoices.find(query, {"_id": 0}).sort("invoice_date", -1).to_list(1000)
    
    # Get retailer info for names, upfront percentage and commission percentage
    retailer_ids = list(set(inv.get("retailer_id") for inv in invoices if inv.get("retailer_id")))
    retailers_data = await db.users.find(
        {"id": {"$in": retailer_ids}},
        {"_id": 0, "id": 1, "company_name": 1, "name": 1, "upfront_collection_percentage": 1, "commission_percentage": 1}
    ).to_list(100)
    retailer_map = {r["id"]: r for r in retailers_data}
    
    # Get qc_packaging for variant name lookup
    packaging_docs = await db.qc_packaging.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(1000)
    packaging_map = {p["id"]: p.get("name", "") for p in packaging_docs}
    
    # Get credit notes adjusted against each invoice
    credit_notes = await db.retailer_credit_notes.find({
        "retailer_id": {"$in": retailer_ids} if retailer_ids else {"$exists": True},
        "status": {"$nin": ["voided", "void"]}
    }, {"_id": 0}).to_list(10000)
    
    # Build credit note map by adjusted invoice
    cn_by_invoice = {}
    for cn in credit_notes:
        for adj in cn.get("adjusted_against_invoices", []):
            inv_id = adj.get("invoice_id")
            if inv_id:
                if inv_id not in cn_by_invoice:
                    cn_by_invoice[inv_id] = 0
                cn_by_invoice[inv_id] += adj.get("amount", 0)
    
    # Build summary rows using invoice's stored data
    rows = []
    totals = {
        "gross_value": 0,
        "rejections": 0,
        "total_mrp": 0,
        "commission": 0,
        "payable": 0,
        "credit_notes": 0,
        "paid": 0,
        "final_payable": 0
    }
    
    for idx, inv in enumerate(invoices, 1):
        retailer = retailer_map.get(inv.get("retailer_id"), {})
        inv_date = inv.get("invoice_date", "")[:10]
        
        # Check if retailer is 100% upfront
        is_100_percent_upfront = (retailer.get("upfront_collection_percentage", 0) or 0) == 100
        
        # Get the rejection amount from invoice
        rejection_amount = inv.get("rejection_amount", 0) or 0
        
        # Build item-level details from invoice items (which already have rejection data)
        items = []
        item_totals = {
            "supplied_qty": 0,
            "rejected_qty": 0,
            "billable_qty": 0,
            "supply_value": 0,
            "rejection_value": 0,
            "billable_value": 0
        }
        
        for inv_item in inv.get("items", []):
            supplied_qty = inv_item.get("supplied_qty", 0) or inv_item.get("quantity", 0) or 0
            rejected_qty = inv_item.get("rejected_qty", 0) or inv_item.get("rejection_qty", 0) or 0
            # ALWAYS calculate billable_qty dynamically - stored value may be incorrect
            billable_qty = supplied_qty - rejected_qty
            mrp = inv_item.get("mrp", 0) or inv_item.get("rate", 0) or 0
            
            supply_value = supplied_qty * mrp
            rejection_value = rejected_qty * mrp
            billable_value = billable_qty * mrp
            
            # Look up actual variant name from qc_packaging
            variant_id = inv_item.get("variant_name", "") or inv_item.get("variant_id", "")
            variant_name = packaging_map.get(variant_id, variant_id) if variant_id else ""
            # If still looks like a UUID, try to get a cleaner display
            if variant_name and len(variant_name) > 30 and "-" in variant_name:
                variant_name = ""  # Clear it if it's still a UUID
            
            items.append({
                "product_name": inv_item.get("product_name", ""),
                "variant_name": variant_name,
                "supplied_qty": supplied_qty,
                "rate": mrp,
                "supply_value": round(supply_value, 2),
                "rejected_qty": rejected_qty,
                "rejection_value": round(rejection_value, 2),
                "billable_qty": billable_qty,
                "billable_value": round(billable_value, 2)
            })
            
            # Update item totals
            item_totals["supplied_qty"] += supplied_qty
            item_totals["rejected_qty"] += rejected_qty
            item_totals["billable_qty"] += billable_qty
            item_totals["supply_value"] += supply_value
            item_totals["rejection_value"] += rejection_value
            item_totals["billable_value"] += billable_value
        
        # Round item totals
        for key in ["supply_value", "rejection_value", "billable_value"]:
            item_totals[key] = round(item_totals[key], 2)
        
        # Sort items by product name
        items.sort(key=lambda x: x["product_name"])
        
        # Calculate values using invoice's stored data
        # gross_value is the INITIAL invoice amount (before rejections)
        # Use item-level totals (source of truth) so the Final Summary Commission
        # column aligns with the Home page "Your Earnings" formula, which is
        # computed as (billable_value) * commission_pct / 100.
        gross_value = item_totals["supply_value"] or inv.get("gross_value", 0) or inv.get("total_mrp_value", 0) or 0
        rejection_amount_item = item_totals["rejection_value"]
        # Prefer item-derived rejection amount when items carry rejection info,
        # else fall back to invoice's stored rejection_amount.
        if rejection_amount_item > 0 or any(i.get("rejected_qty", 0) for i in inv.get("items", [])):
            rejection_amount = rejection_amount_item
        
        # Net MRP = Gross - Rejections
        total_mrp = gross_value - rejection_amount
        
        # Read-time commission from Net MRP * retailer's commission %.
        # This mirrors the Home page: (grossMrp - rejections) * comm_pct / 100.
        commission_pct = float(retailer.get("commission_percentage", 0) or 0)
        commission = total_mrp * commission_pct / 100.0
        payable = inv.get("net_payable", 0) or 0
        credit_adjusted = cn_by_invoice.get(inv.get("id"), 0) or inv.get("total_credit_adjusted", 0) or 0
        paid = inv.get("paid_amount", 0) or 0
        final_payable = payable - credit_adjusted - paid
        
        # Determine status
        if final_payable <= 0:
            status = "settled"
        elif paid > 0:
            status = "partial"
        else:
            status = "pending"
        
        row = {
            "sno": idx,
            "date": inv_date,
            "invoice_number": inv.get("invoice_number", ""),
            "invoice_id": inv.get("id"),
            "retailer_id": inv.get("retailer_id"),
            "retailer_name": retailer.get("company_name", retailer.get("name", "Unknown")),
            "gross_value": round(gross_value, 2),
            "rejections": round(rejection_amount, 2),
            "total_mrp": round(total_mrp, 2),
            "commission": round(commission, 2),
            "commission_pct": commission_pct,
            "payable": round(payable, 2),
            "credit_notes": round(credit_adjusted, 2),
            "paid": round(paid, 2),
            "final_payable": round(final_payable, 2),
            "status": status,
            "items": items,  # Item-level details from invoice
            "item_totals": item_totals  # Totals for items row
        }
        rows.append(row)
        
        # Update totals
        totals["gross_value"] += gross_value
        totals["rejections"] += rejection_amount
        totals["total_mrp"] += total_mrp
        totals["commission"] += commission
        totals["payable"] += payable
        totals["credit_notes"] += credit_adjusted
        totals["paid"] += paid
        # For final_payable total: Don't count negative values (overpayments)
        # because overpayments have already been converted to credit notes 
        # and adjusted against other invoices - counting them would be double-deduction
        totals["final_payable"] += max(0, final_payable)
    
    # Round totals
    for key in totals:
        totals[key] = round(totals[key], 2)
    
    return {
        "start_date": start_date,
        "end_date": end_date,
        "retailer_id": retailer_id,
        "rows": rows,
        "totals": totals,
        "row_count": len(rows)
    }

@router.get("/retailer-invoices/earnings-summary")
async def get_retailer_earnings_summary(
    retailer_id: str = None,
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Day-by-day earnings view for a retailer, aligned EXACTLY with the Home page
    "Your Earnings" formula:
        earnings = (dispatches MRP by dispatch_date - rejections by rejection_date)
                   * retailer.commission_percentage / 100

    One row per calendar day (from dispatch_date + rejection_date union).
    Each row aggregates all dispatches and rejections that occurred on that day,
    lists the invoice numbers covering those dispatches, and returns an item-level
    breakdown for the expandable sub-row.

    Default date range: retailer's very first dispatch/rejection date -> today.
    """
    if current_user["role"] not in ["admin", "staff", "retailer", "field_team"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    # For retailer role, restrict to own data
    if current_user["role"] == "retailer":
        retailer_id = current_user["user_id"]

    if not retailer_id:
        raise HTTPException(status_code=400, detail="retailer_id is required")

    # Retailer details (commission %, name)
    retailer = await db.users.find_one(
        {"id": retailer_id},
        {"_id": 0, "id": 1, "name": 1, "company_name": 1, "commission_percentage": 1},
    ) or {}
    commission_pct = float(retailer.get("commission_percentage", 0) or 0)

    # Default range - earliest of dispatch/rejection to today
    if not end_date:
        end_date = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    if not start_date:
        earliest_disp = await db.retailer_dispatches.find_one(
            {"retailer_id": retailer_id},
            {"_id": 0, "dispatch_date": 1},
            sort=[("dispatch_date", 1)],
        )
        earliest_rej = await db.retailer_rejections.find_one(
            {"retailer_id": retailer_id},
            {"_id": 0, "rejection_date": 1},
            sort=[("rejection_date", 1)],
        )
        candidates = []
        if earliest_disp and earliest_disp.get("dispatch_date"):
            candidates.append(str(earliest_disp["dispatch_date"])[:10])
        if earliest_rej and earliest_rej.get("rejection_date"):
            candidates.append(str(earliest_rej["rejection_date"])[:10])
        start_date = min(candidates) if candidates else (
            datetime.now(timezone.utc) - timedelta(days=30)
        ).strftime('%Y-%m-%d')

    # Load dispatches in range (skip dispatches whose parent invoice was
    # deleted - user ask, Dec 2026).
    end_upper = end_date + "T23:59:59"
    _deleted_dispatch_ids = await get_deleted_invoice_dispatch_ids(db)
    dispatches = await db.retailer_dispatches.find(
        apply_deleted_invoice_filter(
            {
                "retailer_id": retailer_id,
                "dispatch_date": {"$gte": start_date, "$lte": end_upper},
            },
            _deleted_dispatch_ids,
        ),
        {"_id": 0},
    ).to_list(5000)

    # Load rejections in range (rejection_date based - same as Home page)
    rejections = await db.retailer_rejections.find(
        {
            "retailer_id": retailer_id,
            "rejection_date": {"$gte": start_date, "$lte": end_upper},
        },
        {"_id": 0},
    ).to_list(10000)

    # Map dispatch_id -> invoice_number (for invoice column)
    dispatch_ids = [d.get("id") for d in dispatches if d.get("id")]
    dispatch_to_invoice = {}
    if dispatch_ids:
        inv_cursor = db.retailer_invoices.find(
            {"dispatch_ids": {"$in": dispatch_ids}},
            {"_id": 0, "id": 1, "invoice_number": 1, "dispatch_ids": 1},
        )
        async for inv in inv_cursor:
            inv_num = inv.get("invoice_number", "")
            inv_id = inv.get("id", "")
            for did in inv.get("dispatch_ids", []) or []:
                dispatch_to_invoice[did] = {"invoice_number": inv_num, "invoice_id": inv_id}

    # Variant name lookup
    packaging_docs = await db.qc_packaging.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(2000)
    packaging_map = {p["id"]: p.get("name", "") for p in packaging_docs}

    def _resolve_variant_name(vid_or_name: str) -> str:
        if not vid_or_name:
            return ""
        # UUID looking? try map
        if len(str(vid_or_name)) > 30 and "-" in str(vid_or_name):
            return packaging_map.get(vid_or_name, "")
        return packaging_map.get(vid_or_name, vid_or_name)

    # Aggregate per date
    by_date = {}   # date -> aggregated dict
    for d in dispatches:
        date_key = str(d.get("dispatch_date", ""))[:10]
        if not date_key:
            continue
        bucket = by_date.setdefault(date_key, {
            "date": date_key,
            "invoices": {},          # invoice_id -> invoice_number
            "gross_value": 0.0,
            "rejection_value": 0.0,
            "items": {},             # (product_id, variant_key) -> item aggregate
        })
        did = d.get("id")
        inv_info = dispatch_to_invoice.get(did)
        if inv_info:
            bucket["invoices"][inv_info["invoice_id"]] = inv_info["invoice_number"]

        # Prefer stored total_mrp_value (same as Home page); fall back to item sum
        stored_mrp = float(d.get("total_mrp_value") or 0)
        item_supply_sum = 0.0
        for it in d.get("items", []) or []:
            supplied_qty = float(it.get("supplied_qty", 0) or 0)
            mrp = float(it.get("mrp", 0) or 0)
            supply_value = supplied_qty * mrp
            item_supply_sum += supply_value
            pid = it.get("product_id") or it.get("product_name")
            variant_id = it.get("variant_id") or ""
            variant_name = _resolve_variant_name(variant_id) or it.get("variant_name", "")
            key = (pid, variant_id or variant_name or "")
            agg = bucket["items"].setdefault(key, {
                "product_name": it.get("product_name", ""),
                "variant_name": variant_name,
                "product_id": pid,
                "variant_id": variant_id,
                "supplied_qty": 0.0,
                "supply_value": 0.0,
                "rejected_qty": 0.0,
                "rejection_value": 0.0,
                "mrp": mrp,
            })
            agg["supplied_qty"] += supplied_qty
            agg["supply_value"] += supply_value
            if mrp and not agg["mrp"]:
                agg["mrp"] = mrp
        # For gross, prefer stored total (matches Home page); fallback to item sum
        bucket["gross_value"] += stored_mrp if stored_mrp else item_supply_sum

    # Fold rejections in (by rejection_date - same axis as Home page)
    for r in rejections:
        date_key = str(r.get("rejection_date", ""))[:10]
        if not date_key:
            continue
        bucket = by_date.setdefault(date_key, {
            "date": date_key,
            "invoices": {},
            "gross_value": 0.0,
            "rejection_value": 0.0,
            "items": {},
        })
        rej_val = float(r.get("rejection_value", 0) or 0)
        rej_qty = float(r.get("quantity", 0) or 0)
        bucket["rejection_value"] += rej_val

        # Also attribute rejection to a matching item bucket where possible
        pid = r.get("product_id") or r.get("product_name")
        variant_id = r.get("variant_id") or ""
        variant_name = _resolve_variant_name(variant_id) or r.get("variant_name", "")
        mrp = float(r.get("mrp", 0) or 0)
        key = (pid, variant_id or variant_name or "")
        agg = bucket["items"].setdefault(key, {
            "product_name": r.get("product_name", ""),
            "variant_name": variant_name,
            "product_id": pid,
            "variant_id": variant_id,
            "supplied_qty": 0.0,
            "supply_value": 0.0,
            "rejected_qty": 0.0,
            "rejection_value": 0.0,
            "mrp": mrp,
        })
        agg["rejected_qty"] += rej_qty
        agg["rejection_value"] += rej_val
        if mrp and not agg["mrp"]:
            agg["mrp"] = mrp
        # Note: intentionally NOT adding rejection-adjusted invoices here.
        # The Invoice column lists ONLY invoices whose dispatches actually
        # happened on this date, which stays readable (usually 1 or 2).

    # Build final rows sorted by date desc
    rows = []
    for idx, date_key in enumerate(sorted(by_date.keys(), reverse=True), 1):
        b = by_date[date_key]
        gross = round(b["gross_value"], 2)
        rejection = round(b["rejection_value"], 2)
        net_mrp = round(gross - rejection, 2)
        commission = round(net_mrp * commission_pct / 100.0, 2)
        # Merge invoice numbers (sorted for stable display)
        inv_numbers = sorted([n for n in b["invoices"].values() if n])
        # Pick a stable invoice_id key for React (first alphabetical)
        first_inv_id = next(iter(sorted(b["invoices"].keys())), "") or f"day-{date_key}"
        # Serialize items
        items_out = []
        for it in b["items"].values():
            supplied_qty = round(it["supplied_qty"], 3)
            rejected_qty = round(it["rejected_qty"], 3)
            billable_qty = round(supplied_qty - rejected_qty, 3)
            items_out.append({
                "product_name": it["product_name"],
                "variant_name": it["variant_name"],
                "supplied_qty": supplied_qty,
                "rate": round(it["mrp"], 2),
                "supply_value": round(it["supply_value"], 2),
                "rejected_qty": rejected_qty,
                "rejection_value": round(it["rejection_value"], 2),
                "billable_qty": billable_qty,
                "billable_value": round(billable_qty * (it["mrp"] or 0), 2),
            })
        items_out.sort(key=lambda x: x["product_name"])
        item_totals = {
            "supplied_qty": round(sum(i["supplied_qty"] for i in items_out), 3),
            "rejected_qty": round(sum(i["rejected_qty"] for i in items_out), 3),
            "billable_qty": round(sum(i["billable_qty"] for i in items_out), 3),
            "supply_value": round(sum(i["supply_value"] for i in items_out), 2),
            "rejection_value": round(sum(i["rejection_value"] for i in items_out), 2),
            "billable_value": round(sum(i["billable_value"] for i in items_out), 2),
        }
        rows.append({
            "sno": idx,
            "date": date_key,
            "invoice_number": ", ".join(inv_numbers) if inv_numbers else "-",
            "invoice_id": first_inv_id,
            "gross_value": gross,
            "rejections": rejection,
            "total_mrp": net_mrp,
            "commission": commission,
            "commission_pct": commission_pct,
            "items": items_out,
            "item_totals": item_totals,
        })

    totals = {
        "gross_value": round(sum(r["gross_value"] for r in rows), 2),
        "rejections": round(sum(r["rejections"] for r in rows), 2),
        "total_mrp": round(sum(r["total_mrp"] for r in rows), 2),
        "commission": round(sum(r["commission"] for r in rows), 2),
    }

    return {
        "start_date": start_date,
        "end_date": end_date,
        "retailer_id": retailer_id,
        "commission_pct": commission_pct,
        "rows": rows,
        "totals": totals,
        "row_count": len(rows),
    }



@router.get("/retailer-invoices/{invoice_id}")
async def get_retailer_invoice(invoice_id: str, current_user: dict = Depends(get_current_user)):
    invoice = await db.retailer_invoices.find_one({"id": invoice_id}, {"_id": 0})
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    
    # Retailers can only see their own invoices
    if current_user["role"] == "retailer" and invoice["retailer_id"] != current_user["user_id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    return invoice

@router.post("/retailer-invoices")
async def create_retailer_invoice(input: RetailerInvoiceCreate, current_user: dict = Depends(get_current_user)):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can create invoices")
    
    if not input.dispatch_ids:
        raise HTTPException(status_code=400, detail="At least one dispatch is required")
    
    # Get retailer info
    retailer = await db.users.find_one({"id": input.retailer_id}, {"_id": 0})
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found")
    
    commission = retailer.get("commission_percentage", 0)
    
    # Get all dispatches for validation
    dispatches = await db.retailer_dispatches.find(
        {"id": {"$in": input.dispatch_ids}},
        {"_id": 0}
    ).to_list(100)
    
    if len(dispatches) != len(input.dispatch_ids):
        raise HTTPException(status_code=400, detail="Some dispatches not found")
    
    # Check if any dispatch is already in another invoice
    for dispatch in dispatches:
        existing_invoice = await db.retailer_invoices.find_one({"dispatch_ids": dispatch["id"]})
        if existing_invoice:
            raise HTTPException(
                status_code=400, 
                detail=f"Dispatch is already in invoice {existing_invoice.get('invoice_number')}"
            )
    
    # Use selected_items if provided (includes rejection adjustments), otherwise fall back to dispatch items
    all_items = []
    gross_value = 0  # Total before rejections
    rejection_amount = 0  # Total rejection value
    
    if input.selected_items and len(input.selected_items) > 0:
        # Use the item-level selection with rejection data
        # Combine items with same product_id + variant_name + mrp.
        # Two dispatch items of the same product/pack size but at a different
        # unit price MUST stay as separate invoice lines - each keeps its own
        # qty, pack size and MRP. Rounding to 2dp normalises float precision
        # so "20.0" and "20.00" collapse to the same bucket, but "20" and
        # "38" don't.
        combined_items = {}
        
        for item in input.selected_items:
            mrp_key = round(float(item.mrp or 0), 2)
            combine_key = f"{item.product_id}|{item.variant_name or ''}|{mrp_key}"
            
            if combine_key in combined_items:
                # Combine with existing item
                existing = combined_items[combine_key]
                existing['net_qty'] += item.net_qty
                existing['supplied_qty'] += item.supplied_qty
                existing['rejected_qty'] += item.rejected_qty if item.rejected_qty is not None else 0
                existing['total_value'] += item.total_value
                existing['dispatch_ids'].append(item.dispatch_id)
            else:
                # Create new entry
                combined_items[combine_key] = {
                    'dispatch_id': item.dispatch_id,
                    'dispatch_ids': [item.dispatch_id],
                    'product_id': item.product_id,
                    'product_name': item.product_name,
                    'variant_name': item.variant_name,
                    'net_qty': item.net_qty,
                    'supplied_qty': item.supplied_qty,
                    'rejected_qty': item.rejected_qty if item.rejected_qty is not None else 0,
                    'mrp': item.mrp,
                    'total_value': item.total_value
                }
        
        # Create invoice items from combined data
        for item_data in combined_items.values():
            all_items.append(RetailerInvoiceItem(
                dispatch_id=item_data['dispatch_ids'][0],  # Use first dispatch_id for reference
                product_id=item_data['product_id'],
                product_name=item_data['product_name'],
                variant_name=item_data['variant_name'],
                quantity=item_data['net_qty'],  # Use net_qty (after rejection deduction)
                supplied_qty=item_data['supplied_qty'],
                rejected_qty=item_data['rejected_qty'] if item_data.get('rejected_qty') is not None else 0,
                mrp=item_data['mrp'],
                total_value=item_data['total_value']  # This is net_value from frontend
            ))
            # Calculate gross (supplied_qty * mrp)
            item_gross = item_data['supplied_qty'] * item_data['mrp']
            gross_value += item_gross
            # Calculate rejection value (rejected_qty * mrp)
            item_rejection = (item_data.get('rejected_qty') or 0) * item_data['mrp']
            rejection_amount += item_rejection
    else:
        # Fallback: aggregate items from all dispatches (legacy behavior)
        for dispatch in dispatches:
            for item in dispatch.get("items", []):
                all_items.append(RetailerInvoiceItem(
                    dispatch_id=dispatch["id"],
                    product_id=item.get("product_id", ""),
                    product_name=item.get("product_name", ""),
                    variant_name=item.get("variant_name"),
                    quantity=item.get("supplied_qty", 0),
                    mrp=item.get("mrp", 0),
                    total_value=item.get("total_value", 0)
                ))
                gross_value += item.get("total_value", 0)
    
    # Check if retailer is 100% upfront
    is_100_percent_upfront = (retailer.get("upfront_collection_percentage", 0) or 0) == 100
    
    # For 100% upfront retailers:
    # - Invoice amount is based on GROSS value (what was dispatched)
    # - Rejections do NOT reduce the invoice amount
    # - Rejections create credit notes separately
    # For regular retailers:
    # - Invoice amount is based on NET value (after rejections)
    
    if is_100_percent_upfront:
        # 100% Upfront: Commission on GROSS value, rejections don't reduce invoice
        # Store rejection_amount for reference but don't deduct it
        total_mrp_value = gross_value  # Use gross for 100% upfront
        commission_amount = gross_value * commission / 100
        net_payable = gross_value - commission_amount
    else:
        # Regular retailers: Net MRP value = Gross - Rejections
        total_mrp_value = gross_value - rejection_amount
        # Commission on NET value (after rejections)
        commission_amount = total_mrp_value * commission / 100
        net_payable = total_mrp_value - commission_amount
    
    # Generate invoice number: XXX-INV-DDMMMYYYY-NNN (XXX = first 3 letters of shop/retailer name)
    # Use company_name (shop name) if available, otherwise use retailer name
    shop_name = retailer.get("company_name") or retailer.get("name") or "RET"
    # Get first 3 letters, uppercase, remove special chars
    prefix = ''.join(c for c in shop_name[:3] if c.isalnum()).upper()
    if len(prefix) < 3:
        prefix = (prefix + "XXX")[:3]  # Pad if needed
    
    today = input.invoice_date.strftime("%d%b%Y").upper()

    # Atomic invoice-number counter (seeds from max existing on first use).
    # Replaces the scan + while-retry pattern that could race under concurrent
    # create/regenerate requests.
    invoice_number = await get_next_invoice_number(db, prefix, today)
    
    invoice = RetailerInvoice(
        invoice_number=invoice_number,
        retailer_id=input.retailer_id,
        retailer_name=retailer.get("company_name") or retailer.get("name", "Unknown"),
        invoice_date=input.invoice_date,
        dispatch_ids=input.dispatch_ids,
        items=[item.model_dump() for item in all_items],
        gross_value=round(gross_value, 2),
        rejection_amount=round(rejection_amount, 2),
        total_mrp_value=round(total_mrp_value, 2),
        commission_percentage=commission,
        commission_amount=round(commission_amount, 2),
        net_payable=round(net_payable, 2),
        created_by=current_user["user_id"],
        remarks=input.remarks
    )
    
    # Atomically claim the dispatches (only those not yet linked to an invoice).
    # The earlier already-invoiced check alone is check-then-insert, so two quick
    # submits could both pass it and create duplicate invoices.
    _undo = {"$set": {"invoice_number": None, "invoice_id": None}}
    claim = await db.retailer_dispatches.update_many(
        {"id": {"$in": input.dispatch_ids}, "invoice_id": {"$in": [None, ""]}},
        {
            "$set": {"invoice_number": invoice_number, "invoice_id": invoice.id},
            # User ask (Dec 2026): when a previously-deleted dispatch is
            # re-invoiced, clear the `invoice_deleted` flag so P&L picks it
            # back up without us touching real data.
            "$unset": {
                "invoice_deleted": "",
                "invoice_deleted_at": "",
                "invoice_deleted_from_invoice_id": "",
                "invoice_deleted_from_invoice_number": "",
            },
        }
    )
    if claim.modified_count != len(set(input.dispatch_ids)):
        await db.retailer_dispatches.update_many(
            {"id": {"$in": input.dispatch_ids}, "invoice_id": invoice.id}, _undo
        )
        raise HTTPException(
            status_code=409,
            detail="These dispatches are already being invoiced. Please refresh and check the invoice list."
        )
    try:
        # Auto-adjust pending credit notes for this retailer
        # Query for CNs with pending status OR with pending_amount > 0
        pending_credit_notes = await db.retailer_credit_notes.find({
            "retailer_id": input.retailer_id,
            "$or": [
                {"status": {"$in": ["pending", "partial"]}},
                {"pending_amount": {"$gt": 0}}
            ]
        }, {"_id": 0}).sort("created_at", 1).to_list(100)  # Sort by date (oldest first)
    
        logger.info(f"[CN-AUTO-ADJUST] Found {len(pending_credit_notes)} pending CNs for retailer {input.retailer_id}")
    
        credit_note_adjustments = []
        total_credit_adjusted = 0
    
        for cn in pending_credit_notes:
            if total_credit_adjusted >= net_payable:
                break  # Don't adjust more than the invoice amount
        
            # Get pending amount - prefer pending_amount field, fallback to calculating from amount - adjusted_amount
            pending_amount = cn.get("pending_amount")
            if pending_amount is None or pending_amount <= 0:
                # Calculate pending from amount - adjusted_amount
                total_cn_amount = cn.get("amount", 0) or 0
                adjusted_so_far = cn.get("adjusted_amount", 0) or 0
                pending_amount = total_cn_amount - adjusted_so_far
        
            if pending_amount <= 0:
                logger.info(f"[CN-AUTO-ADJUST] Skipping CN {cn.get('credit_note_number')} - no pending amount")
                continue
            
            # Calculate how much to adjust
            remaining_payable = net_payable - total_credit_adjusted
            adjust_amount = min(pending_amount, remaining_payable)
        
            if adjust_amount > 0:
                # Record the adjustment with full details including original invoice
                adjustment = {
                    "credit_note_id": cn.get("id"),
                    "credit_note_number": cn.get("credit_note_number"),
                    "credit_note_date": cn.get("created_at", ""),  # When CN was created
                    "original_invoice_id": cn.get("original_invoice_id", ""),
                    "original_invoice_number": cn.get("original_invoice_number", ""),
                    "original_amount": cn.get("amount", 0),
                    "adjusted_amount": adjust_amount,
                    "rejection_details": cn.get("rejection_details", []),
                    "rejection_id": cn.get("rejection_id"),
                    "rejection_date": cn.get("rejection_date", ""),  # When rejection was recorded
                    "source": cn.get("source", "rejection")
                }
                credit_note_adjustments.append(adjustment)
                total_credit_adjusted += adjust_amount
            
                # Update the credit note
                new_pending = pending_amount - adjust_amount
                new_adjusted = cn.get("adjusted_amount", 0) + adjust_amount  # Track total adjusted
                new_status = "adjusted" if new_pending <= 0 else "partial"
            
                # Add to adjusted_in_invoices array
                adjusted_invoices = cn.get("adjusted_in_invoices", [])
                adjusted_invoices.append({
                    "invoice_id": invoice.id,
                    "invoice_number": invoice_number,
                    "adjusted_amount": adjust_amount,
                    "adjusted_at": datetime.now(timezone.utc).isoformat()
                })
            
                await db.retailer_credit_notes.update_one(
                    {"id": cn.get("id")},
                    {"$set": {
                        "adjusted_amount": round(new_adjusted, 2),  # Update adjusted_amount
                        "pending_amount": round(new_pending, 2),
                        "status": new_status,
                        "adjusted_in_invoices": adjusted_invoices
                    }}
                )
    
        # Add credit note adjustments to invoice
        invoice_dict = invoice.model_dump()
        invoice_dict["credit_note_adjustments"] = credit_note_adjustments
        invoice_dict["total_credit_adjusted"] = round(total_credit_adjusted, 2)
        invoice_dict["final_payable"] = round(net_payable - total_credit_adjusted, 2)
    
        # If invoice is fully covered by credit notes, mark as paid
        if invoice_dict["final_payable"] <= 0.01:
            invoice_dict["payment_status"] = "paid"
            invoice_dict["status"] = "paid"
    
        doc = invoice_dict
        doc["invoice_date"] = invoice.invoice_date.isoformat()
        doc["created_at"] = invoice.created_at.isoformat()
    
        await db.retailer_invoices.insert_one(doc)
    except DuplicateKeyError:
        await db.retailer_dispatches.update_many(
            {"id": {"$in": input.dispatch_ids}, "invoice_id": invoice.id}, _undo
        )
        raise HTTPException(
            status_code=409,
            detail="One of these dispatches is already on another invoice. Please refresh and check the invoice list.",
        )
    except Exception:
        await db.retailer_dispatches.update_many(
            {"id": {"$in": input.dispatch_ids}, "invoice_id": invoice.id}, _undo
        )
        raise
    
    return {
        "id": invoice.id, 
        "invoice_number": invoice_number, 
        "message": "Invoice created successfully",
        "net_payable": round(net_payable, 2),
        "credit_note_adjustments": credit_note_adjustments,
        "total_credit_adjusted": round(total_credit_adjusted, 2),
        "final_payable": round(net_payable - total_credit_adjusted, 2)
    }


@router.put("/retailer-invoices/{invoice_id}")
async def update_retailer_invoice(invoice_id: str, input: dict, current_user: dict = Depends(get_current_user)):
    """Update an existing retailer invoice"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can update invoices")
    
    invoice = await db.retailer_invoices.find_one({"id": invoice_id}, {"_id": 0})
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    
    # Get retailer to check payment model
    retailer = await db.users.find_one({"id": invoice.get("retailer_id")}, {"_id": 0})
    is_100_upfront = retailer and retailer.get("upfront_collection_percentage") == 100
    
    # Enforce same-day edit rule for non-admin users ONLY for 100% upfront retailers
    # Admin can edit any invoice, staff can only edit same-day invoices for 100% upfront retailers
    if not _can_edit_backdated_invoice(current_user) and is_100_upfront:
        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        invoice_date = invoice.get("invoice_date", "")[:10]
        if invoice_date != today:
            raise HTTPException(status_code=403, detail="Staff can only edit same-day invoices for 100% upfront retailers. Contact admin for older invoices.")
    
    # Process items if provided
    items = input.get("items", invoice.get("items", []))
    total_mrp_value = sum(item.get("total_value", 0) for item in items)
    
    # Use already-fetched retailer for commission calculation
    commission_percentage = retailer.get("commission_percentage", 0) if retailer else invoice.get("commission_percentage", 0)
    commission_amount = total_mrp_value * (commission_percentage / 100)
    net_payable = total_mrp_value - commission_amount
    
    # Update invoice
    update_data = {
        "invoice_date": input.get("invoice_date", invoice.get("invoice_date")),
        "items": items,
        "total_mrp_value": round(total_mrp_value, 2),
        "commission_percentage": commission_percentage,
        "commission_amount": round(commission_amount, 2),
        "net_payable": round(net_payable, 2),
        "remarks": input.get("remarks", invoice.get("remarks", ""))
    }
    
    await db.retailer_invoices.update_one(
        {"id": invoice_id},
        {"$set": update_data}
    )
    
    return {"id": invoice_id, "message": "Invoice updated successfully"}


@router.delete("/retailer-invoices/{invoice_id}")
async def delete_retailer_invoice(invoice_id: str, current_user: dict = Depends(get_current_user)):
    """
    Delete a retailer invoice with proper cleanup of payments and credit notes.
    
    RULES:
    - Rule #6: Backdated invoices can ONLY be deleted by admin users
    - Rule #7: When a credit note is released (invoice deleted), fully reset it:
               adjusted_amount=0, pending_amount=full, status='pending', clear arrays
    - Payments linked to this invoice are orphaned and flagged for re-linking
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can delete invoices")
    
    invoice = await db.retailer_invoices.find_one({"id": invoice_id})
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    
    # Get retailer to check payment model
    retailer = await db.users.find_one({"id": invoice.get("retailer_id")}, {"_id": 0})
    is_100_upfront = retailer and retailer.get("upfront_collection_percentage") == 100
    
    # RULE #6: Backdated invoices can ONLY be deleted by admin
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    invoice_date = invoice.get("invoice_date", "")[:10]
    is_backdated = invoice_date < today
    
    if is_backdated and not _can_edit_backdated_invoice(current_user):
        raise HTTPException(
            status_code=403, 
            detail="Only admin can delete backdated invoices. Contact admin for older invoices."
        )
    
    # For 100% upfront retailers, additional same-day check for staff
    if not _can_edit_backdated_invoice(current_user) and is_100_upfront and is_backdated:
        raise HTTPException(
            status_code=403, 
            detail="Staff can only delete same-day invoices for 100% upfront retailers. Contact admin for older invoices."
        )
    
    invoice_number = invoice.get("invoice_number", "")
    retailer_id = invoice.get("retailer_id")
    
    # RULE #2: Handle payments - don't leave orphaned payments pointing at deleted invoice
    # Mark payments as unlinked and carry them over for potential re-linking
    payments_on_invoice = await db.retailer_payments.find(
        {"invoice_id": invoice_id},
        {"_id": 0}
    ).to_list(100)
    
    payments_unlinked = 0
    for payment in payments_on_invoice:
        # Mark payment as unlinked but preserve it for re-linking
        await db.retailer_payments.update_one(
            {"id": payment.get("id")},
            {"$set": {
                "original_invoice_id": invoice_id,
                "original_invoice_number": invoice_number,
                "invoice_id": None,  # Unlink from deleted invoice
                "invoice_number": None,
                "unlinked_at": datetime.now(timezone.utc).isoformat(),
                "unlinked_reason": "invoice_deleted",
                "needs_relinking": True
            }}
        )
        payments_unlinked += 1
        logger.info(f"Unlinked payment {payment.get('id')} (₹{payment.get('amount', 0)}) from deleted invoice {invoice_number}")
    
    # Remove invoice reference from dispatches AND flag them as belonging
    # to a deleted invoice (user ask, Dec 2026). The flag + audit row
    # together let read-time filters in dashboard_analytics.py skip these
    # from P&L / revenue / graph totals without us touching real data.
    deletion_stamp = {
        "invoice_number": None,
        "invoice_id": None,
        "invoice_deleted": True,
        "invoice_deleted_at": datetime.now(timezone.utc).isoformat(),
        "invoice_deleted_from_invoice_id": invoice_id,
        "invoice_deleted_from_invoice_number": invoice_number,
    }
    await db.retailer_dispatches.update_many(
        {"id": {"$in": invoice.get("dispatch_ids", [])}},
        {"$set": deletion_stamp}
    )
    
    # RULE #7: Fully reset credit notes that were adjusted against this invoice
    # When a credit note is released: adjusted_amount=0, pending_amount=full, status='pending', clear arrays
    credit_note_adjustments = invoice.get("credit_note_adjustments", [])
    cn_reset_count = 0
    
    for cn_adj in credit_note_adjustments:
        cn_id = cn_adj.get("credit_note_id")
        adj_amount = cn_adj.get("adjusted_amount", 0) or cn_adj.get("amount", 0) or 0
        
        if cn_id and adj_amount > 0:
            credit_note = await db.retailer_credit_notes.find_one({"id": cn_id}, {"_id": 0})
            if credit_note:
                total_amount = credit_note.get("amount", 0) or 0
                
                # RULE #7: Fully reset the credit note
                # Remove ONLY this invoice's adjustment from the arrays
                adjusted_in_invoices = credit_note.get("adjusted_in_invoices", [])
                adjusted_against_invoices = credit_note.get("adjusted_against_invoices", [])
                
                # Filter out this invoice from both arrays
                adjusted_in_invoices = [
                    inv for inv in adjusted_in_invoices 
                    if inv.get("invoice_number") != invoice_number and inv.get("invoice_id") != invoice_id
                ]
                adjusted_against_invoices = [
                    inv for inv in adjusted_against_invoices 
                    if inv.get("invoice_number") != invoice_number and inv.get("invoice_id") != invoice_id
                ]
                
                # Recalculate adjusted_amount from remaining adjustments
                remaining_adjusted = sum(
                    inv.get("adjusted_amount", 0) or inv.get("amount", 0) or 0 
                    for inv in adjusted_in_invoices
                )
                new_pending = total_amount - remaining_adjusted
                
                # Determine new status
                if remaining_adjusted <= 0:
                    new_status = "pending"
                elif remaining_adjusted >= total_amount:
                    new_status = "adjusted"
                else:
                    new_status = "partial"
                
                await db.retailer_credit_notes.update_one(
                    {"id": cn_id},
                    {"$set": {
                        "adjusted_amount": round(remaining_adjusted, 2),
                        "pending_amount": round(new_pending, 2),
                        "status": new_status,
                        "adjusted_in_invoices": adjusted_in_invoices,
                        "adjusted_against_invoices": adjusted_against_invoices,
                        "updated_at": datetime.now(timezone.utc).isoformat()
                    }}
                )
                cn_reset_count += 1
                logger.info(f"Reset credit note {credit_note.get('credit_note_number')} - removed adj for invoice {invoice_number}, new adjusted: {remaining_adjusted}, pending: {new_pending}, status: {new_status}")
    
    # Store deletion record for audit trail
    # Include payment IDs for potential restoration during regeneration
    payment_ids_unlinked = [p.get("id") for p in payments_on_invoice]
    
    deletion_record = {
        "id": str(uuid.uuid4()),
        "deleted_invoice_id": invoice_id,
        "deleted_invoice_number": invoice_number,
        "retailer_id": retailer_id,
        "invoice_date": invoice_date,
        "net_payable": invoice.get("net_payable", 0),
        "paid_amount": invoice.get("paid_amount", 0),
        "credit_note_adjustments": credit_note_adjustments,
        "payment_ids_unlinked": payment_ids_unlinked,  # Store payment IDs for regeneration
        "payments_unlinked": payments_unlinked,
        "credit_notes_reset": cn_reset_count,
        "deleted_by": current_user.get("user_id"),
        "deleted_by_name": current_user.get("name", ""),
        "deleted_at": datetime.now(timezone.utc).isoformat(),
        "dispatch_ids": invoice.get("dispatch_ids", [])
    }
    await db.deleted_invoices_audit.insert_one(deletion_record)
    
    await db.retailer_invoices.delete_one({"id": invoice_id})
    
    return {
        "message": "Invoice deleted successfully",
        "credit_notes_reset": cn_reset_count,
        "payments_unlinked": payments_unlinked,
        "deletion_audit_id": deletion_record["id"]
    }


@router.post("/retailer-invoices/{invoice_id}/regenerate")
async def regenerate_retailer_invoice(
    invoice_id: str,
    input: dict,
    current_user: dict = Depends(get_current_user),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """
    Regenerate a backdated invoice IN PLACE.

    Same invoice id + same invoice_number are kept across revisions; each run
    bumps `revision_number` and appends a snapshot to `revision_history`.
    No delete + insert happens, so duplicate invoice numbers can never be
    produced by this endpoint.

    Concurrency / idempotency:
      1. An atomic claim (find_one_and_update with `revision_in_progress`)
         ensures only one request can revise a given invoice at a time. Every
         other concurrent request gets 409 CONFLICT.
      2. If an `Idempotency-Key` header is supplied, the full response is
         cached per key so client-side retries return the exact same payload
         (preventing duplicate overpayment credit notes).
      3. The overpayment credit note is additionally deduped on
         (invoice_id, revision_number) so even without the header it can only
         be created once per revision.

    RULES:
    - #1 Restore ONLY the original invoice's credit notes and payment links
    - #2 Never leave a payment orphaned (payments already point at the same
          invoice id, so this is a no-op in the common path - orphaned
          payments from legacy deletes are still healed)
    - #3 Overpayment -> auto credit note (deduped per revision); underpayment
          -> pending balance
    - #4 Same invoice number and (optionally edited) date
    - #5 Revision stamp with admin name + diff snapshot
    - #6 Admin-only
    - #7 Credit notes are reset and re-applied so the diff stays consistent
    """
    # Only admin (or allow-listed staff) can regenerate backdated invoices
    if not _can_edit_backdated_invoice(current_user):
        raise HTTPException(status_code=403, detail="Only admin can regenerate backdated invoices")

    # -- STEP 0: Idempotency replay --------------------------------------
    # If the client sends an Idempotency-Key header, check if a response was
    # already produced for this key and return it verbatim.
    if idempotency_key:
        cached = await db.regenerate_idempotency.find_one(
            {"key": idempotency_key, "invoice_id": invoice_id},
            {"_id": 0, "response": 1, "status": 1},
        )
        if cached:
            if cached.get("status") == "in_progress":
                raise HTTPException(status_code=409, detail="Revision is already in progress for this invoice")
            if cached.get("response"):
                return cached["response"]

    # -- STEP 1: Atomic claim -------------------------------------------
    # We do an optimistic-concurrency claim on (id, revision_number): a
    # concurrent request that arrives AFTER the first one has already bumped
    # revision_number will fail to match and get a 409. This closes the
    # race window that used to exist between "lock released" and "second
    # request starts": with the rev check, the second request is rejected
    # because the row's revision_number is no longer the value it expects.
    #
    # Expected revision number is taken from the request body when supplied.
    # When it is omitted the endpoint falls back to the row's current value,
    # which only protects against two requests arriving within the same
    # ~10ms execution window (legacy behaviour).
    expected_rev_raw = input.get("expected_revision_number", None)
    try:
        expected_rev = int(expected_rev_raw) if expected_rev_raw is not None else None
    except (TypeError, ValueError):
        expected_rev = None

    now_iso = datetime.now(timezone.utc).isoformat()
    claim_filter = {"id": invoice_id, "revision_in_progress": {"$ne": True}}
    if expected_rev is not None:
        # Legacy invoices predate this field. Treat a missing revision_number
        # (or an explicit null) as 0 so Edit still works on invoices created
        # before the regenerate-in-place change.
        if expected_rev == 0:
            claim_filter["$or"] = [
                {"revision_number": 0},
                {"revision_number": None},
                {"revision_number": {"$exists": False}},
            ]
        else:
            claim_filter["revision_number"] = expected_rev
    claim = await db.retailer_invoices.find_one_and_update(
        claim_filter,
        {"$set": {
            "revision_in_progress": True,
            "revision_lock_at": now_iso,
            "revision_lock_by": current_user.get("user_id"),
        }},
        return_document=ReturnDocument.BEFORE,
    )
    if claim is None:
        # Either the invoice does not exist, another request holds the lock,
        # or (most commonly for the burst case) another request has already
        # bumped revision_number past our expected value.
        exists = await db.retailer_invoices.find_one(
            {"id": invoice_id}, {"_id": 0, "id": 1, "revision_number": 1, "revision_in_progress": 1}
        )
        if not exists:
            raise HTTPException(status_code=404, detail="Invoice not found")
        if expected_rev is not None and (exists.get("revision_number", 0) or 0) != expected_rev:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Invoice has already been revised (current revision="
                    f"{exists.get('revision_number', 0)}, you sent "
                    f"expected={expected_rev}). Refresh and try again."
                ),
            )
        raise HTTPException(status_code=409, detail="Invoice is already being revised, please wait and retry")

    # Cooldown: reject near-concurrent duplicate revisions. If the row was
    # revised within the last 2s, a follow-up click is almost certainly a
    # double-tap, not a legitimate second revision - 409 it. This protects
    # legacy callers who don't send expected_revision_number (scripts, old
    # clients) and acts as a belt-and-braces for the frontend path too.
    REVISE_COOLDOWN_SECS = 2.0
    last_revised_str = claim.get("last_revised_on")
    if last_revised_str:
        try:
            last_dt = datetime.fromisoformat(last_revised_str.replace("Z", "+00:00"))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - last_dt).total_seconds()
            if age < REVISE_COOLDOWN_SECS:
                # Release the lock we just claimed before returning.
                await db.retailer_invoices.update_one(
                    {"id": invoice_id},
                    {"$set": {"revision_in_progress": False},
                     "$unset": {"revision_lock_at": "", "revision_lock_by": ""}},
                )
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Invoice was just revised {age:.1f}s ago. "
                        "Please wait a moment and refresh before revising again."
                    ),
                )
        except (TypeError, ValueError):
            # Unparseable timestamp - treat as no cooldown in force.
            pass

    # From here on, any error path MUST release the lock.
    original_invoice = claim  # pre-lock snapshot (what we need for rollback + diff)

    # Reserve the idempotency slot (mark in_progress) as soon as we hold the lock.
    if idempotency_key:
        await db.regenerate_idempotency.update_one(
            {"key": idempotency_key, "invoice_id": invoice_id},
            {"$set": {
                "status": "in_progress",
                "created_at": now_iso,
                "user_id": current_user.get("user_id"),
            }},
            upsert=True,
        )

    async def _release_lock():
        await db.retailer_invoices.update_one(
            {"id": invoice_id},
            {"$set": {"revision_in_progress": False},
             "$unset": {"revision_lock_at": "", "revision_lock_by": ""}},
        )

    try:
        retailer_id = original_invoice.get("retailer_id")
        invoice_number = original_invoice.get("invoice_number", "")
        original_invoice_date = original_invoice.get("invoice_date", "")[:10]
        original_dispatch_ids = normalize_dispatch_ids(original_invoice.get("dispatch_ids", []))
        current_revision_number = int(original_invoice.get("revision_number", 0) or 0)
        new_revision_number = current_revision_number + 1

        # Get retailer info
        retailer = await db.users.find_one({"id": retailer_id}, {"_id": 0})
        if not retailer:
            raise HTTPException(status_code=404, detail="Retailer not found")

        commission = retailer.get("commission_percentage", 0)
        is_100_percent_upfront = (retailer.get("upfront_collection_percentage", 0) or 0) == 100

        # -- STEP 2: Load payments + CNs ---------------------------------
        # Direct payments pointing at this invoice.
        direct_payments = await db.retailer_payments.find(
            {"invoice_id": invoice_id}, {"_id": 0}
        ).to_list(1000)

        # Legacy-orphan healing: payments orphaned by a previous delete-based
        # regeneration can still be matched by original_invoice_number.
        orphan_payments = await db.retailer_payments.find({
            "needs_relinking": True,
            "original_invoice_number": invoice_number,
            "retailer_id": retailer_id,
        }, {"_id": 0}).to_list(1000)

        seen_payment_ids = set()
        combined_payments = []
        for p in direct_payments + orphan_payments:
            pid = p.get("id")
            if pid and pid not in seen_payment_ids:
                seen_payment_ids.add(pid)
                combined_payments.append(p)

        # Current CN adjustments on the invoice (we never delete, so this is
        # the canonical source).
        original_credit_note_adjustments = original_invoice.get("credit_note_adjustments", []) or []
        original_cn_ids = [cn.get("credit_note_id") for cn in original_credit_note_adjustments if cn.get("credit_note_id")]

        logger.info(
            f"Regenerating invoice {invoice_number} (rev {current_revision_number}->{new_revision_number}): "
            f"direct_payments={len(direct_payments)}, orphan_payments={len(orphan_payments)}, "
            f"existing_cns={len(original_cn_ids)}"
        )

        # -- STEP 3: Reset the credit notes that were applied to this invoice
        # (so we can re-apply them cleanly against the possibly-changed totals).
        for cn_adj in original_credit_note_adjustments:
            cn_id = cn_adj.get("credit_note_id")
            if not cn_id:
                continue
            credit_note = await db.retailer_credit_notes.find_one({"id": cn_id}, {"_id": 0})
            if not credit_note:
                continue
            total_amount = credit_note.get("amount", 0) or 0
            adjusted_in_invoices = credit_note.get("adjusted_in_invoices", []) or []
            adjusted_against_invoices = credit_note.get("adjusted_against_invoices", []) or []

            adjusted_in_invoices = [
                inv for inv in adjusted_in_invoices
                if inv.get("invoice_number") != invoice_number and inv.get("invoice_id") != invoice_id
            ]
            adjusted_against_invoices = [
                inv for inv in adjusted_against_invoices
                if inv.get("invoice_number") != invoice_number and inv.get("invoice_id") != invoice_id
            ]

            remaining_adjusted = sum(
                inv.get("adjusted_amount", 0) or inv.get("amount", 0) or 0
                for inv in adjusted_in_invoices
            )
            new_pending = total_amount - remaining_adjusted
            if remaining_adjusted <= 0:
                new_status = "pending"
            elif remaining_adjusted >= total_amount:
                new_status = "adjusted"
            else:
                new_status = "partial"

            await db.retailer_credit_notes.update_one(
                {"id": cn_id},
                {"$set": {
                    "adjusted_amount": round(remaining_adjusted, 2),
                    "pending_amount": round(new_pending, 2),
                    "status": new_status,
                    "adjusted_in_invoices": adjusted_in_invoices,
                    "adjusted_against_invoices": adjusted_against_invoices,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }},
            )

        # -- STEP 4: Resolve new date and new items ----------------------
        new_invoice_date_str = input.get("invoice_date") or original_invoice_date
        try:
            new_invoice_date = datetime.fromisoformat(new_invoice_date_str[:10])
        except Exception:
            new_invoice_date = datetime.fromisoformat(original_invoice_date)

        all_items = []
        gross_value = 0
        rejection_amount = 0

        if input.get("selected_items") and len(input.get("selected_items", [])) > 0:
            combined_items = {}
            for item in input.get("selected_items", []):
                mrp_key = round(float(item.get('mrp', 0) or 0), 2)
                combine_key = f"{item.get('product_id', '')}|{item.get('variant_name', '')}|{mrp_key}"

                if combine_key in combined_items:
                    existing = combined_items[combine_key]
                    existing['net_qty'] += item.get('net_qty', 0)
                    existing['supplied_qty'] += item.get('supplied_qty', 0)
                    existing['rejected_qty'] += item.get('rejected_qty', 0) or 0
                    existing['total_value'] += item.get('total_value', 0)
                else:
                    combined_items[combine_key] = {
                        'dispatch_id': item.get('dispatch_id', ''),
                        'product_id': item.get('product_id', ''),
                        'product_name': item.get('product_name', ''),
                        'variant_name': item.get('variant_name', ''),
                        'net_qty': item.get('net_qty', 0),
                        'supplied_qty': item.get('supplied_qty', 0),
                        'rejected_qty': item.get('rejected_qty', 0) or 0,
                        'mrp': item.get('mrp', 0),
                        'total_value': item.get('total_value', 0),
                    }

            for item_data in combined_items.values():
                all_items.append({
                    "dispatch_id": item_data['dispatch_id'],
                    "product_id": item_data['product_id'],
                    "product_name": item_data['product_name'],
                    "variant_name": item_data['variant_name'],
                    "quantity": item_data['net_qty'],
                    "supplied_qty": item_data['supplied_qty'],
                    "rejected_qty": item_data['rejected_qty'],
                    "mrp": item_data['mrp'],
                    "total_value": item_data['total_value'],
                })
                item_gross = item_data['supplied_qty'] * item_data['mrp']
                gross_value += item_gross
                rejection_amount += (item_data.get('rejected_qty') or 0) * item_data['mrp']
        else:
            # Use original invoice items unchanged
            for item in original_invoice.get("items", []):
                all_items.append(item)
                gross_value += item.get("supplied_qty", item.get("quantity", 0)) * item.get("mrp", 0)
                rejection_amount += (item.get("rejected_qty", 0) or 0) * item.get("mrp", 0)

        if is_100_percent_upfront:
            total_mrp_value = gross_value
            commission_amount = gross_value * commission / 100
            net_payable = gross_value - commission_amount
        else:
            total_mrp_value = gross_value - rejection_amount
            commission_amount = total_mrp_value * commission / 100
            net_payable = total_mrp_value - commission_amount

        # -- STEP 5: Revision metadata -----------------------------------
        reviser_user = await db.users.find_one(
            {"id": current_user.get("user_id")}, {"_id": 0, "name": 1, "email": 1}
        )
        reviser_name = (reviser_user or {}).get("name") or (reviser_user or {}).get("email") or "Admin"

        def _snapshot_item(it):
            return {
                "product_id": it.get("product_id", ""),
                "product_name": it.get("product_name", ""),
                "variant_name": it.get("variant_name", ""),
                "quantity": it.get("quantity", it.get("net_qty", 0)) or 0,
                "supplied_qty": it.get("supplied_qty", 0) or 0,
                "rejected_qty": it.get("rejected_qty", 0) or 0,
                "mrp": it.get("mrp", 0) or 0,
                "total_value": it.get("total_value", 0) or 0,
            }

        previous_items_snapshot = [_snapshot_item(it) for it in (original_invoice.get("items") or [])]
        previous_totals_snapshot = {
            "gross_value": original_invoice.get("gross_value", 0) or 0,
            "rejection_amount": original_invoice.get("rejection_amount", 0) or 0,
            "total_mrp_value": original_invoice.get("total_mrp_value", 0) or 0,
            "commission_amount": original_invoice.get("commission_amount", 0) or 0,
            "net_payable": original_invoice.get("net_payable", 0) or 0,
            "final_payable": original_invoice.get("final_payable", 0) or 0,
        }
        revision_stamp = {
            "revision_number": new_revision_number,
            "revised_on": datetime.now(timezone.utc).isoformat(),
            "revised_by": current_user.get("user_id"),
            "revised_by_name": reviser_name,
            "original_invoice_id": invoice_id,
            "previous_items": previous_items_snapshot,
            "previous_totals": previous_totals_snapshot,
            "previous_invoice_date": original_invoice.get("invoice_date", ""),
            "previous_remarks": original_invoice.get("remarks", ""),
        }

        # -- STEP 6: Re-apply credit notes against the new totals --------
        credit_note_adjustments = []
        total_credit_adjusted = 0

        for cn_id in original_cn_ids:
            credit_note = await db.retailer_credit_notes.find_one({"id": cn_id}, {"_id": 0})
            if not credit_note:
                continue
            original_adj = next(
                (adj for adj in original_credit_note_adjustments if adj.get("credit_note_id") == cn_id),
                None,
            )
            if not original_adj:
                continue
            original_adj_amount = original_adj.get("adjusted_amount", 0) or original_adj.get("amount", 0) or 0
            cn_pending = credit_note.get("pending_amount", credit_note.get("amount", 0)) or 0
            adjust_amount = min(original_adj_amount, cn_pending, max(0, net_payable - total_credit_adjusted))

            if adjust_amount > 0:
                adjustment = {
                    "credit_note_id": cn_id,
                    "credit_note_number": credit_note.get("credit_note_number"),
                    "credit_note_date": credit_note.get("created_at", ""),
                    "original_invoice_id": credit_note.get("original_invoice_id", ""),
                    "original_invoice_number": credit_note.get("original_invoice_number", ""),
                    "original_amount": credit_note.get("amount", 0),
                    "adjusted_amount": adjust_amount,
                    # Keep product details on the invoice's CN rows so the printed
                    # invoice can list the rejected products after a revision.
                    "rejection_details": credit_note.get("rejection_details") or original_adj.get("rejection_details") or [],
                    "rejection_id": credit_note.get("rejection_id"),
                    "rejection_date": credit_note.get("rejection_date") or original_adj.get("rejection_date") or "",
                    "source": credit_note.get("source", "rejection"),
                }
                credit_note_adjustments.append(adjustment)
                total_credit_adjusted += adjust_amount

                cn_total_amount = credit_note.get("amount", 0) or 0
                cn_current_adjusted = credit_note.get("adjusted_amount", 0) or 0
                new_cn_adjusted = cn_current_adjusted + adjust_amount
                new_cn_pending = cn_total_amount - new_cn_adjusted
                new_cn_status = "adjusted" if new_cn_pending <= 0 else "partial"

                adjusted_in_invoices = credit_note.get("adjusted_in_invoices", []) or []
                adjusted_in_invoices.append({
                    "invoice_id": invoice_id,
                    "invoice_number": invoice_number,
                    "adjusted_amount": adjust_amount,
                    "adjusted_at": datetime.now(timezone.utc).isoformat(),
                })

                await db.retailer_credit_notes.update_one(
                    {"id": cn_id},
                    {"$set": {
                        "adjusted_amount": round(new_cn_adjusted, 2),
                        "pending_amount": round(new_cn_pending, 2),
                        "status": new_cn_status,
                        "adjusted_in_invoices": adjusted_in_invoices,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }},
                )

        final_payable = net_payable - total_credit_adjusted

        # -- STEP 7: Re-link legacy-orphan payments (direct payments need
        # no re-link since invoice_id is unchanged). Recompute paid_amount.
        payments_relinked_count = 0
        for payment in orphan_payments:
            await db.retailer_payments.update_one(
                {"id": payment.get("id")},
                {"$set": {
                    "invoice_id": invoice_id,
                    "invoice_number": invoice_number,
                    "relinked_at": datetime.now(timezone.utc).isoformat(),
                    "relinked_from_invoice": payment.get("original_invoice_id") or invoice_id,
                },
                 "$unset": {
                    "original_invoice_id": "",
                    "original_invoice_number": "",
                    "unlinked_at": "",
                    "unlinked_reason": "",
                    "needs_relinking": "",
                }},
            )
            payments_relinked_count += 1

        total_relinked_payments = sum((p.get("amount", 0) or 0) for p in combined_payments)
        new_paid_amount = total_relinked_payments

        # -- STEP 8 removed: we now defer excess-CN handling to the shared
        # helper (ensure_excess_credit_note) after STEP 9 so that each
        # invoice has AT MOST one excess CN total across payment +
        # regeneration paths (user ask, Nov 2026).

        if new_paid_amount >= final_payable - 0.01:
            payment_status = "paid"
        elif new_paid_amount > 0 or total_credit_adjusted > 0:
            payment_status = "partial"
        else:
            payment_status = "pending"

        # -- STEP 9: UPDATE IN PLACE (same id + same invoice_number) ---
        # We use $set + $push + $inc + $unset in a single atomic update so the
        # invoice is never observed half-updated.
        update_set = {
            "invoice_date": new_invoice_date.isoformat(),
            "items": all_items,
            "gross_value": round(gross_value, 2),
            "rejection_amount": round(rejection_amount, 2),
            "total_mrp_value": round(total_mrp_value, 2),
            "commission_percentage": commission,
            "commission_amount": round(commission_amount, 2),
            "net_payable": round(net_payable, 2),
            "credit_note_adjustments": credit_note_adjustments,
            "total_credit_adjusted": round(total_credit_adjusted, 2),
            "final_payable": round(final_payable, 2),
            "paid_amount": round(new_paid_amount, 2),
            "status": payment_status,
            "remarks": input.get("remarks", original_invoice.get("remarks", "")),
            "is_revised": True,
            "last_revised_on": revision_stamp["revised_on"],
            "last_revised_by": revision_stamp["revised_by"],
            "last_revised_by_name": revision_stamp["revised_by_name"],
            "revision_in_progress": False,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if final_payable <= 0.01 or payment_status == "paid":
            update_set["payment_status"] = "paid"
            update_set["status"] = "paid"

        update_result = await db.retailer_invoices.update_one(
            # Compare-and-set on revision_number: if another request has
            # already bumped it (should be impossible given the lock, but
            # belt-and-braces for ingress jitter), this match fails and we
            # fall through to the raised 409 below. Legacy invoices missing
            # the field (or with explicit null) are treated as rev=0.
            (
                {"id": invoice_id, "$or": [
                    {"revision_number": 0},
                    {"revision_number": None},
                    {"revision_number": {"$exists": False}},
                ]}
                if current_revision_number == 0
                else {"id": invoice_id, "revision_number": current_revision_number}
            ),
            {
                "$set": update_set,
                "$push": {"revision_history": revision_stamp},
                "$inc": {"revision_number": 1},
                "$unset": {"revision_lock_at": "", "revision_lock_by": ""},
            },
        )
        if update_result.matched_count != 1:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Invoice revision race detected (expected revision "
                    f"{current_revision_number} was no longer current). Refresh and retry."
                ),
            )

        # -- STEP 9b: Delegate excess-CN creation/update to the shared
        # helper so the regeneration + payment paths always produce AT
        # MOST one excess CN per invoice (user ask, Nov 2026). If one
        # already exists, the helper UPDATES its amount instead of
        # inserting another.
        overpayment_cn = None
        excess_amount = round(new_paid_amount - final_payable, 2)
        if excess_amount > EXCESS_CN_EPSILON:
            try:
                fresh_invoice = await db.retailer_invoices.find_one({"id": invoice_id}, {"_id": 0}) or {}
                overpayment_cn = await ensure_excess_credit_note(
                    fresh_invoice,
                    retailer,
                    excess_amount,
                    source="overpayment_on_regeneration",
                    created_by=current_user.get("user_id"),
                    remarks="Excess Payment",
                    revision_number=new_revision_number,
                )
                if overpayment_cn:
                    logger.info(
                        f"[REGEN_EXCESS_CN] invoice={invoice_number} "
                        f"rev={new_revision_number} amount=₹{overpayment_cn.get('amount')} "
                        f"cn={overpayment_cn.get('credit_note_number')}"
                    )
            except Exception as _cn_err:  # pragma: no cover - non-fatal UX hint
                logger.exception(
                    f"[REGEN_EXCESS_CN] Could not ensure excess CN for invoice "
                    f"{invoice_number}: {_cn_err}"
                )

        # Dispatches already point at invoice_id / invoice_number (unchanged),
        # so we only need to re-sync their item lines below. No re-link needed.

        new_invoice_id = invoice_id
        new_invoice_number = invoice_number

        # -- STEP 10: Sync dispatch items with the regenerated invoice ---
        try:
            def _norm(s):
                return str(s or "").strip().lower()

            invoice_items_by_dispatch: dict = {}
            orphan_invoice_items: list = []
            primary_dispatch_id = original_dispatch_ids[0] if original_dispatch_ids else None

            for inv_item in all_items:
                did = inv_item.get("dispatch_id") or ""
                if did and did in original_dispatch_ids:
                    invoice_items_by_dispatch.setdefault(did, []).append(inv_item)
                else:
                    orphan_invoice_items.append(inv_item)

            if orphan_invoice_items and primary_dispatch_id:
                invoice_items_by_dispatch.setdefault(primary_dispatch_id, []).extend(orphan_invoice_items)

            sync_stamp = {
                "invoice_synced_at": datetime.now(timezone.utc).isoformat(),
                "invoice_synced_by": current_user.get("user_id"),
                "invoice_synced_from_invoice_id": new_invoice_id,
                "invoice_synced_from_invoice_number": new_invoice_number,
            }

            for did in original_dispatch_ids:
                dispatch_doc = await db.retailer_dispatches.find_one({"id": did}, {"_id": 0})
                if not dispatch_doc:
                    logger.warning(f"[INVOICE_SYNC] Dispatch {did} not found while syncing invoice {new_invoice_number}")
                    continue

                inv_items_for_this_dispatch = invoice_items_by_dispatch.get(did, [])
                inv_lookup = {}
                for it in inv_items_for_this_dispatch:
                    key = (it.get("product_id", ""), _norm(it.get("variant_name")))
                    inv_lookup[key] = it

                matched_keys = set()
                new_items = []
                for d_item in (dispatch_doc.get("items") or []):
                    key = (d_item.get("product_id", ""), _norm(d_item.get("variant_name")))
                    inv_match = inv_lookup.get(key)
                    new_line = dict(d_item)
                    if inv_match is not None:
                        new_supplied = float(inv_match.get("supplied_qty", 0) or 0)
                        new_mrp = float(inv_match.get("mrp", d_item.get("mrp", 0)) or 0)
                        new_line["supplied_qty"] = new_supplied
                        new_line["mrp"] = new_mrp
                        new_line["total_value"] = round(new_supplied * new_mrp, 2)
                        matched_keys.add(key)
                    else:
                        new_line["supplied_qty"] = 0
                        new_line["total_value"] = 0
                    new_items.append(new_line)

                if did == primary_dispatch_id:
                    for key, inv_item in inv_lookup.items():
                        if key in matched_keys:
                            continue
                        new_supplied = float(inv_item.get("supplied_qty", 0) or 0)
                        new_mrp = float(inv_item.get("mrp", 0) or 0)
                        new_items.append({
                            "product_id": inv_item.get("product_id", ""),
                            "product_name": inv_item.get("product_name", ""),
                            "variant_id": inv_item.get("variant_id", ""),
                            "variant_name": inv_item.get("variant_name", "") or "Kg",
                            "indent_variant_id": inv_item.get("indent_variant_id", ""),
                            "indent_qty": float(inv_item.get("indent_qty", 0) or 0),
                            "supplied_qty": new_supplied,
                            "mrp": new_mrp,
                            "total_value": round(new_supplied * new_mrp, 2),
                            "added_via_invoice_regeneration": True,
                        })

                new_total_mrp_value = round(
                    sum((it.get("supplied_qty", 0) or 0) * (it.get("mrp", 0) or 0) for it in new_items), 2
                )
                dispatch_commission_pct = dispatch_doc.get("commission_percentage", 0) or 0
                new_net_payable = round(new_total_mrp_value * (1 - dispatch_commission_pct / 100), 2)

                await db.retailer_dispatches.update_one(
                    {"id": did},
                    {
                        "$set": {
                            "items": new_items,
                            "total_mrp_value": new_total_mrp_value,
                            "net_payable": new_net_payable,
                            **sync_stamp,
                        },
                        # User ask (Dec 2026): when a dispatch is re-linked
                        # to an invoice via regenerate, clear the deleted
                        # flags so P&L / revenue graphs count it again.
                        "$unset": {
                            "invoice_deleted": "",
                            "invoice_deleted_at": "",
                            "invoice_deleted_from_invoice_id": "",
                            "invoice_deleted_from_invoice_number": "",
                        },
                    },
                )
                logger.info(
                    f"[INVOICE_SYNC] Dispatch {did} synced from invoice {new_invoice_number} "
                    f"rev {new_revision_number}: total_mrp={new_total_mrp_value}"
                )
        except Exception as sync_err:
            logger.error(
                f"[INVOICE_SYNC] Failed to sync dispatches for invoice {new_invoice_number}: {sync_err}",
                exc_info=True,
            )

        pending_balance = max(0, final_payable - new_paid_amount)
        response = {
            "id": new_invoice_id,
            "invoice_number": new_invoice_number,
            "message": f"Invoice regenerated successfully. Revised on {datetime.now(timezone.utc).strftime('%d %b %Y')} by {reviser_name}",
            "net_payable": round(net_payable, 2),
            "total_credit_adjusted": round(total_credit_adjusted, 2),
            "final_payable": round(final_payable, 2),
            "paid_amount": round(new_paid_amount, 2),
            "pending_balance": round(pending_balance, 2),
            "payments_relinked": payments_relinked_count,
            "credit_notes_restored": len(credit_note_adjustments),
            "status": payment_status,
            "revision_number": new_revision_number,
            "revision_stamp": f"Invoice Revised on {datetime.now(timezone.utc).strftime('%d %b %Y')} by {reviser_name}",
        }
        if overpayment_cn:
            response["overpayment_credit_note"] = {
                "id": overpayment_cn["id"],
                "credit_note_number": overpayment_cn["credit_note_number"],
                "amount": overpayment_cn["amount"],
            }
            response["message"] += (
                f". Overpayment of ₹{overpayment_cn['amount']} converted to "
                f"Credit Note {overpayment_cn['credit_note_number']}"
            )

        # Cache the response against the idempotency key so retries return the
        # exact same payload (and in particular do NOT create a new CN).
        if idempotency_key:
            await db.regenerate_idempotency.update_one(
                {"key": idempotency_key, "invoice_id": invoice_id},
                {"$set": {
                    "status": "done",
                    "response": response,
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                }},
                upsert=True,
            )

        return response

    except HTTPException:
        # Known 4xx/5xx: release lock + clear in-progress idempotency marker.
        await _release_lock()
        if idempotency_key:
            await db.regenerate_idempotency.delete_one({"key": idempotency_key, "invoice_id": invoice_id})
        raise
    except Exception as e:
        logger.error(f"Failed to regenerate invoice {invoice_id}: {e}", exc_info=True)
        await _release_lock()
        if idempotency_key:
            await db.regenerate_idempotency.delete_one({"key": idempotency_key, "invoice_id": invoice_id})
        raise HTTPException(status_code=500, detail=f"Regenerate failed: {str(e)}")


# Record payment against an invoice
@router.post("/retailer-invoices/{invoice_id}/payment")
async def record_invoice_payment(invoice_id: str, input: dict, current_user: dict = Depends(get_current_user)):
    """Record payment against a retailer invoice with optional credit note adjustments"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can record payments")
    
    invoice = await db.retailer_invoices.find_one({"id": invoice_id}, {"_id": 0})
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    
    amount = input.get("amount", 0)
    payment_mode = input.get("payment_mode", "cash")
    received_by = input.get("received_by", current_user.get("user_id", ""))
    received_by_name = input.get("received_by_name", current_user.get("name", ""))
    reference_number = input.get("reference_number", "")
    remarks = input.get("remarks", "")
    payment_date = input.get("payment_date", datetime.now(timezone.utc).isoformat())
    credit_adjustments = input.get("credit_adjustments", [])  # [{credit_note_id, credit_note_number, amount}]
    
    # Process credit note adjustments first
    total_credit_applied = 0
    credit_adjustment_records = []
    new_invoice_adjustments = []  # Canonical shape for retailer_invoices.credit_note_adjustments
    
    for adj in credit_adjustments:
        cn_id = adj.get("credit_note_id")
        adj_amount = float(adj.get("amount", 0))
        
        if adj_amount <= 0:
            continue
            
        credit_note = await db.retailer_credit_notes.find_one({"id": cn_id}, {"_id": 0})
        if not credit_note:
            continue
            
        # Calculate actual adjustment (can't exceed pending amount)
        pending = credit_note.get("pending_amount", credit_note.get("amount", 0))
        actual_adj = min(adj_amount, pending)
        
        if actual_adj <= 0:
            continue
            
        # Update credit note
        new_adjusted = credit_note.get("adjusted_amount", 0) + actual_adj
        new_pending = credit_note.get("amount", 0) - new_adjusted
        new_status = "adjusted" if new_pending <= 0.01 else "partial"
        
        # Add adjustment record to credit note
        adjustment_record = {
            "invoice_id": invoice_id,
            "invoice_number": invoice.get("invoice_number"),
            "amount": actual_adj,
            "date": payment_date
        }
        
        await db.retailer_credit_notes.update_one(
            {"id": cn_id},
            {
                "$set": {
                    "adjusted_amount": round(new_adjusted, 2),
                    "pending_amount": round(new_pending, 2),
                    "status": new_status,
                    "updated_at": datetime.now(timezone.utc).isoformat()
                },
                "$push": {
                    "adjusted_against_invoices": adjustment_record
                }
            }
        )
        
        total_credit_applied += actual_adj
        credit_adjustment_records.append({
            "credit_note_id": cn_id,
            "credit_note_number": adj.get("credit_note_number") or credit_note.get("credit_note_number"),
            "amount_adjusted": actual_adj
        })
        # Canonical shape used by reconcile / read paths
        new_invoice_adjustments.append({
            "credit_note_id": cn_id,
            "credit_note_number": adj.get("credit_note_number") or credit_note.get("credit_note_number"),
            "adjusted_amount": round(actual_adj, 2),
            "date": payment_date
        })
    
    # Calculate new paid amount (cash only - credit is tracked via total_credit_adjusted)
    current_paid = invoice.get("paid_amount", 0)
    new_paid = current_paid + amount
    net_payable = float(invoice.get("net_payable", 0) or 0)
    
    # Merge canonical credit_note_adjustments and recompute totals.
    # Mirrors reconcile endpoint (~lines 4474-4520) and payment-delete
    # path (~lines 2636-2662) so Payment Summary can never drift.
    existing_adjustments = invoice.get("credit_note_adjustments", []) or []
    normalised_existing = [a for a in existing_adjustments if isinstance(a, dict)]
    merged_adjustments = normalised_existing + new_invoice_adjustments
    
    recomputed_total_credit_adjusted = sum(
        (a.get("adjusted_amount", a.get("amount", 0)) or 0)
        for a in merged_adjustments
        if isinstance(a, dict)
    )
    recomputed_final_payable = net_payable - recomputed_total_credit_adjusted
    remaining_amount = max(0, recomputed_final_payable - new_paid)
    
    # Determine payment status (use tolerance for floating point comparison)
    # Check against credit-adjusted final_payable, not raw net_payable
    if recomputed_final_payable <= 0.01 or new_paid >= recomputed_final_payable - 0.01:
        new_status = "paid"
    elif new_paid > 0 or recomputed_total_credit_adjusted > 0:
        new_status = "partial"
    else:
        new_status = "pending"
    
    # Record the payment in retailer_payments collection
    payment_id = str(uuid.uuid4())
    retailer = await db.users.find_one({"id": invoice.get("retailer_id")}, {"_id": 0})
    payment_doc = {
        "id": payment_id,
        "retailer_id": invoice.get("retailer_id"),
        "retailer_name": retailer.get("company_name", retailer.get("name", "")) if retailer else "",
        "invoice_id": invoice_id,
        "invoice_number": invoice.get("invoice_number"),
        "payment_date": payment_date,
        "amount": amount,  # Cash amount
        "credit_applied": total_credit_applied,  # Credit note amount
        "total_settled": amount + total_credit_applied,  # Total amount settled
        "credit_adjustments": credit_adjustment_records,  # Details of credit notes used
        "payment_mode": payment_mode,
        "received_by": received_by,
        "received_by_name": received_by_name,
        "reference_number": reference_number,
        "remarks": remarks,
        "recorded_by": current_user["user_id"],
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    await db.retailer_payments.insert_one(payment_doc)
    
    # Update the invoice with new paid amount, status, payment_date, and
    # canonical credit adjustment fields (credit_note_adjustments,
    # total_credit_adjusted, final_payable, remaining_amount, payment_status)
    invoice_update = {
        "paid_amount": round(new_paid, 2),
        "remaining_amount": round(remaining_amount, 2),
        "status": new_status,
        "payment_status": new_status,
        "payment_date": payment_date,  # Track when payment was received
        "total_credit_adjusted": round(recomputed_total_credit_adjusted, 2),
        "final_payable": round(recomputed_final_payable, 2),
        "credit_note_adjustments": merged_adjustments,
    }
    
    # Legacy fields (kept for backwards compatibility with existing UI)
    if total_credit_applied > 0:
        invoice_update["credit_adjusted"] = True
        invoice_update["credit_adjustment_amount"] = round(recomputed_total_credit_adjusted, 2)
        invoice_update["credit_adjustments"] = credit_adjustment_records
    
    await db.retailer_invoices.update_one(
        {"id": invoice_id},
        {"$set": invoice_update}
    )

    # ------------------------------------------------------------------
    # Excess payment → auto credit note (user ask, Nov 2026).
    # Uses the shared `_compute_invoice_excess` helper so payment,
    # regenerate, bulk payment and backfill all agree on the formula
    # (paid - payable) and on using the invoice-screen payable for
    # 100%-upfront retailers.
    # ------------------------------------------------------------------
    excess_cn = None
    try:
        # Re-read the invoice so the helper sees the latest paid/credit numbers.
        fresh_invoice = await db.retailer_invoices.find_one({"id": invoice_id}, {"_id": 0}) or invoice
        excess_now = _compute_invoice_excess(fresh_invoice, retailer)
        excess_cn = await ensure_excess_credit_note(
            fresh_invoice,
            retailer,
            excess_now,
            source="excess_payment",
            created_by=current_user.get("user_id"),
            remarks="Excess Payment",
        )
    except Exception as cn_err:  # pragma: no cover - non-fatal UX hint
        logger.exception(
            f"[EXCESS_CN] Failed to ensure excess CN for invoice "
            f"{invoice.get('invoice_number')}: {cn_err}"
        )

    response = {
        "id": payment_id,
        "invoice_id": invoice_id,
        "cash_amount": round(amount, 2),
        "credit_applied": round(total_credit_applied, 2),
        "paid_amount": round(new_paid, 2),
        "status": new_status,
        "credit_adjustments": credit_adjustment_records,
        "message": "Payment recorded successfully"
    }
    if excess_cn:
        response["excess_credit_note"] = {
            "id": excess_cn.get("id"),
            "credit_note_number": excess_cn.get("credit_note_number"),
            "amount": excess_cn.get("amount"),
        }
    return response

# Fix invoice statuses - recalculate from payments
@router.post("/retailer-invoices/fix-statuses")
async def fix_invoice_statuses(current_user: dict = Depends(get_current_user)):
    """Recalculate and fix invoice payment statuses based on actual payments and recalculated net_payable"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can fix statuses")
    
    # Get all retailer invoices
    invoices = await db.retailer_invoices.find({}, {"_id": 0}).to_list(10000)
    
    fixed_count = 0
    fixed_invoices = []
    
    for inv in invoices:
        invoice_id = inv.get('id')
        current_status = inv.get('status', 'pending')
        stored_paid = float(inv.get('paid_amount', 0) or 0)
        stored_net_payable = float(inv.get('net_payable', 0) or 0)
        
        # Recalculate net_payable accounting for rejections (same logic as GET endpoint)
        effective_net_payable = stored_net_payable
        
        # Get dispatch IDs for this invoice to find rejections
        dispatch_ids = inv.get("dispatch_ids", [])
        if isinstance(dispatch_ids, str):
            try:
                import ast
                dispatch_ids = ast.literal_eval(dispatch_ids)
            except Exception:
                dispatch_ids = []
        
        # Calculate rejection-adjusted net_payable if we have dispatch info
        if dispatch_ids and isinstance(dispatch_ids, list) and len(dispatch_ids) > 0:
            try:
                # Get dispatches to find dispatch dates
                dispatches = await db.retailer_dispatches.find(
                    {"id": {"$in": dispatch_ids}},
                    {"_id": 0, "dispatch_date": 1, "retailer_id": 1}
                ).to_list(100)
                
                if dispatches:
                    retailer_id = inv.get("retailer_id") or dispatches[0].get("retailer_id")
                    dispatch_dates = list(set([d.get("dispatch_date", "")[:10] for d in dispatches if d.get("dispatch_date")]))
                    
                    if dispatch_dates and retailer_id:
                        # Fetch rejections for these dispatch dates
                        rejection_query = {
                            "retailer_id": retailer_id,
                            "rejection_date": {"$regex": f"^({'|'.join(dispatch_dates)})"}
                        }
                        rejections = await db.retailer_rejections.find(rejection_query, {"_id": 0}).to_list(500)
                        total_rejection_value = sum(r.get("rejection_value", 0) or 0 for r in rejections)
                        
                        # Recalculate net_payable
                        gross_value = float(inv.get("gross_value", 0) or inv.get("total_mrp_value", 0) or 0)
                        if gross_value == 0:
                            gross_value = float(inv.get("total_mrp_value", 0) or 0) + total_rejection_value
                        
                        net_mrp_value = gross_value - total_rejection_value
                        commission_percentage = float(inv.get("commission_percentage", 0) or 0)
                        commission_amount = net_mrp_value * (commission_percentage / 100)
                        effective_net_payable = net_mrp_value - commission_amount
            except Exception as e:
                # If rejection calculation fails, use stored net_payable
                pass
        
        # Get paid amount from payments collection
        all_payments = await db.retailer_payments.find({"invoice_id": invoice_id}).to_list(100)
        actual_paid = sum(float(p.get("amount", 0) or 0) for p in all_payments)
        
        # Use the higher of actual payments vs stored paid_amount
        effective_paid = max(actual_paid, stored_paid)
        
        # Compute final_payable LIVE instead of trusting stored value
        # final_payable = net_payable - total_credit_adjusted
        credit_adjusted = float(inv.get("total_credit_adjusted", 0) or 0)
        final_payable = effective_net_payable - credit_adjusted
        
        # Determine correct status with tolerance for floating point
        # If final_payable (after credit adjustments) is <=0, it's paid via credit notes
        if final_payable <= 0.01:
            correct_status = 'paid'
        elif effective_net_payable > 0 and effective_paid >= final_payable - 0.01:
            correct_status = 'paid'
        elif effective_paid > 0 or credit_adjusted > 0:
            correct_status = 'partial'
        else:
            correct_status = 'pending'
        
        # Check if update needed
        current_payment_status = inv.get('payment_status', current_status)
        if current_status != correct_status or current_payment_status != correct_status:
            await db.retailer_invoices.update_one(
                {'id': invoice_id},
                {'$set': {
                    'status': correct_status,
                    'payment_status': correct_status,
                    'paid_amount': round(effective_paid, 2),
                    'net_payable': round(effective_net_payable, 2)  # Also update stored net_payable
                }}
            )
            fixed_invoices.append({
                'invoice_number': inv.get('invoice_number'),
                'old_status': current_status,
                'new_status': correct_status,
                'stored_net_payable': stored_net_payable,
                'effective_net_payable': effective_net_payable,
                'credit_adjusted': credit_adjusted,
                'final_payable': final_payable,
                'stored_paid': stored_paid,
                'effective_paid': effective_paid
            })
            fixed_count += 1
    
    return {
        "message": f"Fixed {fixed_count} invoices",
        "total_checked": len(invoices),
        "fixed_invoices": fixed_invoices[:100]
    }

# Get payment history for an invoice
@router.get("/retailer-invoices/{invoice_id}/payments")
async def get_invoice_payments(invoice_id: str, current_user: dict = Depends(get_current_user)):
    """Get all payments for a specific invoice"""
    payments = await db.retailer_payments.find(
        {"invoice_id": invoice_id}, 
        {"_id": 0}
    ).sort("payment_date", -1).to_list(100)
    return payments

@router.post("/retailer-invoices/{invoice_id}/recalculate")
async def recalculate_invoice_totals(invoice_id: str, current_user: dict = Depends(get_current_user)):
    """Recalculate invoice totals (gross, net, rejection, commission, payable) from scratch"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    invoice = await db.retailer_invoices.find_one({"id": invoice_id}, {"_id": 0})
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    
    retailer_id = invoice.get("retailer_id")
    invoice_date = invoice.get("invoice_date", "")[:10]
    
    # Step 1: Calculate gross value from items (sum of supplied_qty * mrp)
    items = invoice.get("items", [])
    gross_value = sum(
        (item.get("supplied_qty", item.get("quantity", 0)) or 0) * (item.get("mrp", 0) or 0)
        for item in items
    )
    
    # Step 2: Get rejections for this invoice's dispatch dates
    dispatch_ids = invoice.get("dispatch_ids", [])
    if isinstance(dispatch_ids, str):
        try:
            import ast
            dispatch_ids = ast.literal_eval(dispatch_ids)
        except Exception:
            dispatch_ids = []
    
    total_rejection_value = 0
    rejection_by_item = {}
    
    if dispatch_ids:
        dispatches = await db.retailer_dispatches.find(
            {"id": {"$in": dispatch_ids}},
            {"_id": 0, "dispatch_date": 1}
        ).to_list(100)
        dispatch_dates = list(set([d.get("dispatch_date", "")[:10] for d in dispatches if d.get("dispatch_date")]))
        
        if dispatch_dates:
            rejection_query = {
                "retailer_id": retailer_id,
                "rejection_date": {"$regex": f"^({'|'.join(dispatch_dates)})"}
            }
            rejections = await db.retailer_rejections.find(rejection_query, {"_id": 0}).to_list(500)
            total_rejection_value = sum(r.get("rejection_value", 0) or 0 for r in rejections)
            
            # Build rejection lookup
            for rej in rejections:
                key = f"{rej.get('product_id')}_{rej.get('variant_id') or rej.get('variant_name')}"
                if key not in rejection_by_item:
                    rejection_by_item[key] = {"qty": 0, "value": 0}
                rejection_by_item[key]["qty"] += rej.get("quantity", 0) or 0
                rejection_by_item[key]["value"] += rej.get("rejection_value", 0) or 0
    
    # Step 3: Calculate net MRP value (gross - rejections)
    net_mrp_value = gross_value - total_rejection_value
    
    # Step 4: Calculate commission
    commission_pct = invoice.get("commission_percentage", 0) or 0
    commission_amount = net_mrp_value * (commission_pct / 100)
    
    # Step 5: Calculate net payable
    net_payable = net_mrp_value - commission_amount
    
    # Step 6: Get credit note adjustments
    total_credit_adjusted = sum(
        adj.get("amount", 0) for adj in invoice.get("credit_note_adjustments", [])
    )
    final_payable = net_payable - total_credit_adjusted
    
    # Step 7: Get actual paid amount from payments
    payments = await db.retailer_payments.find({"invoice_id": invoice_id}).to_list(100)
    paid_amount = sum(p.get("amount", 0) for p in payments)
    
    # Step 8: Determine status
    if final_payable <= 0.01 or paid_amount >= final_payable - 0.01:
        status = "paid"
    elif paid_amount > 0 or total_credit_adjusted > 0:
        status = "partial"
    else:
        status = "pending"
    
    remaining_amount = max(0, final_payable - paid_amount)
    
    # Step 9: Update item-level rejections
    updated_items = []
    for item in items:
        item_key = f"{item.get('product_id')}_{item.get('variant_id') or item.get('variant_name')}"
        rej_data = rejection_by_item.get(item_key, {"qty": 0, "value": 0})
        
        supplied_qty = item.get("supplied_qty", item.get("quantity", 0)) or 0
        rejected_qty = rej_data["qty"]
        billable_qty = max(0, supplied_qty - rejected_qty)
        mrp = item.get("mrp", 0) or 0
        amount = billable_qty * mrp
        
        updated_item = {
            **item,
            "rejected_qty": rejected_qty,
            "rejection_qty": rejected_qty,
            "billable_qty": billable_qty,
            "amount": round(amount, 2)
        }
        updated_items.append(updated_item)
    
    # Step 10: Save all recalculated values
    update_data = {
        "gross_value": round(gross_value, 2),
        "rejection_amount": round(total_rejection_value, 2),
        "total_mrp_value": round(net_mrp_value, 2),  # This is the NET value after rejections
        "commission_amount": round(commission_amount, 2),
        "net_payable": round(net_payable, 2),
        "final_payable": round(final_payable, 2),
        "total_credit_adjusted": round(total_credit_adjusted, 2),
        "paid_amount": round(paid_amount, 2),
        "remaining_amount": round(remaining_amount, 2),
        "status": status,
        "payment_status": status,
        "items": updated_items
    }
    
    await db.retailer_invoices.update_one(
        {"id": invoice_id},
        {"$set": update_data}
    )
    
    logger.info(f"Recalculated invoice {invoice.get('invoice_number')}: gross={gross_value}, rejection={total_rejection_value}, net_mrp={net_mrp_value}, commission={commission_amount}, net_payable={net_payable}, paid={paid_amount}, status={status}")
    
    return {
        "message": "Invoice recalculated successfully",
        "invoice_number": invoice.get("invoice_number"),
        "old_values": {
            "gross_value": invoice.get("gross_value"),
            "total_mrp_value": invoice.get("total_mrp_value"),
            "net_payable": invoice.get("net_payable"),
            "paid_amount": invoice.get("paid_amount"),
            "status": invoice.get("status")
        },
        "new_values": update_data
    }

@router.post("/retailer-invoices/fix-status")
async def fix_invoice_statuses_simple(current_user: dict = Depends(get_current_user)):
    """Utility to fix invoice statuses where paid_amount equals net_payable but status is not 'paid'"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can run this fix")
    
    # Get all invoices via the main API (which calculates net_payable correctly)
    # We'll simulate this by getting all invoices including rejections
    fixed_count = 0
    
    # First, get all partial/pending invoices from the database
    raw_invoices = await db.retailer_invoices.find(
        {"status": {"$in": ["partial", "pending"]}},
        {"_id": 0}
    ).to_list(1000)
    
    logger.info(f"Found {len(raw_invoices)} partial/pending invoices to check")
    
    for invoice in raw_invoices:
        invoice_id = invoice.get("id")
        paid_amount = float(invoice.get("paid_amount", 0) or 0)
        
        # Get dispatch IDs for this invoice
        dispatch_ids = invoice.get("dispatch_ids", [])
        if not dispatch_ids or not isinstance(dispatch_ids, list):
            # Try to get dispatches by invoice_id reference
            dispatches = await db.retailer_dispatches.find(
                {"invoice_id": invoice_id},
                {"_id": 0}
            ).to_list(100)
        else:
            # Get dispatches by IDs
            dispatches = await db.retailer_dispatches.find(
                {"id": {"$in": dispatch_ids}},
                {"_id": 0}
            ).to_list(100)
        
        if not dispatches:
            continue
        
        retailer_id = invoice.get("retailer_id") or dispatches[0].get("retailer_id")
        dispatch_dates = list(set([d.get("dispatch_date", "")[:10] for d in dispatches if d.get("dispatch_date")]))
        
        if not dispatch_dates:
            continue
        
        # Fetch rejections for these dispatch dates and retailer
        rejection_query = {
            "retailer_id": retailer_id,
            "rejection_date": {"$regex": f"^({'|'.join(dispatch_dates)})"}
        }
        rejections = await db.retailer_rejections.find(rejection_query, {"_id": 0}).to_list(500)
        
        # Calculate total rejection value
        total_rejection_value = sum(r.get("rejection_value", 0) or 0 for r in rejections)
        
        # Recalculate net_payable
        gross_value = float(invoice.get("gross_value", 0) or invoice.get("total_mrp_value", 0) or 0)
        commission_percentage = float(invoice.get("commission_percentage", 0) or 0)
        
        # If no gross_value stored, calculate from total_mrp + rejections
        if gross_value == 0:
            gross_value = (invoice.get("total_mrp_value", 0) or 0) + total_rejection_value
        
        # Net MRP after rejections
        net_mrp_value = gross_value - total_rejection_value
        commission_amount = net_mrp_value * (commission_percentage / 100)
        net_payable = net_mrp_value - commission_amount
        
        logger.info(f"Checking invoice {invoice.get('invoice_number')}: paid={paid_amount}, rejection={total_rejection_value}, calculated_net={net_payable}")
        
        # Check if paid_amount >= net_payable (with tolerance)
        if paid_amount >= net_payable - 0.01 and net_payable > 0:
            result = await db.retailer_invoices.update_one(
                {"id": invoice_id},
                {"$set": {"status": "paid"}}
            )
            logger.info(f"Updated invoice {invoice.get('invoice_number')} to PAID")
            if result.modified_count > 0:
                fixed_count += 1
    
    return {
        "message": f"Fixed {fixed_count} invoices",
        "fixed_count": fixed_count
    }

# Fix rejection sync for 100% upfront retailers
@router.post("/retailer-invoices/fix-100-upfront-rejection")
async def fix_100_upfront_rejection(current_user: dict = Depends(get_current_user)):
    """
    Fix invoices for 100% upfront retailers where rejection was synced but no payment made.
    For these invoices, reset rejection_amount to 0 so net_payable = pending_amount.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can run this fix")
    
    # Get 100% upfront retailers
    retailers = await db.users.find({
        "role": "retailer",
        "$or": [
            {"upfront_collection_percentage": 100},
            {"upfront_collection_percentage": 100.0}
        ]
    }).to_list(100)
    
    upfront_ids = [r["id"] for r in retailers]
    logger.info(f"Found {len(upfront_ids)} 100% upfront retailers")
    
    # Find invoices with rejection_amount > 0 and either no payment or paid_amount = 0/None
    fixed_count = 0
    invoices = await db.retailer_invoices.find({
        "retailer_id": {"$in": upfront_ids},
        "rejection_amount": {"$gt": 0},
        "$or": [
            {"paid_amount": 0},
            {"paid_amount": None},
            {"paid_amount": {"$exists": False}}
        ]
    }).to_list(1000)
    
    for inv in invoices:
        # Reset rejection_amount to 0 and recalculate pending
        net_payable = inv.get("net_payable", 0) or 0
        total_credit_adjusted = inv.get("total_credit_adjusted", 0) or 0
        
        # Clear rejection data from items array as well
        items = inv.get("items", [])
        for item in items:
            item["rejected_qty"] = 0
            item["rejection_value"] = 0
        
        update_data = {
            "rejection_amount": 0,
            "final_payable": net_payable - total_credit_adjusted,
            "pending_amount": net_payable - total_credit_adjusted,
            "items": items  # Update items with cleared rejection data
        }
        
        await db.retailer_invoices.update_one(
            {"id": inv["id"]},
            {"$set": update_data}
        )
        fixed_count += 1
        logger.info(f"Fixed invoice {inv.get('invoice_number')}: reset rejection_amount and item rejections, set pending={net_payable - total_credit_adjusted}")
    
    return {
        "message": f"Fixed {fixed_count} invoices for 100% upfront retailers",
        "fixed_count": fixed_count,
        "retailer_count": len(upfront_ids)
    }

# ==================== RETAILER STATEMENT/LEDGER ====================
@router.get("/retailer-statement")
async def get_retailer_statement(
    retailer_id: str,
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get retailer statement (ledger) with all debits and credits.
    
    Entries include:
    - Invoices: DEBIT (payable amount)
    - Rejections (without credit note): CREDIT (reduces what retailer owes)  
    - Credit Notes: CREDIT (credit to retailer) - excluded from totals for 100% upfront retailers
    - Payments: CREDIT (payment received)
    
    Returns date-wise sorted entries with running balance.
    """
    if current_user["role"] not in ["admin", "staff", "retailer", "field_team"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # For retailer role, restrict to own data
    if current_user["role"] == "retailer":
        retailer_id = current_user["user_id"]
    
    if not retailer_id:
        raise HTTPException(status_code=400, detail="retailer_id is required")
    
    # Get retailer info including upfront collection percentage
    retailer = await db.users.find_one(
        {"id": retailer_id}, 
        {"_id": 0, "company_name": 1, "name": 1, "upfront_collection_percentage": 1}
    )
    retailer_name = retailer.get("company_name", retailer.get("name", "Unknown")) if retailer else "Unknown"
    is_100_percent_upfront = (retailer.get("upfront_collection_percentage", 0) or 0) == 100 if retailer else False
    
    # Default date range: last 90 days
    if not end_date:
        end_date = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    if not start_date:
        start_date = (datetime.now(timezone.utc) - timedelta(days=90)).strftime('%Y-%m-%d')
    
    entries = []
    
    # 1. Get Invoices (DEBIT entries - amount retailer owes)
    invoices = await db.retailer_invoices.find({
        "retailer_id": retailer_id,
        "invoice_date": {"$gte": start_date, "$lte": end_date + "T23:59:59"}
    }, {"_id": 0}).to_list(1000)
    
    for inv in invoices:
        invoice_date = inv.get("invoice_date", "")[:10]
        
        # For 100% upfront retailers: Invoice amount should be based on GROSS value
        # (rejections don't reduce invoice, they create credit notes instead)
        # The stored net_payable might be incorrect for older invoices, so recalculate
        if is_100_percent_upfront:
            gross_value = inv.get("gross_value", 0) or 0
            commission_pct = inv.get("commission_percentage", 0) or 0
            # Invoice amount = gross value - commission (NO rejection deduction)
            amount = gross_value * (1 - commission_pct / 100)
        else:
            # Regular retailers: Use net_payable (after rejections, before credit adjustments)
            amount = inv.get("net_payable", 0) or 0
        
        entries.append({
            "date": invoice_date,
            "type": "invoice",
            "reference": inv.get("invoice_number", ""),
            "description": f"Invoice {inv.get('invoice_number', '')}",
            "debit": round(amount, 2),
            "credit": 0,
            "id": inv.get("id"),
            "created_at": inv.get("created_at", invoice_date)
        })
    
    # 2. Get Rejections WITHOUT credit notes (CREDIT entries - reduces retailer's debt)
    # These are rejections where auto_credit_note_id is null/empty
    rejections = await db.retailer_rejections.find({
        "retailer_id": retailer_id,
        "rejection_date": {"$gte": start_date, "$lte": end_date + "T23:59:59"},
        "$or": [
            {"auto_credit_note_id": {"$exists": False}},
            {"auto_credit_note_id": None},
            {"auto_credit_note_id": ""}
        ]
    }, {"_id": 0}).to_list(1000)
    
    for rej in rejections:
        rej_date = rej.get("rejection_date", "")[:10]
        amount = rej.get("total_value", 0) or 0
        if amount > 0:
            entries.append({
                "date": rej_date,
                "type": "rejection",
                "reference": rej.get("id", "")[:8],
                "description": f"Rejection (reduces payable)",
                "debit": 0,
                "credit": round(amount, 2),
                "id": rej.get("id"),
                "created_at": rej.get("created_at", rej_date)
            })
    
    # 3. Get Credit Notes (CREDIT entries)
    # Credit notes are shown as separate entries to reduce retailer's debt
    # For 100% upfront: Invoice shows full amount, credit notes reduce balance separately
    credit_notes = await db.retailer_credit_notes.find({
        "retailer_id": retailer_id,
        "created_at": {"$gte": start_date, "$lte": end_date + "T23:59:59"},
        "status": {"$nin": ["voided", "void"]}
    }, {"_id": 0}).to_list(1000)
    
    for cn in credit_notes:
        cn_date = cn.get("created_at", "")[:10]
        amount = cn.get("amount", 0) or 0
        
        if amount > 0:
            entries.append({
                "date": cn_date,
                "type": "credit_note",
                "reference": cn.get("credit_note_number", ""),
                "description": f"Credit Note {cn.get('credit_note_number', '')} - {cn.get('reason', '')}",
                "debit": 0,
                "credit": round(amount, 2),
                "id": cn.get("id"),
                "created_at": cn.get("created_at", cn_date)
            })
    
    # 4. Get Payments (CREDIT entries - money received from retailer)
    payments = await db.retailer_payments.find({
        "retailer_id": retailer_id,
        "payment_date": {"$gte": start_date, "$lte": end_date + "T23:59:59"}
    }, {"_id": 0}).to_list(1000)
    
    for pmt in payments:
        pmt_date = pmt.get("payment_date", "")[:10]
        amount = pmt.get("amount", 0) or 0
        entries.append({
            "date": pmt_date,
            "type": "payment",
            "reference": pmt.get("reference_number", "") or pmt.get("id", "")[:8],
            "description": f"Payment received ({pmt.get('payment_mode', 'cash')})",
            "debit": 0,
            "credit": round(amount, 2),
            "id": pmt.get("id"),
            "created_at": pmt.get("created_at", pmt_date)
        })
    
    # Sort by date and created_at
    entries.sort(key=lambda x: (x["date"], x.get("created_at", "")))
    
    # Calculate running balance (Debit - Credit = Amount retailer owes)
    running_balance = 0
    for entry in entries:
        running_balance += entry["debit"] - entry["credit"]
        entry["balance"] = round(running_balance, 2)
    
    # Calculate totals
    # For 100% upfront retailers: Invoice debit = gross value, so credit notes balance naturally
    total_debit = sum(e["debit"] for e in entries)
    total_credit = sum(e["credit"] for e in entries)
    closing_balance = total_debit - total_credit
    
    # Get retailer info
    retailer_name = retailer.get("company_name", retailer.get("name", "Unknown")) if retailer else "Unknown"
    
    return {
        "retailer_id": retailer_id,
        "retailer_name": retailer_name,
        "start_date": start_date,
        "end_date": end_date,
        "entries": entries,
        "summary": {
            "total_debit": round(total_debit, 2),
            "total_credit": round(total_credit, 2),
            "closing_balance": round(closing_balance, 2),  # Positive = retailer owes, Negative = excess paid
            "entry_count": len(entries),
            "is_100_percent_upfront": is_100_percent_upfront
        }
    }

# ==================== DAILY MRP MANAGEMENT ====================
@router.get("/daily-mrp")
async def get_daily_mrp(
    date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """Get daily MRP entries for a specific date (auto-deduplicates on fetch)"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    query = {}
    if date:
        query["date"] = date
    else:
        # Default to today
        from datetime import date as date_type
        query["date"] = date_type.today().isoformat()
    
    entries = await db.daily_mrp.find(query, {"_id": 0}).to_list(1000)
    
    # Auto-deduplicate: keep only first occurrence of each product+variant
    seen = set()
    unique_entries = []
    duplicates_found = []
    
    for entry in entries:
        key = (entry.get("product_id"), entry.get("variant_id"))
        if key not in seen:
            seen.add(key)
            unique_entries.append(entry)
        else:
            duplicates_found.append(entry.get("id"))
    
    # Auto-cleanup duplicates in background (delete them from DB)
    if duplicates_found:
        for dup_id in duplicates_found:
            await db.daily_mrp.delete_one({"id": dup_id})
    
    return unique_entries

@router.post("/daily-mrp")
async def save_daily_mrp(
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """Save/update daily MRP entries with Blinkit prices for historical tracking"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    date = input.get("date")
    items = input.get("items", [])
    
    if not date:
        raise HTTPException(status_code=400, detail="Date is required")
    
    # Delete existing entries for this date and save new ones
    await db.daily_mrp.delete_many({"date": date})
    
    if items:
        for item in items:
            item["date"] = date
            item["id"] = str(uuid.uuid4())
            item["updated_by"] = current_user["user_id"]
            item["updated_at"] = datetime.now(timezone.utc).isoformat()
            # Ensure blinkit_price is stored (default to 0 if not provided)
            if "blinkit_price" not in item:
                item["blinkit_price"] = 0
            await db.daily_mrp.insert_one(item)
    
    return {"message": f"Saved {len(items)} MRP entries for {date}"}

@router.post("/daily-mrp/entry")
async def add_mrp_entry(
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """Add a single MRP entry with Blinkit price. Prevents duplicates by date+product+variant."""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    date = input.get("date")
    product_id = input.get("product_id")
    variant_id = input.get("variant_id")
    
    # Check for existing entry with same date + product + variant
    existing = await db.daily_mrp.find_one({
        "date": date,
        "product_id": product_id,
        "variant_id": variant_id
    }, {"_id": 0})
    
    if existing:
        raise HTTPException(
            status_code=400, 
            detail=f"Entry already exists for {input.get('product_name')} ({input.get('variant_name')}) on {date}"
        )
    
    entry = {
        "id": str(uuid.uuid4()),
        "date": date,
        "product_id": product_id,
        "product_name": input.get("product_name"),
        "category": input.get("category"),
        "variant_id": variant_id,
        "variant_name": input.get("variant_name"),
        "mrp": input.get("mrp", 0),
        "blinkit_price": input.get("blinkit_price", 0),
        "updated_by": current_user["user_id"],
        "updated_at": datetime.now(timezone.utc).isoformat()
    }
    
    await db.daily_mrp.insert_one(entry)
    entry.pop("_id", None)
    return entry

@router.put("/daily-mrp/{entry_id}")
async def update_mrp_entry(
    entry_id: str,
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """Update a single MRP entry with Blinkit price"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    update_data = {
        "variant_id": input.get("variant_id"),
        "variant_name": input.get("variant_name"),
        "mrp": input.get("mrp", 0),
        "blinkit_price": input.get("blinkit_price", 0),
        "updated_by": current_user["user_id"],
        "updated_at": datetime.now(timezone.utc).isoformat()
    }
    
    result = await db.daily_mrp.update_one(
        {"id": entry_id},
        {"$set": update_data}
    )
    
    if result.modified_count == 0:
        raise HTTPException(status_code=404, detail="Entry not found")
    
    return {"message": "MRP entry updated"}

@router.delete("/daily-mrp/{entry_id}")
async def delete_mrp_entry(
    entry_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Delete a single MRP entry"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    result = await db.daily_mrp.delete_one({"id": entry_id})
    
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Entry not found")
    
    return {"message": "MRP entry deleted"}


@router.post("/daily-mrp/cleanup-duplicates")
async def cleanup_mrp_duplicates(
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """Remove duplicate MRP entries for a date, keeping only the first occurrence"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    date = input.get("date")
    if not date:
        raise HTTPException(status_code=400, detail="Date is required")
    
    # Get all entries for this date
    entries = await db.daily_mrp.find({"date": date}, {"_id": 0}).to_list(1000)
    
    # Find duplicates
    seen = {}  # (product_id, variant_id) -> first entry id
    duplicates_to_delete = []
    
    for entry in entries:
        key = (entry.get("product_id"), entry.get("variant_id"))
        if key in seen:
            # This is a duplicate, mark for deletion
            duplicates_to_delete.append(entry.get("id"))
        else:
            seen[key] = entry.get("id")
    
    # Delete duplicates
    deleted_count = 0
    for entry_id in duplicates_to_delete:
        result = await db.daily_mrp.delete_one({"id": entry_id})
        deleted_count += result.deleted_count
    
    return {
        "message": f"Removed {deleted_count} duplicate entries for {date}",
        "duplicates_removed": deleted_count
    }


@router.get("/daily-mrp/last-variants")
async def get_last_sold_variants(
    current_user: dict = Depends(get_current_user)
):
    """Get last sold variant for each product from recent dispatches"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Get recent dispatches (last 30 days)
    from datetime import timedelta
    thirty_days_ago = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    
    dispatches = await db.retailer_dispatches.find(
        {"dispatch_date": {"$gte": thirty_days_ago}},
        {"_id": 0, "items": 1, "dispatch_date": 1}
    ).sort("dispatch_date", -1).to_list(500)
    
    # Build a map of product_id -> last variant
    last_variants = {}
    for dispatch in dispatches:
        for item in dispatch.get("items", []):
            product_id = item.get("product_id")
            if product_id and product_id not in last_variants:
                last_variants[product_id] = {
                    "variant_id": item.get("variant_id"),
                    "variant_name": item.get("variant_name") or item.get("packaging_name")
                }
    
    return last_variants


@router.get("/daily-mrp/latest")
async def get_latest_daily_mrp(
    before_date: str,
    lookback_days: int = 60,
    current_user: dict = Depends(get_current_user)
):
    """
    Return the most recent MRP entry for each (product_id, variant_id) from
    ANY date strictly BEFORE `before_date`, looking back up to
    `lookback_days`. Used by the DPR "Stickers & MRP" flow so a fresh day
    can pre-fill from yesterday (or day-before-yesterday, or earlier)
    instead of defaulting to zero when yesterday has no data.

    Response:
      {
        "<product_id>_<variant_id>": {
          "mrp": <float>, "blinkit_price": <float>,
          "source_date": "yyyy-mm-dd",
          "product_name": <str>, "variant_name": <str>, "category": <str>
        },
        ...
      }
    """
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    from datetime import timedelta
    try:
        anchor = datetime.strptime(before_date, "%Y-%m-%d")
    except Exception:
        raise HTTPException(status_code=400, detail="before_date must be yyyy-mm-dd")
    from_date = (anchor - timedelta(days=max(1, lookback_days))).strftime("%Y-%m-%d")

    # Descending sort by date, then group-first pattern via aggregation.
    pipeline = [
        {"$match": {
            "date": {"$gte": from_date, "$lt": before_date},
            "mrp": {"$gt": 0},   # only entries with a real MRP
        }},
        {"$sort": {"date": -1}},
        {"$group": {
            "_id": {
                "product_id": "$product_id",
                "variant_id": {"$ifNull": ["$variant_id", ""]},
            },
            "mrp": {"$first": "$mrp"},
            "blinkit_price": {"$first": "$blinkit_price"},
            "product_name": {"$first": "$product_name"},
            "variant_name": {"$first": "$variant_name"},
            "category": {"$first": "$category"},
            "source_date": {"$first": "$date"},
        }},
    ]

    rows = await db.daily_mrp.aggregate(pipeline).to_list(5000)
    out = {}
    for r in rows:
        key = f"{r['_id']['product_id']}_{r['_id']['variant_id']}"
        out[key] = {
            "mrp": float(r.get("mrp") or 0),
            "blinkit_price": float(r.get("blinkit_price") or 0),
            "product_name": r.get("product_name") or "",
            "variant_name": r.get("variant_name") or "",
            "category": r.get("category") or "",
            "source_date": r.get("source_date") or "",
        }
    return out


@router.get("/daily-mrp/for-dispatch")
async def get_mrp_for_dispatch(
    date: str,
    current_user: dict = Depends(get_current_user)
):
    """Get MRP entries for a dispatch date, keyed by product_id+variant_id"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Get MRP entries for the given date
    mrp_entries = await db.daily_mrp.find(
        {"date": date},
        {"_id": 0}
    ).to_list(1000)
    
    # Create a map keyed by product_id+variant_id for quick lookup
    mrp_map = {}
    for entry in mrp_entries:
        key = f"{entry.get('product_id')}_{entry.get('variant_id')}"
        mrp_map[key] = entry.get('mrp', 0)
    
    return mrp_map


# ==================== BLINKIT PRICE SCRAPER ====================

@router.get("/blinkit-prices")
async def get_blinkit_prices(
    date: str = None,
    pincode: str = None,
    current_user: dict = Depends(get_current_user)
):
    """Get scraped Blinkit prices for a date"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    if not date:
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    
    query = {"date": date}
    if pincode:
        query["pincode"] = pincode
    
    prices = await db.blinkit_prices.find(query, {"_id": 0}).to_list(1000)
    return prices


@router.get("/blinkit-prices/latest")
async def get_latest_blinkit_prices(
    pincode: str = "411045",
    current_user: dict = Depends(get_current_user)
):
    """Get the most recent Blinkit prices for each product"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Get the latest prices using aggregation
    pipeline = [
        {"$match": {"pincode": pincode}},
        {"$sort": {"scraped_at": -1}},
        {"$group": {
            "_id": "$product_id",
            "product_id": {"$first": "$product_id"},
            "product_name": {"$first": "$product_name"},
            "blinkit_name": {"$first": "$blinkit_name"},
            "blinkit_price": {"$first": "$blinkit_price"},
            "quantity": {"$first": "$quantity"},
            "pincode": {"$first": "$pincode"},
            "date": {"$first": "$date"},
            "scraped_at": {"$first": "$scraped_at"}
        }},
        {"$project": {"_id": 0}}
    ]
    
    prices = await db.blinkit_prices.aggregate(pipeline).to_list(1000)
    
    # Convert to dict keyed by product_id for easy lookup
    price_map = {p["product_id"]: p for p in prices}
    return price_map


@router.post("/blinkit-prices/scrape")
async def trigger_blinkit_scrape(
    pincode: str = "411045",
    background_tasks: BackgroundTasks = None,
    current_user: dict = Depends(get_current_user)
):
    """Trigger a manual Blinkit price scrape"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can trigger scrape")
    
    # Get all active products
    products = await db.products.find(
        {"is_active": {"$ne": False}},
        {"_id": 0, "id": 1, "name": 1, "category": 1}
    ).to_list(500)
    
    if not products:
        raise HTTPException(status_code=400, detail="No products found")
    
    # Start scraping in background
    if background_tasks:
        background_tasks.add_task(run_blinkit_scrape, pincode, products)
        return {"message": f"Scrape started for {len(products)} products with pincode {pincode}", "status": "started"}
    else:
        # Run synchronously if no background tasks available
        result = await run_blinkit_scrape_async(pincode, products)
        return result


async def run_blinkit_scrape_async(pincode: str, products: list):
    """Run Blinkit scrape asynchronously"""
    from blinkit_scraper import scrape_blinkit_prices
    
    product_names = [p["name"] for p in products]
    product_map = {p["name"]: p for p in products}
    
    try:
        results = await scrape_blinkit_prices(pincode, product_names)
        
        return {
            "results": results,
            "product_map": product_map,
            "pincode": pincode,
            "total_products": len(products)
        }
        
    except Exception as e:
        logger.error(f"Blinkit scrape failed: {e}")
        return {"error": str(e)}


def run_blinkit_scrape(pincode: str, products: list):
    """Wrapper to run async scrape in background task and save results"""
    # import asyncio  # already imported at top
    from motor.motor_asyncio import AsyncIOMotorClient
    
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    
    try:
        # Run the scraper
        scrape_result = loop.run_until_complete(run_blinkit_scrape_async(pincode, products))
        
        if "error" in scrape_result:
            logger.error(f"Blinkit scrape error: {scrape_result['error']}")
            return
        
        results = scrape_result.get("results", {})
        product_map = scrape_result.get("product_map", {})
        
        if not results:
            logger.warning("No Blinkit prices found")
            return
        
        # Save results to database synchronously
        async def save_results():
            # Create a new MongoDB connection for this loop
            mongo_url = os.environ.get('MONGO_URL', 'mongodb://localhost:27017')
            db_name = os.environ.get('DB_NAME', 'freshflow_db')
            client = AsyncIOMotorClient(mongo_url)
            local_db = client[db_name]
            
            date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            scraped_at = datetime.now(timezone.utc).isoformat()
            saved_count = 0
            
            for product_name, data in results.items():
                if product_name in product_map:
                    product = product_map[product_name]
                    
                    price_doc = {
                        "id": str(uuid.uuid4()),
                        "product_id": product["id"],
                        "product_name": product_name,
                        "category": product.get("category"),
                        "blinkit_name": data.get("blinkit_name"),
                        "blinkit_price": data.get("price"),
                        "quantity": data.get("quantity"),
                        "pincode": pincode,
                        "date": date_str,
                        "scraped_at": scraped_at
                    }
                    
                    await local_db.blinkit_prices.update_one(
                        {"product_id": product["id"], "date": date_str, "pincode": pincode},
                        {"$set": price_doc},
                        upsert=True
                    )
                    saved_count += 1
            
            client.close()
            return saved_count
        
        saved = loop.run_until_complete(save_results())
        logger.info(f"Blinkit scrape completed: {len(results)} prices found, {saved} saved")
        
    except Exception as e:
        logger.error(f"Blinkit background scrape failed: {e}")
    finally:
        loop.close()


@router.get("/blinkit-prices/mapping")
async def get_product_mapping(
    current_user: dict = Depends(get_current_user)
):
    """Get product name mappings for Blinkit search"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    mappings = await db.blinkit_product_mapping.find({}, {"_id": 0}).to_list(500)
    return mappings


@router.put("/blinkit-prices/mapping/{product_id}")
async def update_product_mapping(
    product_id: str,
    mapping: dict,
    current_user: dict = Depends(get_current_user)
):
    """Update Blinkit search term mapping for a product"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can update mappings")
    
    update_data = {
        "product_id": product_id,
        "blinkit_search_term": mapping.get("blinkit_search_term"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "updated_by": current_user["id"]
    }
    
    await db.blinkit_product_mapping.update_one(
        {"product_id": product_id},
        {"$set": update_data},
        upsert=True
    )
    
    return {"message": "Mapping updated", "product_id": product_id}


@router.post("/blinkit-prices/manual")
async def save_manual_blinkit_price(
    data: dict,
    current_user: dict = Depends(get_current_user)
):
    """Save manually entered Blinkit price"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    price_doc = {
        "id": str(uuid.uuid4()),
        "product_id": data.get("product_id"),
        "product_name": data.get("product_name"),
        "category": data.get("category"),
        "blinkit_name": f"{data.get('product_name')} (Manual)",
        "blinkit_price": float(data.get("blinkit_price", 0)),
        "quantity": None,
        "pincode": data.get("pincode", "411045"),
        "date": data.get("date", datetime.now(timezone.utc).strftime("%Y-%m-%d")),
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "manual_entry": True
    }
    
    await db.blinkit_prices.update_one(
        {"product_id": data.get("product_id"), "date": price_doc["date"], "pincode": price_doc["pincode"]},
        {"$set": price_doc},
        upsert=True
    )
    
    return {"message": "Blinkit price saved", "product_id": data.get("product_id")}


def run_blinkit_scrape_scheduled():
    """Scheduled job to scrape Blinkit prices daily at 6 AM IST"""
    # import asyncio  # already imported at top
    
    async def _run_scheduled_scrape():
        try:
            # Get all active retailers with pincodes
            retailers = await db.retailers.find(
                {"is_active": {"$ne": False}},
                {"_id": 0, "id": 1, "pincode": 1, "name": 1}
            ).to_list(100)
            
            # Get unique pincodes
            pincodes = list(set([r.get("pincode", "411045") for r in retailers if r.get("pincode")]))
            if not pincodes:
                pincodes = ["411045"]  # Default pincode
            
            # Get all active products
            products = await db.products.find(
                {"is_active": {"$ne": False}},
                {"_id": 0, "id": 1, "name": 1, "category": 1}
            ).to_list(500)
            
            if not products:
                logger.warning("No products found for Blinkit scrape")
                return
            
            logger.info(f"Starting scheduled Blinkit scrape for {len(products)} products across {len(pincodes)} pincodes")
            
            # Scrape for each pincode (limit to first 3 to avoid overload)
            for pincode in pincodes[:3]:
                try:
                    result = await run_blinkit_scrape_async(pincode, products)
                    logger.info(f"Blinkit scrape for pincode {pincode}: {result}")
                except Exception as e:
                    logger.error(f"Blinkit scrape failed for pincode {pincode}: {e}")
                    
        except Exception as e:
            logger.error(f"Scheduled Blinkit scrape failed: {e}")
    
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_run_scheduled_scrape())
    except Exception as e:
        logger.error(f"Blinkit scheduled job error: {e}")
    finally:
        loop.close()


# Get uninvoiced dispatches for a retailer (for creating invoices)
# Now returns items that haven't been invoiced yet (item-level filtering)
@router.get("/retailer-dispatches/uninvoiced")
async def get_uninvoiced_dispatches(
    retailer_id: str,
    current_user: dict = Depends(get_current_user)
):
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin/staff can view uninvoiced dispatches")
    
    # Get all dispatches for this retailer
    dispatches = await db.retailer_dispatches.find({
        "retailer_id": retailer_id
    }, {"_id": 0}).sort("dispatch_date", -1).to_list(500)
    
    # Get all invoices for this retailer to find which items are already invoiced
    invoices = await db.retailer_invoices.find({
        "retailer_id": retailer_id
    }, {"_id": 0, "items": 1}).to_list(500)
    
    # Build a set of already invoiced items (dispatch_id + product_id combo)
    # Use multiple key formats for robust matching
    invoiced_item_keys = set()
    for invoice in invoices:
        for item in invoice.get("items", []):
            dispatch_id = item.get("dispatch_id", "")
            product_id = item.get("product_id", "")
            variant_name = item.get("variant_name", "") or ""
            variant_id = item.get("variant_id", "") or ""
            if dispatch_id and product_id:
                # Add multiple key formats for matching
                # Key 1: dispatch_id + product_id + variant_name
                invoiced_item_keys.add(f"{dispatch_id}_{product_id}_{variant_name}")
                # Key 2: dispatch_id + product_id + variant_id (in case variant_name stores variant_id)
                if variant_id:
                    invoiced_item_keys.add(f"{dispatch_id}_{product_id}_{variant_id}")
                # Key 3: dispatch_id + product_id only (most robust)
                invoiced_item_keys.add(f"{dispatch_id}_{product_id}")
    
    # Filter dispatches to only include uninvoiced items
    result = []
    for dispatch in dispatches:
        uninvoiced_items = []
        for item in dispatch.get("items", []):
            product_id = item.get("product_id", "")
            variant_name = item.get("variant_name", "") or ""
            variant_id = item.get("variant_id", "") or ""
            
            # Check all possible key formats
            key1 = f"{dispatch['id']}_{product_id}_{variant_name}"
            key2 = f"{dispatch['id']}_{product_id}_{variant_id}" if variant_id else None
            key3 = f"{dispatch['id']}_{product_id}"
            
            # Item is uninvoiced if none of the keys match
            # Use the most specific match available: try variant-level first, then product-level
            is_invoiced = (
                key1 in invoiced_item_keys or 
                (key2 and key2 in invoiced_item_keys) or
                key3 in invoiced_item_keys
            )
            
            if not is_invoiced:
                uninvoiced_items.append(item)
        
        # Only include dispatch if it has uninvoiced items
        if uninvoiced_items:
            dispatch_copy = dict(dispatch)
            dispatch_copy["items"] = uninvoiced_items
            result.append(dispatch_copy)
    
    return result


# ============================================================================
# ADMIN REPORT (user ask, Dec 2026)
# ============================================================================
# Lists every retailer dispatch whose invoice link is currently missing, so
# admins can see what's being excluded from P&L / revenue because of a
# deleted invoice. Supports CSV download for the same shape.
#   columns: retailer, dispatch_date, mrp, net, deleted_invoice_number
#            (if any), excluded (Yes/No)
# ============================================================================


async def _build_unlinked_dispatches_report(start_date: str = None, end_date: str = None):
    """Return the list of rows used by both the JSON and CSV endpoints."""
    query: dict = {"$or": [
        {"invoice_id": None},
        {"invoice_id": ""},
        {"invoice_id": {"$exists": False}},
    ]}
    if start_date or end_date:
        dq: dict = {}
        if start_date:
            dq["$gte"] = start_date
        if end_date:
            dq["$lte"] = end_date + "T23:59:59"
        query["dispatch_date"] = dq

    dispatches = await db.retailer_dispatches.find(
        query,
        {
            "_id": 0, "id": 1, "retailer_id": 1, "retailer_name": 1,
            "dispatch_date": 1, "total_mrp_value": 1, "net_payable": 1,
            "invoice_deleted": 1, "invoice_deleted_from_invoice_number": 1,
            "invoice_deleted_at": 1,
        },
    ).sort("dispatch_date", -1).to_list(50000)

    # Legacy deletes: audit rows may reference dispatches that lost their
    # invoice link but don't yet carry `invoice_deleted: true`.
    audit_map: dict = {}  # dispatch_id -> invoice_number
    async for row in db.deleted_invoices_audit.find(
        {}, {"_id": 0, "dispatch_ids": 1, "deleted_invoice_number": 1, "deleted_at": 1},
    ):
        inv_num = row.get("deleted_invoice_number") or ""
        for did in (row.get("dispatch_ids") or []):
            audit_map.setdefault(did, inv_num)

    out = []
    for d in dispatches:
        did = d.get("id")
        is_flagged = d.get("invoice_deleted") is True
        deleted_invoice_number = (
            d.get("invoice_deleted_from_invoice_number")
            or audit_map.get(did, "")
        )
        # A dispatch is "excluded" from P&L if the flag is set OR the id
        # appears in deleted_invoices_audit (legacy path).
        is_excluded = bool(is_flagged or (did in audit_map))
        out.append({
            "dispatch_id": did,
            "retailer_id": d.get("retailer_id"),
            "retailer": d.get("retailer_name") or "",
            "dispatch_date": (d.get("dispatch_date") or "")[:10],
            "mrp": round(float(d.get("total_mrp_value") or 0), 2),
            "net": round(float(d.get("net_payable") or 0), 2),
            "deleted_invoice_number": deleted_invoice_number,
            "excluded": is_excluded,
        })
    return out


@router.get("/retailer-dispatches/no-invoice-report")
async def get_no_invoice_dispatches_report(
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user),
):
    """Admin-only read-only report: every dispatch that currently has no
    invoice linked, with the deleted invoice number if there is one and
    whether the row is excluded from P&L / revenue.
    """
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Only admins can view this report")
    rows = await _build_unlinked_dispatches_report(start_date, end_date)
    total_mrp = round(sum(r["mrp"] for r in rows), 2)
    total_net = round(sum(r["net"] for r in rows), 2)
    excluded_count = sum(1 for r in rows if r["excluded"])
    return {
        "count": len(rows),
        "excluded_count": excluded_count,
        "total_mrp": total_mrp,
        "total_net": total_net,
        "rows": rows,
    }


@router.get("/retailer-dispatches/no-invoice-report.csv")
async def download_no_invoice_dispatches_csv(
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user),
):
    """CSV download of the same report."""
    from io import StringIO

    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Only admins can download this report")

    rows = await _build_unlinked_dispatches_report(start_date, end_date)
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Retailer", "Dispatch Date", "MRP", "Net",
        "Deleted Invoice Number", "Excluded from P&L",
    ])
    for r in rows:
        writer.writerow([
            r["retailer"],
            r["dispatch_date"],
            f"{r['mrp']:.2f}",
            f"{r['net']:.2f}",
            r["deleted_invoice_number"],
            "Yes" if r["excluded"] else "No",
        ])
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    filename = f"dispatches_without_invoice_{today}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ------------ RETAILER DASHBOARD ------------
@router.get("/retailer-dashboard")
async def get_retailer_dashboard(
    retailer_id: str = None,
    from_date: str = None,
    to_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    # Determine which retailer's data to show
    if current_user["role"] == "retailer":
        target_retailer_id = current_user["user_id"]
    elif retailer_id:
        target_retailer_id = retailer_id
    else:
        raise HTTPException(status_code=400, detail="Retailer ID required")
    
    # Get retailer info
    retailer = await db.users.find_one({"id": target_retailer_id}, {"_id": 0, "password": 0})
    if not retailer:
        raise HTTPException(status_code=404, detail="Retailer not found")
    
    # Build date filter for queries
    dispatch_date_filter = {"retailer_id": target_retailer_id}
    rejection_date_filter = {"retailer_id": target_retailer_id}
    payment_date_filter = {"retailer_id": target_retailer_id}
    
    if from_date:
        dispatch_date_filter["dispatch_date"] = {"$gte": from_date}
        rejection_date_filter["rejection_date"] = {"$gte": from_date}
        payment_date_filter["payment_date"] = {"$gte": from_date}
    
    if to_date:
        if "dispatch_date" in dispatch_date_filter:
            dispatch_date_filter["dispatch_date"]["$lte"] = to_date
        else:
            dispatch_date_filter["dispatch_date"] = {"$lte": to_date}
        
        if "rejection_date" in rejection_date_filter:
            rejection_date_filter["rejection_date"]["$lte"] = to_date
        else:
            rejection_date_filter["rejection_date"] = {"$lte": to_date}
        
        if "payment_date" in payment_date_filter:
            payment_date_filter["payment_date"]["$lte"] = to_date
        else:
            payment_date_filter["payment_date"] = {"$lte": to_date}
    
    # Get all dispatches for this retailer (filtered by date if provided)
    dispatches = await db.retailer_dispatches.find(
        dispatch_date_filter, 
        {"_id": 0}
    ).to_list(1000)
    
    # Get all rejections (filtered by date if provided)
    rejections = await db.retailer_rejections.find(
        rejection_date_filter,
        {"_id": 0}
    ).to_list(1000)
    
    # Get all payments (filtered by date if provided)
    payments = await db.retailer_payments.find(
        payment_date_filter,
        {"_id": 0}
    ).to_list(1000)
    
    # Get pending indents
    pending_indents = await db.retailer_indents.count_documents({
        "retailer_id": target_retailer_id,
        "status": {"$in": ["pending", "partial"]}
    })
    
    # Calculate totals
    total_mrp_value = sum(d.get("total_mrp_value", 0) for d in dispatches)
    total_net_payable = sum(d.get("net_payable", 0) for d in dispatches)
    total_rejection_value = sum(r.get("rejection_value", 0) for r in rejections)
    total_paid = sum(p.get("amount", 0) for p in payments)
    
    # Adjusted payable after rejections
    adjusted_payable = total_net_payable - total_rejection_value
    pending_amount = max(0, adjusted_payable - total_paid)
    
    # Total items received
    total_items_received = 0
    for d in dispatches:
        for item in d.get("items", []):
            total_items_received += item.get("supplied_qty", 0)
    
    # Total items rejected
    total_items_rejected = sum(r.get("quantity", 0) for r in rejections)
    
    return {
        "retailer": {
            "id": retailer.get("id"),
            "name": retailer.get("name"),
            "email": retailer.get("email"),
            "contact": retailer.get("contact"),
            "address": retailer.get("address"),
            "company_name": retailer.get("company_name"),
            "commission_percentage": retailer.get("commission_percentage", 0),
            "upfront_collection_percentage": retailer.get("upfront_collection_percentage", 50),
            "referral_code": retailer.get("referral_code")
        },
        "summary": {
            "total_mrp_value": round(total_mrp_value, 2),
            "total_net_payable": round(total_net_payable, 2),
            "total_rejection_value": round(total_rejection_value, 2),
            "adjusted_payable": round(adjusted_payable, 2),
            "total_paid": round(total_paid, 2),
            "pending_amount": round(pending_amount, 2),
            "total_items_received": total_items_received,
            "total_items_rejected": total_items_rejected,
            "pending_indents": pending_indents,
            "total_dispatches": len(dispatches),
            "total_payments": len(payments)
        }
    }

# ============================================================================
# ============================================================================
# SECTION: BACKUP & DATA MANAGEMENT ROUTES - MOVED TO routes/backup_data.py
# ============================================================================
# The following routes have been extracted to routes/backup_data.py:
# - POST /backup/trigger
# - GET /backup/download
# - GET /backup/status
# - POST /admin/reset-data
# - POST /sync-from-production
# - POST /admin/run-migration/fix-uuid-variants
# - POST /admin/run-migration/sync-product-translations
# Import: from routes import backup_data_router
# Include: app.include_router(backup_data_router, prefix="/api")
# ============================================================================

# ============================================================================
# SECTION: GMAIL INTEGRATION ROUTES - MOVED TO routes/gmail_integration.py
# ============================================================================
# The following routes have been extracted to routes/gmail_integration.py:
# - GET /gmail/auth-url
# - GET /gmail/callback
# - GET /gmail/status
# - DELETE /gmail/disconnect
# - POST /gmail/auto-sync
# Import: from routes import gmail_integration_router
# Include: app.include_router(gmail_integration_router, prefix="/api")
# ============================================================================



# ==================== AUTO INDENT GENERATION ====================

from forecasting.weight_utils import extract_weight_from_variant, normalize_weight_to_bucket


def merge_close_weight_variants(product_weight_totals: dict, max_gap_gm: int = 300) -> dict:
    """
    Post-process product_weight_totals to merge variants of the same product
    that have weights close together (within max_gap_gm).
    
    For example:
    - Broccoli 200g, 300g, 400g → Merge into one (all within 200g of each other)
    - Potato 500g, 1000g → Keep separate (500g gap is too large)
    - Fresh Mint 75g, 100g → Merge into one (25g gap)
    
    Args:
        product_weight_totals: Dict keyed by "product_id_weightg" with aggregation data
        max_gap_gm: Maximum gap between adjacent weights to consider them "close" (default 300g)
    
    Returns:
        Merged dict with combined entries
    """
    # from collections import defaultdict  # already imported at top
    
    # Group entries by product_id to merge weight variants of the SAME product
    product_entries = defaultdict(list)
    for key, data in product_weight_totals.items():
        product_id = data["product_id"]
        weight_bucket = data.get("weight_bucket", 0)
        product_entries[product_id].append({
            "key": key,
            "weight_bucket": weight_bucket,
            "data": data
        })
    
    merged_result = {}
    
    for product_id, entries in product_entries.items():
        if len(entries) == 1:
            # Only one entry, keep as-is
            merged_result[entries[0]["key"]] = entries[0]["data"]
            continue
        
        # Sort by weight bucket
        entries.sort(key=lambda x: x["weight_bucket"])
        
        # Find clusters of close weights
        clusters = []
        current_cluster = [entries[0]]
        
        for i in range(1, len(entries)):
            prev_weight = entries[i-1]["weight_bucket"]
            curr_weight = entries[i]["weight_bucket"]
            
            # If gap is small enough, add to current cluster
            if curr_weight - prev_weight <= max_gap_gm:
                current_cluster.append(entries[i])
            else:
                # Gap too large, start new cluster
                clusters.append(current_cluster)
                current_cluster = [entries[i]]
        
        # Don't forget the last cluster
        clusters.append(current_cluster)
        
        # Process each cluster
        for cluster in clusters:
            if len(cluster) == 1:
                # Single entry cluster, keep as-is
                merged_result[cluster[0]["key"]] = cluster[0]["data"]
            else:
                # Multiple entries in cluster - merge them
                # Find the middle weight variant
                weights = [e["weight_bucket"] for e in cluster]
                mid_weight = weights[len(weights) // 2]  # Use median weight
                
                # Find the entry closest to mid weight
                mid_entry = min(cluster, key=lambda x: abs(x["weight_bucket"] - mid_weight))
                
                # Combine all data
                combined_total_qty = sum(e["data"]["total_qty"] for e in cluster)
                combined_dates = set()
                for e in cluster:
                    combined_dates.update(e["data"]["dates"])
                
                # Find the latest variant across all entries
                latest_entry = max(cluster, key=lambda x: x["data"]["latest_invoice_date"])
                
                # Create merged entry using mid variant's key but latest variant name
                merged_key = mid_entry["key"]
                merged_data = mid_entry["data"].copy()
                merged_data["total_qty"] = combined_total_qty
                merged_data["dates"] = combined_dates
                merged_data["latest_variant_name"] = latest_entry["data"]["latest_variant_name"]
                merged_data["latest_variant_id"] = latest_entry["data"]["latest_variant_id"]
                merged_data["latest_invoice_date"] = latest_entry["data"]["latest_invoice_date"]
                
                merged_result[merged_key] = merged_data
    
    return merged_result


async def generate_auto_indents_for_tomorrow(buffer_pct: float = 30.0):
    """
    Auto-generate retailer indents for tomorrow using the v2 statistical
    forecasting engine (see /app/backend/forecasting).

    The nightly forecast pipeline (feature table + LightGBM / ETS / zone-prior)
    is expected to already populate vf_forecasts. This function iterates over
    all active retailers and creates indents from those forecasts.

    Rollback: set env var FORECAST_ENGINE=v1_weekday_avg to fall back to the
    legacy weekday-average logic (kept intact in forecasting/legacy_v1.py).

    Args:
        buffer_pct: retained for backwards-compatibility; the new engine has
                    its own AUTO_INDENT_BUFFER_PCT so this arg is ignored.
    """
    from forecasting import generate_auto_indent_for_retailer, run_daily_forecast_pipeline
    from forecasting.config import COLLECTION_FORECASTS

    logger.info("[AUTO_INDENT_BULK] Starting v2 statistical auto-indent generation for tomorrow...")

    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date()
    tomorrow_str = tomorrow.isoformat()

    # Ensure vf_forecasts is populated for tomorrow. If empty, run the pipeline first.
    forecast_count = await db[COLLECTION_FORECASTS].count_documents({"forecast_date": tomorrow_str})
    if forecast_count == 0:
        logger.info("[AUTO_INDENT_BULK] vf_forecasts empty for tomorrow. Running nightly pipeline first...")
        await run_daily_forecast_pipeline()
        forecast_count = await db[COLLECTION_FORECASTS].count_documents({"forecast_date": tomorrow_str})
        logger.info(f"[AUTO_INDENT_BULK] Forecast rows after pipeline: {forecast_count}")

    retailers = await db.users.find({"role": "retailer"}, {"_id": 0}).to_list(500)
    logger.info(f"[AUTO_INDENT_BULK] Found {len(retailers)} retailers to process.")

    auto_indents_created = 0
    skipped_existing = 0
    skipped_no_forecast = 0
    errors = 0

    for retailer in retailers:
        try:
            retailer_id = retailer.get("id")
            if not retailer_id:
                continue
            retailer_name = retailer.get("company_name") or retailer.get("name", "Unknown")

            # Skip if an auto-generated indent already exists for tomorrow
            existing = await db.retailer_indents.find_one({
                "retailer_id": retailer_id,
                "indent_date": tomorrow_str,
                "is_auto_generated": True,
            })
            if existing:
                skipped_existing += 1
                continue

            result = await generate_auto_indent_for_retailer(
                db=db, retailer=retailer, target_date=tomorrow,
            )
            if result.get("success"):
                auto_indents_created += 1
                logger.info(f"[AUTO_INDENT_BULK] Created for {retailer_name}: {result.get('products_count')} products")
            else:
                skipped_no_forecast += 1
                logger.info(f"[AUTO_INDENT_BULK] Skipped {retailer_name}: {result.get('message')}")
        except Exception as e:
            errors += 1
            logger.error(f"[AUTO_INDENT_BULK] Error for retailer {retailer.get('company_name')}: {e}")

    logger.info(
        f"[AUTO_INDENT_BULK] Completed. Created={auto_indents_created}, "
        f"SkippedExisting={skipped_existing}, SkippedNoForecast={skipped_no_forecast}, Errors={errors}"
    )
    return {
        "indents_created": auto_indents_created,
        "skipped_existing": skipped_existing,
        "skipped_no_forecast": skipped_no_forecast,
        "errors": errors,
        "target_date": tomorrow_str,
        "engine": "v2_statistical",
    }
def generate_auto_indents_wrapper():
    """Wrapper to run async auto-indent generation from scheduler"""
    # import asyncio  # already imported at top
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(generate_auto_indents_for_tomorrow())
    finally:
        loop.close()


@router.post("/admin/generate-auto-indents")
async def trigger_auto_indent_generation(current_user: dict = Depends(get_current_user)):
    """Manually trigger auto-indent generation for testing"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Only admin or staff can trigger auto-indent generation")
    
    result = await generate_auto_indents_for_tomorrow()
    return result


@router.post("/admin/generate-auto-indent")
async def generate_single_auto_indent(
    request: dict,
    current_user: dict = Depends(get_current_user)
):
    """
    Generate an auto-indent for a single retailer for a specific date.

    Basis:
        - "sales" (default): uses the v2 statistical forecast engine
          (see /app/backend/forecasting). To roll back, set env var
          FORECAST_ENGINE=v1_weekday_avg.
        - "plan": uses the retailer's subscribed retail plan minus closing inventory.
    """
    if current_user["role"] not in ["admin", "staff", "field_team"]:
        raise HTTPException(status_code=403, detail="Only admin, staff, or field team can generate auto indents")

    retailer_id = request.get("retailer_id")
    target_date_str = request.get("target_date")
    basis = request.get("basis", "sales")
    adjust_closing = bool(request.get("adjust_closing") or False)
    try:
        extra_buffer_pct = float(request.get("buffer_pct") or 0)
    except (TypeError, ValueError):
        extra_buffer_pct = 0.0

    if not retailer_id:
        raise HTTPException(status_code=400, detail="retailer_id is required")

    try:
        # Parse target date
        if target_date_str:
            target_date = datetime.strptime(target_date_str, "%Y-%m-%d").date()
        else:
            target_date = (datetime.now(timezone.utc) + timedelta(days=1)).date()

        # Field-team restriction: max 2 days out (only for sales basis)
        if current_user["role"] == "field_team" and basis == "sales":
            today_ref = datetime.now(timezone.utc).date()
            max_ft_date = today_ref + timedelta(days=2)
            if target_date > max_ft_date or target_date < today_ref:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Field-team auto-indent is restricted to today "
                        f"({today_ref}) up to {max_ft_date}. Requested: {target_date}."
                    ),
                )

        retailer = await db.users.find_one({"id": retailer_id, "role": "retailer"}, {"_id": 0})
        if not retailer:
            raise HTTPException(status_code=404, detail="Retailer not found")

        retailer_name = retailer.get("company_name") or retailer.get("name", "Unknown")

        # Guard: block re-generation if auto-generated indent already exists for this date
        existing_indent = await db.retailer_indents.find_one({
            "retailer_id": retailer_id,
            "indent_date": target_date.isoformat(),
            "is_auto_generated": True,
        })
        if existing_indent:
            return {
                "success": False,
                "message": f"An auto-generated indent already exists for {retailer_name} on {target_date.isoformat()}. Delete it first to regenerate.",
            }

        # Plan basis -> retailer's subscribed plan minus closing inventory
        if basis == "plan":
            return await generate_plan_based_indent(retailer, retailer_name, target_date, current_user)

        # Sales basis -> new statistical engine (or legacy if FORECAST_ENGINE=v1_weekday_avg)
        from forecasting import generate_auto_indent_for_retailer
        return await generate_auto_indent_for_retailer(
            db=db,
            retailer=retailer,
            target_date=target_date,
            extra_buffer_pct=extra_buffer_pct,
            adjust_closing=adjust_closing,
        )

    except HTTPException:
        raise
    except Exception as e:
        print(f"Error generating auto indent: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))



async def generate_plan_based_indent(retailer: dict, retailer_name: str, target_date, current_user: dict):
    """Generate indent based on retailer's subscribed plan minus closing inventory"""
    retailer_id = retailer.get("id")
    
    # Check if retailer has a subscribed plan
    subscribed_plan_id = retailer.get("subscribed_plan_id")
    if not subscribed_plan_id:
        return {
            "success": False,
            "message": f"{retailer_name} is not subscribed to any Retail Plan. Please assign a plan first."
        }
    
    # Get the subscribed plan
    plan = await db.retail_plans.find_one({"id": subscribed_plan_id}, {"_id": 0})
    if not plan:
        return {
            "success": False,
            "message": f"Subscribed plan not found. Please reassign a plan to {retailer_name}."
        }
    
    plan_products = plan.get("products", [])
    if not plan_products:
        return {
            "success": False,
            "message": f"Plan '{plan.get('name')}' has no products configured."
        }
    
    # Get yesterday's closing inventory
    yesterday = (target_date - timedelta(days=1)).isoformat()
    yesterday_date_only = yesterday[:10]  # YYYY-MM-DD format
    
    closing_records = await db.retailer_closing_inventory.find({
        "retailer_id": retailer_id,
        "closing_date": yesterday_date_only
    }, {"_id": 0}).to_list(500)
    
    if not closing_records:
        return {
            "success": False,
            "message": f"No closing inventory found for {retailer_name} on {yesterday_date_only}. Closing inventory is mandatory for Plan-based orders."
        }
    
    # TIMING-BASED ADJUSTMENT:
    # 1. Find the last closing record timestamp (when closing was recorded)
    # 2. Find the last dispatch timestamp for yesterday
    # 3. If closing_time < dispatch_time: Add dispatch items to closing (dispatch arrived after closing was recorded)
    # 4. If dispatch_time <= closing_time: Use closing as-is (closing already includes dispatch)
    
    # Find max closing timestamp
    closing_timestamps = [r.get("created_at", "") for r in closing_records if r.get("created_at")]
    last_closing_time = max(closing_timestamps) if closing_timestamps else ""
    
    # Get yesterday's dispatches for this retailer
    yesterday_dispatches = await db.retailer_dispatches.find({
        "retailer_id": retailer_id,
        "dispatch_date": {"$regex": f"^{yesterday_date_only}"}
    }, {"_id": 0}).to_list(100)
    
    # Find max dispatch timestamp (use created_at or updated_at, whichever is later)
    dispatch_timestamps = []
    for d in yesterday_dispatches:
        created = d.get("created_at", "")
        updated = d.get("updated_at", "")
        # Use the later of created_at or updated_at
        ts = max(created, updated) if updated else created
        if ts:
            dispatch_timestamps.append(ts)
    
    last_dispatch_time = max(dispatch_timestamps) if dispatch_timestamps else ""
    
    # Create a map of closing inventory by product_id + variant_id
    closing_map = {}
    for record in closing_records:
        product_id = record.get("product_id")
        variant_id = record.get("variant_id") or ""
        closing_qty = record.get("closing_qty", 0)
        key = f"{product_id}_{variant_id}"
        closing_map[key] = closing_qty
    
    # If closing was recorded BEFORE dispatch, we need to add dispatch items to get true ending inventory
    # This handles the case where retailer recorded closing, then received dispatch later same day
    dispatch_adjustment_applied = False
    dispatch_items_added = []
    if last_closing_time and last_dispatch_time and last_closing_time < last_dispatch_time:
        dispatch_adjustment_applied = True
        # Add dispatch items to closing to get true ending inventory
        for dispatch in yesterday_dispatches:
            for item in dispatch.get("items", []):
                product_id = item.get("product_id")
                variant_id = item.get("variant_id") or item.get("packaging_id") or ""
                supplied_qty = item.get("supplied_qty", 0) or 0
                product_name = item.get("product_name", "")
                
                # Try multiple key formats for matching
                key = f"{product_id}_{variant_id}"
                key_empty = f"{product_id}_"
                key_unit_piece = f"{product_id}_unit_piece"
                key_unit_packet = f"{product_id}_unit_packet"
                
                key_matched = None
                if key in closing_map:
                    key_matched = key
                elif key_empty in closing_map:
                    key_matched = key_empty
                elif key_unit_piece in closing_map:
                    key_matched = key_unit_piece
                elif key_unit_packet in closing_map:
                    key_matched = key_unit_packet
                
                if key_matched:
                    closing_map[key_matched] += supplied_qty
                    dispatch_items_added.append(f"{product_name}: +{supplied_qty}")
                else:
                    # New item not in closing - add it with both original and normalized keys
                    closing_map[key] = supplied_qty
                    # Also add to empty variant key for better matching
                    if key_empty not in closing_map:
                        closing_map[key_empty] = supplied_qty
                    dispatch_items_added.append(f"{product_name}: +{supplied_qty} (new)")
    
    # Fetch retailer catalogue to get purchase_unit info for each product
    catalogue_items = await db.retailer_catalogue.find({}, {"_id": 0}).to_list(500)
    catalogue_map = {}
    for cat in catalogue_items:
        catalogue_map[cat.get("product_id")] = {
            "purchase_unit": cat.get("purchase_unit", ""),
            "purchase_weight_variant": cat.get("purchase_weight_variant", "")
        }
    
    # Build packaging name map for resolving UUID variant names
    packaging_variants = await db.qc_packaging.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(200)
    packaging_name_map = {p.get("id"): p.get("name", "") for p in packaging_variants}
    
    # De-duplicate plan products using BOTH product_id AND product_name as composite key
    # This ensures distinct products with similar names (e.g., "Green Chilli" vs "Light Green Chilli")
    # are NOT merged even if they accidentally share the same product_id
    # If plan has exact same product_id + product_name twice, keep FIRST occurrence only
    deduplicated_plan = {}
    for plan_item in plan_products:
        product_id = plan_item.get("product_id")
        product_name = plan_item.get("product_name", "Unknown")
        variant_id = plan_item.get("variant_id") or ""
        variant_name = plan_item.get("variant_name") or ""
        plan_qty = plan_item.get("quantity", 0)
        
        # CRITICAL FIX: Use composite key of product_id + product_name to prevent merging
        # distinct products that may accidentally share the same product_id
        composite_key = f"{product_id}|{product_name.strip()}"
        
        if composite_key not in deduplicated_plan:
            deduplicated_plan[composite_key] = {
                "product_id": product_id,
                "product_name": product_name,
                "variant_id": variant_id,
                "variant_name": variant_name,
                "quantity": plan_qty
            }
        # Skip exact duplicates (same product_id AND product_name) - don't add/sum quantities
    
    # Calculate pending quantities from de-duplicated plan
    indent_items = []
    for composite_key, plan_item in deduplicated_plan.items():
        product_id = plan_item.get("product_id")  # Extract from plan_item since key is composite
        product_name = plan_item.get("product_name", "Unknown")
        variant_id = plan_item.get("variant_id") or ""
        variant_name = plan_item.get("variant_name") or ""
        plan_qty = plan_item.get("quantity", 0)
        
        # Check catalogue for this product - override variant for Piece/Packet products
        cat_info = catalogue_map.get(product_id, {})
        purchase_unit = cat_info.get("purchase_unit", "")
        purchase_variant = cat_info.get("purchase_weight_variant", "")
        
        if purchase_unit == "Piece":
            final_variant_id = "unit_piece"
            final_variant_name = "Pieces"
        elif purchase_unit == "Packet":
            final_variant_id = "unit_packet"
            # Use the purchase_weight_variant if available for better variant name
            final_variant_name = f"Packets ({purchase_variant})" if purchase_variant else "Packets"
        else:
            # Keep original variant but resolve UUID if needed
            final_variant_id = variant_id
            final_variant_name = variant_name
            # If variant_name looks like UUID, try to resolve it
            if final_variant_name and len(final_variant_name) == 36 and '-' in final_variant_name:
                resolved = packaging_name_map.get(final_variant_name, "")
                if resolved:
                    final_variant_name = resolved
        
        # Get closing inventory for this product - try multiple key formats
        # 1. Original variant_id
        # 2. Normalized variant_id (unit_piece/unit_packet)
        # 3. Empty variant
        # 4. Just product_id prefix match
        closing_qty = 0
        
        keys_to_try = [
            f"{product_id}_{variant_id}",
            f"{product_id}_{final_variant_id}",
            f"{product_id}_",
            f"{product_id}_unit_piece",
            f"{product_id}_unit_packet"
        ]
        
        for key in keys_to_try:
            if key in closing_map and closing_map[key] > 0:
                closing_qty = closing_map[key]
                break
        
        # Also check if any key starting with product_id has stock
        if closing_qty == 0:
            for k, v in closing_map.items():
                if k.startswith(f"{product_id}_") and v > 0:
                    closing_qty = v
                    break
        
        # Calculate pending qty (Plan qty - Closing qty)
        pending_qty = max(0, plan_qty - closing_qty)
        
        if pending_qty > 0:
            indent_items.append({
                "product_id": product_id,
                "product_name": product_name,
                "variant_id": final_variant_id,
                "variant_name": final_variant_name,
                "quantity": round(pending_qty),
                "plan_qty": plan_qty,
                "closing_qty": closing_qty,
                "status": "pending"
            })
    
    if not indent_items:
        return {
            "success": False,
            "message": "All products in plan are fully stocked (closing inventory >= plan qty). No indent needed."
        }
    
    # Sort by product name
    indent_items.sort(key=lambda x: x["product_name"])
    
    # Build remarks with timing info
    remarks_base = f"Plan-based indent from '{plan.get('name')}' (Closing date: {yesterday_date_only})"
    if dispatch_adjustment_applied:
        dispatch_summary = ", ".join(dispatch_items_added[:5])
        if len(dispatch_items_added) > 5:
            dispatch_summary += f"... +{len(dispatch_items_added) - 5} more"
        remarks_base += f" [Late dispatch adjustment: {dispatch_summary}]"
    
    # Create the indent
    new_indent = {
        "id": str(uuid.uuid4()),
        "retailer_id": retailer_id,
        "retailer_name": retailer_name,
        "indent_date": target_date.isoformat(),
        "items": indent_items,
        "total_qty": sum(item["quantity"] for item in indent_items),
        "status": "pending",
        "remarks": remarks_base,
        "is_auto_generated": True,
        "generation_basis": "plan",  # Plan based
        "plan_id": subscribed_plan_id,
        "plan_name": plan.get("name"),
        "closing_date_used": yesterday_date_only,
        "dispatch_adjustment_applied": dispatch_adjustment_applied,  # Track if dispatch was added to closing
        "last_closing_time": last_closing_time,
        "last_dispatch_time": last_dispatch_time,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat()
    }
    
    await db.retailer_indents.insert_one(new_indent)
    
    return {
        "success": True,
        "message": f"Plan-based indent created for {retailer_name} with {len(indent_items)} products",
        "retailer_name": retailer_name,
        "indent_id": new_indent["id"],
        "products_count": len(indent_items),
        "total_qty": new_indent["total_qty"],
        "plan_name": plan.get("name")
    }


@router.post("/admin/populate-hindi-names")
async def populate_hindi_product_names(current_user: dict = Depends(get_current_user)):
    """Populate Hindi names for all products in the database"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can populate Hindi names")
    
    try:
        products = await db.products.find({}).to_list(1000)
        updated_count = 0
        missing = []
        
        for product in products:
            name = product.get("name", "")
            product_id = product.get("id")
            
            if name in HINDI_PRODUCT_NAMES:
                hindi_name = HINDI_PRODUCT_NAMES[name]
                result = await db.products.update_one(
                    {"id": product_id},
                    {"$set": {"name_hi": hindi_name}}
                )
                if result.modified_count > 0:
                    updated_count += 1
            else:
                missing.append(name)
        
        return {
            "success": True,
            "updated_count": updated_count,
            "total_products": len(products),
            "missing_translations": missing[:10] if missing else [],
            "message": f"Updated {updated_count} products with Hindi names"
        }
    except Exception as e:
        print(f"Error populating Hindi names: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/admin/populate-marathi-names")
async def populate_marathi_product_names(current_user: dict = Depends(get_current_user)):
    """Populate Marathi names for all products in the database"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can populate Marathi names")
    
    try:
        products = await db.products.find({}).to_list(1000)
        updated_count = 0
        missing = []
        
        for product in products:
            name = product.get("name", "")
            product_id = product.get("id")
            
            if name in MARATHI_PRODUCT_NAMES:
                marathi_name = MARATHI_PRODUCT_NAMES[name]
                result = await db.products.update_one(
                    {"id": product_id},
                    {"$set": {"name_mr": marathi_name}}
                )
                if result.modified_count > 0:
                    updated_count += 1
            else:
                missing.append(name)
        
        return {
            "success": True,
            "updated_count": updated_count,
            "total_products": len(products),
            "missing_translations": missing[:10] if missing else [],
            "message": f"Updated {updated_count} products with Marathi names"
        }
    except Exception as e:
        print(f"Error populating Marathi names: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/admin/populate-all-translations")
async def populate_all_translations(current_user: dict = Depends(get_current_user)):
    """Populate both Hindi and Marathi names for all products in one call"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can populate translations")
    
    try:
        products = await db.products.find({}).to_list(1000)
        updated_hindi = 0
        updated_marathi = 0
        missing_hindi = []
        missing_marathi = []
        
        for product in products:
            name = product.get("name", "").strip()
            product_id = product.get("id")
            update_fields = {}
            
            # Check Hindi translation
            current_hi = product.get("name_hi", "") or ""
            if not current_hi:
                # Try exact match first, then try with/without trailing spaces
                hindi_name = HINDI_PRODUCT_NAMES.get(name) or HINDI_PRODUCT_NAMES.get(name + " ") or HINDI_PRODUCT_NAMES.get(name.rstrip())
                if hindi_name:
                    update_fields["name_hi"] = hindi_name
                else:
                    missing_hindi.append(name)
            
            # Check Marathi translation
            current_mr = product.get("name_mr", "") or ""
            if not current_mr:
                marathi_name = MARATHI_PRODUCT_NAMES.get(name) or MARATHI_PRODUCT_NAMES.get(name + " ") or MARATHI_PRODUCT_NAMES.get(name.rstrip())
                if marathi_name:
                    update_fields["name_mr"] = marathi_name
                else:
                    missing_marathi.append(name)
            
            # Update if we have any new translations
            if update_fields:
                result = await db.products.update_one(
                    {"id": product_id},
                    {"$set": update_fields}
                )
                if result.modified_count > 0:
                    if "name_hi" in update_fields:
                        updated_hindi += 1
                    if "name_mr" in update_fields:
                        updated_marathi += 1
        
        return {
            "success": True,
            "total_products": len(products),
            "updated_hindi": updated_hindi,
            "updated_marathi": updated_marathi,
            "missing_hindi": missing_hindi[:20] if missing_hindi else [],
            "missing_marathi": missing_marathi[:20] if missing_marathi else [],
            "message": f"Updated {updated_hindi} Hindi and {updated_marathi} Marathi translations"
        }
    except Exception as e:
        print(f"Error populating translations: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


# Hindi translation dictionary for common vegetables, fruits, and produce
HINDI_TRANSLATIONS = {
    # Leafy Vegetables
    "amaranthus green": "हरा चौलाई",
    "amaranthus red": "लाल चौलाई",
    "spinach": "पालक",
    "palak": "पालक",
    "fenugreek": "मेथी",
    "methi": "मेथी",
    "coriander": "धनिया",
    "mint": "पुदीना",
    "pudina": "पुदीना",
    "curry leaves": "कड़ी पत्ता",
    "lettuce": "सलाद पत्ता",
    "iceberg lettuce": "आइसबर्ग सलाद पत्ता",
    "cabbage": "पत्ता गोभी",
    "cauliflower": "फूल गोभी",
    
    # Root Vegetables
    "potato": "आलू",
    "onion": "प्याज",
    "garlic": "लहसुन",
    "ginger": "अदरक",
    "carrot": "गाजर",
    "radish": "मूली",
    "beetroot": "चुकंदर",
    "sweet potato": "शकरकंद",
    "turnip": "शलगम",
    "raw groundnut": "कच्ची मूंगफली",
    
    # Gourds
    "bottle gourd": "लौकी",
    "lauki": "लौकी",
    "bitter gourd": "करेला",
    "karela": "करेला",
    "ridge gourd": "तोरई",
    "tori": "तोरई",
    "sponge gourd": "नेनुआ",
    "snake gourd": "चिचिंडा",
    "ash gourd": "पेठा",
    "ivy gourd": "कुंदरू",
    "pointed gourd": "परवल",
    "parwal": "परवल",
    
    # Beans & Legumes
    "french beans": "फ्रेंच बीन्स",
    "cluster beans": "ग्वार फली",
    "broad beans": "सेम",
    "green peas": "हरी मटर",
    "chana": "चना",
    
    # Brinjal Family
    "brinjal": "बैंगन",
    "eggplant": "बैंगन",
    "brinjal bharta": "भरता बैंगन",
    "brinjal green": "हरा बैंगन",
    
    # Tomatoes & Peppers
    "tomato": "टमाटर",
    "cherry tomato": "चेरी टमाटर",
    "capsicum": "शिमला मिर्च",
    "green capsicum": "हरी शिमला मिर्च",
    "red capsicum": "लाल शिमला मिर्च",
    "yellow capsicum": "पीली शिमला मिर्च",
    "red yellow capsicum": "लाल पीली शिमला मिर्च",
    "green chilli": "हरी मिर्च",
    "red chilli": "लाल मिर्च",
    
    # Cucumbers
    "cucumber": "खीरा",
    "green cucumber": "हरा खीरा",
    "english cucumber": "अंग्रेजी खीरा",
    
    # Other Vegetables
    "drumstick": "सहजन",
    "moringa": "सहजन",
    "ladyfinger": "भिंडी",
    "okra": "भिंडी",
    "bhindi": "भिंडी",
    "pumpkin": "कद्दू",
    "zucchini": "जुकिनी",
    "green & yellow zucchini": "हरी और पीली जुकिनी",
    "broccoli": "ब्रोकली",
    "baby corn": "बेबी कॉर्न",
    "sweet corn": "स्वीट कॉर्न",
    "mushroom": "मशरूम",
    "green onion": "हरा प्याज",
    "spring onion": "स्प्रिंग प्याज",
    
    # Fruits
    "apple": "सेब",
    "apple - royal gala": "रॉयल गाला सेब",
    "banana": "केला",
    "elaichi banana": "इलायची केला",
    "mango": "आम",
    "mango - hapus": "हापुस आम",
    "mango - kesar": "केसर आम",
    "orange": "संतरा",
    "mini orange": "मिनी संतरा",
    "papaya": "पपीता",
    "guava": "अमरूद",
    "watermelon": "तरबूज",
    "muskmelon": "खरबूजा",
    "grapes": "अंगूर",
    "pomegranate": "अनार",
    "pineapple": "अनानास",
    "coconut": "नारियल",
    "lemon": "नींबू",
    "lime": "नींबू",
    "kiwi": "कीवी",
    "strawberry": "स्ट्रॉबेरी",
    "fig": "अंजीर",
    "custard apple": "सीताफल",
    "jackfruit": "कटहल",
    "chikoo": "चीकू",
    "sapota": "चीकू",
}

# Marathi translation dictionary
MARATHI_TRANSLATIONS = {
    # Leafy Vegetables
    "amaranthus green": "हिरवी माठ",
    "amaranthus red": "लाल माठ",
    "spinach": "पालक",
    "palak": "पालक",
    "fenugreek": "मेथी",
    "methi": "मेथी",
    "coriander": "कोथिंबीर",
    "mint": "पुदिना",
    "curry leaves": "कढीपत्ता",
    "lettuce": "सलाद पत्ता",
    "iceberg lettuce": "आइसबर्ग सलाद पत्ता",
    "cabbage": "कोबी",
    "cauliflower": "फुलकोबी",
    
    # Root Vegetables
    "potato": "बटाटा",
    "onion": "कांदा",
    "garlic": "लसूण",
    "ginger": "आले",
    "carrot": "गाजर",
    "radish": "मुळा",
    "beetroot": "बीट",
    "sweet potato": "रताळे",
    "turnip": "सलगम",
    "raw groundnut": "कच्चा शेंगदाणा",
    
    # Gourds
    "bottle gourd": "दुधी भोपळा",
    "lauki": "दुधी भोपळा",
    "bitter gourd": "कारले",
    "karela": "कारले",
    "ridge gourd": "दोडका",
    "tori": "दोडका",
    "sponge gourd": "घोसाळे",
    "snake gourd": "पडवळ",
    "ash gourd": "कोहळा",
    "ivy gourd": "तोंडली",
    "pointed gourd": "परवर",
    "parwal": "परवर",
    
    # Beans & Legumes
    "french beans": "फ्रेंच बीन्स",
    "cluster beans": "गवार",
    "broad beans": "पावटा",
    "green peas": "हिरवे वाटाणे",
    
    # Brinjal Family
    "brinjal": "वांगे",
    "eggplant": "वांगे",
    "brinjal bharta": "भरीत वांगे",
    "brinjal green": "हिरवे वांगे",
    
    # Tomatoes & Peppers
    "tomato": "टोमॅटो",
    "cherry tomato": "चेरी टोमॅटो",
    "capsicum": "ढोबळी मिरची",
    "green capsicum": "हिरवी ढोबळी मिरची",
    "red capsicum": "लाल ढोबळी मिरची",
    "yellow capsicum": "पिवळी ढोबळी मिरची",
    "red yellow capsicum": "लाल पिवळी ढोबळी मिरची",
    "green chilli": "हिरवी मिरची",
    
    # Cucumbers
    "cucumber": "काकडी",
    "green cucumber": "हिरवी काकडी",
    
    # Other Vegetables
    "drumstick": "शेवगा",
    "moringa": "शेवगा",
    "ladyfinger": "भेंडी",
    "okra": "भेंडी",
    "bhindi": "भेंडी",
    "pumpkin": "भोपळा",
    "zucchini": "झुकिनी",
    "green & yellow zucchini": "हिरवी आणि पिवळी झुकिनी",
    "broccoli": "ब्रोकोली",
    "baby corn": "बेबी कॉर्न",
    "sweet corn": "गोड मका",
    "mushroom": "अळंबी",
    
    # Fruits
    "apple": "सफरचंद",
    "apple - royal gala": "रॉयल गाला सफरचंद",
    "banana": "केळे",
    "elaichi banana": "वेलची केळे",
    "mango": "आंबा",
    "mango - hapus": "हापूस आंबा",
    "mango - kesar": "केशर आंबा",
    "orange": "संत्रे",
    "mini orange": "लहान संत्रे",
    "papaya": "पपई",
    "guava": "पेरू",
    "watermelon": "कलिंगड",
    "muskmelon": "खरबूज",
    "grapes": "द्राक्षे",
    "pomegranate": "डाळिंब",
    "pineapple": "अननस",
    "coconut": "नारळ",
    "lemon": "लिंबू",
    "kiwi": "किवी",
    "strawberry": "स्ट्रॉबेरी",
    "fig": "अंजीर",
    "custard apple": "सीताफळ",
    "jackfruit": "फणस",
    "chikoo": "चिक्कू",
    "sapota": "चिक्कू",
}


@router.post("/admin/auto-translate-products")
async def auto_translate_products(current_user: dict = Depends(get_current_user)):
    """
    Automatically translate product names to Hindi and Marathi using built-in dictionary.
    Updates both the products table and retailer_catalogue.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can auto-translate")
    
    try:
        # Get all products
        products = await db.products.find({}, {"_id": 0}).to_list(1000)
        
        updated_products = 0
        translations_applied = []
        
        for product in products:
            product_name = product.get("name", "").lower().strip()
            product_id = product.get("id")
            current_name_hi = product.get("name_hi")
            current_name_mr = product.get("name_mr")
            
            update_fields = {}
            
            # Check if Hindi translation is missing
            if not current_name_hi:
                # Try exact match first
                if product_name in HINDI_TRANSLATIONS:
                    update_fields["name_hi"] = HINDI_TRANSLATIONS[product_name]
                else:
                    # Try partial match
                    for key, value in HINDI_TRANSLATIONS.items():
                        if key in product_name or product_name in key:
                            update_fields["name_hi"] = value
                            break
            
            # Check if Marathi translation is missing
            if not current_name_mr:
                if product_name in MARATHI_TRANSLATIONS:
                    update_fields["name_mr"] = MARATHI_TRANSLATIONS[product_name]
                else:
                    for key, value in MARATHI_TRANSLATIONS.items():
                        if key in product_name or product_name in key:
                            update_fields["name_mr"] = value
                            break
            
            # Update product if translations found
            if update_fields:
                await db.products.update_one(
                    {"id": product_id},
                    {"$set": update_fields}
                )
                updated_products += 1
                translations_applied.append({
                    "product": product.get("name"),
                    "hindi": update_fields.get("name_hi"),
                    "marathi": update_fields.get("name_mr")
                })
        
        # Now sync to retailer_catalogue
        catalogue_items = await db.retailer_catalogue.find({}, {"_id": 0}).to_list(1000)
        updated_catalogue = 0
        
        # Re-fetch updated products
        products = await db.products.find({}, {"_id": 0, "id": 1, "name": 1, "name_hi": 1, "name_mr": 1}).to_list(1000)
        product_map = {p.get("id"): p for p in products}
        product_name_map = {p.get("name", "").lower().strip(): p for p in products}
        
        for item in catalogue_items:
            product_id = item.get("product_id")
            product_name = item.get("product_name", "").lower().strip()
            
            product = product_map.get(product_id) or product_name_map.get(product_name)
            
            if product:
                update_fields = {}
                if product.get("name_hi") and not item.get("product_name_hi"):
                    update_fields["product_name_hi"] = product["name_hi"]
                if product.get("name_mr") and not item.get("product_name_mr"):
                    update_fields["product_name_mr"] = product["name_mr"]
                
                if update_fields:
                    await db.retailer_catalogue.update_one(
                        {"product_id": item.get("product_id")},
                        {"$set": update_fields}
                    )
                    updated_catalogue += 1
        
        return {
            "success": True,
            "updated_products": updated_products,
            "updated_catalogue": updated_catalogue,
            "translations_applied": translations_applied[:30],  # Show first 30
            "message": f"Auto-translated {updated_products} products and synced {updated_catalogue} catalogue items"
        }
    except Exception as e:
        logger.error(f"Auto-translate error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
async def sync_catalogue_translations(current_user: dict = Depends(get_current_user)):
    """Sync Hindi and Marathi translations from products table to retailer_catalogue"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can sync translations")
    
    try:
        # Get all products with translations
        products = await db.products.find({}, {"_id": 0, "id": 1, "name": 1, "name_hi": 1, "name_mr": 1}).to_list(1000)
        product_map = {p.get("id"): p for p in products}
        product_name_map = {p.get("name", "").lower().strip(): p for p in products}
        
        # Get all catalogue items
        catalogue_items = await db.retailer_catalogue.find({}, {"_id": 0}).to_list(1000)
        
        updated_count = 0
        for item in catalogue_items:
            product_id = item.get("product_id")
            product_name = item.get("product_name", "")
            
            # Find matching product
            product = product_map.get(product_id) or product_name_map.get(product_name.lower().strip())
            
            if product:
                update_fields = {}
                
                # Update Hindi if missing or empty
                if product.get("name_hi") and not item.get("product_name_hi"):
                    update_fields["product_name_hi"] = product["name_hi"]
                
                # Update Marathi if missing or empty
                if product.get("name_mr") and not item.get("product_name_mr"):
                    update_fields["product_name_mr"] = product["name_mr"]
                
                # Also update translations object if it exists
                if update_fields:
                    translations = item.get("translations", {})
                    if product.get("name_hi"):
                        translations["hi"] = product["name_hi"]
                    if product.get("name_mr"):
                        translations["mr"] = product["name_mr"]
                    update_fields["translations"] = translations
                    
                    await db.retailer_catalogue.update_one(
                        {"product_id": product_id},
                        {"$set": update_fields}
                    )
                    updated_count += 1
                    print(f"Updated catalogue: {product_name} -> Hi: {update_fields.get('product_name_hi', 'N/A')}")
        
        return {
            "success": True,
            "total_catalogue_items": len(catalogue_items),
            "updated_count": updated_count,
            "message": f"Synced translations for {updated_count} catalogue items"
        }
    except Exception as e:
        print(f"Error syncing catalogue translations: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/admin/populate-referral-codes")
async def populate_retailer_referral_codes(current_user: dict = Depends(get_current_user)):
    """Populate referral codes for all retailers that don't have one"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can populate referral codes")
    
    try:
        # Find all retailers without referral codes
        retailers = await db.users.find({
            "role": "retailer",
            "$or": [
                {"referral_code": {"$exists": False}},
                {"referral_code": None},
                {"referral_code": ""}
            ]
        }).to_list(1000)
        
        updated_count = 0
        
        for retailer in retailers:
            # Generate unique 5-digit referral code
            referral_code = ''.join(random.choices(string.digits, k=5))
            
            # Make sure it's unique
            while await db.users.find_one({"referral_code": referral_code}):
                referral_code = ''.join(random.choices(string.digits, k=5))
            
            result = await db.users.update_one(
                {"id": retailer["id"]},
                {"$set": {"referral_code": referral_code}}
            )
            
            if result.modified_count > 0:
                updated_count += 1
        
        # Count total retailers
        total_retailers = await db.users.count_documents({"role": "retailer"})
        
        return {
            "success": True,
            "updated_count": updated_count,
            "total_retailers": total_retailers,
            "message": f"Generated referral codes for {updated_count} retailers"
        }
    except Exception as e:
        print(f"Error populating referral codes: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/admin/reset-all-referral-codes")
async def reset_all_retailer_referral_codes(current_user: dict = Depends(get_current_user)):
    """Reset ALL retailer referral codes to 5-digit format"""
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admin can reset referral codes")
    
    try:
        # Find ALL retailers
        retailers = await db.users.find({"role": "retailer"}).to_list(1000)
        
        updated_count = 0
        used_codes = set()
        
        for retailer in retailers:
            # Generate unique 5-digit referral code
            referral_code = ''.join(random.choices(string.digits, k=5))
            
            # Make sure it's unique (check both DB and already-assigned in this batch)
            while referral_code in used_codes or await db.users.find_one({"referral_code": referral_code, "id": {"$ne": retailer["id"]}}):
                referral_code = ''.join(random.choices(string.digits, k=5))
            
            used_codes.add(referral_code)
            
            result = await db.users.update_one(
                {"id": retailer["id"]},
                {"$set": {"referral_code": referral_code}}
            )
            
            if result.modified_count > 0:
                updated_count += 1
        
        return {
            "success": True,
            "updated_count": updated_count,
            "total_retailers": len(retailers),
            "message": f"Reset referral codes for {updated_count} retailers to 5-digit format"
        }
    except Exception as e:
        print(f"Error resetting referral codes: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/admin/run-migration/fix-uuid-variants")
async def run_uuid_variant_migration(current_user: dict = Depends(get_current_user)):
    """
    Admin endpoint to run the UUID variant fix migration.
    This fixes existing data where variant_name was stored as a UUID.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admins can run migrations")
    
    UUID_PATTERN = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I)
    
    results = {
        "plans_fixed": 0,
        "products_fixed": 0,
        "indents_fixed": 0,
        "indent_items_fixed": 0,
        "dispatches_fixed": 0,
        "dispatch_items_fixed": 0,
        "details": []
    }
    
    try:
        # Step 1: Build packaging lookup
        packagings = await db.qc_packaging.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(500)
        packaging_map = {p.get("id"): p.get("name", "") for p in packagings}
        results["details"].append(f"Loaded {len(packaging_map)} packaging variants")
        
        # Step 2: Fix retail_plans
        plans = await db.retail_plans.find({}, {"_id": 0}).to_list(500)
        for plan in plans:
            plan_updated = False
            products = plan.get("products", [])
            
            for product in products:
                variant_name = product.get("variant_name", "")
                variant_id = product.get("variant_id", "")
                
                if variant_name and UUID_PATTERN.match(str(variant_name)):
                    resolved = packaging_map.get(variant_name, "") or packaging_map.get(variant_id, "")
                    if resolved:
                        product["variant_name"] = resolved
                        plan_updated = True
                        results["products_fixed"] += 1
            
            if plan_updated:
                await db.retail_plans.update_one(
                    {"id": plan.get("id")},
                    {"$set": {"products": products}}
                )
                results["plans_fixed"] += 1
        
        # Step 3: Fix retailer_indents (auto-generated)
        indents = await db.retailer_indents.find({"is_auto_generated": True}, {"_id": 0}).to_list(10000)
        for indent in indents:
            indent_updated = False
            items = indent.get("items", [])
            
            for item in items:
                variant_name = item.get("variant_name", "")
                variant_id = item.get("variant_id", "")
                
                if variant_name and UUID_PATTERN.match(str(variant_name)):
                    resolved = packaging_map.get(variant_name, "") or packaging_map.get(variant_id, "")
                    if resolved:
                        item["variant_name"] = resolved
                        indent_updated = True
                        results["indent_items_fixed"] += 1
            
            if indent_updated:
                await db.retailer_indents.update_one(
                    {"id": indent.get("id")},
                    {"$set": {"items": items}}
                )
                results["indents_fixed"] += 1
        
        # Step 4: Fix retailer_dispatches
        dispatches = await db.retailer_dispatches.find({}, {"_id": 0}).to_list(10000)
        for dispatch in dispatches:
            dispatch_updated = False
            items = dispatch.get("items", [])
            
            for item in items:
                variant_name = item.get("variant_name", "")
                variant_id = item.get("variant_id", "")
                
                if variant_name and UUID_PATTERN.match(str(variant_name)):
                    resolved = packaging_map.get(variant_name, "") or packaging_map.get(variant_id, "")
                    if resolved:
                        item["variant_name"] = resolved
                        dispatch_updated = True
                        results["dispatch_items_fixed"] += 1
            
            if dispatch_updated:
                await db.retailer_dispatches.update_one(
                    {"id": dispatch.get("id")},
                    {"$set": {"items": items}}
                )
                results["dispatches_fixed"] += 1
        
        results["success"] = True
        results["message"] = f"Migration complete! Fixed {results['products_fixed']} plan products, {results['indent_items_fixed']} indent items, {results['dispatch_items_fixed']} dispatch items"
        
    except Exception as e:
        results["success"] = False
        results["error"] = str(e)
        logger.error(f"Migration error: {e}")
    
    return results


@router.post("/admin/run-migration/fix-dispatch-ids")
async def fix_dispatch_ids_migration(current_user: dict = Depends(get_current_user)):
    """
    One-time migration to fix dispatch_ids stored as stringified arrays.
    Converts "['id1','id2']" to proper arrays ['id1', 'id2'].
    
    Also ensures all dispatch_ids are always proper arrays going forward.
    """
    if current_user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only admins can run migrations")
    
    results = {
        "invoices_checked": 0,
        "invoices_fixed": 0,
        "examples_before": [],
        "examples_after": []
    }
    
    try:
        import ast
        
        # Find all invoices
        invoices = await db.retailer_invoices.find({}, {"_id": 0, "id": 1, "invoice_number": 1, "dispatch_ids": 1}).to_list(None)
        results["invoices_checked"] = len(invoices)
        
        for inv in invoices:
            invoice_id = inv.get("id")
            raw_dispatch_ids = inv.get("dispatch_ids")
            
            # Check if it needs fixing
            if isinstance(raw_dispatch_ids, str):
                # Store example before
                if len(results["examples_before"]) < 5:
                    results["examples_before"].append({
                        "invoice_number": inv.get("invoice_number"),
                        "dispatch_ids_before": raw_dispatch_ids
                    })
                
                # Normalize the dispatch_ids
                normalized = normalize_dispatch_ids(raw_dispatch_ids)
                
                # Update the invoice
                await db.retailer_invoices.update_one(
                    {"id": invoice_id},
                    {"$set": {"dispatch_ids": normalized}}
                )
                
                results["invoices_fixed"] += 1
                
                # Store example after
                if len(results["examples_after"]) < 5:
                    results["examples_after"].append({
                        "invoice_number": inv.get("invoice_number"),
                        "dispatch_ids_after": normalized
                    })
        
        results["success"] = True
        results["message"] = f"Fixed {results['invoices_fixed']} out of {results['invoices_checked']} invoices"
        
    except Exception as e:
        results["success"] = False
        results["error"] = str(e)
        logger.error(f"Migration error: {e}")
    
    return results


@router.get("/retailer-immediately-payable")
async def get_retailer_immediately_payable(
    retailer_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Calculate immediately payable amounts based on 5-day credit period:
    1. 50% of today's invoice amounts (delivery today)
    2. Remaining 50% of invoices delivered 5 days ago (adjusted for rejections/commission)
    3. Any overdue amounts (>5 days with pending/partial status)
    
    NOTE: Final payable = gross_value - rejection_amount - commission_amount
    Rejections are fetched from retailer_rejections collection by date+retailer
    """
    from datetime import timedelta
    
    # Determine retailer ID
    if current_user.get("role") == "retailer":
        retailer_id = current_user.get("user_id")
    elif not retailer_id:
        pass
    
    # Get today's date in IST
    ist = timezone(timedelta(hours=5, minutes=30))
    today = datetime.now(ist).date()
    
    # Build query for invoices
    query = {"status": {"$in": ["pending", "partial"]}}
    if retailer_id:
        query["retailer_id"] = retailer_id
    
    # Fetch all invoices
    invoices = await db.retailer_invoices.find(query, {"_id": 0}).to_list(1000)
    
    # Fetch all rejections for these retailers to calculate actual rejection amounts
    retailer_ids = list(set(inv.get("retailer_id") for inv in invoices if inv.get("retailer_id")))
    
    # Fetch upfront_collection_percentage for all retailers involved
    retailers_data = await db.users.find(
        {"id": {"$in": retailer_ids}},
        {"_id": 0, "id": 1, "upfront_collection_percentage": 1}
    ).to_list(1000)
    retailer_upfront_map = {r["id"]: r.get("upfront_collection_percentage", 50) for r in retailers_data}
    rejections = await db.retailer_rejections.find(
        {"retailer_id": {"$in": retailer_ids}},
        {"_id": 0, "retailer_id": 1, "rejection_date": 1, "rejection_value": 1}
    ).to_list(10000)
    
    # Group rejections by retailer_id and date
    rejection_map = {}  # (retailer_id, date_str) -> total_rejection
    for rej in rejections:
        rej_date = rej.get("rejection_date")
        if isinstance(rej_date, datetime):
            rej_date_str = rej_date.date().isoformat()
        elif isinstance(rej_date, str):
            rej_date_str = rej_date[:10]
        else:
            continue
        
        key = (rej.get("retailer_id"), rej_date_str)
        if key not in rejection_map:
            rejection_map[key] = 0
        rejection_map[key] += (rej.get("rejection_value", 0) or 0)
    
    # Initialize result structure
    result = {
        "today_50_percent": [],
        "pending_50_percent_recent": [],  # 50% not paid from last 1-4 days
        "due_today_remaining": [],
        "overdue": [],
        "totals": {
            "today_50_percent_total": 0,
            "pending_50_percent_recent_total": 0,
            "due_today_remaining_total": 0,
            "overdue_total": 0,
            "grand_total": 0
        }
    }
    
    for inv in invoices:
        # Parse invoice date
        inv_date = inv.get("invoice_date")
        if isinstance(inv_date, str):
            inv_date_str = inv_date[:10]
            inv_date = datetime.fromisoformat(inv_date_str).date()
        elif isinstance(inv_date, datetime):
            inv_date_str = inv_date.date().isoformat()
            inv_date = inv_date.date()
        else:
            continue
        
        # Use the invoice's stored values for consistency with Payment Summary
        gross_value = inv.get("gross_value", 0) or 0
        rejection_amount = inv.get("rejection_amount", 0) or 0
        commission_amount = inv.get("commission_amount", 0) or 0
        paid_amount = inv.get("paid_amount", 0) or 0
        total_credit_adjusted = inv.get("total_credit_adjusted", 0) or 0
        
        # Use stored net_payable if available, otherwise calculate
        net_payable = inv.get("net_payable", 0) or 0
        if net_payable <= 0:
            # Fallback calculation
            net_payable = gross_value - rejection_amount - commission_amount
        
        # Final payable after credit notes adjustment
        final_payable = net_payable - total_credit_adjusted
        
        # Pending amount
        pending_amount = max(0, final_payable - paid_amount)
        if pending_amount <= 0:
            continue
        
        # Get retailer's upfront percentage (100 = 100% upfront, 50 = standard 50% upfront)
        upfront_pct = retailer_upfront_map.get(inv.get("retailer_id"), 50)
        is_full_upfront = upfront_pct == 100
        
        # Days since invoice
        days_since = (today - inv_date).days
        upfront_portion = final_payable * (upfront_pct / 100)
        
        entry = {
            "invoice_id": inv.get("id"),
            "invoice_number": inv.get("invoice_number"),
            "invoice_date": inv_date_str,
            "retailer_id": inv.get("retailer_id"),
            "retailer_name": inv.get("retailer_name"),
            "gross_value": gross_value,
            "rejection_amount": rejection_amount,
            "commission_amount": round(commission_amount, 2),
            "net_payable": round(net_payable, 2),
            "credit_adjusted": round(total_credit_adjusted, 2),
            "final_payable": round(final_payable, 2),
            "paid_amount": paid_amount,
            "pending_amount": round(pending_amount, 2),
            "status": inv.get("status"),
            "days_since_invoice": days_since
        }
        
        # For 100% upfront retailers: ALL pending amount is due immediately
        if is_full_upfront:
            entry["due_amount"] = round(pending_amount, 2)
            if days_since == 0:
                entry["reason"] = "100% upfront on delivery"
            else:
                entry["reason"] = f"100% upfront - {days_since} day(s) overdue"
                entry["overdue_days"] = days_since
            result["today_50_percent"].append(entry)
            result["totals"]["today_50_percent_total"] += pending_amount
        else:
            # Standard logic for partial upfront (50% or other)
            # First, always check if upfront portion was paid
            unpaid_upfront = max(0, upfront_portion - paid_amount)
            
            if days_since == 0:
                due_amount = min(upfront_portion, pending_amount)
                entry["due_amount"] = round(due_amount, 2)
                entry["reason"] = f"{upfront_pct}% upfront on delivery"
                result["today_50_percent"].append(entry)
                result["totals"]["today_50_percent_total"] += due_amount
            
            elif days_since >= 1 and days_since <= 4:
                # Check if upfront was paid
                if unpaid_upfront > 0:
                    entry["due_amount"] = round(unpaid_upfront, 2)
                    entry["reason"] = f"Unpaid {upfront_pct}% from {days_since} day(s) ago"
                    entry["days_ago"] = days_since
                    result["pending_50_percent_recent"].append(entry)
                    result["totals"]["pending_50_percent_recent_total"] += unpaid_upfront
                
            elif days_since == 5:
                # Day 5: Credit period ends
                # If upfront was never paid, it still counts as pending upfront
                if unpaid_upfront > 0:
                    entry_upfront = {**entry}
                    entry_upfront["due_amount"] = round(unpaid_upfront, 2)
                    entry_upfront["reason"] = f"Unpaid {upfront_pct}% from {days_since} day(s) ago (credit period ended)"
                    entry_upfront["days_ago"] = days_since
                    result["pending_50_percent_recent"].append(entry_upfront)
                    result["totals"]["pending_50_percent_recent_total"] += unpaid_upfront
                    # The remaining credit portion is due today
                    remaining_credit = pending_amount - unpaid_upfront
                    if remaining_credit > 0:
                        entry_credit = {**entry}
                        entry_credit["due_amount"] = round(remaining_credit, 2)
                        entry_credit["reason"] = "Remaining credit after 5-day period"
                        result["due_today_remaining"].append(entry_credit)
                        result["totals"]["due_today_remaining_total"] += remaining_credit
                else:
                    # Upfront was paid, only credit portion is due
                    entry["due_amount"] = round(pending_amount, 2)
                    entry["reason"] = "Remaining amount after 5-day credit period"
                    result["due_today_remaining"].append(entry)
                    result["totals"]["due_today_remaining_total"] += pending_amount
                    
            elif days_since > 5:
                # Overdue: If upfront was never paid, track it separately
                if unpaid_upfront > 0:
                    entry_upfront = {**entry}
                    entry_upfront["due_amount"] = round(unpaid_upfront, 2)
                    entry_upfront["reason"] = f"Unpaid {upfront_pct}% from {days_since} day(s) ago (overdue)"
                    entry_upfront["days_ago"] = days_since
                    result["pending_50_percent_recent"].append(entry_upfront)
                    result["totals"]["pending_50_percent_recent_total"] += unpaid_upfront
                    # The remaining is overdue credit
                    remaining_overdue = pending_amount - unpaid_upfront
                    if remaining_overdue > 0:
                        entry_overdue = {**entry}
                        entry_overdue["due_amount"] = round(remaining_overdue, 2)
                        entry_overdue["reason"] = f"Overdue credit by {days_since - 5} days"
                        entry_overdue["overdue_days"] = days_since - 5
                        result["overdue"].append(entry_overdue)
                        result["totals"]["overdue_total"] += remaining_overdue
                else:
                    # Upfront was paid, full pending is overdue credit
                    entry["due_amount"] = round(pending_amount, 2)
                    entry["reason"] = f"Overdue by {days_since - 5} days"
                    entry["overdue_days"] = days_since - 5
                    result["overdue"].append(entry)
                    result["totals"]["overdue_total"] += pending_amount
    
    # Sort
    result["today_50_percent"].sort(key=lambda x: x["invoice_date"], reverse=True)
    result["pending_50_percent_recent"].sort(key=lambda x: x.get("days_ago", 0))  # Sort by days ago (oldest first)
    result["due_today_remaining"].sort(key=lambda x: x["invoice_date"], reverse=True)
    result["overdue"].sort(key=lambda x: x.get("overdue_days", 0), reverse=True)
    
    # Calculate grand total (include pending 50% from recent days)
    result["totals"]["grand_total"] = round(
        result["totals"]["today_50_percent_total"] + 
        result["totals"]["pending_50_percent_recent_total"] +
        result["totals"]["due_today_remaining_total"] + 
        result["totals"]["overdue_total"], 2
    )
    result["totals"]["today_50_percent_total"] = round(result["totals"]["today_50_percent_total"], 2)
    result["totals"]["pending_50_percent_recent_total"] = round(result["totals"]["pending_50_percent_recent_total"], 2)
    result["totals"]["due_today_remaining_total"] = round(result["totals"]["due_today_remaining_total"], 2)
    result["totals"]["overdue_total"] = round(result["totals"]["overdue_total"], 2)
    
    return result


@router.get("/retailer-payment-details")
async def get_retailer_payment_details(
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get payment details aggregated by date for the retailer portal.
    Shows dates where payment is pending (either 50% upfront or final payment).
    Each row: Date, 50% Upfront Payment, Final Payment
    Click on a row to see item-level breakdown.
    """
    # Get retailer ID from current user
    if current_user.get("role") != "retailer":
        raise HTTPException(status_code=403, detail="Only retailers can access this endpoint")
    
    retailer_id = current_user.get("user_id")
    if not retailer_id:
        raise HTTPException(status_code=400, detail="Retailer ID not found")
    
    # Use the shared computation function
    return await compute_retailer_payment_details(retailer_id, start_date, end_date)


async def compute_retailer_payment_details(retailer_id: str, start_date: str = None, end_date: str = None):
    """
    Shared function to compute payment details for a retailer.
    Used by both retailer portal and field team endpoints.
    
    Returns complete payment details including:
    - Per-date entries with upfront_50_total, final_payment_total, total_pending, invoices, is_all_clear
    - Totals with grand_total, net_payable, total_pending_credit, immediately_payable
    - Credit notes
    """
    from datetime import timedelta
    
    # Get retailer info for commission percentage and upfront collection percentage
    retailer = await db.users.find_one({"id": retailer_id}, {"_id": 0, "commission_percentage": 1, "upfront_collection_percentage": 1})
    commission_percentage = retailer.get("commission_percentage", 0) if retailer else 0
    upfront_pct = retailer.get("upfront_collection_percentage", 50) if retailer else 50
    is_full_upfront = upfront_pct == 100
    
    # Get today's date in IST
    ist = timezone(timedelta(hours=5, minutes=30))
    today = datetime.now(ist).date()
    
    # Build query - include all invoices if date filter is applied, otherwise only pending/partial
    query = {
        "retailer_id": retailer_id
    }
    
    # If date filters are provided, show all invoices in that range (including paid ones)
    # Otherwise, only show pending/partial invoices
    if start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = start_date
        if end_date:
            date_query["$lte"] = end_date + "T23:59:59"
        query["invoice_date"] = date_query
    else:
        # Default: only pending/partial invoices
        query["status"] = {"$in": ["pending", "partial"]}
    
    # Fetch invoices
    invoices = await db.retailer_invoices.find(query, {"_id": 0}).sort("invoice_date", -1).to_list(500)
    
    # Fetch all rejections for this retailer to enrich item data
    all_rejections = await db.retailer_rejections.find(
        {"retailer_id": retailer_id},
        {"_id": 0, "product_id": 1, "product_name": 1, "rejection_date": 1, "quantity": 1, "rejection_value": 1}
    ).to_list(10000)
    
    # Group rejections by date and product for quick lookup
    rejection_map = {}  # (date_str, product_id_or_name) -> {qty, value}
    for rej in all_rejections:
        rej_date = rej.get("rejection_date")
        if isinstance(rej_date, datetime):
            rej_date_str = rej_date.date().isoformat()
        elif isinstance(rej_date, str):
            rej_date_str = rej_date[:10]
        else:
            continue
        
        product_key = rej.get("product_id") or rej.get("product_name", "").strip()
        if not product_key:
            continue
            
        key = (rej_date_str, product_key)
        if key not in rejection_map:
            rejection_map[key] = {"qty": 0, "value": 0}
        rejection_map[key]["qty"] += rej.get("quantity", 0) or 0
        rejection_map[key]["value"] += rej.get("rejection_value", 0) or 0
    
    # Also fetch payments for this retailer to show payment history
    all_payments = await db.retailer_payments.find(
        {"retailer_id": retailer_id},
        {"_id": 0, "invoice_id": 1, "amount": 1, "payment_date": 1, "payment_mode": 1, "remarks": 1}
    ).to_list(10000)
    
    # Group payments by invoice_id
    payments_map = {}  # invoice_id -> [{amount, date, mode, remarks}]
    for pmt in all_payments:
        inv_id = pmt.get("invoice_id")
        if not inv_id:
            continue
        if inv_id not in payments_map:
            payments_map[inv_id] = []
        payments_map[inv_id].append({
            "amount": pmt.get("amount", 0),
            "payment_date": pmt.get("payment_date"),
            "payment_mode": pmt.get("payment_mode", ""),
            "remarks": pmt.get("remarks", "")
        })
    
    # Fetch pending credit notes for ALL retailers (not just 100% upfront)
    credit_notes = await db.retailer_credit_notes.find(
        {"retailer_id": retailer_id, "status": {"$in": ["pending", "partial"]}},
        {"_id": 0}
    ).sort("created_at", -1).to_list(100)
    
    # Group invoices by date and aggregate
    date_aggregates = {}  # date_str -> {invoices: [...], totals: {...}}
    
    for inv in invoices:
        # Parse invoice date
        inv_date = inv.get("invoice_date")
        if isinstance(inv_date, str):
            date_str = inv_date[:10]
        elif isinstance(inv_date, datetime):
            date_str = inv_date.date().isoformat()
        else:
            continue
        
        # Get invoice values for display
        gross_value = inv.get("gross_value", 0) or 0
        rejection_amount = inv.get("rejection_amount", 0) or 0
        commission_amount = inv.get("commission_amount", 0) or 0
        paid_amount = inv.get("paid_amount", 0) or 0
        
        # Use shared helper for payment bucket calculation (includes credit adjustment and overdue-aware logic)
        buckets = compute_invoice_payment_buckets(inv, today, upfront_pct)
        
        upfront_due = buckets["upfront_due"]
        final_due = buckets["final_due"]
        pending_amount = buckets["pending_amount"]
        final_payable = buckets["final_payable"]
        days_since = buckets["days_since"]
        is_all_clear = buckets["is_all_clear"]
        
        # Initialize date entry if not exists
        if date_str not in date_aggregates:
            date_aggregates[date_str] = {
                "date": date_str,
                "invoices": [],
                "upfront_50_total": 0,
                "final_payment_total": 0,
                "total_pending": 0
            }
        
        # Enrich items with rejection data - PRIORITY: item's own data first, then lookup
        enriched_items = []
        for item in inv.get("items", []):
            product_id = item.get("product_id")
            product_name = (item.get("product_name") or "").strip()
            supplied_qty = item.get("supplied_qty") or item.get("quantity") or 0
            
            # Clone item
            enriched_item = dict(item)
            
            # PRIORITY 1: Use item's own rejection data if it exists (from invoice sync)
            # Check both field names: rejected_qty and rejection_qty (inconsistency in codebase)
            item_rejected_qty = item.get("rejected_qty") or item.get("rejection_qty")
            item_rejection_value = item.get("rejection_value")
            
            if item_rejected_qty is not None and item_rejected_qty > 0:
                # Use the synced data from the invoice item itself
                # Cap at supplied qty to prevent negative billable
                enriched_item["rejected_qty"] = min(float(item_rejected_qty), float(supplied_qty))
                enriched_item["rejection_value"] = item_rejection_value or 0
            else:
                # PRIORITY 2: Look up rejection by product_id first, then by name
                item_rejection = None
                if product_id:
                    item_rejection = rejection_map.get((date_str, product_id))
                if not item_rejection and product_name:
                    item_rejection = rejection_map.get((date_str, product_name))
                
                if item_rejection:
                    # Cap rejection at supplied qty - never more than what was supplied
                    rejected_qty = min(float(item_rejection["qty"]), float(supplied_qty))
                    enriched_item["rejected_qty"] = rejected_qty
                    # Recalculate rejection value based on capped qty
                    mrp = item.get("mrp", 0) or 0
                    enriched_item["rejection_value"] = rejected_qty * mrp
                else:
                    enriched_item["rejected_qty"] = 0
                    enriched_item["rejection_value"] = 0
            
            enriched_items.append(enriched_item)
        
        # Get payment history for this invoice
        invoice_payments = payments_map.get(inv.get("id"), [])
        
        # Add invoice to the date
        date_aggregates[date_str]["invoices"].append({
            "invoice_id": inv.get("id"),
            "invoice_number": inv.get("invoice_number"),
            "gross_value": round(gross_value, 2),
            "rejection_amount": round(rejection_amount, 2),
            "net_value": round(gross_value - rejection_amount, 2),
            "commission_amount": round(commission_amount, 2),
            "final_payable": round(final_payable, 2),
            "paid_amount": round(paid_amount, 2),
            "pending_amount": round(pending_amount, 2),
            "upfront_due": round(upfront_due, 2),
            "final_due": round(final_due, 2),
            "days_since": days_since,
            "items": enriched_items,
            "payments": invoice_payments,
            "is_all_clear": is_all_clear
        })
        
        date_aggregates[date_str]["upfront_50_total"] += upfront_due
        date_aggregates[date_str]["final_payment_total"] += final_due
        date_aggregates[date_str]["total_pending"] += pending_amount
    
    # Convert to list and sort by date descending
    result_list = []
    for date_str, data in date_aggregates.items():
        # Check if all invoices for this date are all_clear
        all_invoices_clear = all(inv.get("is_all_clear", False) for inv in data["invoices"])
        result_list.append({
            "date": date_str,
            "upfront_50_total": round(data["upfront_50_total"], 2),
            "final_payment_total": round(data["final_payment_total"], 2),
            "total_pending": round(data["total_pending"], 2),
            "invoice_count": len(data["invoices"]),
            "invoices": data["invoices"],
            "is_all_clear": all_invoices_clear
        })
    
    # Sort by date descending
    result_list.sort(key=lambda x: x["date"], reverse=True)
    
    # Calculate grand totals
    grand_upfront = sum(d["upfront_50_total"] for d in result_list)
    grand_final = sum(d["final_payment_total"] for d in result_list)
    grand_pending = sum(d["total_pending"] for d in result_list)
    
    # Calculate immediately_payable for 50% upfront retailers:
    # Days 0-4: only the upfront portion is immediately due
    # Days 5+: full pending amount is immediately due
    # For 100% upfront retailers: ALL pending is immediately due (unchanged)
    immediately_payable = 0
    if is_full_upfront:
        # 100% upfront: all pending is immediately due
        immediately_payable = grand_pending
    else:
        # 50% upfront: compute per-invoice based on days_since
        for date_data in result_list:
            for inv in date_data.get("invoices", []):
                days_since = inv.get("days_since", 0)
                if days_since < 5:
                    # Only upfront portion is immediately due
                    immediately_payable += inv.get("upfront_due", 0)
                else:
                    # Full pending is immediately due (credit period ended)
                    immediately_payable += inv.get("pending_amount", 0)
    
    # Calculate total pending credit from credit notes
    total_pending_credit = sum(cn.get("pending_amount", 0) or 0 for cn in credit_notes)
    
    return {
        "dates": result_list,
        "totals": {
            "upfront_50_total": round(grand_upfront, 2),
            "final_payment_total": round(grand_final, 2),
            "grand_total": round(grand_upfront + grand_final, 2),
            "total_pending": round(grand_pending, 2),
            "total_pending_credit": round(total_pending_credit, 2),
            "net_payable": round(max(0, grand_upfront + grand_final - total_pending_credit), 2),
            "immediately_payable": round(max(0, immediately_payable - total_pending_credit), 2)
        },
        "commission_percentage": commission_percentage,
        "upfront_collection_percentage": upfront_pct,
        "is_full_upfront": is_full_upfront,
        "credit_notes": credit_notes
    }


@router.get("/retailer-payment-summary")
async def get_retailer_payment_summary(
    retailer_id: str = None,
    start_date: str = None,
    end_date: str = None,
    unpaid_only: bool = False,
    current_user: dict = Depends(get_current_user)
):
    """
    Get payment summary for a retailer with all invoices and their payment status.
    Used by both admin and retailer portal.
    Returns full invoice breakdown: Gross, Reject, MRP, Comm, Payable, Paid, Net Due
    """
    # Determine retailer_id based on role
    if current_user.get("role") == "retailer":
        retailer_id = current_user.get("user_id")
    elif not retailer_id:
        raise HTTPException(status_code=400, detail="retailer_id is required for admin")
    
    return await compute_retailer_payment_summary(retailer_id, start_date, end_date, unpaid_only=unpaid_only)


async def compute_retailer_payment_summary(retailer_id: str, start_date: str = None, end_date: str = None, unpaid_only: bool = False):
    """
    Shared function to compute payment summary for a retailer.
    Used by both retailer portal and field team endpoints.
    
    Args:
        unpaid_only: when True, restrict to invoices whose status is not 'paid'.
                     Mirrors the admin Payment Summary modal so the retailer
                     portal shows only pending line items.
    
    Returns:
    - total_invoices: count of invoices
    - totals: {gross_value, rejection_amount, total_mrp_value, commission_amount, total_credit_adjusted, net_payable, paid_amount, net_due}
    - invoices: array of invoice objects with full breakdown
    """
    # Build query
    query = {"retailer_id": retailer_id}
    
    if unpaid_only:
        query["status"] = {"$ne": "paid"}
    
    # Date filtering
    if start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = start_date
        if end_date:
            date_query["$lte"] = end_date + "T23:59:59"
        query["invoice_date"] = date_query
    
    # Fetch invoices with full details
    invoices = await db.retailer_invoices.find(query, {"_id": 0}).sort("invoice_date", -1).to_list(500)
    
    # Helper: derive total_credit_adjusted for a single invoice from the
    # canonical credit_note_adjustments array. Falls back to the stored
    # aggregate for legacy invoices that don't have the array populated.
    # This mirrors the reconcile endpoint (~lines 4474-4520) and payment-delete
    # path (~lines 2636-2662) so the summary card and payment subtab can
    # never diverge.
    def _derive_credit_adjusted(inv: dict) -> float:
        adjustments = inv.get("credit_note_adjustments") or []
        derived = sum(
            (a.get("adjusted_amount", a.get("amount", 0)) or 0)
            for a in adjustments
            if isinstance(a, dict)
        )
        if derived > 0:
            return derived
        return inv.get("total_credit_adjusted", 0) or 0
    
    # Calculate totals - derive final_payable at read time so it can never
    # drift from the underlying credit_note_adjustments.
    total_gross = sum(inv.get("gross_value", 0) or 0 for inv in invoices)
    total_reject = sum(inv.get("rejection_amount", 0) or 0 for inv in invoices)
    total_mrp = sum(inv.get("total_mrp_value", 0) or 0 for inv in invoices)
    total_commission = sum(inv.get("commission_amount", 0) or 0 for inv in invoices)
    total_credit_adjusted = sum(_derive_credit_adjusted(inv) for inv in invoices)
    total_payable = sum(
        max(0, (inv.get("net_payable", 0) or 0) - _derive_credit_adjusted(inv))
        for inv in invoices
    )
    total_paid = sum(inv.get("paid_amount", 0) or 0 for inv in invoices)
    total_net_due = total_payable - total_paid
    
    # Full invoice data for table display
    invoice_list = []
    for idx, inv in enumerate(invoices):
        gross = inv.get("gross_value", 0) or 0
        reject = inv.get("rejection_amount", 0) or 0
        mrp = inv.get("total_mrp_value", 0) or 0
        commission = inv.get("commission_amount", 0) or 0
        net_payable = inv.get("net_payable", 0) or 0
        credit_adjusted = _derive_credit_adjusted(inv)
        # Always derive final_payable from net_payable - credit_adjusted at
        # read time - never trust the stored value alone.
        payable = max(0, net_payable - credit_adjusted)
        paid = inv.get("paid_amount", 0) or 0
        net_due = payable - paid
        
        invoice_list.append({
            "serial_num": idx + 1,
            "id": inv.get("id"),
            "invoice_number": inv.get("invoice_number"),
            "invoice_date": inv.get("invoice_date"),
            "dispatch_date": inv.get("dispatch_date") or inv.get("invoice_date"),
            "gross_value": round(gross, 2),
            "rejection_amount": round(reject, 2),
            "total_mrp_value": round(mrp, 2),
            "commission_amount": round(commission, 2),
            "net_payable": round(net_payable, 2),
            "total_credit_adjusted": round(credit_adjusted, 2),
            "final_payable": round(payable, 2),
            "paid_amount": round(paid, 2),
            "net_due": round(net_due, 2),
            "payment_status": inv.get("payment_status", inv.get("status", "pending")),
            "payment_date": inv.get("payment_date")
        })
    
    return {
        "retailer_id": retailer_id,
        "total_invoices": len(invoice_list),
        "totals": {
            "gross_value": round(total_gross, 2),
            "rejection_amount": round(total_reject, 2),
            "total_mrp_value": round(total_mrp, 2),
            "commission_amount": round(total_commission, 2),
            "total_credit_adjusted": round(total_credit_adjusted, 2),
            "net_payable": round(total_payable, 2),
            "paid_amount": round(total_paid, 2),
            "net_due": round(total_net_due, 2)
        },
        "invoices": invoice_list
    }


@router.get("/retailer-payment-ledger")
async def get_retailer_payment_ledger(
    retailer_id: str = None,
    start_date: str = None,
    end_date: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get payment ledger for a retailer showing all payments received date-wise.
    Payments with same reference number are grouped together.
    Also shows which invoices each payment was adjusted against.
    """
    # Determine retailer_id based on role
    if current_user.get("role") == "retailer":
        retailer_id = current_user.get("user_id")
    elif current_user.get("role") == "field_team":
        # Field team must provide retailer_id
        if not retailer_id:
            raise HTTPException(status_code=400, detail="retailer_id is required for field team")
    elif not retailer_id:
        raise HTTPException(status_code=400, detail="retailer_id is required for admin")
    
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
                "payment_groups": {},  # Grouped by reference number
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
        invoice_id = payment.get("invoice_id")
        if invoice_id and invoice_id in invoice_map:
            inv = invoice_map[invoice_id]
            group["invoice_adjustments"].append({
                "invoice_id": invoice_id,
                "invoice_number": inv.get("invoice_number"),
                "invoice_date": inv.get("invoice_date"),
                "invoice_payable": inv.get("net_payable", 0),
                "amount_adjusted": payment.get("amount", 0),
                "payment_date": payment.get("payment_date"),
                "payment_mode": payment.get("payment_mode", "")
            })
        
        group["payments"].append({
            "id": payment.get("id"),
            "amount": payment.get("amount", 0),
            "payment_mode": payment.get("payment_mode", ""),
            "payment_date": payment.get("payment_date"),
            "invoice_id": invoice_id,
            "invoice_number": invoice_map.get(invoice_id, {}).get("invoice_number") if invoice_id else None,
            "remarks": payment.get("remarks", "")
        })
    
    # Add credit notes to respective dates
    total_credit_notes_applied = 0
    for cn in credit_notes:
        # Try both field names for backward compatibility
        adjustments = cn.get("adjusted_in_invoices", []) or cn.get("adjusted_against_invoices", [])
        for adj in adjustments:
            adj_date = adj.get("adjusted_at", "")[:10] if adj.get("adjusted_at") else None
            adj_amount = adj.get("adjusted_amount", adj.get("amount", 0)) or 0
            total_credit_notes_applied += adj_amount
            
            if adj_date and adj_date in date_groups:
                date_groups[adj_date]["credit_notes"].append({
                    "credit_note_id": cn.get("id"),
                    "credit_note_number": cn.get("credit_note_number"),
                    "original_invoice": cn.get("original_invoice_number"),
                    "amount": adj_amount,
                    "adjusted_against_invoice_id": adj.get("invoice_id"),
                    "adjusted_against_invoice_number": adj.get("invoice_number") or invoice_map.get(adj.get("invoice_id"), {}).get("invoice_number"),
                    "adjusted_at": adj.get("adjusted_at")
                })
    
    # Convert to list and sort by date descending
    result_list = []
    for date_str, data in sorted(date_groups.items(), reverse=True):
        # Convert payment_groups dict to list
        payment_groups_list = list(data["payment_groups"].values())
        result_list.append({
            "date": date_str,
            "total_amount": round(data["total_amount"], 2),
            "payment_count": sum(len(pg["payments"]) for pg in payment_groups_list),
            "payment_groups": payment_groups_list,
            "credit_notes": data["credit_notes"]
        })
    
    # Calculate grand totals
    grand_total = sum(d["total_amount"] for d in result_list)
    # Use the tracked total_credit_notes_applied (already calculated above)
    
    return {
        "retailer_id": retailer_id,
        "date_range": {
            "start": start_date,
            "end": end_date
        },
        "grand_total": round(grand_total, 2),
        "total_credit_notes_applied": round(total_credit_notes_applied, 2),
        "total_transactions": sum(d["payment_count"] for d in result_list),
        "dates": result_list
    }


@router.get("/admin/all-retailers-immediately-payable")
async def get_all_retailers_immediately_payable(
    retailer_id: str = None,
    current_user: dict = Depends(get_current_user)
):
    """
    Get immediately payable summary for all retailers OR a specific retailer (Admin only)
    Uses dynamic rejection lookup to calculate actual final payable amounts.
    Final payable = gross_value - rejections - commission (on net after rejections)
    """
    # Check if admin
    if current_user.get("role") not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    from datetime import timedelta
    
    # Get today's date in IST
    ist = timezone(timedelta(hours=5, minutes=30))
    today = datetime.now(ist).date()
    
    # Fetch all retailers to get company_name (shop name) and upfront_collection_percentage
    all_retailers = await db.users.find({"role": "retailer"}, {"_id": 0, "id": 1, "name": 1, "company_name": 1, "upfront_collection_percentage": 1}).to_list(1000)
    retailer_map = {r["id"]: r.get("company_name") or r.get("name", "Unknown") for r in all_retailers}
    retailer_upfront_map = {r["id"]: r.get("upfront_collection_percentage", 50) for r in all_retailers}
    
    # Build invoice query - filter by retailer if specified
    invoice_query = {"status": {"$in": ["pending", "partial"]}}
    if retailer_id:
        invoice_query["retailer_id"] = retailer_id
    
    # Fetch unpaid/partial invoices
    invoices = await db.retailer_invoices.find(
        invoice_query,
        {"_id": 0}
    ).to_list(10000)
    
    # Fetch all rejections to calculate actual rejection amounts per date+retailer
    retailer_ids = list(set(inv.get("retailer_id") for inv in invoices if inv.get("retailer_id")))
    rejections = await db.retailer_rejections.find(
        {"retailer_id": {"$in": retailer_ids}},
        {"_id": 0, "retailer_id": 1, "rejection_date": 1, "rejection_value": 1}
    ).to_list(10000)
    
    # Group rejections by (retailer_id, date_str)
    rejection_map = {}
    for rej in rejections:
        rej_date = rej.get("rejection_date")
        if isinstance(rej_date, datetime):
            rej_date_str = rej_date.date().isoformat()
        elif isinstance(rej_date, str):
            rej_date_str = rej_date[:10]
        else:
            continue
        
        key = (rej.get("retailer_id"), rej_date_str)
        if key not in rejection_map:
            rejection_map[key] = 0
        rejection_map[key] += (rej.get("rejection_value", 0) or 0)
    
    # Group by retailer AND collect detailed entries for expandable breakdown
    retailer_payables = {}
    detailed_entries = {
        "upfront": [],      # Today's 50% + pending 50% from 1-4 days
        "credit_due": [],   # 5-day credit due
        "overdue": []       # Overdue > 5 days
    }
    
    for inv in invoices:
        retailer_id = inv.get("retailer_id")
        if not retailer_id:
            continue
            
        shop_name = retailer_map.get(retailer_id) or inv.get("retailer_name", "Unknown")
        
        if retailer_id not in retailer_payables:
            retailer_payables[retailer_id] = {
                "retailer_id": retailer_id,
                "retailer_name": shop_name,
                "today_50_percent": 0,
                "pending_50_recent": 0,  # Unpaid 50% from days 1-4
                "due_today_remaining": 0,
                "overdue": 0,
                "total": 0,
                "invoice_count": 0
            }
        
        # Parse invoice date
        inv_date = inv.get("invoice_date")
        if isinstance(inv_date, str):
            inv_date_str = inv_date[:10]
            inv_date = datetime.fromisoformat(inv_date_str).date()
        elif isinstance(inv_date, datetime):
            inv_date_str = inv_date.date().isoformat()
            inv_date = inv_date.date()
        else:
            continue
        
        # Use the invoice's stored values for consistency with Payment Summary
        gross_value = inv.get("gross_value", 0) or inv.get("total_mrp_value", 0) or 0
        rejection_amount = inv.get("rejection_amount", 0) or 0
        commission_pct = inv.get("commission_percentage", 0) or 0
        commission_amount = inv.get("commission_amount", 0) or 0
        paid_amount = inv.get("paid_amount", 0) or 0
        total_credit_adjusted = inv.get("total_credit_adjusted", 0) or 0
        
        # Get retailer's upfront percentage to determine calculation method
        upfront_pct = retailer_upfront_map.get(retailer_id, 50)
        is_full_upfront = upfront_pct == 100
        
        # For 100% upfront retailers: net_payable = gross - commission (no rejection deduction)
        # Rejections are handled via Credit Notes for 100% upfront model
        if is_full_upfront:
            # Recalculate from gross for consistency with frontend
            net_payable = gross_value - (gross_value * commission_pct / 100)
        else:
            # For standard retailers, use stored net_payable or calculate with rejection
            net_payable = inv.get("net_payable", 0) or 0
            if net_payable <= 0:
                # Fallback calculation if net_payable not stored
                net_payable = gross_value - rejection_amount - commission_amount
        
        # Final payable after credit notes adjustment
        final_payable = net_payable - total_credit_adjusted
        
        # Pending amount = final payable - paid
        pending_amount = max(0, final_payable - paid_amount)
        
        if pending_amount <= 0:
            continue
        
        upfront_portion = final_payable * (upfront_pct / 100)
        days_since = (today - inv_date).days
        
        retailer_payables[retailer_id]["invoice_count"] += 1
        
        # Create entry for detailed breakdown
        entry = {
            "retailer_id": retailer_id,
            "retailer_name": shop_name,
            "invoice_date": inv_date_str,
            "invoice_number": inv.get("invoice_number", "N/A"),
            "days_since": days_since
        }
        
        # For 100% upfront retailers: ALL pending amount is due immediately regardless of days
        if is_full_upfront:
            # Full amount is due on delivery day itself
            if pending_amount > 0:
                retailer_payables[retailer_id]["today_50_percent"] += pending_amount
                entry["amount"] = round(pending_amount, 2)
                entry["type"] = "today" if days_since == 0 else "pending"
                if days_since > 0:
                    entry["overdue_days"] = days_since  # Any day past delivery is technically overdue for 100% upfront
                detailed_entries["upfront"].append(entry)
        else:
            # Standard logic for partial upfront (50% or other)
            # First, always check if upfront portion was paid
            unpaid_upfront = max(0, upfront_portion - paid_amount)
            
            if days_since == 0:
                # Today's invoice: upfront % is due; credit-period half is outstanding but not yet due
                if unpaid_upfront > 0:
                    retailer_payables[retailer_id]["today_50_percent"] += unpaid_upfront
                    entry["amount"] = round(unpaid_upfront, 2)
                    entry["type"] = "today"
                    detailed_entries["upfront"].append(entry)
                    remaining_credit = pending_amount - unpaid_upfront
                    if remaining_credit > 0:
                        entry_credit = {**entry, "amount": round(remaining_credit, 2)}
                        retailer_payables[retailer_id]["due_today_remaining"] += remaining_credit
                        detailed_entries["credit_due"].append(entry_credit)
                else:
                    retailer_payables[retailer_id]["due_today_remaining"] += pending_amount
                    entry["amount"] = round(pending_amount, 2)
                    detailed_entries["credit_due"].append(entry)
            elif days_since >= 1 and days_since <= 4:
                # Upfront portion overdue; credit-period half outstanding but not yet due (< day 5)
                if unpaid_upfront > 0:
                    retailer_payables[retailer_id]["pending_50_recent"] += unpaid_upfront
                    entry["amount"] = round(unpaid_upfront, 2)
                    entry["type"] = "pending"
                    detailed_entries["upfront"].append(entry)
                    remaining_credit = pending_amount - unpaid_upfront
                    if remaining_credit > 0:
                        entry_credit = {**entry, "amount": round(remaining_credit, 2)}
                        retailer_payables[retailer_id]["due_today_remaining"] += remaining_credit
                        detailed_entries["credit_due"].append(entry_credit)
                else:
                    retailer_payables[retailer_id]["due_today_remaining"] += pending_amount
                    entry["amount"] = round(pending_amount, 2)
                    detailed_entries["credit_due"].append(entry)
            elif days_since == 5:
                # Day 5: Credit period ends
                # If 50% upfront was never paid, it still counts as pending upfront
                if unpaid_upfront > 0:
                    retailer_payables[retailer_id]["pending_50_recent"] += unpaid_upfront
                    entry_upfront = {**entry, "amount": round(unpaid_upfront, 2), "type": "pending", "overdue_days": 1}
                    detailed_entries["upfront"].append(entry_upfront)
                    # The remaining credit portion (after upfront) is due today
                    remaining_credit = pending_amount - unpaid_upfront
                    if remaining_credit > 0:
                        entry_credit = {**entry, "amount": round(remaining_credit, 2)}
                        retailer_payables[retailer_id]["due_today_remaining"] += remaining_credit
                        detailed_entries["credit_due"].append(entry_credit)
                else:
                    # Upfront was paid, only credit portion is due
                    retailer_payables[retailer_id]["due_today_remaining"] += pending_amount
                    entry["amount"] = round(pending_amount, 2)
                    detailed_entries["credit_due"].append(entry)
            elif days_since > 5:
                # Overdue: If 50% upfront was never paid, track it separately
                if unpaid_upfront > 0:
                    retailer_payables[retailer_id]["pending_50_recent"] += unpaid_upfront
                    entry_upfront = {**entry, "amount": round(unpaid_upfront, 2), "type": "pending", "overdue_days": days_since - 4}
                    detailed_entries["upfront"].append(entry_upfront)
                    # The remaining is overdue credit
                    remaining_overdue = pending_amount - unpaid_upfront
                    if remaining_overdue > 0:
                        entry_overdue = {**entry, "amount": round(remaining_overdue, 2), "overdue_days": days_since - 5}
                        retailer_payables[retailer_id]["overdue"] += remaining_overdue
                        detailed_entries["overdue"].append(entry_overdue)
                else:
                    # Upfront was paid, full pending is overdue credit
                    retailer_payables[retailer_id]["overdue"] += pending_amount
                    entry["amount"] = round(pending_amount, 2)
                    entry["overdue_days"] = days_since - 5
                    detailed_entries["overdue"].append(entry)
    
    # Sort detailed entries by amount descending
    detailed_entries["upfront"].sort(key=lambda x: x["amount"], reverse=True)
    detailed_entries["credit_due"].sort(key=lambda x: x["amount"], reverse=True)
    detailed_entries["overdue"].sort(key=lambda x: x.get("overdue_days", 0), reverse=True)
    
    # Calculate totals and sort
    result = []
    for data in retailer_payables.values():
        data["total"] = round(
            data["today_50_percent"] + data["pending_50_recent"] + data["due_today_remaining"] + data["overdue"], 2
        )
        data["today_50_percent"] = round(data["today_50_percent"], 2)
        data["pending_50_recent"] = round(data["pending_50_recent"], 2)
        data["due_today_remaining"] = round(data["due_today_remaining"], 2)
        data["overdue"] = round(data["overdue"], 2)
        if data["total"] > 0:
            result.append(data)
    
    # Sort by total (highest first)
    result.sort(key=lambda x: x["total"], reverse=True)
    
    # Grand totals
    grand_totals = {
        "today_50_percent": round(sum(r["today_50_percent"] for r in result), 2),
        "pending_50_recent": round(sum(r["pending_50_recent"] for r in result), 2),
        "due_today_remaining": round(sum(r["due_today_remaining"] for r in result), 2),
        "overdue": round(sum(r["overdue"] for r in result), 2),
        "total": round(sum(r["total"] for r in result), 2),
        # Combined totals for simplified 2-block view
        "upfront_50_total": round(sum(r["today_50_percent"] + r["pending_50_recent"] for r in result), 2),
        "final_payment_total": round(sum(r["due_today_remaining"] + r["overdue"] for r in result), 2)
    }
    
    # Add combined totals to each retailer for "By Outlet" display
    for r in result:
        r["upfront_50_total"] = round(r["today_50_percent"] + r["pending_50_recent"], 2)
        r["final_payment_total"] = round(r["due_today_remaining"] + r["overdue"], 2)
    
    return {
        "retailers": result,
        "grand_totals": grand_totals,
        "detailed_entries": detailed_entries
    }


# ==================== RETAILER CATALOGUE API ====================
# This manages the product catalogue available for retailers to order from

@router.get("/retailer-catalogue")
async def get_retailer_catalogue(
    include_images: bool = False,
    current_user: dict = Depends(get_current_user)
):
    """Get all products in the retailer catalogue with their allowed variants"""
    items = await db.retailer_catalogue.find({}, {"_id": 0}).to_list(1000)

    # Defensive filter: silently hide any pack-size id that no longer
    # exists in qc_packaging so the retailer order screen and catalogue
    # editor can never show (or let a user pick) a dead variant. The
    # synthetic 'unit_piece' / 'unit_packet' convention keys are kept.
    _live_pkg_ids = {
        p["id"]
        for p in await db.qc_packaging.find({}, {"_id": 0, "id": 1}).to_list(5000)
        if p.get("id")
    }
    _synthetic = {"unit_piece", "unit_packet"}

    def _scrub(ids):
        if not ids:
            return ids
        return [i for i in ids if i and (i in _synthetic or i in _live_pkg_ids)]

    for item in items:
        if "variants" in item:
            item["variants"] = _scrub(item.get("variants"))
        if "purchase_weights" in item:
            item["purchase_weights"] = _scrub(item.get("purchase_weights"))

    # Only fetch product images if explicitly requested (for performance)
    if include_images:
        product_ids = [item.get("product_id") for item in items if item.get("product_id")]
        products = await db.products.find(
            {"id": {"$in": product_ids}}, 
            {"_id": 0, "id": 1, "image_url": 1}
        ).to_list(1000)
        product_image_map = {p["id"]: p.get("image_url", "") for p in products}
        
        # Add image_url from products if not present in catalogue
        for item in items:
            if not item.get("image_url") and item.get("product_id"):
                item["image_url"] = product_image_map.get(item["product_id"], "")
    else:
        # Remove any existing image_url to reduce payload size
        for item in items:
            item.pop("image_url", None)
    
    return items

@router.get("/retailer-catalogue/mrp")
async def get_retailer_catalogue_mrp(current_user: dict = Depends(get_current_user)):
    """Get MRP data for retailer catalogue products - checks today first, then yesterday, then dispatch history as fallback"""
    from datetime import timedelta
    
    # Get today and yesterday dates
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%d')
    
    # Build piece_products lookup: product_id -> display_unit (e.g., "unit_piece", "unit_packet")
    # This is used to add dual-key entries for Piece/Packet based products
    piece_products = {}
    catalogue_items = await db.retailer_catalogue.find(
        {"display_unit": {"$in": ["Piece", "Packet", "piece", "packet"]}},
        {"_id": 0, "product_id": 1, "display_unit": 1}
    ).to_list(1000)
    for cat_item in catalogue_items:
        pid = cat_item.get("product_id")
        display_unit = cat_item.get("display_unit", "").lower()
        if pid and display_unit:
            piece_products[pid] = f"unit_{display_unit}"
    
    # Build MRP lookup: key = "product_id_variant_id" -> mrp
    mrp_lookup = {}
    
    # Fetch the LATEST daily_mrp entry per product/variant across all dates
    pipeline = [
        {"$match": {"mrp": {"$gt": 0}}},
        {"$sort": {"date": -1, "updated_at": -1}},
        {"$group": {
            "_id": {"product_id": "$product_id", "variant_id": "$variant_id"},
            "mrp": {"$first": "$mrp"},
            "date": {"$first": "$date"},
            "product_name": {"$first": "$product_name"},
            "variant_name": {"$first": "$variant_name"},
        }},
    ]
    latest_mrp_entries = await db.daily_mrp.aggregate(pipeline).to_list(5000)

    today_count = 0
    yesterday_count = 0
    for entry in latest_mrp_entries:
        product_id = entry["_id"]["product_id"]
        variant_id = entry["_id"]["variant_id"]
        mrp = entry.get("mrp", 0)
        entry_date = entry.get("date", "")
        if product_id and variant_id and mrp > 0:
            key = f"{product_id}_{variant_id}"
            mrp_data = {
                "mrp": mrp,
                "date": entry_date,
                "product_name": entry.get("product_name", ""),
                "variant_name": entry.get("variant_name", ""),
                "source": "daily_mrp_latest",
            }
            mrp_lookup[key] = mrp_data
            # Dual-key insertion for Piece / Packet products — preserve existing pattern
            if product_id in piece_products:
                piece_key = f"{product_id}_{piece_products[product_id]}"
                mrp_lookup[piece_key] = mrp_data
            if entry_date == today:
                today_count += 1
            elif entry_date == yesterday:
                yesterday_count += 1
    
    # Fallback: for any product+variant missing from primary result, check dispatch history
    # Dispatches are sorted newest-first, so first match = most recent MRP for that product+variant
    dispatch_query = {}
    dispatch_limit = 2000
    
    if current_user["role"] == "retailer":
        # Regular retailer: only their own dispatches
        dispatch_query = {"retailer_id": current_user["user_id"]}
        dispatch_limit = 500
    # Admin/staff: all dispatches (no filter)
    
    dispatches = await db.retailer_dispatches.find(
        dispatch_query,
        {"_id": 0, "items": 1, "dispatch_date": 1}
    ).sort("dispatch_date", -1).to_list(dispatch_limit)
    
    dispatch_mrp_count = 0
    for dispatch in dispatches:
        dispatch_date = dispatch.get("dispatch_date", "")[:10]
        for item in dispatch.get("items", []):
            product_id = item.get("product_id", "")
            variant_id = item.get("variant_id", "")
            mrp = item.get("mrp", 0) or 0
            
            if product_id and variant_id and mrp > 0:
                key = f"{product_id}_{variant_id}"
                mrp_data = {
                    "mrp": mrp,
                    "date": dispatch_date,
                    "product_name": item.get("product_name", ""),
                    "variant_name": item.get("variant_name", ""),
                    "source": "dispatch"
                }
                
                # Prefer dispatch data if: no existing entry, existing MRP is 0, 
                # OR dispatch date is >= existing date (dispatch is authoritative source of truth)
                existing = mrp_lookup.get(key)
                should_update = (
                    not existing or 
                    existing.get("mrp", 0) <= 0 or
                    dispatch_date >= existing.get("date", "")
                )
                
                if should_update:
                    mrp_lookup[key] = mrp_data
                    dispatch_mrp_count += 1
                    # Dual-key insertion for Piece/Packet products
                    if product_id in piece_products:
                        piece_key = f"{product_id}_{piece_products[product_id]}"
                        existing_piece = mrp_lookup.get(piece_key)
                        if not existing_piece or existing_piece.get("mrp", 0) <= 0 or dispatch_date >= existing_piece.get("date", ""):
                            mrp_lookup[piece_key] = mrp_data
    
    # Global dispatch fallback for new retailers with no dispatch history
    # Only for retailers - admin/staff already query global dispatches above
    global_mrp_count = 0
    if current_user["role"] == "retailer":
        global_dispatches = await db.retailer_dispatches.find(
            {},
            {"_id": 0, "items": 1, "dispatch_date": 1}
        ).sort("dispatch_date", -1).to_list(2000)

        for dispatch in global_dispatches:
            dispatch_date = dispatch.get("dispatch_date", "")[:10]
            for item in dispatch.get("items", []):
                product_id = item.get("product_id", "")
                variant_id = item.get("variant_id", "")
                mrp = item.get("mrp", 0) or 0

                if product_id and variant_id and mrp > 0:
                    key = f"{product_id}_{variant_id}"
                    mrp_data = {
                        "mrp": mrp,
                        "date": dispatch_date,
                        "product_name": item.get("product_name", ""),
                        "variant_name": item.get("variant_name", ""),
                        "source": "global_dispatch"
                    }
                    
                    # Prefer dispatch data for same or newer date
                    existing = mrp_lookup.get(key)
                    should_update = (
                        not existing or 
                        existing.get("mrp", 0) <= 0 or
                        dispatch_date >= existing.get("date", "")
                    )
                    
                    if should_update:
                        mrp_lookup[key] = mrp_data
                        global_mrp_count += 1
                        if product_id in piece_products:
                            piece_key = f"{product_id}_{piece_products[product_id]}"
                            existing_piece = mrp_lookup.get(piece_key)
                            if not existing_piece or existing_piece.get("mrp", 0) <= 0 or dispatch_date >= existing_piece.get("date", ""):
                                mrp_lookup[piece_key] = mrp_data
    
    return {
        "mrp_data": mrp_lookup,
        "today": today,
        "yesterday": yesterday,
        "today_count": today_count,
        "yesterday_count": yesterday_count,
        "dispatch_fallback_count": dispatch_mrp_count,
        "global_dispatch_fallback_count": global_mrp_count,
        "piece_products_count": len(piece_products)
    }

@router.post("/retailer-catalogue")
async def add_catalogue_item(
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """Add or update a product in the retailer catalogue"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    product_id = input.get("product_id")
    if not product_id:
        raise HTTPException(status_code=400, detail="Product ID is required")

    # Reject / silently drop any pack-size id that no longer exists in
    # qc_packaging. Prevents the Ginger-style bug from recurring at the
    # editor level - the DB never persists a ghost id.
    _dropped = await scrub_catalogue_payload(db, input)
    if _dropped:
        logger.info(
            f"retailer-catalogue POST on product={product_id}: dropped "
            f"{len(_dropped)} dead pack-size id(s) {_dropped}"
        )

    # Check if product already exists in catalogue
    existing = await db.retailer_catalogue.find_one({"product_id": product_id})
    
    catalogue_item = {
        "product_id": product_id,
        "product_name": input.get("product_name", ""),
        "product_name_hi": input.get("product_name_hi", ""),
        "product_name_mr": input.get("product_name_mr", ""),
        "category": input.get("category", ""),
        "image_url": input.get("image_url", ""),
        "variants": input.get("variants", []),  # List of variant IDs (Customer Display Variant) - can include unit_piece, unit_packet
        "purchase_unit": input.get("purchase_unit", ""),  # Unit for purchasing (e.g., Pieces, Box)
        "purchase_weights": input.get("purchase_weights", []),  # Multiple weight variant IDs
        "display_unit": input.get("display_unit", ""),  # Unit shown as variant on portal (Piece/Packet)
        "purchase_weight_variant": input.get("purchase_weight_variant", ""),  # Legacy: single weight (deprecated)
        "is_active": input.get("is_active", True),
        "show_on_portal": input.get("show_on_portal", True),  # Visibility on retailer portal
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "updated_by": current_user["user_id"]
    }
    
    if existing:
        # Update existing
        await db.retailer_catalogue.update_one(
            {"product_id": product_id},
            {"$set": catalogue_item}
        )
        return {"message": "Catalogue item updated", "item": catalogue_item}
    else:
        # Create new
        catalogue_item["id"] = str(uuid.uuid4())
        catalogue_item["created_at"] = datetime.now(timezone.utc).isoformat()
        await db.retailer_catalogue.insert_one(catalogue_item)
        catalogue_item.pop("_id", None)
        return {"message": "Catalogue item created", "item": catalogue_item}

@router.put("/retailer-catalogue/{product_id}")
async def update_catalogue_item(
    product_id: str,
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """Update a specific product in the retailer catalogue"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    existing = await db.retailer_catalogue.find_one({"product_id": product_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Catalogue item not found")

    # Reject / silently drop any pack-size id that no longer exists in
    # qc_packaging before persisting.
    _dropped = await scrub_catalogue_payload(db, input)
    if _dropped:
        logger.info(
            f"retailer-catalogue PUT on product={product_id}: dropped "
            f"{len(_dropped)} dead pack-size id(s) {_dropped}"
        )

    update_data = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "updated_by": current_user["user_id"]
    }
    
    # Update fields if provided
    if "variants" in input:
        update_data["variants"] = input["variants"]
    if "is_active" in input:
        update_data["is_active"] = input["is_active"]
    if "show_on_portal" in input:
        update_data["show_on_portal"] = input["show_on_portal"]
    if "product_name" in input:
        update_data["product_name"] = input["product_name"]
    if "product_name_hi" in input:
        update_data["product_name_hi"] = input["product_name_hi"]
    if "product_name_mr" in input:
        update_data["product_name_mr"] = input["product_name_mr"]
    if "category" in input:
        update_data["category"] = input["category"]
    if "image_url" in input:
        update_data["image_url"] = input["image_url"]
    if "purchase_unit" in input:
        update_data["purchase_unit"] = input["purchase_unit"]
    if "purchase_weights" in input:
        update_data["purchase_weights"] = input["purchase_weights"]
    if "purchase_weight_variant" in input:
        update_data["purchase_weight_variant"] = input["purchase_weight_variant"]
    
    await db.retailer_catalogue.update_one(
        {"product_id": product_id},
        {"$set": update_data}
    )
    
    updated = await db.retailer_catalogue.find_one({"product_id": product_id}, {"_id": 0})
    return updated

@router.delete("/retailer-catalogue/{product_id}")
async def delete_catalogue_item(
    product_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Remove a product from the retailer catalogue"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    result = await db.retailer_catalogue.delete_one({"product_id": product_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Catalogue item not found")
    
    return {"message": "Catalogue item deleted", "product_id": product_id}

@router.post("/retailer-catalogue/bulk-add")
async def bulk_add_catalogue_items(
    input: dict,
    current_user: dict = Depends(get_current_user)
):
    """Add multiple products to catalogue at once"""
    if current_user["role"] not in ["admin", "staff"]:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    items = input.get("items", [])
    if not items:
        raise HTTPException(status_code=400, detail="No items provided")
    
    added_count = 0
    updated_count = 0
    
    for item in items:
        product_id = item.get("product_id")
        if not product_id:
            continue

        # Reject / silently drop any pack-size id that no longer exists
        # in qc_packaging.
        _dropped = await scrub_catalogue_payload(db, item)
        if _dropped:
            logger.info(
                f"retailer-catalogue bulk-add product={product_id}: dropped "
                f"{len(_dropped)} dead pack-size id(s) {_dropped}"
            )

        existing = await db.retailer_catalogue.find_one({"product_id": product_id})
        
        catalogue_item = {
            "product_id": product_id,
            "product_name": item.get("product_name", ""),
            "product_name_hi": item.get("product_name_hi", ""),
            "product_name_mr": item.get("product_name_mr", ""),
            "category": item.get("category", ""),
            "image_url": item.get("image_url", ""),
            "variants": item.get("variants", []),
            "is_active": item.get("is_active", True),
            "show_on_portal": item.get("show_on_portal", True),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "updated_by": current_user["user_id"]
        }
        
        if existing:
            await db.retailer_catalogue.update_one(
                {"product_id": product_id},
                {"$set": catalogue_item}
            )
            updated_count += 1
        else:
            catalogue_item["id"] = str(uuid.uuid4())
            catalogue_item["created_at"] = datetime.now(timezone.utc).isoformat()
            await db.retailer_catalogue.insert_one(catalogue_item)
            added_count += 1
    
    return {"message": f"Added {added_count}, updated {updated_count} catalogue items"}



# ============================================================================
# ONE-TIME CLEANUP: Savtamali Retailer (50% to 100% Upfront Migration)
# ============================================================================
# This section handles a one-time cleanup for Savtamali retailer who moved
# from 50% upfront to 100% upfront model. All invoices before and including
# June 7, 2025 are marked as paid with a cleanup flag.
#
# TO ROLLBACK: Set SAVTAMALI_CLEANUP_ENABLED = False and run the rollback endpoint
# ============================================================================

SAVTAMALI_CLEANUP_ENABLED = True
SAVTAMALI_RETAILER_ID = "d36a4f17-bed0-4d8e-bb35-3e83825a0ce8"
SAVTAMALI_CLEANUP_CUTOFF_DATE = "2026-06-07"  # Invoices on or before this date

@router.post("/admin/savtamali-cleanup/execute")
async def execute_savtamali_cleanup(current_user: dict = Depends(get_current_user)):
    """
    One-time cleanup for Savtamali retailer.
    Marks all invoices on or before June 7, 2025 as paid with cleanup flag.
    """
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    if not SAVTAMALI_CLEANUP_ENABLED:
        raise HTTPException(status_code=400, detail="Savtamali cleanup is disabled")
    
    cutoff_date = datetime.strptime(SAVTAMALI_CLEANUP_CUTOFF_DATE, "%Y-%m-%d")
    cutoff_date_end = cutoff_date.replace(hour=23, minute=59, second=59)
    
    # Find all invoices for Savtamali on or before cutoff date
    invoices = await db.retailer_invoices.find({
        "retailer_id": SAVTAMALI_RETAILER_ID,
        "invoice_date": {"$lte": cutoff_date_end.isoformat()}
    }).to_list(length=None)
    
    updated_count = 0
    total_pending_cleared = 0
    
    for inv in invoices:
        # Calculate pending amount
        net_payable = inv.get("net_payable", 0) or 0
        total_credit_adjusted = inv.get("total_credit_adjusted", 0) or 0
        paid_amount = inv.get("paid_amount", 0) or 0
        pending_amount = (net_payable - total_credit_adjusted) - paid_amount
        
        if pending_amount > 0 or inv.get("status") != "paid":
            # Store original values for potential rollback
            original_paid_amount = paid_amount
            original_status = inv.get("status", "pending")
            
            # Update invoice to mark as paid
            await db.retailer_invoices.update_one(
                {"id": inv["id"]},
                {
                    "$set": {
                        "status": "paid",
                        "paid_amount": net_payable - total_credit_adjusted,  # Set paid = receivable
                        "savtamali_cleanup": True,
                        "savtamali_cleanup_date": datetime.now(timezone.utc).isoformat(),
                        "savtamali_cleanup_original_paid": original_paid_amount,
                        "savtamali_cleanup_original_status": original_status,
                        "savtamali_cleanup_note": "One-time cleanup: 50% to 100% upfront migration. Pending amount adjusted."
                    }
                }
            )
            updated_count += 1
            total_pending_cleared += max(0, pending_amount)
    
    return {
        "success": True,
        "message": f"Savtamali cleanup completed",
        "invoices_updated": updated_count,
        "total_pending_cleared": round(total_pending_cleared, 2),
        "cutoff_date": SAVTAMALI_CLEANUP_CUTOFF_DATE
    }


@router.post("/admin/savtamali-cleanup/rollback")
async def rollback_savtamali_cleanup(current_user: dict = Depends(get_current_user)):
    """
    Rollback the Savtamali cleanup - restore original paid amounts and statuses.
    """
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Find all invoices that were cleaned up
    invoices = await db.retailer_invoices.find({
        "retailer_id": SAVTAMALI_RETAILER_ID,
        "savtamali_cleanup": True
    }).to_list(length=None)
    
    rolled_back_count = 0
    
    for inv in invoices:
        original_paid = inv.get("savtamali_cleanup_original_paid", 0)
        original_status = inv.get("savtamali_cleanup_original_status", "pending")
        
        await db.retailer_invoices.update_one(
            {"id": inv["id"]},
            {
                "$set": {
                    "status": original_status,
                    "paid_amount": original_paid
                },
                "$unset": {
                    "savtamali_cleanup": "",
                    "savtamali_cleanup_date": "",
                    "savtamali_cleanup_original_paid": "",
                    "savtamali_cleanup_original_status": "",
                    "savtamali_cleanup_note": ""
                }
            }
        )
        rolled_back_count += 1
    
    return {
        "success": True,
        "message": f"Savtamali cleanup rolled back",
        "invoices_restored": rolled_back_count
    }


@router.get("/admin/savtamali-cleanup/status")
async def get_savtamali_cleanup_status(current_user: dict = Depends(get_current_user)):
    """
    Check the status of Savtamali cleanup.
    """
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Count cleaned up invoices
    cleaned_count = await db.retailer_invoices.count_documents({
        "retailer_id": SAVTAMALI_RETAILER_ID,
        "savtamali_cleanup": True
    })
    
    # Get cutoff date invoices count
    cutoff_date = datetime.strptime(SAVTAMALI_CLEANUP_CUTOFF_DATE, "%Y-%m-%d")
    cutoff_date_end = cutoff_date.replace(hour=23, minute=59, second=59)
    
    total_eligible = await db.retailer_invoices.count_documents({
        "retailer_id": SAVTAMALI_RETAILER_ID,
        "invoice_date": {"$lte": cutoff_date_end.isoformat()}
    })
    
    return {
        "enabled": SAVTAMALI_CLEANUP_ENABLED,
        "retailer_id": SAVTAMALI_RETAILER_ID,
        "cutoff_date": SAVTAMALI_CLEANUP_CUTOFF_DATE,
        "total_eligible_invoices": total_eligible,
        "cleaned_up_invoices": cleaned_count,
        "cleanup_executed": cleaned_count > 0
    }



# ============================================================================
# ONE-TIME CLEANUP: Narang Super Mart (Fix 100% Upfront Model)
# ============================================================================
# Create individual CNs for each rejection item that doesn't have a CN yet.
# Don't touch existing CNs that are already created/adjusted.
#
# TO ROLLBACK: Run the rollback endpoint to delete cleanup CNs
# ============================================================================

NARANG_CLEANUP_ENABLED = True
NARANG_RETAILER_ID = "c15885f6-01dc-4516-aa9c-ffb29fd4849c"
NARANG_COMMISSION_PERCENTAGE = 20  # Narang's commission percentage


@router.get("/admin/narang-cleanup/status")
async def get_narang_cleanup_status(current_user: dict = Depends(get_current_user)):
    """Check status of Narang Super Mart cleanup - shows rejections without CNs."""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Get all rejections for Narang
    rejections = await db.retailer_rejections.find({
        "retailer_id": NARANG_RETAILER_ID
    }, {"_id": 0}).to_list(length=None)
    
    # Get all CNs and their linked rejection_ids
    cns = await db.retailer_credit_notes.find({
        "retailer_id": NARANG_RETAILER_ID
    }, {"_id": 0}).to_list(length=None)
    
    cn_rejection_ids = {cn.get("rejection_id") for cn in cns if cn.get("rejection_id")}
    
    # Find rejections without CNs
    missing_cns = [r for r in rejections if r.get("id") not in cn_rejection_ids]
    
    # Group by date
    by_date = {}
    for r in missing_cns:
        date = str(r.get("rejection_date", ""))[:10]
        if date not in by_date:
            by_date[date] = {"count": 0, "value": 0}
        by_date[date]["count"] += 1
        rej_value = r.get("rejection_value", 0) or (r.get("quantity", 0) * r.get("mrp", 0))
        by_date[date]["value"] += rej_value
    
    # Calculate totals
    total_missing_value = sum(d["value"] for d in by_date.values())
    
    # Check if cleanup was already executed
    cleanup_cn_count = await db.retailer_credit_notes.count_documents({
        "retailer_id": NARANG_RETAILER_ID,
        "narang_cleanup": True
    })
    
    return {
        "enabled": NARANG_CLEANUP_ENABLED,
        "retailer_id": NARANG_RETAILER_ID,
        "total_rejections": len(rejections),
        "rejections_with_cn": len(cn_rejection_ids),
        "rejections_without_cn": len(missing_cns),
        "missing_cn_value": round(total_missing_value, 2),
        "by_date": by_date,
        "cleanup_cns_created": cleanup_cn_count,
        "cleanup_executed": cleanup_cn_count > 0
    }


@router.post("/admin/narang-cleanup/execute")
async def execute_narang_cleanup(current_user: dict = Depends(get_current_user)):
    """
    Create individual CNs for each rejection item that doesn't have a CN yet.
    Each CN is linked to its rejection item via rejection_id.
    """
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    if not NARANG_CLEANUP_ENABLED:
        raise HTTPException(status_code=400, detail="Narang cleanup is disabled")
    
    # Get all rejections for Narang
    rejections = await db.retailer_rejections.find({
        "retailer_id": NARANG_RETAILER_ID
    }, {"_id": 0}).to_list(length=None)
    
    # Get all CNs and their linked rejection_ids
    cns = await db.retailer_credit_notes.find({
        "retailer_id": NARANG_RETAILER_ID
    }, {"_id": 0}).to_list(length=None)
    
    cn_rejection_ids = {cn.get("rejection_id") for cn in cns if cn.get("rejection_id")}
    
    # Find rejections without CNs
    missing_cns = [r for r in rejections if r.get("id") not in cn_rejection_ids]
    
    if not missing_cns:
        return {
            "success": True,
            "message": "No rejections without CNs found",
            "cns_created": 0
        }
    
    # Get current max CN number for this retailer
    last_cn = await db.retailer_credit_notes.find_one(
        {"retailer_id": NARANG_RETAILER_ID},
        sort=[("credit_note_number", -1)]
    )
    if last_cn:
        cn_num_str = last_cn.get("credit_note_number", "CN-NAR-0000")
        try:
            current_cn_num = int(cn_num_str.split("-")[-1])
        except Exception:
            current_cn_num = 85
    else:
        current_cn_num = 0
    
    # Get retailer info
    retailer = await db.retailers.find_one({"id": NARANG_RETAILER_ID}, {"_id": 0})
    retailer_name = retailer.get("company_name", "Narang Super Mart") if retailer else "Narang Super Mart"
    
    # Create CN for each rejection item
    cns_created = []
    total_cn_amount = 0
    
    for rej in missing_cns:
        current_cn_num += 1
        cn_number = f"CN-NAR-{str(current_cn_num).zfill(4)}"
        cn_id = str(uuid.uuid4())
        
        # Calculate rejection value
        rejection_value = rej.get("rejection_value", 0) or (rej.get("quantity", 0) * rej.get("mrp", 0))
        commission_deducted = rejection_value * NARANG_COMMISSION_PERCENTAGE / 100
        cn_amount = rejection_value - commission_deducted  # Net CN amount after commission
        
        # Get the invoice linked to this rejection's dispatch
        dispatch_id = rej.get("dispatch_id")
        linked_invoice = None
        if dispatch_id:
            linked_invoice = await db.retailer_invoices.find_one({
                "retailer_id": NARANG_RETAILER_ID,
                "dispatch_id": dispatch_id
            }, {"_id": 0})
        
        rejection_date = rej.get("rejection_date", "")
        if isinstance(rejection_date, str):
            rejection_date_str = rejection_date[:10]
        else:
            rejection_date_str = rejection_date.strftime("%Y-%m-%d") if rejection_date else ""
        
        cn_doc = {
            "id": cn_id,
            "credit_note_number": cn_number,
            "retailer_id": NARANG_RETAILER_ID,
            "retailer_name": retailer_name,
            "original_invoice_id": linked_invoice.get("id") if linked_invoice else None,
            "original_invoice_number": linked_invoice.get("invoice_number") if linked_invoice else None,
            "rejection_id": rej.get("id"),
            "rejection_date": rej.get("rejection_date"),  # This is used for date grouping in frontend
            "date": rej.get("rejection_date"),  # Also set date field
            "original_invoice_date": rej.get("rejection_date"),  # For grouping by invoice date
            "rejection_value": rejection_value,
            "commission_percentage": NARANG_COMMISSION_PERCENTAGE,
            "commission_deducted": commission_deducted,
            "amount": cn_amount,
            "rejection_details": [{
                "product_name": rej.get("product_name", "Unknown"),
                "variant_name": rej.get("variant_name", ""),
                "quantity": rej.get("quantity", 0),
                "mrp": rej.get("mrp", 0),
                "value": rejection_value,
                "reason": rej.get("reason", "")
            }],
            "status": "pending",
            "adjusted_amount": 0,
            "pending_amount": cn_amount,
            "adjusted_against_invoices": [],
            "adjusted_in_invoices": [],
            "remarks": f"100% Upfront Model Correction: CN for rejection on {rejection_date_str}",
            "created_by": current_user.get("id"),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "auto_generated": True,
            "narang_cleanup": True,
            "narang_cleanup_date": datetime.now(timezone.utc).isoformat()
        }
        
        await db.retailer_credit_notes.insert_one(cn_doc)
        cns_created.append({
            "cn_number": cn_number,
            "rejection_date": rejection_date_str,
            "product": rej.get("product_name"),
            "rejection_value": rejection_value,
            "cn_amount": cn_amount
        })
        total_cn_amount += cn_amount
    
    # Update first 5 invoices to show they have been corrected
    cutoff_date = datetime.strptime("2026-06-09", "%Y-%m-%d").replace(hour=23, minute=59, second=59)
    await db.retailer_invoices.update_many(
        {
            "retailer_id": NARANG_RETAILER_ID,
            "invoice_date": {"$lte": cutoff_date.isoformat()},
            "status": "paid"
        },
        {
            "$set": {
                "status": "partial",
                "narang_cleanup": True,
                "narang_cleanup_date": datetime.now(timezone.utc).isoformat(),
                "narang_cleanup_note": "100% upfront model correction: Individual CNs created for rejection items"
            }
        }
    )
    
    return {
        "success": True,
        "message": f"Created {len(cns_created)} individual CNs for rejection items",
        "cns_created": len(cns_created),
        "total_cn_amount": round(total_cn_amount, 2),
        "sample_cns": cns_created[:10]
    }


@router.post("/admin/narang-cleanup/rollback")
async def rollback_narang_cleanup(current_user: dict = Depends(get_current_user)):
    """
    Rollback the Narang cleanup:
    1. Delete CNs created during cleanup
    2. Restore original invoice statuses
    """
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    
    # Delete CNs created during cleanup
    cn_delete_result = await db.retailer_credit_notes.delete_many({
        "retailer_id": NARANG_RETAILER_ID,
        "narang_cleanup": True
    })
    
    # Restore invoice statuses
    await db.retailer_invoices.update_many(
        {
            "retailer_id": NARANG_RETAILER_ID,
            "narang_cleanup": True
        },
        {
            "$set": {"status": "paid"},
            "$unset": {
                "narang_cleanup": "",
                "narang_cleanup_date": "",
                "narang_cleanup_note": ""
            }
        }
    )
    
    return {
        "success": True,
        "message": "Narang cleanup rolled back",
        "cns_deleted": cn_delete_result.deleted_count
    }

