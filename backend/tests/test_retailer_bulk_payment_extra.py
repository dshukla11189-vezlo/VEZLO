# Extra edge/integrity tests for retailer bulk payment + advances (iteration 87)
import os
import pytest
import requests
from collections import Counter

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")


def _login(identifier, password):
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json={"identifier": identifier, "password": password})
    if r.status_code != 200:
        return None
    s.headers.update({"Authorization": f"Bearer {r.json()['token']}", "Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def client():
    s = _login("admin@freshflow.com", "admin123")
    if not s:
        pytest.skip("admin login failed")
    return s


@pytest.fixture(scope="module")
def staff():
    s = _login("vanitachopade99@gmail.com", "staff123")
    if not s:
        pytest.skip("staff login failed")
    return s


@pytest.fixture(scope="module")
def rid(client):
    r = client.get(f"{BASE_URL}/api/retailer-invoices", params={"status": "pending", "limit": 200})
    counts = Counter(inv["retailer_id"] for inv in r.json())
    for k, n in counts.most_common(20):
        if n >= 3:
            return k
    pytest.skip("no retailer")


def _inv_snapshot(client, invoice_ids):
    r = client.get(f"{BASE_URL}/api/retailer-invoices", params={"limit": 2000})
    keep = ("paid_amount", "final_payable", "status", "remaining_amount", "net_payable", "commission_amount")
    return {i["id"]: {k: i.get(k) for k in keep} for i in r.json() if i["id"] in invoice_ids}


# Preview math: partial / full / overpay
def test_preview_partial_full_overpay(client, rid):
    base = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview", json={"retailer_id": rid, "amount": 0}).json()
    tp = base["total_pending"]
    assert base["pending_invoice_count"] >= 3 and base["allocations"] == []
    full = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview", json={"retailer_id": rid, "amount": tp}).json()
    assert full["overflow"] == 0
    assert len(full["allocations"]) == base["pending_invoice_count"]
    assert all(a["new_status"] == "paid" for a in full["allocations"])
    dates = [a["invoice_date"] for a in full["allocations"]]
    assert dates == sorted(dates)
    over = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview", json={"retailer_id": rid, "amount": tp + 500}).json()
    assert abs(over["overflow"] - 500) < 0.02
    first_due = full["allocations"][0]["pending_due"]
    part = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview", json={"retailer_id": rid, "amount": first_due + 1}).json()
    assert len(part["allocations"]) == 2
    assert part["allocations"][1]["allocated"] == 1 and part["allocations"][1]["new_status"] == "partial"


# Commit -> delete cycle must restore invoice fields exactly (data integrity on real invoices)
def test_commit_delete_restores_invoice(client, rid):
    pv = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview", json={"retailer_id": rid, "amount": 0}).json()
    full = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview",
                       json={"retailer_id": rid, "amount": pv["total_pending"]}).json()
    first_due = full["allocations"][0]["pending_due"]
    ids = [a["invoice_id"] for a in full["allocations"][:2]]
    before = _inv_snapshot(client, ids)
    r = client.post(f"{BASE_URL}/api/retailer-payments/bulk", json={
        "retailer_id": rid, "amount": first_due + 10, "payment_mode": "upi",
        "reference_number": "TEST_REF_X", "remarks": "TEST_extra", "payment_date": "2026-01-15"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["allocations"]) == 2 and body["advance_id"] is None
    mid = _inv_snapshot(client, ids)
    assert mid[ids[0]]["status"] == "paid" and mid[ids[1]]["status"] == "partial"
    # verify payments in list
    pays = client.get(f"{BASE_URL}/api/retailer-payments", params={"retailer_id": rid}).json()
    plist = pays if isinstance(pays, list) else pays.get("payments", [])
    mine = [p for p in plist if p.get("bulk_payment_id") == body["bulk_payment_id"]]
    assert len(mine) == 2
    assert all(p["is_bulk"] and p["reference_number"] == "TEST_REF_X" and p["payment_date"] == "2026-01-15" for p in mine)
    for a in body["allocations"]:
        d = client.delete(f"{BASE_URL}/api/retailer-payments/{a['id']}")
        assert d.status_code == 200 and d.json()["advance_id"] is None
    after = _inv_snapshot(client, ids)
    for i in ids:
        for k in ("paid_amount", "status", "final_payable", "remaining_amount"):
            b, a = before[i][k], after[i][k]
            if isinstance(b, (int, float)) and isinstance(a, (int, float)):
                assert abs(b - a) < 0.02, f"{i} {k}: {b} -> {a}"
            else:
                assert b == a, f"{i} {k}: {b} -> {a}"


# GET advances filter + admin-only delete
def test_advances_list_filter_and_staff_forbidden(client, staff, rid):
    r = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview", json={"retailer_id": rid, "amount": 0}).json()
    tp = r["total_pending"]
    # create overflow using a retailer with no pending? Use convert_to_advance on a small single allocation instead
    c = client.post(f"{BASE_URL}/api/retailer-payments/bulk", json={
        "retailer_id": rid, "amount": 5, "payment_mode": "cash", "remarks": "TEST_adv"})
    assert c.status_code == 200
    pid = c.json()["allocations"][0]["id"]
    d = client.delete(f"{BASE_URL}/api/retailer-payments/{pid}", params={"convert_to_advance": "true"})
    adv_id = d.json()["advance_id"]
    assert adv_id
    try:
        lst = client.get(f"{BASE_URL}/api/retailer-advances", params={"retailer_id": rid, "status": "available"}).json()
        mine = [a for a in lst if a["id"] == adv_id]
        assert mine and mine[0]["amount"] == 5 and mine[0]["source"] == "allocation_deleted" and mine[0]["source_ref"] == pid
        assert all(a["retailer_id"] == rid for a in lst)
        assert "_id" not in mine[0]
        all_lst = client.get(f"{BASE_URL}/api/retailer-advances").json()
        assert any(a["id"] == adv_id for a in all_lst)
        none = client.get(f"{BASE_URL}/api/retailer-advances", params={"retailer_id": rid, "status": "used"}).json()
        assert not any(a["id"] == adv_id for a in none)
        sd = staff.delete(f"{BASE_URL}/api/retailer-advances/{adv_id}")
        assert sd.status_code == 403
    finally:
        dd = client.delete(f"{BASE_URL}/api/retailer-advances/{adv_id}")
        assert dd.status_code == 200
    assert client.delete(f"{BASE_URL}/api/retailer-advances/{adv_id}").status_code == 404


def test_bulk_unknown_retailer_404(client):
    r = client.post(f"{BASE_URL}/api/retailer-payments/bulk", json={"retailer_id": "nope-xyz", "amount": 10})
    assert r.status_code == 404


def test_bulk_non_numeric_amount_400(client, rid):
    r = client.post(f"{BASE_URL}/api/retailer-payments/bulk-preview", json={"retailer_id": rid, "amount": "abc"})
    assert r.status_code == 400


def test_bulk_requires_auth():
    r = requests.post(f"{BASE_URL}/api/retailer-payments/bulk-preview", json={"retailer_id": "x", "amount": 1})
    assert r.status_code in (401, 403)
