"""
Regression test: dispatch variant_name drift is corrected on read.

Bug (Feb 2026 prod): field team Record Rejection dropdown for D Store /
Tomato Hybrid showed two rows both labeled "1000+ gm" even though the
retailer had 500+ gm dispatches in the last 30 days. Root cause: the
Dispatch Planning auto-fill wrote the Stickers & MRP default variant
name onto retailer dispatch lines, so a dispatch item ended up with
`variant_id` pointing to the 500+ gm packaging but `variant_name`
snapshotted as "1000+ gm". The rejection dropdown iterates dispatch
items, dedupes by (product_id, variant_id) and displays variant_name -
so both variants appeared under the same label.

Fix: overlay canonical variant_name from qc_packaging when the API
returns dispatches (`GET /api/retailer-dispatches` and the field-team
retailer dispatches endpoint).
"""
import os
import uuid
import asyncio
import httpx
from dotenv import load_dotenv
from pathlib import Path
from motor.motor_asyncio import AsyncIOMotorClient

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


async def _login(client: httpx.AsyncClient, identifier: str, password: str) -> str:
    r = await client.post(
        f"{API_URL}/api/auth/login",
        json={"identifier": identifier, "password": password},
    )
    r.raise_for_status()
    return r.json()["token"]


async def test_variant_name_drift_is_overlaid_on_dispatches():
    mongo = AsyncIOMotorClient(MONGO_URL)
    db = mongo[DB_NAME]

    seed_ret = f"pytest-drift-retailer-{uuid.uuid4()}"
    seed_v500 = f"pytest-drift-v500-{uuid.uuid4()}"
    seed_v1000 = f"pytest-drift-v1000-{uuid.uuid4()}"
    seed_disp = f"pytest-drift-disp-{uuid.uuid4()}"

    try:
        # Seed retailer
        await db.users.insert_one({
            "id": seed_ret,
            "email": f"{seed_ret}@x.com",
            "role": "retailer",
            "name": "PyTest Drift Retailer",
            "company_name": "PyTest Drift Retailer",
            "zone": "PyTest",
            "status": "active",
            "commission_percentage": 0,
        })

        # Seed 2 packaging variants with CANONICAL names.
        await db.qc_packaging.insert_one({
            "id": seed_v500,
            "name": "500+ gm",
            "weight_gm": 500.0,
            "verticals": ["retail"],
        })
        await db.qc_packaging.insert_one({
            "id": seed_v1000,
            "name": "1000+ gm",
            "weight_gm": 1000.0,
            "verticals": ["retail"],
        })

        # Seed a dispatch with the drifted item: variant_id points to 500+ gm
        # but variant_name was snapshotted as "1000+ gm" (bug scenario).
        await db.retailer_dispatches.insert_one({
            "id": seed_disp,
            "retailer_id": seed_ret,
            "retailer_name": "PyTest Drift Retailer",
            "dispatch_date": "2026-09-01T00:00:00.000Z",
            "items": [
                {
                    "product_id": "pytest-drift-product",
                    "product_name": "Tomato Hybrid",
                    "variant_id": seed_v500,
                    "variant_name": "1000+ gm",  # <-- DRIFT
                    "supplied_qty": 5,
                    "mrp": 20,
                    "total_value": 100,
                },
                # And a clean 1000+ gm item so we can prove the dropdown
                # would have collapsed both into "1000+ gm" without the fix.
                {
                    "product_id": "pytest-drift-product",
                    "product_name": "Tomato Hybrid",
                    "variant_id": seed_v1000,
                    "variant_name": "1000+ gm",
                    "supplied_qty": 3,
                    "mrp": 40,
                    "total_value": 120,
                },
            ],
            "commission_percentage": 0,
            "total_mrp_value": 220,
            "net_payable": 220,
        })

        async with httpx.AsyncClient(timeout=15) as client:
            token = await _login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
            # Admin endpoint used by the rejection modal.
            r = await client.get(
                f"{API_URL}/api/retailer-dispatches",
                params={"retailer_id": seed_ret},
                headers={"Authorization": f"Bearer {token}"},
            )
            r.raise_for_status()
            admin_dispatches = r.json()

        assert len(admin_dispatches) == 1
        items = admin_dispatches[0]["items"]
        by_vid = {it["variant_id"]: it for it in items}
        # After overlay, the drifted item's variant_name matches the
        # CURRENT canonical name of its variant_id ("500+ gm"), not the
        # snapshotted "1000+ gm".
        assert by_vid[seed_v500]["variant_name"] == "500+ gm", (
            f"Drift not corrected. Got {by_vid[seed_v500]['variant_name']!r}, expected '500+ gm'."
        )
        assert by_vid[seed_v1000]["variant_name"] == "1000+ gm"
    finally:
        await db.retailer_dispatches.delete_one({"id": seed_disp})
        await db.qc_packaging.delete_one({"id": seed_v500})
        await db.qc_packaging.delete_one({"id": seed_v1000})
        await db.users.delete_one({"id": seed_ret})
        mongo.close()


if __name__ == "__main__":
    asyncio.run(test_variant_name_drift_is_overlaid_on_dispatches())
    print("PASS: dispatch variant_name drift regression")
