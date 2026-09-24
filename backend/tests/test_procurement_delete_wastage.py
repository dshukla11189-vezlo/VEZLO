"""
Regression test for procurement DELETE wastage sync.

Reproduces the bug: after deleting a duplicate procurement, daily_stock_status
still held the inflated purchase_qty so wastage was stale. This test:

1. Creates a synthetic daily_stock_status row (opening=10, closing=2, dispatch=3)
2. Inserts two procurements on the same date for the same product (5 kg each)
3. Calls the CREATE flow via API for the second (so purchase_qty = 10)
4. Closes the stock (status=closed) so wastage_qty = max(0, 10+10-3-2) = 15
5. Calls DELETE for the second procurement
6. Asserts purchase_qty is back to 5, wastage_qty = max(0, 10+5-3-2) = 10,
   wastage_value uses new avg_price, and COGS recompute is triggered.

Run:
    cd /app/backend && python3 -m pytest tests/test_procurement_delete_wastage.py -v
"""
import os
import uuid
import asyncio
import pytest
import httpx
from datetime import datetime, timezone, timedelta
from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")

API_URL = os.environ.get("REACT_APP_BACKEND_URL", "http://localhost:8001")
if not API_URL.startswith("http"):
    # frontend/.env format
    from pathlib import Path
    for line in Path("/app/frontend/.env").read_text().splitlines():
        if line.startswith("REACT_APP_BACKEND_URL"):
            API_URL = line.split("=", 1)[1].strip().strip('"')
            break

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]

ADMIN_EMAIL = "admin@freshflow.com"
ADMIN_PASSWORD = "admin123"


async def _login(client: httpx.AsyncClient) -> str:
    resp = await client.post(
        f"{API_URL}/api/auth/login",
        json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
    )
    resp.raise_for_status()
    return resp.json()["token"]


@pytest.mark.asyncio
async def test_delete_procurement_reverses_wastage():
    mongo = AsyncIOMotorClient(MONGO_URL)
    db = mongo[DB_NAME]

    # Pick any product from the DB
    product = await db.products.find_one({}, {"_id": 0, "id": 1, "name": 1})
    assert product is not None, "No products in DB to test with"
    product_id = product["id"]
    product_name = product["name"]

    # Use a date far in the past to avoid touching real data
    test_date = "2099-01-15"

    # Seed a closed daily_stock_status row with known values
    stock_id = str(uuid.uuid4())
    next_stock_id = str(uuid.uuid4())
    next_date = "2099-01-16"
    await db.daily_stock_status.delete_many({"date": {"$in": [test_date, next_date]}, "product_id": product_id})
    await db.daily_stock_status.insert_one({
        "id": stock_id,
        "date": test_date,
        "product_id": product_id,
        "product_name": product_name,
        "opening_qty": 10.0,
        "purchase_qty": 0.0,
        "purchase_value": 0.0,
        "dispatch_qty": 3.0,
        "closing_qty": 2.0,
        "wastage_qty": 0.0,
        "wastage_value": 0.0,
        "avg_price": 0.0,
        "status": "open",
        "closed_at": None,
    })
    # Seed a NEXT-DAY closed row whose opening MUST chain from test_date's closing
    await db.daily_stock_status.insert_one({
        "id": next_stock_id,
        "date": next_date,
        "product_id": product_id,
        "product_name": product_name,
        "opening_qty": 999.0,  # deliberately wrong - forward-chain must fix this to 2.0
        "purchase_qty": 0.0,
        "purchase_value": 0.0,
        "dispatch_qty": 1.0,
        "closing_qty": 0.0,
        "wastage_qty": 998.0,  # deliberately wrong - must recompute to max(0, 2+0-1-0)=1
        "wastage_value": 998.0 * 50.0,
        "avg_price": 50.0,
        "status": "closed",
        "closed_at": datetime.now(timezone.utc).isoformat(),
    })

    # Clean any leftover test procurements on this date
    await db.procurements.delete_many({"date": {"$regex": f"^{test_date}"}})

    async with httpx.AsyncClient(timeout=30.0, verify=False) as client:
        token = await _login(client)
        headers = {"Authorization": f"Bearer {token}"}

        # Create TWO identical procurements (5 kg @ Rs 100/kg = Rs 500 each)
        proc_ids = []
        for _ in range(2):
            payload = {
                "date": f"{test_date}T00:00:00+00:00",
                "farmer_id": "test-farmer",
                "farmer_name": "TestFarmer",
                "products": [{
                    "product_id": product_id,
                    "product_name": product_name,
                    "quantity": 5.0,
                    "unit": "Kg",
                    "unit_size": "",
                    "rate": 100.0,
                    "total": 500.0,
                }],
                "total_amount": 500.0,
                "paid_amount": 0.0,
                "pending_amount": 500.0,
                "payment_status": "pending",
            }
            resp = await client.post(f"{API_URL}/api/procurement", json=payload, headers=headers)
            assert resp.status_code in (200, 201), f"Create failed: {resp.status_code} {resp.text}"
            proc_ids.append(resp.json()["id"])

        # Give the async COGS-recompute task a moment
        await asyncio.sleep(0.5)

        # After creation, purchase_qty should be 10 kg (5+5)
        row = await db.daily_stock_status.find_one({"id": stock_id}, {"_id": 0})
        assert row is not None
        assert abs(row["purchase_qty"] - 10.0) < 0.01, f"Expected 10.0 purchase_qty, got {row['purchase_qty']}"
        assert abs(row["purchase_value"] - 1000.0) < 0.01, f"Expected 1000.0 purchase_value, got {row['purchase_value']}"

        # Close the stock so the DELETE flow will hit the wastage-recalc branch
        # wastage_qty = max(0, opening + purchase - dispatch - closing) = 10 + 10 - 3 - 2 = 15
        await db.daily_stock_status.update_one(
            {"id": stock_id},
            {"$set": {
                "status": "closed",
                "closed_at": datetime.now(timezone.utc).isoformat(),
                "wastage_qty": 15.0,
                "wastage_value": 1500.0,  # 15 * 100
                "wastage_percent": (15.0 / 20.0) * 100,
                "avg_price": 100.0,
            }}
        )

        # DELETE the second (duplicate) procurement
        del_resp = await client.delete(f"{API_URL}/api/procurement/{proc_ids[1]}", headers=headers)
        assert del_resp.status_code == 200, f"Delete failed: {del_resp.status_code} {del_resp.text}"

        # Give async COGS-recompute a moment
        await asyncio.sleep(0.5)

        # After delete: purchase_qty should be 5, purchase_value = 500,
        # avg_price = 100, wastage_qty = max(0, 10+5-3-2) = 10, wastage_value = 10*100 = 1000
        row_after = await db.daily_stock_status.find_one({"id": stock_id}, {"_id": 0})
        assert row_after is not None
        assert abs(row_after["purchase_qty"] - 5.0) < 0.01, \
            f"Expected 5.0 purchase_qty after delete, got {row_after['purchase_qty']}"
        assert abs(row_after["purchase_value"] - 500.0) < 0.01, \
            f"Expected 500.0 purchase_value after delete, got {row_after['purchase_value']}"
        assert abs(row_after["avg_price"] - 100.0) < 0.01, \
            f"Expected 100.0 avg_price after delete, got {row_after['avg_price']}"
        assert abs(row_after["wastage_qty"] - 10.0) < 0.01, \
            f"Expected 10.0 wastage_qty after delete, got {row_after['wastage_qty']}"
        assert abs(row_after["wastage_value"] - 1000.0) < 0.01, \
            f"Expected 1000.0 wastage_value after delete, got {row_after['wastage_value']}"

        # Delete the remaining procurement — should zero out purchase_qty and wastage_qty
        del_resp2 = await client.delete(f"{API_URL}/api/procurement/{proc_ids[0]}", headers=headers)
        assert del_resp2.status_code == 200

        row_zero = await db.daily_stock_status.find_one({"id": stock_id}, {"_id": 0})
        assert abs(row_zero["purchase_qty"] - 0.0) < 0.01, \
            f"Expected 0.0 purchase_qty after both deletes, got {row_zero['purchase_qty']}"
        # wastage_qty = max(0, 10+0-3-2) = 5
        assert abs(row_zero["wastage_qty"] - 5.0) < 0.01, \
            f"Expected 5.0 wastage_qty after both deletes, got {row_zero['wastage_qty']}"

        # ---- Forward-chain assertions ----
        # The seeded next-day row had opening=999 (wrong) and wastage=998 (wrong).
        # After delete's recompute helper runs, opening should be chained to 2.0
        # (test_date's closing_qty) and wastage recomputed to max(0, 2+0-1-0) = 1.
        next_row = await db.daily_stock_status.find_one({"id": next_stock_id}, {"_id": 0})
        assert next_row is not None
        assert abs(next_row["opening_qty"] - 2.0) < 0.01, \
            f"Expected next-day opening=2.0 (chained), got {next_row['opening_qty']}"
        assert abs(next_row["wastage_qty"] - 1.0) < 0.01, \
            f"Expected next-day wastage=1.0 (recomputed), got {next_row['wastage_qty']}"

    # Cleanup
    await db.daily_stock_status.delete_many({"id": {"$in": [stock_id, next_stock_id]}})
    mongo.close()
