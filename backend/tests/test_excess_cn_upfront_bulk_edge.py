"""
Excess-payment CN edge cases (iteration 95): upfront payable calc, bulk
payment wiring, backfill remarks, auth/validation.
Seeds synthetic TEST- retailers/invoices directly in Mongo, cleans by id.
"""
import os
import uuid
import asyncio
import pytest
import requests
from datetime import datetime, timezone

from motor.motor_asyncio import AsyncIOMotorClient

BASE_URL = (os.environ.get("REACT_APP_BACKEND_URL") or "").rstrip("/")
ADMIN = {"email": "admin@freshflow.com", "password": "admin123"}
RETAILER = {"email": "jameel@gmail.com", "password": "retailer123"}


def _login(creds):
    for payload in ({"identifier": creds["email"], "password": creds["password"]}, creds):
        r = requests.post(f"{BASE_URL}/api/auth/login", json=payload, timeout=30)
        if r.status_code == 200:
            return r.json().get("access_token") or r.json().get("token")
    return None


@pytest.fixture(scope="module")
def headers():
    t = _login(ADMIN)
    if not t:
        pytest.skip("admin login failed")
    return {"Authorization": f"Bearer {t}", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def db():
    return AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


async def seed(db, *, net_payable, gross, comm, upfront, paid=0.0, name="TEST_Edge Retailer"):
    rid = f"TEST-RET-{uuid.uuid4().hex[:8]}"
    inv_id = str(uuid.uuid4())
    await db.users.insert_one({
        "id": rid, "role": "retailer", "name": name, "company_name": name,
        "commission_percentage": comm, "upfront_collection_percentage": upfront,
        "status": "active",
    })
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    await db.retailer_invoices.insert_one({
        "id": inv_id, "invoice_number": f"TEST-INV-{uuid.uuid4().hex[:6].upper()}",
        "retailer_id": rid, "retailer_name": name, "invoice_date": today,
        "items": [], "dispatch_ids": [], "gross_value": gross,
        "commission_percentage": comm, "net_payable": net_payable,
        "final_payable": net_payable, "total_credit_adjusted": 0,
        "paid_amount": paid, "remaining_amount": max(0, net_payable - paid),
        "status": "pending" if paid < net_payable else "paid",
        "payment_status": "pending" if paid < net_payable else "paid",
        "credit_note_adjustments": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    return rid, inv_id


async def cleanup(db, rid, inv_id):
    await db.users.delete_one({"id": rid})
    await db.retailer_invoices.delete_one({"id": inv_id})
    await db.retailer_payments.delete_many({"invoice_id": inv_id})
    await db.retailer_credit_notes.delete_many({"original_invoice_id": inv_id})
    await db.retailer_advances.delete_many({"retailer_id": rid})


# Upfront payable: 100% upfront retailer, stored net_payable 70 (rejection
# deducted on bill) but invoice screen payable = gross - comm = 80.
def test_upfront_single_payment_uses_screen_payable(headers, db):
    async def _r():
        rid, inv = await seed(db, net_payable=70.0, gross=100.0, comm=20.0, upfront=100)
        try:
            r = requests.post(f"{BASE_URL}/api/retailer-invoices/{inv}/payment", headers=headers,
                              json={"amount": 80, "payment_mode": "cash"}, timeout=30)
            assert r.status_code == 200, r.text
            cns = await db.retailer_credit_notes.find({"original_invoice_id": inv}).to_list(5)
            assert cns == [], f"Spurious excess CN for upfront retailer: {[c['amount'] for c in cns]}"
        finally:
            await cleanup(db, rid, inv)
    run(_r())


# Bulk: allocator caps at effective net (80) but helper compares against stored final_payable (70)
def test_upfront_bulk_payment_no_spurious_cn(headers, db):
    async def _r():
        rid, inv = await seed(db, net_payable=70.0, gross=100.0, comm=20.0, upfront=100)
        try:
            r = requests.post(f"{BASE_URL}/api/retailer-payments/bulk", headers=headers,
                              json={"retailer_id": rid, "amount": 80, "payment_mode": "cash"}, timeout=30)
            assert r.status_code == 200, r.text
            cns = await db.retailer_credit_notes.find({"original_invoice_id": inv}).to_list(5)
            assert cns == [], f"Bulk created spurious CN: {[c['amount'] for c in cns]}"
        finally:
            await cleanup(db, rid, inv)
    run(_r())


# Backfill candidates for upfront retailers must use screen payable, not stored final_payable
def test_backfill_candidates_upfront_uses_screen_payable(headers, db):
    async def _r():
        rid, inv = await seed(db, net_payable=70.0, gross=100.0, comm=20.0, upfront=100, paid=80.0)
        try:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            r = requests.get(f"{BASE_URL}/api/retailer-credit-notes/excess-backfill?since={today}",
                             headers=headers, timeout=120)
            assert r.status_code == 200
            ids = [c["invoice_id"] for c in r.json()["candidates"]]
            assert inv not in ids, "Upfront invoice paid exactly the screen payable listed as excess"
        finally:
            await cleanup(db, rid, inv)
    run(_r())


# Bulk regression: clean 0% invoice paid exactly -> no CN, no dup
def test_bulk_payment_clean_invoice_no_cn(headers, db):
    async def _r():
        rid, inv = await seed(db, net_payable=100.0, gross=100.0, comm=0, upfront=0)
        try:
            r = requests.post(f"{BASE_URL}/api/retailer-payments/bulk", headers=headers,
                              json={"retailer_id": rid, "amount": 100, "payment_mode": "cash"}, timeout=30)
            assert r.status_code == 200, r.text
            assert r.json()["total_allocated"] == 100
            cns = await db.retailer_credit_notes.find({"original_invoice_id": inv}).to_list(5)
            assert cns == []
            doc = await db.retailer_invoices.find_one({"id": inv})
            assert doc["paid_amount"] == 100 and doc["status"] == "paid"
        finally:
            await cleanup(db, rid, inv)
    run(_r())


# Bulk on a legacy-drifted invoice already overpaid elsewhere: helper is wired (no crash, <=1 CN)
def test_bulk_payment_with_existing_excess_cn_no_duplicate(headers, db):
    async def _r():
        rid, inv = await seed(db, net_payable=100.0, gross=100.0, comm=0, upfront=0)
        try:
            r = requests.post(f"{BASE_URL}/api/retailer-invoices/{inv}/payment", headers=headers,
                              json={"amount": 120, "payment_mode": "cash"}, timeout=30)
            assert r.status_code == 200 and "excess_credit_note" in r.json()
            r2 = requests.post(f"{BASE_URL}/api/retailer-payments/bulk", headers=headers,
                               json={"retailer_id": rid, "amount": 10, "payment_mode": "cash"}, timeout=30)
            assert r2.status_code == 200, r2.text
            cns = await db.retailer_credit_notes.find({"original_invoice_id": inv}).to_list(5)
            assert len(cns) == 1
        finally:
            await cleanup(db, rid, inv)
    run(_r())


# Backfill POST: CN remarks must be 'Excess Payment' (spec) and result fields present
def test_backfill_post_remarks_and_fields(headers, db):
    async def _r():
        rid, inv = await seed(db, net_payable=100.0, gross=100.0, comm=0, upfront=0, paid=150.0)
        try:
            r = requests.post(f"{BASE_URL}/api/retailer-credit-notes/excess-backfill", headers=headers,
                              json={"invoice_ids": [inv]}, timeout=120)
            assert r.status_code == 200
            row = r.json()["results"][0]
            assert row["status"] == "created" and row["credit_note_number"] and row["credit_note_id"]
            cn = await db.retailer_credit_notes.find_one({"id": row["credit_note_id"]})
            assert cn["amount"] == 50 and cn["pending_amount"] == 50 and cn["source"] == "excess_payment"
            assert cn["remarks"] == "Excess Payment", f"remarks={cn['remarks']!r}"
        finally:
            await cleanup(db, rid, inv)
    run(_r())


# Credit double-count: ₹100 invoice settled by ₹40 CN + ₹60 cash must NOT raise an excess CN
def test_cn_plus_cash_exact_settlement_no_excess_cn(headers, db):
    async def _r():
        rid, inv = await seed(db, net_payable=100.0, gross=100.0, comm=0, upfront=0)
        src_cn_id = str(uuid.uuid4())
        await db.retailer_credit_notes.insert_one({
            "id": src_cn_id, "credit_note_number": f"TEST-CN-{uuid.uuid4().hex[:4]}",
            "retailer_id": rid, "original_invoice_id": inv, "source": "rejection",
            "amount": 40.0, "pending_amount": 40.0, "adjusted_amount": 0, "status": "pending",
            "adjusted_against_invoices": [], "created_at": datetime.now(timezone.utc).isoformat(),
        })
        try:
            r = requests.post(f"{BASE_URL}/api/retailer-invoices/{inv}/payment", headers=headers,
                              json={"amount": 60, "payment_mode": "cash",
                                    "credit_adjustments": [{"credit_note_id": src_cn_id, "amount": 40}]},
                              timeout=30)
            assert r.status_code == 200, r.text
            doc = await db.retailer_invoices.find_one({"id": inv})
            assert doc["status"] == "paid" and doc["final_payable"] == 60
            ex = await db.retailer_credit_notes.find({"original_invoice_id": inv, "source": {"$in": ["excess_payment", "overpayment_on_regeneration"]}}).to_list(5)
            assert ex == [], f"Spurious excess CN (credit double-counted): {[c['amount'] for c in ex]}; body={r.json().get('excess_credit_note')}"
        finally:
            await cleanup(db, rid, inv)
    run(_r())


# Validation / auth
def test_backfill_post_empty_ids_400(headers):
    r = requests.post(f"{BASE_URL}/api/retailer-credit-notes/excess-backfill", headers=headers,
                      json={"invoice_ids": []}, timeout=30)
    assert r.status_code == 400


def test_backfill_non_admin_403():
    t = _login(RETAILER)
    if not t:
        pytest.skip("retailer login failed")
    h = {"Authorization": f"Bearer {t}"}
    assert requests.get(f"{BASE_URL}/api/retailer-credit-notes/excess-backfill", headers=h, timeout=30).status_code == 403
    assert requests.post(f"{BASE_URL}/api/retailer-credit-notes/excess-backfill", headers=h,
                         json={"invoice_ids": ["x"]}, timeout=30).status_code == 403
