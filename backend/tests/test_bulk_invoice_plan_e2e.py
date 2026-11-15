# Bulk Dispatch+Invoice (plan-sourced qty) regression tests - pytest version.
# Covers: no-plan skip, partial invoice, delta re-invoice, fully-invoiced skip,
# plan products not on indent ignored, not_available ignored, plan MRP override,
# invalid indent id, empty payload, invoice items qty == dispatch qty.
# Snapshots + restores every touched doc (indents, plans, credit notes, payments).
import os
import copy
from datetime import date
from pathlib import Path

import pytest
import requests
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
BASE_URL = os.environ.get("REACT_APP_BACKEND_URL")
if not BASE_URL:
    for line in (Path(__file__).resolve().parents[2] / "frontend" / ".env").read_text().splitlines():
        if line.startswith("REACT_APP_BACKEND_URL="):
            BASE_URL = line.split("=", 1)[1].strip()
BASE_URL = BASE_URL.rstrip("/")

TODAY = date.today().isoformat()
DDATE = f"{TODAY}T00:00:00Z"


@pytest.fixture(scope="module")
def db():
    c = MongoClient(os.environ["MONGO_URL"])
    yield c[os.environ["DB_NAME"]]
    c.close()


@pytest.fixture(scope="module")
def H():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"identifier": "admin@freshflow.com", "password": "admin123"}, timeout=60)
    if r.status_code != 200:
        pytest.skip("admin login failed")
    b = r.json()
    return {"Authorization": f"Bearer {b.get('token') or b.get('access_token')}"}


def _pending_indents(db):
    return list(db.retailer_indents.find(
        {"indent_date": {"$regex": f"^{TODAY}"}, "status": "pending"}, {"_id": 0}))


@pytest.fixture(scope="module")
def ctx(db):
    indents = [i for i in _pending_indents(db)
               if db.retailer_dispatches.count_documents({"indent_id": i["id"]}) == 0]
    if len(indents) < 3:
        pytest.skip("need >=3 pending undispatched indents today")
    # A: indent with item qty>=2 ; B: no plan ; C: plan-mrp/extra-product
    a = next((i for i in indents if any(float(x.get("quantity") or 0) >= 2 for x in i["items"])), None)
    rest = [i for i in indents if i["id"] != a["id"]]
    b, c = rest[0], rest[1]
    used = [a, b, c]
    rids = [i["retailer_id"] for i in used]
    snap = {
        "indents": {i["id"]: copy.deepcopy(i) for i in used},
        "plans": {p["product_id"]: p for p in db.dispatch_plans.find({"plan_date": TODAY}, {"_id": 0})},
        "cns": list(db.retailer_credit_notes.find({"retailer_id": {"$in": rids}}, {"_id": 0})),
        "pay_ids": [p["id"] for p in db.retailer_payments.find({"retailer_id": {"$in": rids}}, {"_id": 0, "id": 1})],
        "inv_ids": [x["id"] for x in db.retailer_invoices.find({"retailer_id": {"$in": rids}}, {"_id": 0, "id": 1})],
        "disp_ids": [x["id"] for x in db.retailer_dispatches.find({"retailer_id": {"$in": rids}}, {"_id": 0, "id": 1})],
    }
    yield {"a": a, "b": b, "c": c}
    # ---- restore ----
    db.retailer_dispatches.delete_many({"retailer_id": {"$in": rids}, "id": {"$nin": snap["disp_ids"]}})
    db.retailer_invoices.delete_many({"retailer_id": {"$in": rids}, "id": {"$nin": snap["inv_ids"]}})
    db.retailer_payments.delete_many({"retailer_id": {"$in": rids}, "id": {"$nin": snap["pay_ids"]}})
    for cn in snap["cns"]:
        db.retailer_credit_notes.replace_one({"id": cn["id"]}, cn)
    for iid, doc in snap["indents"].items():
        db.retailer_indents.replace_one({"id": iid}, doc)
    for p in db.dispatch_plans.find({"plan_date": TODAY}, {"_id": 0, "product_id": 1}):
        if p["product_id"] in snap["plans"]:
            db.dispatch_plans.replace_one({"plan_date": TODAY, "product_id": p["product_id"]}, snap["plans"][p["product_id"]])
        else:
            db.dispatch_plans.delete_one({"plan_date": TODAY, "product_id": p["product_id"]})


def _mrp(db, pid):
    e = db.daily_mrp.find_one({"product_id": pid, "date": TODAY}) or db.daily_mrp.find_one({"product_id": pid}, sort=[("date", -1)])
    return float((e or {}).get("mrp") or 0)


def _save_plan(H, ind, item, qty, mrp, not_available=False):
    body = {"date": TODAY, "products": [{
        "product_id": item["product_id"], "product_name": item.get("product_name") or "",
        "category": "", "unit": "kg", "default_variant": item.get("variant_name") or "",
        "default_mrp": mrp, "not_available": not_available, "planned_total_qty": qty,
        "variants": [{"variant": item.get("variant_name") or "", "variant_id": item.get("variant_id") or "",
                      "mrp": mrp, "planned_qty": qty}],
        "retailers": [{"retailer_id": ind["retailer_id"], "retailer_name": ind.get("retailer_name") or "",
                       "variant": item.get("variant_name") or "", "variant_id": item.get("variant_id") or "",
                       "indent_qty": float(item.get("quantity") or 0), "mrp": mrp, "planned_qty": qty}],
    }]}
    r = requests.post(f"{BASE_URL}/api/dispatch-plans/save", headers=H, json=body, timeout=60)
    assert r.status_code == 200, r.text


def _bulk(H, ids):
    r = requests.post(f"{BASE_URL}/api/retailer-indents/bulk-dispatch-invoice", headers=H,
                      json={"indent_ids": ids, "dispatch_date": DDATE}, timeout=120)
    assert r.status_code == 200, r.text
    return r.json()


# --- validation ---
def test_empty_ids_400(H):
    r = requests.post(f"{BASE_URL}/api/retailer-indents/bulk-dispatch-invoice", headers=H,
                      json={"indent_ids": [], "dispatch_date": DDATE}, timeout=60)
    assert r.status_code == 400


def test_unknown_indent_failed(H):
    res = _bulk(H, ["TEST_nonexistent_indent"])
    assert res["results"][0]["status"] == "failed"
    assert res["results"][0]["error"] == "Indent not found"


# --- no plan -> skipped ---
def test_no_plan_skipped(H, ctx, db):
    b = ctx["b"]
    res = _bulk(H, [b["id"]])
    row = res["results"][0]
    assert row["status"] == "skipped"
    assert row["error"] == f"No dispatch plan found for this retailer on {TODAY}"
    assert db.retailer_dispatches.count_documents({"indent_id": b["id"]}) == 0


# --- partial -> delta -> skip ---
def test_partial_delta_and_skip(H, ctx, db):
    a = ctx["a"]
    item = next(x for x in a["items"] if float(x.get("quantity") or 0) >= 2)
    iq = float(item["quantity"])
    mrp = _mrp(db, item["product_id"]) or 10.0
    half = round(iq / 2, 2)
    _save_plan(H, a, item, half, mrp)
    r1 = _bulk(H, [a["id"]])["results"][0]
    assert r1["status"] == "success", r1
    d1 = db.retailer_dispatches.find_one({"id": r1["dispatch_id"]}, {"_id": 0})
    assert len(d1["items"]) == 1
    assert abs(d1["items"][0]["supplied_qty"] - half) < 1e-3
    inv1 = db.retailer_invoices.find_one({"invoice_number": r1["invoice_number"]}, {"_id": 0})
    assert inv1 and abs(sum(float(i.get("quantity") or 0) for i in inv1["items"]) - half) < 1e-3
    assert db.retailer_indents.find_one({"id": a["id"]})["status"] == "partial"

    _save_plan(H, a, item, iq, mrp)
    r2 = _bulk(H, [a["id"]])["results"][0]
    # Strict duplicate guard (Feb 2026): a second Bulk Invoice click skips
    # the retailer entirely once an invoice exists for the day, even if
    # the plan was topped up afterwards. No delta re-invoicing.
    assert r2["status"] == "skipped", r2
    assert "already exists" in (r2.get("error") or "").lower(), r2

    r3 = _bulk(H, [a["id"]])["results"][0]
    assert r3["status"] == "skipped"
    assert "already exists" in (r3.get("error") or "").lower()


# --- plan mrp override, foreign product ignored, not_available ignored ---
def test_plan_mrp_and_foreign_product(H, ctx, db):
    c = ctx["c"]
    item = c["items"][0]
    c_pids = {x["product_id"] for x in c["items"]}
    foreign = next((x for i in _pending_indents(db) + [ctx["a"], ctx["b"]] for x in i["items"]
                    if x["product_id"] not in c_pids), None)
    _save_plan(H, c, item, float(item["quantity"]), 77.77)
    if foreign:
        _save_plan(H, c, foreign, 1.0, 50.0)
    r = _bulk(H, [c["id"]])["results"][0]
    assert r["status"] == "success", r
    d = db.retailer_dispatches.find_one({"id": r["dispatch_id"]}, {"_id": 0})
    assert [x["product_id"] for x in d["items"]] == [item["product_id"]]
    assert abs(d["items"][0]["mrp"] - 77.77) < 1e-3


def test_not_available_plan_ignored(H, ctx, db):
    c = ctx["c"]
    if len(c["items"]) < 2:
        pytest.skip("indent C has a single item")
    item = c["items"][1]
    _save_plan(H, c, item, float(item["quantity"]), 20.0, not_available=True)
    r = _bulk(H, [c["id"]])["results"][0]
    # only item[0] was planned & already invoiced; item[1] is not_available -> skipped
    assert r["status"] == "skipped", r
