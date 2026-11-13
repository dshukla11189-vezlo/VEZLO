# Fixed Expense Payments (Record Payment / payment history) regression tests
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")


@pytest.fixture(scope="module")
def client():
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login",
               json={"identifier": "admin@freshflow.com", "password": "admin123"})
    if r.status_code != 200:
        pytest.skip(f"login failed {r.status_code}")
    tok = r.json().get("token") or r.json().get("access_token")
    s.headers.update({"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def created(client):
    ids = []
    yield ids
    for i in ids:
        client.delete(f"{BASE_URL}/api/expenses/fixed/{i}")


def _create(client, created, **kw):
    payload = {"date": "2026-01-15", "month": 1, "year": 2026, "category": "Rent",
               "description": "TEST_FIX_PAY", "amount": 1000, "due_date": 15,
               "status": "Pending", "payment_mode": "", "payment_reference": "",
               "is_recurring": False, "paid_by": "Company", "paid_by_type": "company",
               "is_settled": False, "vendor": "Test", "invoice_number": ""}
    payload.update(kw)
    r = client.post(f"{BASE_URL}/api/expenses/fixed", json=payload)
    assert r.status_code == 200, r.text
    e = r.json()
    created.append(e["id"])
    return e


def _get(client, eid):
    r = client.get(f"{BASE_URL}/api/expenses/fixed",
                   params={"from_date": "2026-01-15", "to_date": "2026-01-15"})
    assert r.status_code == 200
    m = [x for x in r.json() if x["id"] == eid]
    assert m, "expense not found in list"
    return m[0]


def _pay(client, eid, amount, mode="Cash", ref=""):
    return client.post(f"{BASE_URL}/api/expenses/fixed/{eid}/payments",
                       json={"amount": amount, "payment_date": "2026-01-15",
                             "payment_mode": mode, "reference_number": ref,
                             "remarks": "TEST_FIX"})


class TestUnlocked:
    def test_create_default_unlocked(self, client, created):
        e = _create(client, created)
        assert e["payment_status_locked"] is False

    def test_full_lifecycle(self, client, created):
        e = _create(client, created, amount=1000)
        # partial
        r = _pay(client, e["id"], 400)
        assert r.status_code == 200, r.text
        g = _get(client, e["id"])
        assert g["status"] == "Partially Paid"
        assert g["payment_status"] == "partially_paid"
        assert g["paid_amount"] == 400
        assert g["pending_amount"] == 600
        assert g["is_settled"] is False
        # final
        r = _pay(client, e["id"], 600)
        assert r.status_code == 200, r.text
        g = _get(client, e["id"])
        assert g["status"] == "Paid"
        assert g["payment_status"] == "paid"
        assert g["paid_amount"] == 1000
        assert g["pending_amount"] == 0
        assert g["is_settled"] is True

    def test_delete_last_payment_resets_status(self, client, created):
        e = _create(client, created, amount=500)
        r = _pay(client, e["id"], 500)
        pid = r.json()["id"]
        r = client.delete(f"{BASE_URL}/api/expenses/fixed-payments/{pid}")
        assert r.status_code == 200
        g = _get(client, e["id"])
        assert g["status"] == "Pending"
        assert g["payment_status"] == "pending"
        assert g["paid_amount"] == 0
        assert g["pending_amount"] == 500
        assert g["last_payment_date"] is None

    def test_edit_payment_recomputes(self, client, created):
        e = _create(client, created, amount=1000)
        r = _pay(client, e["id"], 200)
        pid = r.json()["id"]
        r = client.put(f"{BASE_URL}/api/expenses/fixed-payments/{pid}",
                       json={"amount": 1000, "payment_date": "2026-01-15",
                             "payment_mode": "Cash", "reference_number": "", "remarks": ""})
        assert r.status_code == 200
        g = _get(client, e["id"])
        assert g["status"] == "Paid"
        assert g["paid_amount"] == 1000

    def test_non_cash_requires_reference(self, client, created):
        e = _create(client, created, amount=500)
        r = _pay(client, e["id"], 200, mode="UPI", ref="")
        assert r.status_code == 400


class TestLockedHistorical:
    def test_locked_row_status_preserved(self, client):
        # Pick any locked legacy expense from the DB.
        r = client.get(f"{BASE_URL}/api/expenses/fixed", params={"month": 9, "year": 2026})
        assert r.status_code == 200
        rows = [x for x in r.json() if x.get("payment_status_locked")]
        if not rows:
            pytest.skip("no locked fixed expense available")
        exp = rows[0]
        eid = exp["id"]
        before = {k: exp.get(k) for k in ("status", "is_settled", "payment_date", "paid_amount")}

        r = client.post(f"{BASE_URL}/api/expenses/fixed/{eid}/payments",
                        json={"amount": 1, "payment_date": "2026-09-05",
                              "payment_mode": "Cash", "reference_number": "",
                              "remarks": "TEST_locked_retro"})
        assert r.status_code == 200
        pid = r.json()["id"]
        try:
            r = client.get(f"{BASE_URL}/api/expenses/fixed", params={"month": 9, "year": 2026})
            after = next(x for x in r.json() if x["id"] == eid)
            for k, v in before.items():
                assert after.get(k) == v, f"locked field {k} changed: {v} -> {after.get(k)}"
            assert after.get("last_payment_date") == "2026-09-05"  # helper updated
        finally:
            client.delete(f"{BASE_URL}/api/expenses/fixed-payments/{pid}")


class TestBatchPaymentsEndpoint:
    def test_range_filter(self, client, created):
        e = _create(client, created, amount=500)
        _pay(client, e["id"], 100)
        _pay(client, e["id"], 100)
        r = client.get(f"{BASE_URL}/api/expenses/fixed-payments",
                       params={"from_date": "2026-01-15", "to_date": "2026-01-15"})
        assert r.status_code == 200
        pays = r.json()
        # at least the 2 we just added
        ours = [p for p in pays if p["expense_id"] == e["id"]]
        assert len(ours) == 2


class TestCascadeDelete:
    def test_delete_expense_removes_payments(self, client, created):
        e = _create(client, created, amount=500)
        _pay(client, e["id"], 200)
        # remove from the fixture's cleanup list so this test owns the deletion
        created.remove(e["id"])
        r = client.delete(f"{BASE_URL}/api/expenses/fixed/{e['id']}")
        assert r.status_code == 200
        r = client.get(f"{BASE_URL}/api/expenses/fixed/{e['id']}/payments")
        # parent gone but endpoint still returns empty list
        assert r.status_code == 200
        assert r.json() == []
