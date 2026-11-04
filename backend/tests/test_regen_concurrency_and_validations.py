# Regression tests: atomic invoice regenerate (5 parallel -> 1 revision), Idempotency-Key replay,
# payroll month validation, attendance/labour Present+0 validation, duplicate invoice report (read-only).
import os
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv("/app/frontend/.env")
load_dotenv("/app/backend/.env")

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
MONGO_URL = os.environ.get("MONGO_URL")
DB_NAME = os.environ.get("DB_NAME")

ADMIN = {"identifier": "admin@freshflow.com", "password": "admin123"}
STAFF = {"identifier": "vanitachopade99@gmail.com", "password": "staff123"}

mdb = MongoClient(MONGO_URL)[DB_NAME]


def _login(creds):
    r = requests.post(f"{BASE_URL}/api/auth/login", json=creds, timeout=30)
    if r.status_code != 200:
        return None
    return r.json().get("token")


@pytest.fixture(scope="module")
def admin_token():
    t = _login(ADMIN)
    if not t:
        pytest.skip("admin login failed")
    return t


def _h(token, extra=None):
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if extra:
        h.update(extra)
    return h


def _seed(marker, inv_number):
    retailer_id = str(uuid.uuid4())
    invoice_id = str(uuid.uuid4())
    dispatch_id = str(uuid.uuid4())
    payment_id = str(uuid.uuid4())
    mdb.users.insert_one({
        "id": retailer_id, "role": "retailer", "name": "TEST_ZZZ Regen Shop",
        "company_name": "TEST_ZZZ Regen Shop", "email": f"test_{retailer_id[:8]}@example.com",
        "upfront_collection_percentage": 50, "commission_percentage": 0,
        "status": "inactive", "test_marker": marker,
    })
    item = {"dispatch_id": dispatch_id, "product_id": "TEST_PROD", "product_name": "TEST_Prod",
            "variant_name": "Kg", "quantity": 5, "supplied_qty": 5, "rejected_qty": 0,
            "mrp": 100, "total_value": 500}
    mdb.retailer_dispatches.insert_one({
        "id": dispatch_id, "retailer_id": retailer_id, "retailer_name": "TEST_ZZZ Regen Shop",
        "dispatch_date": "2000-01-01T00:00:00+00:00", "invoice_id": invoice_id,
        "invoice_number": inv_number, "items": [dict(item)], "total_mrp_value": 500,
        "net_payable": 500, "commission_percentage": 0, "test_marker": marker,
    })
    mdb.retailer_invoices.insert_one({
        "id": invoice_id, "invoice_number": inv_number, "retailer_id": retailer_id,
        "retailer_name": "TEST_ZZZ Regen Shop", "invoice_date": "2000-01-01T00:00:00",
        "dispatch_ids": [dispatch_id], "items": [item], "gross_value": 500,
        "rejection_amount": 0, "total_mrp_value": 500, "commission_percentage": 0,
        "commission_amount": 0, "net_payable": 500, "final_payable": 500,
        "paid_amount": 800, "revision_number": 0, "status": "paid",
        "credit_note_adjustments": [], "test_marker": marker,
    })
    mdb.retailer_payments.insert_one({
        "id": payment_id, "retailer_id": retailer_id, "invoice_id": invoice_id,
        "invoice_number": inv_number, "amount": 800, "payment_date": "2000-01-01",
        "test_marker": marker,
    })
    return retailer_id, invoice_id


def _cleanup(marker, retailer_id, invoice_id, keys):
    for coll in ("users", "retailer_dispatches", "retailer_invoices", "retailer_payments"):
        mdb[coll].delete_many({"test_marker": marker})
    mdb.retailer_credit_notes.delete_many({"retailer_id": retailer_id, "original_invoice_id": invoice_id})
    if keys:
        mdb.regenerate_idempotency.delete_many({"invoice_id": invoice_id, "key": {"$in": keys}})


# ---------- Regenerate: 5 parallel requests ----------
class TestRegenerateConcurrency:
    def test_five_parallel_regenerate(self, admin_token):
        marker = "CONCURRENT_REGEN_TEST"
        inv_number = "ZZZ-INV-01JAN2000-001"
        assert mdb.retailer_invoices.count_documents({"invoice_number": inv_number}) == 0, "stale sandbox"
        retailer_id, invoice_id = _seed(marker, inv_number)
        keys = [f"TEST_conc_{uuid.uuid4()}" for _ in range(5)]
        try:
            barrier = threading.Barrier(5)

            def fire(k):
                barrier.wait()
                return requests.post(
                    f"{BASE_URL}/api/retailer-invoices/{invoice_id}/regenerate",
                    json={}, headers=_h(admin_token, {"Idempotency-Key": k}), timeout=60)

            with ThreadPoolExecutor(max_workers=5) as ex:
                resps = list(ex.map(fire, keys))
            codes = [r.status_code for r in resps]
            print("parallel codes:", codes)
            for r in resps:
                print(r.status_code, r.text[:200])

            inv = mdb.retailer_invoices.find_one({"id": invoice_id}, {"_id": 0})
            cn_count = mdb.retailer_credit_notes.count_documents(
                {"source": "overpayment_on_regeneration", "original_invoice_id": invoice_id})
            cn = mdb.retailer_credit_notes.find_one(
                {"source": "overpayment_on_regeneration", "original_invoice_id": invoice_id}, {"_id": 0})
            print("rev:", inv.get("revision_number"), "final:", inv.get("final_payable"),
                  "paid:", inv.get("paid_amount"), "cn_count:", cn_count,
                  "cn_amt:", cn and cn.get("amount"), "lock:", inv.get("revision_in_progress"))

            assert codes.count(200) == 1, f"expected exactly 1x200, got {codes}"
            assert codes.count(409) == 4, f"expected 4x409, got {codes}"
            assert inv["revision_number"] == 1
            assert inv["final_payable"] == 500
            assert inv["paid_amount"] == 800
            assert inv.get("revision_in_progress") is False
            assert mdb.retailer_invoices.count_documents({"id": invoice_id}) == 1
            assert mdb.retailer_invoices.count_documents({"invoice_number": inv_number}) == 1
            assert cn_count == 1
            assert abs(cn["amount"] - 300) < 0.01
            ok = [r for r in resps if r.status_code == 200][0].json()
            assert ok["id"] == invoice_id and ok["invoice_number"] == inv_number
            assert ok["revision_number"] == 1
        finally:
            _cleanup(marker, retailer_id, invoice_id, keys)


# ---------- Regenerate: Idempotency-Key replay ----------
class TestRegenerateIdempotency:
    def test_same_key_twice(self, admin_token):
        marker = "IDEMPOTENCY_REGEN_TEST"
        inv_number = "ZZZ-INV-01JAN2000-002"
        assert mdb.retailer_invoices.count_documents({"invoice_number": inv_number}) == 0, "stale sandbox"
        retailer_id, invoice_id = _seed(marker, inv_number)
        key = f"TEST_idem_{uuid.uuid4()}"
        try:
            url = f"{BASE_URL}/api/retailer-invoices/{invoice_id}/regenerate"
            r1 = requests.post(url, json={}, headers=_h(admin_token, {"Idempotency-Key": key}), timeout=60)
            r2 = requests.post(url, json={}, headers=_h(admin_token, {"Idempotency-Key": key}), timeout=60)
            print(r1.status_code, r2.status_code)
            assert r1.status_code == 200, r1.text
            assert r2.status_code == 200, r2.text
            assert r1.json() == r2.json()
            inv = mdb.retailer_invoices.find_one({"id": invoice_id}, {"_id": 0})
            assert inv["revision_number"] == 1
            assert mdb.retailer_credit_notes.count_documents(
                {"source": "overpayment_on_regeneration", "original_invoice_id": invoice_id}) == 1
        finally:
            _cleanup(marker, retailer_id, invoice_id, [key])


# ---------- Payroll month validation ----------
class TestPayroll:
    def test_cross_month_400(self, admin_token):
        r = requests.get(f"{BASE_URL}/api/payroll/calculate",
                         params={"date_from": "2026-10-01", "date_to": "2026-11-01"},
                         headers=_h(admin_token), timeout=60)
        assert r.status_code == 400
        assert r.json()["detail"] == "Payroll range must be within one calendar month"

    def test_same_month_200(self, admin_token):
        r = requests.get(f"{BASE_URL}/api/payroll/calculate",
                         params={"date_from": "2026-10-01", "date_to": "2026-10-31"},
                         headers=_h(admin_token), timeout=60)
        assert r.status_code == 200, r.text
        d = r.json()
        print("payroll keys:", list(d.keys()))
        assert "summary" in d and "breakdown" in d


# ---------- Attendance Present+0 ----------
class TestAttendance:
    DATE = "2000-01-01"

    def test_present_zero_and_blank(self, admin_token):
        emp = mdb.fixed_employees.find_one({"status": {"$ne": "deleted"}}, {"_id": 0, "id": 1})
        if not emp:
            pytest.skip("no employees")
        emp_id = emp["id"]
        assert mdb.attendance.count_documents({"employee_id": emp_id, "date": self.DATE}) == 0
        try:
            r = requests.post(f"{BASE_URL}/api/attendance/save", headers=_h(admin_token), json={
                "date": self.DATE,
                "records": [{"employee_id": emp_id, "date": self.DATE, "status": "present", "working_hours": 0}]},
                timeout=30)
            assert r.status_code == 400, r.text
            assert "working hours" in r.json()["detail"].lower()
            assert mdb.attendance.count_documents({"employee_id": emp_id, "date": self.DATE}) == 0

            r = requests.post(f"{BASE_URL}/api/attendance/save", headers=_h(admin_token), json={
                "date": self.DATE,
                "records": [{"employee_id": emp_id, "date": self.DATE, "status": "present"}]}, timeout=30)
            assert r.status_code == 200, r.text

            g = requests.get(f"{BASE_URL}/api/attendance/{self.DATE}", headers=_h(admin_token), timeout=30)
            assert g.status_code == 200
            rec = next(x for x in g.json()["records"] if x["employee_id"] == emp_id)
            assert rec["status"] == "present"
            assert rec["working_hours"] == 9.0

            # null explicitly
            r = requests.post(f"{BASE_URL}/api/attendance/save", headers=_h(admin_token), json={
                "date": self.DATE,
                "records": [{"employee_id": emp_id, "date": self.DATE, "status": "present", "working_hours": None}]},
                timeout=30)
            assert r.status_code == 200
        finally:
            mdb.attendance.delete_many({"employee_id": emp_id, "date": self.DATE})


# ---------- Labour attendance Present+0 ----------
class TestLabourAttendance:
    def test_bulk_present_zero_400(self, admin_token):
        la = mdb.labour_attendance.find_one({}, {"_id": 0, "labour_id": 1, "date": 1})
        if not la:
            pytest.skip("no labour data")
        before = mdb.labour_attendance.count_documents({"date": "2000-01-01"})
        r = requests.post(f"{BASE_URL}/api/labour-attendance/bulk", headers=_h(admin_token), json={
            "date": "2000-01-01",
            "records": [{"labour_id": la["labour_id"], "present": True, "working_hours": 0}]}, timeout=30)
        assert r.status_code == 400, r.text
        assert "working hours" in r.json()["detail"].lower()
        assert mdb.labour_attendance.count_documents({"date": "2000-01-01"}) == before


# ---------- Duplicate invoice report ----------
class TestDuplicateReport:
    def test_shape_and_readonly(self, admin_token):
        colls = ("retailer_invoices", "retailer_credit_notes", "retailer_payments")
        before = {c: mdb[c].count_documents({}) for c in colls}
        r = requests.get(f"{BASE_URL}/api/admin/duplicate-invoices-report", headers=_h(admin_token), timeout=120)
        after = {c: mdb[c].count_documents({}) for c in colls}
        assert r.status_code == 200, r.text
        assert before == after
        d = r.json()
        assert isinstance(d["total_duplicate_numbers"], int) and d["total_duplicate_numbers"] >= 0
        assert isinstance(d["total_extra_rows"], int) and d["total_extra_rows"] >= 0
        assert isinstance(d["generated_at"], str) and "T" in d["generated_at"]
        assert isinstance(d["groups"], list)
        assert d["total_duplicate_numbers"] == len(d["groups"])
        print("dup numbers:", d["total_duplicate_numbers"], "extra rows:", d["total_extra_rows"])
        req = {"id", "retailer_id", "retailer_name", "invoice_date", "net_payable", "final_payable",
               "paid_amount", "status", "dispatches", "payments", "credit_notes_created_from",
               "credit_notes_adjusted_in"}
        mismatched = []
        for g in d["groups"]:
            assert {"invoice_number", "count", "copies"} <= set(g)
            assert g["count"] >= 2
            if len(g["copies"]) != g["count"]:
                mismatched.append(g["invoice_number"])
            for c in g["copies"]:
                assert req <= set(c), f"missing {req - set(c)}"
        assert not mismatched, f"copies length != count for {mismatched}"

    def test_non_admin_403(self):
        t = _login(STAFF)
        if not t:
            pytest.skip("staff login failed")
        r = requests.get(f"{BASE_URL}/api/admin/duplicate-invoices-report", headers=_h(t), timeout=60)
        assert r.status_code == 403
