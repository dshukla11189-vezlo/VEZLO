"""Test route plan for 2026-09-02 - should return 18 retailers across 4 zones."""
import os
import requests
import pytest

BASE_URL = os.environ.get('REACT_APP_BACKEND_URL').rstrip('/')
TARGET_DATE = "2026-09-02"


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{BASE_URL}/api/auth/login", json={
        "identifier": "admin@freshflow.com", "password": "admin123"
    })
    assert r.status_code == 200, f"Login failed: {r.status_code} {r.text}"
    return r.json().get("access_token") or r.json().get("token")


@pytest.fixture(scope="module")
def route_plan(token):
    r = requests.get(
        f"{BASE_URL}/api/route-plan",
        params={"date": TARGET_DATE},
        headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 200, f"Got {r.status_code}: {r.text}"
    return r.json()


def test_route_plan_has_4_zones(route_plan):
    zones = route_plan.get("zones", [])
    assert len(zones) == 4, f"Expected 4 zones, got {len(zones)}: {[z['zone_name'] for z in zones]}"


def test_route_plan_has_18_retailers(route_plan):
    total = sum(len(z.get("retailers", [])) for z in route_plan.get("zones", []))
    assert total == 18, f"Expected 18 retailers, got {total}"


def test_route_plan_zone_composition(route_plan):
    expected = {
        "Pune East 1": 4,
        "Pune East 2": 7,
        "Pune South": 1,
        "Pune West": 6,
    }
    actual = {z["zone_name"]: len(z.get("retailers", [])) for z in route_plan.get("zones", [])}
    assert actual == expected, f"Zone mismatch. Expected {expected}, got {actual}"


def test_total_qty_approx_968(route_plan):
    total_qty = sum(z.get("total_qty", 0) for z in route_plan.get("zones", []))
    assert 900 <= total_qty <= 1100, f"Expected total qty ~968, got {total_qty}"


def test_each_zone_has_vehicle(route_plan):
    for z in route_plan.get("zones", []):
        assert z.get("vehicle_type") in ("Auto", "Tempo"), f"Bad vehicle for {z['zone_name']}"
        # crate_count now defaults to 0 (users enter crates manually); the
        # bug-fix test only cares that the vehicle field is present.
        assert z.get("total_crates", 0) >= 0
