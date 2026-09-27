"""
Regression test: pending-breakdown counts only invoices with a real balance.

Bug (Feb 2026): the /api/retailer-invoices/pending-breakdown endpoint counted
`pending_invoice_count` as the number of docs matching status in [pending,
partial], but ignored whether an invoice was already fully covered by
payments + credit note adjustments. That resulted in inflated counts (e.g.
Anjali showed 7 pending in the modal while only 2 had a real balance).

The fix: compute `_remaining` per invoice inside the aggregation, drop rows
where `_remaining <= 0.5` BEFORE the $group step, then sum. Both amount and
count now line up.
"""
import os
import uuid
import asyncio
import pytest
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


async def _login(client: httpx.AsyncClient) -> str:
    r = await client.post(
        f"{API_URL}/api/auth/login",
        json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
    )
    r.raise_for_status()
    return r.json()["token"]


@pytest.mark.asyncio
async def test_pending_breakdown_ignores_fully_settled_invoices():
    """Seed 3 invoices for a synthetic retailer: 2 with a real balance,
    1 that carries status=partial but is fully covered by credit notes.
    Endpoint should return pending_invoice_count=2, not 3."""
    mongo = AsyncIOMotorClient(MONGO_URL)
    db = mongo[DB_NAME]

    seed_rid = f"pytest-pending-breakdown-{uuid.uuid4()}"
    seed_email = f"{seed_rid}@example.com"

    try:
        # Seed a retailer user
        await db.users.insert_one({
            "id": seed_rid,
            "email": seed_email,
            "role": "retailer",
            "name": "PyTest Pending Retailer",
            "company_name": "PyTest Pending Retailer",
            "zone": "PyTest Zone",
            "status": "active",
            "commission_percentage": 0,
        })

        base_invoice = {
            "retailer_id": seed_rid,
            "retailer_name": "PyTest Pending Retailer",
            "commission_percentage": 0,
            "items": [],
            "invoice_date": "2026-09-01T00:00:00.000Z",
        }
        # 1) Real pending: net=500, paid=0, cn=0 -> remaining 500
        await db.retailer_invoices.insert_one({
            **base_invoice,
            "id": f"{seed_rid}-1",
            "invoice_number": "PT-INV-1",
            "status": "pending",
            "net_payable": 500,
            "paid_amount": 0,
            "total_credit_adjusted": 0,
        })
        # 2) Real partial: net=800, paid=300, cn=0 -> remaining 500
        await db.retailer_invoices.insert_one({
            **base_invoice,
            "id": f"{seed_rid}-2",
            "invoice_number": "PT-INV-2",
            "status": "partial",
            "net_payable": 800,
            "paid_amount": 300,
            "total_credit_adjusted": 0,
        })
        # 3) Zombie partial: net=331.5, paid=4.25, cn=327.25 -> remaining 0
        #    (mirrors the real Anjali ANJ-INV-31AUG2026-001 case)
        await db.retailer_invoices.insert_one({
            **base_invoice,
            "id": f"{seed_rid}-3",
            "invoice_number": "PT-INV-3",
            "status": "partial",
            "net_payable": 331.5,
            "paid_amount": 4.25,
            "total_credit_adjusted": 327.25,
        })

        async with httpx.AsyncClient(timeout=15) as client:
            token = await _login(client)
            r = await client.get(
                f"{API_URL}/api/retailer-invoices/pending-breakdown",
                params={"retailer_id": seed_rid, "start_date": "2026-08-01", "end_date": "2026-09-30"},
                headers={"Authorization": f"Bearer {token}"},
            )
            r.raise_for_status()
            rows = r.json()

        assert len(rows) == 1, f"Expected 1 retailer row, got {len(rows)}: {rows}"
        row = rows[0]
        # Only the two real-balance invoices should be counted.
        assert row["pending_invoice_count"] == 2, (
            f"Zombie invoice inflated the count: got {row['pending_invoice_count']} "
            f"(want 2). row={row}"
        )
        # Amount is 500 + 500 = 1000, zombie remaining=0 stays out.
        assert abs(row["pending_amount"] - 1000.0) < 0.01, row
    finally:
        # Clean up regardless of pass/fail
        await db.retailer_invoices.delete_many({"retailer_id": seed_rid})
        await db.users.delete_one({"id": seed_rid})
        mongo.close()


if __name__ == "__main__":
    asyncio.run(test_pending_breakdown_ignores_fully_settled_invoices())
    print("PASS: pending-breakdown zombie-invoice regression")
