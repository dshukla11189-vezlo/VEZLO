"""
Backend tests for regenerated-invoice -> dispatch sync (P1 fix, iteration_63).

Feature under test:
  POST /api/retailer-invoices/{id}/regenerate should write the edited
  supplied_qty and mrp back into every linked retailer_dispatches document so
  that every P&L view (Daily / Customer / Product / Excel export) that already
  reads from `retailer_dispatches` automatically reflects the regeneration.

Scenarios:
  1) Edited qty & mrp on an existing item are propagated to the dispatch, and
     dispatch aggregate totals (total_mrp_value, net_payable) are recomputed.
  2) Removing an item during regeneration zeroes out that dispatch line
     (supplied_qty=0, total_value=0) - policy Q1 (a).
  3) Adding a brand-new item during regeneration appends it to the FIRST
     linked dispatch - policy Q2 (b).
"""
import os
import uuid
import asyncio
from datetime import datetime, timezone, timedelta

import pytest
import requests
from motor.motor_asyncio import AsyncIOMotorClient

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.environ.get("DB_NAME", "test_database")

ADMIN = {"identifier": "admin@freshflow.com", "password": "admin123"}
MARKER = "TEST_regen_dispatch_sync"


def login(creds):
    r = requests.post(f"{BASE_URL}/api/auth/login", json=creds, timeout=30)
    assert r.status_code == 200, f"login failed: {r.status_code} {r.text}"
    d = r.json()
    return d["token"], d["user"]


@pytest.fixture(scope="session")
def admin_headers():
    t, _ = login(ADMIN)
    return {"Authorization": f"Bearer {t}"}


@pytest.fixture(scope="session")
def db():
    client = AsyncIOMotorClient(MONGO_URL)
    return client[DB_NAME]


def run(coro):
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


async def _pick_retailer(db):
    return await db.users.find_one(
        {"role": "retailer"},
        {"_id": 0, "id": 1, "name": 1, "company_name": 1,
         "commission_percentage": 1, "upfront_collection_percentage": 1},
    )


async def _seed_dispatch_and_invoice(db, extra_products=None, retailer=None):
    """
    Seed:
      - retailer_indents (minimal)
      - retailer_dispatches with 2 line items
      - retailer_invoices with 2 line items referencing that dispatch_id
    Returns dict with ids for the test to use.
    """
    retailer = retailer or await _pick_retailer(db)
    assert retailer, "No retailer in DB"

    commission_pct = float(retailer.get("commission_percentage", 0) or 0)

    dispatch_id = str(uuid.uuid4())
    indent_id = str(uuid.uuid4())
    invoice_id = str(uuid.uuid4())
    invoice_number = f"TEST-INV-{uuid.uuid4().hex[:8].upper()}"
    today_iso = datetime.now(timezone.utc).isoformat()

    p1_id = f"test-p1-{uuid.uuid4().hex[:6]}"
    p2_id = f"test-p2-{uuid.uuid4().hex[:6]}"

    dispatch_items = [
        {
            "product_id": p1_id, "product_name": "TestApple",
            "variant_id": "", "variant_name": "Kg",
            "indent_qty": 10.0, "supplied_qty": 10.0,
            "mrp": 50.0, "total_value": 500.0,
        },
        {
            "product_id": p2_id, "product_name": "TestBanana",
            "variant_id": "", "variant_name": "Kg",
            "indent_qty": 5.0, "supplied_qty": 5.0,
            "mrp": 40.0, "total_value": 200.0,
        },
    ]
    total_mrp_value = 700.0
    net_payable = total_mrp_value * (1 - commission_pct / 100)

    await db.retailer_indents.insert_one({
        "id": indent_id,
        "retailer_id": retailer["id"],
        "indent_date": today_iso[:10],
        "items": [
            {"product_id": p1_id, "product_name": "TestApple", "variant_name": "Kg", "quantity": 10},
            {"product_id": p2_id, "product_name": "TestBanana", "variant_name": "Kg", "quantity": 5},
        ],
        "status": "dispatched",
        "_test_marker": MARKER,
    })

    await db.retailer_dispatches.insert_one({
        "id": dispatch_id,
        "indent_id": indent_id,
        "retailer_id": retailer["id"],
        "retailer_name": retailer.get("company_name") or retailer.get("name"),
        "dispatch_date": today_iso,
        "items": dispatch_items,
        "total_mrp_value": total_mrp_value,
        "commission_percentage": commission_pct,
        "net_payable": net_payable,
        "invoice_number": invoice_number,
        "invoice_id": invoice_id,
        "created_at": today_iso,
        "_test_marker": MARKER,
    })

    invoice_items = [
        {
            "dispatch_id": dispatch_id,
            "product_id": p1_id, "product_name": "TestApple",
            "variant_name": "Kg",
            "quantity": 10.0, "supplied_qty": 10.0, "rejected_qty": 0,
            "mrp": 50.0, "total_value": 500.0,
        },
        {
            "dispatch_id": dispatch_id,
            "product_id": p2_id, "product_name": "TestBanana",
            "variant_name": "Kg",
            "quantity": 5.0, "supplied_qty": 5.0, "rejected_qty": 0,
            "mrp": 40.0, "total_value": 200.0,
        },
    ]

    await db.retailer_invoices.insert_one({
        "id": invoice_id,
        "invoice_number": invoice_number,
        "retailer_id": retailer["id"],
        "retailer_name": retailer.get("company_name") or retailer.get("name"),
        "invoice_date": today_iso,
        "dispatch_ids": [dispatch_id],
        "items": invoice_items,
        "gross_value": total_mrp_value,
        "rejection_amount": 0,
        "total_mrp_value": total_mrp_value,
        "commission_percentage": commission_pct,
        "commission_amount": total_mrp_value * commission_pct / 100,
        "net_payable": net_payable,
        "credit_note_adjustments": [],
        "total_credit_adjusted": 0,
        "final_payable": net_payable,
        "paid_amount": 0,
        "status": "pending",
        "created_at": today_iso,
        "_test_marker": MARKER,
    })

    return {
        "retailer": retailer,
        "commission_pct": commission_pct,
        "dispatch_id": dispatch_id,
        "invoice_id": invoice_id,
        "invoice_number": invoice_number,
        "p1_id": p1_id,
        "p2_id": p2_id,
    }


async def _cleanup(db):
    await db.retailer_invoices.delete_many({"_test_marker": MARKER})
    await db.retailer_dispatches.delete_many({"_test_marker": MARKER})
    await db.retailer_indents.delete_many({"_test_marker": MARKER})


@pytest.fixture(scope="module", autouse=True)
def _cleanup_at_end(db):
    yield
    run(_cleanup(db))


# ---------------- tests ----------------

class TestDispatchSyncsOnRegeneration:
    """Regenerating an invoice must push new qty/mrp back to its dispatch."""

    def test_edited_item_syncs_qty_and_mrp_to_dispatch(self, db, admin_headers):
        data = run(_seed_dispatch_and_invoice(db))

        # Edit: Apple qty 10 -> 8, mrp 50 -> 55.  Banana unchanged.
        selected_items = [
            {
                "dispatch_id": data["dispatch_id"],
                "product_id": data["p1_id"], "product_name": "TestApple",
                "variant_name": "Kg",
                "net_qty": 8.0, "supplied_qty": 8.0, "rejected_qty": 0,
                "mrp": 55.0, "total_value": 8.0 * 55.0,
            },
            {
                "dispatch_id": data["dispatch_id"],
                "product_id": data["p2_id"], "product_name": "TestBanana",
                "variant_name": "Kg",
                "net_qty": 5.0, "supplied_qty": 5.0, "rejected_qty": 0,
                "mrp": 40.0, "total_value": 5.0 * 40.0,
            },
        ]

        r = requests.post(
            f"{BASE_URL}/api/retailer-invoices/{data['invoice_id']}/regenerate",
            headers=admin_headers, timeout=45,
            json={"selected_items": selected_items,
                  "remarks": "test: qty+mrp edit"},
        )
        assert r.status_code == 200, r.text

        d = run(db.retailer_dispatches.find_one({"id": data["dispatch_id"]}, {"_id": 0}))
        assert d is not None
        by_pid = {it["product_id"]: it for it in d.get("items", [])}
        apple = by_pid[data["p1_id"]]
        banana = by_pid[data["p2_id"]]

        assert apple["supplied_qty"] == 8.0
        assert apple["mrp"] == 55.0
        assert apple["total_value"] == round(8.0 * 55.0, 2)

        # Banana untouched
        assert banana["supplied_qty"] == 5.0
        assert banana["mrp"] == 40.0

        # Aggregate totals recomputed
        expected_total = round(8.0 * 55.0 + 5.0 * 40.0, 2)  # 640
        assert d["total_mrp_value"] == expected_total
        expected_net = round(expected_total * (1 - data["commission_pct"] / 100), 2)
        assert d["net_payable"] == expected_net

        # Audit stamp present
        assert d.get("invoice_synced_from_invoice_number") is not None

    def test_removed_item_zeros_out_dispatch_line(self, db, admin_headers):
        data = run(_seed_dispatch_and_invoice(db))

        # Regenerate with only Apple - Banana removed
        selected_items = [
            {
                "dispatch_id": data["dispatch_id"],
                "product_id": data["p1_id"], "product_name": "TestApple",
                "variant_name": "Kg",
                "net_qty": 10.0, "supplied_qty": 10.0, "rejected_qty": 0,
                "mrp": 50.0, "total_value": 500.0,
            }
        ]

        r = requests.post(
            f"{BASE_URL}/api/retailer-invoices/{data['invoice_id']}/regenerate",
            headers=admin_headers, timeout=45,
            json={"selected_items": selected_items, "remarks": "test: remove banana"},
        )
        assert r.status_code == 200, r.text

        d = run(db.retailer_dispatches.find_one({"id": data["dispatch_id"]}, {"_id": 0}))
        by_pid = {it["product_id"]: it for it in d.get("items", [])}
        banana = by_pid.get(data["p2_id"])
        assert banana is not None, "Banana line should still exist (audit)"
        assert banana["supplied_qty"] == 0
        assert banana["total_value"] == 0

        # Apple still 500, banana 0 => total 500
        assert d["total_mrp_value"] == 500.0

    def test_new_item_appended_to_primary_dispatch(self, db, admin_headers):
        data = run(_seed_dispatch_and_invoice(db))
        new_pid = f"test-p3-{uuid.uuid4().hex[:6]}"

        # Regenerate: keep Apple, keep Banana, ADD a brand-new item Mango
        selected_items = [
            {
                "dispatch_id": data["dispatch_id"],
                "product_id": data["p1_id"], "product_name": "TestApple",
                "variant_name": "Kg",
                "net_qty": 10.0, "supplied_qty": 10.0, "rejected_qty": 0,
                "mrp": 50.0, "total_value": 500.0,
            },
            {
                "dispatch_id": data["dispatch_id"],
                "product_id": data["p2_id"], "product_name": "TestBanana",
                "variant_name": "Kg",
                "net_qty": 5.0, "supplied_qty": 5.0, "rejected_qty": 0,
                "mrp": 40.0, "total_value": 200.0,
            },
            {
                "dispatch_id": data["dispatch_id"],
                "product_id": new_pid, "product_name": "TestMango",
                "variant_name": "Kg",
                "net_qty": 3.0, "supplied_qty": 3.0, "rejected_qty": 0,
                "mrp": 60.0, "total_value": 180.0,
            },
        ]

        r = requests.post(
            f"{BASE_URL}/api/retailer-invoices/{data['invoice_id']}/regenerate",
            headers=admin_headers, timeout=45,
            json={"selected_items": selected_items, "remarks": "test: add mango"},
        )
        assert r.status_code == 200, r.text

        d = run(db.retailer_dispatches.find_one({"id": data["dispatch_id"]}, {"_id": 0}))
        by_pid = {it["product_id"]: it for it in d.get("items", [])}
        assert new_pid in by_pid, "Newly-added invoice item should be appended to dispatch"
        mango = by_pid[new_pid]
        assert mango["supplied_qty"] == 3.0
        assert mango["mrp"] == 60.0
        assert mango["total_value"] == round(3.0 * 60.0, 2)
        assert mango.get("added_via_invoice_regeneration") is True

        expected_total = round(500.0 + 200.0 + 180.0, 2)  # 880
        assert d["total_mrp_value"] == expected_total
