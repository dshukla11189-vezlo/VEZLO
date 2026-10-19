# Seed / cleanup helper for Recently Deleted UI test. Usage: python seed_recently_deleted_ui.py seed|cleanup
import sys, json, requests
sys.path.insert(0, "/app/backend/tests")
import test_indent_soft_delete_restore as t

if sys.argv[1] == "cleanup":
    t.mdb.retailer_indents.delete_many({"remarks": t.TEST_REMARK})
    t.mdb.deleted_indents.delete_many({"remarks": t.TEST_REMARK})
    print("cleaned")
    sys.exit(0)

h = {"Authorization": "Bearer " + t._login("admin@freshflow.com", "admin123")}
rid = t.mdb.users.find_one({"role": "retailer", "status": {"$ne": "churned"}}, {"_id": 0, "id": 1})["id"]
pkg_ids = {p["id"] for p in t.mdb.qc_packaging.find({}, {"_id": 0, "id": 1}) if p.get("id")}
good = None
for c in t.mdb.retailer_catalogue.find({"variants.0": {"$exists": True}}, {"_id": 0}):
    v = next((x for x in c["variants"] if x in pkg_ids), None)
    if v:
        good = {"product_id": c["product_id"], "product_name": c.get("product_name"), "variant_id": v, "variant_name": "x", "quantity": 1}
        break
dA = t._free_date(rid, 2032)
a = t._create(h, rid, dA, [good])
requests.delete(f"{t.BASE_URL}/api/retailer-indents/{a}", headers=h)
b = t._create(h, rid, dA, [good])
dC = t._free_date(rid, 2032)
c = t._create(h, rid, dC, [good, good | {"variant_id": "ghost-xyz-999", "product_name": "Ghosty"}])
requests.delete(f"{t.BASE_URL}/api/retailer-indents/{c}", headers=h)
print(json.dumps({"dup_id": a, "existing": b, "ok_id": c, "dA": dA, "dC": dC, "rid": rid}))
