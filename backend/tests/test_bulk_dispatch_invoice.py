# Bulk Dispatch + Invoice (Zone "Bulk Invoice" in Indents tab) - regression tests
# NOTE: these tests consume real pending indents for "today" (IST). Roll back afterwards.
import os
import pytest
import requests

BASE_URL = os.environ.get('REACT_APP_BACKEND_URL').rstrip('/')
EP = f"{BASE_URL}/api/retailer-indents/bulk-dispatch-invoice"
TODAY = os.environ.get("BULK_TODAY", "2026-11-14")

# Pune South (single) + Pune East 1 (three)
SINGLE_ID = os.environ.get("BULK_SINGLE_ID", "063491aa-93d8-4e01-a7a6-5f2613c627e6")
TRIPLE_IDS = os.environ.get(
    "BULK_TRIPLE_IDS",
    "0e4b9691-5633-48d0-8669-01f65900dac2,3bc065b0-2391-40cb-8eb3-e51ee13d5528,c8575e57-a280-4c14-b74a-3f7f02c6a33a",
).split(",")


def _login(email, pw):
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"identifier": email, "password": pw})
    if r.status_code != 200:
        return None
    d = r.json()
    return d.get("access_token") or d.get("token")


@pytest.fixture(scope="module")
def admin():
    t = _login("admin@freshflow.com", "admin123")
    if not t:
        pytest.skip("admin login failed")
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {t}"})
    return s


# --- validation / auth ---
def test_empty_ids_400(admin):
    r = admin.post(EP, json={"indent_ids": [], "dispatch_date": TODAY})
    assert r.status_code == 400, r.text


def test_retailer_role_403():
    t = _login("jameel@gmail.com", "retailer123")
    if not t:
        pytest.skip("retailer login failed")
    r = requests.post(EP, json={"indent_ids": [SINGLE_ID], "dispatch_date": TODAY},
                      headers={"Authorization": f"Bearer {t}"})
    assert r.status_code == 403, r.text


def test_unauthenticated_rejected():
    r = requests.post(EP, json={"indent_ids": [SINGLE_ID], "dispatch_date": TODAY})
    assert r.status_code in (401, 403)


def test_nonexistent_indent_failed_not_500(admin):
    r = admin.post(EP, json={"indent_ids": ["TEST_nonexistent_id"], "dispatch_date": TODAY})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["results"][0]["status"] == "failed"
    assert d["summary"]["failed"] == 1 and d["summary"]["total"] == 1


# --- core flow ---
def test_single_success_then_skipped(admin):
    r = admin.post(EP, json={"indent_ids": [SINGLE_ID], "dispatch_date": TODAY})
    assert r.status_code == 200, r.text
    d = r.json()
    print("SINGLE:", d)
    res = d["results"][0]
    assert res["status"] == "success", res
    assert d["summary"]["succeeded"] == 1
    assert res["invoice_number"]
    assert res["dispatch_id"]
    assert res["net_payable"] is not None

    # indent should now be dispatched
    ir = admin.get(f"{BASE_URL}/api/retailer-indents/{SINGLE_ID}")
    if ir.status_code == 200:
        print("INDENT AFTER:", ir.json().get("status"))
        assert ir.json().get("status") in ("dispatched", "invoiced", "partially_dispatched")

    # second call -> skipped
    r2 = admin.post(EP, json={"indent_ids": [SINGLE_ID], "dispatch_date": TODAY})
    assert r2.status_code == 200
    res2 = r2.json()["results"][0]
    assert res2["status"] == "skipped"
    assert "already has a dispatch" in res2["error"]


def test_triple_success(admin):
    r = admin.post(EP, json={"indent_ids": TRIPLE_IDS, "dispatch_date": TODAY})
    assert r.status_code == 200, r.text
    d = r.json()
    print("TRIPLE:", d)
    assert d["summary"] == {"total": 3, "succeeded": 3, "skipped": 0, "failed": 0}
    nums = set()
    for res in d["results"]:
        assert res["status"] == "success"
        assert res["invoice_number"]
        assert res["net_payable"] is not None and res["final_payable"] is not None
        nums.add(res["invoice_number"])
    assert len(nums) == 3  # unique invoice numbers
