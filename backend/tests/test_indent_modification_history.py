"""
User-reported bug (Nov 30, 2026): "Modification History" popup for an
indent only shows the first and the last step, not intermediate edits.

Repro:
  1. Admin auto-creates an indent for a retailer.
  2. Retailer edits it.
  3. Admin edits it again.

Expected: popup shows 3 timeline entries (Created + 2 Modified).
Observed before fix: popup showed 2 entries (Created + only the most
recent Modified).

Root cause: `PUT /retailer-indents/{id}` in backend/routes/retailer_portal.py
stamped `last_modified_*` but did NOT append to `revision_history`. This
test locks in the fix so we never regress.
"""
import asyncio
import os
import uuid
import pytest
import requests
from datetime import datetime, timezone, timedelta

from motor.motor_asyncio import AsyncIOMotorClient

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL") or "http://localhost:8001"
MONGO_URL = os.environ.get("MONGO_URL")
DB_NAME = os.environ.get("DB_NAME")


@pytest.fixture
def db():
    client = AsyncIOMotorClient(MONGO_URL)
    return client[DB_NAME]


def _login(identifier: str, password: str) -> str:
    r = requests.post(
        f"{BASE_URL}/api/auth/login",
        json={"identifier": identifier, "password": password},
        timeout=20,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    return body.get("access_token") or body.get("token")


@pytest.fixture
def admin_headers():
    tok = _login("admin@freshflow.com", "admin123")
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


@pytest.fixture
def retailer_headers():
    tok = _login("jameel@gmail.com", "retailer123")
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


async def _seed_auto_indent(db, retailer_id: str, retailer_name: str, indent_date: str):
    """Insert an auto-generated indent directly - mirrors what the admin
    cron writes."""
    doc = {
        "id": str(uuid.uuid4()),
        "retailer_id": retailer_id,
        "retailer_name": retailer_name,
        "indent_date": indent_date,
        "items": [
            {"product_id": "TEST-P1", "product_name": "TestProd1",
             "variant_id": "TEST-V1", "variant_name": "Kg", "quantity": 10.0},
            {"product_id": "TEST-P2", "product_name": "TestProd2",
             "variant_id": "TEST-V1", "variant_name": "Kg", "quantity": 20.0},
        ],
        "total_qty": 30.0,
        "status": "pending",
        "remarks": "auto",
        "is_auto_generated": True,
        "auto_indent_engine": "test_fixture",
        "created_by_role": "admin",
        "created_by_name": "Auto-generated",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.retailer_indents.insert_one(doc)
    return doc["id"]


def _get_indent(db, indent_id):
    async def _run():
        return await db.retailer_indents.find_one({"id": indent_id}, {"_id": 0})
    return asyncio.get_event_loop().run_until_complete(_run())


def test_three_step_history_captured(db, admin_headers, retailer_headers):
    """Admin auto-create → retailer edit → admin edit must yield THREE
    distinct timeline entries (created + 2 revisions)."""
    async def _setup_and_test():
        # Bagwan Fruit Shop / jameel@gmail.com retailer
        retailer = await db.users.find_one({"email": "jameel@gmail.com"}, {"_id": 0, "id": 1, "company_name": 1})
        rid = retailer["id"]

        # Use a far-future indent date so the test doesn't collide with real data.
        future = (datetime.now(timezone.utc) + timedelta(days=90)).date().isoformat()
        indent_id = await _seed_auto_indent(db, rid, retailer["company_name"] or "Bagwan Fruit Shop", future)

        try:
            # --- Step 2: retailer edit (PUT /retailer-indents/{id}) ---
            r1 = requests.put(
                f"{BASE_URL}/api/retailer-indents/{indent_id}",
                headers=retailer_headers,
                json={
                    "retailer_id": rid,
                    "indent_date": future,
                    "items": [
                        {"product_id": "TEST-P1", "product_name": "TestProd1",
                         "variant_id": "TEST-V1", "variant_name": "Kg", "quantity": 15.0},
                        {"product_id": "TEST-P2", "product_name": "TestProd2",
                         "variant_id": "TEST-V1", "variant_name": "Kg", "quantity": 20.0},
                    ],
                    "remarks": "retailer edit",
                },
                timeout=30,
            )
            assert r1.status_code == 200, r1.text

            # --- Step 3: admin edit ---
            r2 = requests.put(
                f"{BASE_URL}/api/retailer-indents/{indent_id}",
                headers=admin_headers,
                json={
                    "retailer_id": rid,
                    "indent_date": future,
                    "items": [
                        {"product_id": "TEST-P1", "product_name": "TestProd1",
                         "variant_id": "TEST-V1", "variant_name": "Kg", "quantity": 25.0},
                        {"product_id": "TEST-P2", "product_name": "TestProd2",
                         "variant_id": "TEST-V1", "variant_name": "Kg", "quantity": 30.0},
                        {"product_id": "TEST-P3", "product_name": "TestProd3",
                         "variant_id": "TEST-V1", "variant_name": "Kg", "quantity": 5.0},
                    ],
                    "remarks": "admin edit",
                },
                timeout=30,
            )
            assert r2.status_code == 200, r2.text

            # --- Verify revision_history has TWO entries ---
            doc = await db.retailer_indents.find_one({"id": indent_id}, {"_id": 0})
            rh = doc.get("revision_history") or []
            assert len(rh) == 2, f"Expected 2 revision entries, got {len(rh)}: {rh}"

            # Roles are in order: retailer first, admin second
            assert rh[0]["revised_by_role"] == "retailer"
            assert rh[1]["revised_by_role"] == "admin"

            # Quantity transitions line up
            assert rh[0]["previous_item_count"] == 2
            assert rh[0]["new_item_count"] == 2
            assert rh[0]["previous_total_qty"] == 30.0
            assert rh[0]["new_total_qty"] == 35.0

            assert rh[1]["previous_item_count"] == 2
            assert rh[1]["new_item_count"] == 3
            assert rh[1]["previous_total_qty"] == 35.0
            assert rh[1]["new_total_qty"] == 60.0

            # last_modified_* reflects the most recent editor
            assert doc.get("last_modified_by_role") == "admin"
            # created_* remains intact
            assert doc.get("is_auto_generated") is True
            assert doc.get("created_by_role") == "admin"
            assert doc.get("created_by_name") == "Auto-generated"
        finally:
            await db.retailer_indents.delete_one({"id": indent_id})
            await db.indent_revisions.delete_many({"indent_id": indent_id})

    asyncio.get_event_loop().run_until_complete(_setup_and_test())


def test_timeline_count_for_single_edit(db, admin_headers):
    """Sanity: only one edit → exactly 1 revision entry."""
    async def _run():
        retailer = await db.users.find_one({"email": "jameel@gmail.com"}, {"_id": 0, "id": 1, "company_name": 1})
        rid = retailer["id"]
        future = (datetime.now(timezone.utc) + timedelta(days=91)).date().isoformat()
        indent_id = await _seed_auto_indent(db, rid, retailer["company_name"] or "Bagwan Fruit Shop", future)
        try:
            r = requests.put(
                f"{BASE_URL}/api/retailer-indents/{indent_id}",
                headers=admin_headers,
                json={
                    "retailer_id": rid,
                    "indent_date": future,
                    "items": [
                        {"product_id": "TEST-P1", "product_name": "TestProd1",
                         "variant_id": "TEST-V1", "variant_name": "Kg", "quantity": 7.0},
                    ],
                    "remarks": "single edit",
                },
                timeout=30,
            )
            assert r.status_code == 200, r.text
            doc = await db.retailer_indents.find_one({"id": indent_id}, {"_id": 0})
            rh = doc.get("revision_history") or []
            assert len(rh) == 1
            assert rh[0]["revised_by_role"] == "admin"
        finally:
            await db.retailer_indents.delete_one({"id": indent_id})
            await db.indent_revisions.delete_many({"indent_id": indent_id})
    asyncio.get_event_loop().run_until_complete(_run())
