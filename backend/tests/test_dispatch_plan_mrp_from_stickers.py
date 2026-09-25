"""
Regression test: Dispatch Planning MRP now comes from Stickers & MRP subtab
(sticker_mrp_overrides) instead of yesterday's dispatch invoice. When no
sticker override exists, MRP must be blank (0) so staff sees an empty field.

Run:
    cd /app/backend && python3 -m pytest tests/test_dispatch_plan_mrp_from_stickers.py -v
"""
import os
import uuid
import pytest
import httpx
from datetime import datetime, timedelta, timezone
from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv
from pathlib import Path

load_dotenv("/app/backend/.env")

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]

# Resolve REACT_APP_BACKEND_URL from frontend/.env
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
async def test_last_mrp_only_reads_sticker_overrides():
    """/api/dispatch-plans/last-mrp must:
    1. Return the sticker override when present.
    2. Ignore daily_mrp and past retailer_dispatch history entirely.
    3. Return 0 (blank) when no sticker override exists for the pair.
    """
    mongo = AsyncIOMotorClient(MONGO_URL)
    db = mongo[DB_NAME]

    product = await db.products.find_one({}, {"_id": 0, "id": 1, "name": 1})
    assert product is not None
    pid = product["id"]

    test_variant = f"__test_variant_{uuid.uuid4().hex[:6]}"
    now = datetime.now(timezone.utc).isoformat()

    # Seed a daily_mrp AND a retailer_dispatch entry with mrp=99 (should be IGNORED)
    await db.daily_mrp.insert_many([
        {
            "id": str(uuid.uuid4()),
            "product_id": pid,
            "variant_id": "",
            "variant_name": test_variant,
            "mrp": 99.0,
            "date": (datetime.now(timezone.utc)).strftime("%Y-%m-%d"),
        }
    ])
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

    # Seed a sticker override with mrp=42 (should be RETURNED)
    override_id = str(uuid.uuid4())
    await db.sticker_mrp_overrides.insert_one({
        "id": override_id,
        "product_id": pid,
        "product_name": product.get("name", ""),
        "variant_id": "",
        "variant_name": test_variant,
        "mrp": 42.0,
        "created_at": now,
    })

    try:
        async with httpx.AsyncClient(timeout=15.0, verify=False) as c:
            token = await _login(c)
            headers = {"Authorization": f"Bearer {token}"}

            # 1. Query with the seeded sticker override -> expect 42, source sticker_override
            r = await c.get(
                f"{API_URL}/api/dispatch-plans/last-mrp",
                params={"product_id": pid, "variant": test_variant},
                headers=headers,
            )
            r.raise_for_status()
            body = r.json()
            assert body["mrp"] == 42.0, f"Expected 42 from sticker, got {body}"
            assert body["source"] == "sticker_override", f"Expected sticker_override source, got {body}"

            # 2. Query with an unknown variant -> expect 0, source none
            r2 = await c.get(
                f"{API_URL}/api/dispatch-plans/last-mrp",
                params={"product_id": pid, "variant": "__totally_unknown_variant_xyz"},
                headers=headers,
            )
            r2.raise_for_status()
            body2 = r2.json()
            assert body2["mrp"] == 0, f"Expected 0 for unknown variant, got {body2}"
            assert body2["source"] == "none"

            # 3. Delete the sticker override -> the daily_mrp (99) and dispatch (77)
            #    should NOT be returned. Expect 0.
            await db.sticker_mrp_overrides.delete_one({"id": override_id})
            r3 = await c.get(
                f"{API_URL}/api/dispatch-plans/last-mrp",
                params={"product_id": pid, "variant": test_variant},
                headers=headers,
            )
            r3.raise_for_status()
            body3 = r3.json()
            assert body3["mrp"] == 0, (
                f"After sticker delete, MRP must be 0 (blank) but got {body3}. "
                f"This would mean daily_mrp/dispatch fallback re-engaged, contrary to spec."
            )
            assert body3["source"] == "none"
    finally:
        # Cleanup seeded rows
        await db.daily_mrp.delete_many({"variant_name": test_variant})
        await db.retailer_dispatches.delete_one({"id": dispatch_id})
        await db.sticker_mrp_overrides.delete_one({"id": override_id})
        mongo.close()
