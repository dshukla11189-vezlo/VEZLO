# Helper (iteration_83): find legacy invoices (no revision_number) whose Edit with empty selected_items
# would NOT change totals (recomputed net_payable == stored, payments sum == paid_amount, no CN adjustments).
import os
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")
db = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]

total = db.retailer_invoices.count_documents({})
legacy = db.retailer_invoices.count_documents({"revision_number": {"$exists": False}})
nulls = db.retailer_invoices.count_documents({"revision_number": None})
print(f"total={total} legacy_missing_rev={legacy} rev_null={db.retailer_invoices.count_documents({'revision_number': {'$type': 'null'}})}")
print("in_progress locks:", db.retailer_invoices.count_documents({"revision_in_progress": True}))
found = 0
for inv in db.retailer_invoices.find({"revision_number": {"$exists": False}, "test_marker": {"$exists": False}},
                                     {"_id": 0}).sort("invoice_date", -1).limit(600):
    if inv.get("credit_note_adjustments"):
        continue
    r = db.users.find_one({"id": inv.get("retailer_id")}, {"_id": 0})
    if not r:
        continue
    com = r.get("commission_percentage", 0)
    up100 = (r.get("upfront_collection_percentage", 0) or 0) == 100
    g = sum(i.get("supplied_qty", i.get("quantity", 0)) * i.get("mrp", 0) for i in inv.get("items", []))
    rj = sum((i.get("rejected_qty", 0) or 0) * i.get("mrp", 0) for i in inv.get("items", []))
    tm = g if up100 else g - rj
    net = tm - tm * com / 100
    pays = list(db.retailer_payments.find({"invoice_id": inv["id"]}, {"_id": 0, "amount": 1}))
    psum = sum(p.get("amount", 0) or 0 for p in pays)
    if abs(net - (inv.get("net_payable") or 0)) > 0.01 or abs(psum - (inv.get("paid_amount") or 0)) > 0.01:
        continue
    if abs((inv.get("final_payable") or 0) - (inv.get("net_payable") or 0)) > 0.01:
        continue
    print(inv["id"], inv.get("invoice_number"), inv.get("retailer_name"), inv.get("invoice_date"),
          "net", inv.get("net_payable"), "final", inv.get("final_payable"), "paid", inv.get("paid_amount"),
          "status", inv.get("status"), "pays", len(pays), "remarks", repr(inv.get("remarks")))
    found += 1
    if found >= 6:
        break
