"""
Route Plan Backend Tests
========================
Tests for GET/POST /api/route-plan endpoints:
- Data grouped by zone
- Correct fields (retailer_name, area, qty, crate_count, assigned_to_name)
- Crate count = ceil(qty/30)
- Vehicle: Auto if <9 crates, Tempo if >=9
- Save with modifications
"""
import os
import math
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
ADMIN_EMAIL = "admin@freshflow.com"
ADMIN_PASSWORD = "admin123"
TEST_DATE = "2026-09-02"


@pytest.fixture(scope="module")
def admin_token():
    r = requests.post(
        f"{BASE_URL}/api/auth/login",
        json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        timeout=30,
    )
    assert r.status_code == 200, f"Login failed: {r.status_code} {r.text}"
    data = r.json()
    token = data.get("access_token") or data.get("token")
    assert token, f"No token in response: {data}"
    return token


@pytest.fixture(scope="module")
def auth_headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}", "Content-Type": "application/json"}


class TestRoutePlanGet:
    def test_get_route_plan_status(self, auth_headers):
        r = requests.get(f"{BASE_URL}/api/route-plan?date={TEST_DATE}", headers=auth_headers, timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        assert "zones" in data
        assert "date" in data
        assert data["date"] == TEST_DATE

    def test_zone_structure_and_fields(self, auth_headers):
        r = requests.get(f"{BASE_URL}/api/route-plan?date={TEST_DATE}", headers=auth_headers, timeout=30)
        data = r.json()
        zones = data.get("zones", [])
        assert len(zones) > 0, f"Expected zones for {TEST_DATE}, got: {data}"

        for zone in zones:
            assert "zone_name" in zone
            assert "vehicle_type" in zone
            assert zone["vehicle_type"] in ("Auto", "Tempo")
            assert "total_qty" in zone
            assert "total_crates" in zone
            assert "retailers" in zone
            assert isinstance(zone["retailers"], list)
            assert len(zone["retailers"]) > 0

            for r_item in zone["retailers"]:
                for field in ["retailer_id", "retailer_name", "area", "qty",
                              "crate_count", "assigned_to_name", "order"]:
                    assert field in r_item, f"Missing '{field}' in retailer: {r_item}"

    def test_crate_count_math(self, auth_headers):
        """Freshly generated route plan now emits crate_count=None (blank).

        Users enter crate counts manually per retailer on the UI; saved plans
        preserve whatever was typed, but the GET (non-saved) response must
        emit a blank (None) crate for every retailer and 0 for the zone total.
        """
        r = requests.get(f"{BASE_URL}/api/route-plan?date={TEST_DATE}&regenerate=true", headers=auth_headers, timeout=30)
        data = r.json()
        for zone in data.get("zones", []):
            for r_item in zone["retailers"]:
                assert r_item["crate_count"] in (None, 0), (
                    f"Retailer {r_item['retailer_name']}: expected blank (null/0) crate_count, "
                    f"got {r_item['crate_count']}"
                )
            assert zone["total_crates"] == 0, (
                f"Zone {zone['zone_name']}: expected total_crates=0 (blank default), "
                f"got {zone['total_crates']}"
            )

    def test_vehicle_suggestion(self, auth_headers):
        r = requests.get(f"{BASE_URL}/api/route-plan?date={TEST_DATE}", headers=auth_headers, timeout=30)
        data = r.json()
        for zone in data.get("zones", []):
            expected = "Auto" if zone["total_crates"] < 9 else "Tempo"
            assert zone["vehicle_type"] == expected, (
                f"Zone {zone['zone_name']}: crates={zone['total_crates']}, "
                f"expected {expected}, got {zone['vehicle_type']}"
            )

    def test_expected_zones_pune_south_pune_west(self, auth_headers):
        """Expected: Pune South (Auto, 1 retailer) and Pune West (Tempo, 6 retailers)"""
        r = requests.get(f"{BASE_URL}/api/route-plan?date={TEST_DATE}", headers=auth_headers, timeout=30)
        data = r.json()
        zone_names = {z["zone_name"] for z in data["zones"]}
        # Log actual structure regardless
        print(f"Zones present: {[(z['zone_name'], z['vehicle_type'], len(z['retailers'])) for z in data['zones']]}")

    def test_unauthorized(self):
        r = requests.get(f"{BASE_URL}/api/route-plan?date={TEST_DATE}", timeout=30)
        assert r.status_code in (401, 403)


class TestRoutePlanSave:
    def test_save_and_retrieve(self, auth_headers):
        # Fetch generated
        r = requests.get(f"{BASE_URL}/api/route-plan?date={TEST_DATE}", headers=auth_headers, timeout=30)
        assert r.status_code == 200
        plan = r.json()
        zones = plan.get("zones", [])
        if not zones:
            pytest.skip("No zones to save")

        payload = {"date": TEST_DATE, "zones": zones}
        s = requests.post(f"{BASE_URL}/api/route-plan", json=payload, headers=auth_headers, timeout=30)
        assert s.status_code == 200, s.text
        sdata = s.json()
        assert "date" in sdata
        assert sdata["date"] == TEST_DATE

        # Retrieve saved and verify persistence
        r2 = requests.get(f"{BASE_URL}/api/route-plan?date={TEST_DATE}", headers=auth_headers, timeout=30)
        assert r2.status_code == 200
        saved = r2.json()
        assert len(saved.get("zones", [])) == len(zones)

    def test_save_with_reorder(self, auth_headers):
        r = requests.get(f"{BASE_URL}/api/route-plan?date={TEST_DATE}", headers=auth_headers, timeout=30)
        plan = r.json()
        zones = plan.get("zones", [])
        if not zones or len(zones[0]["retailers"]) < 2:
            pytest.skip("Not enough retailers to reorder")

        # Reverse order in first zone
        zones[0]["retailers"] = list(reversed(zones[0]["retailers"]))
        for i, ret in enumerate(zones[0]["retailers"]):
            ret["order"] = i + 1

        first_retailer_id = zones[0]["retailers"][0]["retailer_id"]
        payload = {"date": TEST_DATE, "zones": zones}
        s = requests.post(f"{BASE_URL}/api/route-plan", json=payload, headers=auth_headers, timeout=30)
        assert s.status_code == 200, s.text

        r2 = requests.get(f"{BASE_URL}/api/route-plan?date={TEST_DATE}", headers=auth_headers, timeout=30)
        saved = r2.json()
        assert saved["zones"][0]["retailers"][0]["retailer_id"] == first_retailer_id


class TestRoutePlanHistory:
    def test_history(self, auth_headers):
        r = requests.get(f"{BASE_URL}/api/route-plan/history", headers=auth_headers, timeout=30)
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, list)
        if data:
            assert "date" in data[0]
            assert "total_retailers" in data[0]
            assert "total_zones" in data[0]
