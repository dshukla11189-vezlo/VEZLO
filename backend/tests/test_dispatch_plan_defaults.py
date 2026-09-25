"""Backend regression tests for MRP autofill enhancements (iteration 66).

Focus: verify GET /api/dispatch-plans/<date> returns default_variant/default_mrp
even when yesterday has no dispatch history but day-before-yesterday does
(D-2 fallback via `_fill_defaults_from`).
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from motor.motor_asyncio import AsyncIOMotorClient

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://produce-hub-122.preview.emergentagent.com").rstrip("/")
MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.environ.get("DB_NAME", "test_database")


# ---------- Fixtures ----------

@pytest.fixture(scope="module")
def admin_token():
    r = requests.post(f"{BASE_URL}/api/auth/login", json={
        "identifier": "admin@freshflow.com", "password": "admin123"
    }, timeout=20)
    assert r.status_code == 200, f"Login failed: {r.status_code} {r.text[:200]}"
    return r.json().get("token") or r.json().get("access_token")


@pytest.fixture(scope="module")
def auth_headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


@pytest.fixture(scope="module")
def mongo():
    return AsyncIOMotorClient(MONGO_URL)[DB_NAME]


# ---------- Helpers ----------

async def _pick_a_product(mongo):
    p = await mongo.products.find_one({}, {"_id": 0, "id": 1, "name": 1, "unit": 1})
    return p


# ---------- Tests ----------

class TestDispatchPlanDefaults:
    """Verify D-1 -> D-2 fallback for default_variant/default_mrp."""

    def test_get_dispatch_plan_status(self, auth_headers):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        r = requests.get(f"{BASE_URL}/api/dispatch-plans?date={today}", headers=auth_headers, timeout=30)
        assert r.status_code == 200, r.text[:300]
        data = r.json()
        assert "products" in data
        assert isinstance(data["products"], list)

    def test_get_dispatch_plan_returns_default_fields(self, auth_headers):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        r = requests.get(f"{BASE_URL}/api/dispatch-plans?date={today}", headers=auth_headers, timeout=30)
        assert r.status_code == 200
        products = r.json().get("products", [])
        # Every product exposes default_variant and default_mrp keys
        for p in products[:20]:
            assert "default_variant" in p
            assert "default_mrp" in p
            assert "variants" in p and isinstance(p["variants"], list)

    @pytest.mark.asyncio
    async def test_d2_fallback_populates_defaults(self, auth_headers, mongo):
        """Seed a retailer_dispatch for D-2 (no D-1). Expect default_variant/mrp to populate."""
        product = await _pick_a_product(mongo)
        if not product:
            pytest.skip("No products in DB")
        pid = product["id"]

        # Use a date far in the future to avoid colliding with real data
        base = datetime(2099, 6, 15)
        plan_date = base.strftime("%Y-%m-%d")
        dby_date = (base - timedelta(days=2)).strftime("%Y-%m-%d")

        # Ensure no D-1 or D-2 dispatch present for the date range
        yday_date = (base - timedelta(days=1)).strftime("%Y-%m-%d")
        await mongo.retailer_dispatches.delete_many({
            "dispatch_date": {"$regex": f"^(?:{yday_date}|{dby_date})"}
        })
        await mongo.dispatch_plans.delete_many({"plan_date": plan_date})
        await mongo.retailer_indents.delete_many({"indent_date": {"$regex": f"^{plan_date}"}})

        # Seed retailer_indents for plan_date so the product surfaces
        indent_id = str(uuid.uuid4())
        await mongo.retailer_indents.insert_one({
            "id": indent_id,
            "indent_date": plan_date + "T05:00:00Z",
            "retailer_id": "TEST_RID_FALLBACK",
            "retailer_name": "TEST_Retailer_Fallback",
            "items": [{
                "product_id": pid,
                "product_name": product.get("name"),
                "quantity": 5,
                "variant_id": "",
            }],
        })

        # Seed retailer_dispatch on D-2 (day-before-yesterday) only
        disp_id = str(uuid.uuid4())
        await mongo.retailer_dispatches.insert_one({
            "id": disp_id,
            "dispatch_date": dby_date + "T05:00:00Z",
            "retailer_id": "TEST_RID_FALLBACK",
            "items": [
                {"product_id": pid, "variant_name": "TEST_500g Packet", "variant_id": "", "mrp": 77.0, "supplied_qty": 3},
                {"product_id": pid, "variant_name": "TEST_500g Packet", "variant_id": "", "mrp": 77.0, "supplied_qty": 2},
            ],
        })

        try:
            r = requests.get(f"{BASE_URL}/api/dispatch-plans?date={plan_date}", headers=auth_headers, timeout=30)
            assert r.status_code == 200, r.text[:300]
            products = r.json().get("products", [])
            match = next((p for p in products if p["product_id"] == pid), None)
            assert match is not None, f"Product {pid} not present in response"
            assert match.get("default_variant") == "TEST_500g Packet", f"Expected D-2 fallback default_variant, got {match.get('default_variant')!r}"
            assert abs(float(match.get("default_mrp") or 0) - 77.0) < 0.001, f"Expected D-2 fallback default_mrp=77, got {match.get('default_mrp')!r}"
        finally:
            # Cleanup
            await mongo.retailer_indents.delete_one({"id": indent_id})
            await mongo.retailer_dispatches.delete_one({"id": disp_id})

    def test_last_mrp_endpoint_accessible(self, auth_headers):
        r = requests.get(
            f"{BASE_URL}/api/dispatch-plans/last-mrp?product_id=nonexistent&variant=TEST_None",
            headers=auth_headers, timeout=20,
        )
        assert r.status_code == 200
        data = r.json()
        assert "mrp" in data
        assert "source" in data
