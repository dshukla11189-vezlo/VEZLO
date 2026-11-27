"""Feb 2026 — DPR retailer-name resolution tests.

Covers the three-step retailer-name fallback change in
`calculate_daily_purchase_requirement` (GET /api/retailer-daily-requirement/calculate):
  1. Replace the `.to_list(200)` cap with an unbounded `$in` lookup scoped
     to retailer_ids actually present in the DPR;
  2. Fall back to the indent's `retailer_name` when the users row is
     missing;
  3. "Unknown" only when neither users nor indent has a name.

The headline assertion: a DPR with MORE than 200 distinct retailers must
return zero "Unknown" names (the old code would silently truncate past
the first 200 users returned by the unsorted query).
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

NUM_TEST_RETAILERS = 220  # strictly > 200 so we beat the old cap
TEST_PREFIX = "dpr_test_"  # distinctive prefix so cleanup can target safely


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


def _future_date(offset: int = 500) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=offset)).strftime("%Y-%m-%d")


async def _pick_product_and_variant(mongo):
    p = await mongo.products.find_one({}, {"_id": 0, "id": 1, "name": 1})
    v = await mongo.qc_packaging.find_one({}, {"_id": 0, "id": 1, "name": 1})
    return p, v


async def _cleanup_test_data(mongo, dpr_date: str):
    """Narrowly scoped cleanup. Hard guard against anything within 100 days
    of today - same pattern as test_bulk_invoice_plan_scoping.py."""
    today = datetime.now(timezone.utc).date()
    try:
        target = datetime.strptime(dpr_date, "%Y-%m-%d").date()
    except ValueError:
        return
    if (target - today).days < 100:
        raise RuntimeError(f"Refusing to cleanup dpr_date={dpr_date}: too close to today.")
    # Users created by this test are identified by the TEST_PREFIX in their id.
    await mongo.users.delete_many({"id": {"$regex": f"^{TEST_PREFIX}"}})
    await mongo.retailer_indents.delete_many({"indent_date": dpr_date})


class TestDPRRetailerNameResolution:
    @pytest.mark.asyncio
    async def test_more_than_200_retailers_no_unknown(self, admin_headers, mongo):
        """Seed 220 retailers each with one indent on a future date for the
        same product. Call /calculate and assert:
          - every retailer row has a name resolved from the users lookup;
          - zero 'Unknown' labels (the old to_list(200) would drop the
            unsorted tail);
          - total qty across the retailer rows equals the number of
            retailers (each ordered 1 unit) - proves no retailer was lost.
        """
        prod, var = await _pick_product_and_variant(mongo)
        dpr_date = _future_date(501)
        await _cleanup_test_data(mongo, dpr_date)

        # Seed > 200 retailers.
        retailer_docs = []
        indent_docs = []
        for i in range(NUM_TEST_RETAILERS):
            rid = f"{TEST_PREFIX}{i:04d}_{uuid.uuid4().hex[:8]}"
            rname = f"Test Shop #{i:04d}"
            retailer_docs.append({
                "id": rid, "role": "retailer",
                "company_name": rname, "name": rname,
                "email": f"{rid}@test.invalid",
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
            indent_docs.append({
                "id": str(uuid.uuid4()),
                "retailer_id": rid,
                "retailer_name": rname,
                "indent_date": dpr_date,
                "items": [{
                    "product_id": prod["id"], "product_name": prod["name"],
                    "variant_id": var["id"], "variant_name": var["name"],
                    "quantity": 1,
                }],
                "status": "pending",
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
        await mongo.users.insert_many(retailer_docs)
        await mongo.retailer_indents.insert_many(indent_docs)

        r = requests.get(
            f"{BASE_URL}/api/retailer-daily-requirement/calculate",
            headers=admin_headers,
            params={"target_date": dpr_date},
            timeout=60,
        )
        assert r.status_code == 200, r.text[:500]
        body = r.json()
        items = body.get("items") or []
        assert body.get("indent_count") == NUM_TEST_RETAILERS

        target = next((it for it in items if it.get("product_id") == prod["id"]), None)
        assert target is not None, "Seeded product not in DPR result"

        retailers = target.get("retailers") or []
        unknowns = [x for x in retailers if (x.get("name") or "") == "Unknown"]
        assert len(unknowns) == 0, (
            f"Expected zero Unknown names for {NUM_TEST_RETAILERS} retailers, "
            f"got {len(unknowns)} (sample: {unknowns[:3]})"
        )
        assert len(retailers) == NUM_TEST_RETAILERS, (
            f"Expected {NUM_TEST_RETAILERS} retailer rows, got {len(retailers)}"
        )
        total_qty = sum(float(x.get("qty") or 0) for x in retailers)
        assert total_qty == float(NUM_TEST_RETAILERS)

        await _cleanup_test_data(mongo, dpr_date)

    @pytest.mark.asyncio
    async def test_indent_name_used_when_user_record_missing(self, admin_headers, mongo):
        """Seed an indent that references a retailer_id for which NO users
        row exists. The indent itself carries retailer_name. The resolver
        must pick up the indent's name, NOT emit 'Unknown'."""
        prod, var = await _pick_product_and_variant(mongo)
        dpr_date = _future_date(502)
        await _cleanup_test_data(mongo, dpr_date)

        orphan_rid = f"{TEST_PREFIX}orphan_{uuid.uuid4().hex[:8]}"
        orphan_name = "Orphan Shop - From Indent"
        # Intentionally NO users row for orphan_rid.
        await mongo.retailer_indents.insert_one({
            "id": str(uuid.uuid4()),
            "retailer_id": orphan_rid,
            "retailer_name": orphan_name,
            "indent_date": dpr_date,
            "items": [{
                "product_id": prod["id"], "product_name": prod["name"],
                "variant_id": var["id"], "variant_name": var["name"],
                "quantity": 3,
            }],
            "status": "pending",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })

        r = requests.get(
            f"{BASE_URL}/api/retailer-daily-requirement/calculate",
            headers=admin_headers,
            params={"target_date": dpr_date},
            timeout=30,
        )
        assert r.status_code == 200, r.text[:300]
        items = r.json().get("items") or []
        target = next((it for it in items if it.get("product_id") == prod["id"]), None)
        assert target is not None
        retailers = target.get("retailers") or []
        assert any(x.get("name") == orphan_name for x in retailers), (
            f"Expected the indent's retailer_name to be used; got {retailers}"
        )
        assert not any(x.get("name") == "Unknown" for x in retailers)

        await _cleanup_test_data(mongo, dpr_date)

    @pytest.mark.asyncio
    async def test_unknown_only_when_nothing_resolves(self, admin_headers, mongo):
        """An indent with no retailer_name and no users row -> 'Unknown'
        remains the final fallback (unchanged contract)."""
        prod, var = await _pick_product_and_variant(mongo)
        dpr_date = _future_date(503)
        await _cleanup_test_data(mongo, dpr_date)

        truly_unknown_rid = f"{TEST_PREFIX}none_{uuid.uuid4().hex[:8]}"
        await mongo.retailer_indents.insert_one({
            "id": str(uuid.uuid4()),
            "retailer_id": truly_unknown_rid,
            # NO retailer_name field at all.
            "indent_date": dpr_date,
            "items": [{
                "product_id": prod["id"], "product_name": prod["name"],
                "variant_id": var["id"], "variant_name": var["name"],
                "quantity": 1,
            }],
            "status": "pending",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })

        r = requests.get(
            f"{BASE_URL}/api/retailer-daily-requirement/calculate",
            headers=admin_headers,
            params={"target_date": dpr_date},
            timeout=30,
        )
        assert r.status_code == 200
        items = r.json().get("items") or []
        target = next((it for it in items if it.get("product_id") == prod["id"]), None)
        assert target is not None
        retailers = target.get("retailers") or []
        assert any(x.get("name") == "Unknown" for x in retailers)

        await _cleanup_test_data(mongo, dpr_date)
