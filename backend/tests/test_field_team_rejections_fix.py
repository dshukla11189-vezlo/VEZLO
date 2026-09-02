"""
Test the bug fix for Field Team Dashboard 'Today's Rejections' modal.
- GET /api/retailer-rejections should accept retailer_id, start_date, end_date
- DELETE /api/retailer-rejections/{id} should allow field_team role
"""
import os
import pytest
import requests
from datetime import datetime
import pytz

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/") or "http://localhost:8001"
# Use public URL from frontend/.env
try:
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL"):
                BASE_URL = line.split("=", 1)[1].strip().rstrip("/")
except Exception:
    pass

FIELD_TEAM_EMAIL = "patoledev4@gmail.com"
FIELD_TEAM_PWD = "fieldteam123"
ADMIN_EMAIL = "admin@freshflow.com"
ADMIN_PWD = "admin123"


def _login(email, password):
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"identifier": email, "password": password}, timeout=30)
    assert r.status_code == 200, f"Login failed for {email}: {r.status_code} {r.text}"
    data = r.json()
    return data.get("token") or data.get("access_token"), data


@pytest.fixture(scope="module")
def field_team_token():
    tok, _ = _login(FIELD_TEAM_EMAIL, FIELD_TEAM_PWD)
    return tok


@pytest.fixture(scope="module")
def admin_token():
    tok, _ = _login(ADMIN_EMAIL, ADMIN_PWD)
    return tok


@pytest.fixture(scope="module")
def field_team_user():
    _, data = _login(FIELD_TEAM_EMAIL, FIELD_TEAM_PWD)
    return data.get("user", data)


def _headers(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


# ---------------- GET /api/retailer-rejections ----------------

def test_get_rejections_no_params(field_team_token):
    r = requests.get(f"{BASE_URL}/api/retailer-rejections", headers=_headers(field_team_token), timeout=60)
    assert r.status_code == 200, r.text
    assert isinstance(r.json(), list)


def test_get_rejections_with_retailer_and_date_range(field_team_token, field_team_user):
    # Pick any retailer_id from field team assigned retailers (get from /api/users or field team detail)
    # Use admin fetch of users to find a retailer id
    r_admin_tok, _ = _login(ADMIN_EMAIL, ADMIN_PWD)
    users = requests.get(f"{BASE_URL}/api/users", headers=_headers(r_admin_tok), timeout=30).json()
    retailers = [u for u in users if u.get("role") == "retailer"]
    assert retailers, "No retailer in system"
    retailer_id = retailers[0]["id"]

    ist = pytz.timezone("Asia/Kolkata")
    today = datetime.now(ist).strftime("%Y-%m-%d")

    r = requests.get(
        f"{BASE_URL}/api/retailer-rejections",
        params={"retailer_id": retailer_id, "start_date": today, "end_date": today},
        headers=_headers(field_team_token),
        timeout=60,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert isinstance(data, list)
    # Every returned rejection must be for the requested retailer & today
    for rej in data:
        assert rej.get("retailer_id") == retailer_id
        assert (rej.get("rejection_date") or "")[:10] == today


def test_get_rejections_historical_date_range(field_team_token):
    # Use a wider date range to confirm date filter works
    r = requests.get(
        f"{BASE_URL}/api/retailer-rejections",
        params={"start_date": "2025-08-01", "end_date": "2025-08-31"},
        headers=_headers(field_team_token),
        timeout=60,
    )
    assert r.status_code == 200, r.text
    for rej in r.json():
        d = (rej.get("rejection_date") or "")[:10]
        assert "2025-08-01" <= d <= "2025-08-31", f"Out of range: {d}"


# ---------------- DELETE /api/retailer-rejections/{id} ----------------

def test_delete_rejection_field_team_role_authorized(field_team_token, admin_token):
    """
    Verify field_team role is accepted (not 403 for role mismatch).
    We do this without needing a real rejection: hit a non-existent id.
    Previously this returned 403 (only 'staff' allowed). Now must be 404 (rejection not found)
    which proves the role check passed.
    """
    fake_id = "nonexistent-rejection-id-testing-role-check"
    r = requests.delete(
        f"{BASE_URL}/api/retailer-rejections/{fake_id}",
        headers=_headers(field_team_token),
        timeout=30,
    )
    # Should NOT be 403 due to role. Expected 404 rejection not found.
    assert r.status_code != 403, f"field_team role still forbidden: {r.text}"
    assert r.status_code == 404, f"Expected 404 for missing rejection, got {r.status_code}: {r.text}"


def test_delete_rejection_end_to_end_field_team(field_team_token):
    """
    Create a rejection today via field_team (if endpoint allows), then delete it.
    If creation isn't permitted or requires specific setup, we skip.
    """
    # Fetch a retailer id (any)
    r_admin_tok, _ = _login(ADMIN_EMAIL, ADMIN_PWD)
    users = requests.get(f"{BASE_URL}/api/users", headers=_headers(r_admin_tok), timeout=30).json()
    retailers = [u for u in users if u.get("role") == "retailer"]
    if not retailers:
        pytest.skip("No retailers available")
    retailer = retailers[0]

    ist = pytz.timezone("Asia/Kolkata")
    today = datetime.now(ist).strftime("%Y-%m-%d")

    # Attempt to create a minimal rejection via POST endpoint
    payload = {
        "retailer_id": retailer["id"],
        "retailer_name": retailer.get("shop_name") or retailer.get("name") or "Test Retailer",
        "rejection_date": today,
        "items": [{
            "product_name": "TEST_PRODUCT_RJ",
            "quantity": 1,
            "unit": "kg",
            "price": 100,
            "total_amount": 100,
            "reason": "test"
        }],
        "total_amount": 100,
        "notes": "TEST_ field_team delete flow"
    }
    r_create = requests.post(
        f"{BASE_URL}/api/retailer-rejections",
        json=payload,
        headers=_headers(field_team_token),
        timeout=60,
    )
    if r_create.status_code not in (200, 201):
        pytest.skip(f"Could not create test rejection (status={r_create.status_code}): {r_create.text[:200]}")

    created = r_create.json()
    rejection_id = created.get("id") or created.get("rejection_id") or (created.get("data") or {}).get("id")
    if not rejection_id:
        pytest.skip(f"Created rejection returned no id: {created}")

    try:
        # Now delete as field_team
        r_del = requests.delete(
            f"{BASE_URL}/api/retailer-rejections/{rejection_id}",
            headers=_headers(field_team_token),
            timeout=30,
        )
        # Either allowed (200) OR blocked because CN adjusted (400) — either proves role check passed.
        assert r_del.status_code in (200, 400), r_del.text
        assert r_del.status_code != 403, "field_team should NOT be forbidden"
    finally:
        # Cleanup with admin if still there
        requests.delete(
            f"{BASE_URL}/api/retailer-rejections/{rejection_id}",
            headers=_headers(admin_token),
            timeout=30,
        )
