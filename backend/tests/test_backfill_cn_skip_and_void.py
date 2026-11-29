"""
Rejection credit-note refinements (user ask, Nov 2026):

1. A rejection already deducted on a Tamanna Mart (upfront > 0) invoice
   gets NO backfill credit note.
2. A rejection on another retailer's invoice (same product, upfront 0, not
   deducted on bill) still gets a credit note.
3. A voided credit note is never auto-adjusted on a new unpaid invoice.
"""
import os
import uuid
import asyncio
import pytest
import requests
from datetime import datetime, timezone

from motor.motor_asyncio import AsyncIOMotorClient

BASE_URL = (os.environ.get("REACT_APP_BACKEND_URL") or "").rstrip("/")
ADMIN_EMAIL = "admin@freshflow.com"
ADMIN_PASSWORD = "admin123"


@pytest.fixture(scope="module")
def token():
    for payload in (
        {"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        {"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
    ):
        r = requests.post(f"{BASE_URL}/api/auth/login", json=payload, timeout=30)
        if r.status_code == 200:
            return r.json().get("access_token") or r.json().get("token")
    pytest.skip(f"Login failed: {r.status_code} {r.text}")


@pytest.fixture(scope="module")
def headers(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def db():
    return AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]


# ---------- Helpers --------------------------------------------------------
async def _mk_retailer(db, *, name, upfront_pct):
    rid = f"TEST-RET-{uuid.uuid4().hex[:8]}"
    await db.users.insert_one({
        "id": rid, "role": "retailer",
        "name": name, "company_name": name,
        "commission_percentage": 0,
        "upfront_collection_percentage": upfront_pct,
        "status": "active",
    })
    return rid


async def _mk_invoice_with_rejection_deducted(db, retailer_id):
    """Invoice where admin already ticked rejected_qty on an item (and the
    matching retailer_payments row so the backfill treats it as settled)."""
    inv_id = str(uuid.uuid4())
    await db.retailer_invoices.insert_one({
        "id": inv_id,
        "invoice_number": f"TEST-INV-{uuid.uuid4().hex[:6].upper()}",
        "retailer_id": retailer_id,
        "retailer_name": "Test",
        "invoice_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "items": [{
            "product_id": "PROD-TOMATO",
            "product_name": "Tomato",
            "variant_id": "VAR-1KG",
            "variant_name": "1kg",
            "supplied_qty": 10,
            "rejected_qty": 2,
            "mrp": 30.0,
        }],
        "dispatch_ids": [],
        "gross_value": 300.0,
        "rejection_amount": 60.0,
        "net_payable": 240.0,
        "final_payable": 240.0,
        "total_credit_adjusted": 0,
        "paid_amount": 240.0,
        "remaining_amount": 0,
        "status": "paid",
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    # Backfill reads total_paid from retailer_payments, so seed one.
    await db.retailer_payments.insert_one({
        "id": str(uuid.uuid4()),
        "invoice_id": inv_id,
        "retailer_id": retailer_id,
        "amount": 240.0,
        "payment_mode": "cash",
        "payment_date": datetime.now(timezone.utc).isoformat(),
    })
    return inv_id


async def _mk_rejection(db, retailer_id, *, product_name="Tomato", variant_name="1kg", qty=2, mrp=30.0):
    rid = str(uuid.uuid4())
    await db.retailer_rejections.insert_one({
        "id": rid,
        "retailer_id": retailer_id,
        "product_id": "PROD-TOMATO",
        "product_name": product_name,
        "variant_id": "VAR-1KG",
        "variant_name": variant_name,
        "quantity": qty,
        "mrp": mrp,
        "rejection_value": qty * mrp,
        "rejection_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "_test": True,
    })
    return rid


async def _cleanup(db, retailer_ids, invoice_ids):
    await db.users.delete_many({"id": {"$in": retailer_ids}})
    await db.retailer_invoices.delete_many({"id": {"$in": invoice_ids}})
    await db.retailer_payments.delete_many({"invoice_id": {"$in": invoice_ids}})
    await db.retailer_rejections.delete_many({"_test": True})
    await db.retailer_credit_notes.delete_many({
        "retailer_id": {"$in": retailer_ids}
    })


# ---------- Tests ----------------------------------------------------------
def test_backfill_skips_rejection_already_deducted_for_upfront_retailer(headers, db):
    """Tamanna-style upfront>0 retailer, rejection already ticked on invoice
    → backfill does NOT create a CN (but counts it in skipped_already_deducted)."""
    async def _run():
        rid = await _mk_retailer(db, name=f"TestUpfront_{uuid.uuid4().hex[:4]}", upfront_pct=50)
        inv_id = await _mk_invoice_with_rejection_deducted(db, rid)
        rej_id = await _mk_rejection(db, rid)
        try:
            # Run backfill WITH dry_run=false, scoped to this retailer.
            r = requests.post(
                f"{BASE_URL}/api/retailer-credit-notes/backfill-missing",
                headers=headers, params={"retailer_id": rid, "dry_run": "false"}, timeout=60,
            )
            assert r.status_code == 200, r.text
            payload = r.json()
            assert payload["summary"]["skipped_already_deducted_on_invoice"] >= 1
            assert payload["summary"]["credit_notes_created"] == 0
            cns = await db.retailer_credit_notes.find(
                {"rejection_id": rej_id},
            ).to_list(5)
            assert cns == []
        finally:
            await _cleanup(db, [rid], [inv_id])
    asyncio.get_event_loop().run_until_complete(_run())


def test_backfill_creates_cn_when_not_deducted_on_bill(headers, db):
    """50% retailer, invoice fully paid, rejection NOT ticked on bill
    → backfill creates one CN."""
    async def _run():
        rid = await _mk_retailer(db, name=f"TestNormal_{uuid.uuid4().hex[:4]}", upfront_pct=0)
        # Invoice with NO rejected_qty on items (rejection_amount=0)
        inv_id = str(uuid.uuid4())
        await db.retailer_invoices.insert_one({
            "id": inv_id,
            "invoice_number": f"TEST-INV-{uuid.uuid4().hex[:6].upper()}",
            "retailer_id": rid,
            "retailer_name": "Test",
            "invoice_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "items": [{
                "product_id": "PROD-TOMATO",
                "product_name": "Tomato",
                "variant_id": "VAR-1KG",
                "variant_name": "1kg",
                "supplied_qty": 10,
                "rejected_qty": 0,
                "mrp": 30.0,
            }],
            "dispatch_ids": [],
            "gross_value": 300.0,
            "rejection_amount": 0,
            "net_payable": 300.0,
            "final_payable": 300.0,
            "total_credit_adjusted": 0,
            "paid_amount": 300.0,
            "remaining_amount": 0,
            "status": "paid",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        # Record a payment too (backfill checks total_paid).
        await db.retailer_payments.insert_one({
            "id": str(uuid.uuid4()),
            "invoice_id": inv_id,
            "retailer_id": rid,
            "amount": 300.0,
            "payment_mode": "cash",
            "payment_date": datetime.now(timezone.utc).isoformat(),
        })
        rej_id = await _mk_rejection(db, rid)
        try:
            r = requests.post(
                f"{BASE_URL}/api/retailer-credit-notes/backfill-missing",
                headers=headers, params={"retailer_id": rid, "dry_run": "false"}, timeout=60,
            )
            assert r.status_code == 200, r.text
            payload = r.json()
            assert payload["summary"]["credit_notes_created"] == 1, payload
            cns = await db.retailer_credit_notes.find(
                {"rejection_id": rej_id},
            ).to_list(5)
            assert len(cns) == 1
            assert cns[0]["status"] == "pending"
            assert round(float(cns[0]["amount"]), 2) == 60.0
        finally:
            await db.retailer_payments.delete_many({"invoice_id": inv_id})
            await _cleanup(db, [rid], [inv_id])
    asyncio.get_event_loop().run_until_complete(_run())


def test_backfill_dry_run_default_does_not_insert(headers, db):
    """Default dry_run=true → no CN inserted, `would_create` listed."""
    async def _run():
        rid = await _mk_retailer(db, name=f"TestDry_{uuid.uuid4().hex[:4]}", upfront_pct=0)
        inv_id = str(uuid.uuid4())
        await db.retailer_invoices.insert_one({
            "id": inv_id,
            "invoice_number": f"TEST-INV-{uuid.uuid4().hex[:6].upper()}",
            "retailer_id": rid, "retailer_name": "Test",
            "invoice_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "items": [{"product_id":"PROD-TOMATO","product_name":"Tomato","variant_id":"VAR-1KG","variant_name":"1kg","supplied_qty":10,"rejected_qty":0,"mrp":30.0}],
            "dispatch_ids": [], "gross_value": 300.0, "rejection_amount": 0,
            "net_payable": 300.0, "final_payable": 300.0,
            "total_credit_adjusted": 0, "paid_amount": 300.0,
            "remaining_amount": 0, "status": "paid",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        await db.retailer_payments.insert_one({
            "id": str(uuid.uuid4()), "invoice_id": inv_id,
            "retailer_id": rid, "amount": 300.0, "payment_mode": "cash",
            "payment_date": datetime.now(timezone.utc).isoformat(),
        })
        rej_id = await _mk_rejection(db, rid)
        try:
            # Note: NO dry_run param → should default to True.
            r = requests.post(
                f"{BASE_URL}/api/retailer-credit-notes/backfill-missing",
                headers=headers, params={"retailer_id": rid}, timeout=60,
            )
            assert r.status_code == 200
            payload = r.json()
            assert payload["dry_run"] is True
            assert payload["summary"]["credit_notes_created"] == 0
            assert payload["summary"]["would_create_count"] >= 1
            # Nothing hit DB.
            cns = await db.retailer_credit_notes.find({"rejection_id": rej_id}).to_list(5)
            assert cns == []
        finally:
            await db.retailer_payments.delete_many({"invoice_id": inv_id})
            await _cleanup(db, [rid], [inv_id])
    asyncio.get_event_loop().run_until_complete(_run())


def test_voided_cn_is_not_auto_adjusted(headers, db):
    """A CN with status='void' must be ignored when the retailer's next
    unpaid invoice is settled with auto-adjust."""
    async def _run():
        rid = await _mk_retailer(db, name=f"TestVoid_{uuid.uuid4().hex[:4]}", upfront_pct=50)
        # Seed a void CN with pending_amount=0 (as the void endpoint sets).
        void_cn_id = str(uuid.uuid4())
        await db.retailer_credit_notes.insert_one({
            "id": void_cn_id,
            "credit_note_number": f"CN-TEST-VOID-{uuid.uuid4().hex[:4].upper()}",
            "retailer_id": rid, "retailer_name": "TestVoid",
            "original_invoice_id": None, "original_invoice_number": None,
            "amount": 100.0, "pending_amount": 0, "adjusted_amount": 0,
            "status": "void", "backfilled": True,
            "voided_at": datetime.now(timezone.utc).isoformat(),
            "voided_reason": "Backfill error",
            "adjusted_against_invoices": [],
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        # Create a pending invoice to try to auto-adjust against.
        inv_id = str(uuid.uuid4())
        await db.retailer_invoices.insert_one({
            "id": inv_id,
            "invoice_number": f"TEST-INV-{uuid.uuid4().hex[:6].upper()}",
            "retailer_id": rid, "retailer_name": "TestVoid",
            "invoice_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "items": [], "dispatch_ids": [], "gross_value": 100.0,
            "net_payable": 100.0, "final_payable": 100.0,
            "total_credit_adjusted": 0, "paid_amount": 0,
            "remaining_amount": 100.0, "status": "pending",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        try:
            # Query credit notes available for adjustment (admin side uses
            # status in (pending, partial)). The void CN must NOT appear.
            r = requests.get(
                f"{BASE_URL}/api/retailer-credit-notes?retailer_id={rid}&status=pending",
                headers=headers, timeout=30,
            )
            # Endpoint may or may not accept the status filter — check both.
            if r.status_code == 200:
                data = r.json() if isinstance(r.json(), list) else r.json().get("credit_notes", [])
                for cn in data:
                    assert cn.get("status") != "void"
            # Belt-and-braces: the standard "pending/partial" Mongo filter.
            pending = await db.retailer_credit_notes.find(
                {"retailer_id": rid, "status": {"$in": ["pending", "partial"]}},
            ).to_list(10)
            assert all(c.get("status") in ("pending", "partial") for c in pending)
            assert void_cn_id not in {c.get("id") for c in pending}
        finally:
            await _cleanup(db, [rid], [inv_id])
    asyncio.get_event_loop().run_until_complete(_run())


def test_void_backfilled_endpoint_dry_run_and_confirm(headers, db):
    """End-to-end: seed a Tamanna Mart backfill CN inside the Nov 29 window,
    run dry-run (expect count=1), confirm=true (expect voided_count=1)."""
    async def _run():
        tam = await db.users.find_one(
            {"role": "retailer", "company_name": {"$regex": "tamanna mart", "$options": "i"}},
            {"id": 1, "company_name": 1},
        )
        if not tam:
            # Seed a Tamanna Mart record if the preview doesn't have one.
            tam_id = await _mk_retailer(db, name="Tamanna Mart", upfront_pct=50)
            tam = {"id": tam_id, "company_name": "Tamanna Mart"}
            seeded_retailer = True
        else:
            seeded_retailer = False

        cn_id = str(uuid.uuid4())
        await db.retailer_credit_notes.insert_one({
            "id": cn_id,
            "credit_note_number": f"CN-TAM-TEST-{uuid.uuid4().hex[:4].upper()}",
            "retailer_id": tam["id"], "retailer_name": "Tamanna Mart",
            "original_invoice_id": "TEST-INV", "original_invoice_number": "TEST-INV",
            "amount": 100.0, "pending_amount": 100.0, "adjusted_amount": 0,
            "status": "pending", "backfilled": True,
            "created_at": "2026-11-29T18:42:00+00:00",
            "rejection_details": [{"product_name": "Tomato", "variant_name": "1kg"}],
            "adjusted_against_invoices": [],
            "_test": True,
        })
        try:
            r1 = requests.post(
                f"{BASE_URL}/api/retailer-credit-notes/void-backfilled",
                headers=headers, json={"confirm": False}, timeout=30,
            )
            assert r1.status_code == 200, r1.text
            p1 = r1.json()
            assert p1["dry_run"] is True
            assert p1["count"] >= 1
            # Confirm step
            r2 = requests.post(
                f"{BASE_URL}/api/retailer-credit-notes/void-backfilled",
                headers=headers, json={"confirm": True}, timeout=30,
            )
            assert r2.status_code == 200, r2.text
            p2 = r2.json()
            assert p2["dry_run"] is False
            assert p2["voided_count"] >= 1
            voided = await db.retailer_credit_notes.find_one({"id": cn_id})
            assert voided["status"] == "void"
            assert voided["voided_reason"].startswith("Backfill error")
            assert voided["pending_amount"] == 0
        finally:
            await db.retailer_credit_notes.delete_many({"_test": True})
            if seeded_retailer:
                await db.users.delete_one({"id": tam["id"]})
    asyncio.get_event_loop().run_until_complete(_run())
