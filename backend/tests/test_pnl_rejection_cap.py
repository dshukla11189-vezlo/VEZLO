# Regression: P&L rejection fetch must not be capped at 10k rows (Dec 2026 bug - rejections blank after early Oct)
import os
import pytest
import requests
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv('/app/frontend/.env')
load_dotenv('/app/backend/.env')
BASE_URL = os.environ.get('REACT_APP_BACKEND_URL').rstrip('/')

JB = "f77940fb-3852-4155-9ad1-d90e5d7120ab"
TM = "a400f104-b0da-475e-af07-dd6d0d8776e9"
JB_DATES = ["2026-10-06", "2026-10-12", "2026-10-24", "2026-10-26", "2026-10-28", "2026-10-30",
            "2026-11-01", "2026-11-12", "2026-11-15", "2026-11-17", "2026-11-19", "2026-11-23",
            "2026-11-25", "2026-11-27", "2026-11-29"]


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"identifier": "admin@freshflow.com", "password": "admin123"}, timeout=60)
    if r.status_code != 200:
        pytest.skip("admin login failed")
    d = r.json()
    return d.get("token") or d.get("access_token")


def _pnl(token, f, t):
    r = requests.get(f"{BASE_URL}/api/reports/pnl", params={"from_date": f, "to_date": t},
                     headers={"Authorization": f"Bearer {token}"}, timeout=300)
    assert r.status_code == 200, r.text[:300]
    return r.json()


@pytest.fixture(scope="module")
def wide(token):
    return _pnl(token, "2026-07-01", "2026-12-05")


@pytest.fixture(scope="module")
def narrow(token):
    return _pnl(token, "2026-10-05", "2026-11-30")


@pytest.fixture(scope="module")
def raw():
    db = MongoClient(os.environ['MONGO_URL'])[os.environ['DB_NAME']]
    out = {}
    for rid in (JB, TM):
        agg = list(db.retailer_rejections.aggregate([
            {"$match": {"retailer_id": rid, "rejection_date": {"$gte": "2026-07-01", "$lte": "2026-12-05T23:59:59"}}},
            {"$group": {"_id": None, "v": {"$sum": "$rejection_value"}}}]))
        out[rid] = agg[0]["v"] if agg else 0
    return out


def _entries(data, rid, after="2026-10-04"):
    rb = data.get("rejection_by_date_retailer", {})
    return {k[:10]: v for k, v in rb.items() if k.endswith("_" + rid) and k[:10] > after}


def _cust(data, name):
    rows = [c for c in data.get("customer_pnl", []) if c.get("customer") == name]
    assert rows, f"customer_pnl row missing for {name}"
    return rows[0]


class TestWideRange:
    def test_jb_post_cutoff_dates(self, wide):
        e = _entries(wide, JB)
        missing = [d for d in JB_DATES if d not in e]
        assert not missing, f"missing JB dates {missing}"
        for d in JB_DATES:
            assert e[d]["value"] > 0 and e[d]["qty"] > 0, (d, e[d])

    def test_tm_post_cutoff_dates(self, wide):
        e = _entries(wide, TM)
        assert len(e) >= 25, len(e)
        assert e.get("2026-11-15", {}).get("value", 0) > 0
        assert all(v["value"] > 0 for v in e.values())

    def test_customer_pnl_rejection_matches_raw(self, wide, raw):
        for rid, name in ((JB, "Jai Bhawani Traders Mundhwa (Retail)"), (TM, "Tamanna Mart (Retail)")):
            row = _cust(wide, name)
            rm = row.get("rejection_mrp", 0)
            print(name, "rejection_mrp", rm, "raw", raw[rid], "sales", row.get("sales_amount"))
            assert rm > 0
            assert abs(rm - raw[rid]) <= 0.01 * raw[rid], (rm, raw[rid])

    def test_daily_pnl_jb_oct30(self, wide):
        rows = [d for d in wide.get("daily_pnl", []) if str(d.get("date", ""))[:10] == "2026-10-30"]
        assert rows, "no daily_pnl row for 2026-10-30"
        key = f"2026-10-30_{JB}"
        assert wide["rejection_by_date_retailer"].get(key, {}).get("value", 0) > 0
        day = rows[0]
        rej_fields = {k: v for k, v in day.items() if "rejection" in k.lower() and isinstance(v, (int, float))}
        print("daily_pnl 10-30 rejection fields:", rej_fields)
        assert any(v > 0 for v in rej_fields.values()), rej_fields


class TestNarrowRange:
    def test_both_retailers_present(self, narrow):
        assert len(_entries(narrow, JB)) >= 15
        assert len(_entries(narrow, TM)) >= 25

    def test_narrow_vs_wide_consistent(self, narrow, wide):
        # per-date values in overlap window must be identical regardless of query width
        for rid in (JB, TM):
            n = _entries(narrow, rid)
            w = {d: v for d, v in _entries(wide, rid).items() if d <= "2026-11-30"}
            assert set(n) == set(w)
            for d in n:
                assert abs(n[d]["value"] - w[d]["value"]) < 0.01, (rid, d)

    def test_sales_amount_unchanged_between_ranges_sanity(self, narrow, wide):
        for name in ("Jai Bhawani Traders Mundhwa (Retail)", "Tamanna Mart (Retail)"):
            assert _cust(wide, name).get("sales_amount", 0) >= _cust(narrow, name).get("sales_amount", 0) > 0
