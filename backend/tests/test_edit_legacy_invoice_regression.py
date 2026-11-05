# Regression tests (iteration_83): Edit (POST /api/retailer-invoices/{id}/regenerate) on LEGACY invoices
# that have NO revision_number field. Previously returned 409 because CAS filter {revision_number: 0}
# did not match missing field. Covers: legacy edit 200, 2nd edit, stale 409, double-click idempotent replay,
# 5-parallel same-key burst on sandbox legacy invoice (exactly 1 bump + 1 CN), no-expected-rev legacy path.
import os
import uuid
import time
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
mdb = MongoClient(os.environ.get("MONGO_URL"))[os.environ.get("DB_NAME")]
ADMIN = {"identifier": "admin@freshflow.com", "password": "admin123"}
MARKER = "EDIT_REGRESSION_TEST"
OP_SRC = "overpayment_on_regeneration"
# Real legacy invoice picked by tests/find_safe_legacy_invoice.py (no payments, no CNs, totals == recompute)
LEGACY_INVOICE_ID = os.environ.get("EDIT_TEST_INVOICE_ID", "5638ded7-4620-4019-8354-e2606104aa2d")
COOLDOWN_WAIT = 2.6  # backend has a 2s revise cooldown


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{BASE_URL}/api/auth/login", json=ADMIN, timeout=30)
    if r.status_code != 200:
        pytest.skip("admin login failed")
    return r.json()["token"]


def _h(token, key=None):
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if key:
        h["Idempotency-Key"] = key
    return h


def _url(iid):
    return f"{BASE_URL}/api/retailer-invoices/{iid}/regenerate"


# ---------------- Real legacy invoice: sequential edit flow ----------------
class TestLegacyEditFlow:
    original = None
    keys = []

    @classmethod
    def teardown_class(cls):
        # restore remarks to original + drop our idempotency cache entries
        if cls.original is not None:
            mdb.retailer_invoices.update_one({"id": LEGACY_INVOICE_ID},
                                             {"$set": {"remarks": cls.original.get("remarks", "")}})
        for k in cls.keys:
            mdb.regenerate_idempotency.delete_many({"key": k, "invoice_id": LEGACY_INVOICE_ID})

    def test_01_legacy_edit_returns_200(self, token):
        inv = mdb.retailer_invoices.find_one({"id": LEGACY_INVOICE_ID}, {"_id": 0})
        assert inv is not None
        assert "revision_number" not in inv, "precondition: invoice must be legacy (no revision_number)"
        TestLegacyEditFlow.original = inv
        # Verify GET /api/retailer-invoices lists it
        g = requests.get(f"{BASE_URL}/api/retailer-invoices", headers=_h(token), timeout=60)
        assert g.status_code == 200
        key = f"edit-test-{LEGACY_INVOICE_ID}-rev0"
        TestLegacyEditFlow.keys.append(key)
        body = {"selected_items": [], "invoice_date": inv["invoice_date"][:10],
                "remarks": "TEST_edit_regression_1", "expected_revision_number": 0}
        r = requests.post(_url(LEGACY_INVOICE_ID), json=body, headers=_h(token, key), timeout=60)
        print("legacy edit:", r.status_code, r.text[:300])
        assert r.status_code == 200, r.text
        assert r.json().get("revision_number") == 1
        after = mdb.retailer_invoices.find_one({"id": LEGACY_INVOICE_ID}, {"_id": 0})
        assert after["revision_number"] == 1
        assert after["is_revised"] is True
        assert after["remarks"] == "TEST_edit_regression_1"
        assert after.get("revision_in_progress") is False
        assert abs(after["net_payable"] - inv["net_payable"]) < 0.01
        assert abs(after["final_payable"] - inv["final_payable"]) < 0.01
        assert (after.get("paid_amount") or 0) == (inv.get("paid_amount") or 0)
        assert after["invoice_number"] == inv["invoice_number"]
        assert len(after.get("revision_history", [])) == 1

    def test_02_second_edit_rev1(self, token):
        time.sleep(COOLDOWN_WAIT)
        key = f"edit-test-{LEGACY_INVOICE_ID}-rev1"
        TestLegacyEditFlow.keys.append(key)
        body = {"selected_items": [], "invoice_date": self.original["invoice_date"][:10],
                "remarks": "TEST_edit_regression_2", "expected_revision_number": 1}
        r = requests.post(_url(LEGACY_INVOICE_ID), json=body, headers=_h(token, key), timeout=60)
        print("2nd edit:", r.status_code, r.text[:300])
        assert r.status_code == 200, r.text
        assert r.json()["revision_number"] == 2
        after = mdb.retailer_invoices.find_one({"id": LEGACY_INVOICE_ID}, {"_id": 0})
        assert after["revision_number"] == 2 and after["remarks"] == "TEST_edit_regression_2"

    def test_03_stale_expected_rev_409(self, token):
        time.sleep(COOLDOWN_WAIT)
        key = f"edit-test-{LEGACY_INVOICE_ID}-stale-{uuid.uuid4()}"
        TestLegacyEditFlow.keys.append(key)
        body = {"selected_items": [], "invoice_date": self.original["invoice_date"][:10],
                "remarks": "TEST_stale", "expected_revision_number": 0}
        r = requests.post(_url(LEGACY_INVOICE_ID), json=body, headers=_h(token, key), timeout=60)
        print("stale:", r.status_code, r.text[:300])
        assert r.status_code == 409
        assert "already been revised" in r.json()["detail"]
        after = mdb.retailer_invoices.find_one({"id": LEGACY_INVOICE_ID}, {"_id": 0})
        assert after["revision_number"] == 2 and after["remarks"] == "TEST_edit_regression_2"
        assert after.get("revision_in_progress") is False

    def test_04_double_click_same_key(self, token):
        time.sleep(COOLDOWN_WAIT)
        key = f"edit-test-{LEGACY_INVOICE_ID}-rev2"
        TestLegacyEditFlow.keys.append(key)
        body = {"selected_items": [], "invoice_date": self.original["invoice_date"][:10],
                "remarks": "TEST_edit_regression_3", "expected_revision_number": 2}
        r1 = requests.post(_url(LEGACY_INVOICE_ID), json=body, headers=_h(token, key), timeout=60)
        r2 = requests.post(_url(LEGACY_INVOICE_ID), json=body, headers=_h(token, key), timeout=60)
        print("dbl:", r1.status_code, r2.status_code)
        assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
        assert r1.content == r2.content, "replay body must be byte-identical"
        after = mdb.retailer_invoices.find_one({"id": LEGACY_INVOICE_ID}, {"_id": 0})
        assert after["revision_number"] == 3
        assert len(after.get("revision_history", [])) == 3
        assert abs(after["net_payable"] - self.original["net_payable"]) < 0.01


# ---------------- Sandbox legacy invoice (no revision_number) ----------------
def _seed(inv_number):
    rid, iid, did, pid = (str(uuid.uuid4()) for _ in range(4))
    mdb.users.insert_one({"id": rid, "role": "retailer", "name": "TEST_ZZZ Edit Shop",
                          "company_name": "TEST_ZZZ Edit Shop", "email": f"test_{rid[:8]}@example.com",
                          "upfront_collection_percentage": 50, "commission_percentage": 0,
                          "status": "inactive", "test_marker": MARKER})
    item = {"dispatch_id": did, "product_id": "TEST_PROD", "product_name": "TEST_Prod", "variant_name": "Kg",
            "quantity": 5, "supplied_qty": 5, "rejected_qty": 0, "mrp": 100, "total_value": 500}
    mdb.retailer_dispatches.insert_one({"id": did, "retailer_id": rid, "retailer_name": "TEST_ZZZ Edit Shop",
                                        "dispatch_date": "2000-01-01T00:00:00+00:00", "invoice_id": iid,
                                        "invoice_number": inv_number, "items": [dict(item)], "total_mrp_value": 500,
                                        "net_payable": 500, "commission_percentage": 0, "test_marker": MARKER})
    # NOTE: deliberately NO revision_number field (legacy doc)
    mdb.retailer_invoices.insert_one({"id": iid, "invoice_number": inv_number, "retailer_id": rid,
                                      "retailer_name": "TEST_ZZZ Edit Shop", "invoice_date": "2000-01-01T00:00:00",
                                      "dispatch_ids": [did], "items": [item], "gross_value": 500, "rejection_amount": 0,
                                      "total_mrp_value": 500, "commission_percentage": 0, "commission_amount": 0,
                                      "net_payable": 500, "final_payable": 500, "paid_amount": 800,
                                      "status": "paid", "credit_note_adjustments": [], "remarks": "orig",
                                      "test_marker": MARKER})
    mdb.retailer_payments.insert_one({"id": pid, "retailer_id": rid, "invoice_id": iid, "invoice_number": inv_number,
                                      "amount": 800, "payment_date": "2000-01-01", "test_marker": MARKER})
    return rid, iid, did, pid


def _cleanup(ids):
    rid, iid, did, pid = ids
    mdb.users.delete_one({"id": rid, "test_marker": MARKER})
    mdb.retailer_dispatches.delete_one({"id": did, "test_marker": MARKER})
    mdb.retailer_invoices.delete_one({"id": iid, "test_marker": MARKER})
    mdb.retailer_payments.delete_one({"id": pid, "test_marker": MARKER})
    mdb.retailer_credit_notes.delete_many({"retailer_id": rid, "original_invoice_id": iid})
    mdb.regenerate_idempotency.delete_many({"invoice_id": iid})


def _state(iid):
    inv = mdb.retailer_invoices.find_one({"id": iid}, {"_id": 0})
    cns = list(mdb.retailer_credit_notes.find({"source": OP_SRC, "original_invoice_id": iid}, {"_id": 0}))
    return inv, cns


class TestSandboxLegacyBurst:
    @pytest.mark.parametrize("run_idx", range(5))
    def test_5_parallel_same_key(self, token, run_idx):
        inv_number = f"ZZZ-EDT-01JAN2000-P{run_idx:02d}"
        assert mdb.retailer_invoices.count_documents({"invoice_number": inv_number}) == 0, "stale sandbox"
        ids = _seed(inv_number)
        iid = ids[1]
        key = f"edit-test-{iid}-rev0"
        body = {"selected_items": [], "invoice_date": "2000-01-01", "remarks": "TEST_burst",
                "expected_revision_number": 0}
        barrier = threading.Barrier(5)

        def fire(_):
            barrier.wait()
            return requests.post(_url(iid), json=body, headers=_h(token, key), timeout=60)

        try:
            with ThreadPoolExecutor(max_workers=5) as ex:
                resps = list(ex.map(fire, range(5)))
            codes = [r.status_code for r in resps]
            inv, cns = _state(iid)
            info = (f"run{run_idx} codes={codes} rev={inv.get('revision_number')} cns={[c['amount'] for c in cns]} "
                    f"lock={inv.get('revision_in_progress')} non200={[r.text[:120] for r in resps if r.status_code != 200]}")
            print(info)
            assert codes.count(200) >= 1, info
            assert all(c in (200, 409) for c in codes), info
            assert not any("revision race detected" in r.text for r in resps), info
            assert inv["revision_number"] == 1, info
            assert len(cns) == 1 and abs(cns[0]["amount"] - 300) < 0.01, info
            assert inv.get("revision_in_progress") is False, info
            assert inv["is_revised"] is True and inv["remarks"] == "TEST_burst", info
            bodies = {r.content for r in resps if r.status_code == 200}
            assert len(bodies) == 1, "all 200s must be identical replays"
        finally:
            _cleanup(ids)

    def test_legacy_no_expected_rev(self, token):
        # Path that used to give 'revision race detected' (claim passes, final CAS failed)
        ids = _seed("ZZZ-EDT-01JAN2000-N01")
        iid = ids[1]
        try:
            r = requests.post(_url(iid), json={"selected_items": [], "remarks": "TEST_norev"},
                              headers=_h(token), timeout=60)
            print("no-expected-rev:", r.status_code, r.text[:200])
            assert r.status_code == 200, r.text
            inv, cns = _state(iid)
            assert inv["revision_number"] == 1 and inv["remarks"] == "TEST_norev"
            assert len(cns) == 1
        finally:
            _cleanup(ids)

    def test_nonexistent_invoice_404(self, token):
        r = requests.post(_url(f"TEST_missing_{uuid.uuid4()}"),
                          json={"selected_items": [], "remarks": "x", "expected_revision_number": 0},
                          headers=_h(token, f"edit-test-missing-{uuid.uuid4()}"), timeout=60)
        assert r.status_code == 404
