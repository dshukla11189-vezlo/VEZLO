# Regression (iter 98): P&L daily_cogs / daily_stock_status fetches must not be capped at 10k rows
import os
import subprocess
import pytest
import requests
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv('/app/frontend/.env')
load_dotenv('/app/backend/.env')
BASE_URL = os.environ.get('REACT_APP_BACKEND_URL').rstrip('/')
F, T = "2026-07-01", "2026-12-05"
JB = "f77940fb-3852-4155-9ad1-d90e5d7120ab"
TM = "a400f104-b0da-475e-af07-dd6d0d8776e9"
POST_CUTOFF = ["2026-09-15", "2026-10-01", "2026-10-15", "2026-10-30", "2026-11-15", "2026-11-29"]


@pytest.fixture(scope="module")
def db():
    return MongoClient(os.environ['MONGO_URL'])[os.environ['DB_NAME']]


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
    return _pnl(token, F, T)


@pytest.fixture(scope="module")
def narrow(token):
    return _pnl(token, "2026-10-01", "2026-11-30")


def _rows(data):
    return {str(r["date"])[:10]: r for r in data["daily_pnl"]}


# Data volume precondition: the window really exceeds the old 10k cap
def test_daily_cogs_volume_exceeds_old_cap(db):
    assert db.daily_cogs.count_documents({"date": {"$gte": F, "$lte": T}}) > 10000


# (b)/(d) post-cutoff dates have non-zero COGS
def test_post_cutoff_dates_have_cogs(wide):
    rows = _rows(wide)
    for d in POST_CUTOFF:
        assert d in rows, d
        assert rows[d]["retail_cogs"] + rows[d]["qc_cogs"] > 0, d


# (b) line-item purchase rate equals daily_cogs.daily_cogs for the same (product, date) past the old cutoff
def test_line_item_rate_matches_daily_cogs(wide, db):
    rows = _rows(wide)
    for d in ["2026-09-15", "2026-10-30", "2026-11-15"]:
        cg = {c["product_name"].strip().lower(): c["daily_cogs"]
              for c in db.daily_cogs.find({"date": d}, {"_id": 0, "product_name": 1, "daily_cogs": 1})}
        matched, bad = 0, []
        for li in rows[d]["line_items"]:
            if li.get("is_combo") or li.get("is_manual_entry"):
                continue
            rate = cg.get(li["product"].strip().lower(), 0) or 0
            if rate <= 0:
                continue
            if abs(li["purchase_price_per_kg"] - rate) <= 0.01:
                matched += 1
            else:
                bad.append((li["product"], li["purchase_price_per_kg"], rate))
        assert matched > 100, (d, matched)
        assert not bad, (d, bad[:5])


# (a) rejection invariant from iter 97 still exact
def test_rejection_mrp_exact(wide, db):
    cust = {c.get("retailer_id"): c for c in wide["customer_pnl"]}
    for rid in (JB, TM):
        agg = list(db.retailer_rejections.aggregate([
            {"$match": {"retailer_id": rid, "rejection_date": {"$gte": F, "$lte": T + "T23:59:59"}}},
            {"$group": {"_id": None, "v": {"$sum": "$rejection_value"}}}]))
        raw = agg[0]["v"] if agg else 0
        assert raw > 0
        assert abs(cust[rid]["rejection_mrp"] - raw) < 0.01, (rid, cust[rid]["rejection_mrp"], raw)


# (c) every closed daily_stock_status date appears in daily_pnl with wastage
def test_every_closed_stock_date_has_wastage(wide, db):
    rows = _rows(wide)
    dates = db.daily_stock_status.distinct("date", {"date": {"$gte": F, "$lte": T}, "status": "closed"})
    missing = [d for d in dates if d[:10] not in rows]
    assert not missing, missing[:10]
    zero = [d for d in dates if rows[d[:10]]["wastage"] <= 0]
    assert len(zero) <= 2, zero


# (c) per-date cogs/wastage identical regardless of query width (no truncation effect)
def test_narrow_vs_wide_cogs_wastage_consistent(wide, narrow):
    w, n = _rows(wide), _rows(narrow)
    diffs = []
    for d, nr in n.items():
        wr = w.get(d)
        assert wr, d
        for k in ("retail_cogs", "qc_cogs", "wastage", "sales"):
            if abs(nr[k] - wr[k]) > 0.01:
                diffs.append((d, k, nr[k], wr[k]))
    assert not diffs, diffs[:10]


# (f) per-row rejection logging removed
def test_no_rejection_log_noise(wide):
    out = subprocess.run("tail -n 400 /var/log/supervisor/backend.err.log", shell=True, capture_output=True, text=True).stdout
    assert "[REJECTION] date=" not in out
    assert "[REJECTION_KEY] key=" not in out
