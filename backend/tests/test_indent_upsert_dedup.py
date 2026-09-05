"""
Tests for indent de-duplication (upsert) logic across:
  * POST /api/retailer-indents           (retailer + admin roles)
  * POST /api/field-team/retailer/{rid}/indent  (field_team role)

Scenarios covered per endpoint:
  1) No existing indent for (retailer, date) -> INSERT (wasUpdate=false)
  2) Existing PENDING indent                 -> UPSERT (wasUpdate=true) + revision_history entry
  3) Existing LOCKED indent (dispatched)     -> HTTP 409 with 'Order already dispatched'

Regression:
  * New date after upsert still creates fresh doc (wasUpdate=false).
  * `created_by_retailer` flag preserved when admin upserts a retailer-created pending indent.
"""

import os
import asyncio
import pytest
import requests
import uuid
from datetime import datetime, timedelta
from motor.motor_asyncio import AsyncIOMotorClient

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://produce-hub-122.preview.emergentagent.com").rstrip("/")
MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.environ.get("DB_NAME", "test_database")

# Test dates far outside the demo range
TEST_DATE_A = "2027-01-15"       # main date for pending-upsert tests
TEST_DATE_B = "2027-01-16"       # regression: new date
TEST_DATE_LOCKED = "2027-01-17"  # for 409 locked-status test

ADMIN = {"email": "admin@freshflow.com", "password": "admin123"}
RETAILER = {"email": "tamannamart08@gmail.com", "password": "retailer123"}
FIELD_TEAM = {"email": "ayaz.shaikh2025@gmail.com", "password": "fieldteam123"}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _login(creds):
    payload = {"identifier": creds["email"], "password": creds["password"]}
    r = requests.post(f"{BASE_URL}/api/auth/login", json=payload, timeout=30)
    assert r.status_code == 200, f"Login failed for {creds['email']}: {r.status_code} {r.text}"
    body = r.json()
    return body.get("token") or body.get("access_token"), body


def _headers(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


async def _mongo():
    client = AsyncIOMotorClient(MONGO_URL)
    return client, client[DB_NAME]


async def _cleanup(retailer_id, dates):
    client, db = await _mongo()
    try:
        await db.retailer_indents.delete_many({
            "retailer_id": retailer_id,
            "indent_date": {"$in": dates},
        })
    finally:
        client.close()


async def _find_one(retailer_id, indent_date):
    client, db = await _mongo()
    try:
        return await db.retailer_indents.find_one(
            {"retailer_id": retailer_id, "indent_date": indent_date},
            {"_id": 0},
        )
    finally:
        client.close()


async def _count(retailer_id, indent_date):
    client, db = await _mongo()
    try:
        return await db.retailer_indents.count_documents(
            {"retailer_id": retailer_id, "indent_date": indent_date}
        )
    finally:
        client.close()


async def _seed_locked_indent(retailer_id, retailer_name, indent_date, status="dispatched"):
    client, db = await _mongo()
    try:
        doc = {
            "id": str(uuid.uuid4()),
            "retailer_id": retailer_id,
            "retailer_name": retailer_name,
            "indent_date": indent_date,
            "items": [],
            "status": status,
            "remarks": "seeded for 409 test",
            "created_by": "test",
            "created_by_role": "test",
            "created_at": datetime.utcnow().isoformat(),
        }
        await db.retailer_indents.insert_one(doc)
        return doc["id"]
    finally:
        client.close()


# Fetch retailer profile (Tamanna Mart) via admin
def _get_retailer_id(admin_tok, email):
    r = requests.get(f"{BASE_URL}/api/users", headers=_headers(admin_tok), timeout=30)
    assert r.status_code == 200, f"listing users failed: {r.status_code} {r.text}"
    for u in r.json():
        if (u.get("email") or "").lower() == email.lower():
            return u["id"], u.get("company_name") or u.get("name") or "Retailer"
    raise AssertionError(f"retailer {email} not found in /api/users")


def _sample_items(qty=5):
    """Fetch a couple of real products to use in the indent."""
    # Use admin token to fetch products for consistency
    tok, _ = _login(ADMIN)
    r = requests.get(f"{BASE_URL}/api/products", headers=_headers(tok), timeout=30)
    assert r.status_code == 200, r.text
    prods = r.json()
    assert len(prods) >= 2, "Need at least 2 products in DB for tests"
    picks = prods[:2]
    items = []
    for p in picks:
        items.append({
            "product_id": p["id"],
            "product_name": p.get("name") or "Prod",
            "quantity": qty,
            "unit": p.get("unit") or "kg",
            "variant_name": "Kg",
            "variant_id": "",
        })
    return items


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def admin_tok():
    tok, _ = _login(ADMIN)
    return tok


@pytest.fixture(scope="module")
def retailer_tok():
    tok, _ = _login(RETAILER)
    return tok


@pytest.fixture(scope="module")
def field_tok():
    tok, _ = _login(FIELD_TEAM)
    return tok


@pytest.fixture(scope="module")
def retailer_info(admin_tok):
    rid, rname = _get_retailer_id(admin_tok, RETAILER["email"])
    return {"id": rid, "name": rname}


@pytest.fixture(scope="module")
def sample_items():
    return _sample_items(qty=5)


@pytest.fixture(autouse=True)
def _clean_db(retailer_info):
    # Cleanup before AND after every test to avoid pollution
    asyncio.get_event_loop().run_until_complete(
        _cleanup(retailer_info["id"], [TEST_DATE_A, TEST_DATE_B, TEST_DATE_LOCKED])
    )
    yield
    asyncio.get_event_loop().run_until_complete(
        _cleanup(retailer_info["id"], [TEST_DATE_A, TEST_DATE_B, TEST_DATE_LOCKED])
    )


# ---------------------------------------------------------------------------
# POST /api/retailer-indents  (admin role)
# ---------------------------------------------------------------------------
class TestRetailerIndentsAdmin:
    def test_1_admin_create_fresh_returns_wasUpdate_false(self, admin_tok, retailer_info, sample_items):
        payload = {
            "retailer_id": retailer_info["id"],
            "indent_date": TEST_DATE_A,
            "items": sample_items,
            "remarks": "fresh insert admin",
        }
        r = requests.post(f"{BASE_URL}/api/retailer-indents", headers=_headers(admin_tok), json=payload, timeout=30)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["wasUpdate"] is False
        assert "id" in body

        count = asyncio.get_event_loop().run_until_complete(_count(retailer_info["id"], TEST_DATE_A))
        assert count == 1

    def test_2_admin_second_call_upserts_pending(self, admin_tok, retailer_info, sample_items):
        # first create
        r1 = requests.post(f"{BASE_URL}/api/retailer-indents", headers=_headers(admin_tok), json={
            "retailer_id": retailer_info["id"], "indent_date": TEST_DATE_A,
            "items": sample_items, "remarks": "first",
        }, timeout=30)
        assert r1.status_code == 200
        first_id = r1.json()["id"]

        # second call same date, different qty
        items2 = [dict(it, quantity=10) for it in sample_items]
        r2 = requests.post(f"{BASE_URL}/api/retailer-indents", headers=_headers(admin_tok), json={
            "retailer_id": retailer_info["id"], "indent_date": TEST_DATE_A,
            "items": items2, "remarks": "second",
        }, timeout=30)
        assert r2.status_code == 200, r2.text
        b2 = r2.json()
        assert b2["wasUpdate"] is True
        assert b2["id"] == first_id
        assert b2.get("previous_status") == "pending"

        # Verify only ONE doc exists and revision_history has 1 entry
        doc = asyncio.get_event_loop().run_until_complete(_find_one(retailer_info["id"], TEST_DATE_A))
        assert doc is not None
        assert len(doc.get("revision_history") or []) == 1
        assert doc["revision_history"][0]["reason"] == "upsert_from_create_endpoint"
        assert doc["items"][0]["quantity"] == 10

        cnt = asyncio.get_event_loop().run_until_complete(_count(retailer_info["id"], TEST_DATE_A))
        assert cnt == 1

    def test_3_admin_409_on_locked_status(self, admin_tok, retailer_info, sample_items):
        # Seed dispatched indent
        asyncio.get_event_loop().run_until_complete(
            _seed_locked_indent(retailer_info["id"], retailer_info["name"], TEST_DATE_LOCKED, status="dispatched")
        )
        r = requests.post(f"{BASE_URL}/api/retailer-indents", headers=_headers(admin_tok), json={
            "retailer_id": retailer_info["id"], "indent_date": TEST_DATE_LOCKED,
            "items": sample_items,
        }, timeout=30)
        assert r.status_code == 409, f"expected 409, got {r.status_code} {r.text}"
        detail = r.json().get("detail", "")
        assert "Order already dispatched" in detail

    def test_4_admin_preserves_created_by_retailer_flag(self, retailer_tok, admin_tok, retailer_info, sample_items):
        # Retailer creates the indent -> created_by_retailer should be True
        r1 = requests.post(f"{BASE_URL}/api/retailer-indents", headers=_headers(retailer_tok), json={
            "indent_date": TEST_DATE_A, "items": sample_items,
        }, timeout=30)
        assert r1.status_code == 200, r1.text
        doc1 = asyncio.get_event_loop().run_until_complete(_find_one(retailer_info["id"], TEST_DATE_A))
        assert doc1.get("created_by_retailer") is True

        # Admin upserts
        r2 = requests.post(f"{BASE_URL}/api/retailer-indents", headers=_headers(admin_tok), json={
            "retailer_id": retailer_info["id"], "indent_date": TEST_DATE_A,
            "items": [dict(it, quantity=7) for it in sample_items],
        }, timeout=30)
        assert r2.status_code == 200
        assert r2.json()["wasUpdate"] is True

        doc2 = asyncio.get_event_loop().run_until_complete(_find_one(retailer_info["id"], TEST_DATE_A))
        assert doc2.get("created_by_retailer") is True, "created_by_retailer flag should be preserved after admin upsert"


# ---------------------------------------------------------------------------
# POST /api/retailer-indents  (retailer role)
# ---------------------------------------------------------------------------
class TestRetailerIndentsRetailerRole:
    def test_retailer_fresh_and_upsert(self, retailer_tok, retailer_info, sample_items):
        # fresh
        r1 = requests.post(f"{BASE_URL}/api/retailer-indents", headers=_headers(retailer_tok), json={
            "indent_date": TEST_DATE_A, "items": sample_items,
        }, timeout=30)
        assert r1.status_code == 200, r1.text
        assert r1.json()["wasUpdate"] is False

        # upsert same date
        items2 = [dict(it, quantity=9) for it in sample_items]
        r2 = requests.post(f"{BASE_URL}/api/retailer-indents", headers=_headers(retailer_tok), json={
            "indent_date": TEST_DATE_A, "items": items2,
        }, timeout=30)
        assert r2.status_code == 200
        assert r2.json()["wasUpdate"] is True
        assert r2.json()["id"] == r1.json()["id"]

        cnt = asyncio.get_event_loop().run_until_complete(_count(retailer_info["id"], TEST_DATE_A))
        assert cnt == 1

    def test_retailer_regression_new_date_creates_new(self, retailer_tok, retailer_info, sample_items):
        # Seed date A pending
        r1 = requests.post(f"{BASE_URL}/api/retailer-indents", headers=_headers(retailer_tok), json={
            "indent_date": TEST_DATE_A, "items": sample_items,
        }, timeout=30)
        assert r1.status_code == 200

        # New date B - must be fresh insert, NOT upsert of date A
        r2 = requests.post(f"{BASE_URL}/api/retailer-indents", headers=_headers(retailer_tok), json={
            "indent_date": TEST_DATE_B, "items": sample_items,
        }, timeout=30)
        assert r2.status_code == 200
        assert r2.json()["wasUpdate"] is False
        assert r2.json()["id"] != r1.json()["id"]

        cntA = asyncio.get_event_loop().run_until_complete(_count(retailer_info["id"], TEST_DATE_A))
        cntB = asyncio.get_event_loop().run_until_complete(_count(retailer_info["id"], TEST_DATE_B))
        assert cntA == 1 and cntB == 1


# ---------------------------------------------------------------------------
# POST /api/field-team/retailer/{retailer_id}/indent
# ---------------------------------------------------------------------------
class TestFieldTeamIndent:
    def test_ft_fresh_pending_upsert_locked(self, field_tok, retailer_info, sample_items):
        url = f"{BASE_URL}/api/field-team/retailer/{retailer_info['id']}/indent"

        # 1) fresh insert
        r1 = requests.post(url, headers=_headers(field_tok), json={
            "retailer_id": retailer_info["id"], "indent_date": TEST_DATE_A, "items": sample_items,
        }, timeout=30)
        assert r1.status_code == 200, r1.text
        b1 = r1.json()
        assert b1["wasUpdate"] is False

        # 2) pending upsert
        items2 = [dict(it, quantity=12) for it in sample_items]
        r2 = requests.post(url, headers=_headers(field_tok), json={
            "retailer_id": retailer_info["id"], "indent_date": TEST_DATE_A, "items": items2,
        }, timeout=30)
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["wasUpdate"] is True
        assert b2["id"] == b1["id"]

        doc = asyncio.get_event_loop().run_until_complete(_find_one(retailer_info["id"], TEST_DATE_A))
        assert len(doc.get("revision_history") or []) == 1
        assert doc["revision_history"][0]["reason"] == "upsert_from_field_team_endpoint"

        cnt = asyncio.get_event_loop().run_until_complete(_count(retailer_info["id"], TEST_DATE_A))
        assert cnt == 1

        # 3) locked -> 409
        asyncio.get_event_loop().run_until_complete(
            _seed_locked_indent(retailer_info["id"], retailer_info["name"], TEST_DATE_LOCKED, status="dispatched")
        )
        r3 = requests.post(url, headers=_headers(field_tok), json={
            "retailer_id": retailer_info["id"], "indent_date": TEST_DATE_LOCKED, "items": sample_items,
        }, timeout=30)
        assert r3.status_code == 409, r3.text
        assert "Order already dispatched" in r3.json().get("detail", "")
