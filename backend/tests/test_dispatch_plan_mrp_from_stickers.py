"""
Regression test: Dispatch Planning MRP now comes from the Stickers & MRP subtab
(daily_mrp collection, keyed by date). When no daily_mrp entry exists for the
plan date, MRP must be blank (0) - the endpoint must NOT fall back to older
daily_mrp rows, past retailer_dispatches, or sticker_mrp_overrides.

Run:
    cd /app/backend && python3 -m pytest tests/test_dispatch_plan_mrp_from_stickers.py -v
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
async def test_last_mrp_reads_daily_mrp_for_plan_date_only():
    """/api/dispatch-plans/last-mrp must:
    1. Return the daily_mrp row when it matches the plan date.
    2. Ignore daily_mrp rows for OTHER dates.
    3. Ignore retailer_dispatches history and sticker_mrp_overrides entirely.
    4. Return 0 when no daily_mrp entry exists for the exact plan date.
    """
    mongo = AsyncIOMotorClient(MONGO_URL)
    db = mongo[DB_NAME]

    product = await db.products.find_one({}, {"_id": 0, "id": 1, "name": 1})
    assert product is not None
    pid = product["id"]

    test_variant = f"__test_variant_{uuid.uuid4().hex[:6]}"
    plan_date = "2099-03-15"
    other_date = "2099-02-01"  # Older; should NOT be used
    now = datetime.now(timezone.utc).isoformat()

    # Seed daily_mrp for OTHER date (99) - must be ignored
    old_id = str(uuid.uuid4())
    await db.daily_mrp.insert_one({
        "id": old_id,
        "product_id": pid,
        "variant_id": "",
        "variant_name": test_variant,
        "mrp": 99.0,
        "date": other_date,
    })
    # Seed retailer_dispatch (77) - must be ignored
    dispatch_id = str(uuid.uuid4())
    await db.retailer_dispatches.insert_one({
        "id": dispatch_id,
        "retailer_id": "test-retailer",
        "dispatch_date": now,
        "items": [{
            "product_id": pid,
            "variant_id": "",
            "variant_name": test_variant,
            "mrp": 77.0,
            "supplied_qty": 1,
        }],
    })
    # Seed sticker_mrp_overrides (55) - must be ignored (obsolete source)
    override_id = str(uuid.uuid4())
    await db.sticker_mrp_overrides.insert_one({
        "id": override_id,
        "product_id": pid,
        "variant_id": "",
        "variant_name": test_variant,
        "mrp": 55.0,
        "created_at": now,
    })
    # Seed daily_mrp for the PLAN date (42) - this must be returned
    plan_mrp_id = str(uuid.uuid4())
    await db.daily_mrp.insert_one({
        "id": plan_mrp_id,
        "product_id": pid,
        "variant_id": "",
        "variant_name": test_variant,
        "mrp": 42.0,
        "date": plan_date,
    })

    try:
        async with httpx.AsyncClient(timeout=15.0, verify=False) as c:
            token = await _login(c)
            headers = {"Authorization": f"Bearer {token}"}

            # 1. Query WITH plan date -> expect 42
            r = await c.get(
                f"{API_URL}/api/dispatch-plans/last-mrp",
                params={"product_id": pid, "variant": test_variant, "date": plan_date},
                headers=headers,
            )
            r.raise_for_status()
            body = r.json()
            assert body["mrp"] == 42.0, f"Expected 42 from daily_mrp on plan date, got {body}"
            assert body["source"] == "daily_mrp"

            # 2. Query WITH other date -> expect 99 (verifies exact date match works)
            r_other = await c.get(
                f"{API_URL}/api/dispatch-plans/last-mrp",
                params={"product_id": pid, "variant": test_variant, "date": other_date},
                headers=headers,
            )
            r_other.raise_for_status()
            body_other = r_other.json()
            assert body_other["mrp"] == 99.0

            # 3. Query WITHOUT date -> expect 0 (must not silently return anything)
            r_no_date = await c.get(
                f"{API_URL}/api/dispatch-plans/last-mrp",
                params={"product_id": pid, "variant": test_variant},
                headers=headers,
            )
            r_no_date.raise_for_status()
            assert r_no_date.json()["mrp"] == 0

            # 4. Delete the plan_date daily_mrp -> endpoint must return 0
            #    (must NOT fall back to sticker_override=55, dispatch=77, or old daily_mrp=99)
            await db.daily_mrp.delete_one({"id": plan_mrp_id})
            r3 = await c.get(
                f"{API_URL}/api/dispatch-plans/last-mrp",
                params={"product_id": pid, "variant": test_variant, "date": plan_date},
                headers=headers,
            )
            r3.raise_for_status()
            body3 = r3.json()
            assert body3["mrp"] == 0, (
                f"After deleting plan-date daily_mrp, endpoint must return 0. "
                f"Got {body3}. Any non-zero value means a fallback path re-engaged."
            )
            assert body3["source"] == "none"
    finally:
        await db.daily_mrp.delete_many({"variant_name": test_variant})
        await db.retailer_dispatches.delete_one({"id": dispatch_id})
        await db.sticker_mrp_overrides.delete_one({"id": override_id})
        mongo.close()
