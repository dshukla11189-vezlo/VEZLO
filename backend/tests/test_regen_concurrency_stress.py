# Stress / regression tests for invoice regenerate concurrency fix (iteration_82):
# (a) 5-parallel burst with SAME idempotency key x10, (b) 5-parallel burst with DIFFERENT keys x10,
# cumulative overpayment CN over 3 sequential regenerates, CAS (expected_revision_number) 409, idempotent replay.
import os
import uuid
import threading
from datetime import datetime, timezone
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
MARKER = "CONCURRENT_REGEN_TEST"
OP_SRC = "overpayment_on_regeneration"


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


def _seed(inv_number):
    rid, iid, did, pid = (str(uuid.uuid4()) for _ in range(4))
    mdb.users.insert_one({"id": rid, "role": "retailer", "name": "TEST_ZZZ Regen Shop",
                          "company_name": "TEST_ZZZ Regen Shop", "email": f"test_{rid[:8]}@example.com",
                          "upfront_collection_percentage": 50, "commission_percentage": 0,
                          "status": "inactive", "test_marker": MARKER})
    item = {"dispatch_id": did, "product_id": "TEST_PROD", "product_name": "TEST_Prod", "variant_name": "Kg",
            "quantity": 5, "supplied_qty": 5, "rejected_qty": 0, "mrp": 100, "total_value": 500}
    mdb.retailer_dispatches.insert_one({"id": did, "retailer_id": rid, "retailer_name": "TEST_ZZZ Regen Shop",
                                        "dispatch_date": "2000-01-01T00:00:00+00:00", "invoice_id": iid,
                                        "invoice_number": inv_number, "items": [dict(item)], "total_mrp_value": 500,
                                        "net_payable": 500, "commission_percentage": 0, "test_marker": MARKER})
    mdb.retailer_invoices.insert_one({"id": iid, "invoice_number": inv_number, "retailer_id": rid,
                                      "retailer_name": "TEST_ZZZ Regen Shop", "invoice_date": "2000-01-01T00:00:00",
                                      "dispatch_ids": [did], "items": [item], "gross_value": 500, "rejection_amount": 0,
                                      "total_mrp_value": 500, "commission_percentage": 0, "commission_amount": 0,
                                      "net_payable": 500, "final_payable": 500, "paid_amount": 800,
                                      "revision_number": 0, "status": "paid", "credit_note_adjustments": [],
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


def _url(iid):
    return f"{BASE_URL}/api/retailer-invoices/{iid}/regenerate"


def _burst(token, iid, keys, body):
    barrier = threading.Barrier(len(keys))

    def fire(k):
        barrier.wait()
        return requests.post(_url(iid), json=body, headers=_h(token, k), timeout=60)

    with ThreadPoolExecutor(max_workers=len(keys)) as ex:
        return list(ex.map(fire, keys))


def _run_burst(token, run_idx, same_key):
    inv_number = f"ZZZ-INV-01JAN2000-{'A' if same_key else 'B'}{run_idx:02d}"
    assert mdb.retailer_invoices.count_documents({"invoice_number": inv_number}) == 0, "stale sandbox"
    ids = _seed(inv_number)
    iid = ids[1]
    keys = [f"regen-{iid}-rev0"] * 5 if same_key else [f"TEST_adv_{uuid.uuid4()}" for _ in range(5)]
    t0 = datetime.now(timezone.utc).isoformat()
    try:
        resps = _burst(token, iid, keys, {"expected_revision_number": 0})
        codes = [r.status_code for r in resps]
        inv, cns = _state(iid)
        info = (f"[{'SAME' if same_key else 'DIFF'}-key run {run_idx}] t0={t0} codes={codes} "
                f"rev={inv.get('revision_number')} cn_count={len(cns)} cn_amts={[c['amount'] for c in cns]} "
                f"lock={inv.get('revision_in_progress')} details={[r.text[:120] for r in resps if r.status_code != 200]}")
        print(info)
        assert codes.count(200) == 1 and codes.count(409) == 4, info
        assert inv["revision_number"] == 1, info
        assert len(cns) == 1 and abs(cns[0]["amount"] - 300) < 0.01, info
        assert inv.get("revision_in_progress") is False, info
        assert inv["final_payable"] == 500 and inv["paid_amount"] == 800, info
    finally:
        _cleanup(ids)


class TestBurstSameKey:
    @pytest.mark.parametrize("run_idx", range(12))
    def test_burst_same_key(self, token, run_idx):
        _run_burst(token, run_idx, same_key=True)


class TestBurstDifferentKeys:
    @pytest.mark.parametrize("run_idx", range(12))
    def test_burst_diff_keys(self, token, run_idx):
        _run_burst(token, run_idx, same_key=False)


class TestCumulativeCN:
    def test_three_sequential(self, token):
        ids = _seed("ZZZ-INV-01JAN2000-C01")
        iid = ids[1]
        try:
            for n in range(3):
                r = requests.post(_url(iid), json={"expected_revision_number": n},
                                  headers=_h(token, f"seq-{iid}-rev{n}"), timeout=60)
                assert r.status_code == 200, f"rev{n}: {r.status_code} {r.text}"
                assert r.json()["revision_number"] == n + 1
            inv, cns = _state(iid)
            print("cumulative:", inv["revision_number"], [(c["amount"], c.get("revision_number")) for c in cns])
            assert inv["revision_number"] == 3
            assert len(cns) == 1 and abs(cns[0]["amount"] - 300) < 0.01
            assert len(inv.get("revision_history", [])) == 3
        finally:
            _cleanup(ids)


class TestCAS:
    def test_stale_expected_rev_409(self, token):
        ids = _seed("ZZZ-INV-01JAN2000-D01")
        iid = ids[1]
        try:
            a = requests.post(_url(iid), json={"expected_revision_number": 0},
                              headers=_h(token, f"TEST_A_{uuid.uuid4()}"), timeout=60)
            b = requests.post(_url(iid), json={"expected_revision_number": 0},
                              headers=_h(token, f"TEST_B_{uuid.uuid4()}"), timeout=60)
            print(a.status_code, b.status_code, b.text)
            assert a.status_code == 200
            assert b.status_code == 409
            d = b.json()["detail"].lower()
            assert "already been revised" in d or "race detected" in d
            inv, cns = _state(iid)
            assert inv["revision_number"] == 1 and len(cns) == 1
        finally:
            _cleanup(ids)


class TestIdempotentReplay:
    def test_same_key_sequential(self, token):
        ids = _seed("ZZZ-INV-01JAN2000-E01")
        iid = ids[1]
        key = f"regen-{iid}-rev0"
        try:
            r1 = requests.post(_url(iid), json={"expected_revision_number": 0}, headers=_h(token, key), timeout=60)
            r2 = requests.post(_url(iid), json={"expected_revision_number": 0}, headers=_h(token, key), timeout=60)
            assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
            assert r1.content == r2.content, "replay body not byte-identical"
            inv, cns = _state(iid)
            assert inv["revision_number"] == 1 and len(cns) == 1
        finally:
            _cleanup(ids)
