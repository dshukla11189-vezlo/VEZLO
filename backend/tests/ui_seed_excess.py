# Seed/cleanup helper for excess-CN UI tests (TEST_ data only). Usage: python ui_seed_excess.py seed|cleanup
import os, sys, uuid, json, asyncio
from datetime import datetime, timezone
from motor.motor_asyncio import AsyncIOMotorClient

STATE = "/tmp/ui_excess_seed.json"


async def main(cmd):
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
    if cmd == "seed":
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        out = []
        for upfront, name in ((0, "TEST_UI Zero Upfront"), (100, "TEST_UI Full Upfront")):
            rid = f"TEST-RET-{uuid.uuid4().hex[:8]}"
            inv = str(uuid.uuid4())
            await db.users.insert_one({"id": rid, "role": "retailer", "name": name, "company_name": name,
                                       "upfront_collection_percentage": upfront, "commission_percentage": 0,
                                       "status": "active"})
            await db.retailer_invoices.insert_one({
                "id": inv, "invoice_number": f"TEST-INV-{uuid.uuid4().hex[:6].upper()}", "retailer_id": rid,
                "retailer_name": name, "invoice_date": today, "items": [], "dispatch_ids": [],
                "gross_value": 100.0, "commission_percentage": 0, "net_payable": 100.0, "final_payable": 100.0,
                "total_credit_adjusted": 0, "paid_amount": 125.0, "remaining_amount": 0, "status": "paid",
                "payment_status": "paid", "credit_note_adjustments": [],
                "created_at": datetime.now(timezone.utc).isoformat()})
            out.append({"rid": rid, "inv": inv, "upfront": upfront})
        json.dump(out, open(STATE, "w"))
        print(json.dumps(out))
    else:
        for r in json.load(open(STATE)):
            await db.users.delete_one({"id": r["rid"]})
            await db.retailer_invoices.delete_one({"id": r["inv"]})
            await db.retailer_credit_notes.delete_many({"original_invoice_id": r["inv"]})
        print("cleaned")


asyncio.run(main(sys.argv[1]))
