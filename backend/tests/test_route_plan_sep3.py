"""
Test Route Plan bug fix for 2026-09-03 (future date with pending indents).
Fix: route_plan.py line 151-153 - added 'quantity' field as fallback since
pending/future indents use 'quantity' while dispatched indents use 'indent_qty'.

Expected for 2026-09-03: 5 retailers across 3 zones (Pune East 1: 2,
Pune East 2: 1, Pune South: 2), total qty 158.
"""
import os
import requests
import pytest

BASE_URL = os.environ.get('REACT_APP_BACKEND_URL').rstrip('/')
TARGET_DATE = "2026-09-03"
PAST_DATE = "2026-09-02"


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{BASE_URL}/api/auth/login", json={
        "identifier": "admin@freshflow.com", "password": "admin123"
    })
    assert r.status_code == 200, f"Login failed: {r.status_code} {r.text}"
    return r.json().get("access_token") or r.json().get("token")


@pytest.fixture(scope="module")
def auth_headers(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def sep3_plan(auth_headers):
    # Use regenerate=True to bypass any stale saved plan
    r = requests.get(
        f"{BASE_URL}/api/route-plan",
        params={"date": TARGET_DATE, "regenerate": "true"},
        headers=auth_headers
    )
    assert r.status_code == 200, f"Got {r.status_code}: {r.text}"
    return r.json()


# ---- Sept 3 (future/pending indents - uses 'quantity' field) ----
def test_sep3_has_zones(sep3_plan):
    zones = sep3_plan.get("zones", [])
    assert len(zones) > 0, f"Expected zones, got: {sep3_plan}"


def test_sep3_has_5_retailers(sep3_plan):
    total = sum(len(z.get("retailers", [])) for z in sep3_plan.get("zones", []))
    assert total == 5, f"Expected 5 retailers, got {total}. Plan: {sep3_plan}"


def test_sep3_zone_composition(sep3_plan):
    expected = {"Pune East 1": 2, "Pune East 2": 1, "Pune South": 2}
    actual = {z["zone_name"]: len(z.get("retailers", [])) for z in sep3_plan.get("zones", [])}
    assert actual == expected, f"Zone mismatch. Expected {expected}, got {actual}"


def test_sep3_total_qty_158(sep3_plan):
    total_qty = sum(z.get("total_qty", 0) for z in sep3_plan.get("zones", []))
    assert total_qty == 158, f"Expected total qty 158, got {total_qty}"


def test_sep3_each_zone_has_vehicle(sep3_plan):
    for z in sep3_plan.get("zones", []):
        assert z.get("vehicle_type") in ("Auto", "Tempo")
        # crates default to 0 now (manual entry); keep vehicle assertion only.
        assert z.get("total_crates", 0) >= 0


def test_sep3_retailers_have_positive_qty(sep3_plan):
    for z in sep3_plan.get("zones", []):
        for r in z.get("retailers", []):
            assert r.get("qty", 0) > 0, f"Retailer {r.get('retailer_name')} has 0 qty"


# ---- Regression: Sept 2 (past date with dispatched indents - 'indent_qty') still works ----
def test_sep2_still_works(auth_headers):
    r = requests.get(
        f"{BASE_URL}/api/route-plan",
        params={"date": PAST_DATE, "regenerate": "true"},
        headers=auth_headers
    )
    assert r.status_code == 200
    plan = r.json()
    total = sum(len(z.get("retailers", [])) for z in plan.get("zones", []))
    assert total == 18, f"Sept 2 regression: expected 18 retailers, got {total}"
    total_qty = sum(z.get("total_qty", 0) for z in plan.get("zones", []))
    assert 900 <= total_qty <= 1100, f"Sept 2 qty regression: got {total_qty}"
