"""
Regression test: retailer invoice creation must NOT collapse two items of the
same product + variant into one line when their unit price (mrp) differs.

Bug (Feb 2026): Admin invoices Tomato Hybrid 500gm at Rs.20 and 1000gm at
Rs.38 in one invoice. The frontend sent both as selected_items, but the
backend combined lines by (product_id, variant_name) only, so if two lines
shared the same variant text ("500+ gm"), they were merged - qty summed,
first item's price kept. Retailer got billed at the wrong rate.

Fix: /app/backend/routes/retailer_portal.py `create_retailer_invoice` and
`regenerate_retailer_invoice` now key the combine bucket on
(product_id, variant_name, mrp), so different unit prices stay as separate
lines. Items with the SAME product + variant + mrp still merge (dispatched
twice at Rs.20 -> one line with summed qty).
"""
import os
import uuid
import asyncio
import httpx
from datetime import datetime, timezone
from pathlib import Path
from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv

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


async def test_invoice_lines_split_by_price():
    mongo = AsyncIOMotorClient(MONGO_URL)
    db = mongo[DB_NAME]

    seed_ret = f"pytest-priceinv-retailer-{uuid.uuid4()}"
    seed_disp = f"pytest-priceinv-disp-{uuid.uuid4()}"
    invoice_id_to_cleanup = None

    try:
        # Seed retailer with 0% commission for easy math
        await db.users.insert_one({
            "id": seed_ret,
            "email": f"{seed_ret}@x.com",
            "role": "retailer",
            "name": "PyTest Price-Split Retailer",
            "company_name": "PyTest PriceSplit",
            "zone": "PyTest",
            "status": "active",
            "commission_percentage": 0,
            "upfront_collection_percentage": 0,
        })

        # Seed a dispatch containing TWO Tomato Hybrid items at the same
        # variant text but DIFFERENT prices. Third item is a duplicate at
        # the same price -> must collapse. Fourth is a different variant.
        # Expected invoice lines:
        #   - Tomato Hybrid | 500+ gm | mrp=20 | qty=15 (5+10 merged)
        #   - Tomato Hybrid | 500+ gm | mrp=38 | qty=8  (different price)
        #   - Tomato Hybrid | 1000+ gm | mrp=50 | qty=3 (different variant)
        await db.retailer_dispatches.insert_one({
            "id": seed_disp,
            "retailer_id": seed_ret,
            "retailer_name": "PyTest PriceSplit",
            "dispatch_date": "2026-10-01T00:00:00.000Z",
            "items": [
                {
                    "product_id": "pytest-priceinv-tomato",
                    "product_name": "Tomato Hybrid",
                    "variant_id": "pytest-priceinv-500",
                    "variant_name": "500+ gm",
                    "supplied_qty": 5,
                    "mrp": 20,
                    "total_value": 100,
                },
                {
                    "product_id": "pytest-priceinv-tomato",
                    "product_name": "Tomato Hybrid",
                    "variant_id": "pytest-priceinv-500",
                    "variant_name": "500+ gm",
                    "supplied_qty": 8,
                    "mrp": 38,
                    "total_value": 304,
                },
                {
                    "product_id": "pytest-priceinv-tomato",
                    "product_name": "Tomato Hybrid",
                    "variant_id": "pytest-priceinv-500",
                    "variant_name": "500+ gm",
                    "supplied_qty": 10,
                    "mrp": 20,
                    "total_value": 200,
                },
                {
                    "product_id": "pytest-priceinv-tomato",
                    "product_name": "Tomato Hybrid",
                    "variant_id": "pytest-priceinv-1000",
                    "variant_name": "1000+ gm",
                    "supplied_qty": 3,
                    "mrp": 50,
                    "total_value": 150,
                },
            ],
            "commission_percentage": 0,
            "total_mrp_value": 754,
            "net_payable": 754,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })

        selected_items = [
            {
                "dispatch_id": seed_disp,
                "item_index": 0,
                "product_id": "pytest-priceinv-tomato",
                "product_name": "Tomato Hybrid",
                "variant_name": "500+ gm",
                "supplied_qty": 5,
                "rejected_qty": 0,
                "net_qty": 5,
                "quantity": 5,
                "mrp": 20,
                "total_value": 100,
            },
            {
                "dispatch_id": seed_disp,
                "item_index": 1,
                "product_id": "pytest-priceinv-tomato",
                "product_name": "Tomato Hybrid",
                "variant_name": "500+ gm",
                "supplied_qty": 8,
                "rejected_qty": 0,
                "net_qty": 8,
                "quantity": 8,
                "mrp": 38,
                "total_value": 304,
            },
            {
                "dispatch_id": seed_disp,
                "item_index": 2,
                "product_id": "pytest-priceinv-tomato",
                "product_name": "Tomato Hybrid",
                "variant_name": "500+ gm",
                "supplied_qty": 10,
                "rejected_qty": 0,
                "net_qty": 10,
                "quantity": 10,
                "mrp": 20,
                "total_value": 200,
            },
            {
                "dispatch_id": seed_disp,
                "item_index": 3,
                "product_id": "pytest-priceinv-tomato",
                "product_name": "Tomato Hybrid",
                "variant_name": "1000+ gm",
                "supplied_qty": 3,
                "rejected_qty": 0,
                "net_qty": 3,
                "quantity": 3,
                "mrp": 50,
                "total_value": 150,
            },
        ]

        async with httpx.AsyncClient(timeout=20) as client:
            token = await _login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
            r = await client.post(
                f"{API_URL}/api/retailer-invoices",
                json={
                    "retailer_id": seed_ret,
                    "invoice_date": "2026-10-01T00:00:00.000Z",
                    "dispatch_ids": [seed_disp],
                    "selected_items": selected_items,
                    "remarks": "pytest price-split invoice",
                },
                headers={"Authorization": f"Bearer {token}"},
            )
            r.raise_for_status()
            resp = r.json()
            invoice_id_to_cleanup = resp.get("id")

        # Read back the stored invoice
        invoice = await db.retailer_invoices.find_one({"id": invoice_id_to_cleanup})
        assert invoice is not None, "Invoice not found after creation"
        items = invoice.get("items", [])

        # Bucket by (variant_name, mrp)
        buckets = {}
        for it in items:
            key = (it.get("variant_name"), round(float(it.get("mrp") or 0), 2))
            buckets.setdefault(key, {"qty": 0, "count": 0, "total_value": 0})
            buckets[key]["qty"] += float(it.get("quantity") or 0)
            buckets[key]["count"] += 1
            buckets[key]["total_value"] += float(it.get("total_value") or 0)

        # Expectations:
        assert ("500+ gm", 20.0) in buckets, f"Missing 500+gm @ 20 bucket. Got: {list(buckets.keys())}"
        assert ("500+ gm", 38.0) in buckets, f"Missing 500+gm @ 38 bucket. Got: {list(buckets.keys())}"
        assert ("1000+ gm", 50.0) in buckets, f"Missing 1000+gm @ 50 bucket. Got: {list(buckets.keys())}"

        # 500+gm @ 20 must have merged qty 5+10 = 15 into ONE line
        b20 = buckets[("500+ gm", 20.0)]
        assert b20["count"] == 1, f"500+gm @ 20 should be 1 line, got {b20['count']}"
        assert b20["qty"] == 15, f"500+gm @ 20 qty must be 15 (5+10), got {b20['qty']}"

        # 500+gm @ 38 must be its OWN line, NOT merged into the @20 line
        b38 = buckets[("500+ gm", 38.0)]
        assert b38["count"] == 1, f"500+gm @ 38 should be 1 line, got {b38['count']}"
        assert b38["qty"] == 8, f"500+gm @ 38 qty must be 8, got {b38['qty']}"

        # 1000+gm @ 50 stays separate (different variant AND price)
        b50 = buckets[("1000+ gm", 50.0)]
        assert b50["count"] == 1
        assert b50["qty"] == 3

        # Overall: 3 line items total (NOT 1, NOT 2)
        assert len(items) == 3, f"Expected 3 invoice lines, got {len(items)}: {items}"

        # Gross value = 100 + 304 + 200 + 150 = 754
        assert abs(float(invoice.get("gross_value") or 0) - 754) < 0.01, invoice.get("gross_value")

    finally:
        if invoice_id_to_cleanup:
            await db.retailer_invoices.delete_one({"id": invoice_id_to_cleanup})
        await db.retailer_dispatches.delete_one({"id": seed_disp})
        await db.users.delete_one({"id": seed_ret})
        mongo.close()


if __name__ == "__main__":
    asyncio.run(test_invoice_lines_split_by_price())
    print("PASS: invoice line items split correctly by unit price")
