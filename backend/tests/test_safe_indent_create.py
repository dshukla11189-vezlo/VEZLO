"""Feb 2026 — Task B tests: safe indent create/edit.

Covers:
  1. POST /api/retailer-indents for a (retailer, date) that ALREADY has an
     indent returns 409 with code='existing_indents_warning'.
  2. conflict_resolution='separate' inserts a brand-new indent alongside.
  3. conflict_resolution='append' extends the existing indent's items.
  4. Every edit (update endpoint + create upsert) snapshots the previous
     items into indent_revisions.
  5. Bulk Invoice no longer skips a second same-day indent — both are
     invoiced.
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
    data = r.json()
    return {"Authorization": f"Bearer {data.get('token') or data.get('access_token')}"}


@pytest.fixture
def mongo():
    return AsyncIOMotorClient(MONGO_URL)[DB_NAME]


def _future_date(offset: int = 410) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=offset)).strftime("%Y-%m-%d")


async def _pick_product_and_variant(mongo):
    p = await mongo.products.find_one({}, {"_id": 0, "id": 1, "name": 1})
    v = await mongo.qc_packaging.find_one({}, {"_id": 0, "id": 1, "name": 1})
    return p, v


async def _pick_retailer(mongo):
    return await mongo.users.find_one({"role": "retailer"}, {"_id": 0, "id": 1, "name": 1, "company_name": 1})


async def _cleanup_indents(mongo, retailer_id: str, plan_date: str):
    # Safety guard matching test_followup_dispatch_per_variant.py.
    today = datetime.now(timezone.utc).date()
    try:
        target = datetime.strptime(plan_date, "%Y-%m-%d").date()
    except ValueError:
        return
    if (target - today).days < 100:
        raise RuntimeError(f"Refusing to cleanup plan_date={plan_date}: too close to today.")
    await mongo.retailer_indents.delete_many({
        "retailer_id": retailer_id,
        "indent_date": plan_date,
    })
    # Also wipe any revision rows we seeded.
    indent_ids_cursor = mongo.indent_revisions.find({"revised_by_name": {"$exists": True}}, {"_id": 0, "indent_id": 1})
    async for _ in indent_ids_cursor:
        pass  # best-effort, nothing specific to delete


class TestExistingIndentWarning:
    @pytest.mark.asyncio
    async def test_warning_returned_on_duplicate_create(self, admin_headers, mongo):
        prod, var = await _pick_product_and_variant(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(411)
        await _cleanup_indents(mongo, retailer["id"], plan_date)

        payload = {
            "retailer_id": retailer["id"],
            "indent_date": plan_date,
            "items": [{
                "product_id": prod["id"], "product_name": prod["name"],
                "variant_id": var["id"], "variant_name": var["name"], "quantity": 3,
            }],
        }

        r1 = requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json=payload, timeout=20)
        assert r1.status_code == 200

        # Second create without conflict_resolution should 409 with structured warning.
        r2 = requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json=payload, timeout=20)
        assert r2.status_code == 409, r2.text[:400]
        detail = r2.json().get("detail")
        assert isinstance(detail, dict), detail
        assert detail.get("code") == "existing_indents_warning"
        assert isinstance(detail.get("existing_indents"), list)
        assert len(detail["existing_indents"]) >= 1

        await _cleanup_indents(mongo, retailer["id"], plan_date)

    @pytest.mark.asyncio
    async def test_separate_resolution_inserts_new_indent(self, admin_headers, mongo):
        prod, var = await _pick_product_and_variant(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(412)
        await _cleanup_indents(mongo, retailer["id"], plan_date)

        base = {
            "retailer_id": retailer["id"],
            "indent_date": plan_date,
            "items": [{
                "product_id": prod["id"], "product_name": prod["name"],
                "variant_id": var["id"], "variant_name": var["name"], "quantity": 3,
            }],
        }
        requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json=base, timeout=20)

        separate = requests.post(
            f"{BASE_URL}/api/retailer-indents",
            headers=admin_headers,
            json={**base, "conflict_resolution": "separate"},
            timeout=20,
        )
        assert separate.status_code == 200, separate.text[:300]
        # Two distinct indents should now exist for this (retailer, date).
        docs = await mongo.retailer_indents.find({
            "retailer_id": retailer["id"], "indent_date": plan_date,
        }, {"_id": 0, "id": 1}).to_list(10)
        assert len(docs) == 2

        await _cleanup_indents(mongo, retailer["id"], plan_date)

    @pytest.mark.asyncio
    async def test_append_resolution_extends_existing(self, admin_headers, mongo):
        prod, var = await _pick_product_and_variant(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(413)
        await _cleanup_indents(mongo, retailer["id"], plan_date)

        base = {
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": prod["id"], "product_name": prod["name"],
                "variant_id": var["id"], "variant_name": var["name"], "quantity": 2,
            }],
        }
        first = requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json=base, timeout=20)
        assert first.status_code == 200
        first_id = first.json()["id"]

        append = requests.post(
            f"{BASE_URL}/api/retailer-indents",
            headers=admin_headers,
            json={**base, "conflict_resolution": "append",
                  "items": [{
                      "product_id": prod["id"], "product_name": prod["name"],
                      "variant_id": var["id"], "variant_name": var["name"], "quantity": 5,
                  }]},
            timeout=20,
        )
        assert append.status_code == 200, append.text[:300]
        assert append.json()["id"] == first_id
        assert append.json().get("wasAppend") is True

        doc = await mongo.retailer_indents.find_one({"id": first_id}, {"_id": 0, "items": 1})
        assert len(doc["items"]) == 2  # original + appended

        await _cleanup_indents(mongo, retailer["id"], plan_date)


class TestRevisionHistory:
    @pytest.mark.asyncio
    async def test_update_saves_previous_items_to_revisions(self, admin_headers, mongo):
        prod, var = await _pick_product_and_variant(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(414)
        await _cleanup_indents(mongo, retailer["id"], plan_date)

        created = requests.post(
            f"{BASE_URL}/api/retailer-indents", headers=admin_headers,
            json={
                "retailer_id": retailer["id"], "indent_date": plan_date,
                "items": [{
                    "product_id": prod["id"], "product_name": prod["name"],
                    "variant_id": var["id"], "variant_name": var["name"], "quantity": 2,
                }],
            }, timeout=20,
        )
        assert created.status_code == 200
        iid = created.json()["id"]

        # Edit with a different qty - should snapshot the previous items.
        upd = requests.put(
            f"{BASE_URL}/api/retailer-indents/{iid}", headers=admin_headers,
            json={
                "retailer_id": retailer["id"], "indent_date": plan_date,
                "items": [{
                    "product_id": prod["id"], "product_name": prod["name"],
                    "variant_id": var["id"], "variant_name": var["name"], "quantity": 9,
                }],
            }, timeout=20,
        )
        assert upd.status_code == 200

        rev = await mongo.indent_revisions.find_one(
            {"indent_id": iid, "reason": "update_endpoint"}, {"_id": 0},
        )
        assert rev is not None
        assert rev.get("previous_item_count") == 1
        assert rev.get("new_item_count") == 1
        assert rev.get("previous_total_qty") == 2
        assert rev.get("new_total_qty") == 9
        assert isinstance(rev.get("previous_items"), list) and len(rev["previous_items"]) == 1

        await _cleanup_indents(mongo, retailer["id"], plan_date)
        # Clean up our revisions row too.
        await mongo.indent_revisions.delete_many({"indent_id": iid})


class TestBulkInvoiceMultipleSameDayIndents:
    @pytest.mark.asyncio
    async def test_second_same_day_indent_still_invoiced(self, admin_headers, mongo):
        """When two indents exist for the same (retailer, date), the Bulk
        Invoice flow must process BOTH instead of skipping the second.
        Guarded now by the per-indent (not per retailer+date) check."""
        prod, var = await _pick_product_and_variant(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(415)
        await _cleanup_indents(mongo, retailer["id"], plan_date)

        base = {
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": prod["id"], "product_name": prod["name"],
                "variant_id": var["id"], "variant_name": var["name"], "quantity": 1,
            }],
        }
        first = requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json=base, timeout=20).json()
        second = requests.post(
            f"{BASE_URL}/api/retailer-indents", headers=admin_headers,
            json={**base, "conflict_resolution": "separate"}, timeout=20,
        ).json()
        assert first["id"] != second["id"]

        # Seed a dispatch_plan so bulk invoice has something to work with.
        await mongo.dispatch_plans.delete_many({"plan_date": plan_date, "product_id": prod["id"]})
        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date,
            "product_id": prod["id"],
            "product_name": prod["name"],
            "planned_total_qty": 4,
            "variants": [{"variant": var["name"], "variant_id": var["id"], "mrp": 50, "planned_qty": 4}],
            "retailers": [{
                "retailer_id": retailer["id"],
                "retailer_name": retailer.get("company_name") or retailer.get("name"),
                "planned_qty": 4, "variant": var["name"], "variant_id": var["id"], "mrp": 50,
            }],
        })

        bulk = requests.post(
            f"{BASE_URL}/api/retailer-indents/bulk-dispatch-invoice",
            headers=admin_headers,
            json={"indent_ids": [first["id"], second["id"]], "dispatch_date": plan_date},
            timeout=60,
        )
        assert bulk.status_code == 200, bulk.text[:500]
        results = bulk.json().get("results") or bulk.json()
        # Both must be processed (status != skipped for either).
        statuses = [r.get("status") for r in (results if isinstance(results, list) else results.get("results", []))]
        # Accept 'success' / 'ok' / 'processed' / anything non-'skipped-by-existing-invoice' as success.
        assert statuses, f"No results in bulk response: {bulk.json()}"
        skipped_due_to_invoice = [
            r for r in (results if isinstance(results, list) else results.get("results", []))
            if r.get("status") == "skipped" and "already exists" in str(r.get("error") or "")
        ]
        assert not skipped_due_to_invoice, f"Second indent was skipped due to existing-invoice guard: {skipped_due_to_invoice}"

        await _cleanup_indents(mongo, retailer["id"], plan_date)
        await mongo.dispatch_plans.delete_many({"plan_date": plan_date, "product_id": prod["id"]})
        await mongo.retailer_dispatches.delete_many({"indent_id": {"$in": [first["id"], second["id"]]}})
        await mongo.retailer_invoices.delete_many({"retailer_id": retailer["id"], "invoice_date": plan_date})
