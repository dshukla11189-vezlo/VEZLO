# Variable Expense Payments (Record Payment / payment history) regression tests
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")


@pytest.fixture(scope="module")
def client():
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json={"identifier": "admin@freshflow.com", "password": "admin123"})
    if r.status_code != 200:
        pytest.skip(f"login failed {r.status_code}")
    d = r.json()
    tok = d.get("token") or d.get("access_token")
    s.headers.update({"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def created(client):
    ids = []
    yield ids
    for i in ids:
        client.delete(f"{BASE_URL}/api/expenses/variable/{i}")


def _create(client, created, **kw):
    payload = {"date": "2026-01-15", "category": "Miscellaneous", "description": "TEST_payment_flow",
               "amount": 1000, "payment_status": "pending", "paid_by": "Company", "paid_by_type": "company"}
    payload.update(kw)
    r = client.post(f"{BASE_URL}/api/expenses/variable", json=payload)
    assert r.status_code == 200, r.text
    e = r.json()
    created.append(e["id"])
    return e


def _get(client, eid):
    r = client.get(f"{BASE_URL}/api/expenses/variable", params={"from_date": "2026-01-15", "to_date": "2026-01-15"})
    assert r.status_code == 200
    m = [x for x in r.json() if x["id"] == eid]
    assert m, "expense not found in list"
    return m[0]


def _pay(client, eid, amount, mode="Cash", ref=""):
    return client.post(f"{BASE_URL}/api/expenses/variable/{eid}/payments",
                       json={"amount": amount, "payment_date": "2026-01-15", "payment_mode": mode,
                             "reference_number": ref, "remarks": "TEST_"})


class TestUnlocked:
    def test_create_default_unlocked(self, client, created):
        e = _create(client, created)
        assert e["payment_status_locked"] is False
        assert "_id" not in e
        assert _get(client, e["id"])["payment_status_locked"] is False

    def test_lifecycle_partial_then_paid(self, client, created):
        e = _create(client, created)
        r = _pay(client, e["id"], 300)
        assert r.status_code == 200, r.text
        g = _get(client, e["id"])
        assert g["payment_status"] == "partially_paid"
        assert g["paid_amount"] == 300 and g["pending_amount"] == 700
        r = _pay(client, e["id"], 700, "UPI", "UTR123")
        assert r.status_code == 200
        g = _get(client, e["id"])
        assert g["payment_status"] == "paid" and g["pending_amount"] == 0
        assert g["is_settled"] is True
        assert g["last_payment_mode"] == "UPI"
        # list reverse chronological
        lst = client.get(f"{BASE_URL}/api/expenses/variable/{e['id']}/payments").json()
        assert len(lst) == 2
        assert lst[0]["amount"] == 700 and lst[1]["amount"] == 300
        assert all("_id" not in p for p in lst)

    def test_edit_payment_recomputes(self, client, created):
        e = _create(client, created)
        pid = _pay(client, e["id"], 1000).json()["id"]
        assert _get(client, e["id"])["payment_status"] == "paid"
        r = client.put(f"{BASE_URL}/api/expenses/variable-payments/{pid}", json={"amount": 400, "remarks": "edited"})
        assert r.status_code == 200, r.text
        g = _get(client, e["id"])
        assert g["payment_status"] == "partially_paid" and g["paid_amount"] == 400 and g["pending_amount"] == 600
        lst = client.get(f"{BASE_URL}/api/expenses/variable/{e['id']}/payments").json()
        assert lst[0]["remarks"] == "edited" and lst[0]["amount"] == 400
        # edit to non-cash without ref -> 400
        r = client.put(f"{BASE_URL}/api/expenses/variable-payments/{pid}", json={"payment_mode": "Cheque"})
        assert r.status_code == 400

    def test_delete_last_payment_resets_pending(self, client, created):
        e = _create(client, created)
        p1 = _pay(client, e["id"], 200).json()["id"]
        p2 = _pay(client, e["id"], 300).json()["id"]
        assert client.delete(f"{BASE_URL}/api/expenses/variable-payments/{p2}").status_code == 200
        g = _get(client, e["id"])
        assert g["paid_amount"] == 200 and g["payment_status"] == "partially_paid"
        assert client.delete(f"{BASE_URL}/api/expenses/variable-payments/{p1}").status_code == 200
        g = _get(client, e["id"])
        assert g["payment_status"] == "pending" and g["paid_amount"] == 0 and g["pending_amount"] == 1000
        assert g["is_settled"] is False
        assert client.get(f"{BASE_URL}/api/expenses/variable/{e['id']}/payments").json() == []
        assert client.delete(f"{BASE_URL}/api/expenses/variable-payments/{p1}").status_code == 404

    def test_validation(self, client, created):
        e = _create(client, created)
        for mode in ["Bank Transfer", "UPI", "Cheque"]:
            r = _pay(client, e["id"], 100, mode, "")
            assert r.status_code == 400, mode
        assert _pay(client, e["id"], 0).status_code == 400
        assert _pay(client, e["id"], -5).status_code == 400
        assert _pay(client, e["id"], "abc").status_code == 400
        assert _pay(client, "nonexistent-id", 100).status_code == 404
        assert client.get(f"{BASE_URL}/api/expenses/variable/{e['id']}/payments").json() == []

    def test_overpayment_behaviour(self, client, created):
        # Informational: overpayment is allowed? pending goes negative?
        e = _create(client, created)
        r = _pay(client, e["id"], 1500)
        g = _get(client, e["id"])
        print("overpay status", r.status_code, g.get("payment_status"), g.get("pending_amount"))
        assert r.status_code in (200, 400)


class TestLocked:
    def test_locked_status_unchanged(self, client, created):
        e = _create(client, created, payment_status="paid", payment_status_locked=True)
        assert e["payment_status_locked"] is True
        before = _get(client, e["id"])
        r = _pay(client, e["id"], 100)
        assert r.status_code == 200
        g = _get(client, e["id"])
        assert g["payment_status"] == "paid"
        assert g.get("paid_amount") == before.get("paid_amount")
        assert g.get("pending_amount") == before.get("pending_amount")
        pid = r.json()["id"]
        client.put(f"{BASE_URL}/api/expenses/variable-payments/{pid}", json={"amount": 50})
        assert _get(client, e["id"])["payment_status"] == "paid"
        assert client.delete(f"{BASE_URL}/api/expenses/variable-payments/{pid}").status_code == 200
        g = _get(client, e["id"])
        assert g["payment_status"] == "paid"
        assert g.get("is_settled") == before.get("is_settled")

    def test_locked_pending_stays_pending(self, client, created):
        e = _create(client, created, payment_status="pending", payment_status_locked=True)
        _pay(client, e["id"], 1000)
        assert _get(client, e["id"])["payment_status"] == "pending"


class TestLockMigration:
    # NOTE: admin call intentionally NOT executed (data-safety rule: no migrations
    # against shared DB). Idempotency verified by code review ($exists:False filter).

    def test_non_admin_forbidden(self):
        s = requests.Session()
        r = s.post(f"{BASE_URL}/api/auth/login", json={"identifier": "vanitachopade99@gmail.com", "password": "staff123"})
        if r.status_code != 200:
            pytest.skip("staff login failed")
        tok = r.json().get("token") or r.json().get("access_token")
        r = s.post(f"{BASE_URL}/api/expenses/variable/lock-legacy-payment-status",
                   headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 403


# Iter 85: cascade delete + locked parent payment_* fields preserved
class TestIter85Fixes:
    def test_cascade_delete_removes_payments(self, client):
        payload = {"date": "2026-01-15", "category": "Miscellaneous", "description": "TEST_cascade",
                   "amount": 500, "payment_status": "pending", "paid_by": "Company", "paid_by_type": "company"}
        e = client.post(f"{BASE_URL}/api/expenses/variable", json=payload).json()
        _pay(client, e["id"], 100)
        _pay(client, e["id"], 200, "UPI", "U1")
        assert len(client.get(f"{BASE_URL}/api/expenses/variable/{e['id']}/payments").json()) == 2
        assert client.delete(f"{BASE_URL}/api/expenses/variable/{e['id']}").status_code == 200
        r = client.get(f"{BASE_URL}/api/expenses/variable/{e['id']}/payments")
        assert r.status_code == 404 or r.json() == [], r.text
        # direct DB check for orphans
        from pymongo import MongoClient
        from dotenv import dotenv_values
        env = dotenv_values("/app/backend/.env")
        db = MongoClient(env["MONGO_URL"])[env["DB_NAME"]]
        assert db.variable_expense_payments.count_documents({"expense_id": e["id"]}) == 0

    def test_locked_parent_payment_fields_preserved(self, client, created):
        e = _create(client, created, payment_status="paid", payment_status_locked=True,
                    payment_date="2025-06-01", payment_mode="Cheque", payment_reference="CHQ-ORIG")
        before = _get(client, e["id"])
        r = _pay(client, e["id"], 250, "UPI", "UTR-NEW")
        assert r.status_code == 200
        pid = r.json()["id"]
        g = _get(client, e["id"])
        for f in ["payment_date", "payment_mode", "payment_reference", "payment_status", "paid_amount", "pending_amount"]:
            assert g.get(f) == before.get(f), (f, before.get(f), g.get(f))
        assert g.get("last_payment_mode") == "UPI" and g.get("last_payment_amount") == 250
        client.put(f"{BASE_URL}/api/expenses/variable-payments/{pid}", json={"amount": 75, "payment_mode": "Cash", "reference_number": ""})
        g = _get(client, e["id"])
        for f in ["payment_date", "payment_mode", "payment_reference", "payment_status"]:
            assert g.get(f) == before.get(f), f
        assert g.get("last_payment_amount") == 75
        assert client.delete(f"{BASE_URL}/api/expenses/variable-payments/{pid}").status_code == 200
        g = _get(client, e["id"])
        for f in ["payment_date", "payment_mode", "payment_reference", "payment_status", "paid_amount", "pending_amount"]:
            assert g.get(f) == before.get(f), f
        print("locked last_payment_* after delete:", g.get("last_payment_amount"), g.get("last_payment_mode"))

    def test_unlocked_updates_parent_payment_fields(self, client, created):
        e = _create(client, created)
        _pay(client, e["id"], 1000, "Bank Transfer", "NEFT9")
        g = _get(client, e["id"])
        assert g["payment_mode"] == "Bank Transfer" and g["payment_reference"] == "NEFT9"
        assert g["payment_status"] == "paid"
