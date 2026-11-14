# Helper for UI testing: snapshot / restore today's indents, plans, dispatches,
# invoices, credit notes, payments (only docs touched after the snapshot).
# Usage: python snapshot_restore_today.py snapshot|restore
import os, sys
from bson import json_util
from datetime import date
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")
db = MongoClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
T = date.today().isoformat()
F = "/tmp/today_snapshot.json"

if sys.argv[1] == "snapshot":
    indents = list(db.retailer_indents.find({"indent_date": {"$regex": f"^{T}"}}, {"_id": 0}))
    rids = list({i["retailer_id"] for i in indents})
    snap = {
        "indents": indents,
        "rids": rids,
        "plans": list(db.dispatch_plans.find({"plan_date": T}, {"_id": 0})),
        "cns": list(db.retailer_credit_notes.find({"retailer_id": {"$in": rids}}, {"_id": 0})),
        "pay_ids": [p["id"] for p in db.retailer_payments.find({"retailer_id": {"$in": rids}}, {"id": 1})],
        "inv_ids": [p["id"] for p in db.retailer_invoices.find({"retailer_id": {"$in": rids}}, {"id": 1})],
        "disp_ids": [p["id"] for p in db.retailer_dispatches.find({"retailer_id": {"$in": rids}}, {"id": 1})],
    }
    open(F, "w").write(json_util.dumps(snap))
    print("snapshot", {k: len(v) for k, v in snap.items()})
else:
    s = json_util.loads(open(F).read())
    r = s["rids"]
    print("disp del", db.retailer_dispatches.delete_many({"retailer_id": {"$in": r}, "id": {"$nin": s["disp_ids"]}}).deleted_count)
    print("inv del", db.retailer_invoices.delete_many({"retailer_id": {"$in": r}, "id": {"$nin": s["inv_ids"]}}).deleted_count)
    print("pay del", db.retailer_payments.delete_many({"retailer_id": {"$in": r}, "id": {"$nin": s["pay_ids"]}}).deleted_count)
    for cn in s["cns"]:
        db.retailer_credit_notes.replace_one({"id": cn["id"]}, cn)
    for i in s["indents"]:
        db.retailer_indents.replace_one({"id": i["id"]}, i)
    keep = {p["product_id"]: p for p in s["plans"]}
    for p in db.dispatch_plans.find({"plan_date": T}, {"_id": 0, "product_id": 1}):
        if p["product_id"] in keep:
            db.dispatch_plans.replace_one({"plan_date": T, "product_id": p["product_id"]}, keep[p["product_id"]])
        else:
            db.dispatch_plans.delete_one({"plan_date": T, "product_id": p["product_id"]})
    print("restored; plans now", db.dispatch_plans.count_documents({"plan_date": T}))
