"""
Regression test: Dispatch Planning "Not Available" flag.

Verifies that a product marked not_available on a saved dispatch plan is:
- Excluded from /api/dispatch-plans/for-retailer lines
- Listed in the response's not_available_product_ids

The frontend uses not_available_product_ids to filter indent items from the
dispatch modal, so this test is the backend contract for that behavior.
"""
import os
import uuid
import pytest
import httpx
from datetime import datetime, timezone
from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv
from pathlib import Path

load_dotenv("/app/backend/.env")

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]

API_URL = None
for line in Path("/app/frontend/.env").read_text().splitlines():
    if line.startswith("REACT_APP_BACKEND_URL"):
        API_URL = line.split("=", 1)[1].strip().strip('"')
        break

ADMIN_EMAIL = "admin@freshflow.com"
ADMIN_PASSWORD = "admin123"


async def _login(client: httpx.AsyncClient) -> str:
    r = await client.post(
        f"{API_URL}/api/auth/login",
        json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
    )
    r.raise_for_status()
    return r.json()["token"]


@pytest.mark.asyncio
async def test_not_available_hides_product_from_dispatch_modal_source():
    mongo = AsyncIOMotorClient(MONGO_URL)
    db = mongo[DB_NAME]

    # Pick two products so we can prove one is filtered and the other survives.
    prods = await db.products.find({}, {"_id": 0, "id": 1, "name": 1}).limit(2).to_list(2)
    assert len(prods) == 2, "Need at least 2 products in DB to run this test"
    hidden_pid, hidden_name = prods[0]["id"], prods[0]["name"]
    visible_pid, visible_name = prods[1]["id"], prods[1]["name"]

    test_date = "2099-02-15"
    test_retailer_id = f"test-retailer-{uuid.uuid4().hex[:6]}"

    # Wipe any prior test rows on this date
    await db.dispatch_plans.delete_many({"plan_date": test_date})

    async with httpx.AsyncClient(timeout=15.0, verify=False) as c:
        token = await _login(c)
        headers = {"Authorization": f"Bearer {token}"}

        # Save two products: one marked not_available, one normal
        payload = {
            "date": test_date,
            "products": [
                {
                    "product_id": hidden_pid,
                    "product_name": hidden_name,
                    "not_available": True,
                    "planned_total_qty": 0,
                    "variants": [],
                    "retailers": [{
                        "retailer_id": test_retailer_id,
                        "retailer_name": "X",
                        "indent_qty": 5,
                        "planned_qty": 0,
                        "variant": "",
                        "variant_id": "",
                        "mrp": 0,
                    }],
                },
                {
                    "product_id": visible_pid,
                    "product_name": visible_name,
                    "not_available": False,
                    "planned_total_qty": 5,
                    "variants": [{"variant": "1 kg", "variant_id": "", "mrp": 100, "planned_qty": 5}],
                    "retailers": [{
                        "retailer_id": test_retailer_id,
                        "retailer_name": "X",
                        "indent_qty": 5,
                        "planned_qty": 5,
                        "variant": "1 kg",
                        "variant_id": "",
                        "mrp": 100,
                    }],
                },
            ],
        }
        r_save = await c.post(f"{API_URL}/api/dispatch-plans/save", json=payload, headers=headers)
        assert r_save.status_code == 200, r_save.text

        # Fetch for-retailer
        r_fr = await c.get(
            f"{API_URL}/api/dispatch-plans/for-retailer",
            params={"date": test_date, "retailer_id": test_retailer_id},
            headers=headers,
        )
        assert r_fr.status_code == 200, r_fr.text
        data = r_fr.json()
        na_ids = data.get("not_available_product_ids") or []
        assert hidden_pid in na_ids, (
            f"Expected hidden product {hidden_pid} in not_available_product_ids, got {na_ids}"
        )
        assert visible_pid not in na_ids
        line_pids = [line["product_id"] for line in data.get("lines", [])]
        assert hidden_pid not in line_pids, (
            f"Hidden product should not appear in plan lines, got {line_pids}"
        )
        assert visible_pid in line_pids

    # Cleanup
    await db.dispatch_plans.delete_many({"plan_date": test_date})
    mongo.close()
