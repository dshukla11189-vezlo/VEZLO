# Retailer lifecycle buckets: /api/retailer-stats, /api/retailers-by-category, /api/field-team/portfolio-summary
import os
from collections import Counter
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
CATS = ["live", "new", "dormant", "onboarded_not_live", "churned"]
STAT_KEY = {"live": "live_retailers", "new": "new_retailers", "dormant": "dormant_retailers",
            "onboarded_not_live": "onboarded_not_live", "churned": "churned_retailers"}


def _login(email, pwd):
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"identifier": email, "password": pwd})
    if r.status_code != 200:
        pytest.skip(f"login failed {email}: {r.status_code}")
    d = r.json()
    tok = d.get("access_token") or d.get("token")
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {tok}"})
    return s


@pytest.fixture(scope="module")
def admin():
    return _login("admin@freshflow.com", "admin123")


@pytest.fixture(scope="module")
def ft():
    return _login("ayaz.shaikh2025@gmail.com", "fieldteam123")


@pytest.fixture(scope="module")
def stats(admin):
    r = admin.get(f"{BASE_URL}/api/retailer-stats")
    assert r.status_code == 200
    return r.json()


@pytest.fixture(scope="module")
def portfolio(ft):
    r = ft.get(f"{BASE_URL}/api/field-team/portfolio-summary")
    assert r.status_code == 200
    return r.json()


# --- Admin stats ---
def test_stats_keys_and_sum(stats):
    for k in ["total_onboarded", "live_retailers", "new_retailers", "dormant_retailers",
              "onboarded_not_live", "churned_retailers", "active_retailers", "pending_to_go_live"]:
        assert k in stats and isinstance(stats[k], int), k
    assert sum(stats[STAT_KEY[c]] for c in CATS) == stats["total_onboarded"]
    assert stats["active_retailers"] == stats["total_onboarded"] - stats["churned_retailers"]
    assert stats["pending_to_go_live"] == stats["onboarded_not_live"]


@pytest.mark.parametrize("cat", CATS)
def test_admin_by_category_matches_stats(admin, stats, cat):
    r = admin.get(f"{BASE_URL}/api/retailers-by-category/{cat}")
    assert r.status_code == 200
    d = r.json()
    assert d["category"] == cat
    assert d["count"] == len(d["retailers"]) == stats[STAT_KEY[cat]]
    for row in d["retailers"]:
        for f in ["id", "name", "zone", "area", "assigned_to"]:
            assert f in row, f"{cat}: missing {f}"
        if cat == "churned":
            assert (row.get("status") or "").lower() == "churned"
        else:
            assert (row.get("status") or "active").lower() != "churned"


def test_admin_categories_mutually_exclusive(admin, stats):
    ids = []
    for c in CATS:
        ids += [x["id"] for x in admin.get(f"{BASE_URL}/api/retailers-by-category/{c}").json()["retailers"]]
    assert len(ids) == len(set(ids)) == stats["total_onboarded"]


def test_invalid_category_400(admin):
    r = admin.get(f"{BASE_URL}/api/retailers-by-category/invalid")
    assert r.status_code == 400


def test_unauth_by_category(admin):
    r = requests.get(f"{BASE_URL}/api/retailers-by-category/live")
    assert r.status_code in (401, 403)


# --- Field team ---
def test_portfolio_counts_and_buckets(portfolio):
    p = portfolio
    for c in CATS:
        assert isinstance(p[STAT_KEY[c]], int)
    assert sum(p[STAT_KEY[c]] for c in CATS) == p["total_retailers"]
    rows = p["retailer_summaries"]
    assert all("bucket" in r and r["bucket"] in CATS for r in rows)
    dist = Counter(r["bucket"] for r in rows)
    print("rows", len(rows), "total", p["total_retailers"], dict(dist))
    if len(rows) == p["total_retailers"]:
        for c in CATS:
            assert dist.get(c, 0) == p[STAT_KEY[c]], c


@pytest.mark.parametrize("cat", CATS)
def test_ft_by_category_scoped(ft, portfolio, cat):
    r = ft.get(f"{BASE_URL}/api/retailers-by-category/{cat}")
    assert r.status_code == 200
    d = r.json()
    assert d["count"] == portfolio[STAT_KEY[cat]]
    ids = {x["id"] for x in d["retailers"]}
    summary_ids = {x["retailer_id"] for x in portfolio["retailer_summaries"] if x["bucket"] == cat}
    assert ids == summary_ids


def test_ft_cannot_access_admin_stats(ft):
    assert ft.get(f"{BASE_URL}/api/retailer-stats").status_code == 403
