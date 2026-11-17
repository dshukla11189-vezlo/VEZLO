# Seed/cleanup helper for iteration 93: overpayment_on_regeneration CN label UI verification
import sys, uuid, asyncio, os
from datetime import datetime, timezone
from motor.motor_asyncio import AsyncIOMotorClient

MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.environ.get("DB_NAME", "test_database")
RID = "20c9aa99-4a20-4986-a716-d2474c057ea8"  # Bagwan Fruit Shop (jameel)
INV_ID = "test-iter93-inv-0001"
CN_ID = "test-iter93-cn-0001"


async def seed(db):
    now = datetime.now(timezone.utc).isoformat()
    await db.retailer_invoices.insert_one({
        "id": INV_ID, "invoice_number": "TEST_INV_ITER93", "retailer_id": RID,
        "retailer_name": "Bagwan Fruit Shop, Baner", "invoice_date": now, "items": [],
        "gross_value": 100.0, "total_mrp_value": 100.0, "net_payable": 100.0, "final_payable": 80.0,
        "commission_percentage": 0, "commission_amount": 0, "rejection_amount": 0,
        "paid_amount": 150.0, "status": "paid", "created_at": now, "remarks": "",
        "credit_note_adjustments": [{
            "credit_note_id": "test-iter93-adj-fake", "credit_note_number": "TEST_CN_ADJ93",
            "credit_note_date": now, "original_invoice_id": "x", "original_invoice_number": "X",
            "original_amount": 20.0, "adjusted_amount": 20.0, "rejection_details": [],
            "source": "overpayment_on_regeneration"}],
        "total_credit_adjusted": 20.0,
    })
    await db.retailer_credit_notes.insert_one({
        "id": CN_ID, "credit_note_number": "TEST_CN_OVR93", "retailer_id": RID,
        "retailer_name": "Bagwan Fruit Shop, Baner", "amount": 70.0, "adjusted_amount": 0,
        "pending_amount": 70.0, "status": "pending", "source": "overpayment_on_regeneration",
        "original_invoice_id": INV_ID, "original_invoice_number": "TEST_INV_ITER93",
        "notes": "TEST seed", "adjusted_in_invoices": [], "adjusted_against_invoices": [],
        "created_at": now,
    })
    print("seeded")


async def cleanup(db):
    r1 = await db.retailer_credit_notes.delete_many({"id": CN_ID})
    r2 = await db.retailer_invoices.delete_many({"id": INV_ID})
    print("deleted", r1.deleted_count, r2.deleted_count)


async def main():
    db = AsyncIOMotorClient(MONGO_URL)[DB_NAME]
    await (seed(db) if sys.argv[1] == "seed" else cleanup(db))

asyncio.run(main())
