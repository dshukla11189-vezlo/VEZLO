"""Feb 2026 — Dispatch Plan variant-mismatch regression tests.

Covers the fix to `_sync_plan_lines_to_indent` and
`_cleanup_orphan_plan_retailers`: the keep check must compare on
(retailer_id, product_id) only, NOT on the variant_id. The indent's
variant_id is the ORDERED size (e.g. "Packets") while the plan row's
variant_id is the ALLOCATED pack size (e.g. "200 gm Packet"); those
two fields are different domains and comparing them wiped valid
Auto-Allocated plan rows.
"""
import os
import uuid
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


def _future_date(offset: int = 510) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=offset)).strftime("%Y-%m-%d")


async def _pick_product_and_variants(mongo):
    """Pick a product and two DISTINCT variant ids so we can prove the
    (retailer_id, product_id)-only match works even when the plan's
    variant_id doesn't equal the indent's variant_id."""
    p = await mongo.products.find_one({}, {"_id": 0, "id": 1, "name": 1})
    variants = await mongo.qc_packaging.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(10)
    assert p and len(variants) >= 2
    return p, variants[0], variants[1]


async def _pick_retailer(mongo):
    return await mongo.users.find_one({"role": "retailer"}, {"_id": 0, "id": 1, "name": 1, "company_name": 1})


async def _cleanup(mongo, retailer_id: str, plan_date: str, product_id: str):
    today = datetime.now(timezone.utc).date()
    try:
        target = datetime.strptime(plan_date, "%Y-%m-%d").date()
    except ValueError:
        return
    if (target - today).days < 100:
        raise RuntimeError(f"Refusing to cleanup plan_date={plan_date}: too close to today.")
    await mongo.retailer_indents.delete_many({"retailer_id": retailer_id, "indent_date": plan_date})
    await mongo.dispatch_plans.delete_many({"plan_date": plan_date, "product_id": product_id})


class TestVariantMismatchSync:
    @pytest.mark.asyncio
    async def test_plan_row_kept_when_variant_differs_from_indent(self, admin_headers, mongo):
        """Indent ordered as variant A ("Packets"). Plan row allocated as
        variant B ("200 gm Packet") with qty=2. Edit the indent (same
        items) and the plan row MUST survive the sync pass - it was
        getting wiped under the old (product_id, variant_id) match."""
        prod, var_a, var_b = await _pick_product_and_variants(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(511)
        await _cleanup(mongo, retailer["id"], plan_date, prod["id"])

        # Create indent with variant A (the ORDERED size).
        ind = requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json={
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": prod["id"], "product_name": prod["name"],
                "variant_id": var_a["id"], "variant_name": var_a["name"],
                "quantity": 10,
            }],
        }, timeout=20).json()
        assert "id" in ind, ind

        # Seed a plan row allocated as variant B (the ALLOCATED pack size).
        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date,
            "product_id": prod["id"], "product_name": prod["name"],
            "retailers": [{
                "retailer_id": retailer["id"],
                "retailer_name": retailer.get("company_name") or retailer.get("name"),
                "planned_qty": 2,
                "variant_id": var_b["id"], "variant": var_b["name"],
                "mrp": 40,
            }],
        })

        # Trigger the sync by PUTting the same items. Under the old
        # (product, variant) keep check, the plan row would be dropped
        # here because var_b (plan) != var_a (indent).
        upd = requests.put(f"{BASE_URL}/api/retailer-indents/{ind['id']}", headers=admin_headers, json={
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": prod["id"], "product_name": prod["name"],
                "variant_id": var_a["id"], "variant_name": var_a["name"],
                "quantity": 10,
            }],
        }, timeout=20)
        assert upd.status_code == 200, upd.text[:300]

        plan_doc = await mongo.dispatch_plans.find_one({"plan_date": plan_date, "product_id": prod["id"]}, {"_id": 0})
        rids = [(r.get("retailer_id"), r.get("variant_id"), r.get("planned_qty")) for r in (plan_doc.get("retailers") or [])]
        assert any(
            rid == retailer["id"] and vid == var_b["id"] and float(qty or 0) == 2.0
            for rid, vid, qty in rids
        ), (
            f"Plan row with variant_id={var_b['id']} (different from indent's {var_a['id']}) "
            f"should have survived. Got {rids}"
        )

        await _cleanup(mongo, retailer["id"], plan_date, prod["id"])

    @pytest.mark.asyncio
    async def test_plan_row_removed_when_indent_deleted(self, admin_headers, mongo):
        """Retailer's only indent for the date is deleted -> plan row for
        that retailer+product must be removed (same (retailer_id,
        product_id) rule, applied in the delete path)."""
        prod, var_a, var_b = await _pick_product_and_variants(mongo)
        retailer = await _pick_retailer(mongo)
        plan_date = _future_date(512)
        await _cleanup(mongo, retailer["id"], plan_date, prod["id"])

        ind = requests.post(f"{BASE_URL}/api/retailer-indents", headers=admin_headers, json={
            "retailer_id": retailer["id"], "indent_date": plan_date,
            "items": [{
                "product_id": prod["id"], "product_name": prod["name"],
                "variant_id": var_a["id"], "variant_name": var_a["name"],
                "quantity": 3,
            }],
        }, timeout=20).json()

        # Plan row allocated under a different variant.
        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date,
            "product_id": prod["id"], "product_name": prod["name"],
            "retailers": [{
                "retailer_id": retailer["id"],
                "retailer_name": retailer.get("company_name") or retailer.get("name"),
                "planned_qty": 2,
                "variant_id": var_b["id"], "variant": var_b["name"],
                "mrp": 50,
            }],
        })

        # Delete the indent.
        d = requests.delete(f"{BASE_URL}/api/retailer-indents/{ind['id']}", headers=admin_headers, timeout=20)
        assert d.status_code == 200, d.text[:300]

        plan_doc = await mongo.dispatch_plans.find_one({"plan_date": plan_date, "product_id": prod["id"]}, {"_id": 0})
        rids = [r.get("retailer_id") for r in (plan_doc.get("retailers") or [])]
        assert retailer["id"] not in rids, f"Plan row should have been swept after indent delete. Got {rids}"

        await _cleanup(mongo, retailer["id"], plan_date, prod["id"])
