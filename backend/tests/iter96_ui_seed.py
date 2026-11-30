"""Seed/cleanup helper for iteration-96 UI checks. Usage: python iter96_ui_seed.py seed|cleanup"""
import os, sys, json, uuid, asyncio
from datetime import datetime, timezone
from motor.motor_asyncio import AsyncIOMotorClient

STATE = "/tmp/iter96_seed.json"
JAMEEL = "20c9aa99-4a20-4986-a716-d2474c057ea8"


async def main(mode):
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if mode == "seed":
        st = {"retailers": [], "invoices": []}
        for (name, np_, gross, comm, up, paid) in [
            ("TEST_Iter96 ZeroUpfront", 100.0, 100.0, 0, 0, 130.0),
            ("TEST_Iter96 FullUpfront", 70.0, 100.0, 20.0, 100, 80.0),
        ]:
            rid = f"TEST-RET-{uuid.uuid4().hex[:8]}"
            await db.users.insert_one({"id": rid, "role": "retailer", "name": name, "company_name": name,
                                       "commission_percentage": comm, "upfront_collection_percentage": up,
                                       "status": "active"})
            st["retailers"].append(rid)
            st["invoices"].append(await _inv(db, rid, name, np_, gross, comm, paid, today))
        # jameel invoice (for retailer portal CN visibility)
        st["jameel_invoice"] = await _inv(db, JAMEEL, "Bagwan Fruit Shop, Baner", 100.0, 100.0, 0, 125.0, today)
        json.dump(st, open(STATE, "w"))
        print(json.dumps(st))
    else:
        st = json.load(open(STATE))
        ids = st["invoices"] + [st["jameel_invoice"]]
        for rid in st["retailers"]:
            await db.users.delete_one({"id": rid})
        for i in ids:
            await db.retailer_invoices.delete_one({"id": i})
            r = await db.retailer_credit_notes.delete_many({"original_invoice_id": i})
            print("deleted inv", i, "cns", r.deleted_count)


async def _inv(db, rid, name, np_, gross, comm, paid, today):
    inv_id = str(uuid.uuid4())
    await db.retailer_invoices.insert_one({
        "id": inv_id, "invoice_number": f"TEST-INV-{uuid.uuid4().hex[:6].upper()}",
        "retailer_id": rid, "retailer_name": name, "invoice_date": today, "items": [],
        "dispatch_ids": [], "gross_value": gross, "commission_percentage": comm,
        "net_payable": np_, "final_payable": np_, "total_credit_adjusted": 0,
        "paid_amount": paid, "remaining_amount": 0, "status": "paid", "payment_status": "paid",
        "credit_note_adjustments": [], "created_at": datetime.now(timezone.utc).isoformat()})
    return inv_id


asyncio.run(main(sys.argv[1]))
