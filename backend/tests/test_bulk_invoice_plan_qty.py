"""Regression test for the Bulk Dispatch + Invoice endpoint.

Verifies that `/api/retailer-indents/bulk-dispatch-invoice` sources the
dispatch quantity from `dispatch_plans` (NOT from the raw indent), supports
partial invoicing, and only invoices the uninvoiced delta on a re-click.

Run with:
    python -m backend.tests.test_bulk_invoice_plan_qty

The script is fully self-contained: it logs in as admin, picks a live indent
from today, saves a tiny dispatch plan for ONE product of that retailer at a
partial qty, runs bulk-invoice, re-saves the plan at a higher qty, re-runs
bulk-invoice, and asserts the dispatch/invoice totals at each step.

Tears down by rolling back the new dispatches / invoices via the direct
Mongo client so the environment stays clean.
"""
import asyncio
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / "backend" / ".env")

API = os.environ.get("REACT_APP_BACKEND_URL") or ""
if not API:
    # fallback to frontend .env
    for line in (ROOT / "frontend" / ".env").read_text().splitlines():
        if line.startswith("REACT_APP_BACKEND_URL="):
            API = line.split("=", 1)[1].strip()
            break
assert API, "REACT_APP_BACKEND_URL not set"

MONGO = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]


async def _login(client: httpx.AsyncClient) -> str:
    r = await client.post(
        f"{API}/api/auth/login",
        json={"identifier": "admin@freshflow.com", "password": "admin123"},
    )
    r.raise_for_status()
    body = r.json()
    return body.get("token") or body.get("access_token")


async def _pick_indent(db, today_str: str):
    """Pick a pending indent from today with at least one item that has
    product_id, variant_name and qty > 0."""
    async for ind in db.retailer_indents.find(
        {"indent_date": {"$regex": f"^{today_str}"}, "status": "pending"}, {"_id": 0}
    ):
        for it in (ind.get("items") or []):
            pid = it.get("product_id")
            vname = it.get("variant_name") or ""
            vid = it.get("variant_id") or ""
            qty = float(it.get("quantity") or 0)
            if pid and qty >= 2:  # need qty we can slice into partials
                return ind, it
    return None, None


async def _mrp_for(db, product_id: str, variant_id: str, day: str) -> float:
    e = await db.daily_mrp.find_one({"date": day, "product_id": product_id}, {"_id": 0, "mrp": 1})
    if e and float(e.get("mrp") or 0) > 0:
        return float(e["mrp"])
    e = await db.daily_mrp.find_one(
        {"product_id": product_id}, {"_id": 0, "mrp": 1}, sort=[("date", -1)]
    )
    return float((e or {}).get("mrp") or 0)


async def main():
    today = date.today().isoformat()
    client = AsyncIOMotorClient(MONGO)
    db = client[DB_NAME]

    async with httpx.AsyncClient(timeout=120) as http:
        token = await _login(http)
        H = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

        indent, item = await _pick_indent(db, today)
        assert indent, "No pending indent for today"
        indent_id = indent["id"]
        retailer_id = indent["retailer_id"]
        retailer_name = indent.get("retailer_name") or ""
        pid = item["product_id"]
        vname = item.get("variant_name") or ""
        vid = item.get("variant_id") or ""
        indent_qty = float(item["quantity"])
        plan_qty_1 = round(indent_qty / 2, 2)  # first plan: half of indent
        plan_qty_2 = min(round(indent_qty, 2), round(plan_qty_1 + max(1.0, indent_qty / 4), 2))  # top up

        mrp = await _mrp_for(db, pid, vid, today)
        assert mrp > 0, f"No MRP available for product {pid}"

        print(f"Testing with indent={indent_id} retailer={retailer_name} product={item.get('product_name')}")
        print(f"  indent_qty={indent_qty}, plan_qty_step1={plan_qty_1}, plan_qty_step2={plan_qty_2}, mrp={mrp}")

        # Pre-snapshot: remember any existing docs for cleanup
        pre_dispatch_ids = [d["id"] async for d in db.retailer_dispatches.find({"indent_id": indent_id}, {"_id": 0, "id": 1})]
        pre_invoice_ids = [i["id"] async for i in db.retailer_invoices.find({"retailer_id": retailer_id, "invoice_date": {"$regex": f"^{today}"}}, {"_id": 0, "id": 1})]

        try:
            # ---- Step 1: save plan with partial qty ----
            save_body = {
                "date": today,
                "products": [{
                    "product_id": pid,
                    "product_name": item.get("product_name") or "",
                    "category": indent.get("category") or "",
                    "unit": "kg",
                    "default_variant": vname,
                    "default_mrp": mrp,
                    "not_available": False,
                    "planned_total_qty": plan_qty_1,
                    "variants": [{
                        "variant": vname, "variant_id": vid, "mrp": mrp, "planned_qty": plan_qty_1
                    }],
                    "retailers": [{
                        "retailer_id": retailer_id,
                        "retailer_name": retailer_name,
                        "variant": vname,
                        "variant_id": vid,
                        "indent_qty": indent_qty,
                        "mrp": mrp,
                        "planned_qty": plan_qty_1,
                    }],
                }],
            }
            r = await http.post(f"{API}/api/dispatch-plans/save", headers=H, json=save_body)
            r.raise_for_status()
            print(f"  plan saved step1: {r.json()}")

            # ---- Step 2: run bulk invoice ----
            r = await http.post(
                f"{API}/api/retailer-indents/bulk-dispatch-invoice", headers=H,
                json={"indent_ids": [indent_id], "dispatch_date": f"{today}T00:00:00Z"},
            )
            r.raise_for_status()
            resp1 = r.json()
            print(f"  bulk1 response: {json.dumps(resp1, indent=2)}")
            row = resp1["results"][0]
            assert row["status"] == "success", f"step1 expected success, got {row}"
            d1 = await db.retailer_dispatches.find_one({"id": row["dispatch_id"]}, {"_id": 0})
            qty_d1 = sum(float(it.get("supplied_qty") or 0) for it in (d1.get("items") or []) if it.get("product_id") == pid)
            assert abs(qty_d1 - plan_qty_1) < 1e-3, f"step1 expected supplied={plan_qty_1}, got {qty_d1}"
            print(f"  PASS step1: dispatched qty={qty_d1} == planned={plan_qty_1}")

            # ---- Step 3: top up the plan ----
            save_body["products"][0]["variants"][0]["planned_qty"] = plan_qty_2
            save_body["products"][0]["planned_total_qty"] = plan_qty_2
            save_body["products"][0]["retailers"][0]["planned_qty"] = plan_qty_2
            r = await http.post(f"{API}/api/dispatch-plans/save", headers=H, json=save_body)
            r.raise_for_status()
            print(f"  plan saved step2 (topped up to {plan_qty_2}): {r.json()}")

            # ---- Step 4: re-run bulk invoice; should invoice the delta only ----
            r = await http.post(
                f"{API}/api/retailer-indents/bulk-dispatch-invoice", headers=H,
                json={"indent_ids": [indent_id], "dispatch_date": f"{today}T00:00:00Z"},
            )
            r.raise_for_status()
            resp2 = r.json()
            print(f"  bulk2 response: {json.dumps(resp2, indent=2)}")
            row2 = resp2["results"][0]
            assert row2["status"] == "success", f"step2 expected success, got {row2}"
            d2 = await db.retailer_dispatches.find_one({"id": row2["dispatch_id"]}, {"_id": 0})
            qty_d2 = sum(float(it.get("supplied_qty") or 0) for it in (d2.get("items") or []) if it.get("product_id") == pid)
            expected_delta = round(plan_qty_2 - plan_qty_1, 3)
            assert abs(qty_d2 - expected_delta) < 1e-3, f"step2 expected delta={expected_delta}, got {qty_d2}"
            print(f"  PASS step2: dispatched delta qty={qty_d2} == plan2-plan1={expected_delta}")

            # ---- Step 5: re-run WITHOUT further plan changes; should SKIP ----
            r = await http.post(
                f"{API}/api/retailer-indents/bulk-dispatch-invoice", headers=H,
                json={"indent_ids": [indent_id], "dispatch_date": f"{today}T00:00:00Z"},
            )
            r.raise_for_status()
            resp3 = r.json()
            print(f"  bulk3 response: {json.dumps(resp3, indent=2)}")
            row3 = resp3["results"][0]
            assert row3["status"] == "skipped", f"step3 expected skipped, got {row3}"
            assert "already invoiced" in (row3.get("error") or "").lower(), f"unexpected skip reason: {row3}"
            print(f"  PASS step3: re-click skipped with '{row3['error']}'")

            print("\nALL ASSERTIONS PASSED")

        finally:
            # Cleanup: remove any new dispatches/invoices we created
            new_dispatches = [d["id"] async for d in db.retailer_dispatches.find({"indent_id": indent_id}, {"_id": 0, "id": 1}) if d["id"] not in pre_dispatch_ids]
            new_invoices = [i["id"] async for i in db.retailer_invoices.find({"retailer_id": retailer_id, "invoice_date": {"$regex": f"^{today}"}}, {"_id": 0, "id": 1}) if i["id"] not in pre_invoice_ids]
            if new_dispatches:
                await db.retailer_dispatches.delete_many({"id": {"$in": new_dispatches}})
            if new_invoices:
                await db.retailer_invoices.delete_many({"id": {"$in": new_invoices}})
            # Reset the plan to 0 for this product to avoid side effects
            await db.dispatch_plans.delete_one({"plan_date": today, "product_id": pid})
            # Reset indent status to pending
            await db.retailer_indents.update_one({"id": indent_id}, {"$set": {"status": "pending"}})
            print(f"  Cleanup: removed {len(new_dispatches)} dispatches, {len(new_invoices)} invoices, 1 plan doc; reset indent status")

    client.close()


if __name__ == "__main__":
    asyncio.run(main())
