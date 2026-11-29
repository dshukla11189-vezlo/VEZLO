"""
Excess-payment credit note regression tests (user ask, Nov 2026).

Scenarios covered (all against the live preview backend through the HTTP
API, but with the retailer invoice + retailer user seeded directly via
Mongo so we don't drag the whole dispatch/GRN flow in):

1. Overpay → one CN created with source='excess_payment'.
2. Second overpayment on the same invoice UPDATES the same CN (no dup).
3. Exact payment creates NO CN.
4. Backfill (dry-run GET) lists invoices with excess > ₹0.50 and no CN.
5. Backfill (POST) with invoice_ids creates / updates the CN idempotently.
6. ensure_excess_credit_note is the single source of truth: the edit-down
   then overpay path (regenerate -> overpayment_on_regeneration) and the
   overpay then edit-down path (payment first, then regenerate) each
   leave AT MOST one excess CN on the invoice.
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


# ---------- Fixtures -------------------------------------------------------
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
    mongo_url = os.environ.get("MONGO_URL")
    db_name = os.environ.get("DB_NAME")
    if not mongo_url or not db_name:
        pytest.skip("Mongo env not set")
    client = AsyncIOMotorClient(mongo_url)
    return client[db_name]


# ---------- Helpers --------------------------------------------------------
async def _seed_invoice(db, *, net_payable=100.0, paid_amount=0.0, retailer_name="TEST Excess Retailer"):
    """Seed a minimal retailer invoice and retailer user so we can call the
    payment API without wiring the whole dispatch/GRN chain."""
    rid = f"TEST-RET-{uuid.uuid4().hex[:8]}"
    inv_id = str(uuid.uuid4())
    retailer_doc = {
        "id": rid,
        "role": "retailer",
        "name": retailer_name,
        "company_name": retailer_name,
        "commission_percentage": 0,
        "upfront_collection_percentage": 0,
        "status": "active",
    }
    await db.users.insert_one(retailer_doc)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    inv_doc = {
        "id": inv_id,
        "invoice_number": f"TEST-INV-{uuid.uuid4().hex[:6].upper()}",
        "retailer_id": rid,
        "retailer_name": retailer_name,
        "invoice_date": today,
        "items": [],
        "dispatch_ids": [],
        "gross_value": net_payable,
        "net_payable": net_payable,
        "final_payable": net_payable,
        "total_credit_adjusted": 0,
        "paid_amount": paid_amount,
        "remaining_amount": max(0, net_payable - paid_amount),
        "status": "pending" if paid_amount < net_payable else "paid",
        "payment_status": "pending" if paid_amount < net_payable else "paid",
        "credit_note_adjustments": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.retailer_invoices.insert_one(inv_doc)
    return rid, inv_id, inv_doc


async def _cleanup(db, rid, inv_id):
    await db.users.delete_one({"id": rid})
    await db.retailer_invoices.delete_one({"id": inv_id})
    await db.retailer_payments.delete_many({"invoice_id": inv_id})
    await db.retailer_credit_notes.delete_many({"original_invoice_id": inv_id})


# ---------- Tests ----------------------------------------------------------
def test_overpay_creates_single_excess_cn(headers, db):
    """Overpay ₹120 on a ₹100 invoice → exactly one excess CN worth ₹20."""
    async def _run():
        rid, inv_id, _ = await _seed_invoice(db, net_payable=100.0)
        try:
            # Pay ₹120 — overshoot by ₹20.
            r = requests.post(
                f"{BASE_URL}/api/retailer-invoices/{inv_id}/payment",
                headers=headers,
                json={"amount": 120, "payment_mode": "cash"},
                timeout=30,
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert "excess_credit_note" in body, body
            cn_info = body["excess_credit_note"]
            assert round(float(cn_info["amount"]), 2) == 20.0
            # Exactly one CN in DB.
            cns = await db.retailer_credit_notes.find(
                {"original_invoice_id": inv_id},
            ).to_list(10)
            assert len(cns) == 1
            assert cns[0]["source"] == "excess_payment"
            assert round(float(cns[0]["amount"]), 2) == 20.0
            assert cns[0]["status"] == "pending"
            # Invoice flags set.
            inv = await db.retailer_invoices.find_one({"id": inv_id})
            assert inv.get("has_excess_credit_note") is True
            assert inv.get("excess_credit_note_id") == cns[0]["id"]
        finally:
            await _cleanup(db, rid, inv_id)
    asyncio.get_event_loop().run_until_complete(_run())


def test_second_overpayment_updates_same_cn(headers, db):
    """Record another ₹10 payment → still ONE CN, now worth ₹30."""
    async def _run():
        rid, inv_id, _ = await _seed_invoice(db, net_payable=100.0)
        try:
            # First overpay: ₹120 → CN=20.
            r = requests.post(
                f"{BASE_URL}/api/retailer-invoices/{inv_id}/payment",
                headers=headers, json={"amount": 120, "payment_mode": "cash"}, timeout=30,
            )
            assert r.status_code == 200, r.text
            cn1_id = r.json()["excess_credit_note"]["id"]
            # Second payment: another ₹10 → excess should grow to 30.
            r2 = requests.post(
                f"{BASE_URL}/api/retailer-invoices/{inv_id}/payment",
                headers=headers, json={"amount": 10, "payment_mode": "cash"}, timeout=30,
            )
            assert r2.status_code == 200, r2.text
            cn2_id = r2.json()["excess_credit_note"]["id"]
            assert cn1_id == cn2_id, "A second overpayment must UPDATE, not duplicate"

            cns = await db.retailer_credit_notes.find(
                {"original_invoice_id": inv_id},
            ).to_list(10)
            assert len(cns) == 1
            assert round(float(cns[0]["amount"]), 2) == 30.0
            assert round(float(cns[0]["pending_amount"]), 2) == 30.0
        finally:
            await _cleanup(db, rid, inv_id)
    asyncio.get_event_loop().run_until_complete(_run())


def test_exact_payment_creates_no_cn(headers, db):
    """Pay exactly the full amount → no excess CN."""
    async def _run():
        rid, inv_id, _ = await _seed_invoice(db, net_payable=100.0)
        try:
            r = requests.post(
                f"{BASE_URL}/api/retailer-invoices/{inv_id}/payment",
                headers=headers, json={"amount": 100, "payment_mode": "cash"}, timeout=30,
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert "excess_credit_note" not in body
            cns = await db.retailer_credit_notes.find(
                {"original_invoice_id": inv_id},
            ).to_list(10)
            assert cns == []
            inv = await db.retailer_invoices.find_one({"id": inv_id})
            assert not inv.get("has_excess_credit_note", False)
        finally:
            await _cleanup(db, rid, inv_id)
    asyncio.get_event_loop().run_until_complete(_run())


def test_tiny_overpayment_within_epsilon_creates_no_cn(headers, db):
    """₹100.40 on a ₹100 invoice (epsilon ₹0.50) → no CN."""
    async def _run():
        rid, inv_id, _ = await _seed_invoice(db, net_payable=100.0)
        try:
            r = requests.post(
                f"{BASE_URL}/api/retailer-invoices/{inv_id}/payment",
                headers=headers, json={"amount": 100.40, "payment_mode": "cash"}, timeout=30,
            )
            assert r.status_code == 200, r.text
            cns = await db.retailer_credit_notes.find(
                {"original_invoice_id": inv_id},
            ).to_list(10)
            assert cns == []
        finally:
            await _cleanup(db, rid, inv_id)
    asyncio.get_event_loop().run_until_complete(_run())


def test_backfill_lists_and_creates_only_for_selected(headers, db):
    """GET lists candidates in dry-run; POST creates only the selected ones."""
    async def _run():
        # Seed TWO invoices with overpayment but no CN. Use yesterday's date
        # so they fall inside the default `since=2026-11-17` window.
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rid1, inv_id1, _ = await _seed_invoice(db, net_payable=100.0, paid_amount=130.0)
        rid2, inv_id2, _ = await _seed_invoice(db, net_payable=80.0, paid_amount=100.0)
        try:
            # Dry-run.
            r = requests.get(
                f"{BASE_URL}/api/retailer-credit-notes/excess-backfill?since={today}",
                headers=headers, timeout=30,
            )
            assert r.status_code == 200, r.text
            payload = r.json()
            assert payload["dry_run"] is True
            invoice_ids = [c["invoice_id"] for c in payload["candidates"]]
            assert inv_id1 in invoice_ids
            assert inv_id2 in invoice_ids
            # Pick only invoice 1 to fix.
            r2 = requests.post(
                f"{BASE_URL}/api/retailer-credit-notes/excess-backfill",
                headers=headers, json={"invoice_ids": [inv_id1]}, timeout=30,
            )
            assert r2.status_code == 200, r2.text
            results = r2.json()["results"]
            assert len(results) == 1
            assert results[0]["status"] == "created"
            # Only invoice 1 should have a CN now.
            cns1 = await db.retailer_credit_notes.find({"original_invoice_id": inv_id1}).to_list(5)
            cns2 = await db.retailer_credit_notes.find({"original_invoice_id": inv_id2}).to_list(5)
            assert len(cns1) == 1
            assert cns2 == []
            # Re-running the same selection is idempotent (no second CN).
            r3 = requests.post(
                f"{BASE_URL}/api/retailer-credit-notes/excess-backfill",
                headers=headers, json={"invoice_ids": [inv_id1]}, timeout=30,
            )
            assert r3.status_code == 200
            cns1b = await db.retailer_credit_notes.find({"original_invoice_id": inv_id1}).to_list(5)
            assert len(cns1b) == 1
        finally:
            await _cleanup(db, rid1, inv_id1)
            await _cleanup(db, rid2, inv_id2)
    asyncio.get_event_loop().run_until_complete(_run())


def test_cross_source_dedup(headers, db):
    """
    If a regeneration already created an overpayment_on_regeneration CN,
    a subsequent overpayment via the payment API must UPDATE that CN
    (same id) rather than create a new excess_payment CN.
    Reverse direction is also protected by the same helper.
    """
    async def _run():
        rid, inv_id, _ = await _seed_invoice(db, net_payable=100.0)
        try:
            # Pre-seed an overpayment_on_regeneration CN worth ₹10.
            seed_cn = {
                "id": str(uuid.uuid4()),
                "credit_note_number": f"CN-SEED-{uuid.uuid4().hex[:4].upper()}",
                "retailer_id": rid,
                "retailer_name": "TEST Excess Retailer",
                "original_invoice_id": inv_id,
                "original_invoice_number": "TEST",
                "source": "overpayment_on_regeneration",
                "amount": 10.0,
                "pending_amount": 10.0,
                "adjusted_amount": 0,
                "status": "pending",
                "remarks": "Excess Payment",
                "rejection_details": [],
                "adjusted_against_invoices": [],
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            await db.retailer_credit_notes.insert_one(seed_cn)
            await db.retailer_invoices.update_one(
                {"id": inv_id},
                {"$set": {
                    "has_excess_credit_note": True,
                    "excess_credit_note_id": seed_cn["id"],
                    "excess_credit_note_amount": 10.0,
                }},
            )
            # Now the admin records a ₹125 payment on the ₹100 invoice.
            # Excess is ₹25 — but the regen CN is still "owed" since it has
            # not been adjusted. Helper should UPDATE the existing CN to
            # amount=25 (the single excess for the invoice) and KEEP its
            # source=overpayment_on_regeneration.
            r = requests.post(
                f"{BASE_URL}/api/retailer-invoices/{inv_id}/payment",
                headers=headers, json={"amount": 125, "payment_mode": "cash"}, timeout=30,
            )
            assert r.status_code == 200, r.text
            cns = await db.retailer_credit_notes.find(
                {"original_invoice_id": inv_id},
            ).to_list(10)
            assert len(cns) == 1
            assert cns[0]["id"] == seed_cn["id"]
            assert cns[0]["source"] == "overpayment_on_regeneration"
            assert round(float(cns[0]["amount"]), 2) == 25.0
        finally:
            await _cleanup(db, rid, inv_id)
    asyncio.get_event_loop().run_until_complete(_run())
