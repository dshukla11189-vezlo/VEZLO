"""
Iteration 96 re-verification of Excess-payment CN fixes:
backfill excess calc (30 not 60), backfill created->updated idempotency,
retailer-portal /summary/{retailer_id} authorization (own=200, other=403),
admin/staff/field_team access. Seeds TEST- docs in Mongo and cleans by id.
"""
import os
import uuid
import asyncio
import pytest
import requests
from datetime import datetime, timezone
from motor.motor_asyncio import AsyncIOMotorClient

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
ADMIN = ("admin@freshflow.com", "admin123")
RETAILER = ("jameel@gmail.com", "retailer123")
RETAILER2 = ("sunil@gmail.com", "retailer123")
STAFF = ("vanitachopade99@gmail.com", "staff123")
FIELD = ("ayaz.shaikh2025@gmail.com", "fieldteam123")


def _login(creds):
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"identifier": creds[0], "password": creds[1]}, timeout=30)
    if r.status_code != 200:
        return None, None
    j = r.json()
    tok = j.get("access_token") or j.get("token")
    user = j.get("user") or {}
    return tok, user.get("id") or user.get("user_id")


def _h(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def admin_h():
    t, _ = _login(ADMIN)
    if not t:
        pytest.skip("admin login failed")
    return _h(t)


@pytest.fixture(scope="module")
def db():
    return AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


async def seed(db, *, net_payable, gross, comm, upfront, paid):
    rid = f"TEST-RET-{uuid.uuid4().hex[:8]}"
    inv_id = str(uuid.uuid4())
    name = "TEST_Iter96 Retailer"
    await db.users.insert_one({"id": rid, "role": "retailer", "name": name, "company_name": name,
                               "commission_percentage": comm, "upfront_collection_percentage": upfront,
                               "status": "active"})
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    await db.retailer_invoices.insert_one({
        "id": inv_id, "invoice_number": f"TEST-INV-{uuid.uuid4().hex[:6].upper()}",
        "retailer_id": rid, "retailer_name": name, "invoice_date": today, "items": [],
        "dispatch_ids": [], "gross_value": gross, "commission_percentage": comm,
        "net_payable": net_payable, "final_payable": net_payable, "total_credit_adjusted": 0,
        "paid_amount": paid, "remaining_amount": max(0, net_payable - paid),
        "status": "paid" if paid >= net_payable else "pending",
        "payment_status": "paid" if paid >= net_payable else "pending",
        "credit_note_adjustments": [], "created_at": datetime.now(timezone.utc).isoformat()})
    return rid, inv_id


async def cleanup(db, rid, inv_id):
    await db.users.delete_one({"id": rid})
    await db.retailer_invoices.delete_one({"id": inv_id})
    await db.retailer_credit_notes.delete_many({"original_invoice_id": inv_id})


# Backfill GET: non-upfront 100 paid 130 -> excess 30 (not 60); upfront paid 80 on gross 100/comm20 absent
def test_backfill_get_excess_amounts(admin_h, db):
    async def _r():
        r1, i1 = await seed(db, net_payable=100.0, gross=100.0, comm=0, upfront=0, paid=130.0)
        r2, i2 = await seed(db, net_payable=70.0, gross=100.0, comm=20.0, upfront=100, paid=80.0)
        try:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            r = requests.get(f"{BASE_URL}/api/retailer-credit-notes/excess-backfill?since={today}",
                             headers=admin_h, timeout=120)
            assert r.status_code == 200
            by_id = {c["invoice_id"]: c for c in r.json()["candidates"]}
            assert i1 in by_id
            assert by_id[i1]["excess_amount"] == 30, by_id[i1]
            assert by_id[i1]["final_payable"] == 100
            assert i2 not in by_id
        finally:
            await cleanup(db, r1, i1)
            await cleanup(db, r2, i2)
    run(_r())


# Backfill POST: created then updated with same CN id, remarks 'Excess Payment', single CN
def test_backfill_post_created_then_updated(admin_h, db):
    async def _r():
        rid, inv = await seed(db, net_payable=100.0, gross=100.0, comm=0, upfront=0, paid=130.0)
        try:
            url = f"{BASE_URL}/api/retailer-credit-notes/excess-backfill"
            a = requests.post(url, headers=admin_h, json={"invoice_ids": [inv]}, timeout=60).json()["results"][0]
            assert a["status"] == "created" and a["excess_amount"] == 30
            cn = await db.retailer_credit_notes.find_one({"id": a["credit_note_id"]})
            assert cn["remarks"] == "Excess Payment" and cn["amount"] == 30
            b = requests.post(url, headers=admin_h, json={"invoice_ids": [inv]}, timeout=60).json()["results"][0]
            assert b["status"] == "updated", b
            assert b["credit_note_id"] == a["credit_note_id"]
            n = await db.retailer_credit_notes.count_documents({"original_invoice_id": inv})
            assert n == 1
            # after CN created, candidate list must not list it again
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            g = requests.get(f"{url}?since={today}", headers=admin_h, timeout=120).json()
            assert inv not in [c["invoice_id"] for c in g["candidates"]]
        finally:
            await cleanup(db, rid, inv)
    run(_r())


# Retailer portal summary authorization
def test_retailer_summary_own_200_other_403(db):
    t, uid = _login(RETAILER)
    if not t or not uid:
        pytest.skip("retailer login failed")
    other_doc = run(db.users.find_one({"role": "retailer", "id": {"$ne": uid}}, {"_id": 0, "id": 1}))
    uid2 = other_doc["id"]
    own = requests.get(f"{BASE_URL}/api/retailer-credit-notes/summary/{uid}", headers=_h(t), timeout=30)
    assert own.status_code == 200, own.text
    other = requests.get(f"{BASE_URL}/api/retailer-credit-notes/summary/{uid2}", headers=_h(t), timeout=30)
    assert other.status_code == 403


@pytest.mark.parametrize("creds", [ADMIN, STAFF, FIELD])
def test_summary_privileged_roles_200(creds):
    t, _ = _login(creds)
    _, uid = _login(RETAILER)
    if not t or not uid:
        pytest.skip(f"login failed for {creds[0]}")
    r = requests.get(f"{BASE_URL}/api/retailer-credit-notes/summary/{uid}", headers=_h(t), timeout=30)
    assert r.status_code == 200, r.text
