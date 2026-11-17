# Credit Note cleanup feature set: created_at ISO, from-excess 409 block, row-level delete, cleanup-bogus removal, migration
import os
import uuid
import asyncio
import pytest
import requests
from datetime import datetime, timezone
from motor.motor_asyncio import AsyncIOMotorClient

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.environ.get("DB_NAME", "test_database")
RETAILER_EMAIL = "jameel@gmail.com"


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) if False else asyncio.run(coro)


async def _db_op(fn):
    client = AsyncIOMotorClient(MONGO_URL)
    try:
        return await fn(client[DB_NAME])
    finally:
        client.close()


def db_call(fn):
    return asyncio.run(_db_op(fn))


@pytest.fixture(scope="module")
def admin():
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json={"identifier": "admin@freshflow.com", "password": "admin123"})
    if r.status_code != 200:
        pytest.skip(f"admin login failed {r.status_code} {r.text[:200]}")
    tok = r.json().get("access_token") or r.json().get("token")
    s.headers.update({"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def retailer_id():
    u = db_call(lambda db: db.users.find_one({"email": RETAILER_EMAIL}, {"_id": 0, "id": 1}))
    assert u
    return u["id"]


@pytest.fixture(scope="module")
def tracker():
    t = {"invoices": [], "cns": []}
    yield t
    async def cleanup(db):
        if t["cns"]:
            await db.retailer_credit_notes.delete_many({"id": {"$in": t["cns"]}})
        if t["invoices"]:
            await db.retailer_credit_notes.delete_many({"original_invoice_id": {"$in": t["invoices"]}})
            await db.retailer_invoices.delete_many({"id": {"$in": t["invoices"]}})
    db_call(cleanup)


def make_invoice(retailer_id, tracker):
    inv_id = str(uuid.uuid4())
    doc = {
        "id": inv_id, "invoice_number": f"TEST_INV_{inv_id[:6]}", "retailer_id": retailer_id,
        "net_payable": 100.0, "final_payable": 100.0, "paid_amount": 150.0, "status": "paid",
        "invoice_date": datetime.now(timezone.utc).isoformat(), "items": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    db_call(lambda db: db.retailer_invoices.insert_one(doc))
    tracker["invoices"].append(inv_id)
    return inv_id


def get_cn(cn_id):
    return db_call(lambda db: db.retailer_credit_notes.find_one({"id": cn_id}, {"_id": 0}))


def get_inv(inv_id):
    return db_call(lambda db: db.retailer_invoices.find_one({"id": inv_id}, {"_id": 0}))


class TestCreatedAtIso:
    def test_rejection_cn_created_at_is_string(self, admin, retailer_id, tracker):
        inv = make_invoice(retailer_id, tracker)
        r = admin.post(f"{BASE_URL}/api/retailer-credit-notes", json={
            "original_invoice_id": inv, "retailer_id": retailer_id, "amount": 50, "remarks": "TEST_rej"})
        assert r.status_code == 200, r.text
        cn = r.json()["credit_note"]
        tracker["cns"].append(cn["id"])
        db_cn = get_cn(cn["id"])
        assert isinstance(db_cn["created_at"], str)
        datetime.fromisoformat(db_cn["created_at"])

    def test_excess_cn_created_at_string_and_flags(self, admin, retailer_id, tracker):
        inv = make_invoice(retailer_id, tracker)
        r = admin.post(f"{BASE_URL}/api/retailer-credit-notes/from-excess", json={"invoice_id": inv, "excess_amount": 50})
        assert r.status_code == 200, r.text
        cn = r.json()["credit_note"]
        tracker["cns"].append(cn["id"])
        db_cn = get_cn(cn["id"])
        assert isinstance(db_cn["created_at"], str)
        assert db_cn["source"] == "excess_payment"
        assert db_cn["remarks"] == "Excess Payment"
        i = get_inv(inv)
        assert i["has_excess_credit_note"] is True and i["excess_credit_note_id"] == cn["id"]


class TestFromExcessBlock:
    def test_second_call_returns_409(self, admin, retailer_id, tracker):
        inv = make_invoice(retailer_id, tracker)
        r1 = admin.post(f"{BASE_URL}/api/retailer-credit-notes/from-excess", json={"invoice_id": inv, "excess_amount": 50})
        assert r1.status_code == 200
        tracker["cns"].append(r1.json()["credit_note"]["id"])
        r2 = admin.post(f"{BASE_URL}/api/retailer-credit-notes/from-excess", json={"invoice_id": inv, "excess_amount": 25})
        assert r2.status_code == 409, r2.text
        d = r2.json()["detail"]
        for k in ["credit_note_number", "amount", "created_at", "original_invoice_number", "message"]:
            assert k in d
        assert isinstance(d["created_at"], str)
        assert d["amount"] == 50
        cnt = db_call(lambda db: db.retailer_credit_notes.count_documents({"original_invoice_id": inv}))
        assert cnt == 1

    def test_blocked_by_overpayment_on_regeneration(self, admin, retailer_id, tracker):
        inv = make_invoice(retailer_id, tracker)
        cn_id = str(uuid.uuid4())
        doc = {"id": cn_id, "credit_note_number": "TEST_CN_OVP", "retailer_id": retailer_id,
               "original_invoice_id": inv, "original_invoice_number": "TEST_INV", "amount": 30,
               "adjusted_amount": 0, "pending_amount": 30, "status": "pending",
               "source": "overpayment_on_regeneration", "remarks": "Excess Payment",
               "created_at": datetime.now(timezone.utc)}  # BSON Date on purpose -> endpoint must stringify
        db_call(lambda db: db.retailer_credit_notes.insert_one(doc))
        tracker["cns"].append(cn_id)
        r = admin.post(f"{BASE_URL}/api/retailer-credit-notes/from-excess", json={"invoice_id": inv, "excess_amount": 10})
        assert r.status_code == 409, r.text
        d = r.json()["detail"]
        assert d["credit_note_number"] == "TEST_CN_OVP"
        assert isinstance(d["created_at"], str)


class TestDelete:
    def test_delete_excess_cn_clears_invoice_flags(self, admin, retailer_id, tracker):
        inv = make_invoice(retailer_id, tracker)
        r = admin.post(f"{BASE_URL}/api/retailer-credit-notes/from-excess", json={"invoice_id": inv, "excess_amount": 40})
        cn_id = r.json()["credit_note"]["id"]
        tracker["cns"].append(cn_id)
        d = admin.delete(f"{BASE_URL}/api/retailer-credit-notes/{cn_id}")
        assert d.status_code == 200, d.text
        assert get_cn(cn_id) is None
        i = get_inv(inv)
        assert i["has_excess_credit_note"] is False
        assert "excess_credit_note_id" not in i
        # After delete, a new excess CN can be created again
        r2 = admin.post(f"{BASE_URL}/api/retailer-credit-notes/from-excess", json={"invoice_id": inv, "excess_amount": 40})
        assert r2.status_code == 200
        tracker["cns"].append(r2.json()["credit_note"]["id"])

    def test_delete_overpayment_cn_clears_flags(self, admin, retailer_id, tracker):
        inv = make_invoice(retailer_id, tracker)
        cn_id = str(uuid.uuid4())
        db_call(lambda db: db.retailer_credit_notes.insert_one({
            "id": cn_id, "credit_note_number": "TEST_CN_OVP2", "retailer_id": retailer_id, "original_invoice_id": inv,
            "amount": 20, "adjusted_amount": 0, "pending_amount": 20, "status": "pending",
            "source": "overpayment_on_regeneration", "created_at": datetime.now(timezone.utc).isoformat()}))
        db_call(lambda db: db.retailer_invoices.update_one({"id": inv}, {"$set": {"has_excess_credit_note": True, "excess_credit_note_id": cn_id}}))
        tracker["cns"].append(cn_id)
        d = admin.delete(f"{BASE_URL}/api/retailer-credit-notes/{cn_id}")
        assert d.status_code == 200, d.text
        i = get_inv(inv)
        assert i["has_excess_credit_note"] is False and "excess_credit_note_id" not in i

    def test_delete_rejection_cn_clears_has_credit_note(self, admin, retailer_id, tracker):
        inv = make_invoice(retailer_id, tracker)
        r = admin.post(f"{BASE_URL}/api/retailer-credit-notes", json={
            "original_invoice_id": inv, "retailer_id": retailer_id, "amount": 50})
        cn_id = r.json()["credit_note"]["id"]
        tracker["cns"].append(cn_id)
        assert get_inv(inv)["has_credit_note"] is True
        d = admin.delete(f"{BASE_URL}/api/retailer-credit-notes/{cn_id}")
        assert d.status_code == 200
        assert get_cn(cn_id) is None
        assert get_inv(inv)["has_credit_note"] is False

    @pytest.mark.parametrize("status,adj", [("pending", 5), ("partial", 5), ("adjusted", 20), ("partial", 0)])
    def test_delete_blocked(self, admin, retailer_id, tracker, status, adj):
        cn_id = str(uuid.uuid4())
        db_call(lambda db: db.retailer_credit_notes.insert_one({
            "id": cn_id, "credit_note_number": "TEST_CN_BLK", "retailer_id": retailer_id,
            "original_invoice_id": "TEST_none", "amount": 20, "adjusted_amount": adj,
            "pending_amount": 20 - adj, "status": status, "source": "excess_payment",
            "created_at": datetime.now(timezone.utc).isoformat()}))
        tracker["cns"].append(cn_id)
        d = admin.delete(f"{BASE_URL}/api/retailer-credit-notes/{cn_id}")
        assert d.status_code == 400, d.text
        assert get_cn(cn_id) is not None

    def test_delete_404(self, admin):
        d = admin.delete(f"{BASE_URL}/api/retailer-credit-notes/TEST_nonexistent")
        assert d.status_code == 404


class TestRemovedAndMigration:
    def test_cleanup_bogus_removed(self, admin):
        r = admin.post(f"{BASE_URL}/api/retailer-credit-notes/cleanup-bogus-reconciliation", json={})
        assert r.status_code in (404, 405), r.status_code

    def test_no_bson_dates_in_created_at(self):
        n = db_call(lambda db: db.retailer_credit_notes.count_documents({
            "created_at": {"$type": "date"}, "credit_note_number": {"$not": {"$regex": "^TEST_"}}}))
        assert n == 0
