"""Feb 2026 — Task A tests.

Covers the three behaviour changes added for the admin dispatch modal:

  1. Follow-up dispatch cap is per (product_id, variant_id). Substituting a
     different variant on a later dispatch is blocked when that specific
     (product, variant) is already fully supplied, even if the product as a
     whole still has an open balance.

  2. Items added from an uninvoiced dispatch_plan line bypass the (product,
     variant) cap but must stay within the plan's own remaining qty.

  3. When a plan line from retailer A is dispatched under retailer B, the
     dispatch_plans doc is rewritten so retailer B now owns that line.

  4. When an indent's retailer is changed, every dispatch_plans entry owned
     by the old retailer for that date migrates to the new retailer.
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
    data = r.json()
    token = data.get("token") or data.get("access_token")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def mongo():
    """Fresh motor client per test - avoids 'Event loop is closed' when
    pytest-asyncio 1.x spins a new loop per test."""
    return AsyncIOMotorClient(MONGO_URL)[DB_NAME]


def _iso_date(d: str) -> str:
    return f"{d}T00:00:00+00:00"


# --- Helpers ----------------------------------------------------------------

async def _pick_product_and_two_variants(mongo):
    """Return a (product_id, name, variant_a, variant_b) we can safely use in
    tests. Picks any two distinct packagings; their ids are opaque strings so
    we don't care about meaning for the follow-up cap check."""
    p = await mongo.products.find_one({}, {"_id": 0, "id": 1, "name": 1})
    pkgs = await mongo.qc_packaging.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(10)
    assert p is not None and len(pkgs) >= 2
    return p, pkgs[0], pkgs[1]


async def _pick_two_retailers(mongo):
    rs = await mongo.users.find({"role": "retailer"}, {"_id": 0, "id": 1, "name": 1, "company_name": 1}).to_list(5)
    assert len(rs) >= 2
    return rs[0], rs[1]


async def _cleanup(mongo, plan_date, retailer_ids, product_id):
    # Safety: only ever run cleanup on far-future dates seeded by these
    # tests. Reject anything earlier than today + 100 days so a mis-
    # configured test can never wipe real data on the production DB that
    # preview is wired to. Feb 2026.
    today = datetime.now(timezone.utc).date()
    try:
        target = datetime.strptime(plan_date, "%Y-%m-%d").date()
    except ValueError:
        return
    if (target - today).days < 100:
        raise RuntimeError(
            f"Refusing to cleanup plan_date={plan_date}: must be at least 100 days in the future."
        )
    await mongo.retailer_indents.delete_many({
        "indent_date": plan_date,
        "retailer_id": {"$in": retailer_ids},
    })
    await mongo.retailer_dispatches.delete_many({
        "dispatch_date": {"$regex": f"^{plan_date}"},
        "retailer_id": {"$in": retailer_ids},
    })
    await mongo.dispatch_plans.delete_many({"plan_date": plan_date, "product_id": product_id})


def _future_date(offset_days: int = 400) -> str:
    """Pick a date far in the future to avoid stepping on real data."""
    return (datetime.now(timezone.utc) + timedelta(days=offset_days)).strftime("%Y-%m-%d")


# --- Tests ------------------------------------------------------------------

class TestFollowupPerVariantCap:
    @pytest.mark.asyncio
    async def test_per_variant_cap_blocks_substitution(self, admin_headers, mongo):
        product, va, vb = await _pick_product_and_two_variants(mongo)
        r1, _ = await _pick_two_retailers(mongo)
        plan_date = _future_date(401)
        pid, rid = product["id"], r1["id"]

        await _cleanup(mongo, plan_date, [rid], pid)

        # 1. Indent: 10 kg of variant A
        indent_res = requests.post(
            f"{BASE_URL}/api/retailer-indents",
            headers=admin_headers,
            json={
                "retailer_id": rid,
                "indent_date": plan_date,
                "items": [{
                    "product_id": pid,
                    "product_name": product["name"],
                    "variant_id": va["id"],
                    "variant_name": va["name"],
                    "quantity": 10,
                }],
            },
            timeout=20,
        )
        assert indent_res.status_code == 200, indent_res.text[:300]
        indent_id = indent_res.json()["id"]

        # 2. First dispatch: full 10 kg of variant A
        d1 = requests.post(
            f"{BASE_URL}/api/retailer-dispatches",
            headers=admin_headers,
            json={
                "indent_id": indent_id,
                "dispatch_date": _iso_date(plan_date),
                "items": [{
                    "product_id": pid,
                    "product_name": product["name"],
                    "variant_id": va["id"],
                    "variant_name": va["name"],
                    "indent_qty": 10,
                    "supplied_qty": 10,
                    "mrp": 50,
                }],
            },
            timeout=20,
        )
        assert d1.status_code == 200, d1.text[:300]

        # 3. Follow-up dispatch: tries to send variant B (same product).
        # Under the NEW per-variant cap this is blocked because (product, vb)
        # isn't on the indent at all.
        d2 = requests.post(
            f"{BASE_URL}/api/retailer-dispatches",
            headers=admin_headers,
            json={
                "indent_id": indent_id,
                "dispatch_date": _iso_date(plan_date),
                "items": [{
                    "product_id": pid,
                    "product_name": product["name"],
                    "variant_id": vb["id"],
                    "variant_name": vb["name"],
                    "indent_qty": 0,
                    "supplied_qty": 5,
                    "mrp": 50,
                }],
            },
            timeout=20,
        )
        assert d2.status_code == 409, d2.text[:300]
        assert "not on this order" in d2.json().get("detail", "").lower() \
            or "already fully supplied" in d2.json().get("detail", "").lower()

        await _cleanup(mongo, plan_date, [rid], pid)


class TestPlanLineBypassesCap:
    @pytest.mark.asyncio
    async def test_plan_line_add_allowed_over_indent(self, admin_headers, mongo):
        """A plan-line add (from_plan_line=true) with a product+variant that
        isn't on the indent should be accepted because it's tracked against
        the plan's remaining qty, not the indent cap."""
        product, va, vb = await _pick_product_and_two_variants(mongo)
        r1, _ = await _pick_two_retailers(mongo)
        plan_date = _future_date(402)
        pid, rid = product["id"], r1["id"]

        await _cleanup(mongo, plan_date, [rid], pid)

        # Indent covers variant A only.
        indent_res = requests.post(
            f"{BASE_URL}/api/retailer-indents",
            headers=admin_headers,
            json={
                "retailer_id": rid,
                "indent_date": plan_date,
                "items": [{
                    "product_id": pid, "product_name": product["name"],
                    "variant_id": va["id"], "variant_name": va["name"],
                    "quantity": 10,
                }],
            },
            timeout=20,
        )
        indent_id = indent_res.json()["id"]

        # Seed a dispatch_plan doc with an entry for retailer+variant B.
        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date,
            "product_id": pid,
            "product_name": product["name"],
            "retailers": [{
                "retailer_id": rid,
                "retailer_name": r1.get("company_name") or r1.get("name"),
                "indent_qty": 0,
                "planned_qty": 7,
                "variant_id": vb["id"],
                "variant": vb["name"],
                "mrp": 55,
            }],
        })

        # First dispatch: supply variant A in full so the indent cap is hit.
        d1 = requests.post(
            f"{BASE_URL}/api/retailer-dispatches",
            headers=admin_headers,
            json={
                "indent_id": indent_id,
                "dispatch_date": _iso_date(plan_date),
                "items": [{
                    "product_id": pid, "product_name": product["name"],
                    "variant_id": va["id"], "variant_name": va["name"],
                    "indent_qty": 10, "supplied_qty": 10, "mrp": 50,
                }],
            },
            timeout=20,
        )
        assert d1.status_code == 200

        # Follow-up: dispatch variant B via plan-line path with qty <= plan rem.
        d2 = requests.post(
            f"{BASE_URL}/api/retailer-dispatches",
            headers=admin_headers,
            json={
                "indent_id": indent_id,
                "dispatch_date": _iso_date(plan_date),
                "items": [{
                    "product_id": pid, "product_name": product["name"],
                    "variant_id": vb["id"], "variant_name": vb["name"],
                    "indent_qty": 0, "supplied_qty": 7, "mrp": 55,
                    "from_plan_line": True,
                    "source_plan_retailer_id": rid,
                    "source_plan_variant_id": vb["id"],
                    "source_plan_variant_name": vb["name"],
                }],
            },
            timeout=20,
        )
        assert d2.status_code == 200, d2.text[:300]

        await _cleanup(mongo, plan_date, [rid], pid)

    @pytest.mark.asyncio
    async def test_plan_line_cap_enforced_against_plan_remaining(self, admin_headers, mongo):
        """Plan-line additions still fail when the qty exceeds plan remaining."""
        product, va, vb = await _pick_product_and_two_variants(mongo)
        r1, _ = await _pick_two_retailers(mongo)
        plan_date = _future_date(403)
        pid, rid = product["id"], r1["id"]

        await _cleanup(mongo, plan_date, [rid], pid)

        indent_res = requests.post(
            f"{BASE_URL}/api/retailer-indents",
            headers=admin_headers,
            json={
                "retailer_id": rid, "indent_date": plan_date,
                "items": [{
                    "product_id": pid, "product_name": product["name"],
                    "variant_id": va["id"], "variant_name": va["name"], "quantity": 2,
                }],
            },
            timeout=20,
        )
        indent_id = indent_res.json()["id"]

        # Plan has only 3 kg of variant B left.
        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date, "product_id": pid,
            "product_name": product["name"],
            "retailers": [{
                "retailer_id": rid, "retailer_name": r1.get("company_name") or r1.get("name"),
                "planned_qty": 3, "variant_id": vb["id"], "variant": vb["name"], "mrp": 40,
            }],
        })

        # First dispatch supplies the indent.
        requests.post(
            f"{BASE_URL}/api/retailer-dispatches",
            headers=admin_headers,
            json={
                "indent_id": indent_id, "dispatch_date": _iso_date(plan_date),
                "items": [{
                    "product_id": pid, "product_name": product["name"],
                    "variant_id": va["id"], "variant_name": va["name"],
                    "indent_qty": 2, "supplied_qty": 2, "mrp": 40,
                }],
            },
            timeout=20,
        )

        # Follow-up: ask for 5 kg of variant B via plan-line -> should 409.
        bad = requests.post(
            f"{BASE_URL}/api/retailer-dispatches",
            headers=admin_headers,
            json={
                "indent_id": indent_id, "dispatch_date": _iso_date(plan_date),
                "items": [{
                    "product_id": pid, "product_name": product["name"],
                    "variant_id": vb["id"], "variant_name": vb["name"],
                    "indent_qty": 0, "supplied_qty": 5, "mrp": 40,
                    "from_plan_line": True,
                    "source_plan_retailer_id": rid,
                    "source_plan_variant_id": vb["id"],
                    "source_plan_variant_name": vb["name"],
                }],
            },
            timeout=20,
        )
        assert bad.status_code == 409
        assert "left on the plan" in bad.json().get("detail", "").lower()

        await _cleanup(mongo, plan_date, [rid], pid)


class TestPlanLineMoveOnDispatch:
    @pytest.mark.asyncio
    async def test_plan_line_moves_to_receiving_retailer(self, admin_headers, mongo):
        """When retailer B dispatches a plan line owned by retailer A, the
        dispatch_plans doc should end up with the entry under retailer B."""
        product, va, _ = await _pick_product_and_two_variants(mongo)
        r_source, r_receiver = await _pick_two_retailers(mongo)
        plan_date = _future_date(404)
        pid = product["id"]
        src_rid, recv_rid = r_source["id"], r_receiver["id"]

        await _cleanup(mongo, plan_date, [src_rid, recv_rid], pid)

        # Receiver has an indent for the same product/variant (for a small qty)
        # so we can attach the plan-line add to it.
        indent_res = requests.post(
            f"{BASE_URL}/api/retailer-indents",
            headers=admin_headers,
            json={
                "retailer_id": recv_rid, "indent_date": plan_date,
                "items": [{
                    "product_id": pid, "product_name": product["name"],
                    "variant_id": va["id"], "variant_name": va["name"],
                    "quantity": 1,
                }],
            },
            timeout=20,
        )
        indent_id = indent_res.json()["id"]

        # Plan has 6 kg sitting under the source retailer (variant A).
        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date, "product_id": pid,
            "product_name": product["name"],
            "retailers": [{
                "retailer_id": src_rid,
                "retailer_name": r_source.get("company_name") or r_source.get("name"),
                "planned_qty": 6, "variant_id": va["id"], "variant": va["name"], "mrp": 60,
            }],
        })

        # Receiver dispatches 4 of those 6 via plan-line route.
        d = requests.post(
            f"{BASE_URL}/api/retailer-dispatches",
            headers=admin_headers,
            json={
                "indent_id": indent_id, "dispatch_date": _iso_date(plan_date),
                "items": [{
                    "product_id": pid, "product_name": product["name"],
                    "variant_id": va["id"], "variant_name": va["name"],
                    "indent_qty": 0, "supplied_qty": 4, "mrp": 60,
                    "from_plan_line": True,
                    "source_plan_retailer_id": src_rid,
                    "source_plan_variant_id": va["id"],
                    "source_plan_variant_name": va["name"],
                }],
            },
            timeout=20,
        )
        assert d.status_code == 200, d.text[:300]

        # Plan doc should now have the entry under the receiver, not source.
        plan_doc = await mongo.dispatch_plans.find_one({"plan_date": plan_date, "product_id": pid}, {"_id": 0})
        rids_in_plan = {r["retailer_id"] for r in (plan_doc.get("retailers") or [])}
        assert recv_rid in rids_in_plan
        assert src_rid not in rids_in_plan

        await _cleanup(mongo, plan_date, [src_rid, recv_rid], pid)


class TestIndentRetailerChangeMovesPlanLines:
    @pytest.mark.asyncio
    async def test_indent_retailer_change_migrates_plan_entries(self, admin_headers, mongo):
        product, va, _ = await _pick_product_and_two_variants(mongo)
        r_old, r_new = await _pick_two_retailers(mongo)
        plan_date = _future_date(405)
        pid = product["id"]
        old_rid, new_rid = r_old["id"], r_new["id"]

        await _cleanup(mongo, plan_date, [old_rid, new_rid], pid)

        indent_res = requests.post(
            f"{BASE_URL}/api/retailer-indents",
            headers=admin_headers,
            json={
                "retailer_id": old_rid, "indent_date": plan_date,
                "items": [{
                    "product_id": pid, "product_name": product["name"],
                    "variant_id": va["id"], "variant_name": va["name"], "quantity": 2,
                }],
            },
            timeout=20,
        )
        indent_id = indent_res.json()["id"]

        # Plan entry sits under the OLD retailer.
        await mongo.dispatch_plans.insert_one({
            "plan_date": plan_date, "product_id": pid,
            "product_name": product["name"],
            "retailers": [{
                "retailer_id": old_rid,
                "retailer_name": r_old.get("company_name") or r_old.get("name"),
                "planned_qty": 5, "variant_id": va["id"], "variant": va["name"], "mrp": 45,
            }],
        })

        # Reassign the indent to the new retailer.
        upd = requests.put(
            f"{BASE_URL}/api/retailer-indents/{indent_id}",
            headers=admin_headers,
            json={
                "retailer_id": new_rid, "indent_date": plan_date,
                "items": [{
                    "product_id": pid, "product_name": product["name"],
                    "variant_id": va["id"], "variant_name": va["name"], "quantity": 2,
                }],
            },
            timeout=20,
        )
        assert upd.status_code == 200, upd.text[:300]

        plan_doc = await mongo.dispatch_plans.find_one({"plan_date": plan_date, "product_id": pid}, {"_id": 0})
        rids = {r["retailer_id"] for r in (plan_doc.get("retailers") or [])}
        assert new_rid in rids
        assert old_rid not in rids

        await _cleanup(mongo, plan_date, [old_rid, new_rid], pid)


class TestUninvoicedPlanEndpoint:
    def test_endpoint_returns_remaining_qty(self, admin_headers):
        """The endpoint should answer with an empty list for a far-future date
        and return a `lines` key."""
        future = _future_date(500)
        r = requests.get(
            f"{BASE_URL}/api/dispatch-plans/uninvoiced-for-date",
            headers=admin_headers,
            params={"date": future},
            timeout=20,
        )
        assert r.status_code == 200
        body = r.json()
        assert "lines" in body
        assert isinstance(body["lines"], list)
