"""Feb 2026 — Task C tests: Bulk Invoice plan-line scoping.

Covers the three behaviour changes:
  1. A plan record with 0 qty for a product in NO active indent must NOT
     block Bulk Invoice.
  2. A product that IS in an indent but whose plan line has 0 qty MUST
     still block the Bulk Invoice with the "Please enter quantity..." error.
  3. Editing or deleting an indent reconciles dispatch_plans retailer
     lines for that date (stale rows go away).
  4. Dispatch Planning save cleans orphan plan retailer rows.
  5. Second same-day indent's dispatch is APPENDED to the existing
     invoice (one invoice per retailer per date stays intact).
"""
import os
from datetime import datetime, timedelta, timezone

import pytest
import requests
from motor.motor_asyncio import AsyncIOMotorClient

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://produce-hub-122.preview.emergentagent.com").rstrip("/")
MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.environ.get("DB_NAME", "test_database")


@pytest.fixture(scope="module")
def admin_headers():
    r = requests.post(
        f"{BASE_URL}/api/auth/login",
        json={"identifier": "admin@freshflow.com", "password": "admin123"},
        timeout=20,
    )
    assert r.status_code == 200, r.text[:300]
    return {"Authorization": f"Bearer {r.json().get('token') or r.json().get('access_token')}"}


@pytest.fixture
def mongo():
    return AsyncIOMotorClient(MONGO_URL)[DB_NAME]


def _future_date(offset: int = 420) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=offset)).strftime("%Y-%m-%d")


async def _pick_two_products(mongo):
    # Two distinct products, so one can be on an indent and the other only
    # in the plan (and vice-versa).
    products = await mongo.products.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(5)
    assert len(products) >= 2
    return products[0], products[1]


async def _pick_variant(mongo):
    return await mongo.qc_packaging.find_one({}, {"_id": 0, "id": 1, "name": 1})


async def _pick_retailer(mongo):
    return await mongo.users.find_one({"role": "retailer"}, {"_id": 0, "id": 1, "name": 1, "company_name": 1})


async def _cleanup_for_date(mongo, retailer_ids: list, plan_date: str, product_ids: list):
    """Narrowly scoped cleanup. Hard guard against anything within 100 days
    of today — same pattern as test_followup_dispatch_per_variant.py."""
    today = datetime.now(timezone.utc).date()
    try:
        target = datetime.strptime(plan_date, "%Y-%m-%d").date()
    except ValueError:
        return
    if (target - today).days < 100:
        raise RuntimeError(f"Refusing to cleanup plan_date={plan_date}: too close to today.")
    await mongo.retailer_indents.delete_many({
        "retailer_id": {"$in": retailer_ids}, "indent_date": plan_date,
    })
    await mongo.retailer_dispatches.delete_many({
        "retailer_id": {"$in": retailer_ids},
        "dispatch_date": {"$regex": f"^{plan_date}"},
    })
    await mongo.retailer_invoices.delete_many({
        "retailer_id": {"$in": retailer_ids}, "invoice_date": {"$regex": f"^{plan_date}"},
    })
    await mongo.dispatch_plans.delete_many({
        "plan_date": plan_date, "product_id": {"$in": product_ids},
    })


class TestBulkInvoicePlanScoping:
    @pytest.mark.asyncio
    async def test_zero_qty_plan_for_product_not_in_any_indent_does_not_block(self, admin_headers, mongo):
        """Plan doc has 0 qty for product B; no active indent references
        product B. Bulk Invoice for an indent that has product A should
        succeed (or at least NOT 400 with the 'Please enter quantity' error)."""
        pA, pB = await _pick_two_products(mongo)
        var = await _pick_variant(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(421)
        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"], pB["id"]])

        # Indent references ONLY product A (qty=1).
        ind = requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json={
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": pA["id"], "product_name": pA["name"],
                "variant_id": var["id"], "variant_name": var["name"], "quantity": 1,
            }],
        }, timeout=20).json()
        indent_id = ind["id"]

        # Plan doc for product A with qty > 0 (so it's resolved).
        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date, "product_id": pA["id"],
            "product_name": pA["name"],
            "planned_total_qty": 1,
            "variants": [{"variant": var["name"], "variant_id": var["id"], "mrp": 40, "planned_qty": 1}],
            "retailers": [{
                "retailer_id": retailer["id"],
                "retailer_name": retailer.get("company_name") or retailer.get("name"),
                "planned_qty": 1, "variant": var["name"], "variant_id": var["id"], "mrp": 40,
            }],
        })
        # Plan doc for product B with 0 qty + NO retailer owns it in an indent.
        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date, "product_id": pB["id"],
            "product_name": pB["name"],
            "planned_total_qty": 0,
            "variants": [{"variant": var["name"], "variant_id": var["id"], "mrp": 50, "planned_qty": 0}],
            "retailers": [],
        })

        r = requests.post(f"{BASE_URL}/api/retailer-indents/bulk-dispatch-invoice", headers=admin_headers, json={
            "indent_ids": [indent_id], "dispatch_date": plan_date,
        }, timeout=60)
        # The old behaviour would 400 with 'Please enter quantity ... for: {pB.name}'.
        # The new behaviour must NOT block on pB since it's on no indent.
        assert r.status_code == 200, r.text[:500]
        body = r.json()
        # Ensure no 'Please enter quantity' leaked into any result error.
        results = body.get("results", [])
        for res in results:
            assert "Please enter quantity" not in str(res.get("error") or ""), res

        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"], pB["id"]])

    @pytest.mark.asyncio
    async def test_product_on_indent_with_zero_plan_still_blocks(self, admin_headers, mongo):
        """Product A IS on the retailer's indent, but its plan line has
        planned_total_qty=0 and isn't marked not_available → Bulk Invoice
        must 400 with the 'Please enter quantity' message."""
        pA, _ = await _pick_two_products(mongo)
        var = await _pick_variant(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(422)
        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"]])

        ind = requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json={
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": pA["id"], "product_name": pA["name"],
                "variant_id": var["id"], "variant_name": var["name"], "quantity": 2,
            }],
        }, timeout=20).json()

        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date, "product_id": pA["id"],
            "product_name": pA["name"],
            "planned_total_qty": 0,
            "variants": [{"variant": var["name"], "variant_id": var["id"], "mrp": 40, "planned_qty": 0}],
            "retailers": [],  # no allocation - admin hasn't entered a qty
        })

        r = requests.post(f"{BASE_URL}/api/retailer-indents/bulk-dispatch-invoice", headers=admin_headers, json={
            "indent_ids": [ind["id"]], "dispatch_date": plan_date,
        }, timeout=60)
        assert r.status_code == 400, r.text[:300]
        assert "Please enter quantity" in r.json().get("detail", "")
        assert pA["name"] in r.json().get("detail", "")

        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"]])


class TestIndentEditSyncsPlan:
    @pytest.mark.asyncio
    async def test_edit_indent_removes_stale_plan_line(self, admin_headers, mongo):
        """Indent originally has product A. We edit it to only have product
        B. The dispatch_plans retailer line for product A under this
        retailer should be gone after the edit."""
        pA, pB = await _pick_two_products(mongo)
        var = await _pick_variant(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(423)
        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"], pB["id"]])

        ind = requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json={
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": pA["id"], "product_name": pA["name"],
                "variant_id": var["id"], "variant_name": var["name"], "quantity": 2,
            }],
        }, timeout=20).json()

        # Plan for product A under this retailer (planned 5).
        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date, "product_id": pA["id"],
            "product_name": pA["name"],
            "retailers": [{
                "retailer_id": retailer["id"],
                "retailer_name": retailer.get("company_name") or retailer.get("name"),
                "planned_qty": 5, "variant": var["name"], "variant_id": var["id"], "mrp": 40,
            }],
        })

        # Edit the indent to swap product A out for product B.
        upd = requests.put(f"{BASE_URL}/api/retailer-indents/{ind['id']}", headers=admin_headers, json={
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": pB["id"], "product_name": pB["name"],
                "variant_id": var["id"], "variant_name": var["name"], "quantity": 2,
            }],
        }, timeout=20)
        assert upd.status_code == 200, upd.text[:300]

        plan_doc = await mongo.dispatch_plans.find_one({"plan_date": plan_date, "product_id": pA["id"]}, {"_id": 0})
        rids = [r.get("retailer_id") for r in (plan_doc.get("retailers") or [])]
        assert retailer["id"] not in rids, f"Stale plan line for product A under this retailer should be gone, got {rids}"

        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"], pB["id"]])

    @pytest.mark.asyncio
    async def test_delete_indent_removes_stale_plan_line(self, admin_headers, mongo):
        pA, _ = await _pick_two_products(mongo)
        var = await _pick_variant(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(424)
        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"]])

        ind = requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json={
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": pA["id"], "product_name": pA["name"],
                "variant_id": var["id"], "variant_name": var["name"], "quantity": 2,
            }],
        }, timeout=20).json()

        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date, "product_id": pA["id"],
            "product_name": pA["name"],
            "retailers": [{
                "retailer_id": retailer["id"],
                "retailer_name": retailer.get("company_name") or retailer.get("name"),
                "planned_qty": 5, "variant": var["name"], "variant_id": var["id"], "mrp": 40,
            }],
        })

        d = requests.delete(f"{BASE_URL}/api/retailer-indents/{ind['id']}", headers=admin_headers, timeout=20)
        assert d.status_code == 200

        plan_doc = await mongo.dispatch_plans.find_one({"plan_date": plan_date, "product_id": pA["id"]}, {"_id": 0})
        rids = [r.get("retailer_id") for r in (plan_doc.get("retailers") or [])]
        assert retailer["id"] not in rids

        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"]])


class TestOneInvoicePerRetailerPerDate:
    @pytest.mark.asyncio
    async def test_second_indent_appends_to_existing_invoice(self, admin_headers, mongo):
        """Two indents for the same (retailer, date), each with a DIFFERENT
        product. First indent is bulk-invoiced; then the second indent is
        bulk-invoiced. The second dispatch should APPEND to the existing
        invoice instead of creating a 2nd invoice. One invoice per
        retailer+date rule is preserved."""
        pA, pB = await _pick_two_products(mongo)
        var = await _pick_variant(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(425)
        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"], pB["id"]])

        base_a = {
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": pA["id"], "product_name": pA["name"],
                "variant_id": var["id"], "variant_name": var["name"], "quantity": 1,
            }],
        }
        base_b = {
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": pB["id"], "product_name": pB["name"],
                "variant_id": var["id"], "variant_name": var["name"], "quantity": 1,
            }],
        }
        i1 = requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json=base_a, timeout=20).json()
        # Second indent for the same retailer+date (different product) via
        # 'separate' resolution so it doesn't append to the first indent.
        i2 = requests.post(
            f"{BASE_URL}/api/retailer-indents", headers=admin_headers,
            json={**base_b, "conflict_resolution": "separate"}, timeout=20,
        ).json()

        await mongo.dispatch_plans.insert_many([
            {
                "plan_date": plan_date, "product_id": pA["id"], "product_name": pA["name"],
                "planned_total_qty": 1,
                "variants": [{"variant": var["name"], "variant_id": var["id"], "mrp": 50, "planned_qty": 1}],
                "retailers": [{
                    "retailer_id": retailer["id"],
                    "retailer_name": retailer.get("company_name") or retailer.get("name"),
                    "planned_qty": 1, "variant": var["name"], "variant_id": var["id"], "mrp": 50,
                }],
            },
            {
                "plan_date": plan_date, "product_id": pB["id"], "product_name": pB["name"],
                "planned_total_qty": 1,
                "variants": [{"variant": var["name"], "variant_id": var["id"], "mrp": 70, "planned_qty": 1}],
                "retailers": [{
                    "retailer_id": retailer["id"],
                    "retailer_name": retailer.get("company_name") or retailer.get("name"),
                    "planned_qty": 1, "variant": var["name"], "variant_id": var["id"], "mrp": 70,
                }],
            },
        ])

        bulk = requests.post(f"{BASE_URL}/api/retailer-indents/bulk-dispatch-invoice", headers=admin_headers, json={
            "indent_ids": [i1["id"], i2["id"]], "dispatch_date": plan_date,
        }, timeout=60)
        assert bulk.status_code == 200, bulk.text[:500]

        inv_docs = await mongo.retailer_invoices.find({
            "retailer_id": retailer["id"], "invoice_date": {"$regex": f"^{plan_date}"},
        }, {"_id": 0, "id": 1, "dispatch_ids": 1, "items": 1}).to_list(10)
        # EXACTLY one invoice for this retailer+date (rule unchanged).
        assert len(inv_docs) == 1, f"Expected 1 invoice, got {len(inv_docs)}: {inv_docs}"
        # AND it covers BOTH dispatches (second was appended).
        assert len(inv_docs[0].get("dispatch_ids") or []) == 2
        # Items from both dispatches are merged in.
        assert len(inv_docs[0].get("items") or []) >= 2

        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"], pB["id"]])


class TestDispatchPlanSaveOrphanCleanup:
    @pytest.mark.asyncio
    async def test_save_removes_orphan_retailer_entries(self, admin_headers, mongo):
        """A retailer line on a plan doc with no matching active indent on
        that date must be dropped by the Dispatch Planning save."""
        pA, _ = await _pick_two_products(mongo)
        var = await _pick_variant(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(426)
        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"]])

        # Seed a plan with a retailer line but NO active indent exists.
        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date, "product_id": pA["id"],
            "product_name": pA["name"],
            "retailers": [{
                "retailer_id": retailer["id"],
                "retailer_name": retailer.get("company_name") or retailer.get("name"),
                "planned_qty": 3, "variant": var["name"], "variant_id": var["id"], "mrp": 50,
            }],
            "variants": [{"variant": var["name"], "variant_id": var["id"], "mrp": 50, "planned_qty": 3}],
        })

        # Hit the save endpoint (an empty products list still runs cleanup).
        r = requests.post(f"{BASE_URL}/api/dispatch-plans/save", headers=admin_headers, json={
            "date": plan_date,
            "products": [],
        }, timeout=20)
        assert r.status_code == 200, r.text[:300]

        plan_doc = await mongo.dispatch_plans.find_one({"plan_date": plan_date, "product_id": pA["id"]}, {"_id": 0})
        assert plan_doc is not None
        # Orphan retailer row should have been swept.
        assert (plan_doc.get("retailers") or []) == []

        await _cleanup_for_date(mongo, [retailer["id"]], plan_date, [pA["id"]])
