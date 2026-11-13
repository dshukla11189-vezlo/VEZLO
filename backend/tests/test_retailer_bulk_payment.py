# Retailer bulk-payment + retailer-advance regression tests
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
    tok = r.json()["token"]
    s.headers.update({"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def retailer_with_pending(client):
    """Find any retailer with multiple pending invoices in the DB."""
    r = client.get(f"{BASE_URL}/api/retailer-invoices", params={"status": "pending", "limit": 200})
    assert r.status_code == 200
    from collections import Counter
    counts = Counter(inv["retailer_id"] for inv in r.json())
    for rid, n in counts.most_common(20):
        if n >= 3:
            return rid
    pytest.skip("No retailer with 3+ pending invoices available for tests")


class TestBulkPreview:
    def test_returns_allocations_oldest_first(self, client, retailer_with_pending):
        r = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview",
                        json={"retailer_id": retailer_with_pending, "amount": 1000})
        assert r.status_code == 200
        plan = r.json()
        dates = [a["invoice_date"] for a in plan["allocations"]]
        assert dates == sorted(dates), "allocations must be oldest first"
        assert plan["total_pending"] > 0
        assert plan["pending_invoice_count"] >= 1

    def test_overflow_returned(self, client, retailer_with_pending):
        pending = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview",
                              json={"retailer_id": retailer_with_pending, "amount": 0}).json()["total_pending"]
        r = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview",
                        json={"retailer_id": retailer_with_pending, "amount": pending + 500})
        plan = r.json()
        assert abs(plan["overflow"] - 500) < 0.02

    def test_zero_amount_still_lists_header(self, client, retailer_with_pending):
        r = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview",
                        json={"retailer_id": retailer_with_pending, "amount": 0})
        plan = r.json()
        assert plan["allocations"] == []
        assert plan["total_pending"] > 0  # header value


class TestBulkCommit:
    @pytest.fixture(scope="class")
    def state(self):
        return {}

    def test_commit_small_amount(self, client, retailer_with_pending, state):
        pre = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview",
                          json={"retailer_id": retailer_with_pending, "amount": 500}).json()
        amount_to_pay = min(500, pre["total_pending"] - 100)  # stay below pending
        r = client.post(f"{BASE_URL}/api/retailer-payments/bulk",
                        json={"retailer_id": retailer_with_pending,
                              "amount": amount_to_pay,
                              "payment_date": "2026-11-13",
                              "payment_mode": "cash",
                              "remarks": "pytest small bulk"})
        assert r.status_code == 200, r.text
        res = r.json()
        state["bulk_id"] = res["bulk_payment_id"]
        state["allocations"] = res["allocations"]
        state["retailer_id"] = retailer_with_pending
        assert res["overflow"] == 0
        assert res["advance_id"] is None
        assert len(res["allocations"]) >= 1
        # All allocation rows have bulk_payment_id and is_bulk true
        for a in res["allocations"]:
            pays = client.get(f"{BASE_URL}/api/retailer-payments",
                              params={"retailer_id": retailer_with_pending}).json()
            matches = [p for p in pays if p["id"] == a["id"]]
            assert matches, "created payment not found in list"
            assert matches[0].get("is_bulk") is True
            assert matches[0].get("bulk_payment_id") == state["bulk_id"]

    def test_invoice_status_updated(self, client, state):
        for alloc in state["allocations"]:
            r = client.get(f"{BASE_URL}/api/retailer-invoices", params={"limit": 1000})
            inv = next((x for x in r.json() if x["id"] == alloc["invoice_id"]), None)
            if inv:
                assert abs(inv["paid_amount"] - alloc["new_paid"]) < 0.02
                assert inv["status"] == alloc["new_status"]

    def test_cleanup_delete_each(self, client, state):
        # Regular delete reverts invoice status
        for alloc in state["allocations"]:
            r = client.delete(f"{BASE_URL}/api/retailer-payments/{alloc['id']}")
            assert r.status_code == 200
            assert r.json().get("advance_id") is None


class TestOverflowCreatesAdvance:
    def test_commit_with_overflow(self, client, retailer_with_pending):
        pre = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview",
                          json={"retailer_id": retailer_with_pending, "amount": 0}).json()
        overpay_by = 250
        amount = pre["total_pending"] + overpay_by
        if amount <= 0:
            pytest.skip("No pending")
        r = client.post(f"{BASE_URL}/api/retailer-payments/bulk",
                        json={"retailer_id": retailer_with_pending,
                              "amount": amount,
                              "payment_date": "2026-11-13",
                              "payment_mode": "upi",
                              "reference_number": "PYTEST_OVERFLOW",
                              "remarks": "pytest overflow test"})
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["advance_id"] is not None
        assert abs(res["overflow"] - overpay_by) < 0.05
        try:
            # Advance appears in list
            r2 = client.get(f"{BASE_URL}/api/retailer-advances",
                            params={"retailer_id": retailer_with_pending})
            advances = [a for a in r2.json() if a["id"] == res["advance_id"]]
            assert len(advances) == 1
            assert advances[0]["source"] == "bulk_payment_overflow"
            assert advances[0]["source_ref"] == res["bulk_payment_id"]
            assert abs(advances[0]["amount"] - overpay_by) < 0.05
            assert advances[0]["remaining_amount"] == advances[0]["amount"]
            assert advances[0]["status"] == "available"
        finally:
            # cleanup: delete all allocation payments and the advance
            for alloc in res["allocations"]:
                client.delete(f"{BASE_URL}/api/retailer-payments/{alloc['id']}")
            client.delete(f"{BASE_URL}/api/retailer-advances/{res['advance_id']}")


class TestConvertToAdvanceOnDelete:
    def test_delete_with_convert_flag_creates_advance(self, client, retailer_with_pending):
        # Make a small bulk first
        pre = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview",
                          json={"retailer_id": retailer_with_pending, "amount": 200}).json()
        if pre["total_pending"] < 200:
            pytest.skip("no pending")
        r = client.post(f"{BASE_URL}/api/retailer-payments/bulk",
                        json={"retailer_id": retailer_with_pending, "amount": 200,
                              "payment_date": "2026-11-13",
                              "payment_mode": "cash",
                              "remarks": "pytest convert test"})
        assert r.status_code == 200
        alloc_id = r.json()["allocations"][0]["id"]
        alloc_amount = r.json()["allocations"][0]["allocated"]
        # Delete with convert_to_advance=true
        try:
            r = client.delete(f"{BASE_URL}/api/retailer-payments/{alloc_id}?convert_to_advance=true")
            assert r.status_code == 200
            adv_id = r.json().get("advance_id")
            assert adv_id is not None
            r2 = client.get(f"{BASE_URL}/api/retailer-advances",
                            params={"retailer_id": retailer_with_pending})
            adv = next((a for a in r2.json() if a["id"] == adv_id), None)
            assert adv is not None
            assert adv["source"] == "allocation_deleted"
            assert abs(adv["amount"] - alloc_amount) < 0.02
            client.delete(f"{BASE_URL}/api/retailer-advances/{adv_id}")
        finally:
            # Delete remaining allocations from this bulk
            for a in r.json().get("allocations", []):
                client.delete(f"{BASE_URL}/api/retailer-payments/{a['id']}")


class TestValidation:
    def test_non_cash_requires_reference(self, client, retailer_with_pending):
        r = client.post(f"{BASE_URL}/api/retailer-payments/bulk",
                        json={"retailer_id": retailer_with_pending, "amount": 100,
                              "payment_date": "2026-11-13",
                              "payment_mode": "upi", "reference_number": ""})
        assert r.status_code == 400
        assert "reference" in r.text.lower()

    def test_missing_retailer_id(self, client):
        r = client.post(f"{BASE_URL}/api/retailer-payments/bulk",
                        json={"amount": 100, "payment_date": "2026-11-13", "payment_mode": "cash"})
        assert r.status_code == 400

    def test_negative_amount(self, client, retailer_with_pending):
        r = client.post(f"{BASE_URL}/api/retailer-payments/bulk",
                        json={"retailer_id": retailer_with_pending, "amount": -100,
                              "payment_date": "2026-11-13", "payment_mode": "cash"})
        assert r.status_code == 400
