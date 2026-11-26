"""Feb 2026 — Stock Status tests.

Covers:
  1. POST /stock-status/close on a zero-dispatch day returns 400 with a
     warning payload; retrying with force_close=true succeeds.
  2. Opening fallback: resolve_opening_stock walks back past a missing
     day to the most recent earlier CLOSED record (not just yesterday).
  3. Closing day N updates day N+1's opening_qty and, if N+1 is already
     closed, recomputes its wastage.
  4. /stock-status/backfill-openings with dry_run=true returns the plan
     without writing; dry_run=false then applies it.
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


def _future_date(offset: int = 430) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=offset)).strftime("%Y-%m-%d")


async def _pick_product(mongo):
    return await mongo.products.find_one({}, {"_id": 0, "id": 1, "name": 1})


async def _cleanup_stock(mongo, product_id: str, dates: list[str]):
    """Narrowly scoped; aborts if any date is within 100 days of today."""
    today = datetime.now(timezone.utc).date()
    for d in dates:
        try:
            target = datetime.strptime(d, "%Y-%m-%d").date()
        except ValueError:
            continue
        if (target - today).days < 100:
            raise RuntimeError(f"Refusing to cleanup date={d}: too close to today.")
    await mongo.daily_stock_status.delete_many({"product_id": product_id, "date": {"$in": dates}})


def _seed_closed_record(mongo, product_id: str, product_name: str, date: str, opening_qty, closing_qty, dispatch_qty=0, purchase_qty=0, avg_price=50):
    return mongo.daily_stock_status.insert_one({
        "id": str(uuid.uuid4()),
        "product_id": product_id,
        "product_name": product_name,
        "date": date,
        "opening_qty": opening_qty,
        "purchase_qty": purchase_qty,
        "dispatch_qty": dispatch_qty,
        "closing_qty": closing_qty,
        "wastage_qty": max(0, opening_qty + purchase_qty - dispatch_qty - closing_qty),
        "wastage_value": 0,
        "wastage_percent": 0,
        "avg_price": avg_price,
        "status": "closed",
        "closed_at": datetime.now(timezone.utc).isoformat(),
    })


class TestZeroDispatchCloseFlow:
    @pytest.mark.asyncio
    async def test_zero_dispatch_returns_warning_then_force_close_succeeds(self, admin_headers, mongo):
        prod = await _pick_product(mongo)
        target_date = _future_date(431)
        await _cleanup_stock(mongo, prod["id"], [target_date])

        # Seed an OPEN record with purchase>0 so there's something to close,
        # but no dispatches on this date.
        await mongo.daily_stock_status.insert_one({
            "id": str(uuid.uuid4()),
            "product_id": prod["id"],
            "product_name": prod["name"],
            "date": target_date,
            "opening_qty": 0,
            "purchase_qty": 10,
            "dispatch_qty": 0,
            "closing_qty": None,
            "wastage_qty": 0, "wastage_value": 0, "wastage_percent": 0,
            "avg_price": 50,
            "status": "open",
        })

        payload = {"entries": [{"product_id": prod["id"], "closing_qty": 5}]}

        # Without force_close: 400 with zero_dispatches warning.
        r1 = requests.post(
            f"{BASE_URL}/api/stock-status/close?date={target_date}",
            headers=admin_headers, json=payload, timeout=30,
        )
        assert r1.status_code == 400, r1.text[:400]
        detail = r1.json().get("detail")
        assert isinstance(detail, dict)
        assert detail.get("warning") == "zero_dispatches"
        assert "force_close" in (detail.get("confirm_hint") or "").lower()

        # With force_close: proceeds.
        r2 = requests.post(
            f"{BASE_URL}/api/stock-status/close?date={target_date}",
            headers=admin_headers,
            json={**payload, "force_close": True},
            timeout=30,
        )
        assert r2.status_code == 200, r2.text[:400]
        assert r2.json().get("zero_dispatch_warning") is not None

        rec = await mongo.daily_stock_status.find_one(
            {"product_id": prod["id"], "date": target_date}, {"_id": 0},
        )
        assert rec and rec.get("status") == "closed"
        assert rec.get("closing_qty") == 5.0

        await _cleanup_stock(mongo, prod["id"], [target_date])


class TestOpeningFallback:
    @pytest.mark.asyncio
    async def test_opening_uses_most_recent_earlier_closed_not_only_yesterday(self, admin_headers, mongo):
        """Day D-3 is closed with closing=12. Day D-2 and D-1 don't exist
        (retailer skipped closing). Closing day D must see opening_qty=12
        after /close is called with force_close=true."""
        prod = await _pick_product(mongo)
        d0 = datetime.now(timezone.utc) + timedelta(days=440)
        d_minus_3 = (d0 - timedelta(days=3)).strftime("%Y-%m-%d")
        d_day = d0.strftime("%Y-%m-%d")
        await _cleanup_stock(mongo, prod["id"], [d_minus_3, d_day])

        await _seed_closed_record(mongo, prod["id"], prod["name"], d_minus_3,
                                  opening_qty=20, closing_qty=12, dispatch_qty=8, avg_price=55)

        # NOTE: we do NOT pre-seed a day-D record. /close will create it
        # via the "if not status" branch, which calls resolve_opening_stock
        # and should carry the D-3 closing (12) and avg_price (55) forward.

        r = requests.post(
            f"{BASE_URL}/api/stock-status/close?date={d_day}",
            headers=admin_headers,
            json={"entries": [{"product_id": prod["id"], "closing_qty": 7}], "force_close": True},
            timeout=30,
        )
        assert r.status_code == 200, r.text[:400]

        rec = await mongo.daily_stock_status.find_one(
            {"product_id": prod["id"], "date": d_day}, {"_id": 0},
        )
        assert rec is not None
        # opening_qty should come from the most-recent earlier CLOSED record
        # (d-3's closing=12), NOT from a non-existent yesterday (would give 0).
        assert rec.get("opening_qty") == 12.0, f"expected opening=12, got {rec.get('opening_qty')}"
        # opening_price should carry d-3's avg_price=55.
        assert rec.get("opening_price") == 55.0, f"expected opening_price=55, got {rec.get('opening_price')}"

        await _cleanup_stock(mongo, prod["id"], [d_minus_3, d_day])


class TestNextDayCascadeOnClose:
    @pytest.mark.asyncio
    async def test_closing_day_updates_next_day_opening_and_wastage(self, admin_headers, mongo):
        """Day D-1 is already closed with closing=10. We close day D-2
        with a different closing. Day D-1 (already closed) should have its
        opening_qty rewritten and its wastage recomputed."""
        prod = await _pick_product(mongo)
        d0 = datetime.now(timezone.utc) + timedelta(days=450)
        day_a = (d0 - timedelta(days=1)).strftime("%Y-%m-%d")
        day_b = d0.strftime("%Y-%m-%d")
        await _cleanup_stock(mongo, prod["id"], [day_a, day_b])

        # Seed day A (to-be-closed).
        await mongo.daily_stock_status.insert_one({
            "id": str(uuid.uuid4()),
            "product_id": prod["id"], "product_name": prod["name"], "date": day_a,
            "opening_qty": 30, "purchase_qty": 10, "dispatch_qty": 20,
            "closing_qty": None, "wastage_qty": 0, "wastage_value": 0, "wastage_percent": 0,
            "avg_price": 40, "status": "open",
        })
        # Seed day B (already closed, opening_qty currently stale = 0).
        await _seed_closed_record(mongo, prod["id"], prod["name"], day_b,
                                  opening_qty=0, closing_qty=4, purchase_qty=12, dispatch_qty=8,
                                  avg_price=40)

        # Close day A; expect day B's opening to be rewritten to day A's
        # closing_qty, and day B's wastage recomputed.
        r = requests.post(
            f"{BASE_URL}/api/stock-status/close?date={day_a}",
            headers=admin_headers,
            json={"entries": [{"product_id": prod["id"], "closing_qty": 18}], "force_close": True},
            timeout=30,
        )
        assert r.status_code == 200, r.text[:400]

        day_b_rec = await mongo.daily_stock_status.find_one(
            {"product_id": prod["id"], "date": day_b}, {"_id": 0},
        )
        # Day A closed at 18 -> Day B opening should become 18.
        assert day_b_rec.get("opening_qty") == 18.0
        # Day B wastage = max(0, 18 + 12 - 8 - 4) = 18.
        assert day_b_rec.get("wastage_qty") == 18.0
        assert day_b_rec.get("wastage_value") == round(18 * 40, 2)

        await _cleanup_stock(mongo, prod["id"], [day_a, day_b])


class TestBackfillEndpoint:
    @pytest.mark.asyncio
    async def test_dry_run_returns_plan_without_writing(self, admin_headers, mongo):
        prod = await _pick_product(mongo)
        d0 = datetime.now(timezone.utc) + timedelta(days=460)
        day_a = (d0 - timedelta(days=1)).strftime("%Y-%m-%d")
        day_b = d0.strftime("%Y-%m-%d")
        await _cleanup_stock(mongo, prod["id"], [day_a, day_b])

        # Day A: closed with closing_qty=25.
        await _seed_closed_record(mongo, prod["id"], prod["name"], day_a,
                                  opening_qty=30, closing_qty=25, dispatch_qty=5, avg_price=50)
        # Day B: open with stale opening_qty=0 (should be 25 after backfill).
        await mongo.daily_stock_status.insert_one({
            "id": str(uuid.uuid4()),
            "product_id": prod["id"], "product_name": prod["name"], "date": day_b,
            "opening_qty": 0, "purchase_qty": 0, "dispatch_qty": 0,
            "closing_qty": None, "wastage_qty": 0, "wastage_value": 0, "wastage_percent": 0,
            "avg_price": 50, "status": "open",
        })

        # Dry run first.
        r = requests.post(
            f"{BASE_URL}/api/stock-status/backfill-openings",
            headers=admin_headers,
            params={"start_date": day_b, "end_date": day_b, "dry_run": True},
            timeout=30,
        )
        assert r.status_code == 200, r.text[:400]
        body = r.json()
        assert body.get("dry_run") is True
        assert body.get("writes_applied") == 0
        plan = body.get("plan") or []
        assert any(
            p.get("product_id") == prod["id"]
            and p.get("date") == day_b
            and p.get("new_opening_qty") == 25.0
            for p in plan
        ), f"plan should contain the correction; got {plan}"

        # Ensure nothing was written.
        day_b_rec = await mongo.daily_stock_status.find_one(
            {"product_id": prod["id"], "date": day_b}, {"_id": 0},
        )
        assert day_b_rec.get("opening_qty") == 0

        # Live run.
        r2 = requests.post(
            f"{BASE_URL}/api/stock-status/backfill-openings",
            headers=admin_headers,
            params={"start_date": day_b, "end_date": day_b, "dry_run": False},
            timeout=30,
        )
        assert r2.status_code == 200
        assert r2.json().get("writes_applied", 0) >= 1

        day_b_rec = await mongo.daily_stock_status.find_one(
            {"product_id": prod["id"], "date": day_b}, {"_id": 0},
        )
        assert day_b_rec.get("opening_qty") == 25.0

        await _cleanup_stock(mongo, prod["id"], [day_a, day_b])
