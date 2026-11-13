# Iter86 extra: Fixed expense payment edge cases + locked edit/delete freeze + Mark Paid regression + batch endpoints
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")


@pytest.fixture(scope="module")
def client():
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json={"identifier": "admin@freshflow.com", "password": "admin123"})
    if r.status_code != 200:
        pytest.skip("login failed")
    s.headers.update({"Authorization": f"Bearer {r.json().get('access_token') or r.json().get('token')}"})
    return s


@pytest.fixture(scope="module")
def created(client):
    ids = []
    yield ids
    for i in ids:
        client.delete(f"{BASE_URL}/api/expenses/fixed/{i}")


def _create(client, created, amount=1000, date="2026-09-15"):
    r = client.post(f"{BASE_URL}/api/expenses/fixed", json={
        "category": "Rent", "description": "TEST_iter86_fixed", "amount": amount,
        "date": date, "month": int(date[5:7]), "year": int(date[:4]),
        "status": "Pending", "paid_by_type": "company"})
    assert r.status_code == 200
    created.append(r.json()["id"])
    return r.json()


def _get(client, eid, date="2026-09-15"):
    r = client.get(f"{BASE_URL}/api/expenses/fixed", params={"from_date": date[:8] + "01", "to_date": date[:8] + "28"})
    return next(e for e in r.json() if e["id"] == eid)


class TestFixedPaymentEdges:
    def test_404_unknown_expense(self, client):
        r = client.post(f"{BASE_URL}/api/expenses/fixed/does-not-exist/payments", json={"amount": 10, "payment_mode": "Cash"})
        assert r.status_code == 404

    def test_invalid_amounts(self, client, created):
        e = _create(client, created)
        for amt in [0, -5, "abc"]:
            r = client.post(f"{BASE_URL}/api/expenses/fixed/{e['id']}/payments", json={"amount": amt, "payment_mode": "Cash"})
            assert r.status_code == 400, (amt, r.text)

    @pytest.mark.parametrize("mode", ["Bank Transfer", "UPI", "Cheque"])
    def test_noncash_requires_ref(self, client, created, mode):
        e = _create(client, created)
        r = client.post(f"{BASE_URL}/api/expenses/fixed/{e['id']}/payments", json={"amount": 10, "payment_mode": mode})
        assert r.status_code == 400
        assert "Transaction reference is required" in r.json()["detail"]

    def test_edit_to_noncash_without_ref_rejected(self, client, created):
        e = _create(client, created)
        p = client.post(f"{BASE_URL}/api/expenses/fixed/{e['id']}/payments", json={"amount": 100, "payment_mode": "Cash"}).json()
        r = client.put(f"{BASE_URL}/api/expenses/fixed-payments/{p['id']}", json={"payment_mode": "UPI"})
        assert r.status_code == 400

    def test_overpay_and_legacy_status_sync(self, client, created):
        e = _create(client, created, amount=500)
        client.post(f"{BASE_URL}/api/expenses/fixed/{e['id']}/payments", json={"amount": 200, "payment_mode": "Cash"})
        g = _get(client, e["id"])
        assert g["status"] == "Partially Paid" and g["payment_status"] == "partially_paid"
        assert g["paid_amount"] == 200 and g["pending_amount"] == 300 and g["is_settled"] is False
        client.post(f"{BASE_URL}/api/expenses/fixed/{e['id']}/payments", json={"amount": 300, "payment_mode": "UPI", "reference_number": "UTR1"})
        g = _get(client, e["id"])
        assert g["status"] == "Paid" and g["is_settled"] is True and g["pending_amount"] == 0
        assert g["payment_mode"] == "UPI" and g["payment_reference"] == "UTR1"

    def test_mark_paid_regression_unlocked(self, client, created):
        e = _create(client, created)
        r = client.put(f"{BASE_URL}/api/expenses/fixed/{e['id']}", json={"status": "Paid", "payment_date": "2026-09-16", "payment_mode": "Cash"})
        assert r.status_code == 200
        assert _get(client, e["id"])["status"] == "Paid"

    def test_batch_variable_payments(self, client):
        r = client.get(f"{BASE_URL}/api/expenses/variable-payments", params={"from_date": "2026-01-01", "to_date": "2026-12-31"})
        assert r.status_code == 200 and isinstance(r.json(), list)
        r2 = client.get(f"{BASE_URL}/api/expenses/variable-payments", params={"from_date": "1990-01-01", "to_date": "1990-01-02"})
        assert r2.status_code == 200 and r2.json() == []

    def test_batch_fixed_last_day_of_range(self, client, created):
        # expense dated on to_date must be included
        e = _create(client, created, date="2026-10-31")
        client.post(f"{BASE_URL}/api/expenses/fixed/{e['id']}/payments", json={"amount": 50, "payment_mode": "Cash"})
        r = client.get(f"{BASE_URL}/api/expenses/fixed-payments", params={"from_date": "2026-10-01", "to_date": "2026-10-31"})
        assert any(p["expense_id"] == e["id"] for p in r.json())


class TestLockedFrozenOnEditDelete:
    def test_locked_edit_delete_frozen(self, client):
        r = client.get(f"{BASE_URL}/api/expenses/fixed", params={"from_date": "2026-09-01", "to_date": "2026-11-30"})
        locked = [e for e in r.json() if e.get("payment_status_locked") and e.get("amount", 0) > 0]
        if not locked:
            pytest.skip("no locked rows")
        e = locked[0]
        keys = ["status", "is_settled", "paid_amount", "payment_date", "payment_status", "pending_amount", "payment_mode"]
        before = {k: e.get(k) for k in keys}
        p = client.post(f"{BASE_URL}/api/expenses/fixed/{e['id']}/payments", json={"amount": 1, "payment_mode": "Cash", "remarks": "TEST_iter86"}).json()
        try:
            client.put(f"{BASE_URL}/api/expenses/fixed-payments/{p['id']}", json={"amount": 2, "payment_mode": "UPI", "reference_number": "TEST_REF"})
            g = next(x for x in client.get(f"{BASE_URL}/api/expenses/fixed", params={"from_date": "2026-09-01", "to_date": "2026-11-30"}).json() if x["id"] == e["id"])
            assert {k: g.get(k) for k in keys} == before
            assert g["last_payment_amount"] == 2 and g["last_payment_mode"] == "UPI"
        finally:
            client.delete(f"{BASE_URL}/api/expenses/fixed-payments/{p['id']}")
        g = next(x for x in client.get(f"{BASE_URL}/api/expenses/fixed", params={"from_date": "2026-09-01", "to_date": "2026-11-30"}).json() if x["id"] == e["id"])
        assert {k: g.get(k) for k in keys} == before
