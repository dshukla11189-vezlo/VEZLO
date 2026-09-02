"""
Test the new `recorded_date` parameter for GET /api/retailer-rejections
which filters by `created_at` (when rejection was RECORDED) instead of
`rejection_date` (invoice/dispatch date).

Also verifies DELETE endpoint uses created_at (not rejection_date) for
the "field_team can only delete today's rejections" rule.
"""
import os
import pytest
import requests
from datetime import datetime, timedelta
import pytz

BASE_URL = ""
try:
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL"):
                BASE_URL = line.split("=", 1)[1].strip().rstrip("/")
                break
except Exception:
    pass
if not BASE_URL:
    BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")

FIELD_TEAM_EMAIL = "patoledev4@gmail.com"
FIELD_TEAM_PWD = "fieldteam123"
ADMIN_EMAIL = "admin@freshflow.com"
ADMIN_PWD = "admin123"

IST = pytz.timezone("Asia/Kolkata")


def _login(email, pwd):
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"identifier": email, "password": pwd}, timeout=30)
    assert r.status_code == 200, f"Login failed: {r.status_code} {r.text}"
    d = r.json()
    return d.get("token") or d.get("access_token"), d.get("user", d)


def _h(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def admin_token():
    tok, _ = _login(ADMIN_EMAIL, ADMIN_PWD)
    return tok


@pytest.fixture(scope="module")
def field_team_token():
    tok, _ = _login(FIELD_TEAM_EMAIL, FIELD_TEAM_PWD)
    return tok


@pytest.fixture(scope="module")
def today_ist():
    return datetime.now(IST).strftime("%Y-%m-%d")


# ------------- API contract -------------

def test_recorded_date_param_accepted(field_team_token, today_ist):
    """API should accept `recorded_date` and return 200."""
    r = requests.get(
        f"{BASE_URL}/api/retailer-rejections",
        params={"recorded_date": today_ist},
        headers=_h(field_team_token), timeout=60,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert isinstance(data, list)


def test_recorded_date_filters_by_created_at(admin_token, today_ist):
    """Every rejection returned when filtering by recorded_date=today should
    have created_at whose date == today (in ISO string terms)."""
    r = requests.get(
        f"{BASE_URL}/api/retailer-rejections",
        params={"recorded_date": today_ist},
        headers=_h(admin_token), timeout=60,
    )
    assert r.status_code == 200, r.text
    for rej in r.json():
        created_at = (rej.get("created_at") or "")
        assert created_at.startswith(today_ist), \
            f"Rejection {rej.get('id')} has created_at {created_at} not in {today_ist}"


def test_recorded_date_vs_rejection_date_are_different_filters(admin_token, today_ist):
    """recorded_date must be independent of rejection_date."""
    # yesterday
    yesterday = (datetime.now(IST) - timedelta(days=1)).strftime("%Y-%m-%d")

    # Pull the full universe
    full = requests.get(
        f"{BASE_URL}/api/retailer-rejections",
        headers=_h(admin_token), timeout=90,
    ).json()

    by_recorded_today = requests.get(
        f"{BASE_URL}/api/retailer-rejections",
        params={"recorded_date": today_ist},
        headers=_h(admin_token), timeout=90,
    ).json()

    # Every item in by_recorded_today must have created_at = today_ist regardless of rejection_date value
    for rej in by_recorded_today:
        assert (rej.get("created_at") or "").startswith(today_ist)

    # Also sanity: not filtering by rejection_date - items may have rejection_date in the past
    if by_recorded_today:
        has_past_rejection_date = any(
            (rej.get("rejection_date") or "")[:10] < today_ist
            for rej in by_recorded_today
        )
        # This is the whole point of the fix: rejection recorded today may have older rejection_date
        # We don't assert True (test env may not have such data), but log:
        print(f"recorded_today count={len(by_recorded_today)}, has_past_rejection_date={has_past_rejection_date}")

    assert isinstance(full, list)


# ------------- End-to-end recorded_date + delete uses created_at -------------

def test_create_rejection_with_past_rejection_date_shows_up_by_recorded_date(admin_token, field_team_token, today_ist):
    """
    Reproduce user scenario by DIRECTLY inserting a rejection into MongoDB
    with rejection_date in the past and created_at = today.
    - GET ?recorded_date=today should include it
    - GET ?start_date=today&end_date=today (rejection_date) should NOT
    - DELETE by field_team should succeed (uses created_at == today)
    """
    from pymongo import MongoClient
    import uuid as _uuid
    from datetime import datetime as _dt

    mongo_url = "mongodb://localhost:27017"
    db_name = "test_database"
    try:
        with open("/app/backend/.env") as f:
            for line in f:
                if line.startswith("MONGO_URL="):
                    mongo_url = line.split("=", 1)[1].strip().strip('"')
                if line.startswith("DB_NAME="):
                    db_name = line.split("=", 1)[1].strip().strip('"')
    except Exception:
        pass

    client = MongoClient(mongo_url)
    coll = client[db_name].retailer_rejections

    # Pick a retailer
    users = requests.get(f"{BASE_URL}/api/users", headers=_h(admin_token), timeout=30).json()
    retailers = [u for u in users if u.get("role") == "retailer"]
    if not retailers:
        pytest.skip("No retailers")
    retailer = retailers[0]

    past_date = (datetime.now(IST) - timedelta(days=3)).strftime("%Y-%m-%d")
    now_ist_iso = datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S")

    rejection_id = "TEST_REC_" + str(_uuid.uuid4())
    doc = {
        "id": rejection_id,
        "retailer_id": retailer["id"],
        "retailer_name": retailer.get("company_name") or retailer.get("name") or "TEST",
        "rejection_date": past_date + "T00:00:00",  # past invoice date
        "product_id": "TEST_PROD_RECDATE",
        "product_name": "TEST_RECORDED_DATE_PRODUCT",
        "quantity": 1,
        "reason": "test",
        "mrp": 100,
        "rejection_value": 100,
        "recorded_by": "test",
        "created_at": now_ist_iso,  # created TODAY (IST)
    }
    coll.insert_one(doc)

    try:
        # A: appears when filtering by recorded_date=today
        by_recorded = requests.get(
            f"{BASE_URL}/api/retailer-rejections",
            params={"retailer_id": retailer["id"], "recorded_date": today_ist},
            headers=_h(field_team_token), timeout=60,
        ).json()
        ids_recorded = [r.get("id") for r in by_recorded]
        assert rejection_id in ids_recorded, \
            f"Rejection with past rejection_date but created_at=today MUST appear in recorded_date filter. Got ids: {ids_recorded[:5]}..."

        # B: does NOT appear when filtering by rejection_date=today (old buggy behavior)
        by_rej_date = requests.get(
            f"{BASE_URL}/api/retailer-rejections",
            params={"retailer_id": retailer["id"],
                    "start_date": today_ist, "end_date": today_ist},
            headers=_h(field_team_token), timeout=60,
        ).json()
        assert rejection_id not in [r.get("id") for r in by_rej_date], \
            "Rejection with past rejection_date must NOT match a start_date=end_date=today filter (rejection_date filter)."

        # C: DELETE by field_team should succeed (created_at is today)
        r_del = requests.delete(
            f"{BASE_URL}/api/retailer-rejections/{rejection_id}",
            headers=_h(field_team_token), timeout=30,
        )
        assert r_del.status_code != 403, \
            f"field_team must be allowed to delete a rejection RECORDED today (regardless of rejection_date). Got: {r_del.text}"
        assert r_del.status_code == 200, \
            f"Expected 200 delete, got {r_del.status_code}: {r_del.text}"

        # Verify actually removed
        assert coll.find_one({"id": rejection_id}) is None
    finally:
        coll.delete_one({"id": rejection_id})
        client.close()
