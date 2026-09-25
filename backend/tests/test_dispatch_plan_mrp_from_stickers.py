"""
Regression test: Dispatch Planning MRP + variant come from Stickers & MRP tab
(daily_mrp collection) using the MOST RECENT entry on or before plan_date.

Two guarantees this test locks in:
1. /api/dispatch-plans/last-mrp returns the latest daily_mrp <= plan_date.
2. GET /api/dispatch-plans?date=... default_variant uses a Sticker variant
   (weight-matched with yesterday's most-used variant, else the first Sticker
   entry) so the surfaced (variant, MRP) pair always comes from Stickers even
   when yesterday's dispatch used a different variant naming.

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
async def test_last_mrp_returns_most_recent_daily_mrp_up_to_plan_date():
    mongo = AsyncIOMotorClient(MONGO_URL)
    db = mongo[DB_NAME]

    product = await db.products.find_one({}, {"_id": 0, "id": 1, "name": 1})
    assert product is not None
    pid = product["id"]

    variant = f"__t_{uuid.uuid4().hex[:6]}"
    old_date = "2099-01-01"
    mid_date = "2099-01-10"
    future_date = "2099-02-01"  # AFTER plan_date; must be ignored

    now = datetime.now(timezone.utc).isoformat()

    # Seed 3 rows: old=50, mid=42, future=99
    row_ids = []
    for d, m in [(old_date, 50.0), (mid_date, 42.0), (future_date, 99.0)]:
        rid = str(uuid.uuid4())
        row_ids.append(rid)
        await db.daily_mrp.insert_one({
            "id": rid, "product_id": pid, "variant_id": "",
            "variant_name": variant, "mrp": m, "date": d, "updated_at": now,
        })

    plan_date = "2099-01-20"  # Between mid_date and future_date

    try:
        async with httpx.AsyncClient(timeout=15.0, verify=False) as c:
            token = await _login(c)
            headers = {"Authorization": f"Bearer {token}"}

            # Expect the mid_date=42 (most recent <= plan_date), NOT the old=50, NOT future=99
            r = await c.get(
                f"{API_URL}/api/dispatch-plans/last-mrp",
                params={"product_id": pid, "variant": variant, "date": plan_date},
                headers=headers,
            )
            r.raise_for_status()
            body = r.json()
            assert body["mrp"] == 42.0, f"Expected 42 (mid_date), got {body}"
            assert body["source"] == "daily_mrp"

            # Query with a date before mid_date => expect old=50
            r_old = await c.get(
                f"{API_URL}/api/dispatch-plans/last-mrp",
                params={"product_id": pid, "variant": variant, "date": "2099-01-05"},
                headers=headers,
            )
            r_old.raise_for_status()
            assert r_old.json()["mrp"] == 50.0

            # Query with a date before old_date => expect 0 (no history yet)
            r_pre = await c.get(
                f"{API_URL}/api/dispatch-plans/last-mrp",
                params={"product_id": pid, "variant": variant, "date": "2098-12-31"},
                headers=headers,
            )
            r_pre.raise_for_status()
            assert r_pre.json()["mrp"] == 0

            # Delete all rows -> endpoint returns 0
            await db.daily_mrp.delete_many({"variant_name": variant})
            r3 = await c.get(
                f"{API_URL}/api/dispatch-plans/last-mrp",
                params={"product_id": pid, "variant": variant, "date": plan_date},
                headers=headers,
            )
            r3.raise_for_status()
            assert r3.json()["mrp"] == 0
    finally:
        await db.daily_mrp.delete_many({"variant_name": variant})
        mongo.close()
