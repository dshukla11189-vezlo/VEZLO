"""
Regression test: /api/labours/{id}/salary-revision with a backdated
effective_from must:
1. Retroactively update existing history entries so payroll for that period
   picks up the new rate on next load.
2. Split any entry that spans the effective_from date.
3. Merge adjacent entries with identical rates so history stays tidy.
4. Update the labourer's default_* rates to reflect the latest open-ended
   entry.
"""
import os
import uuid
import pytest
import httpx
from datetime import datetime, timezone
from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv
from pathlib import Path

load_dotenv("/app/backend/.env")

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]

API_URL = None
for line in Path("/app/frontend/.env").read_text().splitlines():
    if line.startswith("REACT_APP_BACKEND_URL"):
        API_URL = line.split("=", 1)[1].strip().strip('"')
        break

ADMIN_EMAIL = "admin@freshflow.com"
ADMIN_PASSWORD = "admin123"


async def _login(client: httpx.AsyncClient) -> str:
    r = await client.post(
        f"{API_URL}/api/auth/login",
        json={"identifier": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
    )
    r.raise_for_status()
    return r.json()["token"]


@pytest.mark.asyncio
async def test_salary_revision_backdate_merges_and_rewrites_history():
    mongo = AsyncIOMotorClient(MONGO_URL)
    db = mongo[DB_NAME]

    # Seed a labourer with the exact history that surfaced the bug:
    # [0] ot=36.67 from 2026-08-19 to 2026-09-15
    # [1] ot=50    from 2026-09-16 to None
    lab_id = str(uuid.uuid4())
    await db.labours.insert_one({
        "id": lab_id,
        "name": f"__test_lab_{uuid.uuid4().hex[:6]}",
        "phone": "9000000000",
        "is_active": True,
        "default_daily_rate": 330.0,
        "default_overtime_rate": 50.0,
        "monthly_salary": 9900.0,
        "salary_history": [
            {"daily_rate": 330.0, "overtime_rate": 36.67, "monthly_salary": 9900.0,
             "effective_from": "2026-08-19", "effective_to": "2026-09-15",
             "changed_at": datetime.now(timezone.utc).isoformat()},
            {"daily_rate": 330.0, "overtime_rate": 50.0, "monthly_salary": 9900.0,
             "effective_from": "2026-09-16", "effective_to": None,
             "changed_at": datetime.now(timezone.utc).isoformat()},
        ],
    })

    try:
        async with httpx.AsyncClient(timeout=15.0, verify=False) as c:
            token = await _login(c)
            headers = {"Authorization": f"Bearer {token}"}

            # Backdate correction: OT should have been 50 from 2026-08-01
            r = await c.post(
                f"{API_URL}/api/labours/{lab_id}/salary-revision",
                headers=headers,
                json={
                    "daily_rate": 330.0,
                    "overtime_rate": 50.0,
                    "monthly_salary": 9900.0,
                    "effective_from": "2026-08-01",
                },
            )
            assert r.status_code == 200, r.text
            body = r.json()
            hist = (body.get("labourer") or {}).get("salary_history", [])
            # All entries had identical daily/monthly and the correction unifies OT ->
            # merge collapses everything into a single open-ended entry from 2026-08-01
            assert len(hist) == 1, f"Expected merged history to have 1 entry, got {hist}"
            e = hist[0]
            assert e["daily_rate"] == 330.0
            assert e["overtime_rate"] == 50.0
            assert e["monthly_salary"] == 9900.0
            assert e["effective_from"] == "2026-08-01"
            assert e["effective_to"] is None

            # Now verify a rate lookup for August 2026 returns the corrected OT.
            # We call the payroll detail endpoint since it internally uses
            # get_rate_for_date.
            det = await c.get(
                f"{API_URL}/api/labour-costs/detail/{lab_id}",
                params={"from_date": "2026-08-01", "to_date": "2026-08-31"},
                headers=headers,
            )
            assert det.status_code == 200, det.text
            daily_records = det.json().get("daily_records", [])
            # Every record in August must now report overtime_rate = 50
            offenders = [d for d in daily_records if float(d.get("overtime_rate") or 0) != 50.0]
            assert not offenders, (
                f"After backdating, all August records must use OT rate 50. "
                f"Bad rows: {offenders[:3]}"
            )

    finally:
        await db.labours.delete_one({"id": lab_id})
        mongo.close()


@pytest.mark.asyncio
async def test_salary_revision_backdate_splits_spanning_entry():
    """Ensure a spanning entry gets split cleanly when the backdate falls in
    the middle of an existing period."""
    mongo = AsyncIOMotorClient(MONGO_URL)
    db = mongo[DB_NAME]

    lab_id = str(uuid.uuid4())
    await db.labours.insert_one({
        "id": lab_id,
        "name": f"__test_lab_{uuid.uuid4().hex[:6]}",
        "phone": "9000000000",
        "is_active": True,
        "default_daily_rate": 300.0,
        "default_overtime_rate": 40.0,
        "monthly_salary": 9000.0,
        "salary_history": [
            {"daily_rate": 300.0, "overtime_rate": 40.0, "monthly_salary": 9000.0,
             "effective_from": "2026-07-01", "effective_to": None,
             "changed_at": datetime.now(timezone.utc).isoformat()},
        ],
    })

    try:
        async with httpx.AsyncClient(timeout=15.0, verify=False) as c:
            token = await _login(c)
            headers = {"Authorization": f"Bearer {token}"}

            # Backdate correction: from 2026-08-15 OT becomes 55 (splits July-onwards)
            r = await c.post(
                f"{API_URL}/api/labours/{lab_id}/salary-revision",
                headers=headers,
                json={
                    "daily_rate": 300.0,
                    "overtime_rate": 55.0,
                    "monthly_salary": 9000.0,
                    "effective_from": "2026-08-15",
                },
            )
            assert r.status_code == 200, r.text
            hist = (r.json().get("labourer") or {}).get("salary_history", [])
            # Should split into two entries: 07-01..08-14 old, 08-15..None new
            assert len(hist) == 2, f"Expected 2 entries after split, got {hist}"
            hist_sorted = sorted(hist, key=lambda x: x["effective_from"])
            pre, post = hist_sorted[0], hist_sorted[1]
            assert pre["effective_from"] == "2026-07-01"
            assert pre["effective_to"] == "2026-08-14"
            assert pre["overtime_rate"] == 40.0
            assert post["effective_from"] == "2026-08-15"
            assert post["effective_to"] is None
            assert post["overtime_rate"] == 55.0
    finally:
        await db.labours.delete_one({"id": lab_id})
        mongo.close()
